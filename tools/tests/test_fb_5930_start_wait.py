"""A server start that takes longer than the launcher gives a lifecycle child does not cancel itself.

fb-20261205-235636-5930. Each lifecycle command of the worker runs in a child of the sealed native launcher, which ends
that child after 20 s (launcher.cpp, child_deadline) and answers broker_child_failed for it. The daemon goes on with
the start: it holds its operation lock for the whole start of a server. The worker asked once more and, when that answer
was broker_child_failed too, gave up: worker_failed, and its cleanup stopped the run, which cancelled the start the
daemon was still making. The host then put the daemon's last_start_error, launch_cancelled, in place of worker_failed.

The worker now reads the status, which never waits for that lock, until the daemon shows the run RUNNING. A start asked
while the first goes on waits in the daemon for the lock and, once its turn comes, holds it ahead of the ack of the
launch (round 1 of the review of #517). So does a direct start asked once the status shows the run RUNNING, as the daemon
shows it RUNNING before the first start lets the lock go (round 2). For a direct start the worker takes that row of the
status for its answer: it is what the daemon answers a direct start of a launch it made RUNNING. A commit it asks for once
more, as the daemon answers the commit of a run it made RUNNING without the lock, with what is left of the reservation.
The first start can then still hold the lock, which is one for all the runs of the daemon, and the ack waits for it
there with no bound, past the 15 s that the lifecycle CLI gives it (round 3). An ack with no answer goes on waiting
there, authorized for as long as the lease lives, and acks the launch once it gets the lock; an ack asked again would
wait the same way and run after the worker has moved on (the review of round 3). So the worker asks for no other ack:
while the status shows the launch RUNNING, it reads the status until it shows the launch acknowledged, within the time
it gives the start (round 4).

Fake: the broker, as a daemon that ends the start of the server once its status has been read a number of times. Until
then each start of the server gets no answer (broker_child_failed) and the status shows the run of that start in
progress.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from dayz_mcp import (
    dayz_test_readiness,
    dayz_test_request,
    dayz_test_tool,
    dayz_test_worker,
    native_broker_protocol,
)
from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _Broker, _raw, run_worker
from tests._tiers import slow_test

RUN_ID = "12345678-1234-4234-8234-1234567890ab"
OPERATION_ID = "87654321-4321-4321-8321-ba0987654321"
OTHER_RUN_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
# The fake answers no more starts or reads of the status than these: a worker that does not stop asking fails here.
MOST_STARTS = 50
MOST_READS = 2000
MOST_ACKS = 50
# The row the status shows for the run while the daemon makes it: a direct start, and a commit.
STARTING = {"state": "STARTING", "starting_phase": None}
SPAWNING = {"state": "STARTING", "starting_phase": "spawning"}
# What is left of the reservation when the daemon answers a commit of a run it already made RUNNING: it answers that
# commit without its operation lock (process_lifecycle.py, _observe_start_phase).
REMAINING_S = 37.0


class _SlowStartBroker(_Broker):
    """A daemon that ends the start of the server when its status has been read `reads` times (None: never).

    Until then each start of the server gets no answer, and the status shows the run of that start with the fields of
    `shown` (None: no row for it; `status_lost`: the status itself unanswered). The read that ends it already shows
    the run RUNNING, with the process of the server. From then on a start of the server answers RUNNING: a commit with
    what is left of its reservation, as the daemon answers it without the lock; a direct start without it, as the
    daemon answers the retry of a launch under the lock. The first `lost_after_running` of those starts get no answer
    either: the daemon held each of them before its start until the launcher ended its child.

    `queued` counts the starts of the server that are still in the daemon when their child has ended: those asked while
    the daemon made the first one, and the direct ones among the `lost_after_running`. Each of them waits in the
    daemon for the operation lock and holds it, once its turn comes, while the ack needs it. With `ack_room`, an ack
    behind more of them than that gets no answer either.

    The first start still holds the operation lock for `held_reads` reads of the status after the one that showed the
    run RUNNING (None: for good). An ack asked meanwhile gets no answer and goes on waiting for that lock in the daemon
    (`pending_acks`) with its authorization, which the daemon keeps for as long as the lease lives: the 15 s that
    _authorize asks for only keep the lease alive that long (session_coordination.py, pinned_until), and neither
    reservation_active nor commit_authorization looks at them. At the read that ends the hold, the first start lets the
    lock go, and each ack that waited runs in turn, as ack_run does: the first acks the launch, which the status then
    shows (`launch_acknowledged`), and each one after it (`late_acks`) takes the lock again after the worker has moved
    on. A start of the client gets no answer while there are late acks: one of them held the lock past the child of
    that start (P1-1 of the review of round 3). With `let_go_at_stop`, the first start lets the lock go just before a
    stop of the run reaches the daemon, so the acks that waited run first: the stop is then the stop of an acknowledged
    run, which registers no cancel of the launch and waits for the lock, and it gets no answer while there are late
    acks (P1-2 of the review of round 3). `stopped_running` counts the stops that stopped the run once the daemon had
    made it RUNNING.

    A read of the status before the first start of the server (a build reads its reservation) shows the row reserved
    and does not count.
    """

    def __init__(
        self,
        reads: int | None,
        *,
        shown: dict[str, object] | None = STARTING,
        each_s: float = 0.0,
        status_lost: bool = False,
        others: tuple[dict[str, object], ...] = (),
        ack_room: int | None = None,
        lost_after_running: int = 0,
        held_reads: int | None = 0,
        let_go_at_stop: bool = False,
    ) -> None:
        super().__init__()
        self.reads_left = reads
        self.shown = None if shown is None else dict(shown)
        # Rows of other runs, which the status lists before the one of this start.
        self.others = [dict(row) for row in others]
        self.each_s = each_s
        self.status_lost = status_lost
        self.ack_room = ack_room
        self.lost_after_running = lost_after_running
        self.held_left = held_reads
        self.let_go_at_stop = let_go_at_stop
        self.starts = 0
        self.reads = 0
        self.acks = 0
        self.queued = 0
        self.pending_acks = 0
        self.late_acks = 0
        self.acknowledged = False
        self.stopped_running = 0
        self.operation: str | None = None
        self.ended = False

    def _lock_held(self) -> bool:
        """Whether the first start still holds the operation lock after it made the run RUNNING."""
        return self.ended and (self.held_left is None or self.held_left > 0)

    def _let_the_lock_go(self) -> None:
        """The first start lets the operation lock go: each ack that waited for it runs in turn (ack_run)."""
        if self.pending_acks and self.ended:
            self.acknowledged = True
            self.late_acks = self.pending_acks - 1

    def _row(self) -> dict[str, object] | None:
        if self.ended:
            return {
                "run_id": self.current_run_id,
                "launch_operation_id": self.operation,
                "launch_acknowledged": self.acknowledged,
                "state": "RUNNING",
                "starting_phase": None,
                "processes": list(self.processes),
            }
        if self.shown is None:
            return None
        row: dict[str, object] = {
            "run_id": self.current_run_id,
            "launch_operation_id": self.operation,
            "launch_acknowledged": False,
            "processes": [],
        }
        row.update(self.shown)
        return row

    async def invoke(self, frame: bytes) -> dict[str, object]:
        request = native_broker_protocol.decode_request(frame)
        command = request.payload.get("command")
        if command == "stop" and self.ended:
            if self.let_go_at_stop and self._lock_held():
                # The first start lets the lock go just before this stop reaches the daemon: the acks that waited run first.
                self.held_left = 0
                self._let_the_lock_go()
            if self.late_acks:
                # The launch is acked, so this stop waits for the lock, and a late ack holds it past the child of the stop.
                self.requests.append(request)
                return {"ok": False, "error": "broker_child_failed"}
            self.stopped_running += 1
        if command == "status":
            self.requests.append(request)
            if self.starts == 0:
                # A build reads its reservation before the start of the server: the row is still reserved.
                return {
                    "runs": self.others
                    + [
                        {
                            "run_id": self.current_run_id,
                            "launch_operation_id": self.operation,
                            "state": "STARTING",
                            "starting_phase": "reserved",
                            "processes": [],
                        }
                    ]
                }
            self.reads += 1
            if self.reads > MOST_READS:
                raise AssertionError("the worker did not stop reading the status")
            was_running = self.ended
            if self.reads_left is not None and not self.ended:
                self.reads_left -= 1
                self.ended = self.reads_left <= 0
                if self.ended:
                    # The process that the first start of the server spawned.
                    self.processes.append({"pid": 100, "role": "server"})
            if was_running and self.held_left:
                self.held_left -= 1
                if self.held_left == 0:
                    self._let_the_lock_go()
            if self.status_lost:
                return {"ok": False, "error": "broker_child_failed"}
            row = self._row()
            return {"runs": self.others + ([] if row is None else [row])}
        if command == "ack":
            self.acks += 1
            if self.acks > MOST_ACKS:
                raise AssertionError("the worker did not stop asking for the ack")
            behind = self.ack_room is not None and self.queued > self.ack_room
            if behind or self._lock_held():
                # It waits in the daemon for the operation lock past its time, and stays there.
                self.pending_acks += 1
                self.requests.append(request)
                return {"ok": False, "error": "broker_child_failed"}
            self.acknowledged = True
        if command == "start":
            body = json.loads(request.stdin)
            spawn = body.get("spawn_request")
            phase = body.get("start_phase")
            if phase == "reserve":
                self.operation = request.payload["launch_operation_id"]
            if (spawn if isinstance(spawn, dict) else body).get("role") == "client" and self.late_acks:
                # An ack that ran after the launch was acked took the lock ahead of this start, past its child.
                self.requests.append(request)
                return {"ok": False, "error": "broker_child_failed"}
            if (spawn if isinstance(spawn, dict) else body).get("role") == "server" and phase in (None, "commit"):
                self.starts += 1
                if self.starts > MOST_STARTS:
                    raise AssertionError("the worker did not stop asking for the start")
                self.current_run_id = request.payload["run_id"]
                self.operation = request.payload["launch_operation_id"]
                self.requests.append(request)
                if not self.ended:
                    if self.starts > 1:
                        self.queued += 1
                    if self.each_s:
                        await asyncio.sleep(self.each_s)
                    return {"ok": False, "error": "broker_child_failed"}
                if self.lost_after_running:
                    self.lost_after_running -= 1
                    if phase is None:
                        self.queued += 1
                    return {"ok": False, "error": "broker_child_failed"}
                if phase == "commit":
                    return {
                        "ok": True,
                        "run_id": self.current_run_id,
                        "state": "RUNNING",
                        "starting_remaining_s": REMAINING_S,
                    }
                return {"ok": True, "run_id": self.current_run_id, "state": "RUNNING"}
        return await super().invoke(frame)


def _commands(broker: _Broker) -> list[object]:
    return [item.payload.get("command") for item in broker.requests]


def _lifecycle(broker: _Broker) -> list[tuple[object, object, object]]:
    """Each lifecycle command with the role and the phase of a start."""
    steps = []
    for item in broker.requests:
        if item.kind is not native_broker_protocol.BrokerKind.LIFECYCLE_CLI:
            continue
        role = phase = None
        if item.payload.get("command") == "start":
            body = json.loads(item.stdin)
            spawn = body.get("spawn_request")
            role = (spawn if isinstance(spawn, dict) else body).get("role")
            phase = body.get("start_phase")
        steps.append((item.payload.get("command"), role, phase))
    return steps


def _outcome(broker: _Broker, **changes: object) -> tuple[object, list[object]]:
    """Run the worker on a server start: its exit code, or the code it failed with, and its lifecycle commands."""
    try:
        result = run_worker(_raw(**changes), broker)
    except dayz_test_worker.DayzTestWorkerError as error:
        return error.code, _commands(broker)
    return result.exit_code, _commands(broker)


class _WorkerClock:
    """The seconds of the worker. They pass only in the pauses it asks for, so a busy machine adds none."""

    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


# Seven ids: the two of the server's launch first, as the worker takes them.
_IDS = (
    RUN_ID,
    OPERATION_ID,
    "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
    "ffffffff-ffff-4fff-8fff-ffffffffffff",
)


class AServerStartThatTakesLongerThanALauncherChild(unittest.TestCase):
    def setUp(self) -> None:
        # The worker reads the status at once again: the waits of these tests are in reads, not in seconds.
        self.enterContext(mock.patch.object(dayz_test_worker, "START_STATUS_POLL_S", 0.0, create=True))

    def _build_and_run(self, broker: _Broker, **changes: object) -> tuple[dayz_test_worker.WorkerResult, list[int]]:
        """Run the worker with a build, which reserves the launch and then commits it; return the readiness waits."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = Path(temporary.name).resolve() / POLICY.mod
        source.mkdir()
        policy = dataclasses.replace(POLICY, default_source=str(source))
        parsed = dayz_test_request.parse_dayz_test_request(
            _raw(version=4, build=True, pack_only=True, **changes), policies=(policy,)
        )
        waits: list[int] = []
        ids = iter(_IDS)

        async def ready(_run_id: str, _port: int, timeout: int) -> dayz_test_readiness.ReadinessResult:
            waits.append(timeout)
            return dayz_test_readiness.ReadinessResult(ready=True, error_code=None)

        result = asyncio.run(
            dayz_test_worker.execute_dayz_test_worker(
                parsed.canonical_bytes,
                request_sha256=parsed.sha256,
                request_policies=(policy,),
                runtime_policy=RUNTIME,
                broker=broker,
                id_fn=lambda: next(ids),
                readiness_probe=ready,
                has_binarizable_assets=lambda _source: False,
            )
        )
        return result, waits

    def _build_outcome(self, broker: _Broker, **changes: object) -> tuple[object, list[tuple[object, object, object]]]:
        """Run the worker with a build: its exit code, or the code it failed with, and its lifecycle commands."""
        try:
            result, _waits = self._build_and_run(broker, **changes)
        except dayz_test_worker.DayzTestWorkerError as error:
            return error.code, _lifecycle(broker)
        return result.exit_code, _lifecycle(broker)

    def test_reads_the_status_until_the_run_is_running_and_takes_that_for_its_answer(self) -> None:
        broker = _SlowStartBroker(3)

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(
            _commands(broker),
            ["start", "start", "status", "status", "status", "ack"],
        )
        starts = [item for item in broker.requests if item.payload.get("command") == "start"]
        # The same start each time: the same run, the same operation, the same request.
        self.assertEqual({item.payload["run_id"] for item in starts}, {RUN_ID})
        self.assertEqual({item.payload["launch_operation_id"] for item in starts}, {OPERATION_ID})
        self.assertEqual(len({item.stdin for item in starts}), 1)
        # Only the start that main already asked again waited in the daemon behind the first.
        self.assertEqual(broker.queued, 1)
        self.assertNotIn("stop", _commands(broker))

    def test_leaves_the_ack_no_starts_to_wait_behind(self) -> None:
        # The 15 s of the ack (app_main.py) cover the one start that main asks again, not more.
        broker = _SlowStartBroker(4, ack_room=1)

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(_commands(broker)[-1], "ack")
        self.assertNotIn("stop", _commands(broker))

    def test_asks_for_no_direct_start_once_running_that_would_wait_for_the_lock_ahead_of_the_ack(self) -> None:
        # Round 2 of the review of #517. A direct start asked once the status shows the run RUNNING waits in the daemon
        # for the operation lock like any start (process_lifecycle.py, _start_run_reserved_holding), and the daemon
        # shows the run RUNNING before the first start lets that lock go. Held up in the daemon until the launcher
        # ended its child, that start got no answer: the worker read RUNNING again, asked once more and got its
        # answer, and the start held up took the lock for the audit of its retry while the ack waited. The ack got no
        # answer in its 15 s (app_main.py), and the stop of the cleanup cancelled the server the daemon had made RUNNING.
        broker = _SlowStartBroker(3, ack_room=1, lost_after_running=1)

        self.assertEqual(_outcome(broker), (0, ["start", "start", "status", "status", "status", "ack"]))
        self.assertEqual(broker.queued, 1)
        self.assertEqual(broker.stopped_running, 0)

    def test_reads_the_status_until_the_daemon_acks_the_launch_and_asks_for_no_other_ack(self) -> None:
        # Round 3. The daemon shows the run RUNNING (process_lifecycle.py, _start_run_reserved_holding) before the first
        # start lets the operation lock go, and the ack waits for that lock with no bound (ack_run) while the lifecycle
        # CLI gives it 15 s (app_main.py). The first start held the lock 15 s more: the ack got no answer, and the stop
        # of the cleanup cancelled the server the daemon had made RUNNING. Round 4: that ack goes on waiting in the
        # daemon and acks the launch once it gets the lock; an ack asked again would wait there the same way.
        broker = _SlowStartBroker(3, held_reads=2)

        self.assertEqual(
            _outcome(broker),
            (0, ["start", "start", "status", "status", "status", "ack", "status", "status"]),
        )
        self.assertEqual((broker.acks, broker.late_acks), (1, 0))
        self.assertEqual(broker.stopped_running, 0)

    def test_in_mode_all_leaves_no_ack_to_take_the_lock_ahead_of_the_start_of_the_client(self) -> None:
        # P1-1 of the review of round 3. An ack asked again waited in the daemon like the first and, once the first
        # start let the lock go, ran after the one that acked the launch, ahead of the start of the client.
        broker = _SlowStartBroker(3, held_reads=2)

        code, _commands_seen = _outcome(broker, mode="all")

        self.assertEqual(
            (code, _lifecycle(broker)[5:]),
            (
                0,
                [
                    ("ack", None, None),
                    ("status", None, None),
                    ("status", None, None),
                    ("start", "client", None),
                ],
            ),
        )
        self.assertEqual((broker.acks, broker.late_acks), (1, 0))

    @slow_test
    def test_whose_ack_got_no_answer_and_whose_launch_is_no_longer_shown_running_fails_as_before(self) -> None:
        # A stop ended the run while the ack waited in the daemon, or the status lost the launch. The worker asks for
        # no other ack, and the code is its own only while the status shows the launch RUNNING, also past the time it
        # gives the start: as on main, where an ack with no answer ended with worker_failed at once.
        cases = {
            "exited": dict(shown={"state": "EXITED", "starting_phase": None}),
            "exited once acknowledged": dict(
                shown={"state": "EXITED", "starting_phase": None, "launch_acknowledged": True}
            ),
            "idle and acknowledged, its owner released": dict(
                shown={"state": "RUNNING_IDLE", "starting_phase": None, "launch_acknowledged": True}
            ),
            "no row": dict(shown=None),
            "the status unanswered": dict(status_lost=True),
            "acknowledged, of another operation": dict(
                shown={
                    "state": "RUNNING",
                    "starting_phase": None,
                    "launch_operation_id": "c" * 8,
                    "launch_acknowledged": True,
                }
            ),
        }
        for name, change in cases.items():
            with self.subTest(name):
                broker = _SlowStartBroker(1, held_reads=None)
                original = broker.invoke

                async def invoke(
                    frame: bytes,
                    broker: _SlowStartBroker = broker,
                    original: object = original,
                    change: dict[str, object] = change,
                ) -> dict[str, object]:
                    request = native_broker_protocol.decode_request(frame)
                    answer = await original(frame)  # type: ignore[operator]
                    if request.payload.get("command") == "ack":
                        await asyncio.sleep(0.3)
                        broker.reads_left = None
                        broker.ended = False
                        for key, value in change.items():
                            setattr(broker, key, value)
                    return answer

                broker.invoke = invoke  # type: ignore[method-assign]

                with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", 0.2, create=True):
                    code, _commands_seen = _outcome(broker)

                self.assertEqual(code, "worker_failed")
                self.assertEqual(broker.acks, 1)
                stops = [item.payload.get("run_id") for item in broker.requests if item.payload.get("command") == "stop"]
                self.assertEqual(stops, [RUN_ID])

    def test_whose_ack_the_daemon_answers_ends_on_that_answer_without_reading_the_status(self) -> None:
        # Only an ack with no answer waits in the daemon: an answer of the daemon ends the start as before, and a
        # launch that a stop of the same session cancelled ends with launch_cancelled (process_lifecycle.py, ack_run).
        for error, code in (("launch_cancelled", "launch_cancelled"), ("lease_invalid", "worker_failed")):
            with self.subTest(error):
                broker = _SlowStartBroker(3)
                original = broker.invoke

                async def invoke(
                    frame: bytes, broker: _SlowStartBroker = broker, original: object = original, error: str = error
                ) -> dict[str, object]:
                    request = native_broker_protocol.decode_request(frame)
                    if request.payload.get("command") == "ack":
                        broker.acks += 1
                        broker.requests.append(request)
                        return {"ok": False, "error": error, "status": 409}
                    return await original(frame)  # type: ignore[operator]

                broker.invoke = invoke  # type: ignore[method-assign]

                seen_code, commands = _outcome(broker)

                self.assertEqual(seen_code, code)
                self.assertEqual(broker.acks, 1)
                self.assertEqual(commands[5:], ["ack", "stop"])

    def test_finds_its_run_among_the_others_of_the_status(self) -> None:
        others = (
            # Listed first, as it is no run of this launch: neither the first row nor any row in progress will do.
            {
                "run_id": OTHER_RUN_ID,
                "launch_operation_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
                "state": "EXITED",
                "starting_phase": None,
                "processes": [],
            },
            {
                "run_id": OTHER_RUN_ID,
                "launch_operation_id": OPERATION_ID,
                "state": "RUNNING",
                "starting_phase": None,
                "processes": [],
            },
        )
        broker = _SlowStartBroker(3, others=others)

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(
            _commands(broker),
            ["start", "start", "status", "status", "status", "ack"],
        )

    def test_whose_answer_was_lost_after_it_ended_takes_it_from_the_status(self) -> None:
        # The daemon ended the start in the window of the second child, and the launcher ended that child before the
        # answer reached it: the first status shows the run RUNNING.
        broker = _SlowStartBroker(1)

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(_commands(broker), ["start", "start", "status", "ack"])

    def test_in_mode_all_gets_its_answer_and_starts_the_client(self) -> None:
        broker = _SlowStartBroker(3)

        result = run_worker(_raw(mode="all"), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(
            _lifecycle(broker),
            [
                ("start", "server", None),
                ("start", "server", None),
                ("status", None, None),
                ("status", None, None),
                ("status", None, None),
                ("ack", None, None),
                ("start", "client", None),
            ],
        )
        self.assertEqual(broker.queued, 1)

    def test_with_a_build_its_commit_waits_the_same_way(self) -> None:
        # The reservation is taken; the commit is the start that takes long, and the status shows it spawning.
        broker = _SlowStartBroker(3, shown=SPAWNING)

        result, waits = self._build_and_run(broker, mode="all", server_wait_s=120)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(
            _lifecycle(broker),
            [
                ("start", "server", "reserve"),
                # The build reads its reservation.
                ("status", None, None),
                ("start", "server", "commit"),
                ("start", "server", "commit"),
                ("status", None, None),
                ("status", None, None),
                ("status", None, None),
                ("start", "server", "commit"),
                ("ack", None, None),
                ("start", "client", None),
            ],
        )
        self.assertEqual(broker.queued, 1)
        # The readiness of the server waits what is left of the reservation, which the answer of the commit carries.
        self.assertEqual(waits, [int(REMAINING_S)])

    def test_with_a_build_reads_the_status_for_the_ack_after_its_commit(self) -> None:
        # The daemon answers the commit of a run it made RUNNING without the lock, which the first commit can still hold.
        broker = _SlowStartBroker(3, shown=SPAWNING, held_reads=1)

        result, waits = self._build_and_run(broker, mode="all", server_wait_s=120)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(
            _lifecycle(broker),
            [
                ("start", "server", "reserve"),
                ("status", None, None),
                ("start", "server", "commit"),
                ("start", "server", "commit"),
                ("status", None, None),
                ("status", None, None),
                ("status", None, None),
                ("start", "server", "commit"),
                ("ack", None, None),
                ("status", None, None),
                ("start", "client", None),
            ],
        )
        self.assertEqual((broker.acks, broker.late_acks, broker.stopped_running), (1, 0, 0))
        # The wait for the ack does not change what the readiness of the server waits: what is left of the reservation.
        self.assertEqual(waits, [int(REMAINING_S)])

    def test_with_a_build_whose_commit_asked_again_is_answered_running_reads_the_status_for_the_ack(self) -> None:
        # The daemon made the run RUNNING while the first commit still held the lock, and answered the commit that main
        # asks again without it: the worker read no status, and the ack waits for the lock all the same.
        broker = _SlowStartBroker(None, shown=SPAWNING, held_reads=1)
        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            request = native_broker_protocol.decode_request(frame)
            if request.payload.get("command") == "start" and broker.starts == 1 and not broker.ended:
                broker.ended = True
                broker.processes.append({"pid": 100, "role": "server"})
            return await original(frame)

        broker.invoke = invoke  # type: ignore[method-assign]

        self.assertEqual(
            self._build_outcome(broker),
            (
                0,
                [
                    ("start", "server", "reserve"),
                    ("status", None, None),
                    ("start", "server", "commit"),
                    ("start", "server", "commit"),
                    ("ack", None, None),
                    ("status", None, None),
                ],
            ),
        )
        self.assertEqual((broker.acks, broker.late_acks, broker.stopped_running), (1, 0, 0))

    @slow_test
    def test_that_never_answers_ends_with_the_code_of_the_worker_and_its_run_stopped(self) -> None:
        broker = _SlowStartBroker(None, each_s=0.05)

        began = time.monotonic()
        with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", 0.5, create=True):
            with mock.patch.object(dayz_test_worker, "START_STATUS_POLL_S", 0.05, create=True):
                with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
                    run_worker(_raw(), broker)
        waited = time.monotonic() - began

        error = raised.exception
        # The worker raises its code only in the wait, after a status that shows the launch in progress.
        self.assertEqual(error.code, "worker_start_timeout")
        # It waited its whole time, reading the status, and asked for no start while the daemon made the first.
        self.assertGreaterEqual(waited, 0.5)
        self.assertGreaterEqual(broker.reads, 2)
        # One read per pause: no more than 0.5 s of pauses of 0.05 s allow. Each read is a child of the launcher.
        self.assertLessEqual(broker.reads, 12)
        self.assertEqual(broker.starts, 2)
        stops = [item for item in broker.requests if item.payload.get("command") == "stop"]
        self.assertEqual([item.payload.get("run_id") for item in stops], [RUN_ID])
        self.assertFalse(error.cleanup_degraded)
        self.assertIsNone(error.run_id)
        self.assertEqual((error.attempt_run_id, error.launch_operation_id), (RUN_ID, OPERATION_ID))

    @slow_test
    def test_reads_the_status_for_the_ack_one_pause_apart_within_the_time_of_the_start(self) -> None:
        # An ack that never gets the lock. The worker reads the status one pause apart, asks for no other ack, and waits
        # no longer than it waits for the start: 235 s from the first start, the bound that the lifecycle CLI gives a
        # start (app_main.py). An acked row of another run is not the row of this launch.
        others = (
            {
                "run_id": OTHER_RUN_ID,
                "launch_operation_id": OPERATION_ID,
                "launch_acknowledged": True,
                "state": "RUNNING",
                "starting_phase": None,
                "processes": [],
            },
        )
        broker = _SlowStartBroker(5, held_reads=None, others=others)

        clock = _WorkerClock()
        with mock.patch.object(dayz_test_worker.asyncio, "get_running_loop", return_value=clock):
            with mock.patch.object(dayz_test_worker.asyncio, "sleep", clock.sleep):
                with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", 7.0, create=True):
                    with mock.patch.object(dayz_test_worker, "START_STATUS_POLL_S", 1.0, create=True):
                        code, commands = _outcome(broker)

        self.assertEqual(code, "worker_start_timeout")
        self.assertEqual(clock.now, 7.0)
        self.assertEqual((broker.acks, broker.pending_acks), (1, 1))
        # The start takes four pauses of the clock, the ack is asked at second 4, and the status is read at 4, 5, 6, 7.
        after_ack = commands[commands.index("ack") + 1 :]
        self.assertEqual(after_ack.count("status"), 4)
        stops = [item.payload.get("run_id") for item in broker.requests if item.payload.get("command") == "stop"]
        self.assertEqual(stops, [RUN_ID])
        self.assertEqual(commands[-1], "stop")

    @slow_test
    def test_at_its_bound_leaves_no_late_ack_to_hold_the_lock_ahead_of_its_stop(self) -> None:
        # P1-2 of the review of round 3. The first start holds the lock past the bound of the worker and lets it go just
        # before the stop of the cleanup reaches the daemon. The acks that waited run first: the first acks the launch,
        # so the stop is that of an acknowledged run and waits for the lock. A late ack behind it would hold the lock past
        # the child of the stop, and the release of the lease would leave the acknowledged server running, since it ends
        # only the launches that were never acknowledged. With one ack, the stop gets the lock after it and stops the run.
        broker = _SlowStartBroker(5, held_reads=None, let_go_at_stop=True)

        clock = _WorkerClock()
        with mock.patch.object(dayz_test_worker.asyncio, "get_running_loop", return_value=clock):
            with mock.patch.object(dayz_test_worker.asyncio, "sleep", clock.sleep):
                with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", 7.0, create=True):
                    with mock.patch.object(dayz_test_worker, "START_STATUS_POLL_S", 1.0, create=True):
                        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
                            run_worker(_raw(), broker)

        error = raised.exception
        self.assertEqual(error.code, "worker_start_timeout")
        self.assertEqual(clock.now, 7.0)
        self.assertEqual((broker.acks, broker.acknowledged, broker.late_acks), (1, True, 0))
        self.assertEqual(broker.stopped_running, 1)
        self.assertFalse(error.cleanup_degraded)

    def test_whose_run_the_status_does_not_show_in_progress_is_asked_for_twice_as_before(self) -> None:
        cases = {
            "no row": dict(shown=None),
            "the status unanswered": dict(status_lost=True),
            "exited": dict(shown={"state": "EXITED", "starting_phase": None}),
            "unreconciled": dict(shown={"state": "UNRECONCILED", "starting_phase": None}),
            "reserved, not yet taken by its commit": dict(shown={"state": "STARTING", "starting_phase": "reserved"}),
            "another operation": dict(
                shown={"state": "STARTING", "starting_phase": None, "launch_operation_id": "c" * 8}
            ),
        }
        # Also with no time left to wait: the code is the worker's only for a launch that the daemon shows begun.
        for wait_s in (None, 0.0):
            for name, options in cases.items():
                with self.subTest(name, wait_s=wait_s):
                    broker = _SlowStartBroker(None, **options)

                    with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
                        if wait_s is None:
                            run_worker(_raw(), broker)
                        else:
                            with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", wait_s, create=True):
                                run_worker(_raw(), broker)

                    self.assertEqual(raised.exception.code, "worker_failed")
                    self.assertEqual(broker.starts, 2)
                    self.assertEqual(broker.reads, 1)
                    self.assertIn("stop", _commands(broker))

    def test_with_a_build_stops_waiting_at_an_answer_of_the_daemon_to_its_commit(self) -> None:
        # Once the status shows the run RUNNING, only a commit is asked for again, and an answer of the daemon to it
        # ends the wait as any answer does.
        broker = _SlowStartBroker(1, shown=SPAWNING)
        refused = {"ok": False, "error": "lease_invalid", "status": 409}
        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            request = native_broker_protocol.decode_request(frame)
            if request.payload.get("command") == "start" and broker.ended and broker.starts == 2:
                broker.starts += 1
                broker.requests.append(request)
                return dict(refused)
            return await original(frame)

        broker.invoke = invoke  # type: ignore[method-assign]

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
            self._build_and_run(broker)

        self.assertEqual(raised.exception.code, "worker_failed")
        steps = _lifecycle(broker)
        self.assertEqual(
            steps[:6],
            [
                ("start", "server", "reserve"),
                ("status", None, None),
                ("start", "server", "commit"),
                ("start", "server", "commit"),
                ("status", None, None),
                ("start", "server", "commit"),
            ],
        )
        # Then only the cleanup, which stops the run.
        self.assertEqual({step[0] for step in steps[6:]}, {"stop"})
        stops = [item.payload.get("run_id") for item in broker.requests if item.payload.get("command") == "stop"]
        self.assertEqual(set(stops), {RUN_ID})


class TheHostWithTheCodeOfTheWorker(unittest.TestCase):
    def test_reads_a_terminal_that_ends_with_it(self) -> None:
        raw = json.dumps(
            {
                "attempt_run_id": RUN_ID,
                "cleanup_degraded": False,
                "error_code": "worker_start_timeout",
                "exit_code": 2,
                "launch_operation_id": OPERATION_ID,
                "ok": False,
                "run_id": None,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        terminal = dayz_test_tool.parse_worker_terminal(raw, b"", 2)

        self.assertEqual(terminal.error_code, "worker_start_timeout")
        self.assertEqual((terminal.attempt_run_id, terminal.launch_operation_id), (RUN_ID, OPERATION_ID))


if __name__ == "__main__":
    unittest.main()
