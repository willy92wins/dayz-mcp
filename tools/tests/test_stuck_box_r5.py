"""Round 5: the stuck close acts only on foreign processes.

Every decision of BRIEF-R5 has its test here (ROJO on 3c31cd6, VERDE after).
A managed run of the manifest is only published with its hint and
dayz_test_unstick answers managed_run without effects.  Every Win32 call and
clock is injected.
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

from dayz_mcp import stuck_box
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    ProcessRecord,
    RunManifestStore,
    RunRecord,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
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
)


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


class R5Fixture(unittest.TestCase):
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

    def _assert_no_effects(self, *, check_journal: bool = True) -> None:
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.guard.terminate_calls, [])
        if check_journal:
            journal = self.paths.root / stuck_box.STUCK_JOURNAL_NAME
            self.assertFalse(
                journal.exists(), "a managed row must not write a close journal"
            )


class ManagedRunPublishedTest(R5Fixture):
    """Decision 2: a stuck run of the manifest is only published and hinted."""

    def test_stuck_managed_run_is_published_with_hint_and_unstick_is_managed_run(
        self,
    ) -> None:
        self.take_lease()
        self.managed_run(
            owner_session="A", owner_lease="lease-A", state="RUNNING", abandon=False
        )
        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertEqual(row["owner"], "managed")
        self.assertEqual(row["run_id"], "run-stuck")
        self.assertEqual(row["reason"], "engine_dialog")
        self.assertEqual(row["text"], "boom")
        self.assertIs(row["leased"], True)
        self.assertEqual(row["hint"], "call dayz_test_stop(run_id=run-stuck)")
        self.assertNotIn("auto_close_at_utc", row)
        hint = stuck_box.stuck_box_hint(box) or ""
        self.assertIn("call dayz_test_stop(run_id=run-stuck)", hint)

        self.assertEqual(
            self.lifecycle.sweep_stuck_processes(now=1000.0 + 5000.0), []
        )
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=1001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(result["hint"], "call dayz_test_stop(run_id=run-stuck)")
        self._assert_no_effects()
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING")
        self.assertEqual(self.store.get("run-stuck").owner_session_id, "A")
        self.assertEqual(self.lifecycle.box_occupancy(now=1002.0)["stuck_closed"], [])

    def test_ownerless_managed_run_is_published_unleased_and_still_managed_run(
        self,
    ) -> None:
        self.managed_run()
        box = self.lifecycle.box_occupancy(now=2000.0)
        row = box["stuck"][0]
        self.assertIs(row["leased"], False)
        self.assertEqual(row["hint"], "call dayz_test_stop(run_id=run-stuck)")
        result = self.lifecycle.unstick_stuck(pid=MANAGED_PID, now=2001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(result["hint"], "call dayz_test_stop(run_id=run-stuck)")
        self._assert_no_effects()
        self.assertEqual(self.store.get("run-stuck").state, "RUNNING_IDLE")

    def test_leased_flag_is_a_non_blocking_read_of_the_coordinator(self) -> None:
        self.take_lease()
        self.managed_run(
            owner_session="A", owner_lease="lease-A", state="RUNNING", abandon=False
        )
        box = self.lifecycle.box_occupancy(now=1000.0)
        rows = [dict(row) for row in box["stuck"]]
        held = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with self.coordinator._condition:
                held.set()
                release.wait(5.0)

        holder_thread = threading.Thread(target=holder, daemon=True)
        holder_thread.start()
        self.assertTrue(held.wait(2.0))
        outcome: dict[str, object] = {}

        def reader() -> None:
            outcome["rows"] = self.lifecycle._observe_stuck(rows, 1000.0)
            outcome["done"] = True

        reader_thread = threading.Thread(target=reader, daemon=True)
        try:
            reader_thread.start()
            reader_thread.join(timeout=2.0)
            finished = outcome.get("done") is True
        finally:
            release.set()
            reader_thread.join(timeout=2.0)
            holder_thread.join(timeout=2.0)
        self.assertTrue(
            finished,
            "publishing stuck waited for the coordinator lock to read leased",
        )
        self.assertIs(outcome["rows"][0]["leased"], True)


class ManifestBeforeSendTest(R5Fixture):
    """Decision 3: the manifest is re-read right before every send/terminate."""

    def test_manifest_entry_right_before_the_first_message_stops_as_managed_run(
        self,
    ) -> None:
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)
        original_list_runs = self.store.list_runs
        calls = {"n": 0}

        def list_runs_then_register() -> list[RunRecord]:
            calls["n"] += 1
            if calls["n"] == 2:
                record = process_at(
                    FOREIGN_PID, stuck_box.iso_utc(CREATE_TIME), "server"
                )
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
            return original_list_runs()

        with patch.object(
            self.store, "list_runs", side_effect=list_runs_then_register
        ):
            result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(result["hint"], "call dayz_test_stop(run_id=run-late)")
        self._assert_no_effects(check_journal=False)
        self.assertEqual(self.store.get("run-late").state, "RUNNING")


if __name__ == "__main__":
    unittest.main()
