"""CT-A: the eight duplicate tools are gone and their replacements are wired.

Each row names a removed public tool, the surviving tool that now carries the
behavior, and the bridge command that still crosses the wire. The bridge
commands themselves are protocol, not tools: they stay in loopback's tables
and in the C bridge, so these tests assert the tool surface and the forwarded
shape, never the command's absence.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import agent_loop, bridge_readiness, tool_pack
from dayz_mcp.server import ServerConfig, build_app
from dayz_mcp.effective_schema import resolve_effective_schemas
from tests.camera_tool_helpers import _ToolCase

REMOVED_TOOLS = frozenset(
    {
        "lease_acquire",
        "camera_set_focus",
        "key_press",
        "player_find",
        "hands_take",
        "hands_attach",
        "camera_path_release",
        "vehicle_release",
    }
)


# The 123 tools of origin/main 80b4eae minus the eight removed by CT-A.
EXPECTED_TOOLS = frozenset(
 {
        "action_cursor",
        "action_hold",
        "action_use",
        "actor_emote",
        "ai_group_order",
        "ai_group_spawn",
        "ai_group_state",
        "anim_timeline",
        "bot_start",
        "bot_stop",
        "bridge_status",
        "camera_get",
        "camera_path_play",
        "camera_set",
        "capture_screenshot",
        "chat_read",
        "dayz_knowledge_find",
        "dayz_knowledge_prepare",
        "dayz_knowledge_show",
        "dayz_knowledge_status",
        "dayz_test_close",
        "dayz_test_foreground",
        "dayz_test_run",
        "dayz_test_stop",
        "dev_free_camera_set",
        "engine_set",
        "entities_query",
        "gameplay_state",
        "http_capture_read",
        "http_capture_start",
        "http_capture_stop",
        "hud_set",
        "infected_drive",
        "input_describe",
        "input_trigger",
        "inventory_attach",
        "inventory_give",
        "inventory_move",
        "list_projects",
        "loadout_apply",
        "loadout_get",
        "logs_since",
        "loot_los_cone",
        "nav_path_query",
        "notify_players",
        "object_anim",
        "object_delete",
        "object_doors",
        "object_inspect",
        "object_resolve",
        "object_set_health",
        "pipeline_feedback",
        "pipeline_inbox",
        "pipeline_resolve",
        "playbook_reload",
        "playbook_run",
        "player_godmode",
        "player_heal",
        "player_kill",
        "player_look_at",
        "player_move",
        "player_respawn",
        "player_set_stance",
        "player_teleport",
        "player_trace",
        "player_view_set",
        "players_kinematics",
        "players_los_cone",
        "players_visibility",
        "profile_file",
        "query_all_players",
        "query_get_in_condition",
        "query_player_state",
        "restore_gameplay",
        "scene_clear",
        "scene_entities",
        "scene_raycast",
        "server_perf",
        "session_acquire",
        "session_acquire_wait",
        "session_cancel",
        "session_heartbeat",
        "session_release",
        "session_status",
        "session_wait",
        "surface_query",
        "survivor_drive",
        "telemetry_read",
        "ui_click",
        "ui_dialog",
        "ui_focus",
        "ui_map_set",
        "ui_menu_set",
        "ui_pause",
        "ui_reload_layout",
        "ui_set_text",
        "ui_tree",
        "vehicle_control",
        "vehicle_door",
        "vehicle_enter",
        "vehicle_get_in_client",
        "vehicle_prepare_fixture",
        "vehicle_telemetry",
        "vehicle_trace",
        "wait_for",
        "weapon_aim",
        "weapon_fire",
        "weapon_raise",
        "weapon_sights",
        "weapon_state",
        "world_spawn",
        "world_spawn_batch",
        "world_time_get",
        "world_time_set",
        "world_weather_set",
    }
)

class ToolSurfaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schemas = resolve_effective_schemas()

    def test_full_registry_has_115_tools_and_none_of_the_eight(self) -> None:
        self.assertEqual(len(self.schemas), 115)
        self.assertEqual(REMOVED_TOOLS & set(self.schemas), set())

    def test_build_app_registers_exactly_main_minus_the_eight(self) -> None:
        app, _runtime = build_app(
            ServerConfig(key="k", port=0, log_sink=lambda _message: None)
        )
        names = {tool.name for tool in app._tool_manager.list_tools()}
        self.assertEqual(len(names), 115)
        self.assertEqual(names, EXPECTED_TOOLS)
        self.assertEqual(names & REMOVED_TOOLS, set())

    def test_no_removed_name_leaks_into_a_tool_description(self) -> None:
        for name, schema in self.schemas.items():
            text = schema["description"]
            for removed in REMOVED_TOOLS:
                self.assertNotIn(removed, text, f"{removed} in {name}")

    def test_no_removed_name_is_a_next_step_hint_or_tool_set(self) -> None:
        name_sets = {
            "PUBLIC_NEXT_TOOLS": agent_loop.PUBLIC_NEXT_TOOLS,
            "LOCAL8B_TOOL_NAMES": tool_pack.LOCAL8B_TOOL_NAMES,
            "ADMIN_TOOL_NAMES": tool_pack.ADMIN_TOOL_NAMES,
            "LIVE_NEXT_TOOLS": tool_pack.LIVE_NEXT_TOOLS,
        }
        for removed in REMOVED_TOOLS:
            self.assertIsNone(agent_loop.ok_next_step(removed), removed)
            for label, names in name_sets.items():
                self.assertNotIn(removed, names, f"{removed} in {label}")

    def test_replacements_expose_the_new_arguments(self) -> None:
        self.assertIn("name", self.schemas["query_all_players"]["params"])
        self.assertIn("item_object_id", self.schemas["inventory_move"]["params"])
        self.assertIn("command_id", self.schemas["camera_path_play"]["params"])
        self.assertIn("release", self.schemas["vehicle_control"]["params"])
        for field in (
            "focus_distance",
            "focus_blur",
            "focus_length",
            "focus_length_near",
            "focus_depth_offset",
        ):
            self.assertIn(field, self.schemas["camera_set"]["params"])
        for field in ("kind", "dik", "entry"):
            self.assertIn(field, self.schemas["input_trigger"]["params"])


class FoldedCommandCensusTest(unittest.TestCase):
    # A command that used to front its own tool still has to be announced: a
    # bridge without it reports the surviving tool as not announced.
    def test_missing_folded_command_is_a_mismatch_on_the_surviving_tool(self) -> None:
        app, _runtime = build_app(
            ServerConfig(key="k", port=0, log_sink=lambda _message: None)
        )
        registered = frozenset(tool.name for tool in app._tool_manager.list_tools())
        cases = {
            "server": {"hands_attach": "inventory_move"},
            "client": {
                "camera_path_release": "camera_path_play",
                "camera_set_focus": "camera_set",
                "vehicle_release": "vehicle_control",
            },
        }
        for peer, rows in cases.items():
            census = sorted(bridge_readiness._BRIDGE_COMMAND_TOOLS[peer])
            ach = (
                bridge_readiness.EXPECTED_SERVER_ARG_CONTRACT_HASH
                if peer == "server"
                else None
            )
            block = {"state": "announced", "reason": "ok", "announced_commands": census}
            if ach is not None:
                block["announced_arg_contract_hash"] = ach
            full = bridge_readiness._compare_bridge_capabilities(peer, block, registered)
            self.assertEqual(full["state"], "match", full)
            for command, tool in rows.items():
                with self.subTest(peer=peer, command=command):
                    dropped = dict(
                        block, announced_commands=[c for c in census if c != command]
                    )
                    result = bridge_readiness._compare_bridge_capabilities(
                        peer, dropped, registered
                    )
                    self.assertEqual(result["state"], "mismatch")
                    self.assertEqual(result["registered_without_announced_command"], [tool])


class ReplacementForwardingTest(_ToolCase):
    async def test_player_find_is_query_all_players_by_name(self) -> None:
        answer = {
            "ok": 1,
            "players": [{"name": "Ana", "uid": "76561198000000001"}],
        }
        args, result = await self._forwarded(
            "query_all_players", {"name": "  ana  ", "timeout_s": 1.0}, answer
        )
        self.assertEqual(args[0], "query_all_players")
        self.assertEqual(args[1], {})
        self.assertEqual(result["uid"], "76561198000000001")

    async def test_blank_player_name_is_refused_before_the_bridge(self) -> None:
        message = await self._refused("query_all_players", {"name": "   "})
        self.assertIn("name", message)

    async def test_hands_take_is_inventory_move_to_hands(self) -> None:
        args, _result = await self._forwarded(
            "inventory_move",
            {
                "item_object_id": 5,
                "op": "to_hands",
                "uid": "76561198000000001",
                "timeout_s": 1.0,
            },
        )
        self.assertEqual(args[0], "inventory_move")
        self.assertEqual(args[1]["item_object_id"], 5)
        self.assertEqual(args[1]["op"], "to_hands")
        self.assertEqual(args[1]["uid"], "76561198000000001")

    async def test_hands_attach_is_inventory_move_item_zero(self) -> None:
        args, _result = await self._forwarded(
            "inventory_move",
            {
                "item_object_id": 0,
                "op": "to_attachment",
                "authority": "client",
                "target_object_id": 9,
                "slot": "Body",
                "uid": "76561198000000001",
                "timeout_s": 1.0,
            },
        )
        self.assertEqual(args[0], "hands_attach")
        self.assertEqual(
            args[1],
            {
                "object_id": 9,
                "slot": "Body",
                "uid": "76561198000000001",
            },
        )

    async def test_item_zero_is_refused_for_other_moves(self) -> None:
        message = await self._refused(
            "inventory_move",
            {
                "item_object_id": 0,
                "op": "to_hands",
                "uid": "76561198000000001",
            },
        )
        self.assertIn("item_object_id", message)

    async def test_camera_path_release_is_camera_path_play_release(self) -> None:
        args, _result = await self._forwarded(
            "camera_path_play",
            {"mode": "release", "command_id": 42, "timeout_s": 1.0},
        )
        self.assertEqual(args[0], "camera_path_release")
        self.assertEqual(args[1], {"command_id": 42})

    async def test_camera_path_release_requires_a_positive_command_id(self) -> None:
        message = await self._refused(
            "camera_path_play", {"mode": "release", "command_id": 0}
        )
        self.assertIn("command_id", message)

    async def test_vehicle_release_is_vehicle_control_release(self) -> None:
        args, _result = await self._forwarded(
            "vehicle_control", {"release": True, "timeout_s": 1.0}
        )
        self.assertEqual(args[0], "vehicle_release")
        self.assertEqual(args[1], {})

    async def test_vehicle_release_rejects_drive_values(self) -> None:
        message = await self._refused(
            "vehicle_control", {"release": True, "throttle": 0.5}
        )
        self.assertIn("bad_release_args", message)

    async def test_key_press_is_input_trigger_on_the_mission_entry(self) -> None:
        args, _result = await self._forwarded(
            "input_trigger",
            {"kind": "key", "dik": 30, "entry": "mission", "timeout_s": 1.0},
        )
        self.assertEqual(args[0], "input_trigger")
        self.assertEqual(args[1]["trigger_kind"], "key")
        self.assertEqual(args[1]["trigger_entry"], "mission")
        self.assertEqual(args[1]["dik"], 30)

    async def test_item_zero_refusals_never_reach_the_bridge(self) -> None:
        good = {
            "item_object_id": 0,
            "op": "to_attachment",
            "authority": "client",
            "target_object_id": 9,
            "slot": "Body",
            "uid": "76561198000000001",
        }
        cases = [
            {"op": "to_hands"},
            {"op": "to_cargo"},
            {"authority": "server"},
            {"slot": ""},
            {"target_object_id": 0},
            {"uid": ""},
        ]
        for change in cases:
            with self.subTest(change=change):
                await self._refused("inventory_move", dict(good, **change))
        # Same texts as the removed hands_attach, and the item-zero rule wins
        # over the other argument checks, as item_object_id <= 0 did on main.
        message = await self._refused("inventory_move", dict(good, op="typo"))
        self.assertIn("item_object_id 0 must be a positive int", message)
        message = await self._refused("inventory_move", dict(good, target_object_id=-1))
        self.assertIn("bad_args: object_id -1 must be a positive int", message)
        self.assertNotIn("target_object_id", message)
        message = await self._refused("inventory_move", dict(good, slot=""))
        self.assertIn("must be a non-empty string", message)

    async def test_camera_path_release_argument_refusals(self) -> None:
        for command_id in (-1, True):
            with self.subTest(command_id=command_id):
                await self._refused(
                    "camera_path_play", {"mode": "release", "command_id": command_id}
                )
        await self._refused(
            "camera_path_play",
            {"mode": "release", "command_id": 7, "keys": [{"t": 0.0}]},
        )
        for mode in ("play", "stop"):
            with self.subTest(mode=mode):
                await self._refused("camera_path_play", {"mode": mode, "command_id": 7})

    async def test_vehicle_release_rejects_each_drive_value(self) -> None:
        for field in ("throttle", "steer", "brake", "handbrake", "hold_ttl_s"):
            with self.subTest(field=field):
                message = await self._refused(
                    "vehicle_control", {"release": True, field: 0.5}
                )
                self.assertIn("bad_release_args", message)


if __name__ == "__main__":
    unittest.main()
