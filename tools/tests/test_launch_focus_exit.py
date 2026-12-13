"""The cursor clip a run's client leaves behind when it ends is released after exit (inbox 62f0).

Measured on 2026-12-10, no DayZ open: GetClipCursor said (0, 0, 3840, 2160)
while the virtual screen was (-3440, 0, 3840, 2160). A clip like that survives
the client that confined it, and the rule of #533 only acts inside the launch
guard while the run lives.

``launch_focus.release_clip_after_exit`` is the one look the daemon takes after
the client of a managed run ends (stop, close or crash): it waits a short
margin, reads the clip, the virtual screen, the foreground window and its
rectangle in the same per-monitor-DPI context as the clip, and releases the
clip with ClipCursor(NULL) only when the clip is confined ("none" and
"unknown" are not), no live window of another managed run is left, and the
window in front does not cover the clip rectangle. "released" is true only
when a re-read says "none".

The lifecycle starts that check in a short thread of its own from the two
places it knows a client is gone -- the stop that reaches EXITED and the
reaper -- so dayz_test_stop never waits for it. No test touches the desktop:
the clip, the screen, the rects and the release are FakeDesktop fields, and
the window listing of other runs is a fake Win32WindowFns.
"""
from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from dayz_mcp import launch_focus, window_close
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore, RunRecord
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.launch_focus_helpers import (
    PERSON,
    FakeClock,
    FakeDesktop,
)
from tests.lifecycle_helpers import stamp_launcher
from tests.process_lifecycle_helpers import (
    IDENTITY_A,
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate

RUN_ID = "run-exit"
OTHER_RUN = "run-other"
OTHER_WINDOW = 310  # a live window of another managed run
OTHER_CLIENT_PID = 4242


def _broken_rect():
    raise OSError("no pointer read")


class AfterExitCheckTest(unittest.TestCase):
    """The check itself, against the fake desktop of the 62f0 measurement:
    a monitor to the left of the primary one and the clip left on the primary."""

    def setUp(self) -> None:
        self.desk = FakeDesktop()
        self.clock = FakeClock()
        self.desk.screen = (-1920, 0, 1920, 1080)
        self.desk.clip = (0, 0, 1920, 1080)
        self.desk.front = PERSON

    def check(self, fns=None, other=(), other_run_windows=None, sleep=None) -> dict:
        return launch_focus.release_clip_after_exit(
            self.desk.fns() if fns is None else fns,
            other_run_windows=(
                (lambda: tuple(other))
                if other_run_windows is None
                else other_run_windows
            ),
            sleep=self.clock.sleep if sleep is None else sleep,
        )

    def test_the_clip_left_on_the_primary_monitor_is_released(self) -> None:
        report = self.check()
        self.assertEqual(
            report,
            {
                "clip": "other",
                "front_covers_clip": False,
                "other_run_windows": 0,
                "released": True,
                "release_rule": "after_exit",
            },
        )
        self.assertEqual(self.clock.slept, [launch_focus.EXIT_CLIP_DELAY_S])
        self.assertEqual(self.desk.releases, 1)
        self.assertEqual(self.desk.clip, self.desk.screen)

    def test_a_free_clip_is_not_needed_and_never_asks_for_the_release(self) -> None:
        self.desk.clip = self.desk.screen
        report = self.check()
        self.assertEqual(report["clip"], "none")
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)

    def test_a_live_window_of_another_managed_run_blocks_the_release(self) -> None:
        self.desk.pids[OTHER_WINDOW] = OTHER_CLIENT_PID
        report = self.check(other=(OTHER_WINDOW,))
        self.assertEqual(report["other_run_windows"], 1)
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(self.desk.clip, (0, 0, 1920, 1080))

    def test_a_dead_window_of_another_run_is_not_a_live_window(self) -> None:
        # The handle is recycled or gone: it no longer counts as an alive window.
        self.desk.pids.pop(OTHER_WINDOW, None)
        report = self.check(other=(OTHER_WINDOW,))
        self.assertEqual(report["other_run_windows"], 0)
        self.assertEqual(report["released"], True)
        self.assertEqual(self.desk.releases, 1)

    def test_a_window_in_front_that_covers_the_clip_blocks_the_release(self) -> None:
        # A game of the person's own, full screen: its rectangle holds the clip.
        self.desk.front = PERSON
        self.desk.rects[PERSON] = (0, 0, 1920, 1080)
        report = self.check()
        self.assertIs(report["front_covers_clip"], True)
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)

    def test_the_rectangle_of_the_window_in_front_is_the_one_read(self) -> None:
        seen: list[int] = []
        fns = replace(
            self.desk.fns(),
            window_rect=lambda hwnd: (
                seen.append(hwnd) or self.desk.window_rect(hwnd)
            ),
        )
        self.check(fns=fns)
        self.assertEqual(seen, [PERSON])

    def test_an_unreadable_clip_is_unknown_and_is_not_released(self) -> None:
        report = self.check(fns=replace(self.desk.fns(), clip_rect=_broken_rect))
        self.assertEqual(report["clip"], "unknown")
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)

    def test_an_unreadable_screen_is_unknown_and_is_not_released(self) -> None:
        report = self.check(fns=replace(self.desk.fns(), virtual_screen_rect=_broken_rect))
        self.assertEqual(report["clip"], "unknown")
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)

    def test_a_front_rectangle_that_cannot_be_read_is_no_licence_to_release(self) -> None:
        fns = replace(self.desk.fns(), window_rect=_broken_rect)
        report = self.check(fns=fns)
        self.assertIsNone(report["front_covers_clip"])
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)

    def test_a_listing_that_fails_is_no_licence_to_release(self) -> None:
        def broken():
            raise OSError("no enum")

        report = self.check(other_run_windows=broken)
        self.assertIsNone(report["other_run_windows"])
        self.assertEqual(report["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)

    def test_a_release_only_counts_when_the_clip_reads_free_again(self) -> None:
        self.desk.release_keeps = True
        report = self.check()
        self.assertEqual(self.desk.releases, 1)
        self.assertIs(report["released"], False)
        self.assertEqual(report["release_rule"], "after_exit")

    def test_a_release_that_raises_is_reported_as_not_released(self) -> None:
        self.desk.release_raises = True
        report = self.check()
        self.assertEqual(self.desk.releases, 1)
        self.assertIs(report["released"], False)

    def test_without_the_release_reader_nothing_is_asked_and_it_says_so(self) -> None:
        report = self.check(fns=replace(self.desk.fns(), release_clip=None))
        self.assertIs(report["released"], False)
        self.assertEqual(self.desk.clip, (0, 0, 1920, 1080))

    def test_the_margin_is_about_a_second(self) -> None:
        self.assertEqual(launch_focus.EXIT_CLIP_DELAY_S, 1.0)


class _WindowListing:
    """A Win32WindowFns that lists the windows it is told about."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.enumerated: list[int] = []

    def fns(self) -> window_close.Win32WindowFns:
        def enum_windows(callback) -> bool:
            for hwnd, pid, visible in list(self.rows):
                self.enumerated.append(pid)
                if not callback(hwnd):
                    return False
            return True

        def window_pid(hwnd: int) -> int:
            for handle, pid, _visible in self.rows:
                if handle == hwnd:
                    return pid
            return 0

        def is_visible(hwnd: int) -> bool:
            for handle, _pid, visible in self.rows:
                if handle == hwnd:
                    return visible
            return False

        return window_close.Win32WindowFns(
            enum_windows=enum_windows,
            window_pid=window_pid,
            is_visible=is_visible,
            post_message=lambda *args: True,
        )


class _LifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        game = self.root / "DayZ"
        game.mkdir()
        for name in (
            "DayZDiag_x64.exe",
            "DayZ_BE.exe",
            "DayZ_x64.exe",
            "DayZServer_x64.exe",
        ):
            (game / name).write_bytes(b"")
        paths = RuntimePaths(
            self.root / "runtime",
            self.root / "runtime" / "audit",
            self.root / "runtime" / "coordination.json",
            self.root / "runtime" / "runs.json",
        )
        self.audit = AuditSink()
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "token-A", id_fn=lambda: "lease-A", audit=self.audit
        )
        status, acquired = self.coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(status, 200)
        self.token = acquired["lease_token"]
        self.store = RunManifestStore(paths)
        self.guard = FakeGuard()
        self.desk = FakeDesktop()
        self.desk.screen = (-1920, 0, 1920, 1080)
        self.desk.clip = (0, 0, 1920, 1080)
        self.desk.idle = 1e9  # nobody at the PC: no guard here minimizes anything
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
            focus_fns=self.desk.fns(),
        )
        self.starts: list[Callable[[], None]] = []
        self.lifecycle.focus_start = self.starts.append
        self.slept: list[float] = []
        self.lifecycle.exit_clip_sleep = self.slept.append

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def add_run(self, *records, run_id: str = RUN_ID, owner: str = "A", lease: str = "lease-A") -> None:
        for record in records:
            self.guard.snapshots[record.pid] = snapshot(record)
        run = RunRecord(
            run_id,
            owner,
            lease,
            "RUNNING",
            "same",
            "@SameMod",
            "profiles",
            "mission",
            list(records),
        )
        self.store.add(run)
        if owner == "A":
            stamp_launcher(self.lifecycle, run_id, IDENTITY_A)

    def stop(self) -> dict:
        return self.lifecycle.stop_run(IDENTITY_A, self.token, RUN_ID)

    def after_exit_rows(self) -> list[dict]:
        return [
            event
            for event in self.audit.events
            if event.get("event") == "lifecycle_pointer_after_exit"
        ]


class StopTriggersTheCheckTest(_LifecycleCase):
    def test_a_stop_hands_the_check_to_a_thread_and_never_waits_for_it(self) -> None:
        self.add_run(process(41, role="server"), process(42))
        result = self.stop()
        self.assertEqual(result.get("state"), "EXITED", result)
        self.assertEqual(len(self.starts), 1)
        self.assertTrue(callable(self.starts[0]))
        # Nothing has been read or released yet: the check waits in its thread.
        self.assertEqual(self.slept, [])
        self.assertEqual(self.desk.releases, 0)

    def test_the_check_reads_the_clip_and_releases_it_after_the_stop(self) -> None:
        self.add_run(process(41, role="server"), process(42))
        self.stop()
        self.starts[0]()
        self.assertEqual(self.slept, [launch_focus.EXIT_CLIP_DELAY_S])
        self.assertEqual(self.desk.releases, 1)
        self.assertEqual(self.desk.clip, self.desk.screen)
        (row,) = self.after_exit_rows()
        self.assertEqual(row["run_id"], RUN_ID)
        self.assertEqual(row["clip"], "other")
        self.assertIs(row["front_covers_clip"], False)
        self.assertEqual(row["other_run_windows"], 0)
        self.assertIs(row["released"], True)
        self.assertEqual(row["release_rule"], "after_exit")

    def test_the_row_names_no_handle_title_or_path(self) -> None:
        self.add_run(process(41, role="server"), process(42))
        self.stop()
        self.starts[0]()
        (row,) = self.after_exit_rows()
        self.assertEqual(
            set(row),
            {
                "event",
                "reason",
                "duration_s",
                "decision",
                "client",
                "run_id",
                "clip",
                "front_covers_clip",
                "other_run_windows",
                "released",
                "release_rule",
            },
        )
        for name in ("clip", "front_covers_clip", "other_run_windows", "released", "release_rule"):
            self.assertIn(type(row[name]), (str, bool, int, type(None)), name)

    def test_a_live_window_of_another_managed_run_keeps_the_clip(self) -> None:
        self.add_run(process(41, role="server"), process(42))
        self.add_run(
            process(OTHER_CLIENT_PID), run_id=OTHER_RUN, owner="B", lease="lease-B"
        )
        self.desk.pids[OTHER_WINDOW] = OTHER_CLIENT_PID
        listing = _WindowListing([(OTHER_WINDOW, OTHER_CLIENT_PID, True)])
        self.lifecycle.window_fns = listing.fns()
        self.stop()
        self.starts[0]()
        self.assertEqual(self.desk.releases, 0)
        (row,) = self.after_exit_rows()
        self.assertEqual(row["other_run_windows"], 1)
        self.assertEqual(row["released"], "not_needed")

    def test_a_free_clip_after_the_exit_is_not_needed(self) -> None:
        self.add_run(process(41, role="server"), process(42))
        self.desk.clip = self.desk.screen
        self.stop()
        self.starts[0]()
        self.assertEqual(self.desk.releases, 0)
        (row,) = self.after_exit_rows()
        self.assertEqual(row["clip"], "none")
        self.assertEqual(row["released"], "not_needed")

    def test_without_focus_fns_the_lifecycle_does_not_start_the_check(self) -> None:
        self.add_run(process(41, role="server"), process(42))
        self.lifecycle.focus_fns = None
        self.stop()
        self.assertEqual(self.starts, [])
        self.assertEqual(self.after_exit_rows(), [])
        self.assertEqual(self.desk.releases, 0)

    def test_a_run_without_a_client_does_not_start_the_check(self) -> None:
        self.add_run(process(41, role="server"))
        self.stop()
        self.assertEqual(self.starts, [])

    def test_an_offline_run_is_a_player_too(self) -> None:
        # Single player: the game process has the "offline" role, not "client".
        self.add_run(process(42, role="offline"))
        self.stop()
        self.assertEqual(len(self.starts), 1)
        self.starts[0]()
        self.assertEqual(self.desk.releases, 1)


class ReapTriggersTheCheckTest(_LifecycleCase):
    def test_a_crashed_client_leaves_the_check_to_the_reaper(self) -> None:
        records = (process(41, role="server"), process(42))
        self.add_run(*records)
        # Both processes are gone before any stop: the reaper retires the run.
        for record in records:
            self.guard.snapshots[record.pid] = {
                "error": "process_not_found",
                "exit_code": 4,
            }
        self.lifecycle.reap_dead_runs()
        self.assertEqual(self.store.get(RUN_ID).state, "EXITED")
        self.assertEqual(len(self.starts), 1)
        self.starts[0]()
        self.assertEqual(self.desk.releases, 1)
        row = self.after_exit_rows()[0]
        self.assertIs(row["released"], True)
        # The reaper runs without a caller: there is no client to name.
        self.assertNotIn("client", row)


if __name__ == "__main__":
    unittest.main()
