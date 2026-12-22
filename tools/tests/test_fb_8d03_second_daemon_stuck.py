"""fb-20261221-235550-8d03: a second daemon must not close the main daemon's DayZ.

Since PR #580, every daemon runs stuck detection (box_occupancy), automatic
close after grace (sweep_stuck_processes via install_run_reaper), and manual
dayz_test_unstick. Each daemon only knows its own RunManifestStore; another
instance's active DayZ is recorded in shared_root/box-holder.<instance>.json.

Without checking box_holder, a second daemon classifies the main daemon's
managed DayZ as "foreign" and closes/terminates it after grace or on unstick.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import box_holder, stuck_box
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.server_cli import registration_name
from dayz_mcp.session_coordination import SessionCoordinator
from tests.process_lifecycle_helpers import AuditSink, FakeGuard, FakeLauncher
from tests.stuck_box_helpers import (
    CREATE_TIME,
    FakeClock,
    FakeStuckWin32,
    FOREIGN_PID,
    GAME_PATH,
    MANAGED_PID,
    REPORTER_PID,
)


MAIN_INSTANCE = registration_name(None)
SECOND_INSTANCE = registration_name("dev")
MAIN_DAEMON_PID = os.getpid() + 1000
MAIN_RUN_ID = "run-main-daemon-1"


class SecondDaemonStuckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.shared_root = self.root / "shared"
        self.shared_root.mkdir()
        self.game = self.root / "DayZ"
        self.game.mkdir()

        # Patch stuck_box.supported() so these tests run deterministically on
        # Linux as well as Windows (all Win32 calls are injected via FakeStuckWin32).
        supported_patch = patch.object(stuck_box, "supported", return_value=True)
        supported_patch.start()
        self.addCleanup(supported_patch.stop)

        shared_patch = patch.object(
            box_holder, "shared_root", return_value=self.shared_root
        )
        shared_patch.start()
        self.addCleanup(shared_patch.stop)

        own_patch = patch.object(
            box_holder, "own_name", return_value=SECOND_INSTANCE
        )
        own_patch.start()
        self.addCleanup(own_patch.stop)

        self.paths = RuntimePaths(
            self.root / "second-runtime",
            self.root / "second-runtime" / "audit",
            self.root / "second-runtime" / "coordination.json",
            self.root / "second-runtime" / "runs.json",
        )
        self.audit = AuditSink()
        self.clock = FakeClock()
        self.coordinator = SessionCoordinator(
            time_fn=self.clock.monotonic,
            wall_time_fn=lambda: CREATE_TIME + self.clock.now,
            token_fn=lambda: "token-second",
            id_fn=lambda: "lease-second",
            audit=self.audit,
        )
        self.store = RunManifestStore(self.paths)
        self.guard = FakeGuard()
        self.launcher = FakeLauncher()
        self.diag: list[dict[str, object]] = []
        self.children: list[dict[str, object]] = []
        self.fake = FakeStuckWin32()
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
            launcher=self.launcher,
            game_path=str(self.game),
            stuck_fns=self.fake.as_fns(),
            stuck_probe=lambda: {"known": True, "processes": list(self.diag)},
            stuck_child_probe=lambda: {
                "known": True,
                "processes": list(self.children),
            },
            stuck_wait_s=1.0,
            stuck_poll_s=0.1,
            stuck_sleep=self.clock.sleep,
            stuck_monotonic=self.clock.monotonic,
        )

    def _write_main_holder(
        self,
        *,
        pid: int = MANAGED_PID,
        created: float | None = CREATE_TIME,
        instance: str = MAIN_INSTANCE,
        run_id: str = MAIN_RUN_ID,
        daemon_pid: int = MAIN_DAEMON_PID,
    ) -> Path:
        record = {
            "version": box_holder.RECORD_VERSION,
            "instance": instance,
            "holder": "codex/main-session",
            "purpose": "antihack-test",
            "run_id": run_id,
            "processes": [{"pid": pid, "created": created}],
            "since": "2027-01-15T08:00:00Z",
            "daemon_pid": daemon_pid,
        }
        path = box_holder.record_path(self.shared_root, instance)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def _add_stuck_dialog_process(
        self, pid: int, *, hwnd: int = 700, create_time: float = CREATE_TIME
    ) -> None:
        self.fake.add_process(pid, GAME_PATH, create_time)
        self.fake.add_dialog(pid, hwnd=hwnd)
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})

    def test_sweep_does_not_close_main_daemon_stuck_dialog_after_grace(self) -> None:
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(MANAGED_PID)

        box = self.lifecycle.box_occupancy(now=1000.0)
        self.assertEqual(len(box["stuck"]), 1)
        row = box["stuck"][0]
        self.assertEqual(row["owner"], "managed")
        self.assertEqual(row["run_id"], MAIN_RUN_ID)
        self.assertNotIn("auto_close_at_utc", row)
        self.assertIn(MAIN_INSTANCE, str(row.get("hint", "")))

        closed = self.lifecycle.sweep_stuck_processes(
            now=1000.0 + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON)) + 10.0
        )
        self.assertEqual(closed, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_sweep_does_not_close_main_daemon_not_responding_after_grace(self) -> None:
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_window(800, MANAGED_PID, "DayZ", text="DayZ")
        self.fake.hung.add(800)
        self.diag.append({"pid": MANAGED_PID, "name": "DayZDiag_x64.exe"})

        box = self.lifecycle.box_occupancy(now=1000.0)
        self.assertEqual(len(box["stuck"]), 1)
        self.assertNotIn("auto_close_at_utc", box["stuck"][0])

        closed = self.lifecycle.sweep_stuck_processes(
            now=1000.0 + float(stuck_box.grace_for_reason(stuck_box.NOT_RESPONDING_REASON)) + 10.0
        )
        self.assertEqual(closed, [])
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_sweep_and_unstick_do_not_close_main_daemon_crash_reporter(self) -> None:
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_process(
            REPORTER_PID,
            r"C:\DayZ\CrashReporter.exe",
            CREATE_TIME + 5.0,
            ppid=MANAGED_PID,
        )
        self.fake.add_window(900, REPORTER_PID, "#32770", text="CrashReporter")
        self.diag.append({"pid": MANAGED_PID, "name": "DayZDiag_x64.exe"})
        self.children.append(
            {"pid": REPORTER_PID, "ppid": MANAGED_PID, "name": "CrashReporter.exe"}
        )

        closed = self.lifecycle.sweep_stuck_processes(
            now=1000.0 + float(stuck_box.grace_for_reason(stuck_box.CRASH_REPORTER_REASON)) + 10.0
        )
        self.assertEqual(closed, [])
        res = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1200.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_manual_unstick_returns_managed_run_for_main_daemon_process(self) -> None:
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(MANAGED_PID)

        res = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertIn(MAIN_INSTANCE, str(res.get("hint", "")))
        self.assertIn(MAIN_RUN_ID, str(res.get("hint", "")))
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_race_holder_published_before_first_win32_effect_blocks_close(self) -> None:
        # At initial scan time no box-holder exists yet; it appears right before
        # the first Win32 message (re-checked inside authorize_effect).
        self._add_stuck_dialog_process(MANAGED_PID, hwnd=700)
        self.lifecycle.box_occupancy(now=1000.0)

        # Simulate race: write holder after box_occupancy inside sweep/unstick
        # by hooking _append_stuck_journal.
        orig_journal = self.lifecycle._append_stuck_journal

        def journal_and_publish(record):
            self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
            return orig_journal(record)

        with patch.object(
            self.lifecycle, "_append_stuck_journal", side_effect=journal_and_publish
        ):
            res = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)

        self.assertEqual(res["status"], "managed_run")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_mixed_box_protects_main_daemon_and_still_closes_real_orphan(self) -> None:
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(MANAGED_PID, hwnd=700)
        self._add_stuck_dialog_process(FOREIGN_PID, hwnd=701)

        res = self.lifecycle.unstick_stuck(pid=None, now=1001.0)
        self.assertEqual(res["status"], "mixed")
        by_pid = {item["pid"]: item["outcome"]["status"] for item in res["results"]}
        self.assertEqual(by_pid[MANAGED_PID], "managed_run")
        self.assertEqual(by_pid[FOREIGN_PID], "closed")
        self.assertNotIn(MANAGED_PID, self.fake.terminated)
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_recycled_pid_with_mismatched_create_time_is_still_closed(self) -> None:
        self._write_main_holder(pid=FOREIGN_PID, created=CREATE_TIME - 3600.0)
        self._add_stuck_dialog_process(FOREIGN_PID, hwnd=701, create_time=CREATE_TIME)

        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_same_instance_name_different_daemon_pid_still_protects_main(self) -> None:
        # Even if a second daemon shares the default instance name (no --instance)
        # on another state dir, a box-holder record from another daemon_pid protects it.
        with patch.object(box_holder, "own_name", return_value=MAIN_INSTANCE):
            self._write_main_holder(
                pid=MANAGED_PID,
                created=CREATE_TIME,
                instance=MAIN_INSTANCE,
                daemon_pid=MAIN_DAEMON_PID,
            )
            self._add_stuck_dialog_process(MANAGED_PID, hwnd=700)
            res = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
            self.assertEqual(res["status"], "managed_run")
            self.assertEqual(self.fake.posts, [])
            self.assertEqual(self.fake.terminated, [])
