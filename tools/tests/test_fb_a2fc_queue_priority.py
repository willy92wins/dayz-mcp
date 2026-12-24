"""fb-20261209-163229-a2fc: a priority turn in the box queue.

The owner asked for the queue to be asked "prioritaria": those requests are
still drawn FIFO, but with more urgency than the ones that are not. What is
pinned here, with fakes only (no DayZ, no daemon, no network):

- a ``high`` ticket is seated behind the last ``high`` and before the first
  ``normal``; a ``normal`` goes to the end. FIFO inside each level.
- a head that is already claiming (``_grant_inflight`` or the WAL marker names
  it) is never displaced: the seat starts at index 1 (ronda 3, P1-2).
- a preferential reacquire obeys the level of the waiting tickets, exactly as
  ``wait()`` does (ronda 3, P1-1).
- the compensation requeue puts a ticket back at the head of ITS level, so a
  ``normal`` requeued while a ``high`` waits never overtakes it.
- the durable coordination snapshot keeps the priority and its order; a
  snapshot written by an older build (no ``priority`` on the ticket) still
  reads, as ``normal``.
- ``high`` without ``priority_reason`` is ``bad_args``; an unknown priority is
  ``bad_args``; a ``priority: null`` is ``bad_args`` too.
- ``session_status`` shows each queue entry's priority and real position, and
  ``session_queued`` audits the position the ticket really takes.
- the sibling ``box-queue-priority.json`` is a hint: a purge demotes only the
  ticket it removed, and an unwritable sibling never fails the queue.
- the default priority leaves the FIFO exactly as it was.
"""

from __future__ import annotations

import importlib.util
import inspect
import io
import itertools
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import shared_box_queue
from dayz_mcp import loopback
from dayz_mcp import session_coordination as coordination_module
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    CoordinationSnapshotStore,
    RuntimePaths,
    _coordination_payload,
    recover_coordination_startup,
)
from dayz_mcp.session_coordination import (
    SESSION_TTL_S,
    ClientIdentity,
    SessionCoordinator,
)
from tests.lease_helpers import (
    AuditSink,
    CleanupSink,
    FakeClock,
    SequentialIds,
    _coord,
    _identity,
)
from tests.hang_guard_helpers import HANG_GUARD_S
from tests._tiers import slow_test

_MAIN_MODULES: dict[str, object] = {}

# The build a rollback lands on: the last one BEFORE priority turns (a2fc,
# merged as 6e83fbf). `origin/main` itself already carries `ticket_priority`
# in its fault marker, so reading `origin/main` stopped testing "the previous
# build" the day a2fc merged: validate() accepts the high marker there.
_ROLLBACK_REF = "6e83fbf~1"


def _main_source(relative_path: str) -> str:
    """The file as it is on the build before a2fc, from the local repository."""

    root = _TOOLS_DIR.parent
    try:
        shown = subprocess.run(
            ["git", "show", f"{_ROLLBACK_REF}:{relative_path}"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        raise unittest.SkipTest(f"no git to read {_ROLLBACK_REF}: {error}") from error
    if shown.returncode != 0:
        raise unittest.SkipTest(
            f"{_ROLLBACK_REF}:{relative_path} not readable: {shown.stderr.strip()[:120]}"
        )
    return shown.stdout


def _load_main_module(name: str, relative_path: str):
    """Import an origin/main file as its own module, apart from this branch's."""

    module = _MAIN_MODULES.get(name)
    if module is not None:
        return module
    source = _main_source(relative_path)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / f"{name}.py"
        path.write_text(source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
    _MAIN_MODULES[name] = module
    return module


def _main_box_module():
    return _load_main_module(
        "a2fc_main_shared_box_queue", "tools/dayz_mcp/shared_box_queue.py"
    )


def _main_runtime_module():
    return _load_main_module("a2fc_main_runtime_state", "tools/dayz_mcp/runtime_state.py")


def _release_and_settle(coordinator: SessionCoordinator, client, token: str) -> None:
    status, _body = coordinator.release(client, token)
    assert status == 200, status
    with coordinator._condition:
        assert coordinator._condition.wait_for(
            lambda: not coordinator._handoff_pending, timeout=1.0
        )


def _audited_coord(
    clock: FakeClock, *, attached: bool = False, sink: AuditSink | None = None
) -> tuple[SessionCoordinator, AuditSink]:
    """The lease fake, with the audit sink handed back to the test."""

    audit = sink or AuditSink()
    return (
        SessionCoordinator(
            time_fn=clock,
            token_fn=SequentialIds("token"),
            id_fn=SequentialIds("id"),
            audit=audit,
            cleanup=CleanupSink(),
            attached_run_probe=lambda _session, _lease: attached,
        ),
        audit,
    )


class LeasePriorityQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.coordinator = _coord(self.clock, attached=False)
        self.owner = _identity("owner")

    def _tickets(self, client) -> list[tuple[str, str]]:
        return [
            (item["ticket"], item["priority"])
            for item in self.coordinator.status(client)["queue"]
        ]

    def test_mixed_arrivals_are_granted_high_first_and_fifo_inside_a_level(
        self,
    ) -> None:
        token = self.coordinator.acquire(self.owner, "drive")[1]["lease_token"]
        h1 = self.coordinator.acquire(
            _identity("h1"), "first high", priority="high", priority_reason="hotfix"
        )[1]["ticket"]
        n1 = self.coordinator.acquire(_identity("n1"), "first normal")[1]["ticket"]
        h2 = self.coordinator.acquire(
            _identity("h2"), "second high", priority="high", priority_reason="qa"
        )[1]["ticket"]
        n2 = self.coordinator.enqueue(_identity("n2"), "second normal", "op-n2")[1][
            "ticket"
        ]

        self.assertEqual(
            self._tickets(self.owner),
            [(h1, "high"), (h2, "high"), (n1, "normal"), (n2, "normal")],
        )

        granted: list[str] = []
        _release_and_settle(self.coordinator, self.owner, token)
        for client in (_identity("h1"), _identity("h2"), _identity("n1"), _identity("n2")):
            ticket = {"h1": h1, "h2": h2, "n1": n1, "n2": n2}[client.task_label]
            status, payload = self.coordinator.wait(client, ticket, 0.0)
            self.assertEqual((status, payload.get("status")), (200, "active"))
            granted.append(client.task_label)
            _release_and_settle(
                self.coordinator, client, payload["lease_token"]
            )
        self.assertEqual(granted, ["h1", "h2", "n1", "n2"])

    def test_session_status_shows_priority_and_real_position(self) -> None:
        self.coordinator.acquire(self.owner, "drive")
        normal = self.coordinator.acquire(_identity("n1"), "normal")[1]["ticket"]
        high = self.coordinator.acquire(
            _identity("h1"), "high", priority="high", priority_reason="owner"
        )[1]
        self.assertEqual(high["priority"], "high")

        queued = self.coordinator.status(_identity("h1"))["self"]
        self.assertEqual(
            (queued["state"], queued["ticket"], queued["position"], queued["priority"]),
            ("queued", high["ticket"], 1, "high"),
        )
        normal_status = self.coordinator.status(_identity("n1"))["self"]
        self.assertEqual(
            (normal_status["ticket"], normal_status["position"], normal_status["priority"]),
            (normal, 2, "normal"),
        )

    def test_default_priority_keeps_the_fifo_it_had(self) -> None:
        self.coordinator.acquire(self.owner, "drive")
        first = self.coordinator.acquire(_identity("b"), "camera")[1]
        second = self.coordinator.acquire(_identity("c"), "weather")[1]
        self.assertEqual(first["priority"], "normal")
        self.assertEqual(first["position"], 1)
        self.assertEqual(second["position"], 2)
        self.assertEqual(
            self.coordinator.status(_identity("b"))["self"]["position"], 1
        )

    def test_high_without_a_reason_is_bad_args(self) -> None:
        self.coordinator.acquire(self.owner, "drive")
        for reason in (None, "", "   "):
            with self.subTest(reason=reason):
                status, payload = self.coordinator.acquire(
                    _identity("h"), "high", priority="high", priority_reason=reason
                )
                self.assertEqual((status, payload.get("error")), (400, "bad_args"))
        status, payload = self.coordinator.enqueue(
            _identity("h2"), "high", "op-h2", priority="high"
        )
        self.assertEqual((status, payload.get("error")), (400, "bad_args"))
        self.assertEqual(self.coordinator.status(self.owner)["queue"], [])

    def test_unknown_priority_is_bad_args(self) -> None:
        self.coordinator.acquire(self.owner, "drive")
        for value in ("urgent", "HIGH", "", 1, True):
            with self.subTest(priority=value):
                status, payload = self.coordinator.acquire(
                    _identity(f"p{value!r}"), "x", priority=value
                )
                self.assertEqual((status, payload.get("error")), (400, "bad_args"))
        status, payload = self.coordinator.enqueue(
            _identity("e"), "x", "op-e", priority="urgent"
        )
        self.assertEqual((status, payload.get("error")), (400, "bad_args"))
        self.assertEqual(self.coordinator.status(self.owner)["queue"], [])


class PreferentialAcquireTests(unittest.TestCase):
    """P1-1: a preferential reacquire obeys the level of the waiting tickets.

    The grace after an owner's lease expires lets the former owner ask again;
    that ask may never overtake a ``high`` that is already waiting, exactly as
    ``wait()`` never lets it claim ahead of one.
    """

    def test_a_normal_reacquire_never_overtakes_a_waiting_high(self) -> None:
        clock = FakeClock()
        coordinator, _audit = _audited_coord(clock, attached=True)
        owner, high = _identity("owner"), _identity("high")

        status, grant = coordinator.acquire(owner, "work")
        self.assertEqual((status, grant.get("status")), (200, "active"))

        # The high arrives while the owner's lease is still live.
        clock.advance(SESSION_TTL_S - 10.0)
        status, high_body = coordinator.acquire(
            high, "urgent fix", priority="high", priority_reason="prod incident"
        )
        self.assertEqual((status, high_body.get("status")), (202, "queued"))
        high_ticket = high_body["ticket"]

        # The lease expires with an attached run: the former owner's grace arms
        # and the high is left waiting at the head of the queue.
        clock.advance(11.0)
        coordinator.status(high)
        with coordinator._condition:
            self.assertTrue(
                coordinator._condition.wait_for(
                    lambda: not coordinator._handoff_pending, timeout=2.0
                )
            )
            self.assertIs(coordinator._queue[0].client, high)

        # Inside the grace window the former owner asks again as a NORMAL one.
        status, body = coordinator.acquire(owner, "continue-normal")
        self.assertEqual(
            (status, body.get("status"), body.get("position")),
            (202, "queued", 2),
            "the normal reacquire must wait behind the high ticket",
        )
        status, waited = coordinator.wait(high, high_ticket, 0.0)
        self.assertEqual(
            (status, waited.get("status"), waited.get("position")),
            (202, "queued", 1),
        )
        with coordinator._condition:
            self.assertIs(coordinator._queue[0].client, high)
            self.assertEqual(
                [ticket.client.task_label for ticket in coordinator._queue],
                ["high", "owner"],
            )


class ClaimInFlightSeatTests(unittest.TestCase):
    """P1-2: a seat never displaces the head that is already claiming.

    ``_grant_inflight`` names ``self._queue[0]`` until the grant publishes and
    the head is popped; the claim releases the condition for its audit and WAL
    I/O, so a joining ticket can be seated inside that window. The seat must
    start at index 1, and the claim must complete as ``200 active``.
    """

    def test_an_armed_wal_marker_also_protects_the_head(self) -> None:
        """The other committed state: the head is named by the WAL marker."""

        clock = FakeClock()
        coordinator, _audit = _audited_coord(clock)
        coordinator.acquire(_identity("owner"), "work")
        coordinator.acquire(_identity("n1"), "normal-job")
        with coordinator._condition:
            head = coordinator._queue[0]
            self.assertEqual(coordinator._level_head_index_locked("normal"), 0)
            coordinator._wal_marker = {
                "state": "prepared",
                "operation": "grant",
                "ticket_id": head.ticket_id,
            }
            try:
                self.assertTrue(coordinator._head_committed_locked())
                self.assertEqual(coordinator._level_head_index_locked("normal"), 1)
                self.assertEqual(coordinator._level_head_index_locked("high"), 1)
            finally:
                coordinator._wal_marker = None
            self.assertFalse(coordinator._head_committed_locked())
            self.assertEqual(coordinator._level_head_index_locked("normal"), 0)

    @slow_test
    def test_a_high_joining_during_a_claim_does_not_displace_the_claiming_head(
        self,
    ) -> None:
        from dayz_mcp.session_coordination import _Ticket

        clock = FakeClock()
        in_prepared = threading.Event()
        let_prepared_finish = threading.Event()
        events: list[dict] = []

        def audit(event: dict) -> bool:
            events.append(dict(event))
            if (
                event.get("event") == "session_grant_prepared"
                and (event.get("client") or {}).get("task_label") == "n1"
            ):
                in_prepared.set()
                let_prepared_finish.wait(timeout=3.0)
            return True

        coordinator = SessionCoordinator(
            time_fn=clock,
            token_fn=SequentialIds("token"),
            id_fn=SequentialIds("id"),
            audit=audit,
            cleanup=CleanupSink(),
            attached_run_probe=lambda _session, _lease: False,
        )
        owner, n1, h1 = _identity("owner"), _identity("n1"), _identity("h1")
        token = coordinator.acquire(owner, "work")[1]["lease_token"]
        status, body_n1 = coordinator.acquire(n1, "normal-job")
        self.assertEqual(status, 202)
        n1_ticket = body_n1["ticket"]

        _release_and_settle(coordinator, owner, token)

        # Deterministic scheduling of the real window:
        # 1) a blocker holds _queue_reservations[0] so h1 finishes both audits
        #    (releasing _audit_gate) and parks behind it;
        # 2) n1 enters the claim and pages inside session_grant_prepared, with
        #    _grant_inflight.ticket is n1 and _condition released;
        # 3) the blocker leaves, so h1 seats itself WITHOUT needing _audit_gate;
        # 4) n1 resumes and checks state_is_exact().
        blocker = _Ticket("blocker-res", _identity("blocker"), "b", 0.0, 0.0, None)
        with coordinator._condition:
            coordinator._queue_reservations.append(blocker)

        h1_result: list[tuple[int, dict]] = []

        def run_h1() -> None:
            h1_result.append(
                coordinator.acquire(
                    h1, "high-job", priority="high", priority_reason="urgent"
                )
            )

        thread_h1 = threading.Thread(target=run_h1)
        thread_h1.start()
        try:
            with coordinator._condition:
                self.assertTrue(
                    coordinator._condition.wait_for(
                        lambda: len(coordinator._queue_reservations) == 2
                        and any(
                            event.get("event") == "session_queued"
                            and (event.get("client") or {}).get("task_label") == "h1"
                            for event in events
                        ),
                        timeout=3.0,
                    ),
                    "h1 did not reach its reservation wait",
                )
            # h1's second audit is done and _audit_gate is free again.
            with coordinator._audit_gate:
                pass

            n1_result: list[tuple[int, dict]] = []

            def run_n1() -> None:
                n1_result.append(coordinator.wait(n1, n1_ticket, 1.0))

            thread_n1 = threading.Thread(target=run_n1)
            thread_n1.start()
            try:
                self.assertTrue(
                    in_prepared.wait(timeout=3.0),
                    "n1 did not reach session_grant_prepared",
                )
                with coordinator._condition:
                    inflight = coordinator._grant_inflight
                    self.assertIsNotNone(inflight)
                    assert inflight is not None
                    self.assertIs(inflight.ticket, coordinator._queue[0])
                    coordinator._queue_reservations.remove(blocker)
                    coordinator._condition.notify_all()

                thread_h1.join(timeout=3.0)
                self.assertFalse(thread_h1.is_alive(), "h1 deadlocked")
                with coordinator._condition:
                    self.assertEqual(
                        [ticket.client.task_label for ticket in coordinator._queue],
                        ["n1", "h1"],
                        "the claiming head must not move",
                    )
            finally:
                let_prepared_finish.set()
                thread_n1.join(timeout=3.0)
            self.assertFalse(thread_n1.is_alive(), "n1 deadlocked")
        finally:
            let_prepared_finish.set()

        self.assertTrue(n1_result)
        self.assertTrue(h1_result)
        n1_status, n1_body = n1_result[0]
        h1_status, h1_body = h1_result[0]
        self.assertEqual((n1_status, n1_body.get("status")), (200, "active"))
        self.assertEqual((h1_status, h1_body.get("position")), (202, 2))
        n1_events = [
            event["event"]
            for event in events
            if (event.get("client") or {}).get("task_label") == "n1"
        ]
        self.assertIn("session_granted", n1_events)
        self.assertNotIn("session_grant_revoked", n1_events)


class QueueAuditPositionTests(unittest.TestCase):
    """P3-1: ``session_queued`` keeps the position the ticket really takes."""

    def test_session_queued_audits_the_real_position(self) -> None:
        clock = FakeClock()
        coordinator, audit = _audited_coord(clock)
        coordinator.acquire(_identity("owner"), "work")
        coordinator.acquire(_identity("n1"), "first")
        coordinator.acquire(_identity("n2"), "second")

        status, body = coordinator.acquire(
            _identity("h1"), "hotfix", priority="high", priority_reason="owner ask"
        )
        self.assertEqual(status, 202)
        queued = [
            event
            for event in audit.events
            if event.get("event") == "session_queued"
            and (event.get("client") or {}).get("task_label") == "h1"
        ]
        self.assertTrue(queued)
        self.assertEqual(queued[-1].get("position"), body.get("position"))
        self.assertEqual(body.get("position"), 1)


class _Crash(BaseException):
    """The process dying: every coordinator step catches Exception, not this."""


class _WalHarness:
    """Real fault/snapshot stores on a temp dir, fake audit and cleanup."""

    def __init__(
        self,
        root: Path,
        generation: str = "generation-a",
        *,
        freeze_wal: bool = False,
    ) -> None:
        self.paths = RuntimePaths(
            root=root,
            audit_dir=root / "audit",
            coordination_path=root / "coordination.json",
            runs_path=root / "runs.json",
        )
        self.paths.audit_dir.mkdir(exist_ok=True)
        self.store = CoordinationFaultStore(self.paths)
        self.snapshots = CoordinationSnapshotStore(self.paths, generation)
        self.events: list[dict[str, object]] = []
        self.coordinator: SessionCoordinator | None = None
        # A rollback leaves the WAL marker on disk: the grant completed and
        # the process died before clearing it. ``freeze_ticket`` names the
        # one marker whose clear is skipped; every other clear is real.
        self.freeze_wal = freeze_wal
        self.freeze_ticket: str | None = None

    def audit(self, event: dict[str, object]) -> bool:
        self.events.append(dict(event))
        return True

    def transition(self, fault_id: str, sha256: str, **changes: object) -> str:
        return self.store.transition(fault_id, sha256, **changes)

    def persist(self, payload: dict[str, object]) -> bool:
        return self.snapshots.write_coordination(payload)

    def clear(self, fault_id: str, sha256: str) -> bool:
        if self.freeze_wal and self.freeze_ticket is not None:
            try:
                current = json.loads(
                    self.paths.coordination_fault_path.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                current = None
            if isinstance(current, dict) and current.get("ticket_id") == self.freeze_ticket:
                return True  # the daemon died before this clear: it stays
        return self.store.clear(fault_id, sha256)

    def build(self, *, cleanup_timeout_s: float = HANG_GUARD_S) -> SessionCoordinator:
        ids = itertools.count(1)
        fault_ids = itertools.count(1)
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "secret-token",
            id_fn=lambda: f"lease-{next(ids)}",
            fault_id_fn=lambda: f"fault-{next(fault_ids)}",
            daemon_generation="generation-a",
            utc_now_fn=lambda: "2026-07-22T00:00:00Z",
            audit=self.audit,
            cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
            cleanup_timeout_s=cleanup_timeout_s,
            attached_run_probe=lambda _s, _l: False,
            fault_arm=self.store.arm,
            fault_transition=self.transition,
            fault_clear=self.clear,
            persist_snapshot=self.persist,
        )
        return self.coordinator

    def durable_snapshot(self) -> dict[str, object]:
        return json.loads(self.paths.coordination_path.read_text(encoding="utf-8"))


class CompensationRequeueTests(unittest.TestCase):
    """The compensation requeue puts a ticket back at the head of ITS level.

    The rule is driven here at the compensation boundary, with the grant built
    by hand, so the test pins the requeue and not the threading of a live claim
    (``ClaimInFlightSeatTests`` covers the claim window: a join can land inside
    it, and the seat may not move the claiming head).
    """

    def test_a_normal_requeued_by_compensation_stays_behind_a_waiting_high(
        self,
    ) -> None:
        from dayz_mcp.session_coordination import _GrantInFlight

        clock = FakeClock()
        coordinator = _coord(clock, attached=False)
        owner, normal, high = (
            _identity("owner"),
            _identity("normal"),
            _identity("high"),
        )
        coordinator.acquire(owner, "drive")
        high_ticket = coordinator.acquire(
            high, "hotfix", priority="high", priority_reason="owner asked"
        )[1]["ticket"]
        normal_ticket = coordinator.acquire(normal, "camera", "op-normal")[1][
            "ticket"
        ]
        with coordinator._condition:
            queued = next(
                ticket
                for ticket in coordinator._queue
                if ticket.ticket_id == normal_ticket
            )
            # The normal claimed the turn (a high could not have been waiting
            # then), and the grant is revoked while the high waits.
            coordinator._queue.remove(queued)
            lease = coordinator._new_lease_locked(
                queued.client,
                queued.purpose,
                source_ticket_id=queued.ticket_id,
                source_operation_id=queued.operation_id,
                priority=queued.priority,
            )
            grant = _GrantInFlight(lease, queued)
            coordinator._grant_inflight = grant
            coordinator._active = lease
            compensated = coordinator._compensate_provisional_grant_locked(
                grant,
                reason="coordination_changed",
                write_revocation=lambda: True,
                requeue_ticket=True,
            )
            self.assertTrue(compensated)
            self.assertEqual(
                [ticket.priority for ticket in coordinator._queue],
                ["high", "normal"],
            )
            self.assertEqual(
                [ticket.ticket_id for ticket in coordinator._queue],
                [high_ticket, normal_ticket],
            )

    def test_a_high_requeued_returns_ahead_of_other_waiting_normals(self) -> None:
        from dayz_mcp.session_coordination import _GrantInFlight

        clock = FakeClock()
        coordinator = _coord(clock, attached=False)
        owner, first, later = (
            _identity("owner"),
            _identity("first"),
            _identity("later"),
        )
        coordinator.acquire(owner, "drive")
        high_ticket = coordinator.acquire(
            first, "hotfix", priority="high", priority_reason="owner asked"
        )[1]["ticket"]
        coordinator.acquire(later, "camera")
        with coordinator._condition:
            queued = next(
                ticket
                for ticket in coordinator._queue
                if ticket.ticket_id == high_ticket
            )
            coordinator._queue.remove(queued)
            lease = coordinator._new_lease_locked(
                queued.client,
                queued.purpose,
                source_ticket_id=queued.ticket_id,
                priority=queued.priority,
            )
            grant = _GrantInFlight(lease, queued)
            coordinator._grant_inflight = grant
            coordinator._active = lease
            self.assertTrue(
                coordinator._compensate_provisional_grant_locked(
                    grant,
                    reason="coordination_changed",
                    write_revocation=lambda: True,
                    requeue_ticket=True,
                )
            )
            self.assertEqual(
                [ticket.priority for ticket in coordinator._queue],
                ["high", "normal"],
            )
            self.assertIs(coordinator._queue[0], queued)


class SnapshotPriorityTests(unittest.TestCase):
    def test_priority_and_order_survive_the_durable_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            harness = _WalHarness(Path(root))
            coordinator = harness.build()
            owner = _identity("owner")
            token = coordinator.acquire(owner, "drive")[1]["lease_token"]
            high = coordinator.acquire(
                _identity("h"), "high", priority="high", priority_reason="hotfix"
            )[1]["ticket"]
            normal = coordinator.acquire(_identity("n"), "normal")[1]["ticket"]

            # The release persists a terminal snapshot: the queue, with the
            # priority of each ticket, goes to disk as it stands.
            self.assertEqual(coordinator.release(owner, token)[0], 200)
            with coordinator._condition:
                self.assertTrue(
                    coordinator._condition.wait_for(
                        lambda: coordinator._wal_marker is None, timeout=1.0
                    )
                )

            durable = harness.durable_snapshot()
            self.assertEqual(
                [item["ticket"] for item in durable["queue"]], [high, normal]
            )
            # Only a high turn is written: a normal one leaves the ticket
            # exactly as origin/main writes it.
            self.assertEqual(
                [item.get("priority", "normal") for item in durable["queue"]],
                ["high", "normal"],
            )
            self.assertEqual(durable["queue"][0]["priority"], "high")
            self.assertNotIn("priority", durable["queue"][1])

            # A fresh reader: the startup recovery accepts it and keeps the order.
            recovered = recover_coordination_startup(
                harness.paths, harness.store, "generation-b"
            )
            self.assertEqual(recovered.snapshot_status, "valid")
            self.assertIsNone(recovered.audit_fault)
            self.assertEqual(
                [item["ticket"] for item in recovered.snapshot["queue"]],
                [high, normal],
            )
            self.assertEqual(
                [
                    item.get("priority", "normal")
                    for item in recovered.snapshot["queue"]
                ],
                ["high", "normal"],
            )

    def test_a_snapshot_from_an_older_build_reads_its_tickets_as_normal(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            paths = RuntimePaths(
                root=Path(root),
                audit_dir=Path(root) / "audit",
                coordination_path=Path(root) / "coordination.json",
                runs_path=Path(root) / "runs.json",
            )
            paths.audit_dir.mkdir(exist_ok=True)
            old_ticket = {
                "ticket": "id-1",
                "session": "session-old",
                "created_at_monotonic": 1.0,
                "touched_at_monotonic": 1.0,
            }
            paths.coordination_path.write_text(
                json.dumps(
                    {
                        "daemon_generation": "generation-a",
                        "revision": 3,
                        "captured_at_monotonic": 2.0,
                        "active": None,
                        "releasing": None,
                        "granting": None,
                        "handoff_pending": False,
                        "audit_fault": None,
                        "queue": [old_ticket],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            store = CoordinationFaultStore(paths)
            recovered = recover_coordination_startup(paths, store, "generation-a")
            self.assertEqual(recovered.snapshot_status, "valid")
            self.assertEqual(recovered.snapshot["queue"], [old_ticket])

            # A normal turn adds no key: the ticket goes to disk exactly as the
            # previous build writes it (fb-a2fc R2).
            persisted = _coordination_payload(
                {
                    "revision": 4,
                    "queue": [old_ticket],
                },
                "generation-a",
            )
            self.assertEqual(persisted["queue"], [old_ticket])


class _BoxQueueCase(unittest.TestCase):
    """A shared ``box-queue.json`` on a temporary ``DAYZ_MCP_SHARED_ROOT``."""

    def setUp(self) -> None:
        import os

        self._saved = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "shared"
        self.root.mkdir()
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.root)

    def tearDown(self) -> None:
        import os

        if self._saved is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved
        self._tmp.cleanup()

    def _entry(self, **extra: object) -> dict:
        entry = {
            "ticket": "t-1",
            "kind": "mcp",
            "instance": "i",
            "holder": "h",
            "purpose": "p",
            "session_id": "s-1",
            "owner_pid": 1,
            "owner_created": "T",
            "state": "waiting",
            "run_id": None,
            "created_at": 0.0,
            "touched_at": 0.0,
            "claimed_at": None,
            "ttl_s": 120.0,
        }
        entry.update(extra)
        return entry

    def _write(self, entries: list[dict]) -> None:
        shared_box_queue._write(
            self.root / "box-queue.json", {"version": 1, "entries": entries}
        )

    def _read(self) -> list[dict]:
        return shared_box_queue.parse_document(
            (self.root / "box-queue.json").read_text(encoding="utf-8")
        )["entries"]

    def _priority_path(self) -> Path:
        return self.root / shared_box_queue.PRIORITY_DOCUMENT_NAME

    def _write_priority(self, tickets: object) -> None:
        self._priority_path().write_text(
            json.dumps({"format_version": 1, "high": tickets}), encoding="utf-8"
        )

    def _high_tickets(self) -> list[str]:
        return sorted(
            shared_box_queue.parse_priority_document(
                self._priority_path().read_text(encoding="utf-8")
            )
        )

    def _join(self, ticket: str, purpose: str, now: float, priority: str = "normal") -> None:
        shared_box_queue.touch(
            now=now,
            session_id=f"s-{ticket}",
            holder="h",
            purpose=purpose,
            instance="i",
            ticket=None,
            new_ticket=ticket,
            done=False,
            claim=False,
            priority=priority,
            root=self.root,
            snapshot_fn=lambda _pid: {"creation_time_utc": "T"},
        )

    def _levels(self) -> list[tuple[str, str]]:
        view = shared_box_queue.read_view(
            now=10.0,
            session_id="nobody",
            root=self.root,
            snapshot_fn=lambda _pid: {"creation_time_utc": "T"},
        )
        self.assertFalse(view.get("unreadable"))
        return [(row["purpose"], row["priority"]) for row in view["queue"]]


class BoxQueuePriorityTests(_BoxQueueCase):
    """The FIFO dayz_test_run joins: the shared box-queue document."""

    def test_a_document_from_an_older_build_still_reads(self) -> None:
        self._write([self._entry()])
        self.assertEqual([item["ticket"] for item in self._read()], ["t-1"])

    def test_high_joins_behind_the_last_high_and_before_the_first_normal(self) -> None:
        self._write([self._entry(ticket="n1", purpose="p-n1")])
        self._join("h1", "p-h1", 1.0, "high")
        self._join("n2", "p-n2", 2.0)
        self._join("h2", "p-h2", 3.0, "high")
        self.assertEqual(
            [item["ticket"] for item in self._read()], ["h1", "h2", "n1", "n2"]
        )
        self.assertEqual(
            self._levels(),
            [
                ("p-h1", "high"),
                ("p-h2", "high"),
                ("p-n1", "normal"),
                ("p-n2", "normal"),
            ],
        )
        # The turn levels live outside the shared queue document.
        for item in self._read():
            self.assertNotIn("priority", item)

    def test_a_claimed_head_is_never_preempted(self) -> None:
        self._write([self._entry(ticket="head", state="claimed", claimed_at=0.0, ttl_s=600.0)])
        self._join("h1", "p-h1", 1.0, "high")
        entries = self._read()
        self.assertEqual([item["ticket"] for item in entries], ["head", "h1"])
        self.assertEqual(entries[0]["state"], "claimed")


class PriorityDocumentTests(_BoxQueueCase):
    """The sibling document can be missing or broken: it never blocks the box."""

    def test_a_missing_priority_document_leaves_every_turn_normal(self) -> None:
        self._write(
            [
                self._entry(ticket="n1", purpose="p-n1"),
                self._entry(ticket="n2", purpose="p-n2", session_id="s-2"),
            ]
        )
        self.assertFalse(self._priority_path().exists())
        self.assertEqual(
            self._levels(), [("p-n1", "normal"), ("p-n2", "normal")]
        )

    def test_a_broken_priority_document_is_ignored(self) -> None:
        self._write([self._entry(ticket="n1", purpose="p-n1")])
        for broken in ("{not json", "", "[]", "null", '{"format_version": 1}'):
            with self.subTest(document=broken):
                self._priority_path().write_text(broken, encoding="utf-8")
                view = shared_box_queue.read_view(
                    now=10.0,
                    session_id="nobody",
                    root=self.root,
                    snapshot_fn=lambda _pid: {"creation_time_utc": "T"},
                )
                self.assertFalse(view.get("unreadable"))
                self.assertEqual(
                    [(row["purpose"], row["priority"]) for row in view["queue"]],
                    [("p-n1", "normal")],
                )
        # The queue is still served: the broken sibling is not a gate.
        self._join("n2", "p-n2", 5.0)
        self.assertEqual(
            [item["ticket"] for item in self._read()], ["n1", "n2"]
        )
        self.assertEqual(
            [(row["purpose"], row["priority"]) for row in self._queue_rows()],
            [("p-n1", "normal"), ("p-n2", "normal")],
        )

    def test_a_strange_priority_shape_is_ignored(self) -> None:
        self._write([self._entry(ticket="t-1", purpose="p-1")])
        for high in (
            3,
            "t-1",
            {"t-1": "high"},
            ["t-1", 7],
            [""],
            {"t-1": {"reason": "x"}, "": {}},
        ):
            with self.subTest(high=high):
                self._write_priority(high)
                self.assertEqual(self._levels(), [("p-1", "normal")])
                self.assertFalse(
                    shared_box_queue.read_view(
                        now=10.0,
                        session_id="nobody",
                        root=self.root,
                        snapshot_fn=lambda _pid: {"creation_time_utc": "T"},
                    ).get("unreadable")
                )

    def test_an_orphan_ticket_is_pruned_alone_and_the_rest_keep_their_level(self) -> None:
        self._write(
            [
                self._entry(ticket="h1", purpose="p-h1"),
                self._entry(ticket="n1", purpose="p-n1", session_id="s-2"),
            ]
        )
        self._write_priority(["ghost", "h1"])
        # The document names a ticket the queue no longer has: that ticket is
        # dropped alone, and the ones still waiting keep their turn.
        self.assertEqual(
            self._levels(), [("p-h1", "high"), ("p-n1", "normal")]
        )
        self._join("h2", "p-h2", 5.0, "high")
        # The next write prunes the ghost and keeps the live one.
        self.assertEqual(self._high_tickets(), ["h1", "h2"])
        self.assertEqual(
            [(row["purpose"], row["priority"]) for row in self._queue_rows()],
            [("p-h1", "high"), ("p-h2", "high"), ("p-n1", "normal")],
        )

    def test_a_boolean_format_version_is_not_a_version(self) -> None:
        # ``True == 1`` in Python: the version is demanded as an int, not as
        # something that compares equal to one.
        for document in (
            '{"format_version": true, "high": ["t1"]}',
            '{"format_version": 1.0, "high": ["t1"]}',
            '{"format_version": "1", "high": ["t1"]}',
        ):
            with self.subTest(document=document):
                self.assertEqual(
                    shared_box_queue.parse_priority_document(document), frozenset()
                )
        self.assertEqual(
            shared_box_queue.parse_priority_document(
                '{"format_version": 1, "high": ["t1"]}'
            ),
            frozenset({"t1"}),
        )

    def _queue_rows(self) -> list[dict]:
        return shared_box_queue.read_view(
            now=10.0,
            session_id="nobody",
            root=self.root,
            snapshot_fn=lambda _pid: {"creation_time_utc": "T"},
        )["queue"]


class PriorityPurgeTests(_BoxQueueCase):
    """P1-3: the TTL/dead-PID purge demotes only the entries it removed."""

    def test_purging_one_high_keeps_the_other_highs_level_and_their_fifo(self) -> None:
        snap = lambda _pid: {"creation_time_utc": "T"}
        self._join("N1", "p-N1", 0.0, "normal")
        self._join("H1", "p-H1", 1.0, "high")
        self._join("H2", "p-H2", 50.0, "high")
        # Refresh N1 so that, at t=130, only H1 has reached the waiting TTL.
        shared_box_queue.touch(
            now=100.0,
            session_id="s-N1",
            holder="h",
            purpose="p-N1",
            instance="i",
            ticket="N1",
            new_ticket=None,
            done=False,
            claim=False,
            root=self.root,
            snapshot_fn=snap,
        )
        before = shared_box_queue.read_view(
            now=100.0, session_id="nobody", root=self.root, snapshot_fn=snap
        )
        self.assertEqual(
            [(row["purpose"], row["priority"]) for row in before["queue"]],
            [("p-H1", "high"), ("p-H2", "high"), ("p-N1", "normal")],
        )

        after_purge = shared_box_queue.read_view(
            now=130.0, session_id="nobody", root=self.root, snapshot_fn=snap
        )
        self.assertEqual(
            [(row["purpose"], row["priority"]) for row in after_purge["queue"]],
            [("p-H2", "high"), ("p-N1", "normal")],
        )
        self.assertFalse(after_purge.get("unreadable"))

        # The high that is still waiting keeps its turn: a later high joins
        # BEHIND it, never ahead.
        self._join("H3", "p-H3", 131.0, "high")
        self.assertEqual(
            [entry["ticket"] for entry in self._read()], ["H2", "H3", "N1"]
        )
        self.assertEqual(self._high_tickets(), ["H2", "H3"])


class PrioritySiblingFailureTests(_BoxQueueCase):
    """P1-4: an unwritable sibling is a lost level, never a lost queue."""

    _SNAPSHOT = staticmethod(
        lambda _pid: {"creation_time_utc": "T", "identity_complete": True}
    )

    def test_a_directory_sibling_does_not_fail_a_high_claim(self) -> None:
        self._priority_path().mkdir()
        with self.assertLogs("dayz_mcp.shared_box_queue", level="WARNING"):
            result = shared_box_queue.touch(
                now=10.0,
                session_id="s-H1",
                holder="h",
                purpose="p-H1",
                instance="i",
                ticket=None,
                new_ticket="H1",
                done=False,
                claim=True,
                priority="high",
                root=self.root,
                snapshot_fn=self._SNAPSHOT,
            )
        self.assertEqual(result["response"]["box_ticket"], "H1")
        self.assertTrue(result["response"]["box_claimed"])
        self.assertEqual(
            [(entry["ticket"], entry["state"]) for entry in self._read()],
            [("H1", "claimed")],
        )

    @slow_test
    def test_a_read_only_sibling_does_not_fail_a_normal_bind_or_reset(self) -> None:
        self._write_priority(["ghost"])
        path = self._priority_path()
        os.chmod(path, stat.S_IREAD)
        try:
            try:
                with open(path, "ab"):
                    pass
            except OSError:
                pass
            else:
                self.skipTest("this filesystem does not deny writes to a read-only file")

            with self.assertLogs("dayz_mcp.shared_box_queue", level="WARNING"):
                reason = shared_box_queue.bind_run(
                    "s-normal",
                    None,
                    "run-1",
                    now=10.0,
                    snapshot_fn=self._SNAPSHOT,
                    root=self.root,
                    mint_if_empty=True,
                )
            self.assertIsNone(reason)
            self.assertEqual(
                [
                    (entry["ticket"], entry["state"], entry["run_id"])
                    for entry in self._read()
                ],
                [("bound:run-1", "claimed", "run-1")],
            )
            # The recovery of an unreadable queue neither raises nor loses
            # the empty queue to the sibling.
            shared_box_queue.reset_empty("operator_fix", root=self.root)
            self.assertEqual(self._read(), [])
            self.assertTrue((self.root / "box-queue-reset.json").is_file())
        finally:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


class CrossVersionBoxDocumentTests(_BoxQueueCase):
    """A document written here is read by the previous build, in its order."""

    @slow_test
    def test_the_previous_build_parses_the_document_and_sees_the_queue_order(self) -> None:
        old = _main_box_module()
        self._write([self._entry(ticket="n1", purpose="p-n1")])
        self._join("h1", "p-h1", 1.0, "high")
        self._join("n2", "p-n2", 2.0)
        self._join("h2", "p-h2", 3.0, "high")

        text = (self.root / "box-queue.json").read_text(encoding="utf-8")
        document = old.parse_document(text)
        self.assertIsNotNone(
            document, "the previous build must read the document, not occupy the box"
        )
        self.assertEqual(
            [item["ticket"] for item in document["entries"]],
            ["h1", "h2", "n1", "n2"],
        )
        for item in document["entries"]:
            self.assertEqual(set(item), old._ENTRY_KEYS)

    def test_the_previous_build_still_writes_and_the_new_one_reads_it(self) -> None:
        old = _main_box_module()
        entries = [self._entry(ticket="n1", purpose="p-n1")]
        old._write(
            self.root / "box-queue.json", {"version": 1, "entries": entries}
        )
        # A high written by this branch over a document written by the old one.
        self._join("h1", "p-h1", 1.0, "high")
        document = old.parse_document(
            (self.root / "box-queue.json").read_text(encoding="utf-8")
        )
        self.assertIsNotNone(document)
        self.assertEqual(
            [item["ticket"] for item in document["entries"]], ["h1", "n1"]
        )
        self.assertEqual(self._high_tickets(), ["h1"])


class RollbackCoordinatorTests(unittest.TestCase):
    """What a previous build does with the files this branch leaves behind.

    Both modules come from ``origin/main``, loaded apart from this branch's,
    on the same temporary runtime directory the branch just wrote.
    """

    def _main_paths(self, main, root: Path):
        return main.RuntimePaths(
            root=root,
            audit_dir=root / "audit",
            coordination_path=root / "coordination.json",
            runs_path=root / "runs.json",
        )

    def _frozen_marker(self, priority: str) -> tuple[Path, dict]:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        harness = _WalHarness(Path(folder.name), freeze_wal=True)
        # release() clamps the audit wait to cleanup_timeout_s too.
        coordinator = harness.build(cleanup_timeout_s=HANG_GUARD_S)
        owner = _identity("owner")
        token = coordinator.acquire(owner, "drive")[1]["lease_token"]
        reason = "owner asked" if priority == "high" else None
        ticket = coordinator.acquire(
            _identity("h"), "turn", priority=priority, priority_reason=reason
        )[1]["ticket"]
        # The grant of the queued turn arms the WAL marker with its ticket;
        # that clear is the one the dead process never made.
        harness.freeze_ticket = ticket
        # What the test reads is the marker the frozen clear leaves, not how
        # long release() waits (RELEASE_AUDIT_TIMEOUT_S, 50 ms) for its audit
        # thread: widen it so the worker's own end decides, not the scheduler.
        with patch.object(
            coordination_module, "RELEASE_AUDIT_TIMEOUT_S", HANG_GUARD_S
        ):
            self.assertEqual(coordinator.release(owner, token)[0], 200)
        # The audit thread writes the snapshot into the folder this test later
        # removes: wait for its end before anything else reads or deletes.
        with coordinator._condition:
            self.assertTrue(
                coordinator._condition.wait_for(
                    lambda: coordinator._release_audit_worker_active == 0
                    and not coordinator._handoff_pending,
                    timeout=HANG_GUARD_S,
                ),
                "release audit worker did not end",
            )
        status, payload = coordinator.wait(_identity("h"), ticket, 0.0)
        self.assertEqual((status, payload.get("status")), (200, "active"))
        marker_path = harness.paths.coordination_fault_path
        self.assertTrue(marker_path.is_file(), "the WAL marker must stay on disk")
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        self.assertEqual(marker["ticket_id"], ticket)
        return marker_path, marker

    def test_a_normal_marker_is_the_previous_build_marker(self) -> None:
        marker_path, marker = self._frozen_marker("normal")
        self.assertNotIn("ticket_priority", marker)
        main = _main_runtime_module()
        self.assertEqual(set(marker), main._FAULT_KEYS)
        self.assertEqual(main.CoordinationFaultStore.validate(marker), marker)
        # A whole startup with main's modules: the marker loads, no fault.
        store = main.CoordinationFaultStore(self._main_paths(main, marker_path.parent))
        recovered = main.recover_coordination_startup(
            self._main_paths(main, marker_path.parent), store, "generation-a"
        )
        self.assertIsNone(recovered.audit_fault)
        self.assertEqual(recovered.snapshot_status, "valid")

    @slow_test
    def test_a_high_marker_is_refused_by_the_previous_build(self) -> None:
        marker_path, marker = self._frozen_marker("high")
        self.assertEqual(marker["ticket_priority"], "high")
        main = _main_runtime_module()
        with self.assertRaises(ValueError):
            main.CoordinationFaultStore.validate(marker)
        # The previous build stops on the marker instead of serving the box:
        # a fault, not a silent hand-off of the claim.
        store = main.CoordinationFaultStore(self._main_paths(main, marker_path.parent))
        recovered = main.recover_coordination_startup(
            self._main_paths(main, marker_path.parent), store, "generation-a"
        )
        self.assertIsNotNone(recovered.audit_fault)
        self.assertEqual(recovered.audit_fault["failure"], "fault_store_unreadable")
        self.assertTrue(marker_path.is_file(), "main leaves the marker untouched")

    def test_a_normal_snapshot_is_read_by_the_previous_build(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            harness = _WalHarness(Path(root))
            coordinator = harness.build(cleanup_timeout_s=HANG_GUARD_S)
            owner = _identity("owner")
            token = coordinator.acquire(owner, "drive")[1]["lease_token"]
            high = coordinator.acquire(
                _identity("h"), "high", priority="high", priority_reason="hotfix"
            )[1]["ticket"]
            normal = coordinator.acquire(_identity("n"), "normal")[1]["ticket"]
            with patch.object(
                coordination_module, "RELEASE_AUDIT_TIMEOUT_S", HANG_GUARD_S
            ):
                self.assertEqual(coordinator.release(owner, token)[0], 200)
            with coordinator._condition:
                self.assertTrue(
                    coordinator._condition.wait_for(
                        lambda: coordinator._wal_marker is None
                        and coordinator._release_audit_worker_active == 0
                        and not coordinator._handoff_pending,
                        timeout=HANG_GUARD_S,
                    ),
                    "the release audit worker did not end",
                )

            main = _main_runtime_module()
            paths = self._main_paths(main, Path(root))
            store = main.CoordinationFaultStore(paths)
            recovered = main.recover_coordination_startup(
                paths, store, "generation-b"
            )
            self.assertIsNone(recovered.audit_fault)
            self.assertEqual(recovered.snapshot_status, "valid")
            self.assertEqual(
                [item["ticket"] for item in recovered.snapshot["queue"]],
                [high, normal],
            )
            self.assertNotIn("priority", recovered.snapshot["queue"][1])


class _StatusState:
    """The daemon state the status handler reads, reduced to what it touches."""

    def __init__(self, coordinator: SessionCoordinator) -> None:
        self.coordination = coordinator
        self.coordination_store = None
        self.daemon_generation = "gen-test"
        self.lifecycle = None
        self.retail_probe = None

    def pending_for_owner(self, _session_id: str) -> list:
        return []

    def _pending_profile_test_remains(self) -> bool:
        return False


def _invoke_status(
    handler_cls, state: object, body: dict
) -> tuple[int | None, dict | None]:
    raw = json.dumps(body).encode("utf-8")
    responses: list[tuple[int, dict]] = []
    handler = handler_cls.__new__(handler_cls)
    handler.server = SimpleNamespace(state=state)
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = io.BytesIO(raw)
    handler._json = lambda status, payload: responses.append((status, payload))
    handler._log = lambda _message: None
    handler._handle_session("status")
    return responses[0] if responses else (None, None)


class HttpBoxPriorityTests(unittest.TestCase):
    """P2-1/P2-2: ``/session/status`` validates ``box_priority`` and audits it."""

    def setUp(self) -> None:
        self._saved = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "shared"
        self.root.mkdir()
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.root)
        self.coordinator, self.audit = _audited_coord(FakeClock())
        self.coordinator._box_io_root = lambda: self.root
        self.state = _StatusState(self.coordinator)
        self._patches = [
            patch.object(
                shared_box_queue,
                "default_snapshot",
                lambda _pid: {"creation_time_utc": "T1", "identity_complete": True},
            ),
            patch.object(loopback, "_box_payload", lambda _state, _sid: {"occupied": False}),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        if self._saved is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved
        self._tmp.cleanup()

    def _status(self, name: str, **body: object) -> tuple[int | None, dict | None]:
        identity = _identity(name).to_payload()
        return _invoke_status(
            loopback.Handler, self.state, {"identity": identity, **body}
        )

    def test_an_unhashable_or_invalid_box_priority_is_bad_args(self) -> None:
        for value in (["high"], {"level": "high"}, "HIGH", "urgent", "", 1, True, None):
            with self.subTest(box_priority=value):
                status, payload = self._status(
                    f"bad-{value!r}", box_wait=True, box_priority=value
                )
                self.assertEqual(
                    (status, (payload or {}).get("error")), (400, "bad_args")
                )
                self.assertEqual(
                    shared_box_queue.read_view(
                        now=1.0, session_id="nobody", root=self.root
                    )["queue"],
                    [],
                    "an invalid request must not take a queue slot",
                )

    def test_a_high_join_needs_its_reason_and_writes_it_to_the_turn_audit(self) -> None:
        status, payload = self._status("no-reason", box_wait=True, box_priority="high")
        self.assertEqual((status, (payload or {}).get("error")), (400, "bad_args"))
        self.assertFalse(
            [e for e in self.audit.events if e.get("event") == "box_priority_turn"]
        )

        status, payload = self._status(
            "high",
            box_wait=True,
            box_priority="high",
            box_priority_reason="prod incident",
        )
        self.assertEqual(status, 200)
        self.assertTrue((payload or {}).get("box_ticket"))
        self.assertEqual((payload or {}).get("box_position"), 1)
        turns = [
            event
            for event in self.audit.events
            if event.get("event") == "box_priority_turn"
        ]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].get("priority_reason"), "prod incident")
        self.assertEqual(turns[0].get("priority"), "high")
        self.assertEqual(turns[0].get("ticket"), (payload or {}).get("box_ticket"))


class BoxTurnPriorityReasonTests(unittest.TestCase):
    """P2-2: ``dayz_test_run``'s reason reaches the box turn and its audit."""

    def test_the_reason_is_carried_by_every_step_of_the_box_wait(self) -> None:
        import asyncio

        from dayz_mcp import server as server_module

        for owner in (
            server_module.execute_wait_for_box,
            server_module.ClientRuntime.session_box_status,
            SessionCoordinator.box_wait_touch,
        ):
            self.assertIn(
                "priority_reason",
                inspect.signature(owner).parameters,
                f"{owner!r} drops the reason",
            )

        captured: dict[str, object] = {}

        class FakeControl:
            async def _session_call(self, path: str, payload: dict) -> dict:
                captured["path"] = path
                captured.update(payload)
                return {}

        async def spawn(fn, *args, **kwargs):
            return await fn(*args, **kwargs)

        fake_runtime = SimpleNamespace(
            _control=FakeControl(),
            _box_join_lock=asyncio.Lock(),
            _box_places=set(),
            _control_with_lazy_spawn=spawn,
        )

        asyncio.run(
            server_module.ClientRuntime.session_box_status(
                fake_runtime,  # type: ignore[invalid-argument-type]
                wait=True,
                priority="high",
                priority_reason="prod incident",
            )
        )
        self.assertEqual(captured.get("box_priority"), "high")
        self.assertEqual(captured.get("box_priority_reason"), "prod incident")

        # A normal join names neither key: the wire stays what it was.
        captured.clear()
        asyncio.run(
            server_module.ClientRuntime.session_box_status(
                fake_runtime, wait=True, priority="normal"  # type: ignore[invalid-argument-type]
            )
        )
        self.assertNotIn("box_priority", captured)
        self.assertNotIn("box_priority_reason", captured)


class PriorityArgMessageTests(unittest.TestCase):
    """P3-3: the message names the reason; an explicit null is not a level."""

    def test_a_long_reason_names_the_reason_not_the_level(self) -> None:
        from dayz_mcp import server as server_module

        with self.assertRaises(Exception) as caught:
            server_module._parse_ticket_priority("high", "x" * 201)
        message = str(caught.exception)
        self.assertIn("priority_reason", message)
        self.assertIn("200", message)
        self.assertNotIn("must be 'normal' or 'high'", message)
        with self.assertRaises(Exception):
            server_module._parse_ticket_priority("high", 7)

    def test_an_explicit_null_priority_is_bad_args(self) -> None:
        coordinator, _audit = _audited_coord(FakeClock())
        status, payload = coordinator.acquire(_identity("p"), "x", priority=None)
        self.assertEqual((status, payload.get("error")), (400, "bad_args"))
        status, payload = coordinator.enqueue(
            _identity("p2"), "x", "op-p2", priority=None
        )
        self.assertEqual((status, payload.get("error")), (400, "bad_args"))


class ToolArgsTests(unittest.TestCase):
    @slow_test
    def test_the_tools_refuse_a_priority_request_locally(self) -> None:
        from dayz_mcp.server import ServerConfig, build_app
        from tests.client_helpers import _fixture_client_runtime

        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            log_sink=lambda _message: None,
        )
        runtime = _fixture_client_runtime(config)
        from dayz_mcp import server as server_module

        with patch.object(server_module, "ClientRuntime", return_value=runtime):
            app, _built = build_app(config)
        runtime._call = lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("unexpected HTTP")
        )
        cases = (
            ("session_acquire_wait", {"purpose": "x", "priority": "urgent"}),
            (
                "session_acquire_wait",
                {"purpose": "x", "priority": "high"},
            ),
            ("session_ticket", {"op": "open", "purpose": "x", "priority": "loud"}),
            (
                "session_ticket",
                {"op": "open", "purpose": "x", "priority": "high"},
            ),
            (
                "dayz_test_run",
                {"project": "P", "mode": "client", "priority": "urgent"},
            ),
        )

        async def call_all() -> None:
            for tool_name, arguments in cases:
                with self.subTest(tool=tool_name, arguments=arguments):
                    with self.assertRaises(Exception) as err:
                        await app.call_tool(tool_name, arguments)
                    self.assertIn("bad_args", str(err.exception))

        import asyncio

        asyncio.run(call_all())


if __name__ == "__main__":
    unittest.main()
