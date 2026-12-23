"""An answer nobody collects must not cost a process walk on every reap.

store_result keeps the operation deadline of an answer that is stored and not
read yet, and drops its broker row. Once that deadline passed, every reap (each
GET /poll, each /await pass, each /status and the idle watchdog) called
abandon_command for it. abandon_command ran the retail probe first, a walk over
every process of the system, and only then found that there was no row left to
abandon. A daemon measured with eleven such answers spent 165 ms in every poll.

The retail probe guards the release an abandoned row may publish. A command
with no row publishes nothing, so it does not need the probe. A command that
has a row is abandoned behind the probe, as before.

The state here is a bare ServerState with a fake clock and a counting retail
probe. No daemon, no sockets and no DayZ process are started.
"""

from __future__ import annotations

import threading
import unittest
from typing import Callable

from dayz_mcp import loopback
from tests.fence_helpers import INST_SERVER, PID_SERVER

_CTIME = "2026-08-18T00:00:00.000000Z"
_TIMEOUT_S = 1.0


class _CountingProbe:
    """Stands in for orphan_guard.snapshot_retail_processes and counts its calls."""

    def __init__(self) -> None:
        self.calls = 0
        self.during_call: Callable[[], object] | None = None

    def __call__(self) -> dict:
        self.calls += 1
        hook, self.during_call = self.during_call, None
        if hook is not None:
            hook()
        return {"known": True, "processes": []}


class StaleOperationDeadlineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = {"now": 100.0}
        self.state = loopback.ServerState("k", time_fn=lambda: self.clock["now"])
        self.state.daemon_generation = "stale-deadline-gen"
        self.state.install_bound_peer(
            instance=INST_SERVER,
            role="server",
            pid=PID_SERVER,
            run_id="run-stale-deadline",
            creation_time_utc=_CTIME,
        )
        self.probe = _CountingProbe()
        self.state.retail_probe = self.probe

    def _enqueue(self) -> int:
        status, payload = self.state.enqueue_command(
            "world_time_get", {}, peer="server", operation_timeout_s=_TIMEOUT_S
        )
        self.assertEqual(status, 200, payload)
        return int(payload["id"])

    def _poll(self) -> list[int]:
        status, payload = self.state.record_poll(
            "server", None, instance=INST_SERVER, source_pid=PID_SERVER
        )
        self.assertEqual(status, 200, payload)
        return [command["id"] for command in payload["commands"]]

    def _answer(self, command_id: int) -> dict:
        status, payload = self.state.store_result(
            {"id": command_id, "ok": 1}, instance=INST_SERVER
        )
        self.assertEqual(status, 200, payload)
        return payload

    def _delivered(self) -> int:
        command_id = self._enqueue()
        self.assertEqual(self._poll(), [command_id])
        return command_id

    def _answered_and_unread(self) -> int:
        command_id = self._delivered()
        self.assertNotIn("discarded", self._answer(command_id))
        self.assertIn(command_id, self.state._results)
        return command_id

    def _pass_the_deadline(self) -> None:
        self.clock["now"] += _TIMEOUT_S + 4.0

    def _probes_during(self, action: Callable[[], object]) -> int:
        before = self.probe.calls
        action()
        return self.probe.calls - before

    def _read(self, command_id: int) -> dict:
        result = self.state.take_result(command_id, remove=True)
        self.assertIsNotNone(result, f"the answer of {command_id} is gone")
        assert result is not None
        self.assertEqual(result.get("ok"), 1)
        self.assertIn("_server", result)
        return result

    # The cost that must go away.

    def test_an_unread_answer_past_its_deadline_costs_no_probe(self) -> None:
        command_id = self._answered_and_unread()
        self._pass_the_deadline()
        for _ in range(3):
            reaped: list[int] = []
            self.assertEqual(
                self._probes_during(
                    lambda: reaped.append(self.state.reap_expired_commands())
                ),
                0,
            )
            self.assertEqual(reaped, [0])
        self.assertEqual(self._probes_during(self._poll), 0)
        self.assertEqual(self._probes_during(self.state.status_snapshot), 0)
        # Not read is not lost: the answer is still there for its reader.
        self._read(command_id)

    def test_unread_answers_do_not_add_up_on_every_pass(self) -> None:
        ids = [self._answered_and_unread() for _ in range(6)]
        self._pass_the_deadline()

        def one_pass_of_each() -> None:
            self.assertEqual(self.state.reap_expired_commands(), 0)
            self._poll()
            self.state.status_snapshot()

        self.assertEqual(self._probes_during(one_pass_of_each), 0)
        self.assertEqual(self._probes_during(one_pass_of_each), 0)
        self.assertEqual(self.state.status_snapshot()["results_pending"], 6)
        for command_id in ids:
            self._read(command_id)
        self.assertEqual(self.state._results, {})
        self.assertEqual(self.state._enqueued_at, {})
        self.assertEqual(self.state._operation_deadlines, {})
        self.assertEqual(self.state._command_owner, {})

    def test_abandon_after_the_answer_arrived_takes_no_probe(self) -> None:
        # The caller gave up when the answer was already stored: /abandon finds
        # no row. That is a noop, and it does not need the process walk.
        command_id = self._answered_and_unread()
        bodies: list[dict] = []
        self.assertEqual(
            self._probes_during(
                lambda: bodies.append(
                    self.state.abandon_command(command_id, "tool_timeout")
                )
            ),
            0,
        )
        self.assertEqual(bodies, [{"status": "noop"}])
        self.assertIn(command_id, self.state._results)
        self._pass_the_deadline()
        self.assertEqual(self._probes_during(self.state.reap_expired_commands), 0)
        self.assertEqual(self._probes_during(self._poll), 0)
        self._read(command_id)

    def test_an_answer_that_lands_while_the_probe_runs_costs_nothing_later(self) -> None:
        # The probe runs outside the lock. The answer arrives while it runs, so
        # the abandon that asked for it finds the row already gone.
        command_id = self._delivered()
        self.probe.during_call = lambda: self._answer(command_id)
        body = self.state.abandon_command(command_id, "tool_timeout")
        self.assertEqual(body, {"status": "noop"})
        self.assertEqual(self.probe.calls, 1)
        self.assertIn(command_id, self.state._results)
        self._pass_the_deadline()
        self.assertEqual(self._probes_during(self.state.reap_expired_commands), 0)
        self.assertEqual(self._probes_during(self.state.status_snapshot), 0)
        self._read(command_id)

    # What must stay as it is.

    def test_answers_read_in_time_leave_nothing_behind(self) -> None:
        ids = [self._answered_and_unread() for _ in range(3)]
        for command_id in ids:
            self._read(command_id)
        self.assertEqual(self.state._operation_deadlines, {})
        self._pass_the_deadline()
        self.assertEqual(self._probes_during(self.state.reap_expired_commands), 0)

    def test_a_delivered_command_with_no_answer_is_abandoned_behind_the_probe(self) -> None:
        # A command that still has its row is abandoned as before: the retail
        # probe is asked once, the row leaves, and a late answer is not kept.
        command_id = self._delivered()
        self._pass_the_deadline()
        reaped: list[int] = []
        self.assertEqual(
            self._probes_during(
                lambda: reaped.append(self.state.reap_expired_commands())
            ),
            1,
        )
        self.assertEqual(reaped, [1])
        self.assertEqual(self.state._operation_deadlines, {})
        self.assertNotIn(command_id, self.state._broker_rows)
        self.assertEqual(self._probes_during(self.state.reap_expired_commands), 0)
        self.assertTrue(self._answer(command_id).get("discarded"))
        self.assertNotIn(command_id, self.state._results)

    def test_a_queued_command_past_its_deadline_is_dropped_once(self) -> None:
        command_id = self._enqueue()
        self._pass_the_deadline()
        self.assertEqual(self.state.reap_expired_commands(), 1)
        self.assertEqual(self.state.reap_expired_commands(), 0)
        self.assertEqual(self.state._operation_deadlines, {})
        self.assertNotIn(command_id, self.state._broker_rows)
        self.assertEqual(self._poll(), [])

    def test_an_abandon_of_a_delivered_command_still_asks_the_probe(self) -> None:
        command_id = self._delivered()
        bodies: list[dict] = []
        self.assertEqual(
            self._probes_during(
                lambda: bodies.append(
                    self.state.abandon_command(command_id, "tool_timeout")
                )
            ),
            1,
        )
        self.assertEqual(bodies, [{"status": "abandoned"}])
        self.assertNotIn(command_id, self.state._operation_deadlines)
        self.assertNotIn(command_id, self.state._broker_rows)

    def test_a_command_delivered_while_the_probe_runs_is_abandoned_behind_it(self) -> None:
        # Queued when the abandon starts, delivered by a poll while the probe
        # runs. Whatever the row became, it is abandoned behind that probe.
        command_id = self._enqueue()
        delivered: list[list[int]] = []
        self.probe.during_call = lambda: delivered.append(self._poll())
        body = self.state.abandon_command(command_id, "tool_timeout")
        self.assertEqual(delivered, [[command_id]])
        self.assertEqual(body, {"status": "abandoned"})
        self.assertEqual(self.probe.calls, 1)
        self.assertNotIn(command_id, self.state._broker_rows)
        self.assertNotIn(command_id, self.state._operation_deadlines)

    def test_an_answer_that_lands_late_while_the_reaper_probes_is_not_kept(self) -> None:
        command_id = self._delivered()
        self._pass_the_deadline()
        late: list[dict] = []
        self.probe.during_call = lambda: late.append(self._answer(command_id))
        self.assertEqual(self.state.reap_expired_commands(), 0)
        self.assertEqual(self.probe.calls, 1)
        self.assertEqual(len(late), 1)
        self.assertTrue(late[0].get("discarded"))
        self.assertNotIn(command_id, self.state._results)
        self.assertEqual(self.state._operation_deadlines, {})
        self.assertEqual(self._probes_during(self.state.reap_expired_commands), 0)

    def test_a_queued_command_answered_while_the_probe_runs_leaves_the_queue(self) -> None:
        # Never polled and past its deadline. The answer that lands while the
        # probe runs is discarded and takes the row with it, but not the queue
        # entry. The abandon looks for the row again, finds none and still
        # empties the queue, so no poll hands out a command that has no row.
        command_id = self._enqueue()
        self._pass_the_deadline()
        late: list[dict] = []
        self.probe.during_call = lambda: late.append(self._answer(command_id))
        body = self.state.abandon_command(command_id, "tool_timeout")
        self.assertEqual(self.probe.calls, 1)
        self.assertEqual(len(late), 1)
        self.assertTrue(late[0].get("discarded"))
        self.assertEqual(body, {"status": "dropped"})
        self.assertNotIn(command_id, self.state._broker_rows)
        self.assertNotIn(command_id, self.state._results)
        self.assertEqual(self.state._operation_deadlines, {})
        self.assertEqual(self._poll(), [])

    def test_the_probe_runs_outside_the_state_lock(self) -> None:
        # The walk takes tens of milliseconds on a loaded machine. Holding the
        # state lock for it would stop every poll and every enqueue meanwhile.
        command_id = self._delivered()
        free: list[bool] = []

        def another_thread_takes_the_lock() -> None:
            def take() -> None:
                got = self.state._lock.acquire(timeout=5.0)
                free.append(got)
                if got:
                    self.state._lock.release()

            thread = threading.Thread(target=take)
            thread.start()
            thread.join(10.0)

        self.probe.during_call = another_thread_takes_the_lock
        self.state.abandon_command(command_id, "tool_timeout")
        self.assertEqual(self.probe.calls, 1)
        self.assertEqual(free, [True])


if __name__ == "__main__":
    unittest.main()
