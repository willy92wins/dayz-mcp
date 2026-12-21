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
    snapshot,
)

FOREIGN_PID = 4242
MANAGED_PID = 5151
REPORTER_PID = 6363
GAME_PATH = r"C:\DayZ\DayZDiag_x64.exe"
SERVER_PATH = r"C:\DayZ\DayZServer_x64.exe"
OWNER_GAME_PATH = r"C:\DayZ\DayZ_x64.exe"
CREATE_TIME = 1_800_000_000.0
SERVER_CREATE_TIME = 1_800_000_100.0


@contextlib.contextmanager
def _admitted():
    yield True


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


@contextlib.contextmanager
def _admitted_patch():
    admission = patch.object(lifecycle_module, "box_admission", _admitted)
    admission.start()
    try:
        yield
    finally:
        admission.stop()


class FakeStuckWin32:
    """Injectable Win32: processes with identity, windows with classes/text."""

    def __init__(self) -> None:
        self.processes: dict[int, dict[str, object]] = {}
        self.windows: list[dict[str, object]] = []
        self.hung: set[int] = set()
        self.posts: list[tuple[int, int, int, int]] = []
        self.terminated: list[int] = []
        self.handles: dict[int, int] = {}
        self.identity_overrides: dict[int, dict[str, object]] = {}
        self.on_post: list = []
        self._next_handle = 100

    def add_process(
        self,
        pid: int,
        image_path: str,
        create_time: float,
        *,
        alive: bool = True,
    ) -> None:
        self.processes[pid] = {
            "image_path": image_path,
            "create_time": create_time,
            "alive": alive,
        }

    def add_window(
        self,
        hwnd: int,
        pid: int,
        cls: str,
        *,
        text: str = "",
        visible: bool = True,
        children: list[tuple[int, str, str]] | None = None,
    ) -> None:
        self.windows.append(
            {
                "hwnd": hwnd,
                "pid": pid,
                "class": cls,
                "text": text,
                "visible": visible,
                "children": list(children or []),
            }
        )

    def add_dialog(
        self,
        pid: int,
        hwnd: int = 700,
        *,
        title: str = "Compile error",
        text: str = 'Can\'t compile "World" script module!',
        visible: bool = True,
        extra_static: tuple[str, ...] = (),
    ) -> None:
        children = [(hwnd * 10 + 1, "Static", text)]
        children.extend(
            (hwnd * 10 + 2 + index, "Static", value)
            for index, value in enumerate(extra_static)
        )
        children.append((hwnd * 10 + 99, "Button", "Abort"))
        self.add_window(
            hwnd, pid, "#32770", text=title, visible=visible, children=children
        )

    def _window(self, hwnd: int) -> dict[str, object] | None:
        for window in self.windows:
            if window["hwnd"] == hwnd:
                return window
        for window in self.windows:
            for child in window["children"]:
                if child[0] == hwnd:
                    return {"hwnd": hwnd, "pid": window["pid"], "class": child[1], "text": child[2], "visible": True}
        return None

    def _identity(self, pid: int) -> dict[str, object]:
        record = dict(self.processes.get(pid, {}))
        override = self.identity_overrides.get(pid)
        if override:
            record.update(override)
        return record

    def as_fns(self) -> StuckWin32Fns:
        def enum_windows(callback):
            for window in list(self.windows):
                if not window["visible"]:
                    continue
                if not callback(window["hwnd"]):
                    return False
            return True

        def window_pid(hwnd: int) -> int:
            window = self._window(hwnd)
            return int(window["pid"]) if window is not None else 0

        def is_visible(hwnd: int) -> bool:
            window = self._window(hwnd)
            return bool(window and window.get("visible", True))

        def class_name(hwnd: int) -> str:
            window = self._window(hwnd)
            return str(window["class"]) if window is not None else ""

        def window_text(hwnd: int) -> str:
            window = self._window(hwnd)
            return str(window["text"]) if window is not None else ""

        def enum_child_windows(hwnd: int) -> list[int]:
            window = self._window(hwnd)
            if window is None:
                return []
            return [int(child[0]) for child in window.get("children", [])]

        def is_hung(hwnd: int) -> bool:
            return hwnd in self.hung

        def post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
            self.posts.append((hwnd, msg, wparam, lparam))
            for callback in list(self.on_post):
                callback(hwnd, msg, wparam, lparam)
            return True

        def open_process(pid: int) -> int | None:
            record = self.processes.get(pid)
            if record is None or not record.get("alive"):
                return None
            handle = self._next_handle
            self._next_handle += 1
            self.handles[handle] = pid
            return handle

        def process_create_time(handle: int) -> float | None:
            pid = self.handles.get(handle)
            if pid is None:
                return None
            return float(self._identity(pid).get("create_time", 0.0))

        def process_image_path(handle: int) -> str | None:
            pid = self.handles.get(handle)
            if pid is None:
                return None
            return str(self._identity(pid).get("image_path", ""))

        def terminate_process(handle: int) -> bool:
            pid = self.handles.get(handle)
            if pid is None or pid not in self.processes:
                return False
            self.terminated.append(pid)
            self.processes[pid]["alive"] = False
            return True

        def close_handle(handle: int) -> None:
            self.handles.pop(handle, None)

        def process_alive(pid: int) -> bool:
            record = self.processes.get(pid)
            return bool(record and record.get("alive"))

        return StuckWin32Fns(
            enum_windows=enum_windows,
            window_pid=window_pid,
            is_visible=is_visible,
            class_name=class_name,
            window_text=window_text,
            enum_child_windows=enum_child_windows,
            is_hung=is_hung,
            post_message=post_message,
            open_process=open_process,
            process_create_time=process_create_time,
            process_image_path=process_image_path,
            terminate_process=terminate_process,
            close_handle=close_handle,
            process_alive=process_alive,
        )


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
        fake.add_process(REPORTER_PID, r"C:\DayZ\CrashReporter.exe", CREATE_TIME + 5)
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
        entry = {
            "pid": FOREIGN_PID,
            "create_time": stuck_box.iso_utc(CREATE_TIME),
            "image_path": GAME_PATH,
            "image": "DayZDiag_x64.exe",
            "reason": "engine_dialog",
            "owner": "foreign",
            "run_id": None,
        }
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
        fake.add_process(REPORTER_PID, r"C:\DayZ\CrashReporter.exe", CREATE_TIME + 5)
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
        entry = {
            "pid": FOREIGN_PID,
            "create_time": stuck_box.iso_utc(CREATE_TIME),
            "image_path": GAME_PATH,
            "image": "DayZDiag_x64.exe",
            "reason": "engine_dialog",
            "owner": "foreign",
            "run_id": None,
        }
        outcome = stuck_box.close_stuck_process(
            entry,
            fns=fake.as_fns(),
            child_rows=[{"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}],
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
        entry = {
            "pid": FOREIGN_PID,
            "create_time": stuck_box.iso_utc(CREATE_TIME),
            "image_path": GAME_PATH,
            "image": "DayZDiag_x64.exe",
            "reason": "engine_dialog",
            "owner": "foreign",
            "run_id": None,
        }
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

    def test_managed_run_stuck_is_closed_and_retired(self) -> None:
        record = process(MANAGED_PID, "client")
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

        # Mark the guard snapshot gone once the stuck close terminates the process.
        fns = self.fake.as_fns()
        original_terminate = fns.terminate_process

        def terminate_with_guard_cleanup(handle: int) -> bool:
            result = original_terminate(handle)
            if result:
                self.guard.snapshots[MANAGED_PID] = {
                    "pid": MANAGED_PID,
                    "error": "process_not_found",
                    "exit_code": 4,
                }
                # A dead process leaves the diag scan.
                self.diag[:] = [
                    row for row in self.diag if row.get("pid") != MANAGED_PID
                ]
            return result

        self.lifecycle.stuck_fns = dataclasses.replace(
            fns, terminate_process=terminate_with_guard_cleanup
        )

        box = self._box(2000.0)
        self.assertEqual(box["stuck"][0]["owner"], "managed")
        self.assertEqual(box["stuck"][0]["run_id"], "run-stuck")
        actions = self.lifecycle.sweep_stuck_processes(now=2000.0 + 1000.0)
        self.assertEqual(actions[0]["outcome"]["status"], "closed")
        self.assertTrue(actions[0]["outcome"]["managed_run_retired"])
        self.assertEqual(self.store.get("run-stuck").state, "EXITED")
        self.assertEqual(self._box(2000.0 + 1001.0)["occupied"], False)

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
