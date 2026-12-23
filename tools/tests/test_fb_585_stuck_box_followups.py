"""fb-585, follow-ups to #584 (fb-20261221-235550-8d03) on the box-holder record.

Five gaps left by #584:

1. Startup window: the DayZ pid exists before its daemon publishes
   ``box-holder.<instance>.json``; a second daemon's ``dayz_test_unstick`` in
   that window saw no holder. The launcher now publishes the record as soon as
   Popen returns the pid (again, with the exact stamp, once the guard reads
   the identity), and a DayZ younger than ``STARTUP_WINDOW_S`` that no record
   names is "could not tell" to the unstick gate.
2. Publish failure ignored: ``box_holder.publish()`` returning False left a run
   RUNNING with no record. The launch is now settled as failed instead, and
   the housekeeping tick writes the record again if it is missing or stale.
3. Dead-daemon liveness: a record whose ``daemon_pid`` is gone kept protecting
   its DayZ forever, and one with ``created: null`` could protect a recycled
   pid. A record protects only while its daemon is that very process, and an
   unstamped pid is not claimed after the record was written.
4. Invalid-name record: any ``box-holder.*.json`` with an invalid name made
   every foreign pid UNKNOWN_HOLDER (fail closed, blocking every unstick). No
   daemon writes such a name; it is skipped.
5. Hint: when the holder appeared during a close, ``_manifest_run_for()``
   returned only the run id and the hint was the generic ``dayz_test_stop``.
   It now returns the owning instance too, so the hint names it.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import box_holder, daemon, stuck_box
from dayz_mcp import process_lifecycle as lifecycle_module
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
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
)


OWN = registration_name(None)
OTHER = registration_name("dev")
OTHER_DAEMON_PID = os.getpid() + 1000
OTHER_RUN_ID = "run-other-daemon-1"
IDENTITY_A = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "A", "owner")


@contextmanager
def _admitted():
    # box_admission takes an OS file lock (CreateFileW); these tests take none.
    yield True


def _iso(epoch: float) -> str:
    return stuck_box.iso_utc(epoch)


class _Fixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shared = self.root / "shared-root"
        self.shared.mkdir()
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in ("DayZDiag_x64.exe", "DayZServer_x64.exe", "DayZ_x64.exe"):
            (self.game / name).write_bytes(b"")
        for patcher in (
            patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(self.shared)}),
            patch.object(box_holder, "bound_instance_token", lambda: None),
            patch.object(stuck_box, "supported", return_value=True),
            patch.object(lifecycle_module, "box_admission", _admitted),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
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
            wall_time_fn=lambda: CREATE_TIME + self.clock.now,
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=self.audit,
        )
        status, acquired = self.coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(status, 200)
        self.token_a = acquired["lease_token"]
        self.store = RunManifestStore(self.paths)
        self.guard = FakeGuard()
        self.launcher = FakeLauncher()
        self.diag: list[dict[str, object]] = []
        self.children: list[dict[str, object]] = []
        self.argv: dict[int, list[str]] = {}
        self.fake = FakeStuckWin32()
        self.lifecycle = self.make_lifecycle()

    def make_lifecycle(self) -> ProcessLifecycle:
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
            launcher=self.launcher,
            game_path=self.game,
            id_fn=lambda: "run-1",
            argv_of=self.argv.get,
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

    # -- box-holder records ------------------------------------------------

    def write_record(
        self,
        *,
        instance: str = OTHER,
        run_id: str = OTHER_RUN_ID,
        pid: int = FOREIGN_PID,
        created: float | None = CREATE_TIME,
        daemon_pid: int = OTHER_DAEMON_PID,
        holder: str = "codex/main-session",
        purpose: str = "antihack-test",
        since: str = "2027-01-15T08:00:00Z",
        name: str | None = None,
    ) -> Path:
        record = {
            "version": box_holder.RECORD_VERSION,
            "instance": instance,
            "holder": holder,
            "purpose": purpose,
            "run_id": run_id,
            "processes": [{"pid": pid, "created": created}],
            "since": since,
            "daemon_pid": daemon_pid,
        }
        path = box_holder.record_path(self.shared, name or instance)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def own_record(self) -> dict[str, Any] | None:
        path = box_holder.record_path(self.shared, OWN)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    # -- processes and launches --------------------------------------------

    def add_stuck_dialog(
        self,
        pid: int = FOREIGN_PID,
        *,
        hwnd: int = 700,
        create_time: float = CREATE_TIME,
    ) -> None:
        self.fake.add_process(pid, GAME_PATH, create_time)
        self.fake.add_dialog(pid, hwnd=hwnd)
        self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})

    def start_request(self) -> dict[str, object]:
        return {
            "argv": [str(self.game / "DayZDiag_x64.exe"), "-mission=test"],
            "cwd": str(self.game),
            "role": "client",
            "window_style": "normal",
            "label": "gate",
            "mod": "@SameMod",
            "profiles": "profiles",
            "mission": "test",
        }

    def start(self) -> dict[str, object]:
        launched = process(self.launcher.pid)
        self.guard.snapshots[launched.pid] = snapshot(launched)
        return self.lifecycle.start_run(IDENTITY_A, self.token_a, self.start_request())


class StartupWindowTest(_Fixture):
    def test_the_record_names_the_pid_before_the_guard_reads_the_identity(
        self,
    ) -> None:
        seen: list[dict[str, Any] | None] = []
        real_snapshot = self.guard.snapshot

        def snapshot_spy(pid: int) -> dict[str, object]:
            if pid == self.launcher.pid:
                seen.append(self.own_record())
            return real_snapshot(pid)

        self.guard.snapshot = snapshot_spy  # type: ignore[method-assign]
        result = self.start()
        self.assertEqual(result, {"ok": True, "run_id": "run-1", "state": "RUNNING"})
        self.assertEqual(len(seen), 1)
        early = seen[0]
        assert early is not None
        self.assertEqual(early["run_id"], "run-1")
        self.assertEqual([row["pid"] for row in early["processes"]], [self.launcher.pid])
        # The launch wrote the exact stamp again once the guard answered.
        final = self.own_record()
        assert final is not None
        launched = process(self.launcher.pid)
        self.assertEqual(
            final["processes"],
            [
                {
                    "pid": launched.pid,
                    "created": _utc_epoch(launched.creation_time_utc),
                }
            ],
        )
        self.assertEqual(final["since"], "2026-07-15T00:00:01Z")

    def test_an_extension_keeps_the_inherited_processes_in_the_early_record(
        self,
    ) -> None:
        from tests.lifecycle_helpers import stamp_launcher

        inherited = process(701, "server")
        self.store.add(
            RunRecord(
                "run-existing",
                "A",
                "lease-A",
                "RUNNING",
                "same",
                "@SameMod",
                "profiles",
                "mission",
                [inherited],
            )
        )
        stamp_launcher(self.lifecycle, "run-existing", IDENTITY_A)
        seen: list[dict[str, Any] | None] = []
        real_snapshot = self.guard.snapshot

        def snapshot_spy(pid: int) -> dict[str, object]:
            if pid == self.launcher.pid:
                seen.append(self.own_record())
            return real_snapshot(pid)

        self.guard.snapshot = snapshot_spy  # type: ignore[method-assign]
        launched = process(self.launcher.pid)
        self.guard.snapshots[launched.pid] = snapshot(launched)
        result = self.lifecycle.start_run(
            IDENTITY_A, self.token_a, self.start_request() | {"run_id": "run-existing"}
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(seen), 1)
        early = seen[0]
        assert early is not None
        self.assertEqual(
            [row["pid"] for row in early["processes"]],
            [inherited.pid, launched.pid],
        )

    def test_a_young_unrecorded_dayz_is_not_closed_by_unstick(self) -> None:
        now = time.time()
        self.add_stuck_dialog(FOREIGN_PID, hwnd=700, create_time=now - 1.0)
        self.add_stuck_dialog(4243, hwnd=701, create_time=now - 60.0)

        box = self.lifecycle.box_occupancy(now=1000.0)
        rows = {int(row["pid"]): row for row in box["stuck"]}
        # The observation is unchanged: the grace period covers auto close.
        self.assertEqual(rows[FOREIGN_PID]["owner"], "foreign")
        self.assertIn("auto_close_at_utc", rows[FOREIGN_PID])

        young = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(young["status"], "managed_run")
        self.assertNotIn(FOREIGN_PID, self.fake.terminated)
        self.assertEqual(self.fake.posts, [])

        old = self.lifecycle.unstick_stuck(pid=4243, now=1001.0)
        self.assertEqual(old["status"], "closed")
        self.assertIn(4243, self.fake.terminated)

    def test_in_startup_window_boundaries(self) -> None:
        now = 1_800_000_000.0
        window = box_holder.STARTUP_WINDOW_S
        self.assertTrue(box_holder.in_startup_window(now - 0.5, now=now))
        self.assertTrue(box_holder.in_startup_window(now, now=now))
        self.assertFalse(box_holder.in_startup_window(now + 10.0, now=now))
        self.assertFalse(box_holder.in_startup_window(now - window, now=now))
        self.assertFalse(box_holder.in_startup_window(now - window - 1.0, now=now))
        self.assertFalse(box_holder.in_startup_window(None, now=now))
        self.assertFalse(box_holder.in_startup_window("x", now=now))


class PublishFailureTest(_Fixture):
    def _assert_failed_launch(self, result: dict[str, object]) -> None:
        self.assertEqual(result.get("error"), "box_holder_unpublished", result)
        self.assertIn("box-holder record", str(result.get("hint", "")))
        run = self.store.get("run-1")
        assert run is not None
        self.assertEqual(run.state, "EXITED")
        self.assertEqual(run.processes, [])
        self.assertEqual(self.launcher.terminated, [self.launcher.pid])
        self.assertIsNone(self.own_record())

    def test_a_launch_whose_record_cannot_be_written_is_settled_as_failed(
        self,
    ) -> None:
        with patch.object(box_holder, "publish", return_value=False):
            result = self.start()
        self._assert_failed_launch(result)

    def test_a_failed_second_publish_settles_the_launch_too(self) -> None:
        real_publish = box_holder.publish
        calls: list[str] = []

        def publish_then_fail(
            *,
            run_id: str,
            holder: str,
            purpose: str,
            processes: Mapping[int, float | None],
        ) -> bool:
            calls.append(run_id)
            if len(calls) == 1:
                return real_publish(
                    run_id=run_id,
                    holder=holder,
                    purpose=purpose,
                    processes=processes,
                )
            return False

        with patch.object(box_holder, "publish", publish_then_fail):
            result = self.start()
        self.assertEqual(calls, ["run-1", "run-1"])
        self._assert_failed_launch(result)


class DeadDaemonRecordTest(_Fixture):
    def test_a_record_of_a_gone_daemon_no_longer_protects_its_dayz(self) -> None:
        self.write_record(pid=FOREIGN_PID, created=CREATE_TIME)
        self.add_stuck_dialog(FOREIGN_PID)
        self.guard.snapshots[OTHER_DAEMON_PID] = {
            "error": "process_not_found",
            "exit_code": 4,
        }

        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertEqual(row["owner"], "foreign")
        self.assertIn("auto_close_at_utc", row)

        past_grace = (
            1000.0
            + float(stuck_box.grace_for_reason(stuck_box.ENGINE_DIALOG_REASON))
            + 10.0
        )
        closed = self.lifecycle.sweep_stuck_processes(now=past_grace)
        self.assertEqual([item.get("pid") for item in closed], [FOREIGN_PID])
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_a_record_of_a_live_daemon_still_protects_its_dayz(self) -> None:
        self.write_record(pid=FOREIGN_PID, created=CREATE_TIME)
        self.add_stuck_dialog(FOREIGN_PID)
        self.guard.snapshots[OTHER_DAEMON_PID] = {
            "pid": OTHER_DAEMON_PID,
            "creation_time_utc": _iso(time.time() - 3600.0),
        }

        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertIn(OTHER, str(res.get("hint", "")))
        self.assertIn(OTHER_RUN_ID, str(res.get("hint", "")))
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])

    def test_a_daemon_pid_reused_after_the_record_was_written_is_stale(self) -> None:
        self.write_record(pid=FOREIGN_PID, created=CREATE_TIME)
        self.add_stuck_dialog(FOREIGN_PID)
        self.guard.snapshots[OTHER_DAEMON_PID] = {
            "pid": OTHER_DAEMON_PID,
            "creation_time_utc": _iso(time.time() + 3600.0),
        }

        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_an_unreadable_daemon_still_protects(self) -> None:
        self.write_record(pid=FOREIGN_PID, created=CREATE_TIME)
        self.add_stuck_dialog(FOREIGN_PID)
        # FakeGuard answers identity_unavailable for a pid it does not know.
        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertEqual(self.fake.terminated, [])

    def test_an_unstamped_record_does_not_claim_a_recycled_pid(self) -> None:
        base = time.time() - 3600.0
        path = self.write_record(pid=FOREIGN_PID, created=None)
        os.utime(path, (base, base))
        self.guard.snapshots[OTHER_DAEMON_PID] = {
            "pid": OTHER_DAEMON_PID,
            "creation_time_utc": _iso(base - 60.0),
        }
        self.add_stuck_dialog(FOREIGN_PID, create_time=base + 1800.0)

        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_an_unstamped_record_still_claims_a_pid_from_before_it(self) -> None:
        base = time.time() - 3600.0
        path = self.write_record(pid=FOREIGN_PID, created=None)
        os.utime(path, (base, base))
        self.guard.snapshots[OTHER_DAEMON_PID] = {
            "pid": OTHER_DAEMON_PID,
            "creation_time_utc": _iso(base - 60.0),
        }
        self.add_stuck_dialog(FOREIGN_PID, create_time=base - 30.0)

        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertEqual(self.fake.terminated, [])

    def test_attribute_names_a_live_daemon_and_skips_a_gone_one(self) -> None:
        self.write_record(pid=FOREIGN_PID, created=CREATE_TIME)
        alive_at = time.time() - 3600.0

        def alive(pid: int) -> tuple[bool, float | None]:
            return (True, alive_at)

        def gone(pid: int) -> tuple[bool, float | None]:
            return (False, None)

        expected = {
            "instance": OTHER,
            "holder": "codex/main-session",
            "purpose": "antihack-test",
            "run_id": OTHER_RUN_ID,
            "since": "2027-01-15T08:00:00Z",
        }
        self.assertEqual(
            box_holder.attribute(
                {FOREIGN_PID: CREATE_TIME}, daemon_of=alive
            ),
            expected,
        )
        self.assertIsNone(
            box_holder.attribute({FOREIGN_PID: CREATE_TIME}, daemon_of=gone)
        )


class InvalidNameRecordTest(_Fixture):
    def test_an_invalid_name_record_does_not_block_unstick(self) -> None:
        self.write_record(instance="DayZ MCP", name="DayZ MCP")
        self.add_stuck_dialog(FOREIGN_PID)

        res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "closed")
        self.assertIn(FOREIGN_PID, self.fake.terminated)

    def test_holder_for_pid_ignores_an_invalid_name_file(self) -> None:
        self.write_record(instance="DayZ MCP", name="DayZ MCP")
        self.assertIsNone(
            box_holder.holder_for_pid(FOREIGN_PID, created=CREATE_TIME)
        )


class CloseHintTest(_Fixture):
    def test_the_hint_names_the_instance_when_the_holder_appears_mid_close(
        self,
    ) -> None:
        self.add_stuck_dialog(FOREIGN_PID, hwnd=700)
        self.lifecycle.box_occupancy(now=1000.0)
        original = self.lifecycle._append_stuck_journal

        def journal_and_publish(record: Mapping[str, object]) -> bool:
            self.write_record(pid=FOREIGN_PID, created=CREATE_TIME)
            return original(record)

        with patch.object(
            self.lifecycle, "_append_stuck_journal", side_effect=journal_and_publish
        ):
            res = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(res["status"], "managed_run")
        self.assertEqual(
            res.get("hint"),
            f"stop run {OTHER_RUN_ID} from instance {OTHER}",
        )
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])


def _adopted_run(run_id: str, pid: int, *, state: str = "RUNNING_IDLE") -> RunRecord:
    return RunRecord(
        run_id=run_id,
        owner_session_id=None,
        owner_lease_id=None,
        state=state,
        label="mod",
        mod="@Mod",
        profiles="profiles",
        mission="mission",
        processes=[process(pid, "server")],
    )


class RefreshBoxHoldersTest(_Fixture):
    def test_an_adopted_run_gets_a_record_of_this_daemon(self) -> None:
        run = _adopted_run("run-adopted", 6101)
        self.store.add(run)
        created = _utc_epoch(run.processes[0].creation_time_utc)
        path = self.write_record(
            instance=OWN,
            run_id="run-adopted",
            pid=6101,
            created=created,
            daemon_pid=OTHER_DAEMON_PID,
            holder="codex/9b899bb3a1b2",
            purpose="lfsk-test",
        )

        self.assertEqual(self.lifecycle.refresh_box_holders(), ["run-adopted"])
        record = self.own_record()
        assert record is not None
        self.assertEqual(record["daemon_pid"], os.getpid())
        self.assertEqual(record["holder"], "codex/9b899bb3a1b2")
        self.assertEqual(record["purpose"], "lfsk-test")
        self.assertEqual(
            record["processes"], [{"pid": 6101, "created": created}]
        )
        # The record is right now: the next tick does not write it again.
        before = path.stat().st_mtime_ns
        self.assertEqual(self.lifecycle.refresh_box_holders(), [])
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_a_missing_record_is_written_again(self) -> None:
        run = _adopted_run("run-adopted", 6102)
        self.store.add(run)

        self.assertEqual(self.lifecycle.refresh_box_holders(), ["run-adopted"])
        record = self.own_record()
        assert record is not None
        self.assertEqual(record["run_id"], "run-adopted")
        self.assertEqual(record["daemon_pid"], os.getpid())
        self.assertEqual(record["holder"], "daemon/run-adopted")
        self.assertEqual(
            [row["pid"] for row in record["processes"]], [6102]
        )

    def test_an_own_record_of_a_run_that_ended_is_cleared(self) -> None:
        box_holder.publish(
            run_id="run-gone",
            holder="codex/A",
            purpose="",
            processes={6103: None},
        )
        self.assertIsNotNone(self.own_record())
        self.assertEqual(self.lifecycle.refresh_box_holders(), [])
        self.assertIsNone(self.own_record())


class ReaperRefreshTest(unittest.TestCase):
    def test_the_reaper_tick_refreshes_box_holders(self) -> None:
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls: list[str] = []

        class FakeLifecycle:
            def reap_dead_runs(self) -> list[str]:
                return []

            def refresh_box_holders(self) -> list[str]:
                calls.append("refresh")
                stop.set()
                return []

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, stop=stop
        )
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["refresh"])


if __name__ == "__main__":
    unittest.main()
