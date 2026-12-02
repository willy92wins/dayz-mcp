"""Issue 298: public contract for eject-before-delete, without a live game.

The source execution tests cover the engine-facing sequencing separately.
These tests exercise the actual MCP wrappers, argument validator, result
pruning and bridge-error conversion; no DayZ process or PBO is used.
"""

from __future__ import annotations

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mcp import types
from mcp.server.fastmcp.exceptions import ToolError

from dayz_mcp import server
from dayz_mcp import loadout as loadout_contract
from dayz_mcp.loopback import peer_for_command, validate_command_args
from dayz_mcp.world_results import _scene_clear_reply
from tests.mcp_helpers import _content_json


class VehicleDeleteContractTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.app, self.runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        self.tools = {tool.name: tool for tool in self.app._tool_manager.list_tools()}

    def test_input_contract_stays_unchanged_and_has_no_eject_bypass(self) -> None:
        for verb, args, peer in (
            ("object_delete", {"object_id": 7}, "server"),
            ("scene_clear", {"scene_id": "vehicles"}, "server"),
        ):
            with self.subTest(verb=verb):
                self.assertEqual(peer_for_command(verb), peer)
                self.assertEqual(validate_command_args(verb, args), (True, None))
                self.assertEqual(
                    set(self.tools[verb].parameters["properties"]),
                    set(args) | {"timeout_s"},
                )
                self.assertEqual(
                    validate_command_args(verb, {**args, "eject": False}),
                    (False, "bad_args"),
                )
        self.assertEqual(peer_for_command("vehicle_release"), "client")
        self.assertEqual(validate_command_args("vehicle_release", {}), (True, None))

    def test_delete_descriptions_explain_all_crew_fail_closed_and_delay(self) -> None:
        for verb in ("object_delete", "scene_clear"):
            with self.subTest(verb=verb):
                description = self.tools[verb].description
                self.assertIn("all crew positions", description)
                self.assertIn("vehicle_eject_failed", description)
                self.assertIn("later server tick", description)
                self.assertIn("5 s", description)
        self.assertIn("registry id", self.tools["object_delete"].description)
        self.assertIn("scene_shared", self.tools["scene_clear"].description)
        self.assertIn("deletes nothing", self.tools["scene_clear"].description)

    def test_release_description_does_not_promise_a_dismount(self) -> None:
        description = self.tools["vehicle_control"].description
        self.assertIn("does not eject", description)
        self.assertIn("object_delete", description)
        self.assertIn("release=True", description)

    async def test_object_delete_success_and_unknown_keep_the_existing_reply(self) -> None:
        for deleted in (0, 1):
            with self.subTest(deleted=deleted):
                reply = {"id": 17, "ok": 1, "object_id": 7, "deleted": deleted}
                call = AsyncMock(side_effect=[
                    {"ok": 1, "seated": False},
                    copy.deepcopy(reply),
                ])
                with (
                    patch.object(self.runtime, "bridge_status_payload", new=AsyncMock(
                        return_value={"client_peer": {"last_poll_age_s": 0.1}}
                    )),
                    patch.object(self.runtime, "call_bridge", new=call),
                ):
                    actual = _content_json(
                        await self.app.call_tool("object_delete", {"object_id": 7, "timeout_s": 8.0})
                    )
                self.assertEqual([(item.args, item.kwargs) for item in call.await_args_list], [
                    (("vehicle_telemetry", {}, "client", 8.0), {}),
                    (("object_delete", {"object_id": 7}, "server", 8.0), {}),
                ])
                self.assertEqual(actual, reply)

    async def test_ejection_failure_is_an_error_and_keeps_the_object_id(self) -> None:
        wire = {"id": 17, "ok": 0, "error": "vehicle_eject_failed", "object_id": 7, "deleted": 0}
        fake_state = SimpleNamespace(take_result=Mock(return_value=wire))
        with patch.object(self.runtime, "loopback", SimpleNamespace(state=fake_state)):
            with self.assertRaises(ToolError) as caught:
                await self.runtime.wait_for_result("object_delete", 17, "server", 8.0)
        self.assertEqual(str(caught.exception), "vehicle_eject_failed")
        self.assertEqual(caught.exception.object_id, 7)
        self.assertEqual(wire["deleted"], 0)

    async def test_result_pruning_keeps_deleted_zero_as_a_real_answer(self) -> None:
        wire = {"id": 17, "ok": 1, "object_id": 7, "deleted": 0, "seated": False}
        fake_state = SimpleNamespace(take_result=Mock(return_value=wire))
        with patch.object(self.runtime, "loopback", SimpleNamespace(state=fake_state)):
            result = await self.runtime.wait_for_result("object_delete", 17, "server", 8.0)
        self.assertEqual(result, {"id": 17, "ok": 1, "object_id": 7, "deleted": 0})

    async def test_public_spawn_rollback_error_keeps_id_and_scene_registration(self) -> None:
        from tests import scene_helpers as scenes
        from tests.enforce_subset_helpers import EnforceArray, EnforceString

        bridge = scenes.SceneBridgeFixture()
        bridge.setUpClass()
        bridge.setUp()
        root = scenes._Entity("Barrel_Green", entity=False)
        car = scenes._Entity("CivilianSedan", parent=root)
        car.occupants = [object()]

        async def call_bridge(verb, args, peer, timeout_s):
            self.assertEqual((verb, peer), ("world_spawn", "server"))
            command = bridge._command(37, args["scene_id"])
            command.cmd = EnforceString.of(verb)
            command.args.type = EnforceString.of(args["type"])
            command.args.pos = EnforceArray(args["pos"])
            command.args.lifetime_s = args["lifetime_s"]
            command.args.lifetime_s_set = args["lifetime_s_set"]
            result = bridge.ns["MCPResult"]()
            with patch.object(bridge.game, "CreateObjectEx", return_value=root):
                self.assertTrue(bridge.ns["WorldSpawnBranch"](command, result))
            wire = {
                "id": command.id, "ok": result.ok,
                "error": result.error.text, "object_id": result.object_id,
            }
            state = SimpleNamespace(take_result=Mock(return_value=wire))
            with patch.object(self.runtime, "loopback", SimpleNamespace(state=state)):
                return await self.runtime.wait_for_result(verb, command.id, peer, timeout_s)

        request = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name="world_spawn", arguments={
                "type": "Barrel_Green", "pos": [10.0, 2.0, 20.0],
                "lifetime_s": 60.0, "scene_id": "retained", "timeout_s": 1.0,
            }),
        )
        with patch.object(self.runtime, "call_bridge", side_effect=call_bridge):
            response = await self.app._mcp_server.request_handlers[types.CallToolRequest](request)
        result = response.root
        self.assertTrue(result.isError)
        text = "".join(block.text for block in result.content if isinstance(block, types.TextContent))
        with self.subTest(surface="public MCP error"):
            self.assertIn("vehicle_eject_failed; object_id=37", text)
        with self.subTest(surface="scene registration"):
            entries = bridge._entries("retained")
            self.assertIsNotNone(entries)
            self.assertEqual(entries.Count(), 1)
            self.assertEqual(entries.Get(0).object_id, 37)
            self.assertIs(entries.Get(0).obj, root)
        self.assertIs(bridge.ns["m_RuntimeObjects"].Get(37), root)
        self.assertFalse(bridge.ns["m_Jobs"].Contains(37))
        self.assertEqual(bridge.game.deleted, [])

    async def test_scene_ejection_failure_is_not_reported_as_success(self) -> None:
        wire = {
            "id": 18,
            "ok": 0,
            "error": "vehicle_eject_failed",
            "scene_clear": {"deleted": 0, "already_deleted": 1, "errors": 2, "error_ids": [7, 9]},
        }
        fake_state = SimpleNamespace(take_result=Mock(return_value=wire))
        with patch.object(self.runtime, "loopback", SimpleNamespace(state=fake_state)):
            with self.assertRaisesRegex(ToolError, "^vehicle_eject_failed$"):
                await self.runtime.wait_for_result("scene_clear", 18, "server", 8.0)
        self.assertEqual(_scene_clear_reply(copy.deepcopy(wire)), wire)

    async def test_scene_success_keeps_existing_counts_without_new_fields(self) -> None:
        reply = {
            "id": 18,
            "ok": 1,
            "scene_clear": {"deleted": 2, "already_deleted": 1, "errors": 0, "error_ids": []},
        }
        # #312: scene_clear reads client telemetry first, like object_delete.
        call = AsyncMock(side_effect=[
            {"ok": 1, "seated": False},
            copy.deepcopy(reply),
        ])
        with (
            patch.object(self.runtime, "bridge_status_payload", new=AsyncMock(
                return_value={"client_peer": {"last_poll_age_s": 0.1}}
            )),
            patch.object(self.runtime, "call_bridge", new=call),
        ):
            actual = _content_json(
                await self.app.call_tool("scene_clear", {"scene_id": "vehicles", "timeout_s": 8.0})
            )
        self.assertEqual([(item.args, item.kwargs) for item in call.await_args_list], [
            (("vehicle_telemetry", {}, "client", 8.0), {}),
            (("scene_clear", {"scene_id": "vehicles"}, "server", 8.0), {}),
        ])
        self.assertEqual(actual, reply)

    def test_loadout_names_vehicle_cleanup_refusal_in_both_error_surfaces(self) -> None:
        self.assertIn("vehicle_eject_failed", loadout_contract.ITEM_ERRORS)
        description = self.tools["loadout_apply"].description
        self.assertIn("vehicle_eject_failed", description)
        self.assertIn("rollback", description)

    async def test_clear_first_ejection_failure_never_sends_apply(self) -> None:
        call = AsyncMock(side_effect=ToolError("vehicle_eject_failed"))
        with patch.object(self.runtime, "call_bridge", new=call):
            with self.assertRaisesRegex(ToolError, "vehicle_eject_failed"):
                await self.app.call_tool(
                    "loadout_apply",
                    {"loadout": {"hands": {"type": "M4A1"}}, "object_id": 7, "clear_first": True},
                )
        call.assert_awaited_once()
        self.assertEqual(call.await_args.args[:3], ("loadout_clear", {"object_id": 7}, "server"))

    async def test_failed_inventory_rollback_keeps_per_item_error(self) -> None:
        reply = {
            "ok": 1,
            "type": "SurvivorM_Mirek",
            "loadout": {
                "items": [],
                "applied": [{"ok": 0, "error": "vehicle_eject_failed"}],
                "too_large": 0,
            },
        }
        call = AsyncMock(return_value=reply)
        with patch.object(self.runtime, "call_bridge", new=call):
            result = _content_json(await self.app.call_tool(
                "loadout_apply", {"loadout": {"hands": {"type": "M4A1"}}, "object_id": 7}
            ))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["items"], [
            {"path": "loadout.hands", "type": "M4A1", "ok": False, "error": "vehicle_eject_failed"}
        ])


if __name__ == "__main__":
    unittest.main()
