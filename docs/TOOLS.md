# The tool surface

Every tool here is typed, server-authoritative and documented in the MCP
client. The server exposes **104 tools (+ `exec_enforce` when an allowlist is
configured)**; the list is at the end of this page.

## The development loop, as tools

| Step | Tool(s) | What it does |
|---|---|---|
| **Build + launch** | `dayz_test_run(project, mode, build=True, …)` | Packs the mod with AddonBuilder, starts a diag server and/or client with it loaded, waits for readiness. Managed run, returns a `run_id`. AddonBuilder keeps its working copy between builds; with `build=true` and `clean=false` the tool empties it by itself when it holds a script or a configuration the build would not write, and any other deleted or renamed file (a texture, a model, a sound) still needs `clean=true`. |
| **Set up the scene** | `world_spawn`, `player_teleport`, `player_heal`, `player_godmode`, `object_set_health`, `vehicle_enter`, `inventory_give`, `inventory_move`, `loadout_apply`, `weapon_load`, `world_time_set`, `world_weather_set`, `engine_set` | Put the world into the state the test needs — deterministically, from script. Heal a player at once, seated or not, or switch its godmode. Set one object's Health and read it back. Spawn up to 200 objects in one call with `world_spawn(items=...)`, sent in groups of `per_tick` that the bridge each creates in one server tick, every one registered under a scene when given a `scene_id`. `weapon_load` finishes a loadout: attaching a magazine never chambers a round, so it loads and chambers the weapon in a player's hands on the server, and `weapon_fire` then accepts the shot. |
| **Act** | `vehicle_control`, `object_anim`, `vehicle_door`, `camera_set`, `camera_path_play`, `dev_free_camera_set`, `hud_set`, `player_view_set`, `notify_players`, `weapon_raise`, `weapon_aim`, `weapon_fire`, `weapon_sights`, `input_trigger`, `player_move`, `actor_emote`, `npc_drive` | Drive, animate, open or close a car door, frame the shot (focus included), move the camera along a keyed path, turn DayZDiag's free camera on or off, hide the HUD, set the local player's first or third person view, raise, aim and fire the local weapon, click, hold or press a key through the script key handlers, walk the on-foot player in a direction or to a point, play an emote on it, and walk a spawned NPC (survivor or infected) on the server. |
| **Iterate the UI** | `ui_reload_layout`, `ui_tree`, `ui_dialog`, `ui_menu_set`, `capture_screenshot` | Reload a `.layout` written into the client's profile directory and read back the rectangles the engine computed for it. The file is re-read on every call, so a panel can be edited and re-measured in seconds instead of one repack-and-boot per change. `ui_dialog` is the client modal (acknowledge/confirm/form) for the local player; `ui_menu_set(menu="pause")` opens the client pause menu like Esc, and `ui_menu_set(menu="map", scale=..., center=...)` opens the 2D map and sets its scale and centre. |
| **Observe** | `wait_for`, `logs_since`, `chat_read`, `query_player_state`, `weapon_state`, `object_inspect`, `object_doors`, `loadout_get`, `input_describe`, `world_time_get`, `scene_entities`, `vehicle_telemetry`, `vehicle_trace`, `player_trace`, `anim_timeline`, `scene_raycast`, `surface_query`, `server_perf`, `nav_path_query`, `players_visibility`, `capture_screenshot` | Structured state from the server, log tails and client chat lines since a cursor, 20 Hz vehicle and on-foot player traces, client action/animation-phase timelines, raycasts, frames. Building door flags, registered input bindings, the in-game clock, what a scene holds, the server frame rate with its entity counts (or the client frame rate with `server_perf(peer="client")`, without entity counts), a navmesh path and which players could see a point are reads. Data an agent can assert on, not pixels to squint at. |
| **Reset + repeat** | `object_delete`, `restore_gameplay`, `dayz_test_stop`, `dayz_test_unstick`, `session_acquire_wait`, `session_release`, `session_status` | Delete the objects a scene spawned with `object_delete(scene_id=...)` (or nothing, when one shares a hierarchy with another scene's), return the world to normal, stop the managed run, hand the game to the next session. `dayz_test_unstick(pid=...)` closes one foreign DayZ test process that is stuck right now (an engine dialog, a hung window or a CrashReporter child of it) without a lease; the daemon also closes it by itself after its grace. A stuck managed run is only reported: stop it with `dayz_test_stop`. |

An agent that can call these can iterate on a mod the way it iterates on code:
change, build, run, measure, fix — the way this repo itself was developed and
gated.

## When a run's process is stuck or gone

`bridge_status` explains a peer that is not polling with one additive field on
that peer, `process` (`server_peer.process`, `client_peer.process`):

- `state: "stuck"`: the run's process of that role sits on a terminal engine
  error, `reason: "engine_dialog"` (with its `title` and `text`, for example
  `Out of memory (requested 1039 KB). footprint ...`) or `reason:
  "crash_reporter"` (a `CrashReporter.exe` child of it). An `Out of memory` box
  counts as a terminal engine dialog.
- `state: "gone"`: the run registered that role with a pid and a creation
  time, the run is `RUNNING` or `RUNNING_IDLE`, and that exact process no
  longer exists (`reason: "process_not_found"`, or `"process_identity_mismatch"`
  when the pid now belongs to a process created at another time).
- `state: "dialog"`: a window without a terminal marker (`reason: "dialog"`),
  published with its `title` and `text`; it changes nothing else.
- `hint` is the next call, `call dayz_test_stop(run_id=...)`.
- `error_dump`: when the state is `stuck` or `gone`, the file name of the
  newest `ErrorMessage_*.mdmp` of that role's profile folder that is not older
  than the start of the process; absent when there is none.

`not_responding` is not published there: a client that loads its map does not
pump messages for tens of seconds. A peer that polls, a role the run never
started, a run in `STARTING` or `STOPPING`, and a state that cannot be read
leave the answer as before; with `remote_server` only the client is looked at.

`ready.reason` then reads `server_process_stuck`, `server_process_gone`,
`client_process_stuck` or `client_process_gone` in place of
`binding_not_ready`, `server_poll_stale`, `client_not_polling` or `no_run`.
A `wait_for` of `players_at_least`, `players_at_most` or `entity_state` reads
the server, so only the two server reasons end it, at its first probe and with
the window's text and the `hint` after the reason; look for a dead client in
`bridge_status`. `session_status` names on the row of a run, in
`box.runs[].dead_roles` (only when it is not empty), the roles whose
registered process is gone. Nothing is closed by itself: a managed run is
still stopped with `dayz_test_stop(run_id=...)`.

**Godmode is off by default** (SUPUESTO D1, option a, not confirmed). Players
take vanilla damage in every run that loads DayZ_MCP, unless the run is a
harness test run whose MCP bridge config says `profile=test`: there each player
is immune to damage when it connects or respawns. Call
`player_godmode(on=true)` to switch godmode on explicitly for one player and
`player_godmode(on=false)` to give vanilla damage back; the choice stays for
that player identity across `player_respawn` until the mission ends.
`query_all_players` and `query_player_state` report `godmode` for each player,
and `player_heal` heals a player at once without moving it.

For a custom terrain, `dayz_test_run(project, mode="server", navmesh_data_server=True, …)`
starts the managed server with `-startNavmeshDataServer` for DayZ Tools
NavMeshGenerator. The option defaults to false and rejects other modes and
`pack_only`; `preflight` only validates. Every `dayz_test_run` call without
`preflight=true` opens DayZ, also with `build=true` and `pack_only=true`, and
`pack_only` only skips binarization. Connect the generator and save its
`.nm` separately: launcher readiness does not certify a generator connection or
a usable navmesh. Stop this run with `dayz_test_stop(run_id)` as usual.

## The server, as tools

`dayz_test_run(project="ExampleMod", mode="all", server_only_mods=["@DayZ_MCP", "@Audit"])`
loads those mods only through the server's `-serverMod=`. Neither appears in the
client's `-mod=` or the server's shared `-mod=`. This is a permanent, generic
list: folder names and absolute paths inside the project's allowed mod roots
follow the same rules as `extra_mods`. Listed directories must already exist,
including when `build=True`. Declaring `@DayZ_MCP` here suppresses its
automatic addition to `extra_mods`. Listing the selected project's own mod also
moves its implicit load to the server. The client bridge is then unavailable
when DayZ_MCP is server-only; see [the server-only addon guide](SERVERMOD.md).

Duplicates and overlaps with `base_mods`, `extra_mods` or `server_mods` are
rejected, including effective policy defaults. Supply an explicit `base_mods`
without the exclusive mod when it is in those defaults. Existing `server_mods`
retain their behavior and precede the new list in `-serverMod=`. Repeat
`server_only_mods` when reattaching with `mode="client"`; that call does not
change the existing server. Project attestation requirements still apply: a
policy requiring client artifacts or initialization can reject a run that
deliberately excludes them from the client. Omitting the parameter or passing
`[]` preserves the previous defaults and hashes.

Nonempty lists use request payload v3. Legacy v1/v2 requests remain readable;
older launchers reject v3 instead of silently loading an exclusive mod on
clients. The storage marker format is unchanged: a nonempty list adds its own
provenance role to the seal. Returning to an older launcher or changing roles
can therefore trigger the existing storage backup/rotation when the seal
differs. No migration or PBO change is required. Automated tests cover routing;
an in-game run is still needed to verify the loaded mods in each process.

| Need | Tool(s) |
|---|---|
| Who is online, where, in what state, and which server answered | `query_all_players` (presence, `server_time_ms` and `server_id` in one result), `query_player_state`, `object_inspect` |
| Move, equip, stage | `player_teleport`, `player_heal`, `player_godmode`, `inventory_give`, `world_spawn`, `object_delete`, `object_anim`, `vehicle_prepare_fixture` |
| Set the stage | `world_time_set`, `world_weather_set`, `engine_set` |
| Talk to players | `notify_players` |
| Watch | `logs_since` (tail from a cursor), `wait_for` (block on a condition or a log substring), `telemetry_read`, `vehicle_telemetry`, `world_time_get` (the in-game clock) |
| Undo, hand over | `restore_gameplay`, `session_acquire_wait` / `session_release` / `session_status` |

Everything server-side works against a headless server — it returns data, not
frames. Visual capture (`capture_screenshot`, `camera_get`, `camera_set`) needs
a rendered client on the same machine. Several agents can share one running
game: the daemon owns the port, hands out one lease at a time and audits what
each holder did. Lease cadences (heartbeat 45 s, TTL 120 s) are in
[`tools/README-mcp.md#lease-cadences`](../tools/README-mcp.md#lease-cadences);
the hand-over tools are in [HOW-IT-WORKS.md](HOW-IT-WORKS.md#leases-and-sharing-one-game).

## Camera paths and gameplay state

**Camera paths (#263).** A natural end returns to the player through the same
camera handoff and gameplay restoration used by `restore_gameplay`, and clears
the playing command id. A successful play replaces a running play and reports
its id as `camera_path.replaced_command_id`; `busy` still rejects an exclusive
job. The daemon settles lease tracking on the client's terminal `finished`
report. Explicit `mode=stop` keeps its existing last-pose behavior.
`camera_path_play(mode="release", command_id=N)` requires the same lease as
play; the daemon also sends the internal `camera_path_release` command when it
abandons a delivered play (a cancelled or timed-out call), but not at lease
end, where the client's lease close stops the path. A matching command_id
aborts the path and releases camera/gameplay (`matched=true`); a stale id cannot
stop its successor (`matched=false`). `camera_set` exposes the existing camera
setter with optional focus distance, blur, length, near length and depth
offset, sharing the same validation and lease rules.

`gameplay_state()` reads controls (bridge flag and vanilla engine view), the
HUD widget's Show flag, HUD_HIDE/QUICKBAR_HIDE and the bridge's simulation flag
without a lease or state changes. Use it after `restore_gameplay` alongside
`camera_get`. PBO rebuild and in-game retest remain required.

## How it works

Control and data are engine-native and server-authoritative; the transport,
leases and the visual-capture exception are in
[HOW-IT-WORKS.md](HOW-IT-WORKS.md).

## The tools

**104 tools (+ `exec_enforce` when an allowlist is configured)** across world,
player, vehicle, camera, telemetry, lifecycle, knowledge and session
coordination:
`action_cursor`, `action_use`, `actor_emote`, `ai_group_order`, `ai_group_spawn`, `ai_group_state`, `anim_timeline`, `bot`, `bridge_status`, `camera_get`, `camera_path_play`, `camera_set`, `capture_screenshot`, `chat_read`, `dayz_knowledge_find`, `dayz_knowledge_prepare`, `dayz_knowledge_status`, `dayz_test_close`, `dayz_test_foreground`, `dayz_test_run`, `dayz_test_stop`, `dayz_test_unstick`, `dev_free_camera_set`, `engine_set`,
`entities_query`, `gameplay_state`, `http_capture`, `hud_set`, `input_describe`, `input_trigger`, `inventory_give`, `inventory_move`,
`launcher_renew`, `list_projects`, `loadout_apply`, `loadout_get`, `logs_since`, `loot_los_cone`, `nav_path_query`, `notify_players`, `npc_drive`, `object_anim`,
`object_delete`, `object_doors`, `object_inspect`, `object_resolve`, `object_set_health`, `pipeline_feedback`, `pipeline_inbox`,
`pipeline_resolve`, `playbook_reload`, `playbook_run`, `player_godmode`, `player_heal`, `player_kill`, `player_look_at`, `player_move`, `player_respawn`, `player_set_stance`, `player_teleport`, `player_trace`, `player_view_set`, `players_kinematics`, `players_los_cone`, `players_visibility`, `profile_file`, `query_all_players`, `query_get_in_condition`,
`query_player_state`, `restore_gameplay`, `scene_entities`, `scene_raycast`, `server_perf`, `session_acquire_wait`,
`session_heartbeat`, `session_release`, `session_status`, `session_ticket`, `surface_query`, `telemetry_read`, `ui_click`, `ui_dialog`, `ui_focus`, `ui_menu_set`, `ui_reload_layout`,
`ui_set_text`, `ui_tree`, `vehicle_control`, `vehicle_door`, `vehicle_enter`,
`vehicle_prepare_fixture`, `vehicle_telemetry`, `vehicle_trace`,
`wait_for`, `weapon_aim`, `weapon_fire`, `weapon_load`, `weapon_raise`, `weapon_sights`, `weapon_state`, `world_spawn`, `world_time_get`, `world_time_set`, `world_weather_set`.

`pipeline_feedback` stays on this PC only and is sent to nobody; a dayz-mcp bug worth telling its authors about goes, if the person wants, to https://github.com/willy92wins/dayz-mcp/issues, and the agent does not open it on its own.

Several agent sessions can share one running game through a single daemon that
owns the port and hands out leases. The full surface, the transport and the
security model are in [`dayz-mcp-architecture.md`](../dayz-mcp-architecture.md);
the acceptance contract is in [`product-spec.md`](../product-spec.md). The rules
that hold the design together, and why each one exists, are in
[`ARCHITECTURE-DECISIONS.md`](../ARCHITECTURE-DECISIONS.md).
