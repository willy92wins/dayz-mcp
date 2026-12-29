# DayZ-MCP

**An MCP server that puts an agent's hands on a running DayZ: build a mod, launch the
game, put the world into a state, act, and read back what the engine did — 104 typed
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

The 104 tools are also useful one at a time — spawn a car and read its telemetry, grab a
frame, raycast a placement, record a 20 Hz drive trace as a regression fixture. The
full surface is in [the tool reference](docs/TOOLS.md).

## Recommended: add the DayZ Modding Knowledge Pack

DayZ-MCP gives an agent hands in the game. It does not teach it to mod. For the
complete setup, install the [DayZ Modding Knowledge Pack](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack)
next to it. It is our other repository: playbooks for Enforce Script, configs, models,
vehicles, animation and UI, and offline tools such as a script linter. With both, the
agent knows how to write a change and can check it in the running game.

- **In Claude Code** the pack is one skill, `dayz`. Its README has
  [the steps to install it](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack#2-how-to-use-the-skills),
  and what to do in other agents. Its `dayz-mcp-verify` playbook drives this server.
- **In any MCP client** this server can also look up the pack's classes and methods by
  name, with the file and line the pack cites for each one. Run `python -m dayz_mcp.knowledge_pack install`
  with the Python of the server's environment (it needs Git), then call
  `dayz_knowledge_prepare` once and `dayz_knowledge_find` to search. The clone installer
  runs the first command for you.

The pack is optional. Without it, only the three `dayz_knowledge_*` tools have nothing
to read.

## Related: DayZ Sandbox

[DayZ Sandbox](https://github.com/willy92wins/dayz-sandbox) is another of our projects: a
free cinema studio for DayZ on your own PC, for Chernarus. You build a scene in the browser,
put it in the game, shoot it and repeat it, and an AI agent can edit the same scene. It is a
separate program: neither of the two needs the other, and both can be installed on the same
PC, because they use different ports. The download includes its mods.

## Requirements

- Windows, with DayZ, DayZ Tools and DayZ Server installed from Steam (the server talks to
  `DayZDiag_x64`; a run loads the vanilla missions of DayZ Server, a free tool in the Steam library).
- DayZ 1.30 (1.30.164484).
- Python **3.11 or newer**.
- **Claude Code or Codex**, installed as a native Windows executable
  (`claude.exe`, `codex.exe`). The Workshop + release install (`dayz-mcp setup`)
  registers whichever of the two it finds: either one is enough, or both. The
  `--clients claude`, `--clients codex` and `--clients claude,codex` options
  choose explicitly. The clone installer described below registers whichever
  client it finds too, but it writes no daemon authority record: there the
  daemon still requires a Claude Code registration, and also the Codex one when
  `~/.codex/config.toml` exists (see
  [the provenance note](docs/INSTALL.md#partial-registrations-and-the-provenance-gate)).
- A DayZ server you are allowed to run mods on. The daemon binds `127.0.0.1` only,
  on the same machine as the game it drives: there is no remote mode.

## Install

Subscribe to the [DayZ-MCP Workshop item](https://steamcommunity.com/sharedfiles/filedetails/?id=3846741037)
for the mod; the Python half comes from the v2.0 GitHub release as a wheel
installed with `uv` into a persistent venv outside any clone, finished with
`dayz-mcp.exe setup --json`. [llms-install.md](llms-install.md) has the exact
commands for a person or an AI agent, and [QUICKSTART.md](QUICKSTART.md) is the
short form. To update an installed copy from an earlier version, see
[Updating from an earlier version](llms-install.md#updating-from-an-earlier-version).

### Development install from a clone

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
traps — are in [the install reference](docs/INSTALL.md). The clone quickstart is
in [QUICKSTART.md](QUICKSTART.md).

## First run

With the release wheel installed and the client restarted, the agent starts the game
itself. It calls `list_projects` for the projects the launcher policy holds
(`MyFirstMod` on a fresh install), then `dayz_test_run` with one of them and
`mode="all"`; while that run is up, `bridge_status` answers `ready.ready` true with
`server_peer.last_poll_age_s` under a second or two, and then `query_all_players` and
`logs_since` show something. Ask before the first start: the game opens on the
person's screen, and with another DayZ open `dayz_test_run` refuses at once, with
`retail_quarantine` for a retail DayZ and `takeover_required` (or `run_protected`)
for another session's run; with `on_busy="queue"` it waits in the shared queue for the
box to be free instead.

`bridge_status` is the check. When `ready.ready` is false, `ready.reason` names the
cause: `no_run` (no server seen), `server_poll_stale` (mod loaded but not polling —
check `dayz_mcp.json` landed in the profiles folder the server actually uses),
`legacy_unbound` (a game launched by hand with the `-mod=` and `-profiles=`
arguments that `dayz-mcp setup --json` prints: its poll has no `inst=`, so it is not
bound to a run, and calls that read or change the game are refused; start it with
`dayz_test_run` instead), or
`version_mismatch` (the game loaded another version of the mod than the wheel expects:
run `dayz-mcp setup --json` again and follow its `remedy`, then start the run with
`dayz_test_run`).

## Report a problem

Bugs go to [the issue tracker](https://github.com/willy92wins/dayz-mcp/issues); the
bug report form lists what to attach. Bring the output of `doctor` and, for a call
that failed, the tool with its arguments and the whole answer. `pipeline_feedback`
only writes in the inbox of that PC: nothing of it is sent to anybody.

## Where everything lives

| Was in this README | Now |
|---|---|
| The development loop as tools, `server_only_mods`, camera paths, the 104-name tool list | [docs/TOOLS.md](docs/TOOLS.md) |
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
