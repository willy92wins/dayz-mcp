from __future__ import annotations

import copy
import dataclasses
import math
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping

# Loaded with the module so the production import closure is warm in a
# fresh process (test_server_freshness); the box methods import it again.
from dayz_mcp import shared_box_queue  # noqa: F401
from dayz_mcp.runtime_state import (
    auto_repair_identity_blocker,
    bounded_text,
    valid_utc_timestamp,
)


SESSION_TTL_S = 120.0
LEASE_WORK_IDLE_S = 1800.0
LEASE_END_BOUND_S = 40.0
LEASE_GRACE_S = 90.0
MAX_PREF_RENEWALS = 1
BOX_CLAIM_TTL_S = 600.0
WAIT_MAX_S = 30.0
MAX_SESSION_QUEUE = 64
# A ticket asks for a turn either normally (FIFO) or, on the owner's word,
# as a priority one. Priority tickets are still drawn FIFO among themselves;
# they are simply seated ahead of every normal ticket that is already waiting
# (fb-20261209-163229-a2fc). Nothing preempts a live lease or a run.
PRIORITY_NORMAL = "normal"
PRIORITY_HIGH = "high"
TICKET_PRIORITIES = (PRIORITY_NORMAL, PRIORITY_HIGH)
MAX_PRIORITY_REASON_CHARS = 200


def _priority_rank(priority: str) -> int:
    """0 sorts first. A level the code has never seen is treated as normal."""
    return 0 if priority == PRIORITY_HIGH else 1


def validate_ticket_priority(
    priority: object = None,
    priority_reason: object = None,
    *,
    allow_missing: bool = True,
) -> tuple[str, str | None]:
    """(priority, reason) for a queue request, or ValueError.

    ``high`` without a short, non-empty reason is refused: the reason is what
    the audit ledger keeps for a turn that overtook other waiters. ``None``
    means "the caller did not name a level" to a client helper that defaults it
    (``allow_missing``); a request that carries the field with a null value is
    not a level, and the server entry points ask for it not to be read as one.
    """
    if priority is None:
        if not allow_missing:
            raise ValueError("bad_priority")
        priority = PRIORITY_NORMAL
    if not isinstance(priority, str) or priority not in TICKET_PRIORITIES:
        raise ValueError("bad_priority")
    if priority_reason is None:
        reason: str | None = None
    elif isinstance(priority_reason, str):
        stripped = priority_reason.strip()
        reason = stripped or None
    else:
        raise ValueError("bad_priority_reason")
    if reason is not None and len(reason) > MAX_PRIORITY_REASON_CHARS:
        raise ValueError("bad_priority_reason")
    if priority == PRIORITY_HIGH and reason is None:
        raise ValueError("priority_reason_required")
    return priority, reason


# Blocking POST /session/wait calls that may sit in Condition.wait.
# loopback.MAX_HTTP_WORKERS is MAX_SESSION_QUEUE + 32 and counts one of
# these per queued session. A second wait on the same ticket, or any
# wait past this cap, is answered at once and does not hold a worker
# (it still runs the handler, then returns).
SESSION_WAIT_MAX_IN_FLIGHT = MAX_SESSION_QUEUE
READ_ONLY_COMMANDS = frozenset(
    {
        "query_player_state",
        "query_all_players",
        "scene_raycast",
        "telemetry_read",
        "query_get_in_condition",
        "camera_get",
        "chat_read",
        "gameplay_state",
        "vehicle_telemetry",
        # F2.1: not a bridge command -- it reads host log files and never
        # reaches the game. Listed so it stays read-only if it is ever routed
        # through authorize(), since anything absent here is treated as mutating.
        "logs_since",
        # F3 pure reads (lease is command-name only; object_anim stays mutating
        # because a phase write shares the same command name).
        "surface_query",
        "object_inspect",
        "object_doors",
        "entities_query",
        "ui_tree",
        # Server read of the weapon in hands, including the EEFired tally.
        "weapon_state",
        "input_describe",
        # Server read of the in-game clock (World.GetDate); it writes nothing.
        "world_time_get",
        # Server read of what a player or survivor wears and holds (fb99).
        "loadout_get",
        # Client read of the action cursor. The server correlate that
        # resolves its network pairs is the same read, not a mutation.
        "action_cursor",
        "action_cursor_ids",
        # Server reads: the frame rate over a window and the entity counts, a
        # navmesh path between two points, and which players could see a point.
        "server_perf",
        "nav_path_query",
        "players_visibility",
        # Server read of one scene's registry and its objects (165a).
        "scene_entities",
        # Server read of one Expansion AI adapter group or scene (90f9).
        "ai_group_state",
    }
)
MAX_OPERATION_PIN_S = 300.0
MAX_CLEANUP_WORKERS = 4
MAX_RELEASE_AUDIT_WORKERS = 1
# HTTP wait bound for the release ledger thread. Expiry is not a terminal
# audit fault: the worker may still finish, and snapshot handoff_pending
# already names that live wait. Raising this number would only hide the
# pending window; it is not required once pending and failed are distinct.
RELEASE_AUDIT_TIMEOUT_S = 0.05
MAX_OPERATION_TOMBSTONES = 128
OPERATION_TOMBSTONE_TTL_S = 120.0
# Every audit_failed result names the coordinator step that failed in
# audit_stage (00c4). The set is closed: only these strings are put on a
# payload, and clients echo nothing else (public_audit_stage).
AUDIT_STAGES = frozenset(
    {
        # This request's own event did not reach the audit ledger.
        "write",
        # The audit gate could not be taken.
        "gate",
        # The coordination fault marker (WAL) could not be armed, advanced after
        # publication or cleared, or the coordination snapshot not persisted.
        "wal_arm",
        "wal_transition",
        "wal_clear",
        "snapshot",
        # A provisional grant could not be revoked cleanly.
        "compensation",
        # A concurrent queue request of the same client left no ticket in time.
        "reservation",
        # An expiry pass this same call ran failed its audit (in practice a
        # ticket past its TTL; a failed lease-expiry audit latches, below).
        "expiry",
        # An earlier failure still fences the queue: a latched coordination audit
        # fault, grant audit, or release handoff audit.
        "fault_latched",
        "grant_latched",
        "handoff_latched",
    }
)
# _finish_wal_after_publish_locked failure outcome -> the step that failed.
_WAL_OUTCOME_STAGES = {
    "terminal_transition_failed": "wal_transition",
    "snapshot_failed": "snapshot",
    "clear_pending": "wal_clear",
}


def command_requires_lease(command: str) -> bool:
    return command not in READ_ONLY_COMMANDS


def public_audit_stage(value: object) -> str | None:
    """Return value when it is one of AUDIT_STAGES, else None (fail closed)."""
    if isinstance(value, str) and value in AUDIT_STAGES:
        return value
    return None


def _echoed_audit_stage(reason: str) -> str | None:
    """The stage of a rejection whose error echoes the caller's reason.

    process_lifecycle rejects its reservation with reason "audit_failed" when
    its own ledger event for the request does not append; the decision then
    carries that error, so it names the step like every other audit_failed.
    """
    return "write" if reason == "audit_failed" else None


@dataclass(frozen=True)
class ClientIdentity:
    platform: str
    pid: int
    ppid: int
    started_at_utc: str
    session_id: str
    task_label: str = ""

    @classmethod
    def from_payload(cls, value: object) -> "ClientIdentity":
        if not isinstance(value, dict):
            raise ValueError("invalid_identity")
        platform = value.get("platform")
        pid, ppid = value.get("pid"), value.get("ppid")
        started = value.get("started_at_utc")
        session_id = value.get("session_id")
        label = value.get("task_label", "")
        if platform not in {"claude", "codex", "unknown"}:
            raise ValueError("invalid_identity")
        if any(
            not isinstance(number, int)
            or isinstance(number, bool)
            or number < 0
            for number in (pid, ppid)
        ):
            raise ValueError("invalid_identity")
        if (
            not isinstance(started, str)
            or not started
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise ValueError("invalid_identity")
        # Same predicates CoordinationFaultStore.validate applies to the WAL
        # marker in runtime_state.py: refuse at admission an identity the WAL
        # would refuse at grant, instead of queueing it to fail wal_arm. The
        # marker carries public_payload(), so session is checked as its
        # first 12 characters (what the WAL receives), not the raw id.
        candidate = cls(platform, pid, ppid, started, session_id, label)
        public = candidate.public_payload()
        if (
            not bounded_text(public["session"], 200)
            or not bounded_text(public["started_at_utc"], 64)
            or not valid_utc_timestamp(str(public["started_at_utc"]))
        ):
            raise ValueError("invalid_identity")
        if not isinstance(label, str) or len(label) > 120:
            raise ValueError("invalid_identity")
        return candidate

    def to_payload(self) -> dict[str, object]:
        return dataclasses.asdict(self)

    def public_payload(self) -> dict[str, object]:
        return {
            "platform": self.platform,
            "session": self.session_id[:12],
            "started_at_utc": self.started_at_utc,
            "task_label": self.task_label,
        }


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    http_status: int
    error: str
    owner_session_id: str | None
    lease_id: str | None = None
    reservation_id: str | None = None
    cleanup_degraded: tuple[str, ...] = ()
    # Set with error="audit_failed" only: the step that failed (AUDIT_STAGES).
    audit_stage: str | None = None


@dataclass(frozen=True)
class CleanupDisposition:
    fence_required: bool
    terminal_event: threading.Event
    terminal_result: dict[str, object]


@dataclass
class _Ticket:
    ticket_id: str
    client: ClientIdentity
    purpose: str
    created_at: float
    touched_at: float
    operation_id: str | None = None
    priority: str = PRIORITY_NORMAL
    priority_reason: str | None = None


@dataclass(frozen=True)
class _PendingAuthorization:
    reservation_id: str
    command: str
    deadline: float | None


@dataclass
class _Lease:
    client: ClientIdentity
    purpose: str
    lease_token: str
    lease_id: str
    granted_at: float
    expires_at: float
    last_work_at: float = 0.0
    source_ticket_id: str | None = None
    source_operation_id: str | None = None
    vehicle_active: bool = False
    pending_authorizations: list[_PendingAuthorization] = dataclasses.field(
        default_factory=list
    )
    committed_commands: dict[int, str] = dataclasses.field(default_factory=dict)
    operation_pins: dict[int, float] = dataclasses.field(default_factory=dict)
    delivered_work: bool = False
    lease_end: dict | None = None
    # The priority the request asked for, kept for the grant audit row.
    priority: str = PRIORITY_NORMAL
    priority_reason: str | None = None

    def pinned_until(self) -> float:
        deadlines = [
            pending.deadline
            for pending in self.pending_authorizations
            if pending.deadline is not None
        ]
        deadlines.extend(self.operation_pins.values())
        return max(deadlines, default=0.0)

    def effective_expiry(self) -> float:
        return max(self.expires_at, self.pinned_until())


@dataclass
class _LeaseEndRow:
    run_id: str
    peer: str
    instance: str
    state: str
    round_id: int
    deadline: float
    close_id: str | None = None
    reported: bool = False
    reasons: list[str] = dataclasses.field(default_factory=list)
    owed_since: float | None = None
    required_floors: dict[tuple[object, object], dict[str, object]] = (
        dataclasses.field(default_factory=dict)
    )


@dataclass
class _LeaseEndRound:
    round_id: int
    session_id: str
    lease_id: str
    opened_at: float = 0.0
    settled: list[dict[str, object]] = dataclasses.field(default_factory=list)
    server_floors: dict[str, dict[str, object]] = dataclasses.field(
        default_factory=dict
    )


@dataclass
class _GrantInFlight:
    lease: _Lease
    ticket: _Ticket | None


@dataclass
class _ExpiryGrace:
    former: ClientIdentity
    until: float
    attached_at_expiry: bool


AuditCallback = Callable[[dict[str, object]], object]
CleanupCallback = Callable[..., object]
AttachedRunProbe = Callable[[str, str], bool]
IdleHoldProbe = Callable[[str, str, float], bool]
FaultArmCallback = Callable[[dict[str, object]], str]
FaultTransitionCallback = Callable[..., str]
FaultClearCallback = Callable[[str, str], bool]
PersistSnapshotCallback = Callable[[dict[str, object]], object]


class SessionCoordinator:
    def __init__(
        self,
        *,
        time_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
        token_fn: Callable[[], str] | None = None,
        id_fn: Callable[[], str] | None = None,
        audit: AuditCallback | None = None,
        cleanup: CleanupCallback | None = None,
        cleanup_timeout_s: float = 30.0,
        lease_end_bound_s: float = LEASE_END_BOUND_S,
        recovered_audit_fault: dict[str, object] | None = None,
        recovered_lifecycle_fault: dict[str, object] | None = None,
        fault_id_fn: Callable[[], str] | None = None,
        daemon_generation: str = "local",
        utc_now_fn: Callable[[], str] | None = None,
        fault_arm: FaultArmCallback | None = None,
        fault_transition: FaultTransitionCallback | None = None,
        fault_clear: FaultClearCallback | None = None,
        persist_snapshot: PersistSnapshotCallback | None = None,
        attached_run_probe: AttachedRunProbe | None = None,
        idle_hold_probe: IdleHoldProbe | None = None,
        auto_repair_runs_probe: Callable[
            [], list[tuple[object, object, object]] | None
        ]
        | None = None,
    ) -> None:
        self._time_fn = time_fn
        self._wall_time_fn = wall_time_fn
        self._box_bound_ticket: dict[str, str] = {}
        self._box_next_start_ticket: dict[tuple[str, str], str] = {}
        self._token_fn = token_fn or (lambda: secrets.token_urlsafe(32))
        self._id_fn = id_fn or (lambda: uuid.uuid4().hex)
        self._fault_id_fn = fault_id_fn or (lambda: uuid.uuid4().hex)
        if not isinstance(daemon_generation, str) or not daemon_generation:
            raise ValueError("invalid_daemon_generation")
        self._daemon_generation = daemon_generation
        self._utc_now_fn = utc_now_fn or (
            lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        callbacks = (fault_arm, fault_transition, fault_clear, persist_snapshot)
        if any(callback is not None for callback in callbacks) and not all(
            callback is not None for callback in callbacks
        ):
            raise ValueError("incomplete_coordination_fault_callbacks")
        self._fault_arm = fault_arm
        self._fault_transition = fault_transition
        self._fault_clear = fault_clear
        self._persist_snapshot = persist_snapshot
        self._audit = audit or (lambda _event: None)
        self._cleanup = cleanup or (
            lambda _session_id, _lease_id, _reason, _vehicle_active: {}
        )
        self._attached_run_probe = attached_run_probe
        self._idle_hold_probe = idle_hold_probe
        # P2 (d0f4): read-only view of the registered runs for the lock-held
        # auto-repair gate (`owner_session_id`, `owner_lease_id`, `state`), so
        # `auto_repair_blocker`/`catch_up_snapshot` block on a run that still
        # has an owner exactly like `auto_repair_verdict` does. The daemon
        # wires it to the manifest; when absent, only the verdict checks runs.
        self._auto_repair_runs_probe = auto_repair_runs_probe
        if (
            isinstance(cleanup_timeout_s, bool)
            or not isinstance(cleanup_timeout_s, (int, float))
            or not math.isfinite(float(cleanup_timeout_s))
            or float(cleanup_timeout_s) <= 0.0
        ):
            raise ValueError("invalid_cleanup_timeout")
        self._cleanup_timeout_s = float(cleanup_timeout_s)
        if (
            isinstance(lease_end_bound_s, bool)
            or not isinstance(lease_end_bound_s, (int, float))
            or not math.isfinite(float(lease_end_bound_s))
            or float(lease_end_bound_s) <= 0.0
        ):
            raise ValueError("invalid_lease_end_bound")
        self._lease_end_bound_s = float(lease_end_bound_s)
        self._condition = threading.Condition()
        # Ticket id -> monotonic deadline of the one blocking POST
        # /session/wait the HTTP pool budgets. See SESSION_WAIT_MAX_IN_FLIGHT.
        self._blocking_session_waits: dict[str, float] = {}
        # The request thread that just renewed a lease. Handlers read it back
        # onto the wire; it is cleared at the start of every authorize and of
        # every command handler so a reused HTTP worker cannot leak it.
        self._renewed_lease = threading.local()
        self._active: _Lease | None = None
        self._releasing: _Lease | None = None
        self._grant_inflight: _GrantInFlight | None = None
        self._handoff_pending = False
        self._releases_stopped = False
        self._release_arming: _Lease | None = None
        self._release_audit_worker_active = 0
        self._handoff_audit_failed = False
        self._grant_audit_failed = False
        self._audit_fault = copy.deepcopy(recovered_audit_fault)
        self._lifecycle_recovery_fault = copy.deepcopy(
            recovered_lifecycle_fault
        )
        self._wal_marker: dict[str, object] | None = None
        self._wal_sha256: str | None = None
        self._repair_fence = False
        self._queue: list[_Ticket] = []
        self._queue_reservations: list[_Ticket] = []
        self._operation_tombstones: dict[tuple[ClientIdentity, str], float] = {}
        self._box_tombstones: dict[tuple[str, str], float] = {}
        self._invalid_tokens: dict[str, tuple[ClientIdentity, str]] = {}
        self._revision = 0
        self._cleanup_worker_slots = threading.BoundedSemaphore(
            MAX_CLEANUP_WORKERS
        )
        self._cleanup_worker_active = 0
        self._cleanup_worker_saturated = 0
        self._lease_end_rows: dict[tuple[str, str], _LeaseEndRow] = {}
        self._peer_registry: dict[tuple[str, str], str] = {}
        self._lease_end_round: _LeaseEndRound | None = None
        self._lease_end_round_seq = 0
        self._release_audit_worker_slots = threading.BoundedSemaphore(
            MAX_RELEASE_AUDIT_WORKERS
        )
        self._audit_gate = threading.Lock()
        self._expiry_grace: _ExpiryGrace | None = None
        self._pref_used: dict[str, int] = {}

    def acquire(
        self,
        client: ClientIdentity,
        purpose: str,
        operation_id: str | None = None,
        *,
        priority: str = PRIORITY_NORMAL,
        priority_reason: str | None = None,
        queue: bool = True,
        owner_check: Callable[[], tuple[str | None, str | None]] | None = None,
    ) -> tuple[int, dict]:
        try:
            priority, priority_reason = validate_ticket_priority(
                priority, priority_reason, allow_missing=False
            )
        except ValueError:
            return 400, {"error": "bad_args"}
        if operation_id is not None and not self._valid_operation_id(operation_id):
            return 400, {"error": "bad_operation_id"}
        with self._condition:
            self._purge_operation_tombstones_locked()
            degraded = self._expire_due()
            if self._repair_fence:
                return 503, {"error": "coordination_repairing"}
            if self._audit_fault is not None:
                return 503, self._audit_fault_error_locked()
            latched_stage = self._queued_grant_audit_stage_locked(degraded)
            if latched_stage is not None:
                return 503, self._payload_with_degradation(
                    self._audit_failed_payload(latched_stage), degraded
                )
            collision = self._identity_collision_locked(client)
            if collision:
                return 403, self._payload_with_degradation(
                    {"error": "identity_mismatch"}, degraded
                )
            if operation_id is not None:
                existing = self._operation_state_locked(client, operation_id)
                if existing is not None:
                    status, payload = existing
                    return status, self._payload_with_degradation(payload, degraded)
                if self._operation_tombstoned_locked(client, operation_id):
                    return 409, {"error": "operation_cancelled"}
                if (
                    len(self._operation_tombstones) >= MAX_OPERATION_TOMBSTONES
                    and not self._admission_privileged_locked(client)
                ):
                    return 503, self._tombstone_saturated_error_locked()
                if self._client_has_other_operation_locked(client, operation_id):
                    return 409, {"error": "operation_conflict"}
            if owner_check is not None:
                # One section under the coordinator lock: read the run's owner
                # pair fresh, refuse while that lease is current, and report a
                # stale pair instead of releasing it from here.
                owner_session, owner_lease = owner_check()
                if (
                    isinstance(owner_session, str)
                    and owner_session
                    and isinstance(owner_lease, str)
                    and owner_lease
                ):
                    if self._lease_pair_active_locked(owner_session, owner_lease):
                        return 409, self._payload_with_degradation(
                            {"error": "run_leased"}, degraded
                        )
                    return 409, self._payload_with_degradation(
                        {
                            "error": "stale_owner",
                            "owner_session_id": owner_session,
                            "owner_lease_id": owner_lease,
                        },
                        degraded,
                    )
            if (
                self._grant_inflight is not None
                and self._grant_inflight.lease.client == client
                and self._active is not self._grant_inflight.lease
            ):
                if self._grant_inflight.ticket is not None:
                    return 202, self._payload_with_degradation(
                        self._ticket_payload_locked(
                            self._grant_inflight.ticket, 1
                        ),
                        degraded,
                    )
                return 409, self._payload_with_degradation(
                    {"error": "session_granting"}, degraded
                )
            reservation = next(
                (
                    ticket
                    for ticket in self._queue_reservations
                    if ticket.client == client
                ),
                None,
            )
            if reservation is not None:
                deadline = time.monotonic() + RELEASE_AUDIT_TIMEOUT_S
                while reservation in self._queue_reservations:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        return 503, self._payload_with_degradation(
                            self._audit_failed_payload("reservation"), degraded
                        )
                    self._condition.wait(remaining)
                if reservation in self._queue:
                    return 202, self._payload_with_degradation(
                        self._ticket_payload_locked(
                            reservation, self._queue.index(reservation) + 1
                        ),
                        degraded,
                    )
                return 503, self._payload_with_degradation(
                    self._audit_failed_payload("reservation"), degraded
                )

            if self._active is not None and self._active.client == client:
                lease = self._active
                if (
                    self._grant_inflight is not None
                    and self._grant_inflight.lease is lease
                ):
                    return 409, self._payload_with_degradation(
                        {"error": "session_granting"}, degraded
                    )
                if not self._write_audit_locked(
                    "session_acquire",
                    client=client,
                    reason="request",
                    duration_s=0.0,
                    lease_id=lease.lease_id,
                    decision="idempotent_active",
                ):
                    return 503, self._payload_with_degradation(
                        self._audit_failed_payload("write"), degraded
                    )
                if self._active is not lease:
                    return 409, self._payload_with_degradation(
                        {"error": "coordination_changed"}, degraded
                    )
                return 200, self._payload_with_degradation(
                    self._grant_payload_locked(lease), degraded
                )

            for position, ticket in enumerate(self._queue, start=1):
                if ticket.client == client:
                    if not self._write_audit_locked(
                        "session_acquire",
                        client=client,
                        reason="request",
                        duration_s=0.0,
                        ticket=ticket.ticket_id,
                        decision="idempotent_queued",
                    ):
                        return 503, self._payload_with_degradation(
                            self._audit_failed_payload("write"), degraded
                        )
                    if ticket not in self._queue:
                        return 409, self._payload_with_degradation(
                            {"error": "coordination_changed"}, degraded
                        )
                    return 202, self._payload_with_degradation(
                        self._ticket_payload_locked(
                            ticket, self._queue.index(ticket) + 1
                        ),
                        degraded,
                    )

            if self._releasing is not None and self._releasing.client == client:
                if not self._preferential_reacquire_locked(client):
                    return 409, self._payload_with_degradation(
                        {"error": "session_releasing"}, degraded
                    )
                # S1: former acquire during TTL cleanup is the same call as P1,
                # not 409 session_releasing, while now < until and probe True.
                grant_deadline = time.monotonic() + (
                    self._cleanup_timeout_s + RELEASE_AUDIT_TIMEOUT_S
                )
                while self._preferential_reacquire_locked(client) and (
                    self._active is not None
                    or self._releasing is not None
                    or self._grant_inflight is not None
                    or self._wal_marker is not None
                    or self._handoff_pending
                    or self._lease_end_blocks_locked()
                    or self._lifecycle_recovery_fault is not None
                ):
                    remaining = grant_deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    now = self._time_fn()
                    if self._expire_rows_locked(now):
                        # Those rows may have been all the loop waited for.
                        continue
                    lease_end_remaining = self._lease_end_wait_remaining_locked(now)
                    if lease_end_remaining is not None:
                        remaining = min(remaining, lease_end_remaining)
                    self._condition.wait(remaining)
                if (
                    self._releasing is not None
                    and self._releasing.client == client
                ):
                    return 409, self._payload_with_degradation(
                        {"error": "session_releasing"}, degraded
                    )

            slot_idle = (
                self._active is None
                and self._releasing is None
                and self._grant_inflight is None
                and self._wal_marker is None
                and not self._handoff_pending
                and not self._lease_end_blocks_locked()
                and self._lifecycle_recovery_fault is None
            )
            queue_empty = not self._queue and not self._queue_reservations
            # A preferential reacquire still waits behind a better-priority
            # ticket, exactly as it does in ``wait()``: an ex-owner coming back
            # as a normal one may not take the box ahead of a waiting high.
            preferential = (
                self._preferential_reacquire_locked(client)
                and self._level_head_index_locked(priority) == 0
            )
            if slot_idle and (
                preferential
                or (
                    queue_empty
                    and not self._grace_blocks_stranger_locked(client)
                )
            ):
                lease = self._new_lease_locked(
                    client,
                    purpose,
                    source_ticket_id=None,
                    source_operation_id=operation_id,
                    priority=priority,
                    priority_reason=priority_reason,
                )
                grant = _GrantInFlight(lease, None)
                self._grant_inflight = grant
                self._bump_revision_locked()
                self._condition.notify_all()
                grant_fence = self._wal_finish_fence_locked()
                grant_audit_outcome = self._write_initial_grant_audits_locked(lease)
                if grant_audit_outcome != "ok":
                    if self._grant_inflight is grant:
                        self._grant_inflight = None
                        self._bump_revision_locked()
                        self._condition.notify_all()
                    if grant_audit_outcome != "busy":
                        # Any other outcome is the stage that failed.
                        return 503, self._payload_with_degradation(
                            self._audit_failed_payload(grant_audit_outcome),
                            degraded,
                        )
                elif (
                    (
                        self._fault_arm is not None
                        and not self._wal_finish_fence_matches_locked(grant_fence)
                    )
                    or self._grant_inflight is not grant
                    or self._active is not None
                    or self._releasing is not None
                    or self._operation_tombstoned_locked(client, operation_id)
                ):
                    cancelled = self._operation_tombstoned_locked(
                        client, operation_id
                    )
                    revoke_reason = (
                        "operation_cancelled" if cancelled else "coordination_changed"
                    )
                    compensated = self._compensate_provisional_grant_locked(
                        grant,
                        reason=revoke_reason,
                        write_revocation=lambda: self._write_audit_locked(
                            "session_grant_revoked",
                            client=lease.client,
                            reason=revoke_reason,
                            duration_s=0.0,
                            lease_id=lease.lease_id,
                            decision="revoked",
                            **(
                                {"operation_id": operation_id}
                                if operation_id is not None
                                else {}
                            ),
                        ),
                        requeue_ticket=False,
                    )
                    if not compensated:
                        return 503, self._payload_with_degradation(
                            self._audit_failed_payload("compensation"),
                            ["audit_failed"],
                        )
                    if cancelled:
                        return 409, {"error": "operation_cancelled"}
                    return 409, self._payload_with_degradation(
                        {"error": "coordination_changed"}, degraded
                    )
                else:
                    granted_at = self._time_fn()
                    lease.granted_at = granted_at
                    lease.expires_at = granted_at + SESSION_TTL_S
                    lease.last_work_at = granted_at
                    self._active = lease
                    self._bump_revision_locked()
                    wal_outcome = self._finish_wal_after_publish_locked()
                    if wal_outcome == "coordination_changed":
                        cancelled = self._operation_tombstoned_locked(
                            client, operation_id
                        )
                        revoke_reason = (
                            "operation_cancelled" if cancelled else "coordination_changed"
                        )
                        compensated = self._compensate_provisional_grant_locked(
                            grant,
                            reason=revoke_reason,
                            write_revocation=lambda: self._write_audit_locked(
                                "session_grant_revoked",
                                client=lease.client,
                                reason=revoke_reason,
                                duration_s=0.0,
                                lease_id=lease.lease_id,
                                decision="revoked",
                                **(
                                    {"operation_id": operation_id}
                                    if operation_id is not None
                                    else {}
                                ),
                            ),
                            requeue_ticket=False,
                        )
                        if not compensated:
                            return 503, self._payload_with_degradation(
                                self._audit_failed_payload("compensation"),
                                ["audit_failed"],
                            )
                        if cancelled:
                            return 409, {"error": "operation_cancelled"}
                        return 409, self._payload_with_degradation(
                            {"error": "coordination_changed"}, degraded
                        )
                    if wal_outcome != "ok":
                        if wal_outcome != "clear_pending":
                            revoked = self._write_audit_locked(
                                "session_grant_revoked",
                                client=lease.client,
                                reason=wal_outcome,
                                duration_s=0.0,
                                lease_id=lease.lease_id,
                                decision="revoked",
                            )
                            if self._active is lease:
                                self._active = None
                                self._remember_invalid_token_locked(
                                    lease, "lease_invalid"
                                )
                                if self._grant_inflight is grant:
                                    self._grant_inflight = None
                                self._bump_revision_locked()
                                self._condition.notify_all()
                            failure = (
                                wal_outcome if revoked else "compensation_failed"
                            )
                            self._latch_wal_fault_locked(failure, failure)
                        return 503, self._payload_with_degradation(
                            self._audit_failed_payload(
                                _WAL_OUTCOME_STAGES.get(wal_outcome)
                            ),
                            ["audit_failed"],
                        )
                    if (
                        self._grant_inflight is not grant
                        or self._active is not lease
                        or self._releasing is not None
                        or self._audit_fault is not None
                        or self._lifecycle_recovery_fault is not None
                        or self._repair_fence
                        or self._wal_marker is not None
                    ):
                        compensated = self._compensate_provisional_grant_locked(
                            grant,
                            reason="coordination_changed",
                            write_revocation=lambda: self._write_audit_locked(
                                "session_grant_revoked",
                                client=lease.client,
                                reason="coordination_changed",
                                duration_s=0.0,
                                lease_id=lease.lease_id,
                                decision="revoked",
                            ),
                            requeue_ticket=False,
                        )
                        if not compensated:
                            return 503, self._payload_with_degradation(
                                self._audit_failed_payload("compensation"),
                                ["audit_failed"],
                            )
                        return 409, self._payload_with_degradation(
                            {"error": "coordination_changed"}, degraded
                        )
                    if self._operation_tombstoned_locked(client, operation_id):
                        compensated = self._compensate_provisional_grant_locked(
                            grant,
                            reason="operation_cancelled",
                            write_revocation=lambda: self._write_audit_locked(
                                "session_grant_revoked",
                                client=lease.client,
                                reason="operation_cancelled",
                                duration_s=0.0,
                                lease_id=lease.lease_id,
                                decision="revoked",
                                **(
                                    {"operation_id": operation_id}
                                    if operation_id is not None
                                    else {}
                                ),
                            ),
                            requeue_ticket=False,
                        )
                        if not compensated:
                            return 503, self._payload_with_degradation(
                                self._audit_failed_payload("compensation"),
                                ["audit_failed"],
                            )
                        return 409, {"error": "operation_cancelled"}
                    self._grant_inflight = None
                    self._bump_revision_locked()
                    self._condition.notify_all()
                    self._consume_expiry_grace_locked(client)
                    payload = self._grant_payload_locked(lease)
                    if degraded:
                        payload = self._merge_cleanup_degraded(payload, degraded)
                    return 200, payload

            if not queue:
                # Immediate turn only: never leave a ticket behind.
                return 409, self._payload_with_degradation(
                    {"error": "box_busy"}, degraded
                )

            if self._queue_capacity_locked() >= MAX_SESSION_QUEUE:
                return 429, self._payload_with_degradation(
                    {"error": "queue_full", "capacity": MAX_SESSION_QUEUE}, degraded
                )

            now = self._time_fn()
            ticket = _Ticket(
                self._id_fn(),
                client,
                purpose,
                now,
                now,
                operation_id,
                priority,
                priority_reason,
            )
            self._queue_reservations.append(ticket)
            if not self._write_audit_locked(
                "session_acquire",
                client=client,
                reason="request",
                duration_s=0.0,
                ticket=ticket.ticket_id,
                decision="queue",
                **(
                    {"operation_id": operation_id}
                    if operation_id is not None
                    else {}
                ),
                priority=priority,
                priority_reason=priority_reason,
            ):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 503, self._payload_with_degradation(
                    self._audit_failed_payload("write"), degraded
                )
            if (
                ticket not in self._queue_reservations
                or self._identity_collision_locked(client)
                or any(
                queued.client == client for queued in self._queue
                )
            ):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 409, self._payload_with_degradation(
                    {"error": "coordination_changed"}, degraded
                )
            if not self._write_audit_locked(
                "session_queued",
                client=client,
                reason="lease_busy",
                duration_s=0.0,
                ticket=ticket.ticket_id,
                purpose=purpose,
                position=self._projected_position_locked(ticket),
                decision="queued",
                **(
                    {"operation_id": operation_id}
                    if operation_id is not None
                    else {}
                ),
                priority=priority,
                priority_reason=priority_reason,
            ):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 503, self._payload_with_degradation(
                    self._audit_failed_payload("write"), degraded
                )
            while (
                ticket in self._queue_reservations
                and self._queue_reservations[0] is not ticket
            ):
                self._condition.wait()
            if ticket not in self._queue_reservations:
                return 409, self._payload_with_degradation(
                    {"error": "coordination_changed"}, degraded
                )
            self._queue_reservations.remove(ticket)
            self._condition.notify_all()
            if self._identity_collision_locked(client) or any(
                queued.client == client for queued in self._queue
            ):
                return 409, self._payload_with_degradation(
                    {"error": "coordination_changed"}, degraded
                )
            if len(self._queue) >= MAX_SESSION_QUEUE:
                return 429, self._payload_with_degradation(
                    {"error": "queue_full", "capacity": MAX_SESSION_QUEUE}, degraded
                )
            ticket.touched_at = self._time_fn()
            position = self._seat_ticket_locked(ticket)
            self._bump_revision_locked()
            self._condition.notify_all()
            payload = self._ticket_payload_locked(ticket, position)
            if degraded:
                payload = self._merge_cleanup_degraded(payload, degraded)
            return 202, payload

    def enqueue(
        self,
        client: ClientIdentity,
        purpose: str,
        operation_id: str,
        *,
        priority: str = PRIORITY_NORMAL,
        priority_reason: str | None = None,
    ) -> tuple[int, dict]:
        try:
            priority, priority_reason = validate_ticket_priority(
                priority, priority_reason, allow_missing=False
            )
        except ValueError:
            return 400, {"error": "bad_args"}
        if not isinstance(purpose, str) or not purpose.strip():
            return 400, {"error": "bad_purpose"}
        if not self._valid_operation_id(operation_id):
            return 400, {"error": "bad_operation_id"}
        with self._condition:
            self._purge_operation_tombstones_locked()
            degraded = self._expire_due()
            if self._repair_fence:
                return 503, {"error": "coordination_repairing"}
            if self._audit_fault is not None:
                return 503, self._audit_fault_error_locked()
            if self._identity_collision_locked(client):
                return 403, {"error": "identity_mismatch"}
            existing = self._operation_state_locked(client, operation_id)
            if existing is not None:
                status, payload = existing
                return status, self._payload_with_degradation(payload, degraded)
            if self._operation_tombstoned_locked(client, operation_id):
                return 409, {"error": "operation_cancelled"}
            if (
                len(self._operation_tombstones) >= MAX_OPERATION_TOMBSTONES
                and not self._admission_privileged_locked(client)
            ):
                return 503, self._tombstone_saturated_error_locked()
            if self._client_has_other_operation_locked(client, operation_id):
                return 409, {"error": "operation_conflict"}
            if self._queue_capacity_locked() >= MAX_SESSION_QUEUE:
                return 429, {"error": "queue_full", "capacity": MAX_SESSION_QUEUE}

            now = self._time_fn()
            ticket = _Ticket(
                self._id_fn(),
                client,
                purpose.strip(),
                now,
                now,
                operation_id,
                priority,
                priority_reason,
            )
            self._queue_reservations.append(ticket)
            if not self._write_audit_locked(
                "session_acquire",
                client=client,
                reason="request",
                duration_s=0.0,
                ticket=ticket.ticket_id,
                operation_id=operation_id,
                decision="queue",
                priority=priority,
                priority_reason=priority_reason,
            ):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 503, self._audit_failed_payload("write")
            if self._operation_tombstoned_locked(client, operation_id):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 409, {"error": "operation_cancelled"}
            if not self._write_audit_locked(
                "session_queued",
                client=client,
                reason="lease_busy",
                duration_s=0.0,
                ticket=ticket.ticket_id,
                operation_id=operation_id,
                purpose=purpose.strip(),
                position=self._projected_position_locked(ticket),
                decision="queued",
                priority=priority,
                priority_reason=priority_reason,
            ):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 503, self._audit_failed_payload("write")
            while (
                ticket in self._queue_reservations
                and self._queue_reservations[0] is not ticket
            ):
                self._condition.wait()
            if ticket not in self._queue_reservations or self._operation_tombstoned_locked(
                client, operation_id
            ):
                if ticket in self._queue_reservations:
                    self._queue_reservations.remove(ticket)
                    self._condition.notify_all()
                return 409, {"error": "operation_cancelled"}
            self._queue_reservations.remove(ticket)
            position = self._seat_ticket_locked(ticket)
            self._bump_revision_locked()
            self._condition.notify_all()
            return 202, self._payload_with_degradation(
                self._ticket_payload_locked(ticket, position), degraded
            )

    def cancel_operation(
        self, client: ClientIdentity, operation_id: str
    ) -> tuple[int, dict]:
        if not self._valid_operation_id(operation_id):
            return 400, {"error": "bad_operation_id"}
        with self._condition:
            self._purge_operation_tombstones_locked()
            key = (client, operation_id)
            operation_admitted = (
                self._operation_state_locked(client, operation_id) is not None
            )
            if (
                key not in self._operation_tombstones
                and len(self._operation_tombstones) >= MAX_OPERATION_TOMBSTONES
                and not operation_admitted
                and not self._admission_privileged_locked(client)
            ):
                return 503, self._tombstone_saturated_error_locked()
            # Saturation fences only unseen admission. Cleanup of an operation
            # already admitted must retain its cancellation marker so it cannot
            # publish late or block the queue until lease/ticket expiry.
            self._operation_tombstones[key] = (
                self._time_fn() + OPERATION_TOMBSTONE_TTL_S
            )
            self._bump_revision_locked()
            self._condition.notify_all()
            removed: _Ticket | None = None
            for collection in (self._queue_reservations, self._queue):
                removed = next(
                    (
                        ticket
                        for ticket in collection
                        if ticket.client == client
                        and ticket.operation_id == operation_id
                    ),
                    None,
                )
                if removed is not None:
                    collection.remove(removed)
                    self._bump_revision_locked()
                    self._condition.notify_all()
                    break
            if removed is not None:
                self._write_audit_locked(
                    "ticket_cancelled",
                    client=client,
                    reason="client_cancel",
                    duration_s=0.0,
                    ticket=removed.ticket_id,
                    operation_id=operation_id,
                    decision="cancelled",
                )
            inflight = self._grant_inflight
            if (
                inflight is not None
                and inflight.lease.client == client
                and inflight.lease.source_operation_id == operation_id
            ):
                return 202, {"cancelled": False, "resolving": True}
            active = self._active
            if (
                active is not None
                and active.client == client
                and active.source_operation_id == operation_id
            ):
                self._release_active_locked("operation_cancelled")
                if self._active is active:
                    return 202, {"cancelled": False, "resolving": True}
            return 200, {"cancelled": True, "operation_id": operation_id}

    def cancel(self, client: ClientIdentity, ticket_id: str) -> tuple[int, dict]:
        if not isinstance(ticket_id, str) or not ticket_id:
            return 403, {"error": "ticket_invalid"}
        operation_id: str | None = None
        with self._condition:
            ticket = next(
                (
                    item
                    for item in (*self._queue, *self._queue_reservations)
                    if item.ticket_id == ticket_id and item.client == client
                ),
                None,
            )
            if ticket is None:
                return 403, {"error": "ticket_invalid"}
            if ticket.operation_id is not None:
                operation_id = ticket.operation_id
            else:
                for collection in (self._queue, self._queue_reservations):
                    if ticket in collection:
                        collection.remove(ticket)
                self._bump_revision_locked()
                self._condition.notify_all()
                if not self._write_audit_locked(
                    "ticket_cancelled",
                    client=client,
                    reason="client_cancel",
                    duration_s=0.0,
                    ticket=ticket_id,
                    decision="cancelled",
                ):
                    return 503, self._audit_failed_payload("write")
                return 200, {"cancelled": True, "ticket": ticket_id}
        return self.cancel_operation(client, operation_id)

    def wait(
        self, client: ClientIdentity, ticket_id: str, timeout_s: float
    ) -> tuple[int, dict]:
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            return 400, {"error": "bad_wait_timeout"}
        bounded_timeout = max(0.0, min(float(timeout_s), WAIT_MAX_S))
        if not math.isfinite(bounded_timeout):
            return 400, {"error": "bad_wait_timeout"}

        wait_started_at = time.monotonic()
        real_deadline = wait_started_at + bounded_timeout
        with self._condition:
            initial = self._find_ticket_locked(ticket_id)
            protect_ticket = None
            now = self._time_fn()
            if (
                initial is not None
                and initial.client == client
                and now - initial.touched_at <= SESSION_TTL_S
            ):
                protect_ticket = ticket_id
            degraded = self._expire_due(protect_ticket_id=protect_ticket)
            if self._repair_fence:
                return 503, {"error": "coordination_repairing"}
            if self._audit_fault is not None:
                return 503, self._audit_fault_error_locked()
            latched_stage = self._queued_grant_audit_stage_locked(degraded)
            if latched_stage is not None:
                return 503, self._payload_with_degradation(
                    self._audit_failed_payload(latched_stage), degraded
                )

            active_payload = self._wait_active_payload_locked(client, ticket_id)
            if active_payload is not None:
                active_lease = self._active
                if not self._write_wait_audit_locked(
                    "session_wait",
                    client=client,
                    ticket=ticket_id,
                    lease_id=self._active.lease_id if self._active is not None else None,
                    decision="active",
                    reason="granted",
                    wait_started_at=wait_started_at,
                ):
                    return 503, self._payload_with_degradation(
                        self._audit_failed_payload("write"), degraded
                    )
                if self._active is not active_lease:
                    return 409, self._payload_with_degradation(
                        {"error": "coordination_changed"}, degraded
                    )
                if degraded:
                    active_payload = self._merge_cleanup_degraded(
                        active_payload, degraded
                    )
                return 200, active_payload

            ticket = self._find_ticket_locked(ticket_id)
            if ticket is None or ticket.client != client:
                return 403, self._payload_with_degradation(
                    {"error": "ticket_invalid"}, degraded
                )
            touched_at = self._time_fn()
            protected_by_grant = (
                self._grant_inflight is not None
                and self._grant_inflight.ticket is ticket
            )
            # A duplicate of a wait that already holds this ticket must not
            # refresh the TTL or bump the revision. That bump persists a
            # snapshot, and a client that retries the 202 would do it on
            # every spin. The admitted wait keeps the ticket alive.
            if (
                ticket_id not in self._blocking_session_waits
                and not protected_by_grant
                and ticket.touched_at != touched_at
            ):
                ticket.touched_at = touched_at
                # A live wait may refresh its TTL while a release/grant WAL is
                # completing. That liveness-only refresh is included in the WAL's
                # terminal snapshot, but must not invalidate its revision fence.
                if self._wal_marker is None:
                    self._bump_revision_locked()

            admitted_ticket: str | None = None
            try:
                while True:
                    degraded.extend(self._expire_due())
                    latched_stage = self._queued_grant_audit_stage_locked(degraded)
                    if latched_stage is not None:
                        return 503, self._payload_with_degradation(
                            self._audit_failed_payload(latched_stage), degraded
                        )
                    active_payload = self._wait_active_payload_locked(client, ticket_id)
                    if active_payload is not None:
                        active_lease = self._active
                        if not self._write_wait_audit_locked(
                            "session_wait",
                            client=client,
                            ticket=ticket_id,
                            lease_id=(
                                self._active.lease_id
                                if self._active is not None
                                else None
                            ),
                            decision="active",
                            reason="granted",
                            wait_started_at=wait_started_at,
                        ):
                            return 503, self._payload_with_degradation(
                                self._audit_failed_payload("write"), degraded
                            )
                        if self._active is not active_lease:
                            return 409, self._payload_with_degradation(
                                {"error": "coordination_changed"}, degraded
                            )
                        if degraded:
                            active_payload = self._merge_cleanup_degraded(
                                active_payload, self._unique(degraded)
                            )
                        return 200, active_payload

                    ticket = self._find_ticket_locked(ticket_id)
                    if ticket is None or ticket.client != client:
                        if not self._write_wait_audit_locked(
                            "session_wait",
                            client=client,
                            ticket=ticket_id,
                            decision="expired",
                            reason="ticket_expired",
                            wait_started_at=wait_started_at,
                        ):
                            return 503, self._payload_with_degradation(
                                self._audit_failed_payload("write"), degraded
                            )
                        body: dict[str, object] = {"error": "ticket_expired"}
                        if degraded:
                            body = self._merge_cleanup_degraded(
                                body, self._unique(degraded)
                            )
                        return 410, body

                    slot_idle = (
                        self._active is None
                        and self._releasing is None
                        and self._grant_inflight is None
                        and self._wal_marker is None
                        and not self._handoff_pending
                        and not self._lease_end_blocks_locked()
                        and not self._grant_audit_failed
                        and self._lifecycle_recovery_fault is None
                    )
                    at_head = bool(self._queue) and self._queue[0] is ticket
                    # A preferential reacquire still waits behind a better-priority
                    # ticket: it can only reach the head of its own level.
                    preferential = (
                        ticket in self._queue
                        and self._preferential_reacquire_locked(ticket.client)
                        and self._level_head_index_locked(ticket.priority) == 0
                    )
                    can_claim = slot_idle and (
                        (
                            at_head
                            and not self._grace_blocks_stranger_locked(ticket.client)
                        )
                        or preferential
                    )
                    if can_claim:
                        if self._queue[0] is not ticket:
                            level_head = self._level_head_index_locked(ticket.priority)
                            self._queue.remove(ticket)
                            self._queue.insert(level_head, ticket)
                            self._bump_revision_locked()
                        claim_outcome, claim_payload = self._claim_head_from_wait_locked(
                            ticket
                        )
                        if claim_outcome == "granted" and claim_payload is not None:
                            if degraded:
                                claim_payload = self._merge_cleanup_degraded(
                                    claim_payload, self._unique(degraded)
                                )
                            return 200, claim_payload
                        if claim_outcome == "audit_failed":
                            # The claim returns the audit_failed body, audit_stage
                            # included, in place of the grant payload (every such
                            # return goes through its failed()); the fallback only
                            # keeps the refusal a dict.
                            return 503, self._payload_with_degradation(
                                claim_payload or self._audit_failed_payload(None),
                                degraded,
                            )
                        if claim_outcome == "coordination_changed":
                            return 409, self._payload_with_degradation(
                                {"error": "coordination_changed"}, degraded
                            )
                        if claim_outcome == "operation_cancelled":
                            return 409, self._payload_with_degradation(
                                {"error": "operation_cancelled"}, degraded
                            )
                        if claim_outcome == "busy":
                            payload = self._ticket_payload_locked(ticket, 1)
                            if degraded:
                                payload = self._merge_cleanup_degraded(
                                    payload, self._unique(degraded)
                                )
                            return 202, payload

                    real_remaining = real_deadline - time.monotonic()
                    if real_remaining <= 0.0:
                        audit_outcome = self._write_wait_audit_outcome_locked(
                            "session_wait",
                            client=client,
                            ticket=ticket_id,
                            decision="queued",
                            reason="queued",
                            wait_started_at=wait_started_at,
                            blocking=False,
                        )
                        if audit_outcome == "failed":
                            return 503, self._payload_with_degradation(
                                self._audit_failed_payload("write"), degraded
                            )
                        active_payload = self._wait_active_payload_locked(client, ticket_id)
                        still_granting = (
                            self._grant_inflight is not None
                            and self._grant_inflight.ticket is ticket
                        )
                        if ticket in self._queue:
                            position = self._queue.index(ticket) + 1
                        elif still_granting or active_payload is not None:
                            position = 1
                        else:
                            return 409, self._payload_with_degradation(
                                {"error": "coordination_changed"}, degraded
                            )
                        payload = self._ticket_payload_locked(ticket, position)
                        if degraded:
                            payload = self._merge_cleanup_degraded(
                                payload, self._unique(degraded)
                            )
                        return 202, payload

                    now = self._time_fn()
                    ticket_remaining = max(0.0, ticket.touched_at + SESSION_TTL_S - now)
                    owner_remaining = real_remaining
                    if self._active is not None:
                        owner_remaining = max(0.0, self._active.effective_expiry() - now)
                    elif self._grace_blocks_stranger_locked(ticket.client):
                        owner_remaining = self._grace_remaining_locked()
                    wait_for = min(real_remaining, ticket_remaining, owner_remaining)
                    lease_end_remaining = self._lease_end_wait_remaining_locked()
                    if lease_end_remaining is not None:
                        wait_for = min(wait_for, lease_end_remaining)
                    if wait_for <= 0.0:
                        continue
                    # Precondition: one blocking HTTP wait per ticket, and at
                    # most SESSION_WAIT_MAX_IN_FLIGHT of them. The loopback
                    # pool is sized for that (MAX_HTTP_WORKERS = MAX_SESSION_QUEUE
                    # + 32). A duplicate, or a wait past the cap, must answer
                    # now. Condition.wait would hold this worker until timeout.
                    if admitted_ticket is None:
                        if not self._try_admit_session_wait_locked(
                            ticket.ticket_id, real_deadline
                        ):
                            return self._session_wait_not_admitted_locked(
                                ticket, degraded
                            )
                        admitted_ticket = ticket.ticket_id
                    self._condition.wait(wait_for)
            finally:
                if admitted_ticket is not None:
                    self._blocking_session_waits.pop(admitted_ticket, None)

    def _try_admit_session_wait_locked(self, ticket_id: str, deadline: float) -> bool:
        """Take the one blocking slot for this ticket, if the quota has room.

        Caller holds the coordinator lock. False means this HTTP wait must
        return now: another wait already holds the ticket, or
        SESSION_WAIT_MAX_IN_FLIGHT slots are taken. The pool in
        loopback.MAX_HTTP_WORKERS budgets that many session waits and no
        duplicates. deadline is the admitted call's monotonic end, so a
        refusal can report retry_after_s.
        """
        if (
            ticket_id in self._blocking_session_waits
            or len(self._blocking_session_waits) >= SESSION_WAIT_MAX_IN_FLIGHT
        ):
            return False
        self._blocking_session_waits[ticket_id] = deadline
        return True

    def _session_wait_not_admitted_locked(
        self, ticket: _Ticket, degraded: list
    ) -> tuple[int, dict]:
        """202 for a wait that does not hold a worker.

        status stays queued, with the same ticket fields a timed-out wait
        returns, plus session_wait_quota so the refusal is visible.
        duplicate: this ticket already has its one blocking wait.
        full: the session-wait quota is taken by other tickets.
        retry_after_s is what remains of that blocking wait, or 0 when
        the quota is full and this ticket has no holder.

        This refusal does not write a session_wait audit row. The timeout
        path does. An audit write here would bump the revision and persist
        a snapshot on every duplicate, which is the spin this refusal
        avoids. The HTTP log line SESSION event=wait status=202 is the record.
        """
        if ticket in self._queue:
            position = self._queue.index(ticket) + 1
        else:
            position = 1
        payload = self._ticket_payload_locked(ticket, position)
        holder_deadline = self._blocking_session_waits.get(ticket.ticket_id)
        if holder_deadline is not None:
            payload["session_wait_quota"] = "duplicate"
            payload["retry_after_s"] = max(0.0, holder_deadline - time.monotonic())
        else:
            payload["session_wait_quota"] = "full"
            payload["retry_after_s"] = 0.0
        if degraded:
            payload = self._merge_cleanup_degraded(payload, self._unique(degraded))
        return 202, payload

    def heartbeat(
        self, client: ClientIdentity, lease_token: str | None
    ) -> tuple[int, dict]:
        with self._condition:
            degraded = self._expire_due()
            lease, error = self._validate_token_locked(client, lease_token)
            if lease is None:
                return self._token_error_tuple(error, degraded)
            probe = self._idle_hold_probe
            refused = False
            work_idle_s = 0.0
            if (
                probe is not None
                and self._time_fn() - lease.last_work_at >= LEASE_WORK_IDLE_S
            ):
                session_id = client.session_id
                lease_id = lease.lease_id
                self._condition.release()
                try:
                    try:
                        hold = bool(probe(session_id, lease_id, LEASE_WORK_IDLE_S))
                    except Exception:
                        hold = False
                finally:
                    self._condition.acquire()
                degraded = self._unique([*degraded, *self._expire_due()])
                lease, error = self._validate_token_locked(client, lease_token)
                if lease is None:
                    return self._token_error_tuple(error, degraded)
                work_idle_s = self._time_fn() - lease.last_work_at
                refused = hold and work_idle_s >= LEASE_WORK_IDLE_S
            if refused:
                if not self._write_audit_locked(
                    "session_heartbeat",
                    client=client,
                    reason="owner_heartbeat",
                    duration_s=0.0,
                    lease_id=lease.lease_id,
                    decision="work_idle",
                ):
                    return 503, self._payload_with_degradation(
                        self._audit_failed_payload("write"), degraded
                    )
                if self._active is not lease:
                    return 409, self._payload_with_degradation(
                        {"error": "lease_invalid"}, degraded
                    )
                # The audit write dropped the lock: work that landed in
                # that window restarts the idle clock, so recheck it.
                work_idle_s = self._time_fn() - lease.last_work_at
                if work_idle_s >= LEASE_WORK_IDLE_S:
                    payload = self._active_payload_locked(lease)
                    payload["renewal_refused"] = "work_idle"
                    payload["work_idle_s"] = work_idle_s
                    if degraded:
                        payload = self._merge_cleanup_degraded(payload, degraded)
                    return 200, payload
            if not self._write_audit_locked(
                "session_heartbeat",
                client=client,
                reason="owner_heartbeat",
                duration_s=0.0,
                lease_id=lease.lease_id,
                decision="renewed",
            ):
                return 503, self._payload_with_degradation(
                    self._audit_failed_payload("write"), degraded
                )
            if self._active is not lease:
                return 409, self._payload_with_degradation(
                    {"error": "lease_invalid"}, degraded
                )
            expires_at = self._time_fn() + SESSION_TTL_S
            if lease.expires_at != expires_at:
                lease.expires_at = expires_at
                self._bump_revision_locked()
            payload = self._active_payload_locked(lease)
            if degraded:
                payload = self._merge_cleanup_degraded(payload, degraded)
            return 200, payload

    def active_lease_id(
        self,
        client: ClientIdentity,
        lease_token: str | None,
        *,
        blocking: bool = True,
    ) -> str | None:
        """Lease id for a token that would pass authorize, without renewing it.

        None once the lease's effective expiry has passed, which is when
        _expire_due ends it; this reads the clock and runs no cleanup. With
        blocking=False, also None when another thread holds the lock
        (inbox 6310: a report must not wait on it).
        """
        if not self._condition.acquire(blocking=blocking):
            return None
        try:
            lease, _error = self._validate_token_locked(client, lease_token)
            if lease is not None and self._time_fn() >= lease.effective_expiry():
                lease = None
        finally:
            self._condition.release()
        if lease is None:
            return None
        return lease.lease_id

    def release(
        self,
        client: ClientIdentity,
        lease_token: str | None,
        reason: str = "owner_release",
    ) -> tuple[int, dict]:
        with self._condition:
            degraded = self._expire_due()
            lease, error = self._validate_token_locked(client, lease_token)
            if lease is None:
                return self._token_error_tuple(error, degraded)
            cleanup_result, release_degraded = self._release_active_locked(reason)
            degraded.extend(release_degraded)
            if self._active is lease:
                # A failed WAL arm or a stopping daemon leaves it active.
                return 503, {
                    **self._audit_failed_payload("wal_arm"),
                    "cleanup_degraded": self._unique(degraded),
                }
            if cleanup_result.get("error") == "lifecycle_cleanup_pending":
                return 202, {
                    "error": "lifecycle_cleanup_pending",
                    "released": False,
                    "cleanup_degraded": self._unique(degraded),
                }
            return 200, {
                "released": True,
                "cleanup": cleanup_result,
                "cleanup_degraded": self._unique(degraded),
            }

    def clear_renewed_lease(self) -> None:
        """Forget any lease this thread just renewed. Command handlers call this
        before they do work, so a reused worker thread cannot report a previous
        request's lease."""
        self._renewed_lease.lease_id = None

    def renewed_lease_id(self) -> str | None:
        """The lease authorize renewed on this thread, or None if it did not."""
        value = getattr(self._renewed_lease, "lease_id", None)
        if isinstance(value, str) and value:
            return value
        return None

    def _note_renewed_lease(self, lease_id: str) -> None:
        self._renewed_lease.lease_id = lease_id

    def validate_active_lease_readonly(
        self, client: ClientIdentity, lease_token: str | None
    ) -> bool:
        """True when the token is the active lease. Does not move its clocks."""

        with self._condition:
            lease, _error = self._validate_token_locked(client, lease_token)
            return lease is not None and lease is self._active

    def authorize(
        self,
        client: ClientIdentity,
        lease_token: str | None,
        command: str,
        operation_timeout_s: float = 0.0,
    ) -> AuthorizationDecision:
        self.clear_renewed_lease()
        with self._condition:
            degraded = tuple(self._expire_due())
            requires_lease = command_requires_lease(command)
            if not requires_lease:
                lease = None
                if lease_token is not None:
                    lease, _ = self._validate_token_locked(client, lease_token)
                if lease is not None:
                    audit_ok = self._write_audit_locked(
                        "session_authorized",
                        client=client,
                        reason="lease_valid",
                        duration_s=0.0,
                        lease_id=lease.lease_id,
                        command=command,
                        decision="owner_read",
                    )
                    if self._active is lease and audit_ok:
                        # Owner reads stay authorized and audited. They do not
                        # extend expires_at and are not a renewal stamp.
                        # file_matches renews through session_heartbeat instead.
                        lease.last_work_at = self._time_fn()
                        return AuthorizationDecision(
                            True,
                            200,
                            "",
                            client.session_id,
                            lease_id=lease.lease_id,
                            cleanup_degraded=degraded,
                        )
                    return AuthorizationDecision(
                        True, 200, "", None, cleanup_degraded=degraded
                    )
                self._write_audit_locked(
                    "session_authorized",
                    client=client,
                    reason="read_only",
                    duration_s=0.0,
                    command=command,
                    decision="read",
                )
                return AuthorizationDecision(
                    True, 200, "", None, cleanup_degraded=degraded
                )

            lease, error = self._validate_token_locked(client, lease_token)
            if lease is None:
                if lease_token is None:
                    error = "lease_required"
                status = self._token_error_status(error)
                self._write_audit_locked(
                    "session_rejected",
                    client=client,
                    reason=error,
                    duration_s=0.0,
                    command=command,
                    decision=error,
                    blocking=error != "session_granting",
                )
                return AuthorizationDecision(
                    False, status, error, None, cleanup_degraded=degraded
                )

            if not self._write_audit_locked(
                "session_authorized",
                client=client,
                reason="lease_valid",
                duration_s=0.0,
                lease_id=lease.lease_id,
                command=command,
                decision="mutation",
            ):
                return AuthorizationDecision(
                    False,
                    503,
                    "audit_failed",
                    None,
                    cleanup_degraded=degraded,
                    audit_stage="write",
                )
            if self._active is not lease:
                return AuthorizationDecision(
                    False, 409, "lease_invalid", None, cleanup_degraded=degraded
                )
            now = self._time_fn()
            lease.expires_at = now + SESSION_TTL_S
            lease.last_work_at = now
            pin_seconds = self._bounded_operation_timeout(operation_timeout_s)
            deadline = now + pin_seconds if pin_seconds > 0.0 else None
            reservation_id = uuid.uuid4().hex
            lease.pending_authorizations.append(
                _PendingAuthorization(
                    reservation_id=reservation_id,
                    command=command,
                    deadline=deadline,
                )
            )
            self._bump_revision_locked()
            self._note_renewed_lease(lease.lease_id)
            return AuthorizationDecision(
                True,
                200,
                "",
                client.session_id,
                lease_id=lease.lease_id,
                reservation_id=reservation_id,
                cleanup_degraded=degraded,
            )

    def commit_authorization(
        self,
        owner_session_id: str,
        lease_id: str,
        reservation_id: str,
        command_id: int,
        command: str,
        args: object,
    ) -> bool:
        """Consume one exact reservation and register a claimable command.

        Committed commands without an operation deadline remain attributable but do
        not extend the lease TTL.  Callers hold their state/operation lock first, so
        this condition acquisition is the authority linearization point.
        """

        with self._condition:
            lease = self._active
            if (
                lease is None
                or lease.client.session_id != owner_session_id
                or lease.lease_id != lease_id
            ):
                return False
            authorization_index = next(
                (
                    index
                    for index, pending in enumerate(lease.pending_authorizations)
                    if pending.reservation_id == reservation_id
                    and pending.command == command
                ),
                None,
            )
            if authorization_index is None or command_id in lease.committed_commands:
                return False
            pending = lease.pending_authorizations.pop(authorization_index)
            lease.committed_commands[command_id] = command
            if pending.deadline is not None and pending.deadline > self._time_fn():
                lease.operation_pins[command_id] = pending.deadline
            if (
                command == "vehicle_trace"
                and isinstance(args, dict)
                and args.get("mode") == "start"
            ):
                lease.vehicle_active = True
            elif command == "vehicle_control" and self._has_nonzero_control(args):
                lease.vehicle_active = True
            self._bump_revision_locked()
            self._condition.notify_all()
            return True

    def claim_dispatch(
        self,
        owner_session_id: str,
        lease_id: str,
        command_id: int,
        command: str,
    ) -> bool:
        """Atomically prove that a queued mutation still belongs to the active lease."""

        with self._condition:
            lease = self._active
            claimed = bool(
                lease is not None
                and lease.client.session_id == owner_session_id
                and lease.lease_id == lease_id
                and lease.committed_commands.get(command_id) == command
            )
            if claimed:
                lease.delivered_work = True
            return claimed

    def note_peer_bound(self, run_id: str, peer: str, instance: str) -> None:
        run_id = self._require_lease_end_id(run_id, "run_id")
        peer = self._require_peer(peer)
        instance = self._require_lease_end_id(instance, "instance")
        with self._condition:
            self._expire_rows_locked()
            self._peer_registry[(run_id, peer)] = instance
            self._condition.notify_all()

    def peer_registered(self, run_id: str, peer: str, instance: str) -> bool:
        # Memory-only read: safe under the broker lock (§2.15), never
        # reaches _expire_due or any expiry path.
        with self._condition:
            return self._peer_registry.get((run_id, peer)) == instance

    def note_processes_gone(self, run_id: str, role: str | None) -> None:
        run_id = self._require_lease_end_id(run_id, "run_id")
        peers = self._peers_for_role(role)
        with self._condition:
            self._expire_rows_locked()
            changed = False
            for peer in peers:
                key = (run_id, peer)
                if key in self._lease_end_rows:
                    del self._lease_end_rows[key]
                    changed = True
                if key in self._peer_registry:
                    del self._peer_registry[key]
                    changed = True
            # A gone server takes the floors its cleared close reported, so
            # a later client floor cannot bring its row back.
            current = self._lease_end_round
            if "server" in peers and current is not None:
                current.server_floors.pop(run_id, None)
            if changed:
                self._condition.notify_all()

    def seed_restart_debt(self, pairs: list[tuple[str, str | None]]) -> None:
        # Every pair is checked before any row is seeded, so a bad pair
        # raises with nothing changed.
        keys = [
            (self._require_lease_end_id(run_id, "run_id"), peer)
            for run_id, role in pairs
            for peer in self._peers_for_role(role)
        ]
        with self._condition:
            self._expire_rows_locked()
            changed = False
            now = self._time_fn()
            for key in keys:
                if key in self._lease_end_rows:
                    continue
                run_id, peer = key
                instance = self._peer_registry.get(key, "")
                self._lease_end_rows[key] = _LeaseEndRow(
                    run_id=run_id,
                    peer=peer,
                    instance=instance,
                    state="owed",
                    round_id=0,
                    deadline=now,
                    reasons=["daemon_restart"],
                    owed_since=now,
                )
                changed = True
            if changed:
                self._condition.notify_all()

    def lease_end_round(
        self, session_id: str, lease_id: str
    ) -> dict[str, object] | None:
        session_id = self._require_lease_end_id(session_id, "session_id")
        lease_id = self._require_lease_end_id(lease_id, "lease_id")
        with self._condition:
            self._expire_rows_locked()
            current = self._lease_end_round
            if (
                current is None
                or current.session_id != session_id
                or current.lease_id != lease_id
            ):
                return None
            rows = [
                {
                    "run_id": row.run_id,
                    "peer": row.peer,
                    "instance": row.instance,
                }
                for row in self._sorted_rows_locked()
                if row.round_id == current.round_id
                and row.state == "pending"
                and not row.reported
            ]
            # The round's age, not when it opened: the broker times the
            # server close on its own clock (§2.4).
            return {
                "round": current.round_id,
                "generation": self._daemon_generation,
                "lease_id": current.lease_id,
                "age_s": max(0.0, self._time_fn() - current.opened_at),
                "rows": rows,
            }

    def note_close_round(
        self, round_id: int, reports: list[dict[str, object]]
    ) -> set[tuple[str, str]]:
        round_id = self._require_round_id(round_id)
        # Every report is checked before any row changes, so a bad report
        # raises with nothing applied; a published close needs its id.
        checked: list[tuple[tuple[str, str], dict[str, object]]] = []
        for report in reports:
            key = (
                self._require_lease_end_id(report.get("run_id"), "run_id"),
                self._require_peer(report.get("peer")),
            )
            if report.get("action") == "published":
                self._require_lease_end_id(report.get("close_id"), "close_id")
            checked.append((key, report))
        accepted: set[tuple[str, str]] = set()
        with self._condition:
            self._expire_rows_locked()
            current = self._lease_end_round
            if current is None or current.round_id != round_id:
                return accepted
            for key, report in checked:
                peer = key[1]
                action = report.get("action")
                row = self._lease_end_rows.get(key)
                if (
                    row is None
                    or row.round_id != round_id
                    or row.state != "pending"
                    or row.reported
                ):
                    continue
                if action == "published":
                    row.state = "closing"
                    row.close_id = str(report.get("close_id") or "")
                    row.reported = True
                    row.required_floors = self._floors_by_key(
                        report.get("carried_floors")
                    )
                    accepted.add(key)
                elif action == "deferred":
                    if peer != "server":
                        continue
                    row.reported = True
                    accepted.add(key)
                elif action == "unreachable":
                    reason = str(report.get("reason") or "unreachable")
                    if reason == "close_not_supported":
                        self._settle_row_locked(row)
                    else:
                        self._set_row_owed_locked(row, [reason])
                    accepted.add(key)
                else:
                    continue
            if accepted:
                self._condition.notify_all()
        return accepted

    def note_close_published(
        self,
        round_id: int,
        run_id: str,
        peer: str,
        close_id: str,
        carried_floors: object,
    ) -> bool:
        round_id = self._require_round_id(round_id)
        run_id = self._require_lease_end_id(run_id, "run_id")
        peer = self._require_peer(peer)
        close_id = self._require_lease_end_id(close_id, "close_id")
        with self._condition:
            self._expire_rows_locked()
            current = self._lease_end_round
            row = self._lease_end_rows.get((run_id, peer))
            if (
                current is None
                or current.round_id != round_id
                or row is None
                or row.round_id != round_id
                or row.state != "pending"
                or not row.reported
            ):
                return False
            row.state = "closing"
            row.close_id = str(close_id)
            row.required_floors = self._floors_by_key(carried_floors)
            self._condition.notify_all()
            return True

    def note_close_unreachable(
        self, round_id: int, run_id: str, peer: str, reason: str
    ) -> bool:
        round_id = self._require_round_id(round_id)
        run_id = self._require_lease_end_id(run_id, "run_id")
        peer = self._require_peer(peer)
        if not isinstance(reason, str) or not reason:
            raise ValueError("invalid_reason")
        with self._condition:
            self._expire_rows_locked()
            current = self._lease_end_round
            row = self._lease_end_rows.get((run_id, peer))
            if (
                current is None
                or current.round_id != round_id
                or row is None
                or row.round_id != round_id
                or row.state != "pending"
                or not row.reported
            ):
                return False
            if reason == "close_not_supported":
                self._settle_row_locked(row)
            else:
                self._set_row_owed_locked(row, [reason])
            self._condition.notify_all()
            return True

    def lease_close_deliverable(self, round_id: int) -> bool:
        round_id = self._require_round_id(round_id)
        with self._condition:
            self._expire_rows_locked()
            current = self._lease_end_round
            return (
                self._active is None
                and self._grant_inflight is None
                and current is not None
                and current.round_id == round_id
            )

    def note_close_outcomes(
        self, outcomes: list[dict[str, object]]
    ) -> list[str]:
        results: list[str] = []
        with self._condition:
            self._expire_rows_locked()
            changed = False
            for outcome in outcomes:
                applied = self._apply_close_outcome_locked(outcome)
                results.append("applied" if applied else "ignored")
                if applied:
                    changed = True
            if changed:
                self._condition.notify_all()
        return results

    def reservation_active(
        self,
        owner_session_id: str,
        lease_id: str,
        reservation_id: str,
        command: str,
        *,
        expire: bool = True,
    ) -> bool:
        """Exact authority check; monitors may inspect TTL without running cleanup.

        The normal path expires the lease as before. A cancellation monitor must
        return False immediately at expiry, before a possibly slow release hook:
        it needs to stop its own supervised writer before ordinary cleanup runs.
        """

        with self._condition:
            if expire:
                self._expire_due()
            lease = self._active
            return bool(
                lease is not None
                and (expire or self._time_fn() < lease.effective_expiry())
                and lease.client.session_id == owner_session_id
                and lease.lease_id == lease_id
                and any(
                    pending.reservation_id == reservation_id
                    and pending.command == command
                    for pending in lease.pending_authorizations
                )
            )

    def committed_until(
        self,
        owner_session_id: str,
        lease_id: str,
        command_id: int,
        command: str,
    ) -> float | None:
        """Until when the committed command is still of the active lease, by the clock alone.

        None when it is not, now. Nothing expires here. The lifecycle asks right
        before it creates a process, with the lock that the cleanup of an ended
        lease needs; it then reads a file and holds this answer against the
        clock once more with still_before, which takes no lock.
        """

        with self._condition:
            lease = self._active
            if (
                lease is None
                or lease.client.session_id != owner_session_id
                or lease.lease_id != lease_id
                or lease.committed_commands.get(command_id) != command
            ):
                return None
            until = lease.effective_expiry()
            return until if self._time_fn() < until else None

    def committed_active(
        self,
        owner_session_id: str,
        lease_id: str,
        command_id: int,
        command: str,
    ) -> bool:
        """The committed command is still of the active lease, by the clock alone. Nothing expires here."""

        return (
            self.committed_until(owner_session_id, lease_id, command_id, command)
            is not None
        )

    def still_before(self, moment: float) -> bool:
        """The clock of the coordinator has not reached ``moment`` yet: a read of the clock, without the lock."""

        return self._time_fn() < moment

    def cleanup_authority_active(
        self, owner_session_id: str, lease_id: str
    ) -> bool:
        """Fence late cleanup work to the exact lease still in RELEASING."""

        with self._condition:
            lease = self._releasing
            return bool(
                lease is not None
                and lease.client.session_id == owner_session_id
                and lease.lease_id == lease_id
            )

    def abort_reservation(
        self,
        owner_session_id: str,
        lease_id: str,
        reservation_id: str,
        reason: str,
        *,
        expire: bool = True,
    ) -> tuple[str, ...]:
        """Abort one exact reservation of an operation that could not complete.

        With ``expire=False`` a lease that has ended is not released here: a
        stop of the lifecycle aborts with the lock that the cleanup of a lease
        needs.
        """

        if not isinstance(reason, str) or not reason:
            raise ValueError("invalid_abort_reason")
        with self._condition:
            degraded = self._expire_due(release_lease=expire)
            lease = self._exact_lease_locked(owner_session_id, lease_id)
            if lease is None:
                return tuple(self._unique(degraded))
            authorization_index = next(
                (
                    index
                    for index, pending in enumerate(lease.pending_authorizations)
                    if pending.reservation_id == reservation_id
                ),
                None,
            )
            if authorization_index is None:
                return tuple(self._unique(degraded))
            pending = lease.pending_authorizations.pop(authorization_index)
            self._bump_revision_locked()
            if not self._write_audit_locked(
                "session_rejected",
                client=lease.client,
                reason=reason,
                duration_s=0.0,
                lease_id=lease.lease_id,
                command=pending.command,
                decision="authorization_aborted",
            ):
                degraded.append("audit_failed")
            self._condition.notify_all()
            degraded.extend(self._expire_due(release_lease=expire))
            return tuple(self._unique(degraded))

    def reject_reservation(
        self,
        owner_session_id: str,
        lease_id: str,
        reservation_id: str,
        reason: str,
        http_status: int = 409,
        *,
        expire: bool = True,
    ) -> AuthorizationDecision:
        """Refuse one exact reservation and note why.

        With ``expire=False`` a lease that has ended is not released here: the
        lifecycle refuses with the lock that the cleanup of a lease needs.
        """

        if not isinstance(reason, str) or not reason:
            raise ValueError("invalid_rejection_reason")
        if not isinstance(http_status, int) or isinstance(http_status, bool):
            raise ValueError("invalid_http_status")
        with self._condition:
            degraded = self._expire_due(release_lease=expire)
            lease = self._exact_lease_locked(owner_session_id, lease_id)
            if lease is None:
                return AuthorizationDecision(
                    False,
                    http_status,
                    reason,
                    None,
                    cleanup_degraded=tuple(self._unique(degraded)),
                    audit_stage=_echoed_audit_stage(reason),
                )
            authorization_index = next(
                (
                    index
                    for index, pending in enumerate(lease.pending_authorizations)
                    if pending.reservation_id == reservation_id
                ),
                None,
            )
            pending = (
                lease.pending_authorizations.pop(authorization_index)
                if authorization_index is not None
                else None
            )
            if pending is not None:
                self._bump_revision_locked()
            audit_ok = self._write_audit_locked(
                "session_rejected",
                client=lease.client,
                reason=reason,
                duration_s=0.0,
                lease_id=lease.lease_id,
                command=pending.command if pending is not None else "",
                decision="authorization_rejected",
            )
            self._condition.notify_all()
            degraded.extend(self._expire_due(release_lease=expire))
            if not audit_ok:
                return AuthorizationDecision(
                    False,
                    503,
                    "audit_failed",
                    None,
                    cleanup_degraded=tuple(self._unique([*degraded, "audit_failed"])),
                    audit_stage="write",
                )
            return AuthorizationDecision(
                False,
                http_status,
                reason,
                None,
                cleanup_degraded=tuple(self._unique(degraded)),
                audit_stage=_echoed_audit_stage(reason),
            )

    def discard_committed(
        self,
        client: ClientIdentity,
        lease_id: str,
        command_id: int,
        command: str,
        reason: str,
        *,
        expire: bool = True,
    ) -> tuple[str, ...]:
        """Close committed metadata and leave a durable rejection event.

        With ``expire=False`` a lease that has ended is not released here: the
        state of the bridge gives up the commands of a run for the lifecycle,
        with the lock that the cleanup of a lease needs.
        """

        with self._condition:
            degraded = self._expire_due(release_lease=expire)
            lease = self._exact_lease_locked(client.session_id, lease_id)
            if lease is not None:
                lease.committed_commands.pop(command_id, None)
                lease.operation_pins.pop(command_id, None)
                self._bump_revision_locked()
            if not self._write_audit_locked(
                "session_rejected",
                client=client,
                reason=reason,
                duration_s=0.0,
                lease_id=lease_id,
                command=command,
                command_id=command_id,
                decision="dispatch_discarded",
            ):
                degraded.append("audit_failed")
            self._condition.notify_all()
            degraded.extend(self._expire_due(release_lease=expire))
            return tuple(self._unique(degraded))

    def finish_operation_exact(
        self,
        owner_session_id: str,
        lease_id: str,
        command_id: int,
        *,
        command_succeeded: bool = False,
        expire: bool = True,
    ) -> None:
        """Close one committed command of one exact lease.

        With ``expire=False`` a lease that has ended is not released here: the
        lifecycle closes its command with the lock that the cleanup of a lease
        needs.
        """

        with self._condition:
            self._expire_due(release_lease=expire)
            lease = self._exact_lease_locked(owner_session_id, lease_id)
            if lease is None:
                return
            removed_command = lease.committed_commands.pop(command_id, None)
            removed_pin = lease.operation_pins.pop(command_id, None)
            if removed_command == "vehicle_release" and command_succeeded:
                lease.vehicle_active = False
            if removed_command is not None or removed_pin is not None:
                self._bump_revision_locked()
            self._condition.notify_all()
            self._expire_due(release_lease=expire)

    def abort_authorization(
        self, owner_session_id: str, command: str, reason: str
    ) -> tuple[str, ...]:
        if not isinstance(reason, str) or not reason:
            raise ValueError("invalid_abort_reason")

        with self._condition:
            degraded = self._expire_due()
            lease = self._active
            if lease is None or lease.client.session_id != owner_session_id:
                lease = self._releasing
            if lease is None or lease.client.session_id != owner_session_id:
                return tuple(self._unique(degraded))

            authorization_index = next(
                (
                    index
                    for index, pending in enumerate(lease.pending_authorizations)
                    if pending.command == command
                ),
                None,
            )
            if authorization_index is None:
                return tuple(self._unique(degraded))
            lease.pending_authorizations.pop(authorization_index)

            self._bump_revision_locked()
            if not self._write_audit_locked(
                "session_rejected",
                client=lease.client,
                reason=reason,
                duration_s=0.0,
                lease_id=lease.lease_id,
                command=command,
                decision="authorization_aborted",
            ):
                degraded.append("audit_failed")
            self._condition.notify_all()
            degraded.extend(self._expire_due())
            return tuple(self._unique(degraded))

    def reject_authorization(
        self,
        owner_session_id: str,
        command: str,
        reason: str,
        http_status: int = 409,
    ) -> AuthorizationDecision:
        if not isinstance(reason, str) or not reason:
            raise ValueError("invalid_rejection_reason")
        if not isinstance(http_status, int) or isinstance(http_status, bool):
            raise ValueError("invalid_http_status")

        with self._condition:
            degraded = self._expire_due()
            lease = self._active
            if lease is None or lease.client.session_id != owner_session_id:
                lease = self._releasing
            if lease is None or lease.client.session_id != owner_session_id:
                return AuthorizationDecision(
                    False,
                    http_status,
                    reason,
                    None,
                    cleanup_degraded=tuple(self._unique(degraded)),
                    audit_stage=_echoed_audit_stage(reason),
                )

            authorization_index = next(
                (
                    index
                    for index, pending in enumerate(lease.pending_authorizations)
                    if pending.command == command
                ),
                None,
            )
            if authorization_index is not None:
                lease.pending_authorizations.pop(authorization_index)
                self._bump_revision_locked()

            audit_ok = self._write_audit_locked(
                "session_rejected",
                client=lease.client,
                reason=reason,
                duration_s=0.0,
                lease_id=lease.lease_id,
                command=command,
                decision="authorization_rejected",
            )
            self._condition.notify_all()
            degraded.extend(self._expire_due())
            if not audit_ok:
                return AuthorizationDecision(
                    False,
                    503,
                    "audit_failed",
                    None,
                    cleanup_degraded=tuple(self._unique([*degraded, "audit_failed"])),
                    audit_stage="write",
                )
            return AuthorizationDecision(
                False,
                http_status,
                reason,
                None,
                cleanup_degraded=tuple(self._unique(degraded)),
                audit_stage=_echoed_audit_stage(reason),
            )

    def admin_release(self, lease_id: str, reason: str) -> tuple[int, dict[str, object]]:
        if not isinstance(lease_id, str) or not lease_id:
            return 400, {"error": "invalid_lease_id"}
        if not isinstance(reason, str) or not reason.strip():
            return 400, {"error": "invalid_reason"}
        with self._condition:
            degraded = self._expire_due()
            lease = self._active
            if lease is None or lease.lease_id != lease_id:
                return 404, {"error": "lease_not_found"}
            if (
                self._grant_inflight is not None
                and self._grant_inflight.lease is lease
            ):
                return 409, {"error": "session_granting"}
            if not self._write_audit_locked(
                "admin_release",
                client=lease.client,
                reason=reason.strip(),
                duration_s=0.0,
                lease_id=lease.lease_id,
                decision="confirmed",
            ):
                return 503, self._audit_failed_payload("write")
            if self._active is not lease:
                return 409, {"error": "lease_invalid"}
            cleanup, release_degraded = self._release_active_locked("admin_release")
            degraded.extend(release_degraded)
            if self._active is lease:
                # A failed WAL arm or a stopping daemon leaves it active.
                return 503, {
                    **self._audit_failed_payload("wal_arm"),
                    "cleanup_degraded": self._unique(degraded),
                }
            if cleanup.get("error") == "lifecycle_cleanup_pending":
                return 202, {
                    "error": "lifecycle_cleanup_pending",
                    "released": False,
                    "lease_id": lease_id,
                    "cleanup_degraded": self._unique(degraded),
                }
            return 200, {
                "released": True,
                "lease_id": lease_id,
                "cleanup": cleanup,
                "cleanup_degraded": self._unique(degraded),
            }

    def finish_operation(self, owner_session_id: str, command_id: int) -> None:
        with self._condition:
            self._expire_due()
            if self._active is None or self._active.client.session_id != owner_session_id:
                return
            removed = self._active.operation_pins.pop(command_id, None)
            if removed is not None:
                self._bump_revision_locked()
            self._condition.notify_all()
            self._expire_due()

    def note_command(
        self,
        owner_session_id: str,
        command_id: int,
        command: str,
        args: object,
    ) -> None:
        with self._condition:
            self._expire_due()
            lease = self._active
            if lease is None or lease.client.session_id != owner_session_id:
                return

            authorization_index = next(
                (
                    index
                    for index, pending in enumerate(lease.pending_authorizations)
                    if pending.command == command
                ),
                None,
            )
            if authorization_index is None:
                return
            pending = lease.pending_authorizations.pop(authorization_index)
            if pending.deadline is not None and pending.deadline > self._time_fn():
                lease.operation_pins[command_id] = pending.deadline

            if (
                command == "vehicle_trace"
                and isinstance(args, dict)
                and args.get("mode") == "start"
            ):
                lease.vehicle_active = True
            elif command == "vehicle_control" and self._has_nonzero_control(args):
                lease.vehicle_active = True
            self._bump_revision_locked()

    def status(self, client: ClientIdentity) -> dict:
        with self._condition:
            degraded = self._expire_due()
            provisional = (
                self._grant_inflight.lease
                if self._grant_inflight is not None
                and self._active is self._grant_inflight.lease
                else None
            )
            visible_active = self._active if self._active is not provisional else None
            owner = (
                self._public_lease_locked(visible_active)
                if visible_active is not None
                else None
            )
            if owner is None and self._releasing is not None:
                owner = self._public_lease_locked(self._releasing)
                owner["state"] = "releasing"

            queue = []
            self_payload: dict[str, object] = {"state": "none", "position": None}
            for position, ticket in enumerate(self._queue, start=1):
                item = {
                    "ticket": ticket.ticket_id,
                    "purpose": ticket.purpose,
                    "position": position,
                    "priority": ticket.priority,
                    "client": ticket.client.public_payload(),
                    "age_s": max(0.0, self._time_fn() - ticket.created_at),
                }
                queue.append(item)
                if ticket.client == client:
                    self_payload = {
                        "state": "queued",
                        "ticket": ticket.ticket_id,
                        "position": position,
                        "priority": ticket.priority,
                    }

            if (
                self._grant_inflight is not None
                and self._grant_inflight.lease.client == client
            ):
                self_payload = {
                    "state": "queued",
                    "lease_id": self._grant_inflight.lease.lease_id,
                    "position": 1,
                }
                if self._grant_inflight.ticket is not None:
                    self_payload["ticket"] = self._grant_inflight.ticket.ticket_id
                    self_payload["priority"] = self._grant_inflight.ticket.priority
            elif visible_active is not None and visible_active.client == client:
                self_payload = {
                    "state": "active",
                    "lease_id": visible_active.lease_id,
                    "position": 0,
                }
            elif self._releasing is not None and self._releasing.client == client:
                self_payload = {
                    "state": "releasing",
                    "lease_id": self._releasing.lease_id,
                    "position": 0,
                }
            now = self._time_fn()
            return {
                "owner": owner,
                "queue": queue,
                "self": self_payload,
                "claimable": self._claimable_locked(now),
                "audit_fault": copy.deepcopy(self._audit_fault),
                "lifecycle_recovery_fault": copy.deepcopy(
                    self._lifecycle_recovery_fault
                ),
                "operation_tombstones": self._operation_tombstone_status_locked(),
                "cleanup_degraded": self._unique(degraded),
                "grace": self._public_grace_locked(),
                **self._status_lease_end_locked(now),
            }

    def _box_io_root(self):
        """Optional document directory. None means ``shared_root()``.

        Tests set ``_box_root`` when each coordinator needs its own queue.
        Production leaves it unset.
        """

        return getattr(self, "_box_root", None)

    def _box_apply_removed_locked(self, removed: object) -> None:
        if not isinstance(removed, list) or not removed:
            return
        now = self._time_fn()
        for item in removed:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            session_id, ticket_id = item
            if isinstance(session_id, str) and isinstance(ticket_id, str):
                self._box_tombstones[(session_id, ticket_id)] = (
                    now + OPERATION_TOMBSTONE_TTL_S
                )
        self._bump_revision_locked()
        self._condition.notify_all()

    def _box_view_locked(self, session_id: str = "") -> dict:
        from dayz_mcp import shared_box_queue

        view = shared_box_queue.read_view(
            now=self._wall_time_fn(),
            session_id=session_id,
            root=self._box_io_root(),
        )
        self._box_apply_removed_locked(view.get("removed"))
        return view

    def box_queue_public(self) -> list[dict[str, object]]:
        with self._condition:
            view = self._box_view_locked()
            if view.get("unreadable"):
                return []
            queue = view.get("queue")
            return list(queue) if isinstance(queue, list) else []

    def box_document_reason(self) -> str | None:
        with self._condition:
            view = self._box_view_locked()
            if view.get("unreadable"):
                return "box_queue_unreadable"
            return None

    def box_queue_occupies(self, session_id: str) -> bool:
        with self._condition:
            view = self._box_view_locked(session_id)
            if view.get("unreadable"):
                return True
            return view.get("occupies") is True

    def box_external_holder(self) -> dict | None:
        from dayz_mcp.box_holder import public_holder

        with self._condition:
            view = self._box_view_locked()
            raw = view.get("external_holder")
            if not isinstance(raw, dict):
                return None
            return public_holder(raw)

    def box_is_claimed(self) -> bool:
        with self._condition:
            view = self._box_view_locked()
            return view.get("claimed") is True

    def box_blocks_start(self, client: ClientIdentity) -> bool:
        with self._condition:
            view = self._box_view_locked(client.session_id)
            if view.get("unreadable"):
                return True
            return view.get("blocked") is True

    def box_claim_public(self) -> dict[str, object]:
        with self._condition:
            view = self._box_view_locked()
            if view.get("claimed") is not True:
                return {"claimed": False, "claimed_s": None}
            return {"claimed": True, "claimed_s": view.get("claimed_s")}

    def box_status_snapshot(self, session_id: str = "") -> dict:
        """One locked read of the shared document for a status request."""

        with self._condition:
            return self._box_view_locked(session_id)

    def box_claim_readonly(self) -> bool | None:
        """Is the shared box claimed? None when it cannot be read.

        b01b: the automatic repair runs inside the reaper, between two checks
        that both look at the coordination revision. `box_status_snapshot`
        records the tombstones of whatever the read purged and bumps the
        revision; a mere check must not move the revision it is checking, so
        this read only looks (`write_purge=False`) and leaves the bookkeeping
        to the next real status call.
        """

        from dayz_mcp import shared_box_queue

        try:
            view = shared_box_queue.read_view(
                now=self._wall_time_fn(),
                root=self._box_io_root(),
                write_purge=False,
            )
        except Exception:
            return None
        if not isinstance(view, dict) or view.get("unreadable"):
            return None
        return view.get("claimed") is True

    def _forget_bound_locked(self, session_id: str, ticket: str) -> None:
        if self._box_bound_ticket.get(session_id) == ticket:
            self._box_bound_ticket.pop(session_id, None)

    @staticmethod
    def _left_pairs(left: object) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        if not isinstance(left, list):
            return found
        for item in left:
            if (
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[0], str)
                and isinstance(item[1], str)
            ):
                found.append((item[0], item[1]))
        return found

    @staticmethod
    def _removed_ticket_ids(removed: object) -> set[str]:
        found: set[str] = set()
        if not isinstance(removed, list):
            return found
        for item in removed:
            if (
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[1], str)
            ):
                found.add(item[1])
        return found

    def _clear_start_pin_locked(self, lease: object) -> None:
        client = getattr(lease, "client", None)
        lease_id = getattr(lease, "lease_id", None)
        key = self._start_pin_key(client, lease_id) if client is not None else None
        if key is not None:
            self._box_next_start_ticket.pop(key, None)

    @staticmethod
    def _start_pin_key(
        client: ClientIdentity, operation_id: object
    ) -> tuple[str, str] | None:
        session_id = getattr(client, "session_id", None)
        if not isinstance(session_id, str) or not session_id:
            return None
        if not isinstance(operation_id, str) or not operation_id:
            return None
        return (session_id, operation_id)

    def bind_next_start_ticket(
        self,
        client: ClientIdentity,
        ticket: object,
        *,
        operation_id: object = None,
    ) -> None:
        """Attach the exact ticket this operation's start must use."""

        with self._condition:
            key = self._start_pin_key(client, operation_id)
            if key is not None and isinstance(ticket, str) and ticket:
                self._box_next_start_ticket[key] = ticket

    def _bound_ticket(
        self,
        client: ClientIdentity,
        ticket: object,
        *,
        operation_id: object = None,
    ) -> object:
        if isinstance(ticket, str) and ticket:
            return ticket
        key = self._start_pin_key(client, operation_id)
        if key is None:
            return None
        return self._box_next_start_ticket.get(key)

    def box_admit_start(
        self,
        client: ClientIdentity,
        ticket: object,
        *,
        operation_id: object = None,
    ) -> str | None:
        """Audit reason that refuses a new start, or None when it may proceed.

        The ticket is the one on this call or pinned to ``operation_id``.
        A session-level fallback would let a sibling skip the FIFO.
        """

        from dayz_mcp import shared_box_queue

        supplied = ticket if isinstance(ticket, str) and ticket else None
        with self._condition:
            reason = shared_box_queue.admit(
                client.session_id,
                self._bound_ticket(client, supplied, operation_id=operation_id),
                now=self._wall_time_fn,
                root=self._box_io_root(),
            )
            return reason

    def box_bind_run(
        self,
        client: ClientIdentity,
        ticket: object,
        run_id: str,
        *,
        operation_id: object = None,
        mint_if_empty: bool = False,
    ) -> str | None:
        from dayz_mcp import shared_box_queue

        supplied = self._bound_ticket(client, ticket, operation_id=operation_id)
        supplied = supplied if isinstance(supplied, str) and supplied else None
        with self._condition:
            key = self._start_pin_key(client, operation_id)
            if key is not None:
                self._box_next_start_ticket.pop(key, None)
            return shared_box_queue.bind_run(
                client.session_id,
                supplied,
                run_id,
                now=self._wall_time_fn,
                root=self._box_io_root(),
                mint_if_empty=mint_if_empty,
            )

    def box_release_run(self, session_id: str | None, run_id: str) -> None:
        from dayz_mcp import shared_box_queue

        if not isinstance(run_id, str) or not run_id:
            return
        with self._condition:
            result = shared_box_queue.release_run(
                session_id,
                run_id,
                now=self._wall_time_fn,
                root=self._box_io_root(),
            )
            self._box_apply_removed_locked(result.get("removed"))

    def box_wait_touch(
        self,
        client: ClientIdentity,
        ticket_id: object = None,
        *,
        done: bool = False,
        claim: bool = False,
        purpose: str = "box_wait",
        kind: str = "mcp",
        holder: str | None = None,
        instance: str | None = None,
        priority: str = PRIORITY_NORMAL,
        priority_reason: str | None = None,
    ) -> dict[str, object]:
        """Join, refresh, claim, or leave the shared box FIFO.

        RAM keeps tombstones for this daemon. The queue itself is the shared
        document. Tickets are not written into the durable coordination snapshot.
        A join may ask for a priority turn (fb-a2fc): it is seated ahead of the
        waiting normal turns of the shared FIFO, never of a claimed head. The
        join's ``priority_reason`` is what the turn's audit keeps.
        """

        from dayz_mcp import shared_box_queue
        from dayz_mcp.box_holder import own_name

        try:
            priority, priority_reason = validate_ticket_priority(
                priority, priority_reason, allow_missing=False
            )
        except ValueError:
            return {
                "box_ticket": None,
                "box_claimed": False,
                "box_wait_error": "bad_args",
            }
        joined_priority_turn = False

        with self._condition:
            self._purge_box_tombstones_locked()
            supplied = ticket_id if isinstance(ticket_id, str) and ticket_id else None
            if supplied is not None and self._box_tombstoned_locked(
                client.session_id, supplied
            ):
                if done:
                    self._forget_bound_locked(client.session_id, supplied)
                return {
                    "box_ticket": None,
                    "box_claimed": False,
                    "box_wait_error": "box_wait_cancelled",
                }
            if (
                not done
                and supplied is None
                and len(self._box_tombstones) >= MAX_OPERATION_TOMBSTONES
            ):
                return {
                    "box_ticket": None,
                    "box_wait_error": "box_queue_saturated",
                    "hint": "retry with wait_for_box_s=<n>",
                }
            minted = None if supplied or done else self._id_fn()
            outcome = shared_box_queue.touch(
                now=self._wall_time_fn(),
                session_id=client.session_id,
                holder=holder or client.session_id[:12],
                purpose=purpose,
                instance=instance or own_name(),
                ticket=supplied,
                new_ticket=minted,
                done=done,
                claim=claim,
                kind=kind,
                priority=priority,
                capacity=MAX_SESSION_QUEUE,
                root=self._box_io_root(),
                run_active=getattr(self, "_box_run_active", None),
            )
            self._box_apply_removed_locked(outcome.get("removed"))
            response = outcome.get("response")
            if not isinstance(response, dict):
                return {"box_ticket": None, "box_wait_error": "box_queue_unreadable"}
            bound = response.get("box_ticket")
            removed_ids = self._removed_ticket_ids(outcome.get("removed"))
            if done:
                if supplied is None:
                    for session_id, ticket_id in self._left_pairs(outcome.get("left")):
                        if session_id == client.session_id:
                            self._forget_bound_locked(session_id, ticket_id)
                elif outcome.get("unreadable") is not True:
                    entries = outcome.get("entries")
                    still_there = isinstance(entries, list) and any(
                        isinstance(item, dict) and item.get("ticket") == supplied
                        for item in entries
                    )
                    if supplied in removed_ids or not still_there:
                        self._forget_bound_locked(client.session_id, supplied)
            elif response.get("box_claimed") is True and isinstance(bound, str):
                self._box_bound_ticket[client.session_id] = bound
            joined_priority_turn = (
                minted is not None
                and priority == PRIORITY_HIGH
                and isinstance(bound, str)
                and bound == minted
            )
        if joined_priority_turn:
            self._audit_box_priority_turn(
                client, str(minted), priority_reason, response
            )
        return response

    def _audit_box_priority_turn(
        self,
        client: ClientIdentity,
        ticket: str,
        priority_reason: str | None,
        response: dict[str, object],
    ) -> None:
        """Keep who took a priority turn, and why, in the audit ledger.

        Best effort: the turn is already in the shared queue, and the audit
        sink failing must not turn a join into an error.
        """

        try:
            self._audit(
                {
                    "event": "box_priority_turn",
                    "timestamp_monotonic": self._time_fn(),
                    "client": client.public_payload(),
                    "ticket": ticket,
                    "priority": PRIORITY_HIGH,
                    "priority_reason": priority_reason,
                    "position": response.get("box_position"),
                    "decision": "queued",
                    "reason": "priority_turn",
                    "duration_s": 0.0,
                }
            )
        except Exception:
            pass

    def durable_revision(self) -> int:
        with self._condition:
            return self._revision

    def note_run_reaped(self, owner_session_id: str | None, *, expire: bool = True) -> None:
        """Wake whoever waits: a run of owner_session_id was reaped.

        With ``expire=False`` a lease that has ended is not released here: the
        reaper of the lifecycle notes its runs with the lock that the cleanup
        of a lease needs.
        """

        with self._condition:
            before = self._revision
            if isinstance(owner_session_id, str) and owner_session_id:
                self._box_leave_session_locked(owner_session_id)
            self._expire_due(release_lease=expire)
            if self._revision == before:
                self._bump_revision_locked()
            self._condition.notify_all()
        try:
            self._audit(
                {
                    "event": "run_reaped_wake",
                    "owner_session": owner_session_id,
                    "decision": "woke",
                }
            )
        except Exception:
            pass

    def snapshot_payload(self) -> dict[str, object]:
        with self._condition:
            return self._snapshot_payload_locked()

    def arm_lifecycle_recovery_fault(
        self, fault: dict[str, object]
    ) -> None:
        if not isinstance(fault, dict) or self._lifecycle_fault_id(fault) is None:
            raise ValueError("invalid_lifecycle_recovery_fault")
        with self._condition:
            if self._lifecycle_recovery_fault is not None:
                if self._lifecycle_recovery_fault == fault:
                    return
                raise RuntimeError("lifecycle_recovery_fault_exists")
            self._lifecycle_recovery_fault = copy.deepcopy(fault)
            self._bump_revision_locked()
            self._condition.notify_all()

    def clear_lifecycle_recovery_fault(self, fault_id: str) -> bool:
        with self._condition:
            current = self._lifecycle_recovery_fault
            if current is None or self._lifecycle_fault_id(current) != fault_id:
                return False
            self._lifecycle_recovery_fault = None
            self._bump_revision_locked()
            self._condition.notify_all()
            return True

    def complete_lifecycle_recovery_fault(self, fault_id: str) -> bool:
        """Atomically retire a repaired lifecycle fault and its live release fence."""

        with self._condition:
            current = self._lifecycle_recovery_fault
            if current is None or self._lifecycle_fault_id(current) != fault_id:
                return False
            lease = self._releasing
            # Arming a marker is not waiting on the lifecycle: it goes on alone.
            if lease is self._release_arming:
                lease = None
            previous = copy.deepcopy(current)
            self._lifecycle_recovery_fault = None
            if lease is None:
                self._bump_revision_locked()
                if not self._persist_snapshot_locked():
                    self._lifecycle_recovery_fault = previous
                    self._bump_revision_locked()
                    self._condition.notify_all()
                    return False
                self._condition.notify_all()
                return True

            marker_reason = (
                self._wal_marker.get("reason")
                if isinstance(self._wal_marker, dict)
                else None
            )
            audit_reason = (
                marker_reason if isinstance(marker_reason, str) and marker_reason else "owner_release"
            )
            started_event = (
                "session_expired"
                if audit_reason == "lease_ttl"
                else "session_release_started"
            )
            self._releasing = None
            self._handoff_pending = True
            self._bump_revision_locked()
            expired_tickets = self._remove_expired_tickets_locked(None)
            self._condition.notify_all()
            audit_outcome = self._write_release_audits_bounded_locked(
                lease=lease,
                started_event=started_event,
                audit_reason=audit_reason,
                cleanup_timed_out=True,
                cleanup_duration_s=0.0,
                cleanup_summary={},
                cleanup_degraded=["lifecycle_recovery_repaired"],
                expired_tickets=expired_tickets,
                wait_s=RELEASE_AUDIT_TIMEOUT_S,
            )
            if audit_outcome == "not_started":
                self._handoff_audit_failed = True
                self._latch_wal_fault_locked("audit_failed", "audit_failed")
                return False
            return True

    @staticmethod
    def _lifecycle_fault_id(fault: dict[str, object]) -> str | None:
        direct = fault.get("fault_id")
        if isinstance(direct, str) and direct:
            return direct
        header = fault.get("fault")
        nested = header.get("fault_id") if isinstance(header, dict) else None
        return nested if isinstance(nested, str) and nested else None

    def queued_session_ids(self) -> tuple[str, ...]:
        """Full session ids in the FIFO. Does not expire tickets or leases.

        The idle clock reads this from box_occupancy, which can already hold
        the lifecycle operation lock. Expiring here could start cleanup that
        takes that same lock.
        """

        with self._condition:
            return tuple(
                ticket.client.session_id
                for ticket in self._queue
                if isinstance(ticket.client.session_id, str)
            )

    def expire_due(self) -> tuple[str, ...]:
        """Run expiry side effects before callers enter their own state lock."""

        with self._condition:
            return tuple(self._expire_due())

    @property
    def release_stop_timeout_s(self) -> float:
        return self._cleanup_timeout_s + RELEASE_AUDIT_TIMEOUT_S + 1.0

    def stop_releases(self, timeout_s: float | None = None) -> bool:
        """Begin no new release, and wait for the releases in flight to end."""

        self._releases_stopped = True
        with self._condition:
            if timeout_s is None:
                timeout_s = self.release_stop_timeout_s

            # A faulted release waits for an operator, not for time.
            def none_in_flight() -> bool:
                return (
                    self._releasing is None
                    and self._release_audit_worker_active == 0
                    and not (
                        self._audit_fault is None
                        and not self._handoff_audit_failed
                        and (
                            self._handoff_pending
                            or self._wal_marker is not None
                        )
                    )
                )

            return self._condition.wait_for(none_in_flight, timeout_s)

    def expected_repair_snapshot_revision(self, fault_id: str) -> int | None:
        with self._condition:
            if (
                self._audit_fault is None
                or self._audit_fault.get("fault_id") != fault_id
            ):
                return None
            return self._revision + 1

    def auto_repair_blocker(
        self, fault_id: str, persisted_revision: int | None
    ) -> str | None:
        """Why this fault may not be repaired without a human, or None.

        b01b: the daemon-side subset of the automatic-repair conditions, read
        under the coordination lock so it cannot move between the check and
        `finalize_audit_repair`. Fail-closed: anything unknown is a blocker.
        ``persisted_revision`` is the revision the snapshot store last wrote
        (see ``auto_repair_verdict``); the repair's one bump must land exactly
        on ``expected_repair_snapshot_revision(fault_id)``.
        """

        with self._condition:
            fault = self._audit_fault
            if fault is None or fault.get("fault_id") != fault_id:
                return "fault_changed"
            operation = str(fault.get("operation") or "")
            if operation == "release":
                # d0f4: only a release whose terminal audit failed is
                # accounting. Any other release failure keeps its operator.
                failure = fault.get("failure")
                if failure == "release_audit_stalled":
                    # P1-1: no durable evidence that the cleanup reached its
                    # terminal state; fail closed for the operator.
                    return "release_cleanup_not_terminal"
                if failure != "audit_failed":
                    return "release_failure_not_auto"
            elif operation != "grant":
                return "operation_not_grant"
            # P1-2: the same allowlist/identity the verdict uses, read again
            # here so a direct caller cannot repair a synthetic or lost-WAL
            # fault either. Both sides read the marker vocabulary, not the
            # repair policy: importing `coordination_auto_repair` here would
            # pull `loopback` (and every process spawn site behind it) into the
            # import closure of the launcher, which this module is part of.
            identity = auto_repair_identity_blocker(fault)
            if identity is not None:
                return identity
            if (
                self._active is not None
                or self._releasing is not None
                or self._grant_inflight is not None
            ):
                return "lease_active"
            if operation == "release" and (
                self._cleanup_worker_active > 0
                or self._release_audit_worker_active > 0
            ):
                # P1-1: a live cleanup or release-audit worker is not durable
                # evidence that the cleanup finished.
                return "release_cleanup_not_terminal"
            # A release leaves handoff_pending set until its terminal audit
            # finishes; finalize_audit_repair clears it. A grant keeps its
            # block.
            if self._handoff_pending and operation != "release":
                return "handoff_pending"
            extra = self._auto_repair_extra_blocker_locked(operation, fault)
            if extra is not None:
                return extra
            expected = self._revision + 1
            if persisted_revision is None or persisted_revision != expected - 1:
                return "snapshot_revision_mismatch"
            return None

    def _auto_repair_extra_blocker_locked(
        self, operation: str, fault: Mapping[str, object]
    ) -> str | None:
        """P2: the box claim and the registered runs, read under the lock.

        `auto_repair_verdict` blocked on a FIFO claim and on a run that still
        has an owner, but these lock-held gates did not. ``box_claim_readonly``
        only looks (no purge, no revision bump). The runs come from the
        daemon's read-only probe; when no probe is wired, this gate adds
        nothing and the verdict's own check still blocks the repair.
        """

        try:
            claimed = self.box_claim_readonly()
        except Exception:
            claimed = None
        if claimed is None:
            return "box_unknown"
        if claimed:
            return "box_claimed"
        probe = self._auto_repair_runs_probe
        if probe is None:
            return None
        try:
            rows = probe()
        except Exception:
            rows = None
        if not isinstance(rows, (list, tuple)):
            return "runs_unknown"
        client = fault.get("client")
        session = client.get("session") if isinstance(client, Mapping) else None
        for row in rows:
            if not isinstance(row, (tuple, list)) or len(row) != 3:
                return "runs_unknown"
            owner_session, owner_lease, state = row
            if operation == "release":
                if owner_session is not None or owner_lease is not None:
                    return "release_run_still_owned"
            elif (
                isinstance(session, str)
                and session
                and owner_session == session
                and state != "EXITED"
            ):
                return "session_run_alive"
        return None

    def catch_up_snapshot(self) -> bool:
        """Persist the current state unchanged so the durable revision keeps up.

        Used after an automatic repair aborts inside `finalize_audit_repair`:
        the fault stays latched, but a foreign ``_bump_revision_locked`` may
        have moved the in-memory revision past the last snapshot, and the next
        tick must see both at the same revision.

        A fault latched live (``_latch_wal_fault_locked`` keeps `_wal_marker`)
        is resumable too: the WAL is already in `fault`/`repairing` and there
        is no operation in flight. Refusing those kept every hot fault stuck on
        `snapshot_revision_mismatch` until a restart or a human.
        """

        with self._condition:
            fault = self._audit_fault
            if fault is None:
                return False
            operation = str(fault.get("operation") or "")
            if operation == "release":
                if fault.get("failure") != "audit_failed":
                    return False
            elif operation != "grant":
                return False
            if (
                self._active is not None
                or self._releasing is not None
                or self._grant_inflight is not None
                or (self._handoff_pending and operation != "release")
                or (
                    operation == "release"
                    and (
                        self._cleanup_worker_active > 0
                        or self._release_audit_worker_active > 0
                    )
                )
                or self._auto_repair_extra_blocker_locked(operation, fault)
                is not None
            ):
                return False
            marker = self._wal_marker
            if marker is not None:
                if marker.get("state") not in {"fault", "repairing"}:
                    return False
                if marker.get("fault_id") != fault.get("fault_id"):
                    return False
            return self._persist_snapshot_locked()

    def finalize_audit_repair(
        self,
        marker: dict[str, object],
        marker_sha256: str,
        *,
        precondition: Callable[[], str | None] | None = None,
    ) -> bool:
        with self._condition:
            fault_id = marker.get("fault_id")
            if (
                marker.get("state") != "repaired"
                or not isinstance(fault_id, str)
                or self._audit_fault is None
                or self._audit_fault.get("fault_id") != fault_id
            ):
                return False
            if precondition is not None:
                # b01b: re-check under the lock, before any mutation, so a
                # lease, a revision or a fault that appeared after the last
                # condition pass aborts the repair with the marker untouched.
                if precondition() is not None:
                    return False
            previous_fault = copy.deepcopy(self._audit_fault)
            previous_handoff = self._handoff_pending
            previous_handoff_failed = self._handoff_audit_failed
            previous_grant_failed = self._grant_audit_failed
            previous_wal_marker = self._wal_marker
            previous_wal_sha = self._wal_sha256
            self._wal_marker = copy.deepcopy(marker)
            self._wal_sha256 = marker_sha256
            self._repair_fence = True
            self._audit_fault = None
            self._handoff_pending = False
            self._handoff_audit_failed = False
            self._grant_audit_failed = False
            self._bump_revision_locked()
            if not self._persist_snapshot_locked():
                self._audit_fault = previous_fault
                self._handoff_pending = previous_handoff
                self._handoff_audit_failed = previous_handoff_failed
                self._grant_audit_failed = previous_grant_failed
                # A hot fault arrives with its WAL already latched; restoring
                # `None` here left `_wal_marker` set forever on a failed
                # persist, and `catch_up_snapshot` then refused for good.
                self._wal_marker = previous_wal_marker
                self._wal_sha256 = previous_wal_sha
                self._repair_fence = False
                self._bump_revision_locked()
                self._condition.notify_all()
                return False
            if not self._clear_wal_locked():
                self._audit_fault = copy.deepcopy(marker)
                if marker.get("operation") == "release":
                    self._handoff_audit_failed = True
                else:
                    self._grant_audit_failed = True
                self._repair_fence = False
                self._bump_revision_locked()
                self._persist_snapshot_locked()
                self._condition.notify_all()
                return False
            self._repair_fence = False
            self._condition.notify_all()
            return True

    def _purge_expiry_grace_locked(self) -> None:
        grace = self._expiry_grace
        if grace is None:
            return
        if self._time_fn() >= grace.until:
            self._expiry_grace = None
            self._condition.notify_all()

    def _capped_remaining_locked(
        self, expiry: float, cap: float, *, now: float | None = None
    ) -> float:
        # (t + cap) - t rounds to the next float above cap for some large t.
        # The cap is a limit, so a reported remainder never exceeds it.
        if now is None:
            now = self._time_fn()
        return min(cap, max(0.0, expiry - now))

    def _lease_expires_in_s_locked(self, lease: _Lease) -> float:
        # TTL and the operation pin are capped separately. effective_expiry()
        # is their max, and subtracting now from that max can round above
        # whichever cap won.
        now = self._time_fn()
        return max(
            self._capped_remaining_locked(lease.expires_at, SESSION_TTL_S, now=now),
            self._capped_remaining_locked(
                lease.pinned_until(), MAX_OPERATION_PIN_S, now=now
            ),
        )

    def _grace_remaining_locked(self) -> float:
        self._purge_expiry_grace_locked()
        grace = self._expiry_grace
        if grace is None:
            return 0.0
        # Armed as effective_expiry + LEASE_GRACE_S at the moment now has
        # reached that expiry, so the window itself is the cap.
        return self._capped_remaining_locked(grace.until, LEASE_GRACE_S)

    def _preferential_reacquire_locked(self, client: ClientIdentity) -> bool:
        self._purge_expiry_grace_locked()
        grace = self._expiry_grace
        if grace is None:
            return False
        if client != grace.former:
            return False
        if grace.attached_at_expiry is not True:
            return False
        queue_busy = bool(self._queue) or bool(self._queue_reservations)
        used = self._pref_used.get(client.session_id, 0)
        if queue_busy and used >= MAX_PREF_RENEWALS:
            return False
        return True

    def _grace_blocks_stranger_locked(self, client: ClientIdentity) -> bool:
        self._purge_expiry_grace_locked()
        grace = self._expiry_grace
        if grace is None:
            return False
        return client != grace.former

    def _probe_attached_run_locked(self, lease: _Lease) -> bool:
        probe = self._attached_run_probe
        if probe is None:
            return False
        try:
            return bool(probe(lease.client.session_id, lease.lease_id))
        except Exception:
            return False

    def _arm_expiry_grace_locked(self, lease: _Lease, attached_at_expiry: bool) -> None:
        if not attached_at_expiry:
            return
        queue_busy = bool(self._queue) or bool(self._queue_reservations)
        used = self._pref_used.get(lease.client.session_id, 0)
        if queue_busy and used >= MAX_PREF_RENEWALS:
            return
        self._expiry_grace = _ExpiryGrace(
            former=lease.client,
            until=lease.effective_expiry() + LEASE_GRACE_S,
            attached_at_expiry=True,
        )
        self._condition.notify_all()

    def _consume_expiry_grace_locked(self, client: ClientIdentity) -> None:
        self._purge_expiry_grace_locked()
        grace = self._expiry_grace
        if grace is None or client != grace.former:
            # A non-preferential grant ends the consecutive M=1 streak.
            self._pref_used.clear()
            if grace is not None:
                self._expiry_grace = None
                self._condition.notify_all()
            return
        others_waiting = any(ticket.client != client for ticket in self._queue)
        if not others_waiting:
            others_waiting = any(
                ticket.client != client for ticket in self._queue_reservations
            )
        if others_waiting:
            session_id = client.session_id
            self._pref_used[session_id] = self._pref_used.get(session_id, 0) + 1
        else:
            self._pref_used.pop(client.session_id, None)
        self._expiry_grace = None
        self._condition.notify_all()

    def _public_grace_locked(self) -> dict[str, object] | None:
        self._purge_expiry_grace_locked()
        grace = self._expiry_grace
        if grace is None:
            return None
        used = self._pref_used.get(grace.former.session_id, 0)
        remaining = MAX_PREF_RENEWALS - used
        if remaining < 0:
            remaining = 0
        return {
            "remaining_s": self._capped_remaining_locked(grace.until, LEASE_GRACE_S),
            "pref_remaining": remaining,
            "attached_required": True,
        }

    def _expire_due(
        self, protect_ticket_id: str | None = None, *, release_lease: bool = True
    ) -> list[str]:
        """Expire what is due: rows, tickets and, with ``release_lease``, the lease.

        Releasing a lease runs its cleanup and waits for it. A caller that holds
        a lock which that cleanup needs passes ``release_lease=False``: an ended
        lease then stays as it is until the next caller without such a lock.
        """

        self._expire_rows_locked()
        self._purge_operation_tombstones_locked()
        self._purge_box_locked()
        self._purge_expiry_grace_locked()
        degraded = self._cancel_expired_tickets_locked(protect_ticket_id)
        if (
            release_lease
            and self._active is not None
            and self._time_fn() >= self._active.effective_expiry()
        ):
            _, release_degraded = self._release_active_locked("lease_expired")
            degraded.extend(release_degraded)
        if self._handoff_audit_failed or self._grant_audit_failed:
            degraded.append("audit_failed")
        return self._unique(degraded)

    def _cancel_expired_tickets_locked(self, protect_ticket_id: str | None) -> list[str]:
        degraded: list[str] = []
        expired = self._remove_expired_tickets_locked(protect_ticket_id)
        for ticket in expired:
            if not self._write_audit_locked(
                "ticket_cancelled",
                client=ticket.client,
                reason="ticket_ttl",
                duration_s=0.0,
                ticket=ticket.ticket_id,
                decision="ticket_expired",
            ):
                degraded.append("audit_failed")
        return self._unique(degraded)

    def _remove_expired_tickets_locked(
        self, protect_ticket_id: str | None
    ) -> list[_Ticket]:
        now = self._time_fn()
        removed: list[_Ticket] = []
        for ticket in list(self._queue):
            if (
                ticket.ticket_id != protect_ticket_id
                and not (
                    self._grant_inflight is not None
                    and self._grant_inflight.ticket is ticket
                )
                and now - ticket.touched_at >= SESSION_TTL_S
            ):
                self._queue.remove(ticket)
                removed.append(ticket)
        if removed:
            self._bump_revision_locked()
            self._condition.notify_all()
        return removed

    def _release_active_locked(self, reason: str) -> tuple[dict[str, object], list[str]]:
        lease = self._active
        if lease is None:
            return {}, []
        if self._releases_stopped:
            return {}, ["daemon_stopping"]
        # The lease leaves _active before the marker write lets go of the
        # lock, so another request cannot release the same lease again.
        self._active = None
        self._releasing = lease
        self._release_arming = lease
        try:
            armed = self._arm_wal_locked(
                operation="release",
                lease=lease,
                ticket=None,
                reason="lease_ttl" if reason == "lease_expired" else reason,
            )
        finally:
            self._release_arming = None
        if not armed:
            self._active = lease
            self._releasing = None
            self._condition.notify_all()
            return {}, ["audit_failed", "wal_arm_failed"]
        attached_at_expiry = False
        if reason == "lease_expired":
            attached_at_expiry = self._probe_attached_run_locked(lease)
        self._clear_start_pin_locked(lease)
        self._open_lease_end_round_locked(lease)
        round_id = (
            self._lease_end_round.round_id
            if self._lease_end_round is not None
            else None
        )
        self._bump_revision_locked()
        self._remember_invalid_token_locked(
            lease, "lease_expired" if reason == "lease_expired" else "lease_invalid"
        )
        if reason == "lease_expired":
            self._arm_expiry_grace_locked(lease, attached_at_expiry)
        degraded: list[str] = []
        audit_reason = "lease_ttl" if reason == "lease_expired" else reason
        started_event = "session_expired" if reason == "lease_expired" else "session_release_started"
        self._condition.notify_all()

        cleanup_result: dict[str, object] = {}
        cleanup_started_at = time.monotonic()
        cleanup_done = threading.Event()
        cleanup_box: dict[str, object] = {}
        cleanup_timed_out = False

        def invoke_cleanup() -> None:
            try:
                cleanup_box["result"] = self._cleanup(
                    lease.client.session_id,
                    lease.lease_id,
                    reason,
                    lease.vehicle_active,
                )
            except Exception as exc:
                cleanup_box["error"] = exc
            finally:
                with self._condition:
                    cleanup_box["finished"] = True
                    if cleanup_box.get("abandoned") and round_id is not None:
                        if "error" in cleanup_box:
                            self._owe_round_pending_locked(
                                ["cleanup_failed"],
                                include_reported=True,
                                round_id=round_id,
                            )
                        else:
                            self._owe_round_pending_locked(
                                ["close_not_reported"],
                                round_id=round_id,
                            )
                    self._cleanup_worker_active -= 1
                    self._cleanup_worker_slots.release()
                    self._condition.notify_all()
                cleanup_done.set()

        cleanup_slot = self._cleanup_worker_slots.acquire(blocking=False)
        if not cleanup_slot:
            self._cleanup_worker_saturated += 1
            degraded.append("cleanup_worker_saturated")
            self._owe_round_pending_locked(["cleanup_worker_saturated"])
        else:
            self._cleanup_worker_active += 1
            cleanup_thread = threading.Thread(
                target=invoke_cleanup,
                name=f"dayz-mcp-cleanup-{lease.lease_id[:12]}",
                daemon=True,
            )
            start_error: Exception | None = None
            self._condition.release()
            try:
                try:
                    cleanup_thread.start()
                except Exception as exc:
                    start_error = exc
                else:
                    cleanup_done.wait(self._cleanup_timeout_s)
            finally:
                self._condition.acquire()
            if start_error is not None:
                cleanup_box["error"] = start_error
                cleanup_box["finished"] = True
                self._cleanup_worker_active -= 1
                self._cleanup_worker_slots.release()

        if cleanup_slot and not cleanup_box.get("finished"):
            cleanup_box["abandoned"] = True
            cleanup_timed_out = True
            degraded.append("cleanup_timeout")
        elif "error" in cleanup_box:
            degraded.append("cleanup_failed")
            self._owe_round_pending_locked(["cleanup_failed"], include_reported=True)
        else:
            self._owe_unreported_pending_locked()
            raw_result = cleanup_box.get("result")
            if isinstance(raw_result, CleanupDisposition):
                if not raw_result.fence_required:
                    cleanup_result = dict(raw_result.terminal_result)
                else:
                    # The lifecycle closes the runs of the lease in a thread of
                    # its own, and that thread asks this coordinator for the
                    # place of each run in the queue: it needs this lock. Wait
                    # for it as for the cleanup above, without the lock.
                    terminal_wait_s = max(
                        0.0,
                        self._cleanup_timeout_s
                        - (time.monotonic() - cleanup_started_at),
                    )
                    self._condition.release()
                    try:
                        terminal_reached = raw_result.terminal_event.wait(
                            terminal_wait_s
                        )
                    finally:
                        self._condition.acquire()
                    if self._releasing is not lease:
                        # Somebody closed this fence meanwhile (the repair of a
                        # lifecycle fault does). What is fenced now, if
                        # anything, is not of this release.
                        return {"error": "lifecycle_cleanup_pending"}, self._unique(
                            degraded
                        )
                    if not terminal_reached:
                        cleanup_timed_out = True
                        self._watch_fenced_cleanup_locked(
                            lease=lease,
                            disposition=raw_result,
                            started_event=started_event,
                            audit_reason=audit_reason,
                            cleanup_started_at=cleanup_started_at,
                        )
                        return {"error": "lifecycle_cleanup_pending"}, self._unique(
                            degraded
                        )
                    if raw_result.terminal_result.get("terminal_safe") is not True:
                        return {"error": "lifecycle_cleanup_pending"}, self._unique(
                            [*degraded, "lifecycle_cleanup_ambiguous"]
                        )
                    cleanup_result = dict(raw_result.terminal_result)
            elif isinstance(raw_result, dict):
                cleanup_result = dict(raw_result)
            raw_degraded = cleanup_result.pop("cleanup_degraded", [])
            if isinstance(raw_degraded, list):
                degraded.extend(str(item) for item in raw_degraded)

        cleanup_duration_s = max(0.0, time.monotonic() - cleanup_started_at)
        cleanup_summary = {
            key: cleanup_result[key]
            for key in (
                "cancelled",
                "vehicle_release_enqueued",
                "bot_stop_enqueued",
                "runs_released",
            )
            if key in cleanup_result
            and isinstance(cleanup_result[key], (int, list))
            and not isinstance(cleanup_result[key], bool)
        }

        # Close the exact RELEASING fence before terminal audit I/O. A handoff
        # marker prevents a concurrent status/acquire from auditing the FIFO head
        # out of causal order while the bounded release ledger batch runs.
        self._releasing = None
        self._handoff_pending = True
        self._bump_revision_locked()
        expired_tickets = self._remove_expired_tickets_locked(None)
        self._condition.notify_all()

        durable_degraded = self._unique(degraded)
        # P1-1: durable evidence that the cleanup itself reached its terminal
        # state. Only then may a failed release audit be repaired unattended:
        # a timed-out or abandoned cleanup, a cleanup that raised, a saturated
        # worker or a fenced cleanup that never reached `terminal_safe` is kept
        # for the operator (`release_audit_stalled`).
        cleanup_terminal = (
            bool(cleanup_slot)
            and cleanup_box.get("finished") is True
            and "error" not in cleanup_box
            and not cleanup_timed_out
            and not any(
                token in degraded
                for token in (
                    "cleanup_timeout",
                    "cleanup_failed",
                    "cleanup_worker_saturated",
                    "lifecycle_cleanup_pending",
                    "lifecycle_cleanup_ambiguous",
                )
            )
        )
        audit_wait_s = max(
            0.0,
            min(
                RELEASE_AUDIT_TIMEOUT_S,
                self._cleanup_timeout_s - cleanup_duration_s,
            ),
        )
        audit_outcome = self._write_release_audits_bounded_locked(
            lease=lease,
            started_event=started_event,
            audit_reason=audit_reason,
            cleanup_timed_out=cleanup_timed_out,
            cleanup_duration_s=cleanup_duration_s,
            cleanup_summary=cleanup_summary,
            cleanup_degraded=durable_degraded,
            expired_tickets=expired_tickets,
            wait_s=audit_wait_s,
            cleanup_terminal=cleanup_terminal,
        )
        # cleanup_degraded is the observed-fault bag (audit_failed,
        # cleanup_failed, snapshot_failed). A wait expiry while the worker
        # is still running is not a fault: status already publishes that
        # window as handoff_pending with cleanup_degraded=[], and control
        # clients treat any non-empty cleanup_degraded as a conflict.
        # audit_failed stays reserved for a terminal result (worker did not
        # start, or it finished failed inside wait_s).
        if audit_outcome in {"failed", "not_started"}:
            degraded.append("audit_failed")
            if audit_outcome == "not_started":
                self._handoff_audit_failed = True
        self._condition.notify_all()
        return cleanup_result, self._unique(degraded)

    def _watch_fenced_cleanup_locked(
        self,
        *,
        lease: _Lease,
        disposition: CleanupDisposition,
        started_event: str,
        audit_reason: str,
        cleanup_started_at: float,
    ) -> None:
        def finish() -> None:
            disposition.terminal_event.wait()
            with self._condition:
                if self._releasing is not lease:
                    return
                result = dict(disposition.terminal_result)
                if result.get("terminal_safe") is not True:
                    self._condition.notify_all()
                    return
                degraded = result.pop("cleanup_degraded", [])
                if not isinstance(degraded, list):
                    degraded = []
                cleanup_duration_s = max(
                    0.0, time.monotonic() - cleanup_started_at
                )
                cleanup_summary = {
                    key: result[key]
                    for key in (
                "cancelled",
                "vehicle_release_enqueued",
                "bot_stop_enqueued",
                "runs_released",
            )
                    if key in result
                    and isinstance(result[key], (int, list))
                    and not isinstance(result[key], bool)
                }
                self._releasing = None
                self._handoff_pending = True
                self._bump_revision_locked()
                expired_tickets = self._remove_expired_tickets_locked(None)
                self._condition.notify_all()
                audit_outcome = self._write_release_audits_bounded_locked(
                    lease=lease,
                    started_event=started_event,
                    audit_reason=audit_reason,
                    cleanup_timed_out=True,
                    cleanup_duration_s=cleanup_duration_s,
                    cleanup_summary=cleanup_summary,
                    cleanup_degraded=self._unique(
                        [str(item) for item in degraded]
                    ),
                    expired_tickets=expired_tickets,
                    wait_s=RELEASE_AUDIT_TIMEOUT_S,
                )
                if audit_outcome == "not_started":
                    self._handoff_audit_failed = True
                self._condition.notify_all()

        threading.Thread(
            target=finish,
            name=f"dayz-mcp-fenced-cleanup-{lease.lease_id[:12]}",
            daemon=True,
        ).start()

    def _write_release_audits_bounded_locked(
        self,
        *,
        lease: _Lease,
        started_event: str,
        audit_reason: str,
        cleanup_timed_out: bool,
        cleanup_duration_s: float,
        cleanup_summary: dict[str, object],
        cleanup_degraded: list[str],
        expired_tickets: list[_Ticket],
        wait_s: float,
        cleanup_terminal: bool = True,
    ) -> str:
        if not self._release_audit_worker_slots.acquire(blocking=False):
            # Slot exhausted: no worker starts, so callers must apply the
            # not_started side effects (audit_failed + _handoff_audit_failed).
            # A tuple never matches those string checks.
            return "not_started"

        done = threading.Event()
        result: dict[str, bool] = {}

        def write(
            event_name: str,
            *,
            event_client: ClientIdentity | None = None,
            event_reason: str | None = None,
            **details: object,
        ) -> bool:
            event: dict[str, object] = {
                "event": event_name,
                "timestamp_monotonic": self._time_fn(),
                "client": (event_client or lease.client).public_payload(),
                "reason": event_reason or audit_reason,
                "duration_s": details.pop("duration_s", 0.0),
            }
            event.update(details)
            try:
                return self._audit(event) is not False
            except Exception:
                return False

        def invoke() -> None:
            try:
                with self._audit_gate:
                    ok = True
                    for ticket in expired_tickets:
                        ok = write(
                            "ticket_cancelled",
                            event_client=ticket.client,
                            event_reason="ticket_ttl",
                            ticket=ticket.ticket_id,
                            decision="ticket_expired",
                        ) and ok
                    ok = write(
                        started_event,
                        lease_id=lease.lease_id,
                        decision="invalidated",
                    ) and ok
                    if cleanup_timed_out:
                        ok = write(
                            "session_cleanup_timeout",
                            lease_id=lease.lease_id,
                            duration_s=cleanup_duration_s,
                            decision="cleanup_timeout",
                        ) and ok
                    ok = write(
                        "session_release_finished",
                        lease_id=lease.lease_id,
                        duration_s=cleanup_duration_s,
                        decision="released",
                        cleanup=cleanup_summary,
                        cleanup_degraded=cleanup_degraded,
                    ) and ok
                result["ok"] = ok
            finally:
                self._release_audit_worker_slots.release()
                with self._condition:
                    if result.get("ok") is True:
                        wal_outcome = self._finish_wal_after_publish_locked()
                        if wal_outcome == "ok":
                            self._clear_handoff_pending_locked()
                            if not self._persist_snapshot_locked():
                                self._handoff_audit_failed = True
                        elif wal_outcome != "clear_pending":
                            self._latch_wal_fault_locked(
                                wal_outcome, wal_outcome
                            )
                    else:
                        if self._fault_arm is None:
                            self._handoff_audit_failed = True
                        elif cleanup_terminal:
                            self._latch_wal_fault_locked(
                                "audit_failed", "audit_failed"
                            )
                        else:
                            # P1-1: a failed audit of a release whose cleanup
                            # is not durably terminal is not accounting: it
                            # keeps the operator (`release_audit_stalled`).
                            self._latch_wal_fault_locked(
                                "release_audit_stalled", "release_audit_stalled"
                            )
                    self._release_audit_worker_active -= 1
                    self._condition.notify_all()
                done.set()

        worker = threading.Thread(
            target=invoke,
            name=f"dayz-mcp-release-audit-{lease.lease_id[:12]}",
            daemon=True,
        )
        if wait_s == 0.0:
            wait_s = min(0.005, self._cleanup_timeout_s)
        start_error = False
        self._release_audit_worker_active += 1
        self._condition.release()
        try:
            try:
                worker.start()
            except Exception:
                start_error = True
            else:
                done.wait(wait_s)
        finally:
            self._condition.acquire()
        if start_error:
            self._release_audit_worker_slots.release()
            self._release_audit_worker_active -= 1
            self._condition.notify_all()
            return "not_started"
        if not done.is_set():
            return "pending"
        return "ok" if result.get("ok") is True else "failed"

    def _claim_head_from_wait_locked(
        self, ticket: _Ticket
    ) -> tuple[str, dict[str, object] | None]:
        """(outcome, body): the grant payload, or the audit_failed body with its stage."""
        lease = self._new_lease_locked(
            ticket.client,
            ticket.purpose,
            source_ticket_id=ticket.ticket_id,
            source_operation_id=ticket.operation_id,
            priority=ticket.priority,
            priority_reason=ticket.priority_reason,
        )
        grant = _GrantInFlight(lease, ticket)
        self._grant_inflight = grant
        self._bump_revision_locked()
        self._condition.notify_all()

        def clear_grant() -> None:
            if self._grant_inflight is grant:
                self._grant_inflight = None
                self._bump_revision_locked()
                self._condition.notify_all()

        def state_is_exact() -> bool:
            return (
                self._grant_inflight is grant
                and self._active is None
                and self._releasing is None
                and not self._handoff_pending
                and not self._lease_end_blocks_locked()
                and not self._grant_audit_failed
                and not self._operation_tombstoned_locked(
                    ticket.client, ticket.operation_id
                )
                and bool(self._queue)
                and self._queue[0] is ticket
            )

        def event(
            event_name: str, *, reason: str, decision: str
        ) -> dict[str, object]:
            payload = {
                "event": event_name,
                "timestamp_monotonic": self._time_fn(),
                "client": ticket.client.public_payload(),
                "reason": reason,
                "duration_s": 0.0,
                "lease_id": lease.lease_id,
                "ticket": ticket.ticket_id,
                "purpose": ticket.purpose,
                "source": "live_wait",
                "decision": decision,
                "priority": ticket.priority,
                "priority_reason": ticket.priority_reason,
            }
            if ticket.operation_id is not None:
                payload["operation_id"] = ticket.operation_id
            return payload

        def write_with_gate(audit_event: dict[str, object]) -> bool:
            self._condition.release()
            try:
                try:
                    return self._audit(audit_event) is not False
                except Exception:
                    return False
            finally:
                self._condition.acquire()

        def failed(stage: str | None) -> tuple[str, dict[str, object]]:
            # wait() answers with this body, audit_stage included.
            return "audit_failed", self._audit_failed_payload(stage)

        self._condition.release()
        try:
            try:
                gate_acquired = self._audit_gate.acquire(blocking=False)
                gate_failed = False
            except Exception:
                gate_acquired = False
                gate_failed = True
        finally:
            self._condition.acquire()
        if not gate_acquired:
            clear_grant()
            if gate_failed:
                return failed("gate")
            return "busy", None

        try:
            if not self._arm_wal_locked(
                operation="grant",
                lease=lease,
                ticket=ticket,
                reason="fifo_head",
            ):
                clear_grant()
                return failed("wal_arm")
            prepared_ok = write_with_gate(
                event(
                    "session_grant_prepared",
                    reason="fifo_head",
                    decision="prepared",
                )
            )
            if not prepared_ok:
                clear_grant()
                self._latch_wal_fault_locked("audit_failed", "audit_failed")
                return failed("write")
            if not state_is_exact():
                cancelled = self._operation_tombstoned_locked(
                    ticket.client, ticket.operation_id
                )
                compensated = self._compensate_provisional_grant_locked(
                    grant,
                    reason=(
                        "operation_cancelled" if cancelled else "coordination_changed"
                    ),
                    write_revocation=lambda: True,
                    requeue_ticket=not cancelled,
                )
                if not compensated:
                    return failed("compensation")
                return (
                    "operation_cancelled" if cancelled else "coordination_changed"
                ), None

            committed = write_with_gate(
                event(
                    "session_granted",
                    reason="fifo_head",
                    decision="allowed",
                )
            )
            if not committed:
                revoked = write_with_gate(
                    event(
                        "session_grant_revoked",
                        reason="audit_failed",
                        decision="revoked",
                    )
                )
                if not revoked:
                    failure = "compensation_failed"
                else:
                    failure = "audit_failed"
                clear_grant()
                self._latch_wal_fault_locked(failure, failure)
                return failed("write")

            if not state_is_exact():
                cancelled = self._operation_tombstoned_locked(
                    ticket.client, ticket.operation_id
                )
                revoke_reason = (
                    "operation_cancelled" if cancelled else "coordination_changed"
                )
                compensated = self._compensate_provisional_grant_locked(
                    grant,
                    reason=revoke_reason,
                    write_revocation=lambda: write_with_gate(
                        event(
                            "session_grant_revoked",
                            reason=revoke_reason,
                            decision="revoked",
                        )
                    ),
                    requeue_ticket=not cancelled,
                )
                if not compensated:
                    return failed("compensation")
                return (
                    "operation_cancelled" if cancelled else "coordination_changed"
                ), None

            self._queue.pop(0)
            granted_at = self._time_fn()
            lease.granted_at = granted_at
            lease.expires_at = granted_at + SESSION_TTL_S
            lease.last_work_at = granted_at
            self._active = lease
            self._bump_revision_locked()
            wal_outcome = self._finish_wal_after_publish_locked()
            if wal_outcome == "coordination_changed":
                cancelled = self._operation_tombstoned_locked(
                    ticket.client, ticket.operation_id
                )
                revoke_reason = (
                    "operation_cancelled" if cancelled else "coordination_changed"
                )
                compensated = self._compensate_provisional_grant_locked(
                    grant,
                    reason=revoke_reason,
                    write_revocation=lambda: write_with_gate(
                        event(
                            "session_grant_revoked",
                            reason=revoke_reason,
                            decision="revoked",
                        )
                    ),
                    requeue_ticket=not cancelled,
                )
                if not compensated:
                    return failed("compensation")
                return (
                    "operation_cancelled" if cancelled else "coordination_changed"
                ), None
            if wal_outcome != "ok":
                if wal_outcome != "clear_pending":
                    revoked = write_with_gate(
                        event(
                            "session_grant_revoked",
                            reason=wal_outcome,
                            decision="revoked",
                        )
                    )
                    if self._active is lease:
                        self._active = None
                        self._remember_invalid_token_locked(lease, "lease_invalid")
                        if ticket not in self._queue:
                            self._requeue_ticket_at_level_head_locked(ticket)
                        if self._grant_inflight is grant:
                            self._grant_inflight = None
                        self._bump_revision_locked()
                        self._condition.notify_all()
                    failure = wal_outcome if revoked else "compensation_failed"
                    self._latch_wal_fault_locked(failure, failure)
                return failed(_WAL_OUTCOME_STAGES.get(wal_outcome))
            if (
                self._grant_inflight is not grant
                or self._active is not lease
                or self._releasing is not None
                or self._audit_fault is not None
                or self._repair_fence
                or self._wal_marker is not None
            ):
                compensated = self._compensate_provisional_grant_locked(
                    grant,
                    reason="coordination_changed",
                    write_revocation=lambda: write_with_gate(
                        event(
                            "session_grant_revoked",
                            reason="coordination_changed",
                            decision="revoked",
                        )
                    ),
                    requeue_ticket=True,
                )
                if not compensated:
                    return failed("compensation")
                return "coordination_changed", None
            if self._operation_tombstoned_locked(
                ticket.client, ticket.operation_id
            ):
                compensated = self._compensate_provisional_grant_locked(
                    grant,
                    reason="operation_cancelled",
                    write_revocation=lambda: write_with_gate(
                        event(
                            "session_grant_revoked",
                            reason="operation_cancelled",
                            decision="revoked",
                        )
                    ),
                    requeue_ticket=False,
                )
                if not compensated:
                    return failed("compensation")
                return "operation_cancelled", None
            self._grant_inflight = None
            self._bump_revision_locked()
            self._condition.notify_all()
            self._consume_expiry_grace_locked(lease.client)
            return "granted", self._grant_payload_locked(lease)
        finally:
            self._audit_gate.release()

    def _new_lease_locked(
        self,
        client: ClientIdentity,
        purpose: str,
        *,
        source_ticket_id: str | None,
        source_operation_id: str | None = None,
        priority: str = PRIORITY_NORMAL,
        priority_reason: str | None = None,
    ) -> _Lease:
        now = self._time_fn()
        token = self._token_fn()
        lease_id = self._id_fn()
        lease = _Lease(
            client,
            purpose,
            token,
            lease_id,
            now,
            now + SESSION_TTL_S,
            last_work_at=now,
            source_ticket_id=source_ticket_id,
            source_operation_id=source_operation_id,
            priority=priority,
            priority_reason=priority_reason,
        )
        lease.lease_end = self._lease_end_photo_locked()
        return lease

    def _identity_collision_locked(self, client: ClientIdentity) -> bool:
        identities = [
            ticket.client for ticket in (*self._queue, *self._queue_reservations)
        ]
        if self._active is not None:
            identities.append(self._active.client)
        if self._releasing is not None:
            identities.append(self._releasing.client)
        if self._grant_inflight is not None:
            identities.append(self._grant_inflight.lease.client)
        if self._expiry_grace is not None:
            identities.append(self._expiry_grace.former)
        return any(
            existing.session_id == client.session_id and existing != client
            for existing in identities
        )

    @staticmethod
    def _valid_operation_id(operation_id: object) -> bool:
        return (
            isinstance(operation_id, str)
            and bool(operation_id)
            and len(operation_id) <= 200
            and all(ord(character) >= 32 for character in operation_id)
        )

    def _admission_privileged_locked(self, client: ClientIdentity) -> bool:
        if self._active is not None and self._active.client == client:
            return True
        view = self._box_view_locked(client.session_id)
        entries = view.get("entries")
        if not isinstance(entries, list) or not entries:
            return False
        head = entries[0]
        return (
            isinstance(head, dict)
            and head.get("state") == "claimed"
            and head.get("session_id") == client.session_id
        )

    def _oldest_tombstone_retry_after_locked(self) -> float:
        if not self._operation_tombstones:
            return 0.0
        oldest_expires_at = min(self._operation_tombstones.values())
        remaining = float(oldest_expires_at) - float(self._time_fn())
        if remaining < 0.0:
            return 0.0
        if remaining > OPERATION_TOMBSTONE_TTL_S:
            return float(OPERATION_TOMBSTONE_TTL_S)
        return remaining

    def _tombstone_saturated_error_locked(self) -> dict:
        retry_after_s = self._oldest_tombstone_retry_after_locked()
        return {
            "error": "operation_tombstones_saturated",
            "count": len(self._operation_tombstones),
            "capacity": MAX_OPERATION_TOMBSTONES,
            "retry_after_s": retry_after_s,
            "hint": (
                f"wait {retry_after_s:.0f}s then retry session_acquire_wait; "
                "do not spin"
            ),
        }

    def _purge_operation_tombstones_locked(self) -> None:
        now = self._time_fn()
        expired = [
            key
            for key, expires_at in self._operation_tombstones.items()
            if expires_at <= now
        ]
        for key in expired:
            self._operation_tombstones.pop(key, None)
        if expired:
            self._bump_revision_locked()
            self._condition.notify_all()

    def _purge_box_tombstones_locked(self) -> None:
        now = self._time_fn()
        expired_tombstones = [
            key
            for key, expires_at in self._box_tombstones.items()
            if expires_at <= now
        ]
        for key in expired_tombstones:
            self._box_tombstones.pop(key, None)
        if expired_tombstones:
            self._bump_revision_locked()
            self._condition.notify_all()

    def _purge_box_locked(self) -> None:
        self._purge_box_tombstones_locked()
        self._box_view_locked()

    def _box_tombstoned_locked(self, session_id: str, ticket_id: str) -> bool:
        return (session_id, ticket_id) in self._box_tombstones

    def _box_leave_session_locked(self, session_id: str) -> None:
        from dayz_mcp import shared_box_queue

        self._box_bound_ticket.pop(session_id, None)
        for key in [item for item in self._box_next_start_ticket if item[0] == session_id]:
            self._box_next_start_ticket.pop(key, None)
        result = shared_box_queue.leave_session(
            session_id, now=self._wall_time_fn(), root=self._box_io_root()
        )
        self._box_apply_removed_locked(result.get("removed"))

    def _operation_tombstoned_locked(
        self, client: ClientIdentity, operation_id: str | None
    ) -> bool:
        return operation_id is not None and (
            client, operation_id
        ) in self._operation_tombstones

    def _operation_state_locked(
        self, client: ClientIdentity, operation_id: str
    ) -> tuple[int, dict] | None:
        inflight = self._grant_inflight
        if (
            inflight is not None
            and inflight.lease.client == client
            and inflight.lease.source_operation_id == operation_id
        ):
            if inflight.ticket is None:
                return 409, {"error": "session_granting"}
            return 202, self._ticket_payload_locked(inflight.ticket, 1)
        if (
            self._active is not None
            and self._active.client == client
            and self._active.source_operation_id == operation_id
        ):
            return 200, self._grant_payload_locked(self._active)
        for position, ticket in enumerate(self._queue, start=1):
            if ticket.client == client and ticket.operation_id == operation_id:
                return 202, self._ticket_payload_locked(ticket, position)
        for index, ticket in enumerate(self._queue_reservations, start=1):
            if ticket.client == client and ticket.operation_id == operation_id:
                return 202, self._ticket_payload_locked(
                    ticket, len(self._queue) + index
                )
        return None

    def _client_has_other_operation_locked(
        self, client: ClientIdentity, operation_id: str
    ) -> bool:
        operation_ids: list[str | None] = [
            ticket.operation_id
            for ticket in (*self._queue, *self._queue_reservations)
            if ticket.client == client
        ]
        for lease in (self._active, self._releasing):
            if lease is not None and lease.client == client:
                operation_ids.append(lease.source_operation_id)
        if self._grant_inflight is not None and self._grant_inflight.lease.client == client:
            operation_ids.append(self._grant_inflight.lease.source_operation_id)
        return any(value != operation_id for value in operation_ids)

    def _operation_tombstone_status_locked(
        self, *, purge: bool = True
    ) -> dict[str, object]:
        if purge:
            self._purge_operation_tombstones_locked()
        count = len(self._operation_tombstones)
        return {
            "count": count,
            "capacity": MAX_OPERATION_TOMBSTONES,
            "saturated": count >= MAX_OPERATION_TOMBSTONES,
        }

    def _queue_capacity_locked(self) -> int:
        return len(self._queue) + len(self._queue_reservations)

    def _head_committed_locked(self) -> bool:
        """True when ``self._queue[0]`` is the ticket a live claim already named.

        A claim sets ``_grant_inflight`` (and arms the WAL marker) before it
        releases the condition for its audit and WAL I/O. Until the grant
        publishes and pops the head, that head must not move: a seat that put
        another ticket in index 0 would make ``state_is_exact()`` fail and
        revoke a grant already in flight.
        """

        if not self._queue:
            return False
        head = self._queue[0]
        inflight = self._grant_inflight
        if inflight is not None and inflight.ticket is head:
            return True
        marker = self._wal_marker
        if isinstance(marker, dict) and marker.get("ticket_id") == head.ticket_id:
            return True
        return False

    def _level_head_index_locked(self, priority: str) -> int:
        """Where the first ticket of ``priority`` (or a better one) sits.

        The queue is kept sorted by level: every ``high`` before every
        ``normal``, FIFO inside each. The head of a level is therefore the
        first index whose ticket is not better than it. The head of the box
        that is already claiming is never a seat: the index starts at 1 then,
        whichever level is being seated.
        """

        rank = _priority_rank(priority)
        index = 1 if self._head_committed_locked() else 0
        while index < len(self._queue) and _priority_rank(
            self._queue[index].priority
        ) < rank:
            index += 1
        return index

    def _seat_ticket_locked(self, ticket: _Ticket) -> int:
        """Seat a newly arrived ticket by its priority; return its position.

        ``high`` goes behind the last ``high`` and before the first
        ``normal``; ``normal`` goes to the end. Arrival order decides between
        two tickets of the same level. A head that is already claiming is never
        displaced (see ``_head_committed_locked``).
        """
        if ticket.priority == PRIORITY_HIGH:
            index = self._level_head_index_locked(PRIORITY_NORMAL)
        else:
            index = len(self._queue)
        self._queue.insert(index, ticket)
        return index + 1

    def _projected_position_locked(self, ticket: _Ticket) -> int:
        """Where ``ticket`` sits once seated, as ``session_queued`` audited it.

        The audit is written before the seat (a failed audit never leaves the
        ticket in the queue), so it records the place the queue gives the
        ticket now. A ``high`` lands at the head of its level, behind every
        ``high`` already ahead of it in the reservation FIFO; a ``normal`` lands
        behind the queue and the reservations ahead of it.
        """

        if ticket.priority == PRIORITY_HIGH:
            index = self._level_head_index_locked(PRIORITY_NORMAL)
            if ticket in self._queue_reservations:
                ahead = self._queue_reservations[: self._queue_reservations.index(ticket)]
            else:
                ahead = list(self._queue_reservations)
            index += sum(1 for other in ahead if other.priority == PRIORITY_HIGH)
            return index + 1
        position = len(self._queue_reservations)
        if ticket in self._queue_reservations:
            position = self._queue_reservations.index(ticket)
        return len(self._queue) + position + 1

    def _requeue_ticket_at_level_head_locked(self, ticket: _Ticket) -> None:
        """Put a requeued ticket back at the head of ITS level, not of the box.

        A ``normal`` requeued by compensation never overtakes a ``high`` that
        is already waiting.
        """
        index = self._level_head_index_locked(ticket.priority)
        self._queue.insert(index, ticket)

    def _queued_grant_audit_stage_locked(self, degraded: list[str]) -> str | None:
        """The audit_stage of the failure that fences a queued grant, or None.

        degraded is what this call's own expiry passes returned, so "expiry"
        names an audit that this call ran and that failed.
        """
        if self._audit_fault is not None:
            return "fault_latched"
        if self._grant_audit_failed:
            if self._active is None and self._releasing is None:
                return "grant_latched"
            return None
        if self._handoff_audit_failed:
            if (
                self._active is None
                and self._releasing is None
                and bool(self._queue)
            ):
                return "handoff_latched"
            return None
        if (
            "audit_failed" in degraded
            and self._active is None
            and self._releasing is None
            and self._grant_inflight is None
            and not self._handoff_pending
            and bool(self._queue)
        ):
            return "expiry"
        return None

    def _clear_handoff_pending_locked(self) -> None:
        if self._handoff_pending:
            self._handoff_pending = False
            self._bump_revision_locked()
            self._condition.notify_all()

    def _claimable_locked(self, now: float | None = None) -> bool:
        return not (
            self._audit_fault is not None
            or self._lifecycle_recovery_fault is not None
            or self._repair_fence
            or self._handoff_pending
            or self._lease_end_blocks_locked(now)
            or self._handoff_audit_failed
            or self._grant_audit_failed
            or self._releasing is not None
            or self._grant_inflight is not None
            or self._wal_marker is not None
        )

    def _wal_finish_fence_locked(
        self, operation: str | None = None
    ) -> tuple[object, ...]:
        """Capture all observable coordination state across WAL I/O callbacks."""

        if operation is None and self._wal_marker is not None:
            operation = str(self._wal_marker.get("operation"))
        if operation == "release":
            # A release WAL owns only the retiring lease. The finish publishes
            # a state that is already revoked, so neither the coordination
            # revision nor the queue identity can change what that snapshot
            # says: another `_bump_revision_locked` in the window is not a
            # reason to latch a fault. A new lease, a new grant, a handoff or a
            # fault that appears during those writes still fails the fence.
            return (
                operation,
                id(self._active),
                id(self._releasing),
                id(self._grant_inflight),
                self._handoff_pending,
                self._handoff_audit_failed,
                self._grant_audit_failed,
                self._repair_fence,
                copy.deepcopy(self._audit_fault),
            )
        if operation == "compensation":
            # P3-1: the compensation publishes a revoked state too, so a bare
            # revision bump (a reaper's `note_run_reaped`) must not fault it
            # (d364). But a real change of the persisted state must be caught:
            # a cancelled ticket moves the queue and the tombstones, and arming
            # a lifecycle recovery fault flips the persisted `claimable` to
            # False. Including those here detects exactly what the snapshot
            # would publish differently, without re-introducing the d364
            # double-bump fault.
            return (
                operation,
                id(self._active),
                id(self._releasing),
                id(self._grant_inflight),
                tuple(id(ticket) for ticket in self._queue),
                tuple(id(ticket) for ticket in self._queue_reservations),
                id(self._lifecycle_recovery_fault),
                self._handoff_pending,
                self._handoff_audit_failed,
                self._grant_audit_failed,
                self._repair_fence,
                copy.deepcopy(self._audit_fault),
                tuple(
                    sorted(
                        (
                            client.platform,
                            client.pid,
                            client.ppid,
                            client.started_at_utc,
                            client.session_id,
                            operation_id,
                            expires_at,
                        )
                        for (
                            client,
                            operation_id,
                        ), expires_at in self._operation_tombstones.items()
                    )
                ),
            )
        return (
            "grant",
            self._revision,
            id(self._active),
            id(self._releasing),
            id(self._grant_inflight),
            tuple(id(ticket) for ticket in self._queue),
            tuple(id(ticket) for ticket in self._queue_reservations),
            self._handoff_pending,
            self._handoff_audit_failed,
            self._grant_audit_failed,
            self._repair_fence,
            copy.deepcopy(self._audit_fault),
            tuple(
                sorted(
                    (
                        client.platform,
                        client.pid,
                        client.ppid,
                        client.started_at_utc,
                        client.session_id,
                        operation_id,
                        expires_at,
                    )
                    for (
                        client,
                        operation_id,
                    ), expires_at in self._operation_tombstones.items()
                )
            ),
        )

    def _wal_finish_fence_matches_locked(self, fence: tuple[object, ...]) -> bool:
        operation = str(fence[0]) if fence else None
        return self._wal_finish_fence_locked(operation) == fence

    def _snapshot_payload_locked(
        self, *, persist_provisional_grant: bool = False
    ) -> dict[str, object]:
        self._purge_operation_tombstones_locked()
        provisional = (
            self._grant_inflight.lease
            if self._grant_inflight is not None
            and self._active is self._grant_inflight.lease
            else None
        )
        snapshot_active = self._active
        snapshot_granting = (
            self._grant_inflight.lease if self._grant_inflight is not None else None
        )
        if provisional is not None:
            if persist_provisional_grant:
                snapshot_granting = None
            else:
                snapshot_active = None
        return {
            "revision": self._revision,
            "captured_at_monotonic": self._time_fn(),
            "active": self._snapshot_lease_locked(snapshot_active),
            "releasing": self._snapshot_lease_locked(self._releasing),
            "granting": self._snapshot_lease_locked(snapshot_granting),
            "handoff_pending": self._handoff_pending,
            "claimable": self._claimable_locked(),
            "audit_fault": copy.deepcopy(self._audit_fault),
            "operation_tombstones": self._operation_tombstone_status_locked(
                purge=False
            ),
            "queue": [self._snapshot_ticket_locked(ticket) for ticket in self._queue],
            "cleanup_workers": {
                "capacity": MAX_CLEANUP_WORKERS,
                "active": self._cleanup_worker_active,
                "saturated": self._cleanup_worker_saturated,
            },
        }

    def _arm_wal_locked(
        self,
        *,
        operation: str,
        lease: _Lease,
        ticket: _Ticket | None,
        reason: str,
    ) -> bool:
        if self._fault_arm is None:
            return True
        if self._wal_marker is not None or self._audit_fault is not None:
            return False
        marker: dict[str, object] = {
            "format_version": 1,
            "fault_id": self._fault_id_fn(),
            "daemon_generation": self._daemon_generation,
            "state": "armed",
            "operation": operation,
            "phase": "armed",
            "lease_id": lease.lease_id,
            "ticket_id": ticket.ticket_id if ticket is not None else None,
            "client": lease.client.public_payload(),
            "reason": reason,
            "armed_at_utc": self._utc_now_fn(),
            "failure": None,
            "expected_snapshot_revision": self._revision + 1,
            "repair_phase": "none",
        }
        if ticket is not None and ticket.priority == PRIORITY_HIGH:
            # The turn this marker publishes waited with a priority turn
            # (fb-a2fc). Written only for ``high``: a normal marker keeps
            # exactly the keys a build without priority turns validates, so a
            # rollback reads it. A ``high`` marker is refused by that build
            # (see REPORT-R2.md, §4).
            marker["ticket_priority"] = ticket.priority
        self._condition.release()
        try:
            try:
                sha256 = self._fault_arm(copy.deepcopy(marker))
            except Exception:
                return False
        finally:
            self._condition.acquire()
        if not isinstance(sha256, str) or not sha256:
            return False
        self._wal_marker = marker
        self._wal_sha256 = sha256
        return True

    def _transition_wal_locked(
        self,
        *,
        state: str,
        phase: str,
        failure: str | None = None,
        repair_phase: str | None = None,
        expected_snapshot_revision: int | None = None,
    ) -> bool:
        if self._fault_transition is None:
            return True
        marker, sha256 = self._wal_marker, self._wal_sha256
        if marker is None or sha256 is None:
            return False
        kwargs: dict[str, object] = {"state": state, "phase": phase}
        if failure is not None:
            kwargs["failure"] = failure
        if repair_phase is not None:
            kwargs["repair_phase"] = repair_phase
        if expected_snapshot_revision is not None:
            kwargs["expected_snapshot_revision"] = expected_snapshot_revision
        self._condition.release()
        try:
            try:
                next_sha = self._fault_transition(
                    str(marker["fault_id"]), sha256, **kwargs
                )
            except Exception:
                return False
        finally:
            self._condition.acquire()
        if not isinstance(next_sha, str) or not next_sha:
            return False
        marker = dict(marker)
        marker.update(kwargs)
        self._wal_marker = marker
        self._wal_sha256 = next_sha
        return True

    def _persist_snapshot_locked(self) -> bool:
        if self._persist_snapshot is None:
            return True
        snapshot = self._snapshot_payload_locked(persist_provisional_grant=True)
        self._condition.release()
        try:
            try:
                return self._persist_snapshot(snapshot) is not False
            except Exception:
                return False
        finally:
            self._condition.acquire()

    def _clear_wal_locked(self) -> bool:
        if self._fault_clear is None:
            self._wal_marker = None
            self._wal_sha256 = None
            return True
        marker, sha256 = self._wal_marker, self._wal_sha256
        if marker is None or sha256 is None:
            return False
        self._condition.release()
        try:
            try:
                cleared = self._fault_clear(str(marker["fault_id"]), sha256) is True
            except Exception:
                cleared = False
        finally:
            self._condition.acquire()
        if cleared:
            self._wal_marker = None
            self._wal_sha256 = None
        return cleared

    def _latch_wal_fault_locked(self, failure: str, phase: str) -> None:
        if self._fault_arm is None:
            if failure == "compensation_failed":
                self._grant_audit_failed = True
                self._bump_revision_locked()
                self._condition.notify_all()
            return
        transitioned = self._transition_wal_locked(
            state="fault", phase=phase, failure=failure
        )
        marker = copy.deepcopy(self._wal_marker)
        if marker is None:
            marker = {
                "fault_id": "wal-unavailable",
                "operation": "grant",
                "phase": phase,
                "failure": failure,
            }
        elif not transitioned:
            marker["state"] = "fault"
            marker["phase"] = "terminal_transition_failed"
            marker["failure"] = "terminal_transition_failed"
        self._audit_fault = marker
        if marker.get("operation") == "release":
            self._handoff_audit_failed = True
        else:
            self._grant_audit_failed = True
        self._bump_revision_locked()
        self._persist_snapshot_locked()
        self._condition.notify_all()

    def _compensate_provisional_grant_locked(
        self,
        grant: _GrantInFlight,
        *,
        reason: str,
        write_revocation: Callable[[], bool],
        requeue_ticket: bool,
    ) -> bool:
        """Revoke an audited grant without ever exposing its provisional token."""

        lease = grant.lease
        compensation_armed = True
        if self._fault_arm is not None and self._wal_marker is None:
            compensation_armed = self._arm_wal_locked(
                operation="grant",
                lease=lease,
                ticket=grant.ticket,
                reason=reason,
            )
        compensation_marked = compensation_armed
        if self._fault_arm is not None and self._wal_marker is not None:
            marker_state = str(self._wal_marker["state"])
            if marker_state == "completed":
                # The WAL already published its snapshot (fb-8081): the bump
                # that made _finish_wal_after_publish_locked answer
                # "coordination_changed" (a reaper's note_run_reaped, any
                # _bump_revision_locked in the window) landed after the marker
                # reached "completed". The closed store table only allows
                # "completed" -> "completed" with phase/failure unchanged, so
                # there is no "coordination_changed" left to mark here; asking
                # for it would latch compensation_failed and block the box.
                # Nothing is skipped: the revocation below, the requeue and the
                # _finish_wal_after_publish_locked call after them still run,
                # and that finish re-fences, persists the revoked snapshot and
                # clears the marker.
                compensation_marked = True
            else:
                compensation_marked = self._transition_wal_locked(
                    state=marker_state,
                    phase="coordination_changed",
                    failure="coordination_changed",
                )

        revoked = write_revocation()
        changed = False
        if self._active is lease:
            self._active = None
            self._remember_invalid_token_locked(lease, "lease_invalid")
            changed = True
        if self._grant_inflight is grant:
            self._grant_inflight = None
            changed = True
        ticket = grant.ticket
        if (
            requeue_ticket
            and ticket is not None
            and ticket not in self._queue
            and not self._operation_tombstoned_locked(
                ticket.client, ticket.operation_id
            )
        ):
            self._requeue_ticket_at_level_head_locked(ticket)
            changed = True
        if changed:
            self._bump_revision_locked()
            self._condition.notify_all()

        if not compensation_marked or not revoked:
            failure = "compensation_failed"
            self._latch_wal_fault_locked(failure, failure)
            return False
        wal_outcome = self._finish_wal_after_publish_locked("compensation")
        if wal_outcome != "ok":
            failure = (
                "terminal_transition_failed"
                if wal_outcome == "clear_pending"
                else wal_outcome
            )
            self._latch_wal_fault_locked(failure, failure)
            return False
        return True

    def _finish_wal_after_publish_locked(
        self, fence_operation: str | None = None
    ) -> str:
        if self._fault_arm is None:
            return "ok"
        self._purge_operation_tombstones_locked()
        finish_fence = self._wal_finish_fence_locked(fence_operation)
        marker = self._wal_marker
        if marker is None or not self._transition_wal_locked(
            state=str(marker["state"]),
            phase=str(marker["phase"]),
            expected_snapshot_revision=self._revision,
        ):
            return "terminal_transition_failed"
        if not self._wal_finish_fence_matches_locked(finish_fence):
            return "coordination_changed"
        if not self._persist_snapshot_locked():
            return "snapshot_failed"
        if not self._wal_finish_fence_matches_locked(finish_fence):
            return "coordination_changed"
        if not self._transition_wal_locked(
            state="completed", phase="snapshot_persisted"
        ):
            return "terminal_transition_failed"
        if not self._wal_finish_fence_matches_locked(finish_fence):
            return "coordination_changed"
        cleared = self._clear_wal_locked()
        if not self._wal_finish_fence_matches_locked(finish_fence):
            return "coordination_changed"
        if not cleared:
            self._audit_fault = copy.deepcopy(self._wal_marker)
            self._grant_audit_failed = True
            self._bump_revision_locked()
            self._persist_snapshot_locked()
            self._condition.notify_all()
            return "clear_pending"
        return "ok"

    def _audit_fault_error_locked(self) -> dict[str, object]:
        payload: dict[str, object] = {"error": "coordination_audit_fault"}
        fault_id = self._audit_fault.get("fault_id") if self._audit_fault else None
        if isinstance(fault_id, str):
            payload["fault_id"] = fault_id
        return payload

    def _find_ticket_locked(self, ticket_id: str) -> _Ticket | None:
        for ticket in self._queue:
            if ticket.ticket_id == ticket_id:
                return ticket
        if (
            self._grant_inflight is not None
            and self._grant_inflight.ticket is not None
            and self._grant_inflight.ticket.ticket_id == ticket_id
        ):
            return self._grant_inflight.ticket
        return None

    def _wait_active_payload_locked(
        self, client: ClientIdentity, ticket_id: str
    ) -> dict[str, object] | None:
        if (
            self._active is not None
            and not (
                self._grant_inflight is not None
                and self._grant_inflight.lease is self._active
            )
            and self._active.client == client
            and self._active.source_ticket_id == ticket_id
        ):
            return self._grant_payload_locked(self._active)
        return None

    def _validate_token_locked(
        self, client: ClientIdentity, lease_token: str | None
    ) -> tuple[_Lease | None, str]:
        if lease_token is None:
            return None, "lease_required"
        inflight = self._grant_inflight
        if (
            inflight is not None
            and inflight.lease.lease_token == lease_token
            and inflight.lease.client == client
        ):
            return None, "session_granting"
        # Remembered tokens are already dead. Report the stored reason even
        # while a WAL or audit fence is up: the fence still returns no lease,
        # so an expired token is not renewed, but it is not relabelled as
        # never-valid (fb-20260928-012541-9f8b).
        invalid = self._invalid_tokens.get(lease_token)
        if invalid is not None and invalid[0] == client:
            return None, invalid[1]
        if (
            self._audit_fault is not None
            or self._repair_fence
            or self._wal_marker is not None
        ):
            return None, "lease_invalid"
        if (
            self._active is not None
            and self._active.lease_token == lease_token
            and self._active.client == client
        ):
            return self._active, ""
        return None, "lease_invalid"

    def lease_is_active(self, owner_session_id: str, lease_id: str) -> bool:
        """True while that exact lease is the active one and its clock has not run out.

        A read-only look at the effective expiry: nothing expires, nothing is
        audited and no cleanup runs.  A malformed or missing pair is False.
        """
        if not isinstance(owner_session_id, str) or not owner_session_id:
            return False
        if not isinstance(lease_id, str) or not lease_id:
            return False
        with self._condition:
            return self._lease_pair_active_locked(owner_session_id, lease_id)

    def _lease_pair_active_locked(self, owner_session_id: str, lease_id: str) -> bool:
        lease = self._active
        if (
            lease is None
            or lease.client.session_id != owner_session_id
            or lease.lease_id != lease_id
        ):
            return False
        return self._time_fn() < lease.effective_expiry()

    def lease_purpose(self, owner_session_id: str, lease_id: str) -> str | None:
        """The purpose of that exact lease, or None. A read: nothing expires here.

        fb-20261028-001246-6330: the box record names why a run holds the box.
        """
        with self._condition:
            lease = self._exact_lease_locked(owner_session_id, lease_id)
            return lease.purpose if lease is not None else None

    def _exact_lease_locked(
        self, owner_session_id: str, lease_id: str
    ) -> _Lease | None:
        lease = self._active
        if (
            lease is not None
            and lease.client.session_id == owner_session_id
            and lease.lease_id == lease_id
        ):
            return lease
        lease = self._releasing
        if (
            lease is not None
            and lease.client.session_id == owner_session_id
            and lease.lease_id == lease_id
        ):
            return lease
        return None

    def _remember_invalid_token_locked(self, lease: _Lease, reason: str) -> None:
        self._invalid_tokens[lease.lease_token] = (lease.client, reason)
        while len(self._invalid_tokens) > MAX_SESSION_QUEUE * 2:
            self._invalid_tokens.pop(next(iter(self._invalid_tokens)))

    def _write_initial_grant_audits_locked(self, lease: _Lease) -> str:
        """Return "ok", "busy", or the audit_stage that failed ("wal_arm", "write")."""
        events: tuple[dict[str, object], ...] = (
            {
                "event": "session_acquire",
                "timestamp_monotonic": self._time_fn(),
                "client": lease.client.public_payload(),
                "reason": "request",
                "duration_s": 0.0,
                "lease_id": lease.lease_id,
                "decision": "grant",
                "priority": lease.priority,
                "priority_reason": lease.priority_reason,
            },
            {
                "event": "session_granted",
                "timestamp_monotonic": self._time_fn(),
                "client": lease.client.public_payload(),
                "reason": "request",
                "duration_s": 0.0,
                "lease_id": lease.lease_id,
                "purpose": lease.purpose,
                "decision": "allowed",
                "priority": lease.priority,
                "priority_reason": lease.priority_reason,
            },
        )
        if lease.source_operation_id is not None:
            for event in events:
                event["operation_id"] = lease.source_operation_id
        self._condition.release()
        try:
            if not self._audit_gate.acquire(blocking=False):
                return "busy"
            try:
                self._condition.acquire()
                try:
                    armed = self._arm_wal_locked(
                        operation="grant",
                        lease=lease,
                        ticket=None,
                        reason="request",
                    )
                finally:
                    self._condition.release()
                if not armed:
                    return "wal_arm"
                for event in events:
                    try:
                        if self._audit(event) is False:
                            raise OSError("audit_failed")
                    except Exception:
                        revoked = True
                        if event.get("event") == "session_granted":
                            try:
                                revoked = self._audit(
                                    {
                                        "event": "session_grant_revoked",
                                        "timestamp_monotonic": self._time_fn(),
                                        "client": lease.client.public_payload(),
                                        "reason": "audit_failed",
                                        "duration_s": 0.0,
                                        "lease_id": lease.lease_id,
                                        "decision": "revoked",
                                    }
                                ) is not False
                            except Exception:
                                revoked = False
                        self._condition.acquire()
                        try:
                            failure = "audit_failed" if revoked else "compensation_failed"
                            self._latch_wal_fault_locked(failure, failure)
                        finally:
                            self._condition.release()
                        return "write"
                return "ok"
            finally:
                self._audit_gate.release()
        finally:
            self._condition.acquire()

    def _write_audit_locked(
        self,
        event_name: str,
        *,
        client: ClientIdentity,
        reason: str,
        duration_s: float,
        blocking: bool = True,
        **details: object,
    ) -> bool:
        return self._write_audit_outcome_locked(
            event_name,
            client=client,
            reason=reason,
            duration_s=duration_s,
            blocking=blocking,
            **details,
        ) == "ok"

    def _write_audit_outcome_locked(
        self,
        event_name: str,
        *,
        client: ClientIdentity,
        reason: str,
        duration_s: float,
        blocking: bool = True,
        **details: object,
    ) -> str:
        event = {
            "event": event_name,
            "timestamp_monotonic": self._time_fn(),
            "client": client.public_payload(),
            "reason": reason,
            "duration_s": duration_s,
        }
        event.update(details)
        # Durable audit may fsync/replace a multi-megabyte JSONL. Never retain the
        # coordination condition while external I/O runs; every authorization that
        # gates a mutation revalidates its exact lease after this call returns.
        self._condition.release()
        try:
            acquired = self._audit_gate.acquire(blocking=blocking)
            if not acquired:
                return "busy"
            try:
                try:
                    return "ok" if self._audit(event) is not False else "failed"
                except Exception:
                    return "failed"
            finally:
                self._audit_gate.release()
        finally:
            self._condition.acquire()

    def _write_wait_audit_outcome_locked(
        self,
        event_name: str,
        *,
        client: ClientIdentity,
        reason: str,
        wait_started_at: float,
        blocking: bool = True,
        **details: object,
    ) -> str:
        duration_s = max(0.0, time.monotonic() - wait_started_at)
        return self._write_audit_outcome_locked(
            event_name,
            client=client,
            reason=reason,
            duration_s=duration_s,
            blocking=blocking,
            **details,
        )

    def _write_wait_audit_locked(
        self,
        event_name: str,
        *,
        client: ClientIdentity,
        reason: str,
        wait_started_at: float,
        blocking: bool = True,
        **details: object,
    ) -> bool:
        return self._write_wait_audit_outcome_locked(
            event_name,
            client=client,
            reason=reason,
            wait_started_at=wait_started_at,
            blocking=blocking,
            **details,
        ) == "ok"

    def _bump_revision_locked(self) -> None:
        self._revision += 1

    def _active_payload_locked(self, lease: _Lease) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": "active",
            "lease_token": lease.lease_token,
            "lease_id": lease.lease_id,
            "expires_in_s": self._lease_expires_in_s_locked(lease),
        }
        if lease.source_ticket_id is not None:
            payload["ticket"] = lease.source_ticket_id
        if lease.source_operation_id is not None:
            payload["operation_id"] = lease.source_operation_id
        return payload

    def _ticket_payload_locked(
        self, ticket: _Ticket, position: int
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": "queued",
            "ticket": ticket.ticket_id,
            "position": position,
            "priority": ticket.priority,
            "expires_in_s": self._capped_remaining_locked(
                ticket.touched_at + SESSION_TTL_S, SESSION_TTL_S
            ),
        }
        if ticket.operation_id is not None:
            payload["operation_id"] = ticket.operation_id
        return payload

    def _public_lease_locked(self, lease: _Lease) -> dict[str, object]:
        return {
            "state": "active",
            "lease_id": lease.lease_id,
            "purpose": lease.purpose,
            "client": lease.client.public_payload(),
            "expires_in_s": self._lease_expires_in_s_locked(lease),
        }

    @staticmethod
    def _snapshot_lease_locked(lease: _Lease | None) -> dict[str, object] | None:
        if lease is None:
            return None
        payload: dict[str, object] = {
            "lease_id": lease.lease_id,
            "session": lease.client.session_id[:12],
            "granted_at_monotonic": lease.granted_at,
            "expires_at_monotonic": lease.effective_expiry(),
        }
        if lease.source_ticket_id is not None:
            payload["ticket"] = lease.source_ticket_id
        if lease.source_operation_id is not None:
            payload["operation_id"] = lease.source_operation_id
        return payload

    @staticmethod
    def _snapshot_ticket_locked(ticket: _Ticket) -> dict[str, object]:
        payload: dict[str, object] = {
            "ticket": ticket.ticket_id,
            "session": ticket.client.session_id[:12],
            "created_at_monotonic": ticket.created_at,
            "touched_at_monotonic": ticket.touched_at,
        }
        # A normal turn adds no key: the ticket goes to disk exactly as a
        # build without priority turns writes it (fb-a2fc R2).
        if ticket.priority == PRIORITY_HIGH:
            payload["priority"] = ticket.priority
        if ticket.operation_id is not None:
            payload["operation_id"] = ticket.operation_id
        return payload

    @staticmethod
    def _token_error_status(error: str) -> int:
        if error == "lease_required":
            return 423
        if error in {"lease_expired", "session_granting"}:
            return 409
        return 403

    def _token_error_tuple(
        self, error: str, degraded: list[str] | tuple[str, ...] = ()
    ) -> tuple[int, dict]:
        return self._token_error_status(error), self._payload_with_degradation(
            {"error": error}, degraded
        )

    @staticmethod
    def _audit_failed_payload(stage: str | None) -> dict[str, object]:
        """The audit_failed body; audit_stage names the step that failed (00c4)."""
        payload: dict[str, object] = {"error": "audit_failed"}
        checked = public_audit_stage(stage)
        if checked is not None:
            payload["audit_stage"] = checked
        return payload

    def _payload_with_degradation(
        self,
        payload: dict[str, object],
        degraded: list[str] | tuple[str, ...],
    ) -> dict[str, object]:
        if not degraded:
            return payload
        return self._merge_cleanup_degraded(payload, degraded)

    @staticmethod
    def _bounded_operation_timeout(value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        seconds = float(value)
        if not math.isfinite(seconds):
            return 0.0
        return max(0.0, min(seconds, MAX_OPERATION_PIN_S))

    @staticmethod
    def _has_nonzero_control(args: object) -> bool:
        if not isinstance(args, dict):
            return False
        return any(
            isinstance(value, (int, float)) and value != 0
            for value in args.values()
        )

    def _grant_payload_locked(self, lease: _Lease) -> dict[str, object]:
        payload = self._active_payload_locked(lease)
        if lease.lease_end is None:
            return payload
        payload["lease_end"] = copy.deepcopy(lease.lease_end)
        unconfirmed = lease.lease_end.get("unconfirmed")
        if isinstance(unconfirmed, list) and unconfirmed:
            payload = self._merge_cleanup_degraded(
                payload, ["lease_end_unconfirmed"]
            )
        return payload

    def _merge_cleanup_degraded(
        self,
        payload: dict[str, object],
        extra: list[str] | tuple[str, ...],
    ) -> dict[str, object]:
        existing = payload.get("cleanup_degraded")
        prior: list[str] = []
        if isinstance(existing, list):
            prior = [str(item) for item in existing]
        merged = self._unique(prior + [str(item) for item in extra])
        if not merged:
            return payload
        result = dict(payload)
        result["cleanup_degraded"] = merged
        return result

    def _lease_end_blocks_locked(self, now: float | None = None) -> bool:
        if now is None:
            now = self._time_fn()
        self._expire_rows_locked(now)
        for row in self._lease_end_rows.values():
            if (
                row.state in {"pending", "closing"}
                and now < row.deadline
            ):
                return True
        return False

    def _lease_end_wait_remaining_locked(
        self, now: float | None = None
    ) -> float | None:
        if now is None:
            now = self._time_fn()
        remainings: list[float] = []
        for row in self._lease_end_rows.values():
            if row.state not in {"pending", "closing"}:
                continue
            if now >= row.deadline:
                return 0.0
            remainings.append(row.deadline - now)
        if not remainings:
            return None
        return min(remainings)

    def _expire_rows_locked(self, now: float | None = None) -> bool:
        if now is None:
            now = self._time_fn()
        changed = False
        for row in self._lease_end_rows.values():
            if row.state in {"pending", "closing"} and now >= row.deadline:
                self._set_row_owed_locked(row, ["close_timeout"])
                changed = True
        if changed:
            self._condition.notify_all()
        return changed

    def _open_lease_end_round_locked(self, lease: _Lease) -> None:
        self._expire_rows_locked()
        owed_keys = {
            key
            for key, row in self._lease_end_rows.items()
            if row.state == "owed"
        }
        if not lease.delivered_work and not owed_keys:
            self._lease_end_round = None
            self._condition.notify_all()
            return
        keys = set(self._peer_registry) | owed_keys
        if not keys:
            self._lease_end_round = None
            self._condition.notify_all()
            return
        self._lease_end_round_seq += 1
        round_id = self._lease_end_round_seq
        now = self._time_fn()
        deadline = now + self._lease_end_bound_s
        for key in keys:
            run_id, peer = key
            existing = self._lease_end_rows.get(key)
            instance = self._peer_registry.get(key, "")
            if not instance and existing is not None:
                instance = existing.instance
            owed_since = existing.owed_since if existing is not None else None
            self._lease_end_rows[key] = _LeaseEndRow(
                run_id=run_id,
                peer=peer,
                instance=instance,
                state="pending",
                round_id=round_id,
                deadline=deadline,
                owed_since=owed_since,
            )
        self._lease_end_round = _LeaseEndRound(
            round_id=round_id,
            session_id=lease.client.session_id,
            lease_id=lease.lease_id,
            opened_at=now,
        )
        self._condition.notify_all()

    def _owe_round_pending_locked(
        self,
        reasons: list[str],
        *,
        include_reported: bool = False,
        round_id: int | None = None,
    ) -> None:
        if round_id is None:
            current = self._lease_end_round
            if current is None:
                return
            target = current.round_id
        else:
            target = round_id
        for row in self._lease_end_rows.values():
            if row.round_id != target or row.state != "pending":
                continue
            if row.reported and not include_reported:
                continue
            self._set_row_owed_locked(row, reasons)

    def _owe_unreported_pending_locked(self) -> None:
        self._owe_round_pending_locked(["close_not_reported"])

    def _set_row_owed_locked(self, row: _LeaseEndRow, reasons: list[str]) -> None:
        row.state = "owed"
        row.reasons = list(reasons)
        if row.owed_since is None:
            row.owed_since = self._time_fn()
        row.reported = False

    def _sorted_rows_locked(self) -> list[_LeaseEndRow]:
        return sorted(
            self._lease_end_rows.values(),
            key=lambda row: (row.run_id, row.peer),
        )

    def _unconfirmed_list_locked(
        self, now: float | None = None
    ) -> list[dict[str, object]]:
        if now is None:
            now = self._time_fn()
        items: list[dict[str, object]] = []
        for row in self._sorted_rows_locked():
            if row.state != "owed":
                continue
            since = 0.0
            if row.owed_since is not None:
                since = max(0.0, now - row.owed_since)
            items.append(
                {
                    "run_id": row.run_id,
                    "peer": row.peer,
                    "reasons": list(row.reasons),
                    "since_s": since,
                }
            )
        return items

    def _lease_end_photo_locked(self) -> dict[str, object] | None:
        owed = any(row.state == "owed" for row in self._lease_end_rows.values())
        current = self._lease_end_round
        if current is None and not owed:
            return None
        settled = sorted(
            (dict(item) for item in (current.settled if current is not None else [])),
            key=lambda item: (str(item.get("run_id")), str(item.get("peer"))),
        )
        return {
            "round": current.round_id if current is not None else None,
            "settled": settled,
            "unconfirmed": self._unconfirmed_list_locked(),
        }

    def _status_lease_end_locked(
        self, now: float | None = None
    ) -> dict[str, object]:
        if not self._lease_end_rows:
            return {}
        if now is None:
            now = self._time_fn()
        self._expire_rows_locked(now)
        remaining = self._lease_end_wait_remaining_locked(now)
        outstanding = 0
        for row in self._lease_end_rows.values():
            if row.state in {"pending", "closing"} and now < row.deadline:
                outstanding += 1
        return {
            "lease_end": {
                "outstanding": outstanding,
                "deadline_in_s": remaining,
                "unconfirmed": self._unconfirmed_list_locked(now),
            }
        }

    def _apply_close_outcome_locked(self, outcome: dict[str, object]) -> bool:
        current = self._lease_end_round
        try:
            round_id = self._require_round_id(outcome.get("round"))
            run_id = self._require_lease_end_id(outcome.get("run_id"), "run_id")
            peer = self._require_peer(outcome.get("peer"))
        except ValueError:
            return False
        if current is None or current.round_id != round_id:
            return False
        row = self._lease_end_rows.get((run_id, peer))
        close_id = str(outcome.get("close_id") or "")
        kind = str(outcome.get("kind") or "")
        if row is None or row.close_id != close_id:
            return False
        if row.state == "closing":
            applied = self._apply_closing_outcome_locked(row, kind, outcome)
        elif row.state == "owed" and kind == "clean":
            applied = self._apply_owed_clean_locked(row, outcome)
        else:
            return False
        if applied and peer == "client" and outcome.get("floor") is not None:
            self._late_floor_check_locked(run_id, outcome.get("floor"))
        return applied

    def _apply_closing_outcome_locked(
        self, row: _LeaseEndRow, kind: str, outcome: dict[str, object]
    ) -> bool:
        if kind == "clean":
            return self._clear_or_owe_clean_locked(row, outcome)
        if kind == "residue":
            reasons = [str(item) for item in list(outcome.get("reasons") or [])]
            self._set_row_owed_locked(row, reasons)
            return True
        if kind == "rejected":
            error = str(outcome.get("error") or "")
            self._set_row_owed_locked(row, [f"close_rejected:{error}"])
            return True
        if kind == "discarded":
            reason = str(outcome.get("reason") or "")
            self._set_row_owed_locked(row, [f"close_discarded:{reason}"])
            return True
        return False

    def _apply_owed_clean_locked(
        self, row: _LeaseEndRow, outcome: dict[str, object]
    ) -> bool:
        if row.peer == "server":
            reasons = self._server_clean_reasons_locked(row, outcome)
            if reasons:
                if reasons != row.reasons:
                    self._set_row_owed_locked(row, reasons)
                return True
            self._remember_server_floors_locked(row, outcome)
        self._settle_row_locked(row)
        return True

    def _clear_or_owe_clean_locked(
        self, row: _LeaseEndRow, outcome: dict[str, object]
    ) -> bool:
        if row.peer != "server":
            self._settle_row_locked(row)
            return True
        reasons = self._server_clean_reasons_locked(row, outcome)
        if reasons:
            self._set_row_owed_locked(row, reasons)
            return True
        self._remember_server_floors_locked(row, outcome)
        self._settle_row_locked(row)
        return True

    def _server_clean_reasons_locked(
        self, row: _LeaseEndRow, outcome: dict[str, object]
    ) -> list[str]:
        reported = self._floors_by_key(outcome.get("reported_floors"))
        reasons: list[str] = []
        for key, required in row.required_floors.items():
            reasons.extend(self._floor_gap(required, reported.get(key)))
        return self._unique(reasons)

    def _remember_server_floors_locked(
        self, row: _LeaseEndRow, outcome: dict[str, object]
    ) -> None:
        current = self._lease_end_round
        if current is None:
            return
        current.server_floors[row.run_id] = {
            "close_id": row.close_id,
            "instance": row.instance,
            "floors": self._floors_by_key(outcome.get("reported_floors")),
        }

    def _settle_row_locked(self, row: _LeaseEndRow) -> None:
        key = (row.run_id, row.peer)
        self._lease_end_rows.pop(key, None)
        current = self._lease_end_round
        if current is None:
            return
        current.settled = [
            item
            for item in current.settled
            if not (
                item.get("run_id") == row.run_id and item.get("peer") == row.peer
            )
        ]
        current.settled.append(
            {
                "run_id": row.run_id,
                "peer": row.peer,
                "close_id": row.close_id,
            }
        )

    def _late_floor_check_locked(self, run_id: str, floor: object) -> None:
        if not isinstance(floor, dict):
            return
        current = self._lease_end_round
        if current is None:
            return
        key = (run_id, "server")
        server_row = self._lease_end_rows.get(key)
        floor_key = self._floor_pair(floor)
        if server_row is None:
            # Only a server row this round cleared clean is checked: a run
            # with no server row, or one note_processes_gone removed, has no
            # entry in server_floors.
            stored = current.server_floors.get(run_id)
            if stored is None:
                return
            close_id = stored.get("close_id")
            reasons = self._floor_gap(floor, stored["floors"].get(floor_key))
            if not reasons:
                return
            self._lease_end_rows[key] = _LeaseEndRow(
                run_id=run_id,
                peer="server",
                instance=str(stored.get("instance") or ""),
                state="owed",
                round_id=current.round_id,
                deadline=self._time_fn(),
                close_id=str(close_id) if close_id is not None else None,
                reasons=reasons,
                owed_since=self._time_fn(),
                # As in the CLOSING case below: a late clean of that close
                # clears the row only if it reaches the client's floor.
                required_floors={floor_key: dict(floor)},
            )
            current.settled = [
                item
                for item in current.settled
                if not (
                    item.get("run_id") == run_id and item.get("peer") == "server"
                )
            ]
            return
        if server_row.state == "closing":
            carried = server_row.required_floors.get(floor_key)
            reasons: list[str] = []
            if (
                carried is not None
                and carried.get("conn_gen") != floor.get("conn_gen")
            ):
                reasons = [
                    "player_move_conn_gen_unapplied",
                    "weapon_conn_gen_unapplied",
                    "look_conn_gen_unapplied",
                ]
            else:
                baseline = carried or {
                    "conn_gen": floor.get("conn_gen"),
                    "move_id": 0,
                    "weapon_id": 0,
                    "look_id": 0,
                }
                if int(floor.get("move_id") or 0) > int(
                    baseline.get("move_id") or 0
                ):
                    reasons.append("player_move_floor_unapplied")
                if int(floor.get("weapon_id") or 0) > int(
                    baseline.get("weapon_id") or 0
                ):
                    reasons.append("weapon_floor_unapplied")
                if int(floor.get("look_id") or 0) > int(
                    baseline.get("look_id") or 0
                ):
                    reasons.append("look_floor_unapplied")
            if reasons or carried is None:
                server_row.required_floors[floor_key] = dict(floor)
            if reasons:
                self._set_row_owed_locked(server_row, reasons)
            return
        if server_row.state == "owed":
            server_row.required_floors[floor_key] = dict(floor)

    @staticmethod
    def _floor_pair(floor: dict[str, object]) -> tuple[object, object]:
        return (floor.get("net_low"), floor.get("net_high"))

    def _floors_by_key(
        self, floors: object
    ) -> dict[tuple[object, object], dict[str, object]]:
        mapping: dict[tuple[object, object], dict[str, object]] = {}
        if not isinstance(floors, list):
            return mapping
        for item in floors:
            if not isinstance(item, dict):
                continue
            mapping[self._floor_pair(item)] = dict(item)
        return mapping

    @staticmethod
    def _floor_gap(
        required: dict[str, object], reported: dict[str, object] | None
    ) -> list[str]:
        if reported is None:
            return [
                "player_move_floor_unapplied",
                "weapon_floor_unapplied",
                "look_floor_unapplied",
            ]
        required_gen = required.get("conn_gen")
        reported_gen = reported.get("conn_gen")
        if required_gen is None or required_gen != reported_gen:
            return [
                "player_move_conn_gen_unapplied",
                "weapon_conn_gen_unapplied",
                "look_conn_gen_unapplied",
            ]
        reasons: list[str] = []
        if int(reported.get("move_id") or 0) < int(required.get("move_id") or 0):
            reasons.append("player_move_floor_unapplied")
        if int(reported.get("weapon_id") or 0) < int(
            required.get("weapon_id") or 0
        ):
            reasons.append("weapon_floor_unapplied")
        if int(reported.get("look_id") or 0) < int(required.get("look_id") or 0):
            reasons.append("look_floor_unapplied")
        return reasons

    @staticmethod
    def _require_lease_end_id(value: object, name: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"invalid_{name}")
        return value

    @staticmethod
    def _require_peer(value: object) -> str:
        if value not in {"server", "client"}:
            raise ValueError("invalid_peer")
        return str(value)

    @staticmethod
    def _require_round_id(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("invalid_round_id")
        return value

    @staticmethod
    def _peers_for_role(role: str | None) -> tuple[str, ...]:
        if role is None or role == "offline":
            return ("server", "client")
        if role in {"server", "client"}:
            return (role,)
        raise ValueError("invalid_role")

    @staticmethod
    def _unique(values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))
