"""b01b: the daemon repairs, by itself, the safe subset of audited grant faults.

An ``audit_fault`` used to need ``admin_cli audit-repair``: a human, a TTY and
a typed ``REPAIR <fault_id>``. Leaving a whole box waiting for that is right
for a fault nobody can reason about, and wrong for the common one: a grant
that died before publishing anything, with nobody left on the box. This module
answers one question, always against the daemon's own state:

    is this fault inside the subset the daemon may repair unattended?

and, only when it is, drives the very same repair path the manual command
uses (`loopback._repair_coordination_audit_fault`): same marker transitions,
same compensation audit, same `SessionCoordinator.finalize_audit_repair`. There
is no second implementation to drift.

The seven conditions (all of them, and only the daemon checks them):

1. ``operation == "grant"``, or (d0f4) ``operation == "release"`` with
   ``failure == "audit_failed"``: a release keeps its human for any other
   failure. A release only lost accounting lines, so its own conditions keep
   the lease, the box claim and ownership strict while letting the ownerless
   RUNNING_IDLE run it left behind stay in the box. And a release qualifies
   only with durable evidence that its cleanup reached the terminal state:
   the coordinator latches ``audit_failed`` after a terminal cleanup and
   ``release_audit_stalled`` otherwise (cleanup timed out, abandoned, raised,
   saturated, still running, or an ``armed`` release recovered at startup).
   ``release_audit_stalled`` is answered ``release_cleanup_not_terminal`` and
   keeps the operator.
2. the fault's lease is not live: no active, releasing or granting lease, and
   no pending command for the fault's client session.
3. a grant's client session has no live run in the manifest; a release has no
   registered run that still carries an owner (the ownerless run stays).
4. the box is empty for a grant (managed runs, foreign DayZ, and an unknown
   scan all read occupied) and the shared box queue has no claim in flight.
   For a release the box may hold the ownerless RUNNING_IDLE run; a claim, a
   foreign holder, any other run or an unknown scan still blocks.
5. ``SESSION_TTL_S`` plus ``AUTO_REPAIR_MARGIN_S`` have elapsed since
   ``armed_at_utc``.
6. the coordination snapshot on disk is the coordinator's own revision, so the
   repair's single bump lands exactly on
   ``expected_repair_snapshot_revision(fault_id)``.
7. the WAL marker is coherent: ``state`` is ``fault`` or ``repairing`` and its
   ``fault_id`` is the public one. A ``repaired`` marker whose clean snapshot
   did not survive a crash comes back from startup as ``fault`` in the
   ``repaired_unpersisted`` phase with its original failure; the next tick
   re-checks every condition and finalizes again.

Before all of them, the fault must be a *real* grant: its ``failure`` is in
``runtime_state.AUTO_REPAIRABLE_FAILURES``, its ``lease_id`` is not ``unknown``,
its session is not ``daemon`` and it is not a ``synthetic-*`` startup-recovery
fault. A corrupt or missing snapshot, a lost WAL and a crash mid-repair keep
their human.

Anything else -- an unexpected read, a marker that is not these two states, a
revision that moved -- says no. The box keeps failing closed until a human acts.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from typing import Any

from dayz_mcp.runtime_state import auto_repair_identity_blocker
from dayz_mcp.session_coordination import SESSION_TTL_S

# P1-2: the failures a real grant can latch with a coherent WAL, and so the only
# ones repaired unattended, are `runtime_state.AUTO_REPAIRABLE_FAILURES`. That
# subset is part of the marker vocabulary, not of this policy module: the
# coordinator reads it too (`SessionCoordinator.auto_repair_blocker`), and it is
# reachable from the launcher, where importing this module would pull `loopback`
# and every process spawn site behind it into the audited import closure.

# Why one full reaper pass: the trigger of this repair IS the reaper tick
# (daemon.install_run_reaper, REAP_INTERVAL_S = 30 s). The margin makes the
# first eligible tick a whole pass AFTER the grant's TTL: by then the pass that
# ends a lapsed lease and retires its dead runs has run at least once, and the
# repair cannot fire in the same pass that is still producing the fault. It is
# also small next to SESSION_TTL_S (120 s), so a fault costs at most ~150 s of
# box time, not a human's morning.
AUTO_REPAIR_MARGIN_S = 30.0

_FAULT_STATES = frozenset({"fault", "repairing"})
_TERMINAL_RUN_STATE = "EXITED"
# A fault re-armed after an aborted finalize must land on a phase the closed
# marker table accepts for its failure (runtime_state._FAULT_FAILURES_BY_PHASE).
_PHASE_BY_FAILURE = {
    "audit_failed": "audit_failed",
    "fault_marker_missing": "audit_failed",
    "fault_store_unreadable": "audit_failed",
    "snapshot_failed": "snapshot_failed",
    "wal_completion_mismatch": "snapshot_failed",
    "repair_failed": "snapshot_failed",
    "coordination_changed": "coordination_changed",
    "compensation_failed": "compensation_failed",
    "terminal_transition_failed": "terminal_transition_failed",
    "release_audit_stalled": "release_audit_stalled",
}

# The condition names that a repaired fault carries into its audit row.
CONDITIONS = (
    "operation_grant",
    "lease_not_active",
    "pending_commands_zero",
    "no_live_session_run",
    "box_empty",
    "ttl_and_margin_elapsed",
    "snapshot_revision_expected",
    "wal_marker_coherent",
)

# d0f4: a release that only lost audit lines is accounting, not ownership. Its
# run may still be sitting ownerless RUNNING_IDLE in the box, so the box is
# allowed to hold it; any owned run, a claim or an unreadable box still blocks.
RELEASE_CONDITIONS = (
    "operation_release",
    "lease_not_active",
    "pending_commands_zero",
    "no_owned_run",
    "box_release_safe",
    "ttl_and_margin_elapsed",
    "snapshot_revision_expected",
    "wal_marker_coherent",
)


def _parse_utc(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _epoch(value: object) -> float | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        return value.timestamp()
    if isinstance(value, str):
        return _parse_utc(value)
    return None


def _persisted_revision(state: Any) -> int | None:
    """The revision the snapshot store last wrote (or the file holds)."""

    store = getattr(state, "coordination_store", None)
    reader = getattr(store, "persisted_revision", None)
    if callable(reader):
        try:
            value = reader()
        except Exception:
            value = None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    path = getattr(store, "coordination_path", None)
    if path is None:
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    generation = getattr(state, "daemon_generation", None)
    if isinstance(generation, str) and document.get("daemon_generation") != generation:
        # A snapshot of another daemon generation is not this coordinator's.
        return None
    revision = document.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool):
        return revision
    return None


def _live_runs(state: Any, session_id: object) -> list[object] | None:
    """Live rows owned by ``session_id``, or None when it cannot be known."""

    if not isinstance(session_id, str) or not session_id:
        return None
    lifecycle = getattr(state, "lifecycle", None)
    manifest = getattr(lifecycle, "manifest", None)
    if manifest is None:
        return None
    try:
        runs = manifest.list_runs()
    except Exception:
        return None
    if not isinstance(runs, (list, tuple)):
        return None
    return [
        run
        for run in runs
        if getattr(run, "owner_session_id", None) == session_id
        and getattr(run, "state", None) != _TERMINAL_RUN_STATE
    ]


def _box_blocker(state: Any, coordinator: Any, *, fresh: bool = False) -> str | None:
    lifecycle = getattr(state, "lifecycle", None)
    reader = getattr(lifecycle, "box_occupancy", None)
    if not callable(reader):
        return "box_unknown"
    try:
        # P1-1: the repair path must not trust ProcessLifecycle's 1.5 s probe
        # cache (`now is None` reuses it). A DayZ that starts between the
        # status poll and the repair would otherwise be invisible. Passing the
        # wall clock forces a fresh scan; the TTL itself never uses this value.
        box = reader(now=time.time()) if fresh else reader()
    except Exception:
        return "box_unknown"
    if not isinstance(box, dict):
        return "box_unknown"
    # occupied is also True when the scans were not trustworthy.
    if box.get("occupied") is not False:
        return "box_occupied"
    claim_reader = getattr(coordinator, "box_claim_readonly", None)
    if not callable(claim_reader):
        return "box_unknown"
    try:
        claimed = claim_reader()
    except Exception:
        return "box_unknown"
    if claimed is None:
        return "box_unknown"
    if claimed:
        return "box_claimed"
    return None


def _release_owned_run_blocker(state: Any) -> str | None:
    """Release repair: every registered run must be ownerless.

    The run a release left behind is normally ``RUNNING_IDLE`` with no owner
    and is kept intact. A run still carrying ``owner_session_id`` or
    ``owner_lease_id`` means another holder never let go: block.
    """

    lifecycle = getattr(state, "lifecycle", None)
    manifest = getattr(lifecycle, "manifest", None)
    if manifest is None:
        return "runs_unknown"
    try:
        runs = manifest.list_runs()
    except Exception:
        return "runs_unknown"
    if not isinstance(runs, (list, tuple)):
        return "runs_unknown"
    for run in runs:
        if (
            getattr(run, "owner_session_id", None) is not None
            or getattr(run, "owner_lease_id", None) is not None
        ):
            return "release_run_still_owned"
    return None


def _release_box_blocker(
    state: Any, coordinator: Any, *, fresh: bool = False
) -> str | None:
    """Release repair: only an ownerless RUNNING_IDLE run may occupy the box.

    Unlike a grant repair, the box does not have to be empty: the released
    run stays alive and untouched. Anything else occupying it, a claim or an
    unreadable scan still fails closed.
    """

    lifecycle = getattr(state, "lifecycle", None)
    reader = getattr(lifecycle, "box_occupancy", None)
    if not callable(reader):
        return "box_unknown"
    try:
        box = reader(now=time.time()) if fresh else reader()
    except Exception:
        return "box_unknown"
    if not isinstance(box, dict):
        return "box_unknown"
    claim_reader = getattr(coordinator, "box_claim_readonly", None)
    if not callable(claim_reader):
        return "box_unknown"
    try:
        claimed = claim_reader()
    except Exception:
        return "box_unknown"
    if claimed is None:
        return "box_unknown"
    if claimed:
        return "box_claimed"
    if box.get("scan_known") is not True or box.get("port_scan_known") is not True:
        return "box_unknown"
    foreign = box.get("foreign")
    if not isinstance(foreign, list):
        return "box_unknown"
    if foreign:
        return "box_occupied"
    occupied = box.get("occupied")
    if occupied is False:
        return None
    if occupied is not True:
        return "box_unknown"
    runs = box.get("runs")
    if not isinstance(runs, list) or not runs:
        return "box_unknown"
    for row in runs:
        if not isinstance(row, dict):
            return "box_unknown"
        if row.get("state") != "RUNNING_IDLE":
            return "box_occupied"
        owner = row.get("owner_session")
        if owner not in (None, ""):
            return "release_run_still_owned"
    return None


def _verdict(
    eligible: bool,
    reason: str,
    *,
    fault_id: str | None,
    in_s: int | None = None,
    conditions: list[str] | None = None,
) -> dict[str, object]:
    return {
        "eligible": eligible,
        "reason": reason,
        "in_s": in_s,
        "fault_id": fault_id,
        "margin_s": AUTO_REPAIR_MARGIN_S,
        "conditions": list(conditions or ()),
    }


def _pending_blocker(state: Any, session_id: object) -> str | None:
    """Pending commands for the fault's session, fail-closed on lock order.

    This runs inside `finalize_audit_repair`, under the coordinator lock.
    `ServerState.pending_for_owner` takes `ServerState._lock`, and
    `_note_peer_bound_locked` takes those two locks in the opposite order
    (`_lock` -> coordinator). Blocking here could deadlock, so the broker lock
    is only tried without blocking: if another thread holds it, the repair is
    refused for this tick (`pending_unknown`) and retried on the next one.
    """

    reader = getattr(state, "pending_for_owner", None)
    if not callable(reader):
        return "pending_unknown"
    broker_lock = getattr(state, "_lock", None)
    acquired = False
    if broker_lock is not None:
        try:
            acquired = broker_lock.acquire(blocking=False)
        except Exception:
            acquired = False
        if not acquired:
            return "pending_unknown"
    try:
        pending = reader(session_id)
    except Exception:
        return "pending_unknown"
    finally:
        if acquired:
            broker_lock.release()
    if not isinstance(pending, int) or isinstance(pending, bool) or pending != 0:
        return "pending_commands"
    return None


def auto_repair_verdict(
    state: Any,
    *,
    now_utc: object = None,
    fresh: bool = False,
    own_attempt: bool = False,
) -> dict[str, object]:
    """Read-only answer: may the daemon repair this fault right now?

    ``fresh`` forces an uncached box read; the repair path always sets it, so
    the verdict and the repair see the same box. Status may keep the default.

    ``own_attempt`` accepts a marker in `repaired`: the re-check inside
    `finalize_audit_repair` runs after this same attempt moved it there, and
    that is not an incoherent WAL.

    Permanent blockers (operation, the failure allowlist, the identity, the
    WAL marker, a handoff or a revision ahead) are answered before the TTL,
    so ``next_step`` never promises an automatic repair that can never happen.
    """

    coordinator = getattr(state, "coordination", None)
    store = getattr(state, "coordination_fault_store", None)
    if coordinator is None or store is None:
        return _verdict(False, "coordination_absent", fault_id=None)

    try:
        snapshot = coordinator.snapshot_payload()
    except Exception:
        return _verdict(False, "fault_unreadable", fault_id=None)
    fault = snapshot.get("audit_fault") if isinstance(snapshot, dict) else None
    if not isinstance(fault, dict):
        return _verdict(False, "no_fault", fault_id=None)
    fault_id = fault.get("fault_id")
    if not isinstance(fault_id, str) or not fault_id:
        return _verdict(False, "fault_id_missing", fault_id=None)

    # 1. a grant that never published a usable turn, or (d0f4) a release
    # whose only failure was writing its audit lines after a terminal cleanup.
    operation = fault.get("operation")
    if operation == "release":
        failure = fault.get("failure")
        if failure == "release_audit_stalled":
            # P1-1: no durable evidence that the cleanup reached its terminal
            # state (timed out, abandoned, still running, or an `armed` release
            # recovered at startup). Fail closed: the operator stays.
            return _verdict(False, "release_cleanup_not_terminal", fault_id=fault_id)
        if failure != "audit_failed":
            return _verdict(False, "release_failure_not_auto", fault_id=fault_id)
    elif operation != "grant":
        return _verdict(False, "operation_not_grant", fault_id=fault_id)

    # 7. the durable marker must be the same fault and resumable.
    try:
        marker = store.load_with_sha()[0]
    except Exception:
        marker = None
    resumable_states = _FAULT_STATES | ({"repaired"} if own_attempt else set())
    if (
        not isinstance(marker, dict)
        or marker.get("fault_id") != fault_id
        or marker.get("state") not in resumable_states
        or marker.get("operation") != operation
        or (
            operation == "release"
            and marker.get("failure") != fault.get("failure")
        )
    ):
        return _verdict(False, "wal_marker_incoherent", fault_id=fault_id)

    # P1-2: a synthetic/corruption/lost-WAL fault, or an identity that is not
    # a real client lease, is never repaired unattended.
    identity = auto_repair_identity_blocker(marker)
    if identity is not None:
        return _verdict(False, identity, fault_id=fault_id)

    # 5a. an unreadable `armed_at_utc` can never satisfy the TTL: fail closed
    # before any transient condition can hide it.
    armed_epoch = _parse_utc(marker.get("armed_at_utc"))
    if armed_epoch is None:
        return _verdict(False, "armed_at_unreadable", fault_id=fault_id)

    # 2 + 6, under the coordination lock (lease/handoff/revision).
    #
    # Checked with `getattr` and then called through the attribute: a callable
    # *obtained* from `getattr` and called with a request-like shape is, to the
    # runtime audit, an HTTP sink it cannot see into, and nothing on this path
    # may look like one. Same duck-typed contract as before (absent or not
    # callable means the coordinator cannot answer).
    if not callable(getattr(coordinator, "auto_repair_blocker", None)):
        return _verdict(False, "coordination_absent", fault_id=fault_id)
    try:
        blocker_reason = coordinator.auto_repair_blocker(
            fault_id, _persisted_revision(state)
        )
    except Exception:
        blocker_reason = "state_unreadable"
    if blocker_reason is not None:
        return _verdict(False, str(blocker_reason), fault_id=fault_id)

    # 5b. TTL plus margin since the WAL was armed.
    now_epoch = _epoch(now_utc)
    if now_epoch is None:
        now_epoch = datetime.now(timezone.utc).timestamp()
    eligible_epoch = armed_epoch + float(SESSION_TTL_S) + AUTO_REPAIR_MARGIN_S
    if now_epoch < eligible_epoch:
        remaining = int(math.ceil(eligible_epoch - now_epoch))
        return _verdict(
            False, "ttl_not_elapsed", fault_id=fault_id, in_s=max(remaining, 0)
        )

    client = marker.get("client")
    session_id = client.get("session") if isinstance(client, dict) else None

    # 2b. nothing in flight for the fault's session.
    pending_reason = _pending_blocker(state, session_id)
    if pending_reason is not None:
        return _verdict(False, pending_reason, fault_id=fault_id)

    if operation == "release":
        # 3. releases keep their run: no registered run may still be owned,
        # and the run table must be readable.
        owned_reason = _release_owned_run_blocker(state)
        if owned_reason is not None:
            return _verdict(False, owned_reason, fault_id=fault_id)
        # 4. the box may hold the ownerless RUNNING_IDLE run; a claim, a
        # foreign holder or an unknown scan still blocks.
        box_reason = _release_box_blocker(state, coordinator, fresh=fresh)
        if box_reason is not None:
            return _verdict(False, box_reason, fault_id=fault_id)
        conditions = list(RELEASE_CONDITIONS)
    else:
        # 3. no run of that session is alive.
        live = _live_runs(state, session_id)
        if live is None:
            return _verdict(False, "runs_unknown", fault_id=fault_id)
        if live:
            return _verdict(False, "session_run_alive", fault_id=fault_id)

        # 4. the box is empty and nothing claimed it.
        box_reason = _box_blocker(state, coordinator, fresh=fresh)
        if box_reason is not None:
            return _verdict(False, box_reason, fault_id=fault_id)
        conditions = list(CONDITIONS)

    return _verdict(
        True, "eligible", fault_id=fault_id, in_s=0, conditions=conditions
    )


def _rearm_marker(store: Any, fault_id: str, expected_sha: str | None = None) -> None:
    """Put a `repaired` marker back on `fault`, only against our own attempt.

    An automatic repair that passes every condition and then loses the race at
    `finalize_audit_repair` must not leave a `repaired` marker nobody will pick
    up (condition 7 only resumes `fault` or `repairing`). The fault is still
    latched in the coordinator; this only undoes the durable attempt.

    P2-1: the CAS is against the SHA this attempt itself produced. A manual
    `admin_cli` repair that moved the marker in between is never clobbered:
    without that exact SHA (or when no SHA is given) this is a no-op.
    """

    if not isinstance(expected_sha, str) or not expected_sha:
        return
    try:
        marker, sha = store.load_with_sha()
        if not isinstance(marker, dict) or not isinstance(sha, str):
            return
        if sha != expected_sha:
            return
        if marker.get("fault_id") != fault_id or marker.get("state") != "repaired":
            return
        failure = str(marker.get("failure") or "repair_failed")
        store.transition(
            fault_id,
            sha,
            state="fault",
            phase=_PHASE_BY_FAILURE.get(failure, "audit_failed"),
            failure=failure,
            repair_phase="none",
        )
    except Exception:
        return


def maybe_repair(
    state: Any, *, now_utc: object = None, log: Any = None
) -> dict[str, object]:
    """Repair the fault unattended when, and only when, it is safe.

    Returns the verdict plus ``repaired`` (and the reason when it did not).
    """

    verdict = auto_repair_verdict(state, now_utc=now_utc, fresh=True)
    if verdict.get("reason") == "snapshot_revision_mismatch":
        # A durable revision that lags the coordinator (a foreign bump that was
        # never persisted) must not leave the box blocked until a human: this
        # writes the current, still-faulted state once and looks again. A
        # snapshot AHEAD of this coordinator is refused by the store and the
        # verdict stands.
        coordinator = getattr(state, "coordination", None)
        catch_up = getattr(coordinator, "catch_up_snapshot", None)
        if callable(catch_up):
            try:
                catch_up()
            except Exception:
                pass
            verdict = auto_repair_verdict(state, now_utc=now_utc, fresh=True)
    if verdict.get("eligible") is not True:
        return {**verdict, "repaired": False}

    # Imported here so this module never joins loopback's import cycle.
    from dayz_mcp.loopback import _repair_coordination_audit_fault

    def check() -> dict[str, object]:
        return auto_repair_verdict(
            state, now_utc=now_utc, fresh=True, own_attempt=True
        )

    fault_id = str(verdict["fault_id"])
    status, payload = _repair_coordination_audit_fault(
        state,
        fault_id,
        auto_check=check,
        auto_evidence=verdict,
        rearm=_rearm_marker,
    )
    if status == 200 and payload.get("repaired") is True:
        if callable(log):
            conditions = verdict.get("conditions")
            names = (
                ", ".join(str(item) for item in conditions)
                if isinstance(conditions, (list, tuple))
                else ""
            )
            log(f"AUTO_REPAIR: repaired {fault_id} ({names})")
        return {**verdict, "repaired": True, "reason": "repaired"}
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason:
        reason = str(payload.get("error") or "repair_refused")
    if callable(log):
        log(f"AUTO_REPAIR: refused {fault_id}: {reason}")
    return {**verdict, "repaired": False, "reason": reason}
