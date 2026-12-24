"""wait_for: a timeout is a tool error, and only `on_timeout="return"` answers.

Ficha 3eef (owner's decision, 2026-12-11): fail closed. `wait_for` used to answer
`ok: true, satisfied: false, timed_out: true` when its budget ran out, and its
description said "gate on satisfied, not ok". An agent that gates on the call
succeeding -- the normal way to read a tool call -- took a wait that ran out for
a condition that held, so a broken test read as a passed one.

Now a timeout is a tool error `wait_for_timeout` that still carries what the old
answer carried (`satisfied: false`, `timed_out`, `observed`, `probes`,
`not_ready_probes`, `last_error`, `scanned`) as one JSON object, so the caller
keeps the evidence. `on_timeout="return"` keeps the old answer byte for byte for
bounded pauses and negative checks.

Every test here fails if the fail-closed default is reverted, and the
`on_timeout="return"` test fails if the old answer changes by one byte.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import server
from tests.wait_for_helpers import PinnedClosePolicy, _ExactWaitClock
from tests._tiers import slow_test

PLAYERS_NEVER_REACHED = 0
TIMEOUT_S = 0.1
POLL_S = 0.5


class _PlayerRuntime:
    """Answers `query_all_players` with a fixed count; nothing else is touched."""

    def __init__(self, count: int = PLAYERS_NEVER_REACHED) -> None:
        self.tool_lock = asyncio.Lock()
        self.lifecycle_status = None
        self.bridge_calls = 0
        self._count = count

    async def call_bridge(self, cmd: str, args: dict, peer: str, timeout_s: float) -> dict:
        self.bridge_calls += 1
        if cmd != "query_all_players":
            raise AssertionError(f"players_at_least must not call {cmd}")
        return {"ok": 1, "players": [{} for _ in range(self._count)]}


def _live_process(pid: int = 4242) -> dict:
    """A process stamp recent enough that files written now pass the floor."""

    stamp = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    return {"pid": pid, "creation_time_utc": stamp}


class _LogRuntime:
    """The parts of a runtime `wait_for(log_matches)` needs, and no bridge."""

    def __init__(self, profiles: Path) -> None:
        self.tool_lock = asyncio.Lock()
        snapshot = [
            {
                "run_id": "run-a",
                "mod": "@ExampleMod",
                "profiles": str(profiles),
                "processes": [_live_process()],
            }
        ]

        async def lifecycle_status() -> dict:
            return {"runs": snapshot}

        self.lifecycle_status = lifecycle_status

    async def call_bridge(self, cmd: str, args: dict, peer: str, timeout_s: float) -> dict:
        raise AssertionError(f"log_matches must not call the bridge (got {cmd})")


def _profiles(directory: str) -> Path:
    profiles = Path(directory) / "_server" / "profiles"
    profiles.mkdir(parents=True)
    return profiles


def _payload(message: str) -> dict:
    """The JSON object a `wait_for_timeout` error carries after its code."""

    prefix = "wait_for_timeout: "
    if not message.startswith(prefix):
        raise AssertionError(f"not a wait_for_timeout error: {message!r}")
    return json.loads(message[len(prefix) :])


class _PinnedClock:
    """Patch wait_for's clock and sleep so the deadline is exact."""

    def __init__(self) -> None:
        self.clock = _ExactWaitClock()

    def __enter__(self) -> _ExactWaitClock:
        self._monotonic = patch("dayz_mcp.server.time.monotonic", self.clock)
        self._sleep = patch("dayz_mcp.server.asyncio.sleep", self.clock.sleep)
        self._monotonic.start()
        self._sleep.start()
        return self.clock

    def __exit__(self, *exc_info: object) -> None:
        self._sleep.stop()
        self._monotonic.stop()


class TimeoutIsAnErrorTest(PinnedClosePolicy, unittest.IsolatedAsyncioTestCase):
    """The default is fail-closed, and the error keeps today's fields."""

    async def test_a_player_timeout_raises_wait_for_timeout_with_the_fields(self) -> None:
        runtime = _PlayerRuntime()
        with _PinnedClock():
            with self.assertRaises(server.ToolError) as caught:
                await server.execute_wait_for(
                    runtime,
                    "players_at_least",
                    value=1,
                    timeout_s=TIMEOUT_S,
                    poll_interval_s=POLL_S,
                )

        payload = _payload(str(caught.exception))
        self.assertIs(False, payload["satisfied"])
        self.assertIs(True, payload["timed_out"])
        self.assertEqual(payload["condition"], "players_at_least")
        self.assertEqual(payload["probes"], 1)
        self.assertEqual(payload["observed"], 0)
        self.assertEqual(payload["not_ready_probes"], 0)
        self.assertAlmostEqual(payload["elapsed_s"], TIMEOUT_S)
        self.assertNotIn(
            "ok",
            payload,
            "an error result must not carry the ok flag of a successful call",
        )

    async def test_the_error_carries_last_error_when_a_probe_left_one(self) -> None:
        not_ready = "game_not_ready:reason=client_not_polling"

        class _NotPolling(_PlayerRuntime):
            async def call_bridge(self, cmd, args, peer, timeout_s):  # noqa: ANN001
                self.bridge_calls += 1
                raise server.ToolError(not_ready)

        with _PinnedClock():
            with self.assertRaises(server.ToolError) as caught:
                await server.execute_wait_for(
                    _NotPolling(),
                    "players_at_least",
                    value=1,
                    timeout_s=TIMEOUT_S,
                    poll_interval_s=POLL_S,
                )

        payload = _payload(str(caught.exception))
        self.assertEqual(payload["last_error"], not_ready)
        self.assertEqual(payload["not_ready_probes"], 1)

    @slow_test
    async def test_a_log_timeout_error_carries_scanned(self) -> None:
        """`scanned` is how a caller tells "read it and it was not there" apart."""

        with tempfile.TemporaryDirectory() as directory:
            profiles = _profiles(directory)
            (profiles / "script.log").write_text(
                "SCRIPT : nothing useful\n", encoding="utf-8"
            )
            with self.assertRaises(server.ToolError) as caught:
                await server.execute_wait_for(
                    _LogRuntime(profiles),
                    "log_matches",
                    pattern="ABSENT-ON-PURPOSE",
                    timeout_s=0.6,
                    poll_interval_s=POLL_S,
                )

        payload = _payload(str(caught.exception))
        self.assertIs(False, payload["satisfied"])
        self.assertEqual(payload["condition"], "log_matches")
        names = {entry["name"] for entry in payload["scanned"]["files"]}
        self.assertEqual(names, {"_server/script.log"})
        self.assertGreaterEqual(payload["probes"], 1)

    async def test_a_satisfied_condition_is_never_an_error(self) -> None:
        runtime = _PlayerRuntime(count=2)
        result = await server.execute_wait_for(
            runtime, "players_at_least", value=2, timeout_s=2.0, poll_interval_s=POLL_S
        )
        self.assertIs(True, result["ok"])
        self.assertIs(True, result["satisfied"])
        self.assertIs(False, result["timed_out"])

    async def test_an_unknown_on_timeout_is_bad_args_before_any_probe(self) -> None:
        runtime = _PlayerRuntime(count=1)
        with self.assertRaises(server.ToolError) as caught:
            await server.execute_wait_for(
                runtime,
                "players_at_least",
                value=1,
                timeout_s=2.0,
                poll_interval_s=POLL_S,
                on_timeout="ignore",
            )
        message = str(caught.exception)
        self.assertIn("bad_args", message)
        self.assertIn("on_timeout", message)
        self.assertEqual(runtime.bridge_calls, 0)


class OnTimeoutReturnTest(PinnedClosePolicy, unittest.IsolatedAsyncioTestCase):
    """`on_timeout="return"` is the old answer, byte for byte."""

    async def test_the_unsatisfied_answer_is_byte_for_byte_the_old_one(self) -> None:
        runtime = _PlayerRuntime()
        with _PinnedClock():
            result = await server.execute_wait_for(
                runtime,
                "players_at_least",
                value=1,
                timeout_s=TIMEOUT_S,
                poll_interval_s=POLL_S,
                on_timeout="return",
            )

        self.assertEqual(
            json.dumps(result),
            '{"ok": true, "satisfied": false, "condition": "players_at_least", '
            '"elapsed_s": 0.1, "probes": 1, "observed": 0, "timed_out": true, '
            '"tool": "wait_for", "not_ready_probes": 0}',
        )
        self.assertEqual(runtime.bridge_calls, 1)

    @slow_test
    async def test_a_log_timeout_still_answers_its_scan_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profiles = _profiles(directory)
            (profiles / "script.log").write_text(
                "SCRIPT : nothing useful\n", encoding="utf-8"
            )
            result = await server.execute_wait_for(
                _LogRuntime(profiles),
                "log_matches",
                pattern="ABSENT-ON-PURPOSE",
                timeout_s=0.6,
                poll_interval_s=POLL_S,
                on_timeout="return",
            )

        self.assertIs(True, result["ok"])
        self.assertIs(True, result["timed_out"])
        self.assertEqual(result["scanned"]["lookback_from"], "lines")


class FileMatchesOnTimeoutTest(PinnedClosePolicy, unittest.IsolatedAsyncioTestCase):
    """`file_matches` goes through its own timeout builder; it follows the mode."""

    def _timeout(self, on_timeout: str) -> dict:
        return server._file_matches_timeout(
            "server",
            "storage_1/persist.cfg",
            0.0,
            0,
            "",
            None,
            [],
            {},
            set(),
            None,
            None,
            on_timeout=on_timeout,
        )

    def test_the_builder_raises_by_default_and_answers_in_return_mode(self) -> None:
        with self.assertRaises(server.ToolError) as caught:
            self._timeout("error")
        payload = _payload(str(caught.exception))
        self.assertEqual(payload["condition"], "file_matches")
        self.assertIs(False, payload["satisfied"])
        self.assertEqual(payload["scanned"]["profile_file"], "storage_1/persist.cfg")
        # What this condition adds to its own answer travels in the error too:
        # a caller that retries keeps the cursor it was reading from.
        self.assertEqual(payload["role"], "server")
        self.assertEqual(payload["profile_file"], "storage_1/persist.cfg")
        self.assertIn("cursor", payload)
        self.assertIsNone(payload["cursor"])
        self.assertNotIn("ok", payload)

        returned = self._timeout("return")
        self.assertIs(True, returned["ok"])
        self.assertIs(True, returned["timed_out"])
        self.assertIsNone(returned["cursor"])

    async def test_execute_wait_for_hands_the_mode_to_file_matches(self) -> None:
        forwarded: dict = {}

        async def fake(runtime: object, **kwargs: object) -> dict:
            forwarded.update(kwargs)
            return {"ok": True}

        runtime = _PlayerRuntime()
        with patch.object(server, "_execute_file_matches", side_effect=fake):
            await server.execute_wait_for(
                runtime,
                "file_matches",
                pattern="needle",
                profile_file="storage_1/persist.cfg",
                timeout_s=1.0,
                on_timeout="return",
            )
        self.assertEqual(forwarded["on_timeout"], "return")


class DescriptionTest(unittest.TestCase):
    @slow_test
    def test_the_description_names_the_error_and_the_opt_out(self) -> None:
        app, _runtime = server.build_app(
            server.ServerConfig(log_sink=lambda _message: None)
        )
        description = app._tool_manager.get_tool("wait_for").description or ""
        self.assertIn("wait_for_timeout", description)
        self.assertIn("on_timeout", description)
        self.assertNotIn("gate on satisfied, not ok", description)


if __name__ == "__main__":
    unittest.main()
