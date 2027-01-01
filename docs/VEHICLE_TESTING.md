# DayZ-MCP Vehicle Testing Protocol

Vehicle tests are the one tool family where the *test site* is part of the
contract. On 2026-08-24 an A-B-B-A differential proved that drivability is
positional: the same `CivilianSedan`, config, and build froze at
`[6063, 1931]` (2-second displacement 0.114-0.118 m at full throttle) and
drove 91 m twice at `[6063, 1971]`, 40 m away. Two months of G0 "drivability
failures" were a bad test site. Every drive test therefore runs at a
**certified site**, and a failing drive at an uncertified site is evidence
about the site, not about the tools.

## The exit reality: confirm the client exit before fixture deletion

**Issue #302:** `object_delete` refuses with `ok=false`,
`error=vehicle_client_seated`, `deleted=0` and the requested `object_id`
when client telemetry shows a client-owned seated occupant. Since #312
`object_delete(scene_id=...)` runs the same check and refuses the same way, with the
requested `scene_id` instead of an `object_id`. No delete is
sent to the server. The current telemetry has no server registry `object_id`
(`DispatchVehicleTelemetry` in
`addon/scripts/5_Mission/MCPClientBridge.c`), so the guard
conservatively refuses **every target**, including an apparently unrelated
object, while that seat is occupied.

Exit through the client exit flow (for example, `action_use`
`ActionGetOutTransport` when its conditions permit it), confirm `seated=false`
with `vehicle_telemetry`, then retry the deletion. `vehicle_control(release=True)`
does not exit the seat. If the exit is refused, stop the cleanup; do not use a raw
server delete or the scene-level `object_delete(scene_id=...)` to bypass this guard. For server-authoritative
seating use `vehicle_enter`; it does not itself perform a client exit.

Outside live, the guard returns `ok=false`, `error=vehicle_seat_unverified`,
`deleted=0` and the requested `object_id`, without sending a delete, when:

- Reading bridge status fails, including in embedded mode.
- The client is absent, stale or otherwise not probeable. No telemetry probe
  is sent in this case.
- Telemetry is not a dictionary, lacks `seated`, or has a non-boolean
  `seated` value. Valid wire booleans are `true`/`false` and integer `0`/`1`
  (Enforce encoding, `_wire_bool` in `tools/dayz_mcp/world_results.py`);
  strings, floats, null and other values are unreadable.

There is no established exception for an absent/stale client: probeability
only checks binding and poll age (`client_peer_probeable` in
`tools/dayz_mcp/peer_liveness.py`).
The addon poll failure path only retries with backoff, without vacating the
seat or revoking ownership (`OnPollFail` in
`addon/scripts/5_Mission/MCPClientBridge.c`).
No poll is not proof of an empty seat, even outside live.

Deletion uses `occupant_client_seated_strict` in
`tools/dayz_mcp/occupant_seat.py`;
`player_teleport` retains its existing
permissive predicate and probe policy. Missing/unreadable `is_authority_owner`
**does** block when `seated=true`; `seated=false` permits deletion even if
`is_authority_owner` is absent. A verified on-foot or authority-owned seat
preserves the server delete reply. An exception from the telemetry call
propagates without sending a delete.

**TOCTOU window:** the telemetry check and delete are separate bridge calls.
`runtime.tool_lock` serializes tool calls on that runtime and is held across
both operations; it does not lock manual player input or prevent previously
started actions from progressing. `action_use` can return success while an
action is still running (`DispatchActionUse` in
`addon/scripts/5_Mission/MCPClientBridge.c`).
Manual input or an earlier action could seat the player between the check and
delete. **Before deletion, ensure no actions are pending or in progress;
operators must not interact with the vehicle during delete.**

The reported #302 runs `59b8dbc7` and `0761a892` crashed natively after
client-only seating and deletion, even though the server's crew was empty.
The #298 server-side eject cannot see that local seat. The Python guard
requires no addon/PBO change; its regression checks are offline, and the
#302 fix has **not been tested in-game**.

`ActionGetOutTransport.ActionCondition` requires
`crewIndex >= 0 && CrewCanGetThrough && IsAreaAtDoorFree`
(`actiongetouttransport.c:68-77`), and for `CivilianSedan`,
`CrewCanGetThrough` is false while the driver door is CLOSED
(`civiliansedan.c:214-222`). On this stand that condition is
**site-independently unsatisfiable** (measured at 7 pristine sites plus the
two historical ones, fb-20260824-133301-ecf5): the fixture spawns with the
door closed, and the injected `action_use ActionOpenCarDoors` starts on the
client but its server half (`OnStartServer` → `SetAnimationPhase`,
`actioncardoors.c:92`) never lands. On that run — client-side get-in only,
no `vehicle_enter`, the bridge build of 2026-08-24 — the server's replica of
the client-owned car was still at the spawn point while the client drove it.
That observation is bound to its run and configuration; it is not a law.
`vehicle_enter` seats the player in the server crew (`StartCommand_Vehicle`,
`MCPBridge.c`, in `DispatchVehicleEnter`; in-game 2026-06-08, product-spec
B2), and every
no-replica-motion sample this file carries was taken on a client-get-in-only
ladder like the client one below. Whether the server side follows the
client-owned car is read per run, with the server/client position comparison
of the server-side ladder; an accepted enter is not replication evidence.
The historical scenario teardown used `object_delete` of the fixture with
ejection verified via telemetry (`not_seated`; 13/13 clean across those two
sessions), which `finish_site` reports as `OK_FORCED_DELETE`. Those observations
do not establish that deleting an occupied vehicle is safe on DayZ 1.30.

Issue #298 records a vanilla 1.30 NULL exception in `CarScript.EngineGetRPM`
from `CarHud.RefreshVehicleHud` after an occupied vehicle is deleted, followed
by the client ceasing to poll. The bridge workaround requests a dismount from
all crew positions, including passengers, before `object_delete` deletes any
vehicle in the deletion hierarchy (by `object_id` or by `scene_id`). It waits for the
occupants to leave and rechecks on a later server tick before deletion. That
delay separates the exit and deletion across frames; it does not prove that
the client has received the exit or refreshed its HUD.

An invalid exit command or an exit that has not completed after 5 s returns
`vehicle_eject_failed`. The vehicle and its registry id remain for retry;
the scene-level `object_delete(scene_id=...)` deletes nothing on this refusal. Its raw bridge result records
survivors in `errors`/`error_ids`; the MCP tool reports the error token, so use
`scene_entities` to inspect surviving entries. Some occupants may already have left. The `scene_shared`
check runs before any dismount request. Synchronous inventory cleanup also
refuses deletion while an exit is pending. `vehicle_control(release=True)` still
only clears trace/control and does not eject the driver or passengers.

**Requires a new PBO. Compilation and in-game validation are pending.** The
offline checks do not verify server/client exit replication or continued
client polling. On the next authorized game test, record the deployed PBO
hash, check all occupants are out, and verify that the client HUD and polling
continue after deletion; an error is a refused cleanup, not a successful exit.

Surface limits that shape site choice:

- `vehicle_control` has **no reverse** — throttle is limited to `0..1` and refused as `bad_throttle`
  outside it
  ([`vehicle_control` in `tools/dayz_mcp/server.py`](../tools/dayz_mcp/server.py));
  a car stopped against an obstacle cannot be recovered by driving.
- `world_spawn`'s `rotation` argument is **`RF_*` flags, not a heading**
  (`ValidateSpawnArgs` in `MCPBridge.c`); spawn heading is inherited from the
  terrain and there is no orientation setter in the tool surface.
- `scene_raycast` with `intersect="view"` does **not** detect the statics
  that stop a car (measured 8/8 false CLEAR over a line with a proven
  obstacle cluster). Corridor checks must use `entities_query` **with the
  player teleported into the area first** (fb-20260824-123204-638e).
- `object_anim` / `object_inspect` resolve by position on the **server**.
  Where the server-side replica of a client-driven car sits is a per-run
  read (`entities_query`), not the spawn point by construction: spawn-point
  targeting was measured on the client-get-in-only runs
  (fb-20260824-133301-ecf5, no `vehicle_enter`).
- A `world_spawn` fixture lives only as long as its **economy lifetime** once
  no player is within the mission's `CleanupAvoidance` (100 m in
  `dayzOffline.chernarusplus` `db/globals.xml`), and `CivilianSedan`'s
  `types.xml` lifetime is 3 s. Measured 2026-09-30 on DayZDiag 1.29: the sedan
  vanished 3-27 s after the player teleported ~114 m or more away, and
  survived 60+ s at ~25 m and ~44 m. Pass `lifetime_s` (seconds, at most
  3888000) to `world_spawn` when the player will leave the fixture; the
  reply's `lifetime` gives what the entity then reads (fb-20260930-080543-bd28).

## Site certification bar

Candidate starts come from a two-phase run of `tools/g0_site_gate.py`.
Phase one is a **surface scan** (no lease, no player proximity —
`surface_query` answers truthfully anywhere): a 50 m grid over the two
Chernarus airfield rectangles, cached in a versioned sidecar that is only
reused when it is a complete, error-free scan of exactly the same grids.
Candidates are pavement cells (`asphalt`/`concrete`/`tarmac`/`runway`
surface types, `y >= 1 m`) ranked by consecutive pavement to the north,
with the frozen canonical site re-certified first when the current scan
still shows pavement near it. Phase two certifies each finalist under a
session lease when all of:

| Stage | Requirement |
|---|---|
| CANOPY | The `place_safely` canopy gate at the player point **and** the car point, both before the teleport: `scene_raycast` (`geom`, from y+30 to y-5) must land within 0.05 m of `surface_query` y. A raw `[x, 0, z]` teleport buried the player inside a building on 2026-08-24 (fb-20260824-115220-1bc1); the same gate also rejects water (the ray stops on the surface plane above the seabed) and tree canopies |
| PRECHECK | `player_teleport` to the surface y lands within 30 m; the corridor band (|dx| <= 25 m, -10..+160 m along +Z) is enumerated by three r=65 spheres at dz 20/85/150, each queried at its local surface y. Fail-closed: a sphere whose surface probe or entity query fails, whose reply is not `ok`, whose `count_total` is missing, or whose truncation (`count_total > rows`) is not proven irrelevant by the farthest returned row (>= 45 m, nearest-first ordering) makes the corridor **unverified**. Zero blocking entities in the band. Passable by measured exception: `BushSoft_*` (a sedan drives through soft bushes) and config-less ground props (`GetType()` empty with engine `classname` `Object` — 83-88 of ~85 in-band rows on the certified runway, at terrain height; everything real carries a config type). Any other entity, `BushHard_*` included, blocks |
| DRIVE | `delta_2s_xz > 1.0 m` (the product-spec G0 contract) and `delta_5s_xz >= 10 m` at throttle 1.0, with the 20 Hz trace integrity gates green (owner stable, net id stable, sample cadence) |
| EXIT | `finish_site` ends `"OK"` or `"OK_FORCED_DELETE"`: the scenario tears down verifiably — the get-out action or the bridge's eject-before-delete sequence completed and telemetry confirmed `not_seated`; the client must continue polling. The old forced-delete observations do not certify the DayZ 1.30 workaround (see "The exit reality" above). A `vehicle_eject_failed` or `CLEANUP_DEGRADED` finish aborts the remaining candidates: their evidence would run on contaminated state |

A certified row also requires the exact bridge PBO SHA-256 (the gate
refuses to run without one) and a confirmed session release — an
unconfirmed release keeps the row in the JSON but exits non-zero.

The corridor is checked along +Z because default spawn heading on the
certified stand points roughly north (measured drive direction
`[0.005, 1.0]`). The box is sized from measurement, not wishes: the full
drive envelope (5 s traced full throttle plus braking) is ~91 m, so 160 m
forward keeps a >=150 m bar with margin, and the 25 m half-width absorbs
the ~8-12 degree terrain-inherited heading spread.

## Certified canonical site

| Label | Site `[x, y, z]` | Certified | Build (PBO SHA-256, first 12) | Evidence |
|---|---|---|---|---|
| NWAF_x4200_z10650 | `[4200.0, 0.0, 10650.0]` | 2026-08-24 | 28226C93B9B8 | Certification verdict + 20 Hz trace sidecar, produced by this reviewed gate: canopy dy 0.0 at both points, corridor fully enumerated with zero truncation (`count_total` 105/83/62 = rows) and zero blockers, `delta_2s_xz` 3.216 m, `delta_5s_xz` 22.68 m, 65.2 m span, heading `[0.003, 1.0]`, trace integrity gates PASS, teardown verified, session release confirmed |

Measured alternates on the same NWAF concrete (drive PASS in every session,
delta_2s_xz 3.1-3.7 m across 6 sessions):

- `[4300.0, 0.0, 10500.0]` — certified by the pre-review gate; on
  re-certification the player-point canopy ray hit +1.67 m, so the
  hardened gate demoted it (fail-closed beats a remembered green).
- `[4350.0, 0.0, 10400.0]` — intermittently trips the trace cadence gate
  at its `>= 20.0` Hz boundary (sampler jitter 19.996-20.011 Hz), not
  signal loss.
- `[4600.0, 0.0, 9950.0]` — one `BushHard` at 133 m in the corridor;
  passable under the old tolerance, blocking under the current rule.

Re-certify when any of these change: map, vehicle type, game build
(compatibility drift), or the mod's spawn/control path. Do not run
`tools/g0_site_gate.py` for client-seated vehicle tests until its shared
cleanup is adapted to stop on a refused or unconfirmed exit. It delegates
teardown to `g0_abba_gate.finish_site` (`probe_candidate` in
`tools/g0_site_gate.py`), which
still attempts a forced delete after an unconfirmed exit
(`finish_site` in `tools/g0_abba_gate.py`).

## Standard test ladder (one vehicle scenario)

These ladders require a confirmed non-live profile. In live, including
live+admin, the public `object_delete` returns `vehicle_seat_unverified`
with `deleted=0` for every ID, without requesting `vehicle_telemetry` or
sending the delete. The same refusal applies when the serving daemon's
profile cannot be verified. Live forbids the client seat read
(`live_profile_refusal` in `tools/dayz_mcp/loopback.py`); the server-only
`in_vehicle=false` cannot exclude a client-owned seat (`BuildAllPlayers` in
`MCPBridge.c`), and missing
or stale polls do not prove an empty seat. Thus even an on-foot live client
cannot currently use this deletion tool. Stop on this refusal; a permitted
seat-verification channel is needed to support live deletion safely.

1. Run the canopy gate at the player point **and** at the car point, then
   `player_teleport` the driver to the surface y (mutation — hold a session
   lease). Never teleport to unverified coordinates: the vertical column,
   not just the ground, must be clear (fb-20260824-115220-1bc1).
   `player_teleport` requires a non-empty `uid` (B2): pass the uid of the
   connected player (`query_all_players`), as `tools/g0_site_gate.py` does.
2. `world_spawn` the vehicle at the site (`flags: 0`; y=0 grounds it).
3. `vehicle_prepare_fixture` (`mode: object_at`) at the real spawn position.
4. `restore_gameplay` + `vehicle_control(release=True)` (clean slate), then
   `vehicle_enter(authority="client")` and assert: `seated`, `seat == "driver"`,
   `vehicle_fixture_ready`, `is_owner` true, `is_authority_owner` false,
   `net_strategy == 2`, non-empty `owner_identity`, integer net id pair.
5. `engine_set start`; assert `engine_on_server` via `vehicle_telemetry`.
6. `vehicle_trace start` (20 Hz, 256 samples), `vehicle_control`
   throttle 1.0 with `hold_ttl_s`, page the trace live, stop the trace.
7. Judge `delta_2s_xz` / `delta_5s_xz` from S0/S2/S5 plus the trace
   integrity gates. Ownership evidence comes from the same samples.
8. Brake to a stop (`brake 1.0`, `handbrake 1.0`), `engine_set stop`.
9. Attempt `action_use ActionGetOutTransport`; the historical stand returned
   `condition_failed` (see "The exit reality"). Confirm the client exit via
   `vehicle_telemetry` (`seated=false`) before `object_delete` of the fixture.
   `vehicle_control(release=True)` only aborts the trace and clears drive-control state
   (`MCPClientBridge.c:3747-3753`); it is not a get-out. Stop the ladder on a
   refused exit, `vehicle_seat_unverified`, `vehicle_client_seated` or
   `vehicle_eject_failed`, retaining the fixture id
   for retry. After a successful deletion verify continued client polling,
   then `restore_gameplay`.
10. Release the session lease.

A vehicle field arrives only from a verb that fills it. `seated`, `seat`,
`vehicle_fixture_ready`, `engine_on_server`, `speedo_max`, `gear`,
`net_strategy`, `is_owner`, `is_authority_owner`, `owner_identity` and the net
id pair are dropped from every other verb's result (`OWNED_SCALAR_FIELDS` in
`tools/dayz_mcp/result_prune.py`; fb-20260823-130809-a412): `vehicle_telemetry`
carries all of them but `vehicle_fixture_ready`; `vehicle_enter(authority="client")` all but
`engine_on_server`, `speedo_max` and `gear`; `vehicle_enter(authority="server")` `seated` and `seat`;
`vehicle_prepare_fixture` `vehicle_fixture_ready`; `vehicle_control` only
`engine_on_server`; `engine_set` `engine_on_server` and `engine_on_client`
(the server's read and the client's local replica, with `state_confirmed`
and `server_readback` from that read). Those two replies confirm the
command reached the vehicle and are not telemetry, so read a car's gear,
speed, position and ownership with `vehicle_telemetry`, which fills them
only for a `CarScript`; a motorbike's speed is read on the server with
`players_kinematics` (the rider's `vel`). No result carries `pos_delta`: no verb fills
it (fb-20260823-141958-dde3), so displacement is the difference of two
`vehicle_telemetry` `pos_real` reads or comes from `vehicle_trace` samples. On a client-get-in-only run `query_player_state` and `query_all_players` do
not follow a client-owned car: the server-side body stays where the server
last put it, and `query_all_players` reports `in_vehicle` 0
(fb-20260823-130833-95d8, no `vehicle_enter`). After a `vehicle_enter` the
player is in the server crew; re-read the server side instead of carrying
these no-crew numbers across configurations — the server-side ladder below
ends in exactly that comparison.

Do not use [`tools/g0_abba_gate.py`](../tools/g0_abba_gate.py) as an
implementation of this ladder until its cleanup is adapted to stop on a
refused or unconfirmed exit. Its `finish_site` still sends `object_delete`
after an unconfirmed exit (`finish_site` in `tools/g0_abba_gate.py`) over raw
authenticated HTTP (`Daemon` in `tools/g0_abba_gate.py`), so the helper is not
equivalent to this recipe. The threshold judgement of step 7 (`delta_2s_xz` /
`delta_5s_xz` against the contract) lives in the site gate's `drive_metrics`,
not in the library.

## Server-side ladder (server crew, and where the replica is)

The client ladder above seats the client and never tells the server that a
crew exists. When the test target is server-side state — zones, AI, loot
writes, the `query_*` reads — run this variant instead: the client ladder
plus the server enter, ending in the comparison that answers where the
server replica is.

1. `world_spawn` the vehicle fixture at the certified site (`flags: 0`;
   y=0 grounds it), then `vehicle_prepare_fixture` (`mode: object_at`) at
   the real spawn position. Keep the registered in-session `object_id`: the
   teardown below deletes that id, and no fixture id survives the run.
2. `player_teleport` the driver to the surface y behind the canopy gate, as
   in the client ladder (with the player's `uid`, which is required).
3. `vehicle_enter` near the fixture pos, with the same `uid` (required: it
   never falls back to the first player, and a `uid` no connected player has
   answers `player_not_found`): the server half of the seat. It
   runs `StartCommand_Vehicle` (`MCPBridge.c`, in `DispatchVehicleEnter`) and
   puts the player
   in the server crew — measured in-game 2026-06-08, driver seat
   (product-spec B2). `seated=1` means the server read the player it seated
   in the driver seat of that car once the get-in ended (`IsSeatReady`). The bridge checks that each tick and
   answers `timeout` on a tick that does not read it once 5 s
   (`JOB_TIMEOUT_S`) have passed, whatever `timeout_s` is, so a `timeout` can
   still end seated: read `query_all_players` (`in_vehicle`) before retrying.
   Assert `seated` and `seat == "driver"`.
4. `vehicle_enter(authority="client")`: the client-ownership half, which `engine_set`,
   `vehicle_control` and `vehicle_trace` require and which does not place
   the player in the server crew (its description in
   `tools/dayz_mcp/server.py`). Assert the client ladder's step-4 contract.
5. `engine_set start`, then the traced `vehicle_control` run of client
   ladder steps 5-6.
6. Compare positions; never accept the two enters as proof that the server
   replica moved. Server side: `entities_query` around the last
   server-known position, or `object_inspect(object_id=<fixture id>,
   want=["inventory"])` and its `telemetry.pos`, the world position
   (`GetPosition`, `MCPBridge.c`). `bounding_center` is model-local
   (`MCPObjectInspect` in `MCPMessages.c`) and is not a position to compare.
   Client
   side: `vehicle_telemetry` `pos_real` and the `vehicle_trace` samples.
   This step checks position agreement only, not the server crew:
   `query_all_players` reports the server `in_vehicle` (`IsInTransport`,
   `MCPBridge.c`), which shows a player in a transport but neither the
   driver seat nor a settled seat.
   Record both tracks with the run id and the bridge/game version, the way
   every measurement in this file is labeled. A divergence is a result about
   that run's configuration, not noise: the frozen-replica run above
   (fb-20260824-133301-ecf5) is the standing counter-example to assuming
   the server side follows the client-owned car.
7. Tear down as the client ladder does: confirm the client exit before
   `object_delete` of the registered fixture id. `vehicle_control(release=True)`
   only clears trace/control (`MCPClientBridge.c:3747-3753`); server-visible
   occupants still go through the bridge's eject guard. Verify via telemetry
   (`seated=false`) and continued
   client polling, then `restore_gameplay` and the session release. Stop the
   ladder on `vehicle_client_seated` or `vehicle_eject_failed`; keep the
   registered fixture id for a retry after resolving the blocked exit.

## Boats (G1b run 1792c310, 2026-11-28, DayZDiag 1.30.164289)

Measured by the Auditor in one client plus one server on Chernarus
(`Boat_01_Orange`, `CivilianSedan`, PBO of main `ace3c3a`). Read, not
re-measured: the code citations are the 1.30.164289 vanilla scripts.

- **`vehicle_enter(authority="server")` seats the server's player only.** It runs
  `StartCommand_Vehicle` on the server (`DispatchVehicleEnter`) and never the
  client get-in, so for every transport the client stays on foot until
  `vehicle_enter(authority="client")` seats it. In the run, the boat's `vehicle_enter(authority="server")`
  answered `timeout` (5 s, `JOB_TIMEOUT_S`) with the player 45 m from the boat,
  and the server then read the player in the boat (`query_all_players`
  `in_vehicle` 1) while the client was not seated; the way out the run used was
  `player_kill`, `player_respawn` and `vehicle_enter(authority="client")`. The car's
  `vehicle_enter(authority="server")` seated in 1.75 s with the player 12 m away. Distance and
  transport type are confounded in that one pair, so neither is established as
  the cause of the timeout. The bridge now logs `seat dispatch ... dist_m=`
  when it starts the get-in and `seat timeout ... command= transport_match=
  getting_in= seat=` when the job ends at its deadline, and the tool's
  `timeout` message names the half state. Seat the player next to the boat
  and read both lines before reading anything into a timeout.
- **The 890 VM exceptions at `actioninput.c:895` are vanilla's, not the seat's.**
  `ToggleVehicleLightsActionInput.UpdatePossibleActions` forces the transport
  the player is in as the action target, calls `GetActions` on it and reads
  `possibleActions.Count()` before its null check
  (`actioninput.c:894-896`). `BoatScript.SetActions` (`boatscript.c:758-762`)
  registers `ActionGetInTransport` and `ActionPushBoat` only, no
  `ActionSwitchLights` (`CarScript` and `MotorbikeScript` register it), so
  `GetActions` returns a null array for a boat and the line throws once per
  frame for any player seated in one. It starts with the seat
  (03:20:50.186 against the `vehicle_enter(authority="client")` call at 03:20:50) whichever
  way the seat is made, and the addon defines no `GetActions` and no
  `ToggleVehicleLightsActionInput` override. The vanilla scripts of `164078`
  and `164200` have the same lines. The #467 description says "No `SCRIPT (E)`
  line in the server or client script logs or RPTs of the run"; that run was on
  DayZDiag 1.30.164423.89 and the statement does not reproduce on 1.30.164289,
  where `crash_<date>.log` collects the exceptions (it is the VM exception log,
  not a dump). Whether 164423 changed the vanilla lines was not checked (its
  scripts are not in the evidence). Expect the exceptions in every boat test
  on 164289 and do not count them against the addon.
- **`vehicle_prepare_fixture` takes `radius` in (0, 50].** The call
  `{"type": "CivilianSedan", "pos": [...]}` answered `bad_args` because the
  tool's default radius was 100 m and the bridge refuses an `object_at` radius
  above 50 m (`TELEMETRY_OBJECT_AT_MAX_RADIUS`). The default is 50 now, and a
  larger radius is refused by the tool with the range in the message.

## Fly or fire from a seat

`weapon_aim` and `player_look_at` refuse a seated player (`player_in_vehicle`,
`in_vehicle`). `input_trigger(kind="input")` drives UAInput actions from a
seat; `authority` picks the side that holds them. Use the side where the mod
reads the action, which is not always the one that moves the vehicle: a mod
whose vehicle the server simulates can read the keys on the pilot's client and
send them to the server itself.

- `authority="client"` (the default) holds them on the client with
  `UAInterface.SyncedOverride`, so the game's own view actions obey it, and
  fills `MCPHeldInput` there. It requires DayZDiag 1.30 (the retail client and
  `DayZServer_x64.exe` do not compile `INPUT_OVERRIDE`; the answer there is
  `input_override_unavailable`) and a PBO that announces `input_override`.
- `authority="server"` holds them only in `MCPHeldInput` on the server, for
  the player `uid` names (empty is the first player), for a mod that reads
  them there. There is no engine call, so it also
  works on `DayZServer_x64.exe` and never answers `input_override_unavailable`
  or `input_override_refused`. Only `phase="press"` (with `ttl_s`, same bounds
  as the client's) and `phase="release"`; `click` and `hold` are `bad_args`.
  It answers in the same tick with `window_active` false (`IsAppActive` is the
  client's) and needs this addon on the server too: the server of an older
  release is refused with `arg_contract_mismatch`.

If the mod reads the action on both sides, make one call per side: each side
holds its own table and releases it on its own. `restore_gameplay` is a client
command and does not reach the server's hold; on the server let `phase="release"`
or `ttl_s` end it.

### Turn the view

The game's own view actions obey the override on the client, in first person,
on foot and seated (driver or passenger of a `CivilianSedan`).
`input_trigger(kind="input", phase="hold", inputs={"UAAimRight": 0.5},
hold_s=1)` turns the view about 91 degrees in that second and stops at the
seat's view limit. `UAAimLeft` turns the other way, `UAAimUp` and `UAAimDown`
tilt up and down. On DayZDiag 1.30.164484 `UAAimRight` at 0.1, 0.5, 1.0 and 2.0
turned the camera at 18, 91, 183 and 365 degrees per second, so about 182
degrees per second per 1.0 on both axes; `UAAimUp` and `UAAimDown` at 0.3 gave
55, and nothing stays after the release. This is the route when `weapon_aim`
and `player_look_at` refuse a seated player: check `camera_get` before and
after. `UAMoveForward` and `UAGetOver` do not obey, the player neither walks
nor jumps; to move on foot there is `player_move`.

### Drive a mod's own actions

The engine does not show the override to the mod that owns the action: its
`SyncedValue` (with and without the focus check), `SyncedPress`, `SyncedHold`,
`SyncedClick`, `SyncedRelease`, `SyncedDbl` and `UAInput.Local*` readers stay
at 0 on the client and on the server, with any of the five `OverrideInputType`
values; a mod helicopter that read `SyncedValue` did not move. The mod has to
ask, and the one it can ask on both sides is this addon:

```c
static float ReadAction(Man player, string action)
{
#ifdef DAYZ_MCP_HELD_INPUT
    float held;
    if (MCPHeldInput.Get(player, action, held))
        return held;
#endif
    return player.GetInputInterface().SyncedValue(action);
}
```

The mod calls it in place of reading the key directly, and without this addon
loaded `DAYZ_MCP_HELD_INPUT` (a `defines[]` entry of the addon's `config.cpp`)
is undefined and the mod stays as it was. Then **fly a mod aircraft**: seat the
player, then `input_trigger(kind="input", phase="press",
inputs={"UAMyCollectiveUp": 1.0, "UAMyCyclicForward": 0.3}, ttl_s=5)` and
repeat the `press` with new values to move the stick (a press while a press is
held releases the actions the new map drops, gives the rest the new value and
restarts `ttl_s`). End with `input_trigger(kind="input", phase="release")`;
`restore_gameplay`, a player change or death, shutdown and the lease close also
release them, and `ttl_s` releases them on its own. The same call with
`authority="server"` is the server half, for a mod that reads its actions
there: `input_trigger(kind="input", authority="server", phase="press",
inputs={"UAMyCollectiveUp": 1.0, "UAMyCyclicForward": 0.3}, ttl_s=5)` fills
only `MCPHeldInput` for that player (`uid`, empty for the first), with no
engine override and no `SyncedOverride` call, and answers in the same tick
with `window_active` false. Repeat the `press` to move the stick and end with
`input_trigger(kind="input", authority="server", phase="release")`; `ttl_s`, a
death, the player leaving (`GetIdentity()` null), another press that drops an
action or targets another player, the server's lease close and shutdown also
release it, and `restore_gameplay` is not sent to the server.

LFHeli's OH-1 was flown with `authority="server"` on DayZDiag 1.30.164484, in
a test where the mod's reads went through the function above: it took off, kept
its height, moved forward, turned, stopped and landed whole. Between readings
of the height (`telemetry_read(mode="object_at", ...)`, about twice a second)
the collective was pressed up or down for 0.1 to 0.8 seconds (`ttl_s`), never
held. The helicopter's settings had `VerticalForceMode` and `AttitudeForceMode`
at 0, and with both at 0 LFHeli reads its axes on the server. With either at 1,
which most of its helicopters ship with since 2026-12-26, the pilot's client
reads them and sends them to the server: hold them on the client, with no
`authority`. LFHeli's HH-60G and MH-6 were flown that way on the same version
of DayZ. The HH-60G took off, stayed between 19.6 and 19.8 m, turned 66
degrees right and 62 left, moved forward at up to 18 km/h, stopped and landed
whole. The MH-6 took off, stayed between 11.2 and 12.8 m and landed whole.
Read the state of the engine and the rotor on the server: with the MH-6 still
on the ground and its engine running, the pilot's client answered 0 for both
for 75 seconds.

To **fire from a gunner's seat**, aim with the view actions above and hold the
mod's trigger: `input_trigger(kind="input", name="UAMyFire", phase="hold",
hold_s=1)`, or `phase="click"` for one shot, which holds it until the client's
`CommandHandler` has run a full tick after the press. A mod that reads its
trigger on the server needs `authority="server"`, with `press` and `release`.
In LFHeli, the HH-60G's door gun fired 14 rounds while the trigger was held
for 1.5 seconds and none before or after. The MH-6's rockets are fired from
the pilot's seat: one for one `click`, and four while the trigger was held for
3.3 seconds.

### What the answer carries

Each entry of `inputs` is `name`, `input_id` and `value` (what was asked),
plus `window_active` (`GetGame().IsAppActive()`), read while the override is
still held on the client; the server answers it false.

## Session shape

Run the whole scenario inside **one process lifetime** (managed run start,
waits, gate, teardown): daemons spawned under a harness command die with its
process tree, and an externally started daemon is not adoptable by new
clients. Reference runner: `g_protocol_run.py` (lanes archive 2026-08-24).
## Multi-agent certification (2026-08-24, bridge v9)

The canonical site's drivability was re-confirmed on the v9 bridge (PBO
`91A542E17CA91B76DFEE5AB7EE40B5C8FDAB38EA3BEAE7A4AA37A87301DE9127`) by three
independent external agents, each with a minimal brief (this document's ladder,
no other context), its own MCP client and its own session lease, sequentially
against one live game:

| agent | harness | seated | drive XZ | teardown | verdict |
|---|---|---|---|---|---|
| Grok 4.6 | grok CLI, zero native tools, MCP only | yes | 163.2 m | deleted + released | PASS |
| GPT-5.6 | codex exec | yes | 100.6 m | deleted + released | PASS |
| Ox Alpha (free) | opencode, external skills disabled | yes | 132.5 m | deleted + released | PASS |

Every lane drove `session_acquire_wait -> world_spawn -> vehicle_prepare_fixture
-> vehicle_enter(authority="client") -> engine_set -> vehicle_control -> vehicle_telemetry
-> object_anim(object_id) -> object_delete -> session_release` and emitted its
own verdict JSON. Evidence: `ma_cert_report.json` + per-lane transcripts in the
session archive.

Instrument findings the shakedown surfaced (both fixed in this tree):

- **Clearance self-collision**: the vertical clearance probe (teleport gate and
  site-gate canopy) hit the survivor already standing in the probed column
  (dy 1.671 m = player height). That signature also explains the round-13
  "canopy +1.67 m" demotion of x4300. Both probes now pass `ignore: "player"`
  with the `uid` of the player they move (#519: `ignore: "player"` without a
  `uid` is `bad_args`, and only that player is excluded; another player in
  the column is still a hit) -- the moved player is not cover.
- **Cadence boundary flake**: the 20 Hz trace sampler delivers 19.996-20.011
  effective Hz; the strict `>= 20.0` gate flaked on jitter. `MIN_EFFECTIVE_HZ`
  now carries a 0.5% allowance (19.9).

Known caveat kept honest: an `object_anim` write applies (the door visibly
moves), but the phase re-read in the same tick can lag the write. Confirm
writes with a follow-up read, not with the write reply alone. An
`object_anim` read writes nothing. Until fb-20260930-065425-8779 it did: a
read without `phase` reached the bridge as a write of phase 0, so each
follow-up read closed the door it was checking. That is what run eda91d22
(2026-09-30, DayZDiag 1.29, a bare vanilla `CivilianSedan` on asphalt,
source `DoorsDriver`) recorded: write `phase=1` replied 0, reads gave 1 at
+0.6 s and 0 at +1.2 s, and with the player 2.1 km away every read was 0.
The modded SUB_WRXSTI returning to 0 within 0.3 s (ficha df3a, 2026-09-25)
was read the same way. Neither shows a written phase that does not stay.
Measured 2026-09-30 on DayZDiag 1.29 with `vehicle_door` reads, which write
nothing: a door opened with `vehicle_door` read 1.0 throughout, but after one
`object_anim` read without `phase` (its reply was the old 1.0) it read 0.0
`closed` from +0.3 s to +3 s; a door written with `object_anim(phase=1)`
read 1.0 at +0.6 s, +1.2 s and +5 s.
The site-gate certificate for a release build is produced against that
build's PBO hash at release time.

