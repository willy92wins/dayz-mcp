"""The readers of the evidence take no part in what the guard decides (inbox 5fe3).

A review of the first round of this evidence found two things its tests did not pin.
Frozen before the fix:

  1. The kind of the window in front before (FocusFns.window_kind) is read after the
     guard has decided what to do with the steal and, when it gives the front back,
     after the give-back; and without the guard's lock. A reader that is slow then
     moves neither the decision nor the give-back, and one that hangs does not keep
     evidence(), summary(), add_pids() or extend() waiting. Until it has answered,
     the entry says "unknown".
  2. Whatever a reader answers, an entry holds only the words of the contract, as
     plain strings, and no answer can raise out of step().
  3. The names of the keys (FocusFns.switch_key_names) are read the same way: when
     a poll that saw a switch key down has read and decided everything else, and
     without the guard's lock. A steal logged by that poll gets the names of that
     poll; a later poll does not change them.
  4. A window that the guard minimized and still has to show again comes before the
     evidence: no reader is asked while one waits, so a reader cannot hold that
     show back. The kind is read when none waits, before run() returns.

Two tests start a thread: they check that another thread is not kept waiting. No
test touches the desktop or sends input.
"""
from __future__ import annotations

import json
import threading
import unittest
from dataclasses import replace

from dayz_mcp import launch_focus
from dayz_mcp.launch_focus import FocusGuard
from tests.launch_focus_helpers import (
    CLIENT,
    CLIENT_PID,
    PERSON,
    FakeClock,
    FakeDesktop,
)

START = 1000.0  # FakeClock's first reading
WAIT_S = 1.0  # how long a test waits for another thread before it calls it stuck
KEY_LABELS = {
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


class Desk(FakeDesktop):
    """The fake desktop plus the two readers of the evidence. A read of a kind is
    noted in `calls`, next to the minimize and show calls, to see their order."""

    def __init__(self) -> None:
        super().__init__()
        self.key_names: tuple = ()
        self.kinds: dict[int, object] = {}
        self.on_kind = None
        self.on_names = None

    def switch_key_names(self):
        if self.on_names is not None:
            self.on_names()
        return self.key_names

    def window_kind(self, hwnd: int):
        self.calls.append(("kind", hwnd))
        if self.on_kind is not None:
            self.on_kind(hwnd)
        return self.kinds.get(hwnd, "app")

    def fns(self):
        return replace(
            super().fns(),
            switch_key_names=self.switch_key_names,
            window_kind=self.window_kind,
        )


class _Raising(str):
    """A text whose comparison fails."""

    def __eq__(self, other):
        raise ValueError("no comparison")

    __hash__ = str.__hash__


class _Claiming(str):
    """A text that claims to equal anything."""

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False

    __hash__ = str.__hash__


class _Late(str):
    """A text that compares as itself once; after that its comparison fails."""

    asked = 0

    def __eq__(self, other):
        self.asked += 1
        if self.asked > 1:
            raise ValueError("no comparison")
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def steals(guard: FocusGuard) -> list[dict]:
    return [entry for entry in guard.evidence()["entries"] if entry["kind"] == "steal"]


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = Desk()
        self.clock = FakeClock()

    def guard(self) -> FocusGuard:
        guard = FocusGuard(
            fns=self.desk.fns(), clock=self.clock, sleep=self.clock.sleep
        )
        guard.add_pids([CLIENT_PID])
        self.tick(guard)  # the person's window is seen in front
        return guard

    def tick(self, guard: FocusGuard, seconds: float = 0.025) -> None:
        self.clock.now += seconds
        guard.step()

    def plain_steal(self, guard: FocusGuard) -> dict:
        """DayZ takes the front with no input of the person: the guard gives it back."""
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        return entry

    def key_steal(self, guard: FocusGuard, names) -> dict:
        """A switch key goes down and DayZ is in front at the next poll: left alone."""
        self.desk.keys = True
        self.desk.key_names = names
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        return entry


class LateKindReaderTest(_Case):
    """The kind of the previous window is evidence, read when the steal is over."""

    def test_a_slow_reader_does_not_move_the_decision(self) -> None:
        def play(reader_takes: float):
            desk = Desk()
            clock = FakeClock()
            # The person's idle time grows with the clock. At the steal it is 0.05 s
            # under PRESENT_S: the person is present and the guard gives the front back.
            def idle() -> float:
                return launch_focus.PRESENT_S - 0.1 + (clock.now - START)

            desk.idle_s = idle

            def slow(hwnd: int) -> None:
                clock.now += reader_takes

            desk.on_kind = slow
            guard = FocusGuard(fns=desk.fns(), clock=clock, sleep=clock.sleep)
            guard.add_pids([CLIENT_PID])
            clock.now += 0.025
            guard.step()
            desk.steal(CLIENT)
            clock.now += 0.025
            guard.step()
            (entry,) = steals(guard)
            return (
                entry["outcome"],
                [call for call in desk.calls if call[0] != "kind"],
                guard.summary(),
                entry["prev_window"],
                desk.front,
            )

        fast = play(0.0)
        slow = play(0.20)
        self.assertEqual(fast[0], "returned")
        self.assertEqual(fast[1], [("minimize", CLIENT), ("show_no_activate", CLIENT)])
        self.assertEqual(fast[3], "app")
        self.assertEqual(fast[4], PERSON)
        self.assertEqual(slow, fast)

    def test_the_kind_is_read_after_the_give_back(self) -> None:
        guard = self.guard()
        entry = self.plain_steal(guard)
        self.assertEqual(entry["outcome"], "returned")
        self.assertEqual(
            self.desk.calls,
            [
                ("minimize", CLIENT),
                ("show_no_activate", CLIENT),
                ("kind", PERSON),
            ],
        )
        self.assertEqual(entry["prev_window"], "app")

    def test_a_steal_left_alone_has_its_kind_when_the_poll_ends(self) -> None:
        guard = self.guard()
        self.desk.kinds[PERSON] = "shell"
        entry = self.key_steal(guard, ("alt",))
        self.assertEqual(entry["outcome"], "user_switched")
        self.assertEqual(entry["prev_window"], "shell")
        self.assertEqual(self.desk.calls, [("kind", PERSON)])
        self.tick(guard)  # read once: later polls of the same steal do not ask again
        self.tick(guard)
        self.assertEqual(self.desk.calls, [("kind", PERSON)])

    def test_a_reader_that_hangs_does_not_keep_other_threads_waiting(self) -> None:
        guard = self.guard()
        seen: list[dict] = []
        in_time: list[bool] = []
        threads: list[threading.Thread] = []

        def hangs(hwnd: int) -> None:
            def ask() -> None:
                seen.append(guard.evidence())
                seen.append(guard.summary())

            thread = threading.Thread(target=ask, daemon=True)
            threads.append(thread)
            thread.start()
            thread.join(WAIT_S)
            in_time.append(not thread.is_alive())

        self.desk.on_kind = hangs
        self.addCleanup(lambda: [thread.join(WAIT_S) for thread in threads])
        entry = self.plain_steal(guard)
        self.assertEqual(
            in_time, [True], "evidence() and summary() waited for the reader"
        )
        (during,) = [item for item in seen[0]["entries"] if item["kind"] == "steal"]
        # Decided and given back before the reader was asked; not answered yet.
        self.assertEqual(during["outcome"], "returned")
        self.assertEqual(during["prev_window"], "unknown")
        self.assertEqual(seen[1]["returned"], 1)
        self.assertEqual(entry["prev_window"], "app")

    def test_a_poll_that_fails_after_logging_a_steal_still_reads_the_kind(
        self,
    ) -> None:
        guard = self.guard()

        def broken() -> float:
            raise OSError("no idle time")

        guard.fns = replace(guard.fns, idle_s=broken)
        self.desk.steal(CLIENT)
        with self.assertRaises(OSError):
            self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["prev_window"], "app")
        self.assertEqual(self.desk.calls, [("kind", PERSON)])

    def test_an_exception_of_a_poll_still_leaves_it(self) -> None:
        guard = self.guard()

        def broken() -> int:
            raise OSError("no foreground")

        guard.fns = replace(guard.fns, foreground=broken)
        with self.assertRaises(OSError):
            self.tick(guard)


class LateNamesReaderTest(_Case):
    """The names of the keys are evidence too, read when the poll is over."""

    def press_and_steal(self, guard: FocusGuard, names) -> dict:
        """A switch key goes down and DayZ takes the front before the next poll."""
        self.desk.keys = True
        self.desk.key_names = names
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        return entry

    def test_the_names_are_read_when_the_poll_has_decided(self) -> None:
        guard = self.guard()
        seen: list[list[dict]] = []
        self.desk.on_names = lambda: seen.append(steals(guard))
        entry = self.press_and_steal(guard, ("alt",))
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 1, "the names were read before the steal")
        (during,) = seen[0]
        self.assertEqual(during["outcome"], "user_switched")
        self.assertIn(during["keys"], KEY_LABELS)
        self.assertEqual(entry["keys"], "alt")

    def test_a_names_reader_that_hangs_does_not_keep_other_threads_waiting(
        self,
    ) -> None:
        guard = self.guard()
        seen: list[dict] = []
        in_time: list[bool] = []
        threads: list[threading.Thread] = []

        def hangs() -> None:
            def ask() -> None:
                seen.append(guard.evidence())
                seen.append(guard.summary())

            thread = threading.Thread(target=ask, daemon=True)
            threads.append(thread)
            thread.start()
            thread.join(WAIT_S)
            in_time.append(not thread.is_alive())

        self.desk.on_names = hangs
        self.addCleanup(lambda: [thread.join(WAIT_S) for thread in threads])
        entry = self.press_and_steal(guard, ("alt", "tab"))
        self.assertEqual(
            in_time, [True], "evidence() and summary() waited for the reader"
        )
        (during,) = [item for item in seen[0]["entries"] if item["kind"] == "steal"]
        self.assertEqual(during["outcome"], "user_switched")
        self.assertEqual(seen[1]["user_switched"], 1)
        self.assertEqual(entry["keys"], "alt+tab")

    def test_a_steal_at_the_first_poll_of_a_press_has_the_names_of_that_poll(
        self,
    ) -> None:
        for names, label in (
            (("alt",), "alt"),
            (("tab", "alt"), "alt+tab"),
            (("win",), "win"),
            ((), "unknown"),
        ):
            with self.subTest(names=names):
                self.setUp()
                guard = self.guard()
                entry = self.press_and_steal(guard, names)
                self.assertEqual(entry["outcome"], "user_switched")
                self.assertEqual(entry["keys"], label)
                self.assertEqual(entry["key_down_s"], 0.0)

    def test_the_poll_of_the_steal_adds_its_names_to_those_of_the_press(self) -> None:
        guard = self.guard()
        self.desk.keys = True
        self.desk.key_names = ("alt",)
        self.tick(guard)
        self.desk.key_names = ("tab",)
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "alt+tab")

    def test_names_seen_after_the_steal_do_not_reach_its_entry(self) -> None:
        guard = self.guard()
        entry = self.key_steal(guard, ("alt",))
        self.assertEqual(entry["keys"], "alt")
        self.desk.key_names = ("alt", "tab")
        self.tick(guard)  # the key is still down and DayZ is still in front
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "alt")

    def test_a_new_press_after_the_steal_does_not_reach_its_entry(self) -> None:
        guard = self.guard()
        self.desk.keys = True
        self.desk.key_names = ("alt",)
        self.tick(guard)
        self.desk.keys = False
        self.desk.steal(CLIENT)
        self.tick(guard)  # released: the steal is logged with the names of the press
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "alt")
        self.desk.keys = True
        self.desk.key_names = ("win",)
        self.tick(guard)  # a new press while DayZ is still in front
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "alt")

    def test_the_names_are_asked_once_for_each_poll_that_saw_a_key_down(self) -> None:
        guard = self.guard()
        asked: list[int] = []
        self.desk.on_names = lambda: asked.append(1)
        self.tick(guard)  # no key down: not asked
        self.assertEqual(len(asked), 0)
        self.desk.keys = True
        self.desk.key_names = ("alt",)
        self.tick(guard)
        self.tick(guard)
        self.assertEqual(len(asked), 2)
        self.desk.keys = False
        self.desk.steal(CLIENT)
        self.tick(guard)  # released: the steal keeps the names of the press
        self.tick(guard)
        self.assertEqual(len(asked), 2)
        (entry,) = steals(guard)
        self.assertEqual(entry["outcome"], "user_switched")
        self.assertEqual(entry["keys"], "alt")

    def test_a_poll_that_fails_after_a_key_was_seen_still_reads_the_names(
        self,
    ) -> None:
        guard = self.guard()
        asked: list[int] = []
        self.desk.on_names = lambda: asked.append(1)
        self.desk.keys = True
        self.desk.key_names = ("win",)

        def broken() -> int:
            raise OSError("no foreground")

        good = guard.fns
        guard.fns = replace(good, foreground=broken)
        with self.assertRaises(OSError):
            self.tick(guard)
        self.assertEqual(len(asked), 1)
        guard.fns = good
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(entry["keys"], "win")


class RestoreFirstTest(_Case):
    """A window the guard still has to show again comes before the evidence."""

    def late_minimize(self, guard: FocusGuard) -> dict:
        """The minimize of the give-back does not take effect: the guard gives up,
        disarms and keeps the window to show it again when the minimize lands."""
        self.desk.minimize_pending = True  # ShowWindowAsync only posts the minimize
        self.desk.steal(CLIENT)
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertFalse(guard.armed)
        self.assertFalse(guard.wait_idle(0))
        return entry

    def test_the_kind_is_asked_when_no_window_waits_to_be_shown_again(self) -> None:
        guard = self.guard()
        waiting: list[bool] = []
        self.desk.on_kind = lambda hwnd: waiting.append(not guard.wait_idle(0))
        entry = self.late_minimize(guard)
        self.assertEqual(self.desk.calls, [("minimize", CLIENT)])
        self.assertEqual(entry["prev_window"], "unknown")
        self.desk.deliver_pending()  # the minimize lands
        for _ in range(3):
            self.tick(guard)
        (entry,) = steals(guard)
        self.assertEqual(
            self.desk.calls,
            [
                ("minimize", CLIENT),
                ("show_no_activate", CLIENT),
                ("kind", PERSON),
            ],
        )
        self.assertEqual(waiting, [False])
        self.assertTrue(guard.wait_idle(0))
        self.assertEqual(entry["prev_window"], "app")
        self.tick(guard)  # read once
        self.assertEqual(self.desk.calls.count(("kind", PERSON)), 1)

    def test_run_returns_with_the_kind_read(self) -> None:
        guard = self.guard()
        self.desk.kinds[PERSON] = "shell"
        self.late_minimize(guard)
        self.desk.deliver_pending()
        summary = guard.run()
        self.assertEqual(summary["disarmed"], "restore_failed")
        self.assertEqual(self.desk.shows(), [CLIENT])
        (entry,) = steals(guard)
        self.assertEqual(entry["prev_window"], "shell")

    def test_a_window_that_is_gone_does_not_keep_the_kind_waiting(self) -> None:
        guard = self.guard()
        self.late_minimize(guard)
        del self.desk.pids[CLIENT]  # the window was closed: nothing to show again
        self.tick(guard)
        (entry,) = steals(guard)
        self.assertTrue(guard.wait_idle(0))
        self.assertEqual(entry["prev_window"], "app")
        self.assertEqual(self.desk.shows(), [])

    def test_the_names_are_not_asked_while_a_window_waits_to_be_shown_again(
        self,
    ) -> None:
        guard = self.guard()
        asked: list[int] = []
        self.desk.on_names = lambda: asked.append(1)
        self.late_minimize(guard)
        self.desk.keys = True
        self.desk.key_names = ("alt",)
        self.tick(guard)
        self.tick(guard)
        self.assertEqual(asked, [])


class OddAnswerTest(_Case):
    """A reader may answer anything: an entry holds only the words of the contract."""

    def test_a_kind_whose_comparison_fails_is_unknown_and_the_poll_ends(self) -> None:
        guard = self.guard()
        self.desk.kinds[PERSON] = _Raising("app")
        entry = self.plain_steal(guard)
        self.assertEqual(entry["outcome"], "returned")
        self.assertIs(type(entry["prev_window"]), str)
        self.assertEqual(entry["prev_window"], "unknown")
        self.assertEqual(guard.summary()["returned"], 1)
        self.assertTrue(guard.armed)

    def test_only_the_words_of_the_contract_reach_prev_window(self) -> None:
        for answer in (
            _Claiming("CabinetWClass"),
            _Claiming("shell"),
            "Shell_TrayWnd",
            b"app",
            7,
            None,
            ["app"],
        ):
            with self.subTest(answer=repr(answer)):
                self.setUp()
                guard = self.guard()
                self.desk.kinds[PERSON] = answer
                entry = self.plain_steal(guard)
                self.assertEqual(entry["outcome"], "returned")
                self.assertIs(type(entry["prev_window"]), str)
                self.assertEqual(entry["prev_window"], "unknown")
                dumped = json.dumps(guard.evidence())
                self.assertNotIn("CabinetWClass", dumped)
                self.assertNotIn("Shell_TrayWnd", dumped)

    def test_a_plain_answer_is_kept(self) -> None:
        for answer in ("shell", "app"):
            with self.subTest(answer=answer):
                self.setUp()
                guard = self.guard()
                self.desk.kinds[PERSON] = answer
                entry = self.plain_steal(guard)
                self.assertIs(type(entry["prev_window"]), str)
                self.assertEqual(entry["prev_window"], answer)

    def test_only_the_names_of_the_contract_reach_keys(self) -> None:
        for names, label in (
            ((_Claiming("secret"),), "unknown"),
            ((_Claiming("alt"),), "unknown"),
            ((_Late("alt"),), "unknown"),
            ((_Raising("alt"),), "unknown"),
            (("alt", _Claiming("secret")), "alt"),
            ((_Raising("tab"), "win"), "win"),
            (("ctrl",), "unknown"),
            ((7, None, ["alt"]), "unknown"),
        ):
            with self.subTest(names=repr(names)):
                self.setUp()
                guard = self.guard()
                entry = self.key_steal(guard, names)
                self.assertEqual(entry["outcome"], "user_switched")
                self.assertIs(type(entry["keys"]), str)
                self.assertIn(entry["keys"], KEY_LABELS)
                self.assertEqual(entry["keys"], label)
                self.assertNotIn("secret", json.dumps(guard.evidence()))
                self.assertNotIn("ctrl", json.dumps(guard.evidence()))
                self.tick(guard)  # a later poll of the same press does not fail either
                self.assertTrue(guard.armed)

    def test_names_given_before_an_answer_fails_are_kept(self) -> None:
        def names():
            yield "alt"
            raise ValueError("no more names")

        def fresh() -> None:
            self.desk.key_names = names()

        guard = self.guard()
        self.desk.on_names = fresh
        entry = self.key_steal(guard, ())
        self.assertEqual(entry["outcome"], "user_switched")
        self.assertEqual(entry["keys"], "alt")
        self.tick(guard)
        self.assertTrue(guard.armed)

    def test_plain_names_are_kept(self) -> None:
        guard = self.guard()
        entry = self.key_steal(guard, ("tab", "alt"))
        self.assertIs(type(entry["keys"]), str)
        self.assertEqual(entry["keys"], "alt+tab")


if __name__ == "__main__":
    unittest.main()
