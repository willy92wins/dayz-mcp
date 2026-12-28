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

A person who goes to DayZ on purpose keeps it: when their window hides itself,
minimizes itself or is destroyed, a click on a DayZ window, Alt+Tab or Win+Tab
(Tab among the names of the switch-key press), or a click on another window such
as the taskbar from a window that only hid, is not a gone window. Only a press
or switch key that started after the person's window came to the front counts,
so the Alt+Tab that leaves DayZ is not a choice when the window it reached goes
away. The steal then follows the usual path inside the watch, and in the late
phase it is neither acted on nor counted.

The attempt limit ends the 300 s watch and leaves the guard in the late phase,
not the guard itself: after it only a window that goes away is given back.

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
DESKTOP = 98
SWITCHER = 96


class _Desk(FakeDesktop):
    """The fake desktop of the other launch-focus tests plus window_kind."""

    def __init__(self) -> None:
        super().__init__()
        self.kinds: dict[int, object] = {}
        self.kind_reads: list[int] = []
        self.key_names: tuple[str, ...] = ()

    def window_kind(self, hwnd: int):
        self.kind_reads.append(hwnd)
        return self.kinds.get(hwnd, "app")

    def switch_key_names(self):
        return self.key_names

    def fns(self):
        return replace(
            super().fns(),
            window_kind=self.window_kind,
            switch_key_names=self.switch_key_names,
        )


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

    def phase_guard(self, late: bool, **overrides) -> FocusGuard:
        """An armed guard inside the watch, or at 301 s with the late phase."""
        options: dict[str, object] = {"watch_s": 300.0}
        if late:
            options["late_poll_s"] = launch_focus.LATE_POLL_S
        options.update(overrides)
        guard = self.guard(**options)
        guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=PERSON)
        self.tick(guard)
        if late:
            self.tick(guard, 301.0)
        return guard

    def phase_step(self, late: bool) -> float:
        return launch_focus.LATE_POLL_S if late else 0.025

    def assert_dayz_kept(self, guard: FocusGuard, late: bool) -> None:
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)
        self.assertEqual(summary["window_gone"], 0)
        if late:
            for key in ("steals", "user_switched", "returned", "elsewhere", "failed"):
                self.assertEqual(summary[key], 0, key)
            self.assertEqual(
                [entry["kind"] for entry in guard.evidence()["entries"]], ["arm"]
            )
        else:
            self.assertEqual(
                (summary["steals"], summary["user_switched"]), (1, 1)
            )
            self.assertIs(self.steals(guard)[-1]["window_gone"], False)

    def assert_given_back(self, guard: FocusGuard, target: int) -> None:
        self.assertIn(target, self.desk.minimizes())
        self.assertIn(target, self.desk.shows())
        self.assertNotIn(self.desk.front, (CLIENT, SERVER))
        summary = guard.summary()
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)
        self.assertEqual((summary["steals"], summary["window_gone"]), (1, 1))
        self.assertEqual(summary["user_switched"], 0)
        entry = self.steals(guard)[-1]
        self.assertIs(entry["window_gone"], True)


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


class FrontKindTest(_Case):
    """Shell windows never become the person's application window."""

    def shell(self, hwnd: int) -> None:
        self.desk.pids[hwnd] = SHELL_PID
        self.desk.kinds[hwnd] = "shell"

    def test_alt_tab_through_the_switcher_does_not_give_dayz_away(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                options: dict[str, object] = {"watch_s": 300.0}
                if late:
                    options["late_poll_s"] = 0.1
                guard = self.guard(**options)
                guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=PERSON)
                self.tick(guard)
                if late:
                    self.tick(guard, 301.0)
                step = 0.1 if late else 0.025
                self.shell(SWITCHER)
                self.desk.steal(SWITCHER)  # the Alt+Tab list has the front for a moment
                self.desk.keys = True
                self.tick(guard, step)
                self.desk.hidden.add(SWITCHER)  # the list hides when the switch completes
                self.desk.steal(CLIENT)
                self.tick(guard, step)
                self.desk.keys = False
                self.assertEqual(self.desk.minimizes(), [])
                summary = guard.summary()
                self.assertEqual(summary["window_gone"], 0)
                self.assertIsNone(summary["disarmed"])
                if late:
                    self.assertEqual(summary["steals"], 0)
                else:
                    self.assertEqual(summary["user_switched"], 1)

    def test_a_shell_window_seen_first_does_not_arm_the_gone_rule(self) -> None:
        guard = self.guard()
        self.shell(SWITCHER)
        self.desk.front = SWITCHER  # the first front window the guard sees
        self.desk.z = [SWITCHER, OTHER, PERSON]
        guard.add_pids([CLIENT_PID, SERVER_PID])
        self.tick(guard)
        self.desk.keys = True
        self.tick(guard)
        self.desk.hidden.add(SWITCHER)
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.desk.keys = False
        self.assertEqual(self.desk.minimizes(), [])
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["user_switched"]),
            (1, 0, 1),
        )

    def test_a_taskbar_minimize_with_foreground_before_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                options: dict[str, object] = {"watch_s": 300.0}
                if late:
                    options["late_poll_s"] = 0.1
                guard = self.guard(**options)
                guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=PERSON)
                self.tick(guard)
                if late:
                    self.tick(guard, 301.0)
                step = 0.1 if late else 0.025
                self.shell(TASKBAR)
                self.desk.mouse = True
                self.desk.cursor = TASKBAR
                self.tick(guard, step)  # the click on the taskbar button
                self.desk.steal(TASKBAR)
                self.desk.minimized.add(PERSON)
                self.tick(guard, step)
                self.desk.mouse = False
                self.desk.cursor = SERVER
                self.desk.steal(SERVER)
                self.tick(guard, step)
                self.assertEqual(self.desk.minimizes(), [SERVER])
                self.assertEqual(self.desk.shows(), [SERVER])
                summary = guard.summary()
                self.assertEqual(
                    (summary["window_gone"], summary["user_switched"]), (1, 0)
                )
                self.assertIsNone(summary["disarmed"])

    def test_a_shell_foreground_before_is_not_the_application_window(self) -> None:
        guard = self.guard()
        self.shell(TASKBAR)
        self.desk.front = TASKBAR
        self.desk.z = [TASKBAR, CLIENT, SERVER, PERSON]
        guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=TASKBAR)
        self.tick(guard)
        self.desk.person_closes(TASKBAR)
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [])
        summary = guard.summary()
        self.assertEqual((summary["no_previous"], summary["window_gone"]), (1, 0))

    def test_extend_with_a_shell_foreground_before_keeps_the_application_window(
        self,
    ) -> None:
        guard = self.guard()
        guard.add_pids([CLIENT_PID], foreground_before=PERSON)
        self.tick(guard)
        self.shell(TASKBAR)
        self.assertTrue(guard.extend([SERVER_PID], foreground_before=TASKBAR))
        self.desk.z = [PERSON, SERVER, OTHER]
        self.desk.person_minimizes(PERSON)
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [SERVER])
        self.assertEqual(guard.summary()["window_gone"], 1)
        self.assertIs(self.steals(guard)[-1]["window_gone"], True)


class WindowGoneConsumedTest(_Case):
    """A window_gone transition is consumed by the steal that handled it."""

    def desktop(self) -> None:
        self.desk.pids[DESKTOP] = SHELL_PID
        self.desk.kinds[DESKTOP] = "shell"

    def test_a_window_that_went_away_is_not_gone_again_for_the_next_steal(self) -> None:
        guard = self.armed()
        self.desktop()
        self.desk.z = [PERSON, SERVER, DESKTOP, OTHER]
        self.desk.person_minimizes(PERSON)  # the front goes to the server
        self.tick(guard)  # given back: the desktop takes the front
        self.assertEqual(self.desk.minimizes(), [SERVER])
        self.assertEqual(self.desk.front, DESKTOP)
        self.desk.mouse = True
        self.desk.cursor = CLIENT
        self.tick(guard, 0.2)  # the person clicks DayZ
        self.desk.mouse = False
        self.desk.steal(CLIENT)
        self.tick(guard)
        self.assertEqual(self.desk.minimizes(), [SERVER])
        summary = guard.summary()
        self.assertEqual(
            (summary["steals"], summary["window_gone"], summary["user_switched"]),
            (2, 1, 1),
        )
        last = self.steals(guard)[-1]
        self.assertIs(last["window_gone"], False)
        self.assertEqual(last["outcome"], "user_switched")

    def test_a_re_activating_dayz_window_uses_up_the_attempts(self) -> None:
        guard = self.armed()
        self.desktop()
        self.desk.z = [PERSON, CLIENT, DESKTOP]
        self.desk.restore_activates = True  # showing it again brings it to the front
        self.desk.person_minimizes(PERSON)  # the front goes to the client
        self.assertEqual(self.desk.front, CLIENT)
        self.tick(guard)  # gone: client minimized, desktop takes the front, shown again
        for _ in range(32):
            self.tick(guard)
        summary = guard.summary()
        self.assertEqual(summary["disarmed"], "max_returns")
        self.assertLess(len(self.desk.minimizes()), 10)
        self.assertEqual(guard.evidence()["dropped"], 0)


class PersonChoseDayzTest(_Case):
    """Going to DayZ on purpose keeps DayZ, though the window left behind
    hides itself, minimizes itself or is destroyed (inbox 62f0)."""

    def left_behind(self, how: str) -> None:
        if how == "hides":
            self.desk.steal(CLIENT)
            self.desk.program_hides(PERSON)
        elif how == "minimizes":
            self.desk.z = [PERSON, CLIENT, SERVER, OTHER]
            self.desk.person_minimizes(PERSON)
        else:
            self.desk.steal(CLIENT)
            self.desk.person_closes(PERSON)
        self.assertEqual(self.desk.front, CLIENT)

    def test_a_click_on_dayz_from_a_window_that_goes_away_keeps_dayz(self) -> None:
        for late in (False, True):
            for how in ("hides", "minimizes", "is_destroyed"):
                with self.subTest(late=late, how=how):
                    self.setUp()
                    guard = self.phase_guard(late)
                    step = self.phase_step(late)
                    self.desk.mouse = True
                    self.desk.cursor = CLIENT
                    self.tick(guard, step)  # the click on DayZ
                    self.desk.mouse = False
                    self.left_behind(how)
                    self.tick(guard, step)  # the steal
                    self.assert_dayz_kept(guard, late)

    def test_alt_tab_from_a_window_that_goes_away_keeps_dayz(self) -> None:
        for late in (False, True):
            for how in ("hides", "minimizes", "is_destroyed"):
                for names in (("alt", "tab"), ("win", "tab")):
                    with self.subTest(late=late, how=how, names=names):
                        self.setUp()
                        guard = self.phase_guard(late)
                        step = self.phase_step(late)
                        self.desk.keys = True
                        self.desk.key_names = names
                        self.tick(guard, step)  # switch key down; names read after the poll
                        self.left_behind(how)
                        self.tick(guard, step)  # the steal
                        self.desk.keys = False
                        self.desk.key_names = ()
                        self.assert_dayz_kept(guard, late)

    def test_without_a_names_reader_alt_tab_does_not_keep_dayz(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(
                    late, fns=replace(self.desk.fns(), switch_key_names=None)
                )
                step = self.phase_step(late)
                self.desk.history = [CLIENT]
                self.desk.keys = True
                self.desk.key_names = ("alt", "tab")  # no reader asks for it
                self.tick(guard, step)
                self.desk.program_hides(PERSON)
                self.assertEqual(self.desk.front, CLIENT)
                self.tick(guard, step)
                self.desk.keys = False
                self.desk.key_names = ()
                self.assert_given_back(guard, CLIENT)

    def test_a_click_on_the_taskbar_from_a_window_that_hides_keeps_dayz(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.pids[TASKBAR] = SHELL_PID
                self.desk.kinds[TASKBAR] = "shell"
                self.desk.mouse = True
                self.desk.cursor = TASKBAR
                self.tick(guard, step)  # the click on DayZ's taskbar button
                self.desk.steal(TASKBAR)  # the taskbar has the front for a moment
                self.desk.program_hides(PERSON)  # the window hides itself
                self.tick(guard, step)
                self.desk.mouse = False
                self.desk.cursor = CLIENT
                self.desk.steal(CLIENT)
                self.tick(guard, step)  # the steal
                self.assert_dayz_kept(guard, late)


class WindowStillGoneTest(_Case):
    """Ways a window goes away where the person did not choose DayZ are still
    given back, inside the watch and in the late phase (inbox 62f0)."""

    def test_the_close_button_of_a_window_that_only_hides_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.history = [CLIENT]  # the client had the front before
                self.desk.mouse = True
                self.desk.cursor = PERSON
                self.tick(guard, step)  # the click on its X
                self.desk.mouse = False
                self.desk.cursor = CLIENT
                self.desk.program_hides(PERSON)  # the program hides it instead
                self.assertEqual(self.desk.front, CLIENT)
                self.tick(guard, step)
                self.assert_given_back(guard, CLIENT)

    def test_the_close_button_of_a_window_that_is_destroyed_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.history = [CLIENT]
                self.desk.mouse = True
                self.desk.cursor = PERSON
                self.tick(guard, step)  # the click on its X
                self.desk.mouse = False
                self.desk.cursor = CLIENT
                self.desk.person_closes(PERSON)
                self.assertEqual(self.desk.front, CLIENT)
                self.tick(guard, step)
                self.assert_given_back(guard, CLIENT)

    def test_alt_f4_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.history = [CLIENT]
                self.desk.keys = True
                self.desk.key_names = ("alt",)  # no Tab: not Alt+Tab
                self.tick(guard, step)
                self.desk.person_closes(PERSON)
                self.assertEqual(self.desk.front, CLIENT)
                self.tick(guard, step)
                self.desk.keys = False
                self.desk.key_names = ()
                self.assert_given_back(guard, CLIENT)

    def test_the_minimize_button_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.z = [PERSON, SERVER, OTHER]
                self.desk.mouse = True
                self.desk.cursor = PERSON
                self.tick(guard, step)  # the click on the minimize button
                self.desk.mouse = False
                self.desk.cursor = SERVER
                self.desk.person_minimizes(PERSON)  # the server takes the front
                self.assertEqual(self.desk.front, SERVER)
                self.tick(guard, step)
                self.assert_given_back(guard, SERVER)

    def test_a_minimize_from_the_taskbar_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.pids[TASKBAR] = SHELL_PID
                self.desk.kinds[TASKBAR] = "shell"
                self.desk.mouse = True
                self.desk.cursor = TASKBAR
                self.tick(guard, step)  # the click on the taskbar button
                self.desk.steal(TASKBAR)
                self.desk.minimized.add(PERSON)
                self.tick(guard, step)
                self.desk.mouse = False
                self.desk.cursor = SERVER
                self.desk.steal(SERVER)
                self.tick(guard, step)
                self.assert_given_back(guard, SERVER)

    def test_win_down_is_given_back(self) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.z = [PERSON, SERVER, OTHER]
                self.desk.keys = True
                self.desk.key_names = ("win",)  # no Tab: Win+Down, not Win+Tab
                self.tick(guard, step)
                self.desk.person_minimizes(PERSON)  # the server takes the front
                self.assertEqual(self.desk.front, SERVER)
                self.tick(guard, step)
                self.desk.keys = False
                self.desk.key_names = ()
                self.assert_given_back(guard, SERVER)

    def test_a_window_that_hides_with_nobody_touching_anything_is_given_back(
        self,
    ) -> None:
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                guard = self.phase_guard(late)
                step = self.phase_step(late)
                self.desk.history = [CLIENT]
                self.desk.program_hides(PERSON)  # no click, no key
                self.assertEqual(self.desk.front, CLIENT)
                self.tick(guard, step)
                self.assert_given_back(guard, CLIENT)


class LatePhaseTest(_Case):
    def test_the_late_poll_constant_and_default(self) -> None:
        self.assertEqual(launch_focus.LATE_POLL_S, 0.05)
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


class MaxReturnsLatePhaseTest(_Case):
    """The attempt limit ends the 300 s watch, not the guard (inbox 62f0)."""

    def late_guard(self, **overrides) -> FocusGuard:
        options: dict[str, object] = {
            "watch_s": 300.0,
            "poll_s": 0.025,
            "late_poll_s": launch_focus.LATE_POLL_S,
        }
        options.update(overrides)
        guard = self.guard(**options)
        guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=PERSON)
        self.tick(guard)
        return guard

    def take_four_times(self, guard: FocusGuard) -> None:
        for _ in range(3):
            self.give_back_once(guard)
        self.assertEqual(len(self.desk.minimizes()), 3)
        self.desk.steal(CLIENT)
        self.tick(guard)  # the fourth take: recorded, DayZ stays
        self.assertEqual(self.desk.front, CLIENT)
        self.assertEqual(self.steals(guard)[-1]["outcome"], "max_returns")

    def test_a_window_gone_after_the_limit_is_given_back_and_the_guard_ends_with_the_run(
        self,
    ) -> None:
        for how in ("closes", "minimizes"):
            with self.subTest(how=how):
                self.setUp()
                guard = self.late_guard()
                self.take_four_times(guard)
                self.assertTrue(guard.armed)
                self.assertEqual(guard.summary()["window_gone"], 0)
                self.desk.steal(PERSON)  # the person goes back to their window
                self.tick(guard, 0.05)
                if how == "closes":
                    self.desk.person_closes(PERSON)
                    target = CLIENT
                else:
                    self.desk.z = [PERSON, SERVER, CLIENT, OTHER]
                    self.desk.person_minimizes(PERSON)
                    target = SERVER
                self.assertEqual(self.desk.front, target)
                self.tick(guard, 0.05)
                self.assertIn(target, self.desk.minimizes())
                self.assertIn(target, self.desk.shows())
                self.assertNotIn(self.desk.front, (CLIENT, SERVER))
                summary = guard.summary()
                self.assertEqual((summary["steals"], summary["window_gone"]), (5, 1))
                self.assertEqual(summary["user_switched"], 0)
                entry = self.steals(guard)[-1]
                self.assertIs(entry["window_gone"], True)
                self.assertNotEqual(entry["outcome"], "max_returns")
                self.assertTrue(guard.armed)
                result = guard.run(live_pids=lambda: set(), check_every_s=1.0)
                self.assertEqual(result["disarmed"], "run_ended")

    def test_without_the_late_poll_the_limit_still_disarms(self) -> None:
        guard = self.guard(watch_s=300.0, poll_s=0.025)
        guard.add_pids([CLIENT_PID, SERVER_PID], foreground_before=PERSON)
        self.tick(guard)
        for _ in range(3):
            self.give_back_once(guard)
        self.desk.steal(CLIENT)
        self.tick(guard)
        summary = guard.summary()
        self.assertEqual(summary["disarmed"], "max_returns")
        self.assertFalse(guard.armed)
        self.assertEqual(self.steals(guard)[-1]["outcome"], "max_returns")
        self.assertEqual(self.desk.front, CLIENT)

    def test_after_the_limit_an_ordinary_steal_is_left_alone_and_extend_restores_it(
        self,
    ) -> None:
        guard = self.late_guard()
        self.take_four_times(guard)
        self.assertIsNone(guard.summary()["disarmed"])
        self.assertTrue(guard.armed)
        # After the limit the guard is in the late phase: an ordinary steal is
        # left alone and not counted.
        self.desk.steal(PERSON)
        self.tick(guard, 0.05)
        self.desk.steal(CLIENT)
        self.tick(guard, 0.05)
        summary = guard.summary()
        self.assertEqual((summary["steals"], summary["window_gone"]), (4, 0))
        self.assertEqual(len(self.desk.minimizes()), 3)
        self.assertEqual(self.desk.front, CLIENT)
        # A new launch of the same run brings back its three tries and watch.
        self.desk.steal(PERSON)
        self.tick(guard, 0.05)
        self.assertTrue(guard.extend([SERVER_PID]))
        self.desk.steal(CLIENT)
        self.tick(guard, 0.025)
        self.assertEqual(self.desk.minimizes()[-1], CLIENT)
        summary = guard.summary()
        self.assertEqual((summary["steals"], summary["returned"]), (5, 4))
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)


class PressAgeTest(_Case):
    """A press or key counts as going to DayZ only if it started after the
    person's current window came to the front (inbox 62f0)."""

    def alt_tab_to_dayz(self, guard: FocusGuard, step: float) -> None:
        self.desk.keys = True
        self.desk.key_names = ("alt", "tab")
        self.tick(guard, step)
        self.desk.steal(CLIENT)
        self.tick(guard, step)
        self.desk.keys = False
        self.desk.key_names = ()
        self.tick(guard, step)  # the keys are released before the next press

    def alt_tab_to(self, guard: FocusGuard, target: int, step: float) -> None:
        self.desk.keys = True
        self.desk.key_names = ("alt", "tab")
        self.tick(guard, step)
        self.desk.steal(target)
        self.tick(guard, step)
        self.desk.keys = False
        self.desk.key_names = ()
        self.tick(guard, step)

    def go_away(
        self, guard: FocusGuard, target: int, how: str, step: float
    ) -> int:
        """The person's window target goes away 0.3 s after they arrived at it.
        Returns the run window that takes the front."""
        z = [target, SERVER] + [h for h in (CLIENT, OTHER, PERSON) if h != target]
        if how == "minimizes":
            self.desk.mouse = True
            self.desk.cursor = target
            self.tick(guard, 0.3)
            self.desk.mouse = False
            self.desk.z = z
            self.desk.person_minimizes(target)
            return SERVER
        if how == "closes":
            self.desk.mouse = True
            self.desk.cursor = target
            self.tick(guard, 0.3)
            self.desk.mouse = False
            self.desk.person_closes(target)
            return CLIENT
        if how == "win_down":
            self.desk.keys = True
            self.desk.key_names = ("win",)
            self.tick(guard, 0.3)
            self.desk.keys = False
            self.desk.key_names = ()
            self.desk.z = z
            self.desk.person_minimizes(target)
            return SERVER
        self.tick(guard, 0.3)  # it closes by itself
        self.desk.person_closes(target)
        return CLIENT

    def test_leaving_dayz_with_alt_tab_is_not_a_choice_when_the_window_goes_away(
        self,
    ) -> None:
        for late in (False, True):
            for arrival in ("same", "other"):
                for how in ("minimizes", "closes", "win_down", "self_closes"):
                    with self.subTest(late=late, arrival=arrival, how=how):
                        self.setUp()
                        guard = self.phase_guard(late)
                        step = self.phase_step(late)
                        self.alt_tab_to_dayz(guard, step)
                        hwnd = PERSON if arrival == "same" else OTHER
                        self.alt_tab_to(guard, hwnd, step)
                        run_window = self.go_away(guard, hwnd, how, step)
                        self.assertEqual(self.desk.front, run_window)
                        self.tick(guard, step)
                        self.assertIn(run_window, self.desk.minimizes())
                        self.assertIn(run_window, self.desk.shows())
                        self.assertNotIn(self.desk.front, (CLIENT, SERVER))
                        summary = guard.summary()
                        self.assertIsNone(summary["disarmed"])
                        self.assertTrue(guard.armed)
                        self.assertEqual(summary["window_gone"], 1)
                        entry = self.steals(guard)[-1]
                        self.assertIs(entry["window_gone"], True)
                        self.assertNotEqual(entry["outcome"], "user_switched")

    def arrive_at(
        self, guard: FocusGuard, hwnd: int, step: float, same: bool
    ) -> None:
        if same:
            self.alt_tab_to_dayz(guard, step)
            self.alt_tab_to(guard, hwnd, step)
        else:
            self.desk.steal(hwnd)
            self.tick(guard, step)

    def left_behind(self, hwnd: int, how: str) -> None:
        if how == "hides":
            self.desk.steal(CLIENT)
            self.desk.program_hides(hwnd)
        elif how == "minimizes":
            self.desk.z = [hwnd, CLIENT, SERVER] + [
                h for h in (OTHER, PERSON) if h != hwnd
            ]
            self.desk.person_minimizes(hwnd)
        else:
            self.desk.steal(CLIENT)
            self.desk.person_closes(hwnd)
        self.assertEqual(self.desk.front, CLIENT)

    def assert_dayz_kept_after(self, guard: FocusGuard, late: bool, same: bool) -> None:
        self.assertEqual(self.desk.calls, [])
        summary = guard.summary()
        self.assertIsNone(summary["disarmed"])
        self.assertTrue(guard.armed)
        self.assertEqual(summary["window_gone"], 0)
        if late:
            self.assertEqual((summary["steals"], summary["user_switched"]), (0, 0))
            self.assertEqual(
                [entry["kind"] for entry in guard.evidence()["entries"]], ["arm"]
            )
        else:
            expected = 2 if same else 1
            self.assertEqual(
                (summary["steals"], summary["user_switched"]),
                (expected, expected),
            )
            entry = self.steals(guard)[-1]
            self.assertIs(entry["window_gone"], False)
            self.assertEqual(entry["outcome"], "user_switched")

    def test_a_choice_right_after_arriving_at_a_window_keeps_dayz(self) -> None:
        for late in (False, True):
            for arrival in ("other", "same"):
                for via in ("click", "alt_tab"):
                    for how in ("hides", "minimizes", "closes"):
                        with self.subTest(
                            late=late, arrival=arrival, via=via, how=how
                        ):
                            self.setUp()
                            guard = self.phase_guard(late)
                            step = self.phase_step(late)
                            hwnd = OTHER if arrival == "other" else PERSON
                            self.arrive_at(guard, hwnd, step, arrival == "same")
                            if via == "click":
                                self.desk.mouse = True
                                self.desk.cursor = CLIENT
                                self.tick(guard, 0.3)
                                self.desk.mouse = False
                            else:
                                self.desk.keys = True
                                self.desk.key_names = ("alt", "tab")
                                self.tick(guard, 0.3)
                            self.left_behind(hwnd, how)
                            self.tick(guard, step)
                            self.desk.keys = False
                            self.desk.key_names = ()
                            self.assert_dayz_kept_after(
                                guard, late, arrival == "same"
                            )


if __name__ == "__main__":
    unittest.main()
