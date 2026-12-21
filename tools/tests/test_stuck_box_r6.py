"""Round 6: one authorization immediately before every effect.

Every effect (IDABORT, dialog WM_CLOSE, normal window WM_CLOSE, CrashReporter
WM_CLOSE and TerminateProcess) is preceded by ``authorize_effect``: manifest
reread for recipient and parent, then a fresh local reason read, then the
deadline.  A late registration, a late recovery and a deadline that expires
during the manifest reread leave zero effects.  Also the repros from SOL-R5.
Every Win32 call, clock and manifest answer is injected.
"""

from __future__ import annotations

import dataclasses
import sys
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
    process_at,
    snapshot,
)
from tests.stuck_box_helpers import (
    CREATE_TIME,
    FakeClock,
    FakeStuckWin32,
    FOREIGN_PID,
    GAME_PATH,
    REPORTER_PID,
)

REPORTER_PATH = r"C:\DayZ\CrashReporter.exe"
EFFECTS = (
    "idabort",
    "dialog_close",
    "window_close",
    "reporter_close",
    "terminate",
)
CONDITIONS = (
    "late_registration",
    "late_recovery",
    "deadline_during_manifest",
)


def _entry(
    reason: str = "engine_dialog",
    *,
    hwnd: int | None = 700,
    reporters: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "pid": FOREIGN_PID,
        "create_time": stuck_box.iso_utc(CREATE_TIME),
        "image_path": GAME_PATH,
        "image": "DayZDiag_x64.exe",
        "reason": reason,
        "owner": "foreign",
        "run_id": None,
        "title": "Compile error",
        "text": "boom",
        "hwnd": hwnd,
        "reporters": list(reporters or []),
    }


class AuthorizeEveryEffectTest(unittest.TestCase):
    """Parameterized per effect: the three late conditions leave zero effects."""

    def _case(self, effect: str):
        fake = FakeStuckWin32()
        clock = FakeClock()
        deadline = 10.0
        reporter_row = {
            "pid": REPORTER_PID,
            "name": "CrashReporter.exe",
            "create_time": stuck_box.iso_utc(CREATE_TIME + 5),
            "image_path": REPORTER_PATH,
        }
        target_lookup = 1
        if effect == "idabort":
            entry = _entry("engine_dialog", hwnd=700)
            fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
            fake.add_dialog(FOREIGN_PID, 700, title="Compile error", text="boom")
            fns = fake.as_fns()
        elif effect == "dialog_close":
            entry = _entry("engine_dialog", hwnd=700)
            fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
            fake.add_dialog(FOREIGN_PID, 700, title="Compile error", text="boom")
            base = fake.as_fns()

            def post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
                if msg == stuck_box.WM_COMMAND:
                    return False
                return base.post_message(hwnd, msg, wparam, lparam)

            fns = dataclasses.replace(base, post_message=post_message)
            target_lookup = 2
        elif effect == "window_close":
            entry = _entry("not_responding", hwnd=None)
            fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
            fake.add_window(720, FOREIGN_PID, "DayZ")
            fake.hung.add(720)
            fns = fake.as_fns()
        elif effect == "reporter_close":
            entry = _entry("crash_reporter", hwnd=None, reporters=[reporter_row])
            fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
            fake.add_process(
                REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
            )
            fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
            base = fake.as_fns()
            fns = dataclasses.replace(base, terminate_process=lambda _handle: False)
            target_lookup = 2
        else:  # terminate: hung main window of dialog class is never posted to
            entry = _entry("not_responding", hwnd=None)
            fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
            fake.add_window(700, FOREIGN_PID, "#32770", text="Plain dialog")
            fake.hung.add(700)
            fns = fake.as_fns()

        def recover() -> None:
            if effect in {"idabort", "dialog_close"}:
                for window in fake.windows:
                    if window["hwnd"] == 700:
                        window["text"] = "Confirm"
                        window["children"] = [
                            (7001, "Static", "Do you want to continue?"),
                            (70099, "Button", "OK"),
                        ]
            elif effect in {"window_close", "terminate"}:
                fake.hung.clear()
            else:
                fake.identity_overrides[REPORTER_PID] = {
                    "create_time": CREATE_TIME + 999.0
                }

        return fake, clock, deadline, entry, fns, target_lookup, recover

    def test_five_effects_leave_zero_effects_for_late_conditions(self) -> None:
        for effect in EFFECTS:
            for condition in CONDITIONS:
                with self.subTest(effect=effect, condition=condition):
                    fake, clock, deadline, entry, fns, target_lookup, recover = (
                        self._case(effect)
                    )
                    lookups = {"n": 0}

                    def manifest_run(pid: int, create_time: object) -> str | None:
                        lookups["n"] += 1
                        if lookups["n"] != target_lookup:
                            return None
                        if condition == "late_registration":
                            return "run-late"
                        if condition == "late_recovery":
                            recover()
                            return None
                        clock.now = deadline + 1.0
                        return None

                    outcome = stuck_box.close_stuck_process(
                        entry,
                        fns=fns,
                        wait_s=1.0,
                        poll_s=0.5,
                        sleep=clock.sleep,
                        monotonic=clock.monotonic,
                        manifest_run=manifest_run,
                        deadline=deadline,
                    )
                    self.assertEqual(
                        fake.posts, [], f"{effect}/{condition} posted a message"
                    )
                    self.assertEqual(
                        fake.terminated,
                        [],
                        f"{effect}/{condition} terminated a process",
                    )
                    self.assertEqual(outcome["closed_reporters"], [])
                    if condition == "late_registration":
                        self.assertEqual(outcome["status"], "managed_run")
                        self.assertEqual(
                            outcome.get("hint"),
                            "call dayz_test_stop(run_id=run-late)",
                        )
                    elif condition == "deadline_during_manifest":
                        self.assertEqual(outcome["status"], "deferred")
                    elif effect != "reporter_close":
                        self.assertEqual(outcome["status"], "not_stuck")
                    else:
                        self.assertNotEqual(outcome["status"], "closed")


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


class R6LifecycleFixture(unittest.TestCase):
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

    def foreign_dialog(self, hwnd: int = 700) -> None:
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(FOREIGN_PID, hwnd, title="Compile error", text="boom")


class SolR5ReproTest(R6LifecycleFixture):
    def test_normal_window_manifest_entry_during_post_wm_close_pid_read_is_blocked(
        self,
    ) -> None:
        # SOL-R5 2: the normal window used to be checked before post_wm_close's
        # last PID read, so a run registered during that read still got WM_CLOSE.
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_window(720, FOREIGN_PID, "DayZ")
        self.fake.hung.add(720)
        self.lifecycle.box_occupancy(now=1000.0)
        base = self.fake.as_fns()
        registered = {"done": False}

        def window_pid(hwnd: int) -> int:
            if (
                hwnd == 720
                and not registered["done"]
                and sys._getframe(1).f_code.co_name == "post_wm_close"
            ):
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
                registered["done"] = True
            return base.window_pid(hwnd)

        self.lifecycle.stuck_fns = dataclasses.replace(base, window_pid=window_pid)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(result.get("hint"), "call dayz_test_stop(run_id=run-late)")
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 720], []
        )
        self.assertEqual(self.fake.terminated, [])

    def test_reason_recovered_during_post_wm_close_pid_read_blocks_the_window(
        self,
    ) -> None:
        # SOL-R5 3: recovery during the last PID read must not be authorized
        # by the earlier reason sample.
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_window(720, FOREIGN_PID, "DayZ")
        self.fake.hung.add(720)
        self.lifecycle.box_occupancy(now=1000.0)
        base = self.fake.as_fns()
        recovered = {"done": False}

        def window_pid(hwnd: int) -> int:
            if (
                hwnd == 720
                and not recovered["done"]
                and sys._getframe(1).f_code.co_name == "post_wm_close"
            ):
                self.fake.hung.clear()
                recovered["done"] = True
            return base.window_pid(hwnd)

        self.lifecycle.stuck_fns = dataclasses.replace(base, window_pid=window_pid)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 720], []
        )
        self.assertEqual(self.fake.terminated, [])

    def test_registered_crash_reporter_recipient_is_not_closed(self) -> None:
        # SOL-R5 2: the CrashReporter read checked the parent PID, not the
        # recipient; a registered reporter child must not receive WM_CLOSE.
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        self.lifecycle.box_occupancy(now=1000.0)
        record = process_at(
            REPORTER_PID, stuck_box.iso_utc(CREATE_TIME + 5), "crash_reporter"
        )
        self.store.add(_run("run-reporter", [record], state="RUNNING_IDLE"))
        self.guard.snapshots[REPORTER_PID] = snapshot(record)
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(
            result.get("hint"), "call dayz_test_stop(run_id=run-reporter)"
        )
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 800], []
        )
        self.assertEqual(result["close"]["closed_reporters"], [])

    def test_crash_reporter_path_rechecks_the_parent_reason(self) -> None:
        # SOL-R5 3: reporter closing used to check only the reporter identity,
        # never the parent's reason; a recovered parent pauses the reporter.
        self.diag.append({"pid": FOREIGN_PID, "name": "DayZDiag_x64.exe"})
        self.fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        self.fake.add_dialog(FOREIGN_PID, 700, title="Compile error", text="boom")
        self.fake.add_process(
            REPORTER_PID, REPORTER_PATH, CREATE_TIME + 5, ppid=FOREIGN_PID
        )
        self.children.append(
            {"pid": REPORTER_PID, "ppid": FOREIGN_PID, "name": "CrashReporter.exe"}
        )
        self.fake.add_window(800, REPORTER_PID, "#32770", text="Crash Reporter")
        self.lifecycle.box_occupancy(now=1000.0)
        base = self.fake.as_fns()
        recovered = {"done": False}

        def window_pid(hwnd: int) -> int:
            if (
                hwnd == 800
                and not recovered["done"]
                and sys._getframe(1).f_code.co_name == "post_wm_close"
            ):
                for window in self.fake.windows:
                    if window["hwnd"] == 700:
                        window["text"] = "Confirm"
                        window["children"] = [
                            (7001, "Static", "Do you want to continue?"),
                            (70099, "Button", "OK"),
                        ]
                recovered["done"] = True
            return base.window_pid(hwnd)

        self.lifecycle.stuck_fns = dataclasses.replace(
            base,
            window_pid=window_pid,
            terminate_process=lambda _handle: False,
        )
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(
            [post for post in self.fake.posts if post[0] == 800], []
        )
        self.assertNotIn(
            REPORTER_PID, result["close"]["closed_reporters"]
        )

    def test_p1_deadline_expiring_during_manifest_reread_blocks_terminate(self) -> None:
        # SOL-R5 P1: the last clock check used to pass before list_runs waited
        # past the deadline and TerminateProcess still ran.
        fake = FakeStuckWin32()
        fake.add_process(FOREIGN_PID, GAME_PATH, CREATE_TIME)
        fake.add_window(700, FOREIGN_PID, "#32770", text="Plain dialog")
        fake.hung.add(700)
        clock = FakeClock()
        deadline = 40.0

        def manifest_run(pid: int, create_time: object) -> str | None:
            clock.now = 41.0
            return None

        outcome = stuck_box.close_stuck_process(
            _entry("not_responding", hwnd=None),
            fns=fake.as_fns(),
            wait_s=1.0,
            poll_s=0.5,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            manifest_run=manifest_run,
            deadline=deadline,
        )
        self.assertEqual(outcome["status"], "deferred")
        self.assertEqual(fake.terminated, [])
        self.assertEqual(fake.posts, [])

    def test_p2_registration_during_the_scan_is_managed_run_with_hint(self) -> None:
        # SOL-R5 P2/P3: an alta detected during the scan answered not_stuck
        # instead of managed_run with the hint.
        self.foreign_dialog()
        self.lifecycle.box_occupancy(now=1000.0)
        calls = {"n": 0}

        def probing() -> dict[str, object]:
            calls["n"] += 1
            if calls["n"] == 1:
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
            return {"known": True, "processes": list(self.diag)}

        self.lifecycle.diag_probe = probing
        result = self.lifecycle.unstick_stuck(pid=FOREIGN_PID, now=1001.0)
        self.assertEqual(result["status"], "managed_run")
        self.assertEqual(result.get("hint"), "call dayz_test_stop(run_id=run-late)")
        self.assertEqual(self.fake.posts, [])
        self.assertEqual(self.fake.terminated, [])


if __name__ == "__main__":
    unittest.main()
