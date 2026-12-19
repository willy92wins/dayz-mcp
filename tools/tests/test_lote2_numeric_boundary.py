"""Numeric ingress regression matrix. All probes enter through FastMCP.call_tool.

Only the final registered function is replaced, never validation or metadata.
This keeps all probes offline and proves invalid input cannot reach a handler.
"""
from __future__ import annotations

import inspect
import unittest
from typing import Annotated, Union, get_args, get_origin, get_type_hints
from types import UnionType
from unittest.mock import AsyncMock, patch

from dayz_mcp import server
from tests._tiers import slow_test


# Tools whose public argument "from" is the Python parameter from_pos.
FROM_ALIASES = {("scene_raycast", "from_pos"), ("nav_path_query", "from_pos")}


def numeric_shape(annotation):
    origin = get_origin(annotation)
    if origin is Annotated:
        return numeric_shape(get_args(annotation)[0])
    if origin in (Union, UnionType):
        shapes = [numeric_shape(a) for a in get_args(annotation) if a is not type(None)]
        return next((s for s in shapes if s), None)
    if origin is list:
        inner = numeric_shape(get_args(annotation)[0])
        return "vector" if inner else None
    return "int" if annotation is int else "float" if annotation is float else None


def census(app):
    rows = []
    for tool in sorted(app._tool_manager.list_tools(), key=lambda t: t.name):
        for name, annotation in get_type_hints(tool.fn, include_extras=True).items():
            if name != "return" and (shape := numeric_shape(annotation)):
                rows.append((tool.name, name, shape))
    return rows


def sample(schema):
    if "default" in schema:
        return schema["default"]
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        return sample(next(s for s in schema["anyOf"] if s.get("type") != "null"))
    if schema.get("type") == "array":
        return [sample(schema["items"])] * 3
    return {"string": "fixture", "integer": 1, "number": 1.0,
            "boolean": False, "array": [1.0, 2.0, 3.0], "object": {}}.get(schema.get("type"))


class NumericBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app, self.runtime = server.build_app(server.ServerConfig(
            key="fixture", port=0, enable_exec_enforce=True, log_sink=lambda _: None))
        self.rows = census(self.app)

    def arguments(self, name):
        tool = self.app._tool_manager.get_tool(name)
        schema = tool.parameters
        args = {p: sample(schema["properties"][p]) for p in schema.get("required", [])}
        if name == "dayz_test_run":
            args["mode"] = "all"
        return args

    async def probe(self, name, arguments, seen):
        tool = self.app._tool_manager.get_tool(name)
        original = tool.fn
        def sync_spy(*args, **kwargs):
            seen.update(inspect.signature(original).bind_partial(*args, **kwargs).arguments)
            seen["__called__"] = True
            return {"ok": True}
        async def async_spy(*args, **kwargs):
            return sync_spy(*args, **kwargs)
        with patch.object(tool, "fn", async_spy if tool.is_async else sync_spy):
            return await self.app.call_tool(name, arguments)

    def test_census_includes_alias_optional_vectors_and_conditional_tool(self):
        rows = set(self.rows)
        # 123 baseline + 4 from main (object_doors pos/object_id/timeout_s, input_describe timeout_s)
        # + 3 from fb-0063 part 1 (hands_take object_id/timeout_s, weapon_state timeout_s)
        # + 7 from fb-0063 part 2 (weapon_raise hold_ttl_s/timeout_s, weapon_aim dx/dy/timeout_s,
        # weapon_fire timeout_s, weapon_sights timeout_s). raised is a bool, not in this census.
        # + 1 from action_use door_index (StrictInt | None).
        # + 5 from ficha 5535 (anim_timeline cursor/limit/sample_hz/max_samples/timeout_s;
        # sources is a string list, not in this census).
        # + 3 from fb-29c1 (vehicle_door pos/object_id/timeout_s; source, mode and
        # type are strings, not in this census).
        # + 1 from fb-bd28 (world_spawn lifetime_s, StrictFloat | None).
        # + 4 from fb-e1ae part 2 (input_trigger dik/hold_s/ttl_s/timeout_s; kind,
        # entry, phase and name are strings, not in this census).
        # + 1 from world_time_get (timeout_s, its only parameter).
        # + 5 from 4ae5 (player_trace cursor/limit/sample_hz/max_samples/timeout_s;
        # mode and trace_id are strings, not in this census).
        # + 7 from c1cb (player_move hold_s/ttl_s/angle_deg/heading_deg/to/
        # arrive_radius_m/timeout_s; speed and phase are strings, not in this census).
        # + 2 from bef7 and 3136 (player_heal timeout_s, player_godmode timeout_s;
        # uid is a string and full and on are bools, not in this census).
        # + 2 from fde3 (action_use component_index, cursor_pos).
        # + 6 from f4de/120f (player_kill timeout_s, bot_start object_id/ttl_s/timeout_s,
        # bot_stop object_id/timeout_s). uid and action are strings.
        # + 3 from 9d8c (object_resolve pos/radius/timeout_s; type is a string).
        # + 3 from 86a3 (action_cursor timeout_s, player_look_at pos and timeout_s).
        # + 7 from action_hold (hold_timeout_s, timeout_s, radius, door_index,
        # component_index, pos, cursor_pos). action, classname and target are strings.
        # + 2 from 9608 (hands_attach object_id/timeout_s; slot and uid are strings).
        # + 1 from 8b1c (dayz_test_foreground hold_s; run_id is a string).
        # + 1 from 854c (player_view_set timeout_s; view is a string).
        # + 4 from fb99/220f (loadout_get and loadout_apply object_id/timeout_s;
        # uid is a string, clear_first a bool and loadout an object).
        # + 3 from 17fa (inventory_move item_object_id, target_object_id, timeout_s).
        # + 9 from 2427/0131/33c5 (server_perf window_s/timeout_s, nav_path_query
        # from_pos/to/snap_radius/timeout_s, players_visibility pos/radius/timeout_s).
        # + 4 from 165a/5a21/7f5d (world_spawn_batch per_tick/timeout_s,
        # scene_entities timeout_s, scene_clear timeout_s; scene_id is a string
        # and items a list, not in this census).
        # + 2 from 36fa (actor_emote wait_s/timeout_s; emote is a string).
        # + 3 from c801 (survivor_drive object_id/heading/timeout_s; speed and
        # mode are strings).
        # + 4 from d026, 702f and f427 (camera_path_play timeout_s, camera_set
        # focus_distance/focus_blur, hud_set timeout_s; keys is a list of objects,
        # mode, easing and path_id are strings and visible is a bool).
        # 177 before either batch, plus both additions.
        # + 4 from c703 (object_set_health health01/object_id/pos/timeout_s).
        # + 1 from 035a (vehicle_telemetry pos; timeout_s was already counted).
        # + 1 from B3 (query_all_players name, a string, so not in this census).
        # + 12 from 263-T (gameplay_state, camera_path_release, camera_set_focus);
        # later the camera_path_play command_id and camera_set focus fields
        # absorbed the same numeric shapes, and the 8 group-A tools are gone.
        # + 1 from 173a (ai_group_spawn timeout_s; count is untyped so 1.5/true
        # read bad_args, pos and waypoints are lists, the rest strings).
        # + 2 from 3ca5 (ai_group_order group_id/timeout_s; behaviour,
        # formation and speed are strings and waypoints a list).
        # + 2 from 90f9 (ai_group_state group_id/timeout_s; scene_id is a
        # string, not in this census).
        # + 1 from 36fa NPC (actor_emote object_id; no new tool).
        # + 3 from 0205 (chat_read marker/max_lines/timeout_s).
        # + 1 from 726c (ui_pause timeout_s).
        # + 6 from 702f OverrideDOF (camera_set and camera_set_focus focus_length/focus_length_near/focus_depth_offset).
        # + 4 from d4b4 (ui_menu_set timeout_s; ui_map_set scale/center/timeout_s;
        # menu is a string and open a bool, not in this census).
        # + 1 from beb3 (dev_free_camera_set timeout_s; active is a bool).
        # + 1 from player_set_stance (timeout_s; uid and stance are strings,
        # recover a bool, not in this census).
        # + 2 from fa2b (query_player_state trigger_cursor/trigger_run, both StrictInt).
        # + 5 from players_kinematics (cursor/limit/sample_hz/max_samples/timeout_s;
        # mode and trace_id are strings, uids a string list, include_unverified a bool).
        # + 3 from f078 (http_capture_start ttl_s; http_capture_read since_seq/max_entries;
        # capture_id is a string and responses a list, not in this census).
        # + 1 from 3b83 (inventory_give ammo, StrictInt).
        # + 3 from players_los_cone (radius_m/half_yaw_deg/timeout_s; uids a string
        # list, include_unverified a bool).
        # + 3 from loot_los_cone (radius_m/half_yaw_deg/timeout_s; uids a string
        # list, include_unverified a bool).
        # - 35 + 18 from group B1: 14 tools with numeric parameters are gone and
        # the merged ones keep one row per shared parameter (http_capture,
        # session_ticket, npc_drive and bot, plus the new fields of action_use,
        # inventory_give, ui_menu_set and world_spawn).
        # + 2 from #547 (weapon_load ammo/timeout_s; uid and magazine are
        # strings, not in this census).
        # + 6 from 37da (dayz_test_run clients, plus the player selector on
        # vehicle_enter, player_move, engine_set, vehicle_control and
        # vehicle_telemetry; all six are StrictInt).
        self.assertEqual(len(rows), 246)
        self.assertIn(("loot_los_cone", "radius_m", "float"), rows)
        self.assertIn(("loot_los_cone", "half_yaw_deg", "float"), rows)
        self.assertIn(("loot_los_cone", "timeout_s", "float"), rows)
        self.assertIn(("inventory_give", "ammo", "int"), rows)
        self.assertIn(("players_los_cone", "radius_m", "float"), rows)
        self.assertIn(("players_los_cone", "half_yaw_deg", "float"), rows)
        self.assertIn(("players_los_cone", "timeout_s", "float"), rows)
        self.assertIn(("players_kinematics", "cursor", "int"), rows)
        self.assertIn(("players_kinematics", "limit", "int"), rows)
        self.assertIn(("players_kinematics", "sample_hz", "int"), rows)
        self.assertIn(("players_kinematics", "max_samples", "int"), rows)
        self.assertIn(("players_kinematics", "timeout_s", "float"), rows)
        self.assertIn(("player_set_stance", "timeout_s", "float"), rows)
        self.assertIn(("actor_emote", "object_id", "int"), rows)
        self.assertIn(("ai_group_order", "group_id", "int"), rows)
        self.assertIn(("ai_group_order", "timeout_s", "float"), rows)
        self.assertIn(("ai_group_state", "group_id", "int"), rows)
        self.assertIn(("ai_group_state", "timeout_s", "float"), rows)
        self.assertIn(("dev_free_camera_set", "timeout_s", "float"), rows)
        self.assertIn(("chat_read", "marker", "int"), rows)
        self.assertIn(("chat_read", "max_lines", "int"), rows)
        self.assertIn(("chat_read", "timeout_s", "float"), rows)
        self.assertIn(("ui_menu_set", "scale", "float"), rows)
        self.assertIn(("ui_menu_set", "timeout_s", "float"), rows)
        self.assertIn(("ui_menu_set", "center", "vector"), rows)
        self.assertIn(("query_player_state", "trigger_cursor", "int"), rows)
        self.assertIn(("query_player_state", "trigger_run", "int"), rows)
        self.assertIn(("query_all_players", "timeout_s", "float"), rows)
        self.assertIn(("object_set_health", "health01", "float"), rows)
        self.assertIn(("object_set_health", "object_id", "int"), rows)
        self.assertIn(("object_set_health", "pos", "vector"), rows)
        self.assertIn(("object_set_health", "timeout_s", "float"), rows)
        self.assertIn(("vehicle_telemetry", "pos", "vector"), rows)
        self.assertIn(("player_view_set", "timeout_s", "float"), rows)
        self.assertIn(("weapon_load", "ammo", "int"), rows)
        self.assertIn(("weapon_load", "timeout_s", "float"), rows)
        self.assertIn(("dayz_test_run", "clients", "int"), rows)
        for tool in ("vehicle_enter", "player_move", "engine_set", "vehicle_control", "vehicle_telemetry"):
            self.assertIn((tool, "player", "int"), rows)
        for tool in ("loadout_get", "loadout_apply"):
            self.assertIn((tool, "object_id", "int"), rows)
            self.assertIn((tool, "timeout_s", "float"), rows)
        self.assertIn(("server_perf", "window_s", "float"), rows)
        self.assertIn(("server_perf", "timeout_s", "float"), rows)
        self.assertIn(("nav_path_query", "from_pos", "vector"), rows)
        self.assertIn(("nav_path_query", "to", "vector"), rows)
        self.assertIn(("nav_path_query", "snap_radius", "float"), rows)
        self.assertIn(("nav_path_query", "timeout_s", "float"), rows)
        self.assertIn(("players_visibility", "pos", "vector"), rows)
        self.assertIn(("players_visibility", "radius", "float"), rows)
        self.assertIn(("players_visibility", "timeout_s", "float"), rows)
        self.assertIn(("world_spawn", "per_tick", "int"), rows)
        self.assertIn(("world_spawn", "timeout_s", "float"), rows)
        self.assertIn(("scene_entities", "timeout_s", "float"), rows)
        self.assertIn(("object_delete", "timeout_s", "float"), rows)
        self.assertIn(("actor_emote", "wait_s", "float"), rows)
        self.assertIn(("actor_emote", "timeout_s", "float"), rows)
        self.assertIn(("npc_drive", "object_id", "int"), rows)
        self.assertIn(("npc_drive", "heading", "float"), rows)
        self.assertIn(("npc_drive", "timeout_s", "float"), rows)
        self.assertIn(("camera_path_play", "timeout_s", "float"), rows)
        for name in (
            "focus_distance",
            "focus_blur",
            "focus_length",
            "focus_length_near",
            "focus_depth_offset",
        ):
            self.assertIn(("camera_set", name, "float"), rows)
        self.assertIn(("hud_set", "timeout_s", "float"), rows)
        self.assertIn(("inventory_move", "item_object_id", "int"), rows)
        self.assertIn(("inventory_move", "target_object_id", "int"), rows)
        self.assertIn(("inventory_move", "timeout_s", "float"), rows)
        self.assertIn(("action_cursor", "timeout_s", "float"), rows)
        self.assertIn(("player_look_at", "pos", "vector"), rows)
        self.assertIn(("player_look_at", "timeout_s", "float"), rows)
        self.assertIn(("action_use", "hold_timeout_s", "float"), rows)
        self.assertIn(("action_use", "timeout_s", "float"), rows)
        self.assertIn(("action_use", "door_index", "int"), rows)
        self.assertIn(("action_use", "component_index", "int"), rows)
        self.assertIn(("action_use", "pos", "vector"), rows)
        self.assertIn(("action_use", "cursor_pos", "vector"), rows)
        self.assertIn(("player_heal", "timeout_s", "float"), rows)
        self.assertIn(("player_godmode", "timeout_s", "float"), rows)
        for name in ("cursor", "limit", "sample_hz", "max_samples"):
            self.assertIn(("player_trace", name, "int"), rows)
        self.assertIn(("player_trace", "timeout_s", "float"), rows)
        for name in ("hold_s", "ttl_s", "angle_deg", "heading_deg", "arrive_radius_m", "timeout_s"):
            self.assertIn(("player_move", name, "float"), rows)
        self.assertIn(("player_move", "to", "vector"), rows)
        self.assertIn(("world_time_get", "timeout_s", "float"), rows)
        self.assertIn(("input_trigger", "dik", "int"), rows)
        self.assertIn(("input_trigger", "hold_s", "float"), rows)
        self.assertIn(("input_trigger", "ttl_s", "float"), rows)
        self.assertIn(("input_trigger", "timeout_s", "float"), rows)
        self.assertIn(("world_spawn", "lifetime_s", "float"), rows)
        self.assertIn(("vehicle_door", "pos", "vector"), rows)
        self.assertIn(("vehicle_door", "object_id", "int"), rows)
        self.assertIn(("vehicle_door", "timeout_s", "float"), rows)
        self.assertIn(("anim_timeline", "sample_hz", "int"), rows)
        self.assertIn(("anim_timeline", "timeout_s", "float"), rows)
        self.assertIn(("session_acquire_wait", "max_wait_s", "float"), rows)
        self.assertIn(("exec_enforce", "timeout_s", "float"), rows)
        self.assertIn(("object_anim", "phase", "float"), rows)
        self.assertIn(("scene_raycast", "from_pos", "vector"), rows)
        self.assertIn(("dayz_test_run", "client_start_budget_s", "float"), rows)
        self.assertIn(("dayz_test_close", "graceful_timeout_s", "float"), rows)
        self.assertIn(("dayz_test_foreground", "hold_s", "float"), rows)
        self.assertIn(("inventory_give", "pos", "vector"), rows)
        self.assertIn(("inventory_give", "object_id", "int"), rows)
        self.assertIn(("inventory_give", "timeout_s", "float"), rows)
        self.assertIn(("weapon_state", "timeout_s", "float"), rows)
        self.assertIn(("object_doors", "pos", "vector"), rows)
        self.assertIn(("object_doors", "object_id", "int"), rows)
        self.assertIn(("object_doors", "timeout_s", "float"), rows)
        self.assertIn(("input_describe", "timeout_s", "float"), rows)
        self.assertIn(("weapon_raise", "hold_ttl_s", "float"), rows)
        self.assertIn(("weapon_raise", "timeout_s", "float"), rows)
        self.assertIn(("weapon_aim", "dx", "float"), rows)
        self.assertIn(("weapon_aim", "dy", "float"), rows)
        self.assertIn(("weapon_aim", "timeout_s", "float"), rows)
        self.assertIn(("weapon_fire", "timeout_s", "float"), rows)
        self.assertIn(("weapon_sights", "timeout_s", "float"), rows)

    async def test_every_numeric_parameter_rejects_both_booleans_before_handler(self):
        for name, param, shape in self.rows:
            wire_param = "from" if (name, param) in FROM_ALIASES else param
            for value in (False, True):
                positions = range(3) if shape == "vector" else (None,)
                for position in positions:
                    with self.subTest(tool=name, param=param, value=value, position=position):
                        args = self.arguments(name)
                        payload = [1.0, 2.0, 3.0] if shape == "vector" else value
                        if position is not None:
                            payload[position] = value
                        args[wire_param] = payload
                        seen = {}
                        with self.assertRaises(server.ToolError) as caught:
                            await self.probe(name, args, seen)
                        self.assertIn(param, str(caught.exception))
                        self.assertEqual(seen, {}, "invalid argument reached handler")

    @slow_test
    async def test_every_numeric_parameter_accepts_real_numbers(self):
        for name, param, shape in self.rows:
            wire_param = "from" if (name, param) in FROM_ALIASES else param
            values = ([0, 1, 2], [0.0, 1.25, 2.5]) if shape == "vector" else (0, 1) if shape == "int" else (0, 1, 1.25)
            for value in values:
                with self.subTest(tool=name, param=param, value=value):
                    args = self.arguments(name)
                    args[wire_param] = value
                    seen = {}
                    await self.probe(name, args, seen)
                    self.assertTrue(seen.pop("__called__"))
                    self.assertEqual(seen[param], value)
                    self.assertIsNot(type(seen[param]), bool)

    async def test_optional_null_and_omitted_defaults_still_reach_handler(self):
        for name, param, _shape in self.rows:
            tool = self.app._tool_manager.get_tool(name)
            props = tool.parameters["properties"]
            wire_param = "from" if (name, param) in FROM_ALIASES else param
            prop = props[wire_param]
            if not any(s.get("type") == "null" for s in prop.get("anyOf", [])):
                continue
            for explicit in (False, True):
                with self.subTest(tool=name, param=param, explicit_null=explicit):
                    args = self.arguments(name)
                    if explicit:
                        args[wire_param] = None
                    seen = {}
                    await self.probe(name, args, seen)
                    self.assertIsNone(seen[param])

    async def test_real_bridge_handlers_preserve_zero_and_integer_float_values(self):
        cases = (
            ("object_anim", {"source": "door", "object_id": 1, "phase": 0}, "phase", 0.0),
            ("world_weather_set", {"rain": 0}, "rain", 0.0),
            ("vehicle_control", {"throttle": 1, "steer": 0}, "throttle", 1.0),
            ("world_spawn", {"type": "Barrel_Green", "pos": [1, 2, 3], "rotation": 0}, "rotation", 0),
        )
        for name, args, key, expected in cases:
            with self.subTest(tool=name):
                with patch.object(self.runtime, "call_bridge", new=AsyncMock(return_value={"ok": 1})) as bridge:
                    await self.app.call_tool(name, args)
                bridge.assert_awaited_once()
                self.assertEqual(bridge.await_args.args[1][key], expected)


if __name__ == "__main__":
    unittest.main()
