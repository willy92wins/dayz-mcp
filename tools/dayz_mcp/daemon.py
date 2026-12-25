"""Standalone broker daemon: the single owner of 127.0.0.1:<port>.

The daemon decouples the loopback from any one Cowork session so that MANY
sessions (each a ``--client`` MCP server) can drive ONE DayZ game at once. It
owns the ServerState, the version gate, the exec chokepoint, the exclusive
loopback-port bind, and the idle self-shutdown. It is spawned DETACHED by the first session and
is meant to OUTLIVE that session.

Lifecycle (deliberately different from the embedded server.py):
- NO parent-death watchdog — the daemon must survive its spawner. Reaping is by
  idle self-shutdown only (no game polling AND no client requests for T seconds).
- Discovery is health-probe based: if a healthy daemon already owns the port, a
  freshly spawned daemon exits 0 (lost the race); the client connects to the winner.
- Reclaim is health-gated (orphan_guard.try_reclaim_unresponsive_listener): a
  healthy holder is never killed; only an unresponsive dayz_mcp orphan is.
"""
from __future__ import annotations

import math
import codecs
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Callable

from dayz_mcp import core, input_activity, launch_focus, orphan_guard, stuck_box, wmi_host
from dayz_mcp.daemon_contract import build_daemon_argv, daemon_runtime_cwd
from dayz_mcp.identity_migration import (
    RunsBackupGateError,
    capture_launch_ancestor_identity,
    daemon_startup_election,
    ensure_runs_v1_backup,
)
from dayz_mcp.loopback import (
    ServerState,
    _is_address_in_use,
    create_http_server,
    live_profile_from_env,
    read_key,
)
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    CoordinationSnapshotStore,
    JsonlAuditWriter,
    LifecycleRecoveryFaultStore,
    RuntimePaths,
    recover_coordination_startup,
)
from dayz_mcp.idle_warden import (
    IDLE_WARDEN_SETTINGS_NAME,
    install_idle_warden,
)
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    attach_peer_process_fields,
    restart_debt_pairs,
)
from dayz_mcp.install_layout import installed_venv_root
from dayz_mcp.native_process_guard import NativeProcessGuard
from dayz_mcp.session_coordination import CleanupDisposition, SessionCoordinator
from dayz_mcp import windows_session

# Windows process-creation flags for a windowless, session-surviving child.
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# How often the daemon retires runs whose processes are all confirmed dead, so a
# crashed DayZ never permanently blocks the box (latency of auto-heal, not correctness).
REAP_INTERVAL_S = 30.0
def _stuck_candidates_probe() -> dict[str, object]:
    """The stuck detector's own process scan (candidate image patterns)."""
    entries = orphan_guard._snapshot_all_process_entries()
    if entries is None:
        return {"known": False, "processes": []}
    return {"known": True, "processes": stuck_box.stuck_candidate_rows(entries)}


def _stuck_children_probe() -> dict[str, object]:
    """The stuck detector's own CrashReporter* child scan with parent pid."""
    entries = orphan_guard._snapshot_all_process_entries_with_parent()
    if entries is None:
        return {"known": False, "processes": []}
    return {
        "known": True,
        "processes": stuck_box.crash_reporter_child_rows(entries),
    }


def _box_name_probes() -> dict[str, object]:
    """Name-based box probes for the lifecycle.

    Admission, stop and reap keep the exact image names of main.  The stuck
    detector needs DayZServer*_x64.exe (retail/QA builds) and CrashReporter*.exe,
    so it gets its own separate probes.
    """
    # fb-20260904-114520-6927: a dedicated server that has not bound its port
    # yet is only visible by name, so the name probe lists it too.
    diag_probe=lambda: orphan_guard.snapshot_processes_by_name(
        # Off Windows the dedicated server is the native DayZServer binary.
        ["DayZDiag_x64.exe", "DayZServer_x64.exe", *(() if os.name == "nt" else ("DayZServer",))]
    )
    child_probe=lambda: orphan_guard.snapshot_processes_with_parent(
        ["CrashReporter.exe"]
    )
    return {
        "diag_probe": diag_probe,
        "child_probe": child_probe,
        "stuck_probe": _stuck_candidates_probe,
        "stuck_child_probe": _stuck_children_probe,
    }


DAEMON_STARTUP_CONTENDED = 75
# fb-20260823-040320-8575: the interpreter is not <tools>/.venv-mcp/Scripts/
# python.exe. 78 is EX_CONFIG in sysexits.h, as 75 above is EX_TEMPFAIL. The
# ticket expected 91, but 91 (and 92) are exit codes the startup-deadlock test
# fixtures use for a simulated crash (and a lost election), so a real startup
# failure must not share them.
DAEMON_PYTHON_NOT_APPROVED = 78
MIGRATION_CANDIDATE_DRAIN_S = 30.0
STATUS_ACTIVATION_TIMEOUT_S = 5.0
STARTUP_BUDGET_MARGIN_S = 2.0
DAEMON_STARTUP_BUDGET_S = 40.0
MAX_DAEMON_STARTUP_BUDGET_S = 3600.0


def cleanup_begin(
    state: ServerState,
    lifecycle: ProcessLifecycle | None,
    session_id: str,
    lease_id: str,
    reason: str,
    vehicle_active: bool,
) -> dict[str, object] | CleanupDisposition:
    result = state.cleanup_owner(session_id, lease_id, reason, vehicle_active)
    if lifecycle is None:
        return result
    try:
        disposition = lifecycle.begin_release_owner(session_id, lease_id)
    except Exception:
        degraded = result.get("cleanup_degraded", [])
        if not isinstance(degraded, list):
            degraded = []
        result["cleanup_degraded"] = list(
            dict.fromkeys([*degraded, "run_manifest_failed"])
        )
        result.update(
            {
                "terminal_safe": False,
                "error": "run_manifest_failed",
            }
        )
        terminal = threading.Event()
        terminal.set()
        return CleanupDisposition(True, terminal, result)
    for key, value in result.items():
        disposition.terminal_result.setdefault(key, value)
    return disposition


def _lifecycle_bridge_probe(state: object) -> Callable[[], dict] | None:
    """The look of the lifecycle at the bridge: ServerState.status_snapshot,
    leaving a lease that has ended to the next request.

    The lifecycle looks with its own lock taken (_client_peer_row), and a
    snapshot first gives up the commands whose time is up, closing each with
    the coordinator. Over a lease that has ended that would begin its cleanup,
    which needs the lock of the lifecycle (inbox 7edc).
    """
    snapshot = getattr(state, "status_snapshot", None)
    if not callable(snapshot):
        return None

    def look() -> dict:
        return snapshot(expire=False)

    return look


def idle_hold_probe(
    state: ServerState | None,
    lifecycle: ProcessLifecycle | None,
    session_id: str,
    lease_id: str,
    window_s: float,
) -> bool:
    if (
        state is None
        or lifecycle is None
        or not isinstance(session_id, str)
        or not session_id
        or not isinstance(lease_id, str)
        or not lease_id
        or isinstance(window_s, bool)
        or not isinstance(window_s, (int, float))
        or not math.isfinite(float(window_s))
        or float(window_s) < 0.0
    ):
        return False
    try:
        manifest = getattr(lifecycle, "manifest", None)
        has_bound = getattr(state, "run_has_bound_binding", None)
        human_fn = getattr(lifecycle, "human_input_at", None)
        uncertain_fn = getattr(lifecycle, "uncertain_input_at", None)
        signal_fn = getattr(lifecycle, "input_signal_good_since", None)
        if (
            manifest is None
            or not callable(has_bound)
            or not callable(human_fn)
            or not callable(uncertain_fn)
            or not callable(signal_fn)
        ):
            return False
        catalog = list(manifest.list_runs())
        if not catalog:
            return True
        for run in catalog:
            if (
                getattr(run, "owner_session_id", None) == session_id
                and getattr(run, "owner_lease_id", None) == lease_id
                and getattr(run, "state", None) in {"STARTING", "STOPPING", "UNRECONCILED"}
            ):
                return False
        owned: list[str] = []
        for run in catalog:
            if (
                getattr(run, "owner_session_id", None) == session_id
                and getattr(run, "owner_lease_id", None) == lease_id
                and getattr(run, "state", None) == "RUNNING"
            ):
                run_id = getattr(run, "run_id", None)
                if not isinstance(run_id, str) or not run_id:
                    return False
                owned.append(run_id)
        if not owned:
            # EXITED rows are not this lease's work. A live row on another
            # lease, another session, or an ownerless idle run still holds
            # the box, so this lease is not work-idle.
            live = {"RUNNING", "RUNNING_IDLE", "STARTING", "STOPPING", "UNRECONCILED"}
            if any(getattr(run, "state", None) in live for run in catalog):
                return False
            return True
        for run_id in owned:
            if has_bound(run_id) is not True:
                return False
        now = time.time()
        window = float(window_s)
        # Missing stamps prove nothing while input is not observed: the signal
        # must have been good, without a gap, for the whole window (the use
        # projection reads an absent or stale signal as unknown).
        good_since = signal_fn(now)
        if (
            good_since is None
            or isinstance(good_since, bool)
            or not isinstance(good_since, (int, float))
            or not math.isfinite(float(good_since))
            or now - float(good_since) < window
        ):
            return False
        for run_id in owned:
            for stamp in (human_fn(run_id), uncertain_fn(run_id)):
                if stamp is None:
                    continue
                if (
                    isinstance(stamp, bool)
                    or not isinstance(stamp, (int, float))
                    or not math.isfinite(float(stamp))
                ):
                    return False
                if now - float(stamp) < window:
                    return False
        return True
    except Exception:
        return False


def recover_unacknowledged_before_listen(
    lifecycle: ProcessLifecycle,
    manifest: RunManifestStore,
    *,
    deadline: float,
    on_pending: Callable[[object, str], object] | None = None,
) -> list[str]:
    recovered: list[str] = []
    for run in manifest.list_runs():
        if (
            getattr(run, "launch_operation_id", None) is None
            or getattr(run, "launch_acknowledged", True) is not False
            or getattr(run, "state", "EXITED") in {"EXITED", "STARTING"}
        ):
            continue
        session_id = getattr(run, "owner_session_id", None)
        lease_id = getattr(run, "owner_lease_id", None)
        if not isinstance(session_id, str) or not isinstance(lease_id, str):
            if on_pending is not None:
                on_pending(run, "identity_ambiguous")
            continue
        disposition = lifecycle.begin_release_owner(session_id, lease_id)
        remaining = max(0.0, float(deadline) - time.monotonic())
        if not disposition.terminal_event.wait(remaining):
            if on_pending is not None:
                on_pending(run, "cleanup_failed")
            continue
        if disposition.terminal_result.get("terminal_safe") is True:
            released = disposition.terminal_result.get("runs_released", [])
            if isinstance(released, list):
                recovered.extend(str(item) for item in released)
        elif on_pending is not None:
            on_pending(
                run,
                str(disposition.terminal_result.get("error", "cleanup_failed")),
            )
    return sorted(set(recovered))


def validated_startup_budget_s(value: float | None = None) -> float:
    budget = DAEMON_STARTUP_BUDGET_S if value is None else float(value)
    if (
        not math.isfinite(budget)
        or budget <= 0.0
        or budget > MAX_DAEMON_STARTUP_BUDGET_S
    ):
        raise ValueError("invalid_daemon_startup_budget")
    required = (
        MIGRATION_CANDIDATE_DRAIN_S
        + STATUS_ACTIVATION_TIMEOUT_S
        + STARTUP_BUDGET_MARGIN_S
    )
    if value is None and budget <= required:
        raise RuntimeError("daemon_startup_budget_too_small")
    return budget


def _launch_focus_fns() -> launch_focus.FocusFns | None:
    if os.name != "nt":
        return None
    try:
        return launch_focus.real_win32()
    except (AttributeError, OSError):
        return None


def _noop(_message: str) -> None:
    return


# Codecs that begin each text they encode with a byte order mark: a line encoded on its own would carry one.
_CODECS_WITH_A_BOM = frozenset({"utf-8-sig", "utf-16", "utf-32"})

# On Linux a pipe holds pages, and a write that does not fit in what is left of the last one starts another: a page
# a write leaves half full is room no later write of its own uses. FIONREAD says how many bytes a FIFO holds, and the
# page is the one of the system. Elsewhere there is no such page to complete: a pipe is a stream of bytes, and two
# writes take the room of one.
fcntl = None  # type: ignore[assignment]
_FIONREAD: int | None = None
_PIPE_PAGE = 0
if sys.platform.startswith("linux"):
    try:
        import fcntl
        import termios

        _FIONREAD = int(termios.FIONREAD)
        _PIPE_PAGE = int(os.sysconf("SC_PAGESIZE"))
    except (ImportError, AttributeError, TypeError, ValueError, OSError):  # no FIONREAD, or no page size
        _FIONREAD = None
        _PIPE_PAGE = 0


def _bytes_in_the_pipe(raw: Any) -> int | None:
    """How many bytes the pipe under ``raw`` holds right now, or None when it cannot be told here.

    Only a FIFO answers: fstat reports a pipe's size as 0 on Linux, and the answer of a terminal or a file is not
    what a later write has to fill.
    """
    if _FIONREAD is None or not _PIPE_PAGE:
        return None
    try:
        descriptor = raw.fileno()
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            return None
        return int.from_bytes(fcntl.ioctl(descriptor, _FIONREAD, b"\0\0\0\0"), sys.byteorder)
    except (AttributeError, OSError, ValueError):
        return None


def _page_left_half_full(raw: Any, before: int | None) -> int:
    """The bytes of the line that complete the page the flush left half full, or 0 to write the line in one.

    The flush writes the part of a line that another writer left in stderr, and it fills the page the part starts
    and no more: the part of "p " leaves 4094 bytes of its page free, where a single write of the part and the line
    would have filled them with the line. Completing that page with the first bytes of the line leaves the pages of
    the pipe as the single write would have left them, which is what the exit flush of the process needs to finish.

    The bytes of the part cannot be had: they come out only through their flush, under the lock of the buffer, and
    no read gives them (tell() is ESPIPE on a pipe, and does not count what the text layer holds on a file;
    getsizeof does not change with what the layers hold). This is the page they leave, and it costs one write more.
    """
    if before is None:
        return 0
    held = _bytes_in_the_pipe(raw)
    if held is None or held <= before:  # Nothing new in the pipe: the flush wrote nothing.
        return 0
    used = held % _PIPE_PAGE
    return _PIPE_PAGE - used if used else 0


def _write_log_line(message: str) -> None:
    """The sink of the log when the config names none: one line to stderr (fb-20261205-235628-56db).

    print(..., file=sys.stderr) holds the lock of the buffer under sys.stderr for as long as its write
    blocks, and on a stderr that is a full pipe that nobody reads it blocks until somebody reads. A daemon
    thread that logs then (the one that writes the line of the release drain, the run reaper, the input
    sampler) still holds that lock while the process ends, and the flushes of stderr on the way out wait for
    it: the one of logging at exit with no bound, so the process does not end until somebody reads the
    pipe; the one of CPython at its very end for 1 s, and then CPython aborts the process ("Fatal Python
    error: _enter_buffered_busy").

    Here the line goes to the raw file under that buffer, which takes no lock: a write that blocks holds up
    its own thread and nothing else, and the process ends with its code. The stream is flushed first, as
    print flushes it: what another writer left in stderr without its newline goes out before the line, and
    nothing of it stays behind for the flushes at exit to write. That flush takes the lock, and holds it
    while it writes only when something is left to write. The bytes of the line are the ones print writes:
    the encoding, the errors and the newline of the stream.

    The part and the line in ONE write, as print made it, are not available (fb-20261208-014632-b478): the
    bytes of the part live in the text layer and in the buffer under it, and they come out only through their
    flush, which writes them while it holds the lock (the defect of the #516 that this sink is), and no read
    gives them. What that single write left is the pages of the pipe: on Linux a pipe holds pages, and the
    part alone fills the page it starts and no more, where the line of print went on in it. So the sink
    completes that page with the first bytes of the line, and the rest goes from the page boundary as the
    kernel packs a longer write: the pages of the pipe end as the single write left them, and one write more
    is spent (fb-20261208-014632-b478, measured on a pipe of two pages). With nothing pending to flush, or
    with no page to complete (Windows, a file, a terminal), the line goes out in one write, as before.

    Only the stderr that CPython made (sys.__stderr__) goes this way, and not with a codec that begins each
    text with a byte order mark. Any other stderr (one in memory, None, one that -u leaves unbuffered, one
    that the program put in place, which keeps its own write) gets the line from print as before.
    """
    stream = sys.stderr
    raw = getattr(getattr(stream, "buffer", None), "raw", None)
    encoding = getattr(stream, "encoding", None) or "utf-8"
    if raw is None or stream is not sys.__stderr__ or codecs.lookup(encoding).name in _CODECS_WITH_A_BOM:
        print(message, file=stream, flush=True)
        return
    held = _bytes_in_the_pipe(raw)
    stream.flush()
    text = message + "\n"
    if os.linesep != "\n":
        text = text.replace("\n", os.linesep)  # What the text layer of stderr writes for a newline here.
    data = memoryview(text.encode(encoding, getattr(stream, "errors", None) or "strict"))
    # What the flush left free of its page first, then the rest from a page boundary.
    first = data[:_page_left_half_full(raw, held)]
    for chunk in (first, data[len(first):]):
        while chunk:
            written = raw.write(chunk)
            # None (a raw file that does not block, and is full) or 0 (one that took nothing): the rest is lost.
            if not written:
                return
            chunk = chunk[written:]


def _log_sink(config: Any) -> Callable[[str], None]:
    sink = getattr(config, "log_sink", None)
    if sink is not None:
        return sink
    return _write_log_line


def _required_keyfile(config: Any) -> str:
    keyfile = getattr(config, "keyfile", None)
    if not keyfile:
        raise ValueError("--keyfile is required for the daemon")
    return keyfile


class DaemonPythonNotApproved(RuntimeError):
    """The daemon runs only under <tools>/.venv-mcp/Scripts/python.exe.

    str() stays daemon_python_not_approved. run_daemon turns it into one line
    and DAEMON_PYTHON_NOT_APPROVED instead of a traceback (8575).
    """

    def __init__(
        self, approved: Path, current: str, installed: bool = False
    ) -> None:
        super().__init__("daemon_python_not_approved")
        self.approved = approved
        self.current = current
        self.installed = installed


def _installed_python_admitted(aprobado: Path, ejecutable: str) -> bool:
    """True only for the installed venv's own python.exe, with no link in its path."""
    try:
        approved = Path(aprobado)
        if not approved.is_file():
            return False
        if os.path.normcase(os.path.abspath(ejecutable)) != os.path.normcase(
            os.path.abspath(approved)
        ):
            return False
        resolved = approved.resolve(strict=True)
        return os.path.normcase(str(resolved)) == os.path.normcase(
            os.path.abspath(approved)
        )
    except OSError:
        return False


def _python_not_approved_line(error: DaemonPythonNotApproved) -> str:
    # The daemon's own stderr, never the MCP wire, so both paths may appear.
    if error.installed:
        return (
            "DAEMON: daemon_python_not_approved: this interpreter is "
            f"{error.current}, but the daemon runs only under {error.approved}, "
            "the python.exe of the venv that has this package installed, and "
            "its path must not pass through a link or a junction. Start the "
            "daemon with that python.exe or reinstall the package into its "
            "own venv."
        )
    return (
        "DAEMON: daemon_python_not_approved: this interpreter is "
        f"{error.current}, but the daemon runs only under {error.approved}, the "
        "path it checks its own identity against. Create that venv with the "
        "installer in README \"Install\" (it installs this package into "
        "tools\\.venv-mcp) and start the daemon with its python.exe."
    )


def _ensure_identity_migration(config: Any) -> None:
    venv = Path(__file__).resolve().parents[1] / ".venv-mcp"
    if os.name == "nt":
        installed_root = installed_venv_root(__file__)
        if installed_root is not None:
            approved_python = installed_root / "Scripts" / "python.exe"
            if not _installed_python_admitted(approved_python, sys.executable):
                raise DaemonPythonNotApproved(
                    approved_python, sys.executable, installed=True
                )
            approved = approved_python.resolve(strict=True)
        else:
            approved_python = venv / "Scripts" / "python.exe"
            try:
                approved = approved_python.resolve(strict=True)
                current = Path(sys.executable).resolve(strict=True)
            except OSError as error:
                raise DaemonPythonNotApproved(approved_python, sys.executable) from error
            if os.path.normcase(str(current)) != os.path.normcase(str(approved)):
                raise DaemonPythonNotApproved(approved_python, sys.executable)
    else:
        # A POSIX venv's bin/python is a symlink to the system interpreter, so
        # resolving both sides would admit any interpreter of that version. The
        # venv path itself is the identity: it must exist and be the path this
        # process was started as.
        approved_python = venv / "bin" / "python"
        approved = approved_python
        if not approved_python.exists() or os.path.abspath(sys.executable) != str(approved_python):
            raise DaemonPythonNotApproved(approved_python, sys.executable)
    guard = NativeProcessGuard()
    identity = guard.snapshot(os.getpid())
    if (
        not isinstance(identity, dict)
        or identity.get("identity_complete") is not True
        or identity.get("identity_scheme") != "psutil-argv-v2"
    ):
        raise RuntimeError("daemon_identity_unavailable")
    launch_ancestor_identity = capture_launch_ancestor_identity(
        identity,
        approved,
        guard=guard,
    )
    migration_kwargs: dict[str, object] = {}
    test_migration_dir = getattr(config, "_identity_migration_dir", None)
    test_fault_injector = getattr(config, "_identity_migration_fault_injector", None)
    if test_migration_dir is not None:
        migration_kwargs["migration_dir"] = Path(test_migration_dir)
    if test_fault_injector is not None:
        if not callable(test_fault_injector):
            raise RuntimeError("invalid_identity_migration_fault_injector")
        migration_kwargs["fault_injector"] = test_fault_injector
    ensure_runs_v1_backup(
        RuntimePaths.for_token(getattr(config, "instance_token", None)),
        int(getattr(config, "port", 8765)),
        allowed_current_identity=identity,
        allowed_launch_ancestor_identity=launch_ancestor_identity,
        state_token=getattr(config, "instance_token", None),
        **migration_kwargs,
    )


def _ensure_identity_migration_after_candidate_drain(
    config: Any,
    *,
    deadline: float,
    time_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> None:
    now = time_fn or time.monotonic
    sleep = sleep_fn or time.sleep
    if (
        not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not math.isfinite(float(deadline))
    ):
        raise ValueError("invalid_daemon_startup_deadline")
    drain_deadline = min(float(deadline), now() + MIGRATION_CANDIDATE_DRAIN_S)
    while True:
        if now() >= drain_deadline:
            raise TimeoutError("daemon_migration_drain_deadline_exceeded")
        try:
            _ensure_identity_migration(config)
            if now() >= float(deadline):
                raise TimeoutError("daemon_startup_deadline_exceeded")
            return
        except RunsBackupGateError as error:
            if (
                str(error) != "dayz_mcp_process_present"
                or now() >= drain_deadline
            ):
                raise
            sleep(min(0.05, max(0.0, drain_deadline - now())))


def _status_accredits_generation(
    port: int,
    key: str,
    daemon_generation: str,
    *,
    deadline: float,
    expected_executable: str,
    expected_argv: list[str],
    expected_cwd: str,
    probe_fn: Callable[..., bool] | None = None,
    time_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> bool:
    if (
        not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not math.isfinite(float(deadline))
    ):
        return False
    probe = probe_fn or orphan_guard.probe_status_healthy
    now = time_fn or time.monotonic
    sleep = sleep_fn or time.sleep
    while True:
        remaining = float(deadline) - now()
        if remaining <= 0.0:
            break
        if probe(
            port,
            key,
            deadline=float(deadline),
            expected_generation=daemon_generation,
            expected_executable=expected_executable,
            expected_argv=expected_argv,
            expected_cwd=expected_cwd,
        ):
            return True
        remaining = float(deadline) - now()
        if remaining <= 0.0:
            break
        sleep(min(0.05, remaining))
    return False


def exec_enforce_audit_path(config: Any) -> Path:
    """One exec-enforce audit file name per instance, shared by both writers."""
    configured = getattr(config, "exec_audit_path", None)
    if configured:
        return Path(configured)
    token = getattr(config, "instance_token", None)
    audit_dir = Path(__file__).resolve().parents[1] / "_audit"
    if not token:
        return audit_dir / "exec_enforce.jsonl"
    return audit_dir / f"exec_enforce-{token}.jsonl"


def _audit_path(config: Any) -> Path:
    return exec_enforce_audit_path(config)


def build_server_state(
    config: Any,
    key: str,
    *,
    daemon_generation: str | None = None,
    activate_coordination: bool = False,
    port: int | None = None,
) -> ServerState:
    """Build a ServerState wired with the daemon's version gate + exec chokepoint
    (the policy that loopback.enqueue_command/record_poll enforce)."""
    enable_exec = bool(getattr(config, "enable_exec_enforce", False))
    exec_allowlist = core.load_exec_allowlist(getattr(config, "exec_allowlist", None)) if enable_exec else None
    exec_audit = core.make_exec_auditor(_audit_path(config)) if enable_exec else None
    validator = lambda version: core.version_state_for(
        version,
        require_version=bool(getattr(config, "require_version", False)),
        expected_game_version=getattr(config, "expected_game_version", None),
    )[0]
    generation = daemon_generation or uuid.uuid4().hex
    # Derived here rather than demanded of every caller: prepare() can only
    # seed a missing bridge config if the state knows the port.
    if isinstance(port, int) and not isinstance(port, bool):
        config_port: int | None = port
    else:
        try:
            config_port = int(getattr(config, "port", 8765))
        except (TypeError, ValueError):
            config_port = None
    # B4: explicit config attributes win; otherwise the daemon's own
    # environment (DAYZ_MCP_LIVE_PROFILE / DAYZ_MCP_LIVE_ADMIN), off by
    # default. A client cannot turn this on or off per request.
    env_live, env_admin = live_profile_from_env()
    live_profile = getattr(config, "live_profile", None)
    if not isinstance(live_profile, bool):
        live_profile = env_live
    live_admin = getattr(config, "live_admin_enabled", None)
    if not isinstance(live_admin, bool):
        live_admin = env_admin
    state = ServerState(
        key,
        enable_exec_enforce=enable_exec,
        version_validator=validator,
        exec_allowlist=exec_allowlist,
        exec_audit=exec_audit,
        coordination=None,
        config_port=config_port,
        live_profile=live_profile,
        live_admin_enabled=live_admin,
    )
    state.daemon_generation = generation
    state.instance_token = getattr(config, "instance_token", None)
    if activate_coordination:
        from dayz_mcp.instance_context import RootWriterLease

        token = getattr(config, "instance_token", None)
        paths = RuntimePaths.for_token(token)
        lease = RootWriterLease(paths.root, owner=state)
        if not lease.try_acquire():
            raise RuntimeError("state_root_writer_busy")
        state.root_writer_lease = lease
        activation_deadline = time.monotonic() + validated_startup_budget_s()
        try:
            _ensure_identity_migration(config)
            _activate_server_coordination(
                state,
                generation,
                deadline=activation_deadline,
                instance_token=token,
                game_path=_lifecycle_game_path(config),
            )
        except BaseException:
            lease.release()
            state.root_writer_lease = None
            raise
    return state


def _lifecycle_game_path(config: Any) -> Path:
    """Bound `--game-path` wins. Otherwise the historical env or retail default."""
    configured = getattr(config, "game_path", None)
    if isinstance(configured, str) and configured:
        return Path(configured)
    default = (
        r"C:\Program Files (x86)\Steam\steamapps\common\DayZ"
        if os.name == "nt"
        else str(Path.home() / ".steam" / "steam" / "steamapps" / "common" / "DayZ")
    )
    return Path(os.environ.get("DAYZ_GAME_PATH", default))


def _activate_server_coordination(
    state: ServerState,
    daemon_generation: str,
    *,
    deadline: float | None = None,
    time_fn: Callable[[], float] | None = None,
    instance_token: str | None = None,
    game_path: Path | None = None,
) -> None:
    now = time_fn or time.monotonic
    if deadline is None:
        deadline = now() + validated_startup_budget_s()
    if (
        not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not math.isfinite(float(deadline))
    ):
        raise ValueError("invalid_daemon_startup_deadline")

    def require_remaining() -> None:
        if now() >= float(deadline):
            raise TimeoutError("daemon_startup_deadline_exceeded")

    def bounded_io(operation: Callable[..., Any], *args: object, **kwargs: object):
        require_remaining()
        result = operation(*args, **kwargs)
        require_remaining()
        return result

    paths = bounded_io(RuntimePaths.for_token, instance_token)
    audit_writer = bounded_io(JsonlAuditWriter, paths, daemon_generation)
    coordination_store = bounded_io(
        CoordinationSnapshotStore, paths, daemon_generation
    )
    coordination_fault_store = bounded_io(CoordinationFaultStore, paths)
    startup_recovery = bounded_io(
        recover_coordination_startup,
        paths,
        coordination_fault_store,
        daemon_generation,
    )
    recovered_audit_fault = startup_recovery.audit_fault
    lifecycle_holder: dict[str, ProcessLifecycle] = {}
    lifecycle_recovery_store = bounded_io(LifecycleRecoveryFaultStore, paths)
    recovered_lifecycle = bounded_io(lifecycle_recovery_store.load_active)
    recovered_lifecycle_fault = (
        recovered_lifecycle
        if isinstance(recovered_lifecycle, dict)
        and isinstance(recovered_lifecycle.get("event"), dict)
        and recovered_lifecycle["event"].get("state") != "repaired"
        else None
    )
    try:
        manifest = bounded_io(
            RunManifestStore,
            paths,
            checkpoint=lifecycle_recovery_store.checkpoint_manifest,
        )
    except ValueError as error:
        if str(error) != "invalid_run_manifest":
            raise
        try:
            corrupt_raw = bounded_io(paths.runs_path.read_bytes)
        except OSError:
            corrupt_raw = b""
        if recovered_lifecycle_fault is None:
            checkpoint = bounded_io(
                lifecycle_recovery_store.load_manifest_checkpoint
            )
            if checkpoint is None:
                raise RuntimeError("lifecycle_manifest_checkpoint_missing") from error
            _backup_raw, backup_receipt_sha256 = checkpoint
            recovered_lifecycle_fault = bounded_io(
                lifecycle_recovery_store.arm,
                scope="manifest",
                reason="manifest_corrupt",
                manifest_sha256=hashlib.sha256(corrupt_raw).hexdigest(),
                backup_receipt_sha256=backup_receipt_sha256,
            )
        elif recovered_lifecycle_fault.get("fault", {}).get("scope") != "manifest":
            raise RuntimeError("lifecycle_recovery_fault_conflict") from error
        manifest = RunManifestStore.empty_for_recovery(
            paths,
            checkpoint=lifecycle_recovery_store.checkpoint_manifest,
        )
    if recovered_lifecycle_fault is None:
        bounded_io(
            manifest.quarantine_legacy_active,
            lambda event: bounded_io(audit_writer.write, event),
        )

    def cleanup(
        session_id: str, lease_id: str, reason: str, vehicle_active: bool
    ) -> dict[str, object] | CleanupDisposition:
        lifecycle = lifecycle_holder.get("service")
        return cleanup_begin(
            state,
            lifecycle,
            session_id,
            lease_id,
            reason,
            vehicle_active,
        )

    def attached_run_probe(session_id: str, lease_id: str) -> bool:
        lifecycle = lifecycle_holder.get("service")
        if lifecycle is None or getattr(lifecycle, "manifest", None) is None:
            return False
        try:
            for run in lifecycle.manifest.list_runs():
                if (
                    getattr(run, "owner_session_id", None) == session_id
                    and getattr(run, "owner_lease_id", None) == lease_id
                    and getattr(run, "state", None) == "RUNNING"
                ):
                    return True
        except Exception:
            return False
        return False

    def lease_idle_hold_probe(
        session_id: str, lease_id: str, window_s: float
    ) -> bool:
        return idle_hold_probe(
            state,
            lifecycle_holder.get("service"),
            session_id,
            lease_id,
            window_s,
        )

    def auto_repair_runs_probe() -> list[tuple[object, object, object]] | None:
        # P2 (d0f4): read-only run ownership for the coordinator's lock-held
        # auto-repair gate, so it blocks on an owned run like the verdict.
        lifecycle = lifecycle_holder.get("service")
        manifest = getattr(lifecycle, "manifest", None)
        if manifest is None:
            return None
        try:
            return [
                (
                    getattr(run, "owner_session_id", None),
                    getattr(run, "owner_lease_id", None),
                    getattr(run, "state", None),
                )
                for run in manifest.list_runs()
            ]
        except Exception:
            return None

    coordinator = bounded_io(
        SessionCoordinator,
        audit=audit_writer.write,
        cleanup=cleanup,
        attached_run_probe=attached_run_probe,
        idle_hold_probe=lease_idle_hold_probe,
        auto_repair_runs_probe=auto_repair_runs_probe,
        recovered_audit_fault=recovered_audit_fault,
        recovered_lifecycle_fault=recovered_lifecycle_fault,
        daemon_generation=daemon_generation,
        fault_arm=coordination_fault_store.arm,
        fault_transition=coordination_fault_store.transition,
        fault_clear=coordination_fault_store.clear,
        persist_snapshot=coordination_store.ensure_coordination,
    )
    guard = bounded_io(NativeProcessGuard)

    def arm_lifecycle_recovery_fault(run: object, reason: str) -> None:
        if not hasattr(run, "run_id") or reason not in {
            "identity_ambiguous",
            "cleanup_failed",
        }:
            raise ValueError("invalid_lifecycle_recovery_fault")
        existing = lifecycle_recovery_store.load_active()
        if (
            isinstance(existing, dict)
            and isinstance(existing.get("fault"), dict)
            and existing["fault"].get("run_id") == str(run.run_id)
            and existing["fault"].get("launch_operation_id")
            == str(run.launch_operation_id)
            and isinstance(existing.get("event"), dict)
            and existing["event"].get("state") != "repaired"
        ):
            coordinator.arm_lifecycle_recovery_fault(existing)
            return
        raw = paths.runs_path.read_bytes()
        backup_receipt_sha256 = lifecycle_recovery_store.create_manifest_backup(
            raw
        )
        run_payload = run.to_payload()
        run_record_sha256 = hashlib.sha256(
            json.dumps(
                run_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        active_fault = lifecycle_recovery_store.arm(
            scope="run",
            reason=reason,
            manifest_sha256=hashlib.sha256(raw).hexdigest(),
            backup_receipt_sha256=backup_receipt_sha256,
            run_id=str(run.run_id),
            launch_operation_id=str(run.launch_operation_id),
            run_record_sha256=run_record_sha256,
        )
        coordinator.arm_lifecycle_recovery_fault(active_fault)

    lifecycle = bounded_io(
        ProcessLifecycle,
        coordinator=coordinator,
        manifest=manifest,
        audit=audit_writer.write,
        guard=guard,
        retail_probe=orphan_guard.snapshot_retail_processes,
        # Ordinary scans keep the exact names of main; the stuck detector has
        # its own wildcard probes in _box_name_probes().
        **_box_name_probes(),
        # fb-20260904-114520-6927: the socket table is the second witness of
        # the box; a DayZ image holding a UDP port occupies it without a run.
        port_probe=orphan_guard.snapshot_udp_port_holders,
        # fb-20261103-194855-5394: a DayZ of another install does not hold the
        # reap of a run here.
        image_path_of=orphan_guard.full_image_path_of,
        parent_anchor=(
            orphan_guard.open_process_anchor,
            orphan_guard.close_process_anchor,
        ),
        anchor_exit=orphan_guard.read_process_exit,
        game_path=game_path if game_path is not None else _lifecycle_game_path(None),
        recovery_fault_arm=arm_lifecycle_recovery_fault,
        bindings=state,
        # 79e2: the same ServerState, read-only, so start_run can revalidate a
        # client replacement against the bridge at the instant of the kill.
        # 7edc: a look that leaves a lease that has ended to the next request.
        bridge_probe=_lifecycle_bridge_probe(state),
        daemon_generation=daemon_generation,
        focus_fns=_launch_focus_fns(),
        # Windows only: detect and close a stuck DayZ (dialog, hang, reporter).
        stuck_fns=stuck_box.real_win32(),
    )
    if recovered_lifecycle_fault is None:
        # fb-20260904-200821-dae1 part 2 (A1-F7): first, so a process the
        # previous daemon launched just before dying is already in its row
        # when the two recoveries below read it. Kills nothing; no intent file
        # is a no-op.
        recover_launch_intent = getattr(lifecycle, "recover_launch_intent", None)
        if callable(recover_launch_intent):
            bounded_io(recover_launch_intent)
        bounded_io(
            recover_unacknowledged_before_listen,
            lifecycle,
            manifest,
            deadline=float(deadline),
            on_pending=arm_lifecycle_recovery_fault,
        )
        runs = bounded_io(manifest.list_runs)
        # §2.12: every live run of the startup listing owes a close from the
        # previous daemon (daemon_restart). Seeded on the coordinator before
        # it is attached to the state below; the relaunch of each run clears
        # it through note_processes_gone. With a recovered lifecycle fault
        # the listing is deferred to the repair paths in loopback.py.
        restart_pairs = restart_debt_pairs(runs)
        if restart_pairs:
            bounded_io(coordinator.seed_restart_debt, restart_pairs)
    else:
        runs = []
    restart_owned = [
        run.run_id
        for run in runs
        if run.state == "RUNNING" and run.owner_session_id is not None
    ]
    restart_retired = [
        run.run_id
        for run in runs
        if run.state == "STARTING" and getattr(run, "starting_phase", None) == "reserved"
    ]
    restart_transient = [
        run.run_id
        for run in runs
        if run.state == "STOPPING"
        or (run.state == "STARTING" and getattr(run, "starting_phase", None) != "reserved")
    ]
    if restart_owned or restart_transient or restart_retired:
        if bounded_io(
            audit_writer.write,
            {
                "event": "lifecycle_restart_recovery",
                "reason": "daemon_restart",
                "duration_s": 0.0,
                "decision": "recover_interrupted_lifecycle",
                "released_run_ids": sorted(restart_owned),
                "retired_run_ids": sorted(restart_retired),
                "unreconciled_run_ids": sorted(restart_transient),
            },
        ) is not True:
            raise RuntimeError("restart_run_recovery_audit_failed")
        bounded_io(manifest.recover_after_restart)
    lifecycle_holder["service"] = lifecycle
    if startup_recovery.can_consume_snapshot:
        restart_event = bounded_io(
            coordination_store.consume_previous_generation,
            daemon_generation,
            previous_snapshot=startup_recovery.snapshot,
        )
        if restart_event:
            bounded_io(audit_writer.write, restart_event)
    require_remaining()
    state.coordination = coordinator
    state.coordination_store = coordination_store
    state.coordination_fault_store = coordination_fault_store
    state.lifecycle_recovery_fault_store = lifecycle_recovery_store
    state.audit_writer = audit_writer
    state.retail_probe = orphan_guard.snapshot_retail_processes
    state.lifecycle = lifecycle

    def _box_run_active(run_id: str) -> bool:
        manifest = getattr(lifecycle, "manifest", None)
        if manifest is None:
            return False
        row = manifest.get(run_id)
        if row is None:
            return False
        return row.state == "STARTING" and row.starting_phase in {
            "reserved",
            "spawning",
        }

    coordinator._box_run_active = _box_run_active


# F2.3: this process caches its modules IN MEMORY at import time, so editing one
# on disk changes nothing until it restarts -- a failure that reads as "the verb
# does not exist" and has already cost a session. Report it; do NOT hot-reload
# (more fragile than telling).
#
# The watch set is the process's OWN import closure rather than a hand-written
# list: a fixed list both lies (naming a module this process never imported, so
# editing it warns for nothing) and misses (omitting one it did import, so a
# genuinely stale module stays silent).


def _loaded_module_files() -> dict[str, str]:
    files: dict[str, str] = {}
    for name, module in list(sys.modules.items()):
        if not name.startswith("dayz_mcp."):
            continue
        path = getattr(module, "__file__", None)
        if isinstance(path, str) and path:
            files[Path(path).name] = path
    return files


# Cheap per-probe identity from one stat: (mtime, size, file_id). file_id is
# st_ino (nFileIndex on Windows). None means the stat itself failed.
_ModuleIdent = tuple[float, int, int] | None


def _stat_identity(path: str) -> _ModuleIdent:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime, st.st_size, st.st_ino)


def _module_idents(files: dict[str, str]) -> dict[str, _ModuleIdent]:
    return {name: _stat_identity(path) for name, path in files.items()}


def _module_hashes(files: dict[str, str]) -> dict[str, str | None]:
    digests: dict[str, str | None] = {}
    for name, path in files.items():
        try:
            digests[name] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            digests[name] = None
    return digests


def _stale_watched_modules(
    watched_files: dict[str, str],
    idents_at_start: dict[str, _ModuleIdent],
    hashes_at_start: dict[str, str | None],
) -> tuple[list[str], list[str]]:
    """Content verdict for watched daemon modules.

    The cheap per-probe trigger is one ``stat`` per file: the triple
    ``(mtime, size, file_id)`` where ``file_id`` is ``st_ino`` (Windows
    nFileIndex). Only paths whose triple moved since the last confirmed
    snapshot are hashed. A new identity with the same bytes is not stale
    -- and the triple is re-anchored so later probes do not re-read.

    An initial snapshot that could not be hashed stays unreadable. Two
    ``None`` digests are not "unchanged": the in-memory copy was never
    confirmed against disk. "Never existed" and "imported, then gone
    before the snapshot" are not distinguished; fail-closed is unreadable.

    Known miss: a replacement that preserves mtime, size, AND file
    identity (same ``st_ino``) is invisible until something in the triple
    moves. An ACL deny on the same object is the same miss. We do not
    re-read the watch set (~1.45 MiB) on every ``/status``.
    """
    idents_now = _module_idents(watched_files)
    stale: list[str] = []
    unreadable: list[str] = []
    to_hash: dict[str, str] = {}
    for name, path in watched_files.items():
        if hashes_at_start.get(name) is None:
            unreadable.append(name)
            continue
        if idents_now.get(name) != idents_at_start.get(name):
            to_hash[name] = path
    hashes_now = _module_hashes(to_hash) if to_hash else {}
    for name, digest in hashes_now.items():
        if digest is None:
            unreadable.append(name)
            continue
        if digest != hashes_at_start.get(name):
            stale.append(name)
            continue
        new_ident = idents_now.get(name)
        if new_ident is not None:
            idents_at_start[name] = new_ident
    stale.sort()
    unreadable.sort()
    return stale, unreadable


def make_status_provider(config: Any, state: ServerState) -> Callable[[], dict]:
    # Snapshot at construction (daemon boot). Comparing against the snapshot, not
    # against a wall-clock started_at, answers the exact question -- "did this
    # file change after I loaded it?" -- and survives clock adjustments.
    # One stat per file is the cheap per-probe filter; the hash is the boot content.
    daemon_started_at = time.time()
    watched_files = _loaded_module_files()
    idents_at_start = _module_idents(watched_files)
    hashes_at_start = _module_hashes(watched_files)

    def status_provider() -> dict:
        payload = core.build_status(
            state.status_snapshot(),
            require_version=bool(getattr(config, "require_version", False)),
            expected_game_version=getattr(config, "expected_game_version", None),
        )
        generation = state.daemon_generation
        coordination = (
            state.coordination.snapshot_payload()
            if state.coordination is not None
            else {"active": None, "releasing": None, "queue": []}
        )
        payload["daemon_generation"] = generation
        payload["coordination"] = coordination
        payload["daemon_status"] = {
            "schema": orphan_guard.DAEMON_STATUS_SCHEMA,
            "product": "dayz_mcp",
            "mode": "daemon",
            "daemon_generation": generation,
            "coordination_revision": coordination.get("revision"),
        }
        if windows_session.in_service_session():
            # Session 0 has no desktop: every client this daemon starts would
            # have no window, which dayz_test_run refuses in advance (#578).
            payload["no_desktop"] = True
        if state.lifecycle is not None:
            # The CPU sample rides along here rather than in a tool of its own:
            # /status is the one payload every client already reads, and a
            # signal published nowhere is a signal nobody can act on.
            payload["lifecycle"] = core.attach_lifecycle_cpu_signals(
                state.lifecycle.public_status()
            )
            # A peer that is not polling may be sitting on an engine error box
            # or have no process any more: bridge_status says which.
            attach_peer_process_fields(payload, state.lifecycle)
            dropped = payload["lifecycle"].get("audit_rows_dropped")
            if (
                isinstance(dropped, int)
                and not isinstance(dropped, bool)
                and dropped > 0
            ):
                payload["audit_rows_dropped"] = dropped
                payload["warnings"] = sorted(
                    set(payload.get("warnings", [])) | {"audit_row_dropped"}
                )
        stale, unreadable = _stale_watched_modules(
            watched_files, idents_at_start, hashes_at_start
        )
        payload["daemon_modules"] = {
            "daemon_started_at": daemon_started_at,
            "watched_count": len(watched_files),
            "stale": stale,
            "unreadable": unreadable,
        }
        extra_warnings: set[str] = set()
        if stale:
            extra_warnings.add("daemon_module_stale")
        if unreadable:
            extra_warnings.add("daemon_module_unreadable")
        if extra_warnings:
            payload["warnings"] = sorted(
                set(payload.get("warnings", [])) | extra_warnings
            )
        return payload

    return status_provider


def _bind_with_reclaim(
    port: int,
    key: str,
    state: ServerState,
    log: Callable[[str], None],
    status_provider: object,
    *,
    deadline: float,
    expected_executable: str,
    expected_argv: list[str],
    expected_cwd: str,
):
    """Exclusive-bind the loopback; on EADDRINUSE, exit-vs-reclaim by health.

    Returns the bound httpd, or None when a healthy daemon already owns the port
    (race lost → caller exits 0). Re-raises on any non-EADDRINUSE bind error.
    """
    if (
        not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not math.isfinite(float(deadline))
        or time.monotonic() >= float(deadline)
    ):
        raise TimeoutError("daemon_startup_deadline_exceeded")

    def create_bounded_http_server():
        if time.monotonic() >= float(deadline):
            raise TimeoutError("daemon_startup_deadline_exceeded")
        httpd = create_http_server(
            port,
            state,
            log_sink=log,
            reclaim_orphans=False,
            status_provider=status_provider,
        )
        if time.monotonic() >= float(deadline):
            httpd.server_close()
            raise TimeoutError("daemon_startup_deadline_exceeded")
        return httpd

    try:
        return create_bounded_http_server()
    except OSError as exc:
        if not _is_address_in_use(exc):
            raise
        if orphan_guard.probe_status_healthy(
            port,
            key,
            deadline=deadline,
            expected_executable=expected_executable,
            expected_argv=expected_argv,
            expected_cwd=expected_cwd,
        ):
            return None  # Another healthy daemon won the race.
        if not orphan_guard.try_reclaim_unresponsive_listener(
            port,
            deadline=deadline,
            is_healthy=lambda: orphan_guard.probe_status_healthy(
                port,
                key,
                deadline=deadline,
                expected_executable=expected_executable,
                expected_argv=expected_argv,
                expected_cwd=expected_cwd,
            ),
            is_responsive=lambda: orphan_guard.probe_listener_responsive(
                port,
                timeout=max(0.001, min(1.0, deadline - time.monotonic())),
            ),
            log=log,
            expected_executable=expected_executable,
            expected_argv=expected_argv,
        ):
            # The holder is alive (healthy, a foreign-key daemon answering 401, or a
            # winner mid-startup) or unidentifiable — we did NOT reclaim it (fail-closed).
            # Lose the race gracefully (exit 0) instead of crashing; the client re-probes
            # and a key mismatch surfaces as daemon_unavailable rather than a dead winner.
            log(f"DAEMON: 127.0.0.1:{port} held by a live/unreclaimable listener; exiting")
            return None
        # Health-gated reclaim freed the port; retry the exclusive bind exactly once.
        if time.monotonic() >= float(deadline):
            raise TimeoutError("daemon_startup_deadline_exceeded")
        return create_bounded_http_server()


def _make_idle_seconds(state: ServerState, start: float) -> Callable[[], float]:
    def idle_seconds() -> float:
        now = time.monotonic()
        snapshot = state.status_snapshot(now)
        return orphan_guard.compute_idle_seconds(
            now,
            start,
            snapshot.get("last_client_request_at"),
            snapshot["peers"]["server"]["last_poll_at"],
            snapshot["peers"]["client"]["last_poll_at"],
        )

    return idle_seconds


def _expire_ended_leases(lifecycle: Any, log: Callable[[str], None]) -> None:
    """End the lease whose time is up, with no lock of the lifecycle held.

    The reaper notes each run that it takes away with the lock of the lifecycle
    held, and there the coordinator only reads the clock: the cleanup of a lease
    that ended needs that lock (fb-20261204-222403-1b09). That note ended the
    lease before, and waited for itself; after a pass that took runs away, this
    call ends it. A pass that took nothing away leaves the lease to the next
    request, or to the idle warden when it is on, as before: ending it from
    every pass raced with them (found in review).
    """
    expire_due = getattr(getattr(lifecycle, "coordinator", None), "expire_due", None)
    if not callable(expire_due):
        return
    try:
        degraded = expire_due()
    except Exception as exc:  # never let it kill the reaper thread
        log(f"REAPER: expire_due failed: {exc}")
        return
    if degraded:
        log(f"REAPER: lease expiry degraded {list(degraded)}")


def install_run_reaper(
    lifecycle: Any,
    *,
    interval_s: float = REAP_INTERVAL_S,
    log: Callable[[str], None] = _noop,
    stop: "threading.Event | None" = None,
    on_tick: Callable[[], None] | None = None,
) -> threading.Thread:
    """Arm a daemon thread that periodically retires runs whose processes are all
    confirmed dead (ProcessLifecycle.reap_dead_runs). Reaps first, then waits, so the
    first pass runs immediately — a fresh/restarted daemon clears a crashed run's stale
    RUNNING_IDLE record within one tick instead of blocking every start until a manual
    admin reconcile. The reaper never terminates a process itself; it only retires runs
    with zero live processes. After a pass that retired runs, with its lock let go, it
    ends a lease whose time is up (_expire_ended_leases), as the note of those runs did
    before with that lock taken. ``on_tick`` (b01b) is the daemon's unattended audit
    fault repair: it rides this same thread instead of adding one, and a failure in it
    never kills the reaper.
    ``stop`` and ``interval_s`` are injectable for deterministic tests."""

    def _safe_log(message: str) -> None:
        # A failing log sink must never end the reaper thread.
        try:
            log(message)
        except Exception:
            pass

    def _loop() -> None:
        while stop is None or not stop.is_set():
            took: list[str] = []
            reaped: list[str] = []
            try:
                reaped = lifecycle.reap_dead_runs()
                took = list(reaped or [])
                expire = getattr(lifecycle, "expire_due_starting", None)
                if callable(expire):
                    expire()
                refresh = getattr(lifecycle, "refresh_starting_claims", None)
                if callable(refresh):
                    refresh()
            except Exception as exc:  # never let a bad pass kill the reaper thread
                _safe_log(f"REAPER: pass failed: {exc}")
                reaped = []
            if reaped:
                _safe_log(f"REAPER: retired dead runs {reaped}")
            if took:
                # Out of the try: what fails after the reap does not keep the lease.
                _expire_ended_leases(lifecycle, _safe_log)
            if on_tick is not None:
                try:
                    on_tick()
                except Exception as exc:  # b01b: a repair tick never kills the reaper
                    _safe_log(f"REAPER: repair tick failed: {exc}")
            refresh = getattr(lifecycle, "refresh_box_holders", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception as exc:  # a holder refresh never kills the reaper
                    _safe_log(f"REAPER: box holder refresh failed: {exc}")
            sweep = getattr(lifecycle, "sweep_stuck_processes", None)
            if callable(sweep):
                try:
                    closed = sweep()
                except Exception as exc:  # a stuck pass never kills the reaper
                    _safe_log(f"REAPER: stuck sweep failed: {exc}")
                else:
                    # Only records that actually closed something: managed_run,
                    # deferred and the like are not closures.
                    done = [
                        item
                        for item in (closed or ())
                        if isinstance(item, dict)
                        and isinstance(item.get("outcome"), dict)
                        and item["outcome"].get("status") == "closed"
                    ]
                    if done:
                        _safe_log(
                            "REAPER: stuck processes closed "
                            f"{[item.get('pid') for item in done]}"
                        )
            if stop is not None:
                if stop.wait(interval_s):
                    return
            else:
                time.sleep(interval_s)

    thread = threading.Thread(target=_loop, name="dayz-mcp-run-reaper", daemon=True)
    thread.start()
    return thread


def install_input_sampler(
    lifecycle: Any,
    fns: "input_activity.Win32InputFns | None",
    *,
    interval_s: float = input_activity.SAMPLE_INTERVAL_S,
    log: Callable[[str], None] = _noop,
    stop: "threading.Event | None" = None,
    clock: Callable[[], float] = time.time,
) -> threading.Thread | None:
    """Arm the 250f input sampler (plan v2.1 §3.1).

    Every ``interval_s`` it reads the session's last-input tick, the pid of
    the foreground window and — where XInput is there — the pads' packet
    numbers (ficha 56f8), and hands the sample to the lifecycle, which
    attributes new input to the run whose window has the focus. It never
    touches a process and never reads window titles or input content. Without
    Win32 reads (``fns`` None) nothing is armed and every run with a live
    client reads use_state unknown.
    """

    if fns is None:
        log("INPUT: no Win32 input reads here; runs with a live client read use_state unknown")
        return None

    def _loop() -> None:
        failed = False
        while stop is None or not stop.is_set():
            try:
                lifecycle.record_input_sample(input_activity.take_sample(fns, clock()))
                failed = False
            except Exception as exc:  # never let a bad sample kill the sampler
                if not failed:
                    log(f"INPUT: sample failed: {exc}")
                failed = True
            if stop is not None:
                if stop.wait(interval_s):
                    return
            else:
                time.sleep(interval_s)

    thread = threading.Thread(target=_loop, name="dayz-mcp-input-sampler", daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# Startup observability (ficha fb-20260901-225325-76dd).
#
# Whether this daemon can outlive the session that spawned it is decided by two
# facts that used to leave no trace anywhere: which branch of spawn_detached
# launched it, and whether the job it belongs to carries KILL_ON_JOB_CLOSE. The
# SPAWN: lines are written by the PARENT to its own stderr, and the child's own
# stdout/stderr go to DEVNULL, so a daemon that died WITH its session was
# indistinguishable from one that shut down after its game had already died --
# which is exactly the discrimination the 76dd diagnosis could not make. These
# records go to the durable audit log (JsonlAuditWriter, under the runtime root),
# the same sink the restart and reap history already comes from.
#
# Observability only: nothing below changes a launch, a bind, an idle or a
# shutdown DECISION, and a record that cannot be written is dropped, never
# raised.

DAEMON_SPAWN_MARKER_ENV = "DAYZ_MCP_DAEMON_SPAWN_MARKER"

# How long a startup or shutdown will WAIT for its own audit row before moving
# on. The audit writer serialises every producer of this process behind one
# lock with no timeout and rewrites the whole file under it, so an append that
# is merely slow -- or one stuck behind another producer -- would otherwise
# delay installing the watchdog, or leave the port closed with the process
# still parked in stop.wait(). The budget bounds the WAIT, not the write: the
# worker keeps going and the row still lands if the lock frees.
DAEMON_EVENT_WRITE_BUDGET_S = 2.0
SPAWN_BRANCH_BREAKAWAY_OK = "create_breakaway_from_job_ok"
SPAWN_BRANCH_JOB_BOUND = "breakaway_denied_job_bound"
SPAWN_BRANCH_POSIX_NEW_SESSION = "posix_new_session"
SPAWN_BRANCH_NO_MARKER = "unknown_no_marker"
SPAWN_BRANCH_STALE_MARKER = "unknown_stale_marker"
_KNOWN_SPAWN_BRANCHES = frozenset(
    {
        SPAWN_BRANCH_BREAKAWAY_OK,
        SPAWN_BRANCH_JOB_BOUND,
        SPAWN_BRANCH_POSIX_NEW_SESSION,
    }
)

# LL-156: a process meant to OUTLIVE its session never ties itself to its
# parent's exit. The daemon arms no such watchdog (server.py, the embedded mode,
# is the one that does); the flag is PUBLISHED so a regression that armed it
# would show up in the record instead of being invisible.
DAEMON_PARENT_DEATH_ARMED = False

# JOBOBJECT_BASIC_LIMIT_INFORMATION.LimitFlags bits, and the info class that
# carries them (winnt.h). KILL_ON_JOB_CLOSE is the bit that decides whether
# closing the session's job takes this process with it; IsProcessInJob alone
# answers True for almost everything since Windows 8 nests jobs, so it does not
# discriminate and the flags do.
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_JOB_VERDICT_API_UNAVAILABLE = "api_unavailable"
_JOB_VERDICT_MEMBERSHIP_FAILED = "is_process_in_job_failed"
_JOB_VERDICT_QUERY_FAILED = "query_failed"
_JOB_VERDICT_NO_JOB = "no_job"
_JOB_VERDICT_KILL_ON_CLOSE = "job_bound_kill_on_close"
_JOB_VERDICT_ANCESTORS_UNKNOWN = "job_bound_ancestors_unknown"


def _spawn_marker(branch: str) -> str:
    """The marker a spawner plants for the child it is about to launch.

    It carries the spawner's pid so the child can refuse a marker it merely
    INHERITED from a grandparent: a marker that lies about the branch is worse
    than no marker at all.
    """
    return f"{branch}:{os.getpid()}"


def _child_environment(branch: str) -> dict[str, str]:
    """This process's environment plus the spawn marker. Nothing else changes:
    the child still inherits exactly what it inherited before."""
    environment = dict(os.environ)
    environment[DAEMON_SPAWN_MARKER_ENV] = _spawn_marker(branch)
    return environment


def read_spawn_branch(
    *, env: Mapping[str, str] | None = None, ppid: int | None = None
) -> str:
    """Read the branch this process was spawned through. Fail-closed.

    A marker is accepted only when it names a KNOWN branch and was planted by
    this process's own parent. The environment is inherited, so a grandparent's
    marker would otherwise misattribute the branch to a process it never
    launched; that reads as ``unknown_stale_marker``, and an absent marker (a
    daemon started by hand) as ``unknown_no_marker``.
    """
    values = os.environ if env is None else env
    try:
        marker = values.get(DAEMON_SPAWN_MARKER_ENV, "")
    except Exception:
        return SPAWN_BRANCH_NO_MARKER
    if not isinstance(marker, str) or not marker:
        return SPAWN_BRANCH_NO_MARKER
    branch, separator, raw_pid = marker.rpartition(":")
    if not separator or branch not in _KNOWN_SPAWN_BRANCHES:
        return SPAWN_BRANCH_STALE_MARKER
    try:
        marker_pid = int(raw_pid)
    except (TypeError, ValueError):
        return SPAWN_BRANCH_STALE_MARKER
    try:
        parent = os.getppid() if ppid is None else int(ppid)
    except (TypeError, ValueError):
        return SPAWN_BRANCH_STALE_MARKER
    if marker_pid <= 0 or marker_pid != parent:
        return SPAWN_BRANCH_STALE_MARKER
    return branch


def _job_object_raw() -> dict[str, object]:
    """Thin Win32 layer: is this process in a job, and with which LimitFlags?

    Returns raw observations (booleans, the LimitFlags word, Win32 error codes)
    and NEVER raises; the reading lives in describe_job_object so every branch is
    testable without a kernel. QueryInformationJobObject with a NULL handle asks
    about "the job of the calling process", which in a nested chain is ONE job of
    several and this API gives no way to name which: measured here, three deep,
    it answered about the OUTERMOST. See describe_job_object for why that makes
    the reading asymmetric.
    """
    if sys.platform != "win32":
        return {"platform": sys.platform, "api": "unavailable"}
    raw: dict[str, object] = {"platform": "win32", "api": "available"}
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.IsProcessInJob.restype = wintypes.BOOL
        kernel32.IsProcessInJob.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.BOOL),
        ]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        membership = wintypes.BOOL(0)
        ctypes.set_last_error(0)
        if not kernel32.IsProcessInJob(
            kernel32.GetCurrentProcess(), None, ctypes.byref(membership)
        ):
            raw["is_process_in_job_error"] = int(ctypes.get_last_error())
            return raw
        raw["in_job"] = bool(membership.value)
        if not membership.value:
            return raw
        information = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        returned = wintypes.DWORD(0)
        ctypes.set_last_error(0)
        if not kernel32.QueryInformationJobObject(
            None,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(information),
            ctypes.sizeof(information),
            ctypes.byref(returned),
        ):
            raw["query_information_job_object_error"] = int(ctypes.get_last_error())
            return raw
        raw["limit_flags"] = int(information.BasicLimitInformation.LimitFlags)
        return raw
    except Exception as error:  # a diagnostic probe is never a gate.
        raw["api"] = "unavailable"
        raw["exception"] = type(error).__name__
        return raw


def describe_job_object(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Read a _job_object_raw() observation into the fields the record publishes.

    Pure, and deliberately ASYMMETRIC, because the API is. Only two answers are
    conclusive: OUTSIDE any job, nothing can kill this process by closing one;
    and a job carrying KILL_ON_JOB_CLOSE proves it dies when THAT job closes.
    The third case is NOT survival. QueryInformationJobObject with a NULL handle
    describes ONE job of a nested chain, and the rest stay invisible: measured
    here with a process nested three deep (ambient 0x3000, then a job with
    KILL_ON_JOB_CLOSE, then a job with no limits), the call returned the
    OUTERMOST job's flags -- so not even "the immediate one" is a safe reading of
    which job answered. Hence the field name ``queried_job_kill_on_close`` and
    the companion ``other_jobs_risk``: with the bit absent the verdict is
    ``job_bound_ancestors_unknown``, never a survival claim. Anything the probe
    could not establish stays None with its Win32 error code, never a guessed
    False.
    """
    values: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}

    def _error(key: str) -> int | None:
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    membership_error = _error("is_process_in_job_error")
    query_error = _error("query_information_job_object_error")
    reading: dict[str, object] = {
        "in_job": None,
        "limit_flags": None,
        # Named for its SCOPE: a fact about the ONE job this call described, and
        # about no other job in the chain.
        "queried_job_kill_on_close": None,
        "breakaway_ok": None,
        "silent_breakaway_ok": None,
        "other_jobs_risk": None,
        "win32_error": {
            "is_process_in_job": membership_error,
            "query_information_job_object": query_error,
        },
        "verdict": _JOB_VERDICT_API_UNAVAILABLE,
    }
    if values.get("api") != "available":
        return reading
    if membership_error is not None:
        reading["verdict"] = _JOB_VERDICT_MEMBERSHIP_FAILED
        return reading
    membership = values.get("in_job")
    if not isinstance(membership, bool):
        reading["verdict"] = _JOB_VERDICT_MEMBERSHIP_FAILED
        return reading
    reading["in_job"] = membership
    if not membership:
        # Conclusive: a process in no job cannot be killed by a job closing.
        reading["queried_job_kill_on_close"] = False
        reading["breakaway_ok"] = False
        reading["silent_breakaway_ok"] = False
        reading["other_jobs_risk"] = "none"
        reading["verdict"] = _JOB_VERDICT_NO_JOB
        return reading
    reading["other_jobs_risk"] = "unknown"
    if query_error is not None:
        reading["verdict"] = _JOB_VERDICT_QUERY_FAILED
        return reading
    flags = values.get("limit_flags")
    if isinstance(flags, bool) or not isinstance(flags, int) or flags < 0:
        reading["verdict"] = _JOB_VERDICT_QUERY_FAILED
        return reading
    reading["limit_flags"] = f"0x{flags:08X}"
    reading["queried_job_kill_on_close"] = bool(
        flags & _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    reading["breakaway_ok"] = bool(flags & _JOB_OBJECT_LIMIT_BREAKAWAY_OK)
    reading["silent_breakaway_ok"] = bool(
        flags & _JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK
    )
    reading["verdict"] = (
        _JOB_VERDICT_KILL_ON_CLOSE
        if reading["queried_job_kill_on_close"]
        else _JOB_VERDICT_ANCESTORS_UNKNOWN
    )
    return reading


def _parent_image_name(ppid: int) -> str | None:
    """Basename of the spawner's image, or None when it cannot be read.

    Attribution only (it says whether a session host or a shell launched this
    daemon). A ppid that already died and was reused would name the wrong image,
    so the DISCRIMINATOR is the job's limit flags, never this field.
    """
    try:
        path = orphan_guard.full_image_path_of(int(ppid))
    except Exception:
        return None
    if not isinstance(path, str) or not path:
        return None
    return os.path.basename(path)


def build_daemon_started_event(
    *,
    pid: int,
    ppid: int,
    parent_image: str | None,
    spawn_branch: str,
    job: dict[str, object],
    parent_death_armed: bool,
    idle_timeout_s: float,
    listen_port: int,
) -> dict[str, object]:
    """The one row a daemon that reaches LISTEN writes about how it got there."""
    return {
        "event": "daemon_started",
        "reason": "daemon_start",
        "duration_s": 0.0,
        "decision": "observed",
        "pid": int(pid),
        "ppid": int(ppid),
        "parent_image": parent_image,
        "spawn_branch": spawn_branch,
        "job": job,
        "parent_death_armed": bool(parent_death_armed),
        "idle_timeout_s": float(idle_timeout_s),
        "listen_port": int(listen_port),
    }


def build_daemon_stopping_event(
    *, reason: str, pid: int, uptime_s: float
) -> dict[str, object]:
    """The counterpart row, carrying the motive the code actually knows.

    A daemon_started with no daemon_stopping is COMPATIBLE WITH a termination
    nobody observed -- killed with the job that owns it, host crash, power cut --
    but it is not an attribution: the same gap appears if the audit sink never
    landed the row within its budget, or if the process died between closing the
    port and the append. It narrows the question; it does not answer it.
    """
    return {
        "event": "daemon_stopping",
        "reason": reason,
        "duration_s": max(0.0, float(uptime_s)),
        "decision": "release_port_and_exit",
        "pid": int(pid),
    }


def record_daemon_event(
    event: dict[str, object],
    *,
    writer: Any | None = None,
    daemon_generation: str | None = None,
    log: Callable[[str], None] = _noop,
    budget_s: float | None = None,
) -> bool:
    """Append ``event`` to the durable audit log; True only when it landed.

    Best-effort BY CONTRACT. Every failure -- no runtime root, an unwritable
    audit directory, a payload the writer rejects -- is swallowed and reported
    through the return value, because a daemon that refused to start when its log
    is broken would trade a diagnosable outage for an undiagnosable one.

    With ``budget_s`` the append also stops being able to BLOCK the caller: it
    runs on a worker and the caller waits at most that long. Swallowing
    exceptions is not enough for that, because the writer's lock has no timeout
    and any other producer of this process can hold it.
    """
    name = event.get("event") if isinstance(event, dict) else None

    def _write() -> bool:
        try:
            sink = writer
            if sink is None:
                if not daemon_generation:
                    return False
                from dayz_mcp.server_cli import current_instance_token

                sink = JsonlAuditWriter(
                    RuntimePaths.for_token(current_instance_token()),
                    daemon_generation,
                )
            return sink.write(event) is True
        except Exception as error:
            log(f"DAEMON: audit event {name!r} not recorded: {type(error).__name__}")
            return False

    if budget_s is None:
        return _write()
    outcome: list[bool] = []
    try:
        worker = threading.Thread(
            target=lambda: outcome.append(_write()),
            name="daemon-audit-event",
            daemon=True,
        )
        worker.start()
        worker.join(timeout=max(0.0, float(budget_s)))
    except Exception as error:
        # Thread.start() re-raises the OS failure to create a thread, and the
        # whole point of this function is that observability is never fatal: a
        # daemon that has already bound its port must not die because it could
        # not spawn a logger.
        log(f"DAEMON: audit event {name!r} not recorded: {type(error).__name__}")
        return False
    if worker.is_alive():
        log(
            f"DAEMON: audit event {name!r} exceeded its "
            f"{float(budget_s):.1f}s budget; continuing without it"
        )
        return False
    return bool(outcome) and outcome[0] is True


def _record_daemon_started(
    *,
    state: Any,
    daemon_generation: str,
    idle_timeout_s: float,
    listen_port: int,
    log: Callable[[str], None] = _noop,
) -> bool:
    """Compose and persist the startup row, with every step inside the guard.

    The Win32 probe, the marker read, the parent lookup and the write itself are
    all in here: a daemon that has already bound its port must never fail because
    of a diagnostic, so the only outcome of a broken record is a False and a log
    line.
    """
    try:
        ppid = os.getppid()
        event = build_daemon_started_event(
            pid=os.getpid(),
            ppid=ppid,
            parent_image=_parent_image_name(ppid),
            spawn_branch=read_spawn_branch(ppid=ppid),
            job=describe_job_object(_job_object_raw()),
            parent_death_armed=DAEMON_PARENT_DEATH_ARMED,
            idle_timeout_s=idle_timeout_s,
            listen_port=listen_port,
        )
    except Exception as error:
        log(f"DAEMON: startup record not composed: {type(error).__name__}")
        return False
    return record_daemon_event(
        event,
        writer=getattr(state, "audit_writer", None),
        daemon_generation=daemon_generation,
        log=log,
        budget_s=DAEMON_EVENT_WRITE_BUDGET_S,
    )


def _record_daemon_stopping(
    *,
    state: Any,
    daemon_generation: str,
    reason: str,
    uptime_s: float,
    log: Callable[[str], None] = _noop,
) -> bool:
    """Same guard for the shutdown row. It is written BEFORE the stop event is
    set: the watchdog thread that calls this is a daemon thread, so releasing the
    main thread first could kill the append half-way through."""
    try:
        event = build_daemon_stopping_event(
            reason=reason, pid=os.getpid(), uptime_s=uptime_s
        )
    except Exception as error:
        log(f"DAEMON: shutdown record not composed: {type(error).__name__}")
        return False
    return record_daemon_event(
        event,
        writer=getattr(state, "audit_writer", None),
        daemon_generation=daemon_generation,
        log=log,
        budget_s=DAEMON_EVENT_WRITE_BUDGET_S,
    )


def run_daemon(config: Any, *, stop: threading.Event | None = None) -> int:
    from dayz_mcp.instance_context import (
        InstanceSelectionError,
        RootWriterLease,
        reject_conflicting_environment,
    )

    token = getattr(config, "instance_token", None)
    port = int(getattr(config, "port", 8765))
    game_path = getattr(config, "game_path", None)
    if getattr(config, "key", None) is None:
        read_key(_required_keyfile(config))
    log = _log_sink(config)
    try:
        from dayz_mcp.server_cli import bind_instance_context

        bind_instance_context(token, game_path, replace=True)
        reject_conflicting_environment(token, port, game_path)
    except InstanceSelectionError:
        log("DAEMON: instance environment conflicts with the selector")
        return DAEMON_STARTUP_CONTENDED
    paths = RuntimePaths.for_token(token)
    lease = RootWriterLease(paths.root)
    if not lease.try_acquire():
        log("DAEMON: state root already has a writer")
        return DAEMON_STARTUP_CONTENDED
    try:
        return _run_daemon_body(config, stop=stop, runtime_paths=paths)
    finally:
        lease.release()


def _run_daemon_body(
    config: Any,
    *,
    stop: threading.Event | None = None,
    runtime_paths: RuntimePaths | None = None,
) -> int:
    daemon_started_at = time.monotonic()
    startup_deadline = daemon_started_at + validated_startup_budget_s()
    log = _log_sink(config)
    key = config.key if getattr(config, "key", None) is not None else read_key(_required_keyfile(config))
    port = int(getattr(config, "port", 8765))
    daemon_generation = uuid.uuid4().hex
    expected_executable = orphan_guard.full_image_path_of(os.getpid())
    if not expected_executable or not os.path.isabs(expected_executable):
        raise RuntimeError("daemon_process_image_unavailable")
    expected_argv = build_daemon_argv(config, python=sys.executable)
    expected_cwd = daemon_runtime_cwd()

    def healthy(generation: str | None = None) -> bool:
        return orphan_guard.probe_status_healthy(
            port,
            key,
            deadline=startup_deadline,
            expected_generation=generation,
            expected_executable=expected_executable,
            expected_argv=expected_argv,
            expected_cwd=expected_cwd,
        )

    # Discovery: if a healthy daemon already owns the port, do not spawn a rival.
    if healthy():
        log(f"DAEMON: a healthy daemon already owns 127.0.0.1:{port}; exiting")
        return 0
    if time.monotonic() >= startup_deadline:
        log("DAEMON: startup deadline expired during discovery")
        return DAEMON_STARTUP_CONTENDED

    paths = runtime_paths or RuntimePaths.for_token(
        getattr(config, "instance_token", None)
    )
    with daemon_startup_election(paths) as elected:
        if not elected:
            if healthy():
                log(f"DAEMON: elected winner owns 127.0.0.1:{port}; exiting")
                return 0
            log("DAEMON: startup election is owned but no healthy daemon is available")
            return DAEMON_STARTUP_CONTENDED

        if time.monotonic() >= startup_deadline:
            log("DAEMON: startup deadline expired during election")
            return DAEMON_STARTUP_CONTENDED

        # Re-probe while holding the global runtime-root election.  This covers a
        # winner that became healthy between discovery and lock acquisition.
        if healthy():
            log(f"DAEMON: a healthy daemon won 127.0.0.1:{port}; exiting")
            return 0

        try:
            _ensure_identity_migration_after_candidate_drain(
                config, deadline=startup_deadline
            )
        except TimeoutError:
            log("DAEMON: startup deadline expired during identity migration")
            return DAEMON_STARTUP_CONTENDED
        except DaemonPythonNotApproved as error:
            log(_python_not_approved_line(error))
            return DAEMON_PYTHON_NOT_APPROVED

        state = build_server_state(
            config,
            key,
            daemon_generation=daemon_generation,
            activate_coordination=False,
        )
        status_provider = make_status_provider(config, state)

        try:
            httpd = _bind_with_reclaim(
                port,
                key,
                state,
                log,
                status_provider,
                deadline=startup_deadline,
                expected_executable=expected_executable,
                expected_argv=expected_argv,
                expected_cwd=expected_cwd,
            )
        except TimeoutError:
            log("DAEMON: startup deadline expired during bind/reclaim")
            return DAEMON_STARTUP_CONTENDED
        if httpd is None:
            if healthy():
                log(
                    f"DAEMON: another healthy daemon won 127.0.0.1:{port}; exiting"
                )
                return 0
            log(
                f"DAEMON: 127.0.0.1:{port} remains live but unavailable after bind"
            )
            return DAEMON_STARTUP_CONTENDED

        try:
            _activate_server_coordination(
                state,
                daemon_generation,
                deadline=startup_deadline,
                instance_token=getattr(config, "instance_token", None),
                game_path=_lifecycle_game_path(config),
            )
        except TimeoutError:
            httpd.server_close()
            log("DAEMON: startup deadline expired during coordination activation")
            return DAEMON_STARTUP_CONTENDED
        except Exception:
            httpd.server_close()
            raise

        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        thread.start()
        if not _status_accredits_generation(
            port,
            key,
            daemon_generation,
            deadline=startup_deadline,
            expected_executable=expected_executable,
            expected_argv=expected_argv,
            expected_cwd=expected_cwd,
        ):
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=1.0)
            log("DAEMON: status did not accredit the elected generation")
            return DAEMON_STARTUP_CONTENDED
        host, bound_port = httpd.server_address

    idle_timeout_s = float(getattr(config, "idle_timeout_s", 1800.0))
    log(f"DAEMON LISTEN host={host} port={bound_port} idle_timeout={idle_timeout_s:.0f}s")

    # fb-20260901-225325-76dd: the single point EVERY daemon that reaches LISTEN
    # passes through, so exactly one row per live daemon. It is written after the
    # port is bound and the generation accredited, and it cannot fail the startup.
    listening_started_at = time.monotonic()
    _record_daemon_started(
        state=state,
        daemon_generation=daemon_generation,
        idle_timeout_s=idle_timeout_s,
        listen_port=int(bound_port),
        log=log,
    )

    stop = threading.Event() if stop is None else stop
    stop_declaration = threading.Lock()
    stop_declared: list[bool] = [False]
    release_drain_lock = threading.Lock()
    release_drain_thread: list[threading.Thread | None] = [None]
    release_drain_deadline: list[float] = [0.0]
    release_drain_outcome: dict[str, object] = {}

    def declare_stop(reason: str) -> None:
        """At most ONE daemon_stopping row per daemon, whoever arrives first.

        The idle watchdog, the SIGINT arm and a normal return from stop.wait()
        all pass through here, so an orderly exit ATTEMPTS its row exactly once.
        An attempt is not a guarantee, and deliberately so: the append runs on a
        worker with a wait budget, and a process that exits while the audit lock
        is held drops it (measured -- an orderly idle shutdown under a held lock
        left zero rows). A missing row therefore means "no orderly shutdown was
        RECORDED", which is weaker than "no orderly shutdown happened". The
        budget is worth more than the row: a daemon that hangs on its own log is
        the failure this record exists to explain.
        """
        with stop_declaration:
            if stop_declared[0]:
                return
            stop_declared[0] = True
        http_capture = getattr(state, "http_capture", None)
        if http_capture is not None:
            try:
                http_capture.close()
            except Exception:
                pass
        lifecycle = getattr(state, "lifecycle", None)
        if lifecycle is not None:
            try:
                lifecycle.stop_launch_focus("daemon_stopping")
            except Exception:
                pass
        _record_daemon_stopping(
            state=state,
            daemon_generation=daemon_generation,
            reason=reason,
            uptime_s=time.monotonic() - listening_started_at,
            log=log,
        )

    def stop_coordinator_releases() -> None:
        coordinator = getattr(state, "coordination", None)
        if coordinator is None:
            return
        try:
            with release_drain_lock:
                drain_thread = release_drain_thread[0]
                if drain_thread is None:
                    bound = coordinator.release_stop_timeout_s
                    deadline = time.monotonic() + bound

                    def drain() -> None:
                        try:
                            done = coordinator.stop_releases(bound)
                        except Exception:
                            with release_drain_lock:
                                release_drain_outcome["failed"] = True
                        else:
                            with release_drain_lock:
                                release_drain_outcome["done"] = done

                    drain_thread = threading.Thread(
                        target=drain,
                        name="dayz-mcp-release-drain",
                        daemon=True,
                    )
                    release_drain_thread[0] = drain_thread
                    release_drain_deadline[0] = deadline
                    try:
                        drain_thread.start()
                    except Exception:
                        release_drain_thread[0] = None
                        raise
                    first = True
                else:
                    deadline = release_drain_deadline[0]
                    first = False
            drain_thread.join(max(0.0, deadline - time.monotonic()))
            with release_drain_lock:
                failed = bool(release_drain_outcome.get("failed"))
                done = release_drain_outcome.get("done")
            if first and not failed and (
                drain_thread.is_alive() or done is not True
            ):
                # A thread of its own writes the line: the log can block, so
                # the caller returns at its budget whether it landed or not.
                def write_drain_line() -> None:
                    try:
                        log(
                            "DAEMON: the lease release drain had not ended "
                            "by its deadline at exit"
                        )
                    except Exception:
                        # The line is lost. Left to threading.excepthook, its
                        # traceback would go to stderr from this daemon thread.
                        pass

                log_thread = threading.Thread(
                    target=write_drain_line,
                    name="dayz-mcp-release-drain-log",
                    daemon=True,
                )
                log_thread.start()
                log_thread.join(DAEMON_EVENT_WRITE_BUDGET_S)
        except Exception:
            pass

    def on_idle(reason: str = "idle") -> None:
        if reason == "idle":
            log("DAEMON: idle (no game polls, no client requests); releasing port and exiting")
        else:
            log(f"DAEMON: stopping ({reason}); releasing port and exiting")
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        stop_coordinator_releases()
        declare_stop(reason)
        stop.set()

    if idle_timeout_s and idle_timeout_s > 0:
        poll_interval = min(60.0, max(5.0, idle_timeout_s / 4.0))
        orphan_guard.install_idle_watchdog(
            idle_seconds=_make_idle_seconds(state, time.monotonic()),
            timeout_s=idle_timeout_s,
            on_idle=on_idle,
            log=log,
            poll_interval=poll_interval,
            stop=stop,
        )

    if state.lifecycle is not None:
        if os.name != "nt":
            # Here, not in linux_compat: that module is in the launcher's closure,
            # and these reach the process scan and the game launchers.
            from dayz_mcp import linux_windows

            linux_windows.install()
        input_fns = input_activity.real_win32()
        from dayz_mcp import coordination_auto_repair

        # b01b: the same thread that retires dead runs also repairs, by itself,
        # the audited grant fault that has nobody left on the box. The tick
        # only acts when every condition of coordination_auto_repair holds.
        def _auto_repair_tick() -> None:
            coordination_auto_repair.maybe_repair(state, log=log)

        install_run_reaper(
            state.lifecycle,
            log=log,
            stop=stop,
            on_tick=_auto_repair_tick,
        )
        install_input_sampler(
            state.lifecycle, input_fns, log=log, stop=stop
        )
        install_idle_warden(
            state.lifecycle,
            state.lifecycle.coordinator,
            state,
            paths.root / IDLE_WARDEN_SETTINGS_NAME,
            generation=daemon_generation,
            log=log,
            stop=stop,
            sample_input=(
                None
                if input_fns is None
                else lambda: input_activity.take_sample(input_fns, time.time())
            ),
        )

    # Block until idle shutdown or external termination. No parent-death watchdog:
    # the daemon is meant to outlive the session that spawned it.
    try:
        stop.wait()
    except KeyboardInterrupt:
        on_idle("keyboard_interrupt")
        return 130
    stop_coordinator_releases()
    declare_stop("stop_signalled")
    return 0


# Spawning the daemon OUTSIDE the client's app container (2026-09-23). Claude Desktop
# and Codex are MSIX apps, and every process they start -- this client included --
# inherits the app's registry virtualization without having a package identity:
# HKCU writes land in the app's private hive (%LOCALAPPDATA%\Packages\<app>\
# SystemAppData\Helium\User.dat) and from then on shadow the real key for every
# process of that app. A daemon started here with Popen inherits it too, and so do
# the DayZ clients and the steam.exe it launches. Measured: Steam's ActiveProcess read
# pid 0 in the Claude app's hive while the real key held the live Steam, so
# evaluate_steam_session() returned steam_session_stale inside and passed outside;
# DayZ quits on the same stale view (SteamAPI_IsSteamRunning false); and each Steam
# restart or pid repair made from inside wrote into that hive, which is how the shadow
# was born. WMI's Win32_Process.Create starts the process from WmiPrvSE: outside the
# app's virtualization and outside any job of this session, in the same user and
# interactive session, with the user's default environment (the Claude/Codex session
# variables are not carried over). Its console is created hidden. No spawn marker is
# planted: ProcessStartupInformation.EnvironmentVariables REPLACES the environment
# block rather than extending it (measured), and through the venv redirector the
# marker already reads unknown_stale_marker on every Popen spawn in the audit log.
# The daemon's own identity checks look only at its immediate parent, the venv
# redirector, which is unchanged. WMI is reached in-process through COM (wmi_host,
# pywin32); no helper process runs. The console is hidden and the process gets its own
# group, as in the Popen branches. Any failure falls back to the Popen branches below;
# DAYZ_MCP_DAEMON_SPAWN_WMI=0 turns the WMI branch off.
DAEMON_SPAWN_WMI_ENV = "DAYZ_MCP_DAEMON_SPAWN_WMI"


def _wmi_create_process(command_line: str, cwd: str | None) -> tuple[int, int]:
    """(ReturnValue, ProcessId) of Win32_Process.Create (wmi_host)."""
    return wmi_host.create_process(command_line, cwd)


def _spawn_outside_app(
    argv: list[str], *, log: Callable[[str], None], cwd: str | None
) -> int | None:
    """Start ``argv`` through WMI, outside the app container; its pid, or None."""
    try:
        return_value, pid = _wmi_create_process(subprocess.list2cmdline(argv), cwd)
    except ImportError as exc:
        # A missing pywin32 is an installation defect, not a transient WMI failure:
        # name it so the fallback's inherited registry view is attributable (296b).
        log(
            f"SPAWN: WMI launch impossible, pywin32 missing ({exc}); the daemon cannot "
            "start outside this app's container and inherits its registry view. Re-run "
            "the dayz-mcp installer (requirements-mcp.txt declares pywin32); launching directly"
        )
        return None
    except Exception as exc:  # com_error and the like: fall back, never fail the spawn here
        log(f"SPAWN: WMI launch unavailable ({type(exc).__name__}: {exc}); launching directly")
        return None
    if return_value != 0 or pid <= 0:
        log(f"SPAWN: WMI launch failed (Win32_Process.Create returned {return_value}); launching directly")
        return None
    log(f"SPAWN: daemon pid={pid} created through WMI, outside this app's container and job")
    return pid


def spawn_detached(
    argv: list[str],
    *,
    log: Callable[[str], None] = _noop,
    cwd: str | None = None,
    outside_app: bool = False,
) -> int | None:
    """Launch ``argv`` as a detached background process that aims to survive this session.

    ``outside_app`` (Windows): try WMI first so the child runs outside the client's
    app container (see _spawn_outside_app's block comment); the Popen branches
    below remain the fallback. The daemon spawn asks for it; nothing else does.

    Returns the child pid, or None on failure. On Windows the child gets its own
    windowless console and process group, and tries to break away from the parent
    Job so Cowork/node closing does not kill it. CREATE_NO_WINDOW, not
    DETACHED_PROCESS and never the two OR'd together, which Windows resolves by
    ignoring CREATE_NO_WINDOW. Under DETACHED_PROCESS there is no console to
    inherit, so the venv redirector -- which creates the real interpreter with
    creationflags 0 -- allocates a private console for it and a conhost child to
    host it, leaving the wrapper outside that console and the daemon its sole
    member: a console close then delivers CTRL_CLOSE_EVENT to the daemon alone.
    Measured in vivo 2026-09-08; the console presented no desktop window, so the
    exposure is a closable console and a stray host process, not a visible window.
    If the job forbids breakaway the child stays job-bound and
    will die when the session's Job Object closes (KILL_ON_JOB_CLOSE); multi-session then
    degrades to "one owner at a time" — the next session's client re-spawns the daemon
    into its own job. Whether breakaway succeeds under Cowork is the in-vivo gate; each
    branch is logged so that gate is diagnosable rather than a black box.

    The branch is also planted in the child's environment (DAYZ_MCP_DAEMON_SPAWN_MARKER,
    branch plus this pid) because only the parent knows which Popen succeeded, and its
    log goes to a stderr nobody keeps: the child republishes it into the durable audit
    log at startup. The marker feeds a record and nothing else.
    """
    base_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "cwd": cwd,
    }
    if sys.platform != "win32":
        try:
            return subprocess.Popen(
                argv,
                start_new_session=True,
                env=_child_environment(SPAWN_BRANCH_POSIX_NEW_SESSION),
                **base_kwargs,
            ).pid
        except OSError as exc:
            log(f"SPAWN: failed to launch daemon: {exc}")
            return None

    if outside_app and os.environ.get(DAEMON_SPAWN_WMI_ENV, "1") != "0":
        pid = _spawn_outside_app(argv, log=log, cwd=cwd)
        if pid is not None:
            return pid

    detached = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    try:
        pid = subprocess.Popen(
            argv,
            creationflags=detached | _CREATE_BREAKAWAY_FROM_JOB,
            env=_child_environment(SPAWN_BRANCH_BREAKAWAY_OK),
            **base_kwargs,
        ).pid
        log(
            f"SPAWN: daemon pid={pid} created with CREATE_BREAKAWAY_FROM_JOB "
            "(an ancestor job that forbids breakaway can still hold it)"
        )
        return pid
    except OSError:
        # Breakaway denied (the job forbids it): the child stays IN this session's Job
        # Object. Under KILL_ON_JOB_CLOSE it dies with the session and the next client
        # re-spawns it — degraded multi-session, not the decoupled-daemon ideal. Logged
        # so the in-vivo gate can attribute a "daemon died with the session" outcome.
        log("SPAWN: CREATE_BREAKAWAY_FROM_JOB denied; daemon is job-bound and may die with this session")
    try:
        pid = subprocess.Popen(
            argv,
            creationflags=detached,
            env=_child_environment(SPAWN_BRANCH_JOB_BOUND),
            **base_kwargs,
        ).pid
        log(f"SPAWN: daemon pid={pid} launched job-bound (no breakaway)")
        return pid
    except OSError as exc:
        log(f"SPAWN: failed to launch daemon: {exc}")
        return None
