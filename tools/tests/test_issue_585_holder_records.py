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
from pathlib import Path
from tempfile import TemporaryDirectory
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
)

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


if __name__ == "__main__":
    unittest.main()
