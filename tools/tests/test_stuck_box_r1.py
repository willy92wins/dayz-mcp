"""Round 1 review fixes for the stuck DayZ box: child identity, dialog
evidence, lease ownership, stuck revalidation, client timeout, journal
decoding and probe patterns.  Every Win32 call is injected.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import threading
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


def _entry(pid: int = FOREIGN_PID, reason: str = "engine_dialog") -> dict[str, object]:
    return {
        "pid": pid,
        "create_time": stuck_box.iso_utc(CREATE_TIME),
        "image_path": GAME_PATH,
        "image": "DayZDiag_x64.exe",
        "reason": reason,
        "owner": "foreign",
        "run_id": None,
    }


class ChildIdentityTest(unittest.TestCase):
    """P1-1: a reused PID or a reassigned PPID is not a CrashReporter child."""

    def test_control_a_real_reporter_child_is_still_detected(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_process(REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID)
        rows = [{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}]
        result = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}],
            child_rows=rows,
            fns=fake.as_fns(),
        )
        self.assertEqual([row["reason"] for row in result["stuck"]], ["crash_reporter"])

    def test_reused_child_pid_that_is_now_dayz_x64_is_not_a_crash_reporter(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        # The probe row was captured before the reporter exited; Windows gave
        # its pid to the owner's DayZ_x64.exe.
        fake.add_process(REPORTER_PID, OWNER_GAME_PATH, CREATE_TIME + 30)
        rows = [{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}]
        result = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}],
            child_rows=rows,
            fns=fake.as_fns(),
        )
        self.assertEqual(result["stuck"], [])

    def test_child_created_before_the_parent_is_not_a_crash_reporter(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        # An orphan reporter whose ppid now reads this healthy DayZDiag was
        # created before it: it cannot be its child.
        fake.add_process(REPORTER_PID, REPORTER_PATH, CREATE_TIME - 50, ppid=FOREIGN_PID)
        rows = [{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}]
        result = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}],
            child_rows=rows,
            fns=fake.as_fns(),
        )
        self.assertEqual(result["stuck"], [])

    def test_close_does_not_post_to_a_child_pid_reused_during_the_wait(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(FOREIGN_PID, 700, title="Compile error", text="boom")
        fake.add_process(REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID)
        fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")

        def reuse_reporter_pid(hwnd, msg, *_rest) -> None:
            if hwnd == 700 and msg == stuck_box.WM_COMMAND:
                fake.processes[REPORTER_PID] = {
                    "image_path": OWNER_GAME_PATH,
                    "create_time": CREATE_TIME + 90,
                    "alive": True,
                }

        fake.on_post.append(reuse_reporter_pid)
        clock = FakeClock()
        entry = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}],
            child_rows=[
                {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
            ],
            fns=fake.as_fns(),
        )["stuck"][0]
        outcome = stuck_box.close_stuck_process(
            entry,
            fns=fake.as_fns(),
            wait_s=1.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        self.assertEqual(
            [post for post in fake.posts if post[0] == 800],
            [],
            "WM_CLOSE must not reach a pid now owned by DayZ_x64.exe",
        )
        self.assertNotIn(REPORTER_PID, outcome["closed_reporters"])


class DialogEvidenceTest(unittest.TestCase):
    """P1-2: only a terminal engine error dialog enables the forced close."""

    def test_terminal_markers_in_title_or_text_are_engine_dialog(self) -> None:
        cases = [
            ("Compile error", "boom", "engine_dialog"),
            ("Error", "Can't compile \"World\" script module!", "engine_dialog"),
            ("Error", "Can't compile mission init script", "engine_dialog"),
            ("DayZ", "Assertion failed: value > 0", "engine_dialog"),
            ("DayZ", "Script error in module World", "engine_dialog"),
            ("DayZ", "Fatal error", "engine_dialog"),
            ("DayZ", "Crash while loading", "engine_dialog"),
            ("Confirm", "Do you want to continue?", "dialog"),
            ("Loading", "Please wait", "dialog"),
        ]
        for title, text, expected in cases:
            with self.subTest(title=title, text=text):
                fake = FakeStuckWin32()
                fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
                fake.add_dialog(FOREIGN_PID, 700, title=title, text=text)
                result = stuck_box.detect_stuck(
                    [{"pid": FOREIGN_PID, "owner": "foreign"}], fns=fake.as_fns()
                )
                self.assertEqual(
                    [row["reason"] for row in result["stuck"]],
                    [expected],
                )

    def test_unknown_dialog_hint_has_no_auto_close(self) -> None:
        hint = stuck_box.stuck_box_hint(
            {
                "stuck": [
                    {
                        "pid": 42,
                        "image": "DayZDiag_x64.exe",
                        "owner": "foreign",
                        "run_id": None,
                        "reason": "dialog",
                        "title": "Confirm",
                        "text": "Do you want to continue?",
                    }
                ]
            }
        )
        assert hint is not None
        self.assertIn("stuck: dialog", hint)
        self.assertIn("dayz_test_unstick(pid=42)", hint)
        self.assertNotIn("daemon closes", hint)


class LifecycleFixture(unittest.TestCase):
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

    def managed_run(self, *, run_id: str = "run-lease", state: str = "RUNNING") -> RunRecord:
        record = process_at(MANAGED_PID, stuck_box.iso_utc(CREATE_TIME), "client")
        run = RunRecord(
            run_id=run_id,
            owner_session_id="A",
            owner_lease_id="lease-A",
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
        self.fake.add_dialog(MANAGED_PID, 700, title="Compile error", text="boom")
        return run

    def take_lease(self) -> str:
        status, acquired = self.coordinator.acquire(IDENTITY_A, "task")
        self.assertEqual(status, 200, acquired)
        return str(acquired["lease_id"])


class DialogBehaviourTest(LifecycleFixture):
    def test_unknown_dialog_is_published_without_auto_close_and_never_auto_closed(self) -> None:
        self.foreign_dialog(title="Confirm", text="Do you want to continue?")
        box = self.lifecycle.box_occupancy(now=1000.0)
        rows = box["stuck"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "dialog")
        self.assertNotIn("auto_close_at_utc", rows[0])
        self.assertEqual(
            self.lifecycle.sweep_stuck_processes(now=1000.0 + 100_000.0), []
        )
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_unstick_without_pid_and_with_pid_skip_a_dialog_without_marker(self) -> None:
        # R3 decisions 4 and 5: a plain dialog carries no terminal marker, so
        # no close is authorized even when its pid is named.
        self.foreign_dialog(title="Confirm", text="Do you want to continue?")
        self.lifecycle.box_occupancy(now=1000.0)
        skipped = self.lifecycle.unstick_stuck(now=1001.0)
        self.assertEqual(skipped["status"], "not_stuck")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        forced = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1002.0)
        self.assertEqual(forced["status"], "not_stuck")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_unstick_without_pid_still_closes_a_terminal_dialog(self) -> None:
        self.foreign_dialog(title="Compile error", text="Maximum arguments count 16 exceeded")
        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(now=1001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])


class LeaseOwnershipTest(LifecycleFixture):
    def test_leased_run_is_published_leased_and_the_sweep_leaves_it_alone(self) -> None:
        self.assertEqual(self.take_lease(), "lease-A")
        self.managed_run()
        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertIs(row["leased"], True)
        self.assertEqual(
            self.lifecycle.sweep_stuck_processes(now=1000.0 + 500.0), []
        )
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)["status"], "run_leased")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_unstick_returns_run_leased_for_a_leased_run(self) -> None:
        self.take_lease()
        self.managed_run()
        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
        self.assertEqual(result["status"], "run_leased")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
        self.assertFalse(journal.exists())

    def test_lease_taken_before_the_action_blocks_the_destructive_step(self) -> None:
        # R3 decision 2 + R4 decision 3: a managed row goes through the stop_run
        # route; another session holding the box lease with an ownerless run
        # answers box_busy and leaves nothing in the queue.
        record = process_at(MANAGED_PID, stuck_box.iso_utc(CREATE_TIME), "server")
        run = RunRecord(
            run_id="run-stuck",
            owner_session_id=None,
            owner_lease_id=None,
            state="RUNNING_IDLE",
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
        self.fake.add_dialog(MANAGED_PID, 700, title="Compile error", text="boom")
        self.lifecycle.restore_ownerless_since("run-stuck", 1.0)
        box = self.lifecycle.box_occupancy(now=1000.0)
        self.assertIs(box["stuck"][0]["leased"], False)
        self.assertEqual(self.take_lease(), "lease-A")
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
        self.assertEqual(result["status"], "box_busy")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING_IDLE")
        self.assertEqual(self.coordinator.queued_session_ids(), ())


class StuckRevalidationTest(LifecycleFixture):
    def test_close_stops_when_the_process_recovers_between_soft_close_and_escalation(self) -> None:
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)

        def recover(hwnd, msg, *_rest) -> None:
            if hwnd == 700 and msg == stuck_box.WM_CLOSE:
                self.fake.windows[:] = [
                    window for window in self.fake.windows if window["pid"] != FOREIGN_PID
                ]

        self.fake.on_post.append(recover)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.fake.terminated, [])
        self.assertTrue(
            [post for post in self.fake.posts if post[1] == stuck_box.WM_CLOSE]
        )

    def test_close_does_not_post_when_the_process_is_no_longer_stuck_before_the_first_message(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(FOREIGN_PID, 700)
        clock = FakeClock()
        outcome = stuck_box.close_stuck_process(
            _entry(),
            fns=fake.as_fns(),
            still_stuck=lambda: False,
            wait_s=1.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        self.assertEqual(outcome["status"], "not_stuck")
        self.assertEqual(fake.posts, [])
        self.assertEqual(fake.terminated, [])

    def test_batch_unstick_skips_a_pid_that_recovered_while_the_first_was_closed(self) -> None:
        self.foreign_dialog(FOREIGN_PID, hwnd=700)
        self.foreign_dialog(FOREIGN_PID_B, hwnd=701)
        self.lifecycle.box_occupancy(now=1000.0)
        fns = self.fake.as_fns()
        original_terminate = fns.terminate_process

        def terminate_and_recover_b(handle: int) -> bool:
            result = original_terminate(handle)
            if result:
                self.fake.windows[:] = [
                    window
                    for window in self.fake.windows
                    if window["pid"] != FOREIGN_PID_B
                ]
            return result

        self.lifecycle.stuck_fns = dataclasses.replace(
            fns, terminate_process=terminate_and_recover_b
        )
        result = self.lifecycle.unstick_stuck(now=1001.0)
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])
        by_pid = {
            int(item["pid"]): item["outcome"]["status"] for item in result["results"]
        }
        self.assertEqual(by_pid, {FOREIGN_PID: "closed", FOREIGN_PID_B: "not_stuck"})
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 701],
            [],
        )


class UnstickTimeoutTest(LifecycleFixture):
    def test_client_timeout_covers_the_whole_sequence_of_one_pid(self) -> None:
        from tests.client_helpers import _fixture_client_runtime
        from dayz_mcp.server import ServerConfig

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
            import asyncio

            asyncio.run(control.lifecycle_unstick(42))
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0])
        self.assertGreaterEqual(float(seen[0]), 45.0)

    def test_unstick_batch_is_bounded_and_reports_each_pid(self) -> None:
        self.lifecycle = self.make_lifecycle(wait_s=15.0)
        for pid, hwnd in ((FOREIGN_PID, 700), (FOREIGN_PID_B, 701), (FOREIGN_PID_C, 702)):
            self.foreign_dialog(pid, hwnd=hwnd)
            self.fake.add_window(hwnd + 100, pid, "DayZ")
        self.lifecycle.box_occupancy(now=1000.0)
        started = self.clock.now
        result = self.lifecycle.unstick_stuck(now=1001.0)
        elapsed = self.clock.now - started
        self.assertLessEqual(elapsed, 45.0)
        self.assertEqual(
            {int(item["pid"]) for item in result["results"]},
            {FOREIGN_PID, FOREIGN_PID_B, FOREIGN_PID_C},
        )
        by_pid = {
            int(item["pid"]): item["outcome"]["status"] for item in result["results"]
        }
        self.assertEqual(by_pid[FOREIGN_PID], "closed")
        self.assertEqual(by_pid[FOREIGN_PID_B], "deferred")
        self.assertEqual(by_pid[FOREIGN_PID_C], "deferred")
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])


class JournalDecodeTest(LifecycleFixture):
    def test_corrupt_utf8_line_is_degraded_and_valid_entries_survive(self) -> None:
        journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
        journal.parent.mkdir(parents=True, exist_ok=True)
        valid = {
            "event": "stuck_closed",
            "pid": 123,
            "create_time": "c",
            "image": "DayZDiag_x64.exe",
            "image_path": GAME_PATH,
            "run_id": None,
            "owner": "foreign",
            "reason": "engine_dialog",
            "title": "Compile error",
            "text": "boom",
            "trigger": "auto",
            "ts_utc": "2026-01-01T00:00:00.000000Z",
            "outcome": {
                "status": "closed",
                "steps": [],
                "closed_reporters": [],
                "terminated": True,
            },
        }
        journal.write_bytes(
            json.dumps(valid).encode("utf-8")
            + b"\n"
            + b'{"event":"stuck_closed","text":"\xc3'
        )
        lifecycle = self.make_lifecycle()
        box = lifecycle.box_occupancy(now=1000.0)
        closed = box["stuck_closed"]
        self.assertEqual([item["pid"] for item in closed], [123])
        self.assertTrue(
            any(
                event.get("event") == "stuck_journal_degraded"
                for event in self.audit.events
            ),
            self.audit.events,
        )


class ProbePatternTest(unittest.TestCase):
    def test_stuck_candidate_probe_matches_dayzserver_variants(self) -> None:
        entries = [
            (10, "DayZDiag_x64.exe"),
            (11, "DayZServer_x64.exe"),
            (12, "DayZServerRetail_x64.exe"),
            (13, "DayZ_x64.exe"),
        ]
        probes = daemon._box_name_probes()
        with patch.object(orphan_guard, "_snapshot_all_process_entries", return_value=entries):
            result = probes["stuck_probe"]()
        self.assertEqual(
            {row["name"] for row in result["processes"]},
            {"DayZDiag_x64.exe", "DayZServer_x64.exe", "DayZServerRetail_x64.exe"},
        )

    def test_stuck_child_probe_matches_crashreporter_variants(self) -> None:
        entries = [
            (20, 10, "CrashReporter.exe"),
            (21, 10, "CrashReporter_x64.exe"),
            (22, 10, "notepad.exe"),
        ]
        probes = daemon._box_name_probes()
        with patch.object(
            orphan_guard, "_snapshot_all_process_entries_with_parent", return_value=entries
        ):
            result = probes["stuck_child_probe"]()
        self.assertEqual({row["pid"] for row in result["processes"]}, {20, 21})

    def test_daemon_probes_use_the_wildcard_patterns(self) -> None:
        probes = daemon._box_name_probes()
        self.assertIs(probes["stuck_probe"], daemon._stuck_candidates_probe)
        self.assertIs(probes["stuck_child_probe"], daemon._stuck_children_probe)
        entries = [
            (10, "DayZDiag_x64.exe"),
            (11, "DayZServerMonitor_x64.exe"),
        ]
        with patch.object(
            orphan_guard, "_snapshot_all_process_entries", return_value=entries
        ):
            ordinary = probes["diag_probe"]()
        self.assertEqual([row["pid"] for row in ordinary["processes"]], [10])


class ReaperLogSinkTest(unittest.TestCase):
    def test_reaper_survives_a_log_sink_that_raises_after_the_sweep(self) -> None:
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls = {"reap": 0}

        class FakeLifecycle:
            def reap_dead_runs(self_inner) -> list[str]:
                calls["reap"] += 1
                if calls["reap"] >= 2:
                    stop.set()
                return []

            def sweep_stuck_processes(self_inner) -> list[dict[str, object]]:
                return [{"pid": 7}]

        def log(message: str) -> None:
            if "stuck processes closed" in message:
                raise RuntimeError("log sink down")

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, log=log, stop=stop
        )
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(calls["reap"], 2)


if __name__ == "__main__":
    unittest.main()
