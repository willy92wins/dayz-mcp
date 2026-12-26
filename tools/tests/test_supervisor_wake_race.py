"""A failed wake must not re-park a supervisor that a recycle has already
brought back, nor leave the failed worker unretired (8986, review R2).

Sequence: the worker is retired for idleness; server_reload arrives, its wake
fails the replay and the recycle starts; a tools/call arriving during that
recycle must not start a competing wake, and no worker may be left alive
once the supervisor retires its current one.
"""

from __future__ import annotations

import threading
import time
import unittest

from dayz_mcp.mcp_supervisor import Supervisor
from tests.supervisor_helpers import FakeWorker, _HostStream, reload_call, result_text
from tests._tiers import slow_test


class WakeDuringRecycleTest(unittest.TestCase):
    @slow_test
    def test_a_call_during_the_recycle_after_a_failed_wake_leaks_no_worker(self) -> None:
        ahead, host, workers = [0.0], _HostStream(), []
        gen2_retire_entered = threading.Event()
        allow_gen2_retire_finish = threading.Event()

        def spawn() -> FakeWorker:
            idx = len(workers)
            if idx == 1:
                worker = FakeWorker(1000 + idx, auto_answer=True)
                worker.stdout.close()
            elif idx == 2:
                concurrent_wake = not allow_gen2_retire_finish.is_set()
                worker = FakeWorker(1000 + idx, auto_answer=not concurrent_wake)
                if concurrent_wake:
                    allow_gen2_retire_finish.set()
            else:
                worker = FakeWorker(1000 + idx, auto_answer=True)
            workers.append(worker)
            return worker

        sup = Supervisor(
            spawn=spawn,
            out_stream=host,
            log=lambda _: None,
            monotonic=lambda: time.monotonic() + ahead[0],
            idle_timeout_s=300.0,
            replay_timeout_s=0.2,
            wake_timeout_s=0.2,
        )
        original_retire = sup._retire

        def hook_retire(generation):  # type: ignore[no-untyped-def]
            if generation.number == 2:
                gen2_retire_entered.set()
                allow_gen2_retire_finish.wait(5.0)
            return original_retire(generation)

        sup._retire = hook_retire  # type: ignore[method-assign]

        first = sup.start_worker().process
        sup.handle_host_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
        first.wait_for_sent(lambda m: m.get("id") == 1)
        first.answer(1, {"protocolVersion": "2025-11-25"})
        host.wait_for(lambda m: m.get("id") == 1)
        sup.handle_host_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')

        ahead[0] += 360.0
        self.assertTrue(sup.park_if_idle())
        sup.handle_host_line(reload_call(10))
        self.assertTrue(gen2_retire_entered.wait(5.0))
        sup.handle_host_line(
            b'{"jsonrpc":"2.0","id":11,"method":"tools/call",'
            b'"params":{"name":"pipeline_inbox","arguments":{}}}\n'
        )
        allow_gen2_retire_finish.set()
        reload_reply = host.wait_for(lambda m: m.get("id") == 10)
        for worker in workers[3:]:
            if any(m.get("id") == 11 for m in worker.sent):
                worker.answer(11, {"ok": True})
        host.wait_for(lambda m: m.get("id") == 11)
        self.assertFalse(sup._parked, "a healthy recycle was re-parked by a failed wake")

        sup.handle_host_line(
            b'{"jsonrpc":"2.0","id":12,"method":"tools/call",'
            b'"params":{"name":"pipeline_inbox","arguments":{}}}\n'
        )
        workers[-1].wait_for_sent(lambda m: m.get("id") == 12)
        workers[-1].answer(12, {"ok": True})
        host.wait_for(lambda m: m.get("id") == 12)
        sup._retire(sup._current)
        leaked = [
            index + 1
            for index, worker in enumerate(workers)
            if not worker.stdin_closed.is_set()
        ]
        self.assertEqual(leaked, [], f"live workers left after shutdown: {leaked}")
        self.assertEqual(result_text(reload_reply).get("status"), "recycled")

    def test_a_failed_replacement_whose_stdout_closed_is_still_retired(self) -> None:
        now, host, workers, fault = [1000.0], _HostStream(), [], [False]

        def spawn() -> FakeWorker:
            worker = FakeWorker(1000 + len(workers), auto_answer=True)
            if fault[0]:
                worker.stdout.close()
            workers.append(worker)
            return worker

        sup = Supervisor(
            spawn=spawn,
            out_stream=host,
            log=lambda _: None,
            monotonic=lambda: now[0],
            idle_timeout_s=300.0,
        )
        first = sup.start_worker().process
        sup.handle_host_line(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
        first.wait_for_sent(lambda m: m.get("id") == 1)
        first.answer(1, {"protocolVersion": "2025-11-25"})
        host.wait_for(lambda m: m.get("id") == 1)
        sup.handle_host_line(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        now[0] += 360.0
        self.assertTrue(sup.park_if_idle())
        fault[0] = True
        sup.handle_host_line(
            b'{"jsonrpc":"2.0","id":2,"method":"tools/call",'
            b'"params":{"name":"pipeline_inbox","arguments":{}}}\n'
        )
        host.wait_for(lambda m: m.get("id") == 2)
        self.assertTrue(workers[1].stdin_closed.is_set(), "the failed replacement was not retired")


if __name__ == "__main__":
    unittest.main()
