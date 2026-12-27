# Loading the addon on the server only with `-serverMod=`

> The answers on this page follow this version's code and its tests. What was
> measured in the game, on 2026-11-11 with DayZDiag `1.30.164289`, is at the end.

## What it is for and how to ask for it

The addon PBO carries one bridge for each side of the game. `-serverMod=` loads
the PBO only into the server process, so a client that does not have the mod
installed can still join.

- With the tool: `dayz_test_run(project="…", mode="all", server_only_mods=["@DayZ_MCP"])`.
  What that list accepts, rejects and defaults to is in [docs/TOOLS.md](TOOLS.md).
  The rest of this page describes that run.
- By hand: `-serverMod=<addon path>` on the server's command line, client left
  alone. A hand-launched server is not bound to the daemon: it polls without
  an instance and its changes are refused with `legacy_unbound`. Launch it
  with `dayz_test_run` to drive it with the tools.
- For the whole set of tools the addon goes to both sides: the client needs
  its own copy, loaded with `-mod=` (see [docs/INSTALL.md](INSTALL.md)).

## What each side has

| Side | Bridge | What it does |
|---|---|---|
| Server only | mission `MissionServer`, class `MCPBridge` | Server commands: world state, players, spawns, fixtures, teleports. |
| Client only | mission `MissionGameplay`, class `MCPClientBridge` | Client commands: camera, UI and chat, input, the local player's view and movement. |

Both missions hook in with `modded class`. A process without the PBO has no
such class, so its bridge never starts.

## How to tell that this is what you have

The answers below assume the run above (`dayz_test_run`, `mode="all"`,
`server_only_mods=["@DayZ_MCP"]`): server bound and polling, client bound and
never polling (it has no mod).

- `bridge_status`: `server_peer` is polling (`version_state: "ok"`,
  `binding_state: "BOUND"`); `client_peer` is `BOUND` with
  `version_state: "never_polled_this_generation"` and no poll age;
  `ready.ready` is `false`, `ready.reason: "binding_not_ready"`.
- A run with no client binding (`mode="server"`): `ready.reason` is
  `client_not_polling`, the six reads answer `client_not_polling`,
  `player_look_at` answers `broker_infrastructure_missing`, and with the lease
  held any other client tool that reaches the daemon is refused at once with
  `legacy_unbound`.
- A hand-launched server (`-serverMod=` without `dayz_test_run`):
  `server_peer.binding_state` is `LEGACY_UNBOUND`; `ready.reason`, the server
  reads (`game_not_ready:reason=legacy_unbound`) and every change with the
  lease held answer `legacy_unbound` ("Do not mutate a hand-launched game").
  Nothing below applies, except that the client tools that check for
  themselves keep their own refusal: `player_look_at`, `object_delete`, and
  `action_use` with `hold=true` or a selector.
- Both bridges write with `Print`, so their lines land in the script log
  (`script_*.log`), not in the RPT. Server lines start with `[DayZ-MCP]`,
  client lines with `[MCP-CLIENT]`.
- Server side, server-only: `[DayZ-MCP] config loaded
  path=$profile:dayz_mcp.json url=… keylen=… instlen=… poll_hz=5`, then more
  `[DayZ-MCP]` lines. Client side, server-only: no `[MCP-CLIENT]` line.
- A client that loaded the addon but whose bridge did not start shows
  `[MCP-CLIENT] client init pending: <reason>` in its script log; a correct
  start prints `[MCP-CLIENT] client config loaded path=$profile:dayz_mcp.json
  url=… keylen=… instlen=… poll_hz=5` directly and no pending line.
- A missing line is a hint, not proof: another run's log, another profile, or
  a client that never reached `MissionGameplay` gives the same empty client
  log. Confirm it with the list of PBOs and mods the client really loaded.

## Which tools stop working

Each of these tools sends a client command:

- Camera and view: `camera_get`, `camera_path_play`, `camera_set`, `dev_free_camera_set`, `hud_set`, `player_look_at`, `player_view_set`, `restore_gameplay`
- UI and chat: `chat_read`, `gameplay_state`, `ui_click`, `ui_dialog`, `ui_focus`, `ui_menu_set`, `ui_reload_layout`, `ui_set_text`, `ui_tree`
- Input, actions and player: `action_cursor`, `action_use`, `actor_emote`, `anim_timeline`, `input_describe`, `input_trigger`, `player_move`, `player_respawn`, `player_trace`
- Vehicles and weapons: `engine_set`, `vehicle_control`, `vehicle_telemetry`, `vehicle_trace`, `weapon_aim`, `weapon_fire`, `weapon_raise`, `weapon_sights`
- Under another name: `object_delete`, `playbook_run`, `player_teleport`, `session_release`, `vehicle_enter`

Server tools that also need the addon on the client: `ai_group_spawn`,
`ai_group_order`, `actor_emote` with `object_id` (refused in this run),
`inventory_move` with the default `authority="client"` and
`player_set_stance`. Their rows are below.

## What each one answers

The rows below assume the run above (`dayz_test_run`, `mode="all"`, bound
server) and the lease, unless the row says otherwise.

| What you call | What comes back | What it means or what to do |
|---|---|---|
| `camera_get`, `chat_read`, `gameplay_state`, `input_describe`, `ui_tree`, `vehicle_telemetry` | At once: `ok: false`, `code: "not_ready"`, `reason: "binding_not_ready"`, `error: "game_not_ready:reason=binding_not_ready"`, `next_step: {"tool": "bridge_status", "args": {}}` | The client bridge is not polling. Nothing was sent. Read `bridge_status`. With no client binding at all it says `client_not_polling`; a hand-launched server says `legacy_unbound`. |
| Any client tool that changes something, with no lease, except `player_look_at` and the rows that say they are refused before the lease or ask for none | `lease_required: call session_acquire_wait(purpose=...); next_step=session_acquire_wait` | Take the lease first; with it the call moves on to the answer of its row. |
| `action_cursor` | `bridge_capability_missing` at once | A read, so no lease is asked; the bound client never announced the command. Nothing was sent. |
| `action_use` with `hold=true` | `hold_not_supported` at once | Refused before the lease; the bound client never announced `action_hold`. Nothing was sent. |
| `action_use` with `door_index`, `component_index`, `target="hands"` or `"self"` | `door_not_supported`, `component_not_supported` or `target_not_supported` at once | Refused before the lease; the bound client never announced that command. Nothing was sent. |
| `actor_emote` (no `object_id`), `camera_path_play`, `camera_set` with focus fields, `dev_free_camera_set`, `hud_set`, `input_trigger` with `kind="input"` (default `authority="client"`), `player_view_set`, `player_respawn` with `survivor_type`, `ui_menu_set` | `bridge_capability_missing` at once | The bound client never announced that command (`input_trigger` with `kind="input"` and `authority="client"` sends `input_override`; `authority="server"` sends the server verb `input_override_server`, which works without the client addon; `kind="key"` stays in the timeout row). Nothing was sent. |
| `player_look_at` | No lease: bare `lease_required`. With a lease: `bridge_capability_missing`. No client binding: `broker_infrastructure_missing`, checked before the lease. | It checks the client's announcement itself instead of reaching the daemon, so `--require-version` does not change this answer. Nothing was sent. |
| `camera_set`, `action_use` on the world, `anim_timeline`, `engine_set`, `input_trigger`, `player_move`, `player_respawn`, `player_trace`, `restore_gameplay`, `ui_click`, `ui_dialog`, `ui_focus`, `ui_reload_layout`, `ui_set_text`, `vehicle_control`, `vehicle_trace`, `weapon_aim`, `weapon_fire`, `weapon_raise`, `weapon_sights` | The call waits, then `timeout waiting for <command> id=<n>; client peer …` at its own `timeout_s`, or `stale_discarded` when about 30 s pass first. `ui_dialog` waits `timeout_s` + 10 s; `input_trigger(phase="hold")` and `player_move(phase="hold")` wait at least `hold_s` + 5 s. If the bound client process exits, the call is refused at once with `client_process_gone`. | The command sits in a queue that nobody collects. Nothing ran. Do not wait longer than the tool's timeout. |
| `object_delete` | At once: `ok: false`, `error: "vehicle_seat_unverified"`, `deleted: 0`, the target echoed and a `hint` | No lease is asked: it cannot query the client about a seated player, so it deletes nothing, with `object_id` or `scene_id`. |
| `player_teleport` | Moves the player on the server. `occupant_client_seated` if the player sits in a seat the server bridge cannot move: any transport that is not a car (a boat, a motorbike) or a car owned by the client | The client seat precheck is skipped, so a server-owned car is moved with its occupant; the server bridge still refuses the other seats. With no addon on the client nothing lets go of the deck, so a player standing on a vehicle with the engine running can fall under the terrain; walk off it or stop the engine first. |
| `playbook_run` | The playbook verdict. `ask_restart` and `lease_spawn_prepare_trace` fail at their first client step; `box_is_mine` and `run_really_started` stop at their `bridge_status` step with `peers_not_ready` | Only `place_safely`, which uses server tools only, runs to its own verdict. |
| `session_release` | The lease is released and the cleanup runs with the daemon; runs listed in `cleanup.runs_released` stay alive as ownerless. After delivered work, a lease-end round opens and `session_status` can list the client in `lease_end.unconfirmed` (`close_support_unknown`) while it never polls | Works without a client bridge. The lease still releases cleanly. Releasing never stops DayZ. |
| `vehicle_enter` | `authority="server"` (the default) seats the player on the server. `authority="client"` waits like the client tools above | Use the default. |
| `ai_group_spawn`, `ai_group_order`, `actor_emote` with `object_id` | At once: `expansion_unavailable; detail=lease_close_not_supported` (with the Expansion AI adapter loaded) | The bound client never announces the lease close the adapter verbs require. In a server-only run they work only in `mode="server"`. |
| `inventory_move` | Default `authority="client"`: the server sends the move to the client addon; without it nothing moves and the call fails with `timeout`. With `item_object_id=0` it answers `ok: true`, `accepted: true`, `confirmed: false` at once. | Use `authority="server"`, with the item's own `item_object_id`, to run the move on the server alone. |
| `player_set_stance` | `ok: true`, with `applied: true` in its report; without the client addon the stance never changes and the server cancels after 5 s | Needs the addon on the client. |

With `--require-version`, once the lease is held, a client tool that changes
something and reaches the daemon is refused with
`game_not_ready:reason=client_not_polling` instead of the answer of its row:
the nine tools of the `bridge_capability_missing` row (`actor_emote` without
`object_id`, `camera_path_play`, `camera_set` with focus fields,
`dev_free_camera_set`, `hud_set`, `input_trigger` with `kind="input"` and the
default `authority="client"`, `player_view_set`, `player_respawn` with
`survivor_type`, `ui_menu_set`), the
tools of the timeout row and
`vehicle_enter` with `authority="client"`. The rows refused before a client
command is queued keep their answer: the six reads, the lease refusal,
`action_cursor`, the `action_use` refusals, `player_look_at` (still
`bridge_capability_missing`) and `object_delete`; `session_release` is not a
client command and is unaffected.

## What still works

The server bridge answers alone: `query_all_players`, `query_player_state`,
`object_inspect`, `world_spawn`, `telemetry_read`, `surface_query` and the
other server verbs that need no client addon. Exceptions, in the table above:
`ai_group_spawn`, `ai_group_order`, `actor_emote` with `object_id` (refused as
`lease_close_not_supported` in this run), `inventory_move` with the default
`authority="client"` (`authority="server"` works) and `player_set_stance`.
`logs_since`, `wait_for`, `bridge_status`, the `dayz_test_*` tools and the
`session_*` tools work as usual.

## What it was measured with

Measured on 2026-11-11 in DayZDiag `1.30.164289` (experimental at `9810aaf`, PBO of the v1.5, run `27028350`) with `dayz_test_run(project="DayZ_MCP", mode="all", server_only_mods=["@DayZ_MCP"])`: `succeeded`, `reason: "binding_not_ready"`; the server started with `-serverMod=P:\Mods\@DayZ_MCP` and no `-mod=`, the client with an empty `-mod=`, neither with `-filePatching`.

- `query_all_players` listed the player 44.7 s after `dayz_test_run` returned.
- `ui_tree(timeout_s=15)` answered in 0.41 s with `ok: false`, `error: "game_not_ready:reason=binding_not_ready"`, `code: "not_ready"`.
- `bridge_status`: server ok and `BOUND`; client `never_polled_this_generation`; `ready: false` (`binding_not_ready`).
- Client (run `27028350`): 0 lines `[MCP-CLIENT]` and 0 `[DayZ-MCP]` in the script log, the RPT and the error log; the RPT names `DayZ_MCP` only in the profile path, in no mod or addon list.
- Server (run `27028350`): 16 lines `[DayZ-MCP]`, all in the script log and 0 in the RPT, starting with `[DayZ-MCP] config loaded path=$profile:dayz_mcp.json url=… keylen=… instlen=… poll_hz=5`.
- With the PBO also on the client (run `61b9878e`, `-mod=` with `@DayZ_MCP` and `@LFQuad`): 162 lines `[MCP-CLIENT]` and 0 `[DayZ-MCP]` in the client script log (0 and 0 in its RPT and error log), starting with `[MCP-CLIENT] client config loaded path=$profile:dayz_mcp.json url=… keylen=… instlen=… poll_hz=5`.
