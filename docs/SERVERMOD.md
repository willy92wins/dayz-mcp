# Loading the addon on the server only with `-serverMod=`

> Checked on 2026-11-11 with DayZDiag `1.30.164289` and
> `dayz_test_run(project="DayZ_MCP", mode="all", server_only_mods=["@DayZ_MCP"])`.
> The measurements are at the end of this page.

## What it is for and how to ask for it

The addon PBO carries one bridge for each side of the game. `-serverMod=` loads
the PBO only into the server process, so a client that does not have the mod
installed can still join.

- With the tool: `dayz_test_run(project="…", mode="all", server_only_mods=["@DayZ_MCP"])`.
  What that list accepts, rejects and defaults to is in
  [docs/TOOLS.md](TOOLS.md).
- By hand: add `-serverMod=<addon path>` to the server's command line and
  leave the client alone.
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

- `bridge_status`: `server_peer` is polling (`version_state: "ok"`,
  `binding_state: "BOUND"`); `client_peer` shows
  `version_state: "never_polled_this_generation"` and no poll age;
  `ready.ready` is `false` with `ready.reason: "binding_not_ready"`.
- Both bridges write with `Print`, so their lines land in the script log
  (`script_*.log`), not in the RPT. Server lines start with `[DayZ-MCP]`,
  client lines with `[MCP-CLIENT]`.
- Server side, server-only: `[DayZ-MCP] config loaded
  path=$profile:dayz_mcp.json url=… keylen=… instlen=… poll_hz=5`, followed by
  more `[DayZ-MCP]` lines. Client side, server-only: no `[MCP-CLIENT]` line
  at all.
- A client that loaded the addon but whose bridge did not start shows a
  different line in its script log: `[MCP-CLIENT] client init pending:
  <reason>`. A client that starts correctly prints `[MCP-CLIENT] client
  config loaded path=$profile:dayz_mcp.json url=… keylen=… instlen=…
  poll_hz=5` directly and no pending line.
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

## What each one answers

Every tool that changes something needs the lease first; the rows below
assume it unless the row says otherwise.

| What you call | What comes back | What it means or what to do |
|---|---|---|
| `camera_get`, `chat_read`, `gameplay_state`, `input_describe`, `ui_tree`, `vehicle_telemetry` | At once: `ok: false`, `code: "not_ready"`, `reason: "binding_not_ready"`, `error: "game_not_ready:reason=binding_not_ready"`, `next_step: {"tool": "bridge_status", "args": {}}` | The client bridge is not polling. Nothing was sent. Read `bridge_status`. A run with no client binding at all says `client_not_polling` instead. |
| Any client tool that changes something, with no lease (unless its row says it is refused first) | `lease_required: call session_acquire_wait(purpose=...); next_step=session_acquire_wait` | Take the lease first; with it the call moves on to the answer of its row. |
| `action_cursor` | `bridge_capability_missing` at once | A read, so no lease is asked; the bound client never announced the command. Nothing was sent. |
| `action_use` with `hold=true` | `hold_not_supported` at once | Refused before the lease; the bound client never announced `action_hold`. Nothing was sent. |
| `action_use` with `door_index`, `component_index`, `target="hands"` or `"self"` | `door_not_supported`, `component_not_supported` or `target_not_supported` at once | Refused before the lease; the bound client never announced that command. Nothing was sent. |
| `actor_emote` (no `object_id`), `camera_path_play`, `camera_set` with focus fields, `dev_free_camera_set`, `hud_set`, `player_look_at`, `player_view_set`, `player_respawn` with `survivor_type`, `ui_menu_set` | `bridge_capability_missing` at once | The bound client never announced that command. Nothing was sent. |
| `camera_set`, `action_use` on the world, `anim_timeline`, `engine_set`, `input_trigger`, `player_move`, `player_respawn`, `player_trace`, `restore_gameplay`, `ui_click`, `ui_dialog`, `ui_focus`, `ui_reload_layout`, `ui_set_text`, `vehicle_control`, `vehicle_trace`, `weapon_aim`, `weapon_fire`, `weapon_raise`, `weapon_sights` | The call waits, then `timeout waiting for <command> id=<n>; client peer …` at its own `timeout_s`, or `stale_discarded` when about 30 s pass first | The command sits in a queue that nobody collects. Nothing ran. Do not wait longer than the tool's timeout. |
| `object_delete` | At once: `ok: false`, `error: "vehicle_seat_unverified"`, `deleted: 0`, the target echoed and a `hint` | No lease is asked: it cannot query the client about a seated player, so it deletes nothing, with `object_id` or `scene_id`. |
| `player_teleport` | Moves the player on the server. `occupant_client_seated` if the player sits in a client-owned vehicle seat | The client seat precheck is skipped, so a server-owned vehicle is moved with its occupant; the server bridge still refuses a client-owned seat. |
| `playbook_run` | The playbook verdict. `ask_restart` and `lease_spawn_prepare_trace` fail at their first client step; `box_is_mine` and `run_really_started` stop at their `bridge_status` step with `peers_not_ready` | Only `place_safely`, which uses server tools only, runs to its own verdict. |
| `session_release` | The lease is released and the cleanup runs with the daemon; runs listed in `cleanup.runs_released` stay alive as ownerless | Works without a client bridge. Releasing never stops DayZ. |
| `vehicle_enter` | `authority="server"` (the default) seats the player on the server. `authority="client"` waits like the client tools above | Use the default. |

With `--require-version`, a client tool that changes something and reaches the
daemon is refused with `game_not_ready:reason=client_not_polling` once the
lease is held, instead of the answer of its row. The rows that answer without
reaching the daemon keep their answer.

## What still works

The server bridge answers alone: `query_all_players`, `query_player_state`,
`object_inspect`, `world_spawn`, `telemetry_read`, `surface_query` and the
other server verbs. `logs_since`, `wait_for`, `bridge_status`, the
`dayz_test_*` tools and the `session_*` tools work as usual.

## What it was measured with

Measured on 2026-11-11 in DayZDiag `1.30.164289` (experimental at `9810aaf`,
PBO of the v1.5, run `27028350`) with
`dayz_test_run(project="DayZ_MCP", mode="all", server_only_mods=["@DayZ_MCP"])`:
`succeeded`, `reason: "binding_not_ready"`; the server started with
`-serverMod=P:\Mods\@DayZ_MCP` and no `-mod=`, the client with an empty
`-mod=`, neither with `-filePatching`.

- `query_all_players` listed the player 44.7 s after `dayz_test_run` returned.
- `ui_tree(timeout_s=15)` answered in 0.41 s with `ok: false`, `error:
  "game_not_ready:reason=binding_not_ready"`, `code: "not_ready"`.
- `bridge_status`: server ok and `BOUND`; client
  `never_polled_this_generation`; `ready: false` (`binding_not_ready`).
- Client (run `27028350`): 0 lines `[MCP-CLIENT]` and 0 `[DayZ-MCP]` in the
  script log, the RPT and the error log; the RPT names `DayZ_MCP` only in the
  profile path, in no mod or addon list.
- Server (run `27028350`): 16 lines `[DayZ-MCP]`, all in the script log and 0
  in the RPT, starting with `[DayZ-MCP] config loaded
  path=$profile:dayz_mcp.json url=… keylen=… instlen=… poll_hz=5`.
- With the PBO also on the client (run `61b9878e`, `-mod=` with `@DayZ_MCP`
  and `@LFQuad`): 162 lines `[MCP-CLIENT]` and 0 `[DayZ-MCP]` in the client
  script log (0 and 0 in its RPT and error log), starting with `[MCP-CLIENT]
  client config loaded path=$profile:dayz_mcp.json url=… keylen=… instlen=…
  poll_hz=5`.
