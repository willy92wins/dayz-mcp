#!/usr/bin/env python3
from __future__ import annotations

# Every transition into RUNNING_IDLE goes through the fence; the poll
# re-validates after re-acquiring the lock.

import copy
import errno
import hashlib
import hmac
import json
import logging
import math
import os
import re
import select
import socket
import stat
import sys
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from dayz_mcp import (
    anim_timeline,
    box_reserve,
    box_reservation,
    camera_path,
    daemon_credential,
    game_json,
    loadout,
    loot_los_cone,
    mod_adapters,
    native_bundle_renewal,
    orphan_guard,
    pinned_keyfile,
    player_move,
    player_trace,
    players_kinematics,
    players_los_cone,
    ui_dialog,
)
from dayz_mcp.client_dump_registry import ClientDumpRegistry
from dayz_mcp.http_capture import HttpCaptureRegistry
from dayz_mcp.core import (
    BLOCKED_VERSION_STATES,
    EXPECTED_BRIDGE_VERSION,
    LOAD_COUNTER_CAP,
    _peer_load,
    is_allowed_spawn_flags,
)
from dayz_mcp.instance_fence import (
    BINDING_AMBIGUOUS,
    BINDING_BOUND,
    BINDING_LEGACY,
    BINDING_RETIRED,
    BINDING_STARTING,
    BINDING_UNREADABLE,
    Binding,
    BindingPrepareError,
    FENCE_MUTATION_REJECT_CODES,
    classify_instance_token,
    fence_error,
    instance_prefix,
    normalize_creation_time_utc,
)
from dayz_mcp.peer_liveness import PEER_STALE_S
from dayz_mcp.session_coordination import (
    READ_ONLY_COMMANDS,
    ClientIdentity,
    MAX_SESSION_QUEUE,
    SessionCoordinator,
    command_requires_lease,
    public_audit_stage,
    validate_ticket_priority,
)

_LOG = logging.getLogger(__name__)
# dayz_mcp.json.profile-prior sits beside the bridge config. version 1.
_PROFILE_CONFIG_NAME = "dayz_mcp.json"
_PROFILE_PRIOR_VERSION = 1
_PROFILE_PRIOR_MAX_BYTES = 1_048_576
_REPARSE_ATTRIBUTE = 0x400
_PREPRUNE_SLOT_COUNT = 10
# dayz_test_worker._run_already_gone treats these as a stop that already
# finished. A release that left profile=test must not answer with them.
_RELEASE_ALREADY_GONE_ERRORS = frozenset({"run_processes_gone", "run_not_found"})


SERVER_COMMANDS = {
    "query_player_state",
    "query_all_players",
    "world_spawn",
    "object_delete",
    "notify_players",
    "vehicle_enter",
    "scene_raycast",
    "telemetry_read",
    "query_get_in_condition",
    "world_time_get",
    "world_time_set",
    "world_weather_set",
    "vehicle_prepare_fixture",
    # F3: server-side world/object/player verbs (MissionServer bridge).
    "surface_query",
    "player_teleport",
    "player_heal",
    "player_godmode",
    "player_kill",
    "player_set_stance",
    "bot_start",
    "bot_stop",
    "object_anim",
    "vehicle_door",
    "inventory_attach",
    "inventory_give",
    "inventory_move",
    "loadout_get",
    "loadout_apply",
    "loadout_clear",
    "object_inspect",
    "object_resolve",
    "object_set_health",
    "object_doors",
    "infected_drive",
    # Server half of input_trigger(kind="input", authority="server"): holds
    # the named UAInput actions in MCPHeldInput only, for a mod vehicle the
    # server simulates (fb-20261130-144941-5f39).
    "input_override_server",
    "survivor_drive",
    # Internal: the broker's release of one drive (c801), never a public tool.
    "survivor_drive_release",
    "entities_query",
    "hands_take",
    "hands_attach",
    "weapon_state",
    # Server mutation (issue #547): load and chamber the weapon a player
    # holds. No other verb can leave a weapon weapon_fire accepts.
    "weapon_load",
    "action_cursor_ids",
    # Server reads: frame rate and entity counts, a navmesh path, and which
    # players could see a point. None of them writes the world.
    "server_perf",
    "nav_path_query",
    "players_kinematics",
    "players_los_cone",
    "loot_los_cone",
    "players_visibility",
    "world_spawn_batch",
    "scene_entities",
    "scene_clear",
    # Expansion AI adapter (optional PBO): spawn names the release registry
    # origin; the release is internal (RELEASE_REGISTRY / owner cleanup).
    "ai_group_spawn",
    "ai_group_order",
    "ai_group_release",
    "ai_group_state",
    "ai_emote",
}
CLIENT_COMMANDS = {
    "camera_set",
    "camera_set_focus",
    "camera_get",
    "chat_read",
    "client_perf",
    "gameplay_state",
    "camera_path_play",
    "camera_path_release",
    "hud_set",
    "restore_gameplay",
    "key_press",
    "input_describe",
    "input_trigger",
    "input_override",
    "player_move",
    "player_respawn",
    "player_respawn_survivor",
    "player_trace",
    "vehicle_get_in_client",
    "engine_set",
    "vehicle_control",
    "vehicle_telemetry",
    "vehicle_trace",
    "vehicle_release",
    "ui_tree",
    "ui_set_text",
    "ui_click",
    "ui_reload_layout",
    "ui_focus",
    "ui_map_set",
    "ui_menu_set",
    "ui_pause",
    "dev_free_camera_set",
    "ui_dialog",
    "action_hold",
    "action_hold_cancel",
    "action_use",
    "action_use_door",
    "action_use_component",
    "action_use_target",
    "anim_timeline",
    "weapon_aim",
    "weapon_fire",
    "weapon_raise",
    "weapon_sights",
    "action_cursor",
    "player_look_at",
    "player_look_at_release",
    "player_view_set",
    "actor_emote",
}

# ui_menu_set (d4b4): the closed menu table, the one Python site for it
# (UiMenuId in MCPClientBridge.c is the Enforce one). "map" is the only
# entry; another menu arrives with its own ticket and vanilla reading.
UI_MENU_NAMES = frozenset({"map"})

CREDENTIAL_RECOVERY_TTL_S = 300.0
CREDENTIAL_RECOVERY_COUNT_MAX = 2_147_483_647
EXEC_COMMANDS = {"exec_enforce"}
WHITELISTED_COMMANDS = SERVER_COMMANDS | CLIENT_COMMANDS
# B4 (fb-20261028-131107-9249): live profile the daemon enforces. The tool
# catalog is not access control, so the closed list lives here, at the
# enqueue every client command passes before it can reach the bridge (and
# at Handler._handle_lifecycle, the route the dayz_test* tools pass).
# Off by default; the daemon turns it on only from the environment below
# (or an explicit ServerState argument). D4, as the owner decided it on
# 2026-10-28 and changed on 2026-11-08 for the warning: reads alone by
# default; the admin mutations and notify_players only when expressly
# enabled, after passing the bench.
LIVE_PROFILE_ENV = "DAYZ_MCP_LIVE_PROFILE"
LIVE_ADMIN_ENV = "DAYZ_MCP_LIVE_ADMIN"
LIVE_PROFILE_REFUSED = "live_profile_refused"
LIVE_PROFILE_ADMIN_DISABLED = "live_profile_admin_disabled"
_LIVE_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "live"})
# The only mutations the profile can ever allow, and only with admin
# enabled: the player/world mutations the admin tool pack
# (tool_pack.ADMIN_TOOL_NAMES) enqueues on the server bridge, and
# notify_players, the warning to players. The owner moved the warning here
# on 2026-11-08 after the C6 bench: with no kick tool, the target model sent
# a player a false kick notice. Each name was checked against
# SERVER_COMMANDS. The pack's world_spawn stays out (spawn family) and its
# restore_gameplay stays out (camera/client family), as do bot_*,
# player_move, weapon_fire, player_view_set, vehicle_* and every other
# command, with or without admin.
LIVE_ADMIN_COMMANDS = frozenset(
    {
        "player_teleport",
        "player_heal",
        "player_godmode",
        "world_time_set",
        "world_weather_set",
        "object_delete",
        "notify_players",
    }
)
# Reads the profile allows by default: only server-side state reads of
# server/player/world. Client reads that consult UI, camera or input stay
# out (camera_get, ui_tree, input_describe, action_cursor and its server
# correlate action_cursor_ids, and the client vehicle_telemetry read).
# players_visibility stays out too: although it runs on the server, it
# reads the player's camera/input heading
# (GetInputController().GetHeadingAngle()), like action_cursor.
LIVE_ALLOWED_COMMANDS = frozenset(
    (READ_ONLY_COMMANDS & SERVER_COMMANDS)
    - {"action_cursor_ids", "players_visibility"}
)


def live_profile_refusal(
    cmd: object, *, enabled: bool, admin_enabled: bool
) -> str | None:
    """Named refusal for cmd under the live profile, or None when allowed."""
    if not enabled:
        return None
    if not isinstance(cmd, str):
        return LIVE_PROFILE_REFUSED
    if cmd in LIVE_ALLOWED_COMMANDS:
        return None
    if cmd in LIVE_ADMIN_COMMANDS:
        return None if admin_enabled else LIVE_PROFILE_ADMIN_DISABLED
    return LIVE_PROFILE_REFUSED


def live_profile_from_env(
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, bool]:
    """(profile_enabled, admin_enabled) from the daemon's environment."""
    environment = os.environ if environ is None else environ

    def _on(name: str) -> bool:
        value = environment.get(name)
        return isinstance(value, str) and value.strip().lower() in _LIVE_TRUE_VALUES

    return _on(LIVE_PROFILE_ENV), _on(LIVE_ADMIN_ENV)
# Releases the broker publishes when it abandons a delivered command: (source
# command, release command, builder of the release arguments from the source's
# id and admitted arguments). ServerState uses this table unless a caller
# passes its own; a verb with a cleanup command adds its entry here.
RELEASE_REGISTRY: tuple[tuple[str, str, Callable[[int, dict], dict]], ...] = (
    (
        "player_look_at",
        "player_look_at_release",
        lambda command_id, args: {"command_id": command_id},
    ),
    (
        "action_hold",
        "action_hold_cancel",
        lambda command_id, args: {"hold_id": args["hold_id"]},
    ),
    (
        "survivor_drive",
        "survivor_drive_release",
        lambda command_id, args: {
            "command_id": command_id,
            "object_id": args["object_id"],
        },
    ),
    # d026: the client stops the path only while this play is the one playing.
    (
        "camera_path_play",
        "camera_path_release",
        lambda command_id, args: {"command_id": command_id},
    ),
    # Expansion AI: an abandoned delivered spawn is released by its token,
    # never by group_id (a new daemon's ids cannot name the old group).
    (
        "ai_group_spawn",
        "ai_group_release",
        lambda command_id, args: {"spawn_token": args["spawn_token"]},
    ),
)
# Cleanup of one admitted command. The budget belongs to the runtimes; this
# process only answers the one transition those runtimes call.
_ABANDON_REASONS = frozenset({"cancelled", "tool_timeout"})
# A delivered spawn answered at or after its operation deadline: the caller's
# own budget has ended, so the answer gets the abandon the reaper would have
# applied at that deadline (its ai_group_release). Only ai_group_spawn: a late
# camera_path_play answer is left to the lease close, and the other release
# sources keep their paths.
_LATE_ANSWER_ABANDON_SOURCES = frozenset({"ai_group_spawn"})
# A delivered spawn with an operation deadline whose answer was stored on time
# but not read yet: its caller may already have given up (the caller's deadline
# starts at the call, the daemon's at enqueue), so the row stays until a read
# hands the answer to a caller (an /await with or without remove=1, a
# take_result), and an abandon or the deadline releases the group and drops the
# unread answer. Evicting the answer from the result cache keeps the row. A
# spawn without a deadline keeps main's path. Only ai_group_spawn.
_UNREAD_ANSWER_RELEASE_SOURCES = frozenset({"ai_group_spawn"})
# Releases decided for an abandoned command are audited as abandon_release
# (the late answer of a spawn keeps its own late_answer_abandon event).
# Every source in RELEASE_REGISTRY: player_look_at, action_hold,
# survivor_drive, camera_path_play and ai_group_spawn.
_ABANDON_RELEASE_AUDIT_SOURCES = frozenset(
    {
        "player_look_at",
        "action_hold",
        "survivor_drive",
        "camera_path_play",
        "ai_group_spawn",
    }
)
_FENCE_PEER_NAMES = frozenset({"server", "client"})
_BROKER_FENCE_ERRORS = frozenset(
    {
        "bad_binding_fence",
        "binding_changed",
        "broker_infrastructure_missing",
    }
)
_RUN_NOT_OWNED_HINT = (
    "This run has no owner (RUNNING_IDLE). Adopt it with session_acquire_wait: "
    "its grant adopts the single ownerless run"
)
# d17c-a: the one refusal every client-peer enqueue shares when the exact
# destination's registered client is known dead. Bounded like every enqueue hint.
_CLIENT_PROCESS_GONE_HINT = (
    "The registered client process of this run is gone. Inspect session_status, "
    "then reattach the client with dayz_test_run mode=client and run_id"
)
# #578: a server verb sent to the daemon of the machine that drives only the client.
_SERVER_REMOTE_HINT = (
    "The server of this run is on another machine: send this to the dayz-mcp of "
    "that machine. This one drives only the client."
)
# Verdicts classify_registered_client_liveness may answer; anything else is
# treated as unknown so a foreign shape can never read as a death.
_CLIENT_GATE_VERDICTS = frozenset({"alive", "dead", "unknown", "none"})
_DURABLE_UNREADABLE = "run_state_unavailable"
VALID_PEERS = {"server", "client"}
SESSION_ROUTES = {
    "/session/acquire": "acquire",
    "/session/enqueue": "enqueue",
    "/session/wait": "wait",
    "/session/cancel": "cancel",
    "/session/cancel-operation": "cancel-operation",
    "/session/heartbeat": "heartbeat",
    "/session/release": "release",
    "/session/status": "status",
}
LIFECYCLE_ROUTES = {
    "/lifecycle/start": "start",
    "/lifecycle/ack": "ack",
    "/lifecycle/stop": "stop",
    "/lifecycle/close": "close",
    "/lifecycle/foreground": "foreground",
    "/lifecycle/focus": "focus",
    "/lifecycle/adopt": "adopt",
    "/lifecycle/reap": "reap",
    "/lifecycle/status": "status",
    "/lifecycle/unstick": "unstick",
}
# 296b r3: the pre-launch client dump snapshot of a run (client_dump_registry).
CLIENT_DUMPS_ROUTE = "/client-dumps"
HTTP_CAPTURE_ROUTE = "/http-capture"
MAX_CLIENT_DUMP_RUN_IDS = 64
ADMIN_ROUTES = {
    "/admin/release": "release",
    "/admin/reconcile": "reconcile",
    "/admin/audit-repair": "audit-repair",
    "/admin/lifecycle-recovery-repair": "lifecycle-recovery-repair",
    # Renewal after a Steam update is an ordinary repair, not a launch: it is
    # allowed under the live profile (that is exactly the host that needs it).
    "/admin/renew-native-launcher": "renew-native-launcher",
}
# Must match native_bundle_renewal.CONFIRMATION; kept as a literal so the
# handler can reject a bad confirmation without importing the renewal module.
_RENEW_CONFIRMATION = "RENEW dayz-test-v1"
MAX_QUEUE = 64
# Unconsumed /result rows. /await defaults to remove=0, so COMMAND_TTL_S
# (pending commands) does not bound this dict. 4x MAX_QUEUE holds four full
# in-flight cycles of peek-then-take; the oldest insertion is dropped first.
MAX_RESULTS = MAX_QUEUE * 4
# Worker ceiling for ExclusiveThreadingHTTPServer.process_request.
# Bind is 127.0.0.1: this is local availability, not remote exposure, so the
# number tracks the broker rather than a large internet backlog.
# The coordinator admits MAX_SESSION_QUEUE Cowork sessions against one game;
# each queued session may hold one POST /session/wait. A second wait on
# the same ticket does not hold another worker: session_coordination
# admits at most one blocking wait per ticket and at most
# SESSION_WAIT_MAX_IN_FLIGHT (MAX_SESSION_QUEUE) in total, and answers
# the rest at once with session_wait_quota. Add 2 game-bridge /poll
# sockets, the active session's /enqueue+/await, /status probes, and
# headroom for a short legitimate burst while waits are held. Exceeding the
# ceiling closes the accepted socket without a worker (reject, do not queue).
# A request that has started is still bounded by Handler.timeout. An idle
# keep-alive holds one of these workers only until the next request line or
# KEEPALIVE_IDLE_S, and only while it owns one MAX_IDLE_KEEPALIVES slot.
# A /poll that passes wait_ms holds one of those two sockets for at most
# POLL_LONG_POLL_MAX_S, and only one such wait per peer
# (POLL_LONG_POLL_MAX_IN_FLIGHT_PER_PEER). That bound does not change this
# pool size.
MAX_HTTP_WORKERS = MAX_SESSION_QUEUE + 32
# Ceiling for one GET/POST /await?wait_ms= hold. Each wait occupies one of the
# workers above. The pool is one POST /wait (up to 30s) per queued session plus
# 32 for /poll, /enqueue, /await, /status and a short burst. A cap near that
# 30s wait would pin /await and leave no worker for the game's POST /result, so
# a stored result could not be published until some worker timed out. 2s fits
# the spare headroom and sits far under Handler.timeout (35s), which must stay
# strictly above the /wait ceiling. The client reissues with whatever deadline
# remains. The cap limits duration, not how many waits run at once: that is
# AWAIT_LONG_POLL_MAX_IN_FLIGHT. LoopbackServer.stop() calls cancel_pending(),
# which sets _stopping and notifies the condition, so a normal stop does not
# hold the worker for the cap. Handler.timeout does not interrupt
# Condition.wait (it is not a socket read); a stop that skips cancel_pending
# is still bounded by this cap.
# GET /poll has its own hold, POLL_LONG_POLL_MAX_S, on a different condition.
# That hold does not change the pool either.
AWAIT_LONG_POLL_MAX_S = 2.0
# Present on a pending /await body only after that wait budget was spent with
# no result. Absent means "answer was immediate" (no wait_ms, an older daemon,
# or this daemon had no free long-poll slot): the client keeps sleeping
# POLL_INTERVAL_S. Without wait_ms the pending body stays {"status":"pending"}.
AWAIT_LONG_POLL_FIELD = "await_long_poll"
# How many /await waits may hold a worker at once. The pool is 96
# (MAX_SESSION_QUEUE + 32). 64 of those are the session waits. Of the 32 left
# for /poll, /result, /enqueue, /status and a short burst, long-polls may take
# 8. 8 is well under 32, and 64 + 8 leaves 24 workers. /poll retains at most
# one wait per peer, so /result and /enqueue still have a worker when every
# session wait, every /await long-poll and both /poll waits are in flight.
# A request that does not get a slot does not wait and omits
# await_long_poll, and the client returns to its 50ms poll.
AWAIT_LONG_POLL_MAX_IN_FLIGHT = 8
# Ceiling for one GET /poll?wait_ms= hold. At most 1s: 800 ms stays under the
# game's 10s Rest read timeout (the bridge cannot raise it), and delay_ms can
# still add 5s after delivery, so the handler finishes in about 5.8s. That is
# under Handler.timeout (35s) and under the /await cap above, so a held poll
# does not take the worker the game needs for POST /result. The two /poll
# sockets are already counted in MAX_HTTP_WORKERS; this cap does not grow the
# pool. It limits duration, not how many waits run at once: that is one
# retained wait per peer, below. Absent or unusable wait_ms does not wait.
# 800 is an integer so the clamp does not depend on 0.8 * 1000.
POLL_LONG_POLL_MAX_MS = 800
POLL_LONG_POLL_MAX_S = POLL_LONG_POLL_MAX_MS / 1000.0
# One retained GET /poll wait per peer. acquire(blocking=False): the HTTP
# worker is already running, and a second poll of that peer answers at once
# instead of taking another worker for the cap. Released when the wait ends,
# the wait raises, or cancel_pending wakes it. Two peers are two workers.
# 64 session waits + AWAIT_LONG_POLL_MAX_IN_FLIGHT + 2 leaves 22, so /result
# and /enqueue keep a worker.
POLL_LONG_POLL_MAX_IN_FLIGHT_PER_PEER = 1
# The game bridge polls /poll and posts /result. /set_poll_delay is the same
# socket family. None of them may keep the connection.
GAME_BRIDGE_HTTP_PATHS = frozenset({"/poll", "/result", "/set_poll_delay"})
# Longer than the client's 5s idle discard (accredited_keepalive
# IDLE_REUSE_LIMIT_S; this module does not import it) and far below
# Handler.timeout. The client closes when it discards, which frees the
# worker before this cap.
KEEPALIVE_IDLE_S = 8.0
# How many answered connections may sit idle at once. Each one keeps a
# worker until the next request line or KEEPALIVE_IDLE_S. The +32 margin
# above MAX_SESSION_QUEUE is the whole remainder of MAX_HTTP_WORKERS (96).
# Those 64 are one blocking POST /session/wait per ticket
# (session_coordination.SESSION_WAIT_MAX_IN_FLIGHT), not one per
# duplicate HTTP call. A wait that does not get a slot returns 202
# immediately (session_wait_quota "duplicate" or "full", plus
# retry_after_s). It does not hold a worker.
# PR #306 parks AWAIT_LONG_POLL_MAX_IN_FLIGHT /await waits on this same pool. Two /poll sockets,
# one /result and one /enqueue still need a worker when those waits and
# every idle slot are taken:
#   96 - 64 - 8 - 2 - 1 - 1 = 20.
# The claim is non-blocking. No free slot means the response closes.
_AWAIT_WAIT_RESERVE = AWAIT_LONG_POLL_MAX_IN_FLIGHT
_POLL_WORKER_RESERVE = 2
_RESULT_WORKER_RESERVE = 1
_ENQUEUE_WORKER_RESERVE = 1
MAX_IDLE_KEEPALIVES = (
    MAX_HTTP_WORKERS
    - MAX_SESSION_QUEUE
    - _AWAIT_WAIT_RESERVE
    - _POLL_WORKER_RESERVE
    - _RESULT_WORKER_RESERVE
    - _ENQUEUE_WORKER_RESERVE
)
# Stale-command hygiene: a client that crashed/relaunched must not
# inherit commands queued for the previous session. record_poll drops commands
# older than COMMAND_TTL_S, and flushes the peer's whole queue when the gap since
# its last poll exceeds PEER_RECONNECT_GAP_S (the previous game/session is gone).
COMMAND_TTL_S = 30.0
PEER_RECONNECT_GAP_S = 10.0
# Capability census announced on every poll as `caps=` by both Enforce
# dispatchers (MCPBridge.StartPoll, MCPClientBridge.StartPoll): lowercase
# command names, comma separated. The server sends the commas as is to keep
# its poll URL short, the client as %2C; parse_qs reads both. The daemon STORES it and never
# derives it -- a census that disagrees with the registered tools is the
# signal, so repairing it here would delete the finding.
POLL_CAPS_MAX_NAMES = 64
POLL_CAPS_MAX_BYTES = 4096
_POLL_CAPS_NAME = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
RETIRED_INSTANCE_LIMIT = 64
# Ceiling for Handler._read_json. Checked against exec_enforce (short
# allowlisted expr), world_spawn (tiny), pipeline_feedback (not on this
# socket; 8 KiB inbox cap), ui_tree /result (<=512 nodes) and
# vehicle_trace /result (limit<=64 samples). None approach 1 MiB.
MAX_BODY_BYTES = 1 * 1024 * 1024


def parse_poll_caps(raw: str | None) -> tuple[tuple[str, ...] | None, str]:
    """Decode a ``caps=`` census into names plus the reason it is or is not usable.

    Returns ``(None, reason)`` for anything that cannot be trusted. A census is
    diagnostic: it never blocks a command, because refusing a poll over a
    cosmetic field would turn a mismatched list into an outage. What it does do
    is leave the peer visibly ``unknown`` instead of silently believing a
    truncated or forged list.
    """

    if not raw:
        return None, "absent"
    if len(raw.encode("utf-8", "surrogatepass")) > POLL_CAPS_MAX_BYTES:
        return None, "oversized"
    parts = raw.split(",")
    if len(parts) > POLL_CAPS_MAX_NAMES:
        return None, "too_many"
    seen: set[str] = set()
    for name in parts:
        if not _POLL_CAPS_NAME.match(name):
            return None, "malformed"
        if name in seen:
            return None, "duplicate"
        seen.add(name)
    return tuple(parts), "ok"


LogSink = Callable[[str], None]
VersionValidator = Callable[[str | None], str]
ExecAudit = Callable[[str, str, str, int | None], None]


LEASE_CLOSE_PEERS = {
    "lease_close": "server",
    "lease_close_client": "client",
}
LEASE_CLOSE_SERVER_DELAY_S = 10.0


def peer_for_command(cmd: str) -> str:
    mapped = LEASE_CLOSE_PEERS.get(cmd)
    if mapped is not None:
        return mapped
    if cmd in CLIENT_COMMANDS:
        return "client"
    return "server"


class _FenceOmitted:
    """Enqueue parameter default: the caller did not send expected_fence."""


_FENCE_OMITTED = _FenceOmitted()


def parse_binding_fence(value: object) -> dict | None:
    """Closed fence shape. The token is opaque: separators are not a structure."""

    if not isinstance(value, dict) or set(value) != {"generation", "peers"}:
        return None
    generation = value.get("generation")
    peers = value.get("peers")
    if not isinstance(generation, str) or not generation:
        return None
    if not isinstance(peers, dict) or not peers:
        return None
    parsed: dict[str, dict[str, str]] = {}
    for name, row in peers.items():
        if name not in _FENCE_PEER_NAMES or not isinstance(row, dict):
            return None
        if set(row) != {"run_id", "binding_token"}:
            return None
        run_id = row.get("run_id")
        token = row.get("binding_token")
        if (
            not isinstance(run_id, str)
            or not run_id
            or not isinstance(token, str)
            or not token
        ):
            return None
        parsed[name] = {"run_id": run_id, "binding_token": token}
    return {"generation": generation, "peers": parsed}


def _fence_peers_match(expected_peers: Mapping, current_peers: Mapping) -> bool:
    """Named peers only. A missing live row is not a match and is not a prefix."""

    for peer, row in expected_peers.items():
        live = current_peers.get(peer)
        if not isinstance(live, Mapping) or not isinstance(row, Mapping):
            return False
        if live.get("run_id") != row.get("run_id"):
            return False
        if live.get("binding_token") != row.get("binding_token"):
            return False
    return True


def _binding_run_id(binding: object | None) -> str | None:
    run_id = getattr(binding, "run_id", None)
    if isinstance(run_id, str) and run_id:
        return run_id
    return None


def _start_request_argv(request: object) -> object:
    if not isinstance(request, dict):
        return None
    nested = request.get("spawn_request")
    body = nested if isinstance(nested, dict) else request
    return body.get("argv")


def _start_request_names_retail_server(request: object) -> bool:
    """True when this start names DayZServer_x64.exe, wherever it points."""
    argv = _start_request_argv(request)
    if not isinstance(argv, list) or not argv or not isinstance(argv[0], str):
        return False
    name = os.path.basename(argv[0].rstrip("/\\"))
    return name.casefold() == "dayzserver_x64.exe"


def _default_log_sink(message: str) -> None:
    print(message, flush=True)


def _is_real_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _box_payload(state: "ServerState", session_id: str = "") -> dict:
    """Compose the public box snapshot for /session/status only."""

    lifecycle = getattr(state, "lifecycle", None)
    occupancy: dict
    if lifecycle is not None:
        reader = getattr(lifecycle, "box_occupancy", None)
        if callable(reader):
            try:
                raw = reader()
            except Exception:
                raw = None
            occupancy = dict(raw) if isinstance(raw, dict) else {
                "occupied": True,
                "runs": [],
                "foreign": [],
                "ports_in_use": [],
                "scan_known": False,
                "port_scan_known": False,
            }
        else:
            occupancy = {
                "occupied": True,
                "runs": [],
                "foreign": [],
                "ports_in_use": [],
                "scan_known": False,
                "port_scan_known": False,
            }
    else:
        occupancy = {
            "occupied": True,
            "runs": [],
            "foreign": [],
            "ports_in_use": [],
            "scan_known": False,
            "port_scan_known": False,
        }
    coordination = getattr(state, "coordination", None)
    queue: list = []
    claimed = False
    snapshot_fn = getattr(coordination, "box_status_snapshot", None) if coordination is not None else None
    if callable(snapshot_fn):
        try:
            view = snapshot_fn(session_id)
        except Exception:
            view = {"unreadable": True}
        if not isinstance(view, dict) or view.get("unreadable"):
            occupancy["occupied"] = True
            occupancy["reason"] = "box_queue_unreadable"
        else:
            public_queue = view.get("queue")
            if isinstance(public_queue, list):
                queue = public_queue
            if view.get("claimed") is True:
                claimed = True
                if view.get("claimed_s") is not None:
                    occupancy["claimed_s"] = view.get("claimed_s")
            if view.get("occupies") is True:
                occupancy["occupied"] = True
            raw_holder = view.get("external_holder")
            if isinstance(raw_holder, dict):
                from dayz_mcp.box_holder import public_holder

                holder = public_holder(raw_holder)
                if isinstance(holder, dict):
                    occupancy["foreign_holder"] = holder
        occupancy["_shared_queue_view"] = True
    elif coordination is not None:
        queue_fn = getattr(coordination, "box_queue_public", None)
        if callable(queue_fn):
            try:
                public_queue = queue_fn()
            except Exception:
                public_queue = []
                occupancy["occupied"] = True
                occupancy["reason"] = "box_queue_unreadable"
            if isinstance(public_queue, list):
                queue = public_queue
        reason_fn = getattr(coordination, "box_document_reason", None)
        if callable(reason_fn):
            try:
                document_reason = reason_fn()
            except Exception:
                document_reason = "box_queue_unreadable"
            if document_reason:
                occupancy["occupied"] = True
                occupancy["reason"] = document_reason
        claimed_fn = getattr(coordination, "box_is_claimed", None)
        if callable(claimed_fn):
            try:
                claimed = bool(claimed_fn())
            except Exception:
                claimed = True
        claim_public = getattr(coordination, "box_claim_public", None)
        if callable(claim_public):
            try:
                claim = claim_public()
            except Exception:
                claim = {"claimed": True, "claimed_s": None}
            if isinstance(claim, dict):
                if claim.get("claimed"):
                    claimed = True
                if claim.get("claimed_s") is not None:
                    occupancy["claimed_s"] = claim.get("claimed_s")
    occupancy["queue"] = queue
    if claimed:
        occupancy["occupied"] = True
    # The DayZ Studio (M1) reservation file, read on every status and never
    # cached: M1's servers leave gaps in which no DayZ holds the box, and a
    # FIFO waiter must not read it free in them (box_reservation.py).
    reservation = box_reservation.current_reservation()
    if reservation is not None:
        occupancy["reservation"] = reservation
        occupancy["occupied"] = True
    # A retail DayZ is not a managed run, but it holds the box as one does.
    # The unreadable queue keeps its own reason: its callers check it by name.
    from dayz_mcp.process_lifecycle import retail_probe_verdict

    retail_reason, retail_processes = retail_probe_verdict(
        getattr(state, "retail_probe", None)
    )
    if (
        retail_reason == "retail_present"
        and occupancy.get("reason") != "box_queue_unreadable"
    ):
        occupancy["occupied"] = True
        occupancy["reason"] = "retail_quarantine"
        occupancy["retail_processes"] = retail_processes
    if "occupied" not in occupancy:
        occupancy["occupied"] = True
    if "runs" not in occupancy:
        occupancy["runs"] = []
    if "foreign" not in occupancy:
        occupancy["foreign"] = []
    if "ports_in_use" not in occupancy:
        occupancy["ports_in_use"] = []
    from dayz_mcp.process_lifecycle import stuck_box_hint

    stuck_hint = stuck_box_hint(occupancy)
    if stuck_hint is not None:
        occupancy["hint"] = stuck_hint
    return occupancy


def _retired_run_diagnostics_payload(state: object, _client: ClientIdentity) -> object:
    """Copy lifecycle retired-run diagnostics onto /session/status, or None."""
    lifecycle = getattr(state, "lifecycle", None)
    if lifecycle is None:
        return None
    reader = getattr(lifecycle, "retired_run_diagnostics", None)
    if not callable(reader):
        return None
    try:
        snap = reader()
    except Exception:
        return None
    if not isinstance(snap, list):
        return None
    return snap


def _safe_operation_timeout(value: object) -> tuple[float, bool]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0, False
    try:
        seconds = float(value)
    except (OverflowError, ValueError):
        return 0.0, False
    if not math.isfinite(seconds):
        return 0.0, False
    return seconds, True


_FieldValidator = Callable[[object], bool]
_SchemaVariant = tuple[
    frozenset[str],
    frozenset[str],
    dict[str, _FieldValidator],
]
_DelegatedValidator = Callable[[dict], tuple[bool, str | None]]
_CommandSchema = tuple[tuple[_SchemaVariant, ...], _DelegatedValidator | None]


def _schema_variant(
    *,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
    validators: dict[str, _FieldValidator] | None = None,
) -> _SchemaVariant:
    return frozenset(required), frozenset(optional), validators or {}


def _command_schema(
    *variants: _SchemaVariant,
    delegated: _DelegatedValidator | None = None,
) -> _CommandSchema:
    return variants, delegated


def _is_strict_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_true(value: object) -> bool:
    # A presence flag (<field>_set) travels only as JSON true, beside its value.
    # false, 1 and "true" are refused: 1 == True in Python, so no == here.
    return value is True


# notify_players strings (title, detail, icon): the bridge passes each to
# NotificationSystem.SendNotificationToPlayerIdentityExtended, which writes
# them into one ScriptRPC. Knowledge Pack
# knowledge/script-network-limits.md (willy92wins/DayZ-Modding-Knowledge-Pack,
# main 9863927d, section "ScriptRPC string payload", claims CLAIM-NET-RPC-ASCII
# and CLAIM-NET-RPC-UTF8; DayZDiag 1.30.164289.70, loopback) measured that a
# ScriptRPC string of 1023 ASCII bytes is read and 1024 fails, and with
# two-byte UTF-8 "ñ" 511 chars (Length() = 1022 bytes) are read and 512 chars
# (1024 bytes) fail. Length() returns UTF-8 bytes, so the limit is in BYTES,
# not characters. That probe sent one string per RPC: the notification RPC
# itself and whether the budget is per string or for the whole RPC were not
# measured, so each field is refused conservatively at the per-string bound.
NOTIFY_STRING_MAX_BYTES = 1023


def _is_string(value: object) -> bool:
    return isinstance(value, str)


def _is_notify_string(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value.encode("utf-8", "surrogatepass")) <= NOTIFY_STRING_MAX_BYTES
    )


def _is_non_empty_notify_string(value: object) -> bool:
    return isinstance(value, str) and value != "" and _is_notify_string(value)


def _is_non_empty_string(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _is_uid(value: object) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _is_classname(value: object) -> bool:
    # A config classname: non-empty and without whitespace (no CfgMagazines
    # entry has a space in its name). The tool refuses one too, so a garbage
    # token never reaches the bridge's ConfigIsExisting lookup.
    return (
        isinstance(value, str)
        and value != ""
        and not any(character.isspace() for character in value)
    )


_ACTION_HOLD_SELECTORS = frozenset({"world", "hands", "self", "door", "component"})
_ACTION_HOLD_KEYS = frozenset(
    {
        "action",
        "selector",
        "classname",
        "pos",
        "radius",
        "hold_timeout_s",
        "hold_id",
        "target",
        "door_index",
        "door_index_set",
        "component_index",
        "component_index_set",
        "cursor_pos",
    }
)


def _validate_action_hold_args(args: dict) -> tuple[bool, str | None]:
    """Closed selector. Door and component indexes are present only when set.

    Enforce reads a missing int as 0, which is a real index, so those modes
    require the matching *_set flag. hold_id is optional here: the daemon
    assigns it after this check.
    """

    if set(args) - _ACTION_HOLD_KEYS:
        return False, "bad_args"
    action = args.get("action")
    selector = args.get("selector")
    if not _is_non_empty_string(action) or not isinstance(selector, str):
        return False, "bad_args"
    if selector not in _ACTION_HOLD_SELECTORS:
        return False, "bad_args"
    hold_timeout = args.get("hold_timeout_s")
    if (
        not _is_real_number(hold_timeout)
        or float(hold_timeout) <= 0.0
        or float(hold_timeout) > 120.0
    ):
        return False, "bad_args"
    if "hold_id" in args and not _is_non_empty_string(args.get("hold_id")):
        return False, "bad_args"
    if "radius" in args and not (
        _is_real_number(args.get("radius"))
        and 0.0 < float(args["radius"]) <= 200.0
    ):
        return False, "bad_args"
    if "pos" in args and not _is_real_vector3(args.get("pos")):
        return False, "bad_args"
    if "classname" in args and not isinstance(args.get("classname"), str):
        return False, "bad_args"
    if selector == "self":
        if args.get("target") != "self":
            return False, "bad_args"
        if args.get("classname", "") != "" or "pos" in args:
            return False, "bad_args"
        if "door_index" in args or "component_index" in args or "cursor_pos" in args:
            return False, "bad_args"
    elif selector == "hands":
        if args.get("target") != "hands":
            return False, "bad_args"
        if "pos" in args or "door_index" in args or "component_index" in args:
            return False, "bad_args"
        if "cursor_pos" in args:
            return False, "bad_args"
    elif selector == "world":
        if "target" in args and args.get("target") not in ("", "world"):
            return False, "bad_args"
        if "door_index" in args or "component_index" in args or "cursor_pos" in args:
            return False, "bad_args"
        if "door_index_set" in args or "component_index_set" in args:
            return False, "bad_args"
    elif selector == "door":
        if "target" in args:
            return False, "bad_args"
        if not _is_non_empty_string(args.get("classname")):
            return False, "bad_args"
        if args.get("door_index_set") is not True:
            return False, "bad_args"
        door_index = args.get("door_index")
        if (
            isinstance(door_index, bool)
            or not isinstance(door_index, int)
            or door_index < 0
            or door_index > 63
        ):
            return False, "bad_args"
        if "component_index" in args or "cursor_pos" in args or "component_index_set" in args:
            return False, "bad_args"
    else:
        if "target" in args:
            return False, "bad_args"
        if not _is_non_empty_string(args.get("classname")):
            return False, "bad_args"
        if args.get("component_index_set") is not True:
            return False, "bad_args"
        component_index = args.get("component_index")
        if (
            isinstance(component_index, bool)
            or not isinstance(component_index, int)
            or component_index < 0
            or component_index > 2_147_483_647
        ):
            return False, "bad_args"
        if not _is_real_vector3(args.get("cursor_pos")):
            return False, "bad_args"
        if "door_index" in args or "door_index_set" in args:
            return False, "bad_args"
    return True, None


# input_describe name. Printable ASCII so the Enforce ToAscii check (32..126)
# accepts every string this predicate accepts. 128 matches MCPClientBridge.c
# INPUT_NAME_MAX.
INPUT_NAME_MAX_CHARS = 128


def is_printable_input_name(value: object) -> bool:
    if not isinstance(value, str) or value == "" or len(value) > INPUT_NAME_MAX_CHARS:
        return False
    return all(32 <= ord(character) <= 126 for character in value)


# player_respawn_survivor: the 31 vanilla survivor classes. Source: the public
# unbinarized config dump ravmustang/DayZ_SA_ClassName_Dump, commit b5daa78856
# (2026-05-26), CurrentConfigs/characters_data/config.cpp lines 8724-10066
# (CfgPatches DZ_Characters): every class with scope=2 deriving from
# SurvivorMale_Base/SurvivorFemale_Base. The runtime ListAvailableCharacters()
# is not enough for this allowlist: it also lists survivor classes a mod adds,
# and a mod's class must be refused before the bridge.
VANILLA_SURVIVOR_TYPES: tuple[str, ...] = (
    "SurvivorM_Mirek",
    "SurvivorM_Boris",
    "SurvivorM_Cyril",
    "SurvivorM_Denis",
    "SurvivorM_Elias",
    "SurvivorM_Francis",
    "SurvivorM_Guo",
    "SurvivorM_Hassan",
    "SurvivorM_Indar",
    "SurvivorM_Jose",
    "SurvivorM_Kaito",
    "SurvivorM_Lewis",
    "SurvivorM_Manua",
    "SurvivorM_Niki",
    "SurvivorM_Oliver",
    "SurvivorM_Peter",
    "SurvivorM_Quinn",
    "SurvivorM_Rolf",
    "SurvivorM_Seth",
    "SurvivorM_Taiki",
    "SurvivorF_Eva",
    "SurvivorF_Frida",
    "SurvivorF_Gabi",
    "SurvivorF_Helga",
    "SurvivorF_Irena",
    "SurvivorF_Judy",
    "SurvivorF_Keiko",
    "SurvivorF_Linda",
    "SurvivorF_Maria",
    "SurvivorF_Naomi",
    "SurvivorF_Baty",
)


def is_vanilla_survivor_type(value: object) -> bool:
    return isinstance(value, str) and value in VANILLA_SURVIVOR_TYPES


# input_trigger bounds. Mirror MCPInputTriggerControl (DIK_MAX, HOLD_MAX_S,
# PRESS_MAX_TTL_S) in addon/scripts/5_Mission/MCPClientBridge.c; a test keeps
# the copies equal. hold_s and the press TTL are refused outside (0, max].
INPUT_TRIGGER_DIK_MAX = 255
INPUT_TRIGGER_HOLD_MAX_S = 10.0
INPUT_TRIGGER_PRESS_MAX_TTL_S = 30.0
INPUT_TRIGGER_KINDS = ("key", "input")
INPUT_TRIGGER_EDGES = ("click", "release", "hold", "press")
INPUT_TRIGGER_ENTRIES = ("game", "mission")


def _equal_to(expected: object) -> _FieldValidator:
    def validate(value: object) -> bool:
        return value == expected

    return validate


def _one_of(*accepted: object) -> _FieldValidator:
    accepted_values = frozenset(accepted)

    def validate(value: object) -> bool:
        try:
            return value in accepted_values
        except TypeError:
            # A decoded JSON array or object is unhashable, and membership in a
            # frozenset raises instead of answering. An enum validator has to be
            # total over everything json.loads can produce: an unhashable value
            # is simply not one of the accepted ones. Letting the TypeError
            # escape turns a bad_args into an unhandled exception.
            return False

    return validate


_ENFORCE_INT_MAX = 2147483647


def _integer_in_range(
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> _FieldValidator:
    def validate(value: object) -> bool:
        if not isinstance(value, int) or _is_strict_bool(value):
            return False
        if minimum is not None and value < minimum:
            return False
        if maximum is not None and value > maximum:
            return False
        return True

    return validate


def _real_in_range(
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    minimum_inclusive: bool = True,
) -> _FieldValidator:
    def validate(value: object) -> bool:
        if not _is_real_number(value):
            return False
        number = float(value)
        if minimum is not None:
            if minimum_inclusive and number < minimum:
                return False
            if not minimum_inclusive and number <= minimum:
                return False
        if maximum is not None and number > maximum:
            return False
        return True

    return validate


def _reject_numeric_errors(validator: _FieldValidator) -> _FieldValidator:
    def validate(value: object) -> bool:
        try:
            return validator(value)
        except (OverflowError, ValueError):
            return False

    return validate


def _is_i32_list(value: object) -> bool:
    if not isinstance(value, list) or len(value) > 16:
        return False
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            return False
        if item < -2147483648 or item > 2147483647:
            return False
    return True


def _validate_action_cursor_ids(args: dict) -> tuple[bool, str | None]:
    if set(args) != {"net_low", "net_high", "run_token"}:
        return False, "bad_args"
    if not _is_i32_list(args.get("net_low")) or not _is_i32_list(args.get("net_high")):
        return False, "bad_args"
    if len(args["net_low"]) != len(args["net_high"]):
        return False, "bad_args"
    if not _is_string(args.get("run_token")):
        return False, "bad_args"
    return True, None


def _is_real_vector3(value: object) -> bool:
    if not isinstance(value, list) or len(value) != 3:
        return False
    try:
        return all(_is_real_number(component) for component in value)
    except (OverflowError, ValueError):
        return False


def _is_non_empty_string_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(isinstance(item, str) and item != "" for item in value)
    )


def _lower_hex(length: int) -> _FieldValidator:
    def validate(value: object) -> bool:
        return (
            isinstance(value, str)
            and len(value) == length
            and all(character in "0123456789abcdef" for character in value)
        )

    return validate


def _validate_ui_dialog_args(args: dict) -> tuple[bool, str | None]:
    return ui_dialog.validate_command_args(args)


def _validate_camera_path_play_args(args: dict) -> tuple[bool, str | None]:
    return camera_path.validate_command_args(args)


_SAFE_FINITE_REAL = _reject_numeric_errors(_real_in_range())
_SAFE_POSITIVE_REAL = _reject_numeric_errors(
    _real_in_range(minimum=0.0, minimum_inclusive=False)
)
# Mirrors MCPBridge.c TELEMETRY_OBJECT_AT_MAX_RADIUS (object_at: telemetry_read,
# vehicle_prepare_fixture); a test pins the two together.
_SAFE_OBJECT_AT_RADIUS = _reject_numeric_errors(
    _real_in_range(minimum=0.0, maximum=50.0, minimum_inclusive=False)
)
_SAFE_RADIUS_200 = _reject_numeric_errors(
    _real_in_range(minimum=0.0, maximum=200.0, minimum_inclusive=False)
)
_SAFE_NON_NEGATIVE_REAL = _reject_numeric_errors(_real_in_range(minimum=0.0))
_SAFE_UNIT_REAL = _reject_numeric_errors(_real_in_range(minimum=0.0, maximum=1.0))
_SAFE_SIGNED_UNIT_REAL = _reject_numeric_errors(
    _real_in_range(minimum=-1.0, maximum=1.0)
)
# Mirrors server.VEHICLE_CONTROL_MAX_TTL_S and MCPClientBridge.c:114. A test
# keeps the two Python copies equal.
_VEHICLE_CONTROL_MAX_TTL_S = 30.0
# Mirrors MCPWeaponControl in addon/scripts/4_World/MCP_Weapon.c:45-50.
# hold_ttl_s is rejected outside (0, 30], not clamped. The aim cap is pi
# rounded up so math.pi still passes; the override protos name no unit.
WEAPON_RAISE_DEFAULT_TTL_S = 3.0
WEAPON_RAISE_MAX_TTL_S = 30.0
WEAPON_AIM_ABS_MAX = 3.141593
# world_spawn lifetime_s is seconds in (0, 3888000]. Mirrors
# server.WORLD_SPAWN_LIFETIME_MAX_S and SPAWN_LIFETIME_MAX_S in MCPBridge.c; a
# test keeps the three equal.
_WORLD_SPAWN_LIFETIME_MAX_S = 3888000.0
_SAFE_SPAWN_LIFETIME = _reject_numeric_errors(
    _real_in_range(
        minimum=0.0,
        maximum=_WORLD_SPAWN_LIFETIME_MAX_S,
        minimum_inclusive=False,
    )
)
# 165a: a scene_id is 1 to SCENE_ID_MAX_CHARS characters from A-Z a-z 0-9 _ -.
# Mirrors SCENE_ID_MAX_CHARS and IsValidSceneId in MCPBridge.c; a test keeps the
# two rules equal.
SCENE_ID_MAX_CHARS = 64
_SCENE_ID_PATTERN = re.compile(rf"[A-Za-z0-9_-]{{1,{SCENE_ID_MAX_CHARS}}}")


def is_scene_id(value: object) -> bool:
    return isinstance(value, str) and _SCENE_ID_PATTERN.fullmatch(value) is not None


# Expansion AI adapter wire shapes (plan 3.1/4): flat waypoint triples.
AI_GROUP_COUNT_MAX = 8
AI_GROUP_WAYPOINTS_MAX = 32
AI_BEHAVIOURS = frozenset({"HOLD", "ONCE", "LOOP", "ROAM"})
_SPAWN_TOKEN_PATTERN = re.compile(r"[0-9a-f]{32}")
_LOADOUT_PATTERN = re.compile(r"[A-Za-z0-9_.-]{0,64}")


def _is_spawn_token(value: object) -> bool:
    return isinstance(value, str) and _SPAWN_TOKEN_PATTERN.fullmatch(value) is not None


def _is_ai_short_name(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 64


def _is_loadout_name(value: object) -> bool:
    return isinstance(value, str) and _LOADOUT_PATTERN.fullmatch(value) is not None


def _is_waypoints(value: object) -> bool:
    if (
        not isinstance(value, list)
        or len(value) % 3 != 0
        or len(value) > AI_GROUP_WAYPOINTS_MAX * 3
    ):
        return False
    try:
        return all(_is_real_number(item) for item in value)
    except (OverflowError, ValueError):
        return False


def _is_order_waypoints(value: object) -> bool:
    # An order replaces the route, so an empty list is not a valid order:
    # it would clear the waypoints and keep the old destination.
    return _is_waypoints(value) and len(value) >= 3


# 7f5d: the world_spawn_batch tool takes 1 to SPAWN_BATCH_ITEMS_MAX items and
# sends them as commands of 1 to SPAWN_BATCH_PER_TICK_MAX items each, every one
# created in the server tick that dispatches it. Only the per-command bound
# reaches the wire; it mirrors SPAWN_BATCH_PER_TICK_MAX in MCPBridge.c, and a
# test keeps the two equal.
SPAWN_BATCH_ITEMS_MAX = 200
SPAWN_BATCH_PER_TICK_MAX = 50
# A batch item's rotation is an Enforce int (CreateObjectEx's RF_* flags).
SPAWN_ROTATION_MIN = -2147483648
SPAWN_ROTATION_MAX = 2147483647
_SPAWN_BATCH_ITEM_REQUIRED = frozenset({"type", "pos", "flags", "rotation"})
_SPAWN_BATCH_ITEM_OPTIONAL = frozenset({"ground", "ypr", "ypr_set"})
_IS_SPAWN_ROTATION = _integer_in_range(
    minimum=SPAWN_ROTATION_MIN, maximum=SPAWN_ROTATION_MAX
)


def _is_spawn_batch_item(value: object) -> bool:
    # One item as the world_spawn_batch tool sends it: world_spawn's four keys,
    # ground only as true (y given as null, resolved by the bridge), and ypr with
    # ypr_set true, or neither, on an item whose rotation is 0. The bridge reads
    # an absent key as 0 or false (fb-20260930-065425-8779).
    if not isinstance(value, dict):
        return False
    keys = set(value)
    if not _SPAWN_BATCH_ITEM_REQUIRED.issubset(keys):
        return False
    if keys - _SPAWN_BATCH_ITEM_REQUIRED - _SPAWN_BATCH_ITEM_OPTIONAL:
        return False
    if not _is_non_empty_string(value["type"]) or not _is_real_vector3(value["pos"]):
        return False
    if not _is_spawn_flags(value["flags"]) or not _IS_SPAWN_ROTATION(value["rotation"]):
        return False
    if "ground" in value and not _is_true(value["ground"]):
        return False
    if ("ypr" in value) != ("ypr_set" in value):
        return False
    if "ypr" in value:
        if not _is_true(value["ypr_set"]) or not _is_real_vector3(value["ypr"]):
            return False
        if value["rotation"] != 0:
            return False
    return True


def _is_spawn_batch_items(value: object) -> bool:
    # One command's items: the tool sends a longer list as several commands.
    return (
        isinstance(value, list)
        and 1 <= len(value) <= SPAWN_BATCH_PER_TICK_MAX
        and all(_is_spawn_batch_item(item) for item in value)
    )


def _is_real_list(length: int) -> _FieldValidator:
    def validate(value: object) -> bool:
        if not isinstance(value, list) or len(value) != length:
            return False
        try:
            return all(_is_real_number(item) for item in value)
        except (OverflowError, ValueError):
            return False

    return validate


def _is_time_multiplier(value: object) -> bool:
    # world_time_set: -1 keeps the current multiplier, anything else is 0..64.
    try:
        if not _is_real_number(value):
            return False
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return number == -1.0 or 0.0 <= number <= 64.0


def _is_spawn_flags(value: object) -> bool:
    # The same ECE mask policy the world_spawn tool applies (core).
    return (
        isinstance(value, int)
        and not _is_strict_bool(value)
        and is_allowed_spawn_flags(value)
    )


def _is_handbrake(value: object) -> bool:
    # vehicle_control sends the handbrake as 0.0 or 1.0, never in between.
    try:
        return _is_real_number(value) and float(value) in (0.0, 1.0)
    except (OverflowError, ValueError):
        return False


_WEATHER_LEVELS = frozenset({"overcast", "rain", "fog"})
_WEATHER_LEVEL_FLAGS = frozenset(f"{level}_set" for level in _WEATHER_LEVELS)
_WEATHER_TIMES = frozenset({"time", "min_duration"})


def _validate_world_weather_set_args(args: dict) -> tuple[bool, str | None]:
    # time and min_duration always travel, plus at least one level: the rule
    # world_weather_set applies before it calls the bridge (no_weather_fields).
    # Each level travels with its <level>_set flag, true, and neither without
    # the other: the bridge reads an absent key as 0 or false, so the flag is
    # what says a level was given (fb-20260930-065425-8779).
    # "At least one of three" is not a variant, so it is spelled out here.
    keys = set(args)
    if (
        keys - _WEATHER_LEVELS - _WEATHER_LEVEL_FLAGS - _WEATHER_TIMES
        or not _WEATHER_TIMES <= keys
    ):
        return False, "bad_args"
    levels = keys & _WEATHER_LEVELS
    if not levels:
        return False, "bad_args"
    if keys & _WEATHER_LEVEL_FLAGS != {f"{level}_set" for level in levels}:
        return False, "bad_args"
    if not all(_is_true(args[f"{level}_set"]) for level in levels):
        return False, "bad_args"
    if not all(_SAFE_UNIT_REAL(args[level]) for level in levels):
        return False, "bad_args"
    if not all(_SAFE_NON_NEGATIVE_REAL(args[field]) for field in _WEATHER_TIMES):
        return False, "bad_args"
    return True, None


def _is_focus_distance(value: object) -> bool:
    return camera_path.focus_distance(value) is not None


def _is_focus_blur(value: object) -> bool:
    return camera_path.focus_blur(value) is not None


def _camera_variant(mode: str, *vectors: str, focus: bool = False) -> _SchemaVariant:
    # One camera_set shape per cam_mode the tool emits; fov and settle_ticks
    # travel with every one of them. focus is the camera_set_focus shape
    # (702f): the same plus the five CGame.OverrideDOF values, always together.
    validators: dict[str, _FieldValidator] = {
        "cam_mode": _equal_to(mode),
        "fov": _SAFE_NON_NEGATIVE_REAL,
        # 0 keeps the bridge default of three ticks. 600 is 30 s of settle.
        "settle_ticks": _integer_in_range(minimum=0, maximum=600),
    }
    for field in vectors:
        validators[field] = _is_real_list(12) if field == "cam_matrix" else _is_real_vector3
    required: tuple[str, ...] = ("cam_mode", *vectors, "fov", "settle_ticks")
    if focus:
        # The tool's check, camera_path.focus_distance and focus_blur: at most
        # 1e9 and kept by the bridge's 32-bit float, not just finite here.
        required = (
            *required,
            "focus_distance",
            "focus_blur",
            "focus_length",
            "focus_length_near",
            "focus_depth_offset",
        )
        validators["focus_distance"] = _is_focus_distance
        validators["focus_blur"] = _is_focus_blur
        validators["focus_length"] = _is_focus_blur
        validators["focus_length_near"] = _is_focus_blur
        validators["focus_depth_offset"] = _is_focus_blur
    return _schema_variant(required=required, validators=validators)


_SAFE_INPUT_TRIGGER_HOLD = _reject_numeric_errors(
    _real_in_range(
        minimum=0.0, maximum=INPUT_TRIGGER_HOLD_MAX_S, minimum_inclusive=False
    )
)
_SAFE_INPUT_TRIGGER_TTL = _reject_numeric_errors(
    _real_in_range(
        minimum=0.0, maximum=INPUT_TRIGGER_PRESS_MAX_TTL_S, minimum_inclusive=False
    )
)


def _input_trigger_variant(edge: str) -> _SchemaVariant:
    # One exact shape per edge, four in all, and no optional key: hold_s
    # travels only with the hold edge and hold_ttl_s only with the press edge,
    # because the bridge reads an absent key as 0 and refuses that 0
    # (fb-20260930-065425-8779). trigger_kind is always key: kind=input goes
    # out on input_override (fb-20261225-120009-4a2a).
    required = ["trigger_kind", "trigger_edge", "trigger_entry", "dik"]
    validators: dict[str, _FieldValidator] = {
        "trigger_kind": _equal_to("key"),
        "trigger_edge": _equal_to(edge),
        "trigger_entry": _one_of(*INPUT_TRIGGER_ENTRIES),
        "dik": _integer_in_range(minimum=0, maximum=INPUT_TRIGGER_DIK_MAX),
    }
    if edge == "hold":
        required.append("hold_s")
        validators["hold_s"] = _SAFE_INPUT_TRIGGER_HOLD
    elif edge == "press":
        required.append("hold_ttl_s")
        validators["hold_ttl_s"] = _SAFE_INPUT_TRIGGER_TTL
    return _schema_variant(required=tuple(required), validators=validators)


def _is_input_override_names(value: object) -> bool:
    # At least one UAInput action name, each the same printable ASCII as
    # input_describe. No cap on how many actions one call names.
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(is_printable_input_name(item) for item in value)
    )


def _is_input_override_values(value: object) -> bool:
    # One finite number per action, never a bool; no cap on the value.
    if not isinstance(value, list) or len(value) == 0:
        return False
    try:
        return all(_is_real_number(item) for item in value)
    except (OverflowError, ValueError):
        return False


def _input_override_variant(edge: str) -> _SchemaVariant:
    # trigger_edge is click, hold, press or release; release names no action.
    # hold_s travels only with the hold edge and hold_ttl_s only with the
    # press edge (fb-20260930-065425-8779). input_names and input_values are
    # parallel; their equal, non-zero length is checked by
    # _input_override_rules after the variant matches.
    required = ["trigger_edge"]
    validators: dict[str, _FieldValidator] = {"trigger_edge": _equal_to(edge)}
    if edge != "release":
        required += ["input_names", "input_values"]
        validators["input_names"] = _is_input_override_names
        validators["input_values"] = _is_input_override_values
    if edge == "hold":
        required.append("hold_s")
        validators["hold_s"] = _SAFE_INPUT_TRIGGER_HOLD
    elif edge == "press":
        required.append("hold_ttl_s")
        validators["hold_ttl_s"] = _SAFE_INPUT_TRIGGER_TTL
    return _schema_variant(required=tuple(required), validators=validators)


def _input_override_rules(args: dict) -> tuple[bool, str | None]:
    if args.get("trigger_edge") == "release":
        return True, None
    names = args.get("input_names")
    values = args.get("input_values")
    if not isinstance(names, list) or not isinstance(values, list):
        return False, "bad_args"
    if len(names) == 0 or len(names) != len(values):
        return False, "bad_args"
    return True, None


# input_override_server is the server half of input_trigger(kind="input")
# (fb-20261225-120009-4a2a, fb-20261130-144941-5f39). Only press and release:
# press carries the actions and their TTL, release only names the player.
# uid is the player ResolvePlayer names; empty is the first human.
INPUT_OVERRIDE_SERVER_EDGES = ("press", "release")


def _input_override_server_variant(edge: str) -> _SchemaVariant:
    required = ["trigger_edge", "uid"]
    validators: dict[str, _FieldValidator] = {
        "trigger_edge": _equal_to(edge),
        "uid": _is_string,
    }
    if edge == "press":
        required += ["input_names", "input_values", "hold_ttl_s"]
        validators["input_names"] = _is_input_override_names
        validators["input_values"] = _is_input_override_values
        validators["hold_ttl_s"] = _SAFE_INPUT_TRIGGER_TTL
    return _schema_variant(required=tuple(required), validators=validators)


# player_move bounds come from player_move.py, which mirrors MCPPlayerMoveControl
# (addon/scripts/4_World/MCP_PlayerMove.c); a test keeps the copies equal.
_SAFE_PLAYER_MOVE_HOLD = _reject_numeric_errors(
    _real_in_range(minimum=0.0, maximum=player_move.HOLD_MAX_S, minimum_inclusive=False)
)
_SAFE_PLAYER_MOVE_TTL = _reject_numeric_errors(
    _real_in_range(
        minimum=0.0, maximum=player_move.PRESS_MAX_TTL_S, minimum_inclusive=False
    )
)
_SAFE_PLAYER_MOVE_ANGLE = _reject_numeric_errors(
    _real_in_range(
        minimum=-player_move.ANGLE_ABS_MAX_DEG, maximum=player_move.ANGLE_ABS_MAX_DEG
    )
)
_SAFE_PLAYER_MOVE_RADIUS = _reject_numeric_errors(
    _real_in_range(
        minimum=player_move.ARRIVE_RADIUS_MIN_M, maximum=player_move.ARRIVE_RADIUS_MAX_M
    )
)


def _is_player_move_speed(value: object) -> bool:
    # 1.0, 2.0 or 3.0 (walk, jog, sprint), never a bool: True == 1.0 in Python.
    try:
        return _is_real_number(value) and float(value) in player_move.SPEEDS.values()
    except (OverflowError, ValueError):
        return False


def _is_player_move_heading(value: object) -> bool:
    # A compass heading in degrees, 0 included and 360 excluded.
    try:
        if not _is_real_number(value):
            return False
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return 0.0 <= number < player_move.HEADING_MAX_DEG


def _player_move_variant(phase: str, direction: str | None) -> _SchemaVariant:
    # One exact shape per phase and direction, seven in all, and no optional
    # key: release carries the phase alone; hold carries hold_s and press
    # hold_ttl_s; angle carries angle_deg, heading carries heading and to
    # carries to and radius. The bridge reads an absent key as 0, so no value
    # travels without the phase or direction that reads it
    # (fb-20260930-065425-8779).
    if phase == "release":
        return _schema_variant(required=("mode",), validators={"mode": _equal_to("release")})
    required = ["mode", "speed", "direction"]
    validators: dict[str, _FieldValidator] = {
        "mode": _equal_to(phase),
        "speed": _is_player_move_speed,
        "direction": _equal_to(direction),
    }
    if phase == "hold":
        required.append("hold_s")
        validators["hold_s"] = _SAFE_PLAYER_MOVE_HOLD
    else:
        required.append("hold_ttl_s")
        validators["hold_ttl_s"] = _SAFE_PLAYER_MOVE_TTL
    if direction == "angle":
        required.append("angle_deg")
        validators["angle_deg"] = _SAFE_PLAYER_MOVE_ANGLE
    elif direction == "heading":
        required.append("heading")
        validators["heading"] = _is_player_move_heading
    else:
        required += ["to", "radius"]
        validators["to"] = _is_real_vector3
        validators["radius"] = _SAFE_PLAYER_MOVE_RADIUS
    return _schema_variant(required=tuple(required), validators=validators)


# bot_start allowlist. Names match EActions in 1.30 Bot.c transitions.
# PLAYER_BOT_STOP_CURRENT and PLAYER_BOT_TEST_SWAP_C2H are not startable.
# The four vanilla inventory actions in BOT_START_INVENTORY_ACTIONS are
# excluded (6b52): they raise vanilla script exceptions on a server dummy.
BOT_TTL_MAX_S = 30.0
BOT_START_ACTIONS = (
    "PLAYER_BOT_RANDOMIZE_STANCE",
    "PLAYER_BOT_RANDOMIZE_MOVEMENT",
    "PLAYER_BOT_SPAM_USER_ACTIONS",
    "PLAYER_BOT_TEST_SPAWN_OPEN",
    "PLAYER_BOT_TEST_SPAWN_OPEN_DESTROY",
    "PLAYER_BOT_TEST_SPAWN_OPEN_EAT",
)
BOT_START_INVENTORY_ACTIONS = (
    "PLAYER_BOT_TEST_ATTACH_AND_DROP_CYCLE",
    "PLAYER_BOT_TEST_ITEM_MOVE_BACK_AND_FORTH",
    "PLAYER_BOT_TEST_SWAP_G2H",
    "PLAYER_BOT_TEST_SWAP_INTERNAL",
)
# actor_emote's closed catalog (36fa): each name is an EmoteConstants id of the
# same name, lowercase, that exists in 1.29 and 1.30 (constants.c:366-409), in
# id order. Not the suicide emote (it kills the player) nor the debug id, nor
# vomit (its EmoteStartOverride queues the vomit symptom, in both versions) or
# surrender (in 1.30 it only changes the surrender state, so no callback; in
# 1.29 it plays its own in and out callbacks and changes the state and the
# hands; in both IsEmotePlaying() then reads the state, so every later emote
# would be refused). MCPClientBridge.c ActorEmoteId has the cites and refuses
# any other name too. end is not an id: it ends the playing emote.
ACTOR_EMOTES = (
    "greeting",
    "sos",
    "heart",
    "taunt",
    "lyingdown",
    "tauntkiss",
    "facepalm",
    "tauntelbow",
    "thumb",
    "throat",
    "dance",
    "campfire",
    "sita",
    "sitb",
    "thumbdown",
    "dabbing",
    "timeout",
    "clap",
    "point",
    "silent",
    "salute",
    "rps",
    "watching",
    "hold",
    "listening",
    "pointself",
    "lookatme",
    "tauntthink",
    "move",
    "down",
    "come",
    "rps_r",
    "rps_p",
    "rps_s",
    "nod",
    "shake",
    "shrug",
)
ACTOR_EMOTE_END = "end"
# wait_s, the seconds the client job watches m_bEmoteIsPlaying. Mirrored by
# ACTOR_EMOTE_WAIT_MIN_S and ACTOR_EMOTE_WAIT_MAX_S in MCPClientBridge.c.
ACTOR_EMOTE_WAIT_MIN_S = 0.5
ACTOR_EMOTE_WAIT_MAX_S = 30.0
# The tool waits at least wait_s plus this for the answer, as player_move
# waits hold_s plus HOLD_SLACK_S.
ACTOR_EMOTE_WAIT_SLACK_S = 5.0
# survivor_drive heading bound, compass degrees either way, as infected_drive's.
# Mirrored by SURVIVOR_DRIVE_HEADING_ABS_MAX_DEG in MCPBridge.c.
SURVIVOR_DRIVE_HEADING_ABS_MAX_DEG = 360.0
# Verbs an older PBO must never be handed. Admission and delivery both require
# a fresh accredited server census that names the command and the current
# arg-contract hash.
_CAPABILITY_ADMISSION_COMMANDS = frozenset({
    "player_kill",
    "player_set_stance",
    "bot_start",
    "bot_stop",
    "object_resolve",
    "object_set_health",
    "action_cursor_ids",
    "hands_attach",
    "loadout_get",
    "loadout_apply",
    "loadout_clear",
    "server_perf",
    "nav_path_query",
    "players_kinematics",
    "players_los_cone",
    "loot_los_cone",
    # weapon_load (#547): a new verb, so a stale PBO must be refused by its
    # census (bridge_capability_missing), not by unknown_command after an id.
    "weapon_load",
    # input_override_server: the server half of input_trigger(kind="input")
    # (fb-20261225-120009-4a2a); a server that does not announce it refuses
    # it like any other unannounced server verb.
    "input_override_server",
    "players_visibility",
    "world_spawn_batch",
    "scene_entities",
    "scene_clear",
    "survivor_drive",
    "survivor_drive_release",
    "ai_group_order",
    "ai_group_release",
    "ai_group_spawn",
    "ai_group_state",
    "ai_emote",
})
# Expansion AI adapter verbs (plan 2.2): the specific refusal replaces the
# generic missing-verb one for these, after the common census and ach guards.
# ai_group_state is a read: it is admitted by census/ach/verb/xai only and
# never by the lease-close gate below (it reads residues without a lease).
_EXPANSION_ADMISSION_COMMANDS = frozenset({
    "ai_group_order",
    "ai_group_release",
    "ai_group_spawn",
    "ai_group_state",
    "ai_emote",
})
# New adapter mutations are gated on real lease-close support (plan 5.1):
# while no peer announces lease_close they stay inert. Internal releases
# keep their own destination authority and are not new mutations. Each
# adapter PR adds its mutation verb here when it ships its dispatch.
_EXPANSION_NEW_MUTATION_COMMANDS = frozenset({
    "ai_group_order",
    "ai_group_spawn",
    "ai_emote",
})
_XAI_HASH = re.compile(r"\A[0-9a-f]{16}\Z")
# Client verbs an older PBO must not be handed, each with the error it is
# refused with. Checked on the census of the client bound to the run (no
# server arg-contract hash) at enqueue, after the binding fence, and again at
# delivery. With no client bound the fence answers first (legacy_unbound in
# the plain case), so these codes mean a bound client whose census does not
# name the verb, is stale or comes from another instance. action_hold
# keeps the hold_not_supported its tool publishes; any other verb is refused
# with the server census code, bridge_capability_missing. The internal
# camera_path_release of an abandoned play skips the live lease, not this check.
_CLIENT_ANNOUNCED_COMMANDS: dict[str, str] = {
    "action_hold": "hold_not_supported",
    "actor_emote": "bridge_capability_missing",
    "camera_path_play": "bridge_capability_missing",
    "camera_path_release": "bridge_capability_missing",
    "camera_set_focus": "bridge_capability_missing",
    "chat_read": "bridge_capability_missing",
    "client_perf": "bridge_capability_missing",
    "gameplay_state": "bridge_capability_missing",
    "hud_set": "bridge_capability_missing",
    # input_trigger(kind="input") only: a 2.0 addon keeps kind=key.
    "input_override": "bridge_capability_missing",
    "player_respawn_survivor": "bridge_capability_missing",
    "player_view_set": "bridge_capability_missing",
    "ui_map_set": "bridge_capability_missing",
    "ui_menu_set": "bridge_capability_missing",
    "ui_pause": "bridge_capability_missing",
    "dev_free_camera_set": "bridge_capability_missing",
}
# A verb whose census must also name the command that stops it: a client that
# could not be sent camera_path_release is not handed a play (d026).
_CLIENT_ANNOUNCED_WITH: dict[str, str] = {
    "camera_path_play": "camera_path_release",
}


def _requires_capability_admission(cmd: str, args: object) -> bool:
    # A world_spawn that names a scene is admitted like a new verb (165a): an
    # older PBO would create the object and never register it, and only the
    # arg-contract hash tells the two world_spawn bridges apart.
    # The same holds for an inventory_give that sets ammo (fix-forward of
    # #455): an older PBO reads the command without ammo/ammo_set, creates the
    # item and never applies the count. A plain inventory_give stays
    # compatible with an older PBO.
    if cmd in _CAPABILITY_ADMISSION_COMMANDS:
        return True
    if not isinstance(args, Mapping):
        return False
    if cmd == "world_spawn":
        return "scene_id" in args
    if cmd == "inventory_give":
        return "ammo" in args or "ammo_set" in args
    # A scene_raycast that excludes a player by uid (#519): an older PBO reads
    # ignore="player" without uid and excludes the first player it finds, or
    # answers ok for a uid that is not connected. Only the arg-contract hash
    # tells it from this bridge. ignore="" excludes no one on either bridge.
    if cmd == "scene_raycast":
        return args.get("ignore") == "player"
    return False


# Owner cleanup may deliver these without a live lease. Nothing else internal
# skips the authority check.
_OWNER_CLEANUP_COMMANDS = frozenset(
    {
        "vehicle_release",
        "bot_stop",
        "player_look_at_release",
        "action_hold_cancel",
        "survivor_drive_release",
        "camera_path_release",
        "ai_group_release",
    }
)


# Expansion AI adapter order validators (plan 3.3): speed travels only
# beside speed_set, as in player_move, so the two variants below share them.
_AI_ORDER_VALIDATORS: dict[str, _FieldValidator] = {
    "group_id": _integer_in_range(minimum=1),
    "behaviour": _one_of(*sorted(AI_BEHAVIOURS)),
    "formation": _is_ai_short_name,
    "waypoints": _is_order_waypoints,
    "speed": _integer_in_range(minimum=1, maximum=3),
    "speed_set": _is_true,
}


# telemetry_read object_at may carry the adapter's mod request. Caps mirror
# MCPBridge.c TELEMETRY_MOD_MAX_CLASSES and TELEMETRY_MOD_MAX_FIELDS. A getter
# is a method call on a live object and telemetry_read takes no lease, so the
# pair is accepted only when it is exactly bridge_mod_args for args["type"].
TELEMETRY_MOD_MAX_FIELDS = 32
TELEMETRY_MOD_MAX_CLASSES = 8
_TELEMETRY_MOD_TYPES = frozenset({"float", "int", "bool", "string"})
_TELEMETRY_MOD_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TELEMETRY_READ_VARIANTS = (
    _schema_variant(
        required=("mode", "type", "pos", "radius"),
        validators={
            "mode": _equal_to("object_at"),
            "type": _is_non_empty_string,
            "pos": _is_real_vector3,
            "radius": _SAFE_OBJECT_AT_RADIUS,
        },
    ),
    _schema_variant(
        required=("mode", "path", "max_lines"),
        validators={
            "mode": _equal_to("fixture_jsonl"),
            "path": _is_string,
            "max_lines": _integer_in_range(),
        },
    ),
)


def _telemetry_mod_identifier(value: object) -> bool:
    return isinstance(value, str) and _TELEMETRY_MOD_IDENT.fullmatch(value) is not None


def _telemetry_mod_request_shape(args: dict) -> bool:
    """Both lists, within the caps, each spec closed. Caps are checked first."""
    classes = args.get("mod_classes")
    fields = args.get("mod_fields")
    if type(classes) is not list or type(fields) is not list:
        return False
    if not 1 <= len(classes) <= TELEMETRY_MOD_MAX_CLASSES:
        return False
    if not 1 <= len(fields) <= TELEMETRY_MOD_MAX_FIELDS:
        return False
    if any(not _telemetry_mod_identifier(name) for name in classes):
        return False
    for spec in fields:
        if type(spec) is not dict:
            return False
        keys = set(spec)
        has_var = "var" in keys
        has_getter = "getter" in keys
        if has_var == has_getter:
            return False
        if keys != {"name", "type", "var"} and keys != {"name", "type", "getter"}:
            return False
        if not _telemetry_mod_identifier(spec.get("name")):
            return False
        if spec.get("type") not in _TELEMETRY_MOD_TYPES:
            return False
        slot = spec.get("var") if has_var else spec.get("getter")
        if not _telemetry_mod_identifier(slot):
            return False
    return True


def _validate_telemetry_read_args(args: dict) -> tuple[bool, str | None]:
    """The closed telemetry_read variants, then an object_at mod request.

    A payload that matches a variant is accepted as before. mod_classes and
    mod_fields travel together or not at all; when they travel they must be
    exactly mod_adapters.bridge_mod_args(args["type"]).
    """
    if not isinstance(args, dict):
        return False, "bad_args"
    keys = set(args)
    if any(_matches_schema_variant(args, keys, variant) for variant in _TELEMETRY_READ_VARIANTS):
        return True, None
    if keys != {"mode", "type", "pos", "radius", "mod_classes", "mod_fields"}:
        return False, "bad_args"
    base = {key: args[key] for key in ("mode", "type", "pos", "radius")}
    if not _matches_schema_variant(base, set(base), _TELEMETRY_READ_VARIANTS[0]):
        return False, "bad_args"
    if not _telemetry_mod_request_shape(args):
        return False, "bad_args"
    expected = mod_adapters.bridge_mod_args(args.get("type"))
    if expected is None:
        return False, "bad_args"
    if args["mod_classes"] != expected["mod_classes"] or args["mod_fields"] != expected["mod_fields"]:
        return False, "bad_args"
    return True, None


# Command schemas keep the authenticated ingress contract in one place. Variants
# preserve alternate payload shapes without duplicating command dispatch logic.
_COMMAND_ARG_SCHEMAS: dict[str, _CommandSchema] = {
    "gameplay_state": _command_schema(_schema_variant()),
    "ui_pause": _command_schema(_schema_variant()),
    # ui_menu_set (d4b4): menu from the closed table, open a strict bool.
    "ui_menu_set": _command_schema(
        _schema_variant(
            required=("menu", "open"),
            validators={
                "menu": _one_of(*sorted(UI_MENU_NAMES)),
                "open": _is_strict_bool,
            },
        )
    ),
    # ui_map_set (d4b4): scale and center ([x, z] in world metres), each
    # optional, at least one, and no other keys.
    "ui_map_set": _command_schema(
        _schema_variant(
            required=("scale",), validators={"scale": _SAFE_POSITIVE_REAL}
        ),
        _schema_variant(
            required=("center",), validators={"center": _is_real_list(2)}
        ),
        _schema_variant(
            required=("scale", "center"),
            validators={"scale": _SAFE_POSITIVE_REAL, "center": _is_real_list(2)},
        ),
    ),
    "restore_gameplay": _command_schema(_schema_variant()),
    "player_respawn": _command_schema(_schema_variant()),
    "player_respawn_survivor": _command_schema(
        _schema_variant(
            required=("survivor_type",),
            validators={"survivor_type": is_vanilla_survivor_type},
        )
    ),
    "key_press": _command_schema(
        _schema_variant(
            required=("dik",),
            validators={"dik": _integer_in_range(minimum=0)},
        )
    ),
    "input_describe": _command_schema(
        _schema_variant(
            required=("name",),
            validators={"name": is_printable_input_name},
        )
    ),
    # key x {click, release, hold, press}: see _input_trigger_variant.
    "input_trigger": _command_schema(
        *(_input_trigger_variant(edge) for edge in INPUT_TRIGGER_EDGES)
    ),
    # {click, hold, press, release}: see _input_override_variant.
    "input_override": _command_schema(
        *(_input_override_variant(edge) for edge in INPUT_TRIGGER_EDGES)
    ),
    # {press, release} on the server: see _input_override_server_variant.
    "input_override_server": _command_schema(
        *(_input_override_server_variant(edge) for edge in INPUT_OVERRIDE_SERVER_EDGES)
    ),
    "vehicle_trace": _command_schema(
        _schema_variant(
            required=(
                "mode",
                "trace_id",
                "cursor",
                "limit",
                "sample_hz",
                "max_samples",
            ),
            validators={
                "mode": _one_of("start", "status", "stop", "read", "clear", "dump"),
                "trace_id": _lower_hex(32),
                "cursor": _integer_in_range(minimum=0),
                "limit": _integer_in_range(minimum=1, maximum=64),
                "sample_hz": _integer_in_range(minimum=20, maximum=60),
                "max_samples": _integer_in_range(minimum=2, maximum=8192),
            },
        )
    ),
    # release, and {hold, press} x {angle, heading, to}: see _player_move_variant.
    "player_move": _command_schema(
        _player_move_variant("release", None),
        *(
            _player_move_variant(phase, direction)
            for phase in ("hold", "press")
            for direction in player_move.DIRECTIONS
        ),
    ),
    # Every key travels in every mode, like vehicle_trace. The bounds mirror
    # MCPPlayerTrace (addon/scripts/4_World/MCP_PlayerTrace.c) through
    # player_trace.py.
    "player_trace": _command_schema(
        _schema_variant(
            required=(
                "mode",
                "trace_id",
                "cursor",
                "limit",
                "sample_hz",
                "max_samples",
            ),
            validators={
                "mode": _one_of(*sorted(player_trace.TRACE_MODES)),
                "trace_id": _lower_hex(32),
                "cursor": _integer_in_range(minimum=0),
                "limit": _integer_in_range(
                    minimum=player_trace.LIMIT_MIN, maximum=player_trace.LIMIT_MAX
                ),
                "sample_hz": _integer_in_range(
                    minimum=player_trace.SAMPLE_HZ_MIN,
                    maximum=player_trace.SAMPLE_HZ_MAX,
                ),
                "max_samples": _integer_in_range(
                    minimum=player_trace.MAX_SAMPLES_MIN,
                    maximum=player_trace.MAX_SAMPLES_MAX,
                ),
            },
        )
    ),
    # Any CarScript classname is accepted; non-vehicles fail in the bridge
    # after CarScript.Cast.
    "vehicle_prepare_fixture": _command_schema(
        _schema_variant(
            required=("mode", "type", "pos", "radius"),
            validators={
                "mode": _equal_to("object_at"),
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "radius": _SAFE_OBJECT_AT_RADIUS,
            },
        )
    ),
    # World bounds require GetWorldSize in the bridge; non-finite coordinates
    # are rejected here before they can reach the consumer.
    "surface_query": _command_schema(
        _schema_variant(
            required=("x", "z"),
            validators={
                "x": _SAFE_FINITE_REAL,
                "z": _SAFE_FINITE_REAL,
            },
        )
    ),
    # B2 min (fb-20261028-131048-091a): uid is required and non-empty for
    # every player mutation. An empty or missing uid used to fall through
    # ResolvePlayer to the first human in the bridge; the daemon now refuses
    # it here, before anything is queued for the bridge. player_kill already
    # had this shape.
    "player_teleport": _command_schema(
        _schema_variant(
            required=("pos", "uid"),
            validators={
                "uid": _is_uid,
                "pos": _is_real_vector3,
            },
        )
    ),
    # uid selects the player as for player_teleport. full and godmode always
    # travel, as JSON booleans: the bridge reads an absent key as false
    # (fb-20260930-065425-8779), which would be the heal without the refill or
    # vanilla damage instead of the choice the caller made.
    "player_heal": _command_schema(
        _schema_variant(
            required=("full", "uid"),
            validators={
                "full": _is_strict_bool,
                "uid": _is_uid,
            },
        )
    ),
    "player_godmode": _command_schema(
        _schema_variant(
            required=("godmode", "uid"),
            validators={
                "godmode": _is_strict_bool,
                "uid": _is_uid,
            },
        )
    ),
    "player_set_stance": _command_schema(
        _schema_variant(
            required=("uid", "stance", "recover"),
            validators={
                "uid": _is_uid,
                "stance": _one_of("erect", "crouch", "prone"),
                "recover": _is_strict_bool,
            },
        )
    ),
    # uid is the whole argument. An empty string is not a player, and an extra
    # key must not fall through to another body.
    "player_kill": _command_schema(
        _schema_variant(
            required=("uid",),
            validators={"uid": _is_uid},
        )
    ),
    "bot_start": _command_schema(
        _schema_variant(
            required=("object_id", "action", "bot_ttl_s"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "action": _one_of(*BOT_START_ACTIONS),
                "bot_ttl_s": _reject_numeric_errors(
                    _real_in_range(
                        minimum=0.0,
                        maximum=BOT_TTL_MAX_S,
                        minimum_inclusive=False,
                    )
                ),
            },
        )
    ),
    "bot_stop": _command_schema(
        _schema_variant(
            required=("object_id",),
            validators={"object_id": _integer_in_range(minimum=1)},
        )
    ),
    # heading and speed each travel with their _set flag, true: the bridge reads
    # an absent key as 0 or false (fb-20260930-065425-8779).
    "infected_drive": _command_schema(
        _schema_variant(
            required=("type", "pos", "heading", "heading_set", "speed", "speed_set"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "heading": _reject_numeric_errors(
                    _real_in_range(minimum=-360.0, maximum=360.0)
                ),
                "heading_set": _is_true,
                "speed": _reject_numeric_errors(
                    _real_in_range(minimum=0.0, maximum=5.0)
                ),
                "speed_set": _is_true,
            },
        ),
        _schema_variant(
            required=("type", "pos", "mode"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "mode": _equal_to("release"),
            },
        ),
    ),
    # survivor_drive (c801): a registry survivor. A drive carries heading and
    # speed, each with its _set flag true, as infected_drive; speed is the
    # OverrideMovementSpeed value of walk, jog or sprint. A release carries
    # mode alone.
    "survivor_drive": _command_schema(
        _schema_variant(
            required=("object_id", "heading", "heading_set", "speed", "speed_set"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "heading": _reject_numeric_errors(
                    _real_in_range(
                        minimum=-SURVIVOR_DRIVE_HEADING_ABS_MAX_DEG,
                        maximum=SURVIVOR_DRIVE_HEADING_ABS_MAX_DEG,
                    )
                ),
                "heading_set": _is_true,
                "speed": _is_player_move_speed,
                "speed_set": _is_true,
            },
        ),
        _schema_variant(
            required=("object_id", "mode"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "mode": _equal_to("release"),
            },
        ),
    ),
    # Without phase the command reads the source; a write carries phase and
    # phase_set true, and one without the other is refused: the bridge reads an
    # absent key as 0 or false, so only the flag can ask for a write
    # (fb-20260930-065425-8779). The object_id variants target by the
    # world_spawn registry instead of classname near pos (fb-20260824-133301-ecf5).
    "object_anim": _command_schema(
        _schema_variant(
            required=("type", "pos", "source"),
            validators={
                "type": _is_non_empty_string,
                "source": _is_non_empty_string,
                "pos": _is_real_vector3,
            },
        ),
        _schema_variant(
            required=("type", "pos", "source", "phase", "phase_set"),
            validators={
                "type": _is_non_empty_string,
                "source": _is_non_empty_string,
                "pos": _is_real_vector3,
                "phase": _SAFE_FINITE_REAL,
                "phase_set": _is_true,
            },
        ),
        _schema_variant(
            required=("object_id", "source"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "source": _is_non_empty_string,
            },
        ),
        _schema_variant(
            required=("object_id", "source", "phase", "phase_set"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "source": _is_non_empty_string,
                "phase": _SAFE_FINITE_REAL,
                "phase_set": _is_true,
            },
        ),
    ),
    # object_anim's two target shapes with a required mode and no phase: an
    # absent mode never means a write (MCPBridge.c DispatchVehicleDoor).
    "vehicle_door": _command_schema(
        _schema_variant(
            required=("object_id", "source", "mode"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "source": _is_non_empty_string,
                "mode": _one_of("read", "open", "close"),
            },
        ),
        _schema_variant(
            required=("type", "pos", "source", "mode"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "source": _is_non_empty_string,
                "mode": _one_of("read", "open", "close"),
            },
        ),
    ),
    "inventory_give": _command_schema(
        _schema_variant(
            required=("classname", "dest"),
            optional=("uid",),
            validators={
                "uid": _is_string,
                "classname": _is_non_empty_string,
                "dest": _one_of("hands", "inventory"),
            },
        ),
        _schema_variant(
            required=("classname", "dest", "ammo", "ammo_set"),
            optional=("uid",),
            validators={
                "uid": _is_string,
                "classname": _is_non_empty_string,
                "dest": _one_of("hands", "inventory"),
                # Enforce int is 32-bit signed: a larger count never reaches
                # the deserializer.
                "ammo": _integer_in_range(minimum=0, maximum=_ENFORCE_INT_MAX),
                "ammo_set": _is_true,
            },
        ),
    ),
    "inventory_attach": _command_schema(
        _schema_variant(
            required=("object_id", "classname", "dest", "slot"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "classname": _is_non_empty_string,
                "dest": _equal_to("attachment"),
                "slot": _is_non_empty_string,
            },
        ),
        _schema_variant(
            required=("type", "pos", "classname", "dest", "slot"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "classname": _is_non_empty_string,
                "dest": _equal_to("attachment"),
                "slot": _is_non_empty_string,
            },
        ),
        _schema_variant(
            required=("object_id", "classname", "dest"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "classname": _is_non_empty_string,
                "dest": _equal_to("cargo"),
            },
        ),
        _schema_variant(
            required=("type", "pos", "classname", "dest"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "classname": _is_non_empty_string,
                "dest": _equal_to("cargo"),
            },
        ),
    ),
    # object_resolve registers one existing object. Radius is finite, in (0, 50].
    "object_resolve": _command_schema(
        _schema_variant(
            required=("type", "pos", "radius"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "radius": _reject_numeric_errors(
                    _real_in_range(minimum=0.0, maximum=50.0, minimum_inclusive=False)
                ),
            },
        )
    ),
    "object_inspect": _command_schema(
        _schema_variant(
            required=("type", "pos", "want"),
            validators={
                "type": _is_non_empty_string,
                "want": _is_non_empty_string_list,
                "pos": _is_real_vector3,
            },
        ),
        _schema_variant(
            required=("object_id", "want"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "want": _is_non_empty_string_list,
            },
        ),
    ),
    "object_set_health": _command_schema(
        _schema_variant(
            required=("object_id", "health01"),
            optional=("slot", "zone"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "health01": _SAFE_UNIT_REAL,
                "slot": _is_non_empty_string,
                "zone": _is_non_empty_string,
            },
        ),
        _schema_variant(
            required=("type", "pos", "health01"),
            optional=("slot", "zone"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
                "health01": _SAFE_UNIT_REAL,
                "slot": _is_non_empty_string,
                "zone": _is_non_empty_string,
            },
        ),
    ),
    # Same target shapes as object_inspect, without want. A phase key is refused
    # so this read cannot be confused with object_anim's write.
    "object_doors": _command_schema(
        _schema_variant(
            required=("type", "pos"),
            validators={
                "type": _is_non_empty_string,
                "pos": _is_real_vector3,
            },
        ),
        _schema_variant(
            required=("object_id",),
            validators={"object_id": _integer_in_range(minimum=1)},
        ),
    ),
    # Exact keys keep authenticated socket ingress fail-closed.
    "object_delete": _command_schema(
        _schema_variant(
            required=("object_id",),
            validators={"object_id": _integer_in_range(minimum=1)},
        )
    ),
    # hands_take is predictive: the daemon accepts the request, the client
    # finishes it. uid is required and non-empty (B2 min), same as inventory_give.
    "hands_take": _command_schema(
        _schema_variant(
            required=("object_id",),
            optional=("uid",),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "uid": _is_string,
            },
        )
    ),
    # hands_attach is predictive like hands_take: the held item into one
    # attachment slot of a registered world entity (9608).
    # inventory_move is predictive on authority=client: accepted is not the
    # server read. The result waits until that read matches, or times out.
    # Per-op rules (destination, slot) are applied in validate_command_args,
    # the same rules as the public tool.
    "inventory_move": _command_schema(
        _schema_variant(
            required=("item_object_id", "op"),
            optional=("target_object_id", "slot", "authority", "uid"),
            validators={
                "item_object_id": _integer_in_range(minimum=1),
                "op": _one_of(
                    "to_cargo",
                    "to_attachment",
                    "to_hands",
                    "to_inventory",
                    "combine",
                    "split_half",
                    "split_to_hands",
                ),
                "target_object_id": _integer_in_range(minimum=0),
                "slot": _is_string,
                "authority": _one_of("client", "server"),
                "uid": _is_string,
            },
        )
    ),
    "hands_attach": _command_schema(
        _schema_variant(
            required=("object_id", "slot"),
            optional=("uid",),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "slot": _is_non_empty_string,
                "uid": _is_string,
            },
        )
    ),
    "weapon_state": _command_schema(
        _schema_variant(
            optional=("uid",),
            validators={"uid": _is_string},
        )
    ),
    # weapon_load (issue #547): load and chamber the weapon a player holds.
    # uid is required and is a real uid, never the first human (a load is a
    # mutation, and weapon_state's empty-uid read default must not leak into
    # it). magazine is a classname or absent; ammo travels only with its
    # presence flag, as inventory_give's does (fb-20260930-065425-8779), and 0
    # is a request: an empty magazine and nothing chambered.
    "weapon_load": _command_schema(
        _schema_variant(
            required=("uid",),
            optional=("magazine",),
            validators={
                "uid": _is_uid,
                "magazine": _is_classname,
            },
        ),
        _schema_variant(
            required=("uid", "ammo", "ammo_set"),
            optional=("magazine",),
            validators={
                "uid": _is_uid,
                "magazine": _is_classname,
                # Enforce int is 32-bit signed: a larger count never reaches
                # the deserializer.
                "ammo": _integer_in_range(minimum=0, maximum=_ENFORCE_INT_MAX),
                "ammo_set": _is_true,
            },
        ),
    ),
    # loadout_get / loadout_apply / loadout_clear (fb99, 220f): the target is
    # a connected player by uid (loadout_get only: absent is the first human;
    # apply and clear refuse a missing uid) or a survivor by
    # object_id, never both. The rows always travel: the bridge reads an absent
    # key as no rows (fb-20260930-065425-8779). They are the flat list
    # loadout.py builds. loadout_clear is what the loadout_apply tool sends
    # first for clear_first.
    "loadout_get": _command_schema(
        _schema_variant(
            optional=("uid",),
            validators={"uid": _is_string},
        ),
        _schema_variant(
            required=("object_id",),
            validators={"object_id": _integer_in_range(minimum=1)},
        ),
    ),
    "loadout_apply": _command_schema(
        _schema_variant(
            required=("loadout_items",),
            optional=("uid",),
            validators={
                "loadout_items": loadout.is_wire_items,
                "uid": _is_string,
            },
        ),
        _schema_variant(
            required=("object_id", "loadout_items"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "loadout_items": loadout.is_wire_items,
            },
        ),
    ),
    "loadout_clear": _command_schema(
        _schema_variant(
            optional=("uid",),
            validators={"uid": _is_string},
        ),
        _schema_variant(
            required=("object_id",),
            validators={"object_id": _integer_in_range(minimum=1)},
        ),
    ),
    "notify_players": _command_schema(
        _schema_variant(
            required=("show_time", "title"),
            optional=("detail", "icon", "uid"),
            validators={
                "show_time": _real_in_range(
                    minimum=0.0,
                    minimum_inclusive=False,
                ),
                "title": _is_non_empty_notify_string,
                "detail": _is_notify_string,
                "icon": _is_notify_string,
                "uid": _is_string,
            },
        )
    ),
    "entities_query": _command_schema(
        _schema_variant(
            required=("pos", "radius"),
            optional=("limit",),
            validators={
                "pos": _is_real_vector3,
                "radius": _SAFE_RADIUS_200,
                "limit": _integer_in_range(minimum=1, maximum=128),
            },
        )
    ),
    "ui_tree": _command_schema(
        _schema_variant(
            optional=("path", "limit", "root"),
            validators={
                "path": _is_string,
                "limit": _integer_in_range(minimum=1, maximum=512),
                "root": _is_non_empty_string,
            },
        )
    ),
    "chat_read": _command_schema(
        _schema_variant(
            optional=("marker", "max_lines"),
            validators={
                "marker": _integer_in_range(minimum=0, maximum=2_147_483_647),
                "max_lines": _integer_in_range(minimum=1, maximum=500),
            },
        )
    ),
    "ui_set_text": _command_schema(
        _schema_variant(
            required=("path", "text"),
            optional=("root",),
            validators={
                "path": _is_non_empty_string,
                "text": _is_string,
                "root": _is_non_empty_string,
            },
        )
    ),
    "ui_click": _command_schema(
        _schema_variant(
            required=("path",),
            optional=("button", "mode", "bubble", "root"),
            validators={
                "path": _is_non_empty_string,
                "button": _integer_in_range(minimum=0, maximum=2),
                "mode": _one_of("direct", "complete"),
                "bubble": _is_strict_bool,
                "root": _is_non_empty_string,
            },
        )
    ),
    # This path names a layout file, not a widget. Close carries no path.
    "ui_reload_layout": _command_schema(
        _schema_variant(
            required=("path",),
            optional=("limit",),
            validators={
                "path": _is_non_empty_string,
                "limit": _integer_in_range(minimum=1, maximum=512),
            },
        ),
        _schema_variant(
            required=("mode", "path"),
            optional=("limit",),
            validators={
                "mode": _one_of("reload"),
                "path": _is_non_empty_string,
                "limit": _integer_in_range(minimum=1, maximum=512),
            },
        ),
        _schema_variant(
            required=("mode",),
            optional=("path", "limit"),
            validators={
                "mode": _one_of("close"),
                "path": _equal_to(""),
                "limit": _integer_in_range(minimum=1, maximum=512),
            },
        ),
    ),
    # Focus resolves a widget name through the same path as tree and click.
    "ui_focus": _command_schema(
        _schema_variant(
            required=("path",),
            optional=("root",),
            validators={
                "path": _is_non_empty_string,
                "root": _is_non_empty_string,
            },
        )
    ),
    "ui_dialog": _command_schema(delegated=_validate_ui_dialog_args),
    "action_hold": _command_schema(delegated=_validate_action_hold_args),
    "action_hold_cancel": _command_schema(
        _schema_variant(
            required=("hold_id",),
            validators={"hold_id": _is_non_empty_string},
        )
    ),
    "action_use": _command_schema(
        _schema_variant(
            required=("action",),
            optional=("classname", "pos", "radius"),
            validators={
                "action": _is_non_empty_string,
                "classname": _is_string,
                "pos": _is_real_vector3,
                "radius": _SAFE_RADIUS_200,
            },
        )
    ),
    "action_use_target": _command_schema(
        _schema_variant(
            required=("action", "target"),
            optional=("classname", "radius"),
            validators={
                "action": _is_non_empty_string,
                "target": _one_of("hands", "self"),
                "classname": _is_string,
                "radius": _SAFE_RADIUS_200,
            },
        )
    ),
    # Component mode is the command name. component_index is not optional on
    # action_use: 0 is a valid component, so an absent field cannot mean
    # "no component". The index is any nonnegative Enforce int, including
    # values above 511. cursor_pos is the world-space hit the action uses.
    "action_use_component": _command_schema(
        _schema_variant(
            required=("action", "classname", "component_index", "cursor_pos"),
            optional=("pos", "radius"),
            validators={
                "action": _is_non_empty_string,
                "classname": _is_non_empty_string,
                "component_index": _integer_in_range(minimum=0, maximum=2_147_483_647),
                "cursor_pos": _is_real_vector3,
                "pos": _is_real_vector3,
                "radius": _SAFE_RADIUS_200,
            },
        )
    ),
    # Door mode is the command name. door_index is not optional on action_use:
    # 0 is a valid door, so an absent field cannot mean "no door".
    "action_use_door": _command_schema(
        _schema_variant(
            required=("action", "classname", "door_index"),
            optional=("pos", "radius"),
            validators={
                "action": _is_non_empty_string,
                "classname": _is_non_empty_string,
                "door_index": _integer_in_range(minimum=0, maximum=63),
                "pos": _is_real_vector3,
                "radius": _SAFE_RADIUS_200,
            },
        )
    ),
    # Every key travels in every mode, like vehicle_trace. The bounds mirror
    # MCPAnimTimeline (addon/scripts/4_World/MCP_AnimTimeline.c) through
    # anim_timeline.py; sources may be an empty list.
    "anim_timeline": _command_schema(
        _schema_variant(
            required=(
                "mode",
                "trace_id",
                "cursor",
                "limit",
                "sample_hz",
                "max_samples",
                "sources",
            ),
            validators={
                "mode": _one_of(*sorted(anim_timeline.TIMELINE_MODES)),
                "trace_id": _lower_hex(32),
                "cursor": _integer_in_range(minimum=0),
                "limit": _integer_in_range(
                    minimum=anim_timeline.LIMIT_MIN, maximum=anim_timeline.LIMIT_MAX
                ),
                "sample_hz": _integer_in_range(
                    minimum=anim_timeline.SAMPLE_HZ_MIN,
                    maximum=anim_timeline.SAMPLE_HZ_MAX,
                ),
                "max_samples": _integer_in_range(
                    minimum=anim_timeline.MAX_SAMPLES_MIN,
                    maximum=anim_timeline.MAX_SAMPLES_MAX,
                ),
                "sources": anim_timeline.is_source_list,
            },
        )
    ),
    # Only payload shape is checked here. Allowlisting, audit, and queue errors
    # remain in the dedicated enqueue path.
    "exec_enforce": _command_schema(
        _schema_variant(
            optional=("expr", "main_fn", "timeout_s"),
            validators={
                "expr": _is_string,
                "main_fn": _is_string,
                "timeout_s": _SAFE_POSITIVE_REAL,
            },
        )
    ),
    # The sixteen verbs below had no schema until fb-20260822-191204-6ce4.
    # Each mirrors the args its server.py tool builds: the ingress refuses extra
    # keys, missing keys and wrong types, and accepts everything the tool sends
    # (tests/test_ingress_schema_coherence.py).
    "query_player_state": _command_schema(_schema_variant()),
    "query_all_players": _command_schema(_schema_variant()),
    "vehicle_telemetry": _command_schema(_schema_variant(optional=("pos",), validators={"pos": _is_real_vector3})),
    "vehicle_release": _command_schema(_schema_variant()),
    # flags goes through the same ECE mask policy as the tool
    # (core.is_allowed_spawn_flags), which mirrors the bridge's IsAllowedSpawnFlags.
    # lifetime_s travels with lifetime_s_set true, or neither travels: the bridge
    # reads an absent key as 0 or false (fb-20260930-065425-8779), so only the
    # flag asks for the economy lifetime override (fb-20260930-080543-bd28).
    # scene_id travels only when the caller named a scene (165a).
    "world_spawn": _command_schema(
        _schema_variant(
            required=("type", "pos", "flags", "rotation"),
            optional=("scene_id",),
            validators={
                "type": _is_string,
                "pos": _is_real_vector3,
                "flags": _is_spawn_flags,
                "rotation": _integer_in_range(),
                "scene_id": is_scene_id,
            },
        ),
        _schema_variant(
            required=("type", "pos", "flags", "rotation", "lifetime_s", "lifetime_s_set"),
            optional=("scene_id",),
            validators={
                "type": _is_string,
                "pos": _is_real_vector3,
                "flags": _is_spawn_flags,
                "rotation": _integer_in_range(),
                "lifetime_s": _SAFE_SPAWN_LIFETIME,
                "lifetime_s_set": _is_true,
                "scene_id": is_scene_id,
            },
        ),
    ),
    # 7f5d: one group of the items the world_spawn_batch tool has checked one by
    # one, all created in the server tick that dispatches it.
    "world_spawn_batch": _command_schema(
        _schema_variant(
            required=("items",),
            optional=("scene_id",),
            validators={
                "items": _is_spawn_batch_items,
                "scene_id": is_scene_id,
            },
        )
    ),
    # 165a / 5a21: the scene a read or a clear names.
    "scene_entities": _command_schema(
        _schema_variant(required=("scene_id",), validators={"scene_id": is_scene_id})
    ),
    "scene_clear": _command_schema(
        _schema_variant(required=("scene_id",), validators={"scene_id": is_scene_id})
    ),
    # Expansion AI adapter: the tool sends every key but scene_id, which
    # travels only when a scene is named (as in world_spawn).
    "ai_group_spawn": _command_schema(
        _schema_variant(
            required=(
                "faction",
                "count",
                "pos",
                "loadout",
                "formation",
                "behaviour",
                "waypoints",
                "spawn_token",
            ),
            optional=("scene_id",),
            validators={
                "faction": _is_ai_short_name,
                "count": _integer_in_range(minimum=1, maximum=AI_GROUP_COUNT_MAX),
                "pos": _is_real_vector3,
                "loadout": _is_loadout_name,
                "formation": _is_ai_short_name,
                "behaviour": _one_of(*sorted(AI_BEHAVIOURS)),
                "waypoints": _is_waypoints,
                "spawn_token": _is_spawn_token,
                "scene_id": is_scene_id,
            },
        )
    ),
    # Expansion AI adapter order: group_id plus any one of the order
    # fields; speed travels as 1, 2 or 3 only beside speed_set (plan 3.3).
    "ai_group_order": _command_schema(
        _schema_variant(
            required=("group_id",),
            optional=("behaviour", "formation", "waypoints"),
            validators=_AI_ORDER_VALIDATORS,
        ),
        _schema_variant(
            required=("group_id", "speed", "speed_set"),
            optional=("behaviour", "formation", "waypoints"),
            validators=_AI_ORDER_VALIDATORS,
        ),
    ),
    "ai_group_release": _command_schema(
        _schema_variant(
            required=("spawn_token",), validators={"spawn_token": _is_spawn_token}
        )
    ),
    # ai_group_state (90f9): exactly one of group_id and scene_id; each
    # variant names only its own key, so both or neither is bad_args.
    "ai_group_state": _command_schema(
        _schema_variant(
            required=("group_id",),
            validators={"group_id": _integer_in_range(minimum=1)},
        ),
        _schema_variant(
            required=("scene_id",), validators={"scene_id": is_scene_id}
        ),
    ),
    # uid selects the player to seat; the bridge never seats the first human (091a).
    "vehicle_enter": _command_schema(
        _schema_variant(
            required=("pos", "uid"),
            validators={"pos": _is_real_vector3, "uid": _is_uid},
        )
    ),
    "vehicle_get_in_client": _command_schema(
        _schema_variant(required=("pos",), validators={"pos": _is_real_vector3})
    ),
    "scene_raycast": _command_schema(
        _schema_variant(
            required=("from", "to", "method", "ignore", "radius", "intersect"),
            optional=("uid",),
            validators={
                "from": _is_real_vector3,
                "to": _is_real_vector3,
                "method": _one_of("rvproxy", "bullet"),
                "ignore": _one_of(""),
                "radius": _SAFE_NON_NEGATIVE_REAL,
                "intersect": _one_of("view", "fire", "geom", "ifire"),
                "uid": _is_uid,
            },
        ),
        _schema_variant(
            required=("from", "to", "method", "ignore", "radius", "intersect", "uid"),
            validators={
                "from": _is_real_vector3,
                "to": _is_real_vector3,
                "method": _one_of("rvproxy", "bullet"),
                "ignore": _one_of("player"),
                "radius": _SAFE_NON_NEGATIVE_REAL,
                "intersect": _one_of("view", "fire", "geom", "ifire"),
                "uid": _is_uid,
            },
        ),
    ),
    # object_at also carries wait_for(entity_state)'s probe (_entity_wait_request).
    # The variants stay closed. _validate_telemetry_read_args applies them first,
    # then the optional mod_classes/mod_fields pair.
    "telemetry_read": _command_schema(
        *_TELEMETRY_READ_VARIANTS,
        delegated=_validate_telemetry_read_args,
    ),
    "query_get_in_condition": _command_schema(
        _schema_variant(
            required=("pos", "component"),
            validators={"pos": _is_real_vector3, "component": _integer_in_range()},
        )
    ),
    # world_time_get reads the clock and takes no argument.
    "world_time_get": _command_schema(_schema_variant()),
    # The bounds mirror server.py and MCPBridge.c (SERVER_PERF_WINDOW_MIN_S and
    # _MAX_S, NAV_SNAP_RADIUS_MAX, VISIBILITY_RADIUS_MAX); a test tries each
    # edge here with server.py's values. Every key travels: the bridge reads an
    # absent one as 0.
    "server_perf": _command_schema(
        _schema_variant(
            required=("window_s",),
            validators={
                "window_s": _reject_numeric_errors(
                    _real_in_range(minimum=1.0, maximum=60.0)
                ),
            },
        )
    ),
    "client_perf": _command_schema(
        _schema_variant(
            required=("window_s",),
            validators={
                "window_s": _reject_numeric_errors(
                    _real_in_range(minimum=1.0, maximum=60.0)
                ),
            },
        )
    ),
    "nav_path_query": _command_schema(
        _schema_variant(
            required=("from", "to", "snap_radius"),
            validators={
                "from": _is_real_vector3,
                "to": _is_real_vector3,
                "snap_radius": _reject_numeric_errors(
                    _real_in_range(minimum=0.0, maximum=50.0, minimum_inclusive=False)
                ),
            },
        )
    ),
    # Every key travels in every mode, like player_trace. The bounds mirror
    # MCPPlayersKinematics (addon/scripts/4_World/MCP_PlayersKinematics.c)
    # through players_kinematics.py; uids is a list of 0..16 unique non-blank
    # plain ids (empty means all living players with an identity).
    "players_kinematics": _command_schema(
        _schema_variant(
            required=(
                "mode",
                "trace_id",
                "cursor",
                "limit",
                "sample_hz",
                "max_samples",
                "uids",
            ),
            validators={
                "mode": _one_of(*sorted(players_kinematics.TRACE_MODES)),
                "trace_id": _lower_hex(32),
                "cursor": _integer_in_range(minimum=0),
                "limit": _integer_in_range(
                    minimum=players_kinematics.LIMIT_MIN,
                    maximum=players_kinematics.LIMIT_MAX,
                ),
                "sample_hz": _integer_in_range(
                    minimum=players_kinematics.SAMPLE_HZ_MIN,
                    maximum=players_kinematics.SAMPLE_HZ_MAX,
                ),
                "max_samples": _integer_in_range(
                    minimum=players_kinematics.MAX_SAMPLES_MIN,
                    maximum=players_kinematics.MAX_SAMPLES_MAX,
                ),
                "uids": players_kinematics.is_uids_list,
            },
        )
    ),
    # Narrow server-side head-to-head LOS cone read (MCPBridge.c
    # DispatchPlayersLosCone). All three keys are required; uids holds 1..4
    # unique non-blank plain ids of at most 64 chars each.
    "players_los_cone": _command_schema(
        _schema_variant(
            required=("uids", "radius", "half_yaw_deg"),
            validators={
                "uids": players_los_cone.is_uids_list,
                "radius": _reject_numeric_errors(
                    _real_in_range(
                        minimum=0.0,
                        maximum=players_los_cone.RADIUS_MAX_M,
                        minimum_inclusive=False,
                    )
                ),
                "half_yaw_deg": _reject_numeric_errors(
                    _real_in_range(
                        minimum=0.0,
                        maximum=players_los_cone.HALF_YAW_MAX_DEG,
                        minimum_inclusive=False,
                    )
                ),
            },
        )
    ),
    # Short-range server-side loot LOS cone read (MCPBridge.c
    # DispatchLootLosCone). All three keys are required; uids holds 1..4
    # unique non-blank plain ids of at most 64 chars each.
    "loot_los_cone": _command_schema(
        _schema_variant(
            required=("uids", "radius", "half_yaw_deg"),
            validators={
                "uids": loot_los_cone.is_uids_list,
                "radius": _reject_numeric_errors(
                    _real_in_range(
                        minimum=0.0,
                        maximum=loot_los_cone.RADIUS_MAX_M,
                        minimum_inclusive=False,
                    )
                ),
                "half_yaw_deg": _reject_numeric_errors(
                    _real_in_range(
                        minimum=0.0,
                        maximum=loot_los_cone.HALF_YAW_MAX_DEG,
                        minimum_inclusive=False,
                    )
                ),
            },
        )
    ),
    "players_visibility": _command_schema(
        _schema_variant(
            required=("pos", "radius"),
            validators={
                "pos": _is_real_vector3,
                "radius": _reject_numeric_errors(
                    _real_in_range(minimum=0.0, maximum=100.0)
                ),
            },
        )
    ),
    # time_multiplier travels with time_multiplier_set true, or neither travels:
    # the bridge reads an absent key as 0 or false (fb-20260930-065425-8779).
    "world_time_set": _command_schema(
        _schema_variant(
            required=("year", "month", "day", "hour", "minute"),
            validators={
                "year": _integer_in_range(minimum=1970, maximum=2100),
                "month": _integer_in_range(minimum=1, maximum=12),
                "day": _integer_in_range(minimum=1, maximum=31),
                "hour": _integer_in_range(minimum=0, maximum=23),
                "minute": _integer_in_range(minimum=0, maximum=59),
            },
        ),
        _schema_variant(
            required=(
                "year",
                "month",
                "day",
                "hour",
                "minute",
                "time_multiplier",
                "time_multiplier_set",
            ),
            validators={
                "year": _integer_in_range(minimum=1970, maximum=2100),
                "month": _integer_in_range(minimum=1, maximum=12),
                "day": _integer_in_range(minimum=1, maximum=31),
                "hour": _integer_in_range(minimum=0, maximum=23),
                "minute": _integer_in_range(minimum=0, maximum=59),
                "time_multiplier": _is_time_multiplier,
                "time_multiplier_set": _is_true,
            },
        ),
    ),
    "world_weather_set": _command_schema(delegated=_validate_world_weather_set_args),
    # The tool rewrites the look_at alias to lookat before it builds args.
    "camera_set": _command_schema(
        _camera_variant("orient", "cam_pos", "cam_orientation"),
        _camera_variant("lookat", "cam_pos", "look_at"),
        _camera_variant("matrix", "cam_matrix"),
        _camera_variant("free", "cam_pos", "look_at"),
        _camera_variant("free", "cam_pos", "cam_orientation"),
    ),
    # camera_set with CGame.OverrideDOF (702f): the same five shapes, each
    # with all five focus values.
    "camera_set_focus": _command_schema(
        _camera_variant("orient", "cam_pos", "cam_orientation", focus=True),
        _camera_variant("lookat", "cam_pos", "look_at", focus=True),
        _camera_variant("matrix", "cam_matrix", focus=True),
        _camera_variant("free", "cam_pos", "look_at", focus=True),
        _camera_variant("free", "cam_pos", "cam_orientation", focus=True),
    ),
    # play carries mode, keys, easing and path_id; state and stop carry mode
    # and path_id. The bounds mirror MCPCameraPath
    # (addon/scripts/5_Mission/MCP_CameraPath.c) through camera_path.py.
    "camera_path_play": _command_schema(delegated=_validate_camera_path_play_args),
    # hud_set (f427): the tool always sends visible.
    "hud_set": _command_schema(
        _schema_variant(required=("visible",), validators={"visible": _is_strict_bool})
    ),
    # dev_free_camera_set (beb3): the tool always sends active, a JSON bool.
    "dev_free_camera_set": _command_schema(
        _schema_variant(required=("active",), validators={"active": _is_strict_bool})
    ),
    # camera_get sends {} when cam_mode is empty.
    "camera_get": _command_schema(
        _schema_variant(
            optional=("cam_mode",), validators={"cam_mode": _is_non_empty_string}
        )
    ),
    "engine_set": _command_schema(
        _schema_variant(
            required=("mode",), validators={"mode": _one_of("start", "stop")}
        )
    ),
    "vehicle_control": _command_schema(
        _schema_variant(
            required=("throttle", "steer", "brake", "handbrake", "hold_ttl_s"),
            validators={
                "throttle": _SAFE_UNIT_REAL,
                "steer": _SAFE_SIGNED_UNIT_REAL,
                "brake": _SAFE_UNIT_REAL,
                "handbrake": _is_handbrake,
                "hold_ttl_s": _reject_numeric_errors(
                    _real_in_range(minimum=0.0, maximum=_VEHICLE_CONTROL_MAX_TTL_S)
                ),
            },
        )
    ),
    # raised=false still needs a positive TTL on the wire; the bridge reports 0.
    "weapon_raise": _command_schema(
        _schema_variant(
            required=("raised", "hold_ttl_s"),
            validators={
                "raised": _is_strict_bool,
                "hold_ttl_s": _reject_numeric_errors(
                    _real_in_range(
                        minimum=0.0,
                        maximum=WEAPON_RAISE_MAX_TTL_S,
                        minimum_inclusive=False,
                    )
                ),
            },
        )
    ),
    "weapon_aim": _command_schema(
        _schema_variant(
            required=("dx", "dy"),
            validators={
                "dx": _reject_numeric_errors(
                    _real_in_range(
                        minimum=-WEAPON_AIM_ABS_MAX,
                        maximum=WEAPON_AIM_ABS_MAX,
                    )
                ),
                "dy": _reject_numeric_errors(
                    _real_in_range(
                        minimum=-WEAPON_AIM_ABS_MAX,
                        maximum=WEAPON_AIM_ABS_MAX,
                    )
                ),
            },
        )
    ),
    "weapon_fire": _command_schema(_schema_variant()),
    "weapon_sights": _command_schema(
        _schema_variant(
            required=("mode",),
            validators={"mode": _one_of("ironsights", "optics", "none")},
        )
    ),
    "action_cursor": _command_schema(_schema_variant()),
    "player_look_at": _command_schema(
        _schema_variant(
            required=("pos", "timeout_s"),
            validators={"pos": _is_real_vector3, "timeout_s": _SAFE_POSITIVE_REAL},
        )
    ),
    "player_look_at_release": _command_schema(
        _schema_variant(
            required=("command_id",),
            validators={"command_id": _integer_in_range(minimum=1)},
        )
    ),
    # player_view_set (854c): the local player's first or third person view.
    "player_view_set": _command_schema(
        _schema_variant(
            required=("view",),
            validators={"view": _one_of("first", "third")},
        )
    ),
    # survivor_drive_release (c801), internal: the id of the drive command and
    # its survivor's object_id. The bridge drops that survivor's drive only
    # while that command's drive is the one set: command ids restart with each
    # daemon, so the id alone could name another survivor's drive.
    "survivor_drive_release": _command_schema(
        _schema_variant(
            required=("command_id", "object_id"),
            validators={
                "command_id": _integer_in_range(minimum=1),
                "object_id": _integer_in_range(minimum=1),
            },
        )
    ),
    # ai_emote (36fa NPC): actor_emote with object_id, on the server. The
    # tool always sends all three keys; the catalog and wait bounds are
    # actor_emote's.
    "ai_emote": _command_schema(
        _schema_variant(
            required=("object_id", "emote", "wait_s"),
            validators={
                "object_id": _integer_in_range(minimum=1),
                "emote": _one_of(*ACTOR_EMOTES, ACTOR_EMOTE_END),
                "wait_s": _reject_numeric_errors(
                    _real_in_range(
                        minimum=ACTOR_EMOTE_WAIT_MIN_S, maximum=ACTOR_EMOTE_WAIT_MAX_S
                    )
                ),
            },
        )
    ),
    # actor_emote (36fa): a catalog name or end, and the seconds the client
    # job watches m_bEmoteIsPlaying. The tool always sends both.
    "actor_emote": _command_schema(
        _schema_variant(
            required=("emote", "wait_s"),
            validators={
                "emote": _one_of(*ACTOR_EMOTES, ACTOR_EMOTE_END),
                "wait_s": _reject_numeric_errors(
                    _real_in_range(
                        minimum=ACTOR_EMOTE_WAIT_MIN_S, maximum=ACTOR_EMOTE_WAIT_MAX_S
                    )
                ),
            },
        )
    ),
    # The id of the camera_path_play to stop; the mid-lease abandon release.
    "camera_path_release": _command_schema(
        _schema_variant(
            required=("command_id",),
            validators={"command_id": _integer_in_range(minimum=1)},
        )
    ),
    "action_cursor_ids": _command_schema(delegated=_validate_action_cursor_ids),
}


def _matches_schema_variant(
    args: dict,
    keys: set[str],
    variant: _SchemaVariant,
) -> bool:
    required, optional, validators = variant
    if not required.issubset(keys) or keys - required - optional:
        return False
    for field, validator in validators.items():
        if field in args and not validator(args[field]):
            return False
    return True


def _inventory_move_op_rules(args: dict) -> tuple[bool, str | None]:
    """Destination and slot rules shared with the public inventory_move tool."""
    op = args.get("op")
    target = args.get("target_object_id", 0)
    slot = args.get("slot", "")
    if op in {"to_cargo", "to_attachment", "combine"} and (
        not isinstance(target, int) or isinstance(target, bool) or target <= 0
    ):
        return False, "bad_args"
    if op == "to_attachment" and slot == "":
        return False, "bad_args"
    return True, None


# B2 min (fb-20261028-131048-091a): commands that mutate one connected
# player and whose bridge handler resolves that player from uid. Without a
# non-empty uid the bridge fell back to the first human, so the daemon
# refuses them before queueing. loadout_apply/loadout_clear are exempt only
# when object_id > 0 names a survivor dummy instead of a connected player.
# inventory_move is covered only where it needs a player: client authority,
# or an op the bridge always resolves a player for (MCPInventoryMoveNeedsPlayer);
# a server-authority world-to-world move (to_cargo/to_attachment/combine of
# unrooted items) names no player and keeps its shape. Reads (weapon_state,
# loadout_get) and notify_players (empty uid is its broadcast form) are out.
_PLAYER_UID_COMMANDS = frozenset({
    "inventory_give", "hands_take", "hands_attach",
})
_INVENTORY_MOVE_PLAYER_OPS = frozenset({
    "to_hands", "to_inventory", "split_half", "split_to_hands",
})


def _uid_refusal(cmd: str, args: dict) -> bool:
    if cmd in _PLAYER_UID_COMMANDS:
        return not _is_uid(args.get("uid"))
    if cmd == "inventory_move":
        if args.get("authority", "client") == "client" or (isinstance(args.get("op"), str) and args["op"] in _INVENTORY_MOVE_PLAYER_OPS):
            return not _is_uid(args.get("uid"))
        return False
    if cmd in {"loadout_apply", "loadout_clear"}:
        object_id = args.get("object_id")
        if isinstance(object_id, int) and not isinstance(object_id, bool) and object_id > 0:
            return False
        return not _is_uid(args.get("uid"))
    return False


def validate_command_args(cmd: str, args: dict) -> tuple[bool, str | None]:
    if isinstance(args, dict) and _uid_refusal(cmd, args):
        return False, "bad_args"
    schema = _COMMAND_ARG_SCHEMAS.get(cmd)
    if schema is not None:
        variants, delegated = schema
        if delegated is not None:
            return delegated(args)

        keys = set(args)
        if any(_matches_schema_variant(args, keys, variant) for variant in variants):
            if cmd == "inventory_move":
                return _inventory_move_op_rules(args)
            if cmd in ("input_override", "input_override_server"):
                return _input_override_rules(args)
            return True, None
        return False, "bad_args"

    return False, "bad_args"


class TestIdentityOverride:
    """Single test-only door for fake PID + creation_time.

    Production (prepare/confirm/Handler) never installs this. HTTP fixtures
    go through install_bound_peer, which is the only writer.
    """

    def __init__(self) -> None:
        self._pid_by_instance: dict[str, int] = {}
        self._ctime_by_pid: dict[int, str] = {}

    def bind(self, instance: str, pid: int, creation_time_utc: str) -> None:
        self._pid_by_instance[instance] = pid
        if isinstance(creation_time_utc, str) and creation_time_utc:
            self._ctime_by_pid[pid] = creation_time_utc

    def pid_for(self, instance: str | None) -> int | None:
        if not instance:
            return None
        pid = self._pid_by_instance.get(instance)
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            return pid
        return None

    def ctime_for(self, pid: int) -> str | None:
        value = self._ctime_by_pid.get(pid)
        return value if isinstance(value, str) and value else None

    def drop_instance(self, instance: str, pid: int | None) -> None:
        self._pid_by_instance.pop(instance, None)
        if isinstance(pid, int):
            self._ctime_by_pid.pop(pid, None)


class _BoundPeerDispatchable:
    """Durable RUNNING for run_ids minted by the test helper ``install_bound_peer``.

    Production never calls that helper; the daemon attaches a real
    ProcessLifecycle before minting. Tests that want the P22' ``lifecycle is
    None`` branch set ``state.lifecycle = None`` after install.
    """

    def __init__(self, run_id: str) -> None:
        self._run_ids = {run_id}
        self.manifest = self

    def remember(self, run_id: str) -> None:
        if isinstance(run_id, str) and run_id:
            self._run_ids.add(run_id)

    def get(self, run_id: str) -> object | None:
        if run_id in self._run_ids:
            return _BoundPeerRunning()

    def public_status(self) -> dict[str, object]:
        # The daemon's /status provider reads this; the stand-in has no processes.
        return {}
        return None


class _BoundPeerRunning:
    state = "RUNNING"


def _empty_peer_load() -> dict[str, int | float | None]:
    return _peer_load(None)


# ASCII digits only. str.isdigit() is true for Nd characters such as ², and
# int() then raises ValueError. A few hundred nines pass isdigit and then
# raise OverflowError when divided into a float. 10 digits covers the bridge
# saturation cap (2000000000) and stays inside a float.
_POLL_COUNTER_MAX_DIGITS = 10
_POLL_COUNTER_RE = re.compile(rf"^[0-9]{{1,{_POLL_COUNTER_MAX_DIGITS}}}$")


def _load_from_poll_query(
    qs: dict[str, list[str]],
) -> dict[str, int | float] | None:
    """Keep the legacy triple atomic; optional work counters validate individually."""
    if "ia" not in qs or "pc" not in qs or "lpims" not in qs:
        return None
    try:
        counts: list[int] = []
        for key in ("ia", "pc", "lpims"):
            raw = qs.get(key, [""])[0]
            if not isinstance(raw, str) or _POLL_COUNTER_RE.fullmatch(raw) is None:
                return None
            counts.append(int(raw))
        if counts[0] > LOAD_COUNTER_CAP or counts[1] > LOAD_COUNTER_CAP:
            return None
        interval = counts[2] / 1000.0
    except (ValueError, OverflowError, TypeError, IndexError, ArithmeticError):
        return None
    load = {
        "init_attempts": counts[0],
        "polls": counts[1],
        "last_poll_interval_s": interval,
    }
    for query_key, field in (
        ("cc", "cmds"), ("cb", "cmd_bytes"),
        ("bms", "busy_ms"), ("lcp", "last_cmds_per_poll"),
    ):
        values = qs.get(query_key)
        if not isinstance(values, list) or len(values) != 1:
            continue
        raw = values[0]
        if not isinstance(raw, str) or _POLL_COUNTER_RE.fullmatch(raw) is None:
            continue
        value = int(raw)
        if value <= LOAD_COUNTER_CAP:
            load[field] = value
    return load


def _profile_config_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _profile_prior_path(config_path: Path) -> Path:
    return config_path.with_name(config_path.name + ".profile-prior")


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _is_reparse(info: os.stat_result) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTRIBUTE)


def _plain_dir(path: Path) -> bool:
    info = _lstat_or_none(path)
    return info is not None and not _is_reparse(info) and stat.S_ISDIR(info.st_mode)


def _plain_file(path: Path) -> bool:
    info = _lstat_or_none(path)
    return info is not None and not _is_reparse(info) and stat.S_ISREG(info.st_mode)


def _profile_is_test(path: Path) -> bool:
    document = _read_json_object(path)
    return isinstance(document, dict) and document.get("profile") == "test"


def _read_profile_text(path: Path) -> str | None:
    """Only FileNotFoundError proves absence; every other failed read is dirty."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError("profile_config_not_plain")
    if info.st_size > _PROFILE_PRIOR_MAX_BYTES:
        raise ValueError("profile_config_too_large")
    return path.read_text(encoding="utf-8")


def _read_profile_document(path: Path) -> dict | None:
    text = _read_profile_text(path)
    if text is None:
        return None
    document = json.loads(text)
    if not isinstance(document, dict):
        raise ValueError("profile_config_not_object")
    return document


def _read_prior(path: Path) -> dict | None:
    payload = _read_json_object(path)
    if payload is None or payload.get("version") != _PROFILE_PRIOR_VERSION:
        return None
    if "previous_prepared_sha256" in payload and "prepared_sha256" not in payload:
        return None
    for field in ("prepared_sha256", "previous_prepared_sha256"):
        if field in payload:
            fingerprint = payload[field]
            if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
                return None
    kind = payload.get("kind")
    if kind == "absent":
        return payload
    if kind == "present" and isinstance(payload.get("document"), dict):
        return payload
    return None


def _profile_json_size(payload: object) -> int:
    """Byte size of the document ``atomic_write_json`` would persist."""
    return len(
        (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
    )


def _profile_payload_fits(payload: object) -> bool:
    return _profile_json_size(payload) <= _PROFILE_PRIOR_MAX_BYTES


def _read_json_object(path: Path) -> dict | None:
    """A small plain JSON object, or None when it is missing or not one."""
    info = _lstat_or_none(path)
    if info is None or _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > _PROFILE_PRIOR_MAX_BYTES:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _prior_payload(document: dict | None, *, kind: str) -> dict:
    payload: dict[str, object] = {"version": _PROFILE_PRIOR_VERSION, "kind": kind}
    if document is not None:
        payload["document"] = document
    return payload


def _configs_near(profiles_dir: Path) -> list[Path]:
    """This profiles leaf, plus the same leaf under the other role root.

    ``dev_root/_server/<leaf>`` and ``dev_root/_client/<leaf>`` belong to one
    run. Other leaves are other instances and are not touched. A reparse
    point is not a leaf. A crash keeps the other role's sidecar even when
    the manifest names a single profiles folder.
    """
    configs = [profiles_dir / _PROFILE_CONFIG_NAME]
    parent = profiles_dir.parent
    if parent.name.casefold() not in {"_server", "_client"}:
        return configs
    if not _plain_dir(parent):
        return configs
    project = parent.parent
    if not _plain_dir(project):
        return configs
    leaf = profiles_dir.name
    seen = {_profile_config_key(configs[0])}
    for role in ("_server", "_client"):
        role_root = project / role
        if not _plain_dir(role_root):
            continue
        leaf_dir = role_root / leaf
        if not _plain_dir(leaf_dir):
            continue
        config = leaf_dir / _PROFILE_CONFIG_NAME
        key = _profile_config_key(config)
        if key in seen:
            continue
        seen.add(key)
        configs.append(config)
    return configs


def _profile_restore_audit_event(message: str) -> dict[str, object]:
    """The runtime audit writer requires ``reason`` and ``duration_s``."""
    return {
        "event": "profile_restore_failed",
        "message": message,
        "reason": "profile_restore_failed",
        "duration_s": 0,
    }


def _mission_scan_blocked(profiles_dir: Path) -> bool:
    """True when ``_server``/``_client`` or the project is a reparse point.

    Prepare accepts a plain leaf under those ancestors. Skipping ``mpmissions``
    then looks like a clean tree and a seeded config can be deleted while a
    mission copy still says ``profile=test``.
    """
    parent = profiles_dir.parent
    if parent.name.casefold() not in {"_server", "_client"}:
        return False
    if _lstat_or_none(parent) is not None and not _plain_dir(parent):
        return True
    project = parent.parent
    return _lstat_or_none(project) is not None and not _plain_dir(project)


def _pending_path_proven_clean(path: Path) -> bool:
    """True only when a completed read shows this plain file is not ``profile=test``.

    A missing path, a reparse point or a file we cannot read is an incomplete
    inspection, not proof that the flag is gone. ``_profile_is_test`` swallows
    ``OSError``, so a ``PermissionError`` from the read must not be asked that
    question: lstat succeeding is not a read.
    """
    info = _lstat_or_none(path)
    if info is None or _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        return False
    if info.st_size > _PROFILE_PRIOR_MAX_BYTES:
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    return payload.get("profile") != "test"


def _fail_release_for_profile(result: dict) -> None:
    """Keep a failed profile restore from reading as a finished stop."""
    result["ok"] = False
    error = result.get("error")
    if not isinstance(error, str) or error in _RELEASE_ALREADY_GONE_ERRORS:
        result["error"] = "profile_restore_failed"
    if result.get("state") == "EXITED":
        result["state"] = "UNRECONCILED"
    if result.get("stop_method") == "no_live_owned":
        result.pop("stop_method", None)


def _worker_reads_already_gone(result: dict, run_id: object) -> bool:
    """True when ``dayz_test_worker._run_already_gone`` would skip ``stop``.

    ``adopt`` is not a release, but that helper treats ``EXITED``,
    ``run_processes_gone``, ``run_not_found`` and ``no_live_owned`` as a stop
    that already finished. The worker then returns success without calling
    ``stop``, so the restore never runs.
    """
    if result.get("state") == "EXITED" and result.get("run_id") in {run_id, None}:
        return True
    error = result.get("error")
    if error in _RELEASE_ALREADY_GONE_ERRORS:
        return True
    return result.get("stop_method") == "no_live_owned"


def _masks_clean_exit(run: dict) -> bool:
    if run.get("state") == "EXITED":
        return True
    processes = run.get("processes")
    return isinstance(processes, list) and not processes


def _mask_profile_failure_runs(
    result: dict, requested_run_id: object, remembered: object
) -> None:
    """A status row must not look already gone while ``profile=test`` remains.

    The worker's status reconciliation treats a missing run, ``EXITED``, and an
    empty process list on the transient states as success. ``dayz_test_stop``
    does the same for ``EXITED`` or any empty process list.
    """
    # dayz_test_close accepts any retired event, independently of runs/state.
    # No retired diagnostic can certify a close while restoration is dirty.
    result.pop("retired_run_diagnostics", None)
    runs = result.get("runs")
    if not isinstance(runs, list):
        return
    masked: list[object] = []
    seen: set[str] = set()
    for run in runs:
        if isinstance(run, dict) and _masks_clean_exit(run):
            run = dict(run)
            run["state"] = "UNRECONCILED"
            run["processes"] = None
        if isinstance(run, dict) and isinstance(run.get("run_id"), str):
            seen.add(run["run_id"])
        masked.append(run)
    extras: list[str] = []
    if isinstance(requested_run_id, str) and requested_run_id:
        extras.append(requested_run_id)
    elif isinstance(remembered, (set, list, tuple)):
        for item in remembered:
            if isinstance(item, str) and item:
                extras.append(item)
    for run_id in extras:
        if run_id in seen:
            continue
        seen.add(run_id)
        masked.append(
            {"run_id": run_id, "state": "UNRECONCILED", "processes": None}
        )
    result["runs"] = masked


def _mission_configs(profiles_dir: Path, mission: str | None) -> list[Path]:
    """``dayz_mcp.json`` files the bridge can read as ``$mission:``."""
    found: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = _profile_config_key(path)
        if key in seen:
            return
        seen.add(key)
        found.append(path)

    if isinstance(mission, str) and mission:
        explicit = Path(mission)
        if explicit.is_absolute():
            if explicit.name.casefold() == _PROFILE_CONFIG_NAME:
                add(explicit)
            else:
                add(explicit / _PROFILE_CONFIG_NAME)
    parent = profiles_dir.parent
    if (
        parent.name.casefold() in {"_server", "_client"}
        and _plain_dir(parent)
        and _plain_dir(parent.parent)
        and _plain_dir(parent.parent / "mpmissions")
    ):
        missions = parent.parent / "mpmissions"
        entries = list(os.scandir(missions))
        for entry in entries:
            child = Path(entry.path)
            if _plain_dir(child):
                add(child / _PROFILE_CONFIG_NAME)
    return found


class ResultWaitCancel:
    """Cooperative cancel for an in-process wait on a stored result.

    trip() is safe from another thread. The waiter observes it under the state
    lock and does not consume a result.
    """

    def __init__(self) -> None:
        self.cancelled = False

    def trip(self, state: "ServerState") -> None:
        with state._lock:
            self.cancelled = True
            state._result_cv.notify_all()


class ServerState:
    """A run without an owner dispatches nothing; the fence precedes the durable transition and so does binding retirement; the diagnostic follows a successful persist."""

    @property
    def coordination(self) -> SessionCoordinator | None:
        return self._coordination

    @coordination.setter
    def coordination(self, value: SessionCoordinator | None) -> None:
        # §2.12: attaching a coordinator replays the bindings already BOUND,
        # so a lease end can open a round for them. Construction assigns this
        # before _lock/_bindings exist; tolerate that order and replay only
        # what is already there.
        self._coordination = value
        if value is None:
            return
        bindings = getattr(self, "_bindings", None)
        if not bindings:
            return
        lock = getattr(self, "_lock", None)
        if lock is None:
            for binding in list(bindings.values()):
                if binding.state == BINDING_BOUND:
                    self._note_peer_bound(binding)
            return
        with lock:
            for binding in list(self._bindings.values()):
                if binding.state == BINDING_BOUND:
                    self._note_peer_bound_locked(binding)

    def _note_peer_bound(self, binding: Binding) -> None:
        coordination = self._coordination
        if coordination is None:
            return
        if not hasattr(coordination, "note_peer_bound"):
            return
        run_id = _binding_run_id(binding)
        instance = getattr(binding, "instance", None)
        if run_id is None or not isinstance(instance, str) or not instance:
            return
        for peer in ("server", "client"):
            if self._peer_covers(binding, peer):
                coordination.note_peer_bound(run_id, peer, instance)

    def _note_peer_bound_locked(self, binding: Binding) -> None:
        # Caller holds _lock (§2.15: broker -> coordinator, memory-only).
        self._note_peer_bound(binding)

    def __init__(
        self,
        key: str,
        enable_exec_enforce: bool = False,
        version_validator: VersionValidator | None = None,
        exec_allowlist: set[str] | None = None,
        exec_audit: ExecAudit | None = None,
        time_fn: Callable[[], float] | None = None,
        coordination: SessionCoordinator | None = None,
        config_port: int | None = None,
        release_registry: tuple | None = None,
        live_profile: bool = False,
        live_admin_enabled: bool = False,
    ) -> None:
        if type(live_profile) is not bool or type(live_admin_enabled) is not bool:
            raise ValueError("invalid_live_profile")
        self.live_profile = live_profile
        self.live_admin_enabled = live_admin_enabled
        self.peer_accreditor = box_reserve.production_peer_accreditor
        self.key = key
        # Loopback port this daemon owns. Only read to seed a bridge config
        # the deploy never wrote; None keeps prepare() failing closed.
        self.config_port = config_port
        self.enable_exec_enforce = enable_exec_enforce
        self.version_validator = version_validator
        self.exec_allowlist = set(exec_allowlist) if exec_allowlist is not None else None
        self.exec_audit = exec_audit
        self.coordination = coordination
        self.coordination_store: object | None = None
        self.coordination_fault_store: object | None = None
        self.lifecycle_recovery_fault_store: object | None = None
        self.audit_writer: object | None = None
        # profile=test is borrowed for the life of the harness instance.
        # Holders and the preparing count are in-memory; the prior file is
        # the sidecar next to dayz_mcp.json so a new process can still restore.
        self._profile_holders: dict[str, set[tuple[str, str]]] = {}
        self._profile_paths: dict[str, str] = {}
        self._profile_preparing: dict[str, int] = {}
        self.profile_release_errors: list[str] = []
        self._profile_pending_errors: dict[str, str] = {}
        self._profile_pending_paths: dict[str, str] = {}
        self._profile_failed_run_ids: set[str] = set()
        self.lifecycle: object | None = None
        # 296b r3: which client launch owns which new ErrorMessage dump. Shared
        # by every MCP process; in memory only.
        self.client_dumps = ClientDumpRegistry()
        self.http_capture = HttpCaptureRegistry(
            bound_run_ids_fn=self.bound_run_ids
        )
        self.retail_probe: Callable[[], dict[str, object]] | None = None
        # Embedded mode has no daemon bootstrap. A generation exists from
        # construction; the daemon replaces it with its process generation.
        self.daemon_generation: str | None = uuid.uuid4().hex
        self._broker_mac_key = os.urandom(32)
        self._broker_rows: dict[int, dict] = {}
        self._release_by_source: dict[str, tuple[str, Callable]] = {}
        self._release_target_names: frozenset[str] = frozenset()
        self._install_release_registry(release_registry)
        self.instance_token: str | None = None
        self._lock = threading.RLock()
        # P2-1: serializes the automatic reaper repair and the manual
        # `admin_cli audit-repair` path. Both drive the same marker
        # transitions and the same finalize; they must not interleave.
        self._repair_lock = threading.Lock()
        # Same lock as every _results write, so notify cannot be lost between
        # the emptiness check and Condition.wait.
        self._result_cv = threading.Condition(self._lock)
        # Taken only for a positive /await wait, and only without blocking.
        # The HTTP worker is already running; a full quota answers immediately.
        self._await_long_poll_slots = threading.BoundedSemaphore(
            AWAIT_LONG_POLL_MAX_IN_FLIGHT
        )
        # /poll long-poll. Not _result_cv: enqueue must not wake /await, and a
        # command for one peer must not wake the other. Same RLock, so notify
        # cannot land between the emptiness check and wait.
        self._command_cv = {
            "server": threading.Condition(self._lock),
            "client": threading.Condition(self._lock),
        }
        # Taken only for a positive /poll wait, one per peer, without blocking.
        # A full slot answers immediately (the same record_poll as wait_s 0).
        self._poll_long_poll_slots = {
            peer: threading.BoundedSemaphore(POLL_LONG_POLL_MAX_IN_FLIGHT_PER_PEER)
            for peer in VALID_PEERS
        }
        self._fenced_runs: set[str] = set()
        self._next_id = 1
        self._legacy_queues: dict[str, list[dict]] = {"server": [], "client": []}
        self._queues = self._legacy_queues
        self._bound_queues: dict[str, list[dict]] = {}
        self._bindings: dict[str, Binding] = {}
        self._role_index: dict[tuple[str, str], str] = {}
        self._station_epoch = 0
        self._ever_bound = False
        self._seen_valid_inst_poll = False
        self._peer_last_class: dict[str, str] = {}
        # peer -> announcement. Overwritten on every poll: only the LAST
        # accredited announcement of the CURRENT generation, bound instance
        # and fresh window counts. Nothing here is inherited across one.
        self._peer_caps: dict[str, dict] = {}
        self._bound_last_poll_at: dict[str, float | None] = {
            "server": None,
            "client": None,
        }
        self._command_fence: dict[int, tuple[str, int, int]] = {}
        self._test_identity_override: TestIdentityOverride | None = None
        # Bounded tombstones retain (role, cause) for caller-facing errors.
        self._retired_instances: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._retired_roles: set[str] = set()
        self._creation_time_fn: Callable[[int], str | None] | None = None
        self._connections_fn: Callable[[], object] | None = None
        self._fence_reject_counts: dict[str, int] = {
            code: 0 for code in FENCE_MUTATION_REJECT_CODES
        }
        self._unaccredited_mutation_enqueues = 0
        self._unaccredited_poll_counts: dict[str, int] = {}
        self._exec_capacity_reserved: dict[str, int] = {"server": 0, "client": 0}
        self._enqueue_generation = 0
        self._stopping = False
        self._results: dict[int, dict] = {}
        self._enqueued_at: dict[int, float] = {}
        self._operation_deadlines: dict[int, float] = {}
        self._command_owner: dict[int, tuple[ClientIdentity, str]] = {}
        self._bot_by_lease: dict[str, set[int]] = {}
        # §4 (#263/#266): no per-lease ledger for camera plays or survivor
        # drives. The lease-end close stops them in the bridges and its
        # census reads the effect itself; RELEASE_REGISTRY keeps the
        # mid-lease abandon releases.
        self._holds: dict[str, dict[str, object]] = {}
        self._hold_by_command: dict[int, str] = {}
        self._hold_blocked_runs: set[str] = set()
        self._fire_and_forget_ids: set[int] = set()
        self._audit_degraded_count = 0
        self._poll_delay_ms = 0
        self._last_poll_at: dict[str, float | None] = {"server": None, "client": None}
        # Arrival of the latest GET /poll that blocked for this peer. Other
        # GETs measure the reconnect gap against the later of this and
        # _last_poll_at. It is not a poll stamp: those are still written
        # when the GET answers. Empty unless a GET is or was retained.
        self._poll_hold_arrival: dict[str, float] = {}
        self._poll_versions: dict[str, str | None] = {"server": None, "client": None}
        # Last load counters a poll announced (ia/pc/lpims). None until a poll
        # carries all three; an older PBO leaves them None. The reading belongs
        # to the instance token that announced it (None on the legacy path).
        self._peer_load: dict[str, dict[str, int | float | None]] = {
            "server": _empty_peer_load(),
            "client": _empty_peer_load(),
        }
        self._peer_load_instance: dict[str, str | None] = {
            "server": None,
            "client": None,
        }
        # Last session-driven (client) HTTP request; feeds the daemon idle watchdog
        # so a broker daemon with no game and no client traffic can reap itself.
        self._last_client_request_at: float | None = None
        self._credential_recovery_count = 0
        self._last_credential_recovery_at: float | None = None
        # Injectable monotonic clock. Defaults to time.monotonic; tests inject a
        # fake so the stale-command TTL / reconnect-flush logic is deterministic.
        self._time_fn = time_fn or time.monotonic
        self._lease_closes: dict[int, dict[str, object]] = {}
        self._deferred_server_closes: dict[tuple[int, str], dict[str, object]] = {}
        self._version_blocked_instances: set[str] = set()
        self._lease_close_outcomes: list[dict[str, object]] = []
        self._pending_audits: list[dict[str, object]] = []
        self._lease_close_ignored = 0

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        # Daemon startup assigns lifecycle after crash recovery has rewritten
        # the manifest. A prior left by the dead process is restored here.
        # This process's own holders stay until their release: the instance
        # is still live. The bridge reads the flag once per mission, so a
        # restored file does not clear godmode until that mission restarts.
        if name != "lifecycle" or value is None:
            return
        if not hasattr(self, "_profile_holders"):
            return
        self._recover_profiles_from_lifecycle(value)

    def _now(self) -> float:
        return self._time_fn()

    def _install_release_registry(self, registry: object) -> None:
        """Freeze source→release at composition. Targets never join the catalog."""

        if registry is None:
            registry = RELEASE_REGISTRY
        if not isinstance(registry, tuple):
            raise ValueError("bad_release_registry")
        sources: list[str] = []
        targets: list[str] = []
        parsed: list[tuple[str, str, Callable]] = []
        for entry in registry:
            if (
                not isinstance(entry, tuple)
                or len(entry) != 3
                or not isinstance(entry[0], str)
                or not isinstance(entry[1], str)
                or not callable(entry[2])
            ):
                raise ValueError("bad_release_registry")
            sources.append(entry[0])
            targets.append(entry[1])
            parsed.append((entry[0], entry[1], entry[2]))
        # Declared names are visible to a mistaken whitelist union. They are
        # not catalog members unless the command already was.
        self._release_target_names = frozenset(targets)
        catalog = self.whitelisted_commands()
        seen: set[str] = set()
        for source, target, _builder in parsed:
            # Targets stay inside the base catalog. Exec is never a release
            # target, including when enable_exec_enforce has added it to
            # whitelisted_commands(): a release must not skip that command's
            # admission gate.
            if (
                source not in catalog
                or target not in WHITELISTED_COMMANDS
                or target not in catalog
                or source not in _COMMAND_ARG_SCHEMAS
                or target not in _COMMAND_ARG_SCHEMAS
                or peer_for_command(source) != peer_for_command(target)
                or source in seen
            ):
                raise ValueError("bad_release_registry")
            seen.add(source)
        if set(sources) & set(targets):
            raise ValueError("bad_release_registry")
        self._release_by_source = {
            source: (target, builder) for source, target, builder in parsed
        }

    def _lease_proof(self, token: str) -> str:
        return hmac.new(
            self._broker_mac_key, token.encode("utf-8"), "sha256"
        ).hexdigest()

    def _peer_identity_locked(self, peer: str) -> tuple[str, str] | None:
        """One complete BOUND identity for peer, or None. Never a prefix."""

        active = self._active_bindings_for_peer(peer)
        if any(binding.state == BINDING_AMBIGUOUS for binding in active):
            return None
        bound = [
            binding for binding in active if binding.state == BINDING_BOUND
        ]
        if len(bound) != 1:
            return None
        binding = bound[0]
        run_id = _binding_run_id(binding)
        creation = binding.creation_time_utc
        if (
            not isinstance(binding.instance, str)
            or not binding.instance
            or not isinstance(binding.epoch, int)
            or isinstance(binding.epoch, bool)
            or not isinstance(binding.pid, int)
            or isinstance(binding.pid, bool)
            or binding.pid <= 0
            or not isinstance(creation, str)
            or not creation
            or not isinstance(run_id, str)
            or not run_id
        ):
            return None
        token = (
            f"{binding.instance}|{binding.epoch}|{binding.pid}|{creation}"
        )
        return run_id, token

    def _destination_requires_identity_locked(self, peer: str) -> bool:
        return any(
            binding.state == BINDING_BOUND
            for binding in self._active_bindings_for_peer(peer)
        )

    def _binding_admission_locked(
        self, peer: str, fence: dict | None, *, internal: bool = False
    ) -> tuple[int, dict] | None:
        """Compare generation and named peers under the caller's lock.

        A BOUND destination must be one complete identity. A peer with no
        binding keeps the legacy queue: gated tests still dispatch that way.
        """

        del internal
        if self._destination_requires_identity_locked(peer):
            if self._peer_identity_locked(peer) is None:
                return 409, {"error": "broker_infrastructure_missing"}
        if fence is None:
            return None
        generation = self.daemon_generation
        if not isinstance(generation, str) or not generation:
            return 409, {"error": "broker_infrastructure_missing"}
        if generation != fence["generation"]:
            return 409, {"error": "binding_changed"}
        current: dict[str, dict[str, str]] = {}
        for name in fence["peers"]:
            identity = self._peer_identity_locked(name)
            if identity is None:
                return 409, {"error": "broker_infrastructure_missing"}
            current[name] = {
                "run_id": identity[0],
                "binding_token": identity[1],
            }
        if not _fence_peers_match(fence["peers"], current):
            return 409, {"error": "binding_changed"}
        return None

    def _destination_pin_locked(
        self, peer: str, instance: str | None
    ) -> dict:
        if not instance:
            return {"legacy": True, "peer": peer, "instance": None}
        binding = self._bindings.get(instance)
        return {
            "legacy": False,
            "peer": peer,
            "instance": instance,
            "epoch": binding.epoch if binding is not None else None,
            "pid": binding.pid if binding is not None else None,
            "creation_time_utc": (
                binding.creation_time_utc if binding is not None else None
            ),
            "run_id": _binding_run_id(binding),
            "role": binding.role if binding is not None else None,
        }

    def _pin_has_complete_identity(self, pin: object) -> bool:
        """True when the stored destination pin is one complete binding.

        A legacy queue has no opaque identity. A release is never published
        there.
        """

        if not isinstance(pin, dict) or pin.get("legacy") is True:
            return False
        instance = pin.get("instance")
        epoch = pin.get("epoch")
        pid = pin.get("pid")
        creation = pin.get("creation_time_utc")
        run_id = pin.get("run_id")
        if not isinstance(instance, str) or not instance:
            return False
        if not isinstance(epoch, int) or isinstance(epoch, bool):
            return False
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        if not isinstance(creation, str) or not creation:
            return False
        if not isinstance(run_id, str) or not run_id:
            return False
        return True

    def _pin_matches_locked(self, pin: object) -> bool:
        if not isinstance(pin, dict):
            return False
        peer = pin.get("peer")
        if peer not in VALID_PEERS:
            return False
        if pin.get("legacy") is True:
            if self._peer_identity_locked(peer) is not None:
                return False
            return peer in self._legacy_queues
        instance = pin.get("instance")
        if not isinstance(instance, str) or not instance:
            return False
        binding = self._bindings.get(instance)
        if binding is None or binding.state != BINDING_BOUND:
            return False
        if binding.epoch != pin.get("epoch") or binding.pid != pin.get("pid"):
            return False
        if binding.creation_time_utc != pin.get("creation_time_utc"):
            return False
        if _binding_run_id(binding) != pin.get("run_id"):
            return False
        return binding.role == peer or binding.role == "offline"

    def _drop_broker_row_locked(self, command_id: object) -> None:
        if isinstance(command_id, int) and not isinstance(command_id, bool):
            self._broker_rows.pop(command_id, None)

    def _seed_bridge_config(self, config_path: Path) -> bool:
        """Write the bridge config a launched role needs when the deploy left none.

        Fencing turned `<profiles>\\dayz_mcp.json` into a launch
        precondition, but install_mcp.py writes it only into the `_mcp_config`
        templates and into roots it is explicitly pointed at, so a role it never
        saw refused to launch. Seeding is confined to a profiles directory that
        already exists: a mistyped dev_root still fails closed instead of
        receiving the key.
        """
        from dayz_mcp.runtime_state import atomic_write_json

        if not self.key or not isinstance(self.config_port, int):
            return False
        if isinstance(self.config_port, bool) or not config_path.parent.is_dir():
            return False
        try:
            # The fields install_mcp.py writes, plus profile=test (B1): a
            # config this harness generates is a test run, so the addon
            # keeps godmode and its water/energy refill on by default there.
            atomic_write_json(
                config_path,
                {
                    "url": "http://127.0.0.1:" + str(self.config_port) + "/",
                    "key": self.key,
                    "pollHz": 5,
                    "profile": "test",
                },
            )
        except OSError:
            return False
        return config_path.is_file()

    def _provision_named_profile_leaf(
        self, profiles_dir: Path, role: str, expected_dir: str, *, create: bool = True
    ) -> None:
        """Create only the named leaf under an existing role root.

        Ancestors are not created. A file, a path that resolves outside the
        role root, or a leaf that is not that directory after a concurrent
        create fails closed. Credentials are checked before the create.
        """
        if role == "server":
            role_root_name = "_server"
        elif role in {"client", "offline"}:
            role_root_name = "_client"
        else:
            raise BindingPrepareError("instance_config_missing")
        role_root = profiles_dir.parent
        project_root = role_root.parent
        if role_root.name.casefold() != role_root_name.casefold():
            raise BindingPrepareError("instance_config_missing")
        if not project_root.is_dir() or not role_root.is_dir():
            raise BindingPrepareError("instance_config_missing")
        try:
            resolved_project = project_root.resolve()
            resolved_role = role_root.resolve()
        except OSError as exc:
            raise BindingPrepareError("instance_config_missing") from exc
        if os.path.normcase(str(resolved_role.parent)) != os.path.normcase(str(resolved_project)):
            raise BindingPrepareError("instance_config_missing")
        if resolved_role.name.casefold() != role_root_name.casefold():
            raise BindingPrepareError("instance_config_missing")
        expected_leaf = resolved_role / expected_dir
        try:
            present = profiles_dir.exists() or profiles_dir.is_symlink()
        except OSError as exc:
            raise BindingPrepareError("instance_config_missing") from exc
        if not present:
            if (
                not self.key
                or isinstance(self.config_port, bool)
                or not isinstance(self.config_port, int)
            ):
                raise BindingPrepareError("instance_config_missing")
            if not create:
                return
            try:
                profiles_dir.mkdir(parents=False)
            except FileExistsError:
                pass
            except OSError as exc:
                raise BindingPrepareError("instance_config_missing") from exc
        try:
            if not profiles_dir.is_dir():
                raise BindingPrepareError("instance_config_missing")
            resolved_leaf = profiles_dir.resolve()
        except BindingPrepareError:
            raise
        except OSError as exc:
            raise BindingPrepareError("instance_config_missing") from exc
        if os.path.normcase(str(resolved_leaf)) != os.path.normcase(str(expected_leaf)):
            raise BindingPrepareError("instance_config_missing")

    def prepare(self, run_id: str, role: str, profiles_dir: str) -> str:
        from dayz_mcp.process_lifecycle import _valid_uuid4
        from dayz_mcp.runtime_state import atomic_write_json

        if (
            not isinstance(profiles_dir, str)
            or not profiles_dir
            or not Path(profiles_dir).is_absolute()
        ):
            raise BindingPrepareError("instance_config_missing")
        config_path = Path(profiles_dir) / "dayz_mcp.json"
        token = getattr(self, "instance_token", None)
        if token is not None:
            from dayz_mcp.server_cli import InstanceSelectionError, profile_leaf_name

            try:
                expected_dir = profile_leaf_name(token)
            except InstanceSelectionError as exc:
                raise BindingPrepareError("instance_config_missing") from exc
            if Path(profiles_dir).name.casefold() != expected_dir.casefold():
                raise BindingPrepareError("instance_profile_owner_mismatch")
            self._provision_named_profile_leaf(
                Path(profiles_dir), role, expected_dir, create=False
            )
        # Record the installer file (or its absence) before profile=test is
        # written. A failed prepare rolls that write back: the launch error
        # must not leave profile=test on disk.
        key = _profile_config_key(config_path)
        with self._lock:
            self._profile_preparing[key] = self._profile_preparing.get(key, 0) + 1
        failed = True
        prior_attempted = False
        try:
            if _mission_scan_blocked(config_path.parent):
                raise BindingPrepareError("instance_config_missing")
            try:
                payload = _read_profile_document(config_path)
                prior = self._ensure_profile_prior(config_path)
                previous_bytes = config_path.read_bytes() if payload is not None else None
                previous_prior = _read_prior(_profile_prior_path(config_path))
            except (OSError, UnicodeError, ValueError) as exc:
                raise BindingPrepareError("instance_config_missing") from exc
            if payload is None:
                if (
                    not self.key
                    or not isinstance(self.config_port, int)
                    or isinstance(self.config_port, bool)
                    or (token is None and not _plain_dir(config_path.parent))
                ):
                    raise BindingPrepareError("instance_config_missing")
                payload = {
                    "url": "http://127.0.0.1:" + str(self.config_port) + "/",
                    "key": self.key,
                    "pollHz": 5,
                }
            port = self.config_port
            endpoint_ok = True
            if isinstance(port, int) and not isinstance(port, bool) and self.key:
                endpoint_ok = (
                    payload.get("url") == "http://127.0.0.1:" + str(port) + "/"
                    and payload.get("key") == self.key
                )
            if token is not None and (
                not endpoint_ok
                or not isinstance(port, int)
                or isinstance(port, bool)
                or not self.key
            ):
                raise BindingPrepareError("instance_endpoint_mismatch")
            if (
                not endpoint_ok
                and previous_prior is not None
                and previous_prior.get("prepared_sha256") is not None
            ):
                # Do not invalidate an earlier loan by stamping a new instance
                # for a different endpoint. Reconcile it before refusing launch;
                # an absent prior must stay absent, without seeding a new config.
                with self._lock:
                    if key in self._profile_holders or self._profile_preparing.get(key) != 1:
                        raise BindingPrepareError("instance_endpoint_mismatch")
                before = len(self.profile_release_errors)
                missions: list[str | None] = [None]
                for directory, known_missions in self._lifecycle_restore_targets(self.lifecycle):
                    if _profile_config_key(directory) == _profile_config_key(config_path.parent):
                        missions.extend(mission for mission in known_missions if mission not in missions)
                if self._profile_errors_since(before):
                    raise BindingPrepareError("instance_config_missing")
                mission_clear = all(
                    self._mission_profiles_clear(config_path.parent, mission) for mission in missions
                )
                if self._apply_profile_prior(
                    config_path, owned=False, allow_delete=mission_clear
                ) != "applied":
                    raise BindingPrepareError("instance_config_missing")
                self._delete_prior_sidecar(config_path)
                sidecar = _profile_prior_path(config_path)
                if sidecar.exists() or sidecar.is_symlink():
                    raise BindingPrepareError("instance_config_missing")
                self._clear_profile_pending(config_path)
                raise BindingPrepareError("instance_endpoint_mismatch")
            minted = str(uuid.uuid4())
            if not _valid_uuid4(minted):
                minted = str(uuid.uuid4())
            # B1: every launch this harness prepares is a test run, even on a
            # config the installer wrote without a profile, so godmode and its
            # refill stay on by default exactly as harness runs had them.
            # Release puts the prior file back. The bridge reads the flag
            # once per mission, so the restore takes effect on the next one.
            if endpoint_ok:
                payload["profile"] = "test"
            elif payload.get("profile") == "test":
                payload.pop("profile")
            payload["instance"] = minted
            prepared_bytes = (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            if prior.get("prepared_sha256") is not None and previous_bytes is not None:
                # Recheck after _ensure_profile_prior: a new installer document
                # must not acquire the old loan's restoration authority.
                previous_fingerprint = hashlib.sha256(previous_bytes).hexdigest()
                if previous_fingerprint not in (
                    prior.get("prepared_sha256"), prior.get("previous_prepared_sha256")
                ):
                    raise BindingPrepareError("instance_config_missing")
                # Keep the old proof until the replacement is durable, even
                # across a crash. Do not accumulate earlier generations.
                prior["previous_prepared_sha256"] = previous_fingerprint
            prior["prepared_sha256"] = hashlib.sha256(prepared_bytes).hexdigest()
            if not _profile_payload_fits(payload) or not _profile_payload_fits(prior):
                raise BindingPrepareError("instance_config_missing")
            if prior.get("kind") == "present":
                # A failed launch must durably retain the minted token too.
                # Reserve that room now, before publishing either document.
                failed_launch_prior = dict(
                    prior, document=dict(prior["document"], instance=minted)
                )
                if not _profile_payload_fits(failed_launch_prior):
                    raise BindingPrepareError("instance_config_missing")
            # All validation precedes directory creation and both atomic writes.
            if token is not None:
                self._provision_named_profile_leaf(Path(profiles_dir), role, expected_dir)
            if endpoint_ok:
                prior_attempted = True
                try:
                    atomic_write_json(_profile_prior_path(config_path), prior)
                except (OSError, RuntimeError) as exc:
                    raise BindingPrepareError("instance_config_missing") from exc
            atomic_write_json(config_path, payload)
            try:
                reread = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise BindingPrepareError("instance_config_mismatch") from exc
            if not isinstance(reread, dict) or reread.get("instance") != minted:
                raise BindingPrepareError("instance_config_mismatch")
            if endpoint_ok and "previous_prepared_sha256" in prior:
                prior.pop("previous_prepared_sha256")
                atomic_write_json(_profile_prior_path(config_path), prior)
            # A default instance seals instance even for an installer endpoint
            # lifecycle will refuse. It keeps url/key and never borrows profile.
            with self._lock:
                if endpoint_ok:
                    self._remember_profile_holder(config_path, run_id, role)
                    self._station_epoch += 1
                    self._bindings[minted] = Binding(
                        instance=minted,
                        run_id=run_id,
                        role=role,
                        epoch=self._station_epoch,
                        pid=None,
                        creation_time_utc=None,
                        state=BINDING_STARTING,
                    )
                    self._role_index[(run_id, role)] = minted
                    self._bound_queues.setdefault(minted, [])
                    self._ever_bound = True
                    # Forget leftover poll clocks from a dead pre-launch peer so
                    # status ages are None until THIS generation polls
                    # (fb-20260917-100411-5edf).
                    self._forget_peer_poll_clocks_locked(role)
            failed = False
            return minted
        finally:
            with self._lock:
                pending = self._profile_preparing.get(key, 0) - 1
                if pending > 0:
                    self._profile_preparing[key] = pending
                else:
                    self._profile_preparing.pop(key, None)
                rollback = (
                    failed
                    and prior_attempted
                    and key not in self._profile_preparing
                )
                held = key in self._profile_holders
            if rollback:
                try:
                    try:
                        current_bytes = config_path.read_bytes()
                    except FileNotFoundError:
                        current_bytes = None
                    if current_bytes == previous_bytes:
                        # The config write failed/no-oped. Keep a previous
                        # loan recoverable instead of leaving its new hash.
                        if previous_prior is None:
                            self._unlink_plain(_profile_prior_path(config_path))
                        else:
                            atomic_write_json(_profile_prior_path(config_path), previous_prior)
                    elif not held:
                        mission = None
                        pairs = self._lifecycle_profile_dirs(run_id)
                        if pairs:
                            mission = pairs[0][1]
                        self._restore_profile_config(config_path, owned=True, mission=mission)
                except (OSError, RuntimeError, ValueError) as exc:
                    self._note_profile_release_error(config_path, exc)

    def _forget_peer_poll_clocks_locked(self, role: str) -> None:
        if role == "offline":
            peers = ("server", "client")
        elif role in VALID_PEERS:
            peers = (role,)
        else:
            return
        for peer in peers:
            self._last_poll_at[peer] = None
            self._bound_last_poll_at[peer] = None
            self._poll_hold_arrival.pop(peer, None)

    def confirm(self, instance: str, record: object) -> None:
        pid = getattr(record, "pid", None)
        creation = getattr(record, "creation_time_utc", None)
        role = getattr(record, "role", None)
        with self._lock:
            binding = self._bindings.get(instance)
            if binding is None or binding.state != BINDING_STARTING:
                return
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return
            if not isinstance(creation, str) or not creation:
                return
            binding.pid = pid
            binding.creation_time_utc = creation
            if isinstance(role, str) and role:
                binding.role = role
            binding.state = BINDING_BOUND
            self._note_peer_bound(binding)
            self._retired_roles.discard(binding.role)
            if binding.role == "offline":
                self._retired_roles.discard("server")
                self._retired_roles.discard("client")

    def retire_role(self, run_id: str, role: str, reason: str) -> None:
        with self._lock:
            instance = self._role_index.get((run_id, role))
        if isinstance(instance, str):
            self._fence_delivered_holds_for_instance(instance)
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]] = []
        close_outcomes: list[dict[str, object]] = []
        with self._lock:
            instance = self._role_index.pop((run_id, role), None)
            if instance is None:
                close_outcomes = self._drain_close_outcomes_locked()
            else:
                self._retire_instance_locked(
                    instance, reason, discarded_exec, finished_operations
                )
                self._tombstone_run_activity(run_id)
                close_outcomes = self._drain_close_outcomes_locked()
        self._flush_queue_discards(discarded_exec, finished_operations, expire=False)
        self._flush_close_outcomes(close_outcomes)
        self._release_harness_profile(
            run_id, role, sweep=False,
            preserve_instance=instance if reason == "launch_failed" else None,
        )

    def retire_run(self, run_id: str, reason: str) -> None:
        self._fence_delivered_holds(run_id=run_id)
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]] = []
        with self._lock:
            keys = [key for key in self._role_index if key[0] == run_id]
            for key in keys:
                instance = self._role_index.pop(key, None)
                if instance is not None:
                    self._retire_instance_locked(
                        instance, reason, discarded_exec, finished_operations
                    )
            if isinstance(run_id, str) and run_id:
                self._fenced_runs.discard(run_id)
                self._tombstone_run_activity(run_id)
            close_outcomes = self._drain_close_outcomes_locked()
        self._flush_queue_discards(discarded_exec, finished_operations, expire=False)
        self._flush_close_outcomes(close_outcomes)
        self._release_harness_profile(run_id, None, sweep=True)

    def recover_crashed_profile(
        self, profiles_dir: str, mission_dir: str | None = None
    ) -> list[str]:
        """Restore ``profile=test`` left by a harness process that died.

        ``profiles_dir`` is the absolute profiles folder. Returns the errors
        this call recorded. Empty means the file was restored or removed and
        no mission copy still says ``profile=test``. A ``PermissionError``
        from the replace is one of those errors: the release does not report
        success while ``profile=test`` is still on disk.
        """
        if (
            not isinstance(profiles_dir, str)
            or not profiles_dir
            or not Path(profiles_dir).is_absolute()
        ):
            self._note_profile_release_error(
                Path(profiles_dir) if isinstance(profiles_dir, str) else Path("."),
                ValueError("profiles_dir"),
            )
            return list(self.profile_release_errors[-1:])
        before = len(self.profile_release_errors)
        self._restore_profile_tree(Path(profiles_dir), mission_dir)
        return self.profile_release_errors[before:]

    def _recover_profiles_from_lifecycle(self, lifecycle: object) -> None:
        for profiles_dir, missions in self._lifecycle_restore_targets(lifecycle):
            primary = missions[0] if missions else None
            try:
                self._restore_profile_tree(
                    profiles_dir, primary, extra_missions=missions[1:]
                )
            except Exception as exc:
                self._note_profile_release_error(profiles_dir, exc)

    def _lifecycle_restore_targets(
        self, lifecycle: object
    ) -> list[tuple[Path, tuple[str | None, ...]]]:
        grouped: dict[str, list[object]] = {}

        def add(profiles: object, mission: object) -> None:
            if (
                not isinstance(profiles, str)
                or not profiles
                or not Path(profiles).is_absolute()
            ):
                return
            key = _profile_config_key(Path(profiles))
            entry = grouped.get(key)
            if entry is None:
                entry = [Path(profiles), []]
                grouped[key] = entry
            mission_dir = mission if isinstance(mission, str) and mission else None
            missions = entry[1]
            if isinstance(missions, list) and mission_dir not in missions:
                missions.append(mission_dir)

        manifest = getattr(lifecycle, "manifest", None)
        list_runs = getattr(manifest, "list_runs", None)
        if callable(list_runs):
            try:
                runs = list_runs()
            except Exception as exc:
                self._note_profile_release_error(Path("."), exc)
                runs = []
            if isinstance(runs, list):
                for run in runs:
                    profiles = (
                        run.get("profiles")
                        if isinstance(run, dict)
                        else getattr(run, "profiles", None)
                    )
                    mission = (
                        run.get("mission")
                        if isinstance(run, dict)
                        else getattr(run, "mission", None)
                    )
                    add(profiles, mission)
        for run in self._preprune_exited_runs(manifest):
            add(run.get("profiles"), run.get("mission"))
        targets: list[tuple[Path, tuple[str | None, ...]]] = []
        for entry in grouped.values():
            profiles_dir = entry[0]
            missions = entry[1]
            if not isinstance(profiles_dir, Path) or not isinstance(missions, list):
                continue
            targets.append((profiles_dir, tuple(missions)))
        return targets

    def _preprune_exited_runs(self, manifest: object) -> list[dict[str, object]]:
        paths = getattr(manifest, "paths", None)
        runs_path = getattr(paths, "runs_path", None)
        if not isinstance(runs_path, Path):
            return []
        names = [runs_path.name + ".bak-preprune"] + [
            f"{runs_path.name}.bak-preprune.{index}"
            for index in range(2, _PREPRUNE_SLOT_COUNT + 1)
        ]
        # A full set of slots is compacted into this file before the slots are
        # freed (process_lifecycle RunManifestStore._compact_preprune_backups).
        names.append(runs_path.name + ".bak-preprune.targets")
        found: list[dict[str, object]] = []
        for name in names:
            backup = runs_path.with_name(name)
            if not _plain_file(backup):
                continue
            try:
                text = backup.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                self._note_profile_release_error(backup, exc)
                continue
            try:
                payload = json.loads(text)
            except ValueError as exc:
                self._note_profile_release_error(backup, exc)
                continue
            if not isinstance(payload, dict):
                self._note_profile_release_error(
                    backup, ValueError("profile_backup_invalid")
                )
                continue
            runs = payload.get("runs")
            if not isinstance(runs, list):
                self._note_profile_release_error(
                    backup, ValueError("profile_backup_invalid")
                )
                continue
            for run in runs:
                if isinstance(run, dict) and run.get("state") == "EXITED":
                    found.append(run)
        return found

    def _release_harness_profile(
        self, run_id: object, role: str | None, *, sweep: bool,
        preserve_instance: str | None = None,
    ) -> None:
        if not isinstance(run_id, str) or not run_id:
            return
        pairs = self._lifecycle_profile_dirs(run_id)
        mission = pairs[0][1] if pairs else None
        with self._lock:
            paths = self._take_profile_holders(run_id, role)
        if not sweep:
            for path in paths:
                self._restore_profile_config(
                    path, owned=True, mission=mission, preserve_instance=preserve_instance
                )
            return
        # The run is over. Sweep from the paths this process held, not only
        # from the manifest: the other role's leaf is a sibling even when
        # lifecycle is missing. A manifest entry still covers a crash that
        # left no in-memory holder.
        seen: set[str] = set()
        for path in paths:
            profiles_dir = path.parent
            key = _profile_config_key(profiles_dir)
            if key in seen:
                continue
            seen.add(key)
            self._restore_profile_tree(profiles_dir, mission)
        for profiles_dir, mission_dir in pairs:
            key = _profile_config_key(profiles_dir)
            if key in seen:
                continue
            seen.add(key)
            self._restore_profile_tree(profiles_dir, mission_dir)

    def _lifecycle_profile_dirs(self, run_id: str) -> list[tuple[Path, str | None]]:
        lifecycle = self.lifecycle
        manifest = getattr(lifecycle, "manifest", None)
        getter = getattr(manifest, "get", None)
        if not callable(getter):
            return []
        try:
            run = getter(run_id)
        except Exception:
            return []
        profiles = run.get("profiles") if isinstance(run, dict) else getattr(run, "profiles", None)
        mission = run.get("mission") if isinstance(run, dict) else getattr(run, "mission", None)
        if not isinstance(profiles, str) or not profiles or not Path(profiles).is_absolute():
            return []
        mission_dir = mission if isinstance(mission, str) and mission else None
        return [(Path(profiles), mission_dir)]

    def _remember_profile_holder(self, config_path: Path, run_id: str, role: str) -> None:
        # Caller holds self._lock.
        key = _profile_config_key(config_path)
        self._profile_holders.setdefault(key, set()).add((run_id, role))
        self._profile_paths[key] = str(config_path)

    def _take_profile_holders(self, run_id: str, role: str | None) -> list[Path]:
        # Caller holds self._lock.
        released: list[Path] = []
        for key, holders in list(self._profile_holders.items()):
            if role is None:
                holders.difference_update(
                    {pair for pair in holders if pair[0] == run_id}
                )
            else:
                holders.discard((run_id, role))
            if holders:
                continue
            self._profile_holders.pop(key, None)
            raw = self._profile_paths.pop(key, None)
            if isinstance(raw, str) and raw:
                released.append(Path(raw))
        return released

    def _profile_blocked(self, config_path: Path) -> bool:
        key = _profile_config_key(config_path)
        with self._lock:
            return key in self._profile_holders or key in self._profile_preparing

    def _note_profile_release_error(self, config: Path, exc: BaseException) -> None:
        message = (
            f"profile_restore_failed path={config} {type(exc).__name__}: {exc}"
        )
        key = _profile_config_key(config)
        with self._lock:
            self.profile_release_errors.append(message)
            self._profile_pending_errors[key] = message
            self._profile_pending_paths[key] = str(config)
        writer = self.audit_writer
        write = getattr(writer, "write", None)
        if callable(write):
            try:
                write(_profile_restore_audit_event(message))
            except Exception:
                pass
        _LOG.error("%s", message)

    def _profile_errors_since(self, before: int) -> list[str]:
        with self._lock:
            if before < 0 or before > len(self.profile_release_errors):
                before = 0
            return list(self.profile_release_errors[before:])

    def _profile_pending_messages(self) -> list[str]:
        with self._lock:
            return list(self._profile_pending_errors.values())

    def _clear_profile_pending(self, config_path: Path) -> None:
        key = _profile_config_key(config_path)
        with self._lock:
            self._profile_pending_errors.pop(key, None)
            self._profile_pending_paths.pop(key, None)

    def _pending_profile_test_remains(self) -> bool:
        with self._lock:
            paths = [Path(raw) for raw in self._profile_pending_paths.values()]
        return any(not _pending_path_proven_clean(path) for path in paths)

    def _ensure_profile_prior(self, config_path: Path) -> dict:
        """Validate and return the prior without writing anything.

        Only a matching fingerprint can carry a prior across preparations.
        Otherwise the current document is the new baseline. Legacy sidecars
        can be replaced by prepare, but cannot authorize crash restoration.
        Prepare persists the returned sidecar using ``atomic_write_json``.
        """
        parent = config_path.parent
        if not _plain_dir(parent):
            if parent.exists() or parent.is_symlink():
                raise BindingPrepareError("instance_config_missing")
            return _prior_payload(None, kind="absent")
        if (config_path.exists() or config_path.is_symlink()) and not _plain_file(config_path):
            raise BindingPrepareError("instance_config_missing")
        sidecar = _profile_prior_path(config_path)
        if (sidecar.exists() or sidecar.is_symlink()) and not _plain_file(sidecar):
            raise BindingPrepareError("instance_config_missing")
        sidecar_text = _read_profile_text(sidecar)
        existing = _read_prior(sidecar) if sidecar_text is not None else None
        if sidecar_text is not None and existing is None:
            raise BindingPrepareError("instance_config_missing")
        document = _read_profile_document(config_path)
        if (
            existing is not None
            and document is not None
            and document.get("profile") == "test"
            and existing.get("prepared_sha256") is not None
            and hashlib.sha256(config_path.read_bytes()).hexdigest() in (
                existing.get("prepared_sha256"), existing.get("previous_prepared_sha256")
            )
        ):
            payload = dict(existing)
            saved = payload.get("document")
            if isinstance(saved, dict) and saved.get("profile") == "test":
                payload["document"] = dict(saved)
                payload["document"].pop("profile", None)
        elif document is not None:
            if document.get("profile") == "test":
                document = dict(document)
                document.pop("profile", None)
            payload = _prior_payload(document, kind="present")
        else:
            payload = _prior_payload(None, kind="absent")
        if not _profile_payload_fits(payload):
            raise BindingPrepareError("instance_config_missing")
        return payload

    def _restore_profile_tree(
        self,
        profiles_dir: Path,
        mission: str | None,
        extra_missions: tuple[str | None, ...] = (),
    ) -> None:
        config = profiles_dir / _PROFILE_CONFIG_NAME
        try:
            mission_list: list[str | None] = []
            for item in (mission, *extra_missions):
                if item not in mission_list:
                    mission_list.append(item)
            # A disappeared profiles directory is not a clean tree. The
            # absolute mission is named on its own and is inspected even
            # when the leaf cannot be stated.
            mission_clear = True
            for item in mission_list:
                if not self._mission_profiles_clear(profiles_dir, item):
                    mission_clear = False
            if mission_clear:
                self._clear_profile_pending(
                    profiles_dir.parent.parent / "mpmissions" / _PROFILE_CONFIG_NAME
                )
            if not _plain_dir(profiles_dir):
                if profiles_dir.exists() or profiles_dir.is_symlink():
                    self._note_profile_release_error(
                        config, ValueError("profiles_dir_not_plain")
                    )
                return
            for candidate in _configs_near(profiles_dir):
                self._finish_profile_restore(
                    candidate, owned=True, mission_clear=mission_clear
                )
        except Exception as exc:
            self._note_profile_release_error(config, exc)

    def _restore_profile_config(
        self, config_path: Path, *, owned: bool, mission: str | None = None,
        preserve_instance: str | None = None,
    ) -> None:
        try:
            parent = config_path.parent
            mission_clear = self._mission_profiles_clear(parent, mission)
            if mission_clear:
                self._clear_profile_pending(
                    parent.parent.parent / "mpmissions" / _PROFILE_CONFIG_NAME
                )
            if not _plain_dir(parent):
                if parent.exists() or parent.is_symlink():
                    self._note_profile_release_error(
                        config_path, ValueError("profiles_dir_not_plain")
                    )
                return
            self._finish_profile_restore(
                config_path, owned=owned, mission_clear=mission_clear,
                preserve_instance=preserve_instance,
            )
        except Exception as exc:
            self._note_profile_release_error(config_path, exc)

    def _finish_profile_restore(
        self, config_path: Path, *, owned: bool, mission_clear: bool,
        preserve_instance: str | None = None,
    ) -> None:
        if self._profile_blocked(config_path):
            return
        status = self._apply_profile_prior(
            config_path, owned=owned, allow_delete=mission_clear,
            preserve_instance=preserve_instance,
        )
        if status == "applied" and mission_clear:
            self._delete_prior_sidecar(config_path)
        if status in {"applied", "absent"}:
            self._clear_profile_pending(config_path)

    def _apply_profile_prior(
        self, config_path: Path, *, owned: bool, allow_delete: bool = True,
        preserve_instance: str | None = None,
    ) -> str:
        """``applied``, ``absent`` (nothing owed) or ``failed``.

        The replace uses the hash-checked ``runtime_state._atomic_write_text``
        underneath ``atomic_write_json``: a temporary file in the same
        directory, then ``os.replace``, with its bounded ``PermissionError``
        retry. This is not a second retry loop. The holder map is the existing
        ``ServerState._lock``; the file
        replace does not run while that lock is held.

        ``allow_delete`` is false while a ``$mission:`` copy is unresolved.
        Keep the borrowed bytes with their fingerprint until the whole tree
        can be restored, rather than exposing the mission copy or losing
        the ownership proof needed by a later recovery.
        """
        sidecar = _profile_prior_path(config_path)
        try:
            current_text = _read_profile_text(config_path)
            prior_text = _read_profile_text(sidecar)
            current = None if current_text is None else json.loads(current_text)
            if current_text is not None and not isinstance(current, dict):
                raise ValueError("profile_config_not_object")
        except (OSError, UnicodeError, ValueError) as exc:
            self._note_profile_release_error(config_path, exc)
            return "failed"
        prior = _read_prior(sidecar) if prior_text is not None else None
        if prior_text is None:
            self._clear_profile_pending(sidecar)
        if prior is None:
            if prior_text is not None:
                self._note_profile_release_error(
                    config_path, ValueError("profile_prior_invalid")
                )
                return "failed"
            if owned and current is not None and current.get("profile") == "test":
                self._note_profile_release_error(
                    config_path, ValueError("profile_prior_missing")
                )
                if not self._strip_profile_test(config_path):
                    return "failed"
                return "failed"
            return "absent"
        kind = prior.get("kind")
        try:
            fingerprint = (
                hashlib.sha256(config_path.read_bytes()).hexdigest()
                if current_text is not None else None
            )
            if (
                fingerprint is None
                or not isinstance(prior.get("prepared_sha256"), str)
                or fingerprint not in (
                    prior.get("prepared_sha256"), prior.get("previous_prepared_sha256")
                )
            ):
                raise ValueError("profile_prior_config_mismatch")
            if kind == "present" and preserve_instance is not None:
                document = dict(prior["document"])
                if document.get("instance") != preserve_instance:
                    document["instance"] = preserve_instance
                    prior = dict(prior, document=document)
                    if not _profile_payload_fits(prior):
                        raise ValueError("profile_prior_too_large")
                    from dayz_mcp.runtime_state import atomic_write_json

                    # Keep launch-failure fencing durable if restoration must
                    # wait for permissions, a mission repair or daemon restart.
                    atomic_write_json(sidecar, prior)
            # Keep the borrowed bytes and their fingerprint together until all
            # mission copies are clean. A partial restore cannot be replayed.
            if not allow_delete:
                raise ValueError("profile_delete_blocked")
            if kind == "absent":
                self._unlink_plain(config_path, expected_sha256=fingerprint)
            elif kind == "present":
                document = prior.get("document")
                if not isinstance(document, dict):
                    raise ValueError("profile_prior_invalid")
                document = dict(document)
                if document.get("profile") == "test":
                    document.pop("profile", None)
                if preserve_instance is not None:
                    document["instance"] = preserve_instance
                from dayz_mcp.runtime_state import _atomic_write_text

                text = json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n"
                _atomic_write_text(config_path, text, expected_sha256=fingerprint.upper())
            else:
                raise ValueError("profile_prior_invalid")
        except (OSError, RuntimeError, ValueError) as exc:
            self._note_profile_release_error(config_path, exc)
            return "failed"
        try:
            restored = _read_profile_document(config_path)
            if (kind == "absent" and restored is not None) or (
                kind == "present" and restored != document
            ):
                raise ValueError("profile_test_remains_or_restore_mismatch")
        except (OSError, UnicodeError, ValueError) as exc:
            self._note_profile_release_error(config_path, exc)
            return "failed"
        return "applied"

    def _unlink_plain(self, path: Path, *, expected_sha256: str | None = None) -> None:
        if expected_sha256 is not None:
            from dayz_mcp.runtime_state import _observe_expected_target, _verify_expected_target

            expected_sha256 = expected_sha256.upper()
            identity = _observe_expected_target(path, expected_sha256)
            _verify_expected_target(path, identity, expected_sha256)
        if not path.exists() and not path.is_symlink():
            return
        if not _plain_file(path):
            raise ValueError("profile_config_not_plain")
        try:
            path.unlink()
        except FileNotFoundError:
            return

    def _strip_profile_test(self, config_path: Path) -> bool:
        from dayz_mcp.runtime_state import atomic_write_json

        try:
            document = _read_profile_document(config_path)
            if document is None or document.get("profile") != "test":
                return True
            document.pop("profile", None)
            atomic_write_json(config_path, document)
            if _read_profile_document(config_path) != document:
                raise ValueError("profile_test_remains_or_restore_mismatch")
        except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
            self._note_profile_release_error(config_path, exc)
            return False
        return True

    def _mission_profiles_clear(self, profiles_dir: Path, mission: str | None) -> bool:
        """Strip ``profile=test`` from ``$mission:`` copies. True when none remain."""
        try:
            ok = self._strip_mission_profiles(profiles_dir, mission)
            if _mission_scan_blocked(profiles_dir):
                self._note_profile_release_error(
                    profiles_dir.parent.parent / "mpmissions" / _PROFILE_CONFIG_NAME,
                    ValueError("mission_scan_incomplete"),
                )
                return False
            return ok and not self._mission_has_profile_test(profiles_dir, mission)
        except OSError as exc:
            self._note_profile_release_error(
                profiles_dir.parent.parent / "mpmissions" / _PROFILE_CONFIG_NAME, exc
            )
            return False

    def _mission_has_profile_test(self, profiles_dir: Path, mission: str | None) -> bool:
        profile_key = _profile_config_key(profiles_dir / _PROFILE_CONFIG_NAME)
        for config in _mission_configs(profiles_dir, mission):
            if _profile_config_key(config) == profile_key:
                continue
            if self._profile_blocked(config):
                continue
            try:
                document = _read_profile_document(config)
            except (OSError, UnicodeError, ValueError) as exc:
                self._note_profile_release_error(config, exc)
                return True
            if document is not None and document.get("profile") == "test":
                self._note_profile_release_error(config, ValueError("profile_test_remains"))
                return True
        return False

    def _strip_mission_profiles(self, profiles_dir: Path, mission: str | None) -> bool:
        ok = True
        profile_key = _profile_config_key(profiles_dir / _PROFILE_CONFIG_NAME)
        for config in _mission_configs(profiles_dir, mission):
            if _profile_config_key(config) == profile_key or self._profile_blocked(config):
                continue
            try:
                document = _read_profile_document(config)
            except (OSError, UnicodeError, ValueError) as exc:
                self._note_profile_release_error(
                    config, ValueError(f"mission_profile_unreadable {type(exc).__name__}: {exc}")
                )
                ok = False
                continue
            if document is None or document.get("profile") != "test":
                self._clear_profile_pending(config)
                continue
            if not self._strip_profile_test(config):
                ok = False
                continue
            self._clear_profile_pending(config)
        return ok

    def _delete_prior_sidecar(self, config_path: Path) -> None:
        sidecar = _profile_prior_path(config_path)
        try:
            if _plain_file(sidecar):
                sidecar.unlink()
            elif sidecar.exists() or sidecar.is_symlink():
                return
            self._clear_profile_pending(sidecar)
        except FileNotFoundError:
            self._clear_profile_pending(sidecar)
        except OSError as exc:
            self._note_profile_release_error(sidecar, exc)

    def install_bound_peer(
        self,
        *,
        instance: str,
        role: str,
        pid: int,
        run_id: str = "testrun",
        creation_time_utc: str = "2026-08-18T00:00:00.000000Z",
    ) -> None:
        from dayz_mcp.process_lifecycle import _valid_uuid4

        if not _valid_uuid4(instance):
            raise ValueError("instance_malformed")
        with self._lock:
            self._station_epoch += 1
            self._bindings[instance] = Binding(
                instance=instance,
                run_id=run_id,
                role=role,
                epoch=self._station_epoch,
                pid=pid,
                creation_time_utc=creation_time_utc,
                state=BINDING_BOUND,
            )
            self._role_index[(run_id, role)] = instance
            self._note_peer_bound(self._bindings[instance])
            self._bound_queues.setdefault(instance, [])
            if self._test_identity_override is None:
                self._test_identity_override = TestIdentityOverride()
            self._test_identity_override.bind(instance, pid, creation_time_utc)
            self._ever_bound = True
        if self.lifecycle is None:
            self.lifecycle = _BoundPeerDispatchable(run_id)
        else:
            remember = getattr(self.lifecycle, "remember", None)
            if callable(remember):
                remember(run_id)

    def bound_instance_token(self, run_id: str, role: str = "server") -> str | None:
        """Pin of the BOUND peer for one run. None when that peer is not BOUND.

        The idle warden compares this across query_all_players and every
        notify_players. A change, or None, means the warning is not evidence.
        """

        if not isinstance(run_id, str) or not run_id or not isinstance(role, str):
            return None
        with self._lock:
            instance = self._role_index.get((run_id, role))
            binding = (
                self._bindings.get(instance) if isinstance(instance, str) else None
            )
            if (
                binding is None
                or binding.state != BINDING_BOUND
                or binding.run_id != run_id
                or binding.role != role
            ):
                return None
            return (
                f"{binding.instance}|{binding.epoch}|{binding.pid}|"
                f"{binding.creation_time_utc}"
            )

    def process_polled(
        self, run_id: str, pid: int, creation_time_utc: str
    ) -> bool | None:
        """Whether the bound process for this identity has polled, or None."""
        if (
            not isinstance(run_id, str)
            or not run_id
            or not isinstance(pid, int)
            or isinstance(pid, bool)
            or pid <= 0
        ):
            return None
        wanted = normalize_creation_time_utc(creation_time_utc)
        if wanted is None:
            return None
        with self._lock:
            for binding in self._bindings.values():
                if _binding_run_id(binding) != run_id:
                    continue
                if getattr(binding, "pid", None) != pid:
                    continue
                if normalize_creation_time_utc(
                    getattr(binding, "creation_time_utc", None)
                ) != wanted:
                    continue
                return binding.last_poll_at is not None
            return None

    def run_has_bound_binding(self, run_id: str) -> bool:
        """True iff a present binding for this run is BOUND. STARTING does not dispatch."""

        if not isinstance(run_id, str) or not run_id:
            return False
        with self._lock:
            return any(
                _binding_run_id(binding) == run_id and binding.state == BINDING_BOUND
                for binding in self._bindings.values()
            )

    def bound_run_ids(self) -> list[str]:
        """Sorted distinct run_ids of currently BOUND bindings."""

        with self._lock:
            run_ids = {
                rid
                for binding in self._bindings.values()
                if binding.state == BINDING_BOUND
                for rid in (_binding_run_id(binding),)
                if isinstance(rid, str) and rid
            }
        return sorted(run_ids)

    def _retire_instance_locked(
        self,
        instance: str,
        reason: str,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
    ) -> None:
        binding = self._bindings.get(instance)
        if binding is None:
            return
        self._station_epoch += 1
        queue = list(self._bound_queues.get(instance, []))
        _, retirement = fence_error("binding_retired", retirement_reason=reason)
        hint = retirement.get("hint")
        self._discard_queue(
            queue, "binding_retired", discarded_exec, finished_operations,
            hint=hint if isinstance(hint, str) else None,
        )
        self._retired_instances[instance] = (binding.role, reason)
        self._retired_instances.move_to_end(instance)
        while len(self._retired_instances) > RETIRED_INSTANCE_LIMIT:
            self._retired_instances.popitem(last=False)
        self._retired_roles.add(binding.role)
        if binding.role == "offline":
            self._retired_roles.update({"server", "client"})
        self._invalidate_caps_for_instance_locked(instance)
        retired_pid = binding.pid
        self._bindings.pop(instance, None)
        self._bound_queues.pop(instance, None)
        override = self._test_identity_override
        if override is not None:
            override.drop_instance(instance, retired_pid)
        # Result fences of already-dispatched ids survive retirement (P12).
        # Queued commands drop their fence in _mark_discarded.
        for close_id, row in list(self._lease_closes.items()):
            if row.get("instance") != instance or row.get("state") != "delivered":
                continue
            self._lease_closes.pop(close_id, None)
            self._append_close_outcome_locked(
                row, "discarded", reason="binding_retired"
            )

    def _peer_covers(self, binding: Binding, peer: str) -> bool:
        return binding.role == peer or binding.role == "offline"

    def _active_bindings_for_peer(self, peer: str) -> list[Binding]:
        return [
            binding
            for binding in self._bindings.values()
            if binding.state != BINDING_RETIRED and self._peer_covers(binding, peer)
        ]

    def _command_exempt_from_fence(self, command_id: object) -> bool:
        """P-J1: the daemon's own fire-and-forget cleanup survives the owner fence."""

        return isinstance(command_id, int) and (
            command_id in self._fire_and_forget_ids
            or command_id in self._lease_closes
        )

    def _drain_run_locked(
        self,
        run_id: str,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
    ) -> None:
        for instance, binding in list(self._bindings.items()):
            if binding.state == BINDING_RETIRED:
                continue
            if _binding_run_id(binding) != run_id:
                continue
            queue = self._bound_queues.get(instance)
            if not queue:
                continue
            kept: list[dict] = []
            for command in queue:
                if self._command_exempt_from_fence(command.get("id")):
                    kept.append(command)
                else:
                    self._mark_discarded(
                        command,
                        "run_not_owned",
                        discarded_exec,
                        finished_operations,
                    )
            queue[:] = kept

    def _flush_queue_discards(
        self,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
        *,
        expire: bool = True,
    ) -> None:
        """Note the discarded exec commands and close the discarded commands
        with the coordinator.

        retire_role, retire_run, drain_pending_for_run and fence_runs pass
        ``expire=False``. The lifecycle calls them with its own lock taken,
        and closing a command of a lease that has ended would begin the
        cleanup of that lease, which needs that lock (inbox 7edc). The next
        request that holds no such lock cleans the lease.
        """
        for expr, main_fn, command_id in discarded_exec:
            try:
                if self.exec_audit is not None:
                    self.exec_audit(expr, "discarded", main_fn, command_id)
            except Exception:
                pass
        self._finish_operations(finished_operations, expire=expire)

    def drain_pending_for_run(self, run_id: str) -> None:
        """Empty bound queues for this run without retiring the binding."""

        if not isinstance(run_id, str) or not run_id:
            return
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]] = []
        with self._lock:
            self._drain_run_locked(run_id, discarded_exec, finished_operations)
        self._flush_queue_discards(discarded_exec, finished_operations, expire=False)

    def fence_runs(self, run_ids: list[str]) -> None:
        """Raise the logical owner-fence and empty queues under the poll/enqueue lock."""

        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]] = []
        try:
            with self._lock:
                for run_id in run_ids:
                    if not isinstance(run_id, str) or not run_id:
                        continue
                    self._fenced_runs.add(run_id)
                    # Tombstone before drain: if raising the frontier fails,
                    # queues stay so the idle transition can revert closed.
                    self._tombstone_run_activity(run_id, fail_closed=True)
                    self._drain_run_locked(run_id, discarded_exec, finished_operations)
        finally:
            self._flush_queue_discards(discarded_exec, finished_operations, expire=False)

    def _tombstone_run_activity(
        self, run_id: str | None, *, fail_closed: bool = False
    ) -> None:
        # Caller may hold self._lock. Must not take _operation_lock.
        if not isinstance(run_id, str) or not run_id:
            return
        lifecycle = self.lifecycle
        tombstone = getattr(lifecycle, "tombstone_run_activity", None)
        if not callable(tombstone):
            return
        try:
            tombstone(run_id, now=time.time())
        except Exception:
            if fail_closed:
                raise
            return

    def unfence_runs(self, run_ids: list[str]) -> None:
        with self._lock:
            for run_id in run_ids:
                if isinstance(run_id, str) and run_id:
                    self._fenced_runs.discard(run_id)

    def _active_no_bridge_run_id(self) -> str | None:
        """A run of this daemon that loads no bridge, unless it is over."""
        lifecycle = self.lifecycle
        manifest = getattr(lifecycle, "manifest", None)
        lister = getattr(manifest, "list_runs", None)
        if not callable(lister):
            return None
        try:
            runs = lister()
        except Exception:
            return None
        for run in runs:
            if getattr(run, "state", None) == "EXITED":
                continue
            if getattr(run, "no_bridge", False) is True:
                run_id = getattr(run, "run_id", None)
                if isinstance(run_id, str) and run_id:
                    return run_id
        return None

    def _active_remote_server_run_id(self) -> str | None:
        """A run whose server is on another machine, while no other run is live.

        None as soon as one live row is not such a run: the verdict that skips
        the server must never cover a run with its server on this machine.
        """
        lifecycle = self.lifecycle
        manifest = getattr(lifecycle, "manifest", None)
        lister = getattr(manifest, "list_runs", None)
        if not callable(lister):
            return None
        try:
            runs = lister()
        except Exception:
            return None
        live = [run for run in runs if getattr(run, "state", None) != "EXITED"]
        if not live:
            return None
        if any(getattr(run, "remote_server", False) is not True for run in live):
            return None
        for run in live:
            run_id = getattr(run, "run_id", None)
            if isinstance(run_id, str) and run_id:
                return run_id
        return None

    def _durable_run_state(self, run_id: str | None) -> str | None:
        if not isinstance(run_id, str) or not run_id:
            return None
        lifecycle = self.lifecycle
        if lifecycle is None:
            return None
        manifest = getattr(lifecycle, "manifest", None)
        getter = getattr(manifest, "get", None)
        if not callable(getter):
            return None
        try:
            run = getter(run_id)
        except Exception:
            return _DURABLE_UNREADABLE
        if run is None:
            return "EXITED"
        state = getattr(run, "state", None)
        return state if isinstance(state, str) else None

    def _run_is_fenced(self, run_id: str | None) -> bool:
        return isinstance(run_id, str) and run_id in self._fenced_runs

    def _poll_should_hold_commands(self, run_id: str | None) -> bool:
        if self._run_is_fenced(run_id):
            return True
        if not isinstance(run_id, str) or not run_id:
            return False
        return not self._run_is_dispatchable(run_id)

    def _run_is_dispatchable(self, run_id: str | None) -> bool:
        """RUNNING or STARTING dispatch; a fenced or idle run dispatches nothing."""

        if self._run_is_fenced(run_id):
            return False
        return self._durable_run_state(run_id) in {"RUNNING", "STARTING"}

    def _revert_pending_blocks(self, run_id: str, owner_session: str | None) -> bool:
        """True when this session must not use a run whose revert has not landed.

        Reads the lifecycle's published view. The loopback lock is already
        held, so this does not take the lifecycle locks.
        """

        lifecycle = self.lifecycle
        if lifecycle is None:
            return False
        try:
            view = lifecycle._revert_pending_view
        except AttributeError:
            return False
        if not isinstance(view, tuple) or len(view) != 2:
            return True
        run_ids, launchers = view
        if not isinstance(run_ids, frozenset) or run_id not in run_ids:
            return False
        try:
            launcher = launchers[run_id]
        except (KeyError, TypeError, IndexError):
            launcher = None
        if isinstance(launcher, str) and launcher and owner_session == launcher:
            return False
        return True

    def _enqueue_run_rejection(
        self,
        run_id: str | None,
        *,
        mutation: bool,
        internal: bool,
        owner_session: str | None = None,
    ) -> str | None:
        _ = mutation
        if not isinstance(run_id, str) or not run_id:
            return None
        if not internal and self._revert_pending_blocks(run_id, owner_session):
            return "run_protected"
        if internal:
            # P-J1: a fenced RUNNING/STARTING run still accepts the daemon's own
            # cleanup. RUNNING_IDLE stays run_not_owned at enqueue: production
            # cleanup_owner runs before begin_release_owner, and the sealed
            # occupancy test asserts the Python API keeps the idle fence.
            state = self._durable_run_state(run_id)
            if state == _DURABLE_UNREADABLE or state is None:
                return "run_state_unavailable"
            if state in {"RUNNING", "STARTING"}:
                return None
            if state == "RUNNING_IDLE":
                return "run_not_owned"
            return "binding_retired"
        if self._run_is_fenced(run_id):
            return "run_not_owned"
        state = self._durable_run_state(run_id)
        if state in {"RUNNING", "STARTING"}:
            return None
        if state == "RUNNING_IDLE":
            return "run_not_owned"
        if state == _DURABLE_UNREADABLE or state is None:
            return "run_state_unavailable"
        return "binding_retired"

    def _fence_reject_response(
        self, code: str, *, peer: str | None = None
    ) -> tuple[int, dict]:
        if code == "run_state_unavailable":
            return 503, {"error": "run_state_unavailable"}
        if code == "bridge_disabled":
            return 409, {
                "error": "bridge_disabled",
                "run_id": self._active_no_bridge_run_id(),
            }
        if code == "server_remote":
            return 409, {
                "error": "server_remote",
                "run_id": self._active_remote_server_run_id(),
                "hint": _SERVER_REMOTE_HINT,
            }
        retirement_reason = None
        if code == "binding_retired" and peer is not None:
            with self._lock:
                # A present target may have its own terminal durable row. Never
                # attribute an older run's tombstone to that newer binding.
                if not self._active_bindings_for_peer(peer):
                    for role, reason in reversed(self._retired_instances.values()):
                        if role == peer or role == "offline":
                            retirement_reason = reason
                            break
        status, payload = fence_error(code, retirement_reason=retirement_reason)
        if code == "run_not_owned":
            payload["hint"] = _RUN_NOT_OWNED_HINT
        return status, payload

    def _enqueue_fence_target(
        self,
        peer: str,
        cmd: str,
        *,
        internal: bool = False,
        owner_session: str | None = None,
    ) -> tuple[str | None, list[dict] | None, str | None]:
        if self._active_no_bridge_run_id() is not None:
            return "bridge_disabled", None, None
        if peer == "server" and self._active_remote_server_run_id() is not None:
            return "server_remote", None, None
        mutation = command_requires_lease(cmd)
        candidates = self._active_bindings_for_peer(peer)
        bound = [binding for binding in candidates if binding.state == BINDING_BOUND]
        ambiguous = [
            binding for binding in candidates if binding.state == BINDING_AMBIGUOUS
        ]
        starting = [
            binding for binding in candidates if binding.state == BINDING_STARTING
        ]
        unreadable = [
            binding for binding in candidates if binding.state == BINDING_UNREADABLE
        ]
        if len(bound) > 1:
            return "instance_peer_collision", None, None
        if mutation:
            if len(bound) == 1:
                rejection = self._enqueue_run_rejection(
                    _binding_run_id(bound[0]),
                    mutation=True,
                    internal=internal,
                    owner_session=owner_session,
                )
                if rejection is not None:
                    return rejection, None, None
                instance = bound[0].instance
                return None, self._bound_queues.setdefault(instance, []), instance
            if ambiguous:
                return "instance_ambiguous", None, None
            if unreadable:
                return "creation_time_unreadable", None, None
            if starting:
                return "binding_not_ready", None, None
            if not candidates and (
                peer in self._retired_roles or "offline" in self._retired_roles
            ):
                return "binding_retired", None, None
            if self._seen_valid_inst_poll and not self._ever_bound:
                return "unbound_after_restart", None, None
            return "legacy_unbound", None, None
        if len(bound) == 1:
            rejection = self._enqueue_run_rejection(
                _binding_run_id(bound[0]),
                mutation=False,
                internal=internal,
                owner_session=owner_session,
            )
            if rejection is not None:
                return rejection, None, None
            instance = bound[0].instance
            return None, self._bound_queues.setdefault(instance, []), instance
        if ambiguous:
            return "instance_ambiguous", None, None
        if unreadable:
            return "creation_time_unreadable", None, None
        if starting:
            return "binding_not_ready", None, None
        if not candidates and (
            peer in self._retired_roles or "offline" in self._retired_roles
        ):
            return "binding_retired", None, None
        return None, self._legacy_queues[peer], None

    def _peer_queue_len(self, peer: str) -> int:
        total = len(self._legacy_queues[peer]) + self._exec_capacity_reserved[peer]
        for instance, queue in self._bound_queues.items():
            binding = self._bindings.get(instance)
            if binding is None or binding.state == BINDING_RETIRED:
                continue
            if not self._peer_covers(binding, peer):
                continue
            total += sum(
                1
                for command in queue
                if peer_for_command(str(command.get("cmd") or "")) == peer
            )
        return total

    def _iter_mutable_queues(self):
        yield from self._legacy_queues.items()
        yield from self._bound_queues.items()

    def _seal_command(
        self, command_id: int, instance: str | None, binding: Binding | None
    ) -> None:
        if not instance:
            return
        epoch = binding.epoch if binding is not None else self._station_epoch
        pid = 0
        if binding is not None and isinstance(binding.pid, int):
            pid = binding.pid
        self._command_fence[command_id] = (instance, epoch, pid)

    def resolve_poll_pid(self, instance: str | None, sock: object) -> int | None:
        if not instance:
            return None
        override = self._test_identity_override
        if override is not None:
            forced = override.pid_for(instance)
            if forced is not None:
                return forced
        pid = self._lookup_connected_pid(sock)
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            return pid
        return None

    def _lookup_creation_time(self, pid: int | None) -> str | None:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None
        override = self._test_identity_override
        if override is not None:
            forced = override.ctime_for(pid)
            if forced is not None:
                return forced
        reader = self._creation_time_fn
        if callable(reader):
            try:
                value = reader(pid)
            except Exception:
                return None
            if isinstance(value, str) and value:
                return value
        lifecycle = self.lifecycle
        if lifecycle is None:
            return None
        try:
            actual = lifecycle.guard.snapshot(pid)
        except Exception:
            return None
        if not isinstance(actual, dict):
            return None
        value = actual.get("creation_time_utc")
        return value if isinstance(value, str) and value else None

    def _tcp_connections(self) -> object:
        connections_fn = self._connections_fn
        if connections_fn is None:
            try:
                import psutil
            except ImportError:
                return None

            def connections_fn() -> object:
                return psutil.net_connections(kind="tcp")
        try:
            return connections_fn()
        except Exception:
            return None

    def _lookup_connected_pid(self, sock: object) -> int | None:
        # Direct scan. A 50ms table cache never contained the
        # connection of the next request (new TCP per poll); useful hit
        # rate measured 0. A failed lookup is instance_unattributed
        # this tick only. Keep-alive on the bridge (Enforce) is out of v1.
        if sock is None:
            return None
        table = self._tcp_connections()
        if table is None:
            return None
        try:
            from dayz_mcp.accredited_daemon_transport import _connected_server_pid

            return _connected_server_pid(sock, connections_fn=lambda: table)
        except Exception:
            return None

    def _flush_pending_audits(self) -> None:
        if not self._pending_audits:
            return
        writer = self.audit_writer
        write = getattr(writer, "write", None)
        if not callable(write):
            if self._lock._is_owned():
                self._pending_audits = []
                return
            with self._lock:
                self._pending_audits = []
            return
        if self._lock._is_owned():
            return
        with self._lock:
            if not self._pending_audits:
                return
            pending = self._pending_audits
            self._pending_audits = []
        for payload in pending:
            try:
                write(payload)
            except Exception:
                pass

    def _write_audit_payload(self, payload: dict[str, object]) -> None:
        writer = self.audit_writer
        write = getattr(writer, "write", None)
        if not callable(write):
            return
        if self._lock._is_owned():
            self._pending_audits.append(payload)
            return
        self._flush_pending_audits()
        writer = self.audit_writer
        write = getattr(writer, "write", None)
        if not callable(write):
            return
        try:
            write(payload)
        except Exception:
            pass

    def _audit_abandon_release(self, outcome: dict, reason: str) -> None:
        info = outcome.get("release_audit") if isinstance(outcome, dict) else None
        if not isinstance(info, dict):
            return
        body = info.get("body")
        if not isinstance(body, dict):
            return
        status = body.get("status")
        if status not in ("release_queued", "cleanup_degraded"):
            return
        payload: dict[str, object] = {
            "event": "abandon_release",
            "command_id": info.get("command_id"),
            "reason": reason,
            "answered": info.get("answered") is True,
            "duration_s": 0.0,
            "expected_instance_prefix": instance_prefix(
                info.get("expected_instance")
                if isinstance(info.get("expected_instance"), str)
                else None
            ),
        }
        payload.update(body)
        payload["decision"] = status
        self._write_audit_payload(payload)

    def touch_client(self) -> None:
        """Mark session-side (client) HTTP activity for the daemon idle watchdog."""
        with self._lock:
            self._last_client_request_at = self._now()

    def record_credential_recovery(self) -> None:
        with self._lock:
            self._credential_recovery_count = min(
                CREDENTIAL_RECOVERY_COUNT_MAX,
                self._credential_recovery_count + 1,
            )
            self._last_credential_recovery_at = self._now()

    def credential_recovery_snapshot(
        self,
        now: float | None = None,
    ) -> dict[str, object]:
        if now is None:
            now = self._now()
        with self._lock:
            count = self._credential_recovery_count
            recovered_at = self._last_credential_recovery_at
        age = (
            None
            if recovered_at is None
            else max(0.0, float(now) - recovered_at)
        )
        recent = age is not None and age <= CREDENTIAL_RECOVERY_TTL_S
        return {
            "recovered_count": count,
            "recent": recent,
            "last_recovered_age_s": age if recent else None,
        }

    def _live_profile_refusal(
        self, cmd: object, *, internal: bool
    ) -> tuple[int, dict] | None:
        # Daemon-internal commands (owner cleanup, releases) are not a
        # client sending a command, so the profile does not gate them.
        if internal:
            return None
        refusal = live_profile_refusal(
            cmd,
            enabled=self.live_profile,
            admin_enabled=self.live_admin_enabled,
        )
        if refusal is None:
            return None
        return 403, {"error": refusal}

    def enqueue_command(
        self,
        cmd: str,
        args: dict,
        peer: str | None = None,
        *,
        identity_payload: object = None,
        lease_token: str | None = None,
        operation_timeout_s: float = 0.0,
        internal: bool = False,
        expected_fence: object = _FENCE_OMITTED,
        lease_token_for_proof: str | None = None,
    ) -> tuple[int, dict]:
        live_refusal = self._live_profile_refusal(cmd, internal=internal)
        if live_refusal is not None:
            return live_refusal
        if expected_fence is _FENCE_OMITTED:
            parsed_fence = None
        else:
            parsed_fence = parse_binding_fence(expected_fence)
            if parsed_fence is None:
                return 400, {"error": "bad_binding_fence"}
        safe_operation_timeout_s, timeout_valid = _safe_operation_timeout(
            operation_timeout_s
        )
        proof_token = lease_token if lease_token_for_proof is None else lease_token_for_proof
        if proof_token is not None and not isinstance(proof_token, str):
            proof_token = None
        # Timeout validation stays after authorize to preserve lease-first ordering.
        if self.coordination is None or internal:
            # HTTP still names an admitter when no lease coordinator is wired.
            # Embedded callers omit the payload and stay on the local trust path.
            owner_client = None
            if not internal and identity_payload is not None:
                try:
                    owner_client = ClientIdentity.from_payload(identity_payload)
                except ValueError:
                    return 400, {"error": "invalid_identity"}
            return self._enqueue_command(
                cmd,
                args,
                peer,
                owner_client=owner_client,
                owner_lease_id=None,
                operation_timeout_s=safe_operation_timeout_s,
                internal=internal,
                expected_fence=parsed_fence,
                lease_token=proof_token if isinstance(proof_token, str) else None,
            )

        try:
            client = ClientIdentity.from_payload(identity_payload)
        except ValueError:
            return 400, {"error": "invalid_identity"}
        safe_cmd = cmd if isinstance(cmd, str) else ""
        safe_peer = peer if peer is None or isinstance(peer, str) else ""
        if lease_token is not None and not isinstance(lease_token, str):
            return 403, {"error": "lease_invalid"}
        safe_lease_token = lease_token

        # Authorization may fsync the durable audit. It deliberately happens before
        # taking the queue lock. Exact commit is the only authority linearization
        # point and runs under the queue lock immediately before publication.
        decision = self.coordination.authorize(
            client, safe_lease_token, safe_cmd, safe_operation_timeout_s
        )
        if not decision.allowed:
            payload: dict[str, object] = {"error": decision.error}
            audit_stage = public_audit_stage(decision.audit_stage)
            if audit_stage is not None:
                payload["audit_stage"] = audit_stage
            if decision.cleanup_degraded:
                payload["cleanup_degraded"] = list(decision.cleanup_degraded)
            if decision.error == "lease_required":
                blocked = self._version_block_fields(safe_peer)
                if blocked:
                    payload["version_state"] = blocked.get("state")
                    payload["expected"] = blocked.get("expected")
                    payload["got"] = blocked.get("got")
                    payload["detail"] = blocked.get("detail")
            return decision.http_status, payload

        retail_quarantine_reason = (
            self._retail_quarantine_reason()
            if command_requires_lease(safe_cmd)
            else None
        )
        if retail_quarantine_reason is not None:
            owner_session_id = decision.owner_session_id
            if (
                owner_session_id is None
                or decision.lease_id is None
                or decision.reservation_id is None
            ):
                return 409, {
                    "error": "retail_quarantine",
                    "reason": retail_quarantine_reason,
                }
            rejected = self.coordination.reject_reservation(
                owner_session_id,
                decision.lease_id,
                decision.reservation_id,
                "retail_quarantine",
            )
            rejected_payload: dict[str, object] = {
                "error": rejected.error,
                "reason": retail_quarantine_reason,
            }
            audit_stage = public_audit_stage(rejected.audit_stage)
            if audit_stage is not None:
                rejected_payload["audit_stage"] = audit_stage
            if rejected.cleanup_degraded:
                rejected_payload["cleanup_degraded"] = list(
                    rejected.cleanup_degraded
                )
            return rejected.http_status, rejected_payload

        payload = {}
        cleanup_degraded = list(decision.cleanup_degraded)
        reservation_owner = (
            (
                decision.owner_session_id,
                decision.lease_id,
                decision.reservation_id,
            )
            if decision.owner_session_id is not None
            and decision.lease_id is not None
            and decision.reservation_id is not None
            and command_requires_lease(safe_cmd)
            else None
        )
        command_accepted = False
        abort_reason = "enqueue_exception"

        def commit(command_id: int) -> bool:
            if reservation_owner is None:
                return True
            return self.coordination.commit_authorization(
                reservation_owner[0],
                reservation_owner[1],
                reservation_owner[2],
                command_id,
                safe_cmd,
                args,
            )

        try:
            if not timeout_valid:
                status, payload = 400, {"error": "bad_operation_timeout"}
            else:
                # Expiry may audit and run cleanup. Keep every side effect outside
                # the queue lock; exact commit below is memory-only and revalidates
                # the lease immediately before publication.
                cleanup_degraded.extend(self.coordination.expire_due())
                status, payload = self._enqueue_command(
                    safe_cmd,
                    args,
                    safe_peer,
                    owner_client=client,
                    owner_lease_id=decision.lease_id,
                    operation_timeout_s=safe_operation_timeout_s,
                    commit=commit if reservation_owner is not None else None,
                    expected_fence=parsed_fence,
                    lease_token=safe_lease_token
                    if isinstance(safe_lease_token, str)
                    else None,
                )
            if status != 200:
                error = payload.get("error")
                if isinstance(error, str):
                    abort_reason = error
                return status, payload
            command_accepted = True
            return status, payload
        finally:
            if reservation_owner is not None and not command_accepted:
                cleanup_degraded.extend(
                    self.coordination.abort_reservation(
                        reservation_owner[0],
                        reservation_owner[1],
                        reservation_owner[2],
                        abort_reason,
                    )
                )
            if cleanup_degraded:
                existing_degradation = payload.get("cleanup_degraded", [])
                payload["cleanup_degraded"] = list(
                    dict.fromkeys([*existing_degradation, *cleanup_degraded])
                )

    def _version_block_fields(self, peer: str | None) -> dict[str, object]:
        """Peer version fields when the destination is blocked. Empty if ok.

        Used both on the 409 version_blocked path and attached to a
        lease_required 423 so a missing token does not hide a PBO mismatch.
        """
        if not peer or self.version_validator is None:
            return {}
        with self._lock:
            poll_version = self._poll_versions.get(peer)
            last_poll_at = self._last_poll_at.get(peer)
        state = self.version_validator(poll_version)
        if last_poll_at is None:
            if state not in BLOCKED_VERSION_STATES:
                return {}
            return {
                "state": "never_polled_this_generation",
                "expected": EXPECTED_BRIDGE_VERSION,
                "got": None,
                "detail": "never_polled_this_generation",
            }
        if state not in BLOCKED_VERSION_STATES:
            return {}
        got: object = None
        if isinstance(poll_version, str) and poll_version:
            got = poll_version.partition("~")[0]
        if poll_version is None:
            detail = "poll did not include ver="
        else:
            detail = f"bridge_version {got!r} != {EXPECTED_BRIDGE_VERSION!r}"
        return {
            "state": state,
            "expected": EXPECTED_BRIDGE_VERSION,
            "got": got,
            "detail": detail,
        }

    def _capability_refusal_locked(
        self,
        peer: str,
        cmd: str,
        instance: str | None = None,
        args: object = None,
    ) -> str | None:
        """None when this command may be queued or delivered. Caller holds the lock.

        A missing, stale, aged or foreign-binding census is
        bridge_capability_missing. An announced census with a missing or
        different arg-contract hash is arg_contract_mismatch, and that wins
        over a missing command name. args matter only to world_spawn,
        inventory_give and scene_raycast (_requires_capability_admission).
        """
        if not _requires_capability_admission(cmd, args):
            return None
        from dayz_mcp.bridge_readiness import EXPECTED_SERVER_ARG_CONTRACT_HASH

        view = self._capabilities_view_locked(peer)
        if view.get("state") != "announced":
            return "bridge_capability_missing"
        entry = self._peer_caps.get(peer)
        if not isinstance(entry, dict):
            return "bridge_capability_missing"
        announced_at = entry.get("announced_at")
        if (
            not isinstance(announced_at, (int, float))
            or isinstance(announced_at, bool)
            or (self._now() - float(announced_at)) >= PEER_STALE_S
        ):
            return "bridge_capability_missing"
        if not isinstance(instance, str) or instance != entry.get("instance"):
            return "bridge_capability_missing"
        announced_hash = view.get("announced_arg_contract_hash")
        if (
            not isinstance(announced_hash, str)
            or announced_hash != EXPECTED_SERVER_ARG_CONTRACT_HASH
        ):
            return "arg_contract_mismatch"
        announced = view.get("announced_commands")
        if cmd in _EXPANSION_ADMISSION_COMMANDS:
            # Specific adapter branch (plan 2.2), after the common census
            # and ach guards above: it replaces the generic missing-verb
            # refusal, so it must not sit behind that return.
            if not isinstance(announced, list) or cmd not in announced:
                return "expansion_unavailable:adapter_not_loaded"
            from dayz_mcp.bridge_readiness import (
                EXPECTED_EXPANSION_AI_ARG_CONTRACT_HASH,
            )

            xai = view.get("announced_expansion_arg_contract_hash")
            if (
                not isinstance(xai, str)
                or not _XAI_HASH.match(xai)
                or xai != EXPECTED_EXPANSION_AI_ARG_CONTRACT_HASH
            ):
                return "expansion_unavailable:adapter_contract_mismatch"
            if cmd in _EXPANSION_NEW_MUTATION_COMMANDS and (
                not self._run_close_supported_locked(instance)
            ):
                return "expansion_unavailable:lease_close_not_supported"
            return None
        if not isinstance(announced, list) or cmd not in announced:
            return "bridge_capability_missing"
        return None

    def _run_close_supported_locked(self, server_instance: str | None) -> bool:
        """Plan 5.1: every peer the run binds announces its real close.

        Caller holds the lock. The required peers are the ones covered by
        the run's live bindings (server and client, or both roles of an
        offline binding). Each must pass the same destination test the
        lease close itself uses (_close_destination_locked), so instance
        and generation must be current. With bridge v12 no peer announces
        its close, so this stays False and new adapter mutations stay
        inert, which is the designed behaviour.
        """

        if not isinstance(server_instance, str) or not server_instance:
            return False
        server_binding = self._bindings.get(server_instance)
        if server_binding is None or server_binding.state != BINDING_BOUND:
            return False
        run_id = _binding_run_id(server_binding)
        if run_id is None:
            return False
        run_bindings = [
            binding
            for binding in self._bindings.values()
            if binding.state != BINDING_RETIRED
            and _binding_run_id(binding) == run_id
        ]
        required: set[str] = set()
        for binding in run_bindings:
            for peer in ("server", "client"):
                if self._peer_covers(binding, peer):
                    required.add(peer)
        if not required:
            return False
        for peer in sorted(required):
            bound = [
                binding
                for binding in run_bindings
                if binding.state == BINDING_BOUND and self._peer_covers(binding, peer)
            ]
            if len(bound) != 1:
                return False
            ok, _cause = self._close_destination_locked(bound[0].instance, peer)
            if not ok:
                return False
            # Fail closed until the coordinator knows this peer: without
            # the note_peer_bound registration (confirm/install_bound_peer
            # or the coordination setter replay) no lease-end round opens
            # and no close is ever sent for it.
            coordination = self.coordination
            if not hasattr(coordination, "peer_registered"):
                return False
            if not coordination.peer_registered(run_id, peer, bound[0].instance):
                return False
        return True

    def _expansion_refusal_payload(self, refusal: str) -> dict:
        """Public payload for a refusal: expansion ones carry their detail."""

        if refusal.startswith("expansion_unavailable:"):
            return {
                "error": "expansion_unavailable",
                "detail": refusal.partition(":")[2],
            }
        return {"error": refusal}

    def _client_announce_refusal_locked(
        self, peer: str, cmd: str, instance: str | None
    ) -> str | None:
        """None when this client command was announced by the destination now bound.

        Caller holds the lock. A census from another instance, or one that
        does not name the command (or the command _CLIENT_ANNOUNCED_WITH
        pairs it with), refuses it with the command's code in
        _CLIENT_ANNOUNCED_COMMANDS (hold_not_supported for action_hold and
        bridge_capability_missing for the other verbs). Internal commands are
        checked too. Re-checked at delivery so a destination change after
        enqueue cannot hand the verb to an older PBO.
        """

        if cmd not in _CLIENT_ANNOUNCED_COMMANDS or peer != "client":
            return None
        refusal = _CLIENT_ANNOUNCED_COMMANDS[cmd]
        view = self._capabilities_view_locked(peer)
        if view.get("state") != "announced":
            return refusal
        entry = self._peer_caps.get(peer)
        if not isinstance(entry, dict):
            return refusal
        announced_at = entry.get("announced_at")
        if (
            not isinstance(announced_at, (int, float))
            or isinstance(announced_at, bool)
            or (self._now() - float(announced_at)) >= PEER_STALE_S
        ):
            return refusal
        if not isinstance(instance, str) or instance != entry.get("instance"):
            return refusal
        announced = view.get("announced_commands")
        if not isinstance(announced, list) or cmd not in announced:
            return refusal
        paired = _CLIENT_ANNOUNCED_WITH.get(cmd)
        if paired is not None and paired not in announced:
            return refusal
        return None

    def _invalidate_caps_for_instance_locked(self, instance: str) -> None:
        """Drop announcements that named a binding which is no longer current."""
        for peer, entry in list(self._peer_caps.items()):
            if isinstance(entry, dict) and entry.get("instance") == instance:
                self._peer_caps.pop(peer, None)

    def enqueue_bot_stops_for_lease(self, lease_id: str) -> dict[str, int]:
        """Best-effort bot_stop for dummies that lease started. TTL still bounds them.

        Caller should hold the queue lock so the fire-and-forget registration
        cannot race delivery. The commands are owner-cleanup, not ownerless
        mutations: delivery authorizes only this registered set.
        """
        if not isinstance(lease_id, str) or not lease_id:
            return {"enqueued": 0, "failed": 0}
        with self._lock:
            object_ids = sorted(self._bot_by_lease.pop(lease_id, set()))
            enqueued = 0
            failed = 0
            for object_id in object_ids:
                status, payload = self.enqueue_command(
                    "bot_stop",
                    {"object_id": object_id},
                    peer="server",
                    internal=True,
                )
                command_id = payload.get("id") if isinstance(payload, dict) else None
                if status == 200 and isinstance(command_id, int):
                    self._fire_and_forget_ids.add(command_id)
                    enqueued += 1
                else:
                    failed += 1
        return {"enqueued": enqueued, "failed": failed}

    def _enqueue_command(
        self,
        cmd: str,
        args: dict,
        peer: str | None,
        *,
        owner_client: ClientIdentity | None,
        owner_lease_id: str | None,
        operation_timeout_s: float = 0.0,
        commit: Callable[[int], bool] | None = None,
        internal: bool = False,
        expected_fence: dict | None = None,
        lease_token: str | None = None,
    ) -> tuple[int, dict]:
        live_refusal = self._live_profile_refusal(cmd, internal=internal)
        if live_refusal is not None:
            return live_refusal
        if cmd not in self.whitelisted_commands():
            return 400, {"error": "not_whitelisted"}
        if not isinstance(args, dict):
            return 400, {"error": "bad_args"}
        args_ok, args_error = validate_command_args(cmd, args)
        if not args_ok:
            return 400, {"error": args_error or "bad_args"}

        command_peer = peer_for_command(cmd)
        if peer is None:
            peer = command_peer
        if peer not in VALID_PEERS or peer != command_peer:
            return 400, {"error": "bad_peer"}

        # A run without the bridge refuses every command before any other gate,
        # so an older run's peer or version cannot answer for it instead.
        if self._active_no_bridge_run_id() is not None:
            with self._lock:
                self._fence_reject_counts["bridge_disabled"] = (
                    self._fence_reject_counts.get("bridge_disabled", 0) + 1
                )
            return self._fence_reject_response("bridge_disabled", peer=peer)

        # A server verb has no peer here while the run's server is on another
        # machine: refuse it at once, as bridge_disabled does for its run.
        if peer == "server" and self._active_remote_server_run_id() is not None:
            with self._lock:
                self._fence_reject_counts["server_remote"] = (
                    self._fence_reject_counts.get("server_remote", 0) + 1
                )
            return self._fence_reject_response("server_remote", peer=peer)

        # Version gate at the enqueue ingress (daemon authority, d): reject before
        # queueing when the target peer is on a blocked version. Active only when a
        # validator is wired (MCP/daemon path); the bare harness shim passes none,
        # so its back-compat behavior is unchanged. record_poll keeps the delivery
        # gate independently.
        if self.version_validator is not None:
            with self._lock:
                poll_version = self._poll_versions.get(peer)
                client_polled = (
                    cmd == "player_set_stance"
                    and self._last_poll_at.get("client") is not None
                    and any(
                        binding.state == BINDING_BOUND
                        and self._peer_covers(binding, "client")
                        for binding in self._bindings.values()
                    )
                )
                client_version = self._poll_versions.get("client") if client_polled else None
            state = self.version_validator(poll_version)
            if state in BLOCKED_VERSION_STATES:
                blocked = self._version_block_fields(peer)
                payload: dict[str, object] = {"error": "version_blocked", "state": state}
                payload.update(blocked)
                return 409, payload
            if client_polled:
                client_state = self.version_validator(client_version)
                if client_state in BLOCKED_VERSION_STATES:
                    blocked = self._version_block_fields("client")
                    payload = {"error": "version_blocked", "state": client_state}
                    payload.update(blocked)
                    return 409, payload

        if cmd == "exec_enforce":
            return self._enqueue_exec_enforce(
                args,
                peer,
                owner_client,
                owner_lease_id,
                operation_timeout_s,
                commit,
                internal=internal,
                expected_fence=expected_fence,
                lease_token=lease_token,
            )

        commanded_run_id: str | None = None
        activity_epoch: float | None = None
        owner_session = owner_client.session_id if owner_client is not None else None
        # d17c-a: a client-peer command whose exact destination's registered
        # client is known dead is refused at once. The native identity probe
        # runs with the loopback lock released, so admission resolves the
        # fence twice and the publication pass revalidates the destination
        # pin: a destination that changed while the probe ran never inherits
        # the death verdict. The verdict is also tied to the pinned process
        # identity: a snapshot that never observed the pinned client (a
        # reattach confirmed against the station before its record is
        # published) reads unknown instead of inheriting the superseded
        # client's death.
        gate_pin: tuple[str, str, int, int | None, str | None] | None = None
        with self._lock:
            error, queue, fence_instance, gate_pin = self._admit_enqueue_locked(
                peer, cmd, internal=internal, owner_session=owner_session, args=args
            )
            if error is not None:
                return error
            if gate_pin is None:
                status, payload, commanded_run_id, activity_epoch = (
                    self._publish_enqueue_locked(
                        cmd,
                        args,
                        peer,
                        queue,
                        fence_instance,
                        owner_client=owner_client,
                        owner_lease_id=owner_lease_id,
                        operation_timeout_s=operation_timeout_s,
                        commit=commit,
                        internal=internal,
                        expected_fence=expected_fence,
                        lease_token=lease_token,
                    )
                )
                if status != 200:
                    return status, payload
        if gate_pin is not None:
            gate_verdict = self._registered_client_verdict(
                gate_pin[1], (gate_pin[3], gate_pin[4])
            )
            with self._lock:
                error, queue, fence_instance, repin = self._admit_enqueue_locked(
                    peer, cmd, internal=internal, owner_session=owner_session, args=args
                )
                if error is not None:
                    return error
                if repin == gate_pin and gate_verdict == "dead":
                    return 409, {
                        "error": "client_process_gone",
                        "run_id": gate_pin[1],
                        "hint": _CLIENT_PROCESS_GONE_HINT,
                    }
                status, payload, commanded_run_id, activity_epoch = (
                    self._publish_enqueue_locked(
                        cmd,
                        args,
                        peer,
                        queue,
                        fence_instance,
                        owner_client=owner_client,
                        owner_lease_id=owner_lease_id,
                        operation_timeout_s=operation_timeout_s,
                        commit=commit,
                        internal=internal,
                        expected_fence=expected_fence,
                        lease_token=lease_token,
                    )
                )
                if status != 200:
                    return status, payload

        try:
            if not internal:
                self._note_run_command_activity(
                    owner_client, run_id=commanded_run_id, now=activity_epoch
                )
        except Exception:
            pass
        return 200, payload

    def _admit_enqueue_locked(
        self,
        peer: str,
        cmd: str,
        *,
        internal: bool,
        owner_session: str | None,
        args: object = None,
    ) -> tuple[
        tuple[int, dict] | None,
        list[dict] | None,
        str | None,
        tuple[str, str, int, int | None, str | None] | None,
    ]:
        """Fence, capacity and gate-destination resolution under the lock.

        Returns (error, queue, instance, client_gate_pin): error is the refusal
        to answer with, and the pin is the exact bound client destination a
        client-peer command would publish to, or None when there is none to
        gate on. Caller holds self._lock; the probe that may follow must not.
        """
        if self._stopping:
            return (409, {"error": "enqueue_cancelled"}), None, None, None
        fence_error_code, queue, fence_instance = self._enqueue_fence_target(
            peer, cmd, internal=internal, owner_session=owner_session
        )
        if fence_error_code is not None or queue is None:
            code = fence_error_code or "legacy_unbound"
            self._fence_reject_counts[code] = (
                self._fence_reject_counts.get(code, 0) + 1
            )
            return self._fence_reject_response(code, peer=peer), None, None, None
        if self._peer_queue_len(peer) >= MAX_QUEUE:
            return (429, {"error": "queue_full"}), None, None, None
        refusal = self._capability_refusal_locked(peer, cmd, fence_instance, args)
        if refusal is not None:
            return (409, self._expansion_refusal_payload(refusal)), None, None, None
        client_refusal = self._client_announce_refusal_locked(
            peer, cmd, fence_instance
        )
        if client_refusal is not None:
            return (409, {"error": client_refusal}), None, None, None
        pin = None
        if peer == "client" and not internal:
            pin = self._client_gate_pin_locked(fence_instance)
        return None, queue, fence_instance, pin

    def _client_gate_pin_locked(
        self, instance: str | None
    ) -> tuple[str, str, int, int | None, str | None] | None:
        """Identity pin of the exact bound client destination, or None.

        Caller holds self._lock. The pin carries the instance, the run it
        serves, the station epoch and the announced process identity: any
        rebind, replace or confirm produces a different pin, so a death
        verdict captured for one destination is never inherited by another.
        """
        if not instance:
            return None
        binding = self._bindings.get(instance)
        if binding is None or binding.state != BINDING_BOUND:
            return None
        run_id = _binding_run_id(binding)
        if not run_id:
            return None
        return (
            instance,
            run_id,
            binding.epoch,
            binding.pid if isinstance(binding.pid, int) else None,
            binding.creation_time_utc,
        )

    def _registered_client_verdict(
        self, run_id: str, destination: tuple[int | None, str | None]
    ) -> str:
        """alive, dead, unknown or none for the run's registered client.

        d17c-a: identity-sensitive admission classifies the registered client
        and offline records through the lifecycle's full native identity
        check, never through a PID census. destination is the pinned (pid,
        creation_time) of the exact bound destination, and the helper reads a
        death only when its snapshot observed that identity, so a client
        confirmed against the station before its record is published keeps
        today's admission instead of inheriting the superseded client's
        death. Called with the loopback lock released. An unavailable or
        older lifecycle without the helper, a failed probe, a destination
        whose identity cannot be tied to the probe, or a foreign shape is
        unknown, which keeps today's admission path instead of guessing a
        death.
        """
        classify = getattr(
            self.lifecycle, "classify_registered_client_liveness", None
        )
        if not callable(classify):
            return "unknown"
        pinned_pid, pinned_creation_time = destination
        if (
            not isinstance(pinned_pid, int)
            or isinstance(pinned_pid, bool)
            or not isinstance(pinned_creation_time, str)
            or not pinned_creation_time
        ):
            return "unknown"
        try:
            verdict = classify(
                run_id, destination=(pinned_pid, pinned_creation_time)
            )
        except Exception:
            return "unknown"
        return verdict if verdict in _CLIENT_GATE_VERDICTS else "unknown"

    def _publish_enqueue_locked(
        self,
        cmd: str,
        args: dict,
        peer: str,
        queue: list[dict],
        fence_instance: str | None,
        *,
        owner_client: ClientIdentity | None,
        owner_lease_id: str | None,
        operation_timeout_s: float,
        commit: Callable[[int], bool] | None,
        internal: bool,
        expected_fence: dict | None = None,
        lease_token: str | None = None,
    ) -> tuple[int, dict, str | None, float | None]:
        """Assign the id, seal and append one admitted command.

        Caller holds self._lock and admission passed immediately before, so
        the exact commit below stays the authority linearization point.
        The binding fence is compared again here, including after a probe
        that dropped this lock.
        """
        refusal = self._binding_admission_locked(
            peer, expected_fence, internal=internal
        )
        if refusal is not None:
            return refusal[0], refusal[1], None, None
        binding_for_hold = (
            self._bindings.get(fence_instance) if fence_instance else None
        )
        hold_run_id = _binding_run_id(binding_for_hold)
        if cmd == "action_hold":
            if isinstance(hold_run_id, str) and hold_run_id in self._hold_blocked_runs:
                return 409, {"error": "hold_unreconciled"}, None, None
        # Mint before the release plan so action_hold_cancel sees this hold_id.
        minted_hold_id: str | None = None
        if cmd == "action_hold":
            minted_hold_id = uuid.uuid4().hex
            while minted_hold_id in self._holds:
                minted_hold_id = uuid.uuid4().hex
            args = dict(args)
            args["hold_id"] = minted_hold_id
        command_id = self._next_id
        self._next_id += 1
        release_plan: tuple[str, dict] | None = None
        if not internal:
            release_plan, release_error = self._prepare_release_locked(
                cmd, command_id, args
            )
            if release_error is not None:
                return 400, {"error": release_error}, None, None
        command = {
            "id": command_id,
            "cmd": cmd,
            "args": args,
            "_broker_pin": self._destination_pin_locked(peer, fence_instance),
        }
        if commit is not None and not commit(command_id):
            return 409, {"error": "lease_invalid"}, None, None
        if owner_client is not None and owner_lease_id is not None:
            self._command_owner[command_id] = (owner_client, owner_lease_id)
        if cmd == "bot_start" and isinstance(owner_lease_id, str) and owner_lease_id:
            raw_object_id = args.get("object_id")
            if (
                isinstance(raw_object_id, int)
                and not isinstance(raw_object_id, bool)
                and raw_object_id > 0
            ):
                self._bot_by_lease.setdefault(owner_lease_id, set()).add(
                    raw_object_id
                )
        if cmd == "action_hold" and minted_hold_id is not None:
            owner_session = (
                owner_client.session_id if owner_client is not None else ""
            )
            self._holds[minted_hold_id] = {
                "command_id": command_id,
                "session_id": owner_session,
                "lease_id": owner_lease_id or "",
                "run_id": hold_run_id or "",
                "instance": fence_instance or "",
                "epoch": binding_for_hold.epoch if binding_for_hold is not None else 0,
                "pid": (
                    binding_for_hold.pid
                    if binding_for_hold is not None
                    and isinstance(binding_for_hold.pid, int)
                    else 0
                ),
                "delivered": False,
                "closed": False,
                "needs_fence": False,
            }
            self._hold_by_command[command_id] = minted_hold_id
        queue.append(command)
        self._wake_command_waiters_locked(peer)
        enqueued_at = self._now()
        self._enqueued_at[command_id] = enqueued_at
        if operation_timeout_s > 0.0:
            self._operation_deadlines[command_id] = (
                enqueued_at + operation_timeout_s
            )
        binding = (
            self._bindings.get(fence_instance) if fence_instance else None
        )
        self._seal_command(command_id, fence_instance, binding)
        commanded_run_id = _binding_run_id(binding)
        if command_requires_lease(cmd) and (
            fence_instance is None
            or binding is None
            or binding.state != BINDING_BOUND
        ):
            self._unaccredited_mutation_enqueues += 1
        activity_epoch: float | None = None
        if not internal and isinstance(commanded_run_id, str) and commanded_run_id:
            activity_epoch = time.time()
        self._remember_broker_row_locked(
            command_id,
            cmd=cmd,
            args=args,
            peer=peer,
            fence_instance=fence_instance,
            owner_client=owner_client,
            owner_lease_id=owner_lease_id,
            lease_token=lease_token,
            release_plan=release_plan,
            internal=internal,
        )
        response: dict[str, object] = {
            "id": command_id,
            "peer": peer,
            "cmd": cmd,
            "daemon_generation": self.daemon_generation,
        }
        if minted_hold_id is not None:
            response["hold_id"] = minted_hold_id
        return (
            200,
            response,
            commanded_run_id,
            activity_epoch,
        )

    def _prepare_release_locked(
        self, cmd: str, command_id: int, args: dict
    ) -> tuple[tuple[str, dict] | None, str | None]:
        registered = self._release_by_source.get(cmd)
        if registered is None:
            return None, None
        target, builder = registered
        try:
            built = builder(command_id, copy.deepcopy(args))
        except Exception:
            return None, "bad_release_builder"
        if not isinstance(built, dict):
            return None, "bad_release_builder"
        args_ok, _args_error = validate_command_args(target, built)
        if not args_ok:
            return None, "bad_release_builder"
        return (target, built), None

    def _remember_broker_row_locked(
        self,
        command_id: int,
        *,
        cmd: str,
        args: dict,
        peer: str,
        fence_instance: str | None,
        owner_client: ClientIdentity | None,
        owner_lease_id: str | None,
        lease_token: str | None,
        release_plan: tuple[str, dict] | None,
        internal: bool,
    ) -> None:
        proof = None
        if isinstance(lease_token, str) and lease_token and owner_lease_id:
            proof = self._lease_proof(lease_token)
        self._broker_rows[command_id] = {
            "owner": owner_client,
            "lease_id": owner_lease_id,
            "lease_proof": proof,
            "cmd": cmd,
            "args": copy.deepcopy(args) if isinstance(args, dict) else {},
            "pin": self._destination_pin_locked(peer, fence_instance),
            "state": "queued",
            "release": None if internal else release_plan,
            "internal": internal,
        }

    def _enqueue_exec_enforce(
        self,
        args: dict,
        peer: str,
        owner_client: ClientIdentity | None,
        owner_lease_id: str | None,
        operation_timeout_s: float,
        commit: Callable[[int], bool] | None = None,
        internal: bool = False,
        expected_fence: dict | None = None,
        lease_token: str | None = None,
    ) -> tuple[int, dict]:
        expr = args.get("expr", "")
        main_fn = args.get("main_fn", "")
        expr_text = expr if isinstance(expr, str) else ""
        main_fn_text = main_fn if isinstance(main_fn, str) else ""

        if self.exec_allowlist is None or self.exec_audit is None:
            return 403, {"error": "exec_not_allowed"}
        if expr_text == "" or expr_text not in self.exec_allowlist:
            try:
                self.exec_audit(expr_text, "denied", main_fn_text, None)
            except Exception:
                return 503, {"error": "audit_failed"}
            return 403, {"error": "exec_not_allowed"}

        # Reserve both capacity and id before the durable "allowed" audit. Every
        # enqueue path counts this reservation, so no concurrent command can consume
        # the promised slot while audit I/O runs outside the state lock.
        owner_session = owner_client.session_id if owner_client is not None else None
        with self._lock:
            if self._stopping:
                return 409, {"error": "enqueue_cancelled"}
            early_fence = self._binding_admission_locked(
                peer, expected_fence, internal=internal
            )
            if early_fence is not None:
                return early_fence
            fence_error_code, _queue, _fence_instance = self._enqueue_fence_target(
                peer, "exec_enforce", internal=internal, owner_session=owner_session
            )
            if fence_error_code is not None:
                self._fence_reject_counts[fence_error_code] = (
                    self._fence_reject_counts.get(fence_error_code, 0) + 1
                )
                return self._fence_reject_response(fence_error_code, peer=peer)
            if self._peer_queue_len(peer) >= MAX_QUEUE:
                return 429, {"error": "queue_full"}
            command_id = self._next_id
            self._next_id += 1
            self._exec_capacity_reserved[peer] += 1
            enqueue_generation = self._enqueue_generation

        try:
            self.exec_audit(expr_text, "allowed", main_fn_text, command_id)
        except Exception:
            with self._lock:
                self._exec_capacity_reserved[peer] -= 1
            return 503, {"error": "audit_failed"}

        command_args = dict(args)
        command_args["expr"] = expr_text
        command_args["main_fn"] = main_fn_text
        command = {"id": command_id, "cmd": "exec_enforce", "args": command_args}
        commit_failed = False
        capacity_lost = False
        fence_lost = False
        binding_refusal: tuple[int, dict] | None = None
        fence_error_code: str | None = None
        commanded_run_id: str | None = None
        activity_epoch: float | None = None
        with self._lock:
            fence_error_code, queue, fence_instance = self._enqueue_fence_target(
                peer, "exec_enforce", internal=internal, owner_session=owner_session
            )
            self._exec_capacity_reserved[peer] -= 1
            if fence_error_code is not None or queue is None:
                fence_lost = True
                if fence_error_code is not None:
                    self._fence_reject_counts[fence_error_code] = (
                        self._fence_reject_counts.get(fence_error_code, 0) + 1
                    )
            elif self._stopping or self._enqueue_generation != enqueue_generation:
                fence_lost = True
            elif self._peer_queue_len(peer) >= MAX_QUEUE:
                capacity_lost = True
            elif commit is not None and not commit(command_id):
                commit_failed = True
            else:
                late_fence = self._binding_admission_locked(
                    peer, expected_fence, internal=internal
                )
                if late_fence is not None:
                    binding_refusal = late_fence
                else:
                    release_plan, release_error = (None, None)
                    if not internal:
                        release_plan, release_error = self._prepare_release_locked(
                            "exec_enforce", command_id, command_args
                        )
                    if release_error is not None:
                        binding_refusal = (400, {"error": release_error})
                    else:
                        command["_broker_pin"] = self._destination_pin_locked(
                            peer, fence_instance
                        )
                        queue.append(command)
                        self._wake_command_waiters_locked(peer)
                        self._remember_broker_row_locked(
                            command_id,
                            cmd="exec_enforce",
                            args=command_args,
                            peer=peer,
                            fence_instance=fence_instance,
                            owner_client=owner_client,
                            owner_lease_id=owner_lease_id,
                            lease_token=lease_token,
                            release_plan=release_plan,
                            internal=internal,
                        )
                        enqueued_at = self._now()
                        self._enqueued_at[command_id] = enqueued_at
                        if operation_timeout_s > 0.0:
                            self._operation_deadlines[command_id] = (
                                enqueued_at + operation_timeout_s
                            )
                        if owner_client is not None and owner_lease_id is not None:
                            self._command_owner[command_id] = (
                                owner_client,
                                owner_lease_id,
                            )
                        binding = (
                            self._bindings.get(fence_instance)
                            if fence_instance
                            else None
                        )
                        self._seal_command(command_id, fence_instance, binding)
                        commanded_run_id = _binding_run_id(binding)
                        if (
                            fence_instance is None
                            or binding is None
                            or binding.state != BINDING_BOUND
                        ):
                            self._unaccredited_mutation_enqueues += 1
                        if (
                            not internal
                            and isinstance(commanded_run_id, str)
                            and commanded_run_id
                        ):
                            activity_epoch = time.time()

        if binding_refusal is not None:
            try:
                self.exec_audit(expr_text, "discarded", main_fn_text, command_id)
            except Exception:
                pass
            return binding_refusal
        if commit_failed or capacity_lost or fence_lost:
            try:
                self.exec_audit(expr_text, "discarded", main_fn_text, command_id)
            except Exception:
                pass
        if capacity_lost:
            return 429, {"error": "queue_full"}
        if fence_lost:
            if fence_error_code is not None:
                return self._fence_reject_response(fence_error_code, peer=peer)
            return 409, {"error": "enqueue_cancelled"}
        if commit_failed:
            return 409, {"error": "lease_invalid"}

        try:
            if not internal:
                self._note_run_command_activity(
                    owner_client, run_id=commanded_run_id, now=activity_epoch
                )
        except Exception:
            pass
        return 200, {
            "id": command_id,
            "peer": peer,
            "cmd": "exec_enforce",
            "daemon_generation": self.daemon_generation,
        }

    def _note_run_command_activity(
        self,
        owner_client: ClientIdentity | None,
        run_id: str | None = None,
        now: float | None = None,
    ) -> None:
        epoch = time.time() if now is None else float(now)
        lifecycle = self.lifecycle
        if isinstance(run_id, str) and run_id:
            exact = getattr(lifecycle, "record_command_activity", None)
            if callable(exact):
                exact(run_id, now=epoch)
                return
        # Legacy queue and any enqueue without a bound run_id: no accredited
        # destination. Lifecycle publishes unknown rather than crediting by
        # cardinality or leaving a false stale.
        recorder = getattr(lifecycle, "record_box_command_activity", None)
        if not callable(recorder):
            return
        owner_session = (
            owner_client.session_id
            if owner_client is not None
            and isinstance(getattr(owner_client, "session_id", None), str)
            else None
        )
        recorder(now=epoch, owner_session=owner_session)

    def _rollback_enqueued(self, command_id: int) -> None:
        for key, queue in self._iter_mutable_queues():
            survivors = [
                command for command in queue if command.get("id") != command_id
            ]
            if key in self._legacy_queues:
                self._legacy_queues[key] = survivors
            else:
                self._bound_queues[key] = survivors
        self._enqueued_at.pop(command_id, None)
        self._operation_deadlines.pop(command_id, None)
        self._command_owner.pop(command_id, None)
        self._command_fence.pop(command_id, None)
        self._drop_broker_row_locked(command_id)

    def request_abandon(
        self,
        *,
        identity_payload: object,
        generation: object,
        command_id: object,
        reason: object,
        lease_token: object = None,
        lease_token_supplied: bool = False,
    ) -> tuple[int, dict]:
        """HTTP abandon. Identity, generation, id, reason, and the original lease."""

        if (
            not isinstance(generation, str)
            or not generation
            or type(command_id) is not int
            or command_id <= 0
            or not isinstance(reason, str)
            or reason not in _ABANDON_REASONS
        ):
            return 400, {"error": "bad_abandon"}
        try:
            client = ClientIdentity.from_payload(identity_payload)
        except ValueError:
            return 400, {"error": "bad_abandon"}
        if lease_token_supplied and lease_token is not None and not isinstance(
            lease_token, str
        ):
            return 400, {"error": "bad_abandon"}
        presented = lease_token if isinstance(lease_token, str) else None
        quarantine = self._retail_quarantine_reason()
        with self._lock:
            if generation != self.daemon_generation:
                return 409, {"error": "daemon_generation_changed"}
            row = self._broker_rows.get(command_id)
            if row is None:
                return 200, {"status": "noop"}
            if not self._abandon_authorized_locked(row, client, presented):
                return 403, {"error": "abandon_forbidden"}
            outcome = self._abandon_row_locked(command_id, reason, quarantine)
        try:
            self._flush_abandon_outcome(outcome)
        finally:
            self._audit_abandon_release(outcome, reason)
        return int(outcome["http_status"]), dict(outcome["body"])

    def _abandon_authorized_locked(
        self,
        row: dict,
        client: ClientIdentity,
        lease_token: str | None,
    ) -> bool:
        owner = row.get("owner")
        if not isinstance(owner, ClientIdentity):
            return False
        if (
            owner.session_id != client.session_id
            or owner.platform != client.platform
            or owner.pid != client.pid
            or owner.ppid != client.ppid
            or owner.started_at_utc != client.started_at_utc
        ):
            return False
        proof = row.get("lease_proof")
        if not isinstance(proof, str) or not proof:
            return lease_token is None
        if not isinstance(lease_token, str):
            return False
        presented = self._lease_proof(lease_token)
        return hmac.compare_digest(presented, proof)

    def _abandon_row_locked(
        self, command_id: int, reason: str, quarantine: str | None
    ) -> dict:
        """One active row leaves under the caller's lock. At most one release."""

        row = self._broker_rows.pop(command_id, None)
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[
            tuple[ClientIdentity, str, int, str, str]
        ] = []
        body: dict = {"status": "noop"}
        http_status = 200
        finish_exact: list[tuple[str, str, int]] = []
        release_audit: dict | None = None
        if row is None:
            return {
                "http_status": http_status,
                "body": body,
                "discarded_exec": discarded_exec,
                "finished_operations": finished_operations,
                "finish_exact": finish_exact,
                "existed": False,
                "release_audit": None,
            }
        # Read the fence before _forget_command_tracking_locked drops it.
        fence_entry = self._command_fence.get(command_id)
        fence_instance = fence_entry[0] if fence_entry is not None else None
        answered = row.get("answered") is True
        audited_spawn = row.get("cmd") in _ABANDON_RELEASE_AUDIT_SOURCES
        # A row kept for an unread answer: store_result already finished its
        # operation when it stored that answer.
        exact = (
            None
            if row.get("answered") is True
            else self._exact_operation_locked(row, command_id)
        )
        if exact is not None:
            finish_exact.append(exact)
        state_name = row.get("state")
        if state_name == "queued":
            self._remove_queued_command_locked(
                command_id, reason, discarded_exec
            )
            self._settle_hold_for_command_locked(command_id, delivered=False)
            body = {"status": "dropped"}
        elif state_name == "delivered":
            if row.get("answered") is True:
                # Its caller never read this answer: it leaves with the row.
                self._results.pop(command_id, None)
            self._forget_command_tracking_locked(command_id)
            self._settle_hold_for_command_locked(command_id, delivered=True)
            release = row.get("release")
            if not isinstance(release, tuple) or len(release) != 2:
                body = {"status": "abandoned"}
            else:
                published, cause, release_id = self._publish_release_locked(
                    row, release, quarantine
                )
                if published and release_id is not None:
                    body = {"status": "release_queued", "release_id": release_id}
                else:
                    body = {"status": "cleanup_degraded", "cause": cause}
                if audited_spawn:
                    release_audit = {
                        "command_id": command_id,
                        "answered": answered,
                        "expected_instance": fence_instance,
                        "body": dict(body),
                    }
        else:
            body = {"status": "noop"}
        return {
            "http_status": http_status,
            "body": body,
            "discarded_exec": discarded_exec,
            "finished_operations": finished_operations,
            "finish_exact": finish_exact,
            "existed": True,
            "release_audit": release_audit,
        }

    def _exact_operation_locked(
        self, row: dict, command_id: int
    ) -> tuple[str, str, int] | None:
        owner = row.get("owner")
        lease_id = row.get("lease_id")
        if (
            isinstance(owner, ClientIdentity)
            and isinstance(lease_id, str)
            and lease_id
        ):
            return (owner.session_id, lease_id, command_id)
        return None

    def _remove_queued_command_locked(
        self,
        command_id: int,
        reason: str,
        discarded_exec: list[tuple[str, str, int]],
    ) -> None:
        """Drop one queued id. No retained result: abandonment is not a result."""

        del reason
        for key, queue in self._iter_mutable_queues():
            survivors: list[dict] = []
            for command in queue:
                if command.get("id") == command_id:
                    if command.get("cmd") == "exec_enforce" and self.exec_audit is not None:
                        args = command.get("args", {})
                        if isinstance(args, dict):
                            expr = args.get("expr", "")
                            main_fn = args.get("main_fn", "")
                        else:
                            expr = ""
                            main_fn = ""
                        discarded_exec.append((str(expr), str(main_fn), command_id))
                else:
                    survivors.append(command)
            if key in self._legacy_queues:
                self._legacy_queues[key] = survivors
            else:
                self._bound_queues[key] = survivors
        self._results.pop(command_id, None)
        self._forget_command_tracking_locked(command_id)

    def _cleanup_dispatch_locked(self, command_id: object, command_name: str) -> bool:
        """Owner-cleanup names, and internal releases, poll without a live claim."""

        if command_id not in self._fire_and_forget_ids:
            return False
        if command_name in _OWNER_CLEANUP_COMMANDS:
            return True
        row = self._broker_rows.get(command_id)
        return isinstance(row, dict) and row.get("internal") is True

    def _forget_command_tracking_locked(self, command_id: int) -> None:
        self._command_fence.pop(command_id, None)
        self._enqueued_at.pop(command_id, None)
        self._operation_deadlines.pop(command_id, None)
        self._command_owner.pop(command_id, None)
        self._fire_and_forget_ids.discard(command_id)
        self._broker_rows.pop(command_id, None)

    def _drain_close_outcomes_locked(self) -> list[dict[str, object]]:
        outcomes = self._lease_close_outcomes
        self._lease_close_outcomes = []
        return outcomes

    def _flush_close_outcomes(self, outcomes: list[dict[str, object]]) -> None:
        coordination = self.coordination
        if coordination is None or not outcomes:
            return
        statuses = coordination.note_close_outcomes(outcomes)
        ignored = sum(1 for status in statuses if status == "ignored")
        if ignored:
            with self._lock:
                self._lease_close_ignored += ignored

    def _append_close_outcome_locked(
        self,
        row: dict[str, object],
        kind: str,
        *,
        reasons: list[str] | None = None,
        error: str = "",
        reason: str = "",
        floor: dict[str, object] | None = None,
        reported_floors: list[dict[str, object]] | None = None,
    ) -> None:
        self._lease_close_outcomes.append(
            {
                "round": row.get("round"),
                "run_id": row.get("run_id"),
                "peer": row.get("peer"),
                "close_id": str(row.get("close_id") or ""),
                "kind": kind,
                "reasons": list(reasons or []),
                "error": error,
                "reason": reason,
                "floor": floor,
                "reported_floors": list(reported_floors or []),
            }
        )
        if row.get("peer") == "client":
            # Any outcome resolves the client row, so that run's deferred
            # server close may go; only a clean one carries a floor (§2.4).
            deferred = self._deferred_server_closes.get(
                (row.get("round"), row.get("run_id"))
            )
            if deferred is not None:
                deferred["client_outcome"] = {"kind": kind, "floor": floor}

    def _close_destination_locked(
        self, instance: object, peer: str
    ) -> tuple[bool, str]:
        if not isinstance(instance, str) or not instance:
            return False, "not_bound"
        binding = self._bindings.get(instance)
        if (
            binding is None
            or binding.state != BINDING_BOUND
            or not self._peer_covers(binding, peer)
            or instance not in self._bound_queues
            or self._stopping
            or not self._pin_has_complete_identity(
                self._destination_pin_locked(peer, instance)
            )
        ):
            return False, "not_bound"
        if instance in self._version_blocked_instances:
            return False, "version_blocked"
        census = self._peer_caps.get(peer, {})
        close_command = "lease_close_client" if peer == "client" else "lease_close"
        # F1 split (#331, plan 2.16): only a fresh, parsed census of the
        # bound instance and generation, from an accredited poll, can grant
        # the bridge 12 exemption. Freshness reuses PEER_STALE_S, the same
        # 15 s bound the other vigente census checks use
        # (_capability_refusal_locked, _client_announce_refusal_locked);
        # the plan fixes no other value, and a game polls ~0.2 s, so 15 s
        # is several missed polls, not a race with a healthy peer. A census
        # that is absent, unaccredited, unparsed (commands is None),
        # foreign says nothing about support, and a stale one says
        # nothing when it lacks the name: those keep the row OWED and
        # clear nothing. A stale census that names the close still gets
        # its close published, because that only creates debt.
        commands = census.get("commands")
        announced_at = census.get("announced_at")
        fresh = (
            isinstance(announced_at, (int, float))
            and not isinstance(announced_at, bool)
            and (self._now() - float(announced_at)) < PEER_STALE_S
        )
        if (
            not isinstance(commands, (list, tuple))
            or census.get("instance") != instance
            or census.get("generation") != self.daemon_generation
        ):
            return False, "close_support_unknown"
        if close_command in commands:
            # A named close is published even on a stale census of the
            # bound instance and generation: publishing creates debt the
            # close outcome must settle, it clears nothing on trust.
            return True, ""
        if not fresh:
            return False, "close_support_unknown"
        return False, "close_not_supported"

    def _reserve_close_id_locked(self) -> int:
        close_id = self._next_id
        self._next_id += 1
        return close_id

    def _publish_close_locked(
        self,
        close_id: int,
        *,
        peer: str,
        instance: str,
        round_id: int,
        run_id: str,
        generation: str,
        lease_id: str,
        close_floors: list[dict[str, object]] | None = None,
    ) -> None:
        # The caller found the destination reachable in this lock section.
        pin = self._destination_pin_locked(peer, instance)
        queue = self._bound_queues[instance]
        kept: list[dict] = []
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[
            tuple[ClientIdentity, str, int, str, str]
        ] = []
        for command in queue:
            other_id = command.get("id")
            other = (
                self._lease_closes.get(other_id)
                if isinstance(other_id, int)
                else None
            )
            if (
                isinstance(other, dict)
                and other.get("state") == "queued"
                and other.get("peer") == peer
                and other.get("instance") == instance
            ):
                self._mark_discarded(
                    command,
                    "lease_close_superseded",
                    discarded_exec,
                    finished_operations,
                )
            else:
                kept.append(command)
        queue[:] = kept
        cmd = "lease_close_client" if peer == "client" else "lease_close"
        args: dict[str, object] = {
            "close_generation": generation,
            "close_lease_id": lease_id,
        }
        if peer == "server":
            args["close_floors"] = list(close_floors or [])
        command = {
            "id": close_id,
            "cmd": cmd,
            "args": args,
            "_broker_pin": copy.deepcopy(pin),
        }
        queue.append(command)
        self._wake_command_waiters_locked(peer)
        self._enqueued_at[close_id] = self._now()
        binding = self._bindings.get(instance)
        self._seal_command(close_id, instance, binding)
        self._lease_closes[close_id] = {
            "round": round_id,
            "run_id": run_id,
            "peer": peer,
            "instance": instance,
            "generation": generation,
            "lease_id": lease_id,
            "state": "queued",
            "close_id": str(close_id),
        }

    @staticmethod
    def _deferred_close_due(entry: dict[str, object], now: float) -> bool:
        return now >= float(entry.get("since") or 0.0) + LEASE_CLOSE_SERVER_DELAY_S

    def _deferred_close_quarantine(self, *, any_close: bool = False) -> bool | None:
        # Read before the broker lock, and only while a deferred server close
        # could go: one due or resolved, or any of them for a result, which
        # may resolve one. None means not read.
        if self.coordination is None:
            return None
        now = self._now()
        with self._lock:
            entries = list(self._deferred_server_closes.values())
        if any_close:
            waiting = bool(entries)
        else:
            waiting = any(
                entry.get("client_outcome") is not None
                or self._deferred_close_due(entry, now)
                for entry in entries
            )
        return self._retail_quarantined() if waiting else None

    def _publish_due_deferred_closes_locked(self, quarantined: bool | None) -> None:
        # quarantined is the caller's _deferred_close_quarantine; a close it
        # did not read for waits for a later call.
        coordination = self.coordination
        if coordination is None:
            return
        now = self._now()
        for key, entry in list(self._deferred_server_closes.items()):
            round_id, run_id = key
            outcome = entry.get("client_outcome")
            if outcome is None and not self._deferred_close_due(entry, now):
                continue
            if quarantined is None:
                continue
            self._deferred_server_closes.pop(key, None)
            if quarantined:
                coordination.note_close_unreachable(
                    round_id, run_id, "server", "retail_quarantine"
                )
                continue
            instance = entry.get("instance")
            reachable, reason = self._close_destination_locked(instance, "server")
            if not reachable:
                coordination.note_close_unreachable(
                    round_id, run_id, "server", reason
                )
                continue
            floors: list[dict[str, object]] = []
            if isinstance(outcome, dict) and outcome.get("kind") == "clean":
                floor = outcome.get("floor")
                conn_gen = floor.get("conn_gen") if isinstance(floor, dict) else None
                if self._is_plain_int(conn_gen) and isinstance(floor, dict):
                    floors = [dict(floor)]
            close_id = self._reserve_close_id_locked()
            accepted = coordination.note_close_published(
                round_id,
                run_id,
                "server",
                str(close_id),
                floors,
            )
            if not accepted:
                continue
            if isinstance(instance, str):
                self._publish_close_locked(
                    close_id,
                    peer="server",
                    instance=instance,
                    round_id=round_id,
                    run_id=run_id,
                    generation=str(entry.get("generation") or ""),
                    lease_id=str(entry.get("lease_id") or ""),
                    close_floors=floors,
                )

    def _client_floor_from_census(
        self, census: dict[str, object]
    ) -> dict[str, object] | None:
        conn_gen = census.get("conn_gen")
        if not isinstance(conn_gen, int) or isinstance(conn_gen, bool):
            return None
        return {
            "net_low": census.get("net_low"),
            "net_high": census.get("net_high"),
            "conn_gen": conn_gen,
            "move_id": census.get("move_floor"),
            "weapon_id": census.get("weapon_floor"),
            "look_id": census.get("look_floor"),
        }

    @staticmethod
    def _is_plain_int(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def _is_plain_str(value: object) -> bool:
        return isinstance(value, str)

    def _census_fields_ok(self, census: dict[str, object], peer: str) -> bool:
        for key in ("generation", "lease_id", "peer", "state"):
            if not self._is_plain_str(census.get(key)):
                return False
        entries = census.get("entries")
        if not isinstance(entries, list):
            return False
        for item in entries:
            if not isinstance(item, dict):
                return False
            if not self._is_plain_str(item.get("name")):
                return False
            if not self._is_plain_str(item.get("state")):
                return False
            if (
                "reason" in item
                and item.get("reason") is not None
                and not self._is_plain_str(item.get("reason"))
            ):
                return False
        if peer == "client":
            for key in (
                "move_floor",
                "weapon_floor",
                "look_floor",
                "net_low",
                "net_high",
            ):
                if not self._is_plain_int(census.get(key)):
                    return False
            conn_gen = census.get("conn_gen")
            if conn_gen is not None and not self._is_plain_int(conn_gen):
                return False
            return True
        floors = census.get("floors")
        if not isinstance(floors, list):
            return False
        for item in floors:
            if not isinstance(item, dict):
                return False
            for key in (
                "net_low",
                "net_high",
                "conn_gen",
                "move_id",
                "weapon_id",
                "look_id",
            ):
                if not self._is_plain_int(item.get(key)):
                    return False
        return True

    def _close_outcome_from_result_locked(
        self, command_id: int, body: dict, row: dict[str, object]
    ) -> None:
        # command_id is the id store_result validated; the body may carry it
        # as a string.
        fence = self._command_fence.get(command_id)
        instance = row.get("instance")
        binding = self._bindings.get(instance) if isinstance(instance, str) else None
        sealed_epoch = fence[1] if fence is not None else None
        if binding is None or binding.epoch != sealed_epoch:
            self._append_close_outcome_locked(
                row, "residue", reasons=["binding_epoch_changed"]
            )
            return
        ok_value = body.get("ok")
        if not (
            ok_value is True
            or (
                isinstance(ok_value, int)
                and not isinstance(ok_value, bool)
                and ok_value == 1
            )
        ):
            error = body.get("error")
            if not isinstance(error, str) or not error:
                error = "close_failed"
            self._append_close_outcome_locked(row, "rejected", error=error)
            return
        census = body.get("lease_close")
        peer = str(row.get("peer") or "")
        if not isinstance(census, dict) or not self._census_fields_ok(census, peer):
            self._append_close_outcome_locked(
                row, "residue", reasons=["census_malformed"]
            )
            return
        if (
            census.get("generation") != row.get("generation")
            or census.get("lease_id") != row.get("lease_id")
            or census.get("peer") != row.get("peer")
        ):
            self._lease_close_ignored += 1
            return
        entries = census.get("entries")
        assert isinstance(entries, list)
        entry_states = [
            item.get("state") for item in entries if isinstance(item, dict)
        ]
        state = census.get("state")
        cleanish = all(item in {"clean", "stopped"} for item in entry_states)
        residue_entries = [
            item
            for item in entries
            if isinstance(item, dict) and item.get("state") not in {"clean", "stopped"}
        ]
        floor = None
        reported_floors: list[dict[str, object]] = []
        if peer == "client":
            floor = self._client_floor_from_census(census)
        else:
            floors = census.get("floors")
            if isinstance(floors, list):
                reported_floors = [dict(item) for item in floors if isinstance(item, dict)]
        if state == "clean" and cleanish:
            if peer == "client" and floor is None:
                self._append_close_outcome_locked(
                    row, "residue", reasons=["conn_gen_unknown"]
                )
                return
            self._append_close_outcome_locked(
                row,
                "clean",
                floor=floor,
                reported_floors=reported_floors,
            )
            return
        if state != "clean" and residue_entries:
            reasons: list[str] = []
            for item in residue_entries:
                reason = item.get("reason")
                if isinstance(reason, str) and reason:
                    name = reason
                else:
                    name = str(item.get("name") or "")
                if name and name not in reasons:
                    reasons.append(name)
            self._append_close_outcome_locked(
                row, "residue", reasons=reasons, floor=floor, reported_floors=reported_floors
            )
            return
        self._append_close_outcome_locked(
            row, "residue", reasons=["census_malformed"]
        )

    def _publish_release_locked(
        self,
        row: dict,
        release: tuple[str, dict],
        quarantine: str | None,
    ) -> tuple[bool, str, int | None]:
        target, release_args = release
        pin = row.get("pin")
        if not self._pin_has_complete_identity(pin):
            return False, "unidentified_destination", None
        if not self._pin_matches_locked(pin):
            return False, "destination_changed", None
        if quarantine is not None and command_requires_lease(target):
            return False, "quarantine", None
        release_peer = pin.get("peer")
        if (
            not isinstance(release_peer, str)
            or self._peer_queue_len(release_peer) >= MAX_QUEUE
        ):
            return False, "queue_full", None
        # The same census check as an enqueue: camera_path_release goes only
        # to a client that announces it.
        refusal = self._client_announce_refusal_locked(
            release_peer, target, pin.get("instance")
        )
        if refusal is not None:
            return False, refusal, None
        if pin.get("legacy") is True:
            queue = self._legacy_queues.get(pin.get("peer"))
        else:
            queue = self._bound_queues.get(pin.get("instance"))
        if queue is None or self._stopping:
            return False, "destination_changed", None
        if not isinstance(release_args, dict):
            return False, "publish_failed", None
        release_id = self._next_id
        self._next_id += 1
        command = {
            "id": release_id,
            "cmd": target,
            "args": copy.deepcopy(release_args),
            "_broker_pin": copy.deepcopy(pin),
        }
        queue.append(command)
        self._wake_command_waiters_locked(release_peer)
        enqueued_at = self._now()
        self._enqueued_at[release_id] = enqueued_at
        # Same dispatch exception as owner cleanup: delivery does not claim a
        # live lease, so the release still polls after the original lease expires.
        self._fire_and_forget_ids.add(release_id)
        owner = row.get("owner")
        lease_id = row.get("lease_id")
        if isinstance(owner, ClientIdentity) and isinstance(lease_id, str) and lease_id:
            self._command_owner[release_id] = (owner, lease_id)
        instance = pin.get("instance") if isinstance(pin, dict) else None
        binding = self._bindings.get(instance) if isinstance(instance, str) else None
        self._seal_command(
            release_id, instance if isinstance(instance, str) else None, binding
        )
        self._broker_rows[release_id] = {
            "owner": owner if isinstance(owner, ClientIdentity) else None,
            "lease_id": lease_id if isinstance(lease_id, str) else None,
            "lease_proof": row.get("lease_proof"),
            "cmd": target,
            "args": copy.deepcopy(release_args),
            "pin": copy.deepcopy(pin),
            "state": "queued",
            "release": None,
            "internal": True,
        }
        return True, "", release_id

    def _flush_abandon_outcome(self, outcome: dict, *, expire: bool = True) -> None:
        for expr, main_fn, discarded_id in outcome["discarded_exec"]:
            try:
                if self.exec_audit is not None:
                    self.exec_audit(expr, "discarded", main_fn, discarded_id)
            except Exception:
                pass
        self._finish_operations(outcome["finished_operations"], expire=expire)
        coordination = self.coordination
        if coordination is None:
            return
        for session_id, lease_id, finished_id in outcome.get("finish_exact", ()):
            coordination.finish_operation_exact(
                session_id,
                lease_id,
                finished_id,
                command_succeeded=False,
                expire=expire,
            )

    def abandon_command(
        self,
        command_id: int,
        reason: str = "tool_timeout",
        *,
        deadline: bool = False,
        expire: bool = True,
    ) -> dict:
        quarantine: str | None = None
        probed = False
        while True:
            with self._lock:
                tracked = command_id in self._broker_rows
                if probed or not tracked:
                    outcome = (
                        self._abandon_row_locked(command_id, reason, quarantine)
                        if tracked
                        else None
                    )
                    break
            # The retail probe is a walk over every system process and only a
            # row can publish a release, so read it outside the lock and only
            # when a row exists; the row is checked again after reading it.
            quarantine = self._retail_quarantine_reason()
            probed = True
        if outcome is not None:
            try:
                self._flush_abandon_outcome(outcome, expire=expire)
            finally:
                self._audit_abandon_release(outcome, "deadline" if deadline else reason)
            return dict(outcome["body"])
        # No active row. A terminal result stays where it is. A queued id that
        # never grew a row is removed without inventing a retained result.
        discarded_exec: list[tuple[str, str, int]] = []
        with self._lock:
            found_queued = False
            for key, queue in self._iter_mutable_queues():
                survivors: list[dict] = []
                for command in queue:
                    if command.get("id") == command_id:
                        found_queued = True
                    else:
                        survivors.append(command)
                if key in self._legacy_queues:
                    self._legacy_queues[key] = survivors
                else:
                    self._bound_queues[key] = survivors
            if found_queued:
                self._forget_command_tracking_locked(command_id)
                self._settle_hold_for_command_locked(command_id, delivered=False)
        for expr, main_fn, discarded_id in discarded_exec:
            try:
                if self.exec_audit is not None:
                    self.exec_audit(expr, "discarded", main_fn, discarded_id)
            except Exception:
                pass
        if found_queued:
            return {"status": "dropped"}
        return {"status": "noop"}

    def reap_expired_commands(
        self, now: float | None = None, *, expire: bool = True
    ) -> int:
        if now is None:
            now = self._now()
        with self._lock:
            expired = [
                command_id
                for command_id, deadline in self._operation_deadlines.items()
                if now >= deadline
            ]
        abandoned = 0
        for command_id in expired:
            body = self.abandon_command(
                command_id, "tool_timeout", deadline=True, expire=expire
            )
            if isinstance(body, dict) and body.get("status") != "noop":
                abandoned += 1
        return abandoned

    def _late_answered_spawn_due_locked(
        self, command_id: int, t_result: float
    ) -> bool:
        """A delivered spawn answered at or after its operation deadline.

        Caller holds self._lock. reap_expired_commands runs on a poll, an await
        or /status. A caller that never learned the id (daemon_response_ambiguous)
        sends no /abandon, so an answer that lands before any reap would be
        filed as a discarded late result with its release plan dropped.
        store_result gives such an answer, once its origin passed the fence, the
        abandon the reaper would have applied at that deadline.
        """
        deadline = self._operation_deadlines.get(command_id)
        row = self._broker_rows.get(command_id)
        return (
            deadline is not None
            and t_result >= deadline
            and isinstance(row, dict)
            and row.get("cmd") in _LATE_ANSWER_ABANDON_SOURCES
            and row.get("state") == "delivered"
        )

    def _reply_release_due_locked(self, command_id: int) -> bool:
        """A delivered row with a release plan, which an unreadable reply abandons.

        Caller holds self._lock. A row whose answer is already kept is not
        abandoned: its good answer is never replaced by the error.
        """
        row = self._broker_rows.get(command_id)
        if not isinstance(row, dict) or row.get("state") != "delivered":
            return False
        if row.get("answered") is True:
            return False
        release = row.get("release")
        return isinstance(release, tuple) and len(release) == 2

    def whitelisted_commands(self) -> set[str]:
        commands = set(WHITELISTED_COMMANDS)
        if self.enable_exec_enforce:
            commands.update(EXEC_COMMANDS)
        return commands

    def _poll_command_ready_locked(
        self, peer: str, instance: str | None
    ) -> bool | None:
        """Whether this poll may wait, and whether a command is already queued.

        Caller holds self._lock. None: do not wait. The token is malformed, or
        it names an instance this peer is not accredited to deliver (no BOUND
        binding covers the peer). Waiting cannot make that poll deliver.
        True: a command for this peer is already on the queue record_poll
        would read, including one delivery will discard. False: that queue has
        nothing for this peer yet. A legacy poll watches the legacy queue even
        when the peer is BOUND; a bound poll watches only its own queue.
        """

        token, token_class = classify_instance_token(instance)
        if token_class == "instance_malformed":
            return None
        if token is None:
            queue = self._legacy_queues.get(peer)
        else:
            binding = self._bindings.get(token)
            if (
                binding is None
                or binding.state != BINDING_BOUND
                or not self._peer_covers(binding, peer)
            ):
                return None
            queue = self._bound_queues.get(token)
        if not queue:
            return False
        for command in queue:
            if peer_for_command(str(command.get("cmd") or "")) == peer:
                return True
        return False

    def _wait_for_peer_command(
        self, peer: str, instance: str | None, wait_s: float
    ) -> tuple[float, frozenset[int], float | None] | None:
        """Block until peer has a queued command, the daemon stops, or wait_s ends.

        The lock is not held across the wait. Liveness, attribution, caps,
        the reaper and the load counters stay with the single record_poll
        that follows. Before the first wait, the arrival is published on
        _poll_hold_arrival so any other GET of this peer measures its
        reconnect gap against this arrival while the GET is still retained.
        That publish is not a poll stamp. A non-positive, non-finite or bool
        wait returns before taking the lock. A peer that already has a
        retained wait does not take another: the slot is non-blocking, and
        this call returns so record_poll answers immediately. The slot is
        released when the wait ends, raises, or shutdown wakes it.

        Returns (arrival_at, identities of legacy commands already queued,
        presence observed before this arrival was published) only when this
        call blocks. arrival_at is the state clock just before the wait, so
        the wait itself is not part of this GET's reconnect gap. The presence
        is the later of _last_poll_at and any earlier retained arrival, and
        does not include this GET. None when it does not block, including
        every wait_s <= 0: record_poll then measures as it did with no wait.
        """

        if (
            isinstance(wait_s, bool)
            or not isinstance(wait_s, (int, float))
            or not math.isfinite(wait_s)
            or wait_s <= 0.0
        ):
            return None
        if wait_s > POLL_LONG_POLL_MAX_S:
            wait_s = POLL_LONG_POLL_MAX_S
        if peer not in self._command_cv:
            return None
        slot = self._poll_long_poll_slots.get(peer)
        if slot is None:
            return None
        with self._lock:
            if self._stopping:
                return None
            ready = self._poll_command_ready_locked(peer, instance)
            if ready is None or ready:
                return None
            if not slot.acquire(blocking=False):
                return None
        # Set only once we are committed to Condition.wait. Commands queued
        # after this snapshot arrived during the hold. Presence is published
        # here, still under the lock and before the wait, so another GET can
        # see it in the window before this one answers.
        arrival: tuple[float, frozenset[int], float | None] | None = None
        try:
            deadline = time.monotonic() + wait_s
            with self._lock:
                if self._stopping:
                    return None
                ready = self._poll_command_ready_locked(peer, instance)
                if ready is None or ready:
                    return None
                cv = self._command_cv[peer]
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        return arrival
                    if arrival is None:
                        arrival_at = self._now()
                        present = frozenset(
                            id(command)
                            for command in self._legacy_queues[peer]
                        )
                        baseline = self._last_poll_at.get(peer)
                        in_flight = self._poll_hold_arrival.get(peer)
                        if in_flight is not None and (
                            baseline is None or in_flight > baseline
                        ):
                            baseline = in_flight
                        self._poll_hold_arrival[peer] = arrival_at
                        arrival = (arrival_at, present, baseline)
                    cv.wait(timeout=remaining)
                    if self._stopping:
                        return arrival
                    ready = self._poll_command_ready_locked(peer, instance)
                    if ready is None or ready:
                        return arrival
        finally:
            slot.release()

    def record_poll(
        self,
        peer: str,
        version: str | None = None,
        instance: str | None = None,
        source_pid: int | None = None,
        source_creation_time: str | None = None,
        caps: str | None = None,
        ach: str | None = None,
        load: dict[str, int | float] | None = None,
        wait_s: float = 0.0,
        xai: str | None = None,
        cm: str | None = None,
    ) -> tuple[int, dict]:
        if peer not in VALID_PEERS:
            return 400, {"error": "bad_peer"}
        self._flush_pending_audits()

        # One GET, one record of this poll. The wait does not touch liveness,
        # attribution, caps, the reaper or the load counters; the body below
        # does, exactly once. held is None when this GET did not block
        # (wait_s <= 0, a command already queued, no slot, shutdown): every
        # measurement below then uses `now`, the same reads as a poll with no
        # wait, plus a retained arrival of this peer when one is published.
        # When it blocked, held is (arrival clock, identities of legacy
        # commands already queued, presence observed before that arrival was
        # published). The reconnect gap uses that arrival and that presence.
        # Reconnect flush may drop only commands already queued at arrival.
        # Command TTL and the operation reaper use the clock just before
        # delivery. The bound pid window stays at arrival. The stamps this
        # poll leaves are still taken when it answers.
        held = self._wait_for_peer_command(peer, instance, wait_s)

        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[
            tuple[ClientIdentity, str, int, str, str]
        ] = []
        coordination = self.coordination
        version_state = (
            self.version_validator(version)
            if self.version_validator is not None
            else None
        )
        # Absolute deadlines use the clock at delivery. The arrival clock is
        # earlier than a command enqueued during the hold, so reaping at
        # arrival would hand out an operation that has already expired.
        # A poll that did not wait already reaped at this same clock.
        self.reap_expired_commands(self._now())
        token, token_class = classify_instance_token(instance)
        if source_pid is not None and source_creation_time is None:
            source_creation_time = self._lookup_creation_time(source_pid)
        deferred_quarantine = self._deferred_close_quarantine()

        with self._lock:
            now = self._now()
            # Arrival when this GET waited; otherwise the same `now` as before.
            # The gap uses it. TTL below uses `now` either way.
            decision_at = now if held is None else held[0]
            if coordination is not None:
                self._publish_due_deferred_closes_locked(deferred_quarantine)
            prev_poll = self._last_poll_at.get(peer)
            if held is None:
                # No-op when nobody is retained: the gap stays the gap of a
                # poll that never waits. A retained arrival counts from the
                # moment that GET arrived, not from when it answers.
                in_flight = self._poll_hold_arrival.get(peer)
                if in_flight is not None and (
                    prev_poll is None or in_flight > prev_poll
                ):
                    prev_poll = in_flight
            else:
                prev_poll = held[2]
            self._poll_versions[peer] = version
            self._last_poll_at[peer] = now
            bind_label = BINDING_LEGACY
            accredited = False
            queue: list[dict] | None = None
            for stale_queue in list(self._legacy_queues.values()) + list(
                self._bound_queues.values()
            ):
                self._expire_stale_commands(
                    stale_queue, now, discarded_exec, finished_operations
                )

            if token_class == "instance_malformed":
                self._peer_last_class[peer] = "instance_malformed"
                bind_label = "instance_malformed"
            elif token is not None:
                self._seen_valid_inst_poll = True
                binding = self._bindings.get(token)
                if binding is None:
                    if token in self._retired_instances:
                        bind_label = "binding_retired"
                        self._peer_last_class[peer] = bind_label
                    elif not self._ever_bound:
                        bind_label = "unbound_after_restart"
                    else:
                        bind_label = "instance_unknown"
                    self._peer_last_class[peer] = bind_label
                elif binding.state == BINDING_RETIRED:
                    bind_label = "binding_retired"
                    self._peer_last_class[peer] = bind_label
                elif not self._peer_covers(binding, peer):
                    bind_label = "instance_role_mismatch"
                    self._peer_last_class[peer] = bind_label
                elif source_pid is None:
                    # TCP miss this tick. Binding stays as-is;
                    # commands are not delivered (fail-closed).
                    bind_label = "instance_unattributed"
                    self._peer_last_class[peer] = bind_label
                elif binding.state == BINDING_STARTING:
                    bind_label = BINDING_STARTING
                    self._peer_last_class[peer] = bind_label
                else:
                    bind_label = self._note_poll_pid_locked(
                        binding,
                        source_pid,
                        now,
                        source_creation_time,
                        gap_at=None if held is None else held[0],
                    )
                    self._peer_last_class[peer] = bind_label
                    if bind_label == BINDING_BOUND:
                        accredited = True
                        binding.last_poll_at = now
                        self._bound_last_poll_at[peer] = now
                        run_id = _binding_run_id(binding)
                        if self._poll_should_hold_commands(run_id):
                            if isinstance(run_id, str) and run_id:
                                self._drain_run_locked(
                                    run_id,
                                    discarded_exec,
                                    finished_operations,
                                )
                        queue = self._bound_queues.setdefault(token, [])
                        self._expire_stale_commands(
                            queue, now, discarded_exec, finished_operations
                        )
            else:
                self._peer_last_class[peer] = BINDING_LEGACY
                queue = self._legacy_queues[peer]
                if prev_poll is not None and (decision_at - prev_poll) > PEER_RECONNECT_GAP_S:
                    if held is None:
                        self._discard_queue(
                            queue,
                            "peer_reconnect_flush",
                            discarded_exec,
                            finished_operations,
                        )
                    else:
                        self._discard_present_locked(
                            queue,
                            held[1],
                            "peer_reconnect_flush",
                            discarded_exec,
                            finished_operations,
                        )
                self._expire_stale_commands(
                    queue, now, discarded_exec, finished_operations
                )

            # After the whole binding chain: the census belongs to THIS poll,
            # so it needs this poll's accreditation, not the previous one's.
            self._record_poll_caps_locked(
                peer, caps, accredited, ach=ach, instance=token, now=decision_at, xai=xai, cm=cm
            )
            if load is not None and self._load_reading_applies_locked(
                peer, token, accredited
            ):
                reading = _peer_load(load)
                if all(reading[key] is not None for key in (
                    "init_attempts", "polls", "last_poll_interval_s"
                )):
                    if self._peer_load_instance.get(peer) != token:
                        self._peer_load[peer] = _empty_peer_load()
                    self._peer_load[peer].update(
                        (key, value) for key, value in reading.items() if value is not None
                    )
                    self._peer_load_instance[peer] = token

            if not accredited:
                self._unaccredited_poll_counts[bind_label] = (
                    self._unaccredited_poll_counts.get(bind_label, 0) + 1
                )

            if version_state in {"legacy_blocked", "version_mismatch"}:
                if token is not None:
                    self._version_blocked_instances.add(token)
                early = True
            else:
                if token is not None:
                    self._version_blocked_instances.discard(token)
                early = queue is None

            deliver_queue = queue
            deliver_accredited = accredited

        commands: list[dict] = []
        delay_ms = 0
        # A blocked poll, or one with no queue, delivers nothing but still
        # leaves through the epilogue below: the sweep above may have
        # discarded closes and other commands.
        while not early:
            with self._lock:
                queue_ref = deliver_queue
                bound = self._bindings.get(token) if token is not None else None
                if bound is not None and self._poll_should_hold_commands(
                    _binding_run_id(bound)
                ):
                    snapshot = [
                        command
                        for command in queue_ref
                        if self._command_exempt_from_fence(command.get("id"))
                    ]
                else:
                    snapshot = list(queue_ref)
            has_mutation = any(
                isinstance(command.get("cmd"), str)
                and command_requires_lease(command["cmd"])
                for command in snapshot
            )
            if coordination is not None and has_mutation:
                coordination.expire_due()
            retail_quarantined = (
                self._retail_quarantined()
                if coordination is not None and has_mutation
                else False
            )

            with self._lock:
                # The expiry above can run a cleanup that replaces this
                # queue's list; the close it publishes is on the new one.
                live = (
                    self._bound_queues.get(token)
                    if token is not None
                    else self._legacy_queues.get(peer)
                )
                if live is None:
                    break
                if live is not deliver_queue:
                    deliver_queue = live
                    continue
                queue = deliver_queue
                bound = self._bindings.get(token) if token is not None else None
                hold_run_id = _binding_run_id(bound) if bound is not None else None
                if bound is not None and self._poll_should_hold_commands(hold_run_id):
                    if isinstance(hold_run_id, str) and hold_run_id:
                        self._drain_run_locked(
                            hold_run_id, discarded_exec, finished_operations
                        )
                    snapshot = [
                        command
                        for command in queue
                        if self._command_exempt_from_fence(command.get("id"))
                    ]
                    queue_ref = queue
                if (
                    queue is not queue_ref
                    or len(queue) < len(snapshot)
                    or any(
                        queue[index] is not command
                        for index, command in enumerate(snapshot)
                    )
                ):
                    continue

                remaining: list[dict] = []
                for command in snapshot:
                    command_id = command.get("id")
                    command_name = command.get("cmd")
                    if peer_for_command(str(command_name or "")) != peer:
                        remaining.append(command)
                        continue
                    # Second layer of the same fail-closed rule, and deliberately
                    # redundant: enqueue_command already refuses a mutation from an
                    # unbound peer with 409 legacy_unbound, so this branch is not
                    # reachable through the normal path. Verified by mutation on
                    # 2026-08-20 -- disabling it leaves the whole suite green, which
                    # says "unreachable", NOT "unneeded". It is what still holds if a
                    # future ingress path forgets the check, so do not delete it as
                    # dead code.
                    if (
                        isinstance(command_name, str)
                        and command_requires_lease(command_name)
                        and not deliver_accredited
                    ):
                        remaining.append(command)
                        continue
                    refusal = None
                    if (
                        isinstance(command_name, str)
                        and _requires_capability_admission(
                            command_name, command.get("args")
                        )
                        and deliver_accredited
                    ):
                        refusal = self._capability_refusal_locked(
                            peer, command_name, token, command.get("args")
                        )
                    if (
                        refusal is None
                        and isinstance(command_name, str)
                        and command_name in _CLIENT_ANNOUNCED_COMMANDS
                        and deliver_accredited
                    ):
                        refusal = self._client_announce_refusal_locked(
                            peer, command_name, token
                        )
                    if refusal is not None:
                        payload = self._expansion_refusal_payload(refusal)
                        self._mark_discarded(
                            command,
                            payload["error"],
                            discarded_exec,
                            finished_operations,
                            detail=payload.get("detail"),
                        )
                        continue
                    if (
                        command_name == "action_hold"
                        and isinstance(hold_run_id, str)
                        and hold_run_id in self._hold_blocked_runs
                    ):
                        remaining.append(command)
                        continue
                    if (
                        isinstance(command_id, int)
                        and isinstance(command_name, str)
                        and command_requires_lease(command_name)
                        and coordination is not None
                    ):
                        owner = self._command_owner.get(command_id)
                        discard_reason = ""
                        close_row = self._lease_closes.get(command_id)
                        if retail_quarantined:
                            discard_reason = "retail_quarantine"
                        elif close_row is not None:
                            round_id = close_row.get("round")
                            if not (
                                isinstance(round_id, int)
                                and coordination.lease_close_deliverable(round_id)
                            ):
                                discard_reason = "lease_close_stale"
                        elif self._cleanup_dispatch_locked(command_id, command_name):
                            pass
                        elif owner is None:
                            discard_reason = "authority_missing"
                        elif not coordination.claim_dispatch(
                            owner[0].session_id,
                            owner[1],
                            command_id,
                            command_name,
                        ):
                            discard_reason = "lease_inactive"
                        if discard_reason:
                            self._mark_discarded(
                                command,
                                discard_reason,
                                discarded_exec,
                                finished_operations,
                            )
                            continue
                    wire_command = dict(command)
                    wire_command.pop("owner_session_id", None)
                    wire_command.pop("owner_lease_id", None)
                    pin = wire_command.pop("_broker_pin", None)
                    if isinstance(pin, dict) and not self._pin_matches_locked(pin):
                        self._mark_discarded(
                            command,
                            "destination_changed",
                            discarded_exec,
                            finished_operations,
                        )
                        continue
                    tracked = self._broker_rows.get(command_id)
                    if isinstance(tracked, dict) and tracked.get("state") == "queued":
                        tracked["state"] = "delivered"
                    close_row = (
                        self._lease_closes.get(command_id)
                        if isinstance(command_id, int)
                        else None
                    )
                    if isinstance(close_row, dict):
                        close_row["state"] = "delivered"
                    if command_name == "action_hold" and isinstance(command_id, int):
                        delivered_hold = self._hold_by_command.get(command_id)
                        if delivered_hold is not None:
                            record = self._holds.get(delivered_hold)
                            if record is not None:
                                record["delivered"] = True
                    commands.append(wire_command)
                queue[:] = remaining + queue[len(snapshot) :]
                if commands and self._poll_delay_ms > 0:
                    delay_ms = self._poll_delay_ms
                    self._poll_delay_ms = 0
                break

        for expr, main_fn, command_id in discarded_exec:
            try:
                self.exec_audit(expr, "discarded", main_fn, command_id)
            except Exception:
                pass
        self._finish_operations(finished_operations)
        with self._lock:
            close_outcomes = self._drain_close_outcomes_locked()
        self._flush_close_outcomes(close_outcomes)

        return 200, {"commands": commands, "delay_ms": delay_ms, "bind": bind_label}

    def _note_poll_pid_locked(
        self,
        binding: Binding,
        source_pid: int,
        now: float,
        source_creation_time: str | None = None,
        gap_at: float | None = None,
    ) -> str:
        if binding.pid is None:
            return BINDING_STARTING
        binding.last_present_at[source_pid] = now
        binding.presented_pids.add(source_pid)
        window_at = now if gap_at is None else gap_at
        identity_mismatch = source_pid != binding.pid
        source_norm = normalize_creation_time_utc(source_creation_time)
        bound_norm = normalize_creation_time_utc(binding.creation_time_utc)
        if source_norm is None or bound_norm is None:
            if identity_mismatch:
                if binding.state != BINDING_AMBIGUOUS:
                    self._station_epoch += 1
                    binding.epoch = self._station_epoch
                binding.state = BINDING_AMBIGUOUS
                return BINDING_AMBIGUOUS
            binding.state = BINDING_UNREADABLE
            return BINDING_UNREADABLE
        if source_norm != bound_norm:
            identity_mismatch = True
        if identity_mismatch:
            if binding.state != BINDING_AMBIGUOUS:
                self._station_epoch += 1
                binding.epoch = self._station_epoch
            binding.state = BINDING_AMBIGUOUS
            return BINDING_AMBIGUOUS
        if binding.state == BINDING_UNREADABLE:
            if source_pid == binding.pid:
                binding.state = BINDING_BOUND
                binding.presented_pids = {binding.pid}
                return BINDING_BOUND
            binding.state = BINDING_AMBIGUOUS
            return BINDING_AMBIGUOUS
        if binding.state == BINDING_AMBIGUOUS:
            live = {
                pid
                for pid, seen_at in binding.last_present_at.items()
                if (window_at - seen_at) <= PEER_RECONNECT_GAP_S
            }
            if live == {binding.pid} and source_pid == binding.pid:
                binding.state = BINDING_BOUND
                binding.presented_pids = {binding.pid}
                return BINDING_BOUND
            return BINDING_AMBIGUOUS
        if binding.state == BINDING_BOUND and source_pid == binding.pid:
            return BINDING_BOUND
        return binding.state

    def _discard_queue(
        self,
        queue: list[dict],
        reason: str,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
        *,
        hint: str | None = None,
    ) -> None:
        # Caller holds self._lock. Empties the queue, recording a failed result
        # per command so its enqueuer's /await resolves instead of hanging.
        for command in queue:
            self._mark_discarded(
                command, reason, discarded_exec, finished_operations, hint=hint
            )
        queue.clear()

    def _discard_present_locked(
        self,
        queue: list[dict],
        present: frozenset[int],
        reason: str,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
    ) -> None:
        # Caller holds self._lock. Drops only commands that were already
        # queued when the waiting GET arrived. Anything enqueued during the
        # hold stays for delivery.
        kept: list[dict] = []
        for command in queue:
            if id(command) in present:
                self._mark_discarded(
                    command, reason, discarded_exec, finished_operations
                )
            else:
                kept.append(command)
        queue[:] = kept

    def _expire_stale_commands(
        self,
        queue: list[dict],
        now: float,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
    ) -> None:
        # Caller holds self._lock. Drops commands older than COMMAND_TTL_S in place.
        survivors: list[dict] = []
        for command in queue:
            command_id = command.get("id")
            enqueued_at = self._enqueued_at.get(command_id)
            if enqueued_at is not None and (now - enqueued_at) > COMMAND_TTL_S:
                self._mark_discarded(
                    command,
                    "stale_discarded",
                    discarded_exec,
                    finished_operations,
                )
            else:
                survivors.append(command)
        queue[:] = survivors

    def _mark_discarded(
        self,
        command: dict,
        reason: str,
        discarded_exec: list[tuple[str, str, int]],
        finished_operations: list[tuple[ClientIdentity, str, int, str, str]],
        *,
        hint: str | None = None,
        detail: str | None = None,
    ) -> None:
        # Caller holds self._lock. Records the failed result and, for exec_enforce,
        # collects an audit tuple to be written by the caller outside the lock.
        command_id = command.get("id")
        if command_id is None:
            return
        close_row = (
            self._lease_closes.pop(command_id, None)
            if isinstance(command_id, int)
            else None
        )
        if isinstance(close_row, dict):
            self._append_close_outcome_locked(
                close_row, "discarded", reason=reason
            )
        fire_and_forget = command_id in self._fire_and_forget_ids
        if fire_and_forget:
            self._fire_and_forget_ids.discard(command_id)
            if command.get("cmd") == "bot_stop" and command_id not in self._results:
                self._remember_result_locked(
                    command_id,
                    {"id": command_id, "ok": False, "error": reason},
                )
            else:
                self._results.pop(command_id, None)
        elif command_id not in self._results:
            failed = {"id": command_id, "ok": False, "error": reason}
            if hint is not None:
                failed["hint"] = hint
            if detail is not None:
                failed["detail"] = detail
            self._remember_result_locked(command_id, failed)
        self._enqueued_at.pop(command_id, None)
        self._operation_deadlines.pop(command_id, None)
        self._command_fence.pop(command_id, None)
        self._drop_broker_row_locked(command_id)
        # Discard is terminal for owner attribution. A leftover mapping
        # makes pending_for_owner over-count until MAX_RESULTS eviction.
        owner = self._command_owner.pop(command_id, None)
        command_name = command.get("cmd")
        if owner is not None and isinstance(command_name, str):
            finished_operations.append(
                (owner[0], owner[1], command_id, command_name, reason)
            )
        if command.get("cmd") == "exec_enforce" and self.exec_audit is not None:
            args = command.get("args", {})
            if isinstance(args, dict):
                expr = args.get("expr", "")
                main_fn = args.get("main_fn", "")
            else:
                expr = ""
                main_fn = ""
            discarded_exec.append((expr, main_fn, command_id))

    def _finish_operations(
        self,
        operations: list[tuple[ClientIdentity, str, int, str, str]],
        *,
        expire: bool = True,
    ) -> None:
        coordination = self.coordination
        if coordination is None:
            return
        for client, lease_id, command_id, command, reason in operations:
            degraded = coordination.discard_committed(
                client, lease_id, command_id, command, reason, expire=expire
            )
            if not degraded:
                continue
            with self._lock:
                result = self._results.get(command_id)
                if result is not None:
                    current = result.get("cleanup_degraded")
                    values = list(current) if isinstance(current, list) else []
                    for item in degraded:
                        if item not in values:
                            values.append(item)
                    result["cleanup_degraded"] = values
                self._audit_degraded_count += 1

    def _evict_result_locked(self, command_id: int) -> None:
        # Caller holds self._lock. Drops one stored result and the metadata
        # take_result(remove=True) would have dropped. finish_operation_exact
        # already ran at store time (or discard already queued it).
        self._results.pop(command_id, None)
        row = self._broker_rows.get(command_id)
        if isinstance(row, dict) and row.get("answered") is True:
            # An unread spawn answer leaves the cache, not the broker: its
            # row, deadline and owner stay, so its abandon or its deadline
            # still releases the group. Evicting is not reading.
            return
        self._enqueued_at.pop(command_id, None)
        self._operation_deadlines.pop(command_id, None)
        self._command_owner.pop(command_id, None)
        self._drop_broker_row_locked(command_id)

    def _trim_results_locked(self) -> None:
        # Caller holds self._lock. Dict insertion order is store order; the
        # oldest unread result is the first key.
        while len(self._results) > MAX_RESULTS:
            oldest_id = next(iter(self._results))
            self._evict_result_locked(oldest_id)

    def _remember_result_locked(self, command_id: int, result: dict) -> None:
        # Caller holds self._lock. Publishes one result and wakes /await waits.
        self._results[command_id] = result
        self._trim_results_locked()
        self._result_cv.notify_all()

    def _wake_result_waiters_locked(self) -> None:
        # Caller holds self._lock. Used when no new row was stored (shutdown).
        self._result_cv.notify_all()

    def _wake_command_waiters_locked(self, peer: str) -> None:
        # Caller holds self._lock. Wakes GET /poll waits for this peer only.
        cv = self._command_cv.get(peer)
        if cv is not None:
            cv.notify_all()

    def store_result(
        self,
        body: dict,
        instance: str | None = None,
        *,
        retry: bool = False,
        unreadable: bool = False,
    ) -> tuple[int, dict]:
        pending_fence_audits: list[dict[str, object]] = []
        try:
            return self._store_result_impl(
                body,
                instance,
                retry=retry,
                unreadable=unreadable,
                pending_fence_audits=pending_fence_audits,
            )
        finally:
            for payload in pending_fence_audits:
                self._write_audit_payload(payload)
            self._flush_pending_audits()

    def _store_result_impl(
        self,
        body: dict,
        instance: str | None = None,
        *,
        retry: bool = False,
        unreadable: bool = False,
        pending_fence_audits: list[dict[str, object]] | None = None,
    ) -> tuple[int, dict]:
        if pending_fence_audits is None:
            pending_fence_audits = []
        try:
            command_id = int(body.get("id"))
        except (TypeError, ValueError):
            return 400, {"error": "bad_id"}

        t_result = self._now()
        with self._lock:
            late_due = self._late_answered_spawn_due_locked(command_id, t_result)
            reply_release = unreadable and self._reply_release_due_locked(command_id)
        # Read before the broker lock, as abandon_command does, and only when
        # a row may be abandoned below.
        abandon_quarantine = (
            self._retail_quarantine_reason() if late_due or reply_release else None
        )
        late_outcome: dict | None = None
        late_expected: str | None = None
        reply_outcome: dict | None = None
        reply_release_status: str | None = None
        stored = dict(body)
        meta: dict[str, float] = {"t_result": t_result}

        owner_operation: tuple[ClientIdentity, str, int] | None = None
        discarded = False
        same_instance_audit: dict[str, object] | None = None
        close_handled = False
        reply_handled = False
        coordination = self.coordination
        deferred_quarantine = self._deferred_close_quarantine(any_close=True)
        with self._lock:
            fence = self._command_fence.get(command_id)
            if fence is not None:
                target_instance, target_epoch, _target_pid = fence
                if target_instance in self._retired_instances:
                    mapped_hold = self._hold_by_command.get(command_id)
                    hold_record = (
                        self._holds.get(mapped_hold)
                        if isinstance(mapped_hold, str)
                        else None
                    )
                    own_hold = (
                        command_id not in self._lease_closes
                        and isinstance(hold_record, dict)
                        and hold_record.get("command_id") == command_id
                        and hold_record.get("instance") == target_instance
                    )
                    if not own_hold:
                        return 409, {"error": "binding_retired"}
                presented = instance or ""
                if target_instance and presented != target_instance:
                    pending_fence_audits.append(
                        {
                            "event": "late_result_fenced",
                            "command_id": command_id,
                            "expected_instance_prefix": instance_prefix(target_instance),
                            "origin_instance_prefix": instance_prefix(instance),
                            "expected_epoch": target_epoch,
                            "origin_epoch": self._station_epoch,
                            "reason": "instance_mismatch",
                            "decision": "discarded",
                            "duration_s": 0.0,
                        }
                    )
                    return 200, {
                        "ok": True,
                        "id": command_id,
                        "ok_value": None,
                        "discarded": True,
                    }
                binding = self._bindings.get(target_instance)
                if (
                    target_instance
                    and presented == target_instance
                    and (binding is None or binding.epoch != target_epoch)
                ):
                    same_instance_audit = {
                        "event": "late_result_same_instance",
                        "command_id": command_id,
                        "expected_instance_prefix": instance_prefix(target_instance),
                        "origin_instance_prefix": instance_prefix(instance),
                        "expected_epoch": target_epoch,
                        "origin_epoch": self._station_epoch,
                        "binding_epoch": (
                            binding.epoch if binding is not None else None
                        ),
                        "reason": "binding_epoch_changed",
                        "decision": "accepted",
                        "duration_s": 0.0,
                    }
            kept_row = self._broker_rows.get(command_id)
            if retry and (
                command_id in self._results
                # A spawn row kept for an unread answer: that answer was
                # stored once already, even if the cache has evicted it since.
                or (isinstance(kept_row, dict) and kept_row.get("answered") is True)
                or not (
                    command_id in self._enqueued_at
                    or command_id in self._fire_and_forget_ids
                    or command_id in self._lease_closes
                )
            ):
                # d67f: the bridge sends a failed result POST once more. A copy
                # of a result already stored, or of a command no longer
                # pending, changes nothing: no re-store, no second finish, no
                # hold or camera-path note, no discard.
                return 200, {
                    "ok": True,
                    "id": command_id,
                    "ok_value": None,
                    "duplicate": True,
                }
            if unreadable and (
                command_id in self._results
                or (isinstance(kept_row, dict) and kept_row.get("answered") is True)
            ):
                # An answer already stored is not replaced by the error.
                return 200, {
                    "ok": True,
                    "id": command_id,
                    "ok_value": None,
                    "duplicate": True,
                }
            if same_instance_audit is not None:
                pending_fence_audits.append(same_instance_audit)
            # The unreadable reply of a delivered order that has something to
            # undo abandons it here, as its own abandon would: the release goes
            # out, the hold is fenced and the tracking is forgotten.
            if reply_release and self._reply_release_due_locked(command_id):
                reply_deadline = self._operation_deadlines.get(command_id)
                reply_late = reply_deadline is not None and t_result >= reply_deadline
                reply_enqueued = self._enqueued_at.get(command_id)
                reply_outcome = self._abandon_row_locked(
                    command_id, "reply_not_json", abandon_quarantine
                )
                reply_status = str(reply_outcome["body"].get("status") or "")
                if reply_status in ("release_queued", "cleanup_degraded"):
                    reply_release_status = reply_status
                if reply_late:
                    discarded = True
                    if same_instance_audit is not None:
                        same_instance_audit["decision"] = "discarded"
                else:
                    if reply_enqueued is not None:
                        meta["t_enqueue"] = reply_enqueued
                        meta["rtt_s"] = t_result - reply_enqueued
                    stored["_server"] = meta
                    self._remember_result_locked(command_id, stored)
                    if fence is not None:
                        # As for any stored answer: no other instance touches it.
                        self._command_fence[command_id] = fence
                reply_handled = True
            # Past the fence and the retry check: the reaper's abandon for a
            # late-answered spawn. Its row leaves here, so the answer below is
            # discarded as unknown and its release is published at most once.
            if late_due and self._late_answered_spawn_due_locked(
                command_id, t_result
            ):
                late_expected = fence[0] if fence is not None else None
                late_outcome = self._abandon_row_locked(
                    command_id, "tool_timeout", abandon_quarantine
                )
                if late_outcome is not None:
                    outcome_body = dict(late_outcome["body"])
                    pending_fence_audits.append(
                        {
                            "event": "late_answer_abandon",
                            "command_id": command_id,
                            "expected_instance_prefix": instance_prefix(
                                late_expected
                            ),
                            "origin_instance_prefix": instance_prefix(instance),
                            **outcome_body,
                            "reason": "late_answer",
                            "decision": str(outcome_body.get("status") or ""),
                            "duration_s": 0.0,
                        }
                    )
            close_row = self._lease_closes.get(command_id)
            if close_row is not None:
                close_handled = True
                if close_row.get("state") != "delivered":
                    # No poll delivered it, so the game did not run it.
                    discarded = True
                    if same_instance_audit is not None:
                        same_instance_audit["decision"] = "discarded"
                    self._lease_close_ignored += 1
                else:
                    self._lease_closes.pop(command_id, None)
                    self._enqueued_at.pop(command_id, None)
                    self._close_outcome_from_result_locked(
                        command_id, stored, close_row
                    )
            if not close_handled and not reply_handled:
                deadline = self._operation_deadlines.get(command_id)
                known = (
                    command_id in self._enqueued_at
                    or command_id in self._fire_and_forget_ids
                )
                if not known or (deadline is not None and t_result >= deadline):
                    discarded = True
                    if same_instance_audit is not None:
                        same_instance_audit["decision"] = "discarded"
                    self._fire_and_forget_ids.discard(command_id)
                    self._results.pop(command_id, None)
                    self._enqueued_at.pop(command_id, None)
                    self._operation_deadlines.pop(command_id, None)
                    owner = self._command_owner.pop(command_id, None)
                    self._drop_broker_row_locked(command_id)
                    if owner is not None:
                        owner_operation = (owner[0], owner[1], command_id)
                elif command_id in self._fire_and_forget_ids:
                    self._fire_and_forget_ids.discard(command_id)
                    self._results.pop(command_id, None)
                    self._enqueued_at.pop(command_id, None)
                    self._operation_deadlines.pop(command_id, None)
                    owner = self._command_owner.pop(command_id, None)
                    self._drop_broker_row_locked(command_id)
                    if owner is not None:
                        owner_operation = (owner[0], owner[1], command_id)
                else:
                    t_enqueue = self._enqueued_at.get(command_id)
                    if t_enqueue is not None:
                        meta["t_enqueue"] = t_enqueue
                        meta["rtt_s"] = t_result - t_enqueue
                    stored["_server"] = meta
                    self._remember_result_locked(command_id, stored)
                    owner = self._command_owner.get(command_id)
                    answered_row = self._broker_rows.get(command_id)
                    if (
                        isinstance(answered_row, dict)
                        and answered_row.get("cmd") in _UNREAD_ANSWER_RELEASE_SOURCES
                        and answered_row.get("state") == "delivered"
                        and command_id in self._operation_deadlines
                    ):
                        # Stored, not read yet: the row stays until a read
                        # takes the answer (_extract_result_locked), so an
                        # abandon or the deadline still releases the group.
                        answered_row["answered"] = True
                    else:
                        self._drop_broker_row_locked(command_id)
                    if owner is not None:
                        owner_operation = (owner[0], owner[1], command_id)
                self._note_hold_result_locked(
                    command_id, stored, discarded, instance or ""
                )
            if coordination is not None:
                # Last in the section: the returns above publish nothing, and
                # a server close this result's client outcome lets go goes now.
                self._publish_due_deferred_closes_locked(deferred_quarantine)
            close_outcomes = self._drain_close_outcomes_locked()

        self._flush_close_outcomes(close_outcomes)
        if late_outcome is not None:
            self._flush_abandon_outcome(late_outcome)
        if reply_outcome is not None:
            try:
                self._flush_abandon_outcome(reply_outcome)
            finally:
                self._audit_abandon_release(reply_outcome, "reply_not_json")

        if owner_operation is not None and self.coordination is not None:
            ok_value = stored.get("ok")
            self.coordination.finish_operation_exact(
                owner_operation[0].session_id,
                owner_operation[1],
                owner_operation[2],
                command_succeeded=(
                    ok_value is True
                    or (
                        isinstance(ok_value, int)
                        and not isinstance(ok_value, bool)
                        and ok_value == 1
                    )
                ),
            )

        response = {"ok": True, "id": command_id, "ok_value": stored.get("ok")}
        if discarded:
            response["discarded"] = True
        if reply_release_status is not None:
            response["release"] = reply_release_status
        return 200, response

    def take_result(
        self, command_id: int, remove: bool = False, *, wait_s: float = 0.0
    ) -> dict | None:
        return self.take_result_with_owner(command_id, remove, wait_s=wait_s)[0]

    def take_result_with_owner(
        self, command_id: int, remove: bool = False, *, wait_s: float = 0.0
    ) -> tuple[dict | None, tuple[ClientIdentity, str] | None]:
        """take_result, plus the lease that enqueued a done command (inbox 6310).

        The owner is read in the lock section that pops it with remove=1.
        wait_s=0 keeps the historical non-blocking read.
        """
        result, owner, _exhausted = self.await_stored_result(
            command_id, remove, wait_s
        )
        return result, owner

    def await_stored_result(
        self,
        command_id: int,
        remove: bool = False,
        wait_s: float = 0.0,
        cancel: ResultWaitCancel | None = None,
        *,
        delivers: bool = True,
    ) -> tuple[dict | None, tuple[ClientIdentity, str] | None, bool]:
        """Block until command_id is stored, the wait ends, the server stops, or cancel.

        The third value is True only when wait_s was spent with no result and
        the server was not stopping. remove=1 still pops the row once, under
        the same lock as the emptiness check. wait_s is clamped to
        AWAIT_LONG_POLL_MAX_S. A non-positive or non-finite wait does not block.
        delivers=False is an availability check that hands the answer to no
        caller, so a spawn kept for an unread answer stays releasable.
        """
        if (
            isinstance(wait_s, bool)
            or not isinstance(wait_s, (int, float))
            or not math.isfinite(wait_s)
            or wait_s <= 0.0
        ):
            wait_s = 0.0
        elif wait_s > AWAIT_LONG_POLL_MAX_S:
            wait_s = AWAIT_LONG_POLL_MAX_S
        deadline = time.monotonic() + wait_s
        result: dict | None = None
        owner: tuple[ClientIdentity, str] | None = None
        owner_operation: tuple[ClientIdentity, str, int] | None = None
        exhausted = False
        while True:
            # reap takes the lock itself. A result it stores is visible on the
            # check below; a store that lands during wait() notifies.
            self.reap_expired_commands()
            with self._lock:
                if cancel is not None and cancel.cancelled:
                    result = None
                    owner = None
                    owner_operation = None
                    break
                result, owner, owner_operation = self._extract_result_locked(
                    command_id, remove, delivers
                )
                if result is not None or wait_s <= 0.0 or self._stopping:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    exhausted = True
                    break
                self._result_cv.wait(timeout=remaining)
        if owner_operation is not None and self.coordination is not None:
            self.coordination.finish_operation_exact(
                owner_operation[0].session_id,
                owner_operation[1],
                owner_operation[2],
            )
        return result, owner, exhausted

    def wait_until_command_result(
        self,
        command_id: int,
        wait_s: float,
        cancel: ResultWaitCancel | None = None,
    ) -> str:
        """'ready', 'timeout', or 'stopped'. Does not consume the result.

        'stopped' means cancel or server shutdown: the caller must not spin.
        Embedded wait_for_result does not call this. A wait on the shared
        executor held a pool thread, and a result published while that call
        was still queued was only observed after the caller's deadline.
        """
        result, _owner, _exhausted = self.await_stored_result(
            command_id, False, wait_s, cancel, delivers=False
        )
        if result is not None:
            return "ready"
        if (cancel is not None and cancel.cancelled) or self._stopping:
            return "stopped"
        return "timeout"

    def _extract_result_locked(
        self, command_id: int, remove: bool, delivers: bool = True
    ) -> tuple[
        dict | None,
        tuple[ClientIdentity, str] | None,
        tuple[ClientIdentity, str, int] | None,
    ]:
        # Caller holds self._lock. delivers: this read hands the answer to its
        # caller (an HTTP /await with or without remove=1, a take_result).
        owner: tuple[ClientIdentity, str] | None = None
        owner_operation: tuple[ClientIdentity, str, int] | None = None
        if remove:
            result = self._results.pop(command_id, None)
            # A polling /await?remove=1 must consume ownership/pin metadata
            # only when it actually consumes a result.  While pending, the
            # command still owns its operation pin and remains attributable
            # for owner-scoped cleanup/status.
            if result is not None:
                self._enqueued_at.pop(command_id, None)
                self._operation_deadlines.pop(command_id, None)
                owner = self._command_owner.pop(command_id, None)
                self._drop_broker_row_locked(command_id)
                if owner is not None:
                    owner_operation = (owner[0], owner[1], command_id)
        else:
            result = self._results.get(command_id)
            if result is not None:
                owner = self._command_owner.get(command_id)
                if delivers:
                    # The answer is taken out for its caller (the harness's
                    # /await without remove=1): a spawn kept for an unread
                    # answer counts as read and has nothing left to release.
                    # This is the daemon's read, not proof the HTTP reply
                    # arrived; a reply lost after it leaves the group to the
                    # lease end, as with remove=1.
                    row = self._broker_rows.get(command_id)
                    if isinstance(row, dict) and row.get("answered") is True:
                        self._broker_rows.pop(command_id, None)
        return result, owner, owner_operation

    def cancel_owner_pending(
        self, session_id: str, reason: str, lease_id: str | None = None
    ) -> dict[str, int]:
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[
            tuple[ClientIdentity, str, int, str, str]
        ] = []
        cancelled = 0
        with self._lock:
            self._enqueue_generation += 1
            for key, queue in self._iter_mutable_queues():
                survivors: list[dict] = []
                for command in queue:
                    command_id = command.get("id")
                    owner = self._command_owner.get(command_id)
                    row = self._broker_rows.get(command_id)
                    if (
                        owner is not None
                        and owner[0].session_id == session_id
                        and (lease_id is None or owner[1] == lease_id)
                        # The release of an abandoned command is that command's
                        # cleanup: ending the lease must not discard it.
                        and not (isinstance(row, dict) and row.get("internal") is True)
                    ):
                        self._mark_discarded(
                            command, reason, discarded_exec, finished_operations
                        )
                        cancelled += 1
                    else:
                        survivors.append(command)
                if key in self._legacy_queues:
                    self._legacy_queues[key] = survivors
                else:
                    self._bound_queues[key] = survivors

        for expr, main_fn, command_id in discarded_exec:
            try:
                if self.exec_audit is not None:
                    self.exec_audit(expr, "discarded", main_fn, command_id)
            except Exception:
                pass
        self._finish_operations(finished_operations)
        return {"cancelled": cancelled}

    def pending_for_owner(self, session_id: str) -> int:
        with self._lock:
            return sum(
                1
                for owner in self._command_owner.values()
                if owner[0].session_id == session_id
            )

    def _hold_records_for(self, session_id: str, lease_id: str) -> list[dict[str, object]]:
        return [
            record
            for record in self._holds.values()
            if record.get("session_id") == session_id
            and record.get("lease_id") == lease_id
            and record.get("closed") is not True
        ]

    def _command_queued_locked(self, command_id: int) -> bool:
        for _key, queue in self._iter_mutable_queues():
            for command in queue:
                if command.get("id") == command_id:
                    return True
        return False

    def _refresh_hold_block_locked(self, run_id: str) -> None:
        if not run_id:
            return
        blocked = any(
            record.get("run_id") == run_id and record.get("needs_fence") is True
            for record in self._holds.values()
        )
        if blocked:
            self._hold_blocked_runs.add(run_id)
        else:
            self._hold_blocked_runs.discard(run_id)

    def _fence_hold_open_locked(self, hold_id: str) -> None:
        """Block new holds on this run until the hold command's own result.

        A cancel acknowledgement does not clear this fence. Another run id is
        not in the blocked set.
        """

        record = self._holds.get(hold_id)
        if record is None or record.get("closed") is True:
            return
        record["needs_fence"] = True
        run_id = record.get("run_id")
        if isinstance(run_id, str):
            self._refresh_hold_block_locked(run_id)

    def _close_hold_locked(self, hold_id: str, *, needs_fence: bool) -> None:
        record = self._holds.get(hold_id)
        if record is None:
            return
        record["closed"] = True
        record["needs_fence"] = needs_fence
        run_id = record.get("run_id")
        if isinstance(run_id, str):
            self._refresh_hold_block_locked(run_id)

    def _retire_queued_holds(self, session_id: str, lease_id: str) -> None:
        """A hold still only in the queue ended when that queue entry was dropped.

        A delivered hold stays open: clearing the queue does not end it.
        """

        with self._lock:
            for hold_id, record in list(self._holds.items()):
                if record.get("session_id") != session_id:
                    continue
                if record.get("lease_id") != lease_id or record.get("closed") is True:
                    continue
                if record.get("delivered") is True:
                    continue
                command_id = record.get("command_id")
                if isinstance(command_id, int) and self._command_queued_locked(command_id):
                    continue
                self._close_hold_locked(hold_id, needs_fence=False)

    def _fence_open_holds(self, session_id: str, lease_id: str) -> int:
        with self._lock:
            fenced = 0
            for hold_id, record in list(self._holds.items()):
                if record.get("session_id") != session_id:
                    continue
                if record.get("lease_id") != lease_id or record.get("closed") is True:
                    continue
                self._close_hold_locked(hold_id, needs_fence=True)
                fenced += 1
            return fenced

    def _fence_delivered_holds(self, run_id: str | None = None) -> None:
        """Keep a retired run's delivered hold fenced. No cancel is published.

        A cancel acknowledgement cannot clear the fence. The hold command's
        own protocol-1 result can. A different run id is not in this set.
        """

        with self._lock:
            for hold_id, record in list(self._holds.items()):
                if record.get("delivered") is not True or record.get("closed") is True:
                    continue
                if run_id is not None and record.get("run_id") != run_id:
                    continue
                self._fence_hold_open_locked(hold_id)

    def _fence_delivered_holds_for_instance(self, instance: str) -> None:
        with self._lock:
            for hold_id, record in list(self._holds.items()):
                if record.get("instance") != instance:
                    continue
                if record.get("delivered") is not True or record.get("closed") is True:
                    continue
                self._fence_hold_open_locked(hold_id)

    def _settle_hold_for_command_locked(self, command_id: int, *, delivered: bool) -> None:
        """Caller holds self._lock. Abandon fences a delivered hold; a queued one ends."""

        hold_id = self._hold_by_command.get(command_id)
        if not isinstance(hold_id, str):
            return
        record = self._holds.get(hold_id)
        if record is None or record.get("closed") is True:
            return
        if delivered:
            self._fence_hold_open_locked(hold_id)
        else:
            self._close_hold_locked(hold_id, needs_fence=False)

    def _note_hold_result_locked(
        self, command_id: int, body: dict, lost: bool, presented: str
    ) -> None:
        """Reconcile only the recorded hold command from its original destination.

        An echoed hold_id on any other command id, including action_hold_cancel,
        is not authority. A cancel acknowledgement never clears the fence.
        """

        hold_id = self._hold_by_command.get(command_id)
        if not isinstance(hold_id, str):
            return
        record = self._holds.get(hold_id)
        if record is None or record.get("command_id") != command_id:
            return
        if record.get("instance") != presented:
            return
        echoed = body.get("hold_id")
        protocol = body.get("hold_protocol")
        cleanup_complete = body.get("cleanup_complete")
        if cleanup_complete == 0:
            cleanup_complete = False
        elif cleanup_complete == 1:
            cleanup_complete = True
        if protocol != 1 or echoed != hold_id:
            return
        if record.get("closed") is True and record.get("needs_fence") is False:
            return
        if cleanup_complete is True:
            self._close_hold_locked(hold_id, needs_fence=False)
            return
        if record.get("closed") is not True and (
            lost or cleanup_complete is False
        ):
            self._close_hold_locked(hold_id, needs_fence=True)

    def cleanup_owner(
        self,
        session_id: str,
        lease_id: str,
        reason: str,
        vehicle_active: bool,
    ) -> dict[str, object]:
        coordination = self.coordination
        if not isinstance(reason, str) or not isinstance(vehicle_active, bool):
            return {
                "cancelled": 0,
                "vehicle_release_enqueued": 0,
                "cleanup_degraded": ["cleanup_invalid"],
            }
        if (
            coordination is not None
            and not coordination.cleanup_authority_active(session_id, lease_id)
        ):
            return {
                "cancelled": 0,
                "vehicle_release_enqueued": 0,
                "cleanup_degraded": ["cleanup_fenced"],
            }
        cleanup: dict[str, object] = self.cancel_owner_pending(
            session_id, reason, lease_id
        )
        cleanup["vehicle_release_enqueued"] = 0
        self._retire_queued_holds(session_id, lease_id)
        # §2.14: with a lease-end round open, the aggregated closes replace
        # the per-lease vehicle_release, bot_stop and action_hold_cancel.
        # The abandon path (abandon_command) keeps its own releases.
        has_round = False
        if coordination is not None:
            with self._lock:
                if coordination.cleanup_authority_active(session_id, lease_id):
                    has_round = (
                        coordination.lease_end_round(session_id, lease_id)
                        is not None
                    )
                if has_round:
                    # §2.14 (H5): with a round the close settles the bots, so
                    # enqueue_bot_stops_for_lease (the only pop) never runs.
                    self._bot_by_lease.pop(lease_id, None)
        quarantined = self._retail_quarantined()
        if quarantined:
            fenced = self._fence_open_holds(session_id, lease_id)
            if fenced:
                degraded = cleanup.get("cleanup_degraded", [])
                values = list(degraded) if isinstance(degraded, list) else []
                if "retail_quarantine" not in values:
                    values.append("retail_quarantine")
                values.append("hold_cancel_unconfirmed")
                cleanup["cleanup_degraded"] = values
        elif has_round:
            # §2.9: delivered holds are forgotten and fenced; the close, not
            # a cancel, settles them. No action_hold_cancel is published.
            self._fence_open_holds(session_id, lease_id)
        else:
            delivered_ids: list[int] = []
            with self._lock:
                for record in self._holds.values():
                    if record.get("session_id") != session_id:
                        continue
                    if record.get("lease_id") != lease_id or record.get("closed") is True:
                        continue
                    if record.get("delivered") is not True:
                        continue
                    command_id = record.get("command_id")
                    if isinstance(command_id, int) and not isinstance(command_id, bool):
                        delivered_ids.append(command_id)
            enqueued = 0
            for command_id in delivered_ids:
                degraded = cleanup.get("cleanup_degraded", [])
                values = list(degraded) if isinstance(degraded, list) else []
                if "hold_cancel_unconfirmed" not in values:
                    values.append("hold_cancel_unconfirmed")
                cleanup["cleanup_degraded"] = values
                body = self.abandon_command(command_id, "lease_end")
                if isinstance(body, dict) and body.get("status") == "release_queued":
                    enqueued += 1
            if enqueued:
                cleanup["hold_cancel_enqueued"] = enqueued
        close_outcomes: list[dict[str, object]] = []
        if coordination is not None:
            with self._lock:
                if coordination.cleanup_authority_active(session_id, lease_id):
                    info = coordination.lease_end_round(session_id, lease_id)
                    if info is not None:
                        round_id = info["round"]
                        generation = (
                            str(self.daemon_generation)
                            if self.daemon_generation is not None
                            else ""
                        )
                        reports: list[dict[str, object]] = []
                        published: dict[tuple[str, str], int] = {}
                        deferred: dict[tuple[str, str], dict[str, object]] = {}
                        client_published: set[str] = set()
                        for row in info["rows"]:
                            run_id = str(row.get("run_id") or "")
                            peer = str(row.get("peer") or "")
                            instance = row.get("instance")
                            if quarantined:
                                reports.append(
                                    {
                                        "run_id": run_id,
                                        "peer": peer,
                                        "action": "unreachable",
                                        "close_id": "",
                                        "reason": "retail_quarantine",
                                        "carried_floors": [],
                                    }
                                )
                                continue
                            reachable, cause = self._close_destination_locked(
                                instance, peer
                            )
                            if not reachable:
                                reports.append(
                                    {
                                        "run_id": run_id,
                                        "peer": peer,
                                        "action": "unreachable",
                                        "close_id": "",
                                        "reason": cause,
                                        "carried_floors": [],
                                    }
                                )
                                continue
                            if peer == "client":
                                close_id = self._reserve_close_id_locked()
                                reports.append(
                                    {
                                        "run_id": run_id,
                                        "peer": peer,
                                        "action": "published",
                                        "close_id": str(close_id),
                                        "reason": "",
                                        "carried_floors": [],
                                    }
                                )
                                published[(run_id, peer)] = close_id
                                client_published.add(run_id)
                            elif run_id in client_published:
                                reports.append(
                                    {
                                        "run_id": run_id,
                                        "peer": peer,
                                        "action": "deferred",
                                        "close_id": "",
                                        "reason": "",
                                        "carried_floors": [],
                                    }
                                )
                                # The 10 s run from the round's opening,
                                # whose age the coordinator gives (§2.4).
                                deferred[(run_id, peer)] = {
                                    "instance": instance,
                                    "generation": generation,
                                    "lease_id": lease_id,
                                    "since": self._now()
                                    - float(info.get("age_s") or 0.0),
                                }
                            else:
                                close_id = self._reserve_close_id_locked()
                                reports.append(
                                    {
                                        "run_id": run_id,
                                        "peer": peer,
                                        "action": "published",
                                        "close_id": str(close_id),
                                        "reason": "",
                                        "carried_floors": [],
                                    }
                                )
                                published[(run_id, peer)] = close_id
                        accepted = coordination.note_close_round(
                            int(round_id), reports
                        )
                        enqueued_closes = 0
                        for key, close_id in published.items():
                            if key not in accepted:
                                continue
                            run_id, peer = key
                            instance = next(
                                (
                                    row.get("instance")
                                    for row in info["rows"]
                                    if row.get("run_id") == run_id
                                    and row.get("peer") == peer
                                ),
                                None,
                            )
                            if isinstance(instance, str):
                                self._publish_close_locked(
                                    close_id,
                                    peer=peer,
                                    instance=instance,
                                    round_id=int(round_id),
                                    run_id=run_id,
                                    generation=generation,
                                    lease_id=lease_id,
                                    close_floors=[],
                                )
                                enqueued_closes += 1
                        for key, entry in deferred.items():
                            if key not in accepted:
                                continue
                            run_id, _peer = key
                            self._deferred_server_closes[(int(round_id), run_id)] = dict(
                                entry
                            )
                        cleanup["lease_close_enqueued"] = enqueued_closes
                close_outcomes = self._drain_close_outcomes_locked()
            self._flush_close_outcomes(close_outcomes)
        with self._lock:
            # A peer whose binding is retired with none bound since is a run
            # that has ended (dayz_test_close, a reap): its game, and the
            # vehicle or drive in it, is gone, and a release there could only
            # be refused as binding_retired (_enqueue_fence_target). Those
            # obligations end here, with nothing queued and nothing degraded.
            ended = {
                peer
                for peer in ("server", "client")
                if not self._active_bindings_for_peer(peer)
                and (peer in self._retired_roles or "offline" in self._retired_roles)
            }
            if "client" in ended:
                vehicle_active = False
            # v13 keeps no per-lease drive registry (_drive_by_lease is
            # gone): a retired server's drives ended with its bridge, and
            # a live one's are stopped by the close above, so there is no
            # drive bookkeeping to clear here.
            pending_bots = bool(self._bot_by_lease.get(lease_id))
        if not vehicle_active and not pending_bots and not quarantined:
            return cleanup

        if quarantined:
            # §4: no per-lease drive/path release is owed here. The close
            # rows above already carry retail_quarantine as OWED, and only
            # a later lease end retries a close (§2.3).
            existing = cleanup.get("cleanup_degraded", [])
            values = list(existing) if isinstance(existing, list) else []
            if "retail_quarantine" not in values:
                values.append("retail_quarantine")
            cleanup["cleanup_degraded"] = values
            return cleanup

        # Keep append + fire-and-forget tracking atomic with /poll. These
        # commands are internal and have no owner mapping. Delivery authorizes
        # only the registered owner-cleanup names.
        with self._lock:
            if (
                coordination is not None
                and not coordination.cleanup_authority_active(session_id, lease_id)
            ):
                cleanup["cleanup_degraded"] = ["cleanup_fenced"]
                return cleanup
            if vehicle_active and not has_round:
                status, payload = self.enqueue_command(
                    "vehicle_release", {}, peer="client", internal=True
                )
                if status == 200:
                    command_id = payload["id"]
                    self._fire_and_forget_ids.add(command_id)
                    cleanup["vehicle_release_enqueued"] = 1
                else:
                    cleanup["cleanup_degraded"] = ["vehicle_release_failed"]
            report = (
                {"enqueued": 0, "failed": 0}
                if has_round
                else self.enqueue_bot_stops_for_lease(lease_id)
            )
        if report["enqueued"] or report["failed"]:
            cleanup["bot_stop_enqueued"] = report["enqueued"]
        if report["failed"]:
            degraded = cleanup.get("cleanup_degraded", [])
            values = list(degraded) if isinstance(degraded, list) else []
            values.append("bot_stop_failed")
            cleanup["cleanup_degraded"] = values
        # §4 (#263/#266): camera plays and survivor drives get no
        # per-lease release here. With a round, the close published above
        # stops them (StopCameraPath / MCPSurvivorDrive.ShutdownAll) and
        # its census reads the effect; without one, the bridge shutdown
        # stops them. Mid-lease abandon keeps RELEASE_REGISTRY releases.
        return cleanup

    def _retail_quarantined(self) -> bool:
        return self._retail_quarantine_reason() is not None

    def _retail_quarantine_reason(self) -> str | None:
        probe = self.retail_probe
        if probe is None and self.coordination is None:
            return None
        from dayz_mcp.process_lifecycle import retail_probe_verdict

        reason, _processes = retail_probe_verdict(probe)
        return reason

    def set_poll_delay(self, delay_ms: int) -> tuple[int, dict]:
        if delay_ms < 0 or delay_ms > 5000:
            return 400, {"error": "bad_ms_range"}

        with self._lock:
            self._poll_delay_ms = delay_ms

        return 200, {"ok": True, "ms": delay_ms}

    def status_snapshot(
        self, now: float | None = None, *, expire: bool = True
    ) -> dict:
        """The status of the bridge, after giving up the commands whose time is up.

        With ``expire=False`` closing those commands does not clean a lease
        that has ended: the lifecycle looks with its own lock taken, and that
        cleanup needs it (daemon._lifecycle_bridge_probe, inbox 7edc).
        """
        self._flush_pending_audits()
        if now is None:
            now = self._now()
        self.reap_expired_commands(now, expire=expire)
        no_bridge = self._active_no_bridge_run_id() is not None
        remote_server = self._active_remote_server_run_id() is not None
        with self._lock:
            last_poll_at = dict(self._last_poll_at)
            versions = dict(self._poll_versions)
            results_pending = len(self._results)
            last_client_request_at = self._last_client_request_at
            audit_degraded_count = self._audit_degraded_count
            peers = {}
            for peer in sorted(VALID_PEERS):
                poll_at = last_poll_at.get(peer)
                bind_state, prefix, run_id, bound_age, depth = self._peer_status_view(
                    peer, now
                )
                peers[peer] = {
                    "last_poll_at": poll_at,
                    "last_poll_age_s": (
                        None if poll_at is None else max(0.0, now - poll_at)
                    ),
                    "queue_depth": depth,
                    "version": versions.get(peer),
                    "binding_state": bind_state,
                    "instance_prefix": prefix,
                    "run_id": run_id,
                    "bound_last_poll_age_s": bound_age,
                    "capabilities": self._capabilities_view_locked(peer),
                    "load": self._peer_load_view_locked(peer),
                }
                identity = self._peer_identity_locked(peer)
                peers[peer]["run_id"] = None if identity is None else identity[0]
                peers[peer]["binding_token"] = (
                    None if identity is None else identity[1]
                )
            rejects = {code: 0 for code in FENCE_MUTATION_REJECT_CODES}
            rejects.update(
                {code: int(count) for code, count in self._fence_reject_counts.items()}
            )
            fence = {
                "mutation_rejects_by_code": rejects,
                "unaccredited_mutation_enqueues": int(
                    self._unaccredited_mutation_enqueues
                ),
                "unaccredited_polls_by_class": dict(self._unaccredited_poll_counts),
            }
        payload = {
            "peers": peers,
            "results_pending": results_pending,
            "last_client_request_at": last_client_request_at,
            "audit_degraded_count": audit_degraded_count,
            "fence": fence,
            "daemon_generation": self.daemon_generation,
        }
        if no_bridge:
            payload["no_bridge"] = True
        if remote_server:
            payload["remote_server"] = True
        pending = self._profile_pending_messages()
        if pending:
            payload["profile_restore_errors"] = pending
        return payload

    def _bound_instance_locked(self, peer: str) -> str | None:
        """The single BOUND instance that covers this peer, or None."""

        found: list[str] = []
        for binding in self._bindings.values():
            if binding.state == BINDING_BOUND and self._peer_covers(binding, peer):
                found.append(binding.instance)
        if len(found) == 1:
            return found[0]
        return None

    def _load_reading_applies_locked(
        self, peer: str, token: str | None, accredited: bool
    ) -> bool:
        """A triple sticks only to the instance that is bound right now.

        Legacy polls (no instance) update the reading only while nothing is
        BOUND for that peer. An unaccredited poll never writes one.
        """

        current = self._bound_instance_locked(peer)
        if token is None:
            return current is None
        return bool(accredited) and token == current

    def _peer_load_view_locked(self, peer: str) -> dict[str, int | float | None]:
        """Null unless the stored reading belongs to the instance bound now.

        After a handoff the new instance, including an older PBO that sends
        no triple, reads null until it announces its own.
        """

        current = self._bound_instance_locked(peer)
        if self._peer_load_instance.get(peer) != current:
            return _empty_peer_load()
        return dict(self._peer_load[peer])

    def _record_poll_caps_locked(
        self,
        peer: str,
        raw: str | None,
        accredited: bool,
        ach: str | None = None,
        instance: str | None = None,
        now: float | None = None,
        xai: str | None = None,
        cm: str | None = None,
    ) -> None:
        """Keep only the last accredited announcement, tagged with its generation.

        An unaccredited poll may come from anyone, so its census is not stored
        AND it does not keep the previous one alive: the peer goes back to
        unknown. An accredited census also records the bound instance and the
        state-clock time, so admission can reject an aged or replaced binding
        before it allocates an id. ``ach`` is stored alongside when present.
        """

        if accredited:
            ach_value = ach if isinstance(ach, str) and ach else None
            # H3 (#321): the adapter announces verbs as an xai bitmask, not
            # as caps names. Expand it here so the stored census, admission
            # and the comparator all keep seeing names.
            from dayz_mcp.bridge_readiness import parse_capability_mask, parse_xai

            xai_value, xai_verbs = parse_xai(xai)
            if isinstance(cm, str) and cm:
                # capsbits: the census travels as cm=<epoch>.<hex>. No PBO
                # sends both forms; fail closed when one does.
                if isinstance(raw, str) and raw:
                    names, reason = None, "ambiguous"
                else:
                    names, reason = parse_capability_mask(peer, cm)
                    if names is not None and xai_verbs:
                        if set(names) & set(xai_verbs):
                            names, reason = None, "duplicate"
                        else:
                            # Bounded by its table, not POLL_CAPS_MAX_NAMES.
                            names = (*names, *xai_verbs)
            else:
                names, reason = parse_poll_caps(raw)
                if names is not None and xai_verbs:
                    if set(names) & set(xai_verbs):
                        names, reason = None, "duplicate"
                    elif len(names) + len(xai_verbs) > POLL_CAPS_MAX_NAMES:
                        names, reason = None, "too_many"
                    else:
                        names = (*names, *xai_verbs)
            announced_at = now if isinstance(now, (int, float)) else self._now()
            announced_instance = instance if isinstance(instance, str) else None
        else:
            names, reason = None, "unaccredited"
            ach_value = None
            xai_value = None
            announced_at = None
            announced_instance = None
        self._peer_caps[peer] = {
            "generation": self.daemon_generation,
            "commands": names,
            "reason": reason,
            "arg_contract_hash": ach_value,
            "expansion_arg_contract_hash": xai_value,
            "announced_at": announced_at,
            "instance": announced_instance,
        }

    def _capabilities_view_locked(self, peer: str) -> dict:
        entry = self._peer_caps.get(peer)
        if entry is None:
            return {
                "state": "unknown",
                "reason": "absent",
                "announced_commands": [],
                "announced_arg_contract_hash": None,
                "announced_expansion_arg_contract_hash": None,
            }
        if entry["commands"] is None:
            return {
                "state": "unknown",
                "reason": entry["reason"],
                "announced_commands": [],
                "announced_arg_contract_hash": None,
                "announced_expansion_arg_contract_hash": None,
            }
        if entry["generation"] != self.daemon_generation:
            return {
                "state": "unknown",
                "reason": "stale_generation",
                "announced_commands": [],
                "announced_arg_contract_hash": None,
                "announced_expansion_arg_contract_hash": None,
            }
        return {
            "state": "announced",
            "reason": entry["reason"],
            "announced_commands": list(entry["commands"]),
            "announced_arg_contract_hash": entry.get("arg_contract_hash"),
            "announced_expansion_arg_contract_hash": entry.get(
                "expansion_arg_contract_hash"
            ),
        }

    def _peer_status_view(
        self, peer: str, now: float
    ) -> tuple[str, str | None, float | None, int]:
        active = self._active_bindings_for_peer(peer)
        bound = [binding for binding in active if binding.state == BINDING_BOUND]
        ambiguous = [
            binding for binding in active if binding.state == BINDING_AMBIGUOUS
        ]
        starting = [
            binding for binding in active if binding.state == BINDING_STARTING
        ]
        unreadable = [
            binding for binding in active if binding.state == BINDING_UNREADABLE
        ]
        chosen: Binding | None = None
        if ambiguous:
            chosen = ambiguous[0]
            state = BINDING_AMBIGUOUS
        elif unreadable:
            chosen = unreadable[0]
            state = BINDING_UNREADABLE
        elif bound:
            chosen = bound[0]
            state = BINDING_BOUND
            # A stale leftover BOUND plus a current STARTING launch is the
            # fresh-launch false negative: ages belong to the dead peer.
            if starting:
                bound_at = self._bound_last_poll_at.get(peer)
                bound_age = None if bound_at is None else max(0.0, now - bound_at)
                if bound_age is None or bound_age >= PEER_STALE_S:
                    chosen = starting[0]
                    state = BINDING_STARTING
        elif starting:
            chosen = starting[0]
            state = BINDING_STARTING
        else:
            state = self._peer_last_class.get(peer, BINDING_LEGACY)
            chosen = None
        prefix = instance_prefix(chosen.instance) if chosen is not None else None
        run_id = chosen.run_id if chosen is not None and isinstance(chosen.run_id, str) and chosen.run_id else None
        bound_at = self._bound_last_poll_at.get(peer)
        bound_age = None if bound_at is None else max(0.0, now - bound_at)
        if chosen is not None and chosen.state == BINDING_BOUND:
            queue = self._bound_queues.get(chosen.instance, [])
            depth = sum(
                1
                for command in queue
                if peer_for_command(str(command.get("cmd") or "")) == peer
            )
        else:
            depth = len(self._legacy_queues.get(peer, []))
        return state, prefix, run_id, bound_age, depth

    def cancel_pending(self, reason: str = "server_stopping") -> None:
        discarded_exec: list[tuple[str, str, int]] = []
        finished_operations: list[
            tuple[ClientIdentity, str, int, str, str]
        ] = []
        with self._lock:
            self._enqueue_generation += 1
            self._stopping = True
            for _key, queue in self._iter_mutable_queues():
                self._discard_queue(
                    queue, reason, discarded_exec, finished_operations
                )
            # Queued commands already woke their waiters via the synthetic
            # result. This covers an /await for an id that was not queued,
            # and a GET /poll still held on either peer.
            self._wake_result_waiters_locked()
            self._wake_command_waiters_locked("server")
            self._wake_command_waiters_locked("client")
        for expr, main_fn, command_id in discarded_exec:
            try:
                if self.exec_audit is not None:
                    self.exec_audit(expr, "discarded", main_fn, command_id)
            except Exception:
                pass
        self._finish_operations(finished_operations)
        with self._lock:
            close_outcomes = self._drain_close_outcomes_locked()
        self._flush_close_outcomes(close_outcomes)
        try:
            self.http_capture.close()
        except Exception:
            pass

    def resume_accepting(self) -> None:
        with self._lock:
            if self._stopping:
                self._enqueue_generation += 1
                self._stopping = False


def _parse_await_wait_s(qs: dict[str, list[str]]) -> tuple[float, bool]:
    """(seconds, requested). Absent or non-ASCII wait_ms does not wait.

    requested is True for one to nine ASCII digits, including 0. The value is
    capped at AWAIT_LONG_POLL_MAX_S. "00000000" is 0ms and "00000001" is 1ms.
    str.isdigit() accepts "²", and int("²") raises; that string is not a wait.
    The handler adds AWAIT_LONG_POLL_FIELD only when the wait budget is spent.
    """
    values = qs.get("wait_ms")
    if not values:
        return 0.0, False
    raw = values[0]
    if not isinstance(raw, str) or re.fullmatch(r"[0-9]{1,9}", raw) is None:
        return 0.0, False
    millis = int(raw)
    cap_ms = int(AWAIT_LONG_POLL_MAX_S * 1000)
    if millis > cap_ms:
        millis = cap_ms
    if millis <= 0:
        return 0.0, True
    return millis / 1000.0, True


def _parse_poll_wait_s(qs: dict[str, list[str]]) -> float:
    """Seconds to hold GET /poll. Absent or non-ASCII wait_ms does not wait.

    One to nine ASCII digits. The value is capped at POLL_LONG_POLL_MAX_MS.
    "00000000" is 0ms and "00000001" is 1ms. str.isdigit() accepts "²", and
    int("²") raises; that string is not a wait. "0" does not wait. The
    response body stays {"commands": ...}; unlike /await, nothing marks that
    the budget was spent.
    """

    values = qs.get("wait_ms")
    if not values:
        return 0.0
    raw = values[0]
    if not isinstance(raw, str) or re.fullmatch(r"[0-9]{1,9}", raw) is None:
        return 0.0
    millis = int(raw)
    if millis > POLL_LONG_POLL_MAX_MS:
        millis = POLL_LONG_POLL_MAX_MS
    if millis <= 0:
        return 0.0
    return millis / 1000.0


class Handler(BaseHTTPRequestHandler):
    server_version = "DayZMCPPOC/0.1"
    # Socket deadline for one accepted connection. socketserver applies it with
    # connection.settimeout(), so every blocking recv/send on that socket is
    # bounded — including the request-line read that otherwise holds a worker
    # thread forever when a local client connects and sends nothing. 35s sits
    # strictly above the POST /wait long-poll ceiling so a max-length wait still
    # has headroom on the same socket. Between keep-alive requests the wait
    # is KEEPALIVE_IDLE_S; this 35s bound is restored once a request line
    # has been read, before the body and before POST /await.
    timeout = 35.0
    _keepalive_ok = False
    _force_close = False
    # False until this request's one unambiguous length is fully read.
    # A response before that, or any ambiguous framing, closes.
    _body_fully_consumed = False
    _idle_slot_held = False

    def log_message(self, format: str, *args: object) -> None:
        return

    def handle(self) -> None:
        self.close_connection = True
        try:
            self.handle_one_request()
            while not self.close_connection:
                # A follow-up on a kept-alive socket is a new request.
                # Once stop has begun, do not dispatch it.
                if self._server_stopping():
                    self.close_connection = True
                    return
                self._arm_keepalive_idle_read()
                if self.close_connection or self._server_stopping():
                    self.close_connection = True
                    return
                if not self._read_idle_request_line():
                    self.close_connection = True
                    return
                if self._server_stopping():
                    self._refuse_during_stop()
                    return
                self.handle_one_request(line_ready=True)
        finally:
            self._release_idle_keepalive_slot()

    def _arm_keepalive_idle_read(self) -> None:
        try:
            self.connection.settimeout(KEEPALIVE_IDLE_S)
        except OSError:
            self.close_connection = True

    def handle_one_request(self, line_ready: bool = False) -> None:
        # Same request dispatch as http.server.BaseHTTPRequestHandler in
        # CPython 3.14, plus the idle-timeout restore below.
        self._keepalive_ok = False
        self._force_close = False
        self._body_fully_consumed = False
        try:
            if not line_ready and not self._consume_request_line():
                return
            # The next request has arrived: this socket is not idle any more.
            self._release_idle_keepalive_slot()
            try:
                self.connection.settimeout(self.timeout)
            except OSError:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            # A defect means the parser dropped every later field. That
            # partial view is not a keep-alive decision, and it is made
            # before body consumption or Connection tokens are considered.
            if self._header_parse_incomplete():
                self._force_close = True
            self._note_body_if_absent()
            # Only a follow-up on a kept-alive socket is refused once stop has
            # begun (F7). The first request of a connection is dispatched as
            # before keep-alive existed: its handler sees _stopping itself, and
            # an /await for a discarded id still gets its stored result.
            if line_ready and self._server_stopping():
                self._refuse_during_stop()
                return
            mname = "do_" + self.command
            if not hasattr(self, mname):
                self.send_error(
                    HTTPStatus.NOT_IMPLEMENTED,
                    "Unsupported method (%r)" % self.command,
                )
                return
            method = getattr(self, mname)
            method()
            self.wfile.flush()
        except TimeoutError as exc:
            self.log_error("Request timed out: %r", exc)
            self.close_connection = True
            return

    def _consider_keepalive(self, path: str) -> None:
        """Arm keep-alive only for an authenticated client that asked for it.

        protocol_version stays HTTP/1.0, so a response that does not take
        this path is the same bytes as before. The game bridge never takes it.
        """
        self._keepalive_ok = False
        if self._header_parse_incomplete():
            self._force_close = True
            return
        try:
            bridged = path in GAME_BRIDGE_HTTP_PATHS
        except Exception:
            return
        if bridged:
            return
        # parse_request is what sets request_version. A handler built without
        # it (tests call do_POST directly) has nothing to decide from.
        if getattr(self, "request_version", "") != "HTTP/1.1":
            return
        # Every Connection instance. close on any of them wins, and a
        # blank value is not a request to stay open. Unreadable headers
        # do not arm keep-alive.
        try:
            tokens = self._connection_tokens(self.headers)
        except Exception:
            return
        if (
            tokens is not None
            and "keep-alive" in tokens
            and "close" not in tokens
        ):
            self._keepalive_ok = True

    def _server_stopping(self) -> bool:
        try:
            return bool(self.state._stopping)
        except Exception:
            return True

    def _refuse_during_stop(self) -> None:
        """Reject a not-yet-dispatched request and close. No lease, no keep-alive."""
        self._force_close = True
        self._body_fully_consumed = False
        self.close_connection = True
        try:
            self._json(503, {"error": "server_stopping"})
        except Exception:
            self.close_connection = True

    def _mark_idle_keepalive(self, idle: bool) -> None:
        try:
            if idle:
                self.server.register_idle_keepalive(self.connection)
            else:
                self.server.unregister_idle_keepalive(self.connection)
        except Exception:
            self.close_connection = True

    def _read_idle_request_line(self) -> bool:
        """Block for the next request line while stop() can wake this socket.

        Bytes already in rfile are taken with a non-blocking peek. Otherwise
        the wait is one select() on the connection and the wake socket.
        readline() still blocks, for up to KEEPALIVE_IDLE_S, once a request
        line has started to arrive. No poll loop.
        """
        self._mark_idle_keepalive(True)
        try:
            if self.close_connection or self._server_stopping():
                self.close_connection = True
                return False
            if not self._wait_until_idle_readable():
                self.close_connection = True
                return False
            return self._consume_request_line()
        finally:
            self._mark_idle_keepalive(False)

    def _reader_holds_bytes(self) -> bool:
        """True when rfile already has the next request byte.

        makefile() returns _io.BufferedReader. Its buffer is not visible
        from Python, and select() does not see bytes already read into it.
        peek(1) with timeout 0 returns those bytes without waiting. An
        empty buffer returns b'' at once instead of recv()ing for
        KEEPALIVE_IDLE_S. The idle timeout is restored either way.
        """
        try:
            self.connection.settimeout(0.0)
        except OSError:
            self.close_connection = True
            return False
        try:
            return bool(self.rfile.peek(1))
        except (OSError, ValueError):
            return False
        finally:
            try:
                self.connection.settimeout(KEEPALIVE_IDLE_S)
            except OSError:
                self.close_connection = True

    def _wait_until_idle_readable(self) -> bool:
        """True when the connection can yield a request line.

        One select for the idle budget when the buffer is empty. The wake
        byte is level-triggered, so a waiter that enters select after
        stop()'s write still returns at once. A missing wake socket means
        stop() already closed it. A readable wake socket or _stopping
        skips readline.
        """
        if self._reader_holds_bytes():
            return not self.close_connection
        if self.close_connection or self._server_stopping():
            return False
        deadline = time.monotonic() + KEEPALIVE_IDLE_S
        wake = getattr(self.server, "_keepalive_wake_reader", None)
        # Closed by server_close: the attribute stays, the value is None.
        # select() on the connection alone would sit for KEEPALIVE_IDLE_S.
        if wake is None and hasattr(self.server, "_keepalive_wake_reader"):
            return False
        watches: list[socket.socket] = [self.connection]
        if isinstance(wake, socket.socket):
            watches.append(wake)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        try:
            readable, _, _ = select.select(watches, [], [], remaining)
        except (OSError, ValueError):
            return False
        if self._server_stopping() or (wake is not None and wake in readable):
            return False
        if self.connection not in readable:
            return False
        try:
            # A full idle budget for the rest of the line, as before select().
            # The idle wait does not eat into a request that arrives late
            # and in more than one segment.
            self.connection.settimeout(KEEPALIVE_IDLE_S)
        except OSError:
            return False
        return True

    def _consume_request_line(self) -> bool:
        try:
            self.raw_requestline = self.rfile.readline(65537)
        except (TimeoutError, OSError):
            self.close_connection = True
            return False
        if len(self.raw_requestline) > 65536:
            self.requestline = ""
            self.request_version = ""
            self.command = ""
            self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
            self.close_connection = True
            return False
        if not self.raw_requestline:
            self.close_connection = True
            return False
        return True

    def _unambiguous_body_length(self) -> int | None:
        """One declared body length, or None when the framing cannot be kept.

        None covers a present Transfer-Encoding (this server does not read
        chunked bodies; an empty or whitespace-only value is still the
        field), more than one Content-Length, and a length that is not a
        single non-negative integer. Two Content-Length fields close the
        connection even when the numbers match: RFC 9112 requires rejecting
        conflicting values, and identical repeats are still not one length
        (recipients disagree on which field wins). A stored Content-Length
        whose value is empty is present, not absent. 0 is an empty body.
        """
        try:
            headers = self.headers
            if self._transfer_encoding_present(headers):
                return None
            lengths = self._content_length_values(headers)
        except Exception:
            return None
        if lengths is None or len(lengths) > 1:
            return None
        if len(lengths) == 0:
            return 0
        try:
            length = int(str(lengths[0]).strip())
        except (TypeError, ValueError):
            return None
        if length < 0:
            return None
        return length

    def _header_parse_incomplete(self) -> bool:
        """True when header parsing recorded a defect or cannot be trusted.

        The email parser keeps fields before a broken line, records a
        defect, and omits the rest. That partial set must not decide
        framing or keep-alive. A mapping with no defects attribute was
        not parsed (tests call do_POST with a dict). Any failure to read
        the defect list is incomplete too. A bare CR pair
        (``X: a\\r\\rContent-Length: 2``) ends the header block for the email
        parser without any defect and leaves the later fields in the
        payload (F11): a non-empty payload is incomplete as well.
        """
        try:
            headers = self.headers
        except Exception:
            return True
        if headers is None:
            return True
        try:
            if not hasattr(headers, "defects"):
                return False
            defects = headers.defects
        except Exception:
            return True
        try:
            if len(defects) != 0:
                return True
            return bool(headers.get_payload())
        except Exception:
            return True

    def _connection_tokens(self, headers: object) -> set[str] | None:
        """Union of every Connection token. None if a value cannot be read.

        Tokens are comma-separated and compared without regard to case.
        A non-string value fails closed so the socket is not kept.
        """
        try:
            values = self._header_instances(headers, "Connection")
        except Exception:
            return None
        tokens: set[str] = set()
        for value in values:
            if not isinstance(value, str):
                return None
            for part in value.split(","):
                token = part.strip().lower()
                if token:
                    tokens.add(token)
        return tokens

    def _header_instances(self, headers: object, name: str) -> list[object]:
        """Every stored value of one field. Empty when the field is absent.

        A blank value is still an instance. Presence is the length of this
        list, not whether any value has text, and not the first value.
        """
        if hasattr(headers, "get_all"):
            values = headers.get_all(name)
            if values is None:
                return []
            return list(values)
        if name not in headers:
            return []
        return [headers.get(name)]

    def _transfer_encoding_present(self, headers: object) -> bool:
        return len(self._header_instances(headers, "Transfer-Encoding")) > 0

    def _content_length_values(self, headers: object) -> list[object] | None:
        return self._header_instances(headers, "Content-Length")

    def _note_body_if_absent(self) -> None:
        """An unambiguous length of 0 is already fully consumed.

        Any other length stays unconsumed until _read_json has read exactly
        that many bytes. Ambiguous framing stays unconsumed.
        """
        self._body_fully_consumed = False
        if self._unambiguous_body_length() == 0:
            self._body_fully_consumed = True

    @property
    def state(self) -> ServerState:
        return self.server.state  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        if not self._authorized(qs):
            return
        self._consider_keepalive(parsed.path)

        if parsed.path == "/poll":
            self._handle_poll(qs)
            return

        if parsed.path == "/await":
            self.state.touch_client()
            self._handle_await(qs)
            return

        if parsed.path == "/status":
            self.state.touch_client()
            self._handle_status()
            return

        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        if not self._authorized(qs):
            return
        self._consider_keepalive(parsed.path)

        if parsed.path == "/enqueue":
            self.state.touch_client()
            self._handle_enqueue()
            return

        if parsed.path == "/abandon":
            self.state.touch_client()
            self._handle_abandon()
            return

        if parsed.path == "/await":
            self.state.touch_client()
            self._handle_await_post(qs)
            return

        session_action = SESSION_ROUTES.get(parsed.path)
        if session_action is not None:
            self.state.touch_client()
            self._handle_session(session_action)
            return


        lifecycle_action = LIFECYCLE_ROUTES.get(parsed.path)
        if lifecycle_action is not None:
            self.state.touch_client()
            self._handle_lifecycle(lifecycle_action)
            return

        admin_action = ADMIN_ROUTES.get(parsed.path)
        if admin_action is not None:
            self.state.touch_client()
            self._handle_admin(admin_action)
            return

        if parsed.path == CLIENT_DUMPS_ROUTE:
            self.state.touch_client()
            self._handle_client_dumps()
            return

        if parsed.path == HTTP_CAPTURE_ROUTE:
            self.state.touch_client()
            self._handle_http_capture()
            return

        if parsed.path == "/result":
            self._handle_result(qs)
            return

        if parsed.path == "/set_poll_delay":
            self._handle_set_poll_delay()
            return

        self._json(404, {"error": "not_found"})

    def _authorized(self, qs: dict[str, list[str]]) -> bool:
        supplied = qs.get("key", [""])[0]
        if not hmac.compare_digest(supplied, self.state.key):
            # The rejection always closes. The body is read and thrown away
            # first, never parsed: a body still arriving after the close
            # makes Windows reset the socket, and the client loses the 401
            # that daemon_credential needs to refresh its key.
            self._force_close = True
            self._discard_body_before_reject()
            self._json(401, {"error": "unauthorized"})
            return False
        if (
            self.headers.get(daemon_credential.RETRY_HEADER_NAME)
            == daemon_credential.RETRY_HEADER_VALUE
        ):
            self.state.record_credential_recovery()
        return True

    def _discard_body_before_reject(self) -> None:
        """Read and drop the declared body of a request about to be refused.

        Only a body this server would accept is read: one unambiguous length
        of at most MAX_BODY_BYTES from a complete header block. Anything
        else is left unread, as the 413 path does. The whole read shares
        one deadline, the connection's own ``timeout``, so a client that
        trickles bytes cannot hold the worker past it. A timeout or a
        socket error ends the read; the caller still answers and closes.
        """
        if self._header_parse_incomplete():
            return
        length = self._unambiguous_body_length()
        if length is None or length == 0 or length > MAX_BODY_BYTES:
            return
        deadline = time.monotonic() + self.timeout
        remaining = length
        try:
            while remaining > 0:
                left_s = deadline - time.monotonic()
                if left_s <= 0:
                    return
                self.connection.settimeout(left_s)
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    return
                remaining -= len(chunk)
        except OSError:
            return
        finally:
            try:
                self.connection.settimeout(self.timeout)
            except OSError:
                pass

    def _read_json(self) -> dict | None:
        text = self._read_json_text()
        if text is None:
            return None
        return self._json_object(text)

    def _read_reply_json(self) -> game_json.ReplyRead | None:
        """POST /result reads with game_json after the same framing as _read_json."""
        text = self._read_json_text()
        if text is None:
            return None
        return game_json.read_reply(text)

    def _json_object(self, text: str) -> dict | None:
        try:
            body = json.loads(text or "{}")
        except json.JSONDecodeError:
            self._reject_unread_body(400, "bad_json")
            return None

        if not isinstance(body, dict):
            self._reject_unread_body(400, "bad_json_type")
            return None

        return body

    def _read_json_text(self) -> str | None:
        """The body as UTF-8 text, or None after answering a framing fault."""
        if self._header_parse_incomplete():
            # handle_one_request already forced the close. A defective
            # header block keeps the 626aad2 reading and its answers
            # (first Content-Length, 413 before 400), never the keep-alive
            # framing rules (F12).
            return self._read_json_legacy_text()
        length = self._unambiguous_body_length()
        if length is None:
            # Do not read a default of 0. That marked chunked and
            # contradictory Content-Length bodies as consumed.
            self._reject_unread_body(400, "bad_content_length")
            return None
        if length > MAX_BODY_BYTES:
            # The body is not read. That is safe only because this response
            # closes the connection, including when the client sent HTTP/1.1
            # and Connection: keep-alive. A client still sending >1 MiB may
            # see RST instead of the 413 body.
            self._reject_unread_body(413, "body_too_large")
            return None

        raw = self.rfile.read(length)
        if len(raw) != length:
            self._reject_unread_body(400, "bad_body_length")
            return None
        # Consumed only after the one declared length was read in full.
        # Invalid JSON still closes via _force_close.
        if self._unambiguous_body_length() == length:
            self._body_fully_consumed = True

        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            self._reject_unread_body(400, "bad_json")
            return None

    def _read_json_legacy_text(self) -> str | None:
        """The 626aad2 body read up to its text; every reply closes."""
        self._force_close = True
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._reject_unread_body(400, "bad_content_length")
            return None
        if length < 0:
            self._reject_unread_body(400, "bad_content_length")
            return None
        if length > MAX_BODY_BYTES:
            self._reject_unread_body(413, "body_too_large")
            return None

        raw = self.rfile.read(length)
        if len(raw) != length:
            self._reject_unread_body(400, "bad_body_length")
            return None

        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            self._reject_unread_body(400, "bad_json")
            return None

    def _reject_unread_body(self, code: int, error: str) -> None:
        """Close. The body is missing, short, or not the JSON object we asked for."""
        self._force_close = True
        self._json(code, {"error": error})

    def _json(self, code: int, body: dict) -> None:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        # One decision for every JSON reply. A header-parse defect closes
        # before any other persistence check. Keep-alive then needs the
        # flag, no forced close, and a single unambiguous length. Early
        # 403/404, a present Transfer-Encoding (even blank) and a repeated
        # Content-Length close.
        if self._header_parse_incomplete():
            self._force_close = True
        try:
            framing_ok = self._unambiguous_body_length() is not None
        except Exception:
            framing_ok = False
        persist = (
            getattr(self, "_keepalive_ok", False)
            and not getattr(self, "_force_close", True)
            and getattr(self, "_body_fully_consumed", False)
            and framing_ok
        )
        if persist and not self._claim_idle_keepalive_slot():
            persist = False
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if persist:
            self.send_header("Connection", "keep-alive")
        else:
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def _claim_idle_keepalive_slot(self) -> bool:
        """Non-blocking. No slot, or no quota on this server, means close."""
        if self._idle_slot_held:
            return True
        try:
            acquired = self.server._idle_keepalive_slots.acquire(blocking=False)
        except Exception:
            return False
        if not acquired:
            return False
        self._idle_slot_held = True
        return True

    def _release_idle_keepalive_slot(self) -> None:
        if not self._idle_slot_held:
            return
        self._idle_slot_held = False
        try:
            self.server._idle_keepalive_slots.release()
        except Exception:
            return

    def _log(self, message: str) -> None:
        sink = getattr(self.server, "log_sink", _default_log_sink)  # type: ignore[attr-defined]
        sink(message)

    def _audit_profile_pending(self, messages: list[str]) -> None:
        writer = getattr(self.state, "audit_writer", None)
        write = getattr(writer, "write", None)
        if not callable(write):
            return
        for message in messages:
            try:
                write(_profile_restore_audit_event(message))
            except Exception:
                pass

    def _log_human_input_block_failed(self) -> None:
        # After the answer: at most one diagnostic thread waits on the sink.
        sink = getattr(self.server, "log_sink", _default_log_sink)  # type: ignore[attr-defined]
        slot = getattr(self.server, "_human_input_diagnostic", None)
        if slot is None:
            return
        if not slot.acquire(blocking=False):
            return

        def emit() -> None:
            try:
                sink("human_input_block failed")
            except Exception:
                pass
            finally:
                slot.release()

        worker = threading.Thread(
            target=emit, name="mcp-human-input-diagnostic", daemon=True
        )
        try:
            worker.start()
        except Exception:
            slot.release()

    def _human_input_payload(
        self, session_id: object, lease_id: object
    ) -> tuple[dict[str, object] | None, bool]:
        """inbox 6310: (the block or None, whether building it failed).

        Report only: a failure never changes the verb or heartbeat.
        """
        lifecycle = self.state.lifecycle
        if lifecycle is None or not hasattr(lifecycle, "human_input_block"):
            return None, False
        try:
            return lifecycle.human_input_block(session_id, lease_id), False
        except Exception:
            return {"signal": "unavailable", "runs": []}, True

    def _holder_human_input(
        self,
        client: ClientIdentity,
        lease_token: object,
        owner_lease_id: str,
    ) -> tuple[dict[str, object] | None, bool]:
        """inbox 6310: the block for a caller that holds the command's lease.

        The caller's token must still be the live, unexpired token of the
        lease that enqueued the command, for this caller's identity. The
        check does not renew the lease and does not wait for the coordinator
        lock: one that another thread holds gives no block.
        """
        if not isinstance(lease_token, str) or not lease_token:
            return None, False
        coordination = self.state.coordination
        if coordination is None:
            return None, False
        try:
            lease_id = coordination.active_lease_id(
                client, lease_token, blocking=False
            )
        except Exception:
            return None, False
        if lease_id != owner_lease_id:
            return None, False
        return self._human_input_payload(client.session_id, lease_id)

    def _clear_request_renewed_lease(self) -> None:
        """Drop a lease id left on this thread by an earlier request.

        ThreadingHTTPServer may reuse a worker. Reading the slot without
        clearing it first would stamp that request's lease onto this body.
        """
        coordination = getattr(self.state, "coordination", None)
        if coordination is None:
            return
        clear = getattr(type(coordination), "clear_renewed_lease", None)
        if clear is None:
            return
        clear(coordination)

    def _renewed_lease_field(self) -> str | None:
        """Lease authorize renewed on this thread, or None if it did not.

        Looked up on the class so a Mock coordination cannot invent the method.
        """
        coordination = getattr(self.state, "coordination", None)
        if coordination is None:
            return None
        reader = getattr(type(coordination), "renewed_lease_id", None)
        if reader is None:
            return None
        value = reader(coordination)
        if isinstance(value, str) and value:
            return value
        return None

    def _with_renewed_lease(self, body: dict) -> dict:
        renewed = self._renewed_lease_field()
        if renewed is None:
            return body
        copied = dict(body)
        copied["lease_id"] = renewed
        return copied

    def _handle_enqueue(self) -> None:
        self._clear_request_renewed_lease()
        body = self._read_json()
        if body is None:
            return

        cmd = body.get("cmd")
        args = body.get("args", {})
        peer = body.get("peer")
        if "expected_fence" in body:
            expected_fence: object = body.get("expected_fence")
        else:
            expected_fence = _FENCE_OMITTED
        status, payload = self.state.enqueue_command(
            cmd,
            args,
            peer,
            identity_payload=body.get("identity"),
            lease_token=body.get("lease_token"),
            operation_timeout_s=body.get("operation_timeout_s", 0.0),
            expected_fence=expected_fence,
        )
        payload = self._persist_coordination(payload)
        if status != 200:
            self._json(status, self._with_renewed_lease(payload))
            return

        self._log(f"ENQUEUE id={payload['id']} peer={payload['peer']} cmd={payload['cmd']}")
        response = {
            "id": payload["id"],
            "daemon_generation": payload.get("daemon_generation"),
        }
        if isinstance(payload.get("hold_id"), str) and payload.get("hold_id"):
            response["hold_id"] = payload["hold_id"]
        if "cleanup_degraded" in payload:
            response["cleanup_degraded"] = payload["cleanup_degraded"]
        self._json(200, self._with_renewed_lease(response))

    def _handle_abandon(self) -> None:
        body = self._read_json()
        if body is None:
            return
        if not isinstance(body, dict):
            self._json(400, {"error": "bad_abandon"})
            return
        allowed = {"identity", "generation", "id", "reason", "lease_token"}
        if set(body) - allowed or not {"identity", "generation", "id", "reason"} <= set(
            body
        ):
            self._json(400, {"error": "bad_abandon"})
            return
        status, payload = self.state.request_abandon(
            identity_payload=body.get("identity"),
            generation=body.get("generation"),
            command_id=body.get("id"),
            reason=body.get("reason"),
            lease_token=body.get("lease_token"),
            lease_token_supplied="lease_token" in body,
        )
        self._json(status, payload)

    def _adopt_on_grant(self, client: ClientIdentity, payload: dict) -> dict:
        """P-J2: a granted box lease adopts the unique ownerless RUNNING_IDLE run.

        Fail-open for the lease: the caller already holds it. Declared on the
        grant payload. Skipped when this daemon has no real ProcessLifecycle
        (HTTP session fixtures that only wire a coordinator). Never raises:
        the grant response must arrive whole.
        """

        # B4: adopting a run is a lifecycle delegation that bypasses
        # /lifecycle/*; under the live profile it never happens.
        if getattr(self.state, "live_profile", False):
            return payload
        if payload.get("status") != "active":
            return payload
        token = payload.get("lease_token")
        if not isinstance(token, str) or not token:
            return payload
        lifecycle = self.state.lifecycle
        if lifecycle is None or not hasattr(lifecycle, "adopt_run"):
            return payload
        if not hasattr(lifecycle, "manifest"):
            return payload
        manifest = lifecycle.manifest
        if manifest is None or not hasattr(manifest, "list_runs"):
            return payload
        run_id: object = None
        result: object = None

        def _copy_cleanup(
            adopted: dict[str, object], source: object
        ) -> dict[str, object]:
            if not isinstance(source, dict):
                return adopted
            raw = source.get("cleanup_degraded")
            if isinstance(raw, (list, tuple)) and raw:
                values = list(
                    dict.fromkeys(
                        item for item in raw if isinstance(item, str) and item
                    )
                )
                if values:
                    adopted["cleanup_degraded"] = values
            return adopted

        try:
            unreadable = False
            idle: list[object] = []
            try:
                from dayz_mcp.process_lifecycle import RUN_STATES

                rows = list(manifest.list_runs())
                for run in rows:
                    # The RunRecord contract bounds state to RUN_STATES and
                    # owner_session_id to str | None; a row outside it is
                    # unreadable durable state, never a silent null.
                    if not (
                        hasattr(run, "state")
                        and hasattr(run, "owner_session_id")
                        and hasattr(run, "run_id")
                        and isinstance(run.state, str)
                        and isinstance(run.run_id, str)
                        and run.state in RUN_STATES
                        and (
                            run.owner_session_id is None
                            or isinstance(run.owner_session_id, str)
                        )
                    ):
                        unreadable = True
                        break
                    # fb-20260918-140351-632e: session_status treats a falsy
                    # owner as ownerless; grant must use the same rule or
                    # adopted_run stays null on the unique orphan idle/unreconciled
                    # run. UNRECONCILED is already in lifecycle _ADOPTABLE_STATES.
                    if (
                        run.state in {"RUNNING_IDLE", "UNRECONCILED"}
                        and not run.owner_session_id
                    ):
                        idle.append(run)
            except Exception:
                unreadable = True
            if unreadable:
                payload["adopted_run"] = {
                    "ok": False,
                    "run_id": None,
                    "error": _DURABLE_UNREADABLE,
                }
                return payload
            if not idle:
                payload["adopted_run"] = None
                return payload
            if len(idle) > 1:
                payload["adopted_run"] = {
                    "ok": False,
                    "run_id": None,
                    "error": "multiple_idle_runs",
                }
                return payload
            run_id = idle[0].run_id
            result = lifecycle.adopt_run(client, token, run_id)
            if not isinstance(result, dict):
                payload["adopted_run"] = _copy_cleanup(
                    {
                        "ok": False,
                        "run_id": run_id,
                        "error": "adopt_failed",
                    },
                    result,
                )
                return payload
            if result.get("ok") is True:
                adopted: dict[str, object] = {
                    "ok": True,
                    "run_id": result.get("run_id", run_id),
                    "state": result.get("state"),
                    "dispatchable": result.get("dispatchable"),
                }
                if "hint" in result:
                    adopted["hint"] = result["hint"]
                payload["adopted_run"] = _copy_cleanup(adopted, result)
                return payload
            error = result.get("error")
            adopted = {
                "ok": False,
                "run_id": result.get("run_id") if result.get("run_id") is not None else run_id,
                "error": error if isinstance(error, str) and error else "adopt_failed",
            }
            for key in ("hint", "use_state", "use_reason", "retry_after_s"):
                if key in result:
                    adopted[key] = result[key]
            payload["adopted_run"] = _copy_cleanup(adopted, result)
            return payload
        except Exception:
            payload["adopted_run"] = _copy_cleanup(
                {
                    "ok": False,
                    "run_id": run_id,
                    "error": "adopt_failed",
                },
                result,
            )
            return payload

    def _handle_session(self, action: str) -> None:
        body = self._read_json()
        if body is None:
            return
        coordination = self.state.coordination
        if coordination is None:
            self._json(404, {"error": "not_found"})
            return
        try:
            client = ClientIdentity.from_payload(body.get("identity"))
        except ValueError:
            self._json(400, {"error": "invalid_identity"})
            return

        if action == "acquire":
            purpose = body.get("purpose")
            if not isinstance(purpose, str) or not purpose.strip():
                self._json(400, {"error": "bad_purpose"})
                return
            operation_id = body.get("operation_id")
            if operation_id is not None and not isinstance(operation_id, str):
                self._json(400, {"error": "bad_operation_id"})
                return
            status, payload = coordination.acquire(
                client,
                purpose.strip(),
                operation_id,
                priority=body.get("priority", "normal"),
                priority_reason=body.get("priority_reason"),
            )
        elif action == "enqueue":
            purpose = body.get("purpose")
            if not isinstance(purpose, str) or not purpose.strip():
                self._json(400, {"error": "bad_purpose"})
                return
            status, payload = coordination.enqueue(
                client,
                purpose.strip(),
                body.get("operation_id"),
                priority=body.get("priority", "normal"),
                priority_reason=body.get("priority_reason"),
            )
        elif action == "wait":
            timeout_s = body.get("timeout_s", 30.0)
            if (
                not _is_real_number(timeout_s)
                or float(timeout_s) < 0.0
                or float(timeout_s) > 30.0
            ):
                self._json(400, {"error": "bad_wait_timeout"})
                return
            ticket = body.get("ticket")
            if not isinstance(ticket, str) or not ticket:
                self._json(403, {"error": "ticket_invalid"})
                return
            status, payload = coordination.wait(client, ticket, float(timeout_s))
        elif action == "cancel":
            status, payload = coordination.cancel(client, body.get("ticket"))
        elif action == "cancel-operation":
            status, payload = coordination.cancel_operation(
                client, body.get("operation_id")
            )
        elif action == "heartbeat":
            status, payload = coordination.heartbeat(client, body.get("lease_token"))
        elif action == "release":
            release_token = body.get("lease_token")
            status, payload = coordination.release(client, release_token)
        else:
            status = 200
            payload = coordination.status(client)
            payload["daemon_generation"] = self.state.daemon_generation
            payload["pending_commands"] = self.state.pending_for_owner(
                client.session_id
            )
            if payload.get("audit_fault") is not None:
                # b01b: tell the client whether this fault is one the daemon
                # repairs by itself, and when. Unknown reads fail closed.
                from dayz_mcp import coordination_auto_repair

                try:
                    payload["audit_fault_auto_repair"] = (
                        coordination_auto_repair.auto_repair_verdict(
                            self.state, fresh=True
                        )
                    )
                except Exception:
                    payload["audit_fault_auto_repair"] = {
                        "eligible": False,
                        "reason": "verdict_failed",
                        "in_s": None,
                        "fault_id": None,
                    }
            wait_flag = body.get("box_wait") is True
            done_flag = body.get("box_wait_done") is True
            claim_flag = body.get("box_wait_claim") is True
            if claim_flag:
                from dayz_mcp.process_lifecycle import retail_probe_verdict

                reason, _processes = retail_probe_verdict(
                    getattr(self.state, "retail_probe", None)
                )
                if reason == "retail_present":
                    # The retail opened after the free read: keep the ticket
                    # in the queue and answer as the same touch without a claim.
                    claim_flag = False
            ticket = body.get("box_ticket")
            start_ticket = body.get("box_start_ticket")
            if isinstance(start_ticket, str) and start_ticket:
                lease_id = body.get("box_start_lease_id")
                coordination.bind_next_start_ticket(
                    client, start_ticket, operation_id=lease_id
                )
            if wait_flag or done_flag or claim_flag or ticket:
                # The level is validated like every other queue entry: a
                # non-string (a list, a dict), a level this build does not know,
                # or a ``high`` without its reason is ``bad_args``, never a
                # silent normal turn.
                try:
                    box_priority, box_priority_reason = validate_ticket_priority(
                        body.get("box_priority", "normal"),
                        body.get("box_priority_reason"),
                        allow_missing=False,
                    )
                except ValueError:
                    self._json(400, {"error": "bad_args"})
                    return
                try:
                    payload.update(
                        coordination.box_wait_touch(
                            client,
                            ticket,
                            done=done_flag,
                            claim=claim_flag,
                            priority=box_priority,
                            priority_reason=box_priority_reason,
                        )
                    )
                except OSError:
                    payload.update(
                        {
                            "box_ticket": None,
                            "box_wait_error": "box_queue_unreadable",
                        }
                    )
            payload["box"] = _box_payload(self.state, client.session_id)
            box_hint = payload["box"].get("hint")
            if isinstance(box_hint, str) and box_hint and not payload.get("hint"):
                payload["hint"] = box_hint
            occupies = getattr(coordination, "box_queue_occupies", None)
            if payload["box"].pop("_shared_queue_view", False):
                occupies = None
            if callable(occupies):
                try:
                    if occupies(client.session_id):
                        payload["box"]["occupied"] = True
                except Exception:
                    payload["box"]["occupied"] = True
                    payload["box"]["reason"] = "box_queue_unreadable"
            external = getattr(coordination, "box_external_holder", None)
            if "foreign_holder" in payload["box"]:
                external = None
            if callable(external):
                try:
                    holder = external()
                except Exception:
                    holder = None
                if isinstance(holder, dict) and "foreign_holder" not in payload["box"]:
                    payload["box"]["foreign_holder"] = holder
            payload["retired_run_diagnostics"] = _retired_run_diagnostics_payload(
                self.state, client
            )
            if self.state._pending_profile_test_remains():
                payload.pop("retired_run_diagnostics", None)

        if action in {"acquire", "wait"} and status == 200:
            payload = self._adopt_on_grant(client, payload)

        payload = self._persist_coordination(payload)
        block_failed = False
        if action == "heartbeat" and status == 200:
            block, block_failed = self._human_input_payload(
                client.session_id, payload.get("lease_id")
            )
            if block is not None:
                payload["human_input"] = block
        self._log(
            "SESSION "
            f"event={action} status={status} "
            f"lease_id={payload.get('lease_id', '')} "
            f"ticket={payload.get('ticket', '')}"
        )
        self._json(status, payload)
        if block_failed:
            # After the answer: a sink that raises or blocks cannot lose it.
            self._log_human_input_block_failed()

    def _persist_coordination(self, payload: dict) -> dict:
        coordination = self.state.coordination
        store = self.state.coordination_store
        if coordination is None or store is None:
            return payload
        try:
            persisted_fn = getattr(store, "persisted_revision", None)
            if callable(persisted_fn):
                persisted = persisted_fn()
                if persisted is not None and coordination.durable_revision() <= persisted:
                    return payload
            snapshot = coordination.snapshot_payload()
            writer = getattr(store, "write_coordination")
            writer(snapshot)
            return payload
        except Exception:
            result = dict(payload)
            degraded = result.get("cleanup_degraded", [])
            if not isinstance(degraded, list):
                degraded = []
            result["cleanup_degraded"] = list(dict.fromkeys([*degraded, "snapshot_failed"]))
            return result

    def _handle_lifecycle(self, action: str) -> None:
        # B4: the dayz_test* tools reach the lifecycle through these routes,
        # never through enqueue_command, so the live profile refuses every
        # /lifecycle/* route here, before any delegation, admin or not.
        # Daemon-internal publications, owner cleanup and releases do not
        # pass through this handler and stay unfiltered.
        if getattr(self.state, "live_profile", False):
            self._json(403, {"error": LIVE_PROFILE_REFUSED})
            return
        self._clear_request_renewed_lease()
        body = self._read_json()
        if body is None:
            return
        lifecycle = self.state.lifecycle
        if lifecycle is None:
            self._json(404, {"error": "not_found"})
            return
        try:
            client = ClientIdentity.from_payload(body.get("identity"))
        except ValueError:
            self._json(400, {"error": "invalid_identity"})
            return
        token = body.get("lease_token")
        if token is not None and not isinstance(token, str):
            self._json(403, {"error": "lease_invalid"})
            return
        if action == "start":
            request = body.get("request")
            phase = None
            sealed = None
            envelope = isinstance(request, dict) and (
                "start_envelope_version" in request or "start_phase" in request
            )
            if envelope:
                phase, _spawn, _error = box_reserve.split_envelope(request)
            if envelope or _start_request_names_retail_server(request):
                accreditor = getattr(self.state, "peer_accreditor", None)
                sealed = box_reserve.require_sealed_peer(
                    accreditor, getattr(self, "connection", None)
                )
                if sealed is False:
                    self._json(403, {"error": "sealed_launcher_required"})
                    return
            # 296b r3: from here on this launch can write client dumps; a run
            # no pre-launch snapshot capped can no longer claim them.
            # 296b r4: the launch is recorded with the run it is for, so a
            # pending bind can tell its own starts from anyone else's.
            # A reserve and an observational retry do not record a launch.
            claimed = None
            spawn_body = None
            if isinstance(request, dict):
                nested = request.get("spawn_request")
                spawn_body = nested if isinstance(nested, dict) else request
                claimed = spawn_body.get("run_id") or spawn_body.get("new_run_id")
            observational = False
            if (
                phase == "commit"
                and isinstance(spawn_body, dict)
                and isinstance(claimed, str)
            ):
                existing = lifecycle.manifest.get(claimed)
                observational = (
                    existing is not None and existing.state == "RUNNING"
                )
            launch_ticket = None
            if phase != "reserve" and not observational:
                launch_ticket = self.state.client_dumps.note_launch(claimed)
            caller_token = box_reserve.publish_sealed_caller(
                sealed if isinstance(sealed, box_reserve.SealedCaller) else None
            )
            peer_token = box_reserve.publish_sealed_peer(sealed)
            try:
                result = lifecycle.start_run(client, token, request)
            finally:
                box_reserve.reset_sealed_peer(peer_token)
                box_reserve.reset_sealed_caller(caller_token)
            if isinstance(result, dict) and launch_ticket is not None:
                self.state.client_dumps.launch_started(
                    launch_ticket, result.get("run_id")
                )
        elif action == "ack":
            result = lifecycle.ack_run(
                client,
                token,
                body.get("run_id"),
                body.get("launch_operation_id"),
            )
        elif action == "stop":
            result = lifecycle.stop_run(client, token, body.get("run_id"))
        elif action == "close":
            if "roles" in body:
                result = lifecycle.close_run_roles(
                    client, token, body.get("run_id"), body.get("roles")
                )
            else:
                result = lifecycle.close_run(client, token, body.get("run_id"))
        elif action == "foreground":
            result = lifecycle.foreground_run(
                client, token, body.get("run_id"), body.get("hold_s")
            )
        elif action == "focus":
            result = lifecycle.set_launch_focus(client, body.get("mode"), token)
        elif action == "adopt":
            result = lifecycle.adopt_run(client, token, body.get("run_id"))
        elif action == "reap":
            result = lifecycle.reap_dead_run(client, token, body.get("run_id"))
        elif action == "unstick":
            # No lease: a stuck process blocks every session, and closing one
            # is how a person or an agent frees the box without a run of theirs.
            unstick = getattr(lifecycle, "unstick_stuck", None)
            if callable(unstick):
                result = unstick(body.get("pid"))
            else:
                result = {"status": "unsupported", "pid": body.get("pid"), "steps": [], "results": []}
        else:
            result = lifecycle.status(client)
            requested_run_id = body.get("run_id")
            if requested_run_id is not None:
                if not isinstance(requested_run_id, str) or not requested_run_id:
                    self._json(400, {"error": "invalid_run_id"})
                    return
                result = dict(result)
                result["runs"] = [
                    run
                    for run in result.get("runs", [])
                    if isinstance(run, dict) and run.get("run_id") == requested_run_id
                ]
        result = dict(result)
        status = int(result.pop("_http_status", 200))
        result = self._persist_coordination(result)
        # A start refused before admission must stay exactly {"error": ...}.
        # Stop, close and reap are the release the operator reads: a
        # PermissionError from the profile replace is part of that body.
        # adopt is not a release, but the worker treats its already-gone
        # errors as a finished stop and never calls stop. Those answers are
        # neutralized the same way while the restore is still pending.
        sealed_start = action == "start" and "error" in result and "run_id" not in result
        if not sealed_start:
            pending_fn = getattr(self.state, "_profile_pending_messages", None)
            pending = pending_fn() if callable(pending_fn) else []
            if pending:
                result["profile_restore_errors"] = pending
                remains = getattr(self.state, "_pending_profile_test_remains", None)
                flag_remains = callable(remains) and bool(remains())
                remembered = getattr(self.state, "_profile_failed_run_ids", None)
                if not flag_remains:
                    if isinstance(remembered, set):
                        remembered.clear()
                else:
                    run_id = result.get("run_id")
                    if not isinstance(run_id, str) or not run_id:
                        run_id = body.get("run_id")
                    neutralize = action in {"stop", "close", "reap"} or (
                        action == "adopt"
                        and _worker_reads_already_gone(result, run_id)
                    )
                    if neutralize:
                        _fail_release_for_profile(result)
                        if status < 400:
                            status = 500
                        if (
                            isinstance(remembered, set)
                            and isinstance(run_id, str)
                            and run_id
                        ):
                            remembered.add(run_id)
                        for message in pending:
                            self._log("PROFILE " + message)
                        self._audit_profile_pending(pending)
                if flag_remains and action == "status":
                    _mask_profile_failure_runs(
                        result, body.get("run_id"), remembered
                    )
        if sealed_start:
            # inbox 3997 (fb-20261001-000925-3997). A start refused before
            # admission created no run. Its only reader is the sealed
            # dayz_test_worker, which republishes active_run_exists only when
            # the body is exactly {"error": ...} (_pre_admission_rejection).
            # The renewed lease_id stamped here since #131 turned every such
            # refusal into worker_failed, plus a second start and a stop of a
            # run_id the store never knew. Nothing reads lease_id on this
            # route: the MCP carrier is refreshed by its heartbeats and by the
            # enqueue, close and reap replies, which keep the stamp.
            self._json(status, result)
            return
        self._json(status, self._with_renewed_lease(result))

    def _handle_client_dumps(self) -> None:
        body = self._read_json()
        if body is None:
            return
        try:
            ClientIdentity.from_payload(body.get("identity"))
        except ValueError:
            self._json(400, {"error": "invalid_identity"})
            return
        registry = self.state.client_dumps
        op = body.get("op")
        if op == "open":
            token = registry.open(body.get("baseline"))
            if token is None:
                self._json(400, {"error": "invalid_baseline"})
                return
            self._json(200, {"token": token})
        elif op == "bind":
            bound = registry.bind(body.get("token"), body.get("run_id"))
            self._json(200, {"bound": bound})
        elif op == "get":
            run_ids = body.get("run_ids")
            if not isinstance(run_ids, list) or len(run_ids) > MAX_CLIENT_DUMP_RUN_IDS:
                self._json(400, {"error": "invalid_run_ids"})
                return
            bindings, revision = registry.bindings_with_revision(run_ids)
            self._json(200, {"bindings": bindings, "revision": revision})
        else:
            self._json(400, {"error": "invalid_op"})

    def _handle_http_capture(self) -> None:
        body = self._read_json()
        if body is None:
            return
        try:
            ClientIdentity.from_payload(body.get("identity"))
        except ValueError:
            self._json(400, {"error": "invalid_identity"})
            return
        registry = self.state.http_capture
        op = body.get("op")
        if op == "start":
            if getattr(self.state, "live_profile", False):
                self._json(403, {"error": LIVE_PROFILE_REFUSED})
                return
            status, result = registry.start_from_payload(body)
            if status == 200:
                port = urlparse(str(result.get("base_url") or "")).port
                self._log(
                    f"HTTP_CAPTURE start id={result.get('capture_id')} "
                    f"port={port}"
                )
            self._json(status, result)
        elif op == "read":
            status, result = registry.read_from_payload(body)
            self._json(status, result)
        elif op == "stop":
            status, result = registry.stop_from_payload(body)
            if status == 200:
                self._log(
                    f"HTTP_CAPTURE stop id={body.get('capture_id')} "
                    f"accepted={result.get('accepted')} "
                    f"rejected={result.get('rejected')}"
                )
            self._json(status, result)
        else:
            self._json(400, {"error": "bad_args"})

    def _handle_renew_native_launcher(
        self, body: dict[str, object], reason: str
    ) -> None:
        """POST /admin/renew-native-launcher: rebuild and replace under a lock.

        Runs on this handler's thread. The daemon is a ThreadingHTTPServer and
        one renewal at a time is exactly what the registry lock enforces; a
        second request waits on that lock and finds the bundle already fresh.
        """
        if body.get("confirmation") != _RENEW_CONFIRMATION:
            self._json(403, {"error": "confirmation_required"})
            return
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            self._json(400, {"error": "invalid_dry_run"})
            return

        generation = getattr(self.state, "daemon_generation", None)

        def audit(event: dict[str, object]) -> None:
            record = dict(event)
            if isinstance(generation, str) and generation:
                record["daemon_generation"] = generation
            writer = getattr(self.state, "audit_writer", None)
            write = getattr(writer, "write", None)
            if not callable(write):
                return
            try:
                write(record)
            except Exception:
                # Best effort by contract: audit never decides a renewal.
                pass

        try:
            result = native_bundle_renewal.renew(
                reason=reason.strip(),
                dry_run=dry_run,
                session=lambda: _renewal_session_blocker(
                    self.state, body.get("identity")
                ),
                audit=audit,
            )
        except native_bundle_renewal.RenewalRefused as refused:
            reason = _renewal_wire_token(refused.reason, "renewal_refused")
            self._json(
                409,
                {
                    "status": "refused",
                    "reason": reason,
                    "drifted_count": len(refused.drifted),
                    # Basenames only: the body crosses the wire.
                    "drifted": [
                        str(item.get("rel")) for item in refused.drifted
                    ],
                    "next_step": _renewal_next_step(reason),
                },
            )
            return
        except native_bundle_renewal.RenewalIncomplete as incomplete:
            reason = _renewal_wire_token(incomplete.reason, "replace_incomplete")
            self._json(
                503,
                {
                    "status": "incomplete",
                    "reason": reason,
                    "phase": incomplete.phase,
                    "before": incomplete.before,
                    "after": incomplete.after,
                    "next_step": (
                        # phase=verify is the post-build rejection: the candidate
                        # was never registered, and renew-native after a rebuild
                        # answers already_fresh. The shared helper names the
                        # replace with the registry sha (1214 r10).
                        native_bundle_renewal._updater.verify_rejection_next_step(
                            incomplete.after or incomplete.before
                        )
                        if incomplete.phase == "verify"
                        else (
                            "The renewal did not commit: the previous bundle "
                            "was restored and the registry still names it. Fix "
                            "the cause, then rerun renew-native."
                            if getattr(incomplete, "restored", False)
                            else (
                                "The registry row already names the new bundle; "
                                "the replace failed after applying it. Inspect "
                                "the receipt chain and the audit log, then retry "
                                "renew-native or run doctor before replacing "
                                "anything."
                                if getattr(incomplete, "registry_applied", False)
                                else (
                                    # P0-A refused the replace because the
                                    # active tree is not the approved bundle:
                                    # registering it would approve an
                                    # unapproved build. The CLI and the daemon
                                    # share the wording of that branch.
                                    native_bundle_renewal._updater._renewal_incomplete_next_step(
                                        incomplete
                                    )
                                    if incomplete.reason
                                    == "launcher_manifest_sha_mismatch"
                                    else (
                                        "The bundle is new and the registry still "
                                        "names the old one. Rerun "
                                        "replace-dayz-test-v1 --expected-sha256 "
                                        f"{incomplete.after or incomplete.before} "
                                        "with the exclusive lock free (no live run)."
                                    )
                                )
                            )
                        )
                    ),
                },
            )
            return
        except Exception as error:
            # A lock timeout, an unreadable registry or anything else this
            # handler did not foresee: answer with a token, never drop the
            # connection. The local text stays in the daemon log.
            self._log(
                f"HTTP_ADMIN renew-native-launcher error "
                f"type={type(error).__name__}"
            )
            self._json(
                500,
                {
                    "status": "failed",
                    "reason": "renewal_failed",
                    "next_step": (
                        "Read the daemon log for the local detail, then retry "
                        "launcher_renew or the manual recipe in "
                        "tools/README-mcp.md step 9."
                    ),
                },
            )
            return
        self._json(200, result)

    def _handle_admin(self, action: str) -> None:
        # B4 round 2: /admin/reconcile and
        # /admin/lifecycle-recovery-repair are external HTTP entry points
        # into the lifecycle, so under the live profile they are refused
        # here, before any delegation, admin or not -- same as
        # /lifecycle/*. Daemon-internal cleanup paths that call
        # lifecycle.admin_reconcile or _repair_lifecycle_recovery_fault
        # directly do not pass through this handler and stay unfiltered.
        if action in {"reconcile", "lifecycle-recovery-repair"} and getattr(
            self.state, "live_profile", False
        ):
            self._json(403, {"error": LIVE_PROFILE_REFUSED})
            return
        body = self._read_json()
        if body is None:
            return
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            self._json(400, {"error": "invalid_reason"})
            return
        if action == "renew-native-launcher":
            self._handle_renew_native_launcher(body, reason)
            return
        if action == "audit-repair":
            fault_id = body.get("fault_id")
            if not isinstance(fault_id, str) or not fault_id:
                self._json(400, {"error": "invalid_fault_id"})
                return
            if body.get("confirmation") != f"REPAIR {fault_id}":
                self._json(403, {"error": "confirmation_required"})
                return
            status, result = _repair_coordination_audit_fault(
                self.state, fault_id
            )
            self._json(status, result)
            return
        if action == "lifecycle-recovery-repair":
            fault_id = body.get("fault_id")
            expected_head = body.get("expected_head_sha256")
            if (
                not isinstance(fault_id, str)
                or not fault_id
                or not isinstance(expected_head, str)
                or len(expected_head) != 64
                or len(reason.strip()) > 160
            ):
                self._json(400, {"error": "invalid_lifecycle_recovery_repair"})
                return
            if body.get("confirmation") != f"REPAIR LIFECYCLE {fault_id}":
                self._json(403, {"error": "confirmation_required"})
                return
            status, result = _repair_lifecycle_recovery_fault(
                self.state, fault_id, expected_head
            )
            self._json(status, result)
            return
        if action == "release":
            lease_id = body.get("lease_id")
            if body.get("confirmation") != f"FORCE {lease_id}":
                self._json(403, {"error": "confirmation_required"})
                return
            coordination = self.state.coordination
            if coordination is None:
                self._json(404, {"error": "not_found"})
                return
            status, result = coordination.admin_release(lease_id, reason)
            self._json(status, self._persist_coordination(result))
            return

        lifecycle = self.state.lifecycle
        if lifecycle is None:
            self._json(404, {"error": "not_found"})
            return
        run_id, pid = body.get("run_id"), body.get("pid")
        empty = body.get("empty", False)
        if not isinstance(empty, bool):
            self._json(400, {"error": "invalid_reconcile_request"})
            return
        expected_confirmation = (
            f"FORCE {run_id} EMPTY" if empty else f"FORCE {run_id} {pid}"
        )
        if body.get("confirmation") != expected_confirmation:
            self._json(403, {"error": "confirmation_required"})
            return
        if empty:
            result = dict(
                lifecycle.admin_reconcile(run_id, pid, reason, empty=True)
            )
        else:
            result = dict(lifecycle.admin_reconcile(run_id, pid, reason))
        status = int(result.pop("_http_status", 200))
        self._json(status, result)


    def _handle_await_post(self, qs: dict[str, list[str]]) -> None:
        """inbox 6310: GET /await plus who asks, so the holder gets human_input.

        The body is {"identity", "lease_token"}; the query is GET's.
        """
        body = self._read_json()
        if body is None:
            return
        try:
            client = ClientIdentity.from_payload(body.get("identity"))
        except (TypeError, ValueError):
            # TypeError: an unhashable platform, such as [] or {}.
            self._json(400, {"error": "invalid_identity"})
            return
        self._handle_await(qs, holder=(client, body.get("lease_token")))

    def _handle_await(
        self,
        qs: dict[str, list[str]],
        holder: tuple[ClientIdentity, object] | None = None,
    ) -> None:
        try:
            command_id = int(qs.get("id", [""])[0])
        except ValueError:
            self._json(400, {"error": "bad_id"})
            return

        # remove=1 consumes the result on delivery so client-mode proxies do not
        # leak one _results entry per command in the shared daemon. Default keeps
        # the non-destructive read for back-compat with the harness.
        remove = qs.get("remove", ["0"])[0] == "1"
        wait_s, wait_requested = _parse_await_wait_s(qs)
        # The slot covers the wait, not the request. No slot: the same immediate
        # pending body as a daemon that was not asked to wait, so the client
        # sleeps instead of hammering a saturated pool.
        held_slot = False
        if wait_requested and wait_s > 0.0:
            held_slot = self.state._await_long_poll_slots.acquire(blocking=False)
            if not held_slot:
                wait_s = 0.0
                wait_requested = False
        try:
            result, owner, exhausted = self.state.await_stored_result(
                command_id, remove, wait_s
            )
        finally:
            if held_slot:
                self.state._await_long_poll_slots.release()
        if holder is None:
            owner = None
        if result is None:
            body: dict[str, object] = {"status": "pending"}
            if wait_requested and exhausted:
                body[AWAIT_LONG_POLL_FIELD] = True
            self._json(200, body)
            return

        body: dict[str, object] = {"status": "done", "result": result}
        block_failed = False
        if holder is not None and owner is not None:
            block, block_failed = self._holder_human_input(
                holder[0], holder[1], owner[1]
            )
            if block is not None:
                body["human_input"] = block
        self._json(200, body)
        if block_failed:
            # After the answer, whose result remove=1 may have consumed.
            self._log_human_input_block_failed()

    def _handle_status(self) -> None:
        # Authenticated health/status read used by client bridge_status and by the
        # client/daemon discovery health-probe. With a status_provider wired (daemon)
        # it returns the rich version-aware status; bare loopback returns the raw
        # snapshot so the endpoint still answers for discovery.
        provider = getattr(self.server, "status_provider", None)  # type: ignore[attr-defined]
        if provider is None:
            payload = self.state.status_snapshot()
        else:
            payload = provider()
        payload = dict(payload)
        payload["credential_recovery"] = (
            self.state.credential_recovery_snapshot()
        )
        pending_fn = getattr(self.state, "_profile_pending_messages", None)
        pending = pending_fn() if callable(pending_fn) else []
        if pending:
            payload["profile_restore_errors"] = pending
        self._json(200, payload)

    def _handle_poll(self, qs: dict[str, list[str]]) -> None:
        peer = qs.get("peer", ["server"])[0] or "server"
        version = qs["ver"][0] if "ver" in qs else None
        inst_raw = qs.get("inst", [""])[0]
        instance = inst_raw if inst_raw else None
        caps_raw = qs.get("caps", [""])[0]
        cm_raw = qs.get("cm", [""])[0]
        ach_raw = qs.get("ach", [""])[0]
        xai_raw = qs.get("xai", [""])[0]
        load = _load_from_poll_query(qs)
        source_pid = self.state.resolve_poll_pid(
            instance, getattr(self, "connection", None)
        )
        wait_s = _parse_poll_wait_s(qs)
        status, payload = self.state.record_poll(
            peer,
            version,
            instance=instance,
            source_pid=source_pid,
            caps=caps_raw,
            ach=ach_raw,
            xai=xai_raw,
            cm=cm_raw,
            load=load,
            wait_s=wait_s,
        )
        if status != 200:
            self._json(status, payload)
            return

        delay_ms = int(payload.get("delay_ms", 0))
        commands = payload["commands"]
        bind = payload.get("bind", "-")
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

        inst8 = instance_prefix(instance) or "-"
        census = "cm" if cm_raw else "caps" if caps_raw else "none"
        self._log(
            f"HIT GET /poll peer={peer} inst8={inst8} bind={bind} "
            f"commands={len(commands)} delay_ms={delay_ms} "
            f"census={census} plen={len(getattr(self, 'path', '') or '')}"
        )
        self._json(200, {"commands": commands})

    def _handle_result(self, qs: dict[str, list[str]] | None = None) -> None:
        reply = self._read_reply_json()
        if reply is None:
            return

        inst_raw = ""
        retry = False
        if qs is not None:
            inst_raw = qs.get("inst", [""])[0]
            retry = qs.get("retry", [""])[0] == "1"
        instance = inst_raw if inst_raw else None

        refused = not reply.read
        if refused:
            if reply.command_id is None:
                self._reject_unread_body(400, "bad_json")
                return
            # The game answered; the reply ends its command at once, and
            # store_result publishes the release of an order that has one.
            body: dict = {
                "id": reply.command_id,
                "ok": 0,
                "error": "reply_not_json",
                "detail": reply.detail(),
            }
        else:
            if not isinstance(reply.body, dict):
                self._reject_unread_body(400, "bad_json_type")
                return
            body = reply.body
            if reply.non_finite_fields:
                body["non_finite_fields"] = list(reply.non_finite_fields)

        status, payload = self.state.store_result(
            body, instance=instance, retry=retry, unreadable=refused
        )
        if status == 200 or refused:
            if refused:
                line = (
                    f"RESULT id={reply.command_id} reply_not_json=1 "
                    f"non_finite={reply.non_finite_values} http={status}"
                )
            else:
                line = f"RESULT id={payload['id']} ok={payload.get('ok_value')}"
                if reply.non_finite_values:
                    line += f" non_finite={reply.non_finite_values}"
            if retry:
                line += " retry=1"
            if payload.get("duplicate"):
                line += " duplicate=1"
            if refused and payload.get("discarded"):
                line += " discarded=1"
            if refused and payload.get("release"):
                line += f" release={payload['release']}"
            self._log(line)
        if status != 200:
            self._json(status, payload)
            return

        response: dict[str, object] = {"ok": True}
        if payload.get("discarded"):
            response["discarded"] = True
        if payload.get("duplicate"):
            response["duplicate"] = True
        self._json(200, response)

    def _handle_set_poll_delay(self) -> None:
        body = self._read_json()
        if body is None:
            return

        try:
            delay_ms = int(body.get("ms"))
        except (TypeError, ValueError):
            self._json(400, {"error": "bad_ms"})
            return

        status, payload = self.state.set_poll_delay(delay_ms)
        if status != 200:
            self._json(status, payload)
            return

        self._log(f"SET_POLL_DELAY ms={delay_ms}")
        self._json(200, {"ok": True})


def _seed_restart_debt_from_lifecycle(
    coordinator: SessionCoordinator, lifecycle: object
) -> bool:
    """§2.12 (H4): seed daemon_restart debt for the live runs repair keeps.

    Called after the manifest is validated or restored and before the
    lifecycle fault is lifted. Nothing here reads process liveness.
    Returns False when the seed could not be made, so the caller can
    refuse to lift the fault (fail-closed) instead of granting clean.
    """

    manifest = getattr(lifecycle, "manifest", None)
    if manifest is None:
        return True
    from dayz_mcp.process_lifecycle import restart_debt_pairs

    try:
        pairs = restart_debt_pairs(manifest.list_runs())
        if pairs:
            coordinator.seed_restart_debt(pairs)
    except Exception:
        return False
    return True


def _repair_lifecycle_recovery_fault(
    state: ServerState, fault_id: str, expected_head_sha256: str
) -> tuple[int, dict[str, object]]:
    coordinator = state.coordination
    store = state.lifecycle_recovery_fault_store
    lifecycle = state.lifecycle
    if coordinator is None or store is None or lifecycle is None:
        return 404, {"error": "not_found"}
    try:
        active = store.load_active()
    except (OSError, RuntimeError, ValueError):
        return 409, {"error": "lifecycle_recovery_unreadable"}
    if not isinstance(active, dict):
        return 409, {"error": "lifecycle_recovery_fault_mismatch"}
    fault = active.get("fault")
    event = active.get("event")
    pointer = active.get("pointer")
    if (
        not isinstance(fault, dict)
        or not isinstance(event, dict)
        or not isinstance(pointer, dict)
        or fault.get("fault_id") != fault_id
        or pointer.get("head_event_sha256") != expected_head_sha256
    ):
        return 409, {"error": "lifecycle_recovery_cas_conflict"}
    if event.get("state") == "repaired":
        if not _seed_restart_debt_from_lifecycle(coordinator, lifecycle):
            return 409, {"error": "lifecycle_recovery_seed_failed"}
        coordinator.clear_lifecycle_recovery_fault(fault_id)
        return 200, {"repaired": True, "fault_id": fault_id}
    manifest_sha = fault.get("manifest_sha256")
    event_state = event.get("state")
    if event_state == "armed":
        try:
            repairing_head = store.transition(
                fault_id,
                expected_head_sha256,
                state="repairing",
                expected_manifest_sha256=manifest_sha,
            )
        except (OSError, RuntimeError, ValueError):
            return 409, {"error": "lifecycle_recovery_cas_conflict"}
    elif event_state == "repairing":
        # Resume from an in-progress repair. Same shape as
        # _repair_coordination_audit_fault, which continues from repairing
        # instead of demanding a fresh start. A failed re-arm leaves the
        # pointer here; refusing it made retry unrecoverable (409 on the
        # repairing head and 409 on the armed head).
        repairing_head = expected_head_sha256
    else:
        return 409, {"error": "lifecycle_recovery_cas_conflict"}
    try:
        if fault.get("scope") == "manifest":
            try:
                backup = store.read_manifest_backup(
                    fault.get("backup_receipt_sha256")
                )
            except (OSError, RuntimeError, ValueError):
                outcome = {
                    "terminal_safe": False,
                    "error": "receipt_missing",
                    "manifest_sha256": manifest_sha,
                }
            else:
                outcome = lifecycle.repair_manifest_recovery(backup)
        else:
            outcome = lifecycle.repair_recovery_fault(fault)
    except Exception:
        outcome = {"terminal_safe": False, "error": "cleanup_failed"}
    if not isinstance(outcome, dict) or outcome.get("terminal_safe") is not True:
        error = (
            str(outcome.get("error", "cleanup_failed"))
            if isinstance(outcome, dict)
            else "cleanup_failed"
        )
        error_code = (
            error
            if error
            in {
                "manifest_drift",
                "identity_ambiguous",
                "cleanup_failed",
                "receipt_missing",
            }
            else "cleanup_failed"
        )
        failure_manifest_sha = (
            outcome.get("manifest_sha256", manifest_sha)
            if isinstance(outcome, dict)
            else manifest_sha
        )
        try:
            store.transition(
                fault_id,
                repairing_head,
                state="armed",
                expected_manifest_sha256=failure_manifest_sha,
                error_code=error_code,
            )
        except Exception:
            pass
        return 409, {"error": error_code}
    current_manifest_sha = outcome.get("manifest_sha256", manifest_sha)
    try:
        receipt_sha = store.create_receipt(
            fault_id,
            {
                "manifest_sha256": current_manifest_sha,
                "all_relevant_runs_terminal": True,
            },
        )
        store.transition(
            fault_id,
            repairing_head,
            state="repaired",
            expected_manifest_sha256=current_manifest_sha,
            evidence_sha256=receipt_sha,
        )
    except (OSError, RuntimeError, ValueError):
        return 409, {"error": "lifecycle_recovery_cas_conflict"}
    if not _seed_restart_debt_from_lifecycle(coordinator, lifecycle):
        return 409, {"error": "lifecycle_recovery_seed_failed"}
    if not coordinator.complete_lifecycle_recovery_fault(fault_id):
        return 409, {"error": "lifecycle_recovery_cas_conflict"}
    return 200, {"repaired": True, "fault_id": fault_id}


_RENEWAL_NEXT_STEPS = {
    "already_fresh": "Nothing to renew: every sealed external matches. Retry dayz_test_run.",
    "no_signer_baseline": (
        "No signer baseline exists for this bundle yet. Run dayz_test_run once "
        "against the current installed bundle: a successful load records every "
        "external's signer, so the next Steam update can be renewed automatically."
    ),
    "signer_unknown": (
        "The drifted file has no baseline row (a bundle installed before this "
        "feature, or a file added to the closure). Use the manual recipe in "
        "tools/README-mcp.md step 9: build_native_launcher.py --offline "
        "--verify-reproducible, then replace-dayz-test-v1 --expected-sha256 <sha>."
    ),
    "signer_changed": (
        "The file is signed by someone else than when it was sealed. Treat it as "
        "a third-party change in the Steam tree: inspect the file, then rebuild "
        "and replace by hand if it is legitimate."
    ),
    "signature_appeared": "A previously unsigned file is now signed; inspect it and renew by hand.",
    "signature_missing": "A previously signed file is now unsigned; inspect it and renew by hand.",
    "file_volatile": "The file changed between two reads (Steam is writing). Retry once the update finished.",
    "external_not_regular": (
        "An external (or a directory above it) is a link, a junction or a "
        "hardlink: that is not the sealed closure. Restore the Tools tree and "
        "rebuild by hand."
    ),
    "signer_probe_failed": (
        "The signature of a drifted file could not be read (locked, corrupt or "
        "WinVerifyTrust failed). Close whatever holds it and retry; if it "
        "persists, rebuild and replace by hand."
    ),
    "source_changed": (
        "A module the launcher packages changed on disk (not just the four "
        "source pins): this is a deploy, rebuild and replace by hand."
    ),
    "source_pins_stale": "A sealed source module changed: this is a deploy, rebuild and replace by hand.",
    "builder_changed": "build_native_launcher.py changed: rebuild and replace by hand.",
    "dependency_lock_changed": "dependency-lock.json changed: rebuild and replace by hand.",
    "sources_changed": "src/app_main.py or src/launcher.cpp changed: rebuild and replace by hand.",
    "policy_changed": "The host launcher policy no longer seals this bundle's request policy: review launcher-policy.json and redeploy by hand.",
    "external_set_changed": "The sealed external set no longer matches the Tools tree (AddonBuilder directory moved?). Re-seal with the builder by hand.",
    "addon_builder_dir_invalid": "The sealed AddonBuilder directory cannot be resolved; fix DayZ Tools and rebuild by hand.",
    "cpython_cache_missing_or_drifted": "The embedded CPython cache is missing or drifted and renewal never downloads: restore the cache, then retry.",
    "toolchain_unavailable": "The MSVC/SDK toolchain in dependency-lock.json is missing: relock the toolchain on this machine, then retry.",
    "session_active": "A run is live: stop it (dayz_test_stop) and retry.",
    "lease_held_by_other_session": "Another session holds the lease: wait for it to release, then retry.",
    "bundle_in_use": "Another process holds the installed bundle: close it and retry.",
    "cooling_down": "A renewal attempt failed moments ago: wait two minutes and retry.",
    "build_failed": "The offline build failed; the previous bundle and registry are untouched. Check the builder output, then retry.",
    "build_timeout": "The build exceeded its time budget; the previous bundle and registry are untouched. Retry.",
    "manifest_unreadable": "The installed closure manifest cannot be read: restore the bundle from a known-good build.",
    "manifest_invalid": "The installed closure manifest is not one this loader accepts: restore the bundle from a known-good build.",
    "build_contract_invalid": "The installed build-contract.json is unreadable: restore the bundle from a known-good build.",
}
_RENEWAL_DEFAULT_NEXT_STEP = (
    "Renewal refused; nothing was built. Use the manual recipe in "
    "tools/README-mcp.md step 9."
)


def _renewal_wire_token(value: object, fallback: str) -> str:
    """A bare identifier for the HTTP body; anything else becomes ``fallback``.

    The bodies cross the wire, so a reason that could hold a host path (an
    ``OSError`` text, for instance) is never serialized as it is.
    """
    if isinstance(value, str) and value.isascii() and value.isidentifier():
        return value
    return fallback


def _renewal_next_step(reason: str) -> str:
    return _RENEWAL_NEXT_STEPS.get(reason, _RENEWAL_DEFAULT_NEXT_STEP)


def _renewal_session_blocker(
    state: ServerState, identity: object
) -> str | None:
    """``session_active``/``lease_held_by_other_session`` or None.

    A live run blocks unconditionally: the tool holds the shared registry lock
    for the whole run, and the replace needs the exclusive one. A lease with no
    run only blocks when it belongs to a different session -- the caller's own
    lease is what a dayz_test_run between acquire and launch looks like, and
    refusing it would make the retry inside that same call impossible.
    """
    session_id = None
    if isinstance(identity, dict):
        raw = identity.get("session_id")
        if isinstance(raw, str) and raw:
            session_id = raw[:12]
    lifecycle = getattr(state, "lifecycle", None)
    if lifecycle is not None:
        try:
            public = lifecycle.public_status()
        except Exception:
            return "session_active"
        runs = public.get("runs") if isinstance(public, dict) else None
        if runs:
            return "session_active"
    coordination = getattr(state, "coordination", None)
    if coordination is not None:
        try:
            snapshot = coordination.snapshot_payload()
        except Exception:
            return "lease_held_by_other_session"
        if not isinstance(snapshot, dict):
            return "lease_held_by_other_session"
        # Every slot a lease can sit in: during a provisional grant the active
        # slot is empty and the lease lives in "granting", and a releasing lease
        # is still the previous session's.
        for slot in ("active", "granting", "releasing"):
            lease = snapshot.get(slot)
            if not isinstance(lease, dict) or not lease.get("lease_id"):
                continue
            owner = lease.get("session")
            if not session_id or owner != session_id:
                return "lease_held_by_other_session"
        if snapshot.get("handoff_pending"):
            # The lease is mid-handoff and the snapshot cannot say whose: the
            # replace needs the registry to itself, so refuse.
            return "lease_held_by_other_session"
    return None


def _catch_up_coordination_snapshot(coordinator: object) -> None:
    """Persist the current (still faulted) state so revisions agree again.

    An unattended repair that aborts leaves the fault latched. If the reason
    was a foreign `_bump_revision_locked`, the durable snapshot lags and
    condition 6 would refuse forever; writing the unchanged state once makes
    the next tick eligible. Best effort, never raises.
    """

    catch_up = getattr(coordinator, "catch_up_snapshot", None)
    if not callable(catch_up):
        return
    try:
        catch_up()
    except Exception:
        return


def _previous_fault_evidence(marker: dict[str, object]) -> dict[str, object]:
    """The invariant part of the fault, for the automatic repair's audit row.

    Deliberately not the whole marker: a resumed repair loads it in another
    state (`fault` -> `repairing`), and `JsonlAuditWriter.write_once` fails
    closed when the same event id carries a different core. These fields do
    not change across attempts.

    P1-4: `failure` is NOT here. `recover_coordination_startup` rewrites it to
    `repair_failed` when the daemon died with a `repaired` marker, so a crashed
    repair would retry `:auto` with a different core and fail forever with
    `audit_event_id_conflict`. The reason and conditions of the attempt still
    identify who/why; the mutable failure does not belong in the core.
    """

    client = marker.get("client")
    return {
        "fault_id": marker.get("fault_id"),
        "operation": marker.get("operation"),
        "lease_id": marker.get("lease_id"),
        "ticket_id": marker.get("ticket_id"),
        "session": client.get("session") if isinstance(client, dict) else None,
        "armed_at_utc": marker.get("armed_at_utc"),
    }


def _repair_coordination_audit_fault(
    state: ServerState,
    fault_id: str,
    *,
    auto_check: Callable[[], dict[str, object]] | None = None,
    auto_evidence: dict[str, object] | None = None,
    rearm: Callable[[object, str, str], None] | None = None,
) -> tuple[int, dict[str, object]]:
    """P2-1: the automatic tick and the manual CLI share one serialization.

    Both paths drive the same marker transitions and the same finalize. Without
    this lock an automatic re-arm could undo a manual `state="repaired"` in the
    window between its persist and its clear.
    """

    lock = getattr(state, "_repair_lock", None)
    if lock is None:
        return _repair_coordination_audit_fault_locked(
            state,
            fault_id,
            auto_check=auto_check,
            auto_evidence=auto_evidence,
            rearm=rearm,
        )
    with lock:
        return _repair_coordination_audit_fault_locked(
            state,
            fault_id,
            auto_check=auto_check,
            auto_evidence=auto_evidence,
            rearm=rearm,
        )


def _repair_coordination_audit_fault_locked(
    state: ServerState,
    fault_id: str,
    *,
    auto_check: Callable[[], dict[str, object]] | None = None,
    auto_evidence: dict[str, object] | None = None,
    rearm: Callable[[object, str, str], None] | None = None,
) -> tuple[int, dict[str, object]]:
    """Repair a latched coordination audit fault.

    ``auto_check`` is set only by the daemon's unattended repair (b01b): it
    re-runs the whole condition verdict before the marker moves and again
    before the terminal CAS, so a lease, a run or a revision that appears in
    between aborts the attempt. Otherwise this is the manual `admin_cli`
    path, unchanged.
    """

    coordinator = state.coordination
    store = state.coordination_fault_store
    writer = state.audit_writer
    if coordinator is None or store is None or writer is None:
        return 404, {"error": "not_found"}
    public_fault = coordinator.snapshot_payload().get("audit_fault")
    if not isinstance(public_fault, dict) or public_fault.get("fault_id") != fault_id:
        return 409, {"error": "audit_fault_mismatch"}
    expected_revision = coordinator.expected_repair_snapshot_revision(fault_id)
    if expected_revision is None:
        return 409, {"error": "audit_fault_mismatch"}

    def auto_refusal() -> tuple[int, dict[str, object]] | None:
        """Re-run the unattended verdict, or None when there is no auto path."""

        if auto_check is None:
            return None
        try:
            verdict = auto_check()
        except Exception:
            verdict = {"eligible": False, "reason": "verdict_failed"}
        if verdict.get("eligible") is True:
            return None
        reason = verdict.get("reason")
        return 409, {
            "error": "auto_repair_refused",
            "reason": reason if isinstance(reason, str) and reason else "refused",
            "fault_id": fault_id,
        }

    refused = auto_refusal()
    if refused is not None:
        return refused
    try:
        marker, marker_sha = store.load_with_sha()
        if (
            not isinstance(marker, dict)
            or not isinstance(marker_sha, str)
            or marker.get("fault_id") != fault_id
        ):
            return 409, {"error": "audit_fault_unrepairable"}
        state_name = marker.get("state")
        if state_name == "fault":
            marker_sha = store.transition(
                fault_id,
                marker_sha,
                state="repairing",
                phase="repairing",
                repair_phase="compensation",
                expected_snapshot_revision=expected_revision,
            )
            marker, marker_sha = store.load_with_sha()
            state_name = marker.get("state")
        if state_name == "repairing":
            if marker.get("repair_phase") in {"none", "compensation"}:
                writer.write_once(
                    f"{fault_id}:compensation",
                    {
                        "event": (
                            "session_grant_revoked"
                            if marker.get("operation") == "grant"
                            else "session_release_reconciled"
                        ),
                        "reason": "admin_audit_repair",
                        "duration_s": 0.0,
                        "decision": "reconciled",
                        "fault_id": fault_id,
                        "lease_id": marker.get("lease_id"),
                        "ticket": marker.get("ticket_id"),
                        "operation": marker.get("operation"),
                        "client": marker.get("client"),
                    },
                )
                marker_sha = store.transition(
                    fault_id,
                    marker_sha,
                    state="repairing",
                    phase="repairing",
                    repair_phase="repair_event",
                    expected_snapshot_revision=expected_revision,
                )
                marker, marker_sha = store.load_with_sha()
            # b01b: the second pass, after the compensation audit and its CAS.
            # A run, a lease, a claim or a revision can appear between this
            # point and the terminal CAS; the finalize re-checks once more
            # under the coordination lock.
            refused = auto_refusal()
            if refused is not None:
                _catch_up_coordination_snapshot(coordinator)
                return refused
            if auto_evidence is not None:
                auto_row: dict[str, object] = {
                    "event": "coordination_audit_auto_repair",
                    "reason": "auto_audit_repair",
                    "duration_s": 0.0,
                    "decision": "eligible",
                    "fault_id": fault_id,
                    "actor": "auto",
                    "conditions": list(auto_evidence.get("conditions") or ()),
                    "previous_fault": _previous_fault_evidence(marker),
                }
                # P1-3: the `:auto` row of a grant keeps EXACTLY the field set
                # of 66b5647b (no top-level `operation`): `write_once` compares
                # the whole core, so a repair begun on that build would fail
                # every tick with `audit_event_id_conflict`. A release row may
                # carry its operation.
                if marker.get("operation") == "release":
                    auto_row["operation"] = "release"
                writer.write_once(f"{fault_id}:auto", auto_row)
            writer.write_once(
                f"{fault_id}:repaired",
                {
                    "event": "coordination_audit_repaired",
                    "reason": "admin_audit_repair",
                    "duration_s": 0.0,
                    "decision": "repaired",
                    "fault_id": fault_id,
                    "lease_id": marker.get("lease_id"),
                    "operation": marker.get("operation"),
                    "client": marker.get("client"),
                },
            )
            marker_sha = store.transition(
                fault_id,
                marker_sha,
                state="repaired",
                phase="repaired",
                repair_phase="repair_event",
                expected_snapshot_revision=expected_revision,
            )
            marker, marker_sha = store.load_with_sha()
            state_name = marker.get("state")
        if state_name == "repaired":
            current_expected = coordinator.expected_repair_snapshot_revision(fault_id)
            if current_expected is None:
                return 409, {"error": "audit_fault_mismatch"}
            if marker.get("expected_snapshot_revision") != current_expected:
                marker_sha = store.transition(
                    fault_id,
                    marker_sha,
                    state="repaired",
                    phase="repaired",
                    repair_phase="repair_event",
                    expected_snapshot_revision=current_expected,
                )
                marker, marker_sha = store.load_with_sha()
            precondition = None
            if auto_check is not None:

                def precondition() -> str | None:
                    # P1-1: re-run the whole verdict inside the coordination
                    # lock, immediately before mutating. It re-reads the box
                    # without the 1.5 s cache, the shared claim, the manifest
                    # rows, the pending commands and the coordinator-side
                    # conditions (lease, handoff, revision). Anything that
                    # appeared after the last out-of-lock pass aborts here,
                    # with the marker untouched.
                    try:
                        verdict = auto_check()
                    except Exception:
                        return "verdict_failed"
                    if verdict.get("eligible") is True:
                        return None
                    reason = verdict.get("reason")
                    return reason if isinstance(reason, str) and reason else "refused"

            if coordinator.finalize_audit_repair(
                marker, marker_sha, precondition=precondition
            ):
                return 200, {"repaired": True, "fault_id": fault_id}
            if auto_check is not None:
                # The terminal CAS happened but the snapshot was not written.
                # `fault` (not `repaired`) is the state the next tick resumes.
                if rearm is not None:
                    # P2-1: only our own attempt's SHA is re-armed.
                    rearm(store, fault_id, marker_sha)
                blocked = auto_refusal()
                # Now the durable snapshot catches up with the still-latched
                # fault, so the next tick is eligible again instead of stuck.
                _catch_up_coordination_snapshot(coordinator)
                if blocked is not None:
                    return blocked
            return 503, {
                "error": "audit_repair_cleanup_pending",
                "fault_id": fault_id,
            }
        return 409, {"error": "audit_fault_unrepairable"}
    except Exception:
        return 503, {"error": "audit_repair_failed", "fault_id": fault_id}


def read_key(path: str) -> str:
    """Read the daemon auth key through the pinned local-disk contract.

    Standalone daemon and embedded loopback both authenticate the
    loopback with this secret. The previous implementation was a raw
    unbounded text read of the configured path: no size cap, no disk-type
    check, and it followed reparse points. That is hardening of a
    privileged secret load, not a demonstrated exploit -- exploitability
    depends on who can replace the configured path. Reparse substitution
    was not reproduced here (creating a symlink needs a privilege this
    process did not have). Client credentials, doctor, and the
    admin/lifecycle CLIs already use the pinned reader.

    The signed reader collapses every failure to invalid_daemon_keyfile
    and is not edited here, so this wrapper cannot name the check that
    failed. It keeps that token so existing matchers still fire, and
    lists the contract a user can inspect (local regular file, size,
    encoding) without echoing key bytes. Odd files that used to pass
    (oversize, BOM, relative path, extra hard links) are rejected; they
    already fail every other reader in this tree.
    """
    try:
        return pinned_keyfile.read_pinned_keyfile(path)
    except ValueError as error:
        if str(error) != "invalid_daemon_keyfile":
            raise
        raise ValueError(
            "invalid_daemon_keyfile: must be a local regular disk file "
            "with one hard link and no reparse points, at most 4096 bytes, "
            "UTF-8 without BOM, and a single-line key of at most 1024 "
            "characters"
        ) from None


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    # HTTPServer defaults allow_reuse_address to 1. On Windows, SO_REUSEADDR lets a
    # second process LISTEN on an already-bound port, which defeats the exclusive
    # instance lock (two loopbacks would silently split bridge polls). Exclusive
    # bind makes the second bind fail with EADDRINUSE.
    # Linux differs: SO_REUSEADDR never admits a second listener there (that is
    # SO_REUSEPORT), it only lets a restarted daemon bind while the game's last
    # polls sit in TIME_WAIT. Without it the restart fails with EADDRINUSE for up
    # to a minute, so it is on outside Windows.
    allow_reuse_address = os.name != "nt"

    def __init__(self, *args, **kwargs):
        self._http_workers = threading.BoundedSemaphore(MAX_HTTP_WORKERS)
        self._idle_keepalive_slots = threading.BoundedSemaphore(MAX_IDLE_KEEPALIVES)
        self._human_input_diagnostic = threading.BoundedSemaphore(1)
        self._idle_keepalive_lock = threading.Lock()
        self._idle_keepalive_sockets: set[object] = set()
        self._keepalive_wake_reader: socket.socket | None = None
        self._keepalive_wake_writer: socket.socket | None = None
        super().__init__(*args, **kwargs)
        self._open_keepalive_wake()

    def _open_keepalive_wake(self) -> None:
        try:
            reader, writer = socket.socketpair()
        except OSError:
            # Bind already succeeded. Drop the listen socket before the
            # constructor exception abandons this server.
            super().server_close()
            raise
        self._keepalive_wake_reader = reader
        self._keepalive_wake_writer = writer

    def _close_keepalive_wake(self) -> None:
        for name in ("_keepalive_wake_reader", "_keepalive_wake_writer"):
            sock = getattr(self, name, None)
            setattr(self, name, None)
            if sock is None:
                continue
            try:
                sock.close()
            except OSError:
                pass

    def server_close(self) -> None:
        state = getattr(self, "state", None)
        http_capture = getattr(state, "http_capture", None)
        if http_capture is not None:
            try:
                http_capture.close()
            except Exception:
                pass
        try:
            super().server_close()
        finally:
            self._close_keepalive_wake()

    def register_idle_keepalive(self, connection: object) -> None:
        with self._idle_keepalive_lock:
            self._idle_keepalive_sockets.add(connection)

    def unregister_idle_keepalive(self, connection: object) -> None:
        with self._idle_keepalive_lock:
            self._idle_keepalive_sockets.discard(connection)

    def wake_idle_keepalives(self) -> None:
        """Unblock idle keep-alive reads so stop() does not leave them dispatched.

        The byte stays in the wake socket, so every idle select() returns,
        including one that starts after this write. shutdown() does not
        wake that select on its own; the byte does. shutdown() still runs
        so a recv already inside readline is nudged where the platform
        allows it.
        """
        writer = self._keepalive_wake_writer
        if writer is not None:
            try:
                writer.send(b"\x00")
            except OSError:
                pass
        with self._idle_keepalive_lock:
            sockets = list(self._idle_keepalive_sockets)
        for connection in sockets:
            try:
                connection.shutdown(socket.SHUT_RDWR)  # type: ignore[attr-defined]
            except Exception:
                pass

    def process_request(self, request, client_address):
        # Auth runs in the handler, after a worker exists. An idle TCP has
        # already cost a thread, so the ceiling is on spawn, not on /status.
        if not self._http_workers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._http_workers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._http_workers.release()


def _is_address_in_use(exc: OSError) -> bool:
    # Windows surfaces EADDRINUSE as errno/winerror 10048 (WSAEADDRINUSE).
    return exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048


def _bind_exclusive(port: int, log_sink: LogSink, reclaim_orphans: bool) -> "ExclusiveThreadingHTTPServer":
    try:
        return ExclusiveThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        # Only EADDRINUSE is a reclaim candidate; any other bind error propagates.
        if not reclaim_orphans or not _is_address_in_use(exc):
            raise
        original_argv = getattr(sys, "orig_argv", None)
        expected_argv = list(original_argv) if isinstance(original_argv, list) else None
        # full_image_path_of is the base interpreter the snapshot hashes. A venv's
        # sys.executable is Scripts\python.exe, a different path. Empty, relative,
        # or a failed lookup skips the reclaim; the original bind error stands.
        try:
            expected_executable = orphan_guard.full_image_path_of(os.getpid())
        except Exception:
            expected_executable = None
        if not isinstance(expected_executable, str) or not os.path.isabs(expected_executable):
            raise
        if not orphan_guard.try_reclaim_port(
            port,
            log=log_sink,
            expected_executable=expected_executable,
            expected_argv=expected_argv,
        ):
            raise
        # A confirmed-dead-parent dayz_mcp orphan was terminated and the port came
        # free; retry the exclusive bind exactly once. The exclusive lock stays intact: the bind is
        # still ExclusiveThreadingHTTPServer (exclusive bind on Windows, where
        # allow_reuse_address is False; it is True only off Windows).
        return ExclusiveThreadingHTTPServer(("127.0.0.1", port), Handler)


def create_http_server(
    port: int,
    state: ServerState,
    log_sink: LogSink | None = None,
    reclaim_orphans: bool = True,
    status_provider: Callable[[], dict] | None = None,
) -> ThreadingHTTPServer:
    sink = log_sink or _default_log_sink
    httpd = _bind_exclusive(port, sink, reclaim_orphans)
    if httpd.server_address[0] != "127.0.0.1":
        httpd.server_close()
        raise RuntimeError("refusing non-loopback bind")
    httpd.state = state  # type: ignore[attr-defined]
    httpd.log_sink = sink  # type: ignore[attr-defined]
    httpd.status_provider = status_provider  # type: ignore[attr-defined]
    return httpd


class LoopbackServer:
    def __init__(
        self,
        port: int,
        key: str,
        log_sink: LogSink | None = None,
        poll_interval: float = 0.1,
        enable_exec_enforce: bool = False,
        version_validator: VersionValidator | None = None,
        exec_allowlist: set[str] | None = None,
        exec_audit: ExecAudit | None = None,
        status_provider: Callable[[], dict] | None = None,
        reclaim_orphans: bool = True,
        live_profile: bool | None = None,
        live_admin_enabled: bool | None = None,
    ) -> None:
        self.port = port
        self.key = key
        self.log_sink = log_sink or _default_log_sink
        self.poll_interval = poll_interval
        self.status_provider = status_provider
        self.reclaim_orphans = reclaim_orphans
        env_live, env_admin = live_profile_from_env()
        resolved_live = env_live if live_profile is None else live_profile
        resolved_admin = (
            env_admin if live_admin_enabled is None else live_admin_enabled
        )
        self.state = ServerState(
            key,
            enable_exec_enforce=enable_exec_enforce,
            version_validator=version_validator,
            exec_allowlist=exec_allowlist,
            exec_audit=exec_audit,
            config_port=port,
            live_profile=resolved_live,
            live_admin_enabled=resolved_admin,
        )
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.httpd is not None:
            return
        self.state.resume_accepting()
        self.httpd = create_http_server(
            self.port,
            self.state,
            self.log_sink,
            reclaim_orphans=self.reclaim_orphans,
            status_provider=self.status_provider,
        )
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": self.poll_interval},
            daemon=True,
        )
        self.thread.start()
        host, port = self.httpd.server_address
        self.log_sink(f"LISTEN host={host} port={port}")

    def stop(self, timeout: float = 2.0) -> None:
        if self.httpd is None:
            return
        self.state.cancel_pending()
        try:
            self.httpd.wake_idle_keepalives()
        except Exception:
            pass
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=timeout)
        self.httpd = None
        self.thread = None
