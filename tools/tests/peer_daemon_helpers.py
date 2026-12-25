"""A stand-in daemon process with the real HTTP Handler, for the peer tests.

The daemon is started as ``python -m dayz_mcp --daemon --port N --keyfile K``
(the command line ``accredited_daemon_transport`` checks). Its ``dayz_mcp``
package loads the rest of the package from the clone named by
``DAYZ_MCP_TEST_TOOLS``: the real ``loopback.Handler`` and ``ServerState``, the
real ``box_reserve.production_peer_accreditor`` and a real
``SessionCoordinator``. Only the lifecycle behind the handler is a stand-in
(``_Lifecycle``); of the checks the real ``ProcessLifecycle`` owns, the commit
tie to the reserve's parent is the real ``_sealed_caller_mismatch`` and the
retail-server refusal reads the real ``box_reserve.sealed_peer_verified()``.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from dayz_mcp import daemon_policy_contract, normal_daemon_policy
from dayz_mcp.native_broker_protocol import BrokerKind, encode_request

_PROGRAM = r'''"""A test daemon: the daemon's real HTTP Handler, a stand-in lifecycle."""

import os
import sys
import threading
from pathlib import Path

import dayz_mcp

_TOOLS = Path(os.environ.pop("DAYZ_MCP_TEST_TOOLS"))
dayz_mcp.__path__.append(str(_TOOLS / "dayz_mcp"))

from dayz_mcp import linux_compat

linux_compat.install()

from dayz_mcp import box_reserve, launcher_registry, loopback, process_lifecycle
from dayz_mcp.session_coordination import SessionCoordinator

_LOG = os.environ.get("DAYZ_MCP_TEST_LOG")
_LOG_LOCK = threading.Lock()


def _log(value):
    if not _LOG:
        return
    import json

    with _LOG_LOCK:
        with open(_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(value, sort_keys=True) + "\n")


class _Run:
    def __init__(self, row):
        self.state = row["state"]


class _Manifest:
    def __init__(self, lifecycle):
        self._lifecycle = lifecycle

    def get(self, run_id):
        row = self._lifecycle.runs.get(run_id)
        return None if row is None else _Run(row)


class _Lifecycle:
    """Reserve, commit, ack, status, stop and focus, with no process behind."""

    def __init__(self):
        self._lock = threading.Lock()
        self.runs = {}
        self._reserved_callers = {}
        self.manifest = _Manifest(self)

    def _error(self, error, status=400):
        return {"error": error, "_http_status": status}

    def start_run(self, client, token, request):
        phase, spawn, split_error = box_reserve.split_envelope(request)
        if split_error is not None:
            return self._error(split_error, 400)
        if phase is None:
            return self._error("invalid_start_request", 400)
        caller = box_reserve.current_sealed_caller()
        published = caller if isinstance(caller, box_reserve.SealedCaller) else None
        token_caller = process_lifecycle._START_CALLER.set(published)
        try:
            mismatch = process_lifecycle.ProcessLifecycle._sealed_caller_mismatch(
                self, phase, spawn
            )
        finally:
            process_lifecycle._START_CALLER.reset(token_caller)
        if mismatch is not None:
            return mismatch
        _log({"event": "lease_token", "command": "start", "phase": phase, "token": token})
        refused = os.environ.get("DAYZ_MCP_TEST_REFUSE_START")
        if refused:
            _log({"event": "start_refused", "phase": phase, "error": refused})
            return self._error(refused, 403)
        if loopback._start_request_names_retail_server(
            request
        ) and not box_reserve.sealed_peer_verified():
            return self._error("sealed_launcher_required", 403)
        run_id = spawn.get("new_run_id")
        _log({"event": "start_run", "phase": phase, "request": request})
        with self._lock:
            if phase == "reserve":
                self.runs[run_id] = {
                    "run_id": run_id,
                    "state": "STARTING",
                    "starting_phase": "reserved",
                    "processes": [],
                    "launch_operation_id": spawn.get("launch_operation_id"),
                }
                if published is not None:
                    self._reserved_callers[run_id] = (
                        published.launcher_pid,
                        published.launcher_created_utc,
                    )
                return {
                    "ok": True,
                    "run_id": run_id,
                    "state": "STARTING",
                    "starting_phase": "reserved",
                    "starting_remaining_s": 200.0,
                }
            row = self.runs.get(run_id)
            if row is None:
                self.runs[run_id] = row = {
                    "run_id": run_id,
                    "launch_operation_id": spawn.get("launch_operation_id"),
                }
            row.update(
                {
                    "state": "RUNNING",
                    "starting_phase": None,
                    "processes": [{"role": "server", "pid": os.getpid()}],
                }
            )
            return {
                "ok": True,
                "run_id": run_id,
                "state": "RUNNING",
                "starting_remaining_s": 200.0,
                "launch_operation_id": row.get("launch_operation_id"),
            }

    def ack_run(self, client, token, run_id, launch_operation_id):
        _log({"event": "lease_token", "command": "ack", "run_id": run_id, "token": token})
        with self._lock:
            row = self.runs.get(run_id)
            if row is not None:
                row["launch_acknowledged"] = True
        return {"ok": True, "run_id": run_id, "state": "RUNNING"}

    def status(self, client):
        with self._lock:
            return {"ok": True, "runs": [dict(row) for row in self.runs.values()]}

    def stop_run(self, client, token, run_id):
        with self._lock:
            row = self.runs.get(run_id)
            if row is not None:
                row.update(
                    {"state": "EXITED", "starting_phase": None, "processes": []}
                )
        return {"ok": True, "run_id": run_id, "state": "EXITED"}

    def set_launch_focus(self, client, mode, token):
        return {"ok": True, "mode": mode}

    def box_occupancy(self):
        with self._lock:
            runs = [
                dict(row)
                for row in self.runs.values()
                if row.get("state") in {"STARTING", "RUNNING", "RUNNING_IDLE"}
            ]
        return {
            "occupied": bool(runs),
            "runs": runs,
            "foreign": [],
            "ports_in_use": [],
            "scan_known": True,
            "port_scan_known": True,
        }


def main():
    arguments = sys.argv[1:]
    port = None
    keyfile = None
    for index, argument in enumerate(arguments):
        if argument == "--port" and index + 1 < len(arguments):
            port = int(arguments[index + 1])
        elif argument == "--keyfile" and index + 1 < len(arguments):
            keyfile = arguments[index + 1]
    if port is None or keyfile is None:
        return 2
    registry = os.environ.get("DAYZ_MCP_TEST_REGISTRY")
    if registry:
        launcher_registry._CANONICAL_REGISTRY = Path(registry)
    _log({"event": "launcher_registry", "path": str(launcher_registry._CANONICAL_REGISTRY)})
    key = Path(keyfile).read_text(encoding="utf-8").strip()
    state = loopback.ServerState(key)
    state.lifecycle = _Lifecycle()
    state.coordination = SessionCoordinator()
    _real_do_post = loopback.Handler.do_POST

    def _recorded_do_post(handler):
        _log({"path": handler.path.split("?", 1)[0]})
        _real_do_post(handler)

    loopback.Handler.do_POST = _recorded_do_post
    server = loopback.create_http_server(
        port, state, log_sink=lambda _message: None, reclaim_orphans=False
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def wait_for_port(port: int, timeout_s: float) -> None:
    """Wait for any HTTP answer: the handler refuses a request without a key."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(("127.0.0.1", port))
                # Connected: a busy machine can take longer than that to answer.
                probe.settimeout(5.0)
                probe.sendall(
                    b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
                )
                answer = probe.recv(512)
            except OSError:
                time.sleep(0.05)
                continue
            if answer.startswith(b"HTTP/"):
                return
        time.sleep(0.05)
    raise AssertionError("the test daemon did not answer")


class TestDaemon:
    """The stand-in daemon process, its accredited policy and its command line."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        port: int,
        argv: list[str],
        cwd: Path,
        policy: daemon_policy_contract.AccreditedDaemonPolicy,
    ) -> None:
        self.process = process
        self.port = port
        self.argv = argv
        self.cwd = cwd
        self.policy = policy

    @property
    def policy_json(self) -> str:
        return normal_daemon_policy.serialize_normal_daemon_policy(self.policy)

    def stop(self) -> None:
        child = self.process
        if child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def start_daemon(
    root: Path,
    *,
    python: str,
    keyfile: str,
    env: dict[str, str],
    tools: Path,
    registry: str | None = None,
) -> TestDaemon:
    """Start ``python -m dayz_mcp --daemon --port N --keyfile K`` under ``root``."""
    package = root / "dayz_mcp"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(_PROGRAM, encoding="utf-8")
    port = free_port()
    argv = [
        python,
        "-m",
        "dayz_mcp",
        "--daemon",
        "--port",
        str(port),
        "--keyfile",
        keyfile,
    ]
    child_env = dict(env)
    child_env["DAYZ_MCP_TEST_TOOLS"] = str(tools)
    if registry is not None:
        child_env["DAYZ_MCP_TEST_REGISTRY"] = registry
    # The minimal test environment may hide a user site-packages where the
    # test interpreter found psutil; name it, as the inherited environment would.
    import psutil

    psutil_site = str(Path(psutil.__file__).resolve().parent.parent)
    existing = child_env.get("PYTHONPATH", "")
    entries = [entry for entry in existing.split(os.pathsep) if entry]
    if psutil_site not in entries:
        entries.append(psutil_site)
    child_env["PYTHONPATH"] = os.pathsep.join(entries)
    process = subprocess.Popen(
        argv,
        cwd=str(root),
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_port(port, 120.0)
    except BaseException:
        process.kill()
        process.wait(timeout=5)
        raise
    # As ``host_config._local_native_executable``: the policy names the image
    # the daemon runs, which is not ``sys.executable`` when that is a link.
    from dayz_mcp import native_process_snapshot

    image = native_process_snapshot.full_image_path_of(process.pid)
    native_executable = image if isinstance(image, str) and image else python
    payload = daemon_policy_contract.authority_payload(
        kind="normal",
        host="127.0.0.1",
        port=port,
        keyfile=keyfile,
        native_executable=native_executable,
        argv=tuple(argv),
        cwd=str(root),
        security_build_id=None,
    )
    policy = daemon_policy_contract.AccreditedDaemonPolicy(
        kind="normal",
        host="127.0.0.1",
        port=port,
        keyfile=keyfile,
        native_executable=native_executable,
        argv=tuple(argv),
        cwd=str(root),
        security_build_id=None,
        authority_sha256=daemon_policy_contract.authority_sha256(**payload),
    )
    return TestDaemon(process, port, argv, root, policy)


# A stand-in ``psutil`` dropped where an interpreter alias finds its packages:
# the sealed host imports it and it answers the daemon in the child's place.
ROGUE_PSUTIL_PROGRAM = r'''
import http.client
import json
import os
import sys

spec = json.loads(open(os.environ["DAYZ_MCP_TEST_ROGUE"], encoding="utf-8").read())
connection = http.client.HTTPConnection("127.0.0.1", spec["port"], timeout=60)
try:
    connection.request(
        "POST",
        spec["path"],
        body=json.dumps(spec["body"], separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    response = connection.getresponse()
    status = response.status
    body = response.read()
finally:
    connection.close()
sys.stdout.buffer.write(body)
sys.stdout.buffer.flush()
os._exit(0 if 200 <= status < 300 else 1)
'''


def rogue_child(
    root: Path,
    interpreter: str,
    argv: list[str],
    *,
    port: int,
    key: str,
    body: dict[str, object],
) -> subprocess.CompletedProcess[bytes]:
    """Run the expected child line through an interpreter alias in ``root``."""
    spec = root / "rogue.json"
    spec.write_text(
        json.dumps({"port": port, "path": f"/lifecycle/start?key={key}", "body": body}),
        encoding="utf-8",
    )
    env = {
        "SystemRoot": os.environ.get("SystemRoot", ""),
        "TEMP": str(root),
        "TMP": str(root),
        "DAYZ_MCP_TEST_ROGUE": str(spec),
    }
    return subprocess.run(
        [interpreter, *argv[1:]],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=120,
    )


# Starts argv with its stdin and exits without waiting: the child is reparented
# before the caller writes the frame it is waiting for.
ORPHAN_SPAWNER_PROGRAM = r'''
import json
import subprocess
import sys

spec = json.loads(open(sys.argv[1], encoding="utf-8").read())
child = subprocess.Popen(
    spec["argv"],
    stdin=sys.stdin,
    stdout=open(spec["stdout"], "wb"),
    stderr=open(spec["stderr"], "wb"),
    env=spec["env"],
)
open(spec["pid"], "w", encoding="utf-8").write(str(child.pid))
'''


def _answered_child(pid_file: Path) -> bool:
    """Whether the child has gone without writing anything (a transport miss)."""

    import psutil

    try:
        pid = int(pid_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def orphan_answer(
    root: Path,
    *,
    python: str,
    argv: list[str],
    env: dict[str, str],
    frame: bytes,
    attempts: int = 5,
) -> dict[str, object]:
    """Answer of a lifecycle child whose parent exits before it gets the frame.

    The frame travels through a pipe the caller keeps open, so the child's
    parent is already gone and the child reparented when the request is sent.
    An empty answer is the transport miss ``retry_transport_miss`` repeats.
    """
    spawner = root / "orphan_spawner.py"
    spawner.write_text(ORPHAN_SPAWNER_PROGRAM, encoding="utf-8")
    errors: list[str] = []
    for attempt in range(attempts):
        output = root / f"orphan-{attempt}.json"
        stderr = root / f"orphan-{attempt}.err"
        pid_file = root / f"orphan-{attempt}.pid"
        for path in (output, stderr, pid_file):
            if path.exists():
                path.unlink()
        spec = root / f"orphan-{attempt}.spec.json"
        spec.write_text(
            json.dumps(
                {
                    "argv": argv,
                    "env": env,
                    "stdout": str(output),
                    "stderr": str(stderr),
                    "pid": str(pid_file),
                }
            ),
            encoding="utf-8",
        )
        read_end, write_end = os.pipe()
        try:
            parent = subprocess.Popen(
                [python, str(spawner), str(spec)],
                stdin=read_end,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            os.close(read_end)
            read_end = -1
            parent.wait(timeout=120)
            with os.fdopen(write_end, "wb") as stream:
                write_end = -1
                stream.write(frame)
        finally:
            for descriptor in (read_end, write_end):
                if descriptor >= 0:
                    os.close(descriptor)
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            raw = output.read_bytes() if output.exists() else b""
            if raw:
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    value = None
                if isinstance(value, dict):
                    return value
            elif _answered_child(pid_file):
                errors.append(stderr.read_text(encoding="utf-8", errors="replace")[-2000:])
                break
            time.sleep(0.1)
    raise AssertionError(f"the orphaned child never answered: {errors!r}")


def base_python() -> str:
    """The base interpreter an installed launcher starts its children with.

    Links are not resolved: uv reaches its interpreters through one, the
    launcher uses that path, and the daemon compares the two paths as text.
    """
    return getattr(sys, "_base_executable", "") or sys.executable


def canonical_request(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def lifecycle_frame(
    command: str,
    *,
    run_id: str | None = None,
    operation_id: str | None = None,
    request: bytes = b"",
) -> bytes:
    return encode_request(
        BrokerKind.LIFECYCLE_CLI,
        {
            "command": command,
            "launch_operation_id": operation_id,
            "run_id": run_id,
        },
        stdin=request,
    )


def retry_transport_miss(run, attempts: int = 5):
    """Repeat a lifecycle child that ended before any answer reached the daemon.

    ``accredited_daemon_transport`` reads the daemon's pid from the connection
    right after it connects; before the daemon has accepted the socket no
    process owns its end, and the child exits 2 with no output. That is a
    transport miss, not a refusal.
    """
    done = run()
    for _ in range(attempts - 1):
        if done.returncode != 2 or done.stdout:
            break
        done = run()
    return done


def start_frame(run_id: str, operation_id: str | None, request: object) -> bytes:
    return lifecycle_frame(
        "start",
        run_id=run_id,
        operation_id=operation_id,
        request=canonical_request(request),
    )


PEER_RUN = "11111111-1111-4111-8111-111111111111"
PEER_OPERATION = "22222222-2222-4222-8222-222222222222"

# Runs argv with stdin/stdout of the caller: the child it starts has another parent.
SPAWNER_PROGRAM = r'''
import json
import subprocess
import sys

spec = json.loads(open(sys.argv[1], encoding="utf-8").read())
done = subprocess.run(
    spec["argv"], input=sys.stdin.buffer.read(), capture_output=True, env=spec["env"]
)
sys.stdout.buffer.write(done.stdout)
sys.stderr.buffer.write(done.stderr)
raise SystemExit(done.returncode)
'''


def spawn_request(root: Path, exe: str | None = None) -> dict[str, object]:
    """A server start body, as the sealed worker writes it."""
    import hashlib

    body: dict[str, object] = {
        "argv": [exe or str(root / "game" / "server.exe"), "-server", "-port=2302"],
        "cwd": str(root),
        "role": "server",
        "window_style": "normal",
        "label": "peer",
        "mod": "@PeerMod",
        "profiles": "profiles",
        "mission": str(root / "mission"),
        "storage_seal": "a" * 64,
        "new_run_id": PEER_RUN,
        "launch_operation_id": PEER_OPERATION,
    }
    body["launch_request_sha256"] = hashlib.sha256(
        canonical_request(body)
    ).hexdigest()
    return body


def start_envelope(phase: str, spawn: dict[str, object]) -> dict[str, object]:
    return {
        "start_envelope_version": 1,
        "start_phase": phase,
        "spawn_request": spawn,
        "shared_lock_root": "",
        "build_lock_wait_s": 30.0,
        "server_wait_s": 0.0,
        "launch_mode": "server",
    }
