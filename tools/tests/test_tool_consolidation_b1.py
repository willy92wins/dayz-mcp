"""CT-B1: eleven tool families are merged and the old names are gone.

The merged tools dispatch to the bridge commands the old tools sent. Those
commands keep their names on the wire, so these tests look at the tool surface
and at what is forwarded or refused, never at a command's absence.
"""
from __future__ import annotations

import asyncio
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import agent_loop, playbook_tool, tool_catalog, tool_pack
from dayz_mcp.server import ServerConfig, build_app
from dayz_mcp.session_coordination import command_requires_lease
from tests.camera_tool_helpers import _ToolCase
from tests._tiers import slow_test
from tests._tool_models import real_tool_models

REMOVED_TOOLS = frozenset(
    {
        "action_hold",
        "bot_start",
        "bot_stop",
        "dayz_knowledge_show",
        "http_capture_read",
        "http_capture_start",
        "http_capture_stop",
        "infected_drive",
        "inventory_attach",
        "scene_clear",
        "session_acquire",
        "session_cancel",
        "session_wait",
        "survivor_drive",
        "ui_map_set",
        "ui_pause",
        "vehicle_get_in_client",
        "world_spawn_batch",
    }
)
# The whole public registry after the merge.
EXPECTED_TOOLS = frozenset(
    {
        "action_cursor",
        "action_use",
        "actor_emote",
        "ai_group_order",
        "ai_group_spawn",
        "ai_group_state",
        "anim_timeline",
        "bot",
        "bridge_status",
        "camera_get",
        "camera_path_play",
        "camera_set",
        "capture_screenshot",
        "chat_read",
        "dayz_knowledge_find",
        "dayz_knowledge_prepare",
        "dayz_knowledge_status",
        "dayz_test_close",
        "dayz_test_foreground",
        "dayz_test_run",
        "dayz_test_stop",
        "dayz_test_unstick",
        "dev_free_camera_set",
        "engine_set",
        "entities_query",
        "gameplay_state",
        "http_capture",
        "hud_set",
        "input_describe",
        "input_trigger",
        "inventory_give",
        "inventory_move",
        "launcher_renew",
        "list_projects",
        "loadout_apply",
        "loadout_get",
        "logs_since",
        "loot_los_cone",
        "nav_path_query",
        "notify_players",
        "npc_drive",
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
        "scene_entities",
        "scene_raycast",
        "server_perf",
        "session_acquire_wait",
        "session_heartbeat",
        "session_release",
        "session_status",
        "session_ticket",
        "surface_query",
        "telemetry_read",
        "ui_click",
        "ui_dialog",
        "ui_focus",
        "ui_menu_set",
        "ui_reload_layout",
        "ui_set_text",
        "ui_tree",
        "vehicle_control",
        "vehicle_door",
        "vehicle_enter",
        "vehicle_prepare_fixture",
        "vehicle_telemetry",
        "vehicle_trace",
        "wait_for",
        "weapon_aim",
        "weapon_fire",
        "weapon_load",
        "weapon_raise",
        "weapon_sights",
        "weapon_state",
        "world_spawn",
        "world_time_get",
        "world_time_set",
        "world_weather_set",
    }
)
# Reply blocks and bridge commands keep these names, so a description may cite
# them as a field path (scene_clear.error_ids) but never as a call or a verb.
_REPLY_BLOCKS = frozenset({"inventory_attach", "scene_clear", "ui_pause", "world_spawn_batch"})

UID = "76561198000000001"
POS = [1.0, 2.0, 3.0]

# merged tool -> (arguments, the one bridge command it forwards, its peer).
# Each row is one old tool's call in its new form.
FORWARDED = (
    ("vehicle_enter", {"pos": POS, "uid": UID}, "vehicle_enter", "server"),
    ("vehicle_enter", {"pos": POS, "authority": "client"}, "vehicle_get_in_client", "client"),
    ("world_spawn", {"type": "Apple", "pos": POS}, "world_spawn", "server"),
    ("world_spawn", {"items": [{"type": "Apple", "pos": POS}]}, "world_spawn_batch", "server"),
    ("inventory_give", {"classname": "Apple", "dest": "hands", "uid": UID}, "inventory_give", "server"),
    ("inventory_give", {"classname": "Apple", "dest": "cargo", "object_id": 4}, "inventory_attach", "server"),
    ("npc_drive", {"object_id": 4, "heading": 90.0, "speed": "walk"}, "survivor_drive", "server"),
    ("npc_drive", {"type": "ZmbM", "pos": POS, "heading": 90.0, "speed": 1.0}, "infected_drive", "server"),
    ("bot", {"op": "start", "object_id": 4, "action": "PLAYER_BOT_RANDOMIZE_STANCE"}, "bot_start", "server"),
    ("bot", {"op": "stop", "object_id": 4}, "bot_stop", "server"),
    ("ui_menu_set", {"menu": "map"}, "ui_menu_set", "client"),
    ("ui_menu_set", {"menu": "pause"}, "ui_pause", "client"),
    ("object_delete", {"object_id": 4}, "object_delete", "server"),
    ("object_delete", {"scene_id": "s1"}, "scene_clear", "server"),
    ("action_use", {"action": "ActionDrink", "classname": "Well"}, "action_use", "client"),
)

# One value that belongs to another variant of the merged tool, and the
# parameter the refusal has to name.
FOREIGN_PARAMETERS = (
    ("http_capture", {"op": "stop", "capture_id": "c", "ttl_s": 5}, "ttl_s"),
    ("http_capture", {"op": "stop", "capture_id": "c", "responses": []}, "responses"),
    ("http_capture", {"op": "read", "capture_id": "c", "store_text_bodies": True}, "store_text_bodies"),
    ("http_capture", {"op": "start", "capture_id": "c"}, "capture_id"),
    ("http_capture", {"op": "start", "since_seq": 1}, "since_seq"),
    ("http_capture", {"op": "stop", "capture_id": "c", "max_entries": 1}, "max_entries"),
    ("session_ticket", {"op": "open", "purpose": "p", "ticket": "t"}, "ticket"),
    ("session_ticket", {"op": "open", "purpose": "p", "timeout_s": 1.0}, "timeout_s"),
    ("session_ticket", {"op": "wait", "ticket": "t", "purpose": "p"}, "purpose"),
    ("session_ticket", {"op": "cancel", "ticket": "t", "purpose": "p"}, "purpose"),
    ("session_ticket", {"op": "cancel", "ticket": "t", "timeout_s": 1.0}, "timeout_s"),
    ("vehicle_enter", {"pos": POS, "authority": "client", "uid": UID}, "uid"),
    ("world_spawn", {"items": [{"type": "Apple", "pos": POS}], "type": "Apple"}, "type"),
    ("world_spawn", {"items": [{"type": "Apple", "pos": POS}], "pos": POS}, "pos"),
    ("world_spawn", {"items": [{"type": "Apple", "pos": POS}], "flags": 4}, "flags"),
    ("world_spawn", {"items": [{"type": "Apple", "pos": POS}], "rotation": 4}, "rotation"),
    ("world_spawn", {"items": [{"type": "Apple", "pos": POS}], "lifetime_s": 4.0}, "lifetime_s"),
    ("world_spawn", {"type": "Apple", "pos": POS, "per_tick": 4}, "per_tick"),
    ("inventory_give", {"classname": "Apple", "dest": "cargo", "object_id": 4, "uid": UID}, "uid"),
    ("inventory_give", {"classname": "Apple", "dest": "cargo", "object_id": 4, "ammo": 1}, "ammo"),
    ("inventory_give", {"classname": "Apple", "dest": "hands", "uid": UID, "object_id": 4}, "object_id"),
    ("inventory_give", {"classname": "Apple", "dest": "hands", "uid": UID, "type": "Bag"}, "type"),
    ("inventory_give", {"classname": "Apple", "dest": "hands", "uid": UID, "pos": POS}, "pos"),
    ("inventory_give", {"classname": "Apple", "dest": "hands", "uid": UID, "slot": "Body"}, "slot"),
    ("npc_drive", {"object_id": 4, "type": "ZmbM", "pos": POS, "mode": "release"}, "object_id"),
    ("npc_drive", {"mode": "release"}, "object_id"),
    ("bot", {"op": "stop", "object_id": 4, "action": "PLAYER_BOT_RANDOMIZE_STANCE"}, "action"),
    ("bot", {"op": "stop", "object_id": 4, "ttl_s": 1.0}, "ttl_s"),
    ("action_use", {"action": "ActionDrink", "classname": "Well", "hold_timeout_s": 3.0}, "hold_timeout_s"),
    ("ui_menu_set", {"menu": "map", "open": False, "scale": 0.5}, "scale"),
    ("ui_menu_set", {"menu": "map", "open": False, "center": [1.0, 2.0]}, "center"),
    ("ui_menu_set", {"menu": "pause", "scale": 0.5}, "scale"),
    ("ui_menu_set", {"menu": "pause", "center": [1.0, 2.0]}, "center"),
    ("ui_menu_set", {"menu": "pause", "open": False}, "open"),
    ("object_delete", {"object_id": 4, "scene_id": "s1"}, "scene_id"),
    ("object_delete", {}, "object_id"),
)


@real_tool_models
class ToolSurfaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        app, _runtime = build_app(
            ServerConfig(key="k", port=0, log_sink=lambda _message: None)
        )
        cls.tools = {tool.name: tool for tool in app._tool_manager.list_tools()}

    def test_build_app_registers_exactly_the_104_tools(self) -> None:
        self.assertEqual(len(EXPECTED_TOOLS), 104)
        self.assertEqual(set(self.tools), EXPECTED_TOOLS)
        self.assertEqual(REMOVED_TOOLS & set(self.tools), set())

    def test_no_removed_name_is_cited_as_a_tool_in_a_description(self) -> None:
        pattern = re.compile(r"\b(" + "|".join(sorted(REMOVED_TOOLS)) + r")\b(\.\w+)?")
        for name, tool in self.tools.items():
            text = tool.description or ""
            for match in pattern.finditer(text):
                cited, path = match.groups()
                with self.subTest(tool=name, cited=cited):
                    after = text[match.end() : match.end() + 12]
                    self.assertIn(cited, _REPLY_BLOCKS, text[match.start() - 60 : match.end() + 60])
                    self.assertFalse(after.startswith("("), f"{cited}( in {name}")
                    self.assertTrue(
                        path is not None or re.match(r"\s*(\{|block|has |counts )", after),
                        f"{cited} in {name}: "
                        + text[max(0, match.start() - 60) : match.end() + 60],
                    )

    def test_no_removed_name_is_in_a_tool_list_or_hint(self) -> None:
        name_sets = {
            "PUBLIC_NEXT_TOOLS": agent_loop.PUBLIC_NEXT_TOOLS,
            "LOCAL8B_TOOL_NAMES": tool_pack.LOCAL8B_TOOL_NAMES,
            "ADMIN_TOOL_NAMES": tool_pack.ADMIN_TOOL_NAMES,
            "LIVE_NEXT_TOOLS": tool_pack.LIVE_NEXT_TOOLS,
            "_INITIAL_CORE_NAMES": tool_catalog._INITIAL_CORE_NAMES,
            "_INITIAL_READ_TOOL_NAMES": tool_catalog._INITIAL_READ_TOOL_NAMES,
            "ADMIN_TOOL_DESCRIPTIONS": set(tool_catalog.ADMIN_TOOL_DESCRIPTIONS),
            "PLAYBOOK_DENIED_TOOLS": playbook_tool.PLAYBOOK_DENIED_TOOLS,
        }
        for label, names in name_sets.items():
            with self.subTest(label):
                self.assertEqual(REMOVED_TOOLS & set(names), set())
        for removed in REMOVED_TOOLS:
            self.assertIsNone(agent_loop.ok_next_step(removed), removed)
        self.assertIn("http_capture", tool_catalog._INITIAL_CORE_NAMES)
        # A playbook step must still not open, wait on or cancel a ticket.
        self.assertIn("session_ticket", playbook_tool.PLAYBOOK_DENIED_TOOLS)

    def test_lease_lines_match_the_source_tools(self) -> None:
        for name in {row[0] for row in FORWARDED}:
            with self.subTest(name):
                self.assertTrue(
                    (self.tools[name].description or "").startswith("Requires a lease"), name
                )
        for name in ("http_capture", "session_ticket", "dayz_knowledge_find"):
            with self.subTest(name):
                self.assertNotIn("Requires a lease", self.tools[name].description or "")


class MergedToolForwardingTest(_ToolCase):
    async def test_each_variant_sends_the_command_of_its_old_tool(self) -> None:
        for tool, arguments, command, peer in FORWARDED:
            with self.subTest(tool=tool, arguments=arguments):
                answer = {"ok": 1, "object_id": 9, "seated": False}
                if command == "world_spawn_batch":
                    answer["world_spawn_batch"] = {"items": [{"ok": True, "object_id": 9}]}
                args, _result = await self._forwarded_command(tool, arguments, command, answer)
                self.assertEqual(args[2], peer)
                # Every source tool needed the lease, and so does what is sent.
                self.assertTrue(command_requires_lease(command))

    async def _forwarded_command(self, tool, arguments, command, answer):
        """The call that carries `command`; object_delete probes the seat first."""
        bridge = AsyncMock(return_value=dict(answer))
        with patch.object(self.runtime, "call_bridge", new=bridge), patch.object(
            self.runtime, "bridge_status_payload", new=AsyncMock(return_value=_bound_status())
        ):
            result = await self.app.call_tool(tool, arguments)
        sent = [call.args for call in bridge.await_args_list if call.args[0] == command]
        others = {call.args[0] for call in bridge.await_args_list} - {command}
        self.assertEqual(len(sent), 1, bridge.await_args_list)
        self.assertLessEqual(others, {"vehicle_telemetry"})
        return sent[0], result

    async def test_a_parameter_of_another_variant_is_refused_before_the_bridge(self) -> None:
        for tool, arguments, parameter in FOREIGN_PARAMETERS:
            with self.subTest(tool=tool, arguments=arguments):
                message = await self._refused(tool, arguments)
                self.assertIn("bad_args", message)
                self.assertRegex(message, rf"\b{parameter}\b")

    @slow_test
    async def test_an_unknown_key_is_refused_where_the_old_tool_refused_it(self) -> None:
        for tool, arguments, accepted in (
            ("bot", {"op": "stop", "object_id": 4}, "object_id, op, timeout_s"),
            (
                "npc_drive",
                {"object_id": 4, "mode": "release"},
                "heading, mode, object_id, speed, timeout_s",
            ),
            (
                "world_spawn",
                {"items": [{"type": "Apple", "pos": POS}]},
                "items, per_tick, scene_id, timeout_s",
            ),
            ("ui_menu_set", {"menu": "map"}, "center, menu, open, scale, timeout_s"),
        ):
            with self.subTest(refuses=tool):
                message = await self._refused(tool, {**arguments, "sceneId": "a"})
                self.assertIn(f"unexpected arguments: sceneId (accepted: {accepted})", message)
        for tool, arguments, command in (
            ("npc_drive", {"type": "ZmbM", "pos": POS, "mode": "release"}, "infected_drive"),
            ("ui_menu_set", {"menu": "pause"}, "ui_pause"),
            ("world_spawn", {"type": "Apple", "pos": POS}, "world_spawn"),
        ):
            with self.subTest(drops=tool):
                # The published schema must not forbid a key this variant drops.
                self.assertIsNot(
                    self.tools[tool].parameters.get("additionalProperties"), False
                )
                args, _result = await self._forwarded(tool, {**arguments, "sceneId": "a"})
                self.assertEqual(args[0], command)
                self.assertNotIn("sceneId", args[1])

    @slow_test
    async def test_the_map_budget_starts_with_the_lock_held(self) -> None:
        sent: list[tuple[str, float]] = []

        async def bridge(command, _args, _peer, timeout):
            sent.append((command, timeout))
            return {"ok": 1, "ui_menu": {}, "ui_map": {"scale_after": 0.5}}

        await self.runtime.tool_lock.acquire()
        with patch.object(self.runtime, "call_bridge", new=bridge):
            call = asyncio.create_task(
                self.app.call_tool("ui_menu_set", {"menu": "map", "scale": 0.5, "timeout_s": 0.3})
            )
            await asyncio.sleep(0.4)
            self.assertEqual(sent, [])
            self.runtime.tool_lock.release()
            await call
        self.assertEqual([command for command, _timeout in sent], ["ui_menu_set", "ui_map_set"])
        self.assertEqual(sent[0][1], 0.3)
        self.assertGreater(sent[1][1], 0.0)

    @slow_test
    async def test_an_unknown_variant_is_refused_before_the_bridge(self) -> None:
        for tool, arguments in (
            ("http_capture", {"op": "arm"}),
            ("session_ticket", {"op": "join", "ticket": "t"}),
            ("vehicle_enter", {"pos": POS, "uid": UID, "authority": "both"}),
            ("inventory_give", {"classname": "Apple", "dest": "floor", "uid": UID}),
            ("bot", {"op": "pause", "object_id": 4}),
            ("ui_menu_set", {"menu": "inventory"}),
        ):
            with self.subTest(tool=tool):
                await self._refused(tool, arguments)


def _bound_status() -> dict[str, object]:
    """A client peer the delete tools can probe for an occupied seat."""
    return {"client_peer": {"last_poll_age_s": 0.1}}


if __name__ == "__main__":
    unittest.main()
