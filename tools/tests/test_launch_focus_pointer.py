"""The guard measures the cursor clip around a steal and releases the run's own clip (inbox 62f0).

After the guard takes the foreground back from a DayZ window the person is left
without a usable pointer until they Alt+Tab into DayZ and out again (inbox
62f0). H1: DayZ confined the cursor to its window with ClipCursor and nothing
released it when the focus went away. Each steal entry of
FocusGuard.evidence() now carries a "pointer" block with three readings -- at
the steal, right after the give-back and about a second later -- and, when the
run no longer has the front, the guard releases a clip that falls inside the
rectangle of one of the run's windows. A clip of another window is never
touched. H2 (a cursor DayZ hid or a raw-input capture it kept) is only
measured: `showing` and `suppressed` come from GetCursorInfo.

The Alt+Tab into DayZ keeps counting as the person's own switch: it is the only
way out they have today (inbox 5fe3), and the release never runs while a run
window still has the front.

Round 2: give_back minimizes the run window, and a minimized window answers
GetWindowRect with (-32000, -32000, ...), so the clip it left on the primary
monitor is nobody's by the "run_window" rule and the person keeps the confined
cursor. The guard now keeps a reference reading: while a window that is not the
run's has the front, the readers phase reads the clip (outside the lock, at
most every POINTER_BASELINE_POLL_S) and remembers when it last read "none",
with the handle of the window that had the front then, in memory only. After a
give-back whose front is that same window, a confined clip ("none" and
"unknown" are not confined) is released when such a "none" reading falls inside
the POINTER_BASELINE_S before the steal, and pointer.release_rule says which
rule did it: "run_window", "baseline" or null.

No test touches the desktop: the clip, the virtual screen, the window
rectangles, the cursor flags and the release are fields of
tests.launch_focus_helpers.FakeDesktop.
"""
from __future__ import annotations

import unittest
from dataclasses import replace

from dayz_mcp import launch_focus
from dayz_mcp.launch_focus import FocusGuard
from tests.launch_focus_helpers import (
    CLIENT,
    CLIENT_PID,
    OTHER,
    OTHER_PID,
    PERSON,
    FakeClock,
    FakeDesktop,
)

READING_KEYS = {"clip", "showing", "suppressed", "at_run_center", "capture"}
CLIP_KINDS = {"none", "run_window", "other", "unknown"}


def steals(guard: FocusGuard) -> list[dict]:
    return [entry for entry in guard.evidence()["entries"] if entry["kind"] == "steal"]


def _broken_int() -> int:
    raise OSError("no pointer read")


def _broken_rect():
    raise OSError("no pointer read")


class PointerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = FakeDesktop()
        self.clock = FakeClock()

    def guard(self, **overrides) -> FocusGuard:
        options = {"fns": self.desk.fns(), "clock": self.clock, "sleep": self.clock.sleep}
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
        """A full steal and give-back with the clip already the run window's."""
        self.arm(guard)
        self.desk.clip = self.desk.rects[CLIENT]
        self.steal_to_dayz(guard)

    def entry(self, guard: FocusGuard) -> dict:
        (entry,) = steals(guard)
        return entry


class MeasurementTest(PointerCase):
    def test_a_steal_carries_the_pointer_readings_at_the_steal_and_after_the_give_back(
        self,
    ) -> None:
        guard = self.guard()
        self.give_back(guard)
        entry = self.entry(guard)
        pointer = entry["pointer"]
        self.assertEqual(
            set(pointer) - {"later"},
            {"at_steal", "after_return", "released", "release_rule", "recenter"},
        )
        for name in ("at_steal", "after_return"):
            self.assertEqual(set(pointer[name]), READING_KEYS, name)
        self.assertEqual(pointer["at_steal"]["clip"], "run_window")
        self.assertIs(pointer["at_steal"]["showing"], True)
        self.assertIs(pointer["at_steal"]["suppressed"], False)
        self.assertEqual(self.desk.releases, 1)
        self.assertIs(pointer["released"], True)

    def test_the_steal_is_read_before_the_give_back_moves_anything(self) -> None:
        guard = self.guard()

        def confine(hwnd: int) -> None:
            self.desk.clip = self.desk.rects[hwnd]

        self.desk.on_minimize = confine
        self.arm(guard)
        self.steal_to_dayz(guard)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(pointer["at_steal"]["clip"], "none")
        self.assertEqual(pointer["after_return"]["clip"], "run_window")

    def test_the_later_reading_is_taken_about_a_second_later_without_waiting_for_it(
        self,
    ) -> None:
        guard = self.guard()
        self.give_back(guard)
        entry = self.entry(guard)
        slept = len(self.clock.slept)
        self.assertNotIn("later", entry["pointer"])
        self.tick(guard, 0.5)
        self.assertNotIn("later", entry["pointer"])
        self.desk.clip = self.desk.rects[OTHER]  # something else confines the cursor now
        self.tick(guard, 0.6)
        self.assertEqual(entry["pointer"]["later"]["clip"], "other")
        self.assertEqual(len(self.clock.slept), slept)

    def test_a_reading_holds_categories_and_flags_only(self) -> None:
        guard = self.guard()
        self.give_back(guard)
        self.tick(guard, 1.1)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(
            set(pointer),
            {
                "at_steal",
                "after_return",
                "later",
                "released",
                "release_rule",
                "recenter",
            },
        )
        for name in ("at_steal", "after_return", "later"):
            for key, value in pointer[name].items():
                self.assertIn(key, READING_KEYS)
                self.assertIn(type(value), (str, bool), (name, key))
            self.assertIn(pointer[name]["clip"], CLIP_KINDS)
        self.assertIn(pointer["released"], (True, False, "not_needed"))
        self.assertIn(pointer["release_rule"], ("run_window", "baseline", None))

    def test_the_three_readings_land_while_the_guard_runs_its_loop(self) -> None:
        def sleep_and_steal(seconds: float) -> None:
            self.clock.sleep(seconds)
            if len(self.clock.slept) == 3:
                self.desk.clip = self.desk.rects[CLIENT]
                self.desk.steal(CLIENT)

        guard = self.guard(watch_s=2.0, poll_s=0.025, sleep=sleep_and_steal)
        guard.add_pids([CLIENT_PID])
        summary = guard.run()
        self.assertEqual(summary["disarmed"], "window_elapsed")
        self.assertEqual(summary["returned"], 1)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(
            set(pointer),
            {
                "at_steal",
                "after_return",
                "later",
                "released",
                "release_rule",
                "recenter",
            },
        )
        self.assertEqual(pointer["at_steal"]["clip"], "run_window")
        self.assertEqual(pointer["later"]["clip"], "none")
        self.assertIs(pointer["released"], True)
        self.assertEqual(self.desk.releases, 1)

    def test_the_cursor_state_comes_from_the_flags(self) -> None:
        guard = self.guard()
        self.arm(guard)
        self.desk.flags = 2  # CURSOR_SUPPRESSED
        self.steal_to_dayz(guard)
        reading = self.entry(guard)["pointer"]["at_steal"]
        self.assertIs(reading["showing"], False)
        self.assertIs(reading["suppressed"], True)


class ReleaseTest(PointerCase):
    def test_a_clip_that_is_the_run_windows_after_the_give_back_is_released(self) -> None:
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(self.desk.releases, 1)
        self.assertEqual(self.desk.clip, self.desk.screen)
        pointer = self.entry(guard)["pointer"]
        self.assertIs(pointer["released"], True)
        self.assertEqual(pointer["release_rule"], "run_window")

    def test_a_release_only_counts_when_the_clip_reads_free_again(self) -> None:
        # ClipCursor(NULL) accepted, but another window's clip is read back.
        self.desk.release_sets = self.desk.rects[OTHER]
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(self.desk.releases, 1)
        pointer = self.entry(guard)["pointer"]
        self.assertIs(pointer["released"], False)
        self.assertEqual(pointer["release_rule"], "run_window")

    def test_a_clip_of_another_window_is_never_released(self) -> None:
        # Round 2: the confined clip is attributed to the run only through the
        # reference reading, so here the other window's clip is already there
        # when the guard arms and nothing reads "none".
        self.desk.clip = self.desk.rects[OTHER]
        guard = self.guard()
        self.arm(guard)
        self.steal_to_dayz(guard)
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(self.desk.clip, self.desk.rects[OTHER])
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(pointer["at_steal"]["clip"], "other")
        self.assertEqual(pointer["released"], "not_needed")

    def test_a_clip_of_the_whole_screen_needs_no_release(self) -> None:
        guard = self.guard()
        self.arm(guard)
        self.steal_to_dayz(guard)
        self.assertEqual(self.desk.releases, 0)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(pointer["at_steal"]["clip"], "none")
        self.assertEqual(pointer["after_return"]["clip"], "none")
        self.assertEqual(pointer["released"], "not_needed")
        self.assertIsNone(pointer["release_rule"])

    def test_a_clip_that_stays_confined_is_reported_as_not_released(self) -> None:
        self.desk.release_keeps = True
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(self.desk.releases, 1)
        self.assertIs(self.entry(guard)["pointer"]["released"], False)

    def test_a_release_that_raises_is_reported_as_not_released(self) -> None:
        self.desk.release_raises = True
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(self.desk.releases, 1)
        self.assertIs(self.entry(guard)["pointer"]["released"], False)
        self.assertTrue(guard.armed)

    def test_no_clip_is_released_while_a_run_window_still_has_the_front(self) -> None:
        self.desk.activates_next = False  # the give-back leaves DayZ in front
        guard = self.guard()
        self.give_back(guard)
        self.assertEqual(self.desk.front, CLIENT)
        self.assertEqual(guard.summary()["failed"], 1)
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(self.entry(guard)["pointer"]["released"], "not_needed")

    def test_a_handle_recycled_by_another_process_is_not_released(self) -> None:
        # Round 2: no reference reading either (see the test above).
        self.desk.clip = self.desk.rects[OTHER]
        guard = self.guard()

        def recycle(_hwnd: int) -> None:
            # The client's handle now belongs to another application.
            self.desk.pids[CLIENT] = OTHER_PID

        self.desk.on_minimize = recycle
        self.give_back(guard)
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(self.entry(guard)["pointer"]["after_return"]["clip"], "other")

    def test_a_steal_the_person_made_never_releases_anything(self) -> None:
        guard = self.guard()
        self.arm(guard)
        self.desk.clip = self.desk.rects[CLIENT]
        self.desk.keys = True  # Alt+Tab into DayZ
        self.steal_to_dayz(guard)
        self.desk.keys = False
        summary = guard.summary()
        self.assertEqual(summary["user_switched"], 1)
        self.assertEqual(summary["returned"], 0)
        self.assertEqual(self.desk.releases, 0)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(pointer["at_steal"]["clip"], "run_window")
        self.assertEqual(pointer["released"], "not_needed")
        self.assertEqual(self.desk.front, CLIENT)


class BaselineReleaseTest(PointerCase):
    """The real case of the round-2 measurement: give_back minimizes the run
    window, GetWindowRect of a minimized window answers (-32000, ...), and the
    clip it left on the primary monitor is "other" for the run-window rule, so
    the person keeps the confined cursor. The reference reading -- a "none"
    clip with the person's own window in front just before the steal -- is what
    makes that clip the run's."""

    def real_case(self, reference_s: float = 1.0, initial_clip=None) -> FocusGuard:
        # A monitor to the left, so the primary monitor alone is a confined clip.
        self.desk.screen = (-1920, 0, 1920, 1080)
        self.desk.clip = self.desk.screen if initial_clip is None else initial_clip

        def confine(hwnd: int) -> None:
            self.desk.clip = (0, 0, 1920, 1080)

        self.desk.on_minimize = confine
        guard = self.guard()
        self.arm(guard)  # the reference reading: "none" with PERSON in front
        self.desk.rects[CLIENT] = (-32000, -32000, -31840, -31720)
        if reference_s:
            self.tick(guard, reference_s)
        return guard

    def test_the_minimized_run_window_case_is_released_from_the_reference(self) -> None:
        guard = self.real_case()
        self.steal_to_dayz(guard)
        pointer = self.entry(guard)["pointer"]
        self.assertIn(("minimize", CLIENT), self.desk.calls)
        self.assertEqual(pointer["at_steal"]["clip"], "none")
        self.assertEqual(pointer["after_return"]["clip"], "other")
        self.assertEqual(self.desk.releases, 1)
        self.assertIs(pointer["released"], True)
        self.assertEqual(pointer["release_rule"], "baseline")
        self.assertEqual(self.desk.clip, self.desk.screen)
        self.assertEqual(guard.summary()["returned"], 1)

    def test_a_confined_clip_without_a_reference_is_left_alone(self) -> None:
        # Another window's clip from the start: nothing ever reads "none".
        guard = self.real_case(initial_clip=self.desk.rects[OTHER])
        self.tick(guard, 1.0)
        self.steal_to_dayz(guard)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(pointer["after_return"]["clip"], "other")
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(pointer["released"], "not_needed")
        self.assertIsNone(pointer["release_rule"])

    def test_a_reference_older_than_the_window_is_not_a_reference(self) -> None:
        guard = self.real_case()
        self.desk.clip = self.desk.rects[OTHER]  # no new "none" from here on
        self.tick(guard, launch_focus.POINTER_BASELINE_S + 0.5)
        self.steal_to_dayz(guard)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(pointer["after_return"]["clip"], "other")
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(pointer["released"], "not_needed")
        self.assertIsNone(pointer["release_rule"])

    def test_a_reference_taken_with_another_window_in_front_is_no_reference(
        self,
    ) -> None:
        guard = self.real_case()
        self.desk.front = OTHER
        self.tick(guard, 0.5)  # the reference is read with OTHER in front
        self.desk.front = PERSON
        self.tick(guard)  # too soon for another reading
        self.steal_to_dayz(guard)
        entry = self.entry(guard)
        self.assertEqual(self.desk.front, PERSON)
        self.assertEqual(entry["pointer"]["after_return"]["clip"], "other")
        self.assertEqual(self.desk.releases, 0)
        self.assertIsNone(entry["pointer"]["release_rule"])

    def test_the_window_left_in_front_must_be_the_previous_one(self) -> None:
        guard = self.real_case()
        self.desk.z = [OTHER, PERSON]  # the give-back activates another app
        self.steal_to_dayz(guard)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(self.desk.front, OTHER)
        self.assertEqual(pointer["after_return"]["clip"], "other")
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(pointer["released"], "not_needed")
        self.assertIsNone(pointer["release_rule"])


class BaselineReadTest(PointerCase):
    """The reference reading itself: readers phase, outside the lock, at most
    every ~0.5 s, never with the fence up, and the handle stays in memory."""

    def counting(self):
        calls: list[tuple[int, int, int, int]] = []
        desk = self.desk

        def clip_rect():
            calls.append(desk.clip)
            return desk.clip_rect()

        return replace(desk.fns(), clip_rect=clip_rect), calls

    def test_the_reference_is_read_at_most_every_half_second(self) -> None:
        fns, calls = self.counting()
        guard = self.guard(fns=fns)
        self.arm(guard)
        self.assertEqual(len(calls), 1)
        for _ in range(10):  # 250 ms
            self.tick(guard)
        self.assertEqual(len(calls), 1)
        for _ in range(12):  # 300 ms more, past the half second
            self.tick(guard)
        self.assertEqual(len(calls), 2)

    def test_the_fence_closes_the_reference_reader_too(self) -> None:
        fns, calls = self.counting()
        guard = self.guard(fns=fns)
        self.arm(guard)
        self.desk.minimize_pending = True  # the minimize stays queued: a fence
        self.desk.clip = self.desk.rects[CLIENT]
        self.steal_to_dayz(guard)
        self.assertFalse(guard.wait_idle(0))
        reads = len(calls)
        for _ in range(30):  # 750 ms with the window still to be shown again
            self.tick(guard)
        self.assertEqual(len(calls), reads)

    def test_the_reference_is_read_outside_the_lock(self) -> None:
        owned: list[bool] = []
        box: dict = {}
        desk = self.desk

        def clip_rect():
            guard = box.get("guard")
            owned.append(guard is not None and guard._lock._is_owned())
            return desk.clip

        guard = self.guard(fns=replace(desk.fns(), clip_rect=clip_rect))
        box["guard"] = guard
        self.arm(guard)
        self.tick(guard, 1.0)  # no steal: both readings are reference readings
        self.assertEqual(len(owned), 2)
        self.assertEqual(owned, [False, False])

    def test_the_reference_handle_stays_out_of_the_log(self) -> None:
        guard = self.guard()
        self.give_back(guard)  # a reference with PERSON in front before the steal
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(
            set(pointer),
            {"at_steal", "after_return", "released", "release_rule", "recenter"},
        )
        # Only categories and flags: the handle that had the front is kept in
        # the guard, never written.
        for name in ("at_steal", "after_return"):
            self.assertEqual(set(pointer[name]), READING_KEYS, name)


class UnknownReadersTest(PointerCase):
    def test_readers_that_are_none_are_logged_as_unknown_and_change_nothing(self) -> None:
        fns = replace(
            self.desk.fns(),
            clip_rect=None,
            virtual_screen_rect=None,
            window_rect=None,
            cursor_flags=None,
            cursor_pos=None,
            client_rect=None,
            thread_capture=None,
        )
        guard = self.guard(fns=fns)
        self.give_back(guard)
        pointer = self.entry(guard)["pointer"]
        self.assertEqual(
            pointer["at_steal"],
            {
                "clip": "unknown",
                "showing": "unknown",
                "suppressed": "unknown",
                "at_run_center": "unknown",
                "capture": "unknown",
            },
        )
        self.assertEqual(pointer["released"], "not_needed")
        self.assertEqual(self.desk.releases, 0)
        summary = guard.summary()
        self.assertEqual(summary["returned"], 1)
        self.assertTrue(guard.armed)

    def test_readers_that_raise_are_logged_as_unknown_and_change_nothing(self) -> None:
        fns = replace(
            self.desk.fns(),
            clip_rect=_broken_rect,
            virtual_screen_rect=_broken_rect,
            window_rect=lambda _hwnd: _broken_rect(),
            cursor_flags=_broken_int,
        )
        guard = self.guard(fns=fns)
        self.give_back(guard)
        pointer = self.entry(guard)["pointer"]
        for name in ("at_steal", "after_return"):
            self.assertEqual(pointer[name]["clip"], "unknown")
            self.assertEqual(pointer[name]["showing"], "unknown")
            self.assertEqual(pointer[name]["suppressed"], "unknown")
        self.assertEqual(self.desk.releases, 0)
        self.assertEqual(guard.summary()["returned"], 1)

    def test_without_the_release_the_guard_still_returns_and_reports_it(self) -> None:
        fns = replace(self.desk.fns(), release_clip=None)
        guard = self.guard(fns=fns)
        self.give_back(guard)
        self.assertIs(self.entry(guard)["pointer"]["released"], False)
        self.assertEqual(self.desk.clip, self.desk.rects[CLIENT])
        self.assertEqual(guard.summary()["returned"], 1)
        self.assertEqual(self.desk.front, PERSON)


class ConstantsTest(unittest.TestCase):
    def test_the_pointer_constants_are_pinned(self) -> None:
        self.assertEqual(launch_focus.CURSOR_SHOWING, 0x0001)
        self.assertEqual(launch_focus.CURSOR_SUPPRESSED, 0x0002)
        self.assertEqual(launch_focus.SM_XVIRTUALSCREEN, 76)
        self.assertEqual(launch_focus.SM_YVIRTUALSCREEN, 77)
        self.assertEqual(launch_focus.SM_CXVIRTUALSCREEN, 78)
        self.assertEqual(launch_focus.SM_CYVIRTUALSCREEN, 79)
        self.assertEqual(launch_focus.POINTER_LATER_S, 1.0)
        self.assertEqual(launch_focus.POINTER_BASELINE_S, 5.0)
        self.assertEqual(launch_focus.POINTER_BASELINE_POLL_S, 0.5)

    def test_focus_fns_takes_the_pointer_reads_as_optional_keywords(self) -> None:
        fns = FakeDesktop().fns()
        for name in (
            "clip_rect",
            "virtual_screen_rect",
            "window_rect",
            "cursor_flags",
            "release_clip",
        ):
            self.assertTrue(callable(getattr(fns, name)), name)
        bare = replace(
            fns,
            clip_rect=None,
            virtual_screen_rect=None,
            window_rect=None,
            cursor_flags=None,
            release_clip=None,
        )
        self.assertIsNone(bare.clip_rect)


if __name__ == "__main__":
    unittest.main()
