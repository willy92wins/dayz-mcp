"""Shared bridge policy helpers: version gate, status assembly, exec config.

Extracted from ``server.Runtime`` so the standalone daemon and the embedded
runtime share ONE source of truth for the version gate (R6 fail-closed), the
``/status`` payload shape, and the exec allowlist/audit. The broker split (daemon
owns the loopback, sessions proxy as clients) requires this policy to live where
both processes can import it, not buried in the embedded Runtime.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
else:
    _kernel32 = None


EXPECTED_BRIDGE_VERSION = "13"

# Peer version_state values that must block command delivery / enqueue.
BLOCKED_VERSION_STATES = {"legacy_blocked", "version_mismatch"}


def version_state_for(
    version: str | None,
    *,
    require_version: bool,
    expected_game_version: str | None,
    expected_bridge_version: str = EXPECTED_BRIDGE_VERSION,
) -> tuple[str, str]:
    """Classify a peer poll ``ver=`` string into (state, detail).

    Verbatim from the former ``Runtime._version_state_for`` so the daemon and the
    embedded runtime classify identically.
    """
    if version is None:
        if require_version:
            return "legacy_blocked", "poll did not include ver="
        return "legacy", "poll did not include ver="

    bridge_version, sep, game_version = version.partition("~")
    if not sep:
        return "version_mismatch", "ver= must be <bridge_version>~<game_version>"
    if bridge_version != expected_bridge_version:
        return "version_mismatch", f"bridge_version {bridge_version!r} != {expected_bridge_version!r}"
    if expected_game_version is not None and game_version != expected_game_version:
        return "version_mismatch", f"game_version {game_version!r} != {expected_game_version!r}"
    return "ok", "version accepted"


def _peer_status(
    snapshot: dict[str, Any],
    peer: str,
    *,
    require_version: bool,
    expected_game_version: str | None,
    expected_bridge_version: str,
) -> dict[str, Any]:
    peer_snapshot = snapshot["peers"].get(peer) or {}
    version = peer_snapshot.get("version")
    last_poll_age_s = peer_snapshot.get("last_poll_age_s")
    observed_this_generation = last_poll_age_s is not None
    state, detail = version_state_for(
        version,
        require_version=require_version,
        expected_game_version=expected_game_version,
        expected_bridge_version=expected_bridge_version,
    )
    if not observed_this_generation:
        # Do not serve the computed/persisted verdict (legacy_blocked,
        # version_mismatch, "poll did not include ver=") as if this
        # generation observed a poll. Label the payload instead.
        state = "never_polled_this_generation"
        detail = "never_polled_this_generation"
    # M22 carrier (addendum enmienda 2026-09-03). M06 publishes the capability
    # census on the raw snapshot and M22 compares it against the registered
    # tools; this dict is the only thing between them, and it is built from a
    # fixed key set, so anything not named here dies here. The shape is kept
    # constant -- an older loopback with no census still yields a block that
    # says unknown, rather than a missing key each consumer has to guess about.
    capabilities = peer_snapshot.get("capabilities")
    if not isinstance(capabilities, dict):
        capabilities = {"state": "unknown", "reason": "absent", "announced_commands": []}
    return {
        "last_poll_age_s": last_poll_age_s,
        "queue_depth": peer_snapshot.get("queue_depth", 0),
        "capabilities": capabilities,
        "version": version,
        "version_state": state,
        "version_detail": detail,
        "observed_this_generation": observed_this_generation,
        "binding_state": peer_snapshot.get("binding_state"),
        "instance_prefix": peer_snapshot.get("instance_prefix"),
        "run_id": peer_snapshot.get("run_id"),
        "bound_last_poll_age_s": peer_snapshot.get("bound_last_poll_age_s"),
        "run_id": peer_snapshot.get("run_id"),
        "binding_token": peer_snapshot.get("binding_token"),
        "load": _peer_load(peer_snapshot.get("load")),
    }


LOAD_COUNTER_CAP = 2_000_000_000


def _peer_load(raw: Any) -> dict[str, int | float | None]:
    """Load counters from the last poll that announced them.

    Missing or malformed fields stay None. A peer that has never announced
    them (no mod, an unconfigured bridge that never polls, or an older PBO)
    is all None. This is not the four-state baseline: that round samples the
    server process the same way in every state, and it is still unmeasured.
    """
    source = raw if isinstance(raw, dict) else {}
    return {
        "init_attempts": _load_count(source.get("init_attempts")),
        "polls": _load_count(source.get("polls")),
        "last_poll_interval_s": _load_seconds(source.get("last_poll_interval_s")),
        "cmds": _load_count(source.get("cmds")),
        "cmd_bytes": _load_count(source.get("cmd_bytes")),
        "busy_ms": _load_count(source.get("busy_ms")),
        "last_cmds_per_poll": _load_count(source.get("last_cmds_per_poll")),
    }


def _load_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= LOAD_COUNTER_CAP:
        return None
    return value


def _load_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    if seconds < 0.0 or seconds != seconds or seconds == float("inf"):
        return None
    return seconds


# The in-game round records these four states with one observer. The observer
# is the server process CPU sample already attached to a launch
# (user_100ns + kernel_100ns over one window). It is not server_perf's entity
# census, which needs a configured bridge and cannot see "no mod".
LOAD_BASELINE_STATES = (
    "no_mod",
    "loaded_unconfigured",
    "configured_idle",
    "admin_load",
)
LOAD_BASELINE_OBSERVER = "server_process_cpu"


def empty_load_baseline_record() -> dict[str, Any]:
    """Shape of the four-state record. Every state is unmeasured (None)."""
    return {
        "observer": LOAD_BASELINE_OBSERVER,
        "states": {name: None for name in LOAD_BASELINE_STATES},
        "measured": False,
    }


def build_status(
    snapshot: dict[str, Any],
    *,
    require_version: bool,
    expected_game_version: str | None,
    expected_bridge_version: str = EXPECTED_BRIDGE_VERSION,
) -> dict[str, Any]:
    """Assemble the rich status dict (per-peer version_state + metadata) from a raw
    ``ServerState.status_snapshot()``. Shared by ``Runtime.status()`` and the
    daemon ``/status`` endpoint so embedded and client ``bridge_status`` agree.
    """
    server_peer = _peer_status(
        snapshot,
        "server",
        require_version=require_version,
        expected_game_version=expected_game_version,
        expected_bridge_version=expected_bridge_version,
    )
    client_peer = _peer_status(
        snapshot,
        "client",
        require_version=require_version,
        expected_game_version=expected_game_version,
        expected_bridge_version=expected_bridge_version,
    )
    # 37da: every connected player of the run has a row of its own, published as
    # "<peer>_peer" with its own version_state, in run order (players by index,
    # then the server). There is no fixed number of player rows: the daemon
    # names the peers it serves and this is their projection. The first two keep
    # their historical keys whatever the snapshot says.
    rows = {"server": server_peer, "client": client_peer}
    extra: dict[str, dict[str, Any]] = {}
    for peer in _status_peers(snapshot):
        if peer in rows:
            continue
        extra[peer] = _peer_status(
            snapshot,
            peer,
            require_version=require_version,
            expected_game_version=expected_game_version,
            expected_bridge_version=expected_bridge_version,
        )
    rows.update(extra)
    payload = {
        "server_peer": rows["server"],
        "client_peer": rows["client"],
        "results_pending": snapshot["results_pending"],
        "server_version": expected_bridge_version,
        "expected_game_version": expected_game_version,
        "require_version": require_version,
        "daemon_generation": snapshot.get("daemon_generation"),
    }
    for peer, row in extra.items():
        payload[f"{peer}_peer"] = row
    payload["version_state"] = {
        peer: rows[peer]["version_state"] for peer in _status_peers(snapshot)
    }
    if snapshot.get("no_bridge") is True:
        payload["no_bridge"] = True
    fence = snapshot.get("fence")
    if isinstance(fence, dict):
        payload["fence"] = fence
    generation = snapshot.get("daemon_generation")
    if isinstance(generation, str) and generation:
        payload["daemon_generation"] = generation
    return payload


def _peer_payload_order(name: object) -> tuple[int, int, int]:
    """Run order of a peer row: players by index, then the server.

    core does not import loopback (loopback imports core), so the rule is
    restated here for the one thing this module decides: the order of the rows
    it publishes. 37da fase 3: there is no fixed number of players.
    """

    if name == "server":
        return (2, 0, 0)
    if name == "client":
        return (0, 1, 0)
    if isinstance(name, str) and name.startswith("client"):
        digits = name[len("client") :]
        if digits.isdigit():
            return (0, 2, int(digits))
    return (1, 0, 0)


def _status_peers(snapshot: dict[str, Any]) -> list[str]:
    peers = snapshot.get("peers")
    names = set(peers) if isinstance(peers, dict) else set()
    # Every caller of bridge_status reads these two; a snapshot without them is
    # still answered with the empty row the old fixed shape produced.
    names.update({"server", "client"})
    return sorted(names, key=_peer_payload_order)


def _filetime_100ns(stamp: Any) -> int:
    return (int(stamp.dwHighDateTime) << 32) + int(stamp.dwLowDateTime)


def read_process_cpu_times(pid: object) -> dict[str, int] | None:
    """Cumulative CPU times for one pid, or None when the pid cannot be sampled.

    One GetProcessTimes reading is not a utilization rate: the consumer has to
    subtract two samples. This function never invents a percentage.

    A process that has already exited still answers OpenProcess and
    GetProcessTimes while a handle remains open; its totals are frozen. A
    fresh sampled_at_ns on those totals would look like a live idle process,
    so a non-zero exit time is not a sample. created_100ns is the pid-recycle
    discriminator: two samples with the same pid and a different creation
    time are not the same process.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if os.name != "nt" or _kernel32 is None:
        return None
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        if _filetime_100ns(exited) != 0:
            return None
        return {
            "user_100ns": _filetime_100ns(user),
            "kernel_100ns": _filetime_100ns(kernel),
            "created_100ns": _filetime_100ns(created),
            "sampled_at_ns": time.time_ns(),
        }
    finally:
        _kernel32.CloseHandle(handle)


_FILETIME_EPOCH_OFFSET_S = 11644473600.0
# The record stamps whole microseconds at best and the two clocks are read at
# different moments; a second is wide enough to survive that and far narrower
# than any plausible pid reuse on the same machine.
_CREATION_MATCH_TOLERANCE_S = 1.0


def _creation_matches(sample: dict[str, int], recorded: object) -> bool:
    """Does this sample belong to the process the record is about?

    ``read_process_cpu_times`` already documents ``created_100ns`` as the
    pid-recycle discriminator, but it can only compare a sample against another
    sample -- and once the pid has been reused, BOTH samples belong to the new
    process and agree with each other. The registered creation time is the only
    thing that still points at the process the run actually launched.

    Unverifiable is not the same as fine: an absent or malformed stamp returns
    False, so the row goes out with no ``cpu`` key instead of one that may
    belong to a stranger.
    """
    if not isinstance(recorded, str) or not recorded:
        return False
    created = sample.get("created_100ns")
    if not isinstance(created, int) or created <= 0:
        return False
    try:
        stamp = datetime.fromisoformat(recorded.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    sampled_epoch_s = created / 1e7 - _FILETIME_EPOCH_OFFSET_S
    return abs(sampled_epoch_s - stamp.timestamp()) <= _CREATION_MATCH_TOLERANCE_S


def attach_lifecycle_cpu_signals(lifecycle: dict[str, Any]) -> dict[str, Any]:
    """Copy lifecycle.public_status() and hang raw CPU times on each process.

    The pid already lives on the ProcessRecord; this does not scan the process
    table. A process that cannot be sampled is left without a ``cpu`` key
    rather than given a zero that would look like idle rendering, and so is one
    whose sampled creation time does not match the one the record registered.
    """
    if not isinstance(lifecycle, dict):
        return lifecycle
    runs = lifecycle.get("runs")
    if not isinstance(runs, list):
        return lifecycle
    attached_runs: list[Any] = []
    for run in runs:
        if not isinstance(run, dict):
            attached_runs.append(run)
            continue
        processes = run.get("processes")
        if not isinstance(processes, list):
            attached_runs.append(run)
            continue
        attached_processes: list[Any] = []
        for process in processes:
            if not isinstance(process, dict):
                attached_processes.append(process)
                continue
            row = dict(process)
            sample = read_process_cpu_times(process.get("pid"))
            if sample is not None and _creation_matches(
                sample, process.get("creation_time_utc")
            ):
                row["cpu"] = sample
            attached_processes.append(row)
        attached_run = dict(run)
        attached_run["processes"] = attached_processes
        attached_runs.append(attached_run)
    attached = dict(lifecycle)
    attached["runs"] = attached_runs
    return attached


def load_exec_allowlist(path: str | None) -> set[str]:
    """Load the exec allowlist JSON. ``utf-8-sig`` tolerates a BOM that Windows
    editors prepend, which plain utf-8 choked on at startup."""
    if path is None:
        return set()
    with open(path, "r", encoding="utf-8-sig") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list) or not all(isinstance(item, str) for item in payload):
        raise ValueError("--exec-allowlist must be a JSON list of strings")
    return set(payload)


def make_exec_auditor(audit_path: Path) -> Callable[[str, str, str, int | None], None]:
    """Return an ExecAudit callable that appends a JSONL audit entry. Matches the
    loopback ``ExecAudit`` signature ``(expr, verdict, main_fn, command_id)``."""

    def audit(expr: str, verdict: str, main_fn: str = "", command_id: int | None = None) -> None:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        entry: dict[str, Any] = {
            "ts_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "expr": expr,
            "main_fn": main_fn,
            "verdict": verdict,
        }
        if command_id is not None:
            entry["command_id"] = command_id
        with audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")

    return audit


# world_spawn flag policy. server.py's tool and loopback's ingress schema
# both check it (fb-20260822-191204-6ce4), so it lives here, next to the
# other policy both processes import.
# Vanilla ECE_* from centraleconomy.c. world_spawn flags=0 is the documented
# surface default (bridge applies ECE_PLACE_ON_SURFACE). Non-zero values must
# match MCPBridge.IsAllowedSpawnFlags; ECE_KEEPHEIGHT / ECE_NOLIFETIME are
# engine-defined but not in that allowlist (Enforce widening is out of scope).
ECE_TRACE = 4
ECE_CREATEPHYSICS = 1024
ECE_INITAI = 2048
ECE_EQUIP_ATTACHMENTS = 8192
ECE_PLACE_ON_SURFACE = 1060
ECE_KEEPHEIGHT = 524288
ECE_NOLIFETIME = 4194304
ECE_NOPERSISTENCY_WORLD = 8388608
ECE_KEEPHEIGHT_NOLIFETIME = ECE_KEEPHEIGHT | ECE_NOLIFETIME  # 4718592
WORLD_SPAWN_ALLOWED_EXTRA_FLAGS = (
    ECE_INITAI | ECE_EQUIP_ATTACHMENTS | ECE_NOPERSISTENCY_WORLD | ECE_CREATEPHYSICS
)


def is_allowed_spawn_flags(flags: int) -> bool:
    """True when world_spawn will not return bad_flags for this ECE mask.

    Mirrors MCPBridge.IsAllowedSpawnFlags, plus flags==0 which ValidateSpawnArgs
    accepts as the ECE_PLACE_ON_SURFACE default.
    """
    if flags == 0:
        return True
    no_pathgraph_flags = ECE_CREATEPHYSICS | ECE_TRACE
    if flags == no_pathgraph_flags:
        return True
    if (flags & ECE_PLACE_ON_SURFACE) != ECE_PLACE_ON_SURFACE:
        return False
    extra_flags = flags - ECE_PLACE_ON_SURFACE
    return (extra_flags | WORLD_SPAWN_ALLOWED_EXTRA_FLAGS) == WORLD_SPAWN_ALLOWED_EXTRA_FLAGS
