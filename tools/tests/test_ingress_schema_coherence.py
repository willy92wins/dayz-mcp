"""The daemon ingress accepts every payload a tool sends, and not more.

fb-20260822-191204-6ce4 gave the sixteen verbs that had no schema one each in
loopback._COMMAND_ARG_SCHEMAS. A schema stricter than its tool would turn a
valid tool call into bad_args at the daemon, and neither side's own tests would
see it: the tool tests replace call_bridge, and the table tests never run a
tool. This test runs each tool through build_app with a recording call_bridge
and checks every captured payload against validate_command_args. It covers each
shape a tool can emit, and the two internal senders: the telemetry probe of
wait_for(entity_state) and the clearance raycast of player_teleport.
"""
from __future__ import annotations

import ast
import copy
import unittest
from pathlib import Path
from typing import Any

from dayz_mcp import loopback, server
from dayz_mcp.server import ServerConfig, build_app
from tests._tiers import slow_test


_TOOLS_DIR = Path(__file__).resolve().parents[1]
_POS = [10.0, 0.0, 20.0]
_DATE = {"year": 2026, "month": 9, "day": 28, "hour": 9, "minute": 0}

# (tool, arguments, verb the tool must send)
_TOOL_CALLS: tuple[tuple[str, dict[str, Any], str], ...] = (
    ("query_player_state", {}, "query_player_state"),
    ("weapon_state", {}, "weapon_state"),
    ("weapon_state", {"uid": "76561198000000000"}, "weapon_state"),
    ("inventory_move", {"item_object_id": 1, "op": "to_cargo", "target_object_id": 2, "authority": "client", "uid": "76561198000000000"}, "inventory_move"),
    ("inventory_move", {"item_object_id": 1, "op": "to_hands", "authority": "server", "uid": "76561198000000000"}, "inventory_move"),
    ("inventory_move", {"item_object_id": 4, "op": "to_hands", "uid": "76561198000000000"}, "inventory_move"),
    ("inventory_move", {"item_object_id": 0, "op": "to_attachment", "authority": "client", "target_object_id": 9, "slot": "Body", "uid": "76561198000000000"}, "hands_attach"),
    ("query_all_players", {}, "query_all_players"),
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS}, "world_spawn"),
    (
        "world_spawn",
        {"type": "CivilianSedan", "pos": [1, 2, 3], "flags": 0, "rotation": 5},
        "world_spawn",
    ),
    ("vehicle_enter", {"pos": _POS, "uid": "76561198000000000"}, "vehicle_enter"),
    ("scene_raycast", {"from_pos": [0.0, 10.0, 0.0], "to": [0.0, -5.0, 0.0]}, "scene_raycast"),
    (
        "scene_raycast",
        {
            "from_pos": [0.0, 10.0, 0.0],
            "to": [0.0, -5.0, 0.0],
            "method": "bullet",
            "ignore": "player",
            "uid": "76561198000000000",
            "radius": 0.0,
            "intersect": "ifire",
        },
        "scene_raycast",
    ),
    (
        "telemetry_read",
        {"mode": "object_at", "type": "CarScript", "pos": _POS, "radius": 5.0},
        "telemetry_read",
    ),
    (
        "telemetry_read",
        {"mode": "fixture_jsonl", "path": "fixture.jsonl", "max_lines": 10},
        "telemetry_read",
    ),
    ("query_get_in_condition", {"pos": _POS}, "query_get_in_condition"),
    ("world_time_get", {}, "world_time_get"),
    ("world_time_get", {"timeout_s": 300.0}, "world_time_get"),
    ("world_time_set", dict(_DATE), "world_time_set"),
    ("world_time_set", {**_DATE, "time_multiplier": -1.0}, "world_time_set"),
    ("world_time_set", {**_DATE, "time_multiplier": 64.0}, "world_time_set"),
    ("world_weather_set", {"rain": 0.5}, "world_weather_set"),
    (
        "world_weather_set",
        {"overcast": 1.0, "rain": 0.0, "fog": 0.2, "time": 30.0, "min_duration": 60.0},
        "world_weather_set",
    ),
    (
        "camera_set",
        {"cam_mode": "orient", "cam_pos": [0.0, 2.0, 0.0], "cam_orientation": [90.0, 0.0, 0.0]},
        "camera_set",
    ),
    (
        "camera_set",
        {"cam_mode": "lookat", "cam_pos": [0.0, 2.0, 0.0], "look_at": [5.0, 1.0, 5.0]},
        "camera_set",
    ),
    (
        "camera_set",
        {"cam_mode": "look_at", "cam_pos": [0.0, 2.0, 0.0], "look_at": [5.0, 1.0, 5.0]},
        "camera_set",
    ),
    (
        "camera_set",
        {"cam_mode": "matrix", "cam_matrix": [0.0] * 12, "fov": 0.9, "settle_ticks": 0},
        "camera_set",
    ),
    (
        "camera_set",
        {"cam_mode": "free", "cam_pos": [0.0, 2.0, 0.0], "look_at": [5.0, 1.0, 5.0]},
        "camera_set",
    ),
    (
        "camera_set",
        {"cam_mode": "free", "cam_pos": [0.0, 2.0, 0.0], "cam_orientation": [90.0, 0.0, 0.0]},
        "camera_set",
    ),
    ("camera_get", {}, "camera_get"),
    ("camera_get", {"cam_mode": ""}, "camera_get"),
    # 702f: focus goes out on camera_set_focus, all five OverrideDOF arguments together.
    (
        "camera_set",
        {
            "cam_mode": "orient",
            "cam_pos": [0.0, 2.0, 0.0],
            "cam_orientation": [90.0, 0.0, 0.0],
            "focus_distance": 2.0,
            "focus_blur": 0.0,
        },
        "camera_set_focus",
    ),
    (
        "camera_set",
        {
            "cam_mode": "free",
            "cam_pos": [0.0, 2.0, 0.0],
            "look_at": [5.0, 1.0, 5.0],
            "fov": 0.9,
            "focus_distance": 50,
            "focus_blur": 4.5,
            "focus_length": 700,
            "focus_length_near": 450.0,
            "focus_depth_offset": 12.0,
        },
        "camera_set_focus",
    ),
    (
        "camera_set",
        {"cam_mode": "matrix", "cam_matrix": [0.0] * 12, "focus_distance": 0.01, "focus_blur": 100.0},
        "camera_set_focus",
    ),
    (
        "camera_set",
        {
            "cam_mode": "lookat",
            "cam_pos": [0.0, 2.0, 0.0],
            "look_at": [5.0, 1.0, 5.0],
            "focus_distance": 2.0,
            "focus_blur": 4.0,
            "focus_length": 0.0,
            "focus_length_near": 0.0,
            "focus_depth_offset": 0.0,
        },
        "camera_set_focus",
    ),
    # d026: every mode, both kinds of key and the bounds.
    (
        "camera_path_play",
        {
            "mode": "play",
            "keys": [
                {"t": 0, "cam_pos": [0.0, 2.0, 0.0], "cam_orientation": [350.0, 0.0, 0.0]},
                {"t": 6.0, "cam_pos": [10.0, 2.0, 0.0], "cam_orientation": [10.0, -5.0, 0.0]},
            ],
            "easing": "linear",
            "path_id": "dolly_1",
        },
        "camera_path_play",
    ),
    (
        "camera_path_play",
        {
            "mode": "play",
            "keys": [
                {"t": float(index) * 600.0 / 63.0, "cam_pos": [float(index), 2.0, 0.0], "look_at": [0.0, 1.0, 9.0], "fov": 0.5}
                for index in range(64)
            ],
        },
        "camera_path_play",
    ),
    ("camera_path_play", {"mode": "state"}, "camera_path_play"),
    ("camera_path_play", {"mode": "stop", "path_id": "a" * 64}, "camera_path_play"),
    ("camera_path_play", {"mode": "release", "command_id": 5}, "camera_path_release"),
    # f427: both values.
    ("hud_set", {"visible": False}, "hud_set"),
    ("hud_set", {"visible": True, "timeout_s": 2.0}, "hud_set"),
    ("vehicle_enter", {"pos": _POS, "authority": "client"}, "vehicle_get_in_client"),
    ("engine_set", {"mode": "start"}, "engine_set"),
    ("engine_set", {"mode": "stop"}, "engine_set"),
    ("vehicle_control", {}, "vehicle_control"),
    (
        "vehicle_control",
        {"throttle": 1.0, "steer": -1.0, "brake": 1.0, "handbrake": 1.0, "hold_ttl_s": 30.0},
        "vehicle_control",
    ),
    ("vehicle_telemetry", {}, "vehicle_telemetry"),
    ("vehicle_telemetry", {"pos": _POS}, "vehicle_telemetry"),
    ("vehicle_control", {"release": True}, "vehicle_release"),
    # Edges of what the tools accept. A schema that is narrower than its tool
    # anywhere inside these ranges fails here (review R1 of this change: a
    # hypothetical fov <= 0.9 cap passed the first 30 shapes).
    ("world_spawn", {"type": "ZmbM_CitizenASkinny", "pos": _POS, "flags": 3108}, "world_spawn"),
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS, "flags": 1028}, "world_spawn"),
    # lifetime_s travels with its presence flag (fb-20260930-080543-bd28).
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS, "lifetime_s": 600}, "world_spawn"),
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS, "lifetime_s": 0.001}, "world_spawn"),
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS, "lifetime_s": 3888000.0}, "world_spawn"),
    # scene_id and the scene verbs (165a, 5a21, 7f5d).
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS, "scene_id": "a" * 64}, "world_spawn"),
    (
        "world_spawn",
        {"type": "CivilianSedan", "pos": _POS, "lifetime_s": 600, "scene_id": "take_1-B"},
        "world_spawn",
    ),
    ("world_spawn", {"type": "CivilianSedan", "pos": _POS, "scene_id": ""}, "world_spawn"),
    ("world_spawn", {"items": [{"type": "Barrel_Green", "pos": _POS}]}, "world_spawn_batch"),
    (
        "world_spawn",
        {
            "items": [
                {"type": "Barrel_Green", "pos": [1, None, 3], "flags": 1060, "rotation": 2},
                {"type": "ZmbM_CitizenASkinny", "pos": [1, 2, 3], "flags": 3108, "ypr": [90, -5, 0]},
                {"type": "CivilianSedan", "pos": [1.5, 0, 3.5], "flags": 1028},
            ],
            "per_tick": 1,
            "scene_id": "a",
        },
        "world_spawn_batch",
    ),
    (
        "world_spawn",
        {"items": [{"type": "Barrel_Green", "pos": _POS}] * 200, "per_tick": 50},
        "world_spawn_batch",
    ),
    (
        "world_spawn",
        {
            "items": [
                {"type": "Barrel_Green", "pos": _POS, "rotation": -2147483648},
                {"type": "Barrel_Green", "pos": _POS, "rotation": 2147483647},
            ],
            "per_tick": 1,
        },
        "world_spawn_batch",
    ),
    ("scene_entities", {"scene_id": "a"}, "scene_entities"),
    ("object_delete", {"scene_id": "Z" * 64}, "scene_clear"),
    (
        "camera_set",
        {
            "cam_mode": "orient",
            "cam_pos": [0.0, 2.0, 0.0],
            "cam_orientation": [360.0, -90.0, 180.0],
            "fov": 3.1,
            "settle_ticks": 600,
        },
        "camera_set",
    ),
    (
        "scene_raycast",
        {"from_pos": [0.0, 10.0, 0.0], "to": [0.0, -5.0, 0.0], "radius": 100.0, "intersect": "geom"},
        "scene_raycast",
    ),
    (
        "telemetry_read",
        {"mode": "object_at", "type": "CarScript", "pos": _POS, "radius": 50.0},
        "telemetry_read",
    ),
    ("query_get_in_condition", {"pos": _POS, "component": 7}, "query_get_in_condition"),
    (
        "world_time_set",
        {"year": 1970, "month": 1, "day": 1, "hour": 0, "minute": 0, "time_multiplier": 0.0},
        "world_time_set",
    ),
    (
        "world_time_set",
        {"year": 2100, "month": 12, "day": 31, "hour": 23, "minute": 59},
        "world_time_set",
    ),
    ("world_weather_set", {"overcast": 0.0}, "world_weather_set"),
    ("world_weather_set", {"fog": 1.0, "time": 1e6, "min_duration": 1e6}, "world_weather_set"),
    (
        "vehicle_control",
        {"throttle": 0.5, "steer": 1.0, "brake": 0.25, "handbrake": 0.0, "hold_ttl_s": 0.5},
        "vehicle_control",
    ),
    (
        "object_doors",
        {"type": "Land_Garage_Row_Small", "pos": _POS},
        "object_doors",
    ),
    ("object_doors", {"object_id": 1}, "object_doors"),
    # The verbs whose optional values travel with a presence flag
    # (fb-20260930-065425-8779): reads and writes, both target shapes.
    ("object_set_health", {"object_id": 7, "health01": 0.0}, "object_set_health"),
    (
        "object_set_health",
        {
            "type": "LFQuad_Wheel_Front",
            "pos": _POS,
            "health01": 0.5,
            "slot": "Wheel_1_1",
            "zone": "Engine",
        },
        "object_set_health",
    ),
    ("object_anim", {"object_id": 1, "source": "DoorsDriver"}, "object_anim"),
    ("object_anim", {"object_id": 1, "source": "DoorsDriver", "phase": 1.0}, "object_anim"),
    (
        "object_anim",
        {"type": "CivilianSedan", "pos": _POS, "source": "DoorsDriver", "phase": 0.0},
        "object_anim",
    ),
    (
        "npc_drive",
        {"type": "ZmbM_CitizenASkinny_Base", "pos": _POS, "heading": -360.0, "speed": 5.0},
        "infected_drive",
    ),
    (
        "npc_drive",
        {"type": "ZmbM_CitizenASkinny_Base", "pos": _POS, "mode": "release"},
        "infected_drive",
    ),
    ("vehicle_door", {"object_id": 1, "source": "DoorsDriver", "mode": "read"}, "vehicle_door"),
    ("vehicle_door", {"object_id": 7, "source": "DoorsCargo1", "mode": "open"}, "vehicle_door"),
    (
        "vehicle_door",
        {"type": "CivilianSedan", "pos": _POS, "source": "DoorsTrunk", "mode": "close"},
        "vehicle_door",
    ),
    ("input_describe", {"name": "UAMoveForward"}, "input_describe"),
    ("input_describe", {"name": "a" * 128}, "input_describe"),
    # Every kind x phase the tool emits, and the edges of its bounds (e1ae).
    ("input_trigger", {"kind": "key", "dik": 1}, "input_trigger"),
    ("input_trigger", {"kind": "key", "dik": 0, "entry": "mission"}, "input_trigger"),
    ("input_trigger", {"kind": "key", "dik": 255, "phase": "release"}, "input_trigger"),
    ("input_trigger", {"kind": "key", "dik": 17, "phase": "hold", "hold_s": 10}, "input_trigger"),
    ("input_trigger", {"kind": "key", "dik": 17, "phase": "hold", "hold_s": 0.01}, "input_trigger"),
    ("input_trigger", {"kind": "key", "dik": 42, "phase": "press", "ttl_s": 30.0}, "input_trigger"),
    ("input_trigger", {"kind": "input", "name": "UAGear"}, "input_override"),
    ("input_trigger", {"kind": "input", "name": "a" * 128}, "input_override"),
    ("input_trigger", {"kind": "input", "phase": "release"}, "input_override"),
    ("input_trigger", {"kind": "input", "name": "UAGear", "phase": "hold", "hold_s": 1}, "input_override"),
    ("input_trigger", {"kind": "input", "name": "UAGear", "phase": "press", "ttl_s": 2}, "input_override"),
    (
        "input_trigger",
        {"kind": "input", "inputs": {"UAMyCollectiveUp": 1.0, "UAMyCyclicForward": 0.3, "UAMyPedal": -1.0, "UAMyBoost": 2.0}},
        "input_override",
    ),
    # authority="server": the server half, only press with ttl_s and release.
    (
        "input_trigger",
        {"kind": "input", "inputs": {"UAMyCollectiveUp": 1.0, "UAMyCyclicForward": 0.3}, "phase": "press", "ttl_s": 5, "authority": "server"},
        "input_override_server",
    ),
    (
        "input_trigger",
        {"kind": "input", "name": "UAMyFire", "phase": "press", "ttl_s": 30.0, "authority": "server", "uid": "76561198000000000"},
        "input_override_server",
    ),
    (
        "input_trigger",
        {"kind": "input", "phase": "release", "authority": "server"},
        "input_override_server",
    ),
    (
        "input_trigger",
        {"kind": "input", "phase": "release", "authority": "server", "uid": "76561198000000000"},
        "input_override_server",
    ),
    # Every phase x direction player_move emits, and the edges of its bounds (c1cb).
    ("player_move", {"hold_s": 5.0}, "player_move"),
    ("player_move", {"hold_s": 30, "angle_deg": -180.0, "speed": "sprint"}, "player_move"),
    ("player_move", {"hold_s": 0.01, "angle_deg": 180}, "player_move"),
    ("player_move", {"hold_s": 2.0, "heading_deg": 0.0, "speed": "jog"}, "player_move"),
    ("player_move", {"hold_s": 2.0, "heading_deg": 359.9}, "player_move"),
    ("player_move", {"hold_s": 10, "to": [1.0, 2.0, 3.0]}, "player_move"),
    ("player_move", {"hold_s": 10, "to": [1, 2, 3], "arrive_radius_m": 0.2}, "player_move"),
    ("player_move", {"phase": "press", "ttl_s": 30.0}, "player_move"),
    ("player_move", {"phase": "press", "ttl_s": 1, "heading_deg": 90}, "player_move"),
    ("player_move", {"phase": "press", "ttl_s": 1, "to": [0, 0, 0], "arrive_radius_m": 5}, "player_move"),
    ("player_move", {"phase": "release"}, "player_move"),
    # Both choices and the uid pass-through of the two server verbs (bef7, 3136).
    # B2: uid is required and non-empty for both verbs.
    ("player_heal", {"uid": "76561198000000000"}, "player_heal"),
    ("player_heal", {"full": False, "uid": "76561198000000000"}, "player_heal"),
    ("player_godmode", {"on": False, "uid": "76561198000000000"}, "player_godmode"),
    ("player_godmode", {"on": True, "uid": "76561198000000000"}, "player_godmode"),
    ("player_trace", {"mode": "start"}, "player_trace"),
    ("player_trace", {"mode": "start", "sample_hz": 60, "max_samples": 8192}, "player_trace"),
    (
        "player_trace",
        {"mode": "read", "trace_id": "0123456789abcdef0123456789abcdef", "cursor": 5, "limit": 1},
        "player_trace",
    ),
    ("player_trace", {"mode": "dump", "trace_id": "0123456789abcdef0123456789abcdef"}, "player_trace"),
    ("weapon_raise", {"raised": True}, "weapon_raise"),
    ("weapon_raise", {"raised": False, "hold_ttl_s": 30.0}, "weapon_raise"),
    ("weapon_aim", {"dx": 0.0, "dy": 0.0}, "weapon_aim"),
    ("weapon_aim", {"dx": 3.141593, "dy": -3.141593}, "weapon_aim"),
    ("weapon_fire", {}, "weapon_fire"),
    ("weapon_sights", {"mode": "ironsights"}, "weapon_sights"),
    ("weapon_sights", {"mode": "optics"}, "weapon_sights"),
    ("weapon_sights", {"mode": "none"}, "weapon_sights"),
    # Both target shapes of the loadout verbs, and the rows of every dest
    # at the depth and count caps (fb99, 220f). clear_first sends loadout_clear
    # before loadout_apply, and both payloads must pass. B2: apply/clear need
    # a non-empty uid or an object_id; neither target is refused.
    ("loadout_get", {}, "loadout_get"),
    ("loadout_get", {"uid": "76561198000000000"}, "loadout_get"),
    ("loadout_get", {"object_id": 3}, "loadout_get"),
    ("loadout_apply", {"loadout": {}, "uid": "76561198000000000"}, "loadout_apply"),
    ("loadout_apply", {"loadout": {}, "uid": "76561198000000000", "clear_first": True}, "loadout_apply"),
    (
        "loadout_apply",
        {"loadout": {}, "uid": "76561198000000000", "clear_first": True},
        "loadout_clear",
    ),
    (
        "loadout_apply",
        {
            "loadout": {
                "attachments": [
                    {
                        "type": "AssaultBag_Black",
                        "slot": "Back",
                        "cargo": [
                            {
                                "type": "FirstAidKit",
                                "cargo": [{"type": "Bandage", "cargo": [{"type": "Rag"}]}],
                            }
                        ],
                    }
                ],
                "hands": {
                    "type": "M4A1",
                    "attachments": [{"type": "Mag_STANAG_30Rnd", "slot": "magazine"}],
                },
            },
            "object_id": 9,
            "clear_first": True,
        },
        "loadout_apply",
    ),
    (
        "loadout_apply",
        {
            "loadout": {"attachments": [{"type": "Apple", "slot": f"Slot{n}"} for n in range(64)]},
            "uid": "76561198000000000",
        },
        "loadout_apply",
    ),
    # Both views player_view_set sends (854c).
    ("player_view_set", {"view": "first"}, "player_view_set"),
    ("player_view_set", {"view": "third"}, "player_view_set"),
    ("player_respawn", {}, "player_respawn"),
    ("player_respawn", {"survivor_type": "SurvivorM_Manua"}, "player_respawn_survivor"),
    ("chat_read", {}, "chat_read"),
    ("chat_read", {"marker": 10, "max_lines": 50}, "chat_read"),
    ("ui_menu_set", {"menu": "pause"}, "ui_pause"),
    ("ui_menu_set", {"menu": "pause", "timeout_s": 5.0}, "ui_pause"),
    ("ui_menu_set", {"menu": "map", "open": True}, "ui_menu_set"),
    ("ui_menu_set", {"menu": "map", "open": False, "timeout_s": 5.0}, "ui_menu_set"),
    ("ui_menu_set", {"menu": "map", "scale": 1.5}, "ui_map_set"),
    ("ui_menu_set", {"menu": "map", "center": [100.0, 200.0]}, "ui_map_set"),
    ("ui_menu_set", {"menu": "map", "scale": 0.5, "center": [100.0, 200.0], "timeout_s": 5.0}, "ui_map_set"),
)

# A bridge answer per verb, enough for each tool to reach its bridge call and
# for player_teleport to reach its clearance raycast.
_BRIDGE_ANSWERS: dict[str, dict[str, Any]] = {
    "surface_query": {"ok": 1, "y": 5.0},
    "scene_raycast": {"ok": 1, "hit": 1, "pos": [10.0, 5.0, 20.0]},
    "loadout_clear": {"ok": 1, "deleted": 2, "cleanup_complete": 1, "uid": "76561198000000000"},
    "vehicle_telemetry": {"ok": 1, "seated": 0},
}
# Tools that read bridge status before their call: a probeable client lets
# object_delete pass the #302/#312 client seat check and reach its bridge call.
_STATUS_FOR: dict[str, dict[str, Any]] = {
    "object_delete": {"client_peer": {"last_poll_age_s": 0.1}},
}


async def _captured_calls(
    tool: str, arguments: dict[str, Any]
) -> list[tuple[str, dict[str, Any], str]]:
    app, runtime = build_app(ServerConfig(log_sink=lambda _message: None))
    calls: list[tuple[str, dict[str, Any], str]] = []

    async def call_bridge(
        command: str, args: dict[str, Any], peer: str, timeout_s: float
    ) -> dict[str, Any]:
        calls.append((command, copy.deepcopy(args), peer))
        return dict(_BRIDGE_ANSWERS.get(command, {"ok": 1}))

    async def no_status(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if tool in _STATUS_FOR:
            return copy.deepcopy(_STATUS_FOR[tool])
        raise RuntimeError("no bridge in this test")

    runtime.call_bridge = call_bridge  # type: ignore[method-assign]
    runtime.bridge_status_payload = no_status  # type: ignore[method-assign]
    try:
        await app.call_tool(tool, arguments)
    except Exception:
        # Only the payloads matter here; post-processing of the fake answer
        # may refuse, and that is not what this test is about.
        pass
    return calls


class IngressSchemaCoherenceTest(unittest.IsolatedAsyncioTestCase):
    @slow_test
    async def test_every_tool_payload_passes_the_ingress(self) -> None:
        for tool, arguments, verb in _TOOL_CALLS:
            with self.subTest(tool=tool, arguments=arguments):
                calls = await _captured_calls(tool, arguments)
                sent = [command for command, _args, _peer in calls]
                self.assertIn(verb, sent, f"{tool} never reached its bridge call")
                for command, args, _peer in calls:
                    self.assertEqual(
                        loopback.validate_command_args(command, args),
                        (True, None),
                        f"{tool} sent {command} {args!r}, which the ingress refuses",
                    )

    @slow_test
    async def test_player_teleport_clearance_raycast_passes_the_ingress(self) -> None:
        calls = await _captured_calls("player_teleport", {"pos": [10.0, 0.0, 20.0], "uid": "76561198000000000"})
        rays = [args for command, args, _peer in calls if command == "scene_raycast"]
        self.assertEqual(len(rays), 1, f"clearance raycast not sent: {calls!r}")
        for command, args, _peer in calls:
            self.assertEqual(loopback.validate_command_args(command, args), (True, None))

    def test_wait_for_entity_probe_passes_the_ingress(self) -> None:
        probe = server._entity_wait_request(
            {"type": "CarScript", "pos": [1.0, 2.0, 3.0], "radius": 50, "field": "found", "equals": True}
        )
        self.assertEqual(loopback.validate_command_args("telemetry_read", probe), (True, None))

    async def test_an_extra_key_on_a_tool_payload_is_refused(self) -> None:
        # Negative control: the check above has to be able to fail.
        calls = await _captured_calls("world_spawn", {"type": "CivilianSedan", "pos": _POS})
        command, args, _peer = next(call for call in calls if call[0] == "world_spawn")
        args["unexpected"] = True
        self.assertEqual(loopback.validate_command_args(command, args), (False, "bad_args"))

    def test_vehicle_control_ttl_limit_matches_the_tool(self) -> None:
        self.assertEqual(
            loopback._VEHICLE_CONTROL_MAX_TTL_S, server.VEHICLE_CONTROL_MAX_TTL_S
        )

    def test_weapon_action_bounds_match_the_tool(self) -> None:
        self.assertEqual(loopback.WEAPON_RAISE_DEFAULT_TTL_S, server.WEAPON_RAISE_DEFAULT_TTL_S)
        self.assertEqual(loopback.WEAPON_RAISE_MAX_TTL_S, server.WEAPON_RAISE_MAX_TTL_S)
        self.assertEqual(loopback.WEAPON_AIM_ABS_MAX, server.WEAPON_AIM_ABS_MAX)
        self.assertEqual(loopback.WEAPON_RAISE_DEFAULT_TTL_S, 3.0)
        self.assertEqual(loopback.WEAPON_RAISE_MAX_TTL_S, 30.0)
        self.assertEqual(loopback.WEAPON_AIM_ABS_MAX, 3.141593)

    def test_the_session_e2e_binary_sends_valid_payloads(self) -> None:
        # _session_coordination/e2e_agent_sessions.py calls call_bridge directly,
        # not through a tool, so the coherence cases above cannot see it. Review R1
        # found three of its payloads refused after this change. Every literal
        # payload it sends must pass the ingress.
        source = (_TOOLS_DIR / "_session_coordination" / "e2e_agent_sessions.py").read_text(
            encoding="utf-8"
        )
        checked = 0
        for node in ast.walk(ast.parse(source)):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "call_bridge"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            payload = ast.literal_eval(node.args[1])
            with self.subTest(line=node.lineno, command=node.args[0].value):
                self.assertEqual(
                    loopback.validate_command_args(node.args[0].value, payload),
                    (True, None),
                )
            checked += 1
        self.assertGreaterEqual(checked, 1, "the scan found no call_bridge call")


if __name__ == "__main__":
    unittest.main()
