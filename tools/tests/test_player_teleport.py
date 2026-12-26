from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, patch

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
