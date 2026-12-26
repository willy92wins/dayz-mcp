# Quickstart

Install DayZ-MCP from the Steam Workshop item and the v2.0 GitHub release, in
five steps, and check the installation and connectivity from your agent. An AI agent
can follow [llms-install.md](llms-install.md), which carries the exact commands;
this page is the short form. The clone (development) path is in
[Development install from a clone](#development-install-from-a-clone) below and
in [docs/INSTALL.md](docs/INSTALL.md).

Everything else in this repo is optional until this works.

**You need** Windows, DayZ, DayZ Tools and DayZ Server from Steam (the last two are
free tools of the Steam library; a run loads the vanilla missions of DayZ Server),
Python **3.11 or newer**, and a DayZ server you may load mods on. DayZ Tools is
needed to build mods. The daemon binds `127.0.0.1` and drives a game on the same
machine; there is no remote mode.

You also need **Claude Code or Codex** installed as a native Windows executable
(`claude.exe`, `codex.exe`). Either one is enough: `dayz-mcp setup` registers
every client it finds, and `--clients claude`, `--clients codex` or
`--clients claude,codex` chooses explicitly. A chosen client with no native
executable stops with `installer_cli_missing` for its role.

**1 — Subscribe to the mod.** In Steam, subscribe to the
[DayZ-MCP Workshop item](https://steamcommunity.com/sharedfiles/filedetails/?id=3846741037)
and wait for the download. Steam puts it under
`<Steam>\steamapps\workshop\content\221100\3846741037`, with `Addons\DayZ_MCP.pbo`
inside. If the server verifies signatures (`verifySignatures = 2`, the default on
retail `DayZServer`), copy `Keys\DayZ_MCP.bikey` from that folder into the
server's `keys` folder.

**2 — Install uv and the v2.0 release** into a persistent venv outside any clone.
The two `## Commands` blocks in [llms-install.md](llms-install.md) are the full
recipe: block 1 installs uv from winget and Python 3.14; block 2 downloads the
release assets with `SHA256SUMS.txt` checked, creates the venv with Python's `venv`
module, runs `uv pip install --require-hashes`, compares the installed
`VERSION.json` and runs `dayz-mcp.exe setup --json`. Each block stops at the first
error.

**3 — Run setup** from that venv's `Scripts` folder with the person's folders.
Strip a trailing backslash from both paths first (`.TrimEnd('\')`): PowerShell 5.1
drops the closing quote of `"C:\Profile With Space\client\"` and passes `client"`,
which ends in `profiles_missing` or an argument error. A drive root such as `C:\`
keeps its backslash, because `C:` alone is a relative path.
```powershell
$ServerProfiles = "<server profiles>".TrimEnd('\'); if ($ServerProfiles -match '^[A-Za-z]:$') { $ServerProfiles += '\' }
$ClientProfiles = "<client profiles>".TrimEnd('\'); if ($ClientProfiles -match '^[A-Za-z]:$') { $ClientProfiles += '\' }
.\dayz-mcp.exe setup --json --server-profiles $ServerProfiles --client-profiles $ClientProfiles
```
It checks the Workshop PBO against the wheel's `VERSION.json`, writes
`dayz_mcp.json` into both folders, pins the native CLIs and registers the server.
Its JSON returns `mod_arg`, `server_profiles_arg` and `client_profiles_arg`.
It also returns `stdio_entry` (`name`, `command`, `args` and the ready-to-paste
`mcpServers` fragment) for MCP clients other than Claude Code and Codex such as
Cursor or Cline: the process is the one setup registered, and its args carry the
keyfile path, never the key. Setup still requires a supported client: with neither
installed it stops with `installer_cli_missing` for the claude role, and a run
that registers no client fails with `installer_no_clients`; the entry adds
another client on a machine that already has one.
It also returns the `dayz_test_run` object (`ready`, `build_ready`, `launcher`
with `kind`/`ok`/`projects` and `error`/`remedy` when it is not ok,
`prerequisites` with `ok`/`path`/`remedy` and `error` when a probe timed out
or failed, `missing`, `next_steps`, `policy`); those checks run under a 10 s
global deadline and never change `ok`. Without a compiled launcher registry
beside the package (a wheel install), setup itself prepares the Python
launcher: with no project flags and no policy it creates the starter mod
`MyFirstMod` in `%USERPROFILE%\DayZ_MCP\projects\MyFirstMod`, writes
`%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json` (`written`; `existing` or
`updated` when the file is already there; `blocked` with a `remedy` when a
path prerequisite or the policy is not right), puts `mods`, `build-temp` and
the dev root under `%USERPROFILE%\DayZ_MCP\`, links `@DayZ_MCP` into `mods`,
creates `@<mod>\Addons` in the mods store and installs or repairs the launcher
bundle on every run (the Python launcher does not approve each program that a
child loads; the compiled launcher's debugger gate does). Pass
`--project-mod <Name> --project-source <dir>`
(optionally `--project-dev-root <dir>`) to use your own project instead; a
second such call adds another project (`updated`, previous file kept as
`launcher-policy.json.previous`). A compiled launcher registry beside the
package still wins, and then building and registering the compiled launcher is
a separate step:
[tools/README-mcp.md#native-launcher-host-policy](tools/README-mcp.md#native-launcher-host-policy).

**4 — Check the installation.** Restart the MCP client after it succeeds: the
server is registered only after a restart, and the tools answer only there. Call
`session_status` (it starts the daemon and answers) and run the read-only doctor
from the venv's `Scripts` folder:
`.\dayz-mcp.exe doctor --daemon-policy normal --json`. This does not read live game
state.

**5 — Start the game and check it.** Call `list_projects` to see the policy's
projects (`MyFirstMod` on a fresh install), then `dayz_test_run` with one of them and
`mode="all"`. The game opens on the person's screen, so ask before the first start.
The first game on a PC can also bring up a Windows question about letting
`DayZDiag_x64.exe` use the network: the person answers it, because until then that
window keeps DayZ from coming to the front and captures can be black.
With another DayZ open the call refuses at once: `retail_quarantine` for a retail
DayZ, `takeover_required` for another session's run (or `run_protected` when no
session owns it). `on_busy="queue"` waits in the shared queue for the box to be free
instead, up to 600 s; it does not wait for this session's own run, so stop that one
first. Once the run is up, `bridge_status` reports `ready.ready` true with the server
peer polling; try `query_all_players`, then `logs_since`, to show something.

Starting the game by hand with the `-mod=` and `-profiles=` arguments that `setup`
returns (quote the whole argument if the path has spaces:
`"-mod=C:\Program Files (x86)\Steam\steamapps\workshop\content\221100\3846741037"`)
is only good for looking at it yourself. It is not bound to a run, so `bridge_status`
reports `ready.ready` false with `reason` `legacy_unbound`, calls that read the game
(such as `query_all_players`) answer `not_ready`, `logs_since` only reads the logs of a
run, and calls that change something are refused with `legacy_unbound`. That is
expected — relaunch it through `dayz_test_run`.
Other reasons are `no_run` (no server seen), `server_poll_stale` (mod loaded but not
polling — check `dayz_mcp.json` landed in the profiles folder the server
actually uses) and `version_mismatch` (the Workshop item and the wheel are
different releases; run `setup --json` again and follow its `remedy`). To load the
addon only on the server, see [docs/SERVERMOD.md](docs/SERVERMOD.md) (`-serverMod=`).

To update an installed copy from an earlier version, see
[Updating from an earlier version](llms-install.md#updating-from-an-earlier-version).
To remove it from the PC, see [Removing it](llms-install.md#removing-it).

**Recommended next:** install the
[DayZ Modding Knowledge Pack](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack).
This server drives the game; the pack tells the agent how to write the mod. See
[the README](README.md#recommended-add-the-dayz-modding-knowledge-pack).

## Development install from a clone

The clone path builds the Python environment from the checkout and the addon
from `addon/` with DayZ Tools; it is the development route. The reference is
[docs/INSTALL.md](docs/INSTALL.md). Five steps, from a fresh clone to an agent
reading live state out of your server.

**You need** Windows, DayZ, DayZ Tools **and** DayZ Server from Steam (the last two
are free tools of the Steam library; a run loads the vanilla missions of DayZ
Server), Python **3.11 or newer**, and a DayZ server you may load mods on.

You also need **Claude Code or Codex** installed as a native Windows
executable. `.\install-mcp.ps1 -Register` registers every client it finds;
`-Clients claude`, `-Clients codex` or `-Clients claude,codex` selects
explicitly. It refuses with `registration check failed for Codex: command
missing` (or the Claude equivalent) only when a client you named is not
installed, and with `installer_no_clients` when none is. A client it does not
register is printed with the reason. The pre-check uses `claude` / `codex.cmd`;
registration then needs the native `claude.exe` / `codex.exe` (`install_mcp.py`).
Without those you get `installer_cli_not_native_exe`. The `claude mcp add` /
`codex.cmd mcp add` lines the installer prints are only for doing it by hand
(`tools/install-mcp.ps1`). This is the clone installer, which writes no daemon
authority record: its daemon still requires a Claude Code registration, and also
the Codex one when `~/.codex/config.toml` exists (see
[docs/INSTALL.md](docs/INSTALL.md#partial-registrations-and-the-provenance-gate)).

AddonBuilder also needs the **Visual C++ runtimes**. Without any of them it
dies with `System.BadImageFormatException: Could not load file or assembly
'SteamHelper.dll' ... (0x800700C1)` (exit `-532462766`) before packing
anything. Steam ships the installers under
`<Steam>\steamapps\common\Steamworks Shared\_CommonRedist\vcredist\{2010,2012,2013,2019}`,
but only runs them the first time a game is launched from its UI; on a clean
machine, run those installers yourself first.

**GitHub Release variant (historical).** Do not use the v1.5 addon zip on a current
(2.0) clone: that zip ships `bridge_version` 12, and this tree expects 13, so
`bridge_status` stays `ready: false` (`version_mismatch`). The v1.5 zip is only
valid after `git checkout v1.5`, or pack the PBO from this clone (step 3).
A labelled historical file from that release is
[VERSION.json](https://github.com/willy92wins/dayz-mcp/releases/download/v1.5/VERSION.json)
(v1.5; not an install recipe). The Python half of the clone path is still the
checkout; the v2.0 release also carries the wheel and `dayz-mcp-requirements.txt`
for the install above.

**1 — Map the work drive.** DayZ Tools resolve addon sources through `P:\`, and
`$PBOPREFIX$` is read relative to it. Point it at the folder *containing* `addon`:
```powershell
subst P: "C:\path\to\the\clone"
```

**2 — Install.** Creates `tools\.venv-mcp`, installs three pinned dependencies, generates
an API key, writes `dayz_mcp.json` into that profiles folder (the bridge reads it as
`$profile:dayz_mcp.json`), and registers the server with your MCP client:
```powershell
cd tools
.\install-mcp.ps1 -ServerProfiles "C:\path\to\your\server\profiles" -Register
```

`-Register` adds `dayz-mcp` for the clients it finds, and that path does not
remove an existing name. If a selected client already has it, or the name
appears before the add, the script stops. Re-register from this directory with
`python install_mcp.py --register` (it refuses to drop options the
registration already carries unless `--allow-option-removal` is passed), or
pass `-ReplaceExistingRegistration` to remove and replace it with the script.

`-Register` resolves the native executable of every client it registers.
On a host with only one of them, it registers that one and says so. To choose
explicitly, pass `-Clients claude`, `-Clients codex` or
`-Clients claude,codex`. If a client you named is missing you get
`registration check failed for <client>: command missing`; if no client is
installed, `installer_no_clients`. To decide the pin yourself instead, from
this directory:
```powershell
python install_mcp.py --pin-clis --clients claude --claude-exe "C:\path\to\claude.exe"
python install_mcp.py --server-profiles "C:\path\to\your\server\profiles" --register
```
If a `codex` CLI or a Codex config appears later, `--register` refuses with
`installer_cli_missing` until you pin again with `--codex-exe`. An installed
(wheel) `dayz-mcp doctor` then reports Codex as `CLI_NOT_PINNED`; from this
editable checkout `doctor` does not use the pinned CLIs: it checks the Codex
registration through the `codex` on `PATH`.

**3 — Pack the addon** into `<DayZ>\!Workshop\@DayZ_MCP\Addons\DayZ_MCP.pbo`. Set
`DAYZ_TOOLS_PATH` if DayZ Tools are not under `C:\Program Files (x86)`; the script names
every path it tried before failing. The script packs the git-tracked `addon/` of the
commit named by `-Ref` (default `HEAD`) through a stage folder under
`P:\temp\dayz-pack-stage`, so commit first, because uncommitted edits and untracked files
are not packed. `-Source <folder>` packs a plain folder instead and copies every file
except editor backups and Markdown:
```powershell
.\pack-addon.ps1 -ModName DayZ_MCP
```

**4 — Load it.** Add `-mod=<DayZ>\!Workshop\@DayZ_MCP` to your existing server command
line. Nothing else changes. Retail works for everything here; `DayZDiag_x64.exe` is only
needed if you want `-filePatching`. If the path contains spaces (the default
Steam location does), quote **the whole argument**, never just the value:
`"-mod=C:\Program Files (x86)\Steam\steamapps\common\DayZ\!Workshop\@DayZ_MCP"`.
To load the addon only on the server instead, see
[docs/SERVERMOD.md](docs/SERVERMOD.md) (`-serverMod=`).

**5 — Ask the agent for `bridge_status`.** A run started by `dayz_test_run` reports
`ready: true` with `server_peer.last_poll_age_s` under a second or two — try
`query_all_players`, then `logs_since`. A game launched by hand is not bound to a
run: it reports `ready: false` with `reason` `legacy_unbound`. If it is not ready,
`reason` names the cause: `no_run` (no server seen), `server_poll_stale` (mod
loaded but not polling — check `dayz_mcp.json` landed in the profiles folder the
server actually uses), `legacy_unbound` (hand-launched game, not bound to a run),
or `version_mismatch` (repack the PBO).

For lease cadences (heartbeat 45 s vs TTL 120 s) and coordination details, see [tools/README-mcp.md#lease-cadences](tools/README-mcp.md#lease-cadences).

If you need the installer `--client` on stdin/stdout instead of the host MCP channel, spawn that registered process (plan B) and close it at handoff: [tools/README-mcp.md#host-vsock-failure-official-stdio-plan-b](tools/README-mcp.md#host-vsock-failure-official-stdio-plan-b). Host-only policy (when a host transport is dead for the rest of a session) lives in the host runbook, not here.

The installation steps above need no compiler. With no `approved-launchers.json`
beside the package, `setup` creates the starter project and the launcher policy
and installs the Python launcher bundle, so `dayz_test_run` can start the game
without building anything; its `launcher` field says whether that bundle
verifies. A compiled native launcher is optional and still takes the separate
step in
[tools/README-mcp.md#native-launcher-host-policy](tools/README-mcp.md#native-launcher-host-policy)
and [docs/INSTALL.md](docs/INSTALL.md); wherever its registry exists it always
wins over the Python launcher. [docs/README.md](docs/README.md)
indexes the run modes, the security model, the tool surface and what this project
cannot do.

## Troubleshooting

**Packing must not need Steam open.** `pack-addon.ps1` passes
`-toolsDirectory=<DayZ Tools root>` to AddonBuilder itself, so packing works
from a session that cannot see a running Steam (SSH, a service, another
logon session). If your copy of the script does not do that yet and
AddonBuilder logs `[ERROR]: DayZ Tools path is unknown, Steam must be running
or specify -toolsDirectory.` and exits 0 without writing the PBO, pass the
argument manually as a workaround: add
`-toolsDirectory=<DayZ Tools folder>` (the folder containing
`Bin\AddonBuilder\AddonBuilder.exe`) to the AddonBuilder invocation. Writing
the `HKCU\Software\Bohemia Interactive\Dayz Tools` registry key does not fix
this on its own.

**Interrupted install.** If another program edits the `dayz-mcp` entry while
`--register` runs, the installer keeps that edit and stops with
`registration_rollback_preserved_foreign_edit`; later runs stop with
`registration_preserved_foreign_edit` until you decide. Remove the entry
(`claude mcp remove -s user dayz-mcp`, `codex mcp remove dayz-mcp`; a named
instance uses its own name) or put back the registration you had before, then
run the install again: it releases that attempt's journals and registers.
If another program edits a *different* key of the same config file while the
installer writes the tool timeouts, that edit is kept too and the run stops
with `registration_host_config_foreign_edit`; nothing was overwritten and no
journal is left, so simply run the install again.
`registration_recovery_conflict` means an interrupted run left a journal that
no longer matches the files or the registration, and nothing was overwritten.
Its remedy says which case applies: remove the changed entry and put back the
previous registration in the other client; or, for a journal of an older
installer or another server name, resolve that install (removing an entry does
not release it); otherwise put everything back to what that install recorded.
