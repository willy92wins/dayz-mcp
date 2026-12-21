# DayZ MCP PBO performance evidence

Keep three kinds of results separate: offline checks, isolated DayZDiag
measurements, and measurements from a representative dedicated server.
None of them alone certifies a production deployment. Record whether the
work runs on the client, the server, only when diagnostics are enabled,
or only in packaging tools.

## Before measuring

Use only an authorized, isolated installation and synthetic inputs. Pin
the baseline and candidate commits and record the actual loaded PBO hashes.
Use the same engine build, host, mission, dependencies, input schedule and
profiler settings for both. Record the measured window and actual profiled
frames, rather than total game frames. If normal variation is comparable to
the apparent improvement, repeat the unchanged build before attributing it
to the patch.

| Scope | Paired workload | What must stay the same | What to compare |
| --- | --- | --- | --- |
| Dedicated server | Idle with diagnostics disabled; then the same ordinary mission start, update window and shutdown | Callback order, normal defaults and teardown; no effect on existing servers | Observed work per eligible update and frame-time distribution. The server owner must include the core bridge, not just the mission wrapper. |
| Client chat | Equal counts of ordinary valid lines and ordinary lines split at a multibyte boundary, as separate runs | Displayed text, sequence/order, and existing cut and retention behavior | Copy/append work per observed event and timing; do not report the result as server performance. |
| Opt-in diagnostics | Disabled first; separately replay the same diagnostic sample schedule and one ordinary enrol/stop transition | Disabled behavior, sample order and cadence | Reads/allocations per eligible tick or sample. Label diagnostic-only costs. |
| Packaging | Compare artifacts from the same expected source tree | Dependencies, entry inventory, prefix and module registration | Artifact size and verification time, not server frame time. |

Normalize counts to the same opportunities. For example, 3,600 calls
over 3,600 updates and 1,800 calls over 1,800 updates are both one
call per update. A missing row in the
[DayZ script profiler top tables](https://community.bistudio.com/wiki/DayZ:Diag_Menu#Script_profiler_UI)
is unobserved, not zero. Native calls are included in the containing
script time and are not listed separately.

Record commit and PBO hash, role, scenario, actual opportunities and
profiled frames, profiler settings, before/after counts and times, and
whether the parity checks passed. Call the result inconclusive if the
workloads differ, key rows cannot be observed, or behavior changed.
For a dedicated-server claim, include native dedicated-server results
for the exact candidate and review by the server owner before release.
The client and offline rows cannot substitute for that evidence.
