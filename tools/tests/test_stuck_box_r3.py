"""Round 3 design fixes: simplified stuck close.

Every decision of BRIEF-R3 has its test here, plus the concrete repros from
SOL-R2.md.  Every Win32 call is injected.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import daemon, orphan_guard, stuck_box
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.stuck_box_helpers import (
    CREATE_TIME,
    FakeClock,
    FakeStuckWin32,
    FOREIGN_PID,
    GAME_PATH,
    MANAGED_PID,
    OWNER_GAME_PATH,
    REPORTER_PID,
)
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
    process,
    process_at,
    snapshot,
)

FOREIGN_PID_B = 4343
FOREIGN_PID_C = 4444
REPORTER_PATH = r"C:\DayZ\CrashReporter.exe"
OTHER_REPORTER_PATH = r"C:\Other\CrashReporter.exe"


def _entry(
    pid: int = FOREIGN_PID,
    reason: str = "engine_dialog",
    *,
    hwnd: int | None = 700,
    reporters: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "pid": pid,
        "create_time": stuck_box.iso_utc(CREATE_TIME),
        "image_path": GAME_PATH,
        "image": "DayZDiag_x64.exe",
        "reason": reason,
        "owner": "foreign",
        "run_id": None,
        "title": "Compile error",
        "text": "boom",
        "hwnd": hwnd,
        "reporters": list(reporters or []),
    }


class ProbeSplitTest(unittest.TestCase):
    """Decision 1: wildcards live only in the stuck detector's own probes."""

    def test_daemon_box_probes_keep_exact_names_for_ordinary_scans(self) -> None:
        entries = [
            (10, "DayZDiag_x64.exe"),
            (11, "DayZServer_x64.exe"),
            (12, "DayZServerMonitor_x64.exe"),
            (13, "DayZServerRetail_x64.exe"),
        ]
        probes = daemon._box_name_probes()
        with patch.object(
            orphan_guard, "_snapshot_all_process_entries", return_value=entries
        ):
            ordinary = probes["diag_probe"]()
            stuck = probes["stuck_probe"]()
        self.assertEqual(
            {row["pid"] for row in ordinary["processes"]}, {10, 11}
        )
        self.assertEqual(
            {row["pid"] for row in stuck["processes"]}, {10, 11, 12, 13}
        )

    def test_daemon_child_probe_is_exact_and_stuck_child_probe_is_a_glob(self) -> None:
        entries = [
            (20, 10, "CrashReporter.exe"),
            (21, 10, "CrashReporterMonitor.exe"),
            (22, 10, "CrashReporter_x64.exe"),
        ]
        probes = daemon._box_name_probes()
        with patch.object(
            orphan_guard,
            "_snapshot_all_process_entries_with_parent",
            return_value=entries,
        ):
            ordinary = probes["child_probe"]()
            stuck = probes["stuck_child_probe"]()
        self.assertEqual({row["pid"] for row in ordinary["processes"]}, {20})
        self.assertEqual(
            {row["pid"] for row in stuck["processes"]}, {20, 21, 22}
        )

    def test_orphan_guard_matches_only_exact_names(self) -> None:
        entries = [
            (10, "DayZDiag_x64.exe"),
            (11, "DayZServerMonitor_x64.exe"),
            (12, "DayZServerRetail_x64.exe"),
        ]
        with patch.object(
            orphan_guard, "_snapshot_all_process_entries", return_value=entries
        ):
            ordinary = orphan_guard.snapshot_processes_by_name(
                ["DayZDiag_x64.exe", "DayZServer_x64.exe"]
            )
        self.assertEqual([row["pid"] for row in ordinary["processes"]], [10])

    def test_stuck_probes_match_wildcard_variants(self) -> None:
        entries = [
            (10, "DayZDiag_x64.exe"),
            (11, "DayZServer_x64.exe"),
            (12, "DayZServerMonitor_x64.exe"),
            (13, "DayZServerRetail_x64.exe"),
            (14, "DayZ_x64.exe"),
        ]
        probes = daemon._box_name_probes()
        with patch.object(
            orphan_guard, "_snapshot_all_process_entries", return_value=entries
        ):
            stuck = probes["stuck_probe"]()
        self.assertEqual(
            {row["pid"] for row in stuck["processes"]}, {10, 11, 12, 13}
        )
        child_entries = [
            (20, 10, "CrashReporter.exe"),
            (21, 10, "CrashReporter_x64.exe"),
            (22, 10, "notepad.exe"),
        ]
        with patch.object(
            orphan_guard,
            "_snapshot_all_process_entries_with_parent",
            return_value=child_entries,
        ):
            children = probes["stuck_child_probe"]()
        self.assertEqual(
            {row["pid"] for row in children["processes"]}, {20, 21}
        )

    def test_unknown_ordinary_scan_is_not_child_scan_unknown_when_only_a_monitor_runs(
        self,
    ) -> None:
        # SOL-R2 regression 2: CrashReporterMonitor.exe alone must not make the
        # ordinary child probe unreadable.
        entries = [(30, 10, "CrashReporterMonitor.exe")]
        with patch.object(
            orphan_guard,
            "_snapshot_all_process_entries_with_parent",
            return_value=entries,
        ):
            ordinary = orphan_guard.snapshot_processes_with_parent(["CrashReporter.exe"])
        self.assertIs(ordinary["known"], True)
        self.assertEqual(ordinary["processes"], [])


class R3Fixture(unittest.TestCase):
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
        run = RunRecord(
            run_id=run_id,
            owner_session_id=owner_session,
            owner_lease_id=owner_lease,
            state=state,
            label="mod",
            mod="@Mod",
            profiles="profiles",
            mission="mission",
            processes=[record],
        )
        self.store.add(run)
        self.guard.snapshots[MANAGED_PID] = snapshot(record)
        self.diag.append({"pid": MANAGED_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)
        if dialog:
            self.fake.add_dialog(MANAGED_PID, 700, title="Compile error", text="boom")
        if abandon and owner_session is None:
            self.lifecycle.restore_ownerless_since(
                run_id, time.time() - 1000.0
            )
        return run

    def take_lease(self) -> str:
        status, acquired = self.coordinator.acquire(IDENTITY_A, "task")
        self.assertEqual(status, 200, acquired)
        return str(acquired["lease_id"])


class PublicationLockTest(R3Fixture):
    """Decision 1: publishing stuck never waits for the operation lock."""

    def test_box_occupancy_publishes_stuck_while_the_operation_lock_is_held(self) -> None:
        self.managed_run(
            owner_session="A",
            owner_lease="lease-A",
            state="RUNNING",
            abandon=False,
        )
        self.foreign_dialog(FOREIGN_PID_B, hwnd=701)
        outcome: dict[str, object] = {}
        finished: list[bool] = []

        def reader() -> None:
            outcome["box"] = self.lifecycle.box_occupancy(now=1000.0)
            finished.append(True)

        with self.lifecycle._operation_lock:
            import threading

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            thread.join(timeout=2.0)
        self.assertTrue(
            finished, "box_occupancy waited for _operation_lock while publishing stuck"
        )
        rows = outcome["box"]["stuck"]
        self.assertEqual({row["pid"] for row in rows}, {MANAGED_PID, FOREIGN_PID_B})
        managed = next(row for row in rows if row["pid"] == MANAGED_PID)
        self.assertIn("leased", managed)


class ManagedStopRouteTest(R3Fixture):
    """Decision 2: managed runs are closed through the stop_run route."""

    def _run(self) -> RunRecord:
        return self.store.get("run-stuck")

    def test_auto_close_of_a_managed_stuck_run_uses_stop_run(self) -> None:
        self.managed_run()
        box = self.lifecycle.box_occupancy(now=2000.0)
        self.assertEqual(box["stuck"][0]["owner"], "managed")
        self.assertEqual(box["stuck"][0]["run_id"], "run-stuck")

        actions = self.lifecycle.sweep_stuck_processes(now=2000.0 + 1000.0)
        self.assertEqual(len(actions), 1)
        outcome = actions[0]["outcome"]
        self.assertEqual(outcome["status"], "closed")
        self.assertEqual(outcome.get("via"), "stop_run")
        # The stuck module never touched the managed process itself.
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])
        # The stop_run route terminated it through the process guard.
        self.assertEqual(
            [record.pid for record in self.guard.terminate_calls], [MANAGED_PID]
        )
        self.assertEqual(self._run().state, "EXITED")

    def test_unstick_of_a_managed_stuck_run_uses_stop_run_and_keeps_evidence(self) -> None:
        self.managed_run()
        self.lifecycle.box_occupancy(now=2000.0)
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(result["evidence"]["pid"], MANAGED_PID)
        self.assertEqual(result["evidence"]["hwnd"], 700)
        self.assertIn("reporters", result["evidence"])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(
            [record.pid for record in self.guard.terminate_calls], [MANAGED_PID]
        )
        self.assertEqual(self._run().state, "EXITED")

    def test_managed_run_with_active_lease_is_never_touched(self) -> None:
        self.assertEqual(self.take_lease(), "lease-A")
        self.managed_run(
            owner_session="A", owner_lease="lease-A", state="RUNNING", abandon=False
        )
        box = self.lifecycle.box_occupancy(now=2000.0)
        self.assertIs(box["stuck"][0]["leased"], True)
        self.assertEqual(
            self.lifecycle.sweep_stuck_processes(now=2000.0 + 1000.0), []
        )
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "run_leased")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self._run().state, "RUNNING")

    def test_managed_run_when_another_session_holds_the_box_lease_is_box_busy(self) -> None:
        self.managed_run()
        self.lifecycle.box_occupancy(now=2000.0)
        self.assertEqual(self.take_lease(), "lease-A")
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "box_busy")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self._run().state, "RUNNING_IDLE")
        self.assertEqual(self.coordinator.queued_session_ids(), ())
        self.assertEqual(self.coordinator.box_queue_public(), [])

    def test_managed_crash_reporter_run_is_not_closed_by_the_stuck_module(self) -> None:
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=MANAGED_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": MANAGED_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        run = self.managed_run(dialog=False)
        run.processes.append(
            process_at(REPORTER_PID, stuck_box.iso_utc(CREATE_TIME + 5), "crash_reporter")
        )
        self.store.replace(run)
        self.guard.snapshots[REPORTER_PID] = snapshot(run.processes[-1])
        box = self.lifecycle.box_occupancy(now=2000.0)
        self.assertEqual(box["stuck"][0]["reason"], "crash_reporter")
        actions = self.lifecycle.sweep_stuck_processes(now=2000.0 + 1000.0)
        self.assertEqual(actions[0]["outcome"]["status"], "closed")
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual([post for post in self.fake.posts if post[0] == 800], [])


class ForeignRowReclassifiedTest(R3Fixture):
    """SOL-R2 P1-3: a PID that becomes managed is never closed as foreign."""

    def test_foreign_row_registered_mid_close_stops_without_terminating(self) -> None:
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)

        def register_run(hwnd, msg, *_rest) -> None:
            if msg != stuck_box.WM_COMMAND:
                return
            record = process_at(FOREIGN_PID, stuck_box.iso_utc(CREATE_TIME), "server")
            run = RunRecord(
                run_id="run-late",
                owner_session_id="A",
                owner_lease_id="lease-A",
                state="RUNNING",
                label="mod",
                mod="@Mod",
                profiles="profiles",
                mission="mission",
                processes=[record],
            )
            self.store.add(run)
            self.guard.snapshots[FOREIGN_PID] = snapshot(record)
            self.coordinator.acquire(IDENTITY_A, "task")

        self.fake.on_post.append(register_run)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(
            [post for post in self.fake.posts if post[1] == stuck_box.WM_CLOSE], []
        )


class CapturedReporterIdentityTest(R3Fixture):
    """Decision 3 and SOL-R2 P1-1: only the reporters captured at detection."""

    def test_detection_captures_the_reporter_identity_in_row_and_evidence(self) -> None:
        self.foreign_dialog()
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        # A parent without a terminal dialog so the reporter is the reason.
        self.fake.windows[:] = [
            window for window in self.fake.windows if window["pid"] != FOREIGN_PID
        ]
        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertEqual(row["reason"], "crash_reporter")
        self.assertEqual(
            row["reporters"],
            [
                {
                    "pid": REPORTER_PID,
                    "name": "CrashReporter.exe",
                    "create_time": stuck_box.iso_utc(CREATE_TIME + 5),
                    "image_path": REPORTER_PATH,
                }
            ],
        )
        action = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
        evidence = [
            __import__("json").loads(line)
            for line in journal.read_text(encoding="utf-8").splitlines()
        ]
        recorded = [line for line in evidence if line.get("event") == "stuck_evidence"]
        self.assertEqual(recorded[0]["reporters"], row["reporters"])
        self.assertEqual(action["status"], "closed")

    def test_reporter_pid_reused_by_another_crash_reporter_is_not_closed(self) -> None:
        # SOL-R2 P1-1: the original child exits; another CrashReporter.exe of
        # another instance receives the same PID during the wait.
        self.foreign_dialog()
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        self.fake.windows[:] = [
            window for window in self.fake.windows if window["pid"] != FOREIGN_PID
        ]
        self.lifecycle.box_occupancy(now=1000.0)
        import dataclasses

        fns = self.fake.as_fns()
        original_terminate = fns.terminate_process

        def terminate_and_swap(handle: int) -> bool:
            done = original_terminate(handle)
            if done:
                # The original child exits and another CrashReporter.exe of
                # another instance receives its PID before its WM_CLOSE.
                self.fake.processes[REPORTER_PID] = {
                    "image_path": OTHER_REPORTER_PATH,
                    "create_time": CREATE_TIME + 90.0,
                    "alive": True,
                }
            return done

        self.lifecycle.stuck_fns = dataclasses.replace(
            fns, terminate_process=terminate_and_swap
        )
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 800],
            [],
            "WM_CLOSE reached a different CrashReporter instance reusing the PID",
        )
        self.assertNotIn(REPORTER_PID, result["close"]["closed_reporters"])

    def test_reporter_appearing_after_detection_is_not_closed(self) -> None:
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)

        def spawn_reporter(hwnd, msg, *_rest) -> None:
            if msg == stuck_box.WM_COMMAND and not self.children:
                # A CrashReporter child appears only after detection.
                self.fake.add_process(
                    REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
                )
                self.children.append(
                    {
                        "pid": REPORTER_PID,
                        "ppid": FOREIGN_PID,
                        "name": "CrashReporter.exe",
                    }
                )
                self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")

        self.fake.on_post.append(spawn_reporter)
        self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 800], []
        )


class TerminalDialogTargetTest(R3Fixture):
    """Decision 4 and SOL-R2 P1-2: post only to the marked dialog's hwnd."""

    def test_close_targets_the_marked_dialog_not_the_first_enumerated(self) -> None:
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        # The plain dialog is enumerated first.
        self.fake.add_dialog(FOREIGN_PID, 700, title="Confirm", text="Continue?")
        self.fake.add_dialog(FOREIGN_PID, 701, title="Compile error", text="boom")
        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertEqual(row["reason"], "engine_dialog")
        self.assertEqual(row["hwnd"], 701)
        self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual([post for post in self.fake.posts if post[0] == 700], [])
        targeted = [post for post in self.fake.posts if post[0] == 701]
        self.assertTrue(targeted)
        self.assertEqual(targeted[0][1:3], (stuck_box.WM_COMMAND, stuck_box.IDABORT))

    def test_close_does_not_post_when_the_captured_dialog_lost_the_marker(self) -> None:
        self.foreign_dialog(FOREIGN_PID, hwnd=701)
        fake = self.fake
        box_window = next(
            window for window in fake.windows if window["hwnd"] == 701
        )
        # The marked dialog is replaced by a plain confirmation in place.
        box_window["text"] = "Confirm"
        box_window["children"] = [
            (7011, "Static", "Do you want to continue?"),
            (70199, "Button", "OK"),
        ]
        clock = FakeClock()
        outcome = stuck_box.close_stuck_process(
            _entry(FOREIGN_PID, hwnd=701),
            fns=fake.as_fns(),
            wait_s=1.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        self.assertEqual(outcome["status"], "dialog_changed")
        self.assertEqual(fake.posts, [])
        self.assertEqual(fake.terminated, [])

    def test_captured_hwnd_now_belonging_to_another_pid_is_not_posted(self) -> None:
        self.foreign_dialog(FOREIGN_PID, hwnd=701)
        fake = self.fake
        # The dialog is destroyed and the hwnd is now another process's window.
        for window in fake.windows:
            if window["hwnd"] == 701:
                window["pid"] = FOREIGN_PID_B
        clock = FakeClock()
        outcome = stuck_box.close_stuck_process(
            _entry(FOREIGN_PID, hwnd=701),
            fns=fake.as_fns(),
            wait_s=1.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        self.assertEqual(outcome["status"], "dialog_changed")
        self.assertEqual(fake.posts, [])
        self.assertEqual(fake.terminated, [])


class ReasonAuthorizationTest(R3Fixture):
    """Decision 5 and SOL-R2 P1-4: the same terminal reason authorizes each step."""

    def test_second_pid_turning_to_a_plain_dialog_is_not_stuck(self) -> None:
        self.foreign_dialog(FOREIGN_PID, hwnd=700)
        self.foreign_dialog(FOREIGN_PID_B, hwnd=701)
        self.lifecycle.box_occupancy(now=1000.0)

        def mutate_second(hwnd, msg, *_rest) -> None:
            if msg == stuck_box.WM_CLOSE:
                for window in self.fake.windows:
                    if window["hwnd"] == 701:
                        window["text"] = "Confirm"
                        window["children"] = [
                            (7011, "Static", "Do you want to continue?"),
                            (70199, "Button", "OK"),
                        ]

        self.fake.on_post.append(mutate_second)
        result = self.lifecycle.unstick_stuck(now=1001.0)
        by_pid = {
            int(item["pid"]): item["outcome"]["status"] for item in result["results"]
        }
        self.assertEqual(by_pid[FOREIGN_PID], "closed")
        self.assertEqual(by_pid[FOREIGN_PID_B], "not_stuck")
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 701], []
        )
        self.assertNotIn(FOREIGN_PID_B, self.fake.terminated)

    def test_escalation_stops_when_the_reason_changes_after_the_soft_close(self) -> None:
        self.foreign_dialog(FOREIGN_PID, hwnd=700)

        def mutate(hwnd, msg, *_rest) -> None:
            if msg == stuck_box.WM_CLOSE:
                for window in self.fake.windows:
                    if window["hwnd"] == 700:
                        window["text"] = "Confirm"
                        window["children"] = [
                            (7001, "Static", "Do you want to continue?"),
                            (70099, "Button", "OK"),
                        ]

        self.fake.on_post.append(mutate)
        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.fake.terminated, [])

    def test_explicit_pid_does_not_close_a_dialog_without_a_terminal_marker(self) -> None:
        self.foreign_dialog(
            FOREIGN_PID, hwnd=700, title="Confirm", text="Do you want to continue?"
        )
        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])


class ForeignTerminalReasonsTest(R3Fixture):
    """Decision 6: not_responding and crash_reporter still auto-close foreign."""

    def test_foreign_not_responding_closes_after_its_grace(self) -> None:
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_window(720, FOREIGN_PID, "DayZ")
        self.fake.hung.add(720)
        box = self.lifecycle.box_occupancy(now=1000.0)
        self.assertEqual(box["stuck"][0]["reason"], "not_responding")
        self.assertEqual(self.lifecycle.sweep_stuck_processes(now=1000.0 + 200.0), [])
        actions = self.lifecycle.sweep_stuck_processes(
            now=1000.0 + stuck_box.NOT_RESPONDING_GRACE_S + 1.0
        )
        self.assertEqual(actions[0]["outcome"]["status"], "closed")
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])

    def test_foreign_crash_reporter_auto_close_closes_only_captured_reporters(self) -> None:
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        self.fake.on_post.append(
            lambda hwnd, msg, *_rest: self.fake.processes[REPORTER_PID].__setitem__(
                "alive", False
            )
            if hwnd == 800 and msg == stuck_box.WM_CLOSE
            else None
        )
        box = self.lifecycle.box_occupancy(now=1000.0)
        self.assertEqual(box["stuck"][0]["reason"], "crash_reporter")
        actions = self.lifecycle.sweep_stuck_processes(
            now=1000.0 + stuck_box.CRASH_REPORTER_GRACE_S + 1.0
        )
        self.assertEqual(actions[0]["outcome"]["status"], "closed")
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])
        self.assertIn(REPORTER_PID, actions[0]["outcome"]["closed_reporters"])
        self.assertTrue(
            [post for post in self.fake.posts if post[0] == 800 and post[1] == stuck_box.WM_CLOSE]
        )


class DeadlineTest(R3Fixture):
    """Decision 7 and SOL-R2 P1-5: absolute deadline from request entry."""

    def test_client_timeout_is_ninety_seconds(self) -> None:
        self.assertEqual(stuck_box.UNSTICK_CLIENT_TIMEOUT_S, 90.0)
        from tests.client_helpers import _fixture_client_runtime
        from dayz_mcp.server import ServerConfig
        import asyncio

        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            auto_spawn_daemon=False,
            log_sink=lambda _message: None,
        )
        control = _fixture_client_runtime(config)._control
        seen: list[object] = []

        async def session_call(path, payload, *, timeout_s=None):
            seen.append(timeout_s)
            return {"status": "not_stuck"}

        with patch.object(control, "_session_call", new=session_call):
            asyncio.run(control.lifecycle_unstick(42))
        self.assertEqual(seen, [90.0])

    def _advancing_probe(self, seconds: float):
        def probe() -> dict[str, object]:
            self.clock.now += seconds
            return {"known": True, "processes": list(self.diag)}

        return probe

    def test_unstick_returns_deferred_at_the_absolute_deadline_not_after_waiting(
        self,
    ) -> None:
        # SOL-R2 P1-5: a probe that advances 5 s per scan, a persistent dialog,
        # accepted messages and a live PID used to terminate at t=65 s.
        self.foreign_dialog(FOREIGN_PID, hwnd=700)
        self.lifecycle.diag_probe = self._advancing_probe(5.0)
        started = self.clock.now
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1000.0)
        elapsed = self.clock.now - started
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(self.fake.terminated, [])
        self.assertLess(elapsed, stuck_box.UNSTICK_CLIENT_TIMEOUT_S)
        self.assertLessEqual(elapsed, stuck_box.UNSTICK_BATCH_BUDGET_S + 5.0)

    def test_batch_reports_deferred_for_what_it_did_not_reach(self) -> None:
        for pid, hwnd in ((FOREIGN_PID, 700), (FOREIGN_PID_B, 701), (FOREIGN_PID_C, 702)):
            self.foreign_dialog(pid, hwnd=hwnd)
        self.lifecycle.diag_probe = self._advancing_probe(5.0)
        started = self.clock.now
        result = self.lifecycle.unstick_stuck(now=1000.0)
        elapsed = self.clock.now - started
        by_pid = {
            int(item["pid"]): item["outcome"]["status"] for item in result["results"]
        }
        self.assertEqual(
            by_pid,
            {
                FOREIGN_PID: "deferred",
                FOREIGN_PID_B: "deferred",
                FOREIGN_PID_C: "deferred",
            },
        )
        self.assertEqual(self.fake.terminated, [])
        self.assertLess(elapsed, stuck_box.UNSTICK_CLIENT_TIMEOUT_S)

    def test_tool_description_documents_deferred(self) -> None:
        from tests.client_helpers import _fixture_client_runtime
        from dayz_mcp import server as server_module

        config = server_module.ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            auto_spawn_daemon=False,
            log_sink=lambda _message: None,
        )
        with patch.object(
            server_module, "ClientRuntime", return_value=_fixture_client_runtime(config)
        ):
            app, _built = server_module.build_app(config)
        tools = {tool.name: tool for tool in app._tool_manager.list_tools()}
        description = tools["dayz_test_unstick"].description or ""
        self.assertIn("deferred", description)


if __name__ == "__main__":
    unittest.main()
