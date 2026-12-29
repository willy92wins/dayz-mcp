"""What a steal left alone by the key rule looked like: more evidence, same decision (inbox 5fe3).

Oracle frozen before the implementation. On the audit rows of 2026-11-20 to 2026-12-04
the key rule (a switch key seen within INTENT_S) left a DayZ window in front 41 times,
in 29 of 144 runs, never at the first steal of a launch and almost always within two
polls of the key. The rows cannot say whether the person chose DayZ: they do not hold
how long DayZ then kept the front, which key it was, which window of the run took the
front, or what was in front before. Each steal entry of FocusGuard.evidence() now does:

  front_s, front_open   how long a window of the run kept the front after the steal, as
                        far as the guard's armed polls saw it, and whether it still had
                        the front at the last of them
  keys, key_down_s      the switch keys seen down during the last press ("alt", "win"
                        and "tab" in that order, joined with "+"; "unknown" when the
                        reader named none; None when no switch key was ever seen) and
                        how long the polls saw that press last
  window_n              which window of the run took the front: 1 for the first one to
                        do so under this guard, 2 for the second one, and so on
  prev_window,          what the window in front before was ("shell", "app", "none" or
  prev_front_s          "unknown") and how long the guard had seen it there

The decision does not change: same outcomes, same counters, same minimize and show
calls (since the gone-window round, Tab among the names of a switch-key press
counts as the person choosing DayZ; see test_launch_focus_window_gone.py).
Windows appear only as categories and ordinals, never as a handle, pid, class,
title or executable name. No test touches the desktop, sends input or starts a thread.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dayz_mcp import launch_focus
from dayz_mcp.launch_focus import FocusGuard
from tests.launch_focus_helpers import (
    CLIENT,
    CLIENT_PID,
    OTHER,
    PERSON,
    SERVER,
    SERVER_PID,
    FakeClock,
    FakeDesktop,
)

REPO = Path(__file__).resolve().parents[2]
START = 1000.0  # FakeClock's first reading: the guard's first arming in these tests
NEW_KEYS = {
    "front_s",
    "front_open",
    "keys",
    "key_down_s",
    "window_n",
    "prev_window",
    "prev_front_s",
}
KEY_LABELS = {
    None,
    "unknown",
    "alt",
    "win",
    "tab",
    "alt+win",
    "alt+tab",
    "win+tab",
    "alt+win+tab",
}
WINDOW_KINDS = {"shell", "app", "none", "unknown"}
DOWN = -32768  # GetAsyncKeyState: the high bit of a SHORT means the key is down now


class Desk(FakeDesktop):
    """The fake desktop plus the two readers this evidence adds."""

    def __init__(self) -> None:
        super().__init__()
        self.key_names: tuple = ()
        self.key_reads = 0
        self.kinds: dict[int, object] = {}
        self.kind_reads: list[int] = []

    def switch_key_names(self):
        self.key_reads += 1
        return self.key_names

    def window_kind(self, hwnd: int):
        self.kind_reads.append(hwnd)
        return self.kinds.get(hwnd, "app")

    def fns(self):
        return replace(
            super().fns(),
            switch_key_names=self.switch_key_names,
            window_kind=self.window_kind,
        )


class _DeliveringClock(FakeClock):
    """A clock whose `after`-th sleep lets the posted minimize take effect."""

    def __init__(self, desk: FakeDesktop, after: int) -> None:
        super().__init__()
        self.desk = desk
        self.left = after

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self.left -= 1
        if self.left == 0:
            self.desk.deliver_pending()


def steals(guard: FocusGuard) -> list[dict]:
    return [entry for entry in guard.evidence()["entries"] if entry["kind"] == "steal"]


def _broken_names():
    raise OSError("no keyboard state")


def _broken_kind(hwnd: int):
    raise OSError("no window class")


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = Desk()
        self.clock = FakeClock()

    def guard(self, **kwargs) -> FocusGuard:
        fns = kwargs.pop("fns", None) or self.desk.fns()
        clock = kwargs.pop("clock", None) or self.clock
        return FocusGuard(fns=fns, clock=clock, sleep=clock.sleep, **kwargs)

    def tick(self, guard: FocusGuard, seconds: float = 0.025) -> float:
        """One poll `seconds` later; returns the time of that poll."""
        self.clock.now += seconds
        at = self.clock.now
        guard.step()
        return at

    def press(self, *names) -> None:
        self.desk.keys = True
        self.desk.key_names = names

    def release(self) -> None:
        self.desk.keys = False
        self.desk.key_names = ()

    def key_steal(self, guard: FocusGuard, window: int = CLIENT, names=("alt",)) -> float:
        """A switch key goes down and, at the next poll, a window of the run is in
        front with the key still down. Returns the time of that poll."""
        self.press(*names)
        self.tick(guard)
        self.desk.steal(window)
        return self.tick(guard)

    def assert_seconds(self, got, want: float, name: str) -> None:
        self.assertIsInstance(got, (int, float), name)
        self.assertNotIsInstance(got, bool, name)
        self.assertAlmostEqual(got, want, delta=0.011, msg=name)
        self.assertEqual(got, round(got, 2), name)


class FrontTimeTest(_Case):
    """front_s / front_open: did the person stay in DayZ after the steal?"""

    def test_a_steal_left_alone_counts_how_long_dayz_stays_in_front(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        at = self.key_steal(guard)
        self.release()
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "user_switched")
        self.assertIs(entry["front_open"], True)
        self.assert_seconds(entry["front_s"], 0.0, "front_s")
        seen = self.tick(guard, 1.0)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], True)
        self.assert_seconds(entry["front_s"], seen - at, "front_s")
        seen = self.tick(guard, 1.5)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], True)
        self.assert_seconds(entry["front_s"], seen - at, "front_s")
        self.desk.steal(PERSON)  # the person goes back to their own window
        left = self.tick(guard, 0.5)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], left - at, "front_s")
        self.assert_seconds(entry["front_s"], 3.0, "front_s")
        self.tick(guard, 5.0)  # closed: later polls do not move it
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], 3.0, "front_s")
        self.assertEqual(self.desk.calls, [])
        self.assertEqual(guard.summary()["user_switched"], 1)

    def test_a_steal_given_back_at_once_is_closed_with_no_time(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "returned")
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], 0.0, "front_s")
        self.tick(guard, 2.0)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], 0.0, "front_s")

    def test_a_give_back_that_takes_time_counts_it(self) -> None:
        self.clock = _DeliveringClock(self.desk, after=4)
        self.desk.minimize_pending = True  # ShowWindowAsync only posts the minimize
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "returned")
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], 0.1, "front_s")  # four sleeps of POLL_S

    def test_a_give_back_that_leaves_dayz_in_front_keeps_counting(self) -> None:
        self.desk.activates_next = False  # Windows does not activate another window
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(CLIENT)
        at = self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "failed")
        self.assertIs(entry["front_open"], True)
        seen = self.tick(guard, 0.5)
        self.assertGreater(seen - at, 1.4)  # the give-back waited SETTLE_S
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], True)
        self.assert_seconds(entry["front_s"], seen - at, "front_s")
        self.desk.steal(PERSON)
        left = self.tick(guard, 0.5)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], left - at, "front_s")

    def test_what_the_guard_did_not_watch_is_not_counted(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        at = self.key_steal(guard)
        self.release()
        seen = self.tick(guard, 2.0)
        guard.disarm("run_ended")
        self.tick(guard, 3.0)
        self.tick(guard, 3.0)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], True)
        self.assert_seconds(entry["front_s"], seen - at, "front_s")

    def test_a_poll_with_no_foreground_window_ends_the_stay(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        at = self.key_steal(guard)
        self.release()
        self.desk.front = 0
        left = self.tick(guard, 0.4)
        self.tick(guard, 1.0)
        (entry,) = steals(guard)
        self.assertIs(entry["front_open"], False)
        self.assert_seconds(entry["front_s"], left - at, "front_s")

    def test_each_steal_has_its_own_stay(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        first = self.key_steal(guard)
        self.release()
        self.desk.steal(PERSON)
        left = self.tick(guard, 1.0)
        self.tick(guard, 2.0)
        second = self.key_steal(guard)
        self.release()
        seen = self.tick(guard, 0.5)
        one, two = steals(guard)
        self.assertIs(one["front_open"], False)
        self.assert_seconds(one["front_s"], left - first, "first front_s")
        self.assertIs(two["front_open"], True)
        self.assert_seconds(two["front_s"], seen - second, "second front_s")

    def test_a_steal_left_because_nobody_is_there_keeps_counting(self) -> None:
        self.desk.idle = 500.0
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(CLIENT)
        at = self.tick(guard)
        seen = self.tick(guard, 30.0)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "away")
        self.assertIs(entry["front_open"], True)
        self.assert_seconds(entry["front_s"], seen - at, "front_s")

    def test_a_snapshot_is_not_moved_by_later_polls(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.key_steal(guard)
        self.release()
        before = steals(guard)[0]
        self.tick(guard, 1.0)
        self.assert_seconds(before["front_s"], 0.0, "front_s")
        self.assert_seconds(steals(guard)[0]["front_s"], 1.0, "front_s")


class SwitchKeyTest(_Case):
    """keys / key_down_s: which switch key it was and how long it was held."""

    def test_no_switch_key_seen_leaves_both_fields_empty(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual((entry["input"], entry["outcome"]), ("none", "returned"))
        self.assertIsNone(entry["keys"])
        self.assertIsNone(entry["key_down_s"])
        self.assertEqual(self.desk.key_reads, 0)

    def test_a_key_held_until_dayz_is_in_front_is_named_and_timed(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.press("alt")
        down = self.tick(guard, 0.05)
        self.tick(guard, 0.05)
        self.tick(guard, 0.05)
        self.desk.steal(CLIENT)
        at = self.tick(guard, 0.05)
        (entry,) = steals(guard)
        self.assertEqual((entry["input"], entry["outcome"]), ("key", "user_switched"))
        self.assert_seconds(entry["key_age_s"], 0.0, "key_age_s")
        self.assertEqual(entry["keys"], "alt")
        self.assert_seconds(entry["key_down_s"], at - down, "key_down_s")
        self.assert_seconds(entry["key_down_s"], 0.15, "key_down_s")

    def test_a_tap_seen_by_one_poll_lasts_no_time(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.press("win")
        self.tick(guard)
        self.release()
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["input"], "key")
        self.assertEqual(entry["keys"], "win")
        self.assert_seconds(entry["key_down_s"], 0.0, "key_down_s")
        self.assert_seconds(entry["key_age_s"], 0.05, "key_age_s")

    def test_the_keys_of_one_press_are_named_in_a_fixed_order(self) -> None:
        for names, label in (
            (("alt",), "alt"),
            (("win",), "win"),
            (("alt", "tab"), "alt+tab"),
            (("tab", "alt"), "alt+tab"),
            (("win", "tab"), "win+tab"),
            (("win", "alt"), "alt+win"),
            (("tab", "win", "alt"), "alt+win+tab"),
        ):
            with self.subTest(names=names):
                self.setUp()
                guard = self.guard()
                guard.add_pids([CLIENT_PID])
                self.tick(guard)
                self.key_steal(guard, names=names)
                (entry,) = steals(guard)
                self.assertEqual(entry["keys"], label)

    def test_keys_seen_at_different_polls_of_one_press_add_up(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.press("alt")
        self.tick(guard)
        self.press("alt", "tab")  # Tab goes down for one poll...
        self.tick(guard)
        self.press("alt")  # ...and up again while Alt stays down
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "alt+tab")

    def test_a_new_press_starts_again(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.press("alt", "tab")
        self.tick(guard)
        self.tick(guard, 0.5)
        self.release()
        self.tick(guard)
        self.press("win")
        down = self.tick(guard, 0.05)
        self.desk.steal(CLIENT)
        at = self.tick(guard, 0.05)
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "win")
        self.assert_seconds(entry["key_down_s"], at - down, "key_down_s")
        self.assert_seconds(entry["key_down_s"], 0.05, "key_down_s")

    def test_an_old_press_is_still_described(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.press("alt", "tab")
        down = self.tick(guard)
        last = self.tick(guard, 0.1)
        self.release()
        self.tick(guard)
        self.tick(guard, 5.0)
        self.desk.steal(CLIENT)
        at = self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual((entry["input"], entry["outcome"]), ("none", "returned"))
        self.assertEqual(entry["keys"], "alt+tab")
        self.assert_seconds(entry["key_down_s"], last - down, "key_down_s")
        self.assert_seconds(entry["key_age_s"], at - last, "key_age_s")

    def test_without_the_reader_a_switch_key_is_unknown(self) -> None:
        guard = self.guard(fns=FakeDesktop.fns(self.desk))  # the helper's ten callables
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.key_steal(guard)
        (entry,) = steals(guard)
        self.assertEqual((entry["input"], entry["outcome"]), ("key", "user_switched"))
        self.assertEqual(entry["keys"], "unknown")
        self.assert_seconds(entry["key_down_s"], 0.025, "key_down_s")

    def test_without_the_reader_no_key_is_still_none(self) -> None:
        guard = self.guard(fns=FakeDesktop.fns(self.desk))
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertIsNone(entry["keys"])
        self.assertIsNone(entry["key_down_s"])

    def test_a_reader_that_fails_or_answers_nonsense_is_unknown_and_changes_nothing(
        self,
    ) -> None:
        for name, reader in (
            ("raises", _broken_names),
            ("answers None", lambda: None),
            ("answers a number", lambda: 5),
            ("answers other names", lambda: ("ctrl", 7, None, "ALT")),
        ):
            with self.subTest(reader=name):
                self.setUp()
                guard = self.guard(
                    fns=replace(self.desk.fns(), switch_key_names=reader)
                )
                guard.add_pids([CLIENT_PID])
                self.tick(guard)
                self.key_steal(guard)
                (entry,) = steals(guard)
                self.assertEqual(entry["keys"], "unknown")
                self.assertEqual(
                    (entry["input"], entry["outcome"]), ("key", "user_switched")
                )
                self.assertEqual(self.desk.calls, [])
                self.assertTrue(guard.armed)

    def test_the_reader_is_asked_only_while_a_switch_key_is_down(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        for _ in range(5):
            self.tick(guard)
        self.assertEqual(self.desk.key_reads, 0)
        self.press("alt")
        self.tick(guard)
        self.tick(guard)
        self.assertEqual(self.desk.key_reads, 2)
        self.release()
        self.desk.key_names = ("tab",)  # typing: no switch key is down
        for _ in range(3):
            self.tick(guard)
        self.assertEqual(self.desk.key_reads, 2)


class WindowOrdinalTest(_Case):
    """window_n: which window of the run took the front."""

    def test_the_windows_are_numbered_in_the_order_they_first_took_the_front(
        self,
    ) -> None:
        guard = self.guard(max_returns=10)
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        for window in (SERVER, CLIENT, SERVER, CLIENT, CLIENT):
            self.desk.steal(window)
            self.tick(guard)
            self.tick(guard)
        entries = steals(guard)
        self.assertEqual([entry["outcome"] for entry in entries], ["returned"] * 5)
        self.assertEqual([entry["window_n"] for entry in entries], [1, 2, 1, 2, 2])
        for entry in entries:
            self.assertIsInstance(entry["window_n"], int)
            self.assertNotIsInstance(entry["window_n"], bool)

    def test_a_steal_left_alone_is_numbered_too(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        self.key_steal(guard, window=CLIENT)
        self.release()
        self.desk.steal(PERSON)
        self.tick(guard)
        self.key_steal(guard, window=SERVER)
        self.release()
        self.desk.steal(PERSON)
        self.tick(guard)
        self.key_steal(guard, window=CLIENT)
        entries = steals(guard)
        self.assertEqual(
            [entry["outcome"] for entry in entries], ["user_switched"] * 3
        )
        self.assertEqual([entry["window_n"] for entry in entries], [1, 2, 1])


class PreviousWindowTest(_Case):
    """prev_window / prev_front_s: what was in front before, and for how long."""

    def test_the_window_in_front_before_is_classed_by_the_reader(self) -> None:
        for kind in ("shell", "app"):
            with self.subTest(kind=kind):
                self.setUp()
                self.desk.kinds[PERSON] = kind
                guard = self.guard()
                guard.add_pids([CLIENT_PID])
                self.tick(guard)
                self.desk.steal(CLIENT)
                self.tick(guard)
                (entry,) = steals(guard)
                self.assertEqual(entry["prev_window"], kind)
                self.assertEqual(self.desk.kind_reads, [PERSON])

    def test_no_window_in_front_before_is_none_and_nothing_is_read(self) -> None:
        self.desk.steal(CLIENT)  # DayZ is already in front when the guard is armed
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "no_previous")
        self.assertEqual(entry["prev_window"], "none")
        self.assertIsNone(entry["prev_front_s"])
        self.assertEqual(self.desk.kind_reads, [])

    def test_without_the_reader_or_with_one_that_fails_the_class_is_unknown(
        self,
    ) -> None:
        for name, reader in (
            ("missing", None),
            ("raises", _broken_kind),
            ("answers another word", lambda hwnd: "desktop"),
            ("answers a reserved word", lambda hwnd: "none"),
            ("answers a number", lambda hwnd: 7),
            ("answers None", lambda hwnd: None),
        ):
            with self.subTest(reader=name):
                self.setUp()
                guard = self.guard(fns=replace(self.desk.fns(), window_kind=reader))
                guard.add_pids([CLIENT_PID])
                self.tick(guard)
                self.desk.steal(CLIENT)
                self.tick(guard)
                (entry,) = steals(guard)
                self.assertEqual(entry["prev_window"], "unknown")
                self.assertEqual(entry["outcome"], "returned")
                self.assertEqual(self.desk.minimizes(), [CLIENT])
                self.assertTrue(guard.armed)

    def test_the_class_is_read_once_per_steal_and_not_at_every_poll(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        for _ in range(10):
            self.tick(guard)
        self.assertEqual(self.desk.kind_reads, [])
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.tick(guard)
        self.tick(guard)
        self.assertEqual(self.desk.kind_reads, [PERSON])

    def test_it_holds_how_long_the_guard_had_seen_that_window_in_front(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        seen = self.tick(guard)
        self.tick(guard, 2.0)
        self.desk.steal(CLIENT)
        at = self.tick(guard)
        (entry,) = steals(guard)
        self.assert_seconds(entry["prev_front_s"], at - seen, "prev_front_s")

    def test_a_window_named_at_arming_counts_from_the_arming(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID], foreground_before=PERSON)
        self.desk.steal(CLIENT)
        at = self.tick(guard, 0.5)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "returned")
        self.assert_seconds(entry["prev_front_s"], at - START, "prev_front_s")
        self.assert_seconds(entry["prev_front_s"], 0.5, "prev_front_s")

    def test_another_window_in_between_starts_it_again(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.desk.steal(OTHER)  # the person changes window
        changed = self.tick(guard, 1.0)
        self.tick(guard, 3.0)
        self.desk.steal(CLIENT)
        at = self.tick(guard)
        (entry,) = steals(guard)
        self.assert_seconds(entry["prev_front_s"], at - changed, "prev_front_s")
        self.assertEqual(self.desk.kind_reads, [OTHER])

    def test_a_steal_in_between_does_not_start_it_again(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID])
        seen = self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard, 1.0)  # given back to the person's window
        self.tick(guard, 1.0)
        self.desk.steal(CLIENT)
        at = self.tick(guard, 1.0)
        one, two = steals(guard)
        self.assertEqual((one["outcome"], two["outcome"]), ("returned", "returned"))
        self.assert_seconds(two["prev_front_s"], at - seen, "prev_front_s")

    def test_arming_again_with_the_same_window_does_not_start_it_again(self) -> None:
        guard = self.guard()
        guard.add_pids([SERVER_PID], foreground_before=PERSON)
        self.tick(guard, 4.0)
        self.assertTrue(guard.extend([CLIENT_PID], foreground_before=PERSON))
        self.desk.steal(CLIENT)
        at = self.tick(guard, 1.0)
        (entry,) = steals(guard)
        self.assert_seconds(entry["prev_front_s"], at - START, "prev_front_s")

    def test_arming_again_with_another_window_starts_it_at_that_arming(self) -> None:
        guard = self.guard()
        guard.add_pids([SERVER_PID], foreground_before=PERSON)
        again = self.tick(guard, 4.0)
        self.assertTrue(guard.extend([CLIENT_PID], foreground_before=OTHER))
        self.desk.steal(CLIENT)
        at = self.tick(guard, 1.0)
        (entry,) = steals(guard)
        self.assert_seconds(entry["prev_front_s"], at - again, "prev_front_s")
        self.assertEqual(self.desk.kind_reads, [PERSON, OTHER])


class ClassifyWindowTest(unittest.TestCase):
    """classify_window(shell_pid, pid, class_name): the rule behind window_kind."""

    def test_a_window_of_the_shell_process_is_shell(self) -> None:
        for name in (
            "Shell_TrayWnd",
            "Shell_SecondaryTrayWnd",
            "Progman",
            "WorkerW",
            "XamlExplorerHostIslandWindow",
        ):
            self.assertEqual(launch_focus.classify_window(4, 4, name), "shell", name)

    def test_a_folder_window_or_an_application_frame_of_the_shell_process_is_app(
        self,
    ) -> None:
        for name in ("CabinetWClass", "ExploreWClass", "ApplicationFrameWindow"):
            self.assertEqual(launch_focus.classify_window(4, 4, name), "app", name)

    def test_a_window_of_another_process_is_app_whatever_its_class(self) -> None:
        for name in ("Chrome_WidgetWin_1", "Shell_TrayWnd", "CabinetWClass", ""):
            self.assertEqual(launch_focus.classify_window(4, 9, name), "app", name)

    def test_what_cannot_be_told_is_unknown(self) -> None:
        # No shell window, a window whose process cannot be read, a class that
        # cannot be read for a window of the shell process.
        self.assertEqual(launch_focus.classify_window(0, 9, "Shell_TrayWnd"), "unknown")
        self.assertEqual(launch_focus.classify_window(0, 0, "Shell_TrayWnd"), "unknown")
        self.assertEqual(launch_focus.classify_window(4, 0, "Shell_TrayWnd"), "unknown")
        self.assertEqual(launch_focus.classify_window(4, 4, ""), "unknown")


class _Call:
    def __init__(self, answer) -> None:
        self.argtypes = None
        self.restype = None
        self.answer = answer
        self.args: list[tuple] = []

    def __call__(self, *args):
        self.args.append(args)
        return self.answer(*args) if callable(self.answer) else self.answer


class RealReadersTest(unittest.TestCase):
    """The two readers of the real binding, through a fake WinDLL."""

    SHELL, TASKBAR, FOLDER, BROWSER = 0x90, 0x91, 0x92, 0x93

    def setUp(self) -> None:
        self.keys: dict[int, int] = {}
        self.shell = self.SHELL
        self.pids = {self.SHELL: 4, self.TASKBAR: 4, self.FOLDER: 4, self.BROWSER: 9}
        self.classes = {
            self.SHELL: "Progman",
            self.TASKBAR: "Shell_TrayWnd",
            self.FOLDER: "CabinetWClass",
            self.BROWSER: "Chrome_WidgetWin_1",
        }
        self.counts: list[tuple[int, int]] = []

        def thread_pid(hwnd, ref) -> int:
            ref._obj.value = self.pids.get(hwnd, 0)
            return 77

        def class_name(hwnd, buffer, count) -> int:
            self.counts.append((count, len(buffer)))
            name = self.classes.get(hwnd, "")
            buffer.value = name
            return len(name)

        self.user32 = SimpleNamespace(
            GetForegroundWindow=_Call(self.BROWSER),
            GetWindowThreadProcessId=_Call(thread_pid),
            IsWindow=_Call(1),
            IsIconic=_Call(0),
            IsWindowVisible=_Call(1),
            ShowWindowAsync=_Call(1),
            GetLastInputInfo=_Call(1),
            GetAsyncKeyState=_Call(lambda vk: self.keys.get(vk, 0)),
            GetCursorPos=_Call(1),
            WindowFromPoint=_Call(0),
            GetAncestor=_Call(0),
            GetShellWindow=_Call(lambda: self.shell),
            GetClassNameW=_Call(class_name),
            # Bound, never needed by these readers: the pointer measurement of
            # inbox 62f0 reads the clip and never sets it here.
            GetClipCursor=_Call(1),
            ClipCursor=_Call(1),
            GetSystemMetrics=_Call(lambda index: {76: 0, 77: 0, 78: 1920, 79: 1080}.get(index, 0)),
            GetWindowRect=_Call(1),
            GetCursorInfo=_Call(1),
            GetClientRect=_Call(1),
            ClientToScreen=_Call(1),
            GetGUIThreadInfo=_Call(1),
            PostMessageW=_Call(1),
        )
        libraries = {
            "user32": self.user32,
            "kernel32": SimpleNamespace(GetTickCount=_Call(0)),
        }

        def windll(name, use_last_error=False):
            return libraries[name]

        with patch("ctypes.WinDLL", create=True, side_effect=windll):
            self.bound = launch_focus.bind_real_win32()

    def test_it_names_the_switch_keys_that_are_down(self) -> None:
        for state, names in (
            ({}, set()),
            ({0x12: DOWN}, {"alt"}),
            ({0x5B: DOWN}, {"win"}),
            ({0x5C: DOWN}, {"win"}),
            ({0x12: DOWN, 0x09: DOWN}, {"alt", "tab"}),
            ({0x5C: DOWN, 0x09: DOWN}, {"win", "tab"}),
            ({0x12: DOWN, 0x5B: DOWN, 0x09: DOWN}, {"alt", "win", "tab"}),
            # Only the high bit means down: 1 is "pressed since the last read".
            ({0x12: 1, 0x5B: 1, 0x5C: 1, 0x09: 1}, set()),
        ):
            self.keys.clear()
            self.keys.update(state)
            self.assertEqual(set(self.bound.switch_key_names()), names, state)
        # Alt, the two Windows keys and Tab: no other key is ever read.
        asked = {args[0] for args in self.user32.GetAsyncKeyState.args}
        self.assertEqual(asked, {0x12, 0x5B, 0x5C, 0x09})

    def test_it_classes_a_window_by_the_shell_process_and_its_class(self) -> None:
        self.assertEqual(self.bound.window_kind(self.TASKBAR), "shell")
        self.assertEqual(self.bound.window_kind(self.FOLDER), "app")
        self.assertEqual(self.bound.window_kind(self.BROWSER), "app")
        self.assertTrue(self.counts)
        for count, length in self.counts:
            # GetClassNameW takes the buffer's length in characters, and a window
            # class name has at most 256.
            self.assertEqual(count, length)
            self.assertGreaterEqual(length, 256)

    def test_without_a_readable_class_or_a_shell_window_it_is_unknown(self) -> None:
        self.classes[self.TASKBAR] = ""  # GetClassNameW failed: no characters
        self.assertEqual(self.bound.window_kind(self.TASKBAR), "unknown")
        self.shell = None  # GetShellWindow: no shell
        self.assertEqual(self.bound.window_kind(self.TASKBAR), "unknown")
        self.assertEqual(self.bound.window_kind(self.BROWSER), "unknown")

    def test_the_readers_only_read(self) -> None:
        self.keys[0x12] = DOWN
        self.bound.switch_key_names()
        self.bound.window_kind(self.TASKBAR)
        self.assertEqual(self.user32.ShowWindowAsync.args, [])
        self.assertEqual(self.user32.ClipCursor.args, [])


class ShapeTest(_Case):
    def test_every_steal_entry_holds_the_new_fields_as_plain_values(self) -> None:
        guard = self.guard(max_returns=1)
        guard.add_pids([CLIENT_PID], foreground_before=PERSON)
        self.tick(guard)
        self.key_steal(guard)  # user_switched
        self.release()
        self.desk.steal(PERSON)
        self.tick(guard)
        self.tick(guard, 1.0)
        self.desk.steal(CLIENT)
        self.tick(guard)  # returned
        self.desk.steal(CLIENT)
        self.tick(guard)  # max_returns: the guard disarms
        evidence = guard.evidence()
        self.assertEqual(json.loads(json.dumps(evidence)), evidence)
        entries = evidence["entries"]
        self.assertEqual(
            [(entry["kind"], entry.get("outcome")) for entry in entries],
            [
                ("arm", None),
                ("steal", "user_switched"),
                ("steal", "returned"),
                ("steal", "max_returns"),
            ],
        )
        self.assertFalse(NEW_KEYS & set(entries[0]))
        for entry in entries[1:]:
            self.assertLessEqual(NEW_KEYS, set(entry))
            self.assertIsInstance(entry["front_open"], bool)
            self.assertIsNotNone(entry["front_s"])
            self.assertIn(entry["keys"], KEY_LABELS)
            self.assertIn(entry["prev_window"], WINDOW_KINDS)
            self.assertIsInstance(entry["window_n"], int)
            self.assertNotIsInstance(entry["window_n"], bool)
            self.assertGreaterEqual(entry["window_n"], 1)
            for name in ("front_s", "key_down_s", "prev_front_s"):
                value = entry[name]
                if value is None:
                    continue
                self.assertIsInstance(value, (int, float), name)
                self.assertNotIsInstance(value, bool, name)
                self.assertGreaterEqual(value, 0.0, name)
                self.assertEqual(value, round(value, 2), name)

    def test_the_decision_does_not_depend_on_the_readers(self) -> None:
        def play(fns_of):
            desk = Desk()
            clock = FakeClock()
            guard = FocusGuard(fns=fns_of(desk), clock=clock, sleep=clock.sleep)

            def tick(seconds: float = 0.025) -> None:
                clock.now += seconds
                guard.step()

            guard.add_pids([CLIENT_PID])
            tick()
            desk.keys, desk.key_names = True, ("alt", "tab")
            tick()
            desk.steal(CLIENT)
            tick()  # left alone: a switch key
            desk.keys, desk.key_names = False, ()
            desk.steal(PERSON)
            tick()
            tick(1.0)
            desk.steal(CLIENT)
            tick()  # given back
            tick()
            desk.mouse, desk.cursor = True, OTHER
            tick()
            desk.mouse = False
            desk.steal(CLIENT)
            tick()  # left alone: a click outside the person's window
            return (
                guard.summary(),
                list(desk.calls),
                [(entry["input"], entry["outcome"]) for entry in steals(guard)],
            )

        with_readers = play(lambda desk: desk.fns())
        without = play(lambda desk: FakeDesktop.fns(desk))
        broken = play(
            lambda desk: replace(
                desk.fns(), switch_key_names=_broken_names, window_kind=_broken_kind
            )
        )
        self.assertEqual(with_readers, without)
        self.assertEqual(with_readers, broken)
        summary, calls, decided = with_readers
        self.assertEqual(
            (summary["steals"], summary["user_switched"], summary["returned"]),
            (3, 2, 1),
        )
        self.assertEqual(calls, [("minimize", CLIENT), ("show_no_activate", CLIENT)])
        self.assertEqual(
            decided,
            [("key", "user_switched"), ("none", "returned"), ("mouse", "user_switched")],
        )


class DocsTest(unittest.TestCase):
    def test_the_changelog_names_the_new_fields_after_1_6(self) -> None:
        changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
        after_1_6 = changelog[
            changelog.index("## [Unreleased]") : changelog.index("## [1.6]")
        ]
        for name in sorted(NEW_KEYS):
            self.assertIn("`%s`" % name, after_1_6, name)
        self.assertIn("5fe3", after_1_6)


if __name__ == "__main__":
    unittest.main()
