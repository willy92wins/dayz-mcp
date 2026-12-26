"""fb-20261204-033904-2217: a read that fails for a moment does not cost a call its place.

``dayz_test_run`` waits for the box with ``on_busy="queue"`` or ``wait_for_box_s``. While another session's
DayZ closes, one of its UDP ports has no process name for a moment, and the daemon answers that it does not
know the box. The same happens when the shared queue cannot be read once. The wait ended there and the call
had to go to the end of the queue.
"""
from __future__ import annotations

import asyncio
import unittest
from collections.abc import Awaitable, Callable
from unittest.mock import patch

from dayz_mcp import server
from tests._tiers import slow_test
from tests.box_wait_helpers import (
    AMBIGUOUS,
    BACK,
    LATE,
    LOST,
    NO_LIST,
    NO_NAME,
    NO_QUEUE,
    NO_TABLE,
    NO_WRITE,
    QUEUE,
    READS,
    REFUSED,
    RUN_ID,
    SLOW,
    UDP,
    Box,
    session,
)

QUEUED = {"on_busy": "queue"}
WAITS = {"wait_for_box_s": 600.0}
# Who else can have the box: how they come and how they go.
HOLDERS = {
    "a DayZ that the daemon did not start": (Box.opens, Box.closes),
    "the run of another session": (lambda box: box.starts_run("RUNNING", owner=session("other")), Box.ends_run),
    "the M1 reservation": (
        lambda box: setattr(box, "reserved", True),
        lambda box: setattr(box, "reserved", False),
    ),
    "a retail DayZ": (lambda box: setattr(box, "retail", True), lambda box: setattr(box, "retail", False)),
}
IN_FRONT = {"a call in front": (lambda box: box.joins("other"), lambda box: box.leaves("other"))}


class TheWait(unittest.TestCase):
    """``execute_wait_for_box`` while another session joins the queue after it."""

    def names(self, what: str, waited: dict[str, object]) -> None:
        """The box of that answer says what failed."""
        box = waited["box"]
        assert isinstance(box, dict)
        self.assertEqual((waited["ok"], waited.get("error")), (False, READS[what]))
        if what in UDP:
            self.assertIs(box["port_scan_known"], False)
        else:
            self.assertEqual(box["reason"], READS[what])

    @slow_test
    def test_a_read_that_fails_for_a_moment_does_not_cost_the_place(self) -> None:
        moments = {"its first look": 0.0, "in the middle": 8.0, "when the DayZ in front closes": 19.0}
        for what in (*READS, NO_WRITE):
            for name, begin in moments.items():
                with self.subTest(what, when=name):
                    box = Box(self)
                    box.dayz = True
                    box.at(5.0, lambda box=box: box.joins("later"))
                    box.at(20.0, box.closes)
                    box.fails(what, begin, begin + 3.0)
                    waited = box.wait()
                    self.assertTrue(waited["ok"], waited)
                    self.assertLess(box.now, 25.0)
                    self.assertEqual(box.queue(), [("me", "claimed"), ("later", "waiting")])
                    self.assertEqual(box.tickets, [waited["ticket"]])

    def test_a_claim_that_failed_is_not_the_turn(self) -> None:
        for what in (*QUEUE, NO_WRITE):
            with self.subTest(what):
                box = Box(self)
                box.fails(what, request="claim", times=1)
                waited = box.wait()
                self.assertTrue(waited["ok"], waited)
                self.assertEqual(box.queue(), [("me", "claimed")])
                self.assertEqual(box.tickets, [waited["ticket"]])

    def test_a_claim_that_the_queue_refuses_is_not_the_turn(self) -> None:
        for budget in (60.0, 1.0):
            with self.subTest(budget=budget):
                box = Box(self)
                box.fails(SLOW, request="claim", times=1, takes=1.0)
                box.at(0.5, lambda box=box: box.gets_in_front("other"))
                box.at(10.0, lambda box=box: box.leaves("other"))
                waited = box.wait(budget)
                if budget == 60.0:
                    self.assertTrue(waited["ok"], waited)
                    self.assertTrue(10.0 <= box.now <= 12.0, box.now)
                    self.assertEqual(box.queue(), [("me", "claimed")])
                else:
                    self.assertFalse(waited["ok"])
                    self.assertNotIn("error", waited)
                    self.assertEqual(waited["box"]["queue"][0]["session"], session("other").session_id[:12])

    def test_another_call_of_the_session_can_be_in_front(self) -> None:
        box = Box(self)
        in_front = box.coordinator.box_wait_touch(box.me)["box_ticket"]
        box.at(5.0, lambda: box.coordinator.box_wait_touch(box.me, in_front, done=True))
        waited = box.wait()
        self.assertTrue(waited["ok"], waited)
        self.assertTrue(5.0 <= box.now <= 7.0, box.now)
        self.assertEqual(box.queue(), [("me", "claimed")])

    @slow_test
    def test_a_claim_is_the_turn_only_with_a_good_look(self) -> None:
        for what in (*UDP, NO_LIST):
            with self.subTest(what):
                box = Box(self)
                box.fails(what, request="claim", times=1)
                # The next looks show that the claim landed.
                box.fails(NO_LIST, 0.5, 3.0)
                waited = box.wait()
                self.assertTrue(waited["ok"], waited)
                self.assertTrue(3.0 <= box.now <= 5.0, box.now)
                self.assertEqual((waited["box"]["port_scan_known"], waited["box"]["scan_known"]), (True, True))
                self.assertEqual(box.queue(), [("me", "claimed")])
                self.assertEqual(box.tickets, [waited["ticket"]])
        for what in UDP:
            with self.subTest(what, until="the end"):
                box = Box(self)
                box.fails(what, request="claim")
                box.fails(what, begin=0.5)
                waited = box.wait()
                self.assertEqual((waited["ok"], waited.get("error")), (False, "port_scan_unknown"))
                self.assertEqual(waited["ticket"], box.tickets[0])

    @slow_test
    def test_a_claim_is_not_the_turn_if_somebody_takes_the_box_meanwhile(self) -> None:
        kinds = (*READS, NO_LIST, "daemon_response_ambiguous")
        # While the daemon answers the claim, or between that answer and the next look.
        moments = [(what, 1.0) for what in (*kinds, SLOW)] + [(what, 0.0) for what in kinds]
        for name, (arrives, leaves) in HOLDERS.items():
            for what, takes in moments:
                with self.subTest(what, holder=name, takes=takes):
                    box = Box(self)
                    box.fails(what, request="claim", times=1, takes=takes)
                    box.at(0.5, lambda box=box, arrives=arrives: arrives(box))
                    box.at(5.0, lambda box=box, leaves=leaves: leaves(box))
                    waited = box.wait()
                    self.assertTrue(waited["ok"], waited)
                    self.assertTrue(5.0 <= box.now <= 7.0, box.now)
                    self.assertEqual(box.queue(), [("me", "claimed")])
                    self.assertEqual(box.tickets, [waited["ticket"]])

    def test_a_claim_that_the_queue_drops_while_it_answers_is_not_the_turn(self) -> None:
        box = Box(self)
        touch = box.coordinator.box_wait_touch

        def touched(identity: object, ticket: object = None, **options: object) -> dict[str, object]:
            answer = touch(identity, ticket, **options)
            if options.get("claim"):
                box.coordinator.box_wait_touch = touch  # type: ignore[method-assign]
                touch(identity, ticket, done=True)
                box.joins("other")
            return answer

        box.coordinator.box_wait_touch = touched  # type: ignore[method-assign,assignment]
        box.at(10.0, lambda: box.leaves("other"))
        waited = box.wait()
        self.assertTrue(waited["ok"], waited)
        self.assertTrue(10.0 <= box.now <= 12.0, box.now)
        self.assertEqual(box.queue(), [("me", "claimed")])

    @slow_test
    def test_ten_seconds_in_a_row_without_a_good_look_end_the_wait(self) -> None:
        for what in READS:
            with self.subTest(what):
                box = Box(self)
                box.dayz = True
                box.at(3.0, box.closes)
                box.fails(what, 3.0)
                waited = box.wait(600.0)
                self.names(what, waited)
                self.assertTrue(13.0 <= box.now <= 15.0, box.now)
                # The caller gives it back.
                self.assertEqual([waited["ticket"]], box.tickets)

    @slow_test
    def test_one_failed_answer_does_not_end_the_wait_however_long_it_takes(self) -> None:
        # The daemon waits 5 s for the lock of the queue, and more than once for one answer.
        for what in READS:
            for request in ("touch", "claim"):
                with self.subTest(what, request=request):
                    box = Box(self)
                    box.fails(what, request=request, times=1, takes=12.0)
                    waited = box.wait()
                    self.assertTrue(waited["ok"], waited)
                    self.assertLess(box.now, 15.0)

    @slow_test
    def test_only_failed_looks_in_a_row_count(self) -> None:
        for what in READS:
            for name in ("a good look", "daemon_unavailable", "daemon_response_ambiguous"):
                with self.subTest(what, between=name):
                    box = Box(self)
                    # Nobody is in the box while the reads fail, so nothing but them keeps the call waiting.
                    box.at(8.0, box.opens)
                    box.at(10.0, box.closes)
                    box.fails(what, 0.0, 8.0)
                    box.fails(what, 10.0, 18.0)
                    if name != "a good look":
                        box.fails(name, 8.0, 10.0)
                    waited = box.wait()
                    self.assertTrue(waited["ok"], waited)
                    self.assertTrue(18.0 <= box.now <= 20.0, box.now)

    @slow_test
    def test_the_time_in_which_the_session_launches_elsewhere_does_not_count(self) -> None:
        # That launch has the lock of the session, and the wait cannot ask.
        for what in READS:
            with self.subTest(what):
                box = Box(self)
                box.at(2.0, lambda box=box: box.launches_elsewhere(30.0))
                box.fails(what, 0.0, 2.0)
                box.fails(what, 32.0, 35.0)
                waited = box.wait()
                self.assertTrue(waited["ok"], waited)
                self.assertTrue(35.0 <= box.now <= 37.0, box.now)
                self.assertEqual([waited["ticket"]], box.tickets)
                box = Box(self)
                box.at(2.0, lambda box=box: box.launches_elsewhere(30.0))
                box.fails(what)
                waited = box.wait(600.0)
                self.names(what, waited)
                self.assertTrue(40.0 <= box.now <= 42.0, box.now)

    @slow_test
    def test_a_failed_udp_read_does_not_count_while_the_box_is_seen_busy(self) -> None:
        for name, (arrives, leaves) in {**HOLDERS, **IN_FRONT}.items():
            for what, until in ((NO_NAME, 23.0), (NO_TABLE, 600.0)):
                with self.subTest(what, holder=name, until=until):
                    box = Box(self)
                    arrives(box)
                    box.at(20.0, lambda box=box, leaves=leaves: leaves(box))
                    box.fails(what, 0.0, until)
                    waited = box.wait(300.0)
                    if until == 23.0:
                        self.assertTrue(waited["ok"], waited)
                        self.assertTrue(23.0 <= box.now <= 25.0, box.now)
                    else:
                        # The ten seconds start when nobody is seen in the box.
                        self.assertEqual((waited["ok"], waited.get("error")), (False, "port_scan_unknown"))
                        self.assertTrue(30.0 <= box.now <= 32.0, box.now)

    @slow_test
    def test_the_ten_seconds_start_again_when_somebody_comes(self) -> None:
        for what in UDP:
            with self.subTest(what):
                box = Box(self)
                box.at(6.0, box.opens)
                box.at(20.0, box.closes)
                box.fails(what, 0.0, 26.0)
                waited = box.wait()
                self.assertTrue(waited["ok"], waited)
                self.assertTrue(26.0 <= box.now <= 28.0, box.now)

    def test_a_run_that_no_wait_frees_does_not_hide_a_broken_table(self) -> None:
        for what in UDP:
            with self.subTest(what):
                box = Box(self)
                box.starts_run("UNRECONCILED")
                box.fails(what)
                waited = box.wait(600.0)
                self.assertEqual((waited["ok"], waited.get("error")), (False, "port_scan_unknown"))
                self.assertTrue(10.0 <= box.now <= 12.0, box.now)
                # The answer still names that run.
                self.assertEqual([run["run_id"] for run in waited["box"]["runs"]], [RUN_ID])

    def test_an_unreadable_queue_counts_also_next_to_a_dayz(self) -> None:
        # Without the queue nobody knows whose turn it is.
        for what in QUEUE:
            with self.subTest(what):
                box = Box(self)
                box.dayz = True
                box.fails(what, 5.0)
                waited = box.wait(600.0)
                self.assertEqual((waited["ok"], waited.get("error")), (False, "box_queue_unreadable"))
                self.assertTrue(15.0 <= box.now <= 17.0, box.now)

    @slow_test
    def test_a_wait_that_runs_out_says_what_it_knows(self) -> None:
        for what in READS:
            with self.subTest(what, good_looks="none"):
                box = Box(self)
                box.fails(what)
                waited = box.wait(6.0)
                self.names(what, waited)
                self.assertEqual(box.now, 6.0)
            with self.subTest(what, good_looks="until the last five seconds"):
                box = Box(self)
                box.dayz = True
                box.at(5.0, box.closes)
                box.fails(what, 5.0)
                waited = box.wait(10.0)
                self.assertFalse(waited["ok"])
                self.assertNotIn("error", waited)
                self.assertEqual(box.now, 10.0)
                # Who was in the box the last time it could be seen.
                self.assertEqual(len(waited["box"]["foreign"]), 1)
                self.assertIs(waited["box"]["port_scan_known"], True)
        for what in UDP:
            with self.subTest(what, good_looks="only of who is in the box"):
                box = Box(self)
                box.dayz = True
                box.fails(what)
                waited = box.wait(15.0)
                self.assertFalse(waited["ok"])
                self.assertNotIn("error", waited)
                self.assertEqual(len(waited["box"]["foreign"]), 1)

    @slow_test
    def test_a_second_wait_that_runs_out_answers_as_before(self) -> None:
        # dayz_test_run answers with the refusal that sent it back to the queue.
        for what in READS:
            with self.subTest(what):
                for takes in (0.0, 4.0):
                    box = Box(self)
                    box.fails(what, takes=takes)
                    waited = box.wait(6.0, until=6.0)
                    self.assertFalse(waited["ok"])
                    self.assertNotIn("error", waited)
                box = Box(self)
                box.fails(what)
                waited = box.wait(60.0, until=60.0)
                self.names(what, waited)
                self.assertTrue(10.0 <= box.now <= 12.0, box.now)


class TwoCallsOfOneSession(unittest.TestCase):
    """The first answer of the second call is lost, so it does not know whether it has a place (cf8f)."""

    def turn(self, box: Box) -> None:
        """The first call still has the place that it had before the second one came."""
        box.at(1.0, lambda: box.joins("other"))
        box.at(20.0, box.closes)
        box.opens()
        waited = box.wait()
        self.assertTrue(waited["ok"], waited)
        self.assertEqual(waited["ticket"], box.tickets[0])
        self.assertEqual(box.queue()[:2], [("me", "claimed"), ("other", "waiting")])

    @slow_test
    def test_the_first_one_keeps_its_place(self) -> None:
        for what in (LOST, AMBIGUOUS):
            with self.subTest(what):
                box = Box(self)
                box.at(3.0, box.waits_too)
                box.fails(what, 3.0, request="touch", times=1)
                self.turn(box)

    @slow_test
    def test_the_first_one_keeps_its_place_when_the_second_one_is_cancelled(self) -> None:
        for what in (LOST, AMBIGUOUS):
            with self.subTest(what):
                box = Box(self)
                box.at(3.0, box.waits_too)
                box.fails(what, 3.0, request="touch", times=1, takes=2.0)
                box.at(4.0, lambda box=box: box.elsewhere.cancel())
                self.turn(box)

    def test_a_call_that_joins_meanwhile_keeps_its_place(self) -> None:
        box = Box(self)
        box.opens()
        # The other call starts during the request that gets lost, and what cleans up after it arrives late.
        box.fails(LOST, request="touch", times=1)
        box.fails(LATE, request="leave")
        box.at(0.0, box.waits_too)
        box.wait(10.0)
        # Each call got one place, and nobody took it out.
        self.assertEqual(len(box.tickets), 2)

    def test_a_call_that_joins_while_a_cancelled_one_cleans_up_keeps_its_place(self) -> None:
        box = Box(self)
        box.opens()
        box.fails(LOST, request="touch", times=1)
        box.fails(LATE, request="leave")
        box.wait_after_a_cancelled_call(10.0)
        self.assertEqual(len(box.tickets), 1)

    def test_a_call_that_waits_behind_a_cancelled_one_keeps_its_place(self) -> None:
        box = Box(self)
        box.opens()
        # The request that gets lost takes its time: the one of this call is there before its cleanup is.
        for what in (LATE, LOST):
            box.fails(what, request="touch", times=1)
        box.wait_after_a_cancelled_call(10.0)
        self.assertEqual(len(box.tickets), 1)

    def test_a_call_gives_its_turn_back_while_another_one_asks_for_a_place(self) -> None:
        box = Box(self)
        ticket = box.wait()["ticket"]
        asked = box.asked
        box.fails(LATE, request="touch", times=1)

        async def calls() -> dict[str, object]:
            box.waits_too()
            while box.asked == asked:
                await asyncio.sleep(0)
            await server._release_box_wait_ticket(box.client, ticket)
            return await box.elsewhere

        # The other call finds the box free at once, not at its second look.
        self.assertTrue(asyncio.run(calls())["ok"])
        self.assertEqual(box.now, 0.0)

    def test_the_place_of_a_ticket_that_the_daemon_does_not_know_is_forgotten(self) -> None:
        box = Box(self)
        box.opens()
        # Its place goes out of the queue behind the back of the daemon, which then calls its ticket invalid.
        box.at(3.0, box.loses_my_place)
        waited = box.wait(10.0)
        # It joined again, and it has that second place.
        self.assertEqual((len(box.tickets), box.queue()), (2, [("me", "waiting")]))
        asyncio.run(server._release_box_wait_ticket(box.client, waited["ticket"]))
        self.assertEqual(box.queue(), [])
        # So the next call can take out the place of its own lost answer.
        box.fails(AMBIGUOUS, request="touch", times=1)
        box.wait(10.0)
        self.assertEqual((len(box.tickets), box.queue()), (4, [("me", "waiting")]))

    def test_the_place_of_a_cancelled_call_is_forgotten(self) -> None:
        for answer in (SLOW, AMBIGUOUS):
            with self.subTest(leave=answer):
                box = Box(self)
                box.opens()
                # Somebody cancels it during its first refresh, whose answer comes while its leave is on its way.
                box.fails(BACK, request="touch", skip=1, times=1)
                for what in (LATE, answer):
                    box.fails(what, request="leave", times=1)
                box.cancelled_call(request=2)
                self.assertEqual(box.queue(), [])
                # So the next call can take out the place of its own lost answer.
                box.fails(AMBIGUOUS, request="touch", times=1)
                box.wait(10.0)
                self.assertEqual((len(box.tickets), box.queue()), (3, [("me", "waiting")]))

    @slow_test
    def test_a_lost_place_does_not_stay_in_front_of_its_own_call(self) -> None:
        box = Box(self)
        box.opens()
        # The first place of this call expires while the session launches elsewhere; it gives the second one back.
        box.at(10.0, lambda: box.launches_elsewhere(130.0))
        box.call(wait_for_box_s=300.0)
        self.assertEqual((len(box.tickets), box.queue()), (2, []))
        box.closes()
        begin = box.now
        box.fails(AMBIGUOUS, request="touch", times=1)
        waited = box.wait()
        self.assertTrue(waited["ok"], waited)
        self.assertLessEqual(box.now - begin, 2.0)
        self.assertEqual(box.queue(), [("me", "claimed")])


class _Loop(asyncio.SelectorEventLoop):
    """A loop with a clock that a test moves, so the 5 s of a clean-up end when the test says so."""

    now = 0.0

    def time(self) -> float:
        return self.now


class ACancelledCall(unittest.TestCase):
    """Somebody cancels a call during its first request: it leaves with the place that the request got (cf8f)."""

    def cancelled(
        self, box: Box, *, again: bool = False, clean_up_ends_after: int | None = None
    ) -> list[dict[str, object]]:
        """The call from its start to its end, and what it sent to the daemon.

        ``again``: a second cancellation comes once that request has ended and before the call goes on.
        ``clean_up_ends_after``: the 5 s of its clean-up end that many turns of the loop after the first one.
        """
        sent: list[dict[str, object]] = []
        request = box.client._control_with_lazy_spawn
        loop = _Loop()
        self.addCleanup(loop.close)

        async def call() -> None:
            task = asyncio.ensure_future(box._wait(box.client, 60.0))

            async def control(_call: object, *arguments: object) -> dict[str, object]:
                first = not sent
                sent.append(dict(arguments[1]))  # type: ignore[call-overload]
                try:
                    return await request(_call, *arguments)
                finally:
                    if first and again:
                        # Asked for before the request ends, so it comes before the call goes on.
                        loop.call_soon(task.cancel)

            box.client._control_with_lazy_spawn = control  # type: ignore[method-assign]
            while not sent:
                await asyncio.sleep(0)
            task.cancel()
            if clean_up_ends_after is not None:
                for _turn in range(clean_up_ends_after):
                    await asyncio.sleep(0)
                loop.now += 5.0
            for _turn in range(200):
                if task.done():
                    break
                await asyncio.sleep(0)
            self.assertTrue(task.done(), "the call does not end")
            self.assertTrue(task.cancelled(), "the call does not end as a cancelled one")

        loop.run_until_complete(call())
        return sent

    def test_it_leaves_with_its_place_when_it_is_cancelled_again_as_that_request_ends(self) -> None:
        box = Box(self)
        box.opens()
        # The answer takes its time, so the call is cleaning up when it comes.
        box.fails(BACK, request="touch", times=1)
        sent = self.cancelled(box, again=True)
        [ticket] = box.tickets
        self.assertEqual(sent, [{"box_wait": True}, {"box_wait_done": True, "box_ticket": ticket}])
        self.assertEqual((box.queue(), box.client._box_places), ([], set()))

    def test_it_asks_for_nothing_when_that_request_never_went_out(self) -> None:
        box = Box(self)
        box.opens()
        for what in (LATE, "daemon_unavailable"):
            box.fails(what, request="touch", times=1)
        sent = self.cancelled(box, again=True)
        self.assertEqual(sent, [{"box_wait": True}])
        self.assertEqual((box.queue(), box.client._box_places), ([], set()))

    def test_it_asks_for_nothing_when_that_request_got_no_place(self) -> None:
        box = Box(self)
        box.opens()
        # The daemon cannot read its queue, so the answer comes without a ticket.
        for what in (NO_QUEUE, BACK):
            box.fails(what, request="touch", times=1)
        sent = self.cancelled(box, again=True)
        self.assertEqual(sent, [{"box_wait": True}])
        self.assertEqual((box.tickets, box.queue(), box.client._box_places), ([], [], set()))

    def test_it_leaves_no_place_behind_whenever_the_time_of_its_clean_up_ends(self) -> None:
        # Before the answer of that request, in its turn of the loop and after it.
        for turns in range(10):
            with self.subTest(turns=turns):
                box = Box(self)
                box.opens()
                box.fails(BACK, request="touch", times=1)
                self.cancelled(box, clean_up_ends_after=turns)
                self.assertEqual((box.queue(), box.client._box_places), ([], set()))

    def cancelled_without_answers(
        self,
        box: Box,
        drive: Callable[[_Loop, asyncio.Task[dict[str, object]]], Awaitable[None]],
        *,
        leave_reaches_the_daemon: bool,
    ) -> list[dict[str, object]]:
        """The call cancelled while the daemon gives no answer, and what it sent.

        The join reaches the daemon, so its turn is in the queue, but its answer never comes.
        ``drive`` moves the loop's clock until the call ends. With ``leave_reaches_the_daemon``,
        the leave is on its way for 1 s before it reaches the daemon; without it, the leave
        gets no answer either.
        """
        sent: list[dict[str, object]] = []
        request = box.client._control_with_lazy_spawn
        loop = _Loop()
        self.addCleanup(loop.close)

        async def call() -> None:
            task = asyncio.ensure_future(box._wait(box.client, 60.0))

            async def control(_call: object, *arguments: object) -> dict[str, object]:
                first = not sent
                sent.append(dict(arguments[1]))  # type: ignore[call-overload]
                if first:
                    await request(_call, *arguments)  # its turn is in the queue
                elif leave_reaches_the_daemon:
                    await asyncio.sleep(0)  # the leave is on its way
                    loop.now += 1.0  # and the daemon takes 1 s to attend it
                    await asyncio.sleep(0)  # it has not reached the daemon yet
                    return await request(_call, *arguments)
                await asyncio.Event().wait()  # the answer never comes
                raise AssertionError("the answer never comes")

            box.client._control_with_lazy_spawn = control  # type: ignore[method-assign]
            while not sent:
                await asyncio.sleep(0)
            task.cancel()
            await drive(loop, task)
            self.assertTrue(task.done(), "the call does not end")
            self.assertTrue(task.cancelled(), "the call does not end as a cancelled one")

        # A clean-up that measures its time with time.monotonic reads the loop's clock too.
        with patch.object(server.time, "monotonic", loop.time):
            loop.run_until_complete(call())
        return sent

    def test_it_leaves_in_time_of_its_own_when_that_request_used_up_the_clean_up(self) -> None:
        box = Box(self)
        box.opens()

        async def drive(loop: _Loop, task: asyncio.Task[dict[str, object]]) -> None:
            await asyncio.sleep(0)  # the clean-up starts and waits for that request
            loop.now += 5.0  # the wait for that request ends here
            for _turn in range(200):
                if task.done():
                    break
                await asyncio.sleep(0)

        sent = self.cancelled_without_answers(box, drive, leave_reaches_the_daemon=True)
        self.assertEqual(sent, [{"box_wait": True}, {"box_wait_done": True}])
        self.assertEqual((box.queue(), box.client._box_places), ([], set()))

    def test_it_ends_even_if_the_daemon_never_answers(self) -> None:
        box = Box(self)
        box.opens()

        async def drive(loop: _Loop, task: asyncio.Task[dict[str, object]]) -> None:
            for _step in range(50):
                for _turn in range(6):
                    await asyncio.sleep(0)
                if task.done():
                    break
                loop.now += 0.5
            self.assertLessEqual(loop.now, 10.0)

        sent = self.cancelled_without_answers(box, drive, leave_reaches_the_daemon=False)
        self.assertEqual(sent, [{"box_wait": True}, {"box_wait_done": True}])


class TheCall(unittest.TestCase):
    """``dayz_test_run`` over the same box."""

    @slow_test
    def test_it_launches_when_the_dayz_in_front_closes(self) -> None:
        for what in (NO_NAME, NO_QUEUE):
            for arguments in (QUEUED, WAITS):
                with self.subTest(what, **arguments):
                    box = Box(self)
                    box.dayz = True
                    box.at(5.0, lambda box=box: box.joins("later"))
                    box.at(20.0, box.closes)
                    box.fails(what, 18.0, 22.0)
                    answer = box.call(**arguments)
                    self.assertEqual(answer["status"], "succeeded", answer)
                    [launch] = box.launches
                    self.assertEqual(launch["queue"], [("me", "claimed"), ("later", "waiting")])
                    self.assertEqual([launch["ticket"]], box.tickets)
                    self.assertLess(launch["at"], 25.0)
                    self.assertEqual(box.queue(), [("later", "waiting")])

    @slow_test
    def test_its_first_look_can_fail(self) -> None:
        for what in READS:
            with self.subTest(what):
                box = Box(self)
                box.fails(what, request="look", times=1)
                answer = box.call(**QUEUED)
                self.assertEqual(answer["status"], "succeeded", answer)
                self.assertEqual(box.launches[0]["queue"], [("me", "claimed")])
                self.assertEqual(box.queue(), [])

    @slow_test
    def test_a_box_that_stays_unknown_is_refused_as_before(self) -> None:
        for arguments in (QUEUED, WAITS):
            for what in (NO_NAME, NO_QUEUE):
                with self.subTest(what, **arguments):
                    box = Box(self)
                    box.fails(what)
                    answer = box.call(**arguments)
                    self.assertEqual((answer["status"], box.launches), ("failed", []))
                    self.assertTrue(10.0 <= box.now <= 12.0, box.now)
                    if what == NO_NAME:
                        self.assertEqual(answer["error_code"], "port_scan_unknown")
                        self.assertEqual(answer["reason"], "port_attribution_unknown")
                        self.assertEqual(box.queue(), [])
                    else:
                        self.assertEqual(answer["error_code"], "active_run_exists")
                        self.assertEqual(answer["reason"], "box_queue_unreadable")

    @slow_test
    def test_a_client_for_its_own_run_does_not_wait_for_that_run(self) -> None:
        for arguments in (QUEUED, WAITS):
            for what in READS:
                with self.subTest(what, **arguments):
                    box = Box(self)
                    box.starts_run("RUNNING_IDLE", launcher=box.me)
                    box.fails(what, 0.0, 2.0)
                    answer = box.call(mode="client", run_id=RUN_ID, **arguments)
                    self.assertEqual(answer["status"], "succeeded", answer)
                    self.assertEqual(box.launches, [{"at": 2.0, "ticket": None, "queue": []}])
            with self.subTest("a DayZ in front", **arguments):
                box = Box(self)
                box.starts_run("RUNNING_IDLE", launcher=box.me)
                box.dayz = True
                box.at(20.0, box.closes)
                box.at(5.0, lambda box=box: box.joins("later"))
                answer = box.call(mode="client", run_id=RUN_ID, **arguments)
                self.assertEqual(answer["status"], "succeeded", answer)
                self.assertEqual(box.launches, [{"at": 20.0, "ticket": None, "queue": [("later", "waiting")]}])

    @slow_test
    def test_a_client_that_did_not_wait_for_its_run_does_not_wait_after_a_refusal(self) -> None:
        for seconds in (0.0, 2.0):
            with self.subTest(first_look_fails_for=seconds):
                box = Box(self)
                box.starts_run("RUNNING_IDLE", launcher=box.me)
                box.fails(NO_NAME, 0.0, seconds)

                def launch(_count: int, box: Box = box) -> dict[str, object]:
                    box.reserved = True
                    return dict(REFUSED)

                box.launch = launch
                answer = box.call(mode="client", run_id=RUN_ID, **QUEUED)
                self.assertEqual((answer["status"], answer["reason"]), ("failed", "box_reserved"), answer)
                self.assertNotIn("box_requeued", answer)
                self.assertEqual((len(box.launches), box.now), (1, seconds))

    @slow_test
    def test_a_plain_wait_still_waits_for_its_own_run(self) -> None:
        box = Box(self)
        box.starts_run("RUNNING", owner=box.me)
        box.at(5.0, box.ends_run)
        answer = box.call(**WAITS)
        self.assertEqual(answer["status"], "succeeded", answer)
        self.assertEqual(box.launches[0]["at"], 5.0)

    @slow_test
    def test_its_own_run_is_still_the_answer(self) -> None:
        box = Box(self)
        box.starts_run("RUNNING", owner=box.me)
        box.fails(NO_NAME, 0.0, 2.0)
        answer = box.call(**QUEUED)
        self.assertEqual((answer["status"], answer["error_code"]), ("failed", "active_run_exists"))
        self.assertEqual(answer["reason"], "own_run")
        self.assertIn(RUN_ID, answer["hint"])
        self.assertEqual((box.launches, box.queue()), ([], []))
        self.assertLessEqual(box.now, 3.0)

    @slow_test
    def test_the_look_after_the_turn_can_fail(self) -> None:
        # The daemon reads the queue again before it starts anything.
        for what in QUEUE:
            for arguments in (QUEUED, WAITS):
                with self.subTest(what, **arguments):
                    box = Box(self)
                    box.fails(what, request="look", skip=1, times=1)
                    answer = box.call(**arguments)
                    self.assertEqual(answer["status"], "succeeded", answer)
                    self.assertEqual(box.launches[0]["queue"], [("me", "claimed")])

    @slow_test
    def test_a_call_without_a_turn_does_not_launch_over_an_unreadable_queue(self) -> None:
        box = Box(self)
        box.fails(NO_QUEUE, request="look")
        answer = box.call()
        self.assertEqual((answer["error_code"], answer["reason"]), ("active_run_exists", "box_queue_unreadable"))
        self.assertEqual(box.launches, [])

    @slow_test
    def test_a_call_with_the_turn_does_not_evict_over_an_unreadable_queue(self) -> None:
        box = Box(self)
        # A run that did not go through the queue, seen only in that look.
        box.at(0.5, lambda: box.starts_run("RUNNING", owner=session("other")))
        box.fails(NO_QUEUE, request="look", skip=1, times=1, takes=1.0)
        answer = box.call(takeover=True, **QUEUED)
        self.assertEqual((answer["error_code"], answer["reason"]), ("active_run_exists", "box_queue_unreadable"))
        self.assertEqual((box.launches, box.evicted), ([], []))

    @slow_test
    def test_a_call_that_lost_the_box_goes_back_to_the_queue_whatever_its_last_look_said(self) -> None:
        for what in (*READS, SLOW):
            with self.subTest(what):
                box = Box(self)
                box.fails(what, request="look", skip=1, times=1, takes=1.0)
                if what == SLOW:
                    # That look already sees who took the box.
                    box.at(0.5, box.opens)
                box.is_taken(5.0)
                answer = box.call(**QUEUED)
                self.assertEqual((answer["status"], answer.get("box_requeued")), ("succeeded", True), answer)
                self.assertEqual([launch["queue"] for launch in box.launches], [[("me", "claimed")]] * 2)

    def names_the_holder(self, answer: dict[str, object]) -> None:
        """It is refused over somebody, and a wait can free the box: the queue is offered."""
        self.assertEqual(answer["status"], "failed", answer)
        self.assertNotIn(answer.get("reason"), ("port_scan_unknown", "port_attribution_unknown"))
        self.assertNotIn("socket table", str(answer["hint"]))
        offer = answer["queue_offer"]
        assert isinstance(offer, dict), answer
        self.assertEqual(offer["retry"]["on_busy"], "queue")

    @slow_test
    def test_a_wait_that_runs_out_names_who_has_the_box_whatever_its_last_look_said(self) -> None:
        for name, (arrives, _leaves) in {**HOLDERS, **IN_FRONT}.items():
            for what in UDP:
                for arguments in (QUEUED, {}):
                    with self.subTest(what, holder=name, **arguments):
                        box = Box(self)
                        arrives(box)
                        box.fails(what, 14.5)
                        answer = box.call(wait_for_box_s=15.0, **arguments)
                        self.assertEqual((box.now, box.launches), (15.0, []))
                        self.names_the_holder(answer)

    @slow_test
    def test_a_refusal_names_who_took_the_box_whatever_the_look_after_it_said(self) -> None:
        # A call that waited, one whose first look was good and one whose first look failed too.
        calls = (
            ({**QUEUED, "wait_for_box_s": 15.0}, 2, "box_taken_before_launch"),
            ({}, 1, "box_taken_before_launch"),
            ({}, 0, None),
        )
        for name, (arrives, _leaves) in HOLDERS.items():
            if name == "a retail DayZ":
                # That refusal has its own code.
                continue
            for what in UDP:
                for arguments, good_looks, reason in calls:
                    with self.subTest(what, holder=name, good_looks=good_looks):
                        box = Box(self)
                        box.launch = lambda _count, box=box, arrives=arrives: arrives(box) or dict(REFUSED)
                        box.fails(what, request="look", skip=good_looks)
                        answer = box.call(**arguments)
                        self.assertEqual((box.now, len(box.launches)), (arguments.get("wait_for_box_s", 0.0), 1))
                        self.assertEqual(answer.get("box_requeued", False), bool(arguments))
                        self.assertEqual(answer["reason"], "box_reserved" if box.reserved else reason)
                        self.names_the_holder(answer)

    @slow_test
    def test_a_call_that_lost_the_box_keeps_its_second_place(self) -> None:
        box = Box(self)
        box.is_taken(20.0)
        box.at(5.0, lambda: box.joins("later"))
        box.fails(NO_NAME, 20.0, 22.0)
        answer = box.call(**QUEUED)
        self.assertEqual((answer["status"], answer.get("box_requeued")), ("succeeded", True), answer)
        self.assertEqual(box.launches[1]["queue"], [("me", "claimed"), ("later", "waiting")])
        self.assertEqual(box.queue(), [("later", "waiting")])


class TheTurnDuringTheLaunch(unittest.TestCase):
    """The claim is refreshed every 30 s while a launch builds, and lasts 600 s without a refresh."""

    @slow_test
    def test_a_refresh_that_fails_does_not_end_the_claim(self) -> None:
        class End(Exception):
            pass

        for what in (*READS, NO_WRITE):
            with self.subTest(what):
                box = Box(self)
                waited = box.wait()
                self.assertTrue(waited["ok"], waited)
                box.fails(what, 100.0, 130.0)

                async def sleep(seconds: float, box: Box = box) -> None:
                    await box.sleep(seconds)
                    if box.now >= 840.0:
                        raise End

                with self.assertRaises(End):
                    asyncio.run(server._heartbeat_box_claim(box.client, waited["ticket"], sleep_fn=sleep))
                self.assertEqual(box.queue(), [("me", "claimed")])
                box.joins("later")
                self.assertEqual(box.queue(), [("me", "claimed"), ("later", "waiting")])


if __name__ == "__main__":
    unittest.main()
