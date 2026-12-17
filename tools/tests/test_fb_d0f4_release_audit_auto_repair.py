"""d0f4: a release audit_fault is repaired unattended when only audit is lost.

The release path confirms the lease, snapshot and run release before writing
its terminal audit. When that audit write fails, the durable fault is a release
fault with ``failure=audit_failed``; the daemon may repair it by itself as
long as no lease is active, no registered run still has an owner and the box
carries at most the ownerless RUNNING_IDLE run the release left behind.

All cases use the existing fakes: real stores in a temporary directory, a
fake audit writer that fails once and then writes again, and fake lifecycle
probes. No DayZ, daemon, network or disk filling.
"""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[1]
for _path in (_TOOLS_DIR, _TOOLS_DIR.parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from dayz_mcp import coordination_auto_repair, loopback, server
from dayz_mcp.process_lifecycle import RunRecord
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    CoordinationSnapshotStore,
    RuntimePaths,
    recover_coordination_startup,
)
from dayz_mcp.session_coordination import (
    ClientIdentity,
    SESSION_TTL_S,
    SessionCoordinator,
    _Lease,
)
from tests.process_lifecycle_helpers import process
from tests.test_fb_d364_b01b_fault_repair import (
    ARMED_AT,
    ELIGIBLE_AT,
    MARGIN_S,
    DaemonFixture,
    FakeAuditWriter,
    FakeLifecycle,
    _empty_box,
)

RELEASE_FAULT_ID = "fault-release-1"


def _identity(name: str) -> ClientIdentity:
    return ClientIdentity(
        "codex",
        100 + len(name),
        10,
        "2026-07-14T20:00:00Z",
        f"session-{name}",
        name,
    )


def _paths(root: Path) -> RuntimePaths:
    return RuntimePaths(
        root=root,
        audit_dir=root / "audit",
        coordination_path=root / "coordination.json",
        runs_path=root / "runs.json",
    )


def _release_marker(
    *,
    fault_id: str = RELEASE_FAULT_ID,
    operation: str = "release",
    state: str = "fault",
    armed_at: str = ARMED_AT,
    lease_id: str = "lease-1",
    session: str = "session-a",
    failure: str = "audit_failed",
    reason: str = "owner_release",
) -> dict[str, object]:
    return {
        "format_version": 1,
        "fault_id": fault_id,
        "daemon_generation": "gen-a",
        "state": state,
        "operation": operation,
        "phase": "repairing" if state == "repairing" else failure,
        "lease_id": lease_id,
        "ticket_id": None,
        "client": {
            "platform": "codex",
            "session": session,
            "started_at_utc": "2026-07-14T20:00:00Z",
            "task_label": "a",
        },
        "reason": reason,
        "armed_at_utc": armed_at,
        "failure": failure,
        "expected_snapshot_revision": 1,
        "repair_phase": "none",
    }


class ReleaseAuditFixture:
    """Live coordinator whose terminal release audit fails once, then recovers."""

    def __init__(self, root: Path) -> None:
        self.paths = _paths(root)
        self.paths.audit_dir.mkdir(parents=True, exist_ok=True)
        self.store = CoordinationFaultStore(self.paths)
        self.snapshots = CoordinationSnapshotStore(self.paths, "gen-a")
        self.events: list[dict[str, object]] = []
        self.fail_events: set[str] = set()
        lease_ids = iter(("lease-1", "lease-2", "lease-3", "lease-4"))
        fault_ids = itertools.chain(
            ("fault-grant", "fault-release"),
            (f"fault-extra-{index}" for index in itertools.count(1)),
        )
        self.coordinator: SessionCoordinator

        def audit(event: dict[str, object]) -> bool:
            if event.get("event") in self.fail_events:
                self.fail_events.discard(str(event.get("event")))
                return False
            self.events.append(dict(event))
            return True

        self.coordinator = SessionCoordinator(
            token_fn=lambda: "secret-token",
            id_fn=lambda: next(lease_ids),
            fault_id_fn=lambda: next(fault_ids),
            daemon_generation="gen-a",
            utc_now_fn=lambda: ARMED_AT,
            audit=audit,
            cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
            attached_run_probe=lambda _s, _l: False,
            fault_arm=self.store.arm,
            fault_transition=self.store.transition,
            fault_clear=self.store.clear,
            persist_snapshot=self.snapshots.write_coordination,
        )
        self.coordinator._box_root = self.paths.root / "box"  # type: ignore[attr-defined]
        self.lifecycle = FakeLifecycle(_empty_box())
        self.writer = FakeAuditWriter()
        self.state = loopback.ServerState("key")
        self.state.coordination = self.coordinator
        self.state.coordination_store = self.snapshots
        self.state.coordination_fault_store = self.store
        self.state.audit_writer = self.writer
        self.state.lifecycle = self.lifecycle
        self.state.daemon_generation = "gen-a"

    def latch_release_fault(self, *, wait_for_waiter: bool = False) -> dict[str, object]:
        owner = _identity("a")
        acquired = self.coordinator.acquire(owner, "drive")
        self_check = (acquired[0], acquired[1].get("status"))
        if self_check != (200, "active"):
            raise AssertionError(acquired)
        if wait_for_waiter:
            queued = self.coordinator.acquire(_identity("b"), "fill")
            if (queued[0], queued[1].get("status")) != (202, "queued"):
                raise AssertionError(queued)
        self.fail_events.add("session_release_finished")
        released = self.coordinator.release(owner, acquired[1]["lease_token"])
        if "audit_failed" not in released[1].get("cleanup_degraded", []):
            raise AssertionError(released)
        with self.coordinator._condition:
            if not self.coordinator._condition.wait_for(
                lambda: self.coordinator._audit_fault is not None
                and self.coordinator._release_audit_worker_active == 0,
                timeout=5.0,
            ):
                raise AssertionError("release audit fault did not latch")
        marker = self.store.load_with_sha()[0]
        if not isinstance(marker, dict) or marker.get("operation") != "release":
            raise AssertionError(marker)
        return marker

    def verdict(self, now_utc: str = ELIGIBLE_AT) -> dict[str, object]:
        return coordination_auto_repair.auto_repair_verdict(
            self.state, now_utc=now_utc
        )

    def repair(self, now_utc: str = ELIGIBLE_AT) -> dict[str, object]:
        return coordination_auto_repair.maybe_repair(self.state, now_utc=now_utc)

    def durable(self) -> dict[str, object]:
        return json.loads(self.paths.coordination_path.read_text(encoding="utf-8"))


class ReleaseAuditAutoRepairTests(unittest.TestCase):
    def test_a_release_audit_failure_is_repaired_unattended_once(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = ReleaseAuditFixture(Path(root))
            marker = fixture.latch_release_fault()

            self.assertEqual(marker["fault_id"], "fault-release")
            self.assertEqual(marker["failure"], "audit_failed")
            self.assertTrue(
                fixture.coordinator.snapshot_payload()["handoff_pending"]
            )
            blocked = fixture.coordinator.acquire(_identity("new"), "drive")
            self.assertEqual(blocked[0], 503)
            self.assertFalse(fixture.coordinator.status(_identity("new"))["claimable"])

            verdict = fixture.verdict()
            self.assertTrue(verdict["eligible"], verdict)
            self.assertEqual(verdict["reason"], "eligible")
            self.assertIn("operation_release", verdict["conditions"])
            self.assertIn("lease_not_active", verdict["conditions"])
            self.assertIn("no_owned_run", verdict["conditions"])
            self.assertIn("box_release_safe", verdict["conditions"])

            result = fixture.repair()
            self.assertTrue(result["repaired"], result)
            self.assertEqual(result["reason"], "repaired")
            self.assertEqual(fixture.store.load_with_sha(), (None, None))

            status = fixture.coordinator.status(_identity("new"))
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertFalse(
                fixture.coordinator.snapshot_payload()["handoff_pending"]
            )
            persisted = fixture.durable()
            self.assertIsNone(persisted["audit_fault"])
            self.assertIsNone(persisted["active"])

            # Accounting only: compensation + auto evidence + repaired, once.
            names = fixture.writer.names()
            self.assertEqual(
                names,
                [
                    "session_release_reconciled",
                    "coordination_audit_auto_repair",
                    "coordination_audit_repaired",
                ],
            )
            event_ids = [str(item["event_id"]) for item in fixture.writer.events]
            self.assertEqual(len(event_ids), len(set(event_ids)))
            auto = fixture.writer.by_name("coordination_audit_auto_repair")[0]
            self.assertEqual(auto["actor"], "auto")
            self.assertEqual(auto["operation"], "release")
            self.assertEqual(auto["fault_id"], "fault-release")
            self.assertIn("operation_release", auto["conditions"])
            self.assertIn("box_release_safe", auto["conditions"])
            reconciled = fixture.writer.by_name("session_release_reconciled")[0]
            self.assertEqual(reconciled["decision"], "reconciled")
            self.assertEqual(reconciled["operation"], "release")
            repaired = fixture.writer.by_name("coordination_audit_repaired")[0]
            self.assertEqual(repaired["decision"], "repaired")
            self.assertEqual(repaired["operation"], "release")
            # Coordinator audit events were not duplicated either.
            self.assertEqual(
                [event["event"] for event in fixture.events].count(
                    "session_release_started"
                ),
                1,
            )
            self.assertEqual(
                [event["event"] for event in fixture.events].count("session_acquire"),
                1,
            )

            # A second tick has nothing to do and writes no audit row again.
            second = fixture.repair()
            self.assertFalse(second["repaired"])
            self.assertEqual(second["reason"], "no_fault")
            self.assertEqual(fixture.writer.names(), names)

            # New grants are unblocked; no lease was needed to repair.
            granted = fixture.coordinator.acquire(_identity("next"), "drive")
            self.assertEqual((granted[0], granted[1].get("status")), (200, "active"))

    def test_release_keeps_the_ownerless_running_idle_run_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = ReleaseAuditFixture(Path(root))
            fixture.latch_release_fault()
            run = RunRecord(
                "run-original",
                None,
                None,
                "RUNNING_IDLE",
                "label",
                "@Mod",
                "profiles",
                "mission",
                [process(801, "server"), process(802, "client")],
                daemon_generation_at_launch="gen-a",
            )
            assert fixture.lifecycle.manifest is not None
            fixture.lifecycle.manifest.runs = [run]
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [
                    {
                        "run_id": "run-original",
                        "state": "RUNNING_IDLE",
                        "owner_session": None,
                    }
                ],
                "foreign": [],
                "scan_known": True,
                "port_scan_known": True,
            }
            before = (
                run.state,
                [record.pid for record in run.processes],
                run.owner_session_id,
                run.owner_lease_id,
            )

            verdict = fixture.verdict()
            self.assertTrue(verdict["eligible"], verdict)
            result = fixture.repair()
            self.assertTrue(result["repaired"], result)

            self.assertEqual(fixture.lifecycle.manifest.runs, [run])
            after = (
                run.state,
                [record.pid for record in run.processes],
                run.owner_session_id,
                run.owner_lease_id,
            )
            self.assertEqual(after, before)
            self.assertEqual(run.state, "RUNNING_IDLE")
            self.assertEqual([record.pid for record in run.processes], [801, 802])
            self.assertIsNone(run.owner_session_id)
            self.assertIsNone(run.owner_lease_id)
            # No lease is granted by the repair itself.
            self.assertIsNone(fixture.coordinator._active)
            self.assertIsNone(fixture.coordinator._grant_inflight)
            self.assertIsNone(
                fixture.coordinator.status(_identity("anyone"))["owner"]
            )
            self.assertEqual(
                [event["event"] for event in fixture.events].count("session_granted"),
                1,
            )

    def test_repair_does_not_grant_a_second_lease_or_change_the_queue(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = ReleaseAuditFixture(Path(root))
            fixture.latch_release_fault(wait_for_waiter=True)
            waiter = _identity("b")
            queue_before = fixture.coordinator.queued_session_ids()
            snapshot_before = fixture.coordinator.snapshot_payload()["queue"]
            grants_before = [
                event
                for event in fixture.events
                if event.get("event") == "session_granted"
            ]
            self.assertEqual(queue_before, (waiter.session_id,))

            result = fixture.repair()
            self.assertTrue(result["repaired"], result)

            self.assertEqual(fixture.coordinator.queued_session_ids(), queue_before)
            self.assertEqual(
                fixture.coordinator.snapshot_payload()["queue"], snapshot_before
            )
            self.assertIsNone(fixture.coordinator._active)
            self.assertIsNone(fixture.coordinator._grant_inflight)
            self.assertEqual(
                fixture.coordinator.status(waiter)["self"]["state"], "queued"
            )
            grants_after = [
                event
                for event in fixture.events
                if event.get("event") == "session_granted"
            ]
            self.assertEqual(len(grants_after), len(grants_before))
            self.assertNotIn(
                "session_granted",
                fixture.writer.names(),
            )

    def test_release_repair_resumes_from_repairing_after_a_writer_failure(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root), marker=_release_marker())
            fixture.writer.fail_on = {f"{RELEASE_FAULT_ID}:repaired"}

            first = fixture.repair()
            self.assertFalse(first.get("repaired", False))
            marker = fixture.store.load_with_sha()[0]
            self.assertIsNotNone(marker)
            self.assertEqual(marker["state"], "repairing")
            self.assertIn(marker["repair_phase"], {"compensation", "repair_event"})
            self.assertFalse(fixture.coordinator.status(_identity("any"))["claimable"])

            second = fixture.repair()
            self.assertTrue(second["repaired"], second)
            self.assertEqual(fixture.store.load_with_sha(), (None, None))
            self.assertEqual(
                len(fixture.writer.by_name("session_release_reconciled")), 1
            )
            self.assertEqual(
                len(fixture.writer.by_name("coordination_audit_auto_repair")), 1
            )
            self.assertEqual(
                len(fixture.writer.by_name("coordination_audit_repaired")), 1
            )
            self.assertTrue(
                fixture.coordinator.status(_identity("any"))["claimable"]
            )

    def test_release_repair_survives_a_daemon_restart(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            live = ReleaseAuditFixture(Path(root))
            marker = live.latch_release_fault()
            self.assertEqual(marker["failure"], "audit_failed")
            self.assertEqual(marker["operation"], "release")

            # Restart on a fresh generation: the snapshot resets and the
            # coordinator is rebuilt from the snapshot plus the WAL marker.
            new_generation = "gen-b"
            snapshots = CoordinationSnapshotStore(live.paths, new_generation)
            snapshots.consume_previous_generation(new_generation)
            recovery = recover_coordination_startup(
                live.paths,
                live.store,
                new_generation,
                utc_now_fn=lambda: ARMED_AT,
            )
            self.assertIsInstance(recovery.audit_fault, dict)
            assert recovery.audit_fault is not None
            self.assertEqual(recovery.audit_fault["fault_id"], "fault-release")

            from dayz_mcp.session_coordination import SessionCoordinator

            coordinator: SessionCoordinator = SessionCoordinator(
                token_fn=lambda: "new-token",
                id_fn=lambda: "lease-new",
                fault_id_fn=lambda: "fault-new",
                daemon_generation=new_generation,
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=live.store.arm,
                fault_transition=live.store.transition,
                fault_clear=live.store.clear,
                persist_snapshot=snapshots.ensure_coordination,
                recovered_audit_fault=recovery.audit_fault,
            )
            coordinator._box_root = live.paths.root / "box"  # type: ignore[attr-defined]
            writer = FakeAuditWriter()
            state = loopback.ServerState("key")
            state.coordination = coordinator
            state.coordination_store = snapshots
            state.coordination_fault_store = live.store
            state.audit_writer = writer
            state.lifecycle = FakeLifecycle(_empty_box())
            state.daemon_generation = new_generation
            self.assertIsNotNone(
                coordinator.status(_identity("after-restart"))["audit_fault"]
            )

            verdict = coordination_auto_repair.auto_repair_verdict(
                state, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(verdict["eligible"], verdict)
            result = coordination_auto_repair.maybe_repair(
                state, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(result["repaired"], result)
            status = coordinator.status(_identity("after-restart"))
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertEqual(live.store.load_with_sha(), (None, None))
            self.assertEqual(
                len(writer.by_name("session_release_reconciled")), 1
            )


class ReleaseAuditBlockerTests(unittest.TestCase):
    """Every release condition alone keeps the human path."""

    def _fixture(self, root: str, **marker_overrides: object) -> DaemonFixture:
        return DaemonFixture(
            Path(root), marker=_release_marker(**marker_overrides)
        )

    def test_an_active_lease_blocks_release_auto_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            with fixture.coordinator._condition:
                fixture.coordinator._active = _Lease(
                    client=_identity("other"),
                    purpose="drive",
                    lease_token="token-other",
                    lease_id="lease-other",
                    granted_at=0.0,
                    expires_at=1e12,
                )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "lease_active")
            self.assertFalse(fixture.repair()["repaired"])
            self.assertEqual(fixture.writer.names(), [])

    def test_pending_commands_block_release_auto_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.state.pending_for_owner = (  # type: ignore[method-assign]
                lambda _session_id: 1
            )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "pending_commands")

    def test_a_registered_run_still_owned_blocks_release_auto_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            assert fixture.lifecycle.manifest is not None
            fixture.lifecycle.manifest.runs = [
                RunRecord(
                    "run-owned",
                    "session-other",
                    "lease-other",
                    "RUNNING",
                    "label",
                    "@Mod",
                    "profiles",
                    "mission",
                    [process(803, "server")],
                    daemon_generation_at_launch="gen-a",
                )
            ]
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "release_run_still_owned")

    def test_the_box_owned_row_also_blocks_release_auto_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [
                    {
                        "run_id": "run-owned",
                        "state": "RUNNING_IDLE",
                        "owner_session": "session-other",
                    }
                ],
                "foreign": [],
                "scan_known": True,
                "port_scan_known": True,
            }
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "release_run_still_owned")

    def test_a_release_failure_other_than_audit_failed_needs_the_operator(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root, failure="release_audit_stalled")
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "release_failure_not_auto")
            self.assertFalse(fixture.repair()["repaired"])
            self.assertEqual(fixture.writer.names(), [])

    def test_a_box_claim_blocks_release_auto_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.claim_box()
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_claimed")

    def test_an_unknown_scan_blocks_release_auto_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [],
                "foreign": [],
                "scan_known": False,
                "port_scan_known": True,
            }
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_unknown")

    def test_a_foreign_or_busy_run_occupying_the_box_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [
                    {
                        "run_id": "run-busy",
                        "state": "RUNNING",
                        "owner_session": None,
                    }
                ],
                "foreign": [],
                "scan_known": True,
                "port_scan_known": True,
            }
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_occupied")

    def test_release_waits_for_the_ttl_plus_margin(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            early = fixture.verdict(now_utc="2026-07-22T00:01:00Z")
            self.assertFalse(early["eligible"])
            self.assertEqual(early["reason"], "ttl_not_elapsed")
            self.assertEqual(
                early["in_s"], int(SESSION_TTL_S + MARGIN_S - 60)
            )
            self.assertTrue(fixture.verdict(now_utc=ELIGIBLE_AT)["eligible"])

    def test_a_synthetic_or_unreal_release_marker_is_not_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(
                root, fault_id="synthetic-release", reason="startup_recovery"
            )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "synthetic_fault")
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root, lease_id="unknown")
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "identity_not_real")
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root, session="daemon")
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "identity_not_real")

    def test_handoff_pending_does_not_block_a_release(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            with fixture.coordinator._condition:
                fixture.coordinator._handoff_pending = True
            verdict = fixture.verdict()
            self.assertTrue(verdict["eligible"], verdict)
            self.assertTrue(fixture.repair()["repaired"])

    def test_a_lagging_snapshot_is_caught_up_before_release_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.coordinator.note_run_reaped("session-other", expire=False)
            self.assertEqual(
                fixture.verdict()["reason"], "snapshot_revision_mismatch"
            )
            self.assertTrue(fixture.repair()["repaired"])
            self.assertEqual(fixture.store.load_with_sha(), (None, None))

    def test_a_snapshot_ahead_of_the_coordinator_is_not_touched(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)
            fixture.snapshots.write_coordination(
                {
                    "revision": 9,
                    "active": None,
                    "releasing": None,
                    "queue": [],
                }
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"])
            self.assertEqual(result["reason"], "snapshot_revision_mismatch")
            self.assertIsNotNone(fixture.store.load_with_sha()[0])

    def test_a_revision_that_moves_before_finalize_aborts_then_retries(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root)

            def bump(event_id: str, _event: dict[str, object]) -> None:
                if event_id == f"{RELEASE_FAULT_ID}:auto":
                    fixture.coordinator._revision += 1  # type: ignore[attr-defined]

            fixture.writer.on_write = bump
            result = fixture.repair()
            self.assertFalse(result["repaired"])
            self.assertEqual(result["reason"], "snapshot_revision_mismatch")
            marker = fixture.store.load_with_sha()[0]
            self.assertIsNotNone(marker)
            self.assertEqual(marker["state"], "fault")
            self.assertFalse(
                fixture.coordinator.status(_identity("any"))["claimable"]
            )

            fixture.writer.on_write = None
            self.assertTrue(fixture.repair()["repaired"])
            self.assertTrue(
                fixture.coordinator.status(_identity("any"))["claimable"]
            )
            self.assertEqual(
                len(fixture.writer.by_name("session_release_reconciled")), 1
            )
            self.assertEqual(
                len(fixture.writer.by_name("coordination_audit_auto_repair")), 1
            )
            self.assertEqual(
                len(fixture.writer.by_name("coordination_audit_repaired")), 1
            )


class ReleaseNextStepTests(unittest.TestCase):
    def test_next_step_explains_release_auto_repair_and_operator_rule(self) -> None:
        eligible = server._audit_fault_next_step(
            {
                "audit_fault": {"fault_id": "fault-release", "operation": "release"},
                "audit_fault_auto_repair": {
                    "eligible": True,
                    "reason": "eligible",
                    "in_s": 0,
                    "fault_id": "fault-release",
                    "conditions": ["operation_release"],
                },
            }
        )
        self.assertIn("operation=release", eligible)
        self.assertIn("next daemon tick", eligible)

        blocked = server._audit_fault_next_step(
            {
                "audit_fault": {"fault_id": "fault-release", "operation": "release"},
                "audit_fault_auto_repair": {
                    "eligible": False,
                    "reason": "release_failure_not_auto",
                    "in_s": None,
                    "fault_id": "fault-release",
                    "conditions": [],
                },
            }
        )
        self.assertIn("operation=release", blocked)
        self.assertIn("reason=release_failure_not_auto", blocked)
        self.assertIn("failure=audit_failed", blocked)
        self.assertIn("admin_cli", blocked)
        self.assertIn("REPAIR fault-release", blocked)


if __name__ == "__main__":
    unittest.main()
