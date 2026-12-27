from __future__ import annotations

import asyncio
import contextlib
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp.exceptions import ToolError

from tests._addon_paths import addon_root
from dayz_mcp import loopback, server
from dayz_mcp.session_coordination import READ_ONLY_COMMANDS, command_requires_lease
from tests._tiers import slow_test


COMMAND = "player_teleport"
VALID_ARGS = {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0]}
BRIDGE_PATH = addon_root() / "scripts" / "5_Mission" / "MCPBridge.c"
ON_FOOT = {"ok": 1, "seated": 0, "is_authority_owner": 0}
LIVE_CLIENT = {"client_peer": {"last_poll_age_s": 0.1}}
DEAD_CLIENT = {"client_peer": {"last_poll_age_s": None}}
STALE_CLIENT = {"client_peer": {"last_poll_age_s": 20.0}}


def _method_body(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1 : index]
    raise AssertionError(f"unterminated method: {signature}")


def _content_json(content: object) -> dict:
    if isinstance(content, tuple):
        _blocks, structured = content
        if isinstance(structured, dict):
            return structured
        content = _blocks
    parsed = json.loads(content[0].text)  # type: ignore[index,union-attr]
    if not isinstance(parsed, dict):
        raise AssertionError("expected dict")
    return parsed


_WRAPPER = f"Error executing tool {COMMAND}: "


def _error_message(exc: BaseException) -> str:
    text = str(exc)
    return text[len(_WRAPPER) :] if text.startswith(_WRAPPER) else text


def _braced_block(source: str, open_brace: int) -> tuple[str, int]:
    depth = 0
    for index in range(open_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace + 1 : index], index + 1
    raise AssertionError("unterminated block")


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _ClockTime:
    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def __getattr__(self, name: str):
        return getattr(time, name)


class _ClockAsyncio:
    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock

    async def sleep(self, seconds: float) -> None:
        await self._clock.sleep(seconds)

    def __getattr__(self, name: str):
        return getattr(asyncio, name)


@contextlib.contextmanager
def _fake_clock(clock: _FakeClock):
    with (
        patch.object(server, "time", _ClockTime(clock)),
        patch.object(server, "asyncio", _ClockAsyncio(clock)),
    ):
        yield


class PlayerTeleportIngressTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state = loopback.ServerState("test-key")
        from tests.fence_helpers import bind_both_peers

        bind_both_peers(self.state)

    def test_happy_path_server_mutating(self) -> None:
        self.assertIn(COMMAND, loopback.SERVER_COMMANDS)
        self.assertEqual(loopback.peer_for_command(COMMAND), "server")
        self.assertNotIn(COMMAND, READ_ONLY_COMMANDS)
        self.assertTrue(command_requires_lease(COMMAND))

        status, body = self.state.enqueue_command(COMMAND, dict(VALID_ARGS))
        self.assertEqual(status, 200)
        self.assertEqual(body["peer"], "server")

    def test_rejects_bad_args(self) -> None:
        invalid = [
            {},
            {"pos": [1.0, 2.0]},
            {"pos": [1.0, 2.0, 3.0, 4.0]},
            {"pos": [float("nan"), 0.0, 0.0]},
            {"pos": [0.0, 0.0, 0.0], "extra": 1},
        ]
        for args in invalid:
            with self.subTest(args=args):
                status, body = self.state.enqueue_command(COMMAND, args)  # type: ignore[arg-type]
                self.assertEqual(status, 400)
                self.assertEqual(body, {"error": "bad_args"})


class PlayerTeleportEnforceContractTest(unittest.TestCase):
    def test_handler_snaps_y_zero_and_errors_without_player(self) -> None:
        source = BRIDGE_PATH.read_text(encoding="utf-8")
        body = _method_body(source, "protected bool DispatchPlayerTeleport(")
        required = [
            "ValidatePositionArgs(command.args)",
            "ResolvePlayer(command.args, resolveError)",
            "result.error = resolveError",
            "position[1] == 0",
            "SurfaceY(position[0], position[2])",
            "GetCommand_Vehicle()",
            "GetTransport()",
            "GetParent()",
            "IsAuthorityOwner()",
            'result.error = "occupant_client_seated"',
            "IsInTransport()",
            "SetTransform(mat)",
            "player.SetPosition(position)",
            "applied = veh.GetPosition()",
            "applied = player.GetPosition()",
            "result.pos_real = new array<float>()",
        ]
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, body)
        self.assertNotIn("PluginDeveloper", body)

    def test_vehicle_branch_reports_the_transport_position(self) -> None:
        # Gate 2026-08-17: with the occupant seated, pos_real came back as the PREVIOUS position
        # because player.GetPosition() lags SetTransform by a sim frame. The transport is what
        # moved, so the vehicle branch must read it back; the single stale read after both
        # branches must be gone.
        source = BRIDGE_PATH.read_text(encoding="utf-8")
        body = _method_body(source, "protected bool DispatchPlayerTeleport(")
        self.assertNotIn("vector applied = player.GetPosition()", body)
        set_transform = body.index("veh.SetTransform(mat)")
        transport_read = body.index("applied = veh.GetPosition()")
        occupant_read = body.index("applied = player.GetPosition()")
        publish = body.index("VectorToArray(applied, result.pos_real)")
        self.assertLess(set_transform, transport_read)
        self.assertLess(transport_read, occupant_read)
        self.assertLess(occupant_read, publish)
        self.assertEqual(body.count("veh.SetTransform(mat)"), 1)
        self.assertLess(
            body.index('result.error = "occupant_client_seated"'),
            set_transform,
        )


class PlayerTeleportClimbRefusalSourceTest(unittest.TestCase):
    """A player on foot who is climbing is refused instead of moved."""

    def _branches(self) -> tuple[str, str, str, str]:
        body = _method_body(
            BRIDGE_PATH.read_text(encoding="utf-8"),
            "protected bool DispatchPlayerTeleport(",
        )
        vehicle_open = body.index("{", body.index("if (veh)"))
        vehicle, after_vehicle = _braced_block(body, vehicle_open)
        seated_head = body.index("else if (player.IsInTransport())", after_vehicle)
        seated, after_seated = _braced_block(body, body.index("{", seated_head))
        foot_head = body.index("else", after_seated)
        foot, _foot_end = _braced_block(body, body.index("{", foot_head))
        return vehicle, seated, foot, body

    def test_on_foot_branch_refuses_a_climb_before_moving(self) -> None:
        _vehicle, _seated, foot, body = self._branches()
        guard = foot.index("DayZPlayerConstants.COMMANDID_CLIMB")
        self.assertIn("player.GetCurrentCommandID()", foot[:guard])
        ok_false = foot.index("result.ok = false", guard)
        code = foot.index('result.error = "player_climbing"', ok_false)
        reply = foot.index("return true", code)
        move = foot.index("player.SetPosition(position)", reply)
        self.assertLess(guard, ok_false)
        self.assertLess(code, move)
        self.assertEqual(body.count("player.SetPosition(position)"), 1)
        self.assertEqual(body.count("player_climbing"), 1)

    def test_seated_and_vehicle_branches_carry_no_player_climbing(self) -> None:
        vehicle, seated, _foot, _body = self._branches()
        for name, branch in (("vehicle", vehicle), ("seated", seated)):
            with self.subTest(branch=name):
                self.assertNotIn("player_climbing", branch)
                self.assertNotIn("COMMANDID_CLIMB", branch)


class PlayerTeleportClimbWordingTest(unittest.IsolatedAsyncioTestCase):
    async def test_description_says_a_climbing_player_is_moved_when_the_climb_ends(self) -> None:
        app, _runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        tools = {tool.name: tool for tool in await app.list_tools()}
        text = tools[COMMAND].description or ""
        self.assertIn("climbing", text)
        self.assertIn("vaulting", text)
        self.assertIn("player_climbing", text)
        self.assertIn("nobody was moved", text)


class PlayerTeleportAppToolTest(unittest.IsolatedAsyncioTestCase):
    async def _build(self, client_status: dict | None = None):
        app, runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        tools = {tool.name for tool in await app.list_tools()}
        self.assertIn(COMMAND, tools)
        payload = LIVE_CLIENT if client_status is None else client_status
        runtime.bridge_status_payload = AsyncMock(return_value=payload)
        return app, runtime

    @slow_test
    async def test_skip_clearance_forwards_directly(self) -> None:
        app, runtime = await self._build()
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(
                side_effect=[
                    ON_FOOT,
                    {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]},
                ]
            ),
        ) as call:
            await app.call_tool(
                COMMAND,
                {
                    "uid": "player-1", "pos": [7500.0, 0.0, 7500.0],
                    "skip_clearance_check": True,
                    "timeout_s": 1.0,
                },
            )
        self.assertEqual(
            [item.args[0] for item in call.await_args_list],
            ["vehicle_telemetry", COMMAND],
        )
        self.assertEqual(
            call.await_args_list[1].args,
            (COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0]}, "server", 1.0),
        )

    @slow_test
    async def test_clear_column_probes_then_teleports(self) -> None:
        app, runtime = await self._build()
        responses = [
            ON_FOOT,
            {"ok": 1, "y": 10.0, "type": "cp_concrete2"},
            {"ok": 1, "raycast": {"hit": True, "pos": [7500.0, 10.02, 7500.0]}},
            {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]},
        ]
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=responses)
        ) as call:
            await app.call_tool(
                COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
            )
        self.assertEqual(call.await_count, 4)
        telemetry, first, second, third = call.await_args_list
        self.assertEqual(telemetry.args[0], "vehicle_telemetry")
        self.assertEqual(first.args[0], "surface_query")
        self.assertEqual(second.args[0], "scene_raycast")
        self.assertEqual(second.args[1]["from"], [7500.0, 40.0, 7500.0])
        self.assertEqual(second.args[1]["to"], [7500.0, 5.0, 7500.0])
        self.assertEqual(second.args[1]["intersect"], "geom")
        self.assertEqual(second.args[1]["ignore"], "player")
        self.assertEqual(second.args[1]["uid"], "player-1")
        self.assertEqual(third.args[0], COMMAND)

    @slow_test
    async def test_covered_column_refuses_without_teleporting(self) -> None:
        app, runtime = await self._build()
        responses = [
            ON_FOOT,
            {"ok": 1, "y": 10.0},
            {
                "ok": 1,
                "raycast": {
                    "hit": True,
                    "pos": [7500.0, 25.0, 7500.0],
                    "object_type": "Land_Airport_Hangar",
                },
            },
        ]
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=responses)
        ) as call:
            await app.call_tool(
                COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
            )
        awaited = [item.args[0] for item in call.await_args_list]
        self.assertEqual(awaited, ["vehicle_telemetry", "surface_query", "scene_raycast"])

    async def test_no_ground_hit_refuses_without_teleporting(self) -> None:
        app, runtime = await self._build()
        responses = [
            ON_FOOT,
            {"ok": 1, "y": 10.0},
            {"ok": 1, "raycast": {"hit": False, "pos": []}},
        ]
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=responses)
        ) as call:
            await app.call_tool(
                COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
            )
        awaited = [item.args[0] for item in call.await_args_list]
        self.assertEqual(awaited, ["vehicle_telemetry", "surface_query", "scene_raycast"])

    async def test_a_null_ray_hit_height_refuses_instead_of_raising(self) -> None:
        # A non-finite value of the ray reply arrives as null: the clearance
        # probe must answer clearance_unverified, not raise on float(None).
        app, runtime = await self._build()
        responses = [
            ON_FOOT,
            {"ok": 1, "y": 10.0},
            {"ok": 1, "raycast": {"hit": True, "pos": [7500.0, None, 7500.0]}},
        ]
        with patch.object(runtime, "call_bridge", new=AsyncMock(side_effect=responses)) as call:
            result = await app.call_tool(
                COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
            )
        awaited = [item.args[0] for item in call.await_args_list]
        self.assertEqual(awaited, ["vehicle_telemetry", "surface_query", "scene_raycast"])
        payload = _content_json(result)
        self.assertEqual(payload["error"], "clearance_unverified")

    @slow_test
    async def test_a_refused_clearance_ray_names_its_cause(self) -> None:
        # #519 P2-3: a uid that is not connected (or a ray out of recasts, or a
        # bridge refused for its arg contract) is clearance_unverified with the
        # ray's own error, not "found no ground".
        for ray_error in ("player_not_found", "raycast_budget_exhausted", "arg_contract_mismatch"):
            with self.subTest(ray_error=ray_error):
                app, runtime = await self._build()
                responses = [
                    ON_FOOT,
                    {"ok": 1, "y": 10.0},
                    {"ok": False, "error": ray_error, "raycast": {"hit": False, "budget_exhausted": True}},
                ]
                with patch.object(
                    runtime, "call_bridge", new=AsyncMock(side_effect=responses)
                ) as call:
                    result = await app.call_tool(
                        COMMAND, {"uid": "nobody", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
                    )
                awaited = [item.args[0] for item in call.await_args_list]
                self.assertEqual(awaited, ["vehicle_telemetry", "surface_query", "scene_raycast"])
                payload = _content_json(result)
                self.assertEqual(payload["error"], "clearance_unverified")
                self.assertEqual(payload["ray_error"], ray_error)
                self.assertIn(ray_error, payload["detail"])

    @slow_test
    async def test_a_clearance_ray_refused_at_enqueue_still_names_its_cause(self) -> None:
        # Sol 6.2 P2-C: a 409 at enqueue raises ToolError inside call_bridge;
        # it must still be clearance_unverified with ray_error, not escape.
        from mcp.server.fastmcp.exceptions import ToolError

        for refused in ("arg_contract_mismatch", "bridge_capability_missing"):
            with self.subTest(refused=refused):
                app, runtime = await self._build()
                responses = [ON_FOOT, {"ok": 1, "y": 10.0}, ToolError(refused)]
                with patch.object(
                    runtime, "call_bridge", new=AsyncMock(side_effect=responses)
                ) as call:
                    result = await app.call_tool(
                        COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
                    )
                awaited = [item.args[0] for item in call.await_args_list]
                self.assertEqual(awaited, ["vehicle_telemetry", "surface_query", "scene_raycast"])
                payload = _content_json(result)
                self.assertEqual(payload["error"], "clearance_unverified")
                self.assertEqual(payload["ray_error"], refused)
                self.assertIn(refused, payload["detail"])

    @slow_test
    async def test_a_blank_uid_is_bad_args_before_any_probe(self) -> None:
        app, runtime = await self._build()
        with patch.object(runtime, "call_bridge", new=AsyncMock(return_value={"ok": 1})) as call:
            with self.assertRaises(Exception) as caught:
                await app.call_tool(
                    COMMAND, {"uid": "   ", "pos": [7500.0, 0.0, 7500.0], "timeout_s": 1.0}
                )
        call.assert_not_awaited()
        self.assertIn("uid", str(caught.exception))

    async def test_explicit_above_surface_target_skips_the_column_probe(self) -> None:
        app, runtime = await self._build()
        responses = [
            ON_FOOT,
            {"ok": 1, "y": 10.0},
            {"ok": 1, "pos_real": [7500.0, 50.0, 7500.0]},
        ]
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=responses)
        ) as call:
            await app.call_tool(
                COMMAND, {"uid": "player-1", "pos": [7500.0, 50.0, 7500.0], "timeout_s": 1.0}
            )
        awaited = [item.args[0] for item in call.await_args_list]
        self.assertEqual(awaited, ["vehicle_telemetry", "surface_query", COMMAND])

    @slow_test
    async def test_client_seated_occupant_is_refused_without_teleporting(self) -> None:
        app, runtime = await self._build()
        telemetry = {
            "ok": 1,
            "seated": 1,
            "is_owner": 1,
            "is_authority_owner": 0,
        }
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(return_value=telemetry)
        ) as call:
            result = _content_json(
                await app.call_tool(
                    COMMAND,
                    {
                        "uid": "player-1", "pos": [7500.0, 0.0, 7500.0],
                        "skip_clearance_check": True,
                        "timeout_s": 1.0,
                    },
                )
            )
        self.assertEqual(result.get("error"), "occupant_client_seated")
        self.assertIn("ActionGetOutTransport", result.get("hint"))
        self.assertIn("seated 0 in vehicle_telemetry", result.get("hint"))
        self.assertEqual([item.args[0] for item in call.await_args_list], ["vehicle_telemetry"])

    @slow_test
    async def test_authority_owned_occupant_still_teleports(self) -> None:
        app, runtime = await self._build()
        responses = [
            {"ok": 1, "seated": 1, "is_owner": 0, "is_authority_owner": 1},
            {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]},
        ]
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=responses)
        ) as call:
            await app.call_tool(
                COMMAND,
                {
                    "uid": "player-1", "pos": [7500.0, 0.0, 7500.0],
                    "skip_clearance_check": True,
                    "timeout_s": 1.0,
                },
            )
        self.assertEqual(
            [item.args[0] for item in call.await_args_list],
            ["vehicle_telemetry", COMMAND],
        )

    @slow_test
    async def test_no_client_peer_skips_telemetry_and_teleports(self) -> None:
        app, runtime = await self._build(DEAD_CLIENT)
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(return_value={"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}),
        ) as call:
            await app.call_tool(
                COMMAND,
                {
                    "uid": "player-1", "pos": [7500.0, 0.0, 7500.0],
                    "skip_clearance_check": True,
                    "timeout_s": 1.0,
                },
            )
        self.assertEqual([item.args[0] for item in call.await_args_list], [COMMAND])
        self.assertEqual(
            call.await_args_list[0].args,
            (COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0]}, "server", 1.0),
        )

    @slow_test
    async def test_stale_client_peer_skips_telemetry_and_teleports(self) -> None:
        app, runtime = await self._build(STALE_CLIENT)
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(return_value={"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}),
        ) as call:
            await app.call_tool(
                COMMAND,
                {
                    "uid": "player-1", "pos": [7500.0, 0.0, 7500.0],
                    "skip_clearance_check": True,
                    "timeout_s": 1.0,
                },
            )
        self.assertEqual([item.args[0] for item in call.await_args_list], [COMMAND])

    async def test_unreadable_status_skips_telemetry_and_teleports(self) -> None:
        app, runtime = await self._build()
        runtime.bridge_status_payload = AsyncMock(side_effect=RuntimeError("status down"))
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(return_value={"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}),
        ) as call:
            await app.call_tool(
                COMMAND,
                {
                    "uid": "player-1", "pos": [7500.0, 0.0, 7500.0],
                    "skip_clearance_check": True,
                    "timeout_s": 1.0,
                },
            )
        self.assertEqual([item.args[0] for item in call.await_args_list], [COMMAND])


class PlayerTeleportClimbRetryTest(unittest.IsolatedAsyncioTestCase):
    """fb-20261222-232808-9006: a climb undoes the teleport, so the tool asks again."""

    async def _build(self, client_status: dict | None = None):
        app, runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        payload = DEAD_CLIENT if client_status is None else client_status
        runtime.bridge_status_payload = AsyncMock(return_value=payload)
        return app, runtime

    @staticmethod
    def _always_climbing(*_args, **_kwargs):
        raise ToolError("player_climbing")

    async def _call(self, app, clock: _FakeClock, **overrides):
        arguments: dict = {
            "uid": "player-1",
            "pos": [7500.0, 0.0, 7500.0],
            "skip_clearance_check": True,
            "timeout_s": 2.0,
        }
        arguments.update(overrides)
        with _fake_clock(clock):
            return await app.call_tool(COMMAND, arguments)

    async def test_one_refusal_then_ok_asks_twice_with_the_same_arguments(self) -> None:
        app, runtime = await self._build()
        clock = _FakeClock()
        answer = {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(side_effect=[ToolError("player_climbing"), answer]),
        ) as call:
            result = _content_json(await self._call(app, clock))
        self.assertEqual(result, answer)
        self.assertEqual(call.await_count, 2)
        first, second = call.await_args_list
        expected = (COMMAND, {"uid": "player-1", "pos": [7500.0, 0.0, 7500.0]}, "server", 2.0)
        self.assertEqual(first.args, expected)
        self.assertEqual(second.args[:3], first.args[:3])
        self.assertEqual(second.args[3], 1.75)
        self.assertEqual(clock.sleeps, [0.25])
        self.assertEqual(clock.now, 0.25)

    async def test_two_refusals_then_ok_asks_three_times(self) -> None:
        app, runtime = await self._build()
        clock = _FakeClock()
        answer = {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(
                side_effect=[
                    ToolError("player_climbing"),
                    ToolError("player_climbing"),
                    answer,
                ]
            ),
        ) as call:
            result = _content_json(await self._call(app, clock))
        self.assertEqual(result, answer)
        self.assertEqual(call.await_count, 3)
        self.assertEqual(
            [item.args[3] for item in call.await_args_list], [2.0, 1.75, 1.5]
        )
        self.assertEqual(clock.sleeps, [0.25, 0.25])
        self.assertEqual(clock.now, 0.5)

    async def test_always_climbing_fails_at_the_window(self) -> None:
        app, runtime = await self._build()
        clock = _FakeClock()
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=self._always_climbing)
        ) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(app, clock, timeout_s=15.0)
        self.assertEqual(call.await_count, 12)
        self.assertEqual(clock.sleeps, [0.25] * 11)
        self.assertEqual(clock.now, 2.75)
        text = _error_message(caught.exception)
        self.assertTrue(text.startswith("player_climbing; "), text)
        self.assertIn("nobody was moved", text)
        self.assertIn("repeat the call", text)

    async def test_one_whole_delay_left_raises_at_once(self) -> None:
        app, runtime = await self._build()
        clock = _FakeClock()
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=self._always_climbing)
        ) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(
                    app, clock, timeout_s=server.PLAYER_CLIMB_RETRY_DELAY_S
                )
        self.assertEqual(call.await_count, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(clock.now, 0.0)
        self.assertTrue(_error_message(caught.exception).startswith("player_climbing; "))

    async def test_less_than_one_delay_left_raises_without_sleeping(self) -> None:
        app, runtime = await self._build()
        clock = _FakeClock()
        ask = self._timed_asks(
            clock,
            (0.0, ToolError("player_climbing")),
            (0.7, ToolError("player_climbing")),
        )
        with patch.object(runtime, "call_bridge", new=AsyncMock(side_effect=ask)) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(app, clock, timeout_s=1.0)
        self.assertEqual(call.await_count, 2)
        self.assertEqual(clock.sleeps, [0.25])
        self.assertAlmostEqual(clock.now, 0.95, places=9)
        self.assertTrue(_error_message(caught.exception).startswith("player_climbing; "))

    async def test_a_shorter_timeout_s_bounds_the_wait(self) -> None:
        for timeout_s, expected_asks, expected_now in ((1.0, 4, 0.75), (0.6, 3, 0.5)):
            with self.subTest(timeout_s=timeout_s):
                app, runtime = await self._build()
                clock = _FakeClock()
                with patch.object(
                    runtime,
                    "call_bridge",
                    new=AsyncMock(side_effect=self._always_climbing),
                ) as call:
                    with self.assertRaises(ToolError) as caught:
                        await self._call(app, clock, timeout_s=timeout_s)
                self.assertEqual(call.await_count, expected_asks)
                self.assertEqual(clock.now, expected_now)
                self.assertLessEqual(clock.now, timeout_s)
                self.assertEqual(sum(clock.sleeps), expected_now)
                budgets = [item.args[3] for item in call.await_args_list]
                self.assertEqual(budgets[0], timeout_s)
                self.assertTrue(all(0.0 < budget <= timeout_s for budget in budgets))
                self.assertTrue(_error_message(caught.exception).startswith("player_climbing; "))

    async def test_other_failures_are_asked_once_and_keep_their_error(self) -> None:
        cases: tuple[BaseException, ...] = (
            ToolError("no_player"),
            ToolError("timeout waiting for player_teleport id=7; server has not polled"),
            asyncio.CancelledError(),
        )
        for raised in cases:
            with self.subTest(raised=repr(raised)):
                app, runtime = await self._build()
                clock = _FakeClock()
                with patch.object(
                    runtime, "call_bridge", new=AsyncMock(side_effect=raised)
                ) as call:
                    with self.assertRaises(type(raised)) as caught:
                        await self._call(app, clock)
                self.assertEqual(call.await_count, 1)
                self.assertEqual(clock.sleeps, [])
                if isinstance(raised, ToolError):
                    self.assertEqual(_error_message(caught.exception), str(raised))

    async def test_a_second_ask_refused_for_another_reason_gives_that_reason(self) -> None:
        app, runtime = await self._build()
        clock = _FakeClock()
        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(
                side_effect=[ToolError("player_climbing"), ToolError("no_player")]
            ),
        ) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(app, clock)
        self.assertEqual(call.await_count, 2)
        self.assertEqual(clock.sleeps, [0.25])
        self.assertEqual(_error_message(caught.exception), "no_player")

    async def test_seat_and_clearance_checks_are_not_repeated(self) -> None:
        app, runtime = await self._build(LIVE_CLIENT)
        clock = _FakeClock()
        responses = [
            ON_FOOT,
            {"ok": 1, "y": 10.0},
            {"ok": 1, "raycast": {"hit": True, "pos": [7500.0, 10.02, 7500.0]}},
            ToolError("player_climbing"),
            {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]},
        ]
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=responses)
        ) as call:
            result = _content_json(
                await self._call(app, clock, skip_clearance_check=False)
            )
        self.assertEqual(result["pos_real"], [7500.0, 10.0, 7500.0])
        awaited = [item.args[0] for item in call.await_args_list]
        self.assertEqual(
            awaited,
            ["vehicle_telemetry", "surface_query", "scene_raycast", COMMAND, COMMAND],
        )
        self.assertEqual(clock.sleeps, [0.25])

    def _timed_asks(self, clock: _FakeClock, *outcomes: tuple[float, object]):
        """call_bridge side effect: each ask holds the clock for its duration, then answers or refuses."""
        pending = list(outcomes)

        async def ask(*_args, **_kwargs):
            seconds, outcome = pending.pop(0)
            clock.now += seconds
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return ask

    async def test_a_slow_first_ask_is_bounded_by_timeout_s(self) -> None:
        # The first ask's own 0.8 s counts against timeout_s=1.0: 0.2 s left,
        # less than one retry delay, so the refusal is the answer at once.
        app, runtime = await self._build()
        clock = _FakeClock()
        answer = {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}
        ask = self._timed_asks(
            clock,
            (0.8, ToolError("player_climbing")),
            (0.7, ToolError("player_climbing")),
            (0.8, answer),
        )
        with patch.object(runtime, "call_bridge", new=AsyncMock(side_effect=ask)) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(app, clock, timeout_s=1.0)
        self.assertEqual(call.await_count, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertLessEqual(clock.now, 1.0)
        self.assertAlmostEqual(clock.now, 0.8, places=9)
        self.assertTrue(_error_message(caught.exception).startswith("player_climbing; "))

    async def test_an_ask_sent_before_the_window_ends_is_waited_for_its_answer(self) -> None:
        # The 3 s window decides whether an ask goes out, not how long it may take:
        # the ask at 2.5 s gets the rest of timeout_s and its answer is returned.
        app, runtime = await self._build()
        clock = _FakeClock()
        answer = {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}
        ask = self._timed_asks(
            clock,
            *([(0.0, ToolError("player_climbing"))] * 10),
            (1.5, answer),
        )
        with patch.object(runtime, "call_bridge", new=AsyncMock(side_effect=ask)) as call:
            result = _content_json(await self._call(app, clock, timeout_s=15.0))
        self.assertEqual(result, answer)
        self.assertEqual(call.await_count, 11)
        self.assertEqual(call.await_args_list[-1].args[3], 12.5)
        self.assertAlmostEqual(clock.now, 4.0, places=9)

    async def test_a_short_timeout_s_ends_the_call_even_when_asks_take_time(self) -> None:
        # timeout_s=1.0 with asks that hold the clock: the whole call ends at 1.0 s.
        app, runtime = await self._build()
        clock = _FakeClock()
        ask = self._timed_asks(
            clock,
            (0.4, ToolError("player_climbing")),
            (0.3, ToolError("player_climbing")),
            (0.2, ToolError("player_climbing")),
        )
        with patch.object(runtime, "call_bridge", new=AsyncMock(side_effect=ask)) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(app, clock, timeout_s=1.0)
        self.assertEqual(call.await_count, 2)
        budgets = [item.args[3] for item in call.await_args_list]
        self.assertEqual(budgets[0], 1.0)
        self.assertGreaterEqual(budgets[1], 0.3)
        self.assertTrue(all(0.0 < budget <= 1.0 for budget in budgets))
        self.assertLessEqual(clock.now, 1.0)
        self.assertAlmostEqual(clock.now, 0.95, places=9)
        self.assertTrue(_error_message(caught.exception).startswith("player_climbing; "))

    async def test_no_ask_is_sent_once_the_deadline_is_reached(self) -> None:
        # timeout_s=0.6: with 0.1 s left, less than one retry delay, the loop
        # stops at 0.5 s instead of asking again at the deadline.
        app, runtime = await self._build()
        clock = _FakeClock()
        answer = {"ok": 1, "pos_real": [7500.0, 10.0, 7500.0]}
        ask = self._timed_asks(
            clock,
            (0.0, ToolError("player_climbing")),
            (0.0, ToolError("player_climbing")),
            (0.0, ToolError("player_climbing")),
            (0.5, answer),
        )
        with patch.object(runtime, "call_bridge", new=AsyncMock(side_effect=ask)) as call:
            with self.assertRaises(ToolError) as caught:
                await self._call(app, clock, timeout_s=0.6)
        self.assertEqual(call.await_count, 3)
        self.assertLessEqual(clock.now, 0.6)
        self.assertAlmostEqual(clock.now, 0.5, places=9)
        self.assertTrue(_error_message(caught.exception).startswith("player_climbing; "))

    async def test_every_ask_gets_only_the_budget_left(self) -> None:
        # Each ask gets what is left of timeout_s; the window only decides whether it goes out.
        app, runtime = await self._build()
        clock = _FakeClock()
        with patch.object(
            runtime, "call_bridge", new=AsyncMock(side_effect=self._always_climbing)
        ) as call:
            with self.assertRaises(ToolError):
                await self._call(app, clock, timeout_s=15.0)
        budgets = [item.args[3] for item in call.await_args_list]
        self.assertEqual(budgets, [15.0 - 0.25 * index for index in range(12)])
        self.assertTrue(all(0.0 < budget <= 15.0 for budget in budgets))


class OccupantClientSeatedPredicateTest(unittest.TestCase):
    def test_on_foot_and_unread_are_not_seated(self) -> None:
        self.assertFalse(server.occupant_client_seated(ON_FOOT))
        self.assertFalse(server.occupant_client_seated(None))
        self.assertFalse(server.occupant_client_seated({"ok": 0}))

    def test_client_owned_seat_is_rejected(self) -> None:
        self.assertTrue(
            server.occupant_client_seated(
                {"seated": 1, "is_owner": 1, "is_authority_owner": 0}
            )
        )
        self.assertTrue(server.occupant_client_seated({"seated": True}))

    def test_authority_owned_seat_is_not_rejected(self) -> None:
        self.assertFalse(
            server.occupant_client_seated(
                {"seated": 1, "is_authority_owner": 1}
            )
        )


if __name__ == "__main__":
    unittest.main()
