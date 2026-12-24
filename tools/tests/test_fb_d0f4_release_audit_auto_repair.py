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
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
for _path in (_TOOLS_DIR, _TOOLS_DIR.parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from dayz_mcp import coordination_auto_repair, loopback, server
from dayz_mcp import session_coordination as coordination_module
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
from tests.hang_guard_helpers import HANG_GUARD_S
from tests.fault_repair_helpers import (
    ARMED_AT,
    ELIGIBLE_AT,
    FAULT_ID,
    MARGIN_S,
    DaemonFixture,
    FakeAuditWriter,
    FakeLifecycle,
    _empty_box,
    _grant_fault_marker,
)
from tests._tiers import slow_test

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
    failure: str | None = "audit_failed",
    reason: str = "owner_release",
) -> dict[str, object]:
    return {
        "format_version": 1,
        "fault_id": fault_id,
        "daemon_generation": "gen-a",
        "state": state,
        "operation": operation,
        "phase": (
            "repairing"
            if state == "repairing"
            else (failure if failure is not None else "armed")
        ),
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

    def __init__(
        self, root: Path, *, cleanup: Any = None, cleanup_timeout_s: float | None = None
    ) -> None:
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
            cleanup=(
                cleanup
                if cleanup is not None
                else (lambda _s, _l, _r, _v: {"cancelled": 0})
            ),
            # release() clamps the audit wait to cleanup_timeout_s too.
            cleanup_timeout_s=(
                cleanup_timeout_s if cleanup_timeout_s is not None else HANG_GUARD_S
            ),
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
        # What the test asserts is the latched fault, not the 50 ms HTTP wait
        # bound (RELEASE_AUDIT_TIMEOUT_S, a product deadline) for the audit
        # thread: widen it so the worker's own end decides, not the scheduler.
        with patch.object(
            coordination_module, "RELEASE_AUDIT_TIMEOUT_S", HANG_GUARD_S
        ):
            released = self.coordinator.release(owner, acquired[1]["lease_token"])
        if "audit_failed" not in released[1].get("cleanup_degraded", []):
            raise AssertionError(released)
        with self.coordinator._condition:
            if not self.coordinator._condition.wait_for(
                lambda: self.coordinator._audit_fault is not None
                and self.coordinator._release_audit_worker_active == 0,
                timeout=HANG_GUARD_S,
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
            fixture = self._fixture(root, failure="snapshot_failed")
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "release_failure_not_auto")
            self.assertFalse(fixture.repair()["repaired"])
            self.assertEqual(fixture.writer.names(), [])

    def test_a_release_without_terminal_cleanup_evidence_needs_the_operator(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = self._fixture(root, failure="release_audit_stalled")
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "release_cleanup_not_terminal")
            self.assertFalse(fixture.repair()["repaired"])
            self.assertEqual(fixture.writer.names(), [])
            self.assertEqual(
                fixture.coordinator.auto_repair_blocker(RELEASE_FAULT_ID, 0),
                "release_cleanup_not_terminal",
            )
            self.assertFalse(fixture.coordinator.catch_up_snapshot())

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


class ReleaseCleanupTerminalTests(unittest.TestCase):
    """P1-1: a release is repaired unattended only with durable terminal cleanup."""

    @slow_test
    def test_a_timed_out_cleanup_with_a_failed_audit_is_not_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            gate = threading.Event()
            started = threading.Event()

            def blocked_cleanup(_session: object, _lease: object, _reason: object, _vehicle: object):
                started.set()
                gate.wait(10.0)
                return {"cancelled": 0}

            fixture = ReleaseAuditFixture(
                Path(root), cleanup=blocked_cleanup, cleanup_timeout_s=0.05
            )
            try:
                owner = _identity("a")
                acquired = fixture.coordinator.acquire(owner, "drive")
                self.assertEqual(
                    (acquired[0], acquired[1].get("status")), (200, "active")
                )
                fixture.fail_events.add("session_release_finished")
                released = fixture.coordinator.release(
                    owner, acquired[1]["lease_token"]
                )
                degraded = list(released[1].get("cleanup_degraded", []))
                self.assertIn("cleanup_timeout", degraded)
                self.assertTrue(started.is_set())
                with fixture.coordinator._condition:
                    self.assertTrue(
                        fixture.coordinator._condition.wait_for(
                            lambda: fixture.coordinator._audit_fault is not None
                            and fixture.coordinator._release_audit_worker_active == 0,
                            timeout=5.0,
                        )
                    )
                # The durable marker says the cleanup is not proven terminal.
                marker = fixture.store.load_with_sha()[0]
                self.assertIsInstance(marker, dict)
                assert isinstance(marker, dict)
                self.assertEqual(marker["operation"], "release")
                self.assertEqual(marker["failure"], "release_audit_stalled")
                # ...and the abandoned cleanup worker is still alive.
                self.assertGreaterEqual(
                    fixture.coordinator._cleanup_worker_active, 1
                )

                verdict = fixture.verdict()
                self.assertFalse(verdict["eligible"], verdict)
                self.assertEqual(verdict["reason"], "release_cleanup_not_terminal")
                result = fixture.repair()
                self.assertFalse(result["repaired"], result)
                self.assertEqual(fixture.writer.names(), [])
                other = fixture.coordinator.acquire(_identity("new"), "drive")
                self.assertNotEqual(other[0], 200)

                # Even once the abandoned worker returns, the operator stays.
                gate.set()
                with fixture.coordinator._condition:
                    self.assertTrue(
                        fixture.coordinator._condition.wait_for(
                            lambda: fixture.coordinator._cleanup_worker_active == 0,
                            timeout=5.0,
                        )
                    )
                again = fixture.verdict()
                self.assertFalse(again["eligible"], again)
                self.assertEqual(again["reason"], "release_cleanup_not_terminal")
                self.assertFalse(fixture.repair()["repaired"])
                other = fixture.coordinator.acquire(_identity("newer"), "drive")
                self.assertNotEqual(other[0], 200)
                self.assertIsNone(fixture.coordinator._active)
            finally:
                gate.set()
                with fixture.coordinator._condition:
                    fixture.coordinator._condition.wait_for(
                        lambda: fixture.coordinator._cleanup_worker_active == 0,
                        timeout=5.0,
                    )

    def test_a_release_armed_marker_recovered_at_startup_is_not_repaired(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True, exist_ok=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            snapshots.write_coordination(
                {"revision": 0, "active": None, "releasing": None, "queue": []}
            )
            marker = _release_marker(state="armed", failure=None)
            marker["phase"] = "armed"
            store.arm(marker)

            recovery = recover_coordination_startup(
                paths, store, "gen-a", utc_now_fn=lambda: ARMED_AT
            )
            self.assertIsInstance(recovery.audit_fault, dict)
            assert isinstance(recovery.audit_fault, dict)
            self.assertEqual(recovery.audit_fault["state"], "fault")
            self.assertEqual(
                recovery.audit_fault["failure"], "release_audit_stalled"
            )

            coordinator: SessionCoordinator = SessionCoordinator(
                token_fn=lambda: "tok-new",
                id_fn=lambda: "lease-new",
                fault_id_fn=lambda: "fault-new",
                daemon_generation="gen-a",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=snapshots.write_coordination,
                recovered_audit_fault=recovery.audit_fault,
            )
            coordinator._box_root = paths.root / "box"  # type: ignore[attr-defined]
            writer = FakeAuditWriter()
            state = loopback.ServerState("key")
            state.coordination = coordinator
            state.coordination_store = snapshots
            state.coordination_fault_store = store
            state.audit_writer = writer
            state.lifecycle = FakeLifecycle(_empty_box())
            state.daemon_generation = "gen-a"

            verdict = coordination_auto_repair.auto_repair_verdict(
                state, now_utc=ELIGIBLE_AT
            )
            self.assertFalse(verdict["eligible"], verdict)
            self.assertEqual(verdict["reason"], "release_cleanup_not_terminal")
            self.assertFalse(
                coordination_auto_repair.maybe_repair(
                    state, now_utc=ELIGIBLE_AT
                )["repaired"]
            )
            self.assertEqual(writer.names(), [])
            self.assertFalse(coordinator.status(_identity("new"))["claimable"])
            self.assertEqual(
                coordinator.acquire(_identity("new"), "drive")[0], 503
            )


class ReleaseRepairedCrashResumeTests(unittest.TestCase):
    """P1-2: a crash between the CAS to `repaired` and the snapshot resumes."""

    def test_a_release_crash_in_repaired_resumes_on_the_next_tick(self) -> None:
        fault_id = RELEASE_FAULT_ID
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True, exist_ok=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            snapshots.write_coordination(
                {"revision": 0, "active": None, "releasing": None, "queue": []}
            )
            marker = _release_marker(fault_id=fault_id)
            store.materialize_fault(marker)
            writer = FakeAuditWriter()

            class Crash(BaseException):
                pass

            def crash_on_persist(_payload: dict[str, object]) -> bool:
                raise Crash("killed between the CAS to repaired and the snapshot")

            coordinator = SessionCoordinator(
                token_fn=lambda: "tok-1",
                id_fn=lambda: "lease-1",
                daemon_generation="gen-a",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=crash_on_persist,
                recovered_audit_fault=marker,
            )
            coordinator._box_root = paths.root / "box"  # type: ignore[attr-defined]
            state = loopback.ServerState("key")
            state.coordination = coordinator
            state.coordination_store = snapshots
            state.coordination_fault_store = store
            state.audit_writer = writer
            state.lifecycle = FakeLifecycle(_empty_box())
            state.daemon_generation = "gen-a"
            with self.assertRaises(Crash):
                coordination_auto_repair.maybe_repair(state, now_utc=ELIGIBLE_AT)
            crashed = store.load_with_sha()[0]
            self.assertIsInstance(crashed, dict)
            assert isinstance(crashed, dict)
            self.assertEqual(crashed["state"], "repaired")
            self.assertEqual(crashed["operation"], "release")

            # Restart: the recovery must not turn it into a dead end.
            store2 = CoordinationFaultStore(paths)
            snapshots2 = CoordinationSnapshotStore(paths, "gen-b")
            recovery = recover_coordination_startup(
                paths, store2, "gen-b", utc_now_fn=lambda: ARMED_AT
            )
            snapshots2.consume_previous_generation(
                "gen-b", previous_snapshot=recovery.snapshot
            )
            self.assertIsInstance(recovery.audit_fault, dict)
            assert isinstance(recovery.audit_fault, dict)
            self.assertEqual(recovery.audit_fault["state"], "fault")
            self.assertEqual(
                recovery.audit_fault["phase"], "repaired_unpersisted"
            )
            self.assertEqual(recovery.audit_fault["failure"], "audit_failed")

            writer2 = FakeAuditWriter()
            coordinator2 = SessionCoordinator(
                token_fn=lambda: "tok-2",
                id_fn=lambda: "lease-2",
                fault_id_fn=lambda: "fault-new",
                daemon_generation="gen-b",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store2.arm,
                fault_transition=store2.transition,
                fault_clear=store2.clear,
                persist_snapshot=snapshots2.ensure_coordination,
                recovered_audit_fault=recovery.audit_fault,
            )
            coordinator2._box_root = paths.root / "box"  # type: ignore[attr-defined]
            state2 = loopback.ServerState("key")
            state2.coordination = coordinator2
            state2.coordination_store = snapshots2
            state2.coordination_fault_store = store2
            state2.audit_writer = writer2
            state2.lifecycle = FakeLifecycle(_empty_box())
            state2.daemon_generation = "gen-b"

            verdict = coordination_auto_repair.auto_repair_verdict(
                state2, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(verdict["eligible"], verdict)
            result = coordination_auto_repair.maybe_repair(
                state2, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(result["repaired"], result)
            self.assertEqual(store2.load_with_sha(), (None, None))
            status = coordinator2.status(_identity("new"))
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertEqual(
                writer2.names(),
                [
                    "session_release_reconciled",
                    "coordination_audit_auto_repair",
                    "coordination_audit_repaired",
                ],
            )
            auto = writer2.by_name("coordination_audit_auto_repair")[0]
            self.assertEqual(auto["operation"], "release")


class GrantAutoRowCompatibilityTests(unittest.TestCase):
    """P1-3: the grant `:auto` row keeps the 66b5647b format."""

    def test_a_grant_repair_started_in_the_old_format_finalizes(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            marker = _grant_fault_marker()
            fixture = DaemonFixture(Path(root), marker=marker)
            fault_id = str(marker["fault_id"])
            # A WAL left in `repairing/repair_event`: the compensation row and
            # the `:auto` row were already written by 66b5647b.
            repaired_sha = fixture.store.load_with_sha()[1]
            assert isinstance(repaired_sha, str)
            fixture.store.transition(
                fault_id,
                repaired_sha,
                state="repairing",
                phase="repairing",
                repair_phase="repair_event",
                expected_snapshot_revision=1,
            )
            old_auto = {
                "event": "coordination_audit_auto_repair",
                "reason": "auto_audit_repair",
                "duration_s": 0.0,
                "decision": "eligible",
                "fault_id": fault_id,
                "actor": "auto",
                "conditions": list(coordination_auto_repair.CONDITIONS),
                "previous_fault": loopback._previous_fault_evidence(marker),
            }
            # The row 66b5647b wrote: no top-level `operation`.
            self.assertNotIn("operation", old_auto)
            fixture.writer.write_once(f"{fault_id}:auto", dict(old_auto))

            verdict = fixture.verdict()
            self.assertTrue(verdict["eligible"], verdict)
            result = fixture.repair()
            self.assertTrue(result["repaired"], result)
            self.assertEqual(fixture.store.load_with_sha(), (None, None))
            rows = fixture.writer.by_name("coordination_audit_auto_repair")
            self.assertEqual(len(rows), 1)
            self.assertNotIn("operation", rows[0])
            self.assertEqual(rows[0], {**old_auto, "event_id": f"{fault_id}:auto"})
            self.assertEqual(
                fixture.writer.names(),
                ["coordination_audit_auto_repair", "coordination_audit_repaired"],
            )

    def test_a_new_grant_auto_row_has_no_top_level_operation(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            result = fixture.repair()
            self.assertTrue(result["repaired"], result)
            auto = fixture.writer.by_name("coordination_audit_auto_repair")[0]
            self.assertNotIn("operation", auto)
            self.assertEqual(auto["actor"], "auto")
            self.assertIn("operation_grant", auto["conditions"])


class CoordinatorGateParityTests(unittest.TestCase):
    """P2: auto_repair_blocker and catch_up_snapshot block like the verdict."""

    def test_a_fifo_claim_blocks_the_coordinator_gates(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.claim_box()
            self.assertTrue(fixture.coordinator.box_claim_readonly())
            self.assertEqual(
                fixture.coordinator.auto_repair_blocker(FAULT_ID, 0), "box_claimed"
            )
            before = fixture.paths.coordination_path.read_text(encoding="utf-8")
            self.assertFalse(fixture.coordinator.catch_up_snapshot())
            self.assertEqual(
                fixture.paths.coordination_path.read_text(encoding="utf-8"), before
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "box_claimed")

    def test_a_fifo_claim_blocks_the_release_gates_too(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root), marker=_release_marker())
            fixture.claim_box()
            self.assertEqual(
                fixture.coordinator.auto_repair_blocker(RELEASE_FAULT_ID, 0),
                "box_claimed",
            )
            self.assertFalse(fixture.coordinator.catch_up_snapshot())
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "box_claimed")

    def test_an_owned_run_blocks_the_coordinator_gates(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            rows: list[tuple[object, object, object]] = []
            fixture = DaemonFixture(Path(root))
            # The daemon wires this probe to the manifest (daemon.py).
            fixture.coordinator._auto_repair_runs_probe = lambda: list(rows)  # type: ignore[attr-defined]
            self.assertIsNone(fixture.coordinator.auto_repair_blocker(FAULT_ID, 0))
            rows.append(("session-faulted", "lease-other", "RUNNING"))
            self.assertEqual(
                fixture.coordinator.auto_repair_blocker(FAULT_ID, 0),
                "session_run_alive",
            )
            self.assertFalse(fixture.coordinator.catch_up_snapshot())

    def test_an_owned_run_blocks_the_release_gates(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            rows: list[tuple[object, object, object]] = []
            fixture = DaemonFixture(Path(root), marker=_release_marker())
            fixture.coordinator._auto_repair_runs_probe = lambda: list(rows)  # type: ignore[attr-defined]
            rows.append(("session-other", "lease-other", "RUNNING_IDLE"))
            self.assertEqual(
                fixture.coordinator.auto_repair_blocker(RELEASE_FAULT_ID, 0),
                "release_run_still_owned",
            )
            self.assertFalse(fixture.coordinator.catch_up_snapshot())
            rows[:] = [(None, None, "RUNNING_IDLE")]
            self.assertIsNone(
                fixture.coordinator.auto_repair_blocker(RELEASE_FAULT_ID, 0)
            )


if __name__ == "__main__":
    unittest.main()
