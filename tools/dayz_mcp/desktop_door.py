"""A door to the desktop of the logged-on session of this user (issue #578).

An SSH logon, a service and a scheduled task get Windows session 0, which has
no desktop. ``serve`` runs in the logged-on session and starts the one stdio
command it was given there; ``connect`` runs where there is no desktop, reaches
that door over loopback and copies its own stdin, stdout and stderr to the
child, byte for byte.

    python -m dayz_mcp.desktop_door serve -- <client command>
    python -m dayz_mcp.desktop_door connect

The daemon, the client and their protocol are not part of this.
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from multiprocessing.connection import (
    Client,
    Listener,
    answer_challenge,
    deliver_challenge,
)
from pathlib import Path
from typing import Any

from dayz_mcp import mcp_supervisor
from dayz_mcp.runtime_state import (
    ATOMIC_REPLACE_RETRY_INITIAL_S,
    ATOMIC_REPLACE_RETRY_MAX_S,
    ATOMIC_REPLACE_RETRY_S,
    ATOMIC_REPLACE_RETRY_WINERRORS,
    RuntimePaths,
)

DOOR_FILE = "desktop-door.json"
HOST = "127.0.0.1"
KEY_BYTES = 32
READ_CHUNK_BYTES = 64 * 1024
# How often serve and its accept thread look at the stop flag.
SERVE_POLL_S = 0.2
# Both ends run on the same machine and answer at once; 30 s is far above
# what a loaded machine needs.
HANDSHAKE_TIMEOUT_S = 30.0
# The supervisor spends up to RETIRE_TIMEOUT_S retiring its worker
# (Supervisor._retire); the door waits one more grace before ending the child's tree.
CHILD_RETIRE_WAIT_S = (
    mcp_supervisor.RETIRE_TIMEOUT_S + mcp_supervisor.STDIN_CLOSE_GRACE_S
)
# Worst case of _end_child: that wait, its own terminate_tree and the final wait.
CHILD_END_WAIT_S = (
    CHILD_RETIRE_WAIT_S
    + mcp_supervisor.TERMINATE_TREE_TIMEOUT_S
    + mcp_supervisor.STDIN_CLOSE_GRACE_S
)
# serve waits for every session to finish: the whole _end_child plus one grace.
SERVE_STOP_WAIT_S = CHILD_END_WAIT_S + mcp_supervisor.STDIN_CLOSE_GRACE_S

# Exit codes of connect (sysexits) and of a refused serve.
EXIT_USAGE = 2
EXIT_UNAVAILABLE = 69
EXIT_LOST = 70

# First byte of every frame: the channel the rest of the frame belongs to.
CHANNEL_INPUT = 1
CHANNEL_OUTPUT = 2
CHANNEL_ERRORS = 3
CHANNEL_END = 4

USAGE = (
    "usage: python -m dayz_mcp.desktop_door serve -- <client command>\n"
    "       python -m dayz_mcp.desktop_door connect"
)
REFUSAL_NO_DESKTOP = (
    "no_desktop: this process runs in Windows session 0, where there is no "
    "desktop; start \"python -m dayz_mcp.desktop_door serve -- <client command>\" "
    "in the logged-on session of this user (an interactive logon, or a scheduled "
    "task at logon) and reach it from here with desktop_door connect"
)
REFUSAL_PRIVATE_STATE_COPY = (
    "private_state_copy: a new file of this process's %LOCALAPPDATA% lands in an "
    "app's private copy, where the other side never finds desktop-door.json; run "
    "desktop_door serve from a normal shell outside the app"
)
REFUSAL_STATE_COPY_UNVERIFIABLE = (
    "private_state_copy_unverifiable: desktop_door could not verify where a new "
    "file of this process's %LOCALAPPDATA% lands, so it cannot rule out an app's "
    "private copy; run desktop_door serve from a normal shell outside the app"
)
UNAVAILABLE_LINE = (
    "desktop_door_unavailable: no desktop door answered for this user; start "
    "\"python -m dayz_mcp.desktop_door serve -- <client command>\" in the "
    "logged-on session of this user and retry"
)
LOST_LINE = (
    "desktop_door_lost: the desktop door connection ended before the command "
    "reported its exit code"
)


def _stderr_line(text: str) -> None:
    """One diagnostic line; a pythonw process has no sys.stderr at all."""
    stream = sys.stderr
    if stream is not None:
        try:
            stream.write(text + "\n")
            stream.flush()
            return
        except Exception:
            pass
    try:
        os.write(2, (text + "\n").encode("utf-8"))
    except OSError:
        pass


def _close_quietly(target: Any) -> None:
    if target is None:
        return
    try:
        target.close()
    except Exception:
        pass


class _HandshakeWire:
    """The two calls the challenge makes, under one deadline for all of it.

    The thread that reads is the one that gives up: on Windows a shutdown does
    not wake a read that is already blocked, and a close from another thread can
    hit a handle Windows has already given to the next connection.

    Frames are those of multiprocessing.connection.Connection: a signed 4-byte
    big-endian length and the message, read to the exact size so the bytes the
    session sends next stay in the socket for Connection.
    """

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def _arm(self) -> None:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("handshake deadline")
        self._sock.settimeout(left)

    def send_bytes(self, data: bytes) -> None:
        self._arm()
        self._sock.sendall(struct.pack("!i", len(data)) + data)

    def recv_bytes(self, maxlength: int) -> bytes:
        (size,) = struct.unpack("!i", self._exactly(4))
        if not 0 <= size <= maxlength:
            raise OSError("bad message length")
        return self._exactly(size)

    def _exactly(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            self._arm()
            chunk = self._sock.recv(size - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data


def _authenticate(conn: Any, key: bytes, first: Any, second: Any) -> bool:
    """Whether the peer answered both challenges before the deadline."""
    sock = None
    try:
        sock = socket.socket(fileno=conn.fileno())
        wire: Any = _HandshakeWire(sock, time.monotonic() + HANDSHAKE_TIMEOUT_S)
        first(wire, key)
        second(wire, key)
        sock.settimeout(None)
        return True
    except Exception:
        return False
    finally:
        if sock is not None:
            sock.detach()


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _open_listener() -> Listener:
    # No authkey here: accept() would then authenticate before it returns, and
    # one silent peer would keep every other connection out. The default
    # backlog of 1 refuses simultaneous connections; let the system queue them.
    return Listener((HOST, 0), backlog=socket.SOMAXCONN)


def _state_private_copy(root: Path, app_virtualization: Any) -> Path | None:
    """Where a new file of ``root`` really lands, when that is not ``root``.

    Its own answer is not enough in two cases: a root that does not exist yet
    answers the same folder, and so does one that exists only in the private
    copy, because it already resolves there. So the closest folder above it that
    exists is asked too.
    """
    location = app_virtualization.private_copy_location(root)
    if location is not None:
        return location
    ancestor = root.parent
    while not ancestor.is_dir():
        if ancestor.parent == ancestor:
            if os.name != "nt":
                return None
            raise app_virtualization.PrivateCopyCheckError(
                f"no existing ancestor directory for {root}"
            )
        ancestor = ancestor.parent
    return app_virtualization.private_copy_location(ancestor)


def _remove_record_if_own(path: Path, key: bytes) -> None:
    """Remove the record only when it still names this door's key."""
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(current, dict) or current.get("key") != key.hex():
        return
    _unlink_quietly(path)


def _publish(staging: Path, record_path: Path) -> None:
    """Replace the record, retrying while another handle keeps it open."""
    deadline: float | None = None
    backoff = ATOMIC_REPLACE_RETRY_INITIAL_S
    while True:
        try:
            os.replace(staging, record_path)
            return
        except PermissionError as error:
            winerror = getattr(error, "winerror", None)
            if winerror not in ATOMIC_REPLACE_RETRY_WINERRORS:
                raise
            now = time.monotonic()
            if deadline is None:
                deadline = now + ATOMIC_REPLACE_RETRY_S
            if now >= deadline:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(backoff, remaining))
            backoff = min(backoff * 2, ATOMIC_REPLACE_RETRY_MAX_S)


class _Session:
    """One authenticated connection and the one child it started."""

    def __init__(self, conn: Any, command: list[str]) -> None:
        self.conn = conn
        self.command = list(command)
        self._send_lock = threading.Lock()
        self._ended = False
        self._send_failed = False
        self._finished = threading.Event()
        self._input: queue.SimpleQueue = queue.SimpleQueue()
        self._stdin_done = threading.Event()

    def close_connection(self) -> None:
        _close_quietly(self.conn)

    def wait_finished(self, timeout: float) -> None:
        self._finished.wait(timeout)

    def run(self) -> None:
        try:
            self._run()
        finally:
            # A send in flight must finish before the handle can be reused by
            # the next connection; a send that never returns is woken by the close.
            acquired = self._send_lock.acquire(
                timeout=mcp_supervisor.STDIN_CLOSE_GRACE_S
            )
            try:
                self._ended = True
                _close_quietly(self.conn)
            finally:
                if acquired:
                    self._send_lock.release()
            self._finished.set()

    def _run(self) -> None:
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            child = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
        except (OSError, ValueError):
            # Nothing to relay: the peer sees the connection end, not an exit code.
            return
        readers = [
            threading.Thread(
                target=self._read_output,
                args=(child.stdout, CHANNEL_OUTPUT),
                name="desktop-door-output",
                daemon=True,
            ),
            threading.Thread(
                target=self._read_output,
                args=(child.stderr, CHANNEL_ERRORS),
                name="desktop-door-errors",
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()
        threading.Thread(
            target=self._await_child,
            args=(child, readers),
            name="desktop-door-child",
            daemon=True,
        ).start()
        # stdin has its own thread: a write into a full pipe must not keep
        # this thread from seeing the peer leave or serve stopping.
        threading.Thread(
            target=self._write_input,
            args=(child.stdin,),
            name="desktop-door-input",
            daemon=True,
        ).start()
        if self._pump_input():
            self._end_child(child)

    def _pump_input(self) -> bool:
        """Queue input frames for the child's thread. True when the peer is gone."""
        while True:
            try:
                frame = self.conn.recv_bytes()
            except Exception:
                self._input.put(None)
                return True
            if not frame or frame[0] != CHANNEL_INPUT:
                self._input.put(None)
                return True
            data = frame[1:]
            if not data:
                # An input frame without data is the end of the input.
                self._input.put(None)
                continue
            if not self._stdin_done.is_set():
                self._input.put(data)

    def _write_input(self, stdin: Any) -> None:
        """The only owner of the child's stdin: drain the queue, then close it."""
        try:
            while True:
                data = self._input.get()
                if data is None:
                    break
                try:
                    stdin.write(data)
                    stdin.flush()
                except (OSError, ValueError):
                    # The child closed its input; its output still flows.
                    break
        finally:
            self._stdin_done.set()
            _close_quietly(stdin)

    def _read_output(self, stream: Any, channel: int) -> None:
        try:
            fd = stream.fileno()
            while True:
                chunk = os.read(fd, READ_CHUNK_BYTES)
                if not chunk:
                    return
                if not self._send_frame(channel, chunk):
                    # The peer left: keep draining so the child is not held on a full pipe.
                    if self._ended:
                        return
        except (OSError, ValueError):
            return

    def _send_frame(self, channel: int, data: bytes) -> bool:
        with self._send_lock:
            if self._ended or self._send_failed:
                return False
            try:
                self.conn.send_bytes(bytes((channel,)) + data)
            except Exception:
                self._send_failed = True
                return False
            return True

    def _await_child(self, child: Any, readers: list[threading.Thread]) -> None:
        try:
            exit_code = child.wait()
        except Exception:
            return
        # A process the child left behind can hold its pipes open for ever.
        # The readers get the stdin-close grace and no more, then the exit
        # code goes out without the bytes that never came.
        deadline = time.monotonic() + mcp_supervisor.STDIN_CLOSE_GRACE_S
        for reader in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        for reader, stream in zip(readers, (child.stdout, child.stderr)):
            if not reader.is_alive():
                _close_quietly(stream)
        self._send_end(exit_code)

    def _send_end(self, exit_code: Any) -> None:
        try:
            payload = str(int(exit_code)).encode("ascii")
        except (TypeError, ValueError):
            payload = b"1"
        with self._send_lock:
            if self._ended:
                return
            self._ended = True
            if self._send_failed:
                return
            try:
                self.conn.send_bytes(bytes((CHANNEL_END,)) + payload)
            except Exception:
                pass

    def _end_child(self, child: Any) -> None:
        """The peer left: the input thread closes the child's stdin once it
        has drained what the peer sent, then wait for the supervisor's own
        retirement before ending the child and what it started."""
        try:
            child.wait(timeout=CHILD_RETIRE_WAIT_S)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            return
        mcp_supervisor.terminate_tree(child, log=_stderr_line)
        try:
            child.wait(timeout=mcp_supervisor.STDIN_CLOSE_GRACE_S)
        except Exception:
            pass


def _handle_connection(
    conn: Any,
    command: list[str],
    key: bytes,
    stop: threading.Event,
    sessions: set[_Session],
    sessions_lock: threading.Lock,
) -> None:
    if not _authenticate(conn, key, deliver_challenge, answer_challenge):
        _close_quietly(conn)
        return
    session = _Session(conn, command)
    with sessions_lock:
        if stop.is_set():
            _close_quietly(conn)
            return
        sessions.add(session)
    try:
        session.run()
    finally:
        with sessions_lock:
            sessions.discard(session)


def _serve(command: list[str]) -> int:
    from dayz_mcp import app_virtualization, host_config, windows_session

    if windows_session.in_service_session():
        _stderr_line(REFUSAL_NO_DESKTOP)
        return EXIT_UNAVAILABLE
    root = RuntimePaths.from_env().root
    try:
        private_copy = _state_private_copy(root, app_virtualization)
    except app_virtualization.PrivateCopyCheckError:
        _stderr_line(REFUSAL_STATE_COPY_UNVERIFIABLE)
        return EXIT_UNAVAILABLE
    if private_copy is not None:
        _stderr_line(REFUSAL_PRIVATE_STATE_COPY)
        return EXIT_UNAVAILABLE

    key = secrets.token_bytes(KEY_BYTES)
    listener = _open_listener()
    record_path = root / DOOR_FILE
    staging = root / f"{DOOR_FILE}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        port = int(listener.address[1])
        root.mkdir(parents=True, exist_ok=True)
        record = json.dumps(
            {"host": HOST, "port": port, "key": key.hex()}, sort_keys=True
        ).encode("utf-8")
        host_config._write_private(staging, record)
        _publish(staging, record_path)
    except Exception:
        _unlink_quietly(staging)
        _close_quietly(listener)
        raise

    stop = threading.Event()

    def _request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, _request_stop)
        except (ValueError, OSError):
            pass

    sessions: set[_Session] = set()
    sessions_lock = threading.Lock()

    def _accept() -> None:
        # A blocking accept on Windows does not see Ctrl+C: it runs here and
        # the main thread waits on the stop flag.
        while not stop.is_set():
            try:
                conn = listener.accept()
            except Exception:
                if stop.wait(SERVE_POLL_S):
                    return
                continue
            threading.Thread(
                target=_handle_connection,
                args=(conn, command, key, stop, sessions, sessions_lock),
                name="desktop-door-connection",
                daemon=True,
            ).start()

    threading.Thread(target=_accept, name="desktop-door-accept", daemon=True).start()
    try:
        while not stop.is_set():
            time.sleep(SERVE_POLL_S)
    except KeyboardInterrupt:
        stop.set()
    finally:
        stop.set()
        _close_quietly(listener)
        with sessions_lock:
            active = list(sessions)
        for session in active:
            session.close_connection()
        deadline = time.monotonic() + SERVE_STOP_WAIT_S
        for session in active:
            session.wait_finished(max(0.0, deadline - time.monotonic()))
        _remove_record_if_own(record_path, key)
    return 0


def _write_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _pump_stdin(conn: Any) -> None:
    try:
        while True:
            chunk = os.read(0, READ_CHUNK_BYTES)
            if not chunk:
                break
            conn.send_bytes(bytes((CHANNEL_INPUT,)) + chunk)
        conn.send_bytes(bytes((CHANNEL_INPUT,)))
    except Exception:
        return


def _unavailable() -> int:
    _stderr_line(UNAVAILABLE_LINE)
    return EXIT_UNAVAILABLE


def _connect() -> int:
    try:
        record = json.loads(
            (RuntimePaths.from_env().root / DOOR_FILE).read_text(encoding="utf-8")
        )
        host = record["host"]
        port = int(record["port"])
        key = bytes.fromhex(record["key"])
    except Exception:
        return _unavailable()
    if host != HOST or not 0 < port < 65536 or len(key) != KEY_BYTES:
        return _unavailable()
    try:
        conn = Client((host, port))
    except Exception:
        return _unavailable()
    if not _authenticate(conn, key, answer_challenge, deliver_challenge):
        _close_quietly(conn)
        return _unavailable()

    exit_code: int | None = None
    threading.Thread(
        target=_pump_stdin, args=(conn,), name="desktop-door-stdin", daemon=True
    ).start()
    try:
        while True:
            frame = conn.recv_bytes()
            if not frame:
                break
            channel = frame[0]
            data = frame[1:]
            if channel == CHANNEL_OUTPUT:
                _write_fd(1, data)
            elif channel == CHANNEL_ERRORS:
                _write_fd(2, data)
            elif channel == CHANNEL_END:
                try:
                    exit_code = int(data.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    exit_code = None
                break
    except Exception:
        pass
    _close_quietly(conn)
    if exit_code is None:
        _stderr_line(LOST_LINE)
        return EXIT_LOST
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "serve":
        rest = args[1:]
        command = rest[1:] if rest[:1] == ["--"] else []
        if not command:
            _stderr_line(USAGE)
            return EXIT_USAGE
        try:
            return _serve(command)
        except Exception as exc:
            _stderr_line(f"desktop_door_serve_failed: {type(exc).__name__}")
            return EXIT_UNAVAILABLE
    if args == ["connect"]:
        return _connect()
    _stderr_line(USAGE)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
