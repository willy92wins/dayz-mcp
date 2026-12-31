"""Drop reference fields the bridge never filled in (F2.2).

MCPResult (`DayZ_MCP\\scripts\\5_Mission\\MCPMessages.c:275-310`) is ONE flat
class shared by every verb, so each dispatch fills only its own members and the
Enforce serializer emits the rest as `[]` / `{}`. The consumer therefore cannot
tell "this verb reports zero players" from "this verb does not report players at
all" -- the exact ambiguity recorded against GameMaster in the 2026-07-29 handoff.

Two deliberate limits:

1. Only the `ref` members are prunable. A `bool false`, an `int 0` or an empty
   `string` is INDISTINGUISHABLE from "never assigned", so pruning scalars would
   silently delete real answers (`deleted:0`, `found:false`, `seated:false`).
2. An empty container is not always noise. `query_all_players` returning
   `players: []` is a verified success (in-game 2026-07-29) and must survive.
   Such pairs live in SEMANTIC_EMPTY_FIELDS and are never pruned.
   The test is whether the consumer reads the container as the answer.
   `query_all_players` has no scalar that carries the census itself -- since
   550 it also answers `server_time_ms` and `server_id`, neither of which says
   who is connected -- so prune its array and the answer is gone with it.
   `entities_query` does report `count_total`,
   but its description promises `entities: []` and an agent indexes by
   that key (ficha 59d9), so the empty list stays too.

Rule 1 has one exception it does not cover: a scalar with known owners.
`door_index` is filled only by `action_use_door`, and `component_index` by
`action_use_door` and `action_use_component`. The flat class sends both on
every verb, so a plain `action_use` reported `component_index: 0` although
its target used -1 (#156 R1 F2). Outside their owners their 0 is always the
unassigned default, never an answer, so they are dropped there; for an owner
they are kept whatever the value, because door 0 and component 0 are real.
The same rule covers the other scalars whose writers the census names
exactly (7f27). `accepted`, `found` and `object_id` stay unmanaged:
`accepted` is an untyped write (`MCPClientBridge.c` `result.accepted =
job.weapon_action.accepted`), and `found` / `object_id` are written from
`MCPBridge.PostJobSuccess` on a path the census attributes broadly. Guessing
those owners would drop a real answer. Such managed fields live in
OWNED_SCALAR_FIELDS.

The vehicle scalars are the same case (fb-20260823-130809-a412): `vehicle_control`
answered `seated=0, gear=0, is_owner=0` while the car it drove was in gear 2 and
owned, because it fills only `engine_on_server`. Each vehicle scalar is kept for
the commands whose dispatch writes it and dropped from every other result.
tests/test_owned_scalar_census.py reads both bridges and fails when a command
writes an owned field without being one of its owners, or is listed without
writing it.

`pos_delta` is declared in MCPResult and assigned by no command, so it is always
the unassigned 0.0 (fb-20260823-141958-dde3) and is dropped from every result:
NEVER_FILLED_SCALAR_FIELDS.

This is an observable contract change for a published server: see the changelog.
"""
from __future__ import annotations

from typing import Any


# The `ref` members of MCPResult, in declaration order (MCPMessages.c MCPResult).
# Scalars (y, phase, classname, source, ...) are never pruned — 0/"" is real data —
# except the owned scalars of OWNED_SCALAR_FIELDS on a command that does not own
# them and the never-filled scalars of NEVER_FILLED_SCALAR_FIELDS.
PRUNABLE_FIELDS = (
    "state",
    "players",
    "raycast",
    "telemetry",
    "camera",
    "applied",
    "get_in",
    "trace",
    "pos_real",
    "normal",
    "inventory_attach",
    "inspect",
    "object_health",
    "entities",
    "ui",
    "ui_request",
    # action_use and action_hold fill it on a deploy's hologram_colliding (204e).
    "hologram",
    # action_use and action_hold fill it on a world target's target_not_found (b951).
    "target_search",
    "dialog",
    "weapon_state",
    # Nested probe (ficha 4f50) lives inside this object. prune does not
    # recurse, so the nested object stays with or without fields.
    "input_describe",
    "building_doors",
    "weapon_action",
    "timeline",
    "vehicle_door",
    # world_spawn fills it only when the command carried lifetime_s.
    "lifetime",
    # input_trigger fills it, also on its refusals (e1ae part 2).
    "input_trigger",
    # world_time_get fills it with the World.GetDate read.
    "world_time",
    # ui_click fills it in mode="complete" only: direct mode leaves it unset.
    "click_sequence",
    # player_kill fills it when death was attempted (f4de).
    "player_kill",
    # players_kinematics fills it with the trace header and paged wire rows.
    "players_kinematics",
    # players_los_cone fills it with the header, observer summaries, and wire rows.
    "players_los_cone",
    # loot_los_cone fills it with the header, observer summaries, and wire rows.
    "loot_los_cone",
    # bot_start / bot_stop fill it on success (120f).
    "bot",
    # player_set_stance fills it, also on its refusals once the body is known.
    "player_set_stance",
    # player_heal fills it with the vitals before and after the heal (bef7).
    "player_heal",
    # player_godmode fills it with the state before and after the switch (3136).
    "player_godmode",
    # player_move fills it, also on its refusals once the phase is known (c1cb).
    "player_move",
    # player_trace fills it with the trace header and its paged samples (4ae5).
    "player_trace",
    # vehicle_telemetry fills it with the read transport's GetDirection.
    # Omitted when no transport is read (c32c, 035a).
    "direction",
    # action_cursor fills it with the HUD snapshot (86a3).
    "action_cursor",
    # player_look_at fills it with the measured convergence report (86a3).
    "look_at",
    # action_cursor_ids fills it with registry ids for the captured pairs.
    "cursor_ids",
    # loadout_get and loadout_apply fill it with the read and the outcomes
    # (fb99, 220f); never on their refusals.
    "loadout",
    # inventory_move fills it with the server-read location, also on timeout.
    "inventory_move",
    # server_perf fills it with the entity counts (2427).
    "counts",
    # nav_path_query fills these on success (0131).
    "points",
    "from_snapped",
    "to_snapped",
    # players_visibility fills it, empty when no player is connected (33c5).
    "players_visibility",
    # world_spawn_batch fills it once, after its last item (7f5d).
    "world_spawn_batch",
    # scene_entities fills it with the rows of one scene (165a).
    "scene_entities",
    # scene_clear fills it with its counts (5a21).
    "scene_clear",
    # camera_path_play fills it with the path's state (d026).
    "camera_path",
    # hud_set and gameplay_state fill it with the HUD flags they read (f427).
    "hud",
    "gameplay",
    "chat_read",
    # ui_pause fills it with menu_id_before and menu_id_after, also on pause_not_opened (726c).
    "ui_pause",
    # ui_menu_set fills it with the menu read-back, also on its errors (d4b4).
    "ui_menu",
    # ui_map_set fills it with the MapWidget read-back, also on its errors (d4b4).
    "ui_map",
    # lease_close / lease_close_client fill it with the close census (§2.16).
    "lease_close",
    # dev_free_camera_set fills it with active_before and active_after, also on
    # dev_free_camera_not_switched (beb3).
    "dev_free_camera",
)

# (command, field) pairs where an EMPTY container is the real answer.
SEMANTIC_EMPTY_FIELDS = frozenset(
    {
        # Verified in-game 2026-07-29: empty array is success, not absence.
        ("query_all_players", "players"),
        # ui_dialog answers inside `dialog`; an empty object there is a bridge
        # defect the caller must see, not noise to hide.
        ("ui_dialog", "dialog"),
        # entities_query publishes "Absent entities travel as []" (server.py)
        # and its consumer indexes result["entities"]: the empty list is the
        # answer, not noise. Ficha 59d9 (2026-09-04): the key vanished on
        # every empty query and the description described what never came.
        ("entities_query", "entities"),
        # 33c5: no player connected is ok with an empty list, the answer itself.
        ("players_visibility", "players_visibility"),
        # scene_entities answers [] for a scene nothing was registered under
        # (165a): an unknown scene is ok with an empty list, not a missing key.
        ("scene_entities", "scene_entities"),
    }
)

# Scalar field -> the bridge commands whose dispatch writes it. The key is dropped
# from every other command's result and kept, even at 0, for its owners. An owner
# is the command name call_bridge sends: action_use with door_index goes out as
# action_use_door, and action_use with component_index plus cursor_pos goes out
# as action_use_component (server.py action_use). That name reaches this module.
# The sets come from the assignments in MCPBridge.c and MCPClientBridge.c; a
# field whose owners could not be established exactly is left out, because
# dropping a real answer is worse than a stale 0. Left out on purpose (7f27):
# accepted (untyped write), found and object_id (PostJobSuccess, broadly
# attributed).
OWNED_SCALAR_FIELDS: dict[str, frozenset[str]] = {
    "door_index": frozenset({"action_use_door", "action_hold"}),
    "component_index": frozenset({
        "action_use_door",
        "action_use_component",
        "action_hold",
    }),
    "clicked": frozenset({"ui_click"}),
    "handler": frozenset({"ui_click"}),
    "user_id": frozenset({"ui_click"}),
    "delivered": frozenset({"key_press"}),
    "dik": frozenset({"key_press"}),
    "requested": frozenset({"player_respawn", "player_respawn_survivor"}),
    "action": frozenset({
        "action_use",
        "action_use_door",
        "action_use_target",
        "action_use_component",
        "action_hold",
    }),
    "target": frozenset({
        "action_use",
        "action_use_door",
        "action_use_target",
        "action_use_component",
        "action_hold",
    }),
    "distance": frozenset({
        "action_use",
        "action_use_door",
        "action_use_target",
        "action_use_component",
        "action_hold",
    }),
    "started": frozenset({
        "action_use",
        "action_use_door",
        "action_use_target",
        "action_use_component",
        "action_hold",
    }),
    "confirmed": frozenset({"hands_attach", "hands_take", "inventory_move", "weapon_state"}),
    "sent": frozenset({"exec_enforce", "notify_players"}),
    # loadout_clear answers how many objects it deleted (220f), and the uid of
    # the player it acted on, "" for a survivor by object_id (#261 review Y11).
    "deleted": frozenset({"object_delete", "loadout_clear"}),
    "uid": frozenset({"loadout_clear"}),
    "y": frozenset({"surface_query"}),
    "phase": frozenset({"object_anim"}),
    "source": frozenset({"object_anim"}),
    "deferred": frozenset({"inventory_give"}),
    # inventory_give reads it back from the item it created (71c9).
    "weapon_without_fsm": frozenset({"inventory_give"}),
    "count_total": frozenset({"entities_query"}),
    # weapon_load (#547): whether this call attached the magazine, and whether
    # the current muzzle holds a round once it ran. Both false are answers on
    # weapon_load (nothing attached, nothing chambered) and the flat default
    # everywhere else.
    "magazine_created": frozenset({"weapon_load"}),
    "chambered": frozenset({"weapon_load"}),
    # vehicle_enter answers from its seat job (PostSeatSuccess), vehicle_get_in_client
    # from its vehicle_get_in job (MCP_PostJobSuccess).
    "seated": frozenset({"vehicle_enter", "vehicle_get_in_client", "vehicle_telemetry"}),
    "seat": frozenset({"vehicle_enter", "vehicle_get_in_client", "vehicle_telemetry"}),
    "vehicle_fixture_ready": frozenset({"vehicle_prepare_fixture", "vehicle_get_in_client"}),
    "engine_on_server": frozenset({"engine_set", "vehicle_control", "vehicle_telemetry"}),
    "speedo_max": frozenset({"vehicle_telemetry"}),
    "gear": frozenset({"vehicle_telemetry"}),
    "lights_on_client": frozenset({"vehicle_telemetry"}),
    "net_strategy": frozenset({"vehicle_get_in_client", "vehicle_telemetry"}),
    "is_owner": frozenset({"vehicle_get_in_client", "vehicle_telemetry"}),
    "is_authority_owner": frozenset({"vehicle_get_in_client", "vehicle_telemetry"}),
    "owner_identity": frozenset({"vehicle_get_in_client", "vehicle_telemetry"}),
    "net_id_low": frozenset({"vehicle_get_in_client", "vehicle_telemetry"}),
    "net_id_high": frozenset({"vehicle_get_in_client", "vehicle_telemetry"}),
    # action_hold observation. The flat MCPResult sends the defaults on every
    # verb; only the hold commands write them, and 0 / false are answers.
    # loadout_clear writes cleanup_complete too: whether what it deleted was
    # all gone at its job's last check (220f).
    "hold_protocol": frozenset({"action_hold", "action_hold_cancel"}),
    "hold_id": frozenset({"action_hold", "action_hold_cancel"}),
    "end_state": frozenset({"action_hold"}),
    # actor_emote writes it too: the check that refused a new emote (36fa).
    "reason": frozenset({"action_hold", "actor_emote"}),
    "action_state": frozenset({"action_hold"}),
    "action_state_known": frozenset({"action_hold"}),
    "duration_s": frozenset({"action_hold"}),
    "completed_cycles": frozenset({"action_hold"}),
    "cycles_scope": frozenset({"action_hold"}),
    "placed_known": frozenset({"action_hold"}),
    "already_placed": frozenset({"action_hold"}),
    "flag_restored": frozenset({"action_hold"}),
    "cleanup_complete": frozenset({"action_hold", "action_hold_cancel", "loadout_clear"}),
    # survivor_drive_release answers whether the id named the live drive (c801).
    "matched": frozenset({"action_hold_cancel", "camera_path_release", "survivor_drive_release"}),
    # player_view_set read-back (854c), also on view_not_applied.
    "person_view": frozenset({"player_view_set"}),
    "camera_class": frozenset({"player_view_set"}),
    # server_perf and client_perf answers from their jobs. With
    # insufficient_samples the two rates are the unassigned 0 and the tool
    # drops them.
    "avg_fps": frozenset({"server_perf", "client_perf"}),
    "min_fps": frozenset({"server_perf", "client_perf"}),
    "insufficient_samples": frozenset({"server_perf", "client_perf"}),
    "length_m": frozenset({"nav_path_query"}),
    # actor_emote's watch (36fa). The tool drops a time its state did not reach.
    "emote_state": frozenset({"actor_emote", "ai_emote"}),
    "started_after_s": frozenset({"actor_emote", "ai_emote"}),
    "finished_after_s": frozenset({"actor_emote", "ai_emote"}),
    "emote_pending": frozenset({"ai_emote"}),
    # The local player's stance on that refusal (36fa).
    "stance": frozenset({"actor_emote"}),
    # Whether the local player is placing once action_use ran (204e).
    # action_hold shares DispatchActionUse, so the census names it too; its
    # tool builds its own reply, which leaves placing out.
    "placing": frozenset({
        "action_use",
        "action_use_door",
        "action_use_target",
        "action_use_component",
        "action_hold",
    }),
    # 550: query_all_players answers the server's own clock and this session's
    # id in the same result as the presence census. The flat MCPResult sends
    # the unassigned default on every other verb, so they are dropped there.
    "server_time_ms": frozenset({"query_all_players"}),
    "server_id": frozenset({"query_all_players"}),
}

# Scalars MCPResult declares and no command assigns (dde3). Every result carries
# the unassigned default, which is never an answer, so the key is always dropped.
# A command that starts writing one moves it to OWNED_SCALAR_FIELDS.
NEVER_FILLED_SCALAR_FIELDS = frozenset({"pos_delta"})


def _is_empty_container(value: Any) -> bool:
    # `null` for a ref member means the same as {} / []: the verb never filled it.
    # The bridge does not emit null for a filled ref (players null arrives as []).
    if value is None:
        return True
    return (isinstance(value, (list, dict))) and not value


def _owned_by_another_command(command: str, key: str) -> bool:
    owners = OWNED_SCALAR_FIELDS.get(key)
    return owners is not None and command not in owners


# Generic Transport members of MCPTelemetry. The bridge fills them for every
# Transport and leaves the marker false (and the members at defaults) otherwise.
# `transport` itself is only that marker and never a published field.
_TELEMETRY_TRANSPORT_FIELDS = (
    "agl",
    "angular_velocity",
    "persistent_id",
    "zones",
    "crew_size",
    "crew",
)


def _telemetry_container_blank(value: Any) -> bool:
    return value is None or value == [] or value == {}


def _prune_telemetry_block(telemetry: dict[str, Any]) -> dict[str, Any]:
    """Copy of one MCPTelemetry with the transport marker and empty mod lists applied.

    The marker is always dropped. Unless it was true (1 or True), the generic
    Transport fields are dropped too. A persistent_id of four zeros is null.
    ``mod`` and ``mod_errors`` are dropped when both are empty or absent.
    """
    block = dict(telemetry)
    marker = block.pop("transport", None)
    if marker not in (1, True):
        for key in _TELEMETRY_TRANSPORT_FIELDS:
            block.pop(key, None)
    elif block.get("persistent_id") == [0, 0, 0, 0]:
        block["persistent_id"] = None
    if _telemetry_container_blank(block.get("mod")) and _telemetry_container_blank(block.get("mod_errors")):
        block.pop("mod", None)
        block.pop("mod_errors", None)
    return block


def prune_unfilled_fields(command: str, result: dict[str, Any]) -> dict[str, Any]:
    """Return `result` without the reference fields this verb never filled.

    Non-empty values, scalars and unknown keys are returned untouched, so a verb
    gaining a field later needs no change here. The exceptions are an owned
    scalar (OWNED_SCALAR_FIELDS), which only its owning commands keep, and a
    never-filled scalar (NEVER_FILLED_SCALAR_FIELDS), which no command keeps.
    """
    if not isinstance(result, dict):
        return result
    pruned = {
        key: value
        for key, value in result.items()
        if not (
            key in PRUNABLE_FIELDS
            and _is_empty_container(value)
            and (command, key) not in SEMANTIC_EMPTY_FIELDS
        )
        and not _owned_by_another_command(command, key)
        and key not in NEVER_FILLED_SCALAR_FIELDS
    }
    telemetry = pruned.get("telemetry")
    if isinstance(telemetry, dict):
        pruned["telemetry"] = _prune_telemetry_block(telemetry)
    return pruned
