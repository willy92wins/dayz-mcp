"""fb-20261209-002622-8081: a run reap that lands in the publish window must
not latch compensation_failed.

The reaper's note_run_reaped() bumps the coordination revision. When that bump
lands between the WAL's "completed" transition (session_coordination.py:4615)
and the finish-fence check (:4619), _finish_wal_after_publish_locked answers
"coordination_changed" while the marker is already "completed". The FIFO claim
then compensates (:3945): _compensate_provisional_grant_locked asks for a
"coordination_changed" phase on a completed marker, which the closed store
table forbids (runtime_state.py:136-144 and :187-191), and the claim latches
compensation_failed (:4583).

The same hole is in acquire() (:709-744/:774-803, reason="request"), which
calls the same compensation.

Also covered here: what a crash inside that window leaves on disk. The brief's
window (the revocation written, the marker still "completed", the finish not
run yet) recovers clean: the startup sweep clears the marker and the next
generation drops the orphan lease row. A crash *inside* the finish, after its
own "completed" transition or after it persisted the revoked snapshot, is
fail-closed: it leaves wal_completion_mismatch (a repairable fault, never a
live lease). Both are pinned below so neither can change silently.

This reproduces the ficha with fakes only: no DayZ, no daemon, no network.
"""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    CoordinationSnapshotStore,
    RuntimePaths,
    recover_coordination_startup,
)
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator


class _Crash(BaseException):
    """The process dying: every coordinator step catches Exception, not this."""


def _identity(name: str) -> ClientIdentity:
    return ClientIdentity.from_payload(
        {
            "platform": "codex",
            "pid": 100 + len(name),
            "ppid": 10,
            "started_at_utc": "2026-07-14T20:00:00Z",
            "session_id": f"session-{name}",
            "task_label": name,
        }
    )


class Harness:
    """Real coordination stores on a temp dir, fake audit/cleanup/probe.

    The WAL transition callback plays the lifecycle reaper
    (process_lifecycle.py:11613) when it is armed, and the same callbacks can
    die with _Crash at a chosen step to simulate the process dying there.
    """

    def __init__(self, root: Path, generation: str = "generation-a") -> None:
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
        self.reaped = {"armed": False, "done": False}
        self.crash_on_event: str | None = None
        self.crash_on_persist = None
        self.crash_on_transition = None
        self.coordinator: SessionCoordinator | None = None

    def audit(self, event: dict[str, object]) -> bool:
        self.events.append(dict(event))
        if self.crash_on_event is not None and event.get("event") == (
            self.crash_on_event
        ):
            raise _Crash(str(self.crash_on_event))
        return True

    def transition(self, fault_id: str, sha256: str, **changes: object) -> str:
        # The lifecycle reaper retires the run the crashed client left behind
        # exactly while the grant WAL publishes. note_run_reaped is what the
        # reaper calls (process_lifecycle.py:11613).
        if (
            self.reaped["armed"]
            and not self.reaped["done"]
            and changes.get("state") == "completed"
        ):
            self.reaped["done"] = True
            assert self.coordinator is not None
            self.coordinator.note_run_reaped("session-owner", expire=False)
        next_sha = self.store.transition(fault_id, sha256, **changes)
        if self.crash_on_transition is not None and self.crash_on_transition(changes):
            raise _Crash("transition")
        return next_sha

    def persist(self, payload: dict[str, object]) -> bool:
        written = self.snapshots.write_coordination(payload)
        if self.crash_on_persist is not None and self.crash_on_persist(payload):
            raise _Crash("persist")
        return written

    def build(self) -> SessionCoordinator:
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
            attached_run_probe=lambda _s, _l: False,
            fault_arm=self.store.arm,
            fault_transition=self.transition,
            fault_clear=self.store.clear,
            persist_snapshot=self.persist,
        )
        return self.coordinator

    def revoked(self) -> list[dict[str, object]]:
        return [
            event
            for event in self.events
            if event.get("event") == "session_grant_revoked"
        ]

    def durable_snapshot(self) -> dict[str, object]:
        return json.loads(self.paths.coordination_path.read_text(encoding="utf-8"))


def _queued_waiter(harness: Harness) -> tuple[SessionCoordinator, dict]:
    """Leave one owner holding the box and one waiter at the queue head."""

    coordinator = harness.build()
    owner, waiter = _identity("owner"), _identity("waiter")
    active = coordinator.acquire(owner, "drive", "op-owner")[1]
    queued = coordinator.acquire(waiter, "camera", "op-waiter")[1]
    assert coordinator.release(owner, active["lease_token"])[0] == 200
    with coordinator._condition:
        assert coordinator._condition.wait_for(
            lambda: coordinator._wal_marker is None, timeout=1.0
        )
    return coordinator, queued


class RunReapDuringGrantPublishTests(unittest.TestCase):
    def test_reap_inside_the_completed_transition_does_not_latch_a_fault(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            harness = Harness(Path(root))
            coordinator, queued = _queued_waiter(harness)
            harness.reaped["armed"] = True
            waiter = _identity("waiter")

            claimed = coordinator.wait(waiter, queued["ticket"], 0.0)

            # The grant was revoked because the coordination moved while it
            # published; that is a retryable 409, never an audit fault.
            self.assertEqual(
                (claimed[0], claimed[1].get("error")),
                (409, "coordination_changed"),
            )
            self.assertIsNone(harness.store.load_with_sha()[0])
            status = coordinator.status(waiter)
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertEqual(len(harness.revoked()), 1)
            # The ticket is back at the head, so the retry is granted.
            retried = coordinator.wait(waiter, queued["ticket"], 0.0)
            self.assertEqual((retried[0], retried[1].get("status")), (200, "active"))

    def test_reap_inside_the_request_grant_publish_is_a_retryable_conflict(
        self,
    ) -> None:
        """acquire() publishes the same WAL and must survive the same bump."""

        with tempfile.TemporaryDirectory() as root:
            harness = Harness(Path(root))
            coordinator = harness.build()
            owner = _identity("owner")
            harness.reaped["armed"] = True

            status, payload = coordinator.acquire(owner, "drive", "op-owner")

            self.assertEqual(
                (status, payload.get("error")), (409, "coordination_changed")
            )
            self.assertIsNone(harness.store.load_with_sha()[0])
            reported = coordinator.status(owner)
            self.assertIsNone(reported["audit_fault"])
            self.assertTrue(reported["claimable"])
            self.assertEqual(len(harness.revoked()), 1)
            self.assertEqual(harness.revoked()[0].get("reason"), "coordination_changed")
            retried_status, retried = coordinator.acquire(
                owner, "drive", "op-owner-retry"
            )
            self.assertEqual(
                (retried_status, retried.get("status")), (200, "active")
            )


class RunReapCrashRecoveryTests(unittest.TestCase):
    def test_crash_after_the_revocation_recovers_without_fault_or_lease(self) -> None:
        """The brief's window: revocation written, marker "completed", no finish.

        Nothing on disk says the grant was revoked (the revocation lives in the
        audit ledger), so the durable pair is the published snapshot plus a
        completed marker that still matches it. The startup sweep clears the
        marker, and the next generation drops the orphan active row.
        """

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            harness = Harness(root_path)
            coordinator, queued = _queued_waiter(harness)
            harness.reaped["armed"] = True
            harness.crash_on_event = "session_grant_revoked"

            with self.assertRaises(_Crash):
                coordinator.wait(_identity("waiter"), queued["ticket"], 0.0)

            # What the dead process left: the published snapshot, a completed
            # marker, and one revocation in the ledger.
            self.assertEqual(len(harness.revoked()), 1)
            self.assertIsNotNone(harness.durable_snapshot()["active"])
            marker = CoordinationFaultStore(harness.paths).load_with_sha()[0]
            assert marker is not None
            self.assertEqual(marker["state"], "completed")
            self.assertEqual(marker["phase"], "snapshot_persisted")
            self.assertIsNone(marker["failure"])

            # Daemon restart: the startup sweep, then the generation handoff.
            recovered = recover_coordination_startup(
                harness.paths, CoordinationFaultStore(harness.paths), "generation-b"
            )
            self.assertIsNone(recovered.audit_fault)
            self.assertIsNone(CoordinationFaultStore(harness.paths).load())
            next_store = CoordinationSnapshotStore(harness.paths, "generation-b")
            self.assertTrue(recovered.can_consume_snapshot)
            handoff = next_store.consume_previous_generation(
                "generation-b", previous_snapshot=recovered.snapshot
            )
            self.assertEqual(handoff.get("event"), "daemon_restart_invalidated")
            self.assertIsNone(harness.durable_snapshot()["active"])
            self.assertEqual(harness.durable_snapshot()["revision"], 0)

            # The new coordinator starts empty: the box is claimable and the
            # orphan lease id is not a live lease.
            next_harness = Harness(root_path, generation="generation-b")
            fresh_ids = itertools.count(1)
            fresh = SessionCoordinator(
                token_fn=lambda: "secret-token-2",
                id_fn=lambda: f"lease-new-{next(fresh_ids)}",
                fault_arm=next_harness.store.arm,
                fault_transition=next_harness.store.transition,
                fault_clear=next_harness.store.clear,
                persist_snapshot=next_store.write_coordination,
                daemon_generation="generation-b",
                utc_now_fn=lambda: "2026-07-22T00:00:00Z",
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
            )
            waiter = _identity("waiter")
            status = fresh.status(waiter)
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            acquired = fresh.acquire(waiter, "camera", None)
            self.assertEqual(
                (acquired[0], acquired[1].get("status")), (200, "active")
            )

    def test_crash_inside_the_compensation_finish_is_a_repairable_fault(self) -> None:
        """Residual window the minimal fix keeps: fail-closed, never a lease.

        The finish after a tolerated compensation marks the marker "completed"
        with the post-revocation revision, then persists the revoked snapshot,
        then clears. Dying between those steps leaves a completed marker that
        no longer matches the snapshot, so recover_coordination_startup latches
        wal_completion_mismatch (runtime_state.py:1935 -> :1946-1961). That is
        a repairable fault, not a published lease: the generation handoff still
        drops the durable active row, and repair clears the marker.
        """

        def after_completed_transition(changes: dict[str, object]) -> bool:
            return (
                changes.get("state") == "completed"
                and changes.get("expected_snapshot_revision") is not None
            )

        def after_revoked_snapshot(payload: dict[str, object]) -> bool:
            return payload.get("active") is None

        for label, install in (
            ("after_completed_transition", "crash_on_transition"),
            ("after_revoked_snapshot", "crash_on_persist"),
        ):
            with self.subTest(window=label), tempfile.TemporaryDirectory() as root:
                root_path = Path(root)
                harness = Harness(root_path)
                coordinator, queued = _queued_waiter(harness)
                harness.reaped["armed"] = True
                if install == "crash_on_transition":
                    harness.crash_on_transition = after_completed_transition
                else:
                    harness.crash_on_persist = after_revoked_snapshot

                with self.assertRaises(_Crash):
                    coordinator.wait(_identity("waiter"), queued["ticket"], 0.0)

                marker = CoordinationFaultStore(harness.paths).load_with_sha()[0]
                self.assertIsNotNone(marker)
                self.assertEqual(marker["state"], "completed")
                self.assertEqual(len(harness.revoked()), 1)

                recovered = recover_coordination_startup(
                    harness.paths,
                    CoordinationFaultStore(harness.paths),
                    "generation-b",
                )
                self.assertIsNotNone(recovered.audit_fault)
                self.assertEqual(
                    (
                        recovered.audit_fault["state"],
                        recovered.audit_fault["phase"],
                        recovered.audit_fault["failure"],
                    ),
                    ("fault", "snapshot_failed", "wal_completion_mismatch"),
                )
                # Fail-closed is a marker, not a lease the next daemon honours.
                next_store = CoordinationSnapshotStore(harness.paths, "generation-b")
                next_store.consume_previous_generation(
                    "generation-b", previous_snapshot=recovered.snapshot
                )
                self.assertIsNone(harness.durable_snapshot()["active"])


if __name__ == "__main__":
    unittest.main()
