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

from dayz_mcp import box_holder, orphan_guard, stuck_box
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

        # The holder record names a live main daemon; its pid is a fixture,
        # not a process of this test host.
        alive_patch = patch.object(
            orphan_guard, "is_pid_alive", return_value=True
        )
        alive_patch.start()
        self.addCleanup(alive_patch.stop)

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

    def _add_crash_reporter(
        self,
        pid: int,
        *,
        reporter_pid: int,
        hwnd: int,
        create_time: float = CREATE_TIME,
    ) -> None:
        self.fake.add_process(pid, GAME_PATH, create_time)
        self.fake.add_process(
            reporter_pid,
            r"C:\DayZ\CrashReporter.exe",
            create_time + 5.0,
            ppid=pid,
        )
        self.fake.add_window(hwnd, reporter_pid, "#32770", text="CrashReporter")
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})
        self.children.append(
            {"pid": reporter_pid, "ppid": pid, "name": "CrashReporter.exe"}
        )

    def _assert_managed_and_not_closed(
        self, pid: int, *, now: float, after_grace: float
    ) -> None:
        box = self.lifecycle.box_occupancy(now=now)
        by_pid = {int(row["pid"]): row for row in box["stuck"] if "pid" in row}
        self.assertIn(pid, by_pid)
        row = by_pid[pid]
        self.assertEqual(row["owner"], "managed")
        self.assertNotIn("auto_close_at_utc", row)
        hint = str(row.get("hint") or "")
        self.assertNotIn('""', hint)
        self.assertNotEqual(hint, "stop run  from instance ")
        closed = self.lifecycle.sweep_stuck_processes(now=after_grace)
        self.assertFalse(any(item.get("pid") == pid for item in closed))
        self.assertNotIn(pid, self.fake.terminated)
        res = self.lifecycle.unstick_stuck(pid=pid, now=after_grace)
        self.assertEqual(res["status"], "managed_run")
        self.assertNotIn(pid, self.fake.terminated)
        self.assertNotIn('""', str(res.get("hint") or ""))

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
        self._add_crash_reporter(MANAGED_PID, reporter_pid=REPORTER_PID, hwnd=900)
        self._add_crash_reporter(FOREIGN_PID, reporter_pid=FOREIGN_PID + 1, hwnd=901)

        # First observation starts the grace timer; a single late sweep would
        # only start it, so a foreign CrashReporter could false-green.
        box = self.lifecycle.box_occupancy(now=1000.0)
        by_pid = {int(row["pid"]): row for row in box["stuck"] if "pid" in row}
        self.assertEqual(by_pid[MANAGED_PID]["owner"], "managed")
        self.assertNotIn("auto_close_at_utc", by_pid[MANAGED_PID])
        self.assertEqual(by_pid[FOREIGN_PID]["owner"], "foreign")
        self.assertIn("auto_close_at_utc", by_pid[FOREIGN_PID])
        self.assertEqual(self.lifecycle.sweep_stuck_processes(now=1000.0), [])
        self.assertEqual(self.fake.terminated, [])

        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.CRASH_REPORTER_REASON))
            + 10.0
        )
        closed = self.lifecycle.sweep_stuck_processes(now=past_grace)
        closed_pids = [item.get("pid") for item in closed]
        self.assertNotIn(MANAGED_PID, closed_pids)
        self.assertIn(FOREIGN_PID, closed_pids)
        self.assertNotIn(MANAGED_PID, self.fake.terminated)
        self.assertIn(FOREIGN_PID, self.fake.terminated)

        res = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=past_grace + 1.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertNotIn(MANAGED_PID, self.fake.terminated)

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

    def test_scan_error_fail_closed_does_not_close_main_daemon(self) -> None:
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(MANAGED_PID)
        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON))
            + 10.0
        )
        with patch.object(
            box_holder, "shared_root", side_effect=PermissionError("denied")
        ):
            self._assert_managed_and_not_closed(
                MANAGED_PID, now=1000.0, after_grace=past_grace
            )
            self.assertEqual(self.fake.posts, [])

    def test_record_cap_overflow_fail_closed_does_not_close_main_daemon(self) -> None:
        # 16 valid-named records sort before box-holder.dayz-mcp-z-main.json, so
        # the primary daemon's claim sits past MAX_RECORDS.
        for index in range(box_holder.MAX_RECORDS):
            filler = registration_name(f"t{index:02d}")
            self._write_main_holder(
                pid=8000 + index,
                created=CREATE_TIME,
                instance=filler,
                run_id=f"run-filler-{index}",
                daemon_pid=MAIN_DAEMON_PID + 1 + index,
            )
        overflow_instance = registration_name("z-main")
        self._write_main_holder(
            pid=MANAGED_PID,
            created=CREATE_TIME,
            instance=overflow_instance,
            run_id=MAIN_RUN_ID,
            daemon_pid=MAIN_DAEMON_PID,
        )
        self._add_stuck_dialog_process(MANAGED_PID)
        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON))
            + 10.0
        )
        self._assert_managed_and_not_closed(
            MANAGED_PID, now=1000.0, after_grace=past_grace
        )
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_permission_error_reading_holder_fail_closed_does_not_close_main(self) -> None:
        holder_path = self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(MANAGED_PID)
        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON))
            + 10.0
        )
        real_open = open

        def open_sharing_violation(file, *args, **kwargs):
            try:
                target = Path(file)
            except TypeError:
                target = None
            if target is not None and target == holder_path:
                raise PermissionError("sharing violation")
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", open_sharing_violation):
            self._assert_managed_and_not_closed(
                MANAGED_PID, now=1000.0, after_grace=past_grace
            )
            self.assertEqual(self.fake.posts, [])

    def test_directory_listing_permission_error_fail_closed_does_not_close_main(
        self,
    ) -> None:
        # Python 3.14 Path.glob swallows PermissionError and yields nothing, so
        # this test also stubs glob empty: kill-authority must not trust glob.
        self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(MANAGED_PID)
        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON))
            + 10.0
        )
        with patch.object(Path, "glob", return_value=iter(())):
            with patch.object(
                box_holder.os, "scandir", side_effect=PermissionError("denied")
            ):
                self._assert_managed_and_not_closed(
                    MANAGED_PID, now=1000.0, after_grace=past_grace
                )
                self.assertEqual(self.fake.posts, [])

    def test_missing_shared_root_listing_does_not_protect_unrelated_foreign(
        self,
    ) -> None:
        self._add_stuck_dialog_process(FOREIGN_PID, hwnd=701)
        with patch.object(Path, "glob", side_effect=FileNotFoundError("missing")):
            with patch.object(
                box_holder.os, "scandir", side_effect=FileNotFoundError("missing")
            ):
                res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)
        self.assertNotEqual(res["status"], "managed_run")

    def test_vanished_holder_is_skipped_and_does_not_protect_unrelated_foreign(
        self,
    ) -> None:
        holder_path = self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        self._add_stuck_dialog_process(FOREIGN_PID, hwnd=701)
        orig_list = box_holder._list_holder_paths

        def list_then_unlink(root):
            found = orig_list(root)
            holder_path.unlink(missing_ok=True)
            return found

        with patch.object(box_holder, "_list_holder_paths", list_then_unlink):
            res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)

        self.assertEqual(res["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)
        self.assertNotEqual(res["status"], "managed_run")

    def test_unknown_schema_version_holder_fail_closed_does_not_close_main(
        self,
    ) -> None:
        path = self._write_main_holder(pid=MANAGED_PID, created=CREATE_TIME)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["version"] = 999
        path.write_text(json.dumps(record), encoding="utf-8")
        self._add_stuck_dialog_process(MANAGED_PID)
        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON))
            + 10.0
        )
        self._assert_managed_and_not_closed(
            MANAGED_PID, now=1000.0, after_grace=past_grace
        )
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
