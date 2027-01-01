"""Bridge readiness: the ready/reason verdict, the arg-contract hash, the command census.

compute_bridge_ready and the helpers that build bridge_status's ready envelope,
compare a peer's announced commands with the registered tools, and name the
game_not_ready reason. Moved out of server.py unchanged (backlog 71fc);
server.py imports every name back, so dayz_mcp.server.<name> is the same object.
"""

from __future__ import annotations

import re
from typing import Any

from dayz_mcp.agent_loop import next_step
from dayz_mcp.peer_liveness import (
    PEER_STALE_S,
    client_peer_probeable as _client_peer_probeable,
    peer_is_live as _peer_is_live,
)
from dayz_mcp.session_coordination import READ_ONLY_COMMANDS
from dayz_mcp.tool_catalog import _next_public_call


# Published ready.reason set. The bridge_status description derives its list
# from this set plus _FENCE_BLOCK_READY.values() at build time and declares it
# OPEN: consumers validate by shape, never against a copied whitelist.
# *_legacy_blocked / version_mismatch only after that peer has polled at least
# once (last_poll_age_s is not None).
READY_REASONS = frozenset({
    "ready",
    "no_run",
    "server_poll_stale",
    "client_not_polling",
    "client_legacy_blocked",
    "version_mismatch",
    "arg_contract_mismatch",
    "capabilities_unknown",
    "binding_ambiguous",
    "unbound_after_restart",
    "binding_not_ready",
    "binding_retired",
    "instance_unknown",
    "instance_unattributed",
    "instance_role_mismatch",
    "instance_malformed",
    "instance_peer_collision",
    "legacy_unbound",
    "creation_time_unreadable",
    "bridge_disabled",
    "server_remote",
    "server_process_stuck",
    "server_process_gone",
    "client_process_stuck",
    "client_process_gone",
})
# ready.reason values that name the peer's own process.  They only take the
# place of binding_not_ready, server_poll_stale, client_not_polling and no_run.
PROCESS_READY_REASONS = frozenset({
    "server_process_stuck",
    "server_process_gone",
    "client_process_stuck",
    "client_process_gone",
})
_PROCESS_STATE_REASON_TAIL = {"stuck": "process_stuck", "gone": "process_gone"}
# Public tools named when ready is false. Never lifecycle_status.
# OK payloads do not get next_step here.
_READY_NEXT_TOOLS: dict[str, str] = {
    "no_run": "dayz_test_run",
    "bridge_disabled": "dayz_test_stop",
    "server_remote": "bridge_status",
    "binding_not_ready": "bridge_status",
    "server_poll_stale": "bridge_status",
    "client_not_polling": "bridge_status",
    "binding_retired": "session_status",
    "unbound_after_restart": "dayz_test_run",
    "legacy_unbound": "dayz_test_run",
    "instance_unknown": "dayz_test_run",
    "instance_malformed": "dayz_test_run",
    "instance_role_mismatch": "session_status",
    "instance_peer_collision": "session_status",
    "instance_unattributed": "bridge_status",
    "creation_time_unreadable": "bridge_status",
    "binding_ambiguous": "session_status",
    "version_mismatch": "bridge_status",
    "arg_contract_mismatch": "bridge_status",
    "capabilities_unknown": "bridge_status",
    "client_legacy_blocked": "dayz_test_run",
    "server_process_stuck": "dayz_test_stop",
    "server_process_gone": "dayz_test_stop",
    "client_process_stuck": "dayz_test_stop",
    "client_process_gone": "dayz_test_stop",
}


_FENCE_BLOCK_READY = {
    "AMBIGUOUS": "binding_ambiguous",
    "STARTING": "binding_not_ready",
    "RETIRED": "binding_retired",
    "binding_retired": "binding_retired",
    "instance_unknown": "instance_unknown",
    "unbound_after_restart": "unbound_after_restart",
    "instance_unattributed": "instance_unattributed",
    "instance_role_mismatch": "instance_role_mismatch",
    "instance_malformed": "instance_malformed",
    "instance_peer_collision": "instance_peer_collision",
    "creation_time_unreadable": "creation_time_unreadable",
}


async def _runtime_client_peer_probeable(runtime: Any) -> bool:
    try:
        status = await runtime.bridge_status_payload()
    except Exception:
        return False
    return _client_peer_probeable(status)


def _finite_poll_age(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _server_caps_not_ready(server: dict[str, Any]) -> str | None:
    """The census check of a live server peer: None, or the not-ready reason.

    0878: name-only census can green-wash a stale PBO that rejects current
    tool args (vehicle_prepare_fixture mode/radius). Server ready requires an
    accredited caps census AND a matching ach. Capability comparison (B1)
    must run before this so published status sees mismatch/unknown, not raw
    announced. Raw announced (no comparison yet) still checks ach directly.
    Unknown / missing / malformed caps: ready=false (B2).
    """
    s_caps = server.get("capabilities") if isinstance(server.get("capabilities"), dict) else {}
    caps_state = s_caps.get("state")
    if caps_state == "match":
        return None
    if caps_state == "announced":
        ach = s_caps.get("announced_arg_contract_hash")
        if (
            not isinstance(ach, str)
            or ach == ""
            or ach != EXPECTED_SERVER_ARG_CONTRACT_HASH
        ):
            return "arg_contract_mismatch"
        return None
    if caps_state == "mismatch":
        # Fail-closed on arg-contract hash independently of the primary
        # compare reason. Census disagreement used to hide absent/wrong ach
        # (B2 residual): missing census cmd + bad/absent ach must not
        # green-wash ready=true. Matching ach + census-only mismatch keeps
        # historical ready behavior.
        if s_caps.get("reason") == "arg_contract_mismatch":
            return "arg_contract_mismatch"
        ach = s_caps.get("announced_arg_contract_hash")
        if (
            not isinstance(ach, str)
            or ach == ""
            or ach != EXPECTED_SERVER_ARG_CONTRACT_HASH
        ):
            return "arg_contract_mismatch"
        # Name-census disagreement with matching ach: historical ready.
        return None
    return "capabilities_unknown"


_READY_WITH_PROCESS_FALLBACKS = frozenset({
    "binding_not_ready",
    "server_poll_stale",
    "client_not_polling",
    "no_run",
})


def _peer_process_reason(status: Any, peer: str) -> str | None:
    """The ready reason the peer's own process gives (stuck or gone), or None.

    A ``dialog`` is a window without a terminal marker: it changes nothing.
    """
    if not isinstance(status, dict):
        return None
    block = status.get(f"{peer}_peer")
    if not isinstance(block, dict):
        return None
    process = block.get("process")
    if not isinstance(process, dict):
        return None
    state = process.get("state")
    tail = _PROCESS_STATE_REASON_TAIL.get(state) if isinstance(state, str) else None
    return f"{peer}_{tail}" if tail else None


def _reason_with_process(status: Any, peer: str, fallback: str) -> str:
    """fallback, or the process reason when the fallback may be replaced."""
    if fallback in _READY_WITH_PROCESS_FALLBACKS:
        process_reason = _peer_process_reason(status, peer)
        if process_reason is not None:
            return process_reason
    return fallback


def _not_ready_with_process(status: Any, peer: str, fallback: str) -> dict[str, Any]:
    return {"ready": False, "reason": _reason_with_process(status, peer, fallback)}


def _process_error_detail(status: object, reason: str) -> str:
    """Window text and hint of a process reason, or '' when there are none."""
    if reason not in PROCESS_READY_REASONS:
        return ""
    peer = reason.split("_", 1)[0]
    block = status.get(f"{peer}_peer") if isinstance(status, dict) else None
    process = block.get("process") if isinstance(block, dict) else None
    if not isinstance(process, dict):
        return ""
    if _peer_process_reason(status, peer) != reason:
        return ""
    title = process.get("title")
    text = process.get("text")
    hint = process.get("hint")
    detail = ""
    if isinstance(title, str) and title.strip():
        detail = title.strip()
    if isinstance(text, str) and text.strip():
        detail = f"{detail}: {text.strip()}" if detail else text.strip()
    if isinstance(hint, str) and hint.strip():
        detail = f"{detail}; {hint.strip()}" if detail else hint.strip()
    return detail


def game_not_ready_error(status: object, reason: str) -> str:
    """``game_not_ready:reason=<reason>``, with the window text and hint when
    the reason names a peer's stuck or gone process."""
    base = f"game_not_ready:reason={reason}"
    detail = _process_error_detail(status, reason)
    return f"{base}: {detail}" if detail else base


def compute_bridge_ready(status: dict[str, Any]) -> dict[str, Any]:
    """Return {ready, reason} for a bridge_status snapshot. Additive field.

    Version reasons are used only when that peer has polled at least once.
    Server liveness is checked before client liveness.

    A BOUND peer with no accredited poll this generation is binding_not_ready,
    not server_poll_stale: leftover last_poll_age_s from a dead pre-launch
    peer must not look like a failed live server (fb-20260917-100411-5edf).

    With remote_server the server of the run is on another machine, so only
    the client's checks run, in the same order and with the same reasons.
    """
    if status.get("no_bridge") is True:
        return {"ready": False, "reason": "bridge_disabled"}
    if status.get("remote_server") is True:
        return _remote_server_client_ready(status)
    server = status.get("server_peer") if isinstance(status.get("server_peer"), dict) else {}
    client = status.get("client_peer") if isinstance(status.get("client_peer"), dict) else {}
    s_age = server.get("last_poll_age_s")
    c_age = client.get("last_poll_age_s")
    s_live = _peer_is_live(server)
    c_live = _peer_is_live(client)
    s_state = server.get("version_state")
    c_state = client.get("version_state")
    s_bind = server.get("binding_state")
    c_bind = client.get("binding_state")
    s_block = _FENCE_BLOCK_READY.get(s_bind)
    c_block = _FENCE_BLOCK_READY.get(c_bind)
    block = s_block or c_block
    if block:
        if block == "binding_not_ready":
            # A starting peer hides nothing: the same rule as the BOUND peer
            # with no poll below, the server's process first, then the client's.
            reason = _reason_with_process(status, "server", "binding_not_ready")
            # A client binding with a block reason of its own names nothing.
            if reason == "binding_not_ready" and c_block in (None, "binding_not_ready"):
                reason = _reason_with_process(status, "client", "binding_not_ready")
            return {"ready": False, "reason": reason}
        return _not_ready_with_process(
            status, "server" if s_block else "client", block
        )
    if s_bind == "LEGACY_UNBOUND" and s_age is not None:
        return {"ready": False, "reason": "legacy_unbound"}
    if c_bind == "LEGACY_UNBOUND" and c_age is not None:
        return {"ready": False, "reason": "legacy_unbound"}
    if s_live:
        caps_reason = _server_caps_not_ready(server)
        if caps_reason is not None:
            return {"ready": False, "reason": caps_reason}
    if s_live and c_live and s_state == "ok" and c_state == "ok":
        return {"ready": True, "reason": "ready"}
    s_bound_age = server.get("bound_last_poll_age_s")
    c_bound_age = client.get("bound_last_poll_age_s")
    if (s_bind == "BOUND" and not _finite_poll_age(s_bound_age)) or (
        c_bind == "BOUND" and not _finite_poll_age(c_bound_age)
    ):
        # A server that polled before and then died or got stuck is named
        # before the client's first poll; a healthy one still lets the
        # client's own stuck or gone process be named.
        reason = _reason_with_process(status, "server", "binding_not_ready")
        if reason == "binding_not_ready":
            reason = _reason_with_process(status, "client", "binding_not_ready")
        return {"ready": False, "reason": reason}
    if s_age is None and c_age is None:
        # A peer nobody has polled since a daemon restart may still name its
        # stuck or gone process: that run exists.
        reason = _reason_with_process(status, "server", "no_run")
        if reason == "no_run":
            reason = _reason_with_process(status, "client", "no_run")
        return {"ready": False, "reason": reason}
    if not s_live:
        return _not_ready_with_process(status, "server", "server_poll_stale")
    if not c_live:
        return _not_ready_with_process(status, "client", "client_not_polling")
    if c_age is not None and c_state == "legacy_blocked":
        return {"ready": False, "reason": "client_legacy_blocked"}
    if (
        (s_age is not None and s_state in {"version_mismatch", "legacy_blocked"})
        or (c_age is not None and c_state == "version_mismatch")
    ):
        return {"ready": False, "reason": "version_mismatch"}
    if s_state != "ok" or c_state != "ok":
        return {"ready": False, "reason": "version_mismatch"}
    return {"ready": False, "reason": "no_run"}


_BRIDGE_WORLD_READ_COMMANDS = READ_ONLY_COMMANDS - {"logs_since"}


def _remote_server_client_ready(status: dict[str, Any]) -> dict[str, Any]:
    """compute_bridge_ready without the server checks: the client alone.

    No server of this run polls here, so the ages and states of the server
    peer are not read. Never no_run or server_poll_stale: a client that has
    not polled yet is binding_not_ready or client_not_polling.
    """
    raw_client = status.get("client_peer")
    client: dict[str, Any] = raw_client if isinstance(raw_client, dict) else {}
    c_age = client.get("last_poll_age_s")
    c_live = _peer_is_live(client)
    c_state = client.get("version_state")
    c_bind = client.get("binding_state")
    c_block = _FENCE_BLOCK_READY.get(c_bind)
    if c_block:
        return _not_ready_with_process(status, "client", c_block)
    if c_bind == "LEGACY_UNBOUND" and c_age is not None:
        return {"ready": False, "reason": "legacy_unbound"}
    if c_live and c_state == "ok":
        return {"ready": True, "reason": "ready"}
    if c_bind == "BOUND" and not _finite_poll_age(client.get("bound_last_poll_age_s")):
        return _not_ready_with_process(status, "client", "binding_not_ready")
    if not c_live:
        return _not_ready_with_process(status, "client", "client_not_polling")
    if c_age is not None and c_state == "legacy_blocked":
        return {"ready": False, "reason": "client_legacy_blocked"}
    return {"ready": False, "reason": "version_mismatch"}


def _server_read_ready(status: dict[str, Any]) -> dict[str, Any]:
    """compute_bridge_ready for a read the server peer answers alone (inbox 33c5).

    The server's checks in the same order, and none of the client's: with no
    client (a server-only run, or no player joined yet) a server read still
    runs. The client's poll age only names no_run, as there, when neither peer
    has polled.
    """
    if status.get("no_bridge") is True:
        return {"ready": False, "reason": "bridge_disabled"}
    if status.get("remote_server") is True:
        return {"ready": False, "reason": "server_remote"}
    server = status.get("server_peer") if isinstance(status.get("server_peer"), dict) else {}
    client = status.get("client_peer") if isinstance(status.get("client_peer"), dict) else {}
    s_age = server.get("last_poll_age_s")
    s_live = _peer_is_live(server)
    s_bind = server.get("binding_state")
    s_block = _FENCE_BLOCK_READY.get(s_bind)
    if s_block:
        return _not_ready_with_process(status, "server", s_block)
    if s_bind == "LEGACY_UNBOUND" and s_age is not None:
        return {"ready": False, "reason": "legacy_unbound"}
    if s_live:
        caps_reason = _server_caps_not_ready(server)
        if caps_reason is not None:
            return {"ready": False, "reason": caps_reason}
        if server.get("version_state") == "ok":
            return {"ready": True, "reason": "ready"}
    if s_bind == "BOUND" and not _finite_poll_age(server.get("bound_last_poll_age_s")):
        return _not_ready_with_process(status, "server", "binding_not_ready")
    if s_age is None and client.get("last_poll_age_s") is None:
        # A server read names the server's own process, never the client's.
        return _not_ready_with_process(status, "server", "no_run")
    if not s_live:
        return _not_ready_with_process(status, "server", "server_poll_stale")
    return {"ready": False, "reason": "version_mismatch"}


def _world_read_not_ready(
    runtime: Any, cmd: str, status: dict[str, Any], *, peer: str
) -> dict[str, Any] | None:
    """Return the short fail-fast envelope for bridge world reads, or None.

    A read sent to the server peer needs only that peer; one sent to the
    client needs both, as compute_bridge_ready says.
    """
    if cmd not in _BRIDGE_WORLD_READ_COMMANDS:
        return None
    verdict = (
        _server_read_ready(status) if peer == "server" else compute_bridge_ready(status)
    )
    if verdict["ready"]:
        return None
    reason = str(verdict["reason"])
    return {
        "ok": False,
        "error": game_not_ready_error(status, reason),
        "code": "not_ready",
        "reason": reason,
        "next_step": _next_public_call(runtime, "bridge_status"),
    }


def _has_ready_snapshot_shape(status: object) -> bool:
    """True when a client-fetched status has both readiness inputs."""
    if not isinstance(status, dict):
        return False
    for key in ("server_peer", "client_peer"):
        peer = status.get(key)
        if not isinstance(peer, dict):
            return False
        if "last_poll_age_s" not in peer or "version_state" not in peer:
            return False
    return True


# Arg-contract fingerprint (fb-20260924-235528-0878). Command-name census alone
# cannot see a PBO that still lists vehicle_prepare_fixture but rejects the
# tool's mode=/radius= shape. Both sides ship the same 16-hex SHA-256 prefix of
# the canonical form below; the PBO announces it as poll `ach=` and
# `_compare_bridge_capabilities` fails closed on absent/wrong values for the
# server peer. Client peer has no ach gate yet.
SERVER_ARG_CONTRACT: dict[str, tuple[str, ...]] = {
    "bot_start": ("action", "bot_ttl_s", "object_id"),
    "bot_stop": ("object_id",),
    "hands_attach": ("object_id", "slot", "uid"),
    # inventory_give joins for ammo (3b83): an older bridge reads the command
    # without ammo and creates an empty magazine; only this hash tells it
    # from this one.
    "inventory_give": ("ammo", "ammo_set", "classname", "dest", "uid"),
    # input_override_server (fb-20261225-120009-4a2a): the server half of
    # input_trigger(kind="input"), with uid.
    "input_override_server": ("hold_ttl_s", "input_names", "input_values", "trigger_edge", "uid"),
    "loadout_apply": ("loadout_items", "object_id", "uid"),
    "loadout_clear": ("object_id", "uid"),
    "loadout_get": ("object_id", "uid"),
    "loot_los_cone": ("half_yaw_deg", "radius", "uids"),
    "nav_path_query": ("from", "snap_radius", "to"),
    "object_resolve": ("pos", "radius", "type"),
    "object_set_health": ("health01", "object_id", "pos", "slot", "type", "zone"),
    "player_kill": ("uid",),
    "players_kinematics": (
        "cursor",
        "limit",
        "max_samples",
        "mode",
        "sample_hz",
        "trace_id",
        "uids",
    ),
    "players_los_cone": ("half_yaw_deg", "radius", "uids"),
    "players_visibility": ("pos", "radius"),
    "scene_clear": ("scene_id",),
    "scene_entities": ("scene_id",),
    # scene_raycast joins for uid (#519): an older bridge reads ignore="player"
    # without uid and excludes the first player it finds (or accepts a uid that
    # is not connected), and only this hash tells that bridge from this one.
    "scene_raycast": ("from", "ignore", "intersect", "method", "radius", "to", "uid"),
    "server_perf": ("window_s",),
    "survivor_drive": ("heading", "heading_set", "mode", "object_id", "speed", "speed_set"),
    "survivor_drive_release": ("command_id", "object_id"),
    # vehicle_enter takes uid (091a): an older bridge ignores it and seats the
    # first human, and only this hash tells that bridge from this one.
    "vehicle_enter": ("pos", "uid"),
    "vehicle_prepare_fixture": ("mode", "pos", "radius", "type"),
    # world_spawn joins for scene_id (165a): only this hash tells an older
    # bridge, which would leave the object out of the scene, from this one.
    "world_spawn": (
        "flags",
        "lifetime_s",
        "lifetime_s_set",
        "pos",
        "rotation",
        "scene_id",
        "type",
    ),
    "world_spawn_batch": ("items", "scene_id"),
}


def server_arg_contract_canonical() -> str:
    """Stable, newline-joined `cmd=k1,k2` lines (keys sorted, cmds sorted)."""

    return "\n".join(
        f"{cmd}={','.join(keys)}"
        for cmd, keys in sorted(SERVER_ARG_CONTRACT.items())
    )


def server_arg_contract_hash() -> str:
    """First 16 hex chars of sha256(canonical). Must match MCPBridge.c."""

    import hashlib

    return hashlib.sha256(server_arg_contract_canonical().encode("utf-8")).hexdigest()[:16]


EXPECTED_SERVER_ARG_CONTRACT_HASH = server_arg_contract_hash()


# Expansion AI adapter contract (expansion-ai-adapter plan 2.2): a separate
# contract so the adapter never changes SERVER_ARG_CONTRACT or ach=. The
# adapter announces its hash as poll xai=. Keys are the full arg sets spawn,
# order, state and release will use, fixed here so later PRs do not change
# the hash. Inherited keys keep their base types (pos, object_id, speed,
# speed_set, scene_id in MCPMessages.c MCPArgs).
EXPANSION_AI_ARG_CONTRACT: dict[str, tuple[str, ...]] = {
    "ai_emote": ("emote", "object_id", "wait_s"),
    "ai_group_order": ("behaviour", "formation", "group_id", "speed", "speed_set", "waypoints"),
    "ai_group_release": ("spawn_token",),
    "ai_group_spawn": (
        "behaviour",
        "count",
        "faction",
        "formation",
        "loadout",
        "pos",
        "scene_id",
        "spawn_token",
        "waypoints",
    ),
    "ai_group_state": ("group_id", "scene_id"),
}

# Adapter verbs are optional in the census: a run without Expansion stays
# match when they are not announced (plan 2.2).
EXPANSION_AI_COMMANDS = frozenset(EXPANSION_AI_ARG_CONTRACT)
# Public adapter tools registered so far; each adapter PR adds its own, so a
# census without them never makes the comparator demand an unshipped tool.
EXPANSION_AI_TOOLS = frozenset({
    "ai_group_order",
    "ai_group_spawn",
    "ai_group_state",
})


def expansion_ai_arg_contract_canonical() -> str:
    """Stable, newline-joined `cmd=k1,k2` lines (keys sorted, cmds sorted)."""

    return "\n".join(
        f"{cmd}={','.join(keys)}"
        for cmd, keys in sorted(EXPANSION_AI_ARG_CONTRACT.items())
    )


def expansion_ai_arg_contract_hash() -> str:
    """First 16 hex chars of sha256(canonical). Must match MCPExpansionAI.c."""

    import hashlib

    return hashlib.sha256(
        expansion_ai_arg_contract_canonical().encode("utf-8")
    ).hexdigest()[:16]


EXPECTED_EXPANSION_AI_ARG_CONTRACT_HASH = expansion_ai_arg_contract_hash()

# Adapter verb announcement (r1 H3, #321): the adapter does NOT add its verb
# names to caps= (the saturated poll would pass 1024 chars). Its poll carries
# &xai=<16 hex>.<bitmask> instead, one bit per verb in the order below. The
# bit order is part of the adapter contract: append only, never reorder. The
# broker expands the mask to names before storing the census, so admission
# and the capability comparator keep seeing names. Provisional deviation
# from plan 2.2, pending confirmation (docs/expansion-ai-adapter.md).
EXPANSION_AI_VERB_BITS: tuple[str, ...] = (
    "ai_group_release",
    "ai_group_spawn",
    "ai_group_order",
    "ai_group_state",
    "ai_emote",
)
_XAI_ANNOUNCE = re.compile(r"\A([0-9a-f]{16})\.(0|[1-9][0-9]{0,3})\Z")


# Capability census as a bitmask (capsbits): both bridges announce their
# census on every poll as cm=<epoch>.<hex> instead of the name list, so the
# poll URL stays far below the engine limit however many verbs are added.
# This module is the single source of the bit order: bit i is the name at
# index i. Append only from now on: a new verb goes at the end, a retired
# verb keeps its slot (its bit is simply never set again); never reorder,
# never reuse a slot. A non-append change ships as a new epoch while the
# epoch-1 table below stays decodable.
CAPABILITY_MASK_EPOCH = 1
CAPABILITY_MASK_MAX_BITS = 256
SERVER_CAPABILITY_BITS: tuple[str, ...] = (
    "action_cursor_ids",
    "bot_start",
    "bot_stop",
    "entities_query",
    "exec_enforce",
    "hands_attach",
    "hands_take",
    "infected_drive",
    "inventory_attach",
    "inventory_give",
    "inventory_move",
    "lease_close",
    "loadout_apply",
    "loadout_clear",
    "loadout_get",
    "nav_path_query",
    "notify_players",
    "object_anim",
    "object_delete",
    "object_doors",
    "object_inspect",
    "object_resolve",
    "object_set_health",
    "player_godmode",
    "player_heal",
    "player_kill",
    "player_teleport",
    "players_visibility",
    "query_all_players",
    "query_get_in_condition",
    "query_player_state",
    "scene_clear",
    "scene_entities",
    "scene_raycast",
    "server_perf",
    "surface_query",
    "survivor_drive",
    "survivor_drive_release",
    "telemetry_read",
    "vehicle_door",
    "vehicle_enter",
    "vehicle_prepare_fixture",
    "weapon_state",
    "world_spawn",
    "world_spawn_batch",
    "world_time_get",
    "world_time_set",
    "world_weather_set",
    "player_set_stance",
    "players_kinematics",
    "players_los_cone",
    "loot_los_cone",
    # Issue #547: the server-side load and chamber. Appended, never reordered.
    "weapon_load",
    # fb-20261225-120009-4a2a: the server half of input_trigger(kind="input").
    "input_override_server",
)
CLIENT_CAPABILITY_BITS: tuple[str, ...] = (
    "action_cursor",
    "action_hold",
    "action_hold_cancel",
    "action_use",
    "action_use_component",
    "action_use_door",
    "action_use_target",
    "actor_emote",
    "anim_timeline",
    "camera_get",
    "camera_path_play",
    "camera_path_release",
    "camera_set",
    "camera_set_focus",
    "chat_read",
    "dev_free_camera_set",
    "engine_set",
    "gameplay_state",
    "hud_set",
    "input_describe",
    "input_trigger",
    "key_press",
    "lease_close_client",
    "player_look_at",
    "player_look_at_release",
    "player_move",
    "player_respawn",
    "player_trace",
    "player_view_set",
    "restore_gameplay",
    "ui_click",
    "ui_dialog",
    "ui_focus",
    "ui_pause",
    "ui_reload_layout",
    "ui_set_text",
    "ui_tree",
    "vehicle_control",
    "vehicle_get_in_client",
    "vehicle_release",
    "vehicle_telemetry",
    "vehicle_trace",
    "weapon_aim",
    "weapon_fire",
    "weapon_raise",
    "weapon_sights",
    "player_respawn_survivor",
    "ui_menu_set",
    "ui_map_set",
    "input_override",
    "client_perf",
)
CAPABILITY_MASK_TABLES: dict[str, dict[int, tuple[str, ...]]] = {
    "server": {CAPABILITY_MASK_EPOCH: SERVER_CAPABILITY_BITS},
    "client": {CAPABILITY_MASK_EPOCH: CLIENT_CAPABILITY_BITS},
}
_CAPABILITY_MASK = re.compile(r"\A([1-9][0-9]{0,2})\.([0-9a-f]+)\Z")


def encode_capability_mask(peer: str, names) -> str:
    """Encode a census as ``"<epoch>.<hex>"`` for *peer* at the current epoch.

    Raises ValueError on an unknown peer or a name with no bit. The Enforce
    side sends a precomputed constant; this encoder is for tests and docs.
    """

    tables = CAPABILITY_MASK_TABLES.get(peer)
    if tables is None:
        raise ValueError(f"unknown capability-mask peer: {peer!r}")
    table = tables[CAPABILITY_MASK_EPOCH]
    index = {name: bit for bit, name in enumerate(table)}
    bits = 0
    for name in names:
        if name not in index:
            raise ValueError(f"capability name has no bit for {peer}: {name!r}")
        bits |= 1 << index[name]
    return f"{CAPABILITY_MASK_EPOCH}.{bits:x}"


def parse_capability_mask(peer: str, raw: str | None) -> tuple[tuple[str, ...] | None, str]:
    """Decode a ``cm=`` announcement into names plus the reason it is usable.

    Grammar: ``<epoch>.<hex>``, epoch decimal ``[1-9][0-9]{0,2}``, hex
    lowercase canonical (no leading zeros, ``0`` the only zero form), at
    most ``CAPABILITY_MASK_MAX_BITS // 4`` digits. Bits at or beyond the
    table length are ignored (a newer PBO this daemon cannot call anyway).
    """

    match = _CAPABILITY_MASK.match(raw or "")
    if match is None:
        return None, "malformed"
    hex_part = match.group(2)
    if len(hex_part) > CAPABILITY_MASK_MAX_BITS // 4:
        return None, "malformed"
    if len(hex_part) > 1 and hex_part.startswith("0"):
        return None, "malformed"
    epoch = int(match.group(1))
    tables = CAPABILITY_MASK_TABLES.get(peer) or {}
    table = tables.get(epoch)
    if table is None:
        return None, "unknown_epoch"
    bits = int(hex_part, 16)
    names = tuple(
        name for index, name in enumerate(table) if bits & (1 << index)
    )
    if not names:
        return None, "empty"
    return names, "ok"


def parse_xai(raw: str | None) -> tuple[str | None, tuple[str, ...]]:
    """'<hash>.<mask>' -> (hash, verbs); anything else -> (None, ()).

    Known bits always expand, so the verb check of plan 2.2 passes and a
    version skew reads adapter_contract_mismatch, not adapter_not_loaded.
    A bit this broker does not know voids the hash (fail closed).
    """

    match = _XAI_ANNOUNCE.match(raw or "")
    if match is None:
        return None, ()
    bits = int(match.group(2))
    verbs = tuple(
        name for index, name in enumerate(EXPANSION_AI_VERB_BITS) if bits & (1 << index)
    )
    if bits >> len(EXPANSION_AI_VERB_BITS):
        return None, verbs
    return match.group(1), verbs


# peer + command -> the public tool that fronts it, or None when the command is
# deliberately not exposed. Hand written from the two Enforce dispatchers
# (MCPBridge.c SERVER_CAPABILITIES, MCPClientBridge.c CLIENT_POLL_CAPS).
#
# Explicitly NOT derived from app.list_tools(), from loopback's command lists or
# from the PBO. The census exists so it CAN disagree with what the daemon
# registers; a table derived from either side would agree by construction and
# detect nothing. A command the bridge announces and this table does not know is
# reported as unmapped rather than silently accepted -- that is the case a new
# command shipped in the PBO produces, and it should be visible on the first
# poll instead of on the first failed call.
_BRIDGE_COMMAND_TOOLS: dict[str, dict[str, str | None]] = {
    "server": {
        "ai_emote": "actor_emote",
        "ai_group_order": "ai_group_order",
        "ai_group_release": None,  # internal: the broker's abandoned-spawn cleanup
        "ai_group_spawn": "ai_group_spawn",
        "ai_group_state": "ai_group_state",
        "bot_start": "bot",
        "bot_stop": "bot",
        "entities_query": "entities_query",
        "exec_enforce": None,  # not a public tool by decision
        "lease_close": None,  # internal: broker lease close, not a public tool
        "hands_attach": None,  # sent by inventory_move with item_object_id=0
        "hands_take": None,  # no tool sends it since the hands_take tool was removed
        "infected_drive": "npc_drive",
        # Reached through input_trigger(kind="input", authority="server"); the
        # census comparator judges that tool by the client's input_trigger
        # alone, so a server without this command still reads match and only
        # authority="server" is refused (its own gate is
        # _CAPABILITY_ADMISSION_COMMANDS).
        "input_override_server": None,
        "inventory_attach": None,  # sent by inventory_give dest=attachment or cargo
        "inventory_give": "inventory_give",
        "inventory_move": "inventory_move",
        "loadout_apply": "loadout_apply",
        "loadout_clear": None,  # sent by loadout_apply for clear_first
        "loadout_get": "loadout_get",
        "loot_los_cone": "loot_los_cone",
        "nav_path_query": "nav_path_query",
        "notify_players": "notify_players",
        "object_anim": "object_anim",
        "object_delete": "object_delete",
        "object_doors": "object_doors",
        "object_inspect": "object_inspect",
        "object_resolve": "object_resolve",
        "object_set_health": "object_set_health",
        "player_godmode": "player_godmode",
        "player_heal": "player_heal",
        "player_kill": "player_kill",
        "player_set_stance": "player_set_stance",
        "player_teleport": "player_teleport",
        "players_kinematics": "players_kinematics",
        "players_los_cone": "players_los_cone",
        "players_visibility": "players_visibility",
        "query_all_players": "query_all_players",
        "query_get_in_condition": "query_get_in_condition",
        "query_player_state": "query_player_state",
        "scene_clear": None,  # sent by object_delete with scene_id
        "scene_entities": "scene_entities",
        "scene_raycast": "scene_raycast",
        "server_perf": "server_perf",
        "surface_query": "surface_query",
        "survivor_drive": "npc_drive",
        "survivor_drive_release": None,  # internal: the broker's drive cleanup
        "telemetry_read": "telemetry_read",
        "vehicle_door": "vehicle_door",
        "vehicle_enter": "vehicle_enter",
        "vehicle_prepare_fixture": "vehicle_prepare_fixture",
        "weapon_state": "weapon_state",
        "weapon_load": "weapon_load",
        "action_cursor_ids": None,
        "world_spawn": "world_spawn",
        "world_spawn_batch": None,  # sent by world_spawn with items
        "world_time_get": "world_time_get",
        "world_time_set": "world_time_set",
        "world_weather_set": "world_weather_set",
    },
    "client": {
        "action_cursor": "action_cursor",
        "action_hold": None,  # sent by action_use hold=true
        "action_hold_cancel": "",
        "action_use": "action_use",
        "action_use_component": "action_use",
        "action_use_door": "action_use",
        "action_use_target": "action_use",
        "actor_emote": "actor_emote",
        "anim_timeline": "anim_timeline",
        "camera_get": "camera_get",
        "camera_path_play": "camera_path_play",
        "camera_path_release": None,  # sent by camera_path_play mode=release
        "camera_set": "camera_set",
        "camera_set_focus": None,  # sent by camera_set with the focus fields
        "chat_read": "chat_read",
        # Reached through server_perf(peer="client"); the census comparator
        # judges that tool by the server's server_perf alone, so an older
        # client PBO still reads match and only peer="client" is refused via
        # _CLIENT_ANNOUNCED_COMMANDS.
        "client_perf": None,
        "dev_free_camera_set": "dev_free_camera_set",
        "engine_set": "engine_set",
        "gameplay_state": "gameplay_state",
        "hud_set": "hud_set",
        "input_describe": "input_describe",
        "input_trigger": "input_trigger",
        # Reached through input_trigger(kind="input"); the census comparator
        # judges that tool by input_trigger alone, so an addon without this
        # command still reads match and only kind=input is refused (its own
        # gate is _CLIENT_ANNOUNCED_COMMANDS, like player_respawn_survivor).
        "input_override": None,
        "key_press": None,  # no tool sends it since the key_press tool was removed
        "lease_close_client": None,  # internal: broker lease close, not a public tool
        "player_look_at": "player_look_at",
        "player_look_at_release": None,
        "player_move": "player_move",
        "player_respawn": "player_respawn",
        # Reached through player_respawn's survivor_type; the census
        # comparator judges the player_respawn tool by the player_respawn
        # command alone, so a census that lacks player_respawn still reads
        # mismatch, and an older PBO without the variant still reads match;
        # the variant's own gate is _CLIENT_ANNOUNCED_COMMANDS.
        "player_respawn_survivor": None,
        "player_trace": "player_trace",
        "player_view_set": "player_view_set",
        "restore_gameplay": "restore_gameplay",
        "ui_click": "ui_click",
        "ui_dialog": "ui_dialog",
        "ui_focus": "ui_focus",
        "ui_map_set": None,  # sent by ui_menu_set with scale or center
        "ui_menu_set": "ui_menu_set",
        "ui_pause": None,  # sent by ui_menu_set menu=pause
        "ui_reload_layout": "ui_reload_layout",
        "ui_set_text": "ui_set_text",
        "ui_tree": "ui_tree",
        "vehicle_control": "vehicle_control",
        "vehicle_get_in_client": "vehicle_enter",
        "vehicle_release": None,  # sent by vehicle_control release=true
        "vehicle_telemetry": "vehicle_telemetry",
        "vehicle_trace": "vehicle_trace",
        "weapon_aim": "weapon_aim",
        "weapon_fire": "weapon_fire",
        "weapon_raise": "weapon_raise",
        "weapon_sights": "weapon_sights",
    },
}


# peer -> tool -> bridge commands it sends that it also needs announced.
_TOOL_NEEDS_COMMAND: dict[str, dict[str, tuple[str, ...]]] = {
    "server": {
        "bot": ("bot_start", "bot_stop"),
        "inventory_give": ("inventory_attach",),
        "inventory_move": ("hands_attach",),
        "npc_drive": ("infected_drive", "survivor_drive"),
        "object_delete": ("scene_clear",),
        "world_spawn": ("world_spawn_batch",),
    },
    "client": {
        "action_use": ("action_hold",),
        "camera_path_play": ("camera_path_release",),
        "camera_set": ("camera_set_focus",),
        "ui_menu_set": ("ui_map_set", "ui_pause"),
        "vehicle_control": ("vehicle_release",),
    },
}


def _compare_bridge_capabilities(
    peer: str,
    capabilities: object,
    registered_tools: frozenset[str],
    intended_tools: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Cross one peer's announced census against the registered tools.

    Three verdicts and never a fourth: ``match`` when every mapped command has
    its tool and every tool has its command, ``mismatch`` when they disagree --
    naming exactly which commands -- and ``unknown`` when there is no census to
    judge. ``unknown`` is not a mismatch: an absent, malformed or unaccredited
    announcement means we did not look, and saying otherwise would put a red on
    a bridge that may be perfectly fine.
    """

    block = capabilities if isinstance(capabilities, dict) else {}
    mapping = _BRIDGE_COMMAND_TOOLS.get(peer, {})
    expected_tools = {tool for tool in mapping.values() if tool}
    intended_bridge_tools = (
        expected_tools
        if intended_tools is None
        else expected_tools & set(intended_tools)
    )
    registered_bridge_tools = sorted(intended_bridge_tools & registered_tools)
    announced = block.get("announced_commands")
    if block.get("state") != "announced" or not isinstance(announced, list):
        return {
            "state": "unknown",
            "reason": str(block.get("reason") or "absent"),
            "announced_commands": [],
            "registered_bridge_tools": registered_bridge_tools,
            "announced_without_registered_tool": [],
            "registered_without_announced_command": [],
            "unmapped_announced_commands": [],
            "expected_arg_contract_hash": (
                EXPECTED_SERVER_ARG_CONTRACT_HASH if peer == "server" else None
            ),
            "announced_arg_contract_hash": None,
        }
    announced_set = {item for item in announced if isinstance(item, str)}
    unmapped = sorted(item for item in announced_set if item not in mapping)
    missing_tool = sorted(
        item
        for item in announced_set
        if mapping.get(item) in intended_bridge_tools
        and mapping[item] not in registered_tools
    )
    announced_tools = {mapping[item] for item in announced_set if mapping.get(item)}
    # A play without its lease-end release cannot be admitted by loopback.
    # Report the same capability requirement here instead of a false match.
    # The other rows are commands that used to front their own tool and are
    # now sent by a surviving one: a bridge that does not announce the command
    # still shows up as that tool not announced.
    for tool, commands in _TOOL_NEEDS_COMMAND.get(peer, {}).items():
        if not announced_set.issuperset(commands):
            announced_tools.discard(tool)
    optional_tools = {
        mapping[item]
        for item in EXPANSION_AI_COMMANDS
        if mapping.get(item)
    }
    not_announced = sorted(
        tool
        for tool in registered_bridge_tools
        if tool not in announced_tools
        and tool not in EXPANSION_AI_TOOLS
        and tool not in optional_tools
    )
    agrees = not (unmapped or missing_tool or not_announced)
    announced_hash = block.get("announced_arg_contract_hash")
    expected_hash = (
        EXPECTED_SERVER_ARG_CONTRACT_HASH if peer == "server" else None
    )
    arg_contract_ok = True
    arg_reason = "ok"
    if expected_hash is not None:
        if not isinstance(announced_hash, str) or announced_hash == "":
            arg_contract_ok = False
            arg_reason = "arg_contract_mismatch"
            announced_hash = None
        elif announced_hash != expected_hash:
            arg_contract_ok = False
            arg_reason = "arg_contract_mismatch"
    # Prefer arg_contract_mismatch when both census and ach fail so the
    # fail-closed gate is not hidden behind census_disagrees (B2 residual).
    # Census-only disagreement keeps its historical reason; details remain in
    # announced_without_registered_tool / registered_without_announced_command.
    if not arg_contract_ok:
        state = "mismatch"
        reason = arg_reason
    elif not agrees:
        state = "mismatch"
        reason = "census_disagrees_with_registered_tools"
    else:
        state = "match"
        reason = "ok"
    return {
        "state": state,
        "reason": reason,
        "announced_commands": sorted(announced_set),
        "registered_bridge_tools": registered_bridge_tools,
        "announced_without_registered_tool": missing_tool,
        "registered_without_announced_command": not_announced,
        "unmapped_announced_commands": unmapped,
        "expected_arg_contract_hash": expected_hash,
        "announced_arg_contract_hash": announced_hash if isinstance(announced_hash, str) else None,
    }


def _with_capability_comparison(
    payload: dict[str, Any],
    registered_tools: frozenset[str],
    intended_tools: frozenset[str] | None = None,
) -> dict[str, Any]:
    enriched = dict(payload)
    for peer, key in (("server", "server_peer"), ("client", "client_peer")):
        block = enriched.get(key)
        if not isinstance(block, dict):
            continue
        block = dict(block)
        block["capabilities"] = _compare_bridge_capabilities(
            peer,
            block.get("capabilities"),
            registered_tools,
            intended_tools,
        )
        enriched[key] = block
    return enriched


def _client_peer_announces_command(status: object, command: str) -> bool:
    if not isinstance(status, dict):
        return False
    client_peer = status.get("client_peer")
    if not isinstance(client_peer, dict):
        return False
    capabilities = client_peer.get("capabilities")
    if not isinstance(capabilities, dict):
        return False
    if capabilities.get("state") != "announced":
        return False
    announced = capabilities.get("announced_commands")
    if not isinstance(announced, list):
        return False
    return command in announced


def _front_key(payload: dict[str, Any], key: str) -> dict[str, Any]:
    """Put key first so an 8B scanner sees the verdict before the rest of the blob."""
    if key not in payload:
        return dict(payload)
    ordered: dict[str, Any] = {key: payload[key]}
    for name, value in payload.items():
        if name != key:
            ordered[name] = value
    return ordered


def _ready_next_tool(reason: str, *, is_ready: bool) -> str | None:
    if is_ready or reason == "ready":
        return None
    # Uniform ready=false envelope (fb-20260917-092908-1765 / baf9):
    # always name bridge_status, never a per-reason fork.
    return next_step("bridge_status")


def _with_ready(status: dict[str, Any]) -> dict[str, Any]:
    payload = dict(status)
    verdict = compute_bridge_ready(payload)
    server = payload.get("server_peer") if isinstance(payload.get("server_peer"), dict) else {}
    client = payload.get("client_peer") if isinstance(payload.get("client_peer"), dict) else {}
    is_ready = bool(verdict["ready"])
    reason = str(verdict["reason"])
    # ready/reason/next_step first so an 8B scanner sees the verdict before ages.
    ready: dict[str, Any] = {
        "ready": is_ready,
        "reason": reason,
    }
    follow = _ready_next_tool(reason, is_ready=is_ready)
    if follow is not None:
        ready["next_step"] = follow
    ready["stale_threshold_s"] = PEER_STALE_S
    ready["server_last_poll_age_s"] = server.get("last_poll_age_s")
    ready["client_last_poll_age_s"] = client.get("last_poll_age_s")
    ready["server_bound_last_poll_age_s"] = server.get("bound_last_poll_age_s")
    ready["client_bound_last_poll_age_s"] = client.get("bound_last_poll_age_s")
    payload["ready"] = ready
    return _front_key(payload, "ready")


def _game_not_ready_reason(
    status: dict[str, Any] | None,
    peer: str | None = None,
) -> str:
    if isinstance(status, dict) and peer in {"server", "client"}:
        if peer == "server" and status.get("remote_server") is True:
            return "server_remote"
        key = "client_peer" if peer == "client" else "server_peer"
        if not _peer_is_live(status.get(key)):
            fallback = "client_not_polling" if peer == "client" else "server_poll_stale"
            return _reason_with_process(status, peer, fallback)
    if not isinstance(status, dict):
        return "no_run"
    reason = compute_bridge_ready(status)["reason"]
    if reason == "ready":
        return "no_run"
    return str(reason)


def _target_peer_down(
    status_snapshot: dict[str, Any] | None,
    peer: str | None,
) -> bool:
    """True when the command's target peer is not live (same rule as embedded)."""
    if not isinstance(status_snapshot, dict):
        return False
    if peer in {"server", "client"}:
        key = "client_peer" if peer == "client" else "server_peer"
        return not _peer_is_live(status_snapshot.get(key))
    return not _peer_is_live(status_snapshot.get("server_peer")) and not _peer_is_live(
        status_snapshot.get("client_peer")
    )
