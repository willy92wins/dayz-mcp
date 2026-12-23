"""Stuck DayZ processes: detect engine dialogs, hangs and crash reporters, and
close them after their grace.  Every Win32 call is injected: no real windows
or processes are involved.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import loopback, process_lifecycle as lifecycle_module, stuck_box
from dayz_mcp.box_occupancy import _session_status_blocked_on
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
    _derive_box,
    _BoxProbes,
    _BoxSnapshot,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from dayz_mcp.stuck_box import StuckWin32Fns
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
    process,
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
    OWNER_GAME_PATH,
    REPORTER_PID,
    SERVER_CREATE_TIME,
    SERVER_PATH,
)




@contextlib.contextmanager
def _admitted():
    yield True



@contextlib.contextmanager
def _admitted_patch():
    admission = patch.object(lifecycle_module, "box_admission", _admitted)
    admission.start()
    try:
        yield
    finally:
        admission.stop()


CONSOLE_TITLE = "DayZ Console version (64bit) 1.30.164484.93 : port 2302"


class ServerConsoleTest(unittest.TestCase):
    """fb-20261222-202436-5fc7: the console of a DayZDiag -server is a visible
    #32770 with one RichEdit20A child, so a healthy server was reported as stuck
    and its owner was told to stop it. Classes and title read from a live server."""

    def setUp(self) -> None:
        self.fake = FakeStuckWin32()
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)

    def _console(self, *, title: str = CONSOLE_TITLE, child: str = "RichEdit20A") -> None:
        self.fake.add_window(
            900, MANAGED_PID, "#32770", text=title, children=[(901, child, "")]
        )

    def _rows(self) -> list[dict[str, object]]:
        rows = [{"pid": MANAGED_PID, "owner": "managed", "run_id": "r-1"}]
        return stuck_box.detect_stuck(
            rows, fns=self.fake.as_fns(), now=CREATE_TIME + 120.0
        )["stuck"]

    def test_a_healthy_server_is_not_stuck(self) -> None:
        self._console()
        self.assertEqual(self._rows(), [])

    def test_an_engine_error_next_to_the_console_is_reported(self) -> None:
        self._console()
        self.fake.add_window(
            910,
            MANAGED_PID,
            "#32770",
            text="Error",
            children=[(911, "Static", "Can't compile \"World\" script module!")],
        )
        (row,) = self._rows()
        self.assertEqual((row["reason"], row["hwnd"]), ("engine_dialog", 910))

    def test_another_dialog_next_to_the_console_is_reported_with_its_own_text(self) -> None:
        self._console()
        self.fake.add_window(
            910, MANAGED_PID, "#32770", text="Warning", children=[(911, "Static", "No file")]
        )
        (row,) = self._rows()
        self.assertEqual(
            (row["reason"], row["title"], row["text"]), ("dialog", "Warning", "No file")
        )

    def test_a_hung_console_is_still_not_responding(self) -> None:
        self._console()
        self.fake.hung.add(900)
        (row,) = self._rows()
        self.assertEqual(row["reason"], "not_responding")

    def test_the_title_alone_or_the_child_alone_is_not_the_console(self) -> None:
        for change in ({"child": "Static"}, {"title": "DayZ"}):
            with self.subTest(change):
                self.fake.windows.clear()
                self._console(**change)
                (row,) = self._rows()
                self.assertEqual(row["reason"], "dialog")

    def test_an_error_text_in_the_console_itself_is_reported(self) -> None:
        self.fake.add_window(
            900,
            MANAGED_PID,
            "#32770",
            text=CONSOLE_TITLE,
            children=[(901, "RichEdit20A", ""), (902, "Static", "Fatal error")],
        )
        (row,) = self._rows()
        self.assertEqual(row["reason"], "engine_dialog")

    def test_the_hint_for_an_unknown_dialog_asks_to_read_it_first(self) -> None:
        hint = stuck_box.managed_run_hint("r-1", stuck_box.DIALOG_REASON)
        self.assertEqual(
            hint,
            "read the dialog; only if it is an error, call dayz_test_stop(run_id=r-1)",
        )
        self.assertEqual(
            stuck_box.managed_run_hint("r-1", stuck_box.ENGINE_DIALOG_REASON),
            "call dayz_test_stop(run_id=r-1)",
        )


class StartupWindowTest(unittest.TestCase):
    """A starting DayZDiag shows a visible #32770 titled "DayZ" without text, so a
    process that was only loading was reported as stuck. Read from a live start:
    client splash 0.2-9.5 s, server splash 0.2-7.0 s, server console with that
    title 7.1-15.9 s."""

    def setUp(self) -> None:
        self.fake = FakeStuckWin32()
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)

    def _rows(self, age: float) -> list[dict[str, object]]:
        rows = [{"pid": MANAGED_PID, "owner": "managed", "run_id": "r-1"}]
        return stuck_box.detect_stuck(
            rows, fns=self.fake.as_fns(), now=CREATE_TIME + age
        )["stuck"]

    def test_the_splash_of_a_starting_process_is_not_stuck(self) -> None:
        self.fake.add_window(
            900, MANAGED_PID, "#32770", text="DayZ", children=[(901, "Button", "")]
        )
        self.assertEqual(self._rows(0.15), [])
        self.assertEqual(self._rows(stuck_box.STARTUP_MAX_AGE_S), [])

    def test_the_server_console_before_its_title_is_not_stuck(self) -> None:
        self.fake.add_window(
            900, MANAGED_PID, "#32770", text="DayZ", children=[(901, "RichEdit20A", "")]
        )
        self.assertEqual(self._rows(7.2), [])

    def test_a_splash_that_stays_is_reported(self) -> None:
        self.fake.add_window(900, MANAGED_PID, "#32770", text="DayZ")
        (row,) = self._rows(stuck_box.STARTUP_MAX_AGE_S + 1.0)
        self.assertEqual((row["reason"], row["title"]), ("dialog", "DayZ"))

    def test_a_creation_time_in_the_future_does_not_hide_it(self) -> None:
        self.fake.add_window(900, MANAGED_PID, "#32770", text="DayZ")
        (row,) = self._rows(-5.0)
        self.assertEqual(row["reason"], "dialog")

    def test_a_dialog_with_text_or_another_title_is_reported_at_once(self) -> None:
        for title, text, reason in (
            ("DayZ", "Addon needs another addon", "dialog"),
            ("DayZ", "Can't compile \"World\" script module!", "engine_dialog"),
            ("Warning", "", "dialog"),
        ):
            with self.subTest(title=title, text=text):
                self.fake.windows.clear()
                self.fake.add_window(
                    900, MANAGED_PID, "#32770", text=title, children=[(901, "Static", text)]
                )
                (row,) = self._rows(0.15)
                self.assertEqual(row["reason"], reason)

    def test_another_dialog_next_to_the_splash_is_reported(self) -> None:
        self.fake.add_window(900, MANAGED_PID, "#32770", text="DayZ")
        self.fake.add_window(
            910, MANAGED_PID, "#32770", text="Warning", children=[(911, "Static", "No file")]
        )
        (row,) = self._rows(0.15)
        self.assertEqual((row["reason"], row["title"]), ("dialog", "Warning"))


class StuckBoxModuleTest(unittest.TestCase):
    def test_dialog_title_and_static_text_are_capped_at_500(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(
            FOREIGN_PID,
            700,
            title="T" * 800,
            text="X" * 700,
            extra_static=("Second static",),
        )
        dialogs = stuck_box.list_dialogs(FOREIGN_PID, fake.as_fns())
        self.assertEqual(len(dialogs), 1)
        self.assertEqual(len(dialogs[0]["title"]), 500)
        self.assertEqual(len(dialogs[0]["text"]), 500)
        self.assertTrue(dialogs[0]["title"].startswith("TTTT"))

    def test_static_text_only_reads_static_controls(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(FOREIGN_PID, 700, title="Err", text="body", extra_static=("more",))
        dialogs = stuck_box.list_dialogs(FOREIGN_PID, fake.as_fns())
        self.assertIn("body", dialogs[0]["text"])
        self.assertIn("more", dialogs[0]["text"])
        self.assertNotIn("Abort", dialogs[0]["text"])

    def test_dayz_x64_with_dialog_is_ignored(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(900, OWNER_GAME_PATH, CREATE_TIME)
        fake.add_dialog(900)
        fns = fake.as_fns()
        result = stuck_box.detect_stuck(
            [{"pid": 900, "owner": "foreign"}], fns=fns
        )
        self.assertEqual(result, {"known": True, "stuck": []})

    def test_dayz_be_and_unrelated_images_are_not_candidates(self) -> None:
        for name in ("DayZ_x64.exe", "DayZ_BE.exe", "DayZServer.exe", "notepad.exe"):
            with self.subTest(name=name):
                self.assertFalse(stuck_box.is_stuck_candidate_image(name))
        for name in ("DayZDiag_x64.exe", "DayZServer_x64.exe", "DayZServerRetail_x64.exe"):
            with self.subTest(name=name):
                self.assertTrue(stuck_box.is_stuck_candidate_image(name))

    def test_detects_dialog_on_foreign_and_managed_processes(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(FOREIGN_PID, 700, title="Compile error", text="boom")
        fake.add_process(MANAGED_PID, SERVER_PATH, SERVER_CREATE_TIME)
        fake.add_dialog(MANAGED_PID, 701, title="Server dialog", text="halt")
        result = stuck_box.detect_stuck(
            [
                {"pid": FOREIGN_PID, "owner": "foreign"},
                {"pid": MANAGED_PID, "owner": "managed", "run_id": "run-1"},
            ],
            fns=fake.as_fns(),
        )
        self.assertTrue(result["known"])
        by_pid = {row["pid"]: row for row in result["stuck"]}
        self.assertEqual(by_pid[FOREIGN_PID]["reason"], "engine_dialog")
        self.assertEqual(by_pid[FOREIGN_PID]["title"], "Compile error")
        self.assertEqual(by_pid[FOREIGN_PID]["text"], "boom")
        self.assertEqual(by_pid[FOREIGN_PID]["create_time"], stuck_box.iso_utc(CREATE_TIME))
        self.assertEqual(by_pid[FOREIGN_PID]["image"], "DayZDiag_x64.exe")
        self.assertIsNone(by_pid[FOREIGN_PID]["run_id"])
        self.assertEqual(by_pid[FOREIGN_PID]["owner"], "foreign")
        self.assertEqual(by_pid[MANAGED_PID]["owner"], "managed")
        self.assertEqual(by_pid[MANAGED_PID]["run_id"], "run-1")
        self.assertEqual(by_pid[MANAGED_PID]["image"], "DayZServer_x64.exe")

    def test_not_responding_uses_is_hung_on_main_window(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_window(711, FOREIGN_PID, "DayZ")
        fake.hung.add(711)
        result = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}], fns=fake.as_fns()
        )
        rows = result["stuck"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "not_responding")
        self.assertEqual(rows[0]["title"], "")
        self.assertEqual(rows[0]["text"], "")

    def test_crash_reporter_child_is_detected(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_process(
            REPORTER_PID, r"C:\DayZ\CrashReporter.exe", CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        rows = [{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}]
        result = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}],
            child_rows=rows,
            fns=fake.as_fns(),
        )
        rows_out = result["stuck"]
        self.assertEqual(len(rows_out), 1)
        self.assertEqual(rows_out[0]["reason"], "crash_reporter")
        other_child = [{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "notepad.exe"}]
        self.assertEqual(
            stuck_box.detect_stuck(
                [{"pid": FOREIGN_PID, "owner": "foreign"}],
                child_rows=other_child,
                fns=fake.as_fns(),
            )["stuck"],
            [],
        )

    def test_close_sequence_posts_command_then_close_then_windows_then_terminates(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(FOREIGN_PID, 700, title="Compile error", text="boom")
        fake.add_window(720, FOREIGN_PID, "DayZ")
        clock = FakeClock()
        fns = fake.as_fns()
        entry = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}], fns=fns
        )["stuck"][0]
        outcome = stuck_box.close_stuck_process(
            entry,
            fns=fns,
            wait_s=2.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        self.assertEqual(outcome["status"], "closed")
        self.assertTrue(outcome["terminated"])
        dialog_posts = [post for post in fake.posts if post[0] == 700]
        self.assertEqual(dialog_posts[0][1:3], (stuck_box.WM_COMMAND, stuck_box.IDABORT))
        self.assertEqual(dialog_posts[1][1], stuck_box.WM_CLOSE)
        window_closes = [post for post in fake.posts if post[0] == 720]
        self.assertTrue(window_closes)
        self.assertTrue(all(post[1] == stuck_box.WM_CLOSE for post in window_closes))
        self.assertEqual(fake.terminated, [FOREIGN_PID])
        steps = [step["step"] for step in outcome["steps"]]
        self.assertIn("dialog", steps)
        self.assertIn("terminate", steps)
        self.assertLess(steps.index("dialog"), steps.index("terminate"))

    def test_close_closes_crash_reporter_children_by_wm_close_only(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_process(
            REPORTER_PID, r"C:\DayZ\CrashReporter.exe", CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        fake.add_dialog(FOREIGN_PID, 700)
        # WM_CLOSE ends the reporter; the fake only models one post.
        fake.on_post.append(
            lambda hwnd, msg, *_rest: fake.processes[REPORTER_PID].__setitem__(
                "alive", False
            )
            if hwnd == 800 and msg == stuck_box.WM_CLOSE
            else None
        )
        clock = FakeClock()
        entry = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}],
            child_rows=[{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}],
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
        reporter_posts = [post for post in fake.posts if post[0] == 800]
        self.assertTrue(reporter_posts)
        self.assertTrue(all(post[1] == stuck_box.WM_CLOSE for post in reporter_posts))
        self.assertNotIn(REPORTER_PID, fake.terminated)
        self.assertIn(REPORTER_PID, outcome["closed_reporters"])

    def test_identity_change_between_steps_stops_action(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_dialog(FOREIGN_PID, 700)
        # After the identity check passes, the dialog scan opens with a reused pid.
        calls = {"n": 0}

        def change() -> None:
            calls["n"] += 1
            if calls["n"] >= 1:
                fake.identity_overrides[FOREIGN_PID] = {
                    "create_time": CREATE_TIME + 999.0
                }

        fake.on_post.append(lambda *_args: change())
        clock = FakeClock()
        entry = stuck_box.detect_stuck(
            [{"pid": FOREIGN_PID, "owner": "foreign"}], fns=fake.as_fns()
        )["stuck"][0]
        outcome = stuck_box.close_stuck_process(
            entry,
            fns=fake.as_fns(),
            wait_s=1.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        self.assertEqual(outcome["status"], "identity_changed")
        self.assertEqual(fake.terminated, [])
        self.assertEqual(len([post for post in fake.posts if post[1] == stuck_box.WM_CLOSE]), 0)

    def test_changed_identity_before_first_step_does_not_touch(self) -> None:
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME + 50.0)
        fake.add_dialog(FOREIGN_PID, 700)
        entry = {
            "pid": FOREIGN_PID,
            "create_time": stuck_box.iso_utc(CREATE_TIME),
            "image_path": GAME_PATH,
            "image": "DayZDiag_x64.exe",
            "reason": "engine_dialog",
            "owner": "foreign",
            "run_id": None,
            "hwnd": 700,
            "reporters": [],
        }
        outcome = stuck_box.close_stuck_process(entry, fns=fake.as_fns())
        self.assertEqual(outcome["status"], "identity_changed")
        self.assertEqual(fake.posts, [])
        self.assertEqual(fake.terminated, [])

    def test_hint_names_reason_pid_and_unstick_tool(self) -> None:
        self.assertIsNone(stuck_box.stuck_box_hint({"stuck": []}))
        box = {
            "stuck": [
                {
                    "pid": 42,
                    "image": "DayZDiag_x64.exe",
                    "owner": "foreign",
                    "run_id": None,
                    "reason": "engine_dialog",
                    "title": "Compile error",
                    "text": "Can't compile World",
                    "auto_close_at_utc": "2026-12-21T10:02:00.000000Z",
                }
            ]
        }
        hint = stuck_box.stuck_box_hint(box)
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("stuck: engine_dialog", hint)
        self.assertIn("pid=42", hint)
        self.assertIn("dayz_test_unstick(pid=42)", hint)


class StuckBoxLifecycleTest(unittest.TestCase):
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
        self.coordinator = SessionCoordinator(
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
        self.clock = FakeClock()
        self.lifecycle = ProcessLifecycle(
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
            stuck_wait_s=1.0,
            stuck_poll_s=0.5,
            stuck_sleep=self.clock.sleep,
            stuck_monotonic=self.clock.monotonic,
        )

    def _foreign_dialog(self, pid: int = FOREIGN_PID) -> None:
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(pid, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(pid, 700, title="Compile error", text="Maximum arguments count 16 exceeded")

    def _box(self, now: float) -> dict[str, object]:
        return self.lifecycle.box_occupancy(now=now)

    def test_foreign_dialog_publishes_stuck_and_closes_after_grace(self) -> None:
        self._foreign_dialog()
        box = self._box(1000.0)
        stuck = box["stuck"]
        self.assertEqual(len(stuck), 1)
        row = stuck[0]
        self.assertEqual(row["pid"], FOREIGN_PID)
        self.assertEqual(row["reason"], "engine_dialog")
        self.assertEqual(row["owner"], "foreign")
        self.assertIsNone(row["run_id"])
        self.assertEqual(row["image"], "DayZDiag_x64.exe")
        self.assertEqual(row["title"], "Compile error")
        self.assertEqual(row["create_time"], stuck_box.iso_utc(CREATE_TIME))
        self.assertEqual(row["first_seen_utc"], stuck_box.iso_utc(1000.0))
        self.assertEqual(
            row["auto_close_at_utc"],
            stuck_box.iso_utc(1000.0 + stuck_box.ENGINE_DIALOG_GRACE_S),
        )
        self.assertIn("stuck: engine_dialog", lifecycle_module._wait_hint(box))
        self.assertIn("stuck: engine_dialog", _session_status_blocked_on({"box": box}) or "")

        # Before the grace: published only, no action.
        actions = self.lifecycle.sweep_stuck_processes(now=1000.0 + 119.0)
        self.assertEqual(actions, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self._box(1000.0 + 119.0)["stuck"][0]["first_seen_utc"], stuck_box.iso_utc(1000.0))

        # Past the grace: the daemon closes it.
        actions = self.lifecycle.sweep_stuck_processes(
            now=1000.0 + stuck_box.ENGINE_DIALOG_GRACE_S + 1.0
        )
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["outcome"]["status"], "closed")
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])
        self.assertEqual(self._box(1000.0 + 400.0)["stuck"], [])
        closed = self._box(1000.0 + 400.0)["stuck_closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["pid"], FOREIGN_PID)
        self.assertEqual(closed[0]["reason"], "engine_dialog")
        self.assertEqual(closed[0]["outcome"]["status"], "closed")
        journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
        lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        evidence = [line for line in lines if line.get("event") == "stuck_evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["pid"], FOREIGN_PID)
        self.assertEqual(evidence[0]["title"], "Compile error")
        self.assertEqual(evidence[0]["text"], "Maximum arguments count 16 exceeded")
        outcomes = [line for line in lines if line.get("event") == "stuck_closed"]
        self.assertEqual(outcomes[0]["outcome"]["status"], "closed")

    def test_dialog_under_grace_is_only_published(self) -> None:
        self._foreign_dialog()
        self._box(5000.0)
        self.assertEqual(self.lifecycle.sweep_stuck_processes(now=5000.0 + 30.0), [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        box = self._box(5000.0 + 30.0)
        self.assertEqual(len(box["stuck"]), 1)
        self.assertEqual(box["stuck_closed"], [])

    def test_dayz_x64_with_dialog_is_ignored(self) -> None:
        self.diag.append({"pid": 900, "name": "DayZ_x64.exe"})
        self.fake.add_process(900, OWNER_GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(900)
        box = self._box(1000.0)
        self.assertEqual(box["stuck"], [])
        self.assertEqual(self.lifecycle.sweep_stuck_processes(now=2000.0), [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_identity_changed_before_close_does_not_act(self) -> None:
        self._foreign_dialog()
        self._box(1000.0)
        # Between the first posted message and the next identity check, the
        # pid belongs to another process (reused): the close must stop.
        self.fake.on_post.append(
            lambda *_args: self.fake.identity_overrides.__setitem__(
                FOREIGN_PID, {"create_time": CREATE_TIME + 42.0}
            )
        )
        actions = self.lifecycle.sweep_stuck_processes(now=1000.0 + 200.0)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["outcome"]["status"], "identity_changed")
        self.assertEqual(self.fake.terminated, [])
        self.assertFalse(
            [post for post in self.fake.posts if post[1] == stuck_box.WM_CLOSE]
        )
        closed = self._box(1000.0 + 200.0)["stuck_closed"]
        self.assertEqual(closed[-1]["outcome"]["status"], "identity_changed")

    def test_unstick_not_stuck_does_nothing(self) -> None:
        journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
        result = self.lifecycle.unstick_stuck(pid=777)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertFalse(journal.exists())

    def test_unstick_acts_at_once_and_reports_steps(self) -> None:
        self._foreign_dialog()
        self._box(1000.0)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1000.0 + 1.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(self.fake.terminated, [FOREIGN_PID])
        self.assertEqual(result["evidence"]["pid"], FOREIGN_PID)
        self.assertEqual(result["evidence"]["reason"], "engine_dialog")
        self.assertTrue(any(step.get("step") == "dialog" for step in result["steps"]))
        journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
        self.assertTrue(journal.exists())
        closed = self._box(1000.0 + 5.0)["stuck_closed"]
        self.assertEqual(closed[-1]["trigger"], "unstick")

    def test_unstick_unsupported_off_windows(self) -> None:
        with patch.object(stuck_box, "supported", lambda: False):
            result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID)
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_managed_run_stuck_is_published_and_never_closed_by_this_module(self) -> None:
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

        box = self._box(2000.0)
        row = box["stuck"][0]
        self.assertEqual(row["owner"], "managed")
        self.assertEqual(row["run_id"], "run-stuck")
        self.assertEqual(row["reason"], "engine_dialog")
        self.assertEqual(row["text"], "boom")
        self.assertEqual(row["hint"], "call dayz_test_stop(run_id=run-stuck)")
        self.assertEqual(
            self.lifecycle.sweep_stuck_processes(now=2000.0 + 1000.0), []
        )
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(result["hint"], "call dayz_test_stop(run_id=run-stuck)")
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING_IDLE")
        # The stuck module neither terminates nor posts to a managed process.
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.guard.terminate_calls, [])

    def test_loopback_route_and_derive_box_publish_stuck(self) -> None:
        self.assertEqual(loopback.LIFECYCLE_ROUTES.get("/lifecycle/unstick"), "unstick")
        snapshot_box = _BoxSnapshot(
            clock=10.0, runs=(), activity={}, unknown=frozenset(), revision=1
        )
        probes = _BoxProbes(
            foreign=(),
            ports_in_use=(),
            scan_known=True,
            stuck=(
                {
                    "pid": 1,
                    "reason": "engine_dialog",
                    "image": "DayZDiag_x64.exe",
                    "owner": "foreign",
                    "run_id": None,
                    "title": "t",
                    "text": "x",
                    "create_time": "c",
                },
            ),
        )
        box = _derive_box(snapshot_box, probes)
        self.assertEqual(len(box["stuck"]), 1)


if __name__ == "__main__":
    unittest.main()
