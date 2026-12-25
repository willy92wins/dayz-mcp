---
name: dayz-test-run
description: "Use when starting, reattaching, stopping, or closing a DayZ test run on the shared DayZ test box, managing session leases, or handling a busy box and FIFO queue."
---

# DayZ Test Run Protocol

Follow this sequence whenever you launch, adopt, stop, or hand off a DayZ test run on the shared box. Read references/box-queue.md before retrying a busy box or interpreting `queue_offer` refusals. This protocol needs a tool pack that exposes `dayz_test_run`, `dayz_test_close` and `dayz_test_stop`; the `admin` pack does not, and calling them there returns `Unknown tool`, so report that instead of improvising.

## Standard Cycle

1. Check `session_status` first to inspect `box.occupied`, active runs, `available_for`, and `blocked_on`.
2. Release any held lease with `session_release` before calling `dayz_test_run`; lease ownership during launch is internal to `dayz_test_run`.
3. Call `dayz_test_run(project, mode, ...)` with `on_busy="queue"` when the box may be busy.
   - `mode="server"` or `mode="all"` must omit `run_id`.
   - `mode="client"` requires `run_id` to reattach only the client without rebooting the server (unless `connect_host` is a non-loopback host).
   - `build=false` never builds even with `clean=true`; `pack_only=true` requires `build=true`. Every call without `preflight=true` opens DayZ, also with `build=true` and `pack_only=true`; `pack_only` only skips binarization. AddonBuilder keeps its working copy between builds; with `build=true` and `clean=false` the tool empties it by itself when it holds a script or a configuration the build would not write, and any other deleted or renamed file (a texture, a model, a sound) still needs `clean=true`.
   - `preflight=true` validates the request without taking the box; success is advisory and does not reserve the box.
4. Adopt the ownerless `RUNNING_IDLE` run with `session_acquire_wait` (this grants your lease and reports `adopted_run`; with several idle runs it reports `multiple_idle_runs` and adopts none).
5. Verify `bridge_status` reports `ready: true` before mutating tools. If not ready, read `reason` (for example `no_run`, `binding_not_ready`, `server_poll_stale` or `version_mismatch`; treat any other reason as not ready too). `server_process_stuck`, `server_process_gone`, `client_process_stuck` and `client_process_gone` mean that the run's own process sits on an engine error box or no longer exists: read `server_peer.process` / `client_peer.process` (`title`, `text`, `error_dump`, `hint`), do not wait for it, and stop the run with `dayz_test_stop(run_id=...)`. A `wait_for` of `players_at_least`, `players_at_most` or `entity_state` reads the server, so only the two server reasons end it at its first probe, with that text and hint; look for a dead client in `bridge_status`. For `mode="all"`, wait for a player with `wait_for(condition="players_at_least", value=1)`.
   - A `wait_for` that runs out its budget is a `wait_for_timeout` tool error, not a result: it carries `satisfied: false` and `observed`, `probes`, `last_error` and `scanned` as JSON after the code. Treat it as a failure of the test, not as a passed step. Pass `on_timeout="return"` only for a bounded pause or a negative check, where the unsatisfied answer is the point.
6. Keep the lease alive across long pauses (TTL is 120 s; heartbeat every 45 s with `session_heartbeat`). Mutating bridge calls, `dayz_test_run`, `dayz_test_stop`, `session_heartbeat`, and `wait_for(file_matches)` renew; pure reads and `session_status` do not. A heartbeat only extends a lease while there is real work or human input: after about 30 minutes of an idle run the renewal is refused and the lease lapses, so do not rely on heartbeats to hold an idle run.
7. Shut down cleanly when done:
   - For orderly teardown and valid RPT exit metrics, call `dayz_test_close` while still holding the lease. If the reply carries `stop_required=true`, release the lease and fall back to `dayz_test_stop`.
   - For forced termination (or cancelling a `STARTING` launch), call `session_release` if holding a lease, then `dayz_test_stop(run_id)`. `dayz_test_stop` kills processes directly (`exit_metrics_valid` is false).
8. Release the lease with `session_release` as soon as exclusive work ends. Releasing leaves a live run as `RUNNING_IDLE`; it never stops DayZ.
9. Run `session_status` before handoff and document any degraded close (`cleanup_degraded` or remaining runs).

## Mod Adapter Recipe: LFHeli Crash

LFHeli (`tools/dayz_mcp/adapters/lfheli.json`) reads `$profile:LFHeli\force_crash` once, 800 ms after each helicopter's EEInit, and only on a DIAG build.

1. With the lease held, call `profile_file(mode="write", path="LFHeli/force_crash", content="1")` before the `world_spawn` of the helicopter: one that already exists never reads it.
2. Spawn it with `world_spawn`, then `wait_for(condition="log_matches", pattern="[LFHELI-CRASH]")`.
3. Read the crash sidecar with `profile_file(mode="list", path="LFHeli/crash")` and then `mode="read"`; `LFHeli/crash/0_0_0_0.json` is always refused.

A restart that keeps storage_1 and the profile is `dayz_test_stop` followed by `dayz_test_run` with the same `project` and mods. Pending: not yet measured.

## Hard Rules

- Acquire a lease before mutating the world or managing owned runs, and release it immediately when the exclusive sequence ends.
- Never kill DayZ processes directly from a shell; always use the lifecycle guard (`dayz_test_close` / `dayz_test_stop`).
- Never close or kill a foreign run, never delete `m1.espera`, and never ask the user whether to close someone else's run.
- A running retail client (`DayZ_x64.exe` / `DayZ_BE.exe`) blocks launches with `retail_quarantine`; close retail DayZ first.
- When the box is occupied, wait in the FIFO via `dayz_test_run(..., on_busy="queue")` instead of polling for gaps; follow the retry classification and 1800 s monotonic deadline in references/box-queue.md.
