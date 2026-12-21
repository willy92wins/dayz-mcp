"""Round 4 fixes: the seven P1 of SOL-R3 and the reaper P2.

Every decision of BRIEF-R4 has its test here (ROJO on add7919, VERDE after).
Every Win32 call and clock is injected.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import daemon, stuck_box
from dayz_mcp.native_process_guard import identity_hashes
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    ProcessRecord,
    RunManifestStore,
    RunRecord,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.lifecycle_helpers import HASH_B
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
    IDENTITY_B,
    process_at,
    snapshot,
)
from tests.stuck_box_helpers import (
    CREATE_TIME,
    FakeClock,
    FakeStuckWin32,
    FOREIGN_PID,
    GAME_PATH,
    MANAGED_PID,
    REPORTER_PID,
)

REPORTER_PATH = r"C:\DayZ\CrashReporter.exe"
OTHER_PARENT_PID = 9999
RECYCLED_PID = 4747
RECYCLED_CLIENT_PID = 4848


def _run(
    run_id: str,
    records: list[ProcessRecord],
    *,
    state: str = "RUNNING_IDLE",
    owner_session: str | None = None,
    owner_lease: str | None = None,
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        owner_session_id=owner_session,
        owner_lease_id=owner_lease,
        state=state,
        label="mod",
        mod="@Mod",
        profiles="profiles",
        mission="mission",
        processes=list(records),
    )


class R4Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in (
            "DayZDiag_x64.exe",
            "DayZServer_x64.exe",
            "DayZ_x64.exe",
            "CrashReporter.exe",
        ):
            (self.game / name).write_bytes(b"")
        self.paths = RuntimePaths(
            self.root / "runtime",
            self.root / "runtime" / "audit",
            self.root / "runtime" / "coordination.json",
            self.root / "runtime" / "runs.json",
        )
        self.audit = AuditSink()
        self.clock = FakeClock()
        self.coordinator = SessionCoordinator(
            time_fn=self.clock.monotonic,
            wall_time_fn=lambda: 1_800_000_000.0 + self.clock.now,
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=self.audit,
        )
        self.store = RunManifestStore(self.paths)
        self.guard = FakeGuard()
        self.launcher = FakeLauncher()
        self.diag: list[dict[str, object]] = []
        self.children: list[dict[str, object]] = []
        self.fake = FakeStuckWin32()
        self.lifecycle = self.make_lifecycle()

    def make_lifecycle(self, *, wait_s: float = 1.0) -> ProcessLifecycle:
        return ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": list(self.diag)},
            port_probe=lambda: {"known": True, "holders": []},
            child_probe=lambda: {"known": True, "processes": list(self.children)},
            game_path=self.game,
            launcher=self.launcher,
            argv_of=lambda _pid: [],
            stuck_fns=self.fake.as_fns(),
            stuck_wait_s=wait_s,
            stuck_poll_s=0.5,
            stuck_sleep=self.clock.sleep,
            stuck_monotonic=self.clock.monotonic,
        )

    def foreign_dialog(
        self,
        pid: int = FOREIGN_PID,
        *,
        hwnd: int = 700,
        title: str = "Compile error",
        text: str = "boom",
    ) -> None:
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(pid, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(pid, hwnd, title=title, text=text)

    def managed_run(
        self,
        *,
        run_id: str = "run-stuck",
        role: str = "server",
        state: str = "RUNNING_IDLE",
        owner_session: str | None = None,
        owner_lease: str | None = None,
        abandon: bool = True,
        dialog: bool = True,
    ) -> RunRecord:
        record = process_at(MANAGED_PID, stuck_box.iso_utc(CREATE_TIME), role)
        run = _run(
            run_id,
            [record],
            state=state,
            owner_session=owner_session,
            owner_lease=owner_lease,
        )
        self.store.add(run)
        self.guard.snapshots[MANAGED_PID] = snapshot(record)
        self.diag.append({"pid": MANAGED_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)
        if dialog:
            self.fake.add_dialog(MANAGED_PID, 700, title="Compile error", text="boom")
        if abandon and owner_session is None:
            self.lifecycle.restore_ownerless_since(run_id, time.time() - 1000.0)
        return run

    def take_lease(self) -> dict[str, object]:
        status, acquired = self.coordinator.acquire(IDENTITY_A, "task")
        self.assertEqual(status, 200, acquired)
        return acquired

    def recover_after_capture(self, action) -> None:
        """Run ``action`` right after the unstick precheck reads the row."""
        original = self.lifecycle._run_lease_blocks
        state = {"done": False}

        def wrapped(row):
            result = original(row)
            if not state["done"]:
                state["done"] = True
                action()
            return result

        self.lifecycle._run_lease_blocks = wrapped  # type: ignore[method-assign]


class CrashReporterIdentityGapTest(R4Fixture):
    """Decision 1: the PPID is read from the child's handle, not the photo."""

    def test_substitute_with_another_parent_is_not_captured_nor_closed(self) -> None:
        # SOL-R3 P1-1: the child row proposes REPORTER_PID with ppid=FOREIGN_PID,
        # but the process now holding that PID is another CrashReporter.exe
        # whose handle says its parent is OTHER_PARENT_PID.
        self.foreign_dialog()
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=OTHER_PARENT_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")

        def parent_exits_on_close(hwnd, msg, *_rest) -> None:
            if hwnd == 700 and msg == stuck_box.WM_CLOSE:
                self.fake.processes[FOREIGN_PID]["alive"] = False

        self.fake.on_post.append(parent_exits_on_close)
        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertEqual(row["reason"], "engine_dialog")
        self.assertEqual(row["reporters"], [])
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 800],
            [],
            "WM_CLOSE reached a CrashReporter whose parent is not the captured one",
        )
        self.assertEqual(self.fake.terminated, [])


class AtomicLeaseSectionTest(R4Fixture):
    """Decision 2: one coordinator-locked section; foreign re-reads manifest."""

    def test_owner_adopted_mid_route_is_run_leased_without_release(self) -> None:
        # SOL-R3 P1-3: after _run_lease_blocks sees the run ownerless, A adopts
        # it before the next manifest read.  The old route called release_owner
        # with A's active pair and stripped A's run before answering run_leased.
        self.managed_run()
        self.lifecycle.box_occupancy(now=1000.0)
        state = {"calls": 0}
        original = self.lifecycle._run_lease_blocks

        def wrapped(row):
            result = original(row)
            state["calls"] += 1
            if state["calls"] == 4:
                status, granted = self.coordinator.acquire(IDENTITY_A, "task")
                self.assertEqual(status, 200, granted)
                run = self.store.get("run-stuck")
                run.owner_session_id = "A"
                run.owner_lease_id = str(granted["lease_id"])
                run.state = "RUNNING"
                self.store.replace(run)
            return result

        self.lifecycle._run_lease_blocks = wrapped  # type: ignore[method-assign]
        release_calls: list[tuple[str, str]] = []
        original_release = self.lifecycle.release_owner

        def release_spy(session_id: str, lease_id: str) -> list[str]:
            release_calls.append((session_id, lease_id))
            return original_release(session_id, lease_id)

        self.lifecycle.release_owner = release_spy  # type: ignore[method-assign]
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
        self.assertEqual(result["status"], "run_leased")
        self.assertEqual(
            release_calls,
            [],
            "release_owner was called with another session's active pair",
        )
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        run = self.store.get("run-stuck")
        self.assertEqual(run.owner_session_id, "A")
        self.assertEqual(run.state, "RUNNING")
        self.assertTrue(self.coordinator.lease_is_active("A", "lease-A"))

    def test_foreign_pid_registered_during_the_rescan_is_not_closed(self) -> None:
        # SOL-R3 P1-3 startup: the fresh scan takes the manifest photo before
        # the probes; a run registering the PID during the probe used to leave
        # the row foreign and allow acting on a registered PID.
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)
        calls = {"n": 0}

        def probing() -> dict[str, object]:
            calls["n"] += 1
            if calls["n"] == 3:
                record = process_at(FOREIGN_PID, stuck_box.iso_utc(CREATE_TIME), "server")
                self.store.add(
                    _run(
                        "run-late",
                        [record],
                        state="RUNNING",
                        owner_session="A",
                        owner_lease="lease-A",
                    )
                )
                self.guard.snapshots[FOREIGN_PID] = snapshot(record)
            return {"known": True, "processes": list(self.diag)}

        self.lifecycle.diag_probe = probing
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])


class NoOrphanTicketTest(R4Fixture):
    """Decision 3: unstick never queues a ticket."""

    def test_box_busy_leaves_no_ticket_and_the_next_session_takes_the_box(self) -> None:
        self.managed_run()
        self.lifecycle.box_occupancy(now=2000.0)
        self.take_lease()
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "box_busy")
        self.assertEqual(self.coordinator.queued_session_ids(), ())
        self.assertEqual(self.coordinator.box_queue_public(), [])
        self.assertEqual(self.guard.terminate_calls, [])
        released, _payload = self.coordinator.release(IDENTITY_A, "token-A")
        self.assertEqual(released, 200)
        status, granted = self.coordinator.acquire(IDENTITY_B, "task")
        self.assertEqual(status, 200, granted)
        self.assertEqual(self.coordinator.queued_session_ids(), ())

    def test_immediate_only_acquire_refuses_without_queueing(self) -> None:
        self.take_lease()
        status, payload = self.coordinator.acquire(IDENTITY_B, "task", queue=False)
        self.assertEqual(status, 409)
        self.assertEqual(payload.get("error"), "box_busy")
        self.assertEqual(self.coordinator.queued_session_ids(), ())
        self.assertEqual(self.coordinator.box_queue_public(), [])


class ManagedReasonRevalidationTest(R4Fixture):
    """Decision 4: stop_run re-verifies the captured reason and identity."""

    def test_managed_hang_recovered_before_stop_run_is_not_stopped(self) -> None:
        # SOL-R3 P1-4: the hang disappears between capture and stop_run.
        self.managed_run(dialog=False)
        self.fake.add_window(720, MANAGED_PID, "DayZ")
        self.fake.hung.add(720)
        box = self.lifecycle.box_occupancy(now=2000.0)
        self.assertEqual(box["stuck"][0]["reason"], "not_responding")
        self.recover_after_capture(lambda: self.fake.hung.discard(720))
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        run = self.store.get("run-stuck")
        self.assertEqual(run.state, "RUNNING_IDLE")
        self.assertIsNone(run.owner_session_id)

    def test_managed_dialog_recovered_before_stop_run_is_not_stopped(self) -> None:
        self.managed_run()
        box = self.lifecycle.box_occupancy(now=2000.0)
        self.assertEqual(box["stuck"][0]["reason"], "engine_dialog")

        def recover() -> None:
            for window in self.fake.windows:
                if window["hwnd"] == 700:
                    window["text"] = "Confirm"
                    window["children"] = [(7001, "Static", "Do you want to continue?")]

        self.recover_after_capture(recover)
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING_IDLE")

    def test_stop_run_refuses_evidence_that_does_not_match_the_process_record(
        self,
    ) -> None:
        self.take_lease()
        self.managed_run(
            state="RUNNING",
            owner_session="A",
            owner_lease="lease-A",
            abandon=False,
        )
        box = self.lifecycle.box_occupancy(now=2000.0)
        row = dict(box["stuck"][0])
        bad_evidence = dict(row)
        bad_evidence["create_time"] = stuck_box.iso_utc(CREATE_TIME + 77.0)
        result = self.lifecycle.stop_run(
            IDENTITY_A,
            "token-A",
            "run-stuck",
            stuck_evidence=bad_evidence,
        )
        self.assertEqual(result.get("error"), "not_stuck")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING")


class ManagedDeadlineTest(R4Fixture):
    """Decision 5: the absolute deadline reaches adopt_run/stop_run."""

    def _hold_operation_lock(self, seconds: float) -> threading.Event:
        held = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with self.lifecycle._operation_lock:
                held.set()
                release.wait(seconds)

        thread = threading.Thread(target=holder, daemon=True)
        thread.start()
        held.wait(2.0)
        self.addCleanup(release.set)
        self.addCleanup(thread.join, 5.0)
        return release

    def test_unstick_defers_when_the_managed_route_reaches_a_late_lock(self) -> None:
        # SOL-R3 P1-5: the managed route enters at t=39 with a 40 s budget and
        # _operation_lock is held beyond the deadline.
        self.managed_run()
        self.lifecycle.box_occupancy(now=1000.0)
        self._hold_operation_lock(2.0)
        calls = {"n": 0}
        original = self.lifecycle.diag_probe

        def probing() -> dict[str, object]:
            calls["n"] += 1
            if calls["n"] == 1:
                self.clock.now += 39.0
            return original()

        self.lifecycle.diag_probe = probing
        started = time.monotonic()
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
        elapsed = time.monotonic() - started
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING_IDLE")
        self.assertLess(elapsed, 1.8)
        self.assertFalse(self.coordinator.lease_is_active("unknown", "lease-A"))

    def test_stop_run_defers_when_the_lock_exceeds_the_deadline(self) -> None:
        self.take_lease()
        self.managed_run(
            state="RUNNING",
            owner_session="A",
            owner_lease="lease-A",
            abandon=False,
        )
        self._hold_operation_lock(2.0)
        started = time.monotonic()
        result = self.lifecycle.stop_run(
            IDENTITY_A,
            "token-A",
            "run-stuck",
            deadline=self.clock.monotonic() + 0.4,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(result.get("error"), "deferred")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING")
        self.assertLess(elapsed, 1.8)


class RecycledPidTest(R4Fixture):
    """Decision 6: a recycled PID is foreign, never attributed to a run."""

    def test_recycled_registered_pid_is_foreign_and_the_run_is_untouched(self) -> None:
        # SOL-R3 P1 (recycled): an UNRECONCILED run keeps the dead server's
        # record; another DayZDiag_x64.exe gets that PID with another creation
        # time and shows Compile error.
        dead_server = process_at(
            RECYCLED_PID, stuck_box.iso_utc(CREATE_TIME - 500.0), "server"
        )
        healthy_client = process_at(
            RECYCLED_CLIENT_PID, stuck_box.iso_utc(CREATE_TIME), "client"
        )
        run = _run("run-old", [dead_server, healthy_client], state="UNRECONCILED")
        self.store.add(run)
        self.lifecycle.restore_ownerless_since("run-old", time.time() - 1000.0)
        self.guard.snapshots[RECYCLED_CLIENT_PID] = snapshot(healthy_client)
        recycled_record = process_at(
            RECYCLED_PID, stuck_box.iso_utc(CREATE_TIME + 50.0), "server"
        )
        self.guard.snapshots[RECYCLED_PID] = snapshot(recycled_record)

        self.diag.append({"pid": RECYCLED_PID, "name": "DayZDiag_x64.exe"})
        self.diag.append({"pid": RECYCLED_CLIENT_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(RECYCLED_PID, GAME_PATH, CREATE_TIME + 50.0, ppid=OTHER_PARENT_PID)
        self.fake.add_process(RECYCLED_CLIENT_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(RECYCLED_PID, 700, title="Compile error", text="boom")

        box = self.lifecycle.box_occupancy(now=2000.0)
        rows = {row["pid"]: row for row in box["stuck"]}
        self.assertIn(RECYCLED_PID, rows)
        self.assertEqual(rows[RECYCLED_PID]["owner"], "foreign")
        self.assertIsNone(rows[RECYCLED_PID]["run_id"])

        result = self.lifecycle.unstick_stuck(pid=RECYCLED_PID, now=2001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [RECYCLED_PID])
        self.assertEqual(self.store.get("run-old").state, "UNRECONCILED")


class LateReporterOnManagedStopTest(R4Fixture):
    """Decision 7: a stop from unstick closes only captured reporters."""

    def _reporter_record(self) -> ProcessRecord:
        reporter_path = (self.game / "CrashReporter.exe").resolve()
        hashes = identity_hashes(str(reporter_path), [str(reporter_path)])
        return ProcessRecord(
            REPORTER_PID,
            stuck_box.iso_utc(CREATE_TIME + 5.0),
            hashes["executable_sha256"],
            HASH_B,
            "crash_reporter",
            identity_scheme="psutil-argv-v2",
        )

    def test_late_reporter_is_published_pending_and_never_terminated(self) -> None:
        # SOL-R3 P1 (late reporter): captured with reporters=[]; a valid child
        # appears before stop_run's internal scan.  It must not be terminated.
        self.managed_run()
        self.lifecycle.parent_anchor = (lambda _pid: object(), lambda _token: None)
        box = self.lifecycle.box_occupancy(now=2000.0)
        self.assertEqual(box["stuck"][0]["reason"], "engine_dialog")
        self.assertEqual(box["stuck"][0]["reporters"], [])
        calls = {"n": 0}
        original = self.lifecycle.diag_probe

        def spawn_on_second_scan() -> dict[str, object]:
            calls["n"] += 1
            if calls["n"] == 2:
                self.fake.add_process(
                    REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5.0, ppid=MANAGED_PID
                )
                self.children.append(
                    {
                        "pid": REPORTER_PID,
                        "ppid": MANAGED_PID,
                        "name": "CrashReporter.exe",
                    }
                )
                self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
                self.guard.snapshots[REPORTER_PID] = snapshot(self._reporter_record())
            return original()

        self.lifecycle.diag_probe = spawn_on_second_scan
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(
            [record.pid for record in self.guard.terminate_calls], [MANAGED_PID]
        )
        self.assertEqual(self.fake.terminated, [])
        pending = result["close"].get("pending_reporters")
        self.assertIsInstance(pending, list)
        assert isinstance(pending, list)
        self.assertEqual([item.get("pid") for item in pending], [REPORTER_PID])
        self.assertEqual(self.store.get("run-stuck").state, "EXITED")


class ReaperLogTest(unittest.TestCase):
    """Decision 8 (P2): the reaper logs closed only when something closed."""

    def _messages(self, sweep_results: list[list[dict[str, object]]]) -> list[str]:
        stop = threading.Event()
        self.addCleanup(stop.set)
        said: list[str] = []
        calls = {"n": 0}

        class FakeLifecycle:
            def reap_dead_runs(self_inner) -> list[str]:
                return []

            def sweep_stuck_processes(self_inner) -> list[dict[str, object]]:
                index = calls["n"]
                calls["n"] += 1
                if index >= len(sweep_results):
                    stop.set()
                    return []
                return sweep_results[index]

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, log=said.append, stop=stop
        )
        calls["n"] = 0
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        return said

    def test_run_leased_is_not_logged_as_closed(self) -> None:
        said = self._messages(
            [[{"pid": 7, "outcome": {"status": "run_leased"}}], []]
        )
        self.assertEqual([line for line in said if "stuck processes closed" in line], [])

    def test_a_closed_process_is_logged(self) -> None:
        said = self._messages(
            [[{"pid": 8, "outcome": {"status": "closed"}}], []]
        )
        self.assertTrue(
            any("stuck processes closed [8]" in line for line in said), said
        )


if __name__ == "__main__":
    unittest.main()
