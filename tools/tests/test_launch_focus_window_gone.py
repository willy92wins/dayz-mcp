"""A run window that comes to the front because the person's window went away (inbox 62f0).

The person minimizes or closes their own window and Windows hands the front to a
window of the run; with focus="keep" the guard of today reads that as the person
switching to DayZ (user_switched) or finds nothing to give back to (no_previous),
leaves DayZ in front and with it the pointer DayZ holds at its centre. The
person's window is no longer up when the steal is seen, and it was up a moment
ago; that is what tells this apart from a click on DayZ, its taskbar button or
Alt+Tab, where the window the person was using is still up.

The guard remembers the person's last application window (not the run's, and not
one window_kind calls "shell"), notes in every poll when it was last up, and a
steal within INTENT_S of that is given back whatever key or button was used and
without using up one of the MAX_RETURNS attempts. With late_poll_s the guard
goes on for the whole run: after the watch it only acts on those steals, polling
every late_poll_s.

No test touches the desktop or starts a thread.
"""
from __future__ import annotations

import inspect
import unittest
from dataclasses import replace

from dayz_mcp import launch_focus
from dayz_mcp.launch_focus import FocusGuard
from tests.launch_focus_helpers import (
    CLIENT,
    CLIENT_PID,
    OTHER,
    PERSON,
    PERSON_PID,
    SERVER,
    SERVER_PID,
    FakeClock,
    FakeDesktop,
)

PERSON_B = 17  # further windows of the person, one for each time a window goes away
PERSON_C = 18
PERSON_D = 19
PERSON_E = 20
EXTRA_PIDS = {PERSON_B: 903, PERSON_C: 904, PERSON_D: 905, PERSON_E: 906}
TASKBAR = 99
SHELL_PID = 902


class _Desk(FakeDesktop):
    """The fake desktop of the other launch-focus tests plus window_kind."""

    def __init__(self) -> None:
        super().__init__()
        self.kinds: dict[int, object] = {}
        self.kind_reads: list[int] = []

    def window_kind(self, hwnd: int):
        self.kind_reads.append(hwnd)
        return self.kinds.get(hwnd, "app")

    def fns(self):
        return replace(super().fns(), window_kind=self.window_kind)


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = _Desk()
        self.clock = FakeClock()

    def guard(self, **overrides) -> FocusGuard:
        options = {
            "fns": self.desk.fns(),
            "clock": self.clock,
            "sleep": self.clock.sleep,
            "watch_s": 300.0,
            "poll_s": 0.025,
            "present_s": 200.0,
            "intent_s": 0.75,
            "max_returns": 3,
            "settle_s": 1.0,
        }
        options.update(overrides)
        return FocusGuard(**options)

    def armed(self, **overrides) -> FocusGuard:
        guard = self.guard(**overrides)
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)  # the person's window is seen in front and up
        return guard

    def tick(self, guard: FocusGuard, seconds: float = 0.025) -> None:
        self.clock.now += seconds
        guard.step()

    def steals(self, guard: FocusGuard) -> list[dict]:
        return [
            entry
            for entry in guard.evidence()["entries"]
            if entry["kind"] == "steal"
        ]

    def give_back_once(self, guard: FocusGuard) -> None:
        """A plain steal of DayZ, given back: the person's window is in front
        again and the client is the window that had the front before it."""
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(self.desk.front, PERSON)


class WindowGoneTest(_Case):
    def test_a_click_on_the_minimize_button_is_given_back(self) -> None:
        guard = self.armed()
        self.desk.z = [PERSON, SERVER, OTHER]  # the server sits behind the person's window
        self.desk.mouse = True
        self.desk.cursor = PERSON
        self.tick(guard)  # the click on the minimize button
        self.desk.cursor = SERVER  # by the poll that sees it, the cursor is over another window
        self.desk.person_minimizes(PERSON)
        self.tick(guard)
        self.desk.mouse = False
        self.assertEqual(self.desk.minimizes(), [SERVER])
        self.assertEqual(self.desk.shows(), [SERVER])
        self.assertEqual(self.desk.front, OTHER)
        summary = guard.summary()
        self.assertEqual(
            (
                summary["steals"],
                summary["window_gone"],
                summary["user_switched"],
                summary["returned"],
                summary["elsewhere"],
            ),
            (1, 1, 0, 0, 1),
        )
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)
        (entry,) = self.steals(guard)
        self.assertIs(entry["window_gone"], True)
        self.assertEqual(entry["outcome"], "elsewhere")

    def test_a_click_on_the_close_button_is_given_back(self) -> None:
        guard = self.armed()
        self.give_back_once(guard)
        self.desk.mouse = True
        self.desk.cursor = PERSON
        self.tick(guard)  # the click on the close button
        self.desk.cursor = CLIENT
        self.desk.person_closes(PERSON)  # the front goes to the window that had it before
        self.assertEqual(self.desk.front, CLIENT)
        self.tick(guard)  # the give-back takes it away from the client
        self.desk.mouse = False
        self.assertEqual(self.desk.minimizes(), [CLIENT, CLIENT])
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["user_switched"]),
            (2, 1, 0),
        )
        self.assertIs(self.steals(guard)[-1]["window_gone"], True)
        self.assertNotIn(self.desk.front, (CLIENT, SERVER))

    def test_a_minimize_from_the_taskbar_is_given_back(self) -> None:
        guard = self.armed()
        self.desk.pids[TASKBAR] = SHELL_PID
        self.desk.kinds[TASKBAR] = "shell"
        self.desk.mouse = True
        self.desk.cursor = TASKBAR
        self.tick(guard)  # the click on the taskbar button
        self.desk.steal(TASKBAR)  # the taskbar has the front for a moment
        self.desk.minimized.add(PERSON)  # and the click minimized the person's window
        self.tick(guard)
        self.assertEqual(self.desk.kind_reads, [TASKBAR])
        self.desk.mouse = False
        self.desk.cursor = SERVER
        self.desk.steal(SERVER)  # the front goes to the run's other window
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [SERVER])
        self.assertEqual(self.desk.shows(), [SERVER])
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["user_switched"]),
            (1, 1, 0),
        )
        self.assertIs(self.steals(guard)[-1]["window_gone"], True)
        self.assertNotIn(self.desk.front, (CLIENT, SERVER))

    def test_alt_f4_is_given_back(self) -> None:
        guard = self.armed()
        self.give_back_once(guard)
        self.desk.keys = True  # Alt+F4 down
        self.tick(guard)
        self.desk.person_closes(PERSON)
        self.tick(guard)
        self.desk.keys = False
        self.assertEqual(self.desk.minimizes(), [CLIENT, CLIENT])
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["user_switched"]),
            (2, 1, 0),
        )
        self.assertIs(self.steals(guard)[-1]["window_gone"], True)
        self.assertNotIn(self.desk.front, (CLIENT, SERVER))

    def test_a_window_hidden_by_its_program_is_given_back(self) -> None:
        guard = self.armed()
        self.give_back_once(guard)
        self.desk.program_hides(PERSON)  # no click: the front goes to the client
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [CLIENT, CLIENT])
        summary = guard.summary()
        self.assertEqual((summary["steals"], summary["window_gone"]), (2, 1))
        self.assertIs(self.steals(guard)[-1]["window_gone"], True)

    def test_without_the_visibility_reader_a_window_that_exists_and_is_not_minimized_is_up(
        self,
    ) -> None:
        guard = self.guard(fns=replace(self.desk.fns(), is_visible=None))
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        self.give_back_once(guard)
        self.desk.program_hides(PERSON)
        self.tick(guard)
        summary = guard.summary()
        self.assertEqual((summary["steals"], summary["window_gone"]), (2, 0))
        self.assertIs(self.steals(guard)[-1]["window_gone"], False)

    def test_a_click_on_dayz_is_left_to_the_person(self) -> None:
        guard = self.armed()
        self.desk.mouse = True
        self.desk.cursor = CLIENT
        self.tick(guard)
        self.desk.mouse = False
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertEqual(
            (summary["user_switched"], summary["window_gone"], summary["returned"]),
            (1, 0, 0),
        )
        self.assertIs(self.steals(guard)[-1]["window_gone"], False)

    def test_a_click_on_its_taskbar_button_is_left_to_the_person(self) -> None:
        guard = self.armed()
        self.desk.pids[TASKBAR] = SHELL_PID
        self.desk.kinds[TASKBAR] = "shell"
        self.desk.mouse = True
        self.desk.cursor = TASKBAR
        self.tick(guard)
        self.desk.steal(TASKBAR)
        self.tick(guard)
        self.desk.mouse = False
        self.desk.cursor = CLIENT
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertEqual(
            (summary["user_switched"], summary["window_gone"], summary["returned"]),
            (1, 0, 0),
        )
        self.assertIs(self.steals(guard)[-1]["window_gone"], False)

    def test_alt_tab_is_left_to_the_person(self) -> None:
        guard = self.armed()
        self.desk.keys = True
        self.tick(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.desk.keys = False
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertEqual((summary["user_switched"], summary["window_gone"]), (1, 0))

    def test_a_window_minimized_two_seconds_before_a_click_on_dayz_is_left_to_the_person(
        self,
    ) -> None:
        for front_moves in (True, False):
            with self.subTest(front_moves=front_moves):
                self.setUp()
                guard = self.armed()
                if front_moves:
                    self.desk.person_minimizes(PERSON)  # the front goes to OTHER
                else:
                    self.desk.minimized.add(PERSON)  # the front stays on the minimized window
                self.tick(guard, 2.0)
                self.desk.mouse = True
                self.desk.cursor = CLIENT
                self.tick(guard)
                self.desk.mouse = False
                self.desk.steal(CLIENT)
                self.tick(guard)
                self.assertEqual(self.desk.calls, [])
                summary = guard.summary()
                self.assertEqual(
                    (summary["user_switched"], summary["window_gone"]), (1, 0)
                )

    def test_a_window_gone_steal_of_an_unverified_process_is_not_given_back(self) -> None:
        guard = self.armed(verify=lambda pid: False)
        self.desk.z = [PERSON, SERVER, OTHER]
        self.desk.person_minimizes(PERSON)
        self.tick(guard)
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertEqual((summary["unverified"], summary["window_gone"]), (1, 1))
        (entry,) = self.steals(guard)
        self.assertIs(entry["window_gone"], True)
        self.assertEqual(entry["outcome"], "unverified")

    def test_four_windows_gone_in_a_row_do_not_use_the_give_back_allowance(self) -> None:
        guard = self.armed(max_returns=3)
        for hwnd, pid in EXTRA_PIDS.items():
            self.desk.pids[hwnd] = pid
            self.desk.steal(hwnd)
            self.tick(guard)  # this window is the person's now, and it is up
            self.desk.z = [hwnd, SERVER, OTHER, CLIENT]
            self.desk.person_minimizes(hwnd)
            self.tick(guard)  # the server takes the front: given back
        summary = guard.summary()
        self.assertEqual(
            (
                summary["steals"],
                summary["window_gone"],
                summary["elsewhere"],
                summary["returned"],
            ),
            (4, 4, 4, 0),
        )
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)
        self.assertEqual(self.desk.minimizes(), [SERVER] * 4)
        self.tick(guard)  # the other application is the person's window now
        for _ in range(3):
            self.desk.steal(CLIENT)
            self.tick(guard)
            self.assertEqual(self.desk.minimizes()[-1], SERVER)  # client then server
        summary = guard.summary()
        self.assertEqual(
            (summary["returned"], summary["window_gone"]), (3, 4)
        )
        self.assertTrue(guard.armed)
        self.desk.steal(CLIENT)
        self.tick(guard)
        summary = guard.summary()
        self.assertEqual(summary["disarmed"], "max_returns")
        self.assertEqual(self.steals(guard)[-1]["outcome"], "max_returns")
        self.assertEqual(len(self.desk.minimizes()), 4 + 3 * 2)

    def test_nobody_at_the_pc_leaves_dayz_in_front_when_a_window_closes(self) -> None:
        guard = self.armed()
        self.give_back_once(guard)
        self.desk.idle = 500.0
        self.desk.person_closes(PERSON)  # the front goes to the client
        self.tick(guard)
        self.assertEqual(self.desk.front, CLIENT)
        self.assertEqual(self.desk.minimizes(), [CLIENT])  # only the first one
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["away"]), (2, 1, 1)
        )
        entry = self.steals(guard)[-1]
        self.assertIs(entry["window_gone"], True)
        self.assertEqual(entry["outcome"], "away")

    def test_the_only_window_of_the_person_minimized_gives_both_run_windows_back(self) -> None:
        guard = self.armed()
        self.desk.z = [PERSON, SERVER, CLIENT, OTHER]
        self.desk.person_minimizes(PERSON)  # the front goes to the server
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [SERVER, CLIENT])
        self.assertEqual(sorted(self.desk.shows()), sorted([SERVER, CLIENT]))
        self.assertEqual(self.desk.minimized, {PERSON})
        self.assertEqual(self.desk.front, OTHER)
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["elsewhere"], summary["failed"]),
            (1, 1, 1, 0),
        )

    def test_foreground_before_arms_the_application_window(self) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=PERSON)
        self.desk.z = [PERSON, SERVER, OTHER]
        self.desk.person_minimizes(PERSON)  # the front goes to the server before a poll
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [SERVER])
        self.assertEqual(guard.summary()["window_gone"], 1)
        self.assertIs(self.steals(guard)[-1]["window_gone"], True)

    def test_an_application_window_whose_pid_joins_the_run_is_forgotten(self) -> None:
        guard = self.armed()
        self.desk.z = [PERSON, SERVER, OTHER]
        self.desk.person_minimizes(PERSON)  # the front goes to the server
        guard.add_pids([PERSON_PID])  # the person's process is one of the run's now
        self.tick(guard)
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertEqual((summary["steals"], summary["window_gone"]), (1, 0))
        self.assertIs(self.steals(guard)[-1]["window_gone"], False)


class LatePhaseTest(_Case):
    def test_the_late_poll_constant_and_default(self) -> None:
        self.assertEqual(launch_focus.LATE_POLL_S, 0.1)
        params = inspect.signature(FocusGuard).parameters
        self.assertIsNone(params["late_poll_s"].default)
        self.assertEqual(params["late_poll_s"].kind, inspect.Parameter.KEYWORD_ONLY)
        guard = self.guard(watch_s=10.0)
        self.assertIsNone(guard.late_poll_s)
        guard.add_pids([CLIENT_PID])
        self.tick(guard, 11.0)
        self.assertEqual(guard.summary()["disarmed"], "window_elapsed")

    def test_a_window_gone_at_301_s_is_still_given_back(self) -> None:
        guard = self.guard(watch_s=300.0, late_poll_s=0.1)
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        self.tick(guard, 301.0)
        self.assertTrue(guard.armed)
        self.assertIsNone(guard.summary()["disarmed"])
        self.desk.z = [PERSON, SERVER, OTHER]
        self.desk.person_minimizes(PERSON)
        self.tick(guard, 0.1)
        self.assertEqual(self.desk.minimizes(), [SERVER])
        self.assertEqual(self.desk.shows(), [SERVER])
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["elsewhere"]),
            (1, 1, 1),
        )
        self.assertTrue(guard.armed)

    def test_a_steal_of_dayz_itself_in_the_late_phase_is_left_alone_and_not_counted(self) -> None:
        guard = self.guard(watch_s=300.0, late_poll_s=0.1)
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        self.tick(guard, 301.0)
        self.desk.steal(CLIENT)
        self.tick(guard, 0.1)
        self.tick(guard, 0.1)
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        for key in (
            "steals",
            "returned",
            "elsewhere",
            "failed",
            "user_switched",
            "away",
            "no_previous",
            "unverified",
            "window_gone",
        ):
            self.assertEqual(summary[key], 0, key)
        self.assertEqual(
            [entry["kind"] for entry in guard.evidence()["entries"]], ["arm"]
        )
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)

    def test_the_late_phase_polls_every_late_poll_s_and_ends_with_the_run(self) -> None:
        guard = self.guard(watch_s=1.0, poll_s=0.025, late_poll_s=0.1)
        guard.add_pids([CLIENT_PID])
        summary = guard.run(
            live_pids=lambda: {CLIENT_PID} if self.clock.now < 1002.6 else set(),
            check_every_s=1.0,
        )
        self.assertEqual(summary["disarmed"], "run_ended")
        self.assertEqual(set(self.clock.slept), {0.025, 0.1})
        first_late = self.clock.slept.index(0.1)
        self.assertEqual(self.clock.slept[:first_late], [0.025] * first_late)
        self.assertTrue(all(s == 0.1 for s in self.clock.slept[first_late:]))
        self.assertGreaterEqual(self.clock.now, 1002.6)

    def test_a_new_launch_takes_the_guard_back_to_the_full_watch(self) -> None:
        guard = self.guard(watch_s=10.0, poll_s=0.025, late_poll_s=0.1)
        guard.add_pids([CLIENT_PID])
        self.tick(guard)
        self.tick(guard, 11.0)  # past the watch: the late phase
        self.desk.steal(CLIENT)
        self.tick(guard, 0.1)  # a steal of DayZ itself: left alone, not counted
        self.assertEqual(guard.summary()["steals"], 0)
        self.desk.steal(PERSON)
        self.tick(guard, 0.1)
        self.assertTrue(guard.extend([SERVER_PID]))
        self.desk.steal(CLIENT)
        self.tick(guard, 0.025)
        summary = guard.summary()
        self.assertEqual((summary["steals"], summary["returned"]), (1, 1))
        self.assertEqual(self.desk.minimizes(), [CLIENT])
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)

    def test_a_new_launch_restores_the_poll_interval(self) -> None:
        extended: dict[str, object] = {"index": None}

        def sleep(seconds: float) -> None:
            self.clock.sleep(seconds)
            if extended["index"] is None and self.clock.now >= 1001.0:
                extended["index"] = len(self.clock.slept)
                guard.extend([SERVER_PID])

        guard = self.guard(
            watch_s=1.0, poll_s=0.025, late_poll_s=0.1, sleep=sleep
        )
        guard.add_pids([CLIENT_PID])
        summary = guard.run(
            live_pids=lambda: (
                {CLIENT_PID, SERVER_PID} if self.clock.now < 1003.2 else set()
            ),
            check_every_s=1.0,
        )
        self.assertEqual(summary["disarmed"], "run_ended")
        index = extended["index"]
        self.assertIsInstance(index, int)
        assert isinstance(index, int)
        first_late = self.clock.slept.index(0.1)
        self.assertEqual(self.clock.slept[first_late], 0.1)
        self.assertEqual(self.clock.slept[index], 0.025)
        self.assertEqual(set(self.clock.slept), {0.025, 0.1})


if __name__ == "__main__":
    unittest.main()
