"""Round 4 fixes: the seven P1 of SOL-R3 and the reaper P2.

Round 5 removed the managed-close tests (the route is gone); the foreign ones stay.

Every decision of BRIEF-R4 has its test here (ROJO on add7919, VERDE after).
Every Win32 call and clock is injected.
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

from dayz_mcp import daemon, stuck_box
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
    REPORTER_PID,
)
from tests._tiers import slow_test

REPORTER_PATH = r"C:\DayZ\CrashReporter.exe"
OTHER_PARENT_PID = 9999
RECYCLED_PID = 4747
RECYCLED_CLIENT_PID = 4848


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


class R4Fixture(unittest.TestCase):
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

class CrashReporterIdentityGapTest(R4Fixture):
    """Decision 1: the PPID is read from the child's handle, not the photo."""

    def test_substitute_with_another_parent_is_not_captured_nor_closed(self) -> None:
        # SOL-R3 P1-1: the child row proposes REPORTER_PID with ppid=FOREIGN_PID,
        # but the process now holding that PID is another CrashReporter.exe
        # whose handle says its parent is OTHER_PARENT_PID.
        self.foreign_dialog()
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=OTHER_PARENT_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")

        def parent_exits_on_close(hwnd, msg, *_rest) -> None:
            if hwnd == 700 and msg == stuck_box.WM_CLOSE:
                self.fake.processes[FOREIGN_PID]["alive"] = False

        self.fake.on_post.append(parent_exits_on_close)
        box = self.lifecycle.box_occupancy(now=1000.0)
        row = box["stuck"][0]
        self.assertEqual(row["reason"], "engine_dialog")
        self.assertEqual(row["reporters"], [])
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 800],
            [],
            "WM_CLOSE reached a CrashReporter whose parent is not the captured one",
        )
        self.assertEqual(self.fake.terminated, [])


class AtomicLeaseSectionTest(R4Fixture):
    """Decision 2: a foreign PID registered during the rescan is not closed."""

    def test_foreign_pid_registered_during_the_rescan_is_not_closed(self) -> None:
        # SOL-R3 P1-3 startup: the scan takes the manifest photo before the
        # probes; a run registering the PID during the probe must stop the
        # close as a managed run instead of acting on a registered PID.
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)
        calls = {"n": 0}

        def probing() -> dict[str, object]:
            calls["n"] += 1
            if calls["n"] == 1:
                record = process_at(FOREIGN_PID, stuck_box.iso_utc(CREATE_TIME), "server")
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
            return {"known": True, "processes": list(self.diag)}

        self.lifecycle.diag_probe = probing
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])
        self.assertEqual(self.guard.terminate_calls, [])


class RecycledPidTest(R4Fixture):
    """Decision 6: a recycled PID is foreign, never attributed to a run."""

    def test_recycled_registered_pid_is_foreign_and_the_run_is_untouched(self) -> None:
        # SOL-R3 P1 (recycled): an UNRECONCILED run keeps the dead server's
        # record; another DayZDiag_x64.exe gets that PID with another creation
        # time and shows Compile error.
        dead_server = process_at(
            RECYCLED_PID, stuck_box.iso_utc(CREATE_TIME - 500.0), "server"
        )
        healthy_client = process_at(
            RECYCLED_CLIENT_PID, stuck_box.iso_utc(CREATE_TIME), "client"
        )
        run = _run("run-old", [dead_server, healthy_client], state="UNRECONCILED")
        self.store.add(run)
        self.lifecycle.restore_ownerless_since("run-old", time.time() - 1000.0)
        self.guard.snapshots[RECYCLED_CLIENT_PID] = snapshot(healthy_client)
        recycled_record = process_at(
            RECYCLED_PID, stuck_box.iso_utc(CREATE_TIME + 50.0), "server"
        )
        self.guard.snapshots[RECYCLED_PID] = snapshot(recycled_record)

        self.diag.append({"pid": RECYCLED_PID, "name": "DayZDiag_x64.exe"})
        self.diag.append({"pid": RECYCLED_CLIENT_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(RECYCLED_PID, GAME_PATH, CREATE_TIME + 50.0, ppid=OTHER_PARENT_PID)
        self.fake.add_process(RECYCLED_CLIENT_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(RECYCLED_PID, 700, title="Compile error", text="boom")

        box = self.lifecycle.box_occupancy(now=2000.0)
        rows = {row["pid"]: row for row in box["stuck"]}
        self.assertIn(RECYCLED_PID, rows)
        self.assertEqual(rows[RECYCLED_PID]["owner"], "foreign")
        self.assertIsNone(rows[RECYCLED_PID]["run_id"])

        result = self.lifecycle.unstick_stuck(pid=RECYCLED_PID, now=2001.0)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(self.guard.terminate_calls, [])
        self.assertEqual(self.fake.terminated, [RECYCLED_PID])
        self.assertEqual(self.store.get("run-old").state, "UNRECONCILED")


class ReaperLogTest(unittest.TestCase):
    """Decision 8 (P2): the reaper logs closed only when something closed."""

    def _messages(self, sweep_results: list[list[dict[str, object]]]) -> list[str]:
        stop = threading.Event()
        self.addCleanup(stop.set)
        said: list[str] = []
        calls = {"n": 0}

        class FakeLifecycle:
            def reap_dead_runs(self_inner) -> list[str]:
                return []

            def sweep_stuck_processes(self_inner) -> list[dict[str, object]]:
                index = calls["n"]
                calls["n"] += 1
                if index >= len(sweep_results):
                    stop.set()
                    return []
                return sweep_results[index]

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, log=said.append, stop=stop
        )
        calls["n"] = 0
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        return said

    @slow_test
    def test_run_leased_is_not_logged_as_closed(self) -> None:
        said = self._messages(
            [[{"pid": 7, "outcome": {"status": "run_leased"}}], []]
        )
        self.assertEqual([line for line in said if "stuck processes closed" in line], [])

    def test_a_closed_process_is_logged(self) -> None:
        said = self._messages(
            [[{"pid": 8, "outcome": {"status": "closed"}}], []]
        )
        self.assertTrue(
            any("stuck processes closed [8]" in line for line in said), said
        )


if __name__ == "__main__":
    unittest.main()
