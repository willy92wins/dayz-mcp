"""#585: follow-ups to the box-holder records of #584.

Injected Win32, process guard, clock and shared folder. No real process or
shared box-holder file is read or written.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import box_holder, daemon, orphan_guard, stuck_box
from dayz_mcp import process_lifecycle as lifecycle_module
from dayz_mcp.instance_fence import format_creation_time_utc
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    ProcessRecord,
    RunManifestStore,
    RunRecord,
    _utc_epoch,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.server_cli import registration_name
from dayz_mcp.session_coordination import (
    ClientIdentity,
    SessionCoordinator,
)
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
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
from tests._tiers import slow_test

MAIN_INSTANCE = registration_name(None)
SECOND_INSTANCE = registration_name("dev")
MAIN_DAEMON_PID = os.getpid() + 1000
MAIN_RUN_ID = "run-main-daemon-1"
IDENTITY = ClientIdentity(
    "unknown", 11, 1, "2026-07-15T00:00:00Z", "A", "owner"
)


@contextmanager
def _admitted():
    yield True


class Issue585Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.shared_root = self.root / "shared"
        self.shared_root.mkdir()
        self.game = self.root / "DayZ"
        self.game.mkdir()
        (self.game / "DayZDiag_x64.exe").write_bytes(b"")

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

        admission = patch.object(lifecycle_module, "box_admission", _admitted)
        admission.start()
        self.addCleanup(admission.stop)

        self.alive_calls: list[int] = []
        self.alive_result = True
        self.alive_error: BaseException | None = None

        def _is_alive(pid: int) -> bool:
            self.alive_calls.append(int(pid))
            if self.alive_error is not None:
                raise self.alive_error
            return bool(self.alive_result)

        alive_patch = patch.object(
            orphan_guard, "is_pid_alive", side_effect=_is_alive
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

    def _write_holder(
        self,
        *,
        instance: str = MAIN_INSTANCE,
        rows: list[dict[str, object]] | None = None,
        run_id: str = MAIN_RUN_ID,
        daemon_pid: int = MAIN_DAEMON_PID,
        name: str | None = None,
        raw: str | None = None,
    ) -> Path:
        if rows is None:
            rows = [{"pid": MANAGED_PID, "created": CREATE_TIME}]
        record = {
            "version": box_holder.RECORD_VERSION,
            "instance": instance,
            "holder": "unknown/main-session",
            "purpose": "antihack-test",
            "run_id": run_id,
            "processes": rows,
            "since": "2027-01-15T08:00:00Z",
            "daemon_pid": daemon_pid,
        }
        path = box_holder.record_path(
            self.shared_root, name if name is not None else instance
        )
        path.write_text(
            raw if raw is not None else json.dumps(record), encoding="utf-8"
        )
        return path

    def _own_path(self, name: str | None = None) -> Path:
        return box_holder.record_path(
            self.shared_root, name if name is not None else SECOND_INSTANCE
        )

    def _add_stuck_dialog_process(
        self,
        pid: int,
        *,
        hwnd: int = 700,
        create_time: float = CREATE_TIME,
    ) -> None:
        self.fake.add_process(pid, GAME_PATH, create_time)
        self.fake.add_dialog(pid, hwnd=hwnd)
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})

    def _foreign_dialog(self, pid: int = FOREIGN_PID, *, hwnd: int = 701) -> None:
        self._add_stuck_dialog_process(pid, hwnd=hwnd)

    def _holder_audit_rows(self, run_id: str | None = None) -> list[dict[str, object]]:
        return [
            event
            for event in self.audit.events
            if event.get("event") == "lifecycle_box_holder_publish"
            and (run_id is None or event.get("run_id") == run_id)
        ]


class R1StartupWindowTest(Issue585Fixture):
    def test_recovered_launch_intent_publishes_the_holder_record(self) -> None:
        instance = "11111111-1111-4111-8111-111111111111"
        profiles = self.root / "profiles"
        profiles.mkdir()
        (profiles / "dayz_mcp.json").write_text(
            json.dumps({"instance": instance}), encoding="utf-8"
        )
        run_id = "run-recovered-1"
        created_epoch = 1_800_000_500.0
        command_hash = "c" * 64
        executable_hash = "a" * 64
        pid = 7777
        self.store.add(
            RunRecord(
                run_id,
                "sess-recover-1",
                "lease-recover-1",
                "STARTING",
                "label",
                "@Mod",
                str(profiles),
                "mission",
                [],
                starting_phase="spawning",
            )
        )
        self.guard.snapshots[pid] = {
            "pid": pid,
            "creation_time_utc": format_creation_time_utc(created_epoch),
            "executable_sha256": executable_hash,
            "command_line_sha256": command_hash,
            "identity_scheme": "psutil-argv-v2",
            "identity_complete": True,
            "exit_code": 0,
        }
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})
        intent = {
            "version": 1,
            "run_id": run_id,
            "role": "client",
            "instance": instance,
            "profiles": str(profiles),
            "command_line_sha256": command_hash,
            "owner_session_id": "sess-recover-1",
            "owner_lease_id": "lease-recover-1",
            "not_before_utc": format_creation_time_utc(created_epoch - 5.0),
        }
        self.paths.runs_path.with_name("launch-intent.json").write_text(
            json.dumps(intent), encoding="utf-8"
        )

        outcome = self.lifecycle.recover_launch_intent()

        self.assertEqual(outcome.get("launch_intent"), "recovered", outcome)
        self.assertEqual(self.store.get(run_id).state, "RUNNING")
        path = self._own_path()
        self.assertTrue(path.exists(), "recovered process left no holder record")
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["run_id"], run_id)
        self.assertEqual(
            record["processes"],
            [{"pid": pid, "created": created_epoch}],
        )


class R2FailedPublicationTest(Issue585Fixture):
    def _live_run(self) -> RunRecord:
        record = process(7001, "client")
        run = RunRecord(
            "run-live-1",
            "sess-live-1",
            "lease-live-1",
            "RUNNING",
            "label",
            "@Mod",
            "profiles",
            "mission",
            [record],
        )
        self.store.add(run)
        return run

    def test_periodic_republish_restores_a_missing_or_wrong_record(self) -> None:
        run = self._live_run()
        record = run.processes[0]
        self.assertFalse(self._own_path().exists())

        self.lifecycle.refresh_box_holders()

        data = json.loads(self._own_path().read_text(encoding="utf-8"))
        self.assertEqual(data["run_id"], "run-live-1")
        self.assertEqual(
            data["processes"],
            [
                {
                    "pid": record.pid,
                    "created": _utc_epoch(record.creation_time_utc),
                }
            ],
        )

        self._write_holder(
            instance=SECOND_INSTANCE,
            rows=[{"pid": 999999, "created": CREATE_TIME}],
            run_id="run-other",
            daemon_pid=MAIN_DAEMON_PID + 1,
        )
        self.lifecycle.refresh_box_holders()
        data = json.loads(self._own_path().read_text(encoding="utf-8"))
        self.assertEqual(data["run_id"], "run-live-1")
        self.assertEqual(
            [row["pid"] for row in data["processes"]], [record.pid]
        )

    def test_only_the_first_publish_failure_of_a_run_is_audited(self) -> None:
        self._live_run()
        with patch.object(box_holder, "publish", return_value=False):
            self.lifecycle.refresh_box_holders()
            self.lifecycle.refresh_box_holders()

        rows = self._holder_audit_rows("run-live-1")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["reason"], "publish_failed")
        self.assertEqual(rows[0]["decision"], "degraded")

    def test_a_failed_publish_does_not_fail_the_launch(self) -> None:
        status, acquired = self.coordinator.acquire(IDENTITY, "lifecycle")
        self.assertEqual(status, 200)
        launched = process(self.launcher.pid)
        self.guard.snapshots[launched.pid] = snapshot(launched)
        request = {
            "argv": [str(self.game / "DayZDiag_x64.exe"), "-mission=test"],
            "cwd": str(self.game),
            "role": "client",
            "window_style": "normal",
            "label": "gate",
            "mod": "@SameMod",
            "profiles": "profiles",
            "mission": "test",
        }
        with patch.object(box_holder, "publish", return_value=False):
            result = self.lifecycle.start_run(
                IDENTITY, acquired["lease_token"], request
            )

        self.assertTrue(result.get("ok"), result)
        run_id = str(result.get("run_id") or "")
        row = self.store.get(run_id)
        self.assertIsNotNone(row, result)
        assert row is not None
        self.assertEqual(row.state, "RUNNING")
        rows = self._holder_audit_rows(run_id)
        self.assertEqual(len(rows), 1, rows)

    def test_the_daemon_tick_calls_the_refresh(self) -> None:
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls: list[int] = []

        class FakeLifecycle:
            def reap_dead_runs(self_inner) -> list[str]:
                return []

            def refresh_box_holders(self_inner) -> None:
                calls.append(1)
                stop.set()

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, stop=stop
        )
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(calls)


class R3DeadDaemonRecordTest(Issue585Fixture):
    @property
    def grace(self) -> float:
        return float(stuck_box.GRACE_BY_REASON[stuck_box.ENGINE_DIALOG_REASON])

    def _open_holder(self, *, created: float | None = CREATE_TIME) -> None:
        self._write_holder(
            rows=[{"pid": MANAGED_PID, "created": created}]
        )
        self._add_stuck_dialog_process(MANAGED_PID)

    def test_owner_alive_keeps_protecting_the_process(self) -> None:
        self.alive_result = True
        self._open_holder()

        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2000.0)

        self.assertEqual(result["status"], "managed_run")
        self.assertIn(MAIN_DAEMON_PID, self.alive_calls)
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_owner_gone_below_grace_still_protects(self) -> None:
        self.alive_result = False
        self._open_holder()
        before = 1000.0

        self.lifecycle.box_occupancy(now=before)
        result = self.lifecycle.unstick_stuck(
            pid=MANAGED_PID, now=before + self.grace - 1.0
        )

        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(self.fake.terminated, [])
        self.assertIn(MAIN_DAEMON_PID, self.alive_calls)

    def test_owner_gone_past_grace_is_closed_by_explicit_unstick(self) -> None:
        self.alive_result = False
        self._open_holder()
        before = 1000.0

        self.lifecycle.box_occupancy(now=before)
        result = self.lifecycle.unstick_stuck(
            pid=MANAGED_PID, now=before + self.grace + 1.0
        )

        self.assertEqual(result["status"], "closed")
        self.assertIn(MANAGED_PID, self.fake.terminated)
        self.assertIn(MAIN_DAEMON_PID, self.alive_calls)

    def test_owner_gone_past_grace_is_closed_by_the_tick(self) -> None:
        self.alive_result = False
        self._open_holder()
        before = 1000.0

        self.lifecycle.box_occupancy(now=before)
        closed = self.lifecycle.sweep_stuck_processes(
            now=before + self.grace + 1.0
        )

        self.assertTrue(
            any(item.get("pid") == MANAGED_PID for item in closed), closed
        )
        self.assertIn(MANAGED_PID, self.fake.terminated)

    def test_owner_back_before_grace_resets_the_count(self) -> None:
        self._open_holder()
        self.alive_result = False
        self.lifecycle.box_occupancy(now=1000.0)
        self.alive_result = True
        self.lifecycle.box_occupancy(now=1050.0)
        self.alive_result = False
        self.lifecycle.box_occupancy(now=1100.0)

        protected = self.lifecycle.box_occupancy(now=1200.0)
        row = next(row for row in protected["stuck"] if row.get("pid") == MANAGED_PID)
        self.assertEqual(row["owner"], "managed")

        result = self.lifecycle.unstick_stuck(
            pid=MANAGED_PID, now=1100.0 + self.grace + 1.0
        )
        self.assertEqual(result["status"], "closed")
        self.assertIn(MANAGED_PID, self.fake.terminated)

    def test_owner_gone_without_creation_time_does_not_protect(self) -> None:
        self.alive_result = False
        self._open_holder(created=None)

        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)

        self.assertEqual(result["status"], "closed")
        self.assertIn(MANAGED_PID, self.fake.terminated)

    def test_a_failing_liveness_query_counts_as_alive(self) -> None:
        self.alive_result = False
        self.alive_error = OSError("access denied")
        self._open_holder()

        self.lifecycle.box_occupancy(now=1000.0)
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=9000.0)

        self.assertEqual(result["status"], "managed_run")
        self.assertIn(MAIN_DAEMON_PID, self.alive_calls)
        self.assertEqual(self.fake.terminated, [])


class R4InvalidNamedRecordTest(Issue585Fixture):
    INVALID_NAME = "DayZ MCP"

    def _invalid_file(self, content: object) -> Path:
        if isinstance(content, str):
            raw = content
        else:
            raw = json.dumps(content)
        return self._write_holder(
            instance=self.INVALID_NAME,
            name=self.INVALID_NAME,
            rows=[{"pid": 999999, "created": CREATE_TIME}],
            raw=raw,
        )

    def _record_mentioning(self, pid: int) -> dict[str, object]:
        return {
            "version": 1,
            "instance": self.INVALID_NAME,
            "holder": "someone",
            "purpose": "test",
            "run_id": "run-bad",
            "processes": [{"pid": pid, "created": CREATE_TIME}],
            "since": "2027-01-15T08:00:00Z",
            "daemon_pid": MAIN_DAEMON_PID,
        }

    def test_invalid_name_not_mentioning_the_pid_is_ignored(self) -> None:
        self._invalid_file(self._record_mentioning(FOREIGN_PID + 100))
        self._foreign_dialog(FOREIGN_PID)

        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)

        self.assertEqual(result["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_invalid_name_mentioning_the_pid_blocks_with_file_hint(self) -> None:
        self._invalid_file(self._record_mentioning(FOREIGN_PID))
        self._foreign_dialog(FOREIGN_PID)

        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)

        self.assertEqual(result["status"], "managed_run")
        hint = str(result.get("hint") or "")
        self.assertIn(f"box-holder.{self.INVALID_NAME}.json", hint)
        self.assertNotIn(str(self.shared_root), hint)
        self.assertEqual(self.fake.terminated, [])

    def test_unreadable_invalid_named_record_names_the_file(self) -> None:
        self._invalid_file("{not json")
        self._foreign_dialog(FOREIGN_PID)

        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)

        self.assertEqual(result["status"], "managed_run")
        hint = str(result.get("hint") or "")
        self.assertIn(f"box-holder.{self.INVALID_NAME}.json", hint)
        self.assertEqual(self.fake.terminated, [])

    def test_unreadable_valid_named_record_names_the_file(self) -> None:
        self._write_holder(
            instance=registration_name("other"),
            name=registration_name("other"),
            raw="{not json",
        )
        self._foreign_dialog(FOREIGN_PID)

        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)

        self.assertEqual(result["status"], "managed_run")
        hint = str(result.get("hint") or "")
        self.assertIn(
            f"box-holder.{registration_name('other')}.json", hint
        )
        self.assertEqual(self.fake.terminated, [])


class R5HintKeepsInstanceTest(Issue585Fixture):
    def test_holder_appearing_during_close_names_the_instance(self) -> None:
        self.alive_result = True
        self._add_stuck_dialog_process(MANAGED_PID, hwnd=700)
        self.lifecycle.box_occupancy(now=1000.0)

        original = self.lifecycle._append_stuck_journal

        def journal_and_publish(record: object) -> bool:
            self._write_holder(
                rows=[{"pid": MANAGED_PID, "created": CREATE_TIME}]
            )
            return original(record)

        with patch.object(
            self.lifecycle,
            "_append_stuck_journal",
            side_effect=journal_and_publish,
        ):
            result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)

        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(
            result.get("hint"),
            stuck_box.other_instance_run_hint(
                MAIN_INSTANCE, MAIN_RUN_ID, stuck_box.ENGINE_DIALOG_REASON
            ),
        )
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])


class HolderScanPriorityTest(Issue585Fixture):
    DEAD_DAEMON = MAIN_DAEMON_PID
    LIVE_DAEMON = MAIN_DAEMON_PID + 1

    @property
    def grace(self) -> float:
        return float(stuck_box.GRACE_BY_REASON[stuck_box.ENGINE_DIALOG_REASON])

    def _named_record(
        self,
        token: str,
        *,
        pid: int,
        created: float | None = CREATE_TIME,
        daemon_pid: int,
        run_id: str,
    ) -> Path:
        instance = registration_name(token)
        return self._write_holder(
            instance=instance,
            name=instance,
            rows=[{"pid": pid, "created": created}],
            run_id=run_id,
            daemon_pid=daemon_pid,
        )

    def test_unreadable_record_before_a_dead_claim_is_unknown_holder(self) -> None:
        self.alive_result = False
        bad = self._write_holder(
            instance=registration_name("aaa"),
            name=registration_name("aaa"),
            raw="{not json",
        )
        self._named_record(
            "zzz",
            pid=MANAGED_PID,
            daemon_pid=self.DEAD_DAEMON,
            run_id="run-dead",
        )

        lookup = box_holder.lookup_holder_for_pid(
            MANAGED_PID,
            created=CREATE_TIME,
            daemon_alive=orphan_guard.is_pid_alive,
        )

        self.assertTrue(lookup.unknown, lookup)
        self.assertIsNone(lookup.claim)
        self.assertEqual(lookup.unknown_file, bad.name)

    def test_a_dead_claim_does_not_hide_an_unreadable_record(self) -> None:
        self.alive_result = False
        self._write_holder(
            instance=registration_name("aaa"),
            name=registration_name("aaa"),
            raw="{not json",
        )
        self._named_record(
            "zzz",
            pid=MANAGED_PID,
            daemon_pid=self.DEAD_DAEMON,
            run_id="run-dead",
        )
        self._add_stuck_dialog_process(MANAGED_PID)
        self.lifecycle.box_occupancy(now=1000.0)

        result = self.lifecycle.unstick_stuck(
            pid=MANAGED_PID, now=1000.0 + self.grace + 1.0
        )

        self.assertEqual(result["status"], "managed_run", result)
        self.assertIn("box-holder.dayz-mcp-aaa.json", str(result.get("hint") or ""))
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])

    def test_a_live_claim_after_a_dead_one_wins(self) -> None:
        self._named_record(
            "aaa",
            pid=MANAGED_PID,
            daemon_pid=self.DEAD_DAEMON,
            run_id="run-dead",
        )
        self._named_record(
            "zzz",
            pid=MANAGED_PID,
            daemon_pid=self.LIVE_DAEMON,
            run_id="run-live",
        )

        with patch.object(
            orphan_guard,
            "is_pid_alive",
            side_effect=lambda pid: pid == self.LIVE_DAEMON,
        ):
            lookup = box_holder.lookup_holder_for_pid(
                MANAGED_PID,
                created=CREATE_TIME,
                daemon_alive=orphan_guard.is_pid_alive,
            )

        self.assertFalse(lookup.unknown, lookup)
        self.assertIsNotNone(lookup.claim, lookup)
        assert lookup.claim is not None
        self.assertEqual(lookup.claim.holder["run_id"], "run-live")
        self.assertEqual(lookup.claim.daemon_pid, self.LIVE_DAEMON)
        self.assertFalse(lookup.claim.daemon_gone)

    def test_a_dead_claim_before_a_live_one_does_not_expire_the_live_owner(
        self,
    ) -> None:
        self._named_record(
            "aaa",
            pid=MANAGED_PID,
            daemon_pid=self.DEAD_DAEMON,
            run_id="run-dead",
        )
        self._named_record(
            "zzz",
            pid=MANAGED_PID,
            daemon_pid=self.LIVE_DAEMON,
            run_id="run-live",
        )
        self._add_stuck_dialog_process(MANAGED_PID)

        with patch.object(
            orphan_guard,
            "is_pid_alive",
            side_effect=lambda pid: pid == self.LIVE_DAEMON,
        ):
            self.lifecycle.box_occupancy(now=1000.0)
            result = self.lifecycle.unstick_stuck(
                pid=MANAGED_PID, now=1000.0 + self.grace + 1.0
            )

        self.assertEqual(result["status"], "managed_run", result)
        self.assertIn("run-live", str(result.get("hint") or ""))
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.fake.posts, [])


class DeadOwnerCrashReporterTest(Issue585Fixture):
    def _add_crash_reporter(self, pid: int, *, reporter_pid: int, hwnd: int) -> None:
        self.fake.add_process(pid, GAME_PATH, CREATE_TIME)
        self.fake.add_process(
            reporter_pid,
            r"C:\DayZ\CrashReporter.exe",
            CREATE_TIME + 5.0,
            ppid=pid,
        )
        self.fake.add_window(hwnd, reporter_pid, "#32770", text="CrashReporter")
        self.fake.on_post.append(
            lambda window, msg, *_rest: self.fake.processes[reporter_pid].__setitem__(
                "alive", False
            )
            if window == hwnd and msg == stuck_box.WM_CLOSE
            else None
        )
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})
        self.children.append(
            {"pid": reporter_pid, "ppid": pid, "name": "CrashReporter.exe"}
        )

    def test_dead_owners_crash_reporter_is_closed_after_the_parent_grace(self) -> None:
        self.alive_result = False
        self._write_holder(
            rows=[
                {"pid": MANAGED_PID, "created": CREATE_TIME},
                {"pid": REPORTER_PID, "created": CREATE_TIME + 5.0},
            ]
        )
        self._add_crash_reporter(MANAGED_PID, reporter_pid=REPORTER_PID, hwnd=900)
        self.lifecycle.box_occupancy(now=1000.0)
        grace = float(stuck_box.GRACE_BY_REASON[stuck_box.CRASH_REPORTER_REASON])

        closed = self.lifecycle.sweep_stuck_processes(now=1000.0 + grace + 1.0)

        self.assertTrue(any(item.get("pid") == MANAGED_PID for item in closed), closed)
        self.assertIn(MANAGED_PID, self.fake.terminated)
        reporter_posts = [post for post in self.fake.posts if post[0] == 900]
        self.assertTrue(reporter_posts, self.fake.posts)
        self.assertTrue(all(post[1] == stuck_box.WM_CLOSE for post in reporter_posts))
        self.assertFalse(self.fake.processes[REPORTER_PID]["alive"])
        outcome = next(
            item["outcome"] for item in closed if item.get("pid") == MANAGED_PID
        )
        self.assertEqual(outcome["status"], "closed")
        self.assertIn(REPORTER_PID, outcome["closed_reporters"])


class RefreshBoxHolderRaceTest(Issue585Fixture):
    def _live_run(self, pids: tuple[int, ...]) -> RunRecord:
        run = RunRecord(
            "run-race-1",
            "sess-race-1",
            "lease-race-1",
            "RUNNING",
            "label",
            "@Mod",
            "profiles",
            "mission",
            [process(pid, "server") for pid in pids],
        )
        self.store.add(run)
        return run

    def _run_with(self, state: str, pids: tuple[int, ...]) -> RunRecord:
        return RunRecord(
            "run-race-1",
            "sess-race-1",
            "lease-race-1",
            state,
            "label",
            "@Mod",
            "profiles",
            "mission",
            [process(pid, "server") for pid in pids],
        )

    def _refresh_with_concurrent(self, action) -> None:
        original_list = self.store.list_runs
        triggered = threading.Event()
        action_done = threading.Event()
        errors: list[BaseException] = []
        threads: list[threading.Thread] = []

        def run_action() -> None:
            try:
                action()
            except BaseException as exc:
                errors.append(exc)
            finally:
                action_done.set()

        def hooked_list() -> list[RunRecord]:
            rows = original_list()
            if not triggered.is_set():
                triggered.set()
                thread = threading.Thread(target=run_action, name="concurrent")
                threads.append(thread)
                thread.start()
                action_done.wait(2.0)
            return rows

        with patch.object(self.store, "list_runs", side_effect=hooked_list):
            reaper = threading.Thread(
                target=self.lifecycle.refresh_box_holders, name="reaper"
            )
            reaper.start()
            reaper.join(timeout=10.0)
        self.assertFalse(reaper.is_alive())
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    @slow_test
    def test_refresh_does_not_republish_a_run_extended_during_its_scan(self) -> None:
        run = self._live_run((4000,))
        self.assertTrue(self.lifecycle._publish_box_holder(run))

        def extend() -> None:
            extended = self._run_with("RUNNING", (4000, 4001))
            with self.lifecycle._operation_lock:
                self.lifecycle._publish_box_holder(extended)
                self.store.replace(extended)

        self._refresh_with_concurrent(extend)

        manifest_pids = sorted(
            record.pid for record in self.store.get("run-race-1").processes
        )
        holder = json.loads(self._own_path().read_text(encoding="utf-8"))
        holder_pids = sorted(row["pid"] for row in holder["processes"])
        self.assertEqual(manifest_pids, [4000, 4001])
        self.assertEqual(holder_pids, [4000, 4001])

    @slow_test
    def test_refresh_does_not_resurrect_a_run_retired_during_its_scan(self) -> None:
        run = self._live_run((4000,))
        self.assertTrue(self.lifecycle._publish_box_holder(run))

        def retire() -> None:
            retired = RunRecord(
                "run-race-1",
                None,
                None,
                "EXITED",
                "label",
                "@Mod",
                "profiles",
                "mission",
                [],
            )
            with self.lifecycle._operation_lock:
                self.store.replace(retired)
                box_holder.clear("run-race-1")

        self._refresh_with_concurrent(retire)

        self.assertEqual(self.store.get("run-race-1").state, "EXITED")
        self.assertFalse(self._own_path().exists())


class DeadOwnerReporterCloseRaceTest(Issue585Fixture):
    HWND_DIALOG = 700
    HWND_REPORTER = 900

    @property
    def grace(self) -> float:
        return float(stuck_box.GRACE_BY_REASON[stuck_box.ENGINE_DIALOG_REASON])

    def _add_parent_and_reporter(self, *, see_reporter: bool = True) -> None:
        self.fake.add_process(MANAGED_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(MANAGED_PID, hwnd=self.HWND_DIALOG)
        self.fake.add_process(
            REPORTER_PID,
            r"C:\DayZ\CrashReporter.exe",
            CREATE_TIME + 5.0,
            ppid=MANAGED_PID,
        )
        self.fake.add_window(
            self.HWND_REPORTER, REPORTER_PID, "#32770", text="CrashReporter"
        )
        self.fake.on_post.append(
            lambda window, msg, *_rest: self.fake.processes[REPORTER_PID].__setitem__(
                "alive", False
            )
            if window == self.HWND_REPORTER and msg == stuck_box.WM_CLOSE
            else None
        )
        self.diag.append({"pid": MANAGED_PID, "name": "DayZDiag_x64.exe"})
        if see_reporter:
            self._show_reporter()

    def _show_reporter(self) -> None:
        self.children.append(
            {"pid": REPORTER_PID, "ppid": MANAGED_PID, "name": "CrashReporter.exe"}
        )

    def _on_terminate(self, callback) -> None:
        fns = cast(stuck_box.StuckWin32Fns, self.lifecycle.stuck_fns)
        original = fns.terminate_process

        def terminate(handle: int) -> bool:
            result = original(handle)
            callback()
            return result

        self.lifecycle.stuck_fns = replace(fns, terminate_process=terminate)

    def _holder_naming(self, pids: tuple[int, ...]) -> None:
        created = {MANAGED_PID: CREATE_TIME, REPORTER_PID: CREATE_TIME + 5.0}
        self._write_holder(
            rows=[{"pid": pid, "created": created[pid]} for pid in pids]
        )

    def test_concurrent_occupancy_after_the_parent_is_terminated_still_closes_the_reporter(
        self,
    ) -> None:
        self.alive_result = False
        self._holder_naming((MANAGED_PID, REPORTER_PID))
        self._add_parent_and_reporter()
        self.lifecycle.box_occupancy(now=1000.0)
        close_at = 1000.0 + self.grace + 1.0
        self._on_terminate(lambda: self.lifecycle.box_occupancy(now=close_at))

        closed = self.lifecycle.sweep_stuck_processes(now=close_at)

        outcome = cast(
            dict[str, object],
            next(
                item["outcome"] for item in closed if item.get("pid") == MANAGED_PID
            ),
        )
        self.assertTrue(outcome["terminated"], outcome)
        self.assertEqual(outcome["status"], "closed", outcome)
        self.assertIn(REPORTER_PID, outcome["closed_reporters"])
        self.assertFalse(self.fake.processes[REPORTER_PID]["alive"])
        reporter_posts = [
            post for post in self.fake.posts if post[0] == self.HWND_REPORTER
        ]
        self.assertTrue(reporter_posts, self.fake.posts)

    def test_concurrent_occupancy_with_a_record_naming_only_the_parent(
        self,
    ) -> None:
        self.alive_result = False
        self._holder_naming((MANAGED_PID,))
        self._add_parent_and_reporter()
        self.lifecycle.box_occupancy(now=1000.0)
        close_at = 1000.0 + self.grace + 1.0
        self._on_terminate(lambda: self.lifecycle.box_occupancy(now=close_at))

        closed = self.lifecycle.sweep_stuck_processes(now=close_at)

        outcome = cast(
            dict[str, object],
            next(
                item["outcome"] for item in closed if item.get("pid") == MANAGED_PID
            ),
        )
        self.assertTrue(outcome["terminated"], outcome)
        self.assertEqual(outcome["status"], "closed", outcome)
        self.assertIn(REPORTER_PID, outcome["closed_reporters"])
        self.assertFalse(self.fake.processes[REPORTER_PID]["alive"])

    def test_owner_back_alive_during_the_close_keeps_the_reporter(self) -> None:
        self.alive_result = False
        self._holder_naming((MANAGED_PID, REPORTER_PID))
        self._add_parent_and_reporter()
        self.lifecycle.box_occupancy(now=1000.0)
        close_at = 1000.0 + self.grace + 1.0

        def owner_back() -> None:
            self.alive_result = True
            self.lifecycle.box_occupancy(now=close_at)

        self._on_terminate(owner_back)

        closed = self.lifecycle.sweep_stuck_processes(now=close_at)

        outcome = cast(
            dict[str, object],
            next(
                item["outcome"] for item in closed if item.get("pid") == MANAGED_PID
            ),
        )
        self.assertEqual(outcome["status"], "managed_run", outcome)
        self.assertEqual(outcome["closed_reporters"], [])
        self.assertTrue(self.fake.processes[REPORTER_PID]["alive"])
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == self.HWND_REPORTER], []
        )

    def test_reporter_seen_after_its_parent_counts_from_the_parent(self) -> None:
        self.alive_result = False
        self._holder_naming((MANAGED_PID, REPORTER_PID))
        self._add_parent_and_reporter(see_reporter=False)
        self.lifecycle.box_occupancy(now=1000.0)
        self._show_reporter()
        self.lifecycle.box_occupancy(now=1030.0)

        closed = self.lifecycle.sweep_stuck_processes(now=1121.0)

        outcome = cast(
            dict[str, object],
            next(
                item["outcome"] for item in closed if item.get("pid") == MANAGED_PID
            ),
        )
        self.assertTrue(outcome["terminated"], outcome)
        self.assertEqual(outcome["status"], "closed", outcome)
        self.assertIn(REPORTER_PID, outcome["closed_reporters"])
        self.assertFalse(self.fake.processes[REPORTER_PID]["alive"])


if __name__ == "__main__":
    unittest.main()
