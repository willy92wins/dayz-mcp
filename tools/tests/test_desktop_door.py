"""Issue #578 part 2: the desktop of a second machine.

`desktop_door serve` runs in the logged-on session and starts the stdio client
there; `desktop_door connect` reaches it from a process without a desktop (an
SSH logon is session 0). Here both commands run as real processes, with a
temporary LOCALAPPDATA and small Python scripts as the child.

Part B covers the session-0 refusals: the desktop gate answers at once, the
daemon says `no_desktop` only there, and dayz_test_run refuses a client launch
or preflight of such a daemon before anything is built or started.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from multiprocessing.connection import (
    AuthenticationError,
    Client,
    Connection,
    Listener,
    answer_challenge,
    deliver_challenge,
)
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

_TOOLS = Path(__file__).resolve().parents[1]
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from dayz_mcp import (
    daemon,
    dayz_test_tool,
    desktop_door,
    host_config,
    mcp_supervisor,
    steam_preflight,
    windows_session,
)
import mcp_capture
from tests._ports import free_port as _free_port
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _policy,
    _sealed,
    _terminal,
)
from tests.server_boot_helpers import FakeBootClock
from tests._tiers import slow_test

DOOR_FILE = "desktop-door.json"
GRACE_S = mcp_supervisor.STDIN_CLOSE_GRACE_S
# How long the door waits for a child to end by itself before ending its tree.
CHILD_RETIRE_WAIT_S = desktop_door.CHILD_RETIRE_WAIT_S

ECHO_CHILD = """
import os, sys
if len(sys.argv) > 1:
    os.makedirs(sys.argv[1], exist_ok=True)
    open(os.path.join(sys.argv[1], str(os.getpid())), "wb").close()
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
    view = memoryview(chunk)
    while view:
        view = view[os.write(1, view):]
sys.exit(0)
"""

CHILD_WITH_STDIN_RECORD = """
import os, sys
data = b""
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
    data += chunk
with open(sys.argv[1], "wb") as handle:
    handle.write(b"stdin=" + data + b"|eof")
os.write(2, b"to-stderr\\x00\\x1a\\r\\n")
os.write(1, b"to-stdout:" + data)
sys.exit(7)
"""

CHILD_WAITS_FOR_EOF = """
import os, sys
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
Path(sys.argv[2]).write_text("exited")
sys.exit(0)
"""

CHILD_IGNORES_STDIN = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
while True:
    time.sleep(0.2)
"""

CHILD_LEAVES_GRANDCHILD = """
import os, subprocess, sys
grandchild = (
    "import os, sys, time; from pathlib import Path; "
    "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(120)"
)
subprocess.Popen([sys.executable, "-B", "-c", grandchild, sys.argv[1]])
os.write(1, b"done")
sys.exit(3)
"""

STARTS_AND_STOPS = """
import sys
open(sys.argv[1], "w").write("started")
"""

ECHO_INLINE = """
import os
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
    view = memoryview(chunk)
    while view:
        view = view[os.write(1, view):]
"""

PRIVATE_COPY_WRAPPER = """
import os, sys
from pathlib import Path
from dayz_mcp import app_virtualization, desktop_door

real_root = Path(os.environ["LOCALAPPDATA"])
private = Path(sys.argv[1])

def redirect(path):
    candidate = Path(os.fspath(path))
    try:
        relative = candidate.relative_to(real_root)
    except ValueError:
        return os.path.realpath(os.fspath(path))
    if relative == Path("."):
        return os.path.realpath(os.fspath(path))
    return str(private / relative)

app_virtualization._resolve_path = redirect
raise SystemExit(desktop_door.main(sys.argv[2:]))
"""

FLAKY_ACCEPT_WRAPPER = """
import sys, time
from pathlib import Path
from dayz_mcp import desktop_door

count_file = Path(sys.argv[1])
real_open = desktop_door._open_listener
first = []
calls = [0]

class FlakyListener:
    def __init__(self, real):
        self._real = real
        self.address = real.address

    def accept(self):
        # From the first accept: a slow start must not use up the second of failures.
        first.append(time.monotonic())
        if first[-1] - first[0] < 1.0:
            calls[0] += 1
            count_file.write_text(str(calls[0]), encoding="utf-8")
            raise OSError("no resources")
        return self._real.accept()

    def close(self):
        self._real.close()

desktop_door._open_listener = lambda: FlakyListener(real_open())
raise SystemExit(desktop_door.main(sys.argv[2:]))
"""

REPLACE_RETRY_WRAPPER = """
import errno, json, os, sys
from pathlib import Path
from dayz_mcp import desktop_door

mode = sys.argv[1]
report = Path(sys.argv[2])
real_replace = os.replace
attempts = [0]

class TrackingListener:
    def __init__(self, real):
        self._real = real
        self.address = real.address
        self.closed = False

    def accept(self):
        return self._real.accept()

    def close(self):
        self.closed = True
        self._real.close()

real_open = desktop_door._open_listener
listeners = []

def tracking_open():
    listener = TrackingListener(real_open())
    listeners.append(listener)
    return listener

def replace_with_failure(src, dst):
    attempts[0] += 1
    error = PermissionError(errno.EACCES, "Access is denied")
    if mode != "no_winerror":
        error.winerror = 32
    if mode == "always" or attempts[0] <= 2:
        raise error
    return real_replace(src, dst)

if mode == "always":
    desktop_door.ATOMIC_REPLACE_RETRY_S = 0.25
    desktop_door.ATOMIC_REPLACE_RETRY_INITIAL_S = 0.01
    desktop_door.ATOMIC_REPLACE_RETRY_MAX_S = 0.05

desktop_door.os.replace = replace_with_failure
desktop_door._open_listener = tracking_open
code = desktop_door.main(sys.argv[3:])
report.write_text(
    json.dumps(
        {
            "code": code,
            "attempts": attempts[0],
            "listener_closed": bool(listeners) and listeners[0].closed,
        }
    ),
    encoding="utf-8",
)
raise SystemExit(code)
"""

REPLACE_HELD_HANDLE_WRAPPER = """
import json, os, sys
from pathlib import Path
from dayz_mcp import desktop_door

record_path = Path(sys.argv[1])
report = Path(sys.argv[2])
real_replace = os.replace
handle = open(record_path, "rb")
outcomes = []

def replace_while_held(src, dst):
    try:
        result = real_replace(src, dst)
    except PermissionError as error:
        outcomes.append(["failed", getattr(error, "winerror", None)])
        handle.close()
        raise
    outcomes.append(["replaced", None])
    return result

desktop_door.os.replace = replace_while_held
code = desktop_door.main(sys.argv[3:])
report.write_text(json.dumps({"code": code, "outcomes": outcomes}), encoding="utf-8")
raise SystemExit(code)
"""

SHORT_HANDSHAKE_WRAPPER = """
import sys
from dayz_mcp import desktop_door

desktop_door.HANDSHAKE_TIMEOUT_S = float(sys.argv[1])
raise SystemExit(desktop_door.main(sys.argv[2:]))
"""

SHORT_HANDSHAKE_TRACKED_WRAPPER = """
import sys
from pathlib import Path
from dayz_mcp import desktop_door

desktop_door.HANDSHAKE_TIMEOUT_S = float(sys.argv[1])
ended_log = Path(sys.argv[2])
real = desktop_door._handle_connection

def tracked(*args, **kwargs):
    try:
        return real(*args, **kwargs)
    finally:
        with open(ended_log, "a", encoding="utf-8") as handle:
            handle.write("ended\\n")

desktop_door._handle_connection = tracked
raise SystemExit(desktop_door.main(sys.argv[3:]))
"""

# The door waits 25 s for a child to end by itself, and 5 s everywhere else. Both
# are cut here, the short one well below the long one: a door that gives the child
# only the short wait still fails these tests.
SHORT_RETIREMENT_WRAPPER = """
import sys
from dayz_mcp import desktop_door, mcp_supervisor

mcp_supervisor.STDIN_CLOSE_GRACE_S = 1.0
desktop_door.CHILD_RETIRE_WAIT_S = float(sys.argv[1])
raise SystemExit(desktop_door.main(sys.argv[2:]))
"""

CHILD_RETIRES_LIKE_SUPERVISOR = """
import os, subprocess, sys, time
from pathlib import Path

worker_pid_file, supervisor_pid_file, marker = (Path(arg) for arg in sys.argv[1:4])
wait_s = float(sys.argv[4])
worker_script = (
    "import os, sys, time; from pathlib import Path; "
    "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(120)"
)
worker = subprocess.Popen(
    [sys.executable, "-B", "-c", worker_script, str(worker_pid_file)],
    stdin=subprocess.DEVNULL,
)
supervisor_pid_file.write_text(str(os.getpid()))
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
time.sleep(wait_s)
worker.kill()
worker.wait(timeout=30)
marker.write_text("retired")
sys.exit(0)
"""

CHILD_FILLS_OUTPUT_THEN_WAITS_FOR_INPUT_END = """
import os, sys
from pathlib import Path

marker, pid_file = Path(sys.argv[1]), Path(sys.argv[2])
pid_file.write_text(str(os.getpid()))
chunk = b"x" * 65536
for _ in range(128):
    view = memoryview(chunk)
    while view:
        view = view[os.write(1, view):]
while True:
    data = os.read(0, 65536)
    if not data:
        break
marker.write_text("ended")
"""

CHILD_WRITES_THEN_WAITS_FOR_A_GATE = """
import os, sys, time
from pathlib import Path

pid_file, gate, marker = (Path(arg) for arg in sys.argv[1:4])
pid_file.write_text(str(os.getpid()))
os.write(1, b"first")
while not gate.exists():
    time.sleep(0.02)
marker.write_text("ended")
"""

CHILD_WRITES_IN_PARTS_THEN_ENDS = """
import os, sys, time
from pathlib import Path

pid_file, marker = Path(sys.argv[1]), Path(sys.argv[2])
pid_file.write_text(str(os.getpid()))
for part in (b"one", b"two", b"three"):
    os.write(1, part)
    time.sleep(0.2)
while os.read(0, 65536):
    pass
marker.write_text("ended")
"""

CHILD_IGNORES_STDIN_AND_LEAVES_GRANDCHILD = """
import os, subprocess, sys, time
from pathlib import Path

child_pid_file, grandchild_pid_file = sys.argv[1], sys.argv[2]
grandchild = (
    "import os, sys, time; from pathlib import Path; "
    "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(120)"
)
subprocess.Popen(
    [sys.executable, "-B", "-c", grandchild, grandchild_pid_file],
    stdin=subprocess.DEVNULL,
)
Path(child_pid_file).write_text(str(os.getpid()))
while True:
    time.sleep(0.2)
"""


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        code = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _terminate_pid(pid: int) -> None:
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x0001, False, int(pid))
        if handle:
            ctypes.windll.kernel32.TerminateProcess(handle, 1)
            ctypes.windll.kernel32.CloseHandle(handle)
        return
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def _wait_until(predicate, *, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def _wait_pid(pid_file: Path, *, timeout: float = 30.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = pid_file.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text.isdigit():
            return int(text)
        time.sleep(0.05)
    raise AssertionError(f"{pid_file.name} did not appear")


def _started_pids(starts: Path) -> list[int]:
    """Reads the pids recorded in `starts`, one empty file per child: on Windows two
    processes appending to the same file at once can lose a line."""
    if not starts.is_dir():
        return []
    return sorted(int(path.name) for path in starts.iterdir())


def _connection_closed_within(conn: Connection, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if conn.poll(max(0.05, deadline - time.monotonic())):
            try:
                conn.recv_bytes(4096)
            except (EOFError, OSError):
                return True
    return False


class _Reader:
    """Reads a pipe without waiting to fill a buffer, with a deadline."""

    def __init__(self, stream) -> None:
        self._stream = stream
        self._buffer = bytearray()
        self._condition = threading.Condition()
        self._eof = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            fd = self._stream.fileno()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                with self._condition:
                    self._buffer += chunk
                    self._condition.notify_all()
        except (OSError, ValueError):
            pass
        with self._condition:
            self._eof = True
            self._condition.notify_all()

    def take(self, size: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        with self._condition:
            while len(self._buffer) < size and not self._eof:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._condition.wait(remaining)
            data = bytes(self._buffer[:size])
            del self._buffer[:size]
            return data


class _DoorCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.local = self.base / "LocalAppData"
        self.local.mkdir()
        self.root = self.local / "DayZ_MCP"
        self.door_file = self.root / DOOR_FILE
        self._procs: list[subprocess.Popen] = []
        self._pids: set[int] = set()
        self.addCleanup(self._cleanup_processes)

    def _cleanup_processes(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=15.0)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                with contextlib.suppress(Exception):
                    if stream is not None:
                        stream.close()
        for pid in sorted(self._pids):
            if _pid_alive(pid):
                _terminate_pid(pid)

    def _env(self, **extra: str) -> dict[str, str]:
        env = os.environ.copy()
        env["LOCALAPPDATA"] = str(self.local)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        inherited = os.environ.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(_TOOLS) + os.pathsep + inherited if inherited else str(_TOOLS)
        )
        env.update(extra)
        return env

    def _child(self, name: str, source: str, *args: str) -> list[str]:
        path = self.base / name
        path.write_text(source, encoding="utf-8")
        return [sys.executable, "-B", str(path), *args]

    def _serve(
        self, command: list[str], *, env: dict[str, str] | None = None
    ) -> subprocess.Popen:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "dayz_mcp.desktop_door", "serve", "--", *command],
            cwd=str(_TOOLS),
            env=env or self._env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        self._procs.append(proc)
        return proc

    def _serve_wrapper(
        self,
        wrapper: str,
        wrapper_args: list[str],
        command: list[str],
        *,
        env: dict[str, str] | None = None,
    ) -> subprocess.Popen:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", wrapper, *wrapper_args, "serve", "--", *command],
            cwd=str(_TOOLS),
            env=env or self._env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        self._procs.append(proc)
        return proc

    def _closed_within(self, sock: socket.socket, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock.settimeout(max(0.05, deadline - time.monotonic()))
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                return False
            except OSError:
                return True
            if not chunk:
                return True
        return False

    def _connect_proc(self, *, env: dict[str, str] | None = None) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "dayz_mcp.desktop_door", "connect"],
            cwd=str(_TOOLS),
            env=env or self._env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._procs.append(proc)
        return proc

    def _connect_run(
        self, data: bytes, *, env: dict[str, str] | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", "-m", "dayz_mcp.desktop_door", "connect"],
            cwd=str(_TOOLS),
            env=env or self._env(),
            input=data,
            capture_output=True,
            timeout=timeout,
        )

    def _wait_door(
        self,
        proc: subprocess.Popen,
        *,
        timeout: float = 45.0,
        not_key: str | None = None,
    ) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                detail = proc.stderr.read().decode("utf-8", "replace")
                self.fail(f"serve exited with {proc.returncode}: {detail}")
            try:
                record = json.loads(self.door_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                record = None
            if (
                isinstance(record, dict)
                and "port" in record
                and "key" in record
                and record.get("key") != not_key
            ):
                return record
            time.sleep(0.05)
        self.fail("desktop-door.json did not appear")
        raise AssertionError("unreachable")

    def _stop_serve(
        self,
        proc: subprocess.Popen,
        *,
        timeout: float = desktop_door.SERVE_STOP_WAIT_S + 15.0,
    ) -> int:
        if os.name == "nt":
            os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
        return proc.wait(timeout=timeout)

    def _open_peer(self, record: dict):
        peer = Client(
            ("127.0.0.1", int(record["port"])),
            authkey=bytes.fromhex(record["key"]),
        )

        def _close() -> None:
            with contextlib.suppress(Exception):
                peer.close()

        self.addCleanup(_close)
        return peer


@slow_test
class DesktopDoorBytesTest(_DoorCase):
    def test_one_mib_each_direction_at_the_same_time_arrives_unchanged(self) -> None:
        serve = self._serve(self._child("echo_child.py", ECHO_CHILD))
        self._wait_door(serve)
        unit = bytes(range(256)) + b"\r\n\x00\x1a"
        blob = (unit * (1024 * 1024 // len(unit) + 1))[: 1024 * 1024]
        self.assertEqual(len(blob), 1024 * 1024)
        self.assertIn(b"\x1a", blob)
        connect = self._connect_proc()
        reader = _Reader(connect.stdout)
        errors = _Reader(connect.stderr)
        failure: list[BaseException] = []

        def pump() -> None:
            try:
                connect.stdin.write(blob)
                connect.stdin.flush()
                connect.stdin.close()
            except BaseException as exc:  # pragma: no cover - reported below
                failure.append(exc)

        writer = threading.Thread(target=pump, daemon=True)
        writer.start()
        received = reader.take(len(blob), timeout=60.0)
        writer.join(60.0)
        self.assertEqual(failure, [])
        self.assertEqual(len(received), len(blob))
        self.assertEqual(received, blob)
        self.assertEqual(connect.wait(timeout=30.0), 0)
        self.assertIsNone(serve.poll())
        self.assertEqual(errors.take(1, timeout=0.2), b"")

    def test_errors_exit_code_and_end_of_input_reach_the_child(self) -> None:
        marker = self.base / "stdin-seen.bin"
        command = self._child("child.py", CHILD_WITH_STDIN_RECORD, str(marker))
        serve = self._serve(command)
        self._wait_door(serve)
        result = self._connect_run(b"hello\r\n\x00\x1a")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, b"to-stdout:hello\r\n\x00\x1a")
        self.assertEqual(result.stderr, b"to-stderr\x00\x1a\r\n")
        self.assertEqual(marker.read_bytes(), b"stdin=hello\r\n\x00\x1a|eof")


@slow_test
class DesktopDoorLifecycleTest(_DoorCase):
    def test_killed_connect_ends_the_child(self) -> None:
        pid_file = self.base / "child.pid"
        exited = self.base / "child.exited"
        command = self._child("child.py", CHILD_WAITS_FOR_EOF, str(pid_file), str(exited))
        serve = self._serve(command)
        self._wait_door(serve)
        connect = self._connect_proc()
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        connect.kill()
        connect.wait(timeout=15.0)
        _wait_until(
            lambda: exited.exists(),
            timeout=GRACE_S + 10.0,
            message="the child did not end after connect was killed",
        )
        _wait_until(
            lambda: not _pid_alive(pid),
            timeout=10.0,
            message="the child process stayed alive after its stdin closed",
        )
        self.assertIsNone(serve.poll())

    def test_child_that_ignores_input_end_is_terminated_after_the_grace(self) -> None:
        pid_file = self.base / "child.pid"
        command = self._child("child.py", CHILD_IGNORES_STDIN, str(pid_file))
        wait_s = 3.0
        serve = self._serve_wrapper(SHORT_RETIREMENT_WRAPPER, [str(wait_s)], command)
        self._wait_door(serve)
        connect = self._connect_proc()
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        killed_at = time.monotonic()
        connect.kill()
        connect.wait(timeout=15.0)
        _wait_until(
            lambda: not _pid_alive(pid),
            timeout=wait_s + 8.0,
            message="the child that ignores its input was not terminated",
        )
        self.assertGreaterEqual(
            time.monotonic() - killed_at,
            wait_s - 0.5,
            "the door ended the child before its wait was over",
        )
        self.assertIsNone(serve.poll())

    def test_child_whose_input_pipe_is_full_ends_when_the_peer_leaves(self) -> None:
        pid_file = self.base / "child.pid"
        command = self._child("child.py", CHILD_IGNORES_STDIN, str(pid_file))
        wait_s = 3.0
        serve = self._serve_wrapper(SHORT_RETIREMENT_WRAPPER, [str(wait_s)], command)
        record = self._wait_door(serve)
        peer = self._open_peer(record)
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        # More than a pipe holds: the door's write to the child can block.
        peer.send_bytes(bytes((desktop_door.CHANNEL_INPUT,)) + b"x" * (16 * 1024))
        left_at = time.monotonic()
        peer.close()
        _wait_until(
            lambda: not _pid_alive(pid),
            timeout=wait_s + 8.0,
            message="the child with a full stdin pipe stayed alive after the peer left",
        )
        self.assertGreaterEqual(
            time.monotonic() - left_at,
            wait_s - 0.5,
            "the door ended the child before its wait was over",
        )
        self.assertIsNone(serve.poll())

    def test_peer_leaving_while_child_writes_a_large_output_lets_it_end_by_itself(self) -> None:
        marker = self.base / "child-ended.txt"
        pid_file = self.base / "child.pid"
        command = self._child(
            "child.py",
            CHILD_FILLS_OUTPUT_THEN_WAITS_FOR_INPUT_END,
            str(marker),
            str(pid_file),
        )
        serve = self._serve(command)
        record = self._wait_door(serve)
        peer = self._open_peer(record)
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        peer.recv_bytes()
        peer.close()
        _wait_until(
            lambda: marker.exists() and not _pid_alive(pid),
            timeout=CHILD_RETIRE_WAIT_S / 2.0,
            message="the child stayed blocked on its output after the peer left",
        )
        self.assertIsNone(serve.poll())

    def test_serve_stop_ends_the_child_when_its_input_pipe_is_full(self) -> None:
        pid_file = self.base / "child.pid"
        command = self._child("child.py", CHILD_IGNORES_STDIN, str(pid_file))
        wait_s = 3.0
        serve = self._serve_wrapper(SHORT_RETIREMENT_WRAPPER, [str(wait_s)], command)
        record = self._wait_door(serve)
        peer = self._open_peer(record)
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        peer.send_bytes(bytes((desktop_door.CHANNEL_INPUT,)) + b"x" * (16 * 1024))
        time.sleep(1.0)
        self.assertEqual(self._stop_serve(serve), 0)
        _wait_until(
            lambda: not _pid_alive(pid), timeout=5.0, message="serve left the child running"
        )

    def test_child_that_leaves_a_process_holding_its_output_does_not_hold_connect(self) -> None:
        grandchild_pid = self.base / "grandchild.pid"
        command = self._child("child.py", CHILD_LEAVES_GRANDCHILD, str(grandchild_pid))
        serve = self._serve(command)
        self._wait_door(serve)
        started = time.monotonic()
        result = self._connect_run(b"", timeout=GRACE_S + 30.0)
        elapsed = time.monotonic() - started
        pid = _wait_pid(grandchild_pid)
        self._pids.add(pid)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, b"done")
        self.assertLess(elapsed, GRACE_S + 8.0)

    def test_two_connections_have_a_child_each_and_one_end_leaves_the_other_working(self) -> None:
        starts = self.base / "starts"
        command = self._child("echo_child.py", ECHO_CHILD, str(starts))
        serve = self._serve(command)
        self._wait_door(serve)
        first = self._connect_proc()
        second = self._connect_proc()
        first_out = _Reader(first.stdout)
        second_out = _Reader(second.stdout)
        first.stdin.write(b"one")
        second.stdin.write(b"two")
        first.stdin.flush()
        second.stdin.flush()
        self.assertEqual(first_out.take(3, 30.0), b"one")
        self.assertEqual(second_out.take(3, 30.0), b"two")
        first.stdin.close()
        self.assertEqual(first.wait(timeout=GRACE_S + 20.0), 0)
        second.stdin.write(b"three")
        second.stdin.flush()
        self.assertEqual(second_out.take(5, 30.0), b"three")
        second.stdin.close()
        self.assertEqual(second.wait(timeout=GRACE_S + 20.0), 0)
        self.assertEqual(len(_started_pids(starts)), 2)

    def test_peers_without_the_key_start_no_child_and_the_next_connection_works(self) -> None:
        starts = self.base / "starts"
        command = self._child("echo_child.py", ECHO_CHILD, str(starts))
        serve = self._serve(command)
        record = self._wait_door(serve)
        port = int(record["port"])
        with self.assertRaises(AuthenticationError):
            wrong = Client(("127.0.0.1", port), authkey=b"\x5a" * 32)
            wrong.close()
        with socket.create_connection(("127.0.0.1", port), timeout=20.0) as garbage:
            garbage.sendall(b"this is not a frame at all\r\n")
            garbage.settimeout(1.0)
            with contextlib.suppress(OSError):
                garbage.recv(4096)
        silent = socket.create_connection(("127.0.0.1", port), timeout=20.0)
        try:
            time.sleep(0.5)
            self.assertFalse(starts.exists(), "a peer without the key started a child")
            first = self._connect_run(b"ok")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(first.stdout, b"ok")
            self.assertEqual(len(_started_pids(starts)), 1)
            second = self._connect_run(b"again")
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(second.stdout, b"again")
            self.assertIsNone(serve.poll())
        finally:
            silent.close()

    def test_accept_that_keeps_failing_waits_before_the_next_attempt_and_recovers(self) -> None:
        count_file = self.base / "accept-calls.txt"
        command = self._child("echo_child.py", ECHO_CHILD)
        proc = subprocess.Popen(
            [
                sys.executable, "-B", "-c", FLAKY_ACCEPT_WRAPPER,
                str(count_file), "serve", "--", *command,
            ],
            cwd=str(_TOOLS),
            env=self._env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        self._procs.append(proc)
        self._wait_door(proc)
        result = self._connect_run(b"ping")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"ping")
        calls = int(count_file.read_text(encoding="utf-8"))
        self.assertLessEqual(calls, 10, f"{calls} accept calls while accept kept failing")
        self.assertEqual(self._stop_serve(proc), 0)


class _BlockingSendConnection:
    """A connection whose send_bytes waits until the test lets it return."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.send_started = threading.Event()
        self.release = threading.Event()
        self.closed_at: float | None = None

    def recv_bytes(self, maxlength: object = None) -> bytes:
        raise EOFError

    def send_bytes(self, data: bytes) -> None:
        self.calls.append("send_bytes")
        self.send_started.set()
        self.release.wait(60.0)

    def close(self) -> None:
        self.calls.append("close")
        self.closed_at = time.monotonic()


class _FailingSendConnection:
    """A connection whose first send fails, as when the peer has gone."""

    def __init__(self) -> None:
        self.send_calls = 0
        self.closed = False

    def recv_bytes(self, maxlength: object = None) -> bytes:
        raise EOFError

    def send_bytes(self, data: bytes) -> None:
        self.send_calls += 1
        raise OSError("peer gone")

    def close(self) -> None:
        self.closed = True


@slow_test
class DesktopDoorSessionCloseTest(_DoorCase):
    def _session(self, conn, pid_file: Path, script: str, *args: Path):
        command = self._child(
            "child.py", script, str(pid_file), *(str(arg) for arg in args)
        )
        return desktop_door._Session(conn, command)

    def test_a_send_in_flight_holds_the_close_until_it_returns(self) -> None:
        gate = self.base / "gate"
        marker = self.base / "child-ended.txt"
        pid_file = self.base / "child.pid"
        conn = _BlockingSendConnection()
        self.addCleanup(conn.release.set)
        session = self._session(conn, pid_file, CHILD_WRITES_THEN_WAITS_FOR_A_GATE, gate, marker)
        thread = threading.Thread(target=session.run, daemon=True)
        thread.start()
        self.assertTrue(
            conn.send_started.wait(30.0), "the child output never reached a send"
        )
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        gate.write_text("go")
        _wait_until(
            lambda: not _pid_alive(pid),
            timeout=30.0,
            message="the child did not end after the gate opened",
        )
        time.sleep(0.5)
        self.assertNotIn(
            "close", conn.calls, "the connection was closed while a send was in flight"
        )
        self.assertTrue(thread.is_alive())
        conn.release.set()
        thread.join(10.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(conn.calls.count("close"), 1)
        self.assertLess(conn.calls.index("send_bytes"), conn.calls.index("close"))

    def test_run_ends_when_a_send_never_returns_and_closes_anyway(self) -> None:
        gate = self.base / "gate"
        marker = self.base / "child-ended.txt"
        pid_file = self.base / "child.pid"
        conn = _BlockingSendConnection()
        self.addCleanup(conn.release.set)
        session = self._session(conn, pid_file, CHILD_WRITES_THEN_WAITS_FOR_A_GATE, gate, marker)
        grace = 0.5
        thread = threading.Thread(target=session.run, daemon=True)
        with mock.patch.object(mcp_supervisor, "STDIN_CLOSE_GRACE_S", grace):
            thread.start()
            self.assertTrue(
                conn.send_started.wait(30.0), "the child output never reached a send"
            )
            pid = _wait_pid(pid_file)
            self._pids.add(pid)
            gate.write_text("go")
            _wait_until(
                lambda: not _pid_alive(pid),
                timeout=30.0,
                message="the child did not end after the gate opened",
            )
            child_ended_at = time.monotonic()
            thread.join(grace + 8.0)
        self.assertFalse(
            thread.is_alive(), "run() stayed blocked on a send that never returned"
        )
        self.assertEqual(conn.calls.count("close"), 1)
        closed_at = conn.closed_at if conn.closed_at is not None else 0.0
        self.assertGreaterEqual(
            closed_at - child_ended_at, grace * 0.8, "closed before waiting for the send"
        )

    def test_after_a_failed_send_the_child_output_is_not_sent_again(self) -> None:
        marker = self.base / "child-ended.txt"
        pid_file = self.base / "child.pid"
        conn = _FailingSendConnection()
        session = self._session(conn, pid_file, CHILD_WRITES_IN_PARTS_THEN_ENDS, marker)
        thread = threading.Thread(target=session.run, daemon=True)
        started = time.monotonic()
        thread.start()
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        thread.join(CHILD_RETIRE_WAIT_S / 2.0)
        elapsed = time.monotonic() - started
        self.assertFalse(
            thread.is_alive(), "the session stayed blocked after a failed send"
        )
        self.assertEqual(
            conn.send_calls, 1, "a frame was sent again after the first failed send"
        )
        self.assertTrue(marker.exists(), "the child did not end by itself")
        _wait_until(lambda: not _pid_alive(pid), timeout=5.0, message="the child is still running")
        self.assertLess(elapsed, CHILD_RETIRE_WAIT_S)
        self.assertTrue(conn.closed)


class _RecordingConnection:
    """A connection that records the calls the door makes on it."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self.calls: list[str] = []

    def fileno(self) -> int:
        self.calls.append("fileno")
        return self._fd

    def close(self) -> None:
        self.calls.append("close")


class DesktopDoorHandshakeAndBudgetTest(unittest.TestCase):
    @slow_test
    def test_the_handshake_closes_the_connection_once_on_failure_and_never_on_success(self) -> None:
        key = b"k" * desktop_door.KEY_BYTES
        with self.subTest(outcome="failure"):
            local, remote = socket.socketpair()
            self.addCleanup(local.close)
            self.addCleanup(remote.close)
            conn = _RecordingConnection(local.fileno())
            with mock.patch.object(desktop_door, "HANDSHAKE_TIMEOUT_S", 0.2):
                desktop_door._handle_connection(
                    conn, [], key, threading.Event(), set(), threading.Lock()
                )
            self.assertEqual(conn.calls, ["fileno", "close"])
        with self.subTest(outcome="success"):
            local, remote = socket.socketpair()
            self.addCleanup(local.close)
            server_conn = Connection(local.detach())
            peer = Connection(remote.detach())
            self.addCleanup(server_conn.close)
            self.addCleanup(peer.close)
            sessions: list[object] = []

            class _StubSession:
                def __init__(self, inner, _command) -> None:
                    sessions.append(inner)

                def run(self) -> None:
                    pass

            thread = threading.Thread(
                target=desktop_door._handle_connection,
                args=(
                    server_conn,
                    [],
                    key,
                    threading.Event(),
                    set(),
                    threading.Lock(),
                ),
                daemon=True,
            )
            with mock.patch.object(desktop_door, "_Session", _StubSession):
                thread.start()
                answer_challenge(peer, key)
                deliver_challenge(peer, key)
                thread.join(10.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(sessions, [server_conn])
            self.assertFalse(server_conn.closed)

    def test_the_shutdown_deadlines_cover_the_whole_worst_case(self) -> None:
        self.assertEqual(
            mcp_supervisor.RETIRE_TIMEOUT_S,
            2 * mcp_supervisor.STDIN_CLOSE_GRACE_S
            + mcp_supervisor.TERMINATE_TREE_TIMEOUT_S,
        )
        self.assertGreater(
            desktop_door.CHILD_RETIRE_WAIT_S, mcp_supervisor.RETIRE_TIMEOUT_S
        )
        self.assertEqual(
            desktop_door.CHILD_END_WAIT_S,
            desktop_door.CHILD_RETIRE_WAIT_S
            + mcp_supervisor.TERMINATE_TREE_TIMEOUT_S
            + mcp_supervisor.STDIN_CLOSE_GRACE_S,
        )
        self.assertGreater(desktop_door.SERVE_STOP_WAIT_S, desktop_door.CHILD_END_WAIT_S)

    def test_terminate_tree_uses_the_named_timeout(self) -> None:
        process = SimpleNamespace(pid=4242, kill=mock.Mock())
        run = mock.Mock()
        fake_subprocess = SimpleNamespace(
            run=run, DEVNULL=subprocess.DEVNULL, SubprocessError=Exception
        )
        with mock.patch.object(
            mcp_supervisor, "sys", SimpleNamespace(platform="win32")
        ), mock.patch.object(mcp_supervisor, "subprocess", fake_subprocess):
            mcp_supervisor.terminate_tree(process, log=lambda _line: None)
        self.assertEqual(
            run.call_args.kwargs["timeout"], mcp_supervisor.TERMINATE_TREE_TIMEOUT_S
        )
        # Inherited, what taskkill says would go down the host's own pipe.
        self.assertEqual(
            (run.call_args.kwargs["stdout"], run.call_args.kwargs["stderr"]),
            (subprocess.DEVNULL, subprocess.DEVNULL),
        )
        process.kill.assert_not_called()


@slow_test
class DesktopDoorHandshakeDeadlineTest(unittest.TestCase):
    """In process: the thread that reads the handshake is the one that gives up."""

    def test_peers_that_stall_or_trickle_end_the_thread_and_close_the_connection(self) -> None:
        key = b"k" * desktop_door.KEY_BYTES
        limit = 0.5
        listener = Listener(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        host, port = listener.address
        cases = ("silent", "one byte", "trickle", "stalled in answer_challenge")
        with mock.patch.object(desktop_door, "HANDSHAKE_TIMEOUT_S", limit):
            for case in cases:
                with self.subTest(case=case):
                    peer = socket.create_connection((host, port), timeout=20.0)
                    server_conn = listener.accept()
                    thread = threading.Thread(
                        target=desktop_door._handle_connection,
                        args=(
                            server_conn,
                            [],
                            key,
                            threading.Event(),
                            set(),
                            threading.Lock(),
                        ),
                        name=f"desktop-door-{case}",
                        daemon=True,
                    )
                    thread.start()
                    peer_conn = None
                    if case == "one byte":
                        peer.sendall(b"\x00")
                    elif case == "trickle":

                        def trickle(sock: socket.socket = peer) -> None:
                            try:
                                sock.sendall(struct.pack("!i", 200))
                                for _ in range(200):
                                    time.sleep(0.1)
                                    sock.sendall(b"x")
                            except OSError:
                                pass

                        threading.Thread(target=trickle, daemon=True).start()
                    elif case == "stalled in answer_challenge":
                        peer.settimeout(None)
                        peer_conn = Connection(peer.detach())
                        answer_challenge(peer_conn, key)
                    try:
                        thread.join(limit + 5.0)
                        self.assertFalse(
                            thread.is_alive(),
                            f"the {case} peer kept its handshake thread after the limit",
                        )
                        self.assertTrue(
                            server_conn.closed,
                            f"the {case} peer kept its connection after the limit",
                        )
                    finally:
                        if peer_conn is not None:
                            peer_conn.close()
                        else:
                            peer.close()
                        server_conn.close()
                        thread.join(5.0)

    def test_a_real_client_idle_past_the_limit_relays_more_than_a_mib_each_way(self) -> None:
        key = b"k" * desktop_door.KEY_BYTES
        limit = 0.5
        command = [sys.executable, "-B", "-c", ECHO_INLINE]
        listener = Listener(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        host, port = listener.address
        accepted: list = []

        def serve_one() -> None:
            conn = listener.accept()
            accepted.append(conn)
            desktop_door._handle_connection(
                conn, command, key, threading.Event(), set(), threading.Lock()
            )

        with mock.patch.object(desktop_door, "HANDSHAKE_TIMEOUT_S", limit):
            thread = threading.Thread(
                target=serve_one, name="desktop-door-connection", daemon=True
            )
            thread.start()
            client = Client((host, port), authkey=key)

            def cleanup() -> None:
                with contextlib.suppress(Exception):
                    client.close()
                thread.join(30.0)

            self.addCleanup(cleanup)
            time.sleep(limit + 0.5)
            blob = bytes(range(256)) * 4096 + b"more-than-one-mib"
            self.assertGreater(len(blob), 1024 * 1024)
            client.send_bytes(bytes((desktop_door.CHANNEL_INPUT,)) + blob)
            received = bytearray()
            deadline = time.monotonic() + 60.0
            while len(received) < len(blob):
                self.assertLess(time.monotonic(), deadline, "the echo did not arrive")
                frame = client.recv_bytes()
                self.assertTrue(frame, "an empty frame arrived")
                self.assertEqual(frame[0], desktop_door.CHANNEL_OUTPUT)
                received += frame[1:]
            self.assertEqual(bytes(received), blob)
            client.send_bytes(bytes((desktop_door.CHANNEL_INPUT,)))
            while True:
                frame = client.recv_bytes()
                self.assertTrue(frame, "an empty frame arrived")
                if frame[0] == desktop_door.CHANNEL_END:
                    self.assertEqual(frame[1:], b"0")
                    break
                self.assertEqual(frame[0], desktop_door.CHANNEL_OUTPUT)
                received += frame[1:]
            self.assertEqual(bytes(received), blob)
            client.close()
            thread.join(30.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(accepted), 1)
            self.assertTrue(accepted[0].closed)


@slow_test
class DesktopDoorHandshakeTimeoutTest(_DoorCase):
    def test_silent_and_partial_peers_are_closed_at_the_limit_and_start_no_child(self) -> None:
        starts = self.base / "starts"
        command = self._child("echo_child.py", ECHO_CHILD, str(starts))
        limit = 0.5
        serve = self._serve_wrapper(SHORT_HANDSHAKE_WRAPPER, [str(limit)], command)
        record = self._wait_door(serve)
        port = int(record["port"])
        silent = socket.create_connection(("127.0.0.1", port), timeout=20.0)
        self.addCleanup(silent.close)
        partial = socket.create_connection(("127.0.0.1", port), timeout=20.0)
        self.addCleanup(partial.close)
        partial.sendall(b"\x00\x00")
        result = self._connect_run(b"ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"ok")
        self.assertIsNone(serve.poll())
        self.assertTrue(
            self._closed_within(silent, limit + 10.0), "the silent peer stayed open"
        )
        self.assertTrue(
            self._closed_within(partial, limit + 10.0),
            "the peer with a partial answer stayed open",
        )
        pids = _started_pids(starts)
        self.assertEqual(len(pids), 1, f"peers without a finished handshake started {pids}")

    def test_open_session_idle_longer_than_the_limit_still_answers(self) -> None:
        limit = 0.5
        command = self._child("echo_child.py", ECHO_CHILD)
        serve = self._serve_wrapper(SHORT_HANDSHAKE_WRAPPER, [str(limit)], command)
        self._wait_door(serve)
        connect = self._connect_proc()
        reader = _Reader(connect.stdout)
        connect.stdin.write(b"one")
        connect.stdin.flush()
        self.assertEqual(reader.take(3, 30.0), b"one")
        time.sleep(2 * limit + 1.0)
        connect.stdin.write(b"two")
        connect.stdin.flush()
        self.assertEqual(reader.take(3, 30.0), b"two")
        connect.stdin.close()
        self.assertEqual(connect.wait(timeout=30.0), 0)
        self.assertIsNone(serve.poll())

    def test_peer_that_stalls_in_answer_challenge_is_closed_and_its_thread_ends(self) -> None:
        starts = self.base / "starts"
        ended_log = self.base / "handshake-threads.txt"
        command = self._child("echo_child.py", ECHO_CHILD, str(starts))
        limit = 0.5
        serve = self._serve_wrapper(
            SHORT_HANDSHAKE_TRACKED_WRAPPER,
            [str(limit), str(ended_log)],
            command,
        )
        record = self._wait_door(serve)
        port = int(record["port"])
        key = bytes.fromhex(record["key"])
        peer = socket.create_connection(("127.0.0.1", port), timeout=20.0)
        peer.settimeout(None)
        conn = Connection(peer.detach())
        self.addCleanup(conn.close)
        # Complete the server's deliver_challenge; the server then waits for
        # this peer's challenge in answer_challenge and the peer says nothing.
        answer_challenge(conn, key)
        self.assertTrue(
            _connection_closed_within(conn, limit + 10.0),
            "the peer that stalled in answer_challenge stayed open",
        )
        _wait_until(
            lambda: ended_log.exists()
            and len(ended_log.read_text(encoding="utf-8").splitlines()) >= 1,
            timeout=10.0,
            message="the handshake thread of the stalled peer did not end",
        )
        conn.close()
        self.assertFalse(starts.exists(), "the stalled peer started a child")
        result = self._connect_run(b"ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"ok")
        self.assertIsNone(serve.poll())
        pids = _started_pids(starts)
        self.assertEqual(len(pids), 1, f"unexpected children started: {pids}")


@slow_test
class DesktopDoorChildRetirementTest(_DoorCase):
    def test_child_that_retires_like_the_supervisor_ends_by_itself(self) -> None:
        worker_pid_file = self.base / "worker.pid"
        supervisor_pid_file = self.base / "child.pid"
        marker = self.base / "retired.txt"
        # The child needs longer than the door's short wait and less than wait_s;
        # test_the_shutdown_deadlines_cover_the_whole_worst_case checks that the
        # real wait covers the real supervisor.
        retire_s = 2.0
        wait_s = 10.0
        command = self._child(
            "supervisor.py",
            CHILD_RETIRES_LIKE_SUPERVISOR,
            str(worker_pid_file),
            str(supervisor_pid_file),
            str(marker),
            str(retire_s),
        )
        serve = self._serve_wrapper(SHORT_RETIREMENT_WRAPPER, [str(wait_s)], command)
        self._wait_door(serve)
        connect = self._connect_proc()
        child_pid = _wait_pid(supervisor_pid_file)
        worker_pid = _wait_pid(worker_pid_file)
        self._pids.update({child_pid, worker_pid})
        connect.kill()
        connect.wait(timeout=15.0)
        _wait_until(
            lambda: marker.exists(),
            timeout=retire_s + 15.0,
            message="the door ended the child before the child retired its worker",
        )
        _wait_until(
            lambda: not _pid_alive(child_pid) and not _pid_alive(worker_pid),
            timeout=15.0,
            message="the child or its worker stayed alive after the child retired",
        )
        self.assertIsNone(serve.poll())

    def test_child_that_never_ends_is_ended_together_with_its_grandchild(self) -> None:
        child_pid_file = self.base / "child.pid"
        grandchild_pid_file = self.base / "grandchild.pid"
        command = self._child(
            "child.py",
            CHILD_IGNORES_STDIN_AND_LEAVES_GRANDCHILD,
            str(child_pid_file),
            str(grandchild_pid_file),
        )
        wait_s = 3.0
        serve = self._serve_wrapper(SHORT_RETIREMENT_WRAPPER, [str(wait_s)], command)
        self._wait_door(serve)
        connect = self._connect_proc()
        child_pid = _wait_pid(child_pid_file)
        grandchild_pid = _wait_pid(grandchild_pid_file)
        self._pids.update({child_pid, grandchild_pid})
        connect.kill()
        connect.wait(timeout=15.0)
        _wait_until(
            lambda: not _pid_alive(child_pid) and not _pid_alive(grandchild_pid),
            timeout=wait_s + 15.0,
            message="the door did not end the child and the process it started",
        )
        self.assertIsNone(serve.poll())


@slow_test
class DesktopDoorRecordTest(_DoorCase):
    def test_door_file_names_loopback_and_is_restricted(self) -> None:
        serve = self._serve(self._child("echo_child.py", ECHO_CHILD))
        record = self._wait_door(serve)
        self.assertEqual(record["host"], "127.0.0.1")
        self.assertIsInstance(record["port"], int)
        self.assertEqual(len(bytes.fromhex(record["key"])), desktop_door.KEY_BYTES)
        if os.name == "nt":
            self.assertTrue(
                host_config._windows_dacl_is_restricted(
                    self.door_file, require_protected=True
                ),
                "desktop-door.json must be readable by its user only",
            )
        listener = desktop_door._open_listener()
        try:
            self.assertEqual(listener.address[0], "127.0.0.1")
            self.assertGreater(int(listener.address[1]), 0)
        finally:
            listener.close()

    def test_serve_removes_its_file_only_when_it_is_its_own(self) -> None:
        command = self._child("echo_child.py", ECHO_CHILD)
        first = self._serve(command)
        first_record = self._wait_door(first)
        second = self._serve(command)
        second_record = self._wait_door(second, not_key=first_record["key"])
        self.assertNotEqual(first_record["key"], second_record["key"])
        self.assertEqual(self._stop_serve(first), 0)
        current = json.loads(self.door_file.read_text(encoding="utf-8"))
        self.assertEqual(current["key"], second_record["key"])
        self.assertEqual(self._stop_serve(second), 0)
        self.assertFalse(self.door_file.exists())

    def test_serve_publishes_its_file_after_two_sharing_failures(self) -> None:
        report = self.base / "replace-report.json"
        command = self._child("echo_child.py", ECHO_CHILD)
        serve = self._serve_wrapper(
            REPLACE_RETRY_WRAPPER, ["twice", str(report)], command
        )
        self._wait_door(serve)
        result = self._connect_run(b"ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"ok")
        self.assertEqual(self._stop_serve(serve), 0)
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(data["attempts"], 3)

    @unittest.skipUnless(os.name == "nt", "another handle blocks the replace only on Windows")
    def test_serve_publishes_once_another_handle_lets_the_record_go(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        old_key = "00" * desktop_door.KEY_BYTES
        self.door_file.write_text(
            json.dumps({"host": "127.0.0.1", "port": 1, "key": old_key}),
            encoding="utf-8",
        )
        report = self.base / "replace-report.json"
        command = self._child("echo_child.py", ECHO_CHILD)
        serve = self._serve_wrapper(
            REPLACE_HELD_HANDLE_WRAPPER, [str(self.door_file), str(report)], command
        )
        record = self._wait_door(serve, not_key=old_key)
        self.assertEqual(len(bytes.fromhex(record["key"])), desktop_door.KEY_BYTES)
        result = self._connect_run(b"ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"ok")
        self.assertEqual(self._stop_serve(serve), 0)
        data = json.loads(report.read_text(encoding="utf-8"))
        outcomes = data["outcomes"]
        # _wait_door reads the file in a loop, so it can hold its handle open
        # on any retry after the first: every failure is a retry winerror,
        # the last attempt is the one replace that succeeds.
        self.assertGreaterEqual(len(outcomes), 2, outcomes)
        self.assertEqual(outcomes[0][0], "failed", outcomes)
        for status, winerror in outcomes[:-1]:
            self.assertEqual(status, "failed", outcomes)
            self.assertIn(
                winerror,
                desktop_door.ATOMIC_REPLACE_RETRY_WINERRORS,
                outcomes,
            )
        self.assertEqual(outcomes[-1], ["replaced", None], outcomes)
        self.assertEqual(
            [status for status, _winerror in outcomes].count("replaced"),
            1,
            outcomes,
        )

    def test_a_permission_error_without_a_retry_winerror_is_tried_once(self) -> None:
        report = self.base / "replace-report.json"
        command = self._child("echo_child.py", ECHO_CHILD)
        serve = self._serve_wrapper(
            REPLACE_RETRY_WRAPPER, ["no_winerror", str(report)], command
        )
        self.assertEqual(serve.wait(timeout=60.0), desktop_door.EXIT_UNAVAILABLE)
        lines = serve.stderr.read().decode("utf-8", "replace").strip().splitlines()
        self.assertEqual(lines, ["desktop_door_serve_failed: PermissionError"])
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(data["attempts"], 1)
        self.assertTrue(data["listener_closed"])
        self.assertFalse(self.door_file.exists())
        self.assertEqual(list(self.root.glob("desktop-door.json.*")), [])

    def test_serve_gives_up_with_69_when_the_record_is_never_released(self) -> None:
        report = self.base / "replace-report.json"
        command = self._child("echo_child.py", ECHO_CHILD)
        serve = self._serve_wrapper(
            REPLACE_RETRY_WRAPPER, ["always", str(report)], command
        )
        self.assertEqual(serve.wait(timeout=60.0), desktop_door.EXIT_UNAVAILABLE)
        lines = serve.stderr.read().decode("utf-8", "replace").strip().splitlines()
        self.assertEqual(lines, ["desktop_door_serve_failed: PermissionError"])
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertGreater(data["attempts"], 1)
        self.assertTrue(data["listener_closed"])
        self.assertFalse(self.door_file.exists())
        self.assertEqual(list(self.root.glob("desktop-door.json.*")), [])

    def test_serve_refuses_session_0_and_starts_nothing(self) -> None:
        marker = self.base / "started.txt"
        command = [
            sys.executable, "-B", "-c",
            "import sys; open(sys.argv[1], 'w').write('started')", str(marker),
        ]
        wrapper = (
            "import sys\n"
            "from dayz_mcp import desktop_door, windows_session\n"
            "windows_session.in_service_session = lambda: True\n"
            "raise SystemExit(desktop_door.main(sys.argv[1:]))\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", wrapper, "serve", "--", *command],
            cwd=str(_TOOLS),
            env=self._env(),
            capture_output=True,
            timeout=60.0,
        )
        self.assertNotEqual(result.returncode, 0)
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("no_desktop", lines[0])
        self.assertIn("logged-on session", lines[0])
        self.assertFalse(marker.exists())
        self.assertFalse(self.door_file.exists())

    def test_serve_refuses_a_private_copy_and_starts_nothing(self) -> None:
        marker = self.base / "started.txt"
        command = [
            sys.executable, "-B", "-c",
            "import sys; open(sys.argv[1], 'w').write('started')", str(marker),
        ]
        private = self.base / "Packages" / "App_test" / "LocalCache" / "Local"
        for root_exists in (False, True):
            with self.subTest(root_exists=root_exists):
                if root_exists:
                    self.root.mkdir(parents=True, exist_ok=True)
                result = subprocess.run(
                    [
                        sys.executable, "-B", "-c", PRIVATE_COPY_WRAPPER,
                        str(private), "serve", "--", *command,
                    ],
                    cwd=str(_TOOLS),
                    env=self._env(),
                    capture_output=True,
                    timeout=60.0,
                )
                self.assertNotEqual(result.returncode, 0)
                lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
                self.assertEqual(len(lines), 1, lines)
                self.assertIn("private_state_copy", lines[0])
                self.assertFalse(marker.exists())
                self.assertFalse(self.door_file.exists())
                if root_exists:
                    self.assertEqual(list(self.root.iterdir()), [])

    def _assert_unavailable(self, stderr: bytes) -> None:
        lines = stderr.decode("utf-8", "replace").strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("desktop_door_unavailable"), lines[0])
        self.assertIn("serve", lines[0])
        self.assertIn("logged-on session", lines[0])

    def test_connect_to_a_silent_port_stops_at_the_handshake_limit_with_69(self) -> None:
        silent = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(silent.close)
        silent.bind(("127.0.0.1", 0))
        silent.listen(socket.SOMAXCONN)
        port = int(silent.getsockname()[1])
        self.root.mkdir(parents=True, exist_ok=True)
        self.door_file.write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "key": "ab" * 32}),
            encoding="utf-8",
        )
        limit = 0.5
        result = subprocess.run(
            [sys.executable, "-B", "-c", SHORT_HANDSHAKE_WRAPPER, str(limit), "connect"],
            cwd=str(_TOOLS),
            env=self._env(),
            input=b"",
            capture_output=True,
            timeout=60.0,
        )
        self.assertEqual(result.returncode, 69, result.stderr)
        self._assert_unavailable(result.stderr)

    def test_connect_without_door_stale_door_or_wrong_key_is_unavailable_69(self) -> None:
        missing = self._connect_run(b"")
        self.assertEqual(missing.returncode, 69, missing.stderr)
        self._assert_unavailable(missing.stderr)

        self.root.mkdir(parents=True, exist_ok=True)
        stale_key = "00" * 32
        self.door_file.write_text(
            json.dumps({"host": "127.0.0.1", "port": _free_port(), "key": stale_key}),
            encoding="utf-8",
        )
        stale = self._connect_run(b"")
        self.assertEqual(stale.returncode, 69, stale.stderr)
        self._assert_unavailable(stale.stderr)
        self.assertNotIn(stale_key, stale.stderr.decode("utf-8", "replace"))

        serve = self._serve(self._child("echo_child.py", ECHO_CHILD))
        record = self._wait_door(serve, not_key=stale_key)
        wrong_key = "11" * 32
        self.door_file.write_text(
            json.dumps({"host": "127.0.0.1", "port": record["port"], "key": wrong_key}),
            encoding="utf-8",
        )
        unknown = self._connect_run(b"")
        self.assertEqual(unknown.returncode, 69, unknown.stderr)
        self._assert_unavailable(unknown.stderr)
        text = unknown.stderr.decode("utf-8", "replace")
        self.assertNotIn(wrong_key, text)
        self.assertNotIn(record["key"], text)
        self.assertNotIn(record["key"], missing.stderr.decode("utf-8", "replace"))

    def test_connect_reports_lost_70_when_the_door_ends_before_the_exit_code(self) -> None:
        pid_file = self.base / "child.pid"
        command = self._child("child.py", CHILD_IGNORES_STDIN, str(pid_file))
        serve = self._serve(command)
        self._wait_door(serve)
        connect = self._connect_proc()
        pid = _wait_pid(pid_file)
        self._pids.add(pid)
        serve.kill()
        serve.wait(timeout=15.0)
        self.assertEqual(connect.wait(timeout=30.0), 70)
        lines = connect.stderr.read().decode("utf-8", "replace").strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("desktop_door_lost"), lines[0])

    def test_initialize_through_the_door_matches_the_direct_answer(self) -> None:
        profile = self.base / "profile"
        profile.mkdir()
        keyfile = (self.base / "daemon.key").resolve()
        keyfile.write_text("fixture-key\n", encoding="utf-8")
        argv = [
            "-m", "dayz_mcp", "--client", "--port", "18765", "--keyfile", str(keyfile),
            "--idle-timeout", "2.0", "--no-daemon-autospawn", "--client-platform", "claude",
        ]
        (profile / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "dayz-mcp": {
                            "type": "stdio",
                            "command": str(Path(sys.executable).resolve()),
                            "args": argv,
                            "timeout": 604_800_000,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        client_command = [sys.executable, "-B", *argv]
        request = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "desktop-door-test", "version": "0"},
                    },
                }
            ).encode("utf-8")
            + b"\n"
        )
        env = self._env(USERPROFILE=str(profile))
        direct = subprocess.run(
            client_command,
            cwd=str(_TOOLS),
            env=env,
            input=request,
            capture_output=True,
            timeout=180.0,
        )
        self.assertEqual(direct.returncode, 0, direct.stderr[:600])
        self.assertTrue(
            not self.root.exists() or [p.name for p in self.root.iterdir()] == [],
            "the direct client started a daemon",
        )

        serve = self._serve(client_command, env=env)
        self._wait_door(serve)
        through = self._connect_run(request, env=env, timeout=180.0)
        self.assertEqual(through.returncode, 0, through.stderr[:600])
        direct_answer = json.loads(direct.stdout.splitlines()[0])
        through_answer = json.loads(through.stdout.splitlines()[0])
        self.assertEqual(through_answer["id"], 1)
        self.assertEqual(through_answer["result"], direct_answer["result"])
        self.assertEqual(
            [p.name for p in self.root.iterdir()],
            [DOOR_FILE],
            "a daemon started through the door",
        )
        self.assertEqual(self._stop_serve(serve), 0)


class DesktopDoorListenerBacklogTest(unittest.TestCase):
    @slow_test
    def test_twelve_simultaneous_connections_are_queued_before_any_accept(self) -> None:
        listener = desktop_door._open_listener()
        self.addCleanup(listener.close)
        host, port = listener.address
        count = 12
        barrier = threading.Barrier(count)
        sockets: list[socket.socket] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def close_sockets() -> None:
            with lock:
                for sock in sockets:
                    with contextlib.suppress(OSError):
                        sock.close()

        self.addCleanup(close_sockets)

        def connect() -> None:
            try:
                barrier.wait(timeout=20.0)
                sock = socket.create_connection((host, port), timeout=20.0)
            except BaseException as exc:
                with lock:
                    errors.append(exc)
                return
            with lock:
                sockets.append(sock)

        threads = [threading.Thread(target=connect, daemon=True) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(sockets), count)


class ServiceSessionTest(unittest.TestCase):
    def test_in_service_session_is_true_only_for_session_zero(self) -> None:
        with mock.patch.object(windows_session, "_process_session_id", return_value=0):
            self.assertTrue(windows_session.in_service_session())
        with mock.patch.object(windows_session, "_process_session_id", return_value=1):
            self.assertFalse(windows_session.in_service_session())
        with mock.patch.object(windows_session, "_process_session_id", return_value=None):
            self.assertFalse(windows_session.in_service_session())

    def test_in_service_session_is_false_off_windows_and_when_the_call_fails(self) -> None:
        with mock.patch.object(windows_session.sys, "platform", "linux"):
            self.assertFalse(windows_session.in_service_session())
        with mock.patch("ctypes.WinDLL", side_effect=OSError("boom")):
            self.assertFalse(windows_session.in_service_session())

    def test_the_real_process_session_id_is_readable_on_windows(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows only")
        session = windows_session._process_session_id()
        self.assertIsInstance(session, int)
        self.assertGreaterEqual(session, 0)

    def test_evaluate_prerun_desktop_answers_at_once_in_session_zero(self) -> None:
        gate = mock.Mock()
        with mock.patch.object(
            windows_session, "in_service_session", return_value=True
        ), mock.patch.object(mcp_capture, "run_prerun_desktop_gate", gate):
            started = time.monotonic()
            result = dayz_test_tool.evaluate_prerun_desktop()
            elapsed = time.monotonic() - started
        gate.assert_not_called()
        self.assertEqual(result.error_code, "desktop_service_session")
        self.assertEqual(result.desktop, "no_desktop")
        self.assertEqual(result.waited_s, 0.0)
        self.assertLess(elapsed, 5.0)
        self.assertIn("service", result.remediation)
        self.assertIn("scheduled task", result.remediation)
        self.assertIn("SSH", result.remediation)
        self.assertIn("no desktop", result.remediation)
        self.assertIn("dayz_mcp.desktop_door", result.remediation)

    def test_evaluate_prerun_desktop_keeps_the_gate_when_not_in_session_zero(self) -> None:
        sentinel = mcp_capture.PrerunDesktopResult(
            error_code=None,
            desktop="unlocked",
            mean_brightness=80.0,
            nonblack_ratio=0.9,
            waited_s=0.01,
            remediation="",
        )
        gate = mock.Mock(return_value=sentinel)
        with mock.patch.object(
            windows_session, "in_service_session", return_value=False
        ), mock.patch.object(mcp_capture, "run_prerun_desktop_gate", gate):
            result = dayz_test_tool.evaluate_prerun_desktop()
        self.assertIs(result, sentinel)
        gate.assert_called_once_with()

    @slow_test
    def test_daemon_status_says_no_desktop_only_in_session_zero(self) -> None:
        snapshot = {
            "peers": {
                "server": {"last_poll_age_s": None, "queue_depth": 0, "version": None},
                "client": {"last_poll_age_s": None, "queue_depth": 0, "version": None},
            },
            "results_pending": 0,
        }
        state = SimpleNamespace(
            daemon_generation="generation-a",
            coordination=SimpleNamespace(snapshot_payload=lambda: {"revision": 7}),
            lifecycle=None,
            status_snapshot=lambda: snapshot,
        )
        config = SimpleNamespace(require_version=False, expected_game_version=None)
        with mock.patch.object(
            daemon.windows_session, "in_service_session", return_value=True
        ):
            payload = daemon.make_status_provider(config, state)()
        self.assertIs(payload.get("no_desktop"), True)
        with mock.patch.object(
            daemon.windows_session, "in_service_session", return_value=False
        ):
            payload = daemon.make_status_provider(config, state)()
        self.assertNotIn("no_desktop", payload)


def _ok_desktop() -> mcp_capture.PrerunDesktopResult:
    return mcp_capture.PrerunDesktopResult(
        error_code=None,
        desktop="unlocked",
        mean_brightness=80.0,
        nonblack_ratio=0.9,
        waited_s=0.01,
        remediation="",
    )


def _ok_steam() -> steam_preflight.SteamSessionResult:
    return steam_preflight.SteamSessionResult(
        error_code=None,
        steam_registered_pid=1,
        steam_live_pids=(1,),
        remediation=steam_preflight.REMEDIATION,
    )


class _DoorRuntime(_Runtime):
    """The runtime double, with a daemon status that can say no_desktop."""

    def __init__(self, status: object) -> None:
        super().__init__()
        self.door_status = status

    async def bridge_status_payload(self, **_kwargs: object) -> dict[str, object]:
        self.bridge_calls += 1
        if isinstance(self.door_status, BaseException):
            raise self.door_status
        return self.door_status  # type: ignore[return-value]


class DaemonNoDesktopRefusalTest(unittest.IsolatedAsyncioTestCase):
    @contextlib.contextmanager
    def _patched(self, policy, launch):
        # No server starts here: the wait for its log runs on a fake clock.
        clock = FakeBootClock()
        with mock.patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), mock.patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), mock.patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            new=launch,
        ), mock.patch.object(
            dayz_test_tool, "evaluate_prerun_desktop", return_value=_ok_desktop()
        ), mock.patch.object(
            dayz_test_tool, "evaluate_steam_session", return_value=_ok_steam()
        ), mock.patch.object(
            dayz_test_tool, "_server_boot_clock", side_effect=clock.now
        ), mock.patch.object(
            dayz_test_tool, "_server_boot_sleep", side_effect=clock.sleep
        ):
            yield

    def _launch(self):
        async def launch(_raw_request: bytes, **kwargs: object) -> int:
            await kwargs["execution_started_cb"]()
            kwargs["output_sink"](
                "stdout",
                _terminal(
                    {
                        "cleanup_degraded": False,
                        "error_code": None,
                        "exit_code": 0,
                        "ok": True,
                        "run_id": RUN_ID,
                    }
                ),
            )
            return 0

        return AsyncMock(side_effect=launch)

    def _assert_refusal(self, result: dict[str, object]) -> None:
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "daemon_no_desktop")
        self.assertEqual(result["phase"], "validating")
        self.assertIsNone(result["run_id"])
        remediation = str(result["remediation"])
        self.assertIn("session 0", remediation)
        self.assertIn("no desktop", remediation)
        self.assertIn("idle timeout", remediation)
        self.assertIn("logged-on session", remediation)

    async def test_launch_refused_before_the_build_when_daemon_has_no_desktop(self) -> None:
        policy = _policy()
        launch = self._launch()
        runtime = _DoorRuntime({"no_desktop": True, "ready": {"ready": False}})
        with self._patched(policy, launch):
            result = await dayz_test_tool.execute_dayz_test_run(
                runtime, project="ExampleMod", mode="all", extra_mods=["@DayZ_MCP"]
            )
        launch.assert_not_awaited()
        self._assert_refusal(result)

    async def test_preflight_refused_before_the_build_when_daemon_has_no_desktop(self) -> None:
        policy = _policy()
        launch = self._launch()
        runtime = _DoorRuntime({"no_desktop": True})
        with self._patched(policy, launch):
            result = await dayz_test_tool.execute_dayz_test_run(
                runtime,
                project="ExampleMod",
                mode="all",
                preflight=True,
                extra_mods=["@DayZ_MCP"],
            )
        launch.assert_not_awaited()
        self._assert_refusal(result)
        self.assertEqual(
            result.get("preflight_skipped_checks"),
            ["process_launch", "readiness", "initialization_evidence"],
        )

    @slow_test
    async def test_server_mode_is_not_refused_by_a_daemon_without_desktop(self) -> None:
        policy = _policy()
        launch = self._launch()
        runtime = _DoorRuntime({"no_desktop": True})
        with self._patched(policy, launch):
            result = await dayz_test_tool.execute_dayz_test_run(
                runtime, project="ExampleMod", mode="server", extra_mods=["@DayZ_MCP"]
            )
        launch.assert_awaited_once()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["run_id"], RUN_ID)

    @slow_test
    async def test_unreadable_daemon_status_refuses_nothing(self) -> None:
        policy = _policy()
        launch = self._launch()
        runtime = _DoorRuntime(RuntimeError("status unavailable"))
        with self._patched(policy, launch):
            result = await dayz_test_tool.execute_dayz_test_run(
                runtime, project="ExampleMod", mode="all", extra_mods=["@DayZ_MCP"]
            )
        launch.assert_awaited_once()
        self.assertEqual(result["status"], "succeeded")

    @slow_test
    async def test_daemon_status_without_no_desktop_refuses_nothing(self) -> None:
        policy = _policy()
        launch = self._launch()
        runtime = _DoorRuntime({"no_desktop": False, "ready": {"ready": True}})
        with self._patched(policy, launch):
            result = await dayz_test_tool.execute_dayz_test_run(
                runtime, project="ExampleMod", mode="all", extra_mods=["@DayZ_MCP"]
            )
        launch.assert_awaited_once()
        self.assertEqual(result["status"], "succeeded")

    async def test_shared_runtime_double_reports_no_desktop(self) -> None:
        runtime = _Runtime()
        runtime.bridge_payload = {"no_desktop": True}
        self.assertTrue(await dayz_test_tool._daemon_reports_no_desktop(runtime))


if __name__ == "__main__":
    unittest.main()
