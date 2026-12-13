from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make tools/ importable whether run via discover or by module name.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from unittest.mock import AsyncMock, patch

from dayz_mcp import loopback, server
from dayz_mcp.server import ServerConfig, build_app
from tests.client_helpers import _fixture_client_runtime
from tests.mcp_helpers import _content_json
from tests.wait_for_helpers import PinnedClosePolicy, _ExactWaitClock
from tests._tiers import slow_test

def _live_run(profiles: Path) -> dict:
    """A RUNNING run: a process stamped just now, so its logs clear the floor.

    `wait_for` derives the launch floor from the earliest process of the newest
    run and refuses a snapshot with no live run at all, so a fixture without a
    process no longer describes anything the lifecycle can produce.
    """

    stamp = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    return {
        "run_id": "run-a",
        "mod": "@ExampleMod",
        "profiles": str(profiles),
        "processes": [{"pid": 4242, "creation_time_utc": stamp}],
    }


class _FakeRuntime:
    def __init__(
        self, player_counts: list[object] | None = None, fallback: object = 0
    ) -> None:
        self.tool_lock = asyncio.Lock()
        self._counts = list(player_counts or [])
        self._fallback = fallback
        self.lifecycle_status = None
        self.lock_acquisitions = 0
        self.bridge_calls = 0

    async def call_bridge(
        self, cmd: str, args: dict, peer: str, timeout_s: float
    ) -> dict:
        self.bridge_calls += 1
        if cmd != "query_all_players":
            raise server.ToolError(f"unexpected:{cmd}")
        count = self._counts.pop(0) if self._counts else self._fallback
        if isinstance(count, str):
            raise server.ToolError(count)
        if isinstance(count, dict):
            return count
        return {"ok": 1, "players": [{} for _ in range(count)]}


_MAPPED_CLIENT_NOT_POLLING = "game_not_ready:reason=client_not_polling"


def _real_client_runtime_http_only(handler):
    """Real ClientRuntime; only the HTTP transport ``_call`` is replaced."""
    runtime = _fixture_client_runtime(
        ServerConfig(
            mode="client",
            key="k",
            port=12345,
            log_sink=lambda _m: None,
        )
    )
    runtime._call = handler
    return runtime


def _http_always_client_not_polling(*_a, **_k):
    return 409, {"error": "client_not_polling"}


class _HttpClientNotPollingThenPlayers:
    """First /enqueue is the 409; the next accepted enqueue returns one player."""

    def __init__(self, player_count: int = 1) -> None:
        self.enqueue_calls = 0
        self.player_count = player_count

    def __call__(self, method, path, *_a, **_k):
        if path == "/enqueue":
            self.enqueue_calls += 1
            if self.enqueue_calls == 1:
                return 409, {"error": "client_not_polling"}
            return 200, {"id": 7}
        if path == "/await":
            return 200, {
                "status": "done",
                "result": {
                    "ok": 1,
                    "players": [{} for _ in range(self.player_count)],
                },
            }
        raise AssertionError(f"unexpected transport path {path!r}")


class WaitForTest(PinnedClosePolicy, unittest.IsolatedAsyncioTestCase):
    async def test_satisfied_on_first_probe(self) -> None:
        runtime = _FakeRuntime(player_counts=[2])
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=2, timeout_s=2.0, poll_interval_s=0.5
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["satisfied"])
        self.assertEqual(result["probes"], 1)
        self.assertEqual(result["observed"], 2)
        self.assertFalse(result["timed_out"])

    @slow_test
    async def test_satisfied_on_third_probe(self) -> None:
        runtime = _FakeRuntime(player_counts=[0, 1, 3])
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=2, timeout_s=5.0, poll_interval_s=0.5
        )
        self.assertTrue(result["satisfied"])
        self.assertEqual(result["probes"], 3)
        self.assertEqual(result["observed"], 3)
        self.assertFalse(result["timed_out"])

    @slow_test
    async def test_on_timeout_return_answers_unsatisfied_without_raising(self) -> None:
        """The opt-out keeps the pre-3eef answer; the default now raises (3eef)."""

        runtime = _FakeRuntime(fallback=0)
        result = await server.execute_wait_for(
            runtime,
            "players_at_least",
            value=1,
            timeout_s=0.6,
            poll_interval_s=0.5,
            on_timeout="return",
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["tool"], "wait_for")
        self.assertEqual(result["observed"], 0)
        self.assertGreaterEqual(result["probes"], 1)

    async def test_unknown_condition_is_bad_args(self) -> None:
        runtime = _FakeRuntime()
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(runtime, "not_a_condition")
        self.assertIn("bad_args", str(ctx.exception))
        self.assertIn("players_at_least", str(ctx.exception))

    async def test_version_blocked_aborts_first_probe(self) -> None:
        class _Blocked(_FakeRuntime):
            async def call_bridge(self, cmd, args, peer, timeout_s):
                raise server.ToolError("version_blocked")

        runtime = _Blocked()
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(
                runtime,
                "players_at_least",
                value=1,
                timeout_s=10.0,
                poll_interval_s=2.0,
            )
        self.assertIn("version_blocked", str(ctx.exception))

    async def test_rejects_timeout_above_600_before_lock(self) -> None:
        runtime = _FakeRuntime(player_counts=[1])
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=601.0, poll_interval_s=0.5
            )
        self.assertIn("bad_args: timeout_s must be <= 600", str(ctx.exception))
        self.assertEqual(runtime.bridge_calls, 0)

    async def test_accepts_exactly_600(self) -> None:
        runtime = _FakeRuntime(player_counts=[1])
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=600.0, poll_interval_s=0.5
        )
        self.assertTrue(result["satisfied"])
        self.assertEqual(runtime.bridge_calls, 1)

    @slow_test
    async def test_waits_through_server_poll_stale(self) -> None:
        stale = "game_not_ready:reason=server_poll_stale"
        runtime = _FakeRuntime(player_counts=[stale, stale, 1])
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=10.0, poll_interval_s=0.2
        )
        self.assertTrue(result["satisfied"])
        self.assertEqual(result["probes"], 3)
        self.assertEqual(result["not_ready_probes"], 2)
        self.assertEqual(runtime.bridge_calls, 3)

    @slow_test
    async def test_server_poll_stale_timeout_reports_last_error(self) -> None:
        stale = "game_not_ready:reason=server_poll_stale"
        runtime = _FakeRuntime(fallback=stale)
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=1.2, poll_interval_s=0.3,
            on_timeout="return",
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["last_error"], stale)
        self.assertGreaterEqual(result["not_ready_probes"], 2)

    @slow_test
    async def test_waits_through_client_not_polling(self) -> None:
        not_ready = "game_not_ready:reason=client_not_polling"
        runtime = _FakeRuntime(player_counts=[not_ready, not_ready, 1])
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=10.0, poll_interval_s=0.2
        )
        self.assertTrue(result["satisfied"])
        self.assertEqual(result["probes"], 3)
        self.assertEqual(result["not_ready_probes"], 2)
        self.assertEqual(result["observed"], 1)
        self.assertEqual(runtime.bridge_calls, 3)
        self.assertEqual(result["last_error"], not_ready)

    @slow_test
    async def test_client_not_polling_timeout_reports_last_error(self) -> None:
        not_ready = "game_not_ready:reason=client_not_polling"
        runtime = _FakeRuntime(fallback=not_ready)
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=1.2, poll_interval_s=0.3,
            on_timeout="return",
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["last_error"], not_ready)
        self.assertGreaterEqual(result["not_ready_probes"], 2)
        self.assertGreaterEqual(result["probes"], result["not_ready_probes"])
        self.assertGreater(result["elapsed_s"], 0.0)

    async def test_client_not_polling_wait_is_bounded_by_timeout_s(self) -> None:
        # The not-ready retry must stop on timeout_s. poll_interval_s is longer
        # than the budget, so an uncapped sleep would land at 0.5. The fake
        # clock does not see a blocking sleep, so the wall bound stays real.
        import time

        not_ready = "game_not_ready:reason=client_not_polling"
        runtime = _FakeRuntime(fallback=not_ready)
        clock = _ExactWaitClock()
        started = time.perf_counter()
        with (
            patch("dayz_mcp.server.time.monotonic", clock),
            patch("dayz_mcp.server.asyncio.sleep", clock.sleep),
        ):
            result = await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=0.1, poll_interval_s=0.5,
                on_timeout="return",
            )
        wall = time.perf_counter() - started
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["last_error"], not_ready)
        self.assertEqual(runtime.bridge_calls, 1)
        self.assertEqual(result["probes"], 1)
        self.assertEqual(result["not_ready_probes"], 1)
        self.assertEqual(result["elapsed_s"], 0.1)
        self.assertEqual(clock.sleeps, [0.1])
        self.assertLess(wall, 0.3, f"deadline exceeded: {wall:.3f}s for timeout_s=0.1")

    @slow_test
    async def test_bare_client_not_polling_token_is_retried_and_named(self) -> None:
        runtime = _FakeRuntime(player_counts=["client_not_polling", 1])
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=10.0, poll_interval_s=0.2
        )
        self.assertTrue(result["satisfied"])
        self.assertEqual(result["not_ready_probes"], 1)
        self.assertEqual(result["last_error"], "game_not_ready:reason=client_not_polling")
        self.assertEqual(runtime.bridge_calls, 2)

    @slow_test
    async def test_structured_not_ready_result_is_retried_and_named(self) -> None:
        runtime = _FakeRuntime(
            player_counts=[
                {
                    "ok": False,
                    "code": "not_ready",
                    "reason": "client_not_polling",
                    "next_step": {"tool": "bridge_status", "args": {}},
                },
                1,
            ]
        )
        result = await server.execute_wait_for(
            runtime,
            "players_at_least",
            value=1,
            timeout_s=10.0,
            poll_interval_s=0.2,
        )
        self.assertTrue(result["satisfied"])
        self.assertEqual(result["not_ready_probes"], 1)
        self.assertEqual(
            result["last_error"], "game_not_ready:reason=client_not_polling"
        )
        self.assertEqual(runtime.bridge_calls, 2)

    async def test_daemon_unavailable_aborts_first_probe(self) -> None:
        runtime = _FakeRuntime(player_counts=["daemon_unavailable", 1])
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=5.0, poll_interval_s=0.2
            )
        self.assertEqual(str(ctx.exception), "daemon_unavailable")
        self.assertEqual(runtime.bridge_calls, 1)

    def test_client_not_polling_payload_is_not_stripped_to_remote_error(self) -> None:
        cases = (
            {"error": "client_not_polling"},
            {"reason": "client_not_polling"},
            {"error": "client_not_polling", "hint": "do-not-leak-this"},
            {"ready": {"ready": False, "reason": "client_not_polling"}},
            {
                "error": "arbitrary_remote_text",
                "reason": "client_not_polling",
                "hint": "do-not-leak-this",
            },
        )
        for payload in cases:
            with self.subTest(payload=payload):
                code = server._remote_error_code(payload)
                text = server._public_enqueue_error(payload)
                self.assertEqual(code, "client_not_polling")
                self.assertEqual(text, "game_not_ready:reason=client_not_polling")
                self.assertNotIn("do-not-leak", text)

    def test_unknown_enqueue_code_still_stays_remote_error(self) -> None:
        text = server._public_enqueue_error(
            {"error": "arbitrary_remote_text", "hint": "do-not-leak-this"}
        )
        self.assertEqual(text, "remote_error")
        self.assertNotIn("do-not-leak", text)

    async def test_client_mode_enqueue_keeps_client_not_polling(self) -> None:
        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client",
                key="k",
                port=12345,
                log_sink=lambda _m: None,
            )
        )
        runtime._call = lambda *_a, **_k: (409, {"error": "client_not_polling"})
        with self.assertRaises(server.ToolError) as ctx:
            await runtime.call_bridge("query_all_players", {}, "server", 1.0)
        message = str(ctx.exception)
        self.assertEqual(message, "game_not_ready:reason=client_not_polling")
        self.assertNotEqual(message, "remote_error")

    async def test_real_runtime_client_not_polling_times_out_as_wait_for_json(self) -> None:
        # Seam: ClientRuntime.call_bridge + execute_wait_for. A prefix on
        # _enqueue_error that still contains client_not_polling must fail here:
        # wait_for retries only the exact mapped string.
        runtime = _real_client_runtime_http_only(_http_always_client_not_polling)
        clock = _ExactWaitClock()
        with (
            patch("dayz_mcp.server.time.monotonic", clock),
            patch("dayz_mcp.server.asyncio.sleep", clock.sleep),
        ):
            result = await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=0.1, poll_interval_s=0.5,
                on_timeout="return",
            )
        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["probes"], 1)
        self.assertEqual(result["not_ready_probes"], 1)
        self.assertEqual(result["last_error"], _MAPPED_CLIENT_NOT_POLLING)
        self.assertEqual(result["tool"], "wait_for")
        self.assertEqual(result["elapsed_s"], 0.1)
        self.assertEqual(clock.sleeps, [0.1])

    @slow_test
    async def test_real_runtime_client_not_polling_then_players_satisfies(self) -> None:
        transport = _HttpClientNotPollingThenPlayers(player_count=1)
        runtime = _real_client_runtime_http_only(transport)
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=1, timeout_s=5.0, poll_interval_s=0.2
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["satisfied"])
        self.assertFalse(result["timed_out"])
        self.assertEqual(result["probes"], 2)
        self.assertEqual(result["not_ready_probes"], 1)
        self.assertEqual(result["observed"], 1)
        self.assertEqual(result["last_error"], _MAPPED_CLIENT_NOT_POLLING)
        self.assertEqual(transport.enqueue_calls, 2)

    async def test_other_game_not_ready_aborts_first_probe(self) -> None:
        runtime = _FakeRuntime(player_counts=["game_not_ready:reason=no_run", 1])
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=5.0, poll_interval_s=0.2
            )
        self.assertIn("game_not_ready:reason=no_run", str(ctx.exception))
        self.assertEqual(runtime.bridge_calls, 1)

    async def test_an_ownership_refusal_aborts_the_first_probe_with_its_hint(self) -> None:
        message = server._public_enqueue_error(
            {"error": "run_not_owned", "hint": loopback._RUN_NOT_OWNED_HINT}
        )
        runtime = _FakeRuntime(player_counts=[message, 1])
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=5.0, poll_interval_s=0.2
            )
        self.assertEqual(str(ctx.exception), message)
        self.assertEqual(runtime.bridge_calls, 1)

    async def test_deadline_bounds_the_sleep(self) -> None:
        # A poll interval longer than the remaining budget must not extend the
        # call past timeout_s: the single deadline governs the sleep too (Codex B-02).
        # perf_counter stays outside the patched monotonic, so a real sleep
        # past the budget fails even when the fake clock reports 0.1.
        import time

        runtime = _FakeRuntime(fallback="game_not_ready:reason=server_poll_stale")
        clock = _ExactWaitClock()
        started = time.perf_counter()
        with (
            patch("dayz_mcp.server.time.monotonic", clock),
            patch("dayz_mcp.server.asyncio.sleep", clock.sleep),
        ):
            result = await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=0.1, poll_interval_s=0.5,
                on_timeout="return",
            )
        wall = time.perf_counter() - started
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["last_error"], "game_not_ready:reason=server_poll_stale")
        self.assertEqual(runtime.bridge_calls, 1)
        self.assertEqual(result["probes"], 1)
        self.assertEqual(result["elapsed_s"], 0.1)
        self.assertEqual(clock.sleeps, [0.1])
        self.assertLess(wall, 0.3, f"deadline exceeded: {wall:.3f}s for timeout_s=0.1")

    async def test_sleep_does_not_hold_tool_lock(self) -> None:
        # Fails if wait_for wraps its whole body in `async with runtime.tool_lock`.
        # Holding the lock across the inter-probe sleep would starve every other
        # session that shares the daemon. Another caller must be able to acquire
        # the lock while execute_wait_for is sleeping between unsatisfied probes.
        runtime = _FakeRuntime(fallback=0)
        acquired = asyncio.Event()

        async def contender() -> None:
            await asyncio.sleep(0.05)
            async with runtime.tool_lock:
                acquired.set()

        waiter = asyncio.create_task(
            server.execute_wait_for(
                runtime,
                "players_at_least",
                value=99,
                timeout_s=3.0,
                poll_interval_s=0.5,
            )
        )
        rival = asyncio.create_task(contender())
        try:
            await asyncio.wait_for(acquired.wait(), timeout=1.0)
        finally:
            waiter.cancel()
            rival.cancel()
            await asyncio.gather(waiter, rival, return_exceptions=True)
        self.assertTrue(acquired.is_set())

    @slow_test
    async def test_log_matches_ignores_preexisting_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script.log"
            log.write_text("MATCH already here\n", encoding="utf-8")

            async def lifecycle_status() -> dict:
                return {"runs": [_live_run(profiles)]}

            runtime = _FakeRuntime()
            runtime.lifecycle_status = lifecycle_status
            result = await server.execute_wait_for(
                runtime,
                "log_matches",
                pattern="MATCH",
                timeout_s=0.6,
                poll_interval_s=0.5,
                lookback_lines=0,
                on_timeout="return",
            )

        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["tool"], "wait_for")
        self.assertGreaterEqual(result["probes"], 1)

    async def test_log_matches_lookback_sees_recent_preexisting_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script.log"
            lines = [f"line-{i}\n" for i in range(10)]
            lines.append("BTCOpenResponse\n")
            log.write_text("".join(lines), encoding="utf-8")

            async def lifecycle_status() -> dict:
                return {"runs": [_live_run(profiles)]}

            runtime = _FakeRuntime()
            runtime.lifecycle_status = lifecycle_status
            result = await server.execute_wait_for(
                runtime,
                "log_matches",
                pattern="BTCOpenResponse",
                timeout_s=0.6,
                poll_interval_s=0.5,
                lookback_lines=5,
            )

        self.assertTrue(result["satisfied"])
        self.assertTrue(result["ok"])
        self.assertIn("BTCOpenResponse", str(result["observed"]))

    @slow_test
    async def test_log_matches_lookback_misses_line_outside_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script.log"
            lines = ["BTCOpenResponse\n"] + [f"later-{i}\n" for i in range(20)]
            log.write_text("".join(lines), encoding="utf-8")

            async def lifecycle_status() -> dict:
                return {"runs": [_live_run(profiles)]}

            runtime = _FakeRuntime()
            runtime.lifecycle_status = lifecycle_status
            result = await server.execute_wait_for(
                runtime,
                "log_matches",
                pattern="BTCOpenResponse",
                timeout_s=0.6,
                poll_interval_s=0.5,
                lookback_lines=5,
                on_timeout="return",
            )

        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])

    @slow_test
    async def test_log_matches_lookback_zero_misses_preexisting_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script.log"
            log.write_text("BTCOpenResponse\n", encoding="utf-8")

            async def lifecycle_status() -> dict:
                return {"runs": [_live_run(profiles)]}

            runtime = _FakeRuntime()
            runtime.lifecycle_status = lifecycle_status
            result = await server.execute_wait_for(
                runtime,
                "log_matches",
                pattern="BTCOpenResponse",
                timeout_s=0.6,
                poll_interval_s=0.5,
                lookback_lines=0,
                on_timeout="return",
            )

        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])

    async def test_lookback_lines_out_of_range_is_bad_args(self) -> None:
        runtime = _FakeRuntime()
        for bad in (-1, 2001, True):
            with self.subTest(bad=bad):
                with self.assertRaises(server.ToolError) as ctx:
                    await server.execute_wait_for(
                        runtime,
                        "players_at_least",
                        value=1,
                        lookback_lines=bad,
                    )
                self.assertIn("lookback_lines", str(ctx.exception))

    async def test_no_probe_starts_after_the_deadline(self) -> None:
        # The while test can pass and the lock still be taken afterwards: a
        # free lock does not yield, so asyncio.timeout cannot win. The
        # reviewer reproduced a second probe at 0.109375s for timeout_s=0.1.
        # This clock jumps only inside the lock acquire that follows a passing
        # while check, so a probe after the deadline is unambiguous.
        timeout_s = 0.1
        deadline = timeout_s
        past_deadline = 0.109375

        class _Clock:
            def __init__(self) -> None:
                self.now = 0.0

            def __call__(self) -> float:
                return self.now

        class _JumpLock(asyncio.Lock):
            def __init__(self, clock: _Clock, jump_on: int) -> None:
                super().__init__()
                self._clock = clock
                self._jump_on = jump_on
                self.acquires = 0

            async def acquire(self) -> bool:
                self.acquires += 1
                if self.acquires == self._jump_on:
                    self._clock.now = past_deadline
                return await super().acquire()

        class _RecordingRuntime(_FakeRuntime):
            def __init__(self) -> None:
                super().__init__(fallback=0)
                self.probe_starts: list[float] = []

            async def call_bridge(self, cmd, args, peer, timeout_s):
                self.probe_starts.append(server.time.monotonic())
                if cmd == "telemetry_read":
                    return {"ok": 1, "telemetry": {"found": False}}
                return await super().call_bridge(cmd, args, peer, timeout_s)

        entity = {
            "type": "CarScript",
            "pos": [1.0, 2.0, 3.0],
            "radius": 5.0,
            "field": "found",
            "equals": True,
        }
        cases = (
            ("players_at_least", {"value": 1}, 1),
            ("players_at_most", {"value": 99}, 1),
            ("entity_state", {"entity": entity}, 1),
            ("log_matches", {"pattern": "NEEDLE", "lookback_lines": 0}, 2),
        )
        for condition, kwargs, jump_on in cases:
            with self.subTest(condition=condition):
                clock = _Clock()
                runtime = _RecordingRuntime()
                runtime.tool_lock = _JumpLock(clock, jump_on)
                probe_starts = runtime.probe_starts
                if condition == "log_matches":
                    with tempfile.TemporaryDirectory() as directory:
                        profiles = Path(directory) / "_server" / "profiles"
                        profiles.mkdir(parents=True)

                        def lifecycle_status() -> dict:
                            probe_starts.append(server.time.monotonic())
                            return {"runs": [_live_run(profiles)]}

                        runtime.lifecycle_status = lifecycle_status
                        with patch("dayz_mcp.server.time.monotonic", clock):
                            result = await server.execute_wait_for(
                                runtime,
                                condition,
                                timeout_s=timeout_s,
                                poll_interval_s=0.5,
                                on_timeout="return",
                                **kwargs,
                            )
                else:
                    with patch("dayz_mcp.server.time.monotonic", clock):
                        result = await server.execute_wait_for(
                            runtime,
                            condition,
                            timeout_s=timeout_s,
                            poll_interval_s=0.5,
                            on_timeout="return",
                            **kwargs,
                        )
                self.assertTrue(result["ok"])
                self.assertFalse(result["satisfied"])
                self.assertTrue(result["timed_out"])
                self.assertEqual(result["tool"], "wait_for")
                self.assertEqual(result["probes"], 0)
                self.assertEqual(
                    [stamp for stamp in probe_starts if stamp >= deadline],
                    [],
                )

    async def test_log_matches_launch_does_not_read_after_the_deadline(self) -> None:
        # The initial launch scan takes a free lock before the polling loop.
        # Acquire does not yield, so the lock is held even when the deadline
        # has already passed, and a line written at that moment must not be read.
        timeout_s = 0.1
        past_deadline = 0.109375

        class _Clock:
            def __init__(self) -> None:
                self.now = 0.0

            def __call__(self) -> float:
                return self.now

        class _JumpLock(asyncio.Lock):
            def __init__(self, clock: _Clock, log: Path) -> None:
                super().__init__()
                self._clock = clock
                self._log = log

            async def acquire(self) -> bool:
                self._clock.now = past_deadline
                self._log.write_text(
                    "NEEDLE written after deadline\n", encoding="utf-8"
                )
                return await super().acquire()

        clock = _Clock()
        scans: list[float] = []
        with tempfile.TemporaryDirectory() as directory:
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script.log"
            log.write_text("before\n", encoding="utf-8")
            runtime = _FakeRuntime()
            runtime.tool_lock = _JumpLock(clock, log)

            def lifecycle_status() -> dict:
                scans.append(server.time.monotonic())
                return {"runs": [_live_run(profiles)]}

            runtime.lifecycle_status = lifecycle_status
            with patch("dayz_mcp.server.time.monotonic", clock):
                result = await server.execute_wait_for(
                    runtime,
                    "log_matches",
                    pattern="NEEDLE",
                    timeout_s=timeout_s,
                    lookback_from="launch",
                    on_timeout="return",
                )

        self.assertEqual(scans, [])
        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["probes"], 0)
        self.assertIsNone(result["observed"])
        scanned = result["scanned"]
        self.assertEqual(scanned["lookback_from"], "launch")
        self.assertEqual(scanned["files"], [])
        self.assertEqual(scanned["lines_total"], 0)
        self.assertFalse(scanned["scan_truncated"])
        self.assertNotIn("last_error", result)


# --- BUG-086: evidence that stands on its own -------------------------------
#
# The bug is fixed and was confirmed in-game; the window cases above already
# cover "inside" and "outside". What none of them proves is the ordering the
# incident was actually about. They write the needle before wait_for exists, so
# a build that took its marker at EOF would pass them too -- and taking the
# marker at EOF is precisely the defect. These cases close that gap without
# borrowing a verdict from the sibling ticket:
#
#   * the causal case publishes through an action that flushes, fsyncs and
#     closes BEFORE returning, so the response is durable while the marker is
#     still unborn. That is the sequence action_use -> wait_for;
#   * the lookback_lines=0 control has to prove it looked. From outside, "read
#     the file and nothing matched" and "never opened the file" are the same
#     verdict, so the control asserts a probe and a non-matching line read from
#     that same file;
#   * the two cardinality cases pin the inclusive edge of the window at 200
#     from the literal table below, not from the offset helpers they exercise.
#
# Load-bearing mutants, both one line of server.py and both required to go red:
#   1. drop the dedicated lookback_lines<=0 branch (:1866-1867) AND treat 0 as
#      the positive default 200 -- the control must fail. Deleting that branch
#      alone is an equivalent mutant: _offset_before_last_lines_in_window also
#      returns EOF for lookback_lines<=0 (:1809-1810), so the behaviour does not
#      change and a red would not mean anything;
#   2. widen the rewind to _marker_rewound(path, lookback_lines + 1) (:1871) --
#      OUTSIDE-201 must fail, and the tests stay byte-identical.


def _append_durably(path: Path, text: str) -> tuple[int, int]:
    """Append ``text``, then return ``(size_before, size_after)``.

    The fsync is here for the ordering, not for durability: the bytes have to be
    on disk and the handle closed before this returns, or the caller cannot
    claim the response preceded the marker.
    """

    before = path.stat().st_size
    with open(path, "a", encoding="utf-8", newline="") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    return before, path.stat().st_size


# label, filler lines written after the needle, satisfied, lines_total.
# The window is inclusive from EOF, so a needle with 199 complete lines behind
# it occupies slot 200 and survives; with 200 behind it, slot 201, it does not.
# Both scan exactly 200 lines: what changes is what is in them.
_WINDOW_CASES = (
    ("EDGE-200", 199, True, 200),
    ("OUTSIDE-201", 200, False, 200),
)


class WaitForBug086EvidenceTest(PinnedClosePolicy, unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _profiles(directory: str) -> Path:
        profiles = Path(directory) / "_server" / "profiles"
        profiles.mkdir(parents=True)
        return profiles

    async def test_response_durable_before_the_marker_is_still_seen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profiles = self._profiles(directory)
            log = profiles / "script.log"
            log.write_text("".join(f"boot-{i}\n" for i in range(5)), encoding="utf-8")

            needle = f"BUG086-response-{uuid.uuid4().hex}"
            before, after = _append_durably(log, needle + "\n")

            async def lifecycle_status() -> dict:
                return {"runs": [_live_run(profiles)]}

            runtime = _FakeRuntime()
            runtime.lifecycle_status = lifecycle_status
            result = await server.execute_wait_for(
                runtime,
                "log_matches",
                pattern=needle,
                timeout_s=1.1,
                poll_interval_s=0.5,
            )

        # The offsets, not the clock, are what say the response came first.
        self.assertGreater(after, before)
        self.assertTrue(result["ok"])
        self.assertTrue(result["satisfied"])
        self.assertIn(needle, str(result["observed"]))

    async def test_the_public_tool_default_also_sees_the_earlier_response(self) -> None:
        """Same sequence, but through the tool an agent actually calls.

        The case above accredits the default of execute_wait_for. The registered
        tool declares its own, and a change there would put BUG-086 back with
        every case in this class still green -- which is why the ficha asks for
        the public tool with no lookback_lines argument at all.
        """

        with tempfile.TemporaryDirectory() as directory:
            profiles = self._profiles(directory)
            log = profiles / "script.log"
            log.write_text(
                "".join(f"boot-{index}\n" for index in range(5)), encoding="utf-8"
            )
            needle = f"BUG086-public-{uuid.uuid4().hex}"

            config = ServerConfig(
                mode="client",
                key="k",
                port=12345,
                client_platform="codex",
                log_sink=lambda _message: None,
            )
            runtime = _fixture_client_runtime(config)
            with patch.object(server, "ClientRuntime", return_value=runtime):
                app, _built = build_app(config)
            lifecycle = AsyncMock(return_value={"runs": [_live_run(profiles)]})
            with patch.object(runtime, "lifecycle_status", new=lifecycle):
                before, after = _append_durably(log, needle + "\n")
                result = _content_json(
                    await app.call_tool(
                        "wait_for",
                        {
                            "condition": "log_matches",
                            "pattern": needle,
                            "timeout_s": 1.1,
                            "poll_interval_s": 0.5,
                        },
                    )
                )

        self.assertGreater(after, before)
        self.assertTrue(result["satisfied"])
        self.assertIn(needle, str(result["observed"]))

    @slow_test
    async def test_lookback_zero_reads_the_file_and_does_not_match(self) -> None:
        seen = {"calls": 0}
        with tempfile.TemporaryDirectory() as directory:
            profiles = self._profiles(directory)
            log = profiles / "script.log"
            needle = f"BUG086-control-{uuid.uuid4().hex}"
            other = f"BUG086-unrelated-{uuid.uuid4().hex}"
            log.write_text(needle + "\n", encoding="utf-8")

            async def lifecycle_status() -> dict:
                seen["calls"] += 1
                if seen["calls"] == 2:
                    # After the marker was taken at EOF and before the first
                    # probe: a durable line that does NOT carry the needle, so
                    # the probe has something to read and still cannot match.
                    _append_durably(log, other + "\n")
                return {"runs": [_live_run(profiles)]}

            runtime = _FakeRuntime()
            runtime.lifecycle_status = lifecycle_status
            result = await server.execute_wait_for(
                runtime,
                "log_matches",
                pattern=needle,
                timeout_s=1.1,
                poll_interval_s=0.5,
                lookback_from="lines",
                lookback_lines=0,
                on_timeout="return",
            )

        self.assertTrue(result["ok"])
        self.assertFalse(result["satisfied"])
        self.assertGreaterEqual(result["probes"], 1)
        scanned = result["scanned"]
        self.assertGreaterEqual(scanned["lines_total"], 1)
        entries = [item for item in scanned["files"] if item["lines"] >= 1]
        self.assertTrue(entries, scanned)
        self.assertTrue(all(item["readable"] for item in entries), scanned)

    @slow_test
    async def test_same_bytes_default_sees_and_zero_misses(self) -> None:
        """Both arms of the contract on ONE file, byte-identical between calls.

        The default (200) must see a response that was durable before the
        marker; lookback_lines=0 on the very same bytes must not. Pinning the two
        verdicts on identical input attributes the flip to the parameter alone
        (fb-20260829-025502-251d: a default of 0 turns action_use -> wait_for
        into a false timeout, and a test per arm on different files cannot say
        which of the two inputs changed the verdict).
        """
        with tempfile.TemporaryDirectory() as directory:
            profiles = self._profiles(directory)
            log = profiles / "script.log"
            log.write_text("".join(f"boot-{i}\n" for i in range(5)), encoding="utf-8")
            needle = f"BUG086-arms-{uuid.uuid4().hex}"
            _append_durably(log, needle + "\n")
            digest_before = hashlib.sha256(log.read_bytes()).hexdigest()

            async def lifecycle_status() -> dict:
                return {"runs": [_live_run(profiles)]}

            def runtime() -> _FakeRuntime:
                fake = _FakeRuntime()
                fake.lifecycle_status = lifecycle_status
                return fake

            by_default = await server.execute_wait_for(
                runtime(),
                "log_matches",
                pattern=needle,
                timeout_s=1.1,
                poll_interval_s=0.5,
            )
            by_zero = await server.execute_wait_for(
                runtime(),
                "log_matches",
                pattern=needle,
                timeout_s=1.1,
                poll_interval_s=0.5,
                lookback_from="lines",
                lookback_lines=0,
                on_timeout="return",
            )
            digest_after = hashlib.sha256(log.read_bytes()).hexdigest()

        # Same bytes for both calls: the only thing that moved is lookback_lines.
        self.assertEqual(digest_before, digest_after)
        self.assertTrue(by_default["ok"])
        self.assertTrue(by_default["satisfied"])
        self.assertIn(needle, str(by_default["observed"]))
        self.assertTrue(by_zero["ok"])
        self.assertFalse(by_zero["satisfied"])
        self.assertTrue(by_zero["timed_out"])
        self.assertGreaterEqual(by_zero["probes"], 1)

    @slow_test
    async def test_window_edge_is_inclusive_at_two_hundred(self) -> None:
        for label, fillers, satisfied, lines_total in _WINDOW_CASES:
            with self.subTest(label):
                with tempfile.TemporaryDirectory() as directory:
                    profiles = self._profiles(directory)
                    log = profiles / "script.log"
                    needle = f"BUG086-{label}-{uuid.uuid4().hex}"
                    body = ["guard-line\n", needle + "\n"]
                    body += [f"filler-{i:04d}\n" for i in range(fillers)]
                    log.write_text("".join(body), encoding="utf-8")
                    self.assertLess(
                        log.stat().st_size, server.log_tail.MAX_TAIL_BYTES
                    )

                    async def lifecycle_status() -> dict:
                        return {"runs": [_live_run(profiles)]}

                    runtime = _FakeRuntime()
                    runtime.lifecycle_status = lifecycle_status
                    result = await server.execute_wait_for(
                        runtime,
                        "log_matches",
                        pattern=needle,
                        timeout_s=1.1,
                        poll_interval_s=0.5,
                        lookback_from="lines",
                        lookback_lines=200,
                        on_timeout="return",
                    )

                self.assertTrue(result["ok"])
                self.assertIs(result["satisfied"], satisfied)
                # timed_out is `not satisfied` by construction, so this is a
                # restatement, not a second measurement. Asserted because the
                # public contract promises the field, not as corroboration.
                self.assertIs(result["timed_out"], not satisfied)
                self.assertEqual(result["scanned"]["lines_total"], lines_total)
                if satisfied:
                    self.assertIn(needle, str(result["observed"]))
                else:
                    self.assertNotIn(needle, str(result["observed"]))
