"""A server start that takes longer than the launcher gives a lifecycle child does not cancel itself.

fb-20261205-235636-5930. Each lifecycle command of the worker runs in a child of the sealed native launcher, which ends
that child after 20 s (launcher.cpp, child_deadline) and answers broker_child_failed for it. The daemon goes on with
the start: it holds its operation lock for the whole start of a server, so the same start asked again waits behind it
and gets the answer once it ends. The worker asked once more and, when that answer was broker_child_failed too, gave
up: worker_failed, and its cleanup stopped the run, which cancelled the start the daemon was still making. The host
then put the daemon's last_start_error, launch_cancelled, in place of worker_failed.

Fake: the broker. Its start of the server gets no answer (broker_child_failed) a number of times while its status
shows the run of that start; then the start answers RUNNING.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from dayz_mcp import dayz_test_tool, dayz_test_worker, native_broker_protocol
from tests.dayz_test_worker_helpers import _Broker, _raw, run_worker

RUN_ID = "12345678-1234-4234-8234-1234567890ab"
OPERATION_ID = "87654321-4321-4321-8321-ba0987654321"
# The fake answers no more starts than this: a worker that does not stop asking fails here, at once.
MOST_STARTS = 50
# The row the status shows for the run while its start gets no answer.
STARTING = {"state": "STARTING", "starting_phase": None}


class _SlowStartBroker(_Broker):
    """The start of the server gets no answer `lost` times, each after `each_s`; then RUNNING.

    While it gets none, the status shows the run of that start with the fields of `shown` (None: no row for it, or the
    status itself unanswered when `status_lost`). Once the start answers, the status shows the run RUNNING.
    """

    def __init__(
        self,
        lost: int,
        *,
        shown: dict[str, object] | None = STARTING,
        each_s: float = 0.0,
        status_lost: bool = False,
        others: tuple[dict[str, object], ...] = (),
    ) -> None:
        super().__init__()
        self.lost = lost
        self.shown = None if shown is None else dict(shown)
        # Rows of other runs, which the status lists before the one of this start.
        self.others = [dict(row) for row in others]
        self.each_s = each_s
        self.status_lost = status_lost
        self.starts = 0
        self.operation: str | None = None
        self.answered = False

    def _row(self) -> dict[str, object] | None:
        if self.answered:
            return {
                "run_id": self.current_run_id,
                "launch_operation_id": self.operation,
                "state": "RUNNING",
                "starting_phase": None,
                "processes": list(self.processes),
            }
        if self.shown is None:
            return None
        row: dict[str, object] = {
            "run_id": self.current_run_id,
            "launch_operation_id": self.operation,
            "processes": [],
        }
        row.update(self.shown)
        return row

    async def invoke(self, frame: bytes) -> dict[str, object]:
        request = native_broker_protocol.decode_request(frame)
        command = request.payload.get("command")
        if command == "status":
            self.requests.append(request)
            if self.status_lost:
                return {"ok": False, "error": "broker_child_failed"}
            row = self._row()
            return {"runs": self.others + ([] if row is None else [row])}
        if command == "start" and json.loads(request.stdin).get("role") == "server":
            self.starts += 1
            if self.starts > MOST_STARTS:
                raise AssertionError("the worker did not stop asking for the start")
            self.current_run_id = request.payload["run_id"]
            self.operation = request.payload["launch_operation_id"]
            if self.lost > 0:
                self.lost -= 1
                self.requests.append(request)
                if self.each_s:
                    await asyncio.sleep(self.each_s)
                return {"ok": False, "error": "broker_child_failed"}
            self.answered = True
        return await super().invoke(frame)


def _commands(broker: _Broker) -> list[object]:
    return [item.payload.get("command") for item in broker.requests]


class AServerStartThatTakesLongerThanALauncherChild(unittest.TestCase):
    def test_gets_its_answer_after_three_starts_without_one(self) -> None:
        broker = _SlowStartBroker(3)

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(
            _commands(broker),
            ["start", "start", "status", "start", "status", "start", "ack"],
        )
        starts = [item for item in broker.requests if item.payload.get("command") == "start"]
        # The same start each time: the same run, the same operation, the same request.
        self.assertEqual({item.payload["run_id"] for item in starts}, {RUN_ID})
        self.assertEqual({item.payload["launch_operation_id"] for item in starts}, {OPERATION_ID})
        self.assertEqual(len({item.stdin for item in starts}), 1)
        self.assertNotIn("stop", _commands(broker))

    def test_finds_its_run_among_the_others_of_the_status(self) -> None:
        other = {
            "run_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            "launch_operation_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
            "state": "EXITED",
            "starting_phase": None,
            "processes": [],
        }
        broker = _SlowStartBroker(3, others=(other,))

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertNotIn("stop", _commands(broker))

    def test_whose_answer_was_lost_after_it_ended_gets_it_again(self) -> None:
        # The daemon ended the start in the window of the second child, and the launcher ended that child before the
        # answer reached it: the status shows the run RUNNING.
        broker = _SlowStartBroker(2, shown={"state": "RUNNING", "starting_phase": None})

        result = run_worker(_raw(), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertEqual(_commands(broker), ["start", "start", "status", "start", "ack"])

    def test_in_mode_all_also_gets_its_answer(self) -> None:
        broker = _SlowStartBroker(3)

        result = run_worker(_raw(mode="all"), broker)

        self.assertEqual((result.exit_code, result.run_id), (0, RUN_ID))
        self.assertNotIn("stop", _commands(broker))

    def test_that_never_answers_ends_with_the_code_of_the_worker_and_its_run_stopped(self) -> None:
        broker = _SlowStartBroker(MOST_STARTS, each_s=0.05)

        with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", 0.5, create=True):
            with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
                run_worker(_raw(), broker)

        error = raised.exception
        # The worker raises its code only in the wait, after a status that shows the launch begun.
        self.assertEqual(error.code, "worker_start_timeout")
        self.assertLess(broker.starts, MOST_STARTS)
        stops = [item for item in broker.requests if item.payload.get("command") == "stop"]
        self.assertEqual([item.payload.get("run_id") for item in stops], [RUN_ID])
        self.assertFalse(error.cleanup_degraded)
        self.assertIsNone(error.run_id)
        self.assertEqual((error.attempt_run_id, error.launch_operation_id), (RUN_ID, OPERATION_ID))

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
                    broker = _SlowStartBroker(MOST_STARTS, **options)

                    with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
                        if wait_s is None:
                            run_worker(_raw(), broker)
                        else:
                            with mock.patch.object(dayz_test_worker, "START_ANSWER_WAIT_S", wait_s, create=True):
                                run_worker(_raw(), broker)

                    self.assertEqual(raised.exception.code, "worker_failed")
                    self.assertEqual(broker.starts, 2)
                    self.assertIn("stop", _commands(broker))

    def test_stops_waiting_at_an_answer_of_the_daemon(self) -> None:
        broker = _SlowStartBroker(2)
        refused = {"ok": False, "error": "lease_invalid", "status": 409}
        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            request = native_broker_protocol.decode_request(frame)
            if request.payload.get("command") == "start" and broker.lost == 0 and broker.starts == 2:
                broker.starts += 1
                broker.requests.append(request)
                return dict(refused)
            return await original(frame)

        broker.invoke = invoke  # type: ignore[method-assign]

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as raised:
            run_worker(_raw(), broker)

        self.assertEqual(raised.exception.code, "worker_failed")
        self.assertEqual(_commands(broker), ["start", "start", "status", "start", "stop"])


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
