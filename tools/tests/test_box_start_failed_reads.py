"""fb-20261204-060706-67c2: a read that fails for a moment does not refuse a start.

The daemon looks who has the box when it admits a start, and again right before the process. While another
DayZ closes, one of its UDP ports has no process name for a moment, and the daemon refused the start over that
one read. The call that had waited for its turn ended there.
"""
from __future__ import annotations

import math
import threading
import time
import unittest
from collections.abc import Callable

from dayz_mcp import box_turn, server, shared_box_queue
from dayz_mcp.process_lifecycle import ProcessLifecycle
from tests._tiers import slow_test
from tests.box_start_helpers import (
    FAILED,
    HOLDERS,
    LISTED,
    LOCKED,
    NO_LIST,
    NO_NAME,
    NO_NAME_HERE,
    NO_QUEUE,
    NO_TABLE,
    NO_WRITE,
    ONLY_PORT,
    OTHER_REPORTER,
    PROGRAM,
    QUEUED,
    REPORTER,
    RESERVED,
    RETAIL,
    RUN_ID,
    SERVER,
    Start,
)

ADMISSION, LAST_LOOK = "when it is admitted", "right before the process"
# The stage that the daemon notes over a refusal in each of the two looks.
LOOKS = {ADMISSION: None, LAST_LOOK: "pre_launch"}
MINE = [("A", "claimed", RUN_ID)]


def fails(start: Start, look: str, what: str, seconds: float = math.inf) -> None:
    if look == ADMISSION:
        start.fails(what, start.now, start.now + seconds)
    else:
        start.fails_later(what, seconds)


def soon(what: str, seconds: float) -> float:
    """A start goes on by then, if ``what`` fails for ``seconds``. Each try over a locked queue takes 5 s."""
    return seconds + (4.0 if what == LOCKED else 1.0)


class StartCase(unittest.TestCase):
    def launched(self, start: Start, answer: dict[str, object], begin: float, end: float) -> None:
        """One process started in that time, over nobody, and its run has the turn."""
        self.assertEqual((answer.get("state"), answer.get("error")), ("RUNNING", None), answer)
        self.assertEqual([there for _when, there in start.launches], [set()])
        self.assertTrue(begin <= start.launches[0][0] <= end, start.launches)
        self.assertEqual((start.refusals(), start.active_runs()), ([], ["RUNNING"]))

    def refused(self, start: Start, answer: dict[str, object], reason: str, stage: str | None) -> None:
        self.assertEqual(answer.get("error"), "active_run_exists", answer)
        self.assertEqual(start.refusals(), [(reason, stage)])
        self.nothing_started(start)

    def nothing_started(self, start: Start) -> None:
        self.assertEqual((start.launches, start.active_runs()), ([], []))
        # A claim for that run would keep the others out of the box.
        self.assertNotIn(RUN_ID, [run for _session, _state, run in start.queue()])

    def refused_over(
        self, start: Start, answer: dict[str, object], who: str, look: str, failed: str | None = None
    ) -> None:
        """It was refused over who has the box, also while a read failed, and nothing started."""
        if who == RETAIL:
            self.assertEqual(answer.get("error"), "retail_quarantine", answer)
            self.assertEqual(start.retail_reason(), "retail_present")
            self.nothing_started(start)
        else:
            # Without the list of processes, the port of a server is what shows it.
            shown = ONLY_PORT if (who, failed) == (SERVER, NO_LIST) else who
            self.refused(start, answer, str(HOLDERS[shown]), LOOKS[look])


class AStart(StartCase):
    """A server that creates its run, by a call that has the turn."""

    @slow_test
    def test_a_read_that_fails_for_a_moment_does_not_refuse_it(self) -> None:
        for look in LOOKS:
            for what in (*FAILED, NO_WRITE):
                with self.subTest(what, look=look):
                    start = Start(self)
                    start.claims()
                    fails(start, look, what, 2.0)
                    self.launched(start, start.starts(), 2.0, soon(what, 2.0))
                    self.assertEqual(start.queue(), MINE)

    def test_the_ticket_of_the_turn_is_for_one_start(self) -> None:
        start = Start(self)
        start.claims()
        self.assertIsNone(start.refuses_another())
        self.launched(start, start.starts(), 0.0, 0.0)
        self.assertEqual(start.refuses_another(), "box_queue_ahead")

    @slow_test
    def test_ten_seconds_in_a_row_without_a_good_read_refuse_it_as_before(self) -> None:
        for look, stage in LOOKS.items():
            for what, reason in FAILED.items():
                with self.subTest(what, look=look):
                    start = Start(self)
                    start.claims()
                    fails(start, look, what)
                    answer = start.starts()
                    self.refused(start, answer, reason, stage)
                    # The time starts when the first of them fails, and a locked queue takes 5 s to fail.
                    first = 5.0 if what == LOCKED else 0.0
                    self.assertTrue(first + 10.0 <= start.now <= soon(what, 12.0), start.now)
                    # The turn is still of the call, which gives it back.
                    self.assertEqual(start.queue(), [("A", "claimed", None)])
                    if look == ADMISSION:
                        self.assertEqual(answer, {"error": "active_run_exists", "_http_status": 409})

    def test_a_queue_that_cannot_be_written_refuses_it_after_the_same_time(self) -> None:
        start = Start(self)
        start.claims()
        start.fails(NO_WRITE)
        self.refused(start, start.starts(), "box_queue_unreadable", "pre_launch")
        self.assertTrue(10.0 <= start.now <= 11.0, start.now)

    @slow_test
    def test_whoever_has_the_box_refuses_it_at_once(self) -> None:
        for look in LOOKS:
            for who in HOLDERS:
                with self.subTest(who, look=look):
                    start = Start(self)
                    if look == ADMISSION:
                        start.comes(who)
                    else:
                        start.then.append(lambda start=start, who=who: start.comes(who))
                    self.refused_over(start, start.starts(), who, look)
                    self.assertEqual((start.now, start.pauses), (0.0, []))

    @slow_test
    def test_a_failed_read_does_not_hide_who_another_read_shows(self) -> None:
        # Who only that read shows.
        hidden = {
            NO_TABLE: {ONLY_PORT, PROGRAM, REPORTER, OTHER_REPORTER},
            NO_LIST: {LISTED},
            NO_NAME: set(),
            NO_NAME_HERE: set(),
        }
        for look in LOOKS:
            for what in hidden:
                for who in HOLDERS.keys() - hidden[what] - {RETAIL, QUEUED}:
                    with self.subTest(who, look=look, next_to=what):
                        start = Start(self)
                        fails(start, look, what)
                        if look == ADMISSION:
                            start.comes(who)
                        else:
                            start.then.append(lambda start=start, who=who: start.comes(who))
                        self.refused_over(start, start.starts(), who, look, what)
                        self.assertEqual((start.now, start.pauses), (0.0, []))

    @slow_test
    def test_whoever_comes_while_it_looks_again_is_not_launched_over(self) -> None:
        for look in LOOKS:
            for what in (*FAILED, NO_WRITE):
                for who in HOLDERS:
                    with self.subTest(who, look=look, while_=what):
                        start = Start(self)
                        start.claims()
                        fails(start, look, what, 2.0)
                        start.at(1.0, lambda start=start, who=who: start.comes(who))
                        answer = start.starts()
                        # Only the last look writes the queue.
                        self.refused_over(start, answer, who, LAST_LOOK if what == NO_WRITE else look, what)
                        self.assertTrue(1.0 <= start.now <= soon(what, 2.0), start.now)

    def test_a_reservation_that_comes_during_a_look_is_seen_in_it(self) -> None:
        for look in LOOKS:
            with self.subTest(look=look):
                start = Start(self)
                start.claims()

                def comes(start: Start = start) -> None:
                    start.during["ports"] = lambda: start.comes(RESERVED)

                if look == ADMISSION:
                    comes()
                else:
                    start.then.append(comes)
                self.refused_over(start, start.starts(), RESERVED, look)

    def test_only_failed_reads_in_a_row_count(self) -> None:
        with self.subTest("a good look between the two"):
            start = Start(self)
            fails(start, ADMISSION, NO_TABLE, 6.0)
            fails(start, LAST_LOOK, NO_LIST, 6.0)
            self.launched(start, start.starts(), 12.0, 13.0)
        with self.subTest("the time that Steam needs"):
            start = Start(self)
            start.steam_takes = 60.0
            start.fails(NO_TABLE, 0.0, 6.0)
            start.fails(NO_TABLE, 66.0, 72.0)
            self.launched(start, start.starts(start.client_request()), 72.0, 73.0)
        with self.subTest("one read after the other, and no good look"):
            start = Start(self)
            start.fails(NO_TABLE, 0.0, 6.0)
            start.fails(NO_LIST, 6.0, 12.0)
            self.refused(start, start.starts(), "diag_snapshot_unknown", None)
            self.assertTrue(10.0 <= start.now <= 11.0, start.now)

    def test_a_stop_ends_the_wait_of_the_last_look(self) -> None:
        start = Start(self)
        start.claims()
        start.fails_later(NO_TABLE)
        stops: list[threading.Thread] = []
        start.at(1.0, lambda: stops.append(start.stops()))
        answer = start.starts()
        stops[0].join(30.0)
        self.assertEqual(answer.get("error"), "launch_cancelled", answer)
        self.assertEqual((start.stopped.get("ok"), start.stopped.get("state")), (True, "EXITED"), start.stopped)
        self.assertEqual((start.launches, start.refusals(), start.active_runs()), ([], [], []))
        self.assertLessEqual(start.now, 2.0)


class ABuild(StartCase):
    """The two requests of a call that builds: one books the run before the build, the other launches it."""

    @slow_test
    def test_a_read_that_fails_for_a_moment_does_not_refuse_the_booking(self) -> None:
        for look in LOOKS:
            for what in (*FAILED, NO_WRITE):
                # Without a ticket the booking takes the first place of an empty queue.
                for queued in (True, False):
                    with self.subTest(what, look=look, queued=queued):
                        start = Start(self)
                        if queued:
                            start.claims()
                        fails(start, look, what, 2.0)
                        answer = start.phase("reserve")
                        self.assertEqual((answer.get("state"), answer.get("error")), ("STARTING", None), answer)
                        self.assertLessEqual(start.now, soon(what, 2.0))
                        self.assertEqual((start.queue(), start.refusals()), (MINE, []))

    def test_a_queue_that_stays_unreadable_refuses_the_booking_as_before(self) -> None:
        for what in (NO_QUEUE, LOCKED, NO_WRITE):
            with self.subTest(what):
                start = Start(self)
                start.fails_later(what)
                answer = start.phase("reserve")
                self.assertEqual(answer.get("error"), "active_run_exists", answer)
                self.assertEqual(start.refusals(), [("box_queue_unreadable", None)])
                self.assertTrue(10.0 <= start.now <= soon(what, 12.0), start.now)

    @slow_test
    def test_a_read_that_fails_for_a_moment_does_not_refuse_the_launch(self) -> None:
        for look in LOOKS:
            for what in (*FAILED, NO_WRITE):
                for queued in (True, False):
                    with self.subTest(what, look=look, queued=queued):
                        start = Start(self)
                        if queued:
                            start.claims()
                        start.phase("reserve")
                        start.passes(60.0)
                        fails(start, look, what, 2.0)
                        # A launch only needs the queue once, right before the process.
                        self.launched(start, start.phase("commit"), 60.0, 60.0 + soon(what, 2.0))
                        self.assertEqual(start.queue(), MINE)
                        self.assertLess(start.claim_age(), 1.0)

    @slow_test
    def test_whoever_has_the_box_by_then_is_not_launched_over(self) -> None:
        for who in HOLDERS:
            with self.subTest(who):
                start = Start(self)
                start.claims()
                start.phase("reserve")
                start.passes(60.0)
                start.comes(who)
                answer = start.phase("commit")
                self.assertEqual(
                    answer.get("error"), "retail_quarantine" if who == RETAIL else "active_run_exists", answer
                )
                self.assertEqual((start.launches, start.now), ([], 60.0))
                if who == QUEUED:
                    self.assertEqual((start.queue(), start.active_runs()), ([("B", "waiting", None)], []))

    def test_it_is_not_launched_after_its_booking_has_ended(self) -> None:
        for noted in (False, True):
            with self.subTest(noted=noted):
                start = Start(self)
                start.phase("reserve")
                start.booking_ends(1.0)
                start.fails_later(NO_NAME, 2.0)
                if noted:
                    # The daemon looks for bookings that have ended in another thread.
                    start.at(1.5, start.lifecycle.expire_due_starting)
                answer = start.phase("commit")
                self.assertEqual(answer.get("error"), "starting_timeout", answer)
                self.nothing_started(start)

    def test_the_claim_of_the_run_is_of_the_session_that_booked_it(self) -> None:
        start = Start(self)
        start.phase("reserve")
        reason = shared_box_queue.bind_run("B", None, RUN_ID, now=start.date(), root=start.shared)
        self.assertEqual((reason, start.queue()), ("box_claimed", MINE))

    def test_the_queue_is_only_written_under_its_lock(self) -> None:
        start = Start(self)
        start.phase("reserve")
        self.launched(start, start.phase("commit"), 0.0, 0.0)
        self.assertEqual(start.unlocked, [])


class AClientOfItsOwnRun(StartCase):
    """A client that joins the server of its session needs no turn of the queue."""

    def test_a_read_that_fails_for_a_moment_does_not_refuse_it(self) -> None:
        for look in LOOKS:
            for what in (NO_TABLE, NO_NAME, NO_NAME_HERE, NO_LIST):
                with self.subTest(what, look=look):
                    start = Start(self)
                    fails(start, look, what, 2.0)
                    self.launched(start, start.joins_my_run(), 2.0, 3.0)

    def test_the_queue_is_read_but_nothing_is_written_to_it(self) -> None:
        start = Start(self)
        start.fails(NO_WRITE)
        self.launched(start, start.joins_my_run(), 0.0, 0.0)

    def test_a_queue_that_stays_unreadable_refuses_it_after_the_retries(self) -> None:
        # fb-20261222-172046-9956: the external turn that an extension could
        # launch over is read from the queue, so an unreadable queue refuses
        # the extension as it refuses a new launch.
        for what in (NO_QUEUE, LOCKED):
            with self.subTest(what):
                start = Start(self)
                start.fails(what)
                answer = start.joins_my_run()
                self.assertEqual(answer, {"error": "active_run_exists", "_http_status": 409})
                self.assertEqual(start.refusals(), [("box_queue_unreadable", None)])
                self.assertEqual((start.launches, start.active_runs()), ([], ["RUNNING"]))
                first = 5.0 if what == LOCKED else 0.0
                self.assertTrue(first + 10.0 <= start.now <= soon(what, 12.0), start.now)


class TheRule(unittest.TestCase):
    @slow_test
    def test_the_pause_ends_with_the_launch(self) -> None:
        lifecycle = Start(self).lifecycle
        pause: Callable[..., bool] = ProcessLifecycle._start_pause
        cancelled = threading.Event()
        for event in (cancelled, None):
            begin = time.monotonic()
            self.assertIs(pause(lifecycle, 0.2, event), False)
            self.assertGreaterEqual(time.monotonic() - begin, 0.1)
        cancelled.set()
        begin = time.monotonic()
        self.assertIs(pause(lifecycle, 60.0, cancelled), True)
        self.assertLess(time.monotonic() - begin, 30.0)

    def test_every_wait_for_the_box_has_the_same_limit(self) -> None:
        limit = shared_box_queue.FAILED_READS_S
        self.assertEqual(limit, 10.0)
        self.assertIs(box_turn._FAILED_S, limit)
        self.assertIs(server.BOX_FAILED_READ_S, limit)


if __name__ == "__main__":
    unittest.main()
