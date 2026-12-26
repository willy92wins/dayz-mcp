from __future__ import annotations

import errno
import json
import math
import os
import queue
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path


_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp.lease_result_ttl import LEASE_RENEW_TOOL  # noqa: E402
from dayz_mcp.mcp_supervisor import (  # noqa: E402
    HEARTBEAT_TIMEOUT_S,
    LEASE_STATUS_TIMEOUT_S,
    RELOAD_TOOL_NAME,
    REPLAY_ID,
    REPLAY_TIMEOUT_S,
    RETIRE_TIMEOUT_S,
    Supervisor,
)
from dayz_mcp.session_coordination import SESSION_TTL_S  # noqa: E402
from tests._tiers import slow_test


from tests.supervisor_helpers import (
    DEADLINE_S,
    FakeWorker,
    _BlockingLines,
    _CapturingStdin,
    _HostStream,
    _RefusingThreading,
    _wait_for_the_reload_to_end,
    reload_call,
    result_text,
)


def _is_beat(message: dict) -> bool:
    return message.get("params", {}).get("name") == LEASE_RENEW_TOOL


class SupervisorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = _HostStream()
        self.workers: list[FakeWorker] = []
        self.logs: list[str] = []
        self.auto_answer = True
        self.supervisor = Supervisor(
            spawn=self._spawn,
            out_stream=self.host,
            log=self.logs.append,
            drain_timeout_s=0.5,
            stdin_close_grace_s=0.5,
            replay_timeout_s=1.0,
            heartbeat_timeout_s=0.5,
        )

    def _spawn(self) -> FakeWorker:
        worker = FakeWorker(1000 + len(self.workers), auto_answer=self.auto_answer)
        self.workers.append(worker)
        return worker

    def start(self) -> FakeWorker:
        self.supervisor.start_worker()
        return self.workers[-1]

    def handshake(self) -> None:
        self.supervisor.handle_host_line(
            (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-06-18"}}) + "\n").encode("utf-8")
        )
        self.workers[-1].answer(1, {"protocolVersion": "2025-06-18"})
        self.supervisor.handle_host_line(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
        )


class ForwardingTest(SupervisorTestBase):
    def test_a_request_reaches_the_worker_and_its_answer_reaches_the_host(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"ping"}}\n'
        )
        worker.wait_for_sent(lambda m: m.get("id") == 5)
        worker.answer(5, {"content": [{"type": "text", "text": "pong"}]})
        self.host.wait_for(lambda m: m.get("id") == 5)

    def test_response_bytes_are_relayed_verbatim_not_re_serialised(self) -> None:
        # A round-trip through json.dumps would normalise spacing and key order. The
        # host must receive what the worker produced, byte for byte.
        worker = self.start()
        self.supervisor.handle_host_line(b'{"jsonrpc":"2.0","id":9,"method":"tools/call"}\n')
        odd = b'{"id": 9, "jsonrpc":   "2.0", "result": {"zeta": 1, "alpha": 2}}\n'
        worker.push_raw(odd)
        self.host.wait_for(lambda m: m.get("id") == 9)
        self.assertIn(odd, self.host.lines)

    def test_a_line_that_is_not_json_is_passed_through_untouched(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(b"not json at all\n")
        self.assertIn(b"not json at all\n", worker.raw_sent)

    def test_tools_list_gains_server_reload(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
        worker.answer(2, {"tools": [{"name": "world_spawn"}]})
        message = self.host.wait_for(lambda m: m.get("id") == 2)
        names = [tool["name"] for tool in message["result"]["tools"]]
        self.assertEqual(names, ["world_spawn", RELOAD_TOOL_NAME])

    def test_tools_list_that_already_has_it_is_not_duplicated(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}\n')
        worker.answer(3, {"tools": [{"name": RELOAD_TOOL_NAME}]})
        message = self.host.wait_for(lambda m: m.get("id") == 3)
        names = [tool["name"] for tool in message["result"]["tools"]]
        self.assertEqual(names, [RELOAD_TOOL_NAME])


class ReservedIdTest(SupervisorTestBase):
    def test_the_supervisors_own_responses_never_reach_the_host(self) -> None:
        # The spike hit this: the client logs a response it has no pending request for.
        worker = self.start()
        worker.answer(REPLAY_ID, {"ok": True})
        worker.answer(4, {"visible": True})
        self.host.wait_for(lambda m: m.get("id") == 4)
        self.assertFalse(any(m.get("id") == REPLAY_ID for m in self.host.messages()))

    def test_a_host_that_uses_a_reserved_id_is_refused_not_silently_shared(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(
            (json.dumps({"jsonrpc": "2.0", "id": REPLAY_ID, "method": "tools/list"}) + "\n").encode("utf-8")
        )
        message = self.host.wait_for(lambda m: m.get("id") == REPLAY_ID)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(result_text(message)["error"], "reserved_request_id")
        self.assertFalse(any(m.get("id") == REPLAY_ID for m in worker.sent))


class RecycleTest(SupervisorTestBase):
    def test_a_clean_recycle_replaces_the_worker_and_announces_the_catalogue(self) -> None:
        first = self.start()
        self.handshake()
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        payload = result_text(message)

        self.assertFalse(message["result"]["isError"])
        self.assertEqual(payload["status"], "recycled")
        self.assertEqual(payload["generation"], 2)
        self.assertEqual(len(self.workers), 2)
        self.assertNotEqual(payload["launcher_pid"], first.pid)
        self.host.wait_for(lambda m: m.get("method") == "notifications/tools/list_changed")

    def test_the_replacement_is_brought_to_the_state_the_host_believes_in(self) -> None:
        self.start()
        self.handshake()
        self.supervisor.handle_host_line(reload_call(8))
        self.host.wait_for(lambda m: m.get("id") == 8)
        replacement = self.workers[-1]
        replay = replacement.wait_for_sent(lambda m: m.get("method") == "initialize")
        self.assertEqual(replay["id"], REPLAY_ID)
        replacement.wait_for_sent(lambda m: m.get("method") == "notifications/initialized")

    def test_the_lease_is_refreshed_before_the_outgoing_worker_is_retired(self) -> None:
        first = self.start()
        self.handshake()
        self.supervisor.handle_host_line(reload_call(9))
        message = self.host.wait_for(lambda m: m.get("id") == 9)
        first.wait_for_sent(_is_beat)
        # The fake answers {"ok": true}, which is an answer and not a renewal.
        payload = result_text(message)
        self.assertEqual(payload["lease_heartbeat"], "not_renewed")
        self.assertEqual(payload["lease_heartbeat_reason"], "unknown_answer")
        # And it went to the worker that still held the lease, not the replacement.
        self.assertFalse(any(map(_is_beat, self.workers[-1].sent)))

    def test_the_beat_is_reported_as_the_worker_told_it(self) -> None:
        def told(renewal: dict) -> dict:
            return {"content": [{"type": "text", "text": json.dumps(renewal)}], "isError": False}

        unknown = {"lease_heartbeat": "not_renewed", "lease_heartbeat_reason": "unknown_answer"}
        cases = (
            (told({"renewal": "renewed"}), {"lease_heartbeat": "renewed"}),
            (told({"renewal": "no_lease"}), {"lease_heartbeat": "no_lease"}),
            (
                told({"renewal": "not_renewed", "reason": "work_idle"}),
                {"lease_heartbeat": "not_renewed", "lease_heartbeat_reason": "work_idle"},
            ),
            # Only a code travels: free text could carry anything.
            (told({"renewal": "not_renewed", "reason": "Token tk-1 was refused"}), unknown),
            # A worker started from sources older than this supervisor's.
            (
                {
                    "content": [{"type": "text", "text": f"Unknown tool: {LEASE_RENEW_TOOL}"}],
                    "isError": True,
                },
                unknown,
            ),
        )
        for answer, reported in cases:
            with self.subTest(reported=reported):
                worker = self.start()
                record = worker.record

                def answer_the_beat(raw: bytes) -> None:
                    message = json.loads(raw)
                    if _is_beat(message):
                        worker.answer(message["id"], answer)
                    else:
                        record(raw)

                worker.record = answer_the_beat  # type: ignore[method-assign]
                beat = self.supervisor._heartbeat(self.supervisor._current, DEADLINE_S)
                self.assertEqual(beat, reported)

    @slow_test
    def test_a_worker_that_does_not_answer_the_beat_does_not_abort_the_recycle(self) -> None:
        self.auto_answer = False
        first = self.start()
        self.handshake()
        self.supervisor.handle_host_line(reload_call(10))
        first.wait_for_sent(_is_beat)
        # No answer: the heartbeat times out, which is not a reason to keep stale code.
        # The replacement still has to be brought up, so answer its replay by hand.
        deadline = time.monotonic() + DEADLINE_S
        while len(self.workers) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.workers), 2)
        replacement = self.workers[-1]
        replacement.wait_for_sent(lambda m: m.get("id") == REPLAY_ID)
        replacement.answer(REPLAY_ID, {"ok": True})
        message = self.host.wait_for(lambda m: m.get("id") == 10)
        self.assertEqual(result_text(message)["lease_heartbeat"], "timeout")
        self.assertEqual(result_text(message)["status"], "recycled")

    @slow_test
    def test_a_call_in_flight_refuses_the_recycle_rather_than_orphaning_it(self) -> None:
        worker = self.start()
        self.handshake()
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","id":50,"method":"tools/call","params":{"name":"slow"}}\n'
        )
        worker.wait_for_sent(lambda m: m.get("id") == 50)
        self.supervisor.handle_host_line(reload_call(11))
        message = self.host.wait_for(lambda m: m.get("id") == 11)
        self.assertTrue(message["result"]["isError"])
        payload = result_text(message)
        self.assertEqual(payload["error"], "drain_timeout")
        self.assertEqual(payload["still_in_flight"], ["50"])
        # And the worker is still the one serving: nothing was killed.
        self.assertEqual(len(self.workers), 1)
        self.assertFalse(worker.killed)

    @slow_test
    def test_a_call_that_answers_during_the_drain_lets_the_recycle_through(self) -> None:
        worker = self.start()
        self.handshake()
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","id":51,"method":"tools/call","params":{"name":"slow"}}\n'
        )
        worker.wait_for_sent(lambda m: m.get("id") == 51)

        def answer_soon() -> None:
            time.sleep(0.05)
            worker.answer(51, {"done": True})

        threading.Thread(target=answer_soon, daemon=True).start()
        self.supervisor.handle_host_line(reload_call(12))
        message = self.host.wait_for(lambda m: m.get("id") == 12)
        self.assertFalse(message["result"]["isError"])
        self.assertEqual(result_text(message)["status"], "recycled")

    def test_requests_arriving_mid_drain_are_refused_not_queued_into_a_dying_worker(self) -> None:
        worker = self.start()
        self.handshake()
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","id":60,"method":"tools/call","params":{"name":"slow"}}\n'
        )
        worker.wait_for_sent(lambda m: m.get("id") == 60)
        threading.Thread(
            target=self.supervisor.handle_host_line, args=(reload_call(13),), daemon=True
        ).start()
        deadline = time.monotonic() + DEADLINE_S
        while time.monotonic() < deadline:
            self.supervisor.handle_host_line(
                b'{"jsonrpc":"2.0","id":61,"method":"tools/call","params":{"name":"other"}}\n'
            )
            refused = [m for m in self.host.messages() if m.get("id") == 61]
            if refused:
                self.assertEqual(result_text(refused[0])["error"], "server_recycling")
                return
            time.sleep(0.01)
        self.fail("a request during the drain was never refused")

    def test_two_recycles_at_once_do_not_both_run(self) -> None:
        worker = self.start()
        self.handshake()
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","id":70,"method":"tools/call","params":{"name":"slow"}}\n'
        )
        worker.wait_for_sent(lambda m: m.get("id") == 70)
        threading.Thread(
            target=self.supervisor.handle_host_line, args=(reload_call(14),), daemon=True
        ).start()
        deadline = time.monotonic() + DEADLINE_S
        while time.monotonic() < deadline:
            self.supervisor.handle_host_line(reload_call(15))
            second = [m for m in self.host.messages() if m.get("id") == 15]
            if second and result_text(second[0]).get("error") == "recycle_already_running":
                return
            time.sleep(0.01)
        self.fail("a concurrent recycle was never refused")

    def test_a_recycle_without_a_recorded_handshake_refuses_and_says_so(self) -> None:
        self.start()
        self.supervisor.handle_host_line(reload_call(16))
        message = self.host.wait_for(lambda m: m.get("id") == 16)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(result_text(message)["error"], "initialize_replay_failed")


class RetirementTest(SupervisorTestBase):
    def test_a_worker_that_ignores_stdin_close_is_killed_by_tree(self) -> None:
        self.auto_answer = True
        stubborn = FakeWorker(9999, exit_on_stdin_close=False)
        self.workers.append(stubborn)
        self.supervisor._spawn = lambda: stubborn  # type: ignore[method-assign]
        self.supervisor.start_worker()
        self.handshake()

        killed: list[int] = []
        import dayz_mcp.mcp_supervisor as module

        original = module.terminate_tree
        module.terminate_tree = lambda process, log: (killed.append(process.pid), stubborn.kill())
        try:
            self.supervisor._spawn = self._spawn  # type: ignore[method-assign]
            self.supervisor.handle_host_line(reload_call(17))
            self.host.wait_for(lambda m: m.get("id") == 17)
        finally:
            module.terminate_tree = original
        self.assertEqual(killed, [9999])
        self.assertTrue(any("killing tree" in line for line in self.logs))

    def test_a_thread_that_cannot_start_raises_what_a_refused_process_does(self) -> None:
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        for refusal in (RuntimeError("can't start new thread"), MemoryError()):
            thread = threading.Thread(target=lambda: None)
            with self.subTest(refusal=refusal), patch.object(thread, "start", side_effect=refusal):
                with self.assertRaises(OSError) as raised:
                    module._start_thread(thread)
                self.assertEqual(raised.exception.errno, errno.EAGAIN)

    def test_a_worker_is_ended_when_the_system_refuses_every_thread(self) -> None:
        # On Windows, reading what taskkill says took two threads. Refused, they ended
        # the supervisor and left the worker running.
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        refusal = RuntimeError("can't start new thread")
        with patch.object(threading.Thread, "start", side_effect=refusal):
            module.terminate_tree(process, log=self.logs.append)
        process.wait(DEADLINE_S)
        self.assertEqual(self.logs, [])

def _broken_write(raw: bytes) -> None:
    raise OSError("pipe broken")


class _DyingAtInitializedWorker(FakeWorker):
    """A replacement whose stdout EOFs the moment the replay bring-up writes the
    notifications/initialized line. The write itself still succeeds."""

    def __init__(
        self, pid: int, *, death_pending: threading.Event, auto_answer: bool = True
    ) -> None:
        super().__init__(pid, auto_answer=auto_answer)
        self._death_pending = death_pending

    def record(self, raw: bytes) -> None:
        super().record(raw)
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if isinstance(message, dict) and message.get("method") == "notifications/initialized":
            self._death_pending.set()
            self.stdout.close()


class _FlushWaitsForDeathStdin:
    """A stdin whose flush blocks until the transport death was marked, then returns
    normally -- but only for the write whose record closed the stdout (record runs
    before flush on the same thread, so the flag is settled by then). The bytes were
    accepted, so _send_worker has no exception to report: the death only surfaces on
    the stdout side, which is the write/EOF race."""

    def __init__(
        self, inner: _CapturingStdin, death_pending: threading.Event,
        death_marked: threading.Event,
    ) -> None:
        self._inner = inner
        self._death_pending = death_pending
        self._death_marked = death_marked

    def write(self, raw: bytes) -> None:
        self._inner.write(raw)

    def flush(self) -> None:
        if self._death_pending.is_set():
            self._death_marked.wait(timeout=DEADLINE_S)

    def close(self) -> None:
        self._inner.close()


class WorkerDeathTest(SupervisorTestBase):
    """A worker whose transport died must not swallow what the host asked it.

    stdout can EOF while the launcher lives on and stdin still accepts writes; a
    stdin write can fail while responses are still in flight. Both used to lose the
    requests: admission kept forwarding into the dead transport, and nothing was
    ever answered.
    """

    def _wait_for_log(self, fragment: str) -> None:
        deadline = time.monotonic() + DEADLINE_S
        while time.monotonic() < deadline:
            if any(fragment in line for line in self.logs):
                return
            time.sleep(0.005)
        self.fail(f"log never named {fragment!r}: {self.logs}")

    def _call(self, ident: object) -> bytes:
        return (
            json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                        "params": {"name": "ping"}}) + "\n"
        ).encode("utf-8")

    def test_stdout_eof_answers_a_pending_call_with_worker_died(self) -> None:
        # The ticket's reproduction: poll() is None and stdin is writable, yet the
        # transport can never answer. The call must get a terminal answer anyway.
        worker = self.start()
        self.supervisor.handle_host_line(self._call(5))
        worker.wait_for_sent(lambda m: m.get("id") == 5)
        worker.stdout.close()
        message = self.host.wait_for(lambda m: m.get("id") == 5)
        self.assertTrue(message["result"]["isError"])
        payload = result_text(message)
        self.assertEqual(payload["error"], "worker_died")
        self.assertEqual(payload["generation"], 1)
        self.assertEqual(payload["reason"], "stdout_eof")
        self.assertEqual(payload["completion"], "unknown")

    def test_admission_after_eof_is_refused_not_forwarded_into_the_dead_pipe(self) -> None:
        worker = self.start()
        worker.stdout.close()
        self._wait_for_log("transport failed")
        self.supervisor.handle_host_line(self._call(6))
        message = self.host.wait_for(lambda m: m.get("id") == 6)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(result_text(message)["error"], "worker_died")
        # The launcher still accepts writes; the refusal must not have been
        # forwarded anyway, into a transport that can never answer it.
        self.assertFalse(any(m.get("id") == 6 for m in worker.sent))
        # And a notification is dropped rather than fed to the dead pipe too.
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":6}}\n'
        )
        self.assertEqual(len(worker.sent), 0)

    def test_eof_then_reload_replaces_the_dead_generation(self) -> None:
        # The ticket's executable scenario end to end: a call in flight when stdout
        # dies, one admitted after, then server_reload. Both calls are answered and
        # the reload brings up a replacement instead of reporting drain_timeout.
        first = self.start()
        self.handshake()
        self.supervisor.handle_host_line(self._call(5))
        first.wait_for_sent(lambda m: m.get("id") == 5)
        first.stdout.close()
        died = self.host.wait_for(lambda m: m.get("id") == 5)
        self.assertEqual(result_text(died)["error"], "worker_died")
        self.supervisor.handle_host_line(self._call(6))
        late = self.host.wait_for(lambda m: m.get("id") == 6)
        self.assertEqual(result_text(late)["error"], "worker_died")
        self.assertEqual(result_text(late)["generation"], 1)

        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertFalse(message["result"]["isError"])
        payload = result_text(message)
        self.assertEqual(payload["status"], "recycled")
        self.assertEqual(payload["generation"], 2)
        replacement = self.workers[-1]
        replay = replacement.wait_for_sent(lambda m: m.get("method") == "initialize")
        self.assertEqual(replay["id"], REPLAY_ID)

    def test_a_failed_write_answers_the_request_and_marks_the_generation_dead(self) -> None:
        worker = self.start()
        worker.stdin.write = _broken_write
        self.supervisor.handle_host_line(self._call(5))
        message = self.host.wait_for(lambda m: m.get("id") == 5)
        self.assertTrue(message["result"]["isError"])
        payload = result_text(message)
        self.assertEqual(payload["error"], "worker_died")
        self.assertEqual(payload["reason"], "write_failed")
        self.assertEqual(payload["completion"], "unknown")
        # The generation stays refused: no further write is even attempted.
        worker.stdin.write = _CapturingStdin(worker).write
        self.supervisor.handle_host_line(self._call(6))
        late = self.host.wait_for(lambda m: m.get("id") == 6)
        self.assertEqual(result_text(late)["error"], "worker_died")
        self.assertFalse(any(m.get("id") == 6 for m in worker.sent))

    def test_a_response_racing_the_failure_never_doubles_the_terminal_answer(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(self._call(5))
        worker.wait_for_sent(lambda m: m.get("id") == 5)
        # The worker produced its answer, but the pump has not necessarily relayed
        # it when the transport fails on the write side. Whichever racer wins, the
        # host must end up with exactly one terminal response per request.
        worker.answer(5, {"done": True})
        worker.stdin.write = _broken_write
        self.supervisor.handle_host_line(self._call(6))
        message = self.host.wait_for(lambda m: m.get("id") == 6)
        self.assertTrue(message["result"]["isError"])
        fives = [m for m in self.host.messages() if m.get("id") == 5]
        self.assertEqual(len(fives), 1)
        if not fives[0]["result"]["isError"]:
            # the real answer won the race
            self.assertEqual(fives[0]["result"]["content"][0]["text"], json.dumps({"done": True}))
        else:
            self.assertEqual(result_text(fives[0])["error"], "worker_died")

    def test_a_non_tool_request_gets_a_json_rpc_error_when_the_worker_dies(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}\n')
        worker.wait_for_sent(lambda m: m.get("id") == 3)
        worker.stdout.close()
        message = self.host.wait_for(lambda m: m.get("id") == 3)
        # A tools/call result would not be a valid answer to tools/list.
        self.assertIsNone(message.get("result"))
        self.assertEqual(message["error"]["code"], -32603)
        data = message["error"]["data"]
        self.assertEqual(data["error"], "worker_died")
        self.assertEqual(data["generation"], 1)
        self.assertEqual(data["completion"], "unknown")

    def test_initialize_that_loses_its_worker_gets_a_json_rpc_error(self) -> None:
        worker = self.start()
        self.supervisor.handle_host_line(
            (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-06-18"}}) + "\n").encode("utf-8")
        )
        worker.wait_for_sent(lambda m: m.get("id") == 1)
        worker.stdout.close()
        message = self.host.wait_for(lambda m: m.get("id") == 1)
        self.assertEqual(message["error"]["code"], -32603)
        self.assertEqual(message["error"]["data"]["error"], "worker_died")

    def test_a_heartbeat_to_a_dead_transport_is_reported_not_answered(self) -> None:
        worker = self.start()
        self.handshake()
        worker.stdin.write = _broken_write
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        payload = result_text(message)
        # EOF is not heartbeat success: the dead transport is reported as such and
        # the recycle still brings up the replacement that the reload asked for.
        self.assertEqual(payload["lease_heartbeat"], "worker_died")
        self.assertEqual(payload["status"], "recycled")
        self.assertEqual(payload["generation"], 2)

    def test_replacement_eof_during_replay_fails_the_reload_and_the_next_call_starts_a_worker(self) -> None:
        self.start()
        self.handshake()
        dying = [True]

        def dying_spawn() -> FakeWorker:
            if not dying[0]:
                return self._spawn()
            dying[0] = False
            replacement = FakeWorker(2000, auto_answer=self.auto_answer)
            replacement.stdout.close()
            # It died at startup, as a worker without its registration does
            # (fb-20261102-134653-e0ce): the reload must say how it ended.
            replacement.poll = lambda: 1  # type: ignore[method-assign]
            self.workers.append(replacement)
            return replacement

        self.supervisor._spawn = dying_spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(
            result_text(message),
            {"error": "initialize_replay_failed", "replacement_exit_code": 1},
        )
        # The replacement that died mid-replay is retired and parked: the next
        # call starts a new worker instead of meeting the dead one.
        dead = self.workers[-1]
        self.assertTrue(dead.stdin_closed.is_set())
        self.supervisor.handle_host_line(self._call(8))
        self.assertEqual(len(self.workers), 3)
        fresh = self.workers[-1]
        fresh.wait_for_sent(lambda m: m.get("id") == 8)
        fresh.answer(8, {"ok": True})
        self.assertEqual(
            self.host.wait_for(lambda m: m.get("id") == 8)["result"], {"ok": True}
        )
        self.assertFalse(any(m.get("id") == 8 for m in dead.sent))

    def test_a_reload_that_can_start_no_worker_says_so_and_the_next_call_starts_one(self) -> None:
        first = self.start()
        self.handshake()
        refusals = [OSError(1455, "The paging file is too small")]

        def spawn() -> FakeWorker:
            if refusals:
                raise refusals.pop()
            return self._spawn()

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(
            result_text(message), {"error": "worker_start_failed", "os_error": 1455}
        )
        self.assertTrue(first.stdin_closed.is_set())
        _wait_for_the_reload_to_end()
        self.supervisor.handle_host_line(self._call(8))
        self.assertEqual(len(self.workers), 2)
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 8)

    def test_a_reload_whose_worker_no_thread_can_read_says_so_too(self) -> None:
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        self.start()
        self.handshake()
        with patch.object(module, "threading", _RefusingThreading("dayz-mcp-pump-2")):
            self.supervisor.handle_host_line(reload_call(7))
            message = self.host.wait_for(lambda m: m.get("id") == 7)
            _wait_for_the_reload_to_end()
        self.assertEqual(
            result_text(message), {"error": "worker_start_failed", "os_error": errno.EAGAIN}
        )
        self.assertEqual(len(self.workers), 1)
        self.supervisor.handle_host_line(self._call(8))
        self.assertEqual(len(self.workers), 2)
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 8)

    def test_a_reload_whose_worker_gets_no_memory_says_so_too(self) -> None:
        # subprocess.Popen takes the buffers of the pipes before it creates the process.
        from unittest.mock import patch

        self.start()
        self.handshake()
        with patch.object(self.supervisor, "_spawn", side_effect=MemoryError):
            self.supervisor.handle_host_line(reload_call(7))
            message = self.host.wait_for(lambda m: m.get("id") == 7)
            _wait_for_the_reload_to_end()
        self.assertEqual(
            result_text(message), {"error": "worker_start_failed", "os_error": errno.ENOMEM}
        )
        self.supervisor.handle_host_line(self._call(8))
        self.assertEqual(len(self.workers), 2)
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 8)

    def test_a_reserved_failure_keeps_itself_off_the_host_wire(self) -> None:
        # A heartbeat whose write fails is the supervisor's own request: its failure
        # is observed by the reload that issued it and must never be answered to the
        # host, which has no pending request for a reserved id.
        worker = self.start()
        self.handshake()
        worker.stdin.write = _broken_write
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        payload = result_text(message)
        self.assertEqual(payload["lease_heartbeat"], "worker_died")
        self.assertEqual(payload["status"], "recycled")
        self.assertFalse(any(
            str(m.get("id")).startswith("__dayz_mcp_supervisor_") for m in self.host.messages()
        ))

    @slow_test
    def test_a_replay_that_loses_its_transport_fails_the_reload_off_the_host_wire(self) -> None:
        self.start()
        self.handshake()

        def mute_spawn() -> FakeWorker:
            replacement = FakeWorker(2000, auto_answer=False)
            self.workers.append(replacement)
            return replacement

        self.supervisor._spawn = mute_spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(7))
        deadline = time.monotonic() + DEADLINE_S
        while len(self.workers) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        replacement = self.workers[-1]
        replacement.wait_for_sent(lambda m: m.get("id") == REPLAY_ID)
        replacement.stdout.close()
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertTrue(message["result"]["isError"])
        # Its stdout is gone but it has not exited (fb-20261102-134653-e0ce).
        self.assertEqual(
            result_text(message),
            {"error": "initialize_replay_failed", "replacement_exit_code": None},
        )
        # The reserved failure stays internal even when the reload's own reply has
        # already gone out: an error response with a reserved id would answer a
        # request the host never made.
        time.sleep(0.1)
        self.assertFalse(any(
            str(m.get("id")).startswith("__dayz_mcp_supervisor_") for m in self.host.messages()
        ))

    def test_reload_does_not_announce_success_when_the_replacement_dies_mid_replay(self) -> None:
        # The replay answer arrived and the initialized notification was written
        # "successfully", but the replacement's transport died while those bytes were
        # in flight. The reload must report the bring-up as failed, not a success the
        # very next call would contradict with worker_died.
        self.start()
        self.handshake()
        death_pending = threading.Event()
        death_marked = threading.Event()
        base_log = self.logs.append

        def notice_death(line: str) -> None:
            base_log(line)
            if "transport failed" in line:
                death_marked.set()

        self.supervisor._log = notice_death

        dying = [True]

        def dying_spawn() -> FakeWorker:
            if not dying[0]:
                return self._spawn()
            dying[0] = False
            replacement = _DyingAtInitializedWorker(
                2000, death_pending=death_pending, auto_answer=self.auto_answer
            )
            replacement.stdin = _FlushWaitsForDeathStdin(
                replacement.stdin, death_pending, death_marked
            )
            self.workers.append(replacement)
            return replacement

        self.supervisor._spawn = dying_spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(result_text(message)["error"], "initialize_replay_failed")
        # The dead replacement is retired and parked: the next call starts a new
        # worker and is served there, never by the generation that died.
        dead = self.workers[-1]
        self.assertTrue(dead.stdin_closed.is_set())
        self.supervisor.handle_host_line(self._call(8))
        self.assertEqual(len(self.workers), 3)
        fresh = self.workers[-1]
        fresh.wait_for_sent(lambda m: m.get("id") == 8)
        fresh.answer(8, {"ok": True})
        self.assertEqual(
            self.host.wait_for(lambda m: m.get("id") == 8)["result"], {"ok": True}
        )
        self.assertFalse(any(m.get("id") == 8 for m in dead.sent))

    @slow_test
    def test_a_live_worker_drain_timeout_does_not_fail_the_generation(self) -> None:
        # A worker whose stdout stays open and whose call cannot drain keeps the
        # drain_timeout refusal; it is not mistaken for a dead transport.
        worker = self.start()
        self.handshake()
        self.supervisor.handle_host_line(self._call(50))
        worker.wait_for_sent(lambda m: m.get("id") == 50)
        self.supervisor.handle_host_line(reload_call(11))
        message = self.host.wait_for(lambda m: m.get("id") == 11)
        self.assertTrue(message["result"]["isError"])
        payload = result_text(message)
        self.assertEqual(payload["error"], "drain_timeout")
        self.assertEqual(payload["still_in_flight"], ["50"])
        # The live worker is still the one serving: a fresh call goes through.
        self.supervisor.handle_host_line(self._call(51))
        worker.wait_for_sent(lambda m: m.get("id") == 51)
        worker.answer(51, {"ok": True})
        answered = self.host.wait_for(lambda m: m.get("id") == 51)
        # relayed verbatim from the live worker, not answered from the supervisor
        self.assertEqual(answered["result"], {"ok": True})


class _LateRecycleThreading:
    """threading as mcp_supervisor sees it, with the recycle's thread held before it runs."""

    def __init__(self, release: threading.Event) -> None:
        self._release = release

    def __getattr__(self, name: str) -> object:
        return getattr(threading, name)

    def Thread(self, *, target, args=(), daemon=None, name=None) -> threading.Thread:  # noqa: N802
        if name != "dayz-mcp-recycle":
            return threading.Thread(target=target, args=args, daemon=daemon, name=name)

        def late() -> None:
            self._release.wait(DEADLINE_S)
            target(*args)

        return threading.Thread(target=late, daemon=daemon, name=name)


class _WatchedLock:
    """An RLock that names each thread that had to wait for it."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.waited: queue.Queue[str] = queue.Queue()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if self._lock.acquire(blocking=False):
            return True
        self.waited.put(threading.current_thread().name)
        return self._lock.acquire(blocking, timeout)

    __enter__ = acquire

    def release(self) -> None:
        self._lock.release()

    def __exit__(self, *exc_info: object) -> None:
        self._lock.release()

    # What threading.Condition takes from an RLock; locked() since Python 3.14.
    def locked(self) -> bool:
        return self._lock.locked()

    def _is_owned(self) -> bool:
        return self._lock._is_owned()

    def _release_save(self) -> object:
        return self._lock._release_save()

    def _acquire_restore(self, state: object) -> None:
        self._lock._acquire_restore(state)


class IdleRetirementTest(SupervisorTestBase):
    """A worker idle for the idle timeout is retired until the host speaks (inbox d345).

    A host that keeps the stdin of a finished thread open kept the worker, and its
    launcher, alive for the life of the host. The clock runs ahead of real time, so
    the supervisor's own waits still end.
    """

    def setUp(self) -> None:
        super().setUp()
        self.ahead_s = 0.0
        self.supervisor = self._supervisor(60.0)
        # The fake workers' pids can be real processes: no test here may kill a tree.
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        refuse = patch.object(module, "terminate_tree", side_effect=AssertionError("terminate_tree"))
        refuse.start()
        self.addCleanup(refuse.stop)

    def _supervisor(self, idle_timeout_s: float) -> Supervisor:
        return Supervisor(
            spawn=self._spawn,
            out_stream=self.host,
            log=self.logs.append,
            monotonic=self._clock,
            drain_timeout_s=0.5,
            stdin_close_grace_s=0.5,
            replay_timeout_s=1.0,
            heartbeat_timeout_s=0.5,
            idle_timeout_s=idle_timeout_s,
        )

    def _clock(self) -> float:
        # Real time in whole 1/1024 s, so adding ahead_s is exact: with no tick
        # between two reads, the idle time read is the time added. On Windows
        # before Python 3.13 time.monotonic() ticks every 15.6 ms, and
        # (t + 110.0) - (t + 50.0) could read just under 60.0: a test that stepped
        # exactly to the timeout saw the worker kept (CI of #256, Python 3.11).
        return math.floor(time.monotonic() * 1024) / 1024 + self.ahead_s

    def _handshake(self) -> None:
        self.handshake()
        # The initialize answer is activity: let it land before the clock moves.
        self.host.wait_for(lambda m: m.get("id") == 1)

    def _call(self, ident: object) -> bytes:
        return (
            json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                        "params": {"name": "ping"}}) + "\n"
        ).encode("utf-8")

    def test_an_idle_worker_is_retired_and_the_next_host_line_starts_one(self) -> None:
        first = self.start()
        self._handshake()

        self.ahead_s += 59.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.assertFalse(first.stdin_closed.is_set())
        self.ahead_s += 1.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.assertTrue(first.stdin_closed.is_set())
        self.assertFalse(self.supervisor.park_if_idle())
        # Nothing starts until the host speaks.
        self.assertEqual(len(self.workers), 1)

        self.supervisor.handle_host_line(self._call(9))
        self.assertEqual(len(self.workers), 2)
        second = self.workers[1]
        second.wait_for_sent(lambda m: m.get("id") == 9)
        self.assertEqual(
            [(m.get("id"), m.get("method")) for m in second.sent],
            [
                (REPLAY_ID, "initialize"),
                (None, "notifications/initialized"),
                (9, "tools/call"),
            ],
        )
        self.host.wait_for(lambda m: m.get("method") == "notifications/tools/list_changed")
        second.answer(9, {"ok": True})
        self.assertEqual(self.host.wait_for(lambda m: m.get("id") == 9)["result"], {"ok": True})
        self.assertNotIn(9, [m.get("id") for m in first.sent])
        self.assertTrue(any("idle for 60 s" in line for line in self.logs), self.logs)

        # The new worker serves the next lines, and is retired in its turn.
        self.supervisor.handle_host_line(self._call(10))
        second.wait_for_sent(lambda m: m.get("id") == 10)
        second.answer(10, {"ok": True})
        self.host.wait_for(lambda m: m.get("id") == 10)
        self.assertEqual(len(self.workers), 2)
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.assertTrue(second.stdin_closed.is_set())

    def test_a_call_in_flight_keeps_the_worker_and_idle_counts_from_its_answer(self) -> None:
        worker = self.start()
        self._handshake()
        self.supervisor.handle_host_line(self._call(9))
        worker.wait_for_sent(lambda m: m.get("id") == 9)

        self.ahead_s += 600.0
        self.assertFalse(self.supervisor.park_if_idle())
        worker.answer(9, {"ok": True})
        self.host.wait_for(lambda m: m.get("id") == 9)

        self.ahead_s += 59.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.assertFalse(worker.stdin_closed.is_set())
        self.ahead_s += 1.0
        self.assertTrue(self.supervisor.park_if_idle())

    def test_a_host_line_counts_as_activity(self) -> None:
        worker = self.start()
        self._handshake()
        self.ahead_s += 50.0
        self.supervisor.handle_host_line(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})
             + "\n").encode("utf-8")
        )
        worker.wait_for_sent(lambda m: m.get("method") == "notifications/roots/list_changed")

        self.ahead_s += 59.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.ahead_s += 1.0
        self.assertTrue(self.supervisor.park_if_idle())

    def test_zero_keeps_the_worker_for_the_life_of_the_host(self) -> None:
        self.supervisor = self._supervisor(0.0)
        worker = self.start()
        self._handshake()
        self.ahead_s += 10 * 24 * 3600.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.assertFalse(worker.stdin_closed.is_set())

    def test_a_worker_without_a_handshake_to_replay_is_kept(self) -> None:
        worker = self.start()
        self.ahead_s += 3600.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.assertFalse(worker.stdin_closed.is_set())

    def test_a_dead_worker_is_left_for_the_reload(self) -> None:
        # Its calls are answered worker_died until server_reload, as before.
        worker = self.start()
        self._handshake()
        worker.stdout.close()
        deadline = time.monotonic() + DEADLINE_S
        while not any("transport failed" in line for line in self.logs):
            self.assertLess(time.monotonic(), deadline, self.logs)
            time.sleep(0.005)
        self.ahead_s += 3600.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.assertEqual(len(self.workers), 1)

    @slow_test
    def test_a_host_line_during_the_retirement_waits_for_it(self) -> None:
        events: list[str] = []
        stubborn = FakeWorker(9999, exit_on_stdin_close=False)
        self.workers.append(stubborn)
        self.supervisor._spawn = lambda: stubborn  # type: ignore[method-assign]
        self.supervisor.start_worker()
        self._handshake()

        def spawn() -> FakeWorker:
            events.append("spawned")
            return self._spawn()

        release = threading.Event()

        def slow_tree(process: object, log: object) -> None:
            release.wait(DEADLINE_S)
            events.append("killed")
            stubborn.kill()

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        import dayz_mcp.mcp_supervisor as module

        original = module.terminate_tree
        module.terminate_tree = slow_tree
        try:
            self.ahead_s += 60.0
            parking = threading.Thread(target=self.supervisor.park_if_idle)
            parking.start()
            self.assertTrue(stubborn.stdin_closed.wait(DEADLINE_S))
            line = threading.Thread(
                target=self.supervisor.handle_host_line, args=(self._call(9),)
            )
            line.start()
            line.join(0.2)
            # It waits for the old worker to go rather than start one beside it.
            self.assertTrue(line.is_alive())
            self.assertEqual(events, [])
            release.set()
            parking.join(DEADLINE_S)
            line.join(DEADLINE_S)
        finally:
            release.set()
            module.terminate_tree = original
        self.assertEqual(events, ["killed", "spawned"])
        self.workers[-1].wait_for_sent(lambda m: m.get("id") == 9)
        self.assertNotIn(9, [m.get("id") for m in stubborn.sent])

    def test_no_worker_is_retired_while_a_host_line_is_routed(self) -> None:
        worker = self.start()
        self._handshake()
        routing = threading.Event()
        release = threading.Event()
        route = self.supervisor._route_host_line

        def slow_route(raw: bytes) -> None:
            routing.set()
            release.wait(DEADLINE_S)
            route(raw)

        self.supervisor._route_host_line = slow_route  # type: ignore[method-assign]
        line = threading.Thread(
            target=self.supervisor.handle_host_line,
            args=((json.dumps({"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})
                   + "\n").encode("utf-8"),),
        )
        line.start()
        try:
            self.assertTrue(routing.wait(DEADLINE_S))
            self.ahead_s += 60.0
            self.assertFalse(self.supervisor.park_if_idle())
        finally:
            release.set()
            line.join(DEADLINE_S)
        self.assertFalse(worker.stdin_closed.is_set())
        self.assertTrue(self.supervisor.park_if_idle())

    def test_a_worker_that_cannot_start_answers_the_line_and_the_next_one_tries_again(self) -> None:
        from unittest.mock import patch

        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

        def no_spawn() -> FakeWorker:
            raise OSError("no interpreter")

        self.supervisor._spawn = no_spawn  # type: ignore[method-assign]
        before = set(threading.enumerate())
        with patch.object(threading, "excepthook") as raised:
            self.supervisor.handle_host_line(self._call(9))
            # The thread that was to read it ends too, and quietly.
            for thread in set(threading.enumerate()) - before:
                thread.join(DEADLINE_S)
                self.assertFalse(thread.is_alive(), thread.name)
        raised.assert_not_called()
        self.assertEqual(result_text(self.host.wait_for(lambda m: m.get("id") == 9))["error"], "worker_died")
        self.assertTrue(any("no worker could be started" in line for line in self.logs), self.logs)

        self.supervisor._spawn = self._spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(self._call(10))
        self.assertEqual(len(self.workers), 2)
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 10)

    def test_a_worker_that_no_thread_can_read_is_one_that_cannot_start(self) -> None:
        # Short of memory, the system can allow the process and refuse the thread. That
        # ended the supervisor, and with it the session's server.
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        with patch.object(module, "threading", _RefusingThreading("dayz-mcp-pump-2")):
            self.supervisor.handle_host_line(self._call(9))
        self.assertEqual(result_text(self.host.wait_for(lambda m: m.get("id") == 9))["error"], "worker_died")
        self.assertEqual(len(self.workers), 1)
        self.supervisor.handle_host_line(self._call(10))
        self.assertEqual(len(self.workers), 2)
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 10)

    def test_a_worker_that_gets_no_memory_is_one_that_cannot_start(self) -> None:
        # The buffers of its pipes raise MemoryError, and that ended the supervisor too.
        from unittest.mock import patch

        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        with patch.object(self.supervisor, "_spawn", side_effect=MemoryError):
            self.supervisor.handle_host_line(self._call(9))
        self.assertEqual(result_text(self.host.wait_for(lambda m: m.get("id") == 9))["error"], "worker_died")
        self.supervisor.handle_host_line(self._call(10))
        self.assertEqual(len(self.workers), 2)
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 10)

    def test_a_request_of_the_workers_keeps_it_until_the_host_answers(self) -> None:
        # Review F2 of #255: the answer has to reach the worker that asked.
        worker = self.start()
        self._handshake()
        worker.push_raw(b'{"jsonrpc":"2.0","id":"w-1","method":"ping"}\n')
        self.host.wait_for(lambda m: m.get("id") == "w-1")
        self.ahead_s += 600.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.supervisor.handle_host_line(b'{"jsonrpc":"2.0","id":"w-1","result":{}}\n')
        self.assertEqual(
            worker.wait_for_sent(lambda m: m.get("id") == "w-1"),
            {"jsonrpc": "2.0", "id": "w-1", "result": {}},
        )
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.assertEqual(len(self.workers), 1)

    def test_a_request_answered_before_its_relay_returns_does_not_keep_the_worker(self) -> None:
        # The request is counted before it reaches the host, which can answer at once.
        worker = self.start()
        self._handshake()
        write = self.host.write

        def answer_at_once(raw: bytes) -> None:
            write(raw)
            if b'"method":"ping"' in raw:
                self.supervisor.handle_host_line(b'{"jsonrpc":"2.0","id":"w-2","result":{}}\n')

        self.host.write = answer_at_once  # type: ignore[method-assign]
        worker.push_raw(b'{"jsonrpc":"2.0","id":"w-2","method":"ping"}\n')
        # The pump relays in order: once this line is out, the ping's turn is over.
        worker.push_raw(b'{"jsonrpc":"2.0","method":"notifications/message","params":{}}\n')
        self.host.wait_for(lambda m: m.get("method") == "notifications/message")
        self.assertEqual(worker.wait_for_sent(lambda m: m.get("id") == "w-2")["result"], {})
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

    def test_a_request_the_worker_sends_while_it_is_retired_is_not_forwarded(self) -> None:
        # Review F7 of #255: sent between the decision and the close of its stdin, its
        # answer would have reached the next worker.
        worker = self.start()
        self._handshake()
        deciding = threading.Event()
        release = threading.Event()

        def held_log(line: str) -> None:
            self.logs.append(line)
            if "retired until the next host line" in line:
                deciding.set()
                release.wait(DEADLINE_S)

        self.supervisor._log = held_log  # type: ignore[method-assign]
        self.ahead_s += 60.0
        parking = threading.Thread(target=self.supervisor.park_if_idle)
        parking.start()
        try:
            self.assertTrue(deciding.wait(DEADLINE_S))
            self.assertFalse(worker.stdin_closed.is_set())
            worker.push_raw(b'{"jsonrpc":"2.0","id":"w-3","method":"ping"}\n')
            # The pump relays in order: once this line is out, the ping's turn is over.
            worker.push_raw(b'{"jsonrpc":"2.0","method":"notifications/message","params":{}}\n')
            self.host.wait_for(lambda m: m.get("method") == "notifications/message")
        finally:
            release.set()
            parking.join(DEADLINE_S)
        self.assertTrue(worker.stdin_closed.is_set())
        self.assertNotIn("w-3", [m.get("id") for m in self.host.messages()])
        self.assertTrue(any("not forwarded" in line for line in self.logs), self.logs)

    def test_a_request_that_waits_out_the_decision_is_not_forwarded(self) -> None:
        # Review F7 of #255, the other order: the pump has the line before the decision
        # and the hold that counts it after, so a mark read before that hold lets it by.
        watched = _WatchedLock()
        self.supervisor._state = threading.Condition(watched)
        worker = self.start()
        self._handshake()
        pump = self.supervisor._current.pump
        self.ahead_s += 60.0
        with self.supervisor._state:
            worker.push_raw(b'{"jsonrpc":"2.0","id":"w-4","method":"ping"}\n')
            while watched.waited.get(timeout=DEADLINE_S) != pump.name:
                pass
            self.assertTrue(self.supervisor.park_if_idle())
        pump.join(DEADLINE_S)
        self.assertFalse(pump.is_alive())
        self.assertNotIn("w-4", [m.get("id") for m in self.host.messages()])
        self.assertTrue(any("not forwarded" in line for line in self.logs), self.logs)

    def test_a_reload_whose_thread_cannot_start_leaves_no_recycle_reserved(self) -> None:
        # Review F9 of #255: the reservation turned every later call away and kept the
        # worker from being retired.
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        worker = self.start()
        self._handshake()
        with patch.object(module, "threading", _RefusingThreading("dayz-mcp-recycle")):
            self.supervisor.handle_host_line(reload_call(7))
        # The exception used to go on and end the supervisor.
        self.assertEqual(
            result_text(self.host.wait_for(lambda m: m.get("id") == 7)),
            {"error": "worker_start_failed", "os_error": errno.EAGAIN},
        )
        self.supervisor.handle_host_line(self._call(9))
        worker.wait_for_sent(lambda m: m.get("id") == 9)
        worker.answer(9, {"ok": True})
        self.host.wait_for(lambda m: m.get("id") == 9)
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

    def test_no_worker_is_retired_between_a_reload_request_and_its_recycle(self) -> None:
        # Review F3 and F4 of #255: the recycle's thread can start after the timeout.
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        first = self.start()
        self._handshake()
        release = threading.Event()
        with patch.object(module, "threading", _LateRecycleThreading(release)):
            self.supervisor.handle_host_line(reload_call(7))
            self.ahead_s += 60.0
            self.assertFalse(self.supervisor.park_if_idle())
            self.assertFalse(first.stdin_closed.is_set())
            release.set()
            reply = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertEqual(result_text(reply)["status"], "recycled")
        self.supervisor.handle_host_line(self._call(9))
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 9)
        self.assertEqual(len(self.workers), 2)

    def test_a_reload_after_a_failed_wake_leaves_one_worker(self) -> None:
        # The line could start no worker, its reload starts one, and the next line
        # must not start another beside it (review F3 of #255).
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        failures = [OSError("no interpreter")]

        def second_spawn_works() -> FakeWorker:
            if failures:
                raise failures.pop()
            return self._spawn()

        self.supervisor._spawn = second_spawn_works  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(10))
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 10))
        self.assertEqual((answer["status"], answer["generation"]), ("recycled", 2))
        self.supervisor.handle_host_line(self._call(11))
        self.workers[1].wait_for_sent(lambda m: m.get("id") == 11)
        self.assertEqual(len(self.workers), 2)

    def test_a_wake_whose_worker_dies_in_the_replay_announces_nothing(self) -> None:
        # Review F5 of #255: the line gets the dead worker's answer, and the host is
        # not told of a catalogue that no worker serves.
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

        def dying_spawn() -> FakeWorker:
            replacement = FakeWorker(2000, auto_answer=self.auto_answer)
            replacement.stdout.close()
            self.workers.append(replacement)
            return replacement

        self.supervisor._spawn = dying_spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(self._call(9))
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 9))
        self.assertEqual((answer["error"], answer["generation"]), ("worker_died", 2))
        self.assertNotIn(
            "notifications/tools/list_changed", [m.get("method") for m in self.host.messages()]
        )
        self.assertFalse(any(m.get("id") == 9 for m in self.workers[-1].sent))

    def test_a_line_after_a_wake_whose_worker_died_in_the_replay_tries_again(self) -> None:
        # Review R1 (P1): the wake left the supervisor unparked and pointed at the dead
        # generation, so every later line answered worker_died for the session's life.
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

        dying = [True]

        def flaky_spawn() -> FakeWorker:
            replacement = self._spawn()
            if dying[0]:
                replacement.stdout.close()
            return replacement

        self.supervisor._spawn = flaky_spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(self._call(9))
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 9))
        self.assertEqual((answer["error"], answer["generation"]), ("worker_died", 2))

        # The failure was transient: the next line must start a worker, not meet the
        # dead one again.
        dying[0] = False
        self.supervisor.handle_host_line(self._call(10))
        self.assertEqual(len(self.workers), 3)
        third = self.workers[2]
        third.wait_for_sent(lambda m: m.get("id") == 10)
        third.answer(10, {"ok": True})
        self.assertEqual(self.host.wait_for(lambda m: m.get("id") == 10)["result"], {"ok": True})

    @slow_test
    def test_a_wake_whose_replay_times_out_retires_that_worker_and_parks_again(self) -> None:
        # Review R1 (P1): a replay that timed out left a live worker without
        # notifications/initialized, and the line's tools/call was written into it.
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.supervisor._wake_timeout_s = 0.05

        silent = [True]

        def quiet_spawn() -> FakeWorker:
            replacement = FakeWorker(
                2000 + len(self.workers), auto_answer=self.auto_answer and not silent[0]
            )
            self.workers.append(replacement)
            return replacement

        self.supervisor._spawn = quiet_spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(self._call(9))
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 9))
        self.assertEqual(answer["error"], "worker_died")
        woken = self.workers[-1]
        self.assertTrue(woken.stdin_closed.is_set(), "the uninitialized worker must be retired")
        self.assertNotIn(9, [m.get("id") for m in woken.sent])
        self.assertTrue(self.supervisor._parked)

        # Parked again: the next line tries a wake of its own and is served.
        silent[0] = False
        self.supervisor.handle_host_line(self._call(10))
        self.assertEqual(len(self.workers), 3)
        second = self.workers[2]
        second.wait_for_sent(lambda m: m.get("id") == 10)
        second.answer(10, {"ok": True})
        self.assertEqual(self.host.wait_for(lambda m: m.get("id") == 10)["result"], {"ok": True})

    def _new_worker_silent_for(self, seconds: float) -> FakeWorker:
        """The next worker, once the wait for its answer has seen that time go by."""
        deadline = time.monotonic() + DEADLINE_S
        while len(self.workers) < 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)
        slow = self.workers[1]
        slow.wait_for_sent(lambda m: m.get("id") == REPLAY_ID)
        looked = threading.Event()

        def clock() -> float:
            looked.set()
            return self._clock()

        self.ahead_s += seconds
        self.supervisor._monotonic = clock
        with self.supervisor._state:
            self.supervisor._state.notify_all()
        self.assertTrue(looked.wait(DEADLINE_S))
        return slow

    def test_a_wake_waits_for_a_start_that_takes_40_s(self) -> None:
        # Of 367 starts on a busy machine 13 took over 15 s, up to 38 s. No lease is
        # running out here, and the call that woke the worker must not fail for it.
        self.supervisor._replay_timeout_s = 15.0
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.auto_answer = False
        line = threading.Thread(target=self.supervisor.handle_host_line, args=(self._call(9),))
        line.start()
        slow = self._new_worker_silent_for(40.0)
        slow.answer(REPLAY_ID, {"ok": True})
        line.join(DEADLINE_S)
        self.assertFalse(line.is_alive())
        slow.wait_for_sent(lambda m: m.get("id") == 9)

    def test_a_reload_after_a_wake_that_failed_has_no_worker_to_renew_with(self) -> None:
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.supervisor._wake_timeout_s = 0.05
        self.supervisor._replay_timeout_s = DEADLINE_S
        # The one that is woken says nothing; the reload's own is fine.
        answers = iter((False, True))

        def spawn() -> FakeWorker:
            self.auto_answer = next(answers)
            return self._spawn()

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(7))
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 7))
        self.assertEqual((answer["status"], answer["generation"]), ("recycled", 3))
        self.assertEqual(answer["lease_heartbeat"], "worker_died")

    def _reload_a_start_that_takes(self, seconds: float) -> FakeWorker:
        self.supervisor._replay_timeout_s = REPLAY_TIMEOUT_S
        self.start()
        self._handshake()
        self.auto_answer = False
        self.supervisor.handle_host_line(reload_call(7))
        return self._new_worker_silent_for(seconds)

    def test_a_reload_waits_for_a_start_that_takes_40_s(self) -> None:
        # Longer than any of those 367. The lease was renewed right before it.
        slow = self._reload_a_start_that_takes(40.0)
        slow._auto_answer = True
        slow.answer(REPLAY_ID, {"ok": True})
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 7))
        self.assertEqual(answer["status"], "recycled")

    def test_a_reload_gives_up_on_a_start_while_the_lease_has_time_left(self) -> None:
        slow = self._reload_a_start_that_takes(REPLAY_TIMEOUT_S)
        answer = result_text(self.host.wait_for(lambda m: m.get("id") == 7))
        self.assertEqual(answer["error"], "initialize_replay_failed")
        self.assertTrue(slow.stdin_closed.is_set())
        # Since the beat: the longest retirement, and then this wait.
        self.assertGreaterEqual(SESSION_TTL_S - RETIRE_TIMEOUT_S - REPLAY_TIMEOUT_S, 40.0)

    @slow_test
    def test_run_watches_for_idleness_only_with_a_timeout(self) -> None:
        for idle_timeout_s, polls in ((0.0, []), (8.0, [5.0]), (60.0, [15.0]), (3600.0, [60.0])):
            with self.subTest(idle_timeout_s=idle_timeout_s):
                self.supervisor = self._supervisor(idle_timeout_s)
                watched: list[float] = []
                started = threading.Event()

                def watch(poll_s: float) -> None:
                    watched.append(poll_s)
                    started.set()

                self.supervisor._watch_idle = watch  # type: ignore[method-assign]
                host_stdin = _BlockingLines()
                host_stdin.close()
                self.supervisor.run(host_stdin)
                self.assertEqual(started.wait(DEADLINE_S if polls else 0.1), bool(polls))
                self.assertEqual(watched, polls)

    @slow_test
    def test_the_watch_ends_with_the_host(self) -> None:
        checks: list[bool] = []
        self.supervisor.park_if_idle = lambda: checks.append(True) or False  # type: ignore[method-assign]
        watch = threading.Thread(target=self.supervisor._watch_idle, args=(0.01,))
        watch.start()
        deadline = time.monotonic() + DEADLINE_S
        # It keeps looking until the host goes.
        while len(checks) < 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)
        host_stdin = _BlockingLines()
        host_stdin.close()
        self.supervisor.run(host_stdin)
        watch.join(DEADLINE_S)
        self.assertFalse(watch.is_alive())


class SupervisedEntryTest(unittest.TestCase):
    def test_only_a_supervised_client_retires_its_worker_for_idleness(self) -> None:
        # An embedded worker owns the port and has its own idle watchdog.
        from unittest.mock import patch

        from dayz_mcp import server

        for mode, expected in (("--client", 120.0), ("--embedded", 0.0)):
            with self.subTest(mode=mode):
                argv = ["--keyfile", "dummy.key", mode, "--supervised", "--idle-timeout", "120"]
                with patch.object(server, "run_supervisor", return_value=0) as supervise:
                    self.assertEqual(server.run(argv), 0)
                supervise.assert_called_once_with(argv, idle_timeout_s=expected)

    def test_the_supervisor_gets_the_idle_timeout(self) -> None:
        # Never less than the lease lasts after the last call: a worker retired sooner
        # could leave one that still runs, and the next worker refuses the carrier it
        # left (review F6 of #255). Never more than the worker cap either: a registered
        # 1800 s --idle-timeout also governs the daemon, not just the worker.
        import io
        from unittest.mock import patch

        from dayz_mcp import server, session_handoff, supervisor_entry

        floor = server.SESSION_TTL_S + 5.0
        cap = supervisor_entry.WORKER_IDLE_RETIREMENT_S
        self.assertGreaterEqual(floor - session_handoff.MAX_HANDOFF_AGE_S, 5.0)
        for given, expected in ((60.0, floor), (floor, floor), (cap, cap), (1800.0, cap), (0.0, 0.0)):
            with self.subTest(idle_timeout_s=given):
                # The runner's stdout can be a StringIO, which has no buffer (CI on #255).
                stdio = {name: io.TextIOWrapper(io.BytesIO()) for name in ("stdin", "stdout")}
                # Supervisor lives in supervisor_entry now; server re-exports it.
                with patch.object(supervisor_entry, "Supervisor") as supervisor, patch.multiple(server.sys, **stdio):
                    self.assertEqual(server.run_supervisor(["--client"], idle_timeout_s=given), 0)
                self.assertEqual(supervisor.call_args.kwargs["idle_timeout_s"], expected)


_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
# What Claude Code 2.1.358 sends with every request of a 2026-07-28 session.
_MODERN_META = {
    _VERSION_KEY: "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "claude-code", "version": "2.1.358"},
    "io.modelcontextprotocol/clientCapabilities": {"roots": {"listChanged": True}},
}


def _reload(ident: object, meta: dict | None) -> bytes:
    params: dict = {"name": RELOAD_TOOL_NAME, "arguments": {}}
    if meta is not None:
        params["_meta"] = meta
    return (
        json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": params}) + "\n"
    ).encode("utf-8")


def _modern(ident: object, method: str, **params: object) -> bytes:
    # A call also carries keys that are its own, not the session's.
    meta = {**_MODERN_META, "progressToken": ident} if method == "tools/call" else _MODERN_META
    return (
        json.dumps({"jsonrpc": "2.0", "id": ident, "method": method,
                    "params": {**params, "_meta": meta}}) + "\n"
    ).encode("utf-8")


class ReloadEraTest(SupervisorTestBase):
    """server_reload whatever the request carries: the handshake decides, when there is one."""

    def _assert_recycled(self, ident: int) -> dict:
        message = self.host.wait_for(lambda m: m.get("id") == ident)
        self.assertFalse(message["result"]["isError"], message)
        self.assertEqual(result_text(message)["status"], "recycled")
        self.assertEqual(len(self.workers), 2)
        self.assertTrue(self.workers[0].stdin_closed.is_set())
        return message

    def test_a_modern_reload_after_a_legacy_handshake_replays_that_handshake(self) -> None:
        self.start()
        self.handshake()
        self.supervisor.handle_host_line(_reload(11, _MODERN_META))
        self._assert_recycled(11)
        self.assertEqual(
            [(m.get("id"), m.get("method")) for m in self.workers[1].sent][:2],
            [(REPLAY_ID, "initialize"), (None, "notifications/initialized")],
        )

    def test_a_modern_reload_with_no_line_before_it_recycles(self) -> None:
        # Its own _meta is all the new worker needs.
        self.start()
        self.supervisor.handle_host_line(_reload(11, _MODERN_META))
        self._assert_recycled(11)

    def test_a_legacy_reload_still_recycles_even_with_unrelated_meta(self) -> None:
        self.start()
        self.handshake()
        self.supervisor.handle_host_line(_reload(7, {"progressToken": "t"}))
        message = self._assert_recycled(7)
        self.assertNotIn("resultType", message["result"])

    def test_a_plain_legacy_reload_still_recycles(self) -> None:
        self.start()
        self.handshake()
        self.supervisor.handle_host_line(reload_call(8))
        self._assert_recycled(8)


class ModernSessionTest(SupervisorTestBase):
    """A 2026-07-28 host sends no initialize; its worker is retired and renewed all the same.

    The lines are those of Claude Code 2.1.358: a server/discover probe, then requests
    that carry their version, client and capabilities in params._meta.
    """

    def setUp(self) -> None:
        super().setUp()
        self.ahead_s = 0.0
        self.supervisor = Supervisor(
            spawn=self._spawn,
            out_stream=self.host,
            log=self.logs.append,
            # Whole 1/1024 s: see IdleRetirementTest._clock.
            monotonic=lambda: math.floor(time.monotonic() * 1024) / 1024 + self.ahead_s,
            drain_timeout_s=0.5,
            stdin_close_grace_s=0.5,
            replay_timeout_s=1.0,
            heartbeat_timeout_s=0.5,
            idle_timeout_s=60.0,
        )

    def _discover(self) -> FakeWorker:
        worker = self.start()
        self.supervisor.handle_host_line(_modern("server-discover-probe-1", "server/discover"))
        worker.wait_for_sent(lambda m: m.get("method") == "server/discover")
        worker.answer("server-discover-probe-1", {"supportedVersions": ["2026-07-28"]})
        self.host.wait_for(lambda m: m.get("id") == "server-discover-probe-1")
        return worker

    def _call(self, ident: int) -> None:
        self.supervisor.handle_host_line(_modern(ident, "tools/call", name="ping", arguments={}))

    def _served_by(self, worker: FakeWorker, ident: int) -> None:
        worker.wait_for_sent(lambda m: m.get("id") == ident)
        worker.answer(ident, {"by": worker.pid})
        answer = self.host.wait_for(lambda m: m.get("id") == ident)
        self.assertEqual(answer["result"], {"by": worker.pid})

    def _park(self) -> None:
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

    def _reload_answer(self, ident: int) -> dict:
        self.supervisor.handle_host_line(_reload(ident, _MODERN_META))
        answer = self.host.wait_for(lambda m: m.get("id") == ident)
        _wait_for_the_reload_to_end()
        return answer

    def _assert_asked_as_the_host(self, worker: FakeWorker) -> None:
        """The first thing a new worker is asked, and what the host sees of it: nothing."""
        self.assertEqual(
            worker.sent[0],
            {"jsonrpc": "2.0", "id": REPLAY_ID, "method": "server/discover",
             "params": {"_meta": _MODERN_META}},
        )
        self.assertNotIn(REPLAY_ID, [m.get("id") for m in self.host.messages()])
        # The spec has no unrequested notification of a changed catalogue.
        self.assertEqual([m["method"] for m in self.host.messages() if "method" in m], [])

    def test_an_idle_worker_is_retired_and_a_new_one_answers_the_next_request(self) -> None:
        first = self._discover()
        self._call(0)
        self._served_by(first, 0)

        self.ahead_s += 59.0
        self.assertFalse(self.supervisor.park_if_idle())
        self.assertFalse(first.stdin_closed.is_set())
        self.ahead_s += 1.0
        self.assertTrue(self.supervisor.park_if_idle())
        self.assertTrue(first.stdin_closed.is_set())
        self.assertEqual(len(self.workers), 1)

        self._call(1)
        self.assertEqual(len(self.workers), 2)
        self._served_by(self.workers[1], 1)
        self._assert_asked_as_the_host(self.workers[1])
        self.assertEqual([m["id"] for m in self.workers[1].sent], [REPLAY_ID, 1])
        self.assertNotIn(1, [m.get("id") for m in first.sent])
        self._park()
        self.assertTrue(self.workers[1].stdin_closed.is_set())

    def test_server_reload_renews_the_worker(self) -> None:
        first = self._discover()
        answer = self._reload_answer(1)
        payload = result_text(answer)
        self.assertEqual((payload.get("status"), payload.get("generation")), ("recycled", 2), payload)
        # The supervisor writes this result itself; a 2026-07-28 one has a type.
        self.assertEqual(answer["result"]["resultType"], "complete")
        self.assertTrue(first.stdin_closed.is_set())
        self._assert_asked_as_the_host(self.workers[1])
        self._call(2)
        self._served_by(self.workers[1], 2)

    def test_server_reload_of_a_parked_session_starts_one_worker(self) -> None:
        # The one that the call itself wakes serves the sources on disk now.
        self._discover()
        self._park()

        def spawn() -> FakeWorker:
            self.ahead_s += 3.0
            return self._spawn()

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        payload = result_text(self._reload_answer(1))
        self.assertGreaterEqual(payload.pop("elapsed_s"), 3.0)
        # What is said of the lease is this worker's word: the fake answers {"ok": true}.
        self.workers[1].wait_for_sent(_is_beat)
        self.assertEqual(
            payload,
            {"status": "recycled", "generation": 2, "launcher_pid": self.workers[1].pid,
             "supervisor_pid": os.getpid(), "lease_heartbeat": "not_renewed",
             "lease_heartbeat_reason": "unknown_answer"},
        )
        self._assert_asked_as_the_host(self.workers[1])
        self._call(2)
        self._served_by(self.workers[1], 2)
        self.assertEqual(len(self.workers), 2)

    def test_a_reload_whose_woken_worker_dies_at_once_starts_another(self) -> None:
        class GoneAtTheBeat(FakeWorker):
            def record(self, raw: bytes) -> None:
                if _is_beat(json.loads(raw)):
                    self.stdout.close()
                    return
                super().record(raw)

        self._discover()
        self._park()

        def spawn() -> FakeWorker:
            if len(self.workers) > 1:
                return self._spawn()
            self.workers.append(GoneAtTheBeat(1001))
            return self.workers[-1]

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        payload = result_text(self._reload_answer(1))
        self.assertEqual((payload.get("status"), payload.get("generation")), ("recycled", 3), payload)
        self._call(2)
        self._served_by(self.workers[2], 2)

    def test_a_reload_that_woke_a_worker_does_not_hold_the_host_for_a_slow_renewal(self) -> None:
        # Nothing else of the host's is read meanwhile: not a renewal of the client's own
        # either, which it may have sent behind the reload with the lease about to run out.
        class SilentAtTheBeat(FakeWorker):
            def record(self, raw: bytes) -> None:
                if not _is_beat(json.loads(raw)):
                    super().record(raw)

        self._discover()
        self._park()
        self.supervisor._spawn = (  # type: ignore[method-assign]
            lambda: self.workers.append(SilentAtTheBeat(1001)) or self.workers[-1]
        )
        now = [self.supervisor._monotonic()]

        def clock() -> float:
            now[0] += 0.1  # it moves only as the supervisor waits
            return now[0]

        self.supervisor._monotonic = clock
        self.supervisor._heartbeat_timeout_s = HEARTBEAT_TIMEOUT_S
        asked = now[0]
        payload = result_text(self._reload_answer(1))
        self.assertLess(now[0] - asked, HEARTBEAT_TIMEOUT_S)
        self.assertEqual((payload["status"], payload["lease_heartbeat"]), ("recycled", "timeout"))
        self._call(2)
        self._served_by(self.workers[1], 2)

    def test_a_request_in_a_version_the_worker_refuses_changes_nothing_here(self) -> None:
        # Kept as the session's, that version would bring no new worker up. A reload in it
        # retired a healthy worker, and then had nothing to replace it with.
        first = self._discover()
        for ident, version in enumerate(("2027-01-01", None), start=1):
            with self.subTest(version=version):
                self.supervisor.handle_host_line(
                    _reload(ident, {**_MODERN_META, _VERSION_KEY: version})
                )
                first.wait_for_sent(lambda m: m.get("id") == ident)
                first.answer_error(ident, {"code": -32022, "message": "Unsupported protocol version"})
                answer = self.host.wait_for(lambda m: m.get("id") == ident)
                self.assertEqual(answer["error"]["code"], -32022)
        self.assertFalse(first.stdin_closed.is_set())
        self._park()
        self._call(3)
        self._served_by(self.workers[1], 3)
        self._assert_asked_as_the_host(self.workers[1])

    def test_the_wait_for_a_new_worker_counts_from_before_it_is_asked(self) -> None:
        # A test that moves the clock does so as soon as the worker has the request: set
        # after that, the deadline would move with it.
        self._discover()
        self.auto_answer = False

        def spawn() -> FakeWorker:
            worker = self._spawn()
            record = worker.record

            def take_40_s(raw: bytes) -> None:
                self.ahead_s += 40.0
                record(raw)

            worker.record = take_40_s  # type: ignore[method-assign]
            return worker

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        self.supervisor._replay_timeout_s = 15.0
        self.assertEqual(result_text(self._reload_answer(1))["error"], "initialize_replay_failed")

    def test_a_call_in_flight_holds_the_retirement_and_the_reload(self) -> None:
        worker = self._discover()
        self._call(1)
        worker.wait_for_sent(lambda m: m.get("id") == 1)
        self.ahead_s += 3600.0
        self.assertFalse(self.supervisor.park_if_idle())

        self.supervisor._drain_timeout_s = 0.05
        refused = result_text(self._reload_answer(2))
        self.assertEqual(refused, {"error": "drain_timeout", "still_in_flight": ["1"]})
        self.assertFalse(worker.stdin_closed.is_set())

        self.supervisor._drain_timeout_s = DEADLINE_S
        self.supervisor.handle_host_line(_reload(3, _MODERN_META))
        self._served_by(worker, 1)
        self.assertEqual(
            result_text(self.host.wait_for(lambda m: m.get("id") == 3))["status"], "recycled"
        )

    def test_the_supervisors_own_calls_are_2026_07_28_ones(self) -> None:
        # A new worker serves its first call only if that call carries the _meta: the
        # lease read of a reload's answer comes before any of the host's.
        first = self._discover()
        self._reload_answer(1)
        own = [m for w in (first, self.workers[1]) for m in w.sent
               if m["method"] == "tools/call"]
        self.assertGreaterEqual(len(own), 2)
        self.assertEqual([m["params"].get("_meta") for m in own], [_MODERN_META] * len(own))

    def test_a_worker_that_refuses_to_start_says_why_and_the_next_request_tries_again(self) -> None:
        self._discover()
        self._park()
        refusing = [True, True]

        def spawn() -> FakeWorker:
            if not refusing:
                return self._spawn()
            refusing.pop()
            self.workers.append(_ReplayRefusingWorker(2000 + len(self.workers)))
            return self.workers[-1]

        self.supervisor._spawn = spawn  # type: ignore[method-assign]
        self._call(1)
        answer = self.host.wait_for(lambda m: m.get("id") == 1)
        self.assertEqual(result_text(answer)["error"], "worker_died")
        self.assertEqual(result_text(answer)["start_refused"], "daemon_provenance_conflict")
        self.assertEqual(answer["result"]["resultType"], "complete")
        self.assertTrue(self.workers[1].stdin_closed.is_set())

        refusing.pop()
        self._call(2)
        self._served_by(self.workers[2], 2)
        refusing.append(True)
        self.assertEqual(
            result_text(self._reload_answer(3)),
            {"error": "initialize_replay_failed", "replacement_exit_code": None,
             "reason": "daemon_provenance_conflict"},
        )
        self._call(4)
        self._served_by(self.workers[4], 4)

    def test_a_host_that_falls_back_to_initialize_is_replayed_its_initialize(self) -> None:
        # A probe answered too late: Claude Code sends initialize after it.
        self._discover()
        self.handshake()
        self.host.wait_for(lambda m: m.get("id") == 1)
        self._park()
        # The first reload finds the worker retired, and the second one finds it running.
        for ident in (2, 3):
            self.supervisor.handle_host_line(reload_call(ident))
            answer = self.host.wait_for(lambda m: m.get("id") == ident)
            self.assertNotIn("resultType", answer["result"])
            self.assertEqual(result_text(answer)["status"], "recycled")
            self.assertEqual(len(self.workers), ident)
            self.assertEqual(
                [(m.get("id"), m.get("method")) for m in self.workers[-1].sent][:2],
                [(REPLAY_ID, "initialize"), (None, "notifications/initialized")],
            )
        self.host.wait_for(lambda m: m.get("method") == "notifications/tools/list_changed")


class InvalidIdAnswerTest(SupervisorTestBase):
    def test_an_invalid_request_error_does_not_end_a_pending_id_zero(self) -> None:
        worker = self.start()
        self.handshake()
        self.supervisor.handle_host_line(
            b'{"jsonrpc":"2.0","id":0,"method":"tools/call","params":{"name":"ping"}}\n'
        )
        worker.wait_for_sent(lambda m: m.get("id") == 0)
        sentinel = "dayz-mcp:invalid-request-id:1"
        worker.push_raw(
            (json.dumps({"jsonrpc": "2.0", "id": sentinel,
                         "error": {"code": -32600, "message": "Invalid Request"}}) + "\n").encode()
        )
        self.host.wait_for(lambda m: m.get("id") == sentinel)
        self.assertIn(0, self.supervisor._current.inflight, "the pending 0 must survive")
        worker.answer(0, {"ok": True})
        self.host.wait_for(lambda m: m.get("id") == 0 and "result" in m)
        self.assertNotIn(0, self.supervisor._current.inflight)
        zero_answers = [
            m for m in map(json.loads, self.host.lines) if m.get("id") == 0 and "id" in m
            and not isinstance(m["id"], str)
        ]
        self.assertEqual(len(zero_answers), 1, zero_answers)

    def test_an_id_that_is_a_list_or_object_is_forwarded_not_tracked(self) -> None:
        worker = self.start()
        for ident in ([], {}, True, 1.5):
            self.supervisor.handle_host_line(
                (json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                             "params": {"name": "ping"}}) + "\n").encode()
            )
            worker.wait_for_sent(
                lambda m, ident=ident: "id" in m and m["id"] == ident
                and type(m["id"]) is type(ident)
            )
        self.assertEqual(self.supervisor._current.inflight, {})


class _ReplayRefusingWorker(FakeWorker):
    """A replacement whose client refuses to start and answers the replay with an error."""

    def __init__(
        self,
        pid: int,
        *,
        reason: object = "daemon_provenance_conflict",
        data: object = None,
    ) -> None:
        super().__init__(pid, auto_answer=False)
        self._reason = reason
        self._data = data

    def record(self, raw: bytes) -> None:
        super().record(raw)
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict) or message.get("id") != REPLAY_ID:
            return
        data: object = {"error": "client_start_refused", "remedy": "run doctor"}
        if self._reason is not None:
            data = {"error": "client_start_refused", "remedy": "run doctor",
                    "reason": self._reason}
        if self._data is not None:
            data = self._data
        self.answer_error(
            REPLAY_ID,
            {"code": -32603, "message": "dayz-mcp did not start", "data": data},
        )


class ReplayErrorRefusalTest(SupervisorTestBase):
    """A start refusal that answers the replayed initialize is not a handshake."""

    def _refusing_spawn(self, **kwargs):
        def spawn() -> FakeWorker:
            worker = _ReplayRefusingWorker(2000 + len(self.workers), **kwargs)
            self.workers.append(worker)
            return worker

        return spawn

    def test_a_healthy_replacement_is_still_recycled(self) -> None:
        self.start()
        self.handshake()
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertEqual(result_text(message)["status"], "recycled")
        self.assertNotIn("reason", result_text(message))

    def test_a_refused_replay_fails_the_reload_and_names_the_reason(self) -> None:
        self.start()
        self.handshake()
        self.supervisor._spawn = self._refusing_spawn()  # type: ignore[method-assign]
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(
            result_text(message),
            {
                "error": "initialize_replay_failed",
                "replacement_exit_code": None,
                "reason": "daemon_provenance_conflict",
            },
        )
        self.assertNotIn(
            "notifications/tools/list_changed",
            [m.get("method") for m in self.host.messages()],
        )

    def test_a_refused_replay_without_a_code_shaped_reason_omits_it(self) -> None:
        cases = (
            ("word-shaped", {"reason": "Not A Code"}),
            ("missing", None),
            ("not-a-dict", {"error": "client_start_refused", "remedy": "x", "reason": ["a"]}),
        )
        for name, data in cases:
            with self.subTest(name=name):
                self.host = _HostStream()
                self.workers = []
                self.logs = []
                self.supervisor = Supervisor(
                    spawn=self._spawn,
                    out_stream=self.host,
                    log=self.logs.append,
                    drain_timeout_s=0.5,
                    stdin_close_grace_s=0.5,
                    replay_timeout_s=1.0,
                    heartbeat_timeout_s=0.5,
                )
                self.start()
                self.handshake()
                self.supervisor._spawn = self._refusing_spawn(  # type: ignore[method-assign]
                    reason=None if data is None else data.get("reason"), data=data
                )
                self.supervisor.handle_host_line(reload_call(7))
                message = self.host.wait_for(lambda m: m.get("id") == 7)
                self.assertTrue(message["result"]["isError"])
                self.assertEqual(
                    result_text(message),
                    {"error": "initialize_replay_failed", "replacement_exit_code": None},
                )


class WakeRefusalReasonTest(SupervisorTestBase):
    """After an idle retirement, the request that woke a refusing worker says why."""

    def setUp(self) -> None:
        super().setUp()
        self.ahead_s = 0.0
        self.supervisor = self._supervisor(60.0)
        import dayz_mcp.mcp_supervisor as module
        from unittest.mock import patch

        refuse = patch.object(
            module, "terminate_tree", side_effect=AssertionError("terminate_tree")
        )
        refuse.start()
        self.addCleanup(refuse.stop)

    def _supervisor(self, idle_timeout_s: float) -> Supervisor:
        return Supervisor(
            spawn=self._spawn,
            out_stream=self.host,
            log=self.logs.append,
            monotonic=self._clock,
            drain_timeout_s=0.5,
            stdin_close_grace_s=0.5,
            replay_timeout_s=1.0,
            heartbeat_timeout_s=0.5,
            idle_timeout_s=idle_timeout_s,
        )

    def _clock(self) -> float:
        return math.floor(time.monotonic() * 1024) / 1024 + self.ahead_s

    def _handshake(self) -> None:
        self.handshake()
        self.host.wait_for(lambda m: m.get("id") == 1)

    @staticmethod
    def _call(ident: object) -> bytes:
        return (
            json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                        "params": {"name": "ping"}}) + "\n"
        ).encode("utf-8")

    def _park(self) -> None:
        self.start()
        self._handshake()
        self.ahead_s += 60.0
        self.assertTrue(self.supervisor.park_if_idle())

    def _refusing_spawn(self, **kwargs):
        def spawn() -> FakeWorker:
            worker = _ReplayRefusingWorker(2000 + len(self.workers), **kwargs)
            self.workers.append(worker)
            return worker

        return spawn

    def test_the_waking_request_gets_worker_died_with_start_refused(self) -> None:
        self._park()
        self.supervisor._spawn = self._refusing_spawn()  # type: ignore[method-assign]
        self.supervisor.handle_host_line(self._call(9))
        message = self.host.wait_for(lambda m: m.get("id") == 9)
        self.assertTrue(message["result"]["isError"])
        answer = result_text(message)
        self.assertEqual(answer["error"], "worker_died")
        self.assertEqual(answer["generation"], 2)
        self.assertEqual(answer["completion"], "unknown")
        self.assertEqual(answer["start_refused"], "daemon_provenance_conflict")
        self.assertEqual(
            [m for m in self.host.messages() if m.get("id") == 9], [message]
        )
        self.assertNotIn(
            "notifications/tools/list_changed",
            [m.get("method") for m in self.host.messages()],
        )
        self.assertFalse(
            any(m.get("id") == 9 for m in self.workers[-1].sent),
            "the waking line is not written into the refusing worker",
        )

    def test_a_refusal_without_a_code_shaped_reason_has_no_start_refused(self) -> None:
        for kwargs in ({"reason": "Not A Code"}, {"reason": None}):
            with self.subTest(kwargs=kwargs):
                self.host = _HostStream()
                self.workers = []
                self.logs = []
                self.supervisor = self._supervisor(60.0)
                self._park()
                self.supervisor._spawn = self._refusing_spawn(  # type: ignore[method-assign]
                    **kwargs
                )
                self.supervisor.handle_host_line(self._call(9))
                answer = result_text(self.host.wait_for(lambda m: m.get("id") == 9))
                self.assertEqual(answer["error"], "worker_died")
                self.assertEqual(answer["generation"], 2)
                self.assertNotIn("start_refused", answer)


class _RefusingThenClosingWorker(_ReplayRefusingWorker):
    """Refuses the replay and closes its output 20 ms after the answer."""

    def record(self, raw: bytes) -> None:
        super().record(raw)
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if isinstance(message, dict) and message.get("id") == REPLAY_ID:
            timer = threading.Timer(0.02, self.stdout.close)
            timer.daemon = True
            timer.start()


class ReplayFailureCleanupTest(SupervisorTestBase):
    """A failed replacement is retired and parked, and never answers the host."""

    _OBSERVE_PREFIX = "__dayz_mcp_supervisor_obs_"

    def _call(self, ident: object) -> bytes:
        return (
            json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                        "params": {"name": "ping"}}) + "\n"
        ).encode("utf-8")

    def _spawn_refusing(self, worker_class):
        def spawn() -> FakeWorker:
            if len(self.workers) == 1:
                worker = worker_class(2000 + len(self.workers))
                self.workers.append(worker)
                return worker
            return self._spawn()

        return spawn

    @staticmethod
    def _supervisor_ids(
        messages: list[dict], prefix: str = "__dayz_mcp_supervisor_"
    ) -> list[object]:
        return [
            message.get("id")
            for message in messages
            if isinstance(message.get("id"), str)
            and message["id"].startswith(prefix)
        ]

    def _assert_failed_reload_cleans_up(self, worker_class) -> None:
        self.start()
        self.handshake()
        # A lease probe would wait this long; the reload answer must not.
        self.supervisor._lease_status_timeout_s = 3.0
        self.supervisor._spawn = self._spawn_refusing(worker_class)  # type: ignore[method-assign]
        started = time.monotonic()
        self.supervisor.handle_host_line(reload_call(7))
        message = self.host.wait_for(lambda m: m.get("id") == 7)
        elapsed = time.monotonic() - started
        self.assertTrue(message["result"]["isError"])
        self.assertEqual(
            result_text(message),
            {
                "error": "initialize_replay_failed",
                "replacement_exit_code": None,
                "reason": "daemon_provenance_conflict",
            },
        )
        self.assertLess(elapsed, LEASE_STATUS_TIMEOUT_S)
        time.sleep(0.1)
        self.assertEqual(self._supervisor_ids(self.host.messages()), [])
        refused = self.workers[1]
        self.assertTrue(refused.stdin_closed.is_set())
        # The next request starts a new worker instead of meeting the one that
        # never got its handshake.
        self.supervisor.handle_host_line(self._call(8))
        self.assertEqual(len(self.workers), 3)
        fresh = self.workers[-1]
        fresh.wait_for_sent(lambda m: m.get("id") == 8)
        fresh.answer(8, {"ok": True})
        self.assertEqual(
            self.host.wait_for(lambda m: m.get("id") == 8)["result"], {"ok": True}
        )
        self.assertFalse(any(m.get("id") == 8 for m in refused.sent))
        self.assertEqual(self._supervisor_ids(self.host.messages()), [])

    def test_a_refusing_replacement_that_closes_its_output_leaks_no_supervisor_id(self) -> None:
        self._assert_failed_reload_cleans_up(_RefusingThenClosingWorker)

    def test_a_refusing_replacement_that_stays_alive_leaks_no_supervisor_id(self) -> None:
        self._assert_failed_reload_cleans_up(_ReplayRefusingWorker)

    def test_a_failing_generation_never_answers_a_lease_probe_to_the_host(self) -> None:
        self.auto_answer = False
        worker = self.start()
        self.handshake()

        def close_at_the_probe() -> None:
            worker.wait_for_sent(
                lambda m: isinstance(m.get("id"), str)
                and m["id"].startswith(self._OBSERVE_PREFIX)
            )
            worker.stdout.close()

        closer = threading.Thread(target=close_at_the_probe, daemon=True)
        closer.start()
        # A host id the supervisor reserves is refused, and that refusal's lease
        # probe is still in flight when the transport fails.
        self.supervisor.handle_host_line(
            (
                json.dumps(
                    {"jsonrpc": "2.0", "id": REPLAY_ID, "method": "tools/call",
                     "params": {"name": "ping"}}
                )
                + "\n"
            ).encode("utf-8")
        )
        closer.join(timeout=DEADLINE_S)
        refused = self.host.wait_for(lambda m: m.get("id") == REPLAY_ID)
        self.assertTrue(refused["result"]["isError"])
        time.sleep(0.1)
        self.assertEqual(
            self._supervisor_ids(self.host.messages(), self._OBSERVE_PREFIX), []
        )


_REFUSING_WORKER_PROGRAM = textwrap.dedent(
    """
    import sys
    from dayz_mcp.server import _answer_start_refusal
    _answer_start_refusal("daemon_provenance_conflict")
    sys.exit(2)
    """
)


class StartRefusalRealWorkerTest(unittest.TestCase):
    """A refused real worker answers server/discover first, then initialize."""

    @slow_test
    def test_a_discover_probe_then_initialize_gets_the_reason_twice(self) -> None:
        host = _HostStream()
        logs: list[str] = []
        spawned: list[subprocess.Popen] = []

        def spawn() -> subprocess.Popen:
            process = subprocess.Popen(
                [sys.executable, "-B", "-c", _REFUSING_WORKER_PROGRAM],
                cwd=str(_TOOLS_DIR),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            spawned.append(process)
            return process

        def cleanup() -> None:
            for process in spawned:
                if process.poll() is None:
                    process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

        self.addCleanup(cleanup)
        supervisor = Supervisor(
            spawn=spawn,
            out_stream=host,
            log=logs.append,
            stdin_close_grace_s=5.0,
        )
        host_in = _BlockingLines()
        runner = threading.Thread(target=supervisor.run, args=(host_in,), daemon=True)
        runner.start()
        host_in.push(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "server-discover-probe-1",
                        "method": "server/discover",
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        discover = host.wait_for(
            lambda m: m.get("id") == "server-discover-probe-1", timeout=120.0
        )
        host_in.push(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-06-18"},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        initialize = host.wait_for(lambda m: m.get("id") == 0, timeout=120.0)
        host_in.close()
        runner.join(timeout=30.0)
        self.assertFalse(runner.is_alive())
        for answer in (discover, initialize):
            self.assertEqual(answer["error"]["code"], -32603)
            data = answer["error"]["data"]
            self.assertEqual(data["error"], "client_start_refused")
            self.assertEqual(data["reason"], "daemon_provenance_conflict")
        self.assertEqual(
            [message.get("id") for message in host.messages()],
            ["server-discover-probe-1", 0],
        )
        self.assertFalse(
            any(
                "worker transport failed" in json.dumps(message)
                for message in host.messages()
            ),
            host.messages(),
        )


_MODERN_WORKER_PROGRAM = textwrap.dedent(
    """
    import os
    import anyio
    from mcp.server.fastmcp import Context, FastMCP
    from dayz_mcp import dual_era
    from dayz_mcp.lease_result_ttl import LEASE_LOCAL_TOOL, LEASE_TTL_OBSERVE_TOOL

    app = FastMCP("worker")

    @app.tool()
    async def who(ctx: Context, until: str = "") -> dict:
        while until and not os.path.exists(until):
            await anyio.sleep(0.02)
        return {"pid": os.getpid(), "client": ctx.session.client_params.clientInfo.name}

    @app.tool(name=LEASE_LOCAL_TOOL)
    def local() -> dict:
        return {"local_lease_id": "lease-1"}

    @app.tool(name=LEASE_TTL_OBSERVE_TOOL)
    def status() -> dict:
        return {"self": {"state": "active", "lease_id": "lease-1"},
                "owner": {"state": "active", "lease_id": "lease-1", "expires_in_s": 33.0}}

    anyio.run(dual_era.run_stdio, app)
    """
)


class ModernWorkerProcessTest(unittest.TestCase):
    """The same session against real worker processes serving 2026-07-28."""

    @slow_test
    def test_three_real_workers_serve_one_session(self) -> None:
        host = _HostStream()
        ahead = [0.0]
        spawned: list[subprocess.Popen] = []

        def spawn() -> subprocess.Popen:
            spawned.append(subprocess.Popen(
                [sys.executable, "-B", "-c", _MODERN_WORKER_PROGRAM],
                cwd=str(_TOOLS_DIR),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ))
            return spawned[-1]

        def cleanup() -> None:
            for process in spawned:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                process.stdin.close()
                process.stdout.close()

        self.addCleanup(cleanup)
        supervisor = Supervisor(
            spawn=spawn,
            out_stream=host,
            log=lambda _line: None,
            # Whole 1/1024 s: see IdleRetirementTest._clock.
            monotonic=lambda: math.floor(time.monotonic() * 1024) / 1024 + ahead[0],
            drain_timeout_s=60.0,
            stdin_close_grace_s=60.0,
            replay_timeout_s=60.0,
            lease_status_timeout_s=30.0,
            idle_timeout_s=300.0,
        )
        supervisor.start_worker()

        def answer(ident: object) -> dict:
            return host.wait_for(lambda m: m.get("id") == ident, timeout=60.0)

        def ask(ident: int, method: str, **params: object) -> dict:
            supervisor.handle_host_line(_modern(ident, method, **params))
            return answer(ident)

        def who(ident: int) -> dict:
            return result_text(ask(ident, "tools/call", name="who", arguments={}))

        self.assertIn("2026-07-28", ask(1, "server/discover")["result"]["supportedVersions"])
        first = who(2)
        # Refused at once: a listen stream would hold the worker for as long as it is open.
        self.assertIn("error", ask(3, "subscriptions/listen", notifications={}))
        # Also refused, and the next worker must not be asked in that version.
        supervisor.handle_host_line(_reload("newer", {**_MODERN_META, _VERSION_KEY: "2027-01-01"}))
        self.assertEqual(answer("newer")["error"]["code"], -32022)
        ahead[0] += 300.0
        self.assertTrue(supervisor.park_if_idle())
        self.assertEqual(spawned[0].poll(), 0, "it ends by itself when its stdin closes")

        second = who(4)
        # A call that is still running holds both: the retirement, and then the reload.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        finish = Path(folder.name) / "finish"
        supervisor.handle_host_line(
            _modern(5, "tools/call", name="who", arguments={"until": str(finish)})
        )
        ahead[0] += 300.0
        self.assertFalse(supervisor.park_if_idle())
        supervisor.handle_host_line(_reload(6, _MODERN_META))
        time.sleep(1.0)  # a reload that did not wait would have let go of the worker by now
        self.assertFalse(spawned[1].stdin.closed)
        finish.touch()
        self.assertEqual(result_text(answer(5)), second)
        reloaded = answer(6)
        self.assertEqual(result_text(reloaded)["status"], "recycled")
        # Read from the new worker before the host has sent it anything.
        self.assertEqual(reloaded["result"]["_meta"], {"lease_ttl_s": 33.0})
        third = who(7)
        self.assertEqual(len({first["pid"], second["pid"], third["pid"]}), 3)
        self.assertEqual(
            [first["client"], second["client"], third["client"]], ["claude-code"] * 3
        )
        self.assertEqual([m["id"] for m in host.messages()], [1, 2, 3, "newer", 4, 5, 6, 7])


if __name__ == "__main__":
    unittest.main()
