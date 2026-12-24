"""A lease that its session gives back, or that ends, while a start of that session goes on.

fb-20261204-111603-7524: the release of a lease whose launch nobody had confirmed kept the lock of the
coordinator while the lifecycle closed the run, and closing the run needs that lock. Both waited until the
time limit of the cleanup: every other session waited with them, and the release answered 202.

fb-20261204-130800-7edc: a start that found its own lease ended began the cleanup of that lease, which needs
the lock that the start has. The daemon waited for itself until the same limit, and a lease that ended between
the last look at the box and the process did not stop the process.

fb-20261204-222403-1b09: the reaper notes each run that it takes away, and a stop aborts its reservation when it
cannot write down a process whose owner it cannot tell, both with the lock of the lifecycle taken. Each began the
cleanup of a lease that had ended, and waited for itself the same way. Now they leave that lease there and end it once
the lock is let go: the stop before it answers, and the reaper of the daemon after a pass that took runs away. With
the idle warden off nobody else might (found in review), and a pass that took nothing away leaves the lease alone, as
before: ending it there raced with the requests that end it too (found in review).

fb-20261205-030557-9b7c: the server of such a run died after a pass of the reaper found it alive, and a request of
another session ended the lease before the next pass. The cleanup of the lease heard from the guard that no process
had that PID and read it as a process that it could not tell: the run went UNRECONCILED and the lease stayed releasing
for good. A process that is not there is gone. One that the guard cannot tell still goes to an operator.

Real: the lifecycle and its manifest, the lease, the queue and the cleanup that the daemon gives to the
coordinator (daemon.cleanup_begin), and where a test says so the state of the bridge. The test has the clock and
the processes. No process starts.
"""
from __future__ import annotations

import ast
import os
import threading
import time
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import box_reservation, daemon, loopback, process_lifecycle, session_coordination
from dayz_mcp.process_lifecycle import ProcessRecord
from dayz_mcp.session_coordination import SESSION_TTL_S, CleanupDisposition, SessionCoordinator
from tests.box_start_helpers import RESERVED, RUN_ID, SERVER, Start
from tests.lease_helpers import AuditSink, CleanupSink, FakeClock, SequentialIds, _identity
from tests.process_lifecycle_helpers import IDENTITY_A, IDENTITY_B, process
from tests.process_lifecycle_helpers import snapshot as seen_by_the_guard
from tests._tiers import slow_test

# The time limit of a cleanup while a test waits for an answer. A daemon that waits for itself takes all of it.
LIMIT_S = 10.0
# How long a test waits for an answer that has nothing to wait for.
SOON_S = 5.0
START = "lifecycle_start"


class _Call(threading.Thread):
    """A request to the daemon from another thread, and its answer."""

    def __init__(self, request: Callable[[], object]) -> None:
        super().__init__(daemon=True)
        self._request = request
        self.answer: object = None
        self.start()

    def run(self) -> None:
        self.answer = self._request()

    def answered(self, seconds: float) -> bool:
        self.join(seconds)
        return not self.is_alive()


class _End(threading.Event):
    """The end of the cleanup of a run. It tells when a release begins to wait for it."""

    def __init__(self, awaited: threading.Event, end: threading.Event | None = None) -> None:
        super().__init__()
        self._awaited = awaited
        self._end = end

    def wait(self, timeout: float | None = None) -> bool:
        self._awaited.set()
        return super().wait(timeout) if self._end is None else self._end.wait(timeout)


def _rests(test: unittest.TestCase) -> None:
    """Every thread that the test starts ends with it: one that goes on would write in a folder that is gone."""
    before = set(threading.enumerate())

    def rest() -> None:
        # A thread can start another one while it ends: the cleanup of a lease starts the one that closes its runs.
        end = time.monotonic() + 60.0
        while time.monotonic() < end:
            left = [thread for thread in threading.enumerate() if thread not in before]
            if not left:
                return
            for thread in left:
                thread.join(max(0.0, end - time.monotonic()))

    test.addCleanup(rest)


class _SlowNotes(AuditSink):
    """Writing down one kind of event takes time."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self.clock = clock
        self.takes: dict[object, float] = {}

    def __call__(self, event: dict[str, object]) -> None:
        self.clock.advance(self.takes.get(event.get("event"), 0.0))
        super().__call__(event)


class _Bridge:
    """What the state of the bridge does for an owner without commands in flight."""

    def cleanup_owner(self, _session_id: str, _lease_id: str, _reason: str, _vehicle_active: bool) -> dict[str, object]:
        return {"cancelled": 0, "vehicle_release_enqueued": 0, "bot_stop_enqueued": 0}


class Daemon:
    """The cleanup of a lease as the daemon does it: the commands of the bridge, then the runs of the lifecycle."""

    def __init__(self, test: unittest.TestCase, start: Start, limit_s: float) -> None:
        self.start = start
        # The state of the bridge that the cleanup goes through (_the_bridge puts the real one here).
        self.bridge: object = _Bridge()
        # Why the coordinator began each cleanup.
        self.cleanups: list[str] = []
        # A release began to wait for the end of a run.
        self.awaited = threading.Event()
        shared = patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(start.shared)})
        shared.start()
        test.addCleanup(shared.stop)
        _rests(test)
        start.coordinator._cleanup = self._cleanup  # type: ignore[attr-defined]
        start.coordinator._cleanup_timeout_s = limit_s  # type: ignore[attr-defined]

    def _cleanup(
        self, session_id: str, lease_id: str, reason: str, vehicle_active: bool
    ) -> dict[str, object] | CleanupDisposition:
        self.cleanups.append(reason)
        ended = daemon.cleanup_begin(self.bridge, self.start.lifecycle, session_id, lease_id, reason, vehicle_active)  # type: ignore[arg-type]
        if isinstance(ended, CleanupDisposition):
            return CleanupDisposition(
                ended.fence_required, _End(self.awaited, ended.terminal_event), ended.terminal_result
            )
        return ended

    def closes_the_run_when_told(self) -> threading.Event:
        """The process of the run does not end until the test says so."""
        told = threading.Event()
        terminate = self.start.guard.terminate

        def waits(record: ProcessRecord) -> dict[str, object]:
            told.wait(60.0)
            return terminate(record)

        self.start.guard.terminate = waits  # type: ignore[method-assign]
        return told


def _handed_over(coordinator: SessionCoordinator) -> None:
    """A release writes down its end in a thread of its own and waits 50 ms for it. The box is free for the next
    lease once that is written, which on a busy machine can take longer."""
    patience = time.monotonic() + SOON_S
    while coordinator._handoff_pending and time.monotonic() < patience:  # type: ignore[attr-defined]
        time.sleep(0.01)


def _left_to_the_next_request(test: unittest.TestCase, start: Start, its_daemon: Daemon) -> None:
    """Nothing was cleaned. The next request of anybody cleans the lease, once, and the lease is free."""
    test.assertEqual(its_daemon.cleanups, [], "a call began a cleanup that needs the lock of the lifecycle")
    seen = start.coordinator.status(IDENTITY_B)
    test.assertEqual(its_daemon.cleanups, ["lease_expired"])
    test.assertIsNone(seen["owner"], seen)
    _handed_over(start.coordinator)
    test.assertEqual(start.coordinator.acquire(IDENTITY_B, "start")[0], 200)


# A command for the server of the run.
TELEPORT = ("player_teleport", {"uid": "player-1", "pos": [1.0, 2.0, 3.0]})


def _the_bridge(test: unittest.TestCase, start: Start, its_daemon: Daemon) -> tuple[loopback.ServerState, int]:
    """The state of the bridge, wired as the daemon wires it (daemon._activate_server_coordination): the lifecycle
    binds its runs there, the bridge closes the commands of a lease with the coordinator, and the cleanup of a lease
    goes through it. The server of the run is bound, and the session has one command for it in the queue."""
    state = loopback.ServerState("k", coordination=start.coordinator, time_fn=start.time)
    state.lifecycle = start.lifecycle
    state.retail_probe = lambda: {"known": True, "processes": []}
    start.lifecycle.bindings = state
    its_daemon.bridge = state
    state.install_bound_peer(instance=str(uuid.uuid4()), role="server", pid=4949, run_id=RUN_ID)
    command, args = TELEPORT
    status, queued = state.enqueue_command(
        command,
        args,
        peer="server",
        identity_payload=IDENTITY_A.to_payload(),
        lease_token=start.token,
        operation_timeout_s=10.0,
    )
    test.assertEqual(status, 200, queued)
    return state, int(queued["id"])


class AReleaseDuringAStart(unittest.TestCase):
    """fb-20261204-111603-7524: the session gives back its lease, and nobody has confirmed its launch."""

    def test_the_other_sessions_are_answered_while_its_run_is_closed(self) -> None:
        start = Start(self)
        its_daemon = Daemon(self, start, LIMIT_S)
        start.claims()
        self.assertEqual(start.starts().get("state"), "RUNNING")
        self.assertFalse(start.runs.get(RUN_ID).launch_acknowledged)
        run_may_end = its_daemon.closes_the_run_when_told()

        release = _Call(lambda: start.coordinator.release(IDENTITY_A, start.token))
        self.assertTrue(its_daemon.awaited.wait(SOON_S), "the release did not get to wait for the run")
        other = _Call(lambda: start.coordinator.status(IDENTITY_B))
        answered = other.answered(SOON_S)
        run_may_end.set()
        self.assertTrue(release.answered(LIMIT_S + SOON_S) and other.answered(LIMIT_S + SOON_S))

        self.assertTrue(answered, "another session waited for the release")
        status, told = release.answer  # type: ignore[misc]
        self.assertEqual((status, told.get("released"), told.get("cleanup_degraded")), (200, True, []), told)
        self.assertEqual(told["cleanup"].get("runs_released"), [RUN_ID], told)
        self.assertEqual((start.active_runs(), start.queue()), ([], []))


class TheWaitForTheRun(unittest.TestCase):
    """The same release with a coordinator alone: the test has the cleanup of each lease and its end."""

    def setUp(self) -> None:
        self.clock = FakeClock()
        self.audit = AuditSink()
        self.a, self.b = _identity("a"), _identity("b")
        sessions = (self.a.session_id, self.b.session_id)
        # For the lease of each session: a release began to wait for its run, the end of that wait and what the cleanup says.
        self.awaited = {session: threading.Event() for session in sessions}
        self.ends = {session: _End(self.awaited[session]) for session in sessions}
        self.said: dict[str, dict[str, object]] = {session: {} for session in sessions}
        self.coordinator = SessionCoordinator(
            time_fn=self.clock,
            token_fn=SequentialIds("token"),
            id_fn=SequentialIds("id"),
            audit=self.audit,
            cleanup=lambda session, _lease, _reason, _vehicle: CleanupDisposition(
                True, self.ends[session], self.said[session]
            ),
            cleanup_timeout_s=LIMIT_S,
        )
        _rests(self)
        self.addCleanup(lambda: [end.set() for end in self.ends.values()])

    def releases(self, who: object, lease: dict[str, object]) -> _Call:
        """A release from another thread, once it waits for the run of its lease."""
        release = _Call(lambda: self.coordinator.release(who, lease["lease_token"]))  # type: ignore[arg-type]
        self.assertTrue(self.awaited[who.session_id].wait(SOON_S), "the release did not get to wait for the run")  # type: ignore[attr-defined]
        return release

    def run_ends(self, who: object, **said: object) -> None:
        self.said[who.session_id].update(said)  # type: ignore[attr-defined]
        self.ends[who.session_id].set()  # type: ignore[attr-defined]

    def test_the_other_sessions_are_answered_while_it_waits(self) -> None:
        _, lease = self.coordinator.acquire(self.a, "owner")
        release = self.releases(self.a, lease)
        other = _Call(lambda: self.coordinator.status(self.b))
        answered = other.answered(SOON_S)
        self.run_ends(self.a, terminal_safe=True, runs_released=["R"])
        self.assertTrue(release.answered(LIMIT_S + SOON_S) and other.answered(LIMIT_S + SOON_S))

        self.assertTrue(answered, "another session waited for the release")
        self.assertEqual(other.answer["owner"]["state"], "releasing")  # type: ignore[index]
        status, told = release.answer  # type: ignore[misc]
        self.assertEqual((status, told.get("released")), (200, True), told)
        self.assertEqual(told["cleanup"].get("runs_released"), ["R"], told)
        self.assertIsNone(self.coordinator.status(self.b)["owner"])

    def test_a_run_that_did_not_close_keeps_the_box_fenced(self) -> None:
        _, lease = self.coordinator.acquire(self.a, "owner")
        release = self.releases(self.a, lease)
        self.run_ends(self.a, terminal_safe=False, error="identity_ambiguous")
        self.assertTrue(release.answered(LIMIT_S + SOON_S))

        status, told = release.answer  # type: ignore[misc]
        self.assertEqual((status, told.get("error"), told.get("released")), (202, "lifecycle_cleanup_pending", False), told)
        self.assertIn("lifecycle_cleanup_ambiguous", told["cleanup_degraded"])
        self.assertEqual(self.coordinator.status(self.a)["self"]["state"], "releasing")

    @slow_test
    def test_a_run_that_closes_after_the_limit_frees_the_lease_by_itself(self) -> None:
        # The limit also bounds the first wait, for the thread that begins the cleanup: a second leaves it time.
        self.coordinator._cleanup_timeout_s = 1.0  # type: ignore[attr-defined]
        _, lease = self.coordinator.acquire(self.a, "owner")
        release = self.releases(self.a, lease)
        self.assertTrue(release.answered(SOON_S))
        status, told = release.answer  # type: ignore[misc]
        self.assertEqual((status, told.get("error"), told.get("released")), (202, "lifecycle_cleanup_pending", False), told)
        self.assertEqual(self.coordinator.status(self.b)["owner"]["state"], "releasing")

        self.run_ends(self.a, terminal_safe=True, runs_released=["R"])
        # Nobody asks for that lease again: a status only looks.
        patience = time.monotonic() + SOON_S
        while self.coordinator.status(self.b)["owner"] is not None and time.monotonic() < patience:
            time.sleep(0.01)
        self.assertIsNone(self.coordinator.status(self.b)["owner"], "nobody finished the release once the run closed")

    def test_a_fence_that_somebody_closed_meanwhile_is_not_closed_again(self) -> None:
        """A repair closes the fence of the lease while its release waits. The next lease is being released when that wait ends."""
        _, first = self.coordinator.acquire(self.a, "owner")
        release = self.releases(self.a, first)
        self.coordinator.arm_lifecycle_recovery_fault({"fault_id": "F"})
        self.assertTrue(self.coordinator.complete_lifecycle_recovery_fault("F"))
        _handed_over(self.coordinator)
        status, second = self.coordinator.acquire(self.b, "next")
        self.assertEqual(status, 200, second)
        next_release = self.releases(self.b, second)

        self.run_ends(self.a, terminal_safe=True, runs_released=["R"])
        self.assertTrue(release.answered(LIMIT_S + SOON_S))
        # The fence of the next lease is not of the first release.
        self.assertEqual(self.coordinator.status(self.b)["self"]["state"], "releasing")
        finished = [
            event
            for event in self.audit.events
            if (event.get("event"), event.get("lease_id")) == ("session_release_finished", first["lease_id"])
        ]
        self.assertEqual(len(finished), 1, finished)
        status, told = release.answer  # type: ignore[misc]
        self.assertEqual((status, told.get("released")), (202, False), told)

        self.run_ends(self.b, terminal_safe=True)
        self.assertTrue(next_release.answered(LIMIT_S + SOON_S))
        self.assertEqual(next_release.answer[0], 200)  # type: ignore[index]


class ALeaseThatEndsDuringItsStart(unittest.TestCase):
    """fb-20261204-130800-7edc: nobody renews the lease, and its start takes longer than the lease lasts."""

    def a_start(self) -> tuple[Start, Daemon]:
        start = Start(self)
        return start, Daemon(self, start, 2.0)

    def nothing_started(self, start: Start) -> None:
        self.assertEqual((start.launches, start.active_runs()), ([], []))
        # A claim for that run would keep the others out of the box.
        self.assertNotIn(RUN_ID, [run for _session, _state, run in start.queue()])

    def left_to_the_next_request(self, start: Start, its_daemon: Daemon) -> None:
        """The start cleaned nothing. The next request of anybody cleans the lease, once, and the lease is free."""
        _left_to_the_next_request(self, start, its_daemon)

    def test_a_start_that_finds_its_lease_ended_does_not_clean_it(self) -> None:
        start, its_daemon = self.a_start()
        start.steam_takes = SESSION_TTL_S + 5.0
        answer = start.starts(start.client_request())
        self.assertEqual((answer.get("error"), answer.get("_http_status")), ("lease_invalid", 409), answer)
        self.nothing_started(start)
        self.left_to_the_next_request(start, its_daemon)

    def ends_at_the_last_look(self, start: Start) -> None:
        """The lease has 5 s left when the start is let in, and the last read of the ports takes them."""
        start.steam_takes = SESSION_TTL_S - 5.0
        start.then.append(lambda: start.during.__setitem__("ports", lambda: start.passes(5.0)))

    def test_a_lease_that_ends_after_the_last_look_starts_no_process(self) -> None:
        for noted in (True, False):
            with self.subTest(noted=noted):
                start, its_daemon = self.a_start()
                self.ends_at_the_last_look(start)
                if not noted:
                    start.audit.fail_events.add("lifecycle_start_rejected")
                answer = start.starts(start.client_request())
                self.assertEqual((answer.get("error"), answer.get("_http_status")), ("lease_invalid", 409), answer)
                self.assertEqual(start.refusals(), [("lease_invalid", "spawn")])
                # A refusal that could not be written down says so.
                self.assertEqual(answer.get("cleanup_degraded"), None if noted else ["audit_failed"], answer)
                self.nothing_started(start)
                self.left_to_the_next_request(start, its_daemon)

    def test_a_client_that_does_not_join_leaves_the_server_of_its_run_as_it_was(self) -> None:
        start, its_daemon = self.a_start()
        self.ends_at_the_last_look(start)
        answer = start.joins_my_run()
        self.assertEqual((answer.get("error"), answer.get("_http_status")), ("lease_invalid", 409), answer)
        self.assertEqual((start.refusals(), start.launches), ([("lease_invalid", "spawn")], []))
        run = start.runs.get(RUN_ID)
        self.assertEqual(
            (run.state, run.owner_lease_id, [record.role for record in run.processes]),
            ("RUNNING", start.lease_id, ["server"]),
        )
        self.assertEqual(its_daemon.cleanups, [], "the start began a cleanup that needs the lock of the start")

    def test_the_last_look_at_the_box_comes_after_the_last_question_about_the_lease(self) -> None:
        """Asking about the lease takes the lock of the coordinator, which another request can hold, and M1 can
        reserve the box meanwhile (found in review). The look at its reservation stays the last one before the
        process."""
        start, its_daemon = self.a_start()
        asks = start.coordinator.committed_until

        def reserved_meanwhile(*question: object) -> float | None:
            start.comes(RESERVED)
            return asks(*question)  # type: ignore[arg-type]

        start.coordinator.committed_until = reserved_meanwhile  # type: ignore[method-assign]
        answer = start.starts(start.client_request())
        self.assertEqual((answer.get("error"), answer.get("_http_status")), ("active_run_exists", 409), answer)
        self.assertEqual(start.refusals(), [(box_reservation.BOX_RESERVED, "spawn")])
        self.nothing_started(start)
        self.assertEqual(its_daemon.cleanups, [])

    def test_a_lease_is_good_until_its_last_second(self) -> None:
        start, its_daemon = self.a_start()
        start.steam_takes = SESSION_TTL_S - 5.0
        start.then.append(lambda: start.during.__setitem__("ports", lambda: start.passes(4.0)))
        answer = start.starts(start.client_request())
        self.assertEqual((answer.get("state"), answer.get("error")), ("RUNNING", None), answer)
        self.assertEqual([when for when, _there in start.launches], [SESSION_TTL_S - 1.0])
        self.assertEqual((start.refusals(), start.active_runs(), its_daemon.cleanups), ([], ["RUNNING"], []))

    def test_a_lease_that_ends_during_the_last_look_at_the_box_starts_no_process(self) -> None:
        """The last look at the box reads a file, and the lease can end while it is read (found in review). The
        start holds its answer about the lease against the clock once more after that read."""
        for read_takes, refused in ((0.5, False), (1.0, True), (2.0, True)):
            with self.subTest(read_takes=read_takes):
                start, its_daemon = self.a_start()
                start.steam_takes = SESSION_TTL_S - 5.0
                start.then.append(lambda start=start: start.during.__setitem__("ports", lambda: start.passes(4.0)))
                focused, looks, last = start.lifecycle._launch_focus_for_run, start._reservation, []

                def focus(*args: object, focused=focused, last=last) -> object:
                    last.append(True)
                    return focused(*args)

                def look(start=start, looks=looks, last=last, read_takes=read_takes) -> dict[str, object] | None:
                    # The first read after the launch focus is the last look before the process.
                    if last:
                        last.pop()
                        start.passes(read_takes)
                    return looks()

                start.lifecycle._launch_focus_for_run = focus  # type: ignore[method-assign]
                start._reservation = look  # type: ignore[method-assign]
                answer = start.starts(start.client_request())
                if not refused:
                    self.assertEqual((answer.get("state"), answer.get("error")), ("RUNNING", None), answer)
                    self.assertEqual([when for when, _there in start.launches], [SESSION_TTL_S - 0.5])
                    continue
                self.assertEqual((answer.get("error"), answer.get("_http_status")), ("lease_invalid", 409), answer)
                self.assertEqual(start.refusals(), [("lease_invalid", "spawn")])
                self.nothing_started(start)
                self.left_to_the_next_request(start, its_daemon)

    def test_a_refusal_does_not_clean_the_lease_that_ended_during_its_look(self) -> None:
        for noted in (True, False):
            with self.subTest(noted=noted):
                start, its_daemon = self.a_start()
                start.comes(SERVER)
                start.during["list"] = lambda start=start: start.passes(SESSION_TTL_S + 1.0)
                if not noted:
                    start.audit.fail_events.add("lifecycle_start_rejected")
                answer = start.starts()
                refusal = ("active_run_exists", 409) if noted else ("audit_failed", 503)
                self.assertEqual((answer.get("error"), answer.get("_http_status")), refusal, answer)
                self.assertNotIn("cleanup_degraded", answer)
                self.nothing_started(start)
                self.left_to_the_next_request(start, its_daemon)


class ALeaseThatEndsDuringAStop(unittest.TestCase):
    """The other operations of the lifecycle ask the coordinator through the same calls as a start. A stop is one."""

    def a_run(self) -> tuple[Start, Daemon]:
        start = Start(self)
        its_daemon = Daemon(self, start, 2.0)
        start.claims()
        self.assertEqual(start.starts().get("state"), "RUNNING")
        return start, its_daemon

    def stops_while_its_lease_ends(self, start: Start) -> dict[str, object]:
        look = start.guard.snapshot
        looks: list[int] = []

        def takes_long(pid: int) -> dict[str, object]:
            # The first look of the stop at a process of the run takes longer than the lease lasts.
            if not looks:
                start.passes(SESSION_TTL_S + 1.0)
            looks.append(pid)
            return look(pid)

        start.guard.snapshot = takes_long  # type: ignore[method-assign]
        answer = start.lifecycle.stop_run(IDENTITY_A, start.token, RUN_ID)
        self.assertTrue(looks, "the stop did not look at the process, so its lease did not end")
        return answer

    def stopped(self, start: Start, its_daemon: Daemon, answer: dict[str, object]) -> None:
        self.assertEqual(its_daemon.cleanups, [], "the stop began a cleanup that needs the lock of the stop")
        self.assertEqual((answer.get("ok"), answer.get("state")), (True, "EXITED"), answer)
        self.assertNotIn("cleanup_degraded", answer)
        self.assertEqual((start.active_runs(), start.queue()), ([], []))
        seen = start.coordinator.status(IDENTITY_B)
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertIsNone(seen["owner"], seen)

    def test_a_stop_does_not_clean_the_lease_that_ended_while_it_worked(self) -> None:
        start, its_daemon = self.a_run()
        self.stopped(start, its_daemon, self.stops_while_its_lease_ends(start))

    def test_nor_when_that_lease_has_a_command_for_the_run(self) -> None:
        """The stop takes the run away from the bridge, which gives up the command and closes it with the
        coordinator (found in review)."""
        start, its_daemon = self.a_run()
        state, command_id = _the_bridge(self, start, its_daemon)
        answer = self.stops_while_its_lease_ends(start)
        result = state.take_result(command_id)
        self.assertIsNotNone(result, "the command was not given up")
        self.assertNotIn("cleanup_degraded", result, result)
        self.assertFalse(
            start.coordinator.claim_dispatch(IDENTITY_A.session_id, start.lease_id, command_id, TELEPORT[0])
        )
        self.stopped(start, its_daemon, answer)


class TheReaperAndAFailedStopOverAnEndedLease(unittest.TestCase):
    """fb-20261204-222403-1b09: two more calls of the lifecycle to the coordinator are made with its lock taken. The
    reaper notes each run that it takes away (note_run_reaped), and a stop aborts its reservation when it cannot
    write down a process whose owner it cannot tell (abort_reservation). Each began the cleanup of a lease that had
    ended right there, and waited for itself until the limit of that cleanup."""

    def a_run(self) -> tuple[Start, Daemon]:
        start = Start(self)
        its_daemon = Daemon(self, start, 2.0)
        start.claims()
        self.assertEqual(start.starts().get("state"), "RUNNING")
        return start, its_daemon

    def its_processes_are(self, start: Start, snapshot: dict[str, object]) -> None:
        for record in start.runs.get(RUN_ID).processes:
            start.guard.snapshots[record.pid] = dict(snapshot)

    def one_pass_of_the_reaper(self, start: Start) -> None:
        """One pass of the reaper of the daemon (daemon.install_run_reaper). Nobody else asks the coordinator: no
        request comes, and there is no idle warden."""
        stop = threading.Event()
        reap = start.lifecycle.reap_dead_runs

        def the_last() -> list[str]:
            stop.set()  # The pass goes on to its end, and the reaper does not begin another.
            return reap()

        start.lifecycle.reap_dead_runs = the_last  # type: ignore[method-assign]
        said: list[str] = []
        try:
            reaper = daemon.install_run_reaper(start.lifecycle, interval_s=60.0, log=said.append, stop=stop)
            reaper.join(LIMIT_S)
        finally:
            start.lifecycle.reap_dead_runs = reap  # type: ignore[method-assign]
        self.assertFalse(reaper.is_alive(), "the pass of the reaper did not end")
        self.assertEqual([line for line in said if "failed" in line], [])

    def releases_say_if_the_lock_is_taken(self, start: Start) -> list[bool]:
        """From now on, for each lease that the coordinator ends: whether whoever ends it has the lock of the
        lifecycle."""
        said: list[bool] = []
        release = start.coordinator._release_active_locked  # type: ignore[attr-defined]

        def says(reason: str) -> object:
            said.append(start.lifecycle._operation_lock._is_owned())  # type: ignore[attr-defined]
            return release(reason)

        start.coordinator._release_active_locked = says  # type: ignore[attr-defined]
        return said

    def test_the_reaper_does_not_clean_the_lease_that_ended(self) -> None:
        """The pass of the reaper of the daemon over a run whose processes are gone."""
        start, its_daemon = self.a_run()
        self.its_processes_are(start, {"error": "process_not_found", "exit_code": 4})
        start.there.clear()
        start.passes(SESSION_TTL_S + 1.0)
        self.assertEqual(start.lifecycle.reap_dead_runs(), [RUN_ID])
        self.assertEqual(start.active_runs(), [])
        _left_to_the_next_request(self, start, its_daemon)

    def test_the_pass_of_the_reaper_ends_that_lease_once_it_lets_go_of_the_lock(self) -> None:
        """The whole pass of the daemon: the reaper takes the run away, and the lease that its note left ends in the
        same pass, with the lock of the lifecycle let go. Its cleanup finds the run already taken away."""
        start, its_daemon = self.a_run()
        self.its_processes_are(start, {"error": "process_not_found", "exit_code": 4})
        start.there.clear()
        start.passes(SESSION_TTL_S + 1.0)
        with_the_lock = self.releases_say_if_the_lock_is_taken(start)
        self.one_pass_of_the_reaper(start)
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertEqual(with_the_lock, [False], "the lease ended with the lock of the lifecycle taken")
        self.assertEqual((start.active_runs(), start.guard.terminate_calls), ([], []))
        self.assertIsNone(start.coordinator.status(IDENTITY_B)["owner"])

    def test_a_pass_that_takes_nothing_away_leaves_the_lease_to_the_pass_that_does(self) -> None:
        """Found in review: the server of the run, whose launch nobody confirmed, dies just after a pass of the reaper
        found it alive. When that pass ended the lease, the cleanup found the server gone before the reaper had taken
        the run away, could not tell it, and left the lease releasing for good. That pass leaves the lease, as before
        1b09; the next one takes the run away and ends the lease."""
        start, its_daemon = self.a_run()
        self.assertFalse(start.runs.get(RUN_ID).launch_acknowledged)
        start.passes(SESSION_TTL_S + 1.0)
        reap = start.lifecycle.reap_dead_runs

        def then_it_dies() -> list[str]:
            taken = reap()
            self.its_processes_are(start, {"error": "process_not_found", "exit_code": 4})
            start.there.clear()
            return taken

        start.lifecycle.reap_dead_runs = then_it_dies  # type: ignore[method-assign]
        try:
            self.one_pass_of_the_reaper(start)
        finally:
            start.lifecycle.reap_dead_runs = reap  # type: ignore[method-assign]
        self.assertEqual(
            (its_daemon.cleanups, start.runs.get(RUN_ID).state),
            ([], "RUNNING"),
            "a pass that took nothing away ended the lease",
        )
        self.one_pass_of_the_reaper(start)
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertEqual((start.runs.get(RUN_ID).state, start.active_runs()), ("EXITED", []))
        seen = start.coordinator.status(IDENTITY_B)
        self.assertIsNone(seen["owner"], seen)
        _handed_over(start.coordinator)
        self.assertEqual(start.coordinator.acquire(IDENTITY_B, "start")[0], 200)

    def test_a_request_that_ends_the_lease_after_the_server_died_finds_the_server_gone(self) -> None:
        """fb-20261205-030557-9b7c: the server of the run, whose launch nobody confirmed, dies after a pass of the
        reaper found it alive, and a request of another session ends the lease before the next pass. The cleanup of
        the lease asks the guard for that server and hears that no process has its PID (process_not_found). That
        server is gone: the run ends with nothing to terminate, and the lease is free."""
        start, its_daemon = self.a_run()
        self.assertFalse(start.runs.get(RUN_ID).launch_acknowledged)
        start.passes(SESSION_TTL_S + 1.0)
        self.its_processes_are(start, {"error": "process_not_found", "exit_code": 4})
        start.there.clear()
        seen = start.coordinator.status(IDENTITY_B)
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertEqual(
            (start.runs.get(RUN_ID).state, start.active_runs(), start.guard.terminate_calls),
            ("EXITED", [], []),
            "the cleanup read a server that is gone as one that it cannot tell",
        )
        self.assertIsNone(seen["owner"], seen)
        _handed_over(start.coordinator)
        self.assertEqual(start.coordinator.acquire(IDENTITY_B, "start")[0], 200)

    def test_and_still_terminates_the_processes_of_that_run_that_are_there(self) -> None:
        """The same run with a client too, still there and still the process that the run wrote down. The server is
        gone and comes first: the cleanup goes on to the client, terminates that one and only that one, and the run
        ends."""
        start, its_daemon = self.a_run()
        run = start.runs.get(RUN_ID)
        server = run.processes[0]
        client = process(4747, "client")
        run.processes.append(client)
        start.runs.replace(run)
        start.passes(SESSION_TTL_S + 1.0)
        start.guard.snapshots[server.pid] = {"error": "process_not_found", "exit_code": 4}
        start.guard.snapshots[client.pid] = seen_by_the_guard(client)
        seen = start.coordinator.status(IDENTITY_B)
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertEqual([record.pid for record in start.guard.terminate_calls], [client.pid])
        self.assertEqual((start.runs.get(RUN_ID).state, start.active_runs()), ("EXITED", []))
        self.assertIsNone(seen["owner"], seen)

    def test_but_a_server_that_the_guard_cannot_tell_still_goes_to_an_operator(self) -> None:
        """As before: when the guard cannot say what has that PID, the cleanup terminates nothing, leaves the run to an
        operator, and the lease stays releasing."""
        for unknown in ({"error": "identity_unavailable"}, {"error": "guard_unavailable", "exit_code": 3}):
            with self.subTest(unknown=unknown):
                start, its_daemon = self.a_run()
                start.passes(SESSION_TTL_S + 1.0)
                self.its_processes_are(start, unknown)
                seen = start.coordinator.status(IDENTITY_B)
                self.assertEqual(its_daemon.cleanups, ["lease_expired"])
                self.assertEqual((start.runs.get(RUN_ID).state, start.guard.terminate_calls), ("UNRECONCILED", []))
                self.assertEqual((seen["owner"] or {}).get("state"), "releasing", seen)

    def test_nor_a_stop_that_cannot_write_down_a_process_whose_owner_it_cannot_tell(self) -> None:
        """That stop ends the lease that ended while it worked once it has let go of its lock, before it answers, as
        its abort did before with the lock taken. It waits for nothing of its own."""
        start, its_daemon = self.a_run()
        self.its_processes_are(start, {"error": "identity_unavailable"})
        with_the_lock = self.releases_say_if_the_lock_is_taken(start)
        replace = start.runs.replace
        failed: list[object] = []

        def fails(run: object) -> None:
            # The lease ends while the stop works, and the manifest cannot be written.
            if failed:
                return replace(run)
            failed.append(run)
            start.passes(SESSION_TTL_S + 1.0)
            raise OSError("disk")

        start.runs.replace = fails  # type: ignore[method-assign]
        try:
            answer = start.lifecycle.stop_run(IDENTITY_A, start.token, RUN_ID)
        finally:
            start.runs.replace = replace  # type: ignore[method-assign]
        self.assertTrue(failed, "the stop did not write the run down, so its lease did not end")
        self.assertEqual(its_daemon.cleanups, ["lease_expired"], "the stop left the lease that ended")
        self.assertEqual(with_the_lock, [False], "the stop ended the lease with the lock of the lifecycle taken")
        # The cleanup of the lease cannot tell that process either and leaves the run to an operator, as before. The
        # answer says so, and no cleanup_timeout: nothing waited for the stop.
        self.assertEqual(
            (answer.get("error"), answer.get("cleanup_degraded")),
            ("manifest_failed", ["manifest_failed", "lifecycle_cleanup_ambiguous"]),
            answer,
        )

    def test_with_nobody_to_ask_that_stop_ends_its_lease_and_the_server_of_its_run(self) -> None:
        """Found in review: after that stop nobody may ask the coordinator, as no request comes and the idle warden
        can be off. The server of the run, whose launch nobody confirmed, then kept the box of every daemon. The
        stop ends the lease before it answers, and the cleanup of the lease ends that server, as the abort did
        before."""
        start, its_daemon = self.a_run()
        run = start.runs.get(RUN_ID)
        self.assertFalse(run.launch_acknowledged, run)
        seen = {record.pid: dict(start.guard.snapshots[record.pid]) for record in run.processes}
        self.its_processes_are(start, {"error": "identity_unavailable"})
        with_the_lock = self.releases_say_if_the_lock_is_taken(start)
        replace = start.runs.replace
        failed: list[object] = []

        def fails(record: object) -> None:
            # The lease ends while the stop works and the manifest cannot be written; then the process is told again.
            if failed:
                return replace(record)
            failed.append(record)
            start.passes(SESSION_TTL_S + 1.0)
            start.guard.snapshots.update(seen)
            raise OSError("disk")

        start.runs.replace = fails  # type: ignore[method-assign]
        try:
            answer = start.lifecycle.stop_run(IDENTITY_A, start.token, RUN_ID)
        finally:
            start.runs.replace = replace  # type: ignore[method-assign]
        self.assertEqual(answer.get("error"), "manifest_failed", answer)
        # Nothing else comes: no request, no idle warden, no pass of the reaper. Before the fix of 1b09 the abort
        # began the cleanup with the lock taken, and it closed the run once the stop let go of that lock.
        patience = time.monotonic() + SOON_S
        while (start.active_runs() or start.queue()) and time.monotonic() < patience:
            time.sleep(0.01)
        self.assertEqual((start.active_runs(), start.queue()), ([], []), "the run still has the box")
        self.assertEqual(sorted(record.pid for record in start.guard.terminate_calls), sorted(seen))
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertEqual(with_the_lock, [False], "the stop ended the lease with the lock of the lifecycle taken")

    def test_a_stop_that_writes_its_run_down_leaves_the_lease_that_ended_to_the_next_request(self) -> None:
        """Control: only the stop that cannot write its run down ends the lease, as only its abort did before. A stop
        that writes its run down while its lease ends leaves that lease to the next request, as on main."""
        start, its_daemon = self.a_run()
        self.its_processes_are(start, {"error": "identity_unavailable"})
        replace = start.runs.replace
        wrote: list[object] = []

        def ends(run: object) -> None:
            # The lease ends while the stop works; the manifest is written.
            if not wrote:
                start.passes(SESSION_TTL_S + 1.0)
            wrote.append(run)
            return replace(run)

        start.runs.replace = ends  # type: ignore[method-assign]
        try:
            answer = start.lifecycle.stop_run(IDENTITY_A, start.token, RUN_ID)
        finally:
            start.runs.replace = replace  # type: ignore[method-assign]
        self.assertTrue(wrote, answer)
        self.assertNotEqual(answer.get("error"), "manifest_failed", answer)
        _left_to_the_next_request(self, start, its_daemon)

    def test_a_failed_close_still_cleans_the_lease_that_ended_without_waiting_for_itself(self) -> None:
        """Control: a close aborts its reservation after its lock is let go, in the handler of the try whose body
        took the lock, so the cleanup that the abort begins takes that lock as before. A foreground and an adoption
        abort the same way."""
        start, its_daemon = self.a_run()
        get = start.runs.get
        failed: list[object] = []

        def fails(run_id: object) -> object:
            # Inside the lock of the close the lease ends, and the manifest cannot be read.
            if failed or not start.lifecycle._operation_lock._is_owned():  # type: ignore[attr-defined]
                return get(run_id)
            failed.append(run_id)
            start.passes(SESSION_TTL_S + 1.0)
            raise OSError("disk")

        start.runs.get = fails  # type: ignore[method-assign]
        try:
            answer = start.lifecycle.close_run(IDENTITY_A, start.token, RUN_ID)
        finally:
            start.runs.get = get  # type: ignore[method-assign]
        self.assertEqual(failed, [RUN_ID])
        self.assertEqual(answer.get("error"), "close_failed", answer)
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])
        self.assertNotIn("cleanup_timeout", answer.get("cleanup_degraded", []), answer)


class WhatTheLifecycleDoesThroughTheBridgeOverAnEndedLease(unittest.TestCase):
    """The lifecycle also reaches the coordinator through the state of the bridge, with its own lock taken: what it
    takes away from the bridge gives up the commands queued there, and each one is closed with the coordinator
    (found in review)."""

    def a_lease_that_ended_with_a_command_for_its_run(self) -> tuple[Start, Daemon, loopback.ServerState, int]:
        start = Start(self)
        its_daemon = Daemon(self, start, 2.0)
        start.claims()
        self.assertEqual(start.starts().get("state"), "RUNNING")
        state, command_id = _the_bridge(self, start, its_daemon)
        start.passes(SESSION_TTL_S + 1.0)
        return start, its_daemon, state, command_id

    def given_up(self, start: Start, its_daemon: Daemon, state: loopback.ServerState, command_id: int) -> None:
        self.assertEqual(its_daemon.cleanups, [], "the call began a cleanup that needs the lock of the lifecycle")
        result = state.take_result(command_id) or {}
        self.assertNotIn("cleanup_degraded", result, result)
        # Closed all the same: nobody can deliver it for that lease any more.
        self.assertFalse(
            start.coordinator.claim_dispatch(IDENTITY_A.session_id, start.lease_id, command_id, TELEPORT[0])
        )
        _left_to_the_next_request(self, start, its_daemon)

    def test_what_the_lifecycle_takes_away_leaves_the_lease_to_the_next_request(self) -> None:
        takes_away: dict[str, Callable[[loopback.ServerState], object]] = {
            "a run": lambda state: state.retire_run(RUN_ID, "stopped"),
            "a role": lambda state: state.retire_role(RUN_ID, "server", "replace-role"),
            "the queues of a run, fenced": lambda state: state.fence_runs([RUN_ID]),
            "the queues of a run": lambda state: state.drain_pending_for_run(RUN_ID),
        }
        for name, call in takes_away.items():
            with self.subTest(name):
                start, its_daemon, state, command_id = self.a_lease_that_ended_with_a_command_for_its_run()
                call(state)
                self.given_up(start, its_daemon, state, command_id)

    def test_the_look_of_the_lifecycle_at_the_bridge_leaves_the_lease_to_the_next_request(self) -> None:
        """The daemon also gives the lifecycle a look at the bridge, which it takes with its lock to check a client
        before it replaces it. A look gives up the commands whose time is up."""
        start, its_daemon, state, command_id = self.a_lease_that_ended_with_a_command_for_its_run()
        start.lifecycle.bridge_probe = daemon._lifecycle_bridge_probe(state)
        # The row of the client, as the lifecycle reads it through that look.
        self.assertIsInstance(start.lifecycle._client_peer_row(), dict)
        self.given_up(start, its_daemon, state, command_id)

    def test_the_other_looks_at_the_bridge_end_the_lease_as_before(self) -> None:
        """The status that the MCP server reads is not taken with the lock of the lifecycle."""
        _start, its_daemon, state, _command_id = self.a_lease_that_ended_with_a_command_for_its_run()
        state.status_snapshot()
        self.assertEqual(its_daemon.cleanups, ["lease_expired"])

    def test_the_other_ways_to_give_up_a_command_end_the_lease_as_before(self) -> None:
        """The bridge also gives up a command when its client or its tool abandons it, when its time runs out, and
        when its session or the server goes away. None of them holds the lock of the lifecycle."""
        gives_up: dict[str, Callable[[Start, loopback.ServerState, int], object]] = {
            "its client abandons it": lambda start, state, command_id: state.request_abandon(
                identity_payload=IDENTITY_A.to_payload(),
                generation=state.daemon_generation,
                command_id=command_id,
                reason="cancelled",
                lease_token=start.token,
                lease_token_supplied=True,
            ),
            "its tool abandons it": lambda _start, state, command_id: state.abandon_command(command_id, "cancelled"),
            "its time runs out": lambda _start, state, _command_id: state.reap_expired_commands(),
            "its session goes away": lambda _start, state, _command_id: state.cancel_owner_pending(
                IDENTITY_A.session_id, "session_gone"
            ),
            "the server stops": lambda _start, state, _command_id: state.cancel_pending(),
        }
        for name, call in gives_up.items():
            with self.subTest(name):
                start, its_daemon, state, command_id = self.a_lease_that_ended_with_a_command_for_its_run()
                call(start, state, command_id)
                self.assertEqual(its_daemon.cleanups, ["lease_expired"])

    def test_a_bridge_without_a_status_gives_the_lifecycle_no_look(self) -> None:
        self.assertIsNone(daemon._lifecycle_bridge_probe(object()))


class WhatTheLifecycleAsksOverAnEndedLease(unittest.TestCase):
    """The lifecycle asks the coordinator with its own lock taken, and the cleanup of a lease needs that lock."""

    def setUp(self) -> None:
        self.a_lease_with_a_start()

    def a_lease_with_a_start(self, holds_s: float = 15.0) -> None:
        """A session has the lease, and the coordinator has let one start of it in. Once committed, the start
        holds the lease for holds_s, as the time limit of a command does."""
        self.clock = FakeClock()
        self.cleanup = CleanupSink()
        self.audit = _SlowNotes(self.clock)
        self.coordinator = SessionCoordinator(
            time_fn=self.clock,
            token_fn=SequentialIds("token"),
            id_fn=SequentialIds("id"),
            audit=self.audit,
            cleanup=self.cleanup,
        )
        self.a = _identity("a")
        _, self.lease = self.coordinator.acquire(self.a, "owner")
        decision = self.coordinator.authorize(self.a, self.lease["lease_token"], START, holds_s)
        self.authority = (decision.owner_session_id, decision.lease_id, decision.reservation_id)

    def noted(self) -> list[object]:
        return [event.get("event") for event in self.audit.events]

    def commits(self, command_id: int = -1) -> None:
        self.assertTrue(self.coordinator.commit_authorization(*self.authority, command_id, START, {}))

    def cleaned(self) -> list[str]:
        return [reason for _session, reason, _vehicle in self.cleanup.calls]

    def test_a_committed_start_is_good_while_its_lease_is(self) -> None:
        self.commits()
        session, lease_id, _reservation = self.authority
        good = self.coordinator.committed_active
        self.assertTrue(good(session, lease_id, -1, START))
        self.assertFalse(good(session, lease_id, -2, START))
        self.assertFalse(good(session, lease_id, -1, "lifecycle_stop"))
        self.assertFalse(good(session, "another-lease", -1, START))
        self.assertFalse(good("another-session", lease_id, -1, START))
        self.clock.advance(SESSION_TTL_S - 0.5)
        self.assertTrue(good(session, lease_id, -1, START))
        self.clock.advance(0.5)
        self.assertFalse(good(session, lease_id, -1, START))
        self.assertEqual(self.cleaned(), [], "asking ended the lease")

    def test_a_start_that_was_not_committed_is_not_good(self) -> None:
        session, lease_id, _reservation = self.authority
        self.assertFalse(self.coordinator.committed_active(session, lease_id, -1, START))

    @slow_test
    def test_a_committed_start_of_a_lease_that_is_being_released_is_not_good(self) -> None:
        end = threading.Event()
        _rests(self)
        self.addCleanup(end.set)
        self.coordinator._cleanup = lambda *_owner: CleanupDisposition(True, end, {})  # type: ignore[attr-defined]
        # The limit also bounds the first wait, for the thread that begins the cleanup: a second leaves it time.
        self.coordinator._cleanup_timeout_s = 1.0  # type: ignore[attr-defined]
        self.commits()
        self.assertEqual(self.coordinator.release(self.a, self.lease["lease_token"])[0], 202)
        self.assertEqual(self.coordinator.status(self.a)["self"]["state"], "releasing")
        session, lease_id, _reservation = self.authority
        self.assertFalse(self.coordinator.committed_active(session, lease_id, -1, START))

    def test_a_refusal_leaves_the_ended_lease_to_the_next_request(self) -> None:
        self.clock.advance(SESSION_TTL_S)
        self.assertFalse(self.coordinator.reservation_active(*self.authority, START, expire=False))
        refused = self.coordinator.reject_reservation(*self.authority, "active_run_exists", expire=False)
        self.assertEqual((refused.allowed, refused.error, refused.http_status), (False, "active_run_exists", 409))
        self.assertEqual(refused.cleanup_degraded, ())
        self.assertEqual(self.cleaned(), [], "the refusal ended the lease")
        # The reservation of that start is gone with the refusal.
        self.assertFalse(self.coordinator.commit_authorization(*self.authority, -1, START, {}))
        self.assertEqual(self.coordinator.expire_due(), ())
        self.assertEqual(self.cleaned(), ["lease_expired"])

    def test_the_end_of_a_command_leaves_the_ended_lease_to_the_next_request(self) -> None:
        self.commits()
        self.clock.advance(SESSION_TTL_S)
        session, lease_id, _reservation = self.authority
        self.coordinator.finish_operation_exact(session, lease_id, -1, expire=False)
        self.assertEqual(self.cleaned(), [], "the end of the command ended the lease")
        # The command is closed all the same: nobody can deliver it for that lease any more.
        self.assertFalse(self.coordinator.claim_dispatch(session, lease_id, -1, START))
        self.assertEqual(self.coordinator.expire_due(), ())
        self.assertEqual(self.cleaned(), ["lease_expired"])

    def test_an_abort_leaves_the_ended_lease_to_the_next_request(self) -> None:
        self.clock.advance(SESSION_TTL_S)
        self.assertEqual(self.coordinator.abort_reservation(*self.authority, "manifest_failed", expire=False), ())
        self.assertEqual(self.cleaned(), [], "the abort ended the lease")
        # The reservation of that operation is gone with the abort, which writes that down.
        self.assertIn("session_rejected", self.noted())
        self.assertFalse(self.coordinator.commit_authorization(*self.authority, -1, START, {}))
        self.assertEqual(self.coordinator.expire_due(), ())
        self.assertEqual(self.cleaned(), ["lease_expired"])

    def test_the_note_of_a_reaped_run_leaves_the_ended_lease_to_the_next_request(self) -> None:
        self.clock.advance(SESSION_TTL_S)
        before = self.coordinator.durable_revision()
        self.coordinator.note_run_reaped(self.a.session_id, expire=False)
        self.assertEqual(self.cleaned(), [], "the note of a reaped run ended the lease")
        # It still wakes whoever waits.
        self.assertGreater(self.coordinator.durable_revision(), before)
        self.assertIn("run_reaped_wake", self.noted())
        self.assertEqual(self.coordinator.expire_due(), ())
        self.assertEqual(self.cleaned(), ["lease_expired"])

    def test_whoever_does_not_say_so_ends_the_lease_as_before(self) -> None:
        """The callers on the side of the bridge do not say so, nor do the aborts of a failed close, foreground or
        adoption, made after the lock of the lifecycle is let go. They keep what they had: the lease ends first."""
        calls: dict[str, Callable[[], object]] = {
            "a refusal": lambda: self.coordinator.reject_reservation(*self.authority, "active_run_exists"),
            "the end of a command": lambda: self.coordinator.finish_operation_exact(*self.authority[:2], -1),
            "a question": lambda: self.coordinator.reservation_active(*self.authority, START),
            "an abort": lambda: self.coordinator.abort_reservation(*self.authority, "close_failed"),
            "the note of a reaped run": lambda: self.coordinator.note_run_reaped(self.a.session_id),
        }
        for name, call in calls.items():
            with self.subTest(name):
                self.a_lease_with_a_start()
                self.clock.advance(SESSION_TTL_S)
                call()
                self.assertEqual(self.cleaned(), ["lease_expired"])
                # The lease was gone before the call looked for its reservation: there was nothing to refuse.
                self.assertNotIn("session_rejected", self.noted())

    def test_a_lease_that_ended_is_cleaned_as_it_was_before_its_command_is_closed(self) -> None:
        """The same order for the end of a command: its cleanup still knows about the vehicle that the command
        let go."""
        token = self.lease["lease_token"]
        for command_id, command, args in ((-2, "vehicle_trace", {"mode": "start"}), (-3, "vehicle_release", {})):
            decision = self.coordinator.authorize(self.a, token, command, 15.0)
            reserved = (decision.owner_session_id, decision.lease_id, decision.reservation_id)
            self.assertTrue(self.coordinator.commit_authorization(*reserved, command_id, command, args))
        self.clock.advance(SESSION_TTL_S)
        session, lease_id, _reservation = self.authority
        self.coordinator.finish_operation_exact(session, lease_id, -3, command_succeeded=True)
        self.assertEqual(self.cleanup.calls, [(session, "lease_expired", True)])

    def test_a_lease_that_ends_while_its_refusal_is_written_down(self) -> None:
        """The note of a refusal is a write to disk, and it can take what the lease had left."""
        for says, cleaned in ((False, []), (True, ["lease_expired"])):
            with self.subTest(expire=says):
                self.a_lease_with_a_start()
                self.audit.takes["session_rejected"] = 2.0
                self.clock.advance(SESSION_TTL_S - 1.0)
                refused = self.coordinator.reject_reservation(*self.authority, "active_run_exists", expire=says)
                self.assertEqual((refused.error, refused.http_status), ("active_run_exists", 409))
                self.assertIn("session_rejected", self.noted())
                self.assertEqual(self.cleaned(), cleaned)

    def test_a_lease_that_ends_while_its_abort_is_written_down(self) -> None:
        """The same for the note of an abort."""
        for says, cleaned in ((False, []), (True, ["lease_expired"])):
            with self.subTest(expire=says):
                self.a_lease_with_a_start()
                self.audit.takes["session_rejected"] = 2.0
                self.clock.advance(SESSION_TTL_S - 1.0)
                self.coordinator.abort_reservation(*self.authority, "manifest_failed", expire=says)
                self.assertIn("session_rejected", self.noted())
                self.assertEqual(self.cleaned(), cleaned)

    def test_a_lease_that_only_its_command_held(self) -> None:
        """A command can hold its lease for longer than the lease lasts. The lease ends when that command does."""
        for says, cleaned in ((False, []), (True, ["lease_expired"])):
            with self.subTest(expire=says):
                self.a_lease_with_a_start(holds_s=SESSION_TTL_S + 60.0)
                self.commits()
                self.clock.advance(SESSION_TTL_S + 30.0)
                session, lease_id, _reservation = self.authority
                self.assertTrue(self.coordinator.committed_active(session, lease_id, -1, START))
                self.coordinator.finish_operation_exact(session, lease_id, -1, expire=says)
                self.assertEqual(self.cleaned(), cleaned)
                self.assertFalse(self.coordinator.committed_active(session, lease_id, -1, START))

    def test_a_refusal_still_takes_the_tickets_that_ended_out_of_the_queue(self) -> None:
        other = _identity("b")
        status, queued = self.coordinator.acquire(other, "next")
        self.assertEqual(status, 202, queued)
        self.clock.advance(SESSION_TTL_S)
        self.coordinator.reject_reservation(*self.authority, "active_run_exists", expire=False)
        self.assertEqual(self.cleaned(), [])
        self.assertEqual(self.coordinator.queued_session_ids(), ())


def _methods(module: object, name: str) -> dict[str, ast.FunctionDef]:
    """The methods of a class, read from the source of its module."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))  # type: ignore[attr-defined]
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == name:
            return {item.name: item for item in node.body if isinstance(item, ast.FunctionDef)}
    raise AssertionError(f"no class {name}")


def _on(node: ast.expr, attr: str, aliases: set[str]) -> bool:
    """node is self.<attr>, or a local name bound to it."""
    if isinstance(node, ast.Name):
        return node.id in aliases
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )


def _aliases(function: ast.FunctionDef, attr: str) -> set[str]:
    """The local names that a function binds to self.<attr>."""
    return {
        target.id
        for node in ast.walk(function)
        if isinstance(node, ast.Assign) and _on(node.value, attr, set())
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _expire_off(call: ast.Call, off: bool) -> bool:
    """The call says expire=False, or passes on an expire that is off."""
    for keyword in call.keywords:
        if keyword.arg == "expire":
            if isinstance(keyword.value, ast.Constant):
                return keyword.value.value is False
            return off and isinstance(keyword.value, ast.Name) and keyword.value.id == "expire"
    return False


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    """Each node of a tree, and the node that holds it."""
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _function_of(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    """The name of the function that node is in."""
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef):
            return node.name
    return ""


def _in_the_lock(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """node is in the body of a `with self._operation_lock:` of its own function. A node in a handler of a try whose
    body takes the lock is not: the with has let the lock go when the handler runs."""
    child = node
    while child in parents and not isinstance(child, ast.FunctionDef):
        parent = parents[child]
        if (
            isinstance(parent, ast.With)
            and child in parent.body
            and any(_on(item.context_expr, "_operation_lock", set()) for item in parent.items)
        ):
            return True
        child = parent
    return False


class TheCallsOfTheLifecycle(unittest.TestCase):
    # The aborts of a failed close, foreground and adoption still end a lease that has ended. Each is made in a
    # handler of the try whose body took the lock of the lifecycle, so that lock has been let go when it is made.
    AFTER_THE_LOCK = frozenset(
        {("abort_reservation", "close_run"), ("abort_reservation", "foreground_run"), ("abort_reservation", "adopt_run")}
    )

    @slow_test
    def test_none_of_them_ends_a_lease(self) -> None:
        """Each of these calls is made with the lock of the lifecycle taken, or can be. The call that renews
        the lease (authorize) is not one of them: it has to end a lease to refuse it, and it is made before the
        lock is taken. Nor are the aborts made after the lock is let go (the next test)."""
        ending = {
            "reject_reservation",
            "finish_operation_exact",
            "reservation_active",
            "abort_reservation",
            "note_run_reaped",
        }
        tree = ast.parse(Path(process_lifecycle.__file__).read_text(encoding="utf-8"))
        parents = _parents(tree)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ending
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "coordinator"
        ]
        self.assertEqual({call.func.attr for call in calls}, ending)  # type: ignore[attr-defined]
        held = [
            call
            for call in calls
            if (call.func.attr, _function_of(call, parents)) not in self.AFTER_THE_LOCK  # type: ignore[attr-defined]
        ]
        left_to_others = [
            call.lineno
            for call in held
            if any(
                keyword.arg == "expire" and isinstance(keyword.value, ast.Constant) and keyword.value.value is False
                for keyword in call.keywords
            )
        ]
        self.assertEqual(left_to_others, [call.lineno for call in held])

    @slow_test
    def test_the_aborts_that_end_a_lease_are_made_after_the_lock_is_let_go(self) -> None:
        """Each of them is out of the body of every `with self._operation_lock:` of its function, and the lifecycle
        does not call that function with the lock taken. The lock is an RLock: a caller that holds it would hold it
        for the abort too. Calls from other modules are not followed."""
        tree = ast.parse(Path(process_lifecycle.__file__).read_text(encoding="utf-8"))
        parents = _parents(tree)
        for method, function in sorted(self.AFTER_THE_LOCK):
            with self.subTest(function):
                made = [
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == method
                    and _function_of(node, parents) == function
                ]
                self.assertEqual(len(made), 1, [call.lineno for call in made])
                self.assertFalse(_in_the_lock(made[0], parents), made[0].lineno)
                called_with_the_lock = [
                    node.lineno
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == function
                    and (_in_the_lock(node, parents) or _function_of(node, parents).endswith("_locked"))
                ]
                self.assertEqual(called_with_the_lock, [])

    @slow_test
    def test_nor_do_its_calls_through_the_state_of_the_bridge(self) -> None:
        """The lifecycle holds the state of the bridge as its bindings, and the daemon gives it a look at that state
        (bridge_probe). From each method that the lifecycle calls there, every call to the coordinator that can end
        a lease gets expire=False, passed down from method to method. The calls of the bridge into other modules
        are not followed."""
        coordinator = _methods(session_coordination, "SessionCoordinator")
        # The methods of the coordinator whose body gets to the release of a lease through other methods of it.
        ends = {"_expire_due", "_release_active_locked"}
        while True:
            more = {
                name
                for name, function in coordinator.items()
                if name not in ends
                and any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and _on(node.func, node.func.attr, set())
                    and node.func.attr in ends
                    for node in ast.walk(function)
                )
            }
            if not more:
                break
            ends |= more

        def says_expire(name: str) -> bool:
            arguments = coordinator[name].args
            return "expire" in [argument.arg for argument in (*arguments.args, *arguments.kwonlyargs)]

        # What the lifecycle calls on the state of the bridge, and whether expire is off from there.
        entries: set[tuple[str, bool]] = set()
        for function in _methods(process_lifecycle, "ProcessLifecycle").values():
            bound = _aliases(function, "bindings")
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and _on(node.func.value, "bindings", bound):
                    entries.add((node.func.attr, False))
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id in {"getattr", "hasattr"}
                    and len(node.args) >= 2
                    and _on(node.args[0], "bindings", bound)
                    and isinstance(node.args[1], ast.Constant)
                ):
                    entries.add((str(node.args[1].value), False))
        wiring = ast.parse(Path(daemon.__file__).read_text(encoding="utf-8"))
        probes = [
            ast.unparse(keyword.value)
            for node in ast.walk(wiring)
            if isinstance(node, ast.Call)
            for keyword in node.keywords
            if keyword.arg == "bridge_probe"
        ]
        looks = [
            node
            for node in ast.walk(wiring)
            if isinstance(node, ast.FunctionDef) and node.name == "_lifecycle_bridge_probe"
        ]
        look_is_off = bool(looks) and any(
            isinstance(node, ast.Call) and _expire_off(node, False) for node in ast.walk(looks[0])
        )
        entries.add(("status_snapshot", probes == ["_lifecycle_bridge_probe(state)"] and look_is_off))

        state = _methods(loopback, "ServerState")
        loud: set[str] = set()
        quiet: set[str] = set()
        queue = [entry for entry in entries if entry[0] in state]
        seen = set(queue)
        while queue:
            name, off = queue.pop()
            function = state[name]
            coordination = _aliases(function, "coordination")
            for node in ast.walk(function):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                called, target = node.func.attr, node.func.value
                passes_off = _expire_off(node, off)
                if isinstance(target, ast.Name) and target.id == "self" and called in state:
                    if (called, passes_off) not in seen:
                        seen.add((called, passes_off))
                        queue.append((called, passes_off))
                elif _on(target, "coordination", coordination) and called in ends:
                    site = f"loopback.py:{node.lineno} {called}"
                    (quiet if passes_off and says_expire(called) else loud).add(site)
        self.assertEqual(sorted(loud), [], "a call of the lifecycle through the bridge can end a lease")
        # Not an empty walk: the calls that close a command are among the ones that it found.
        self.assertTrue(
            {"discard_committed", "finish_operation_exact"} <= {site.split()[-1] for site in quiet}, sorted(quiet)
        )


if __name__ == "__main__":
    unittest.main()
