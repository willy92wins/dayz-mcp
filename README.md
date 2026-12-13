# DayZ-MCP

**An MCP server that puts an agent's hands on a running DayZ: build a mod, launch the
game, put the world into a state, act, and read back what the engine did — 102 typed
tools, server-authoritative, no keyboard, no OCR.**

Two things fall out of that, and both are new for this game:

- **The autonomous mod-development loop closes.** Editing Enforce Script, `config.cpp`
  and models is file work; packing a PBO is a command. What could not be automated was
  the part that decides whether the change actually works — getting the game up with
  the mod loaded, putting a player, a vehicle or an object into the exact situation the
  change is about, and reading the result. That step was a human at the client.
  DayZ-MCP makes it tool calls: an agent can now change, build, run, measure and fix a
  mod on its own.
- **An agent can run a server.** The same verbs that set up a test scene are the ones
  an event director or an admin needs: see every player, teleport one, spawn or remove
  something, change time and weather, message everyone, watch the log, wait for a
  condition — all through `MissionServer`, all serialized behind one daemon with leases
  and an audit trail. Point an agent at a server and it can *operate* it, not just
  query it.

The 102 tools are also useful one at a time — spawn a car and read its telemetry, grab a
frame, raycast a placement, record a 20 Hz drive trace as a regression fixture. The
full surface is in [the tool reference](docs/TOOLS.md).

## Requirements

- Windows, with DayZ and DayZ Tools installed (the server talks to `DayZDiag_x64`).
- DayZ 1.30 (v1.6 is verified on 1.30.164289).
- Python **3.11 or newer**.
- **Claude Code or Codex**, installed as a native Windows executable. The
  installer registers whichever it finds. A Codex-only host registers but the
  daemon's provenance check still requires a Claude Code registration, so see
  [the provenance note](docs/INSTALL.md#partial-registrations-and-the-provenance-gate).
- A DayZ server you are allowed to run mods on. The daemon binds `127.0.0.1` only,
  on the same machine as the game it drives: there is no remote mode.

## Install

Without a clone: subscribe to the [DayZ-MCP Workshop item](https://steamcommunity.com/sharedfiles/filedetails/?id=3846741037) and follow [llms-install.md](llms-install.md), which an AI agent can run end to end — uv, the hash-pinned `dayz-mcp-requirements.txt` of the GitHub release, and `dayz-mcp setup --json` for the registration and the launch arguments. The rest of this section is the clone path.

From a clone, in `tools`:

```
.\install-mcp.ps1 -Register
```

It creates `tools\.venv-mcp`, installs the pinned dependencies plus this package,
generates an API key, writes the client configuration, and registers `dayz-mcp` with
Claude Code, Codex, or both — by default, every client it finds. `-Clients claude`,
`-Clients codex` or `-Clients claude,codex` selects explicitly; the run says which
clients it registered and which it skipped, and why. It refuses only when no client is
installed, or when a client you named in `-Clients` is not:
`registration check failed for Codex: command missing` (or the Claude equivalent).
The pre-check uses `claude` / `codex.cmd`; registration then needs the native
`claude.exe` / `codex.exe`, and a selected client without one refuses with
`installer_cli_not_native_exe`. The `claude mcp add` / `codex.cmd mcp add` lines it
prints are only for doing it by hand (`tools/install-mcp.ps1`).

To pin the native executables yourself and register through the Python installer,
from `tools`:

```
python install_mcp.py --pin-clis
```

Then re-register from the repository root:
`python tools/install_mcp.py --register`. That command is also the one to use
when a registration already exists: it refuses to drop options the
registration carries unless `--allow-option-removal` is passed.
`-ReplaceExistingRegistration` is the other way — it lets the script remove and
replace the current registration.

The installer registers every client with `--supervised`, so `server_reload` and
the lease survive a worker recycle. The installer's `--pin-clis` selection and
the full host setup — server config, profiles, storage
([docs/STORAGE_RECOVERY.md](docs/STORAGE_RECOVERY.md)), the Steam and app-shell
traps — are in [the install reference](docs/INSTALL.md). The five steps from a
fresh clone are in [QUICKSTART.md](QUICKSTART.md).

## First run

Once your server is running with the PBO loaded, ask the agent for
`bridge_status`. `ready: true` with `server_peer.last_poll_age_s` under a second or
two means the tools are live — try `query_all_players`, then `logs_since`. If it is
not ready, `reason` names the cause: `no_run` (no server seen), `server_poll_stale`
(mod loaded but not polling — check `dayz_mcp.json` landed in the profiles folder the
server actually uses), or `version_mismatch` (repack the PBO).

## Where everything lives

| Was in this README | Now |
|---|---|
| The development loop as tools, `server_only_mods`, camera paths, the 102-name tool list | [docs/TOOLS.md](docs/TOOLS.md) |
| Install details, pinning, the supervisor, run modes, pre-flight host checks, Steam and app-shell traps, tests | [docs/INSTALL.md](docs/INSTALL.md) |
| Engine-native control, the two halves, leases, security model | [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md) |
| In-game numbers, what this cannot do and why, what is still untested | [docs/LIMITS.md](docs/LIMITS.md) |
| The step-by-step install | [QUICKSTART.md](QUICKSTART.md) and [llms-install.md](llms-install.md) |
| Everything else | [docs/README.md](docs/README.md), the reference index |

## Two halves

| | |
|---|---|
| [`addon/`](addon/) | The in-game bridge, in Enforce Script. A `modded class MissionServer` that dispatches commands on `OnUpdate` and answers over HTTP. Build it into a PBO, or run it with file patching. Tracked in git; the development tree sparse-excludes it, so it exists in a full clone but not in every checkout. |
| [`tools/`](tools/) | The Python MCP server, its installer, and the offline gates. |

The mod **pulls** commands and **pushes** results; the Python side is a passive
endpoint. The control model, leases and the driving exception are in
[docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md).

## Licence

MIT — see [LICENSE](LICENSE).

DayZ is a trademark of Bohemia Interactive. This project is not affiliated with or
endorsed by Bohemia Interactive, and ships none of their game data.
