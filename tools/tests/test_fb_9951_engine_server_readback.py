"""fb-20261202-165422-9951: engine_set confirms the engine with a read of the server.

Run c074129a, a mod vehicle whose engine the server runs only with a server
crew: with the client seat alone, engine_set start answered engine_on_server 1
and state_confirmed true while telemetry_read read the server's engine off for
45 s. The field came from the client: MCPClientBridge.c fills it with
EngineIsOn() of the local replica right after EngineStart().

After an engine_set that the client accepted, the tool reads the vehicle the
client drives (vehicle_telemetry without pos gives its type and pos_real) and
then the engine on the server with telemetry_read's object_at read, polling it
for 3 s at most. The bridge here is scripted and the clock is fake: no game, no
socket.
"""

from __future__ import annotations

import asyncio
import copy
import time
import unittest
from typing import Any
from unittest.mock import patch

from dayz_mcp import mod_adapters, server
from dayz_mcp.server import ServerConfig, ToolError, build_app
from tests.mcp_helpers import _content_json
from tests._tiers import slow_test

_TYPE = "ExampleVehicle_01"
_POS = [7500.5, 12.25, 7490.0]
_READ = {"mode": "object_at", "type": _TYPE, "pos": _POS, "radius": 3.0}
_DRIVEN = {
    "ok": 1,
    "found": 1,
    "seated": 1,
    "seat": "driver",
    "type": _TYPE,
    "classname": "ExampleVehicle",
    "direction": [0.0, 0.0, 1.0],
    "engine_on_server": 1,
    "pos_real": _POS,
    "is_owner": 1,
}


def _client(engine: object = 1) -> dict[str, Any]:
    return {"ok": 1, "engine_on_server": engine}


def _server(engine: object = 0, **fields: object) -> dict[str, Any]:
    """telemetry_read's answer. found:0 carries the default engine_on_server, 0."""
    telemetry = {"mode": "object_at", "found": 1, "type": _TYPE, "engine_on_server": engine}
    telemetry.update(fields)
    return {"ok": 1, "telemetry": telemetry}


_NOT_FOUND = {"ok": 1, "telemetry": {"mode": "object_at", "found": 0, "engine_on_server": 0}}


class _Proxy:
    """A module with some names replaced; everything else is the real one's."""

    def __init__(self, module: object, **names: object) -> None:
        self.__dict__.update(names)
        self._module = module

    def __getattr__(self, name: str) -> object:
        return getattr(self._module, name)


class _Bridge:
    """runtime.call_bridge: one script per command, the last answer repeats.

    A call that costs more than the timeout it was given times out, as the
    real one does: the clock moves by the timeout and a ToolError is raised.
    """

    def __init__(self, runtime: Any, costs: dict[str, float], **script: object) -> None:
        self.runtime = runtime
        self.now = 1000.0
        self.costs = {"engine_set": 0.1, "vehicle_telemetry": 0.1, "telemetry_read": 0.05, **costs}
        self.script = {
            name: list(answer) if isinstance(answer, (list, tuple)) else [answer]
            for name, answer in script.items()
        }
        self.calls: list[tuple[str, dict[str, Any], str, float, float]] = []
        self.sleeps: list[float] = []

    async def call(
        self, cmd: str, args: dict[str, Any], peer: str, timeout_s: float, *_fence: object
    ) -> dict[str, Any]:
        assert self.runtime.tool_lock.locked(), f"{cmd} without the tool lock"
        self.calls.append((cmd, copy.deepcopy(args), peer, timeout_s, self.now))
        if self.costs[cmd] > timeout_s + 1e-9:
            self.now += timeout_s
            raise ToolError(f"timeout waiting for {cmd} id=1; {peer} peer last polled 0.1 s ago")
        self.now += self.costs[cmd]
        answers = self.script[cmd]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    async def sleep(self, seconds: float, *_args: object) -> None:
        assert not self.runtime.tool_lock.locked(), "the poll sleeps with the tool lock"
        self.sleeps.append(seconds)
        self.now += seconds

    def reads(self) -> list[tuple[str, dict[str, Any], str, float, float]]:
        return [call for call in self.calls if call[0] == "telemetry_read"]


class EngineServerReadbackTest(unittest.IsolatedAsyncioTestCase):
    async def _call(
        self,
        mode: str = "start",
        timeout_s: float | None = None,
        costs: dict[str, float] | None = None,
        **script: object,
    ) -> dict[str, Any]:
        script.setdefault("engine_set", _client())
        script.setdefault("vehicle_telemetry", _DRIVEN)
        app, runtime = build_app(ServerConfig(log_sink=lambda _message: None))
        self.bridge = _Bridge(runtime, costs or {}, **script)
        runtime.call_bridge = self.bridge.call  # type: ignore[method-assign]
        arguments: dict[str, Any] = {"mode": mode}
        if timeout_s is not None:
            arguments["timeout_s"] = timeout_s
        with patch.object(
            server, "time", _Proxy(time, monotonic=lambda: self.bridge.now)
        ), patch.object(server, "asyncio", _Proxy(asyncio, sleep=self.bridge.sleep)):
            return _content_json(await app.call_tool("engine_set", arguments))

    def _assert_unread(self, result: dict[str, Any], readback: str) -> None:
        self.assertIs(result["command_sent"], True)
        self.assertIn("state_confirmed", result)
        self.assertIsNone(result["state_confirmed"])
        self.assertIn("engine_on_server", result)
        self.assertIsNone(result["engine_on_server"])
        self.assertEqual(result["server_readback"], readback)

    # --- the ticket --------------------------------------------------------

    @slow_test
    async def test_the_client_engine_on_with_the_server_engine_off_is_not_confirmed(self) -> None:
        result = await self._call(telemetry_read=_server(0))

        self.assertIs(result["command_sent"], True)
        self.assertIs(result["state_confirmed"], False)
        self.assertEqual(result["engine_on_server"], 0)
        self.assertIsNotNone(result["engine_on_server"])
        self.assertEqual(result["engine_on_client"], 1)
        self.assertEqual(result["server_readback"], "found")
        self.assertEqual(
            [(cmd, args, peer) for cmd, args, peer, _t, _n in self.bridge.calls[:3]],
            [
                ("engine_set", {"mode": "start"}, "client"),
                ("vehicle_telemetry", {}, "client"),
                ("telemetry_read", _READ, "server"),
            ],
        )

    async def test_the_answer_has_the_client_fields_and_the_four_of_the_tool(self) -> None:
        result = await self._call(
            engine_set={"ok": 1, "engine_on_server": 1, "sent": 1}, telemetry_read=_server(1)
        )

        self.assertEqual(
            result,
            {
                "ok": 1,
                "sent": 1,
                "command_sent": True,
                "state_confirmed": True,
                "engine_on_server": 1,
                "engine_on_client": 1,
                "server_readback": "found",
            },
        )

    # --- the poll ----------------------------------------------------------

    async def test_it_polls_until_the_server_agrees_and_not_once_more(self) -> None:
        result = await self._call(telemetry_read=[_server(0), _server(0), _server(1), _server(0)])

        self.assertIs(result["state_confirmed"], True)
        self.assertEqual(result["engine_on_server"], 1)
        self.assertEqual(len(self.bridge.reads()), 3)

    async def test_a_stop_is_confirmed_by_the_server_engine_off(self) -> None:
        result = await self._call(
            "stop", engine_set=_client(0), telemetry_read=[_server(1), _server(0)]
        )

        self.assertIs(result["state_confirmed"], True)
        self.assertEqual((result["engine_on_server"], result["engine_on_client"]), (0, 0))
        self.assertEqual(len(self.bridge.reads()), 2)

    async def test_a_server_that_never_agrees_is_false_with_its_last_value(self) -> None:
        result = await self._call("stop", engine_set=_client(0), telemetry_read=_server(1))

        self.assertIs(result["state_confirmed"], False)
        self.assertEqual((result["engine_on_server"], result["engine_on_client"]), (1, 0))
        self.assertEqual(result["server_readback"], "found")
        reads = self.bridge.reads()
        # Every 0.25 s, for 3 s at most, whatever timeout_s (15 s by default).
        self.assertGreaterEqual(len(reads), 8)
        self.assertLessEqual(reads[-1][4] - reads[0][4], 3.0 + 1e-6)
        self.assertTrue(self.bridge.sleeps)
        for seconds in self.bridge.sleeps:
            self.assertGreater(seconds, 0.0)
            self.assertLessEqual(seconds, 0.25 + 1e-9)
        self.assertLessEqual(self.bridge.now - reads[0][4], 3.0 + 0.05 + 1e-6)

    @slow_test
    async def test_a_last_read_cut_short_keeps_the_last_reading(self) -> None:
        # The 3 s end in the middle of a read for most read times. The server
        # was read, and it did not agree: that is false, not "could not read".
        for cost in (0.08, 0.12, 0.2, 0.31, 0.45, 0.8):
            with self.subTest(read_s=cost):
                result = await self._call(telemetry_read=_server(0), costs={"telemetry_read": cost})
                self.assertIs(result["state_confirmed"], False)
                self.assertEqual(result["engine_on_server"], 0)
                self.assertIsNotNone(result["engine_on_server"])
                self.assertEqual(result["server_readback"], "found")
                reads = self.bridge.reads()
                self.assertLessEqual(self.bridge.now - reads[0][4], 3.0 + 1e-6)

    @slow_test
    async def test_an_error_after_a_reading_keeps_the_reading(self) -> None:
        for error in (ToolError("timeout waiting for telemetry_read id=9; x"), ToolError("ambiguous_fixture")):
            with self.subTest(str(error)):
                result = await self._call(
                    "stop", engine_set=_client(0), telemetry_read=[_server(1), _server(1), error]
                )
                self.assertIs(result["state_confirmed"], False)
                self.assertEqual((result["engine_on_server"], result["server_readback"]), (1, "found"))

    @slow_test
    async def test_a_server_too_slow_for_the_window_is_a_timeout(self) -> None:
        result = await self._call(telemetry_read=_server(1), costs={"telemetry_read": 3.5})
        self._assert_unread(result, "timeout")
        self.assertEqual(len(self.bridge.reads()), 1)

    @slow_test
    async def test_the_whole_call_stays_within_timeout_s(self) -> None:
        result = await self._call(timeout_s=1.0, telemetry_read=_server(0))

        self.assertIs(result["state_confirmed"], False)
        self.assertGreaterEqual(len(self.bridge.reads()), 2)
        self.assertEqual(self.bridge.calls[0][3], 1.0)
        for cmd, _args, _peer, timeout, now in self.bridge.calls[1:]:
            with self.subTest(cmd=cmd, at=now - 1000.0):
                self.assertGreater(timeout, 0.0)
                self.assertLessEqual(timeout, 1001.0 - now + 1e-6)
        self.assertLessEqual(self.bridge.now, 1001.0 + 0.05 + 1e-6)

    async def test_a_client_that_takes_the_whole_timeout_is_still_answered(self) -> None:
        # The command was accepted: it must not turn into an error, and there
        # is no time left to read the server.
        result = await self._call(
            timeout_s=1.0, costs={"engine_set": 1.0}, telemetry_read=_server(1)
        )

        self.assertIs(result["command_sent"], True)
        self.assertEqual(result["engine_on_client"], 1)
        self.assertIsNone(result["state_confirmed"])
        self.assertIsNone(result["engine_on_server"])
        self.assertIsInstance(result["server_readback"], str)
        self.assertNotIn(result["server_readback"], ("", "found"))

    # --- what the server could not say -------------------------------------

    @slow_test
    async def test_a_vehicle_the_server_does_not_find_confirms_nothing(self) -> None:
        # found:0 carries the default engine_on_server 0: with stop, taking it
        # for a reading would confirm an engine nobody read.
        for mode, client in (("start", 1), ("stop", 0)):
            with self.subTest(mode=mode):
                result = await self._call(mode, engine_set=_client(client), telemetry_read=_NOT_FOUND)
                self._assert_unread(result, "not_found")
                self.assertEqual(result["engine_on_client"], client)

    @slow_test
    async def test_two_vehicles_of_the_type_confirm_nothing(self) -> None:
        for message in ("ambiguous_fixture", "ambiguous_fixture; type=x"):
            with self.subTest(message):
                result = await self._call("stop", telemetry_read=ToolError(message))
                self._assert_unread(result, "ambiguous")

    @slow_test
    async def test_another_error_of_the_server_read_is_named_by_its_code(self) -> None:
        for error, code in (
            (ToolError("bad_args"), "bad_args"),
            (
                ToolError("timeout waiting for telemetry_read id=12; server peer last polled 9.1 s ago"),
                "timeout",
            ),
            (ToolError("version_blocked:bridge None != '13'"), "version_blocked"),
        ):
            with self.subTest(code):
                result = await self._call("stop", telemetry_read=error)
                self._assert_unread(result, code)
                self.assertEqual(result["engine_on_client"], 1)

    @slow_test
    async def test_a_server_that_is_not_ready_confirms_nothing(self) -> None:
        # call_bridge answers this envelope, it does not raise.
        envelope = {
            "ok": False,
            "error": "game_not_ready:reason=server_not_ready",
            "code": "not_ready",
            "reason": "server_not_ready",
            "next_step": "bridge_status",
        }
        result = await self._call("stop", engine_set=_client(0), telemetry_read=envelope)

        self.assertIsNone(result["state_confirmed"])
        self.assertIsNone(result["engine_on_server"])
        self.assertIn(result["server_readback"], ("game_not_ready", "not_ready"))
        self.assertEqual(result["ok"], 1)

    @slow_test
    async def test_an_engine_field_that_is_not_0_or_1_is_not_a_reading(self) -> None:
        for value in (None, "0", 2, 0.0, []):
            with self.subTest(value=value):
                result = await self._call("stop", telemetry_read=_server(value))
                self.assertIsNone(result["state_confirmed"])
                self.assertIsNone(result["engine_on_server"])
        for telemetry in (None, [], {"found": 1}):
            with self.subTest(telemetry=telemetry):
                result = await self._call("stop", telemetry_read={"ok": 1, "telemetry": telemetry})
                self.assertIsNone(result["state_confirmed"])
                self.assertIsNone(result["engine_on_server"])

    # --- a vehicle the client gives no position of --------------------------

    @slow_test
    async def test_no_position_of_the_vehicle_reads_no_server(self) -> None:
        motorbike = {
            "ok": 1,
            "found": 1,
            "seated": 1,
            "seat": "driver",
            "type": "Motorbike_01_Blue",
            "classname": "MotorbikeScript",
            "direction": [0.0, 0.0, 1.0],
        }
        for label, driven in (
            ("a motorbike", motorbike),
            ("an empty position", {**_DRIVEN, "pos_real": []}),
            ("two numbers", {**_DRIVEN, "pos_real": [1.0, 2.0]}),
            ("not numbers", {**_DRIVEN, "pos_real": ["1", "2", "3"]}),
            ("not finite", {**_DRIVEN, "pos_real": [1.0, float("inf"), 2.0]}),
            ("no vehicle", {"ok": 1, "found": 0}),
        ):
            with self.subTest(label):
                result = await self._call(vehicle_telemetry=driven, telemetry_read=_server(1))
                self._assert_unread(result, "no_position")
                self.assertEqual(result["engine_on_client"], 1)
                self.assertEqual(
                    [call[0] for call in self.bridge.calls], ["engine_set", "vehicle_telemetry"]
                )

    async def test_an_error_of_the_client_read_is_named_and_reads_no_server(self) -> None:
        result = await self._call(
            vehicle_telemetry=ToolError("timeout waiting for vehicle_telemetry id=7; client peer"),
            telemetry_read=_server(1),
        )

        self._assert_unread(result, "timeout")
        self.assertEqual(result["engine_on_client"], 1)
        self.assertEqual([call[0] for call in self.bridge.calls], ["engine_set", "vehicle_telemetry"])

    # --- the client's answer -----------------------------------------------

    @slow_test
    async def test_a_client_answer_without_the_engine_leaves_it_null(self) -> None:
        result = await self._call(engine_set={"ok": 1}, telemetry_read=_server(1))

        self.assertIs(result["state_confirmed"], True)
        self.assertEqual(result["engine_on_server"], 1)
        self.assertIsNone(result["engine_on_client"])

    @slow_test
    async def test_a_command_the_client_refuses_answers_as_before_and_reads_nothing(self) -> None:
        for code in (
            "not_seated",
            "not_a_car",
            "not_driver",
            "not_owner",
            "timeout waiting for engine_set id=3; client peer last polled 8.0 s ago",
        ):
            with self.subTest(code):
                with self.assertRaises(ToolError) as raised:
                    await self._call(engine_set=ToolError(code), telemetry_read=_server(1))
                self.assertEqual(str(raised.exception), f"Error executing tool engine_set: {code}")
                self.assertEqual([call[0] for call in self.bridge.calls], ["engine_set"])

    async def test_a_bad_mode_sends_nothing(self) -> None:
        with self.assertRaises(ToolError) as raised:
            await self._call("idle", telemetry_read=_server(1))
        self.assertIn("bad_mode", str(raised.exception))
        self.assertEqual(self.bridge.calls, [])

    async def test_a_type_with_a_mod_adapter_needs_no_mod_block(self) -> None:
        # The read is about the engine: a reply without the adapter's fields
        # is a reading, not bridge_without_mod_fields.
        adapted = "LFHeli_OH1"
        self.assertIsNotNone(mod_adapters.bridge_mod_args(adapted))
        result = await self._call(
            vehicle_telemetry={**_DRIVEN, "type": adapted},
            telemetry_read=_server(1, type=adapted),
        )

        self.assertIs(result["state_confirmed"], True)
        args = self.bridge.reads()[0][1]
        self.assertEqual({key: args[key] for key in _READ}, {**_READ, "type": adapted})


class EngineSetDescriptionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        app, _runtime = build_app(ServerConfig(log_sink=lambda _message: None))
        tools = {tool.name: tool for tool in await app.list_tools()}
        self.description = " ".join((tools["engine_set"].description or "").split())

    @slow_test
    def test_it_says_which_side_each_field_comes_from(self) -> None:
        for text in (
            "state_confirmed",
            "engine_on_server",
            "engine_on_client",
            "server_readback",
            "no_position",
            "accepted, not confirmed",
        ):
            with self.subTest(text):
                self.assertIn(text, self.description)
        self.assertIn("on the server", self.description)
        self.assertIn("local replica", self.description)

    def test_it_says_when_vehicle_enter_is_needed_without_naming_a_mod(self) -> None:
        self.assertIn("vehicle_enter", self.description)
        lowered = self.description.lower()
        self.assertIn("server seat", lowered)
        for name in ("lfheli", "lf_", "helicopter", "nexotrain"):
            self.assertNotIn(name, lowered)


if __name__ == "__main__":
    unittest.main()
