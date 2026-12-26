# What this cannot do, and what was measured

## What this is NOT

DayZ-MCP is a local control and observation surface, not a hosted knowledge
service.

- It does not require embeddings, a vector store, or a paid service.
- It does not use OCR to interpret the game.
- It does not call `SendInput` or synthesize operating-system keystrokes.
- It sends no usage analytics or other telemetry; runtime game telemetry is
  read locally.
- It includes no integrated knowledge database.

## Hard limits

**Visual capture is not engine-native yet.** `MakeScreenshot` exists as a proto
(`proto.c:142`). Without `-autotest` it writes nothing, on DayZDiag as well as
retail ([T165276](https://feedback.bistudio.com/T165276)). Probe 2026-06-06:
`MakeScreenshot("$profile:mcpshot.dds")` twice, zero `.dds` anywhere
(`dayz-mcp-architecture.md`, «Resultado del probe in-game (2026-06-06)»).
Probe 2026-11-03 on DayZDiag 1.30.164.200:
with `-autotest` on the client's command line it writes a 24-bit BMP of the
composed frame, and the file is already there at the next script update after
the call, also with the window minimized. A bare `-autotest` is enough, and
the retail build behaves the same, both offline and with BattlEye: two sessions
of about 2.5 and 3 minutes against a server configured with `BattlEye = 1` and
no signature checks, with no kick. Client-side BattlEye was confirmed;
server-side BattlEye was only configured. Without `-noPause` an unfocused
retail client stops rendering, and the capture waits for the next rendered
frame (`dayz-mcp-architecture.md`, «11. Probe in-game 2026-11-03»). dayz-mcp
does not launch clients
with `-autotest` yet. `RenderTargetWidget` is display-only — no readback to
file or bytes
(`dayz-mcp-architecture.md`, «Resultado del probe in-game (2026-06-06)»).
Frames come from an external
window-grab of the rendered client (`Graphics.CopyFromScreen`; first probe
meanB 65, nbRatio 0.999 — `dayz-mcp-architecture.md`,
«Resultado del probe in-game (2026-06-06)»). That grab is the
only non-native piece in the stack. A headless server returns data, not pixels
(`dayz-mcp-architecture.md`, «1. El modelo mental correcto: 3 actores (no 1)»;
`product-spec.md`, «Fuera de alcance (explícito)»).

**The API key cannot go in an HTTP header.** `RestContext.SetHeader(string)`
sets Content-Type only (`restapi.c:135-141`; `tools/README-mcp.md`,
«Requirements»). The key
travels as `?key=` (`StartPoll` in `addon/scripts/5_Mission/MCPBridge.c`). The
listener
binds `127.0.0.1`; there is no `0.0.0.0` mode and no remote mode
(`product-spec.md`, «Fuera de alcance (explícito)»). A game on another machine
needs its own dayz-mcp
there, which one session can reach over SSH: `tools/README-mcp.md`,
"A second machine".

**A test run sets aside the saved world of the mission.** The policy that
`setup` writes points at the missions of the `DayZServer` on this machine
(`steamapps\common\DayZServer\mpmissions`), and DayZ keeps the world of a
mission inside its folder, in `storage_1`. When another set of mods wrote that
world, or it is not known which one did, `dayz_test_run` renames it to
`storage_1.modset-<date>-<seal>` before the server starts, and the answer says
so (`storage_rotated`, `storage_backup`, `storage_reset_notice`). Nothing is
deleted. To get a world back, with DayZ closed: give the `storage_1` of the
test another name, rename the backup to `storage_1`, and put the backup's
`.marker.json` in the place of `storage_1.modset.json`, or delete
`storage_1.modset.json` when the backup has none. With that file left as it is,
the next test would load that world as its own.
`dayz_test_run(storage_policy="keep")` does not set the world aside: it loads
it with the mods of the test.

Nothing removes these copies, and every change of mods leaves another one
(about 10 MB each for short tests on Chernarus). With DayZ closed, delete the
`storage_1.modset-*` folders that you do not need, each with its
`.marker.json`.

**`SetTimeMultiplier(0)` freezes the entire simulation**, animations included
(`world.c:14`; `dayz-mcp-architecture.md`, «6. Pipeline visual»). Condition
lighting and weather after seating and animations have finished, not before a
pending get-in.

**`npc_drive` `speed` is not metres per second.** `speed=3` measured
**0.91 m/s** (header comment of `tools/tests/test_task9_spawn_phase_markers.py`).
The scale is uncalibrated.

**PHYSICS cars do not move from the server.** See the B3 probe below.
`vehicle_control` is the client-owner path.

**`exec_enforce` does not execute on a headless diag server.**
`ExecuteEnforceScript` is marked Developer-only (`game.c:776`) and returned
`false` under `NO_GUI`, including with the vanilla script-console wrapper
(`product-spec.md`, «Fuera de alcance (explícito)»). Allowlist gating and JSONL
audit are verified
in-game; script effect is not a contract. The tool is opt-in breakglass, not a
general interpreter (`product-spec.md`, «Fuera de alcance (explícito)»).

**`wait_for` and `logs_since` read script logs, `.RPT` and a profile `.ADM`
only when the launch time is known.** Player chat is not in the script log or
the RPT. With `dayz_test_run(server_adminlog=true)` the server starts with
`-adminlog`. Those tools tail a `.ADM` of any name whose mtime is at or after
the run's start. Without that timestamp no `.ADM` is read, so a leftover from
another run on the same profile stays out. `.RPT` and script selection is
unchanged. (`tools/README-mcp.md`). A `wait_for` that runs out its budget is
a `wait_for_timeout` tool error carrying `satisfied: false` and the same facts
as before; pass `on_timeout="return"` for the old unsatisfied answer
(`tools/README-mcp.md`, «Wait for a player»). Its `pattern` is a plain
substring, never a regex:
`[DayZ-MCP]`, not `\[DayZ-MCP\]` (`tools/README-mcp.md`, «Wait for a player»).
For a line
printed at mission start, pass `lookback_from="launch"`; `lookback_lines`
cannot reach that far back.

**`inventory_move` `authority=client` issues the player's predictive call.**
That a juncture is held while the item moves is confirmed in game, not by the
call. `authority=server` does not promise there was no juncture already.
`split_half` is the right-click split and can drop the new stack on the ground
when nothing has room. `split_to_hands` does not split a stack that already
fits in the hand (`ShouldSplitQuantity`, `itembase.c`). `to_inventory` uses
`FindInventoryLocationType.ANY`, which includes hands, and a landing in that
player's hands counts as confirmed. A client refusal after the job id is read
comes back with `accepted=false` and that code. Only a failure to read the id
ends as `timeout`.

**Synchronous RestApi calls block the sim.** `POST_now` is documented as a
thread-blocking operation (`restapi.c:125-128`). The bridge uses callback
`GET`/`POST` only (`dayz-mcp-architecture.md` §9, "Bloqueo del loop").

**No OS keystrokes, no OCR, no second game process.** Control is
`CreateObjectEx` / `StartCommand_Vehicle`
(`dayz-mcp-architecture.md`,
«2. Cimientos verificados (Claude leyó el source esta sesión)») /
`MissionServer` reads. No OS input (`product-spec.md`,
«B — Control (fase 1)»). Several agent
sessions share one running instance through one daemon
(`product-spec.md`, «H — Coordinación segura de sesiones de agentes»).

## In-game numbers

**A1.** `query_player_state` against an independent mission marker
(`target=marker`): **0.0313 m**, pass line < 0.5 m (`product-spec.md`,
«A — Transporte & readiness (POC fase 0)»).

**A2.** Python held `/poll` for 600 ms; `ticks_in_flight` = **4741**
(run_045213). Pass line ≥ 5 (`product-spec.md`,
«A — Transporte & readiness (POC fase 0)»).

**Infected heading.** `npc_drive(type=...)` on an infected at 90°:
authoritative heading **92.1°** (error 2.1°). Run
`1a1cb6e1-7230-43c4-9164-41ab3b0be936`
(header comment of `tools/tests/test_task9_spawn_phase_markers.py`). Same run:
76.6 m
away from a player at 0.95 m; 270° measured **270.1°**, 41.7 m in 46 s, 0.02 m
lateral; `mode="release"` returns vanilla AI (171.7°, 0.25 m/s).

**B3.** Fixture ready, throttle 1.0, PHYSICS: `engine_on_server=1`,
`speedo≈0`, `pos_delta≈0` (`product-spec.md`, «B — Control (fase 1)»).
`ActionStartEngine` returns
on `INSTANCETYPE_SERVER` when PHYSICS (`actionstartengine.c:51-58`). Cars are
not driven from `MissionServer` (`product-spec.md`, «B — Control (fase 1)»).
Cars move from the
owning client (`vehicle_control`).

**Measured in game on 2026-11-11** (DayZDiag 1.30.164289, v1.5; runs
`9b4390c2`, `44497a99` and `d47db64b`):

- Navmesh: a probe mod drove `AIWorld.FindPath`, `RaycastNavMesh`,
  `SampleNavmeshPosition` and `PGFilter.SetCost` (`aiworld.c`), with `AIWorld`
  from `GetGame().GetWorld().GetAIWorld()` and `new PGFilter()`; a filter
  without `SetFlags` includes 65535 and excludes 32768. At run time the
  `PGPolyFlags` members are bit values (WALK=1, DISABLED=2, DOOR=4, INSIDE=8,
  SWIM=16, SWIM_SEA=32). `RaycastNavMesh` is false on a clear line and true
  with the hit point and the edge normal. `SampleNavmeshPosition`'s radius
  bounds only the horizontal move: with an all-flags filter, a sea point
  snapped 58 m down to the seabed. `SetCost` on BUILDING and OBJECTS changed a
  618 m path, on ROADWAY it changed nothing, and TERRAIN at 100 made
  `FindPath` return true with a path that stops short. `nav_path_query` has
  three known defects (inbox d5d6): its masks shift those bits again (include
  137, exclude 32770), it answers ok with a path that stops short of the
  destination, and each call leaks one `PGFilter`.
- Survivor locomotion: `npc_drive(object_id=...)` on a `SurvivorM_Mirek`
  moves on the requested heading, at 1.53 m/s walking and 6.75 m/s sprinting
  forward and 4.08 m/s jogging sideways, but the body keeps the heading it
  spawned with, so a drive behind it walks backwards at 1.26 m/s and cannot
  sprint (2.98 m/s) (inbox 851c). Fifty driven survivors at once took the
  server from 2433 to 1899 average fps (minimum 1273), and all fifty moved.
  Driven point by point along a `nav_path_query` path, a survivor stays within
  0.3 to 1.2 m of it on flat ground but sticks at steps and stairs. The
  vanilla bot FSM (`bot(op="start")`) starts and stops all ten actions; on the
  server, four inventory actions raise vanilla Virtual Machine Exceptions,
  two of them about 30 a second, and `PLAYER_BOT_RANDOMIZE_MOVEMENT` only
  moves forward (inbox 6b52).
- `npc_drive(type=...)` on an infected: one call moves the infected for 1.6 to
  8.5 s, then it stops (inbox 7c86). Re-sent every second, `speed` 0.5, 1,
  1.5, 2, 2.5, 3 and 4 gave 0.24, 0.45, 0.52, 2.0, 4.9, 5.5 and 5.9 m/s,
  within 0.5° of the heading; with the player 1 m away it barely moves.

**Measured in game on 2026-11-20** (DayZDiag 1.30.164289, main `43215db`; run
`9f2f4872`):

- The DayZDiag free camera: `PluginKeyBinding` reads the physical key state, so
  `input_trigger` cannot toggle it, but `dev_free_camera_set` does, through
  `PluginDeveloper.ToggleFreeCameraBackPos`. `active=true` answered
  `active_before` 0 and `active_after` 1 without moving the player, a second
  `active=true` answered 1 and 1, and `active=false` answered 1 and 0. Turned
  on 3 s into a `camera_path_play`, it ended the path `aborted`, and
  `restore_gameplay` turned it off. `camera_get` did not see it: with the
  player on foot and the free camera on, `camera_get` answered `view` `player`,
  the player's camera pose and `viewport_moved` 0, as with it off, though a
  screenshot showed the free camera's view.

**Not tested:**

- `OverrideAimChangeY` on a spawned survivor: there
  `npc_drive(object_id=...)` drives only `OverrideAimChangeX`, which was
  checked in game on 2026-11-12 (run `9dc7726a`); on the player both are
  driven by `player_look_at` and `weapon_aim`.
- A manual gearbox below idle, which none of the four vanilla cars tried
  reached: a CivilianSedan's rpm never fell below its idle of 900, and on
  2026-11-20 (run `9f2f4872`) the rpm of a Hatchback_02, a Sedan_02 and an
  OffroadHatchback, three cars with a manual gearbox, went from 0 straight to
  their idle (1250, 900 and 800) and never fell below it, through five
  throttle taps and a restart.
