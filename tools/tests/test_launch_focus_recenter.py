"""The guard measures a cursor stuck at a run window's centre and can tell DayZ it is inactive (inbox 62f0).

After a give-back the person is left with the cursor pinned to a point of the
DayZ window, though DayZ sits in the background, until they Alt+Tab into it and
out again. The clip measurement of the first round reads `clip: "none"` at
every steal, so ClipCursor is not the cause. This file covers what the guard
now measures -- whether the cursor sits within 2 px of the point where DayZ
holds it (the origin of the client area plus half the size of the window
rectangle), whether the run window's GUI thread holds the mouse capture, and
how often the cursor leaves that point and snaps back to it -- and the
deactivation it can post, behind an environment switch that is off by default.

No test touches the desktop: the cursor position, the client and window
rectangles, the GUI-thread capture and the posts are fields of
tests.launch_focus_helpers.FakeDesktop.

The deactivation is a candidate fix, not a measured one: no test runs DayZ.
"""
from __future__ import annotations

import os
import threading
import time
import unittest
from dataclasses import replace
from unittest import mock

from dayz_mcp import launch_focus
from dayz_mcp.launch_focus import FocusGuard
from tests.launch_focus_helpers import (
    CLIENT,
    CLIENT_PID,
    SERVER,
    SERVER_PID,
    FakeClock,
    FakeDesktop,
)
from tests._tiers import slow_test

READING_KEYS = {"clip", "showing", "suppressed", "at_run_center", "capture"}
SWITCH_ENV = "DAYZ_MCP_FOCUS_DEACTIVATE"
# A framed window: client area (0, 0, 1000, 600), window rectangle
# (-11, -45, 1011, 611), so the held point is the client origin plus half the
# window size, 30 px away from the centre of the client area.
CLIENT_CENTRE = (500, 300)
HELD_POINT = (511, 328)
# The two framed geometries of the 62f0 passive watch: client area, window
# rectangle and held point, from the client origin plus half the window size.
GEOMETRIES = (
    ((0, 0, 1920, 1080), (-11, -45, 1931, 1091), (971, 568)),
    ((100, 100, 2981, 1720), (89, 55, 2992, 1731), (1551, 938)),
)


def _broken_rect(*_args):
    raise OSError("no rect read")


class RecenterCase(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = FakeDesktop()
        self.clock = FakeClock()
        self.desk.client_rects[CLIENT] = (0, 0, 1000, 600)
        self.desk.rects[CLIENT] = (-11, -45, 1011, 611)

    def framed(self, client, window) -> None:
        self.desk = FakeDesktop()
        self.clock = FakeClock()
        self.desk.client_rects[CLIENT] = client
        self.desk.rects[CLIENT] = window

    def guard(self, **overrides) -> FocusGuard:
        options = {
            "fns": self.desk.fns(),
            "clock": self.clock,
            "sleep": self.clock.sleep,
            "deactivate": False,
        }
        options.update(overrides)
        return FocusGuard(**options)

    def tick(self, guard: FocusGuard, seconds: float = 0.025) -> None:
        self.clock.now += seconds
        guard.step()

    def arm(self, guard: FocusGuard) -> None:
        guard.add_pids([CLIENT_PID])
        self.tick(guard)

    def steal_to_dayz(self, guard: FocusGuard) -> None:
        self.desk.steal(CLIENT)
        self.tick(guard)

    def give_back(self, guard: FocusGuard) -> None:
        self.arm(guard)
        self.steal_to_dayz(guard)

    def entry(self, guard: FocusGuard) -> dict:
        (entry,) = [
            item for item in guard.evidence()["entries"] if item["kind"] == "steal"
        ]
        return entry


class CentreMeasurementTest(RecenterCase):
    def test_a_cursor_two_pixels_from_the_held_point_is_at_the_run_centre(self) -> None:
        self.desk.pos = (HELD_POINT[0] + 2, HELD_POINT[1])
        guard = self.guard()
        self.give_back(guard)
        self.assertIs(self.entry(guard)["pointer"]["at_steal"]["at_run_center"], True)

    def test_a_cursor_farther_than_two_pixels_is_not_at_the_run_centre(self) -> None:
        self.desk.pos = (HELD_POINT[0] + 3, HELD_POINT[1])
        guard = self.guard()
        self.give_back(guard)
        self.assertIs(self.entry(guard)["pointer"]["at_steal"]["at_run_center"], False)

    def test_in_a_framed_window_the_client_centre_reads_false(self) -> None:
        # The point DayZ held in the 62f0 watch is 30 px from the client centre
        # and the tolerance is 2 px.
        self.desk.pos = CLIENT_CENTRE
        guard = self.guard()
        self.give_back(guard)
        self.assertIs(self.entry(guard)["pointer"]["at_steal"]["at_run_center"], False)

    def test_a_borderless_window_still_reads_the_centre_of_its_client_area(self) -> None:
        for rect in ((0, 0, 1000, 600), (0, 0, 1920, 1080)):
            with self.subTest(rect=rect):
                self.framed(rect, rect)
                centre = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
                self.desk.pos = (centre[0] + 2, centre[1])
                guard = self.guard()
                self.give_back(guard)
                self.assertIs(
                    self.entry(guard)["pointer"]["at_steal"]["at_run_center"], True
                )

    def test_a_minimized_run_window_leaves_the_centre_unknown(self) -> None:
        guard = self.guard()
        self.arm(guard)
        self.desk.minimized.add(CLIENT)
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(
            self.entry(guard)["pointer"]["at_steal"]["at_run_center"], "unknown"
        )

    def test_a_minimized_rectangle_leaves_the_centre_unknown(self) -> None:
        # The -32000 sentinel of a minimized window without asking IsIconic.
        self.desk.client_rects[CLIENT] = (-32000, -32000, -31000, -31400)
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(
            self.entry(guard)["pointer"]["at_steal"]["at_run_center"], "unknown"
        )

    def test_an_empty_client_area_leaves_the_centre_unknown(self) -> None:
        self.desk.client_rects[CLIENT] = (0, 0, 0, 0)
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(
            self.entry(guard)["pointer"]["at_steal"]["at_run_center"], "unknown"
        )

    def test_a_missing_cursor_reader_leaves_the_centre_unknown(self) -> None:
        guard = self.guard(fns=replace(self.desk.fns(), cursor_pos=None))
        self.give_back(guard)
        for name in ("at_steal", "after_return"):
            self.assertEqual(
                self.entry(guard)["pointer"][name]["at_run_center"], "unknown"
            )


class HeldPointGeometryTest(RecenterCase):
    """The two framed geometries of the 62f0 passive watch."""

    def test_the_held_point_of_each_geometry_reads_at_the_run_centre(self) -> None:
        for client, window, held in GEOMETRIES:
            with self.subTest(client=client):
                self.framed(client, window)
                self.desk.pos = held
                guard = self.guard()
                self.give_back(guard)
                self.assertIs(
                    self.entry(guard)["pointer"]["at_steal"]["at_run_center"], True
                )

    def test_leaving_the_held_point_and_coming_back_counts_one_snap(self) -> None:
        for client, window, held in GEOMETRIES:
            with self.subTest(client=client):
                self.framed(client, window)
                self.desk.pos = held
                guard = self.guard()
                self.give_back(guard)
                for _ in range(3):
                    self.tick(guard)
                self.desk.pos = (held[0] + 40, held[1])
                self.tick(guard)
                self.desk.pos = (held[0] + 1, held[1] - 1)
                self.tick(guard)
                recenter = self.entry(guard)["pointer"]["recenter"]
                self.assertEqual(recenter["snaps"], 1)
                self.assertEqual(recenter["samples"], 5)

    def test_with_the_switch_on_the_messages_go_to_the_window_holding_the_cursor(
        self,
    ) -> None:
        for client, window, held in GEOMETRIES:
            with self.subTest(client=client):
                self.framed(client, window)
                self.desk.pos = held
                guard = self.guard(deactivate=True)
                self.give_back(guard)
                self.assertEqual(self.desk.posts, [(CLIENT, False)])
                self.assertEqual(
                    [hwnd for hwnd, _index in self.desk.messages], [CLIENT, CLIENT, CLIENT]
                )
                deactivate = self.entry(guard)["pointer"]["deactivate"]
                self.assertIs(deactivate["sent"], True)
                self.assertEqual(
                    deactivate["after"], {"at_run_center": True, "capture": False}
                )


class UnusableWindowRectTest(RecenterCase):
    """A window rectangle that gives no point leaves the reading unknown and
    posts nothing, even with the switch on and the cursor at the held point."""

    def check(self, fns=None) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True, fns=fns or self.desk.fns())
        self.give_back(guard)
        for name in ("at_steal", "after_return"):
            self.assertEqual(
                self.entry(guard)["pointer"][name]["at_run_center"], "unknown", name
            )
        self.assertEqual(self.desk.posts, [])
        self.assertEqual(self.desk.messages, [])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "not_needed")

    def test_a_missing_window_rectangle(self) -> None:
        fns = replace(self.desk.fns(), window_rect=lambda _hwnd: None)
        self.check(fns=fns)

    def test_an_empty_window_rectangle(self) -> None:
        for rect in ((500, 300, 500, 900), (500, 300, 900, 300)):
            with self.subTest(rect=rect):
                self.setUp()
                self.desk.rects[CLIENT] = rect
                self.check()

    def test_a_window_rectangle_narrower_than_the_client_area(self) -> None:
        self.desk.rects[CLIENT] = (-11, -45, 988, 611)
        self.check()

    def test_a_window_rectangle_shorter_than_the_client_area(self) -> None:
        self.desk.rects[CLIENT] = (-11, -45, 1011, 554)
        self.check()

    def test_a_window_rectangle_reader_that_raises(self) -> None:
        fns = replace(self.desk.fns(), window_rect=_broken_rect)
        self.check(fns=fns)


class CaptureMeasurementTest(RecenterCase):
    def test_a_capture_held_by_the_run_thread_reads_true(self) -> None:
        self.desk.captures[CLIENT] = 4242
        guard = self.guard()
        self.give_back(guard)
        self.assertIs(self.entry(guard)["pointer"]["at_steal"]["capture"], True)

    def test_no_capture_reads_false(self) -> None:
        guard = self.guard()
        self.give_back(guard)
        self.assertIs(self.entry(guard)["pointer"]["at_steal"]["capture"], False)

    def test_a_missing_capture_reader_reads_unknown(self) -> None:
        guard = self.guard(fns=replace(self.desk.fns(), thread_capture=None))
        self.give_back(guard)
        self.assertEqual(self.entry(guard)["pointer"]["at_steal"]["capture"], "unknown")

    def test_a_capture_reader_that_raises_reads_unknown(self) -> None:
        self.desk.pointer_raises = True
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(self.entry(guard)["pointer"]["at_steal"]["capture"], "unknown")


class RecenterMeasurementTest(RecenterCase):
    def test_the_recenter_block_starts_empty_and_counts_samples(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard()
        self.give_back(guard)
        recenter = self.entry(guard)["pointer"]["recenter"]
        self.assertEqual(recenter, {"snaps": 0, "samples": 0})
        self.tick(guard)
        self.tick(guard)
        self.assertEqual(self.entry(guard)["pointer"]["recenter"]["samples"], 2)

    def test_leaving_the_centre_and_coming_back_counts_as_a_snap(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard()
        self.give_back(guard)
        for _ in range(3):
            self.tick(guard)  # three samples at the held point
        self.desk.pos = (HELD_POINT[0] + 40, HELD_POINT[1])
        self.tick(guard)  # outside
        self.desk.pos = (HELD_POINT[0] + 1, HELD_POINT[1])
        self.tick(guard)  # snapped back
        recenter = self.entry(guard)["pointer"]["recenter"]
        self.assertEqual(recenter["snaps"], 1)
        self.assertEqual(recenter["samples"], 5)

    def test_a_cursor_that_never_moves_records_no_snap(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard()
        self.give_back(guard)
        for _ in range(8):
            self.tick(guard)
        recenter = self.entry(guard)["pointer"]["recenter"]
        self.assertEqual(recenter["snaps"], 0)
        self.assertEqual(recenter["samples"], 8)

    def test_two_run_windows_do_not_hide_a_return_to_either_centre(self) -> None:
        # Round 2 of the review: with a second centre, a sample near the first
        # one is a return, not a departure from the second.
        guard = self.guard()
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        guard._run_windows.add(SERVER)
        self.desk.client_rects[SERVER] = (1000, 0, 2000, 600)
        self.desk.rects[SERVER] = (989, -45, 2011, 611)
        self.desk.steal(CLIENT)
        self.tick(guard)
        for x in (511, 551, 512, 491, 511):
            self.desk.pos = (x, 328)
            self.tick(guard)
        recenter = self.entry(guard)["pointer"]["recenter"]
        self.assertEqual(recenter["samples"], 5)
        self.assertEqual(recenter["snaps"], 2)

    def test_the_sampling_window_closes_after_two_seconds(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard()
        self.give_back(guard)
        self.tick(guard)
        samples = self.entry(guard)["pointer"]["recenter"]["samples"]
        self.tick(guard, launch_focus.RECENTER_WINDOW_S)
        self.assertEqual(
            self.entry(guard)["pointer"]["recenter"]["samples"], samples
        )

    def test_a_missing_cursor_reader_counts_no_samples(self) -> None:
        guard = self.guard(fns=replace(self.desk.fns(), cursor_pos=None))
        self.give_back(guard)
        self.tick(guard)
        self.assertEqual(
            self.entry(guard)["pointer"]["recenter"], {"snaps": 0, "samples": 0}
        )


class DeactivateSwitchTest(RecenterCase):
    def test_the_switch_is_off_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            guard = FocusGuard(fns=self.desk.fns(), clock=self.clock, sleep=self.clock.sleep)
        self.assertFalse(guard.deactivate)

    def test_the_environment_enables_it(self) -> None:
        with mock.patch.dict(os.environ, {SWITCH_ENV: "1"}, clear=True):
            guard = FocusGuard(fns=self.desk.fns(), clock=self.clock, sleep=self.clock.sleep)
        self.assertTrue(guard.deactivate)

    def test_with_the_switch_off_nothing_is_posted_and_nothing_is_logged(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=False)
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [])
        self.assertNotIn("deactivate", self.entry(guard)["pointer"])

    def test_with_the_switch_on_a_cursor_at_the_held_point_posts_to_the_run_window(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [(CLIENT, False)])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], True)
        self.assertIs(deactivate["failed"], False)
        self.assertIsNone(deactivate["skipped"])
        self.assertEqual(
            deactivate["after"], {"at_run_center": True, "capture": False}
        )

    def test_with_the_switch_on_a_held_capture_posts_and_asks_for_cancelmode(self) -> None:
        self.desk.pos = (0, 0)
        self.desk.captures[CLIENT] = 99
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [(CLIENT, True)])
        self.assertIs(self.entry(guard)["pointer"]["deactivate"]["sent"], True)

    def test_no_post_while_a_run_window_still_has_the_front(self) -> None:
        self.desk.activates_next = False
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(self.desk.front, CLIENT)
        self.assertEqual(self.desk.posts, [])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "front_in_run")

    def test_nothing_is_posted_when_neither_reading_fires(self) -> None:
        self.desk.pos = (0, 0)
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "not_needed")

    def test_a_missing_post_reader_is_skipped(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True, fns=replace(self.desk.fns(), post_deactivate=None))
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "no_reader")

    def test_a_post_that_fails_is_logged_as_failed(self) -> None:
        self.desk.pos = HELD_POINT
        self.desk.post_answer = False
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertIs(deactivate["failed"], True)

    def test_a_post_that_raises_is_logged_as_failed(self) -> None:
        self.desk.pos = HELD_POINT
        self.desk.post_raises = True
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertIs(deactivate["failed"], True)

    def test_a_capture_held_by_another_run_window_posts_to_that_window(self) -> None:
        guard = self.guard(deactivate=True)
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        guard._run_windows.add(SERVER)
        self.desk.captures[SERVER] = 99
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(self.desk.posts, [(SERVER, True)])
        self.assertIs(self.entry(guard)["pointer"]["deactivate"]["sent"], True)

    def test_no_second_message_is_posted_when_dayz_takes_the_front_back(self) -> None:
        # Round 2 of the review: the first PostMessage reactivates CLIENT. The
        # rest of the sequence must not reach it.
        self.desk.pos = HELD_POINT
        self.desk.on_post = lambda _hwnd: self.desk.steal(CLIENT)
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [(CLIENT, False)])
        self.assertEqual(len(self.desk.messages), 1)
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertIs(deactivate["failed"], False)
        self.assertEqual(deactivate["skipped"], "front_returned")

    def test_dayz_taking_the_front_during_the_pid_query_stops_the_sequence(
        self,
    ) -> None:
        # Round 3 of the review: the front read, then the PID of that window
        # was queried and DayZ took the front in between. The stale PID must
        # not vouch for the new front.
        self.desk.pos = HELD_POINT
        original = self.desk.window_pid
        posted = threading.Event()
        run_pids = set(self.desk.pids[hwnd] for hwnd in (CLIENT, SERVER))

        def racing_pid(hwnd: int) -> int:
            pid = original(hwnd)
            if posted.is_set() and pid not in run_pids:
                posted.clear()
                self.desk.steal(CLIENT)
            return pid

        self.desk.window_pid = racing_pid
        self.desk.on_post = lambda _hwnd: posted.set()
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(len(self.desk.messages), 1)
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "front_returned")

    def test_no_more_messages_after_the_guard_disarms(self) -> None:
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True)
        self.desk.on_post = lambda _hwnd: guard.disarm("foreground_verb")
        self.give_back(guard)
        self.assertEqual(len(self.desk.messages), 1)
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "front_returned")

    def test_no_post_when_the_front_cannot_be_read(self) -> None:
        self.desk.pos = HELD_POINT
        self.desk.on_show = lambda _hwnd: setattr(self.desk, "front", 0)
        guard = self.guard(deactivate=True)
        self.give_back(guard)
        self.assertEqual(self.desk.posts, [])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "front_unknown")

    def test_the_disarm_lock_is_held_around_every_message(self) -> None:
        # The disarm is what lets foreground_verb activate DayZ afterwards; it
        # must not complete between two posts.
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True)
        owned: list[bool] = []
        self.desk.on_post = lambda _hwnd: owned.append(
            guard._disarm_lock._is_owned()
        )
        self.give_back(guard)
        self.assertEqual(owned, [True, True, True])

    def test_a_pid_added_between_messages_stops_the_sequence(self) -> None:
        # Round 2 of the review: a guard.extend() that adds a run window before
        # the next message must be seen, not a stale snapshot.
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True)

        def add_run(_hwnd: int) -> None:
            guard.extend({SERVER_PID})
            self.desk.steal(SERVER)

        self.desk.on_post = add_run
        self.give_back(guard)
        self.assertEqual(len(self.desk.messages), 1)
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "front_returned")

    @slow_test
    def test_a_disarm_from_another_thread_waits_for_the_whole_sequence(self) -> None:
        # Round 2 of the review: disarm("foreground_verb") must not return
        # while messages are still being queued.
        self.desk.pos = HELD_POINT
        guard = self.guard(deactivate=True)
        first_post = threading.Event()
        seen: list[int] = []

        def slow_first(_hwnd: int) -> None:
            if not first_post.is_set():
                first_post.set()
                time.sleep(0.05)

        self.desk.on_post = slow_first

        def disarmer() -> None:
            first_post.wait(2.0)
            guard.disarm("foreground_verb")
            seen.append(len(self.desk.messages))

        thread = threading.Thread(target=disarmer)
        thread.start()
        self.give_back(guard)
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(seen, [3])

    def test_a_user_switched_steal_is_never_deactivated(self) -> None:
        guard = self.guard(deactivate=True)
        self.arm(guard)
        self.desk.pos = HELD_POINT
        self.desk.keys = True
        self.steal_to_dayz(guard)
        self.desk.keys = False
        self.assertEqual(self.desk.posts, [])
        deactivate = self.entry(guard)["pointer"]["deactivate"]
        self.assertIs(deactivate["sent"], False)
        self.assertEqual(deactivate["skipped"], "no_give_back")

    def test_the_switch_does_not_change_the_rest_of_the_evidence(self) -> None:
        off = self.guard(deactivate=False)
        self.arm(off)
        self.steal_to_dayz(off)
        off_entry = self.entry(off)
        self.desk = FakeDesktop()
        self.desk.client_rects[CLIENT] = (0, 0, 1000, 600)
        self.desk.rects[CLIENT] = (-11, -45, 1011, 611)
        self.clock = FakeClock()
        self.desk.pos = HELD_POINT
        on = self.guard(deactivate=True)
        self.arm(on)
        self.steal_to_dayz(on)
        on_entry = self.entry(on)
        self.assertEqual(on_entry["outcome"], off_entry["outcome"])
        self.assertEqual(on_entry["front_s"], off_entry["front_s"])
        self.assertEqual(
            on_entry["pointer"]["released"], off_entry["pointer"]["released"]
        )


class ConstantsTest(unittest.TestCase):
    def test_the_centre_and_recenter_constants_are_pinned(self) -> None:
        self.assertEqual(launch_focus.RUN_CENTER_TOLERANCE_PX, 2)
        self.assertEqual(launch_focus.RECENTER_ESCAPE_PX, 8)
        self.assertEqual(launch_focus.RECENTER_WINDOW_S, 2.0)
        self.assertEqual(launch_focus.FOCUS_DEACTIVATE_ENV, SWITCH_ENV)

    def test_focus_fns_takes_the_recenter_reads_as_optional_keywords(self) -> None:
        fns = FakeDesktop().fns()
        for name in ("cursor_pos", "client_rect", "thread_capture", "post_deactivate"):
            self.assertTrue(callable(getattr(fns, name)), name)
        bare = replace(
            fns, cursor_pos=None, client_rect=None, thread_capture=None, post_deactivate=None
        )
        self.assertIsNone(bare.cursor_pos)


if __name__ == "__main__":
    unittest.main()
