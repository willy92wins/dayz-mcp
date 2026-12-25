# Install DayZ-MCP with an AI agent

DayZ-MCP is an MCP server and in-game bridge mod that lets an AI agent inspect and control a local DayZ game. Everything stays on this machine: the daemon listens only on `127.0.0.1`, and setup generates a separate API key for each installation. This guide is for an AI agent installing DayZ-MCP on Windows for a person.

## What the person does

You cannot do these steps from a shell, so ask the person to handle them:

- Subscribe to the [DayZ-MCP Workshop item](https://steamcommunity.com/sharedfiles/filedetails/?id=3846741037) in Steam and wait for Steam to download it (no command can subscribe without their click). That item carries the mod the game loads: `Addons\DayZ_MCP.pbo`, `Addons\DayZ_MCP.pbo.DayZ_MCP.bisign`, `Keys\DayZ_MCP.bikey`, `mod.cpp` and `VERSION.json`.
- Have Steam with DayZ installed, a DayZ server on this same machine that they may load mods on (retail `DayZServer` works), Python 3.11 or newer, and **Claude Code or Codex** installed as a native Windows executable (`claude.exe`, `codex.exe`). Either one is enough: `dayz-mcp setup` registers every client it finds, and `--clients claude`, `--clients codex` or `--clients claude,codex` chooses explicitly. `setup` looks for both on the PATH, and a Codex installed with npm needs nothing more: it finds the `codex.exe` inside that package. A chosen client with no native executable stops with `installer_cli_missing` for its role; `--claude-exe` and `--codex-exe` pass the executable path.
- Tell you whether they keep a world of their own in that `DayZServer` folder. A game started with `dayz_test_run` uses its missions, and a world saved there by another set of mods is set aside first: `storage_1` gets another name and nothing is deleted, but their own server starts with a new world until the folder has its name back ([docs/LIMITS.md](docs/LIMITS.md), "A test run sets aside the saved world of the mission").
- Give you the path of their server profiles folder and of their client profiles folder, restart the MCP client when you ask, and start the game with the `-mod=` and `-profiles=` arguments that `setup` returns.
- Nothing else: the Python half comes from the v2.0 GitHub release (`SHA256SUMS.txt`, `dayz-mcp-requirements.txt` with hashes, `VERSION.json` and the wheel it pins), not from a clone.

## Commands

Run these from a PowerShell opened outside the MCP app's own shells (see `docs/INSTALL.md`, "Files created from the app's shells"). `<...>` stands for the person's folders; both must already exist.

The recipe is two PowerShell blocks. Each is a single execution unit, wrapped in `& { ... }` with `$ErrorActionPreference = 'Stop'` and an explicit `$LASTEXITCODE` check after every native command (`winget`, `uv`, `python`, `dayz-mcp.exe`), so it stops at the first error whether you paste the whole block into a console or save it as a `.ps1` and run it. Finishing block 1 cleanly is a condition for block 2: block 2 checks again that `uv` is on the PATH.

**Block 1 — install uv and Python 3.14.**

```powershell
$ErrorActionPreference = 'Stop'; & {
  winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements; if ($LASTEXITCODE) { throw "winget install failed (exit $LASTEXITCODE)" }
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw "uv is not on PATH in this window: open a new PowerShell window and continue with block 2." }
  uv python install 3.14; if ($LASTEXITCODE) { throw "uv python install failed (exit $LASTEXITCODE)" }
}
```

If `uv` is already installed (`Get-Command uv` finds it), skip block 1: block 2 installs Python 3.14 by itself. If block 1 stops because `uv` is not on the PATH after `winget`, open a new PowerShell window and run block 2 there: its first line checks for `uv` again and installs Python 3.14 (a no-op if block 1 already did), so it does not continue with an empty interpreter variable.

**Block 2 — download the v2.0 release assets, install into the venv and run setup.** Replace the two placeholder paths with the person's folders; block 2 strips any trailing backslash from both with `.TrimEnd('\')` before passing them to `setup` (PowerShell 5.1 drops the closing quote of `"C:\Profile With Space\client\"` and delivers `client"`, and a trailing backslash can also swallow the next argument).

```powershell
$ErrorActionPreference = 'Stop'; & {
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw "uv is not on PATH in this window: run block 1 first, or open a new PowerShell and run this block." }; uv python install 3.14; if ($LASTEXITCODE) { throw "uv python install failed (exit $LASTEXITCODE)" }
  $Dist = "$env:USERPROFILE\dayz-mcp\release\v2.0"; New-Item -ItemType Directory -Force $Dist | Out-Null
  $Assets = @{
    "SHA256SUMS.txt" = "https://github.com/willy92wins/dayz-mcp/releases/download/v2.0/SHA256SUMS.txt"
    "dayz-mcp-requirements.txt" = "https://github.com/willy92wins/dayz-mcp/releases/download/v2.0/dayz-mcp-requirements.txt"
    "VERSION.json" = "https://github.com/willy92wins/dayz-mcp/releases/download/v2.0/VERSION.json"
  }
  $Assets.GetEnumerator() | ForEach-Object { Invoke-WebRequest $_.Value -OutFile (Join-Path $Dist $_.Key) }
  $Sums = @{}; Get-Content (Join-Path $Dist "SHA256SUMS.txt") | ForEach-Object { $Hash, $Name = $_ -split '\s+', 2; $Sums[$Name] = $Hash }
  foreach ($Name in "dayz-mcp-requirements.txt", "VERSION.json") { if (-not $Sums[$Name] -or (Get-FileHash (Join-Path $Dist $Name) -Algorithm SHA256).Hash -ne $Sums[$Name].ToUpperInvariant()) { throw "SHA-256 mismatch for $Name" } }
  $Python = ([string](uv python find --managed-python 3.14)).Trim(); if ($LASTEXITCODE -or -not $Python) { throw "uv python find failed (exit $LASTEXITCODE)" }
  $Venv = "$env:USERPROFILE\dayz-mcp\venv-2.0"; & $Python -m venv --without-pip $Venv; if ($LASTEXITCODE) { throw "python -m venv failed (exit $LASTEXITCODE)" }
  uv pip install --python "$Venv\Scripts\python.exe" --link-mode=copy --require-hashes -r (Join-Path $Dist "dayz-mcp-requirements.txt"); if ($LASTEXITCODE) { throw "uv pip install failed (exit $LASTEXITCODE)" }
  if ((Get-FileHash "$Venv\Lib\site-packages\dayz_mcp\VERSION.json" -Algorithm SHA256).Hash -ne (Get-FileHash (Join-Path $Dist "VERSION.json") -Algorithm SHA256).Hash) { throw "installed VERSION.json differs from the downloaded VERSION.json" }
  $ServerProfiles = "<the person's server profiles folder>".TrimEnd('\'); if ($ServerProfiles -match '^[A-Za-z]:$') { $ServerProfiles += '\' }
  $ClientProfiles = "<the person's client profiles folder>".TrimEnd('\'); if ($ClientProfiles -match '^[A-Za-z]:$') { $ClientProfiles += '\' }
  & "$Venv\Scripts\dayz-mcp.exe" setup --json --server-profiles $ServerProfiles --client-profiles $ClientProfiles
  if ($LASTEXITCODE) { throw "dayz-mcp setup failed (exit $LASTEXITCODE); read its JSON error above" }
}
```

If the mod comes from the release's addon zip instead of the Workshop, extract its `@DayZ_MCP` folder where it will stay and add `--item "<that folder>"` to the `setup` line of block 2.

What each piece is:

- `winget install --id astral-sh.uv -e` is Astral's official Windows install of uv; nothing here pipes a remote script into `iex`. Block 1 checks that `uv` answers on the PATH after installing it and stops otherwise, telling you to open a new PowerShell and continue with block 2.
- `uv python install 3.14` fetches uv's managed CPython 3.14, the interpreter the release's `dayz-mcp-requirements.txt` was locked for. The venv is the persistent folder `%USERPROFILE%\dayz-mcp\venv-2.0`, outside any clone, and is created with Python's own `venv` module (`--without-pip`), not with `uv venv`: the `uv venv` launcher works from another directory, and a daemon started from such a venv blocks other instances.
- `SHA256SUMS.txt` lists every file of the release. The loop refuses the install when `dayz-mcp-requirements.txt` or `VERSION.json` has no entry or does not match its sha256. The wheel is not downloaded here: `dayz-mcp-requirements.txt` pins it by its release URL and sha256, and `uv pip install --require-hashes` refuses any wheel or dependency whose hash differs, or that has no hash at all; do not replace it with a plain `pip install` or `uvx`. After the install, block 2 compares `$Venv\Lib\site-packages\dayz_mcp\VERSION.json` with the downloaded `VERSION.json` (same sha256) and throws before `setup` if they differ.
- `dayz-mcp.exe setup --json` finds Steam, DayZ, the subscribed Workshop item and the profile folders unless you pass `--steam`, `--dayz`, `--item`, `--server-profiles` or `--client-profiles`. The block calls it by the venv's absolute path (`& "$Venv\Scripts\dayz-mcp.exe" setup ...`) instead of changing into `Scripts`, so it never picks up a `dayz-mcp.exe` from another folder; a non-zero exit code (including 2) stops the block after the JSON has been printed. `setup` checks the Workshop PBO's sha256 against the wheel's `VERSION.json`, writes `dayz_mcp.json` into both profile folders, pins the native CLI executables, and registers the server with the clients it finds: Claude Code, Codex, or both (`--clients` chooses). Without `--client-profiles`, `setup` writes `dayz_mcp.json` into its own default folder under `%LOCALAPPDATA%\DayZ_MCP\profiles\client`, which the game does not read: pass the person's folders. `--port`, `--instance`, `--claude-exe` and `--codex-exe` are also accepted.
- Both profile paths are stored in variables with `.TrimEnd('\')` first: PowerShell 5.1 swallows the closing quote of `"C:\Profile With Space\client\"` and passes `client"` (and a trailing backslash in the last argument can absorb the next argument), which ends in `profiles_missing` or an argument error. A drive root such as `C:\` keeps its backslash (`C:` alone would be a relative path). The same trimming applies whenever you pass those folders to `setup` by hand.

## Reading the setup result

`setup --json` prints one JSON object. With `ok` true, `mod_arg` is the `-mod=` argument for the server and the client, `server_profiles_arg` and `client_profiles_arg` are their `-profiles=` arguments, and `item`, `version`, `port`, `keyfile`, `python`, `server_name` and `registered` report what it wrote and where. Give the person `mod_arg` and `server_profiles_arg` for the server, and `mod_arg` and `client_profiles_arg` for the client. The success object also carries `dayz_test_run` and `stdio_entry`, described next.

With `ok` true, `stdio_entry` tells you which stdio process to add in an MCP client that is neither Claude Code nor Codex (Cursor, Cline and similar): `{"name": <server_name>, "command": <venv python>, "args": [...], "mcpServers": {<server_name>: {"command": ..., "args": [...]}}}`. `mcpServers` is the fragment to paste in the common client format (no `env`; the args carry the `--keyfile` path, never the key). The arguments are the ones setup registered for a supported client on this host. `setup` still requires a supported client: with neither Claude Code nor Codex installed it stops with `installer_cli_missing` for the claude role, and a run that registers no client fails with `installer_no_clients`. `stdio_entry` is for adding another client on a machine that already has one. The error JSON never carries `stdio_entry`.

With `ok` true, `dayz_test_run` is an informational report of what `dayz_test_run` would still need on this host. It never changes `ok`, never makes setup fail, and writes nothing unless you pass the project flags:

- `ready` is true only when every prerequisite below is present, the launcher registry has a `dayz-test-v1` entry whose bundle passes the read-only closure verification the tool itself uses, and (when `--project-mod` was passed) that project appears in the sealed request policy. A wheel install has no launcher, so `ready` is normally false.
- `prerequisites` checks `dayz_tools` (DayZ Tools with `Bin\AddonBuilder\AddonBuilder.exe`), `dayz_diag` (`DayZDiag_x64.exe`), `steam_client` (Steam's `steamclient.dll`), `dayz_server_missions` (the three vanilla missions under `steamapps\common\DayZServer\mpmissions`), `msvc` (MSVC x64 build tools) and `windows_sdk` (Windows 10/11 SDK). Each entry is `{"ok": bool, "path": str|null, "remedy": str|null}`: `path` is set when `ok` is true, and `remedy` is a one-sentence install hint when it is false. The probes share a 10 s global deadline; a probe that times out or fails answers `{"ok": false, "path": null, "remedy": ..., "error": "probe_timeout" | "probe_failed"}` and never changes `ok` or the exit code (a timed-out launcher probe is reported as `launcher: {"ok": false, "error": ...}`).
- `missing` lists the failed prerequisite names in order, and `next_steps` repeats their remedies and ends with how to build and register the launcher: `tools/README-mcp.md#native-launcher-host-policy`.
- `policy` reports the launcher policy file (`%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json`, or `DAYZ_MCP_LAUNCHER_POLICY` when set): `needs_project` with a `remedy` when `--project-mod` and `--project-source` were not both passed; `blocked` with the `missing` list when a path prerequisite or a project input is absent or invalid, when `mods` exists as a plain directory instead of the junction setup creates (`mods_root_junction`), or when the run workspace resources cannot be created (`dev_root_resources`); `existing` when the file was already there and was left byte-for-byte untouched; and `written` when setup created it.

With `--project-mod <Name> --project-source <dir>` (and optionally `--project-dev-root <dir>`), setup writes the launcher policy once: the project mod, source and dev root, the detected DayZDiag executable and game directory, `mission_roots` set to `DayZServer\mpmissions` with the three vanilla aliases, the Workshop item as a default base mod, and `mods` (a junction to `mods-store`), `build_temp_root` and `dev_root` under `%LOCALAPPDATA%\DayZ_MCP\`. It also creates the run workspace create-only: `dev_root\_server\profiles`, `dev_root\_client\profiles` and `dev_root\_server\serverDZ.cfg` (`allowFilePatching = 1; vppDisablePassword = 1;`), never overwriting an existing file, and links `mods\@DayZ_MCP` to the Workshop item (the `mod_roots` entry for `mods` carries `allow_root_junction: true`). The write is atomic, has no BOM, and is create-only: an existing file is never overwritten (if the temporary file cannot be removed, `policy.temp_cleanup_failed` is true). Setup's launcher query is read-only and creates no `approved-launchers.lock`. Setup does not compile or install the launcher; follow `tools/README-mcp.md#native-launcher-host-policy` once the prerequisites are present.

When `setup --json` returns exit code 2, do not treat every exit code 2 as a `missing` list. Exit code 2 means `ok` is not true: when `missing` is a non-empty list, each entry has a `code` and a `remedy` to follow before running the command again; when `missing` is empty, read `error` (`code`, and `remedy` when present) instead. A missing or outdated Workshop item is named there too (`workshop_item_missing`, `halves_mismatch`), with the item URL or the release to update.

The Workshop item lands at `<Steam>\steamapps\workshop\content\221100\3846741037` (Steam's library folder is usually `C:\Program Files (x86)\Steam`). Confirm that folder contains `Addons\DayZ_MCP.pbo`. The launch argument is `-mod=<that folder>`; `setup` returns it as `mod_arg`. If the path contains spaces, quote the whole argument (`"-mod=C:\Program Files (x86)\Steam\steamapps\workshop\content\221100\3846741037"`), never just the value. Use the same `-mod=` on the server and on the client.

If the server verifies signatures (`verifySignatures = 2`, the default on retail `DayZServer`), have the person copy `Keys\DayZ_MCP.bikey` from the Workshop item folder into the server's `keys` folder.

## Finish and verify

Ask the person to restart the MCP client, because the newly registered server appears only after a restart. Then:

- Call `session_status`: it starts the daemon and answers.
- Run the read-only doctor from the venv's `Scripts` folder: `.\dayz-mcp.exe doctor --daemon-policy normal --json`. It exits 0 when clean or warning-only, 1 when a finding has severity `FAIL` (follow its `remedy` when it has one; the others name the file, the port or the process to look at), and 2 when no stable diagnosis could be produced. If you passed `--item` to `setup`, pass the same folder here (`--item "<folder>"`): without it, doctor looks for the Workshop subscription and reports `WORKSHOP_ITEM_MISSING`. The warning `KNOWLEDGE_PACK_MISSING` is a recommendation, not a step of the installation: see the end of this section.
- With the game running with those arguments, call `bridge_status`. A game the person launched by hand is not bound to a run: its poll carries no `inst=`, its peer is `LEGACY_UNBOUND`, and `ready.ready` stays `false` with `reason` `legacy_unbound`. That is expected today and is not a failed install. Mutating calls on that peer are refused with HTTP 409 `legacy_unbound`; the hint says the poll lacks a valid `inst=` and to relaunch via `dayz_test_run`, not to mutate a hand-launched game. Binding a hand-launched game needs a run started by `dayz_test_run`, which `dayz-mcp setup` reports on (the `dayz_test_run` object and its `policy`) but does not build yet; do not expect `ready.ready` to become `true` on a hand-launched game.

Then recommend the [DayZ Modding Knowledge Pack](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack) to the person: this server drives the game, but it carries no knowledge of how to mod it. The pack is a separate download. If they want it, follow [its own steps](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack#2-how-to-use-the-skills) for the agent they use.

## Checking the installation later

From the venv's `Scripts` folder, run doctor:

```powershell
.\dayz-mcp.exe doctor --daemon-policy normal --json
```

In a clean PowerShell the `.\` prefix is required; `dayz-mcp` or `dayz-mcp.exe` without it is not found. With a mod folder that is not the Workshop subscription, add the `--item` that `setup` got. When the Workshop item and the installed wheel still match, doctor exits 0; otherwise it exits 1 when a finding has severity `FAIL` (follow its `remedy` when it has one; the others name the file, the port or the process to look at), and 2 when no stable diagnosis could be produced. The clone's development install runs the same check as `.\tools\.venv-mcp\Scripts\python.exe -m dayz_mcp.doctor --daemon-policy normal --json` (see `docs/INSTALL.md`).

## Updating from an earlier version

Each version has its own venv (`%USERPROFILE%\dayz-mcp\venv-<version>`), so the earlier one stays as it was. An agent that is connected to dayz-mcp cannot finish its own update: its own client has to be closed. Prepare block 2 from "## Commands" above with the person's folders filled in, give it to the person with these steps, and let them run it in a normal PowerShell window.

1. **The mod first.** 1.6 was not on the Workshop: have the person subscribe to the item now and leave `--item` out of block 2. If they prefer the release zip, put the folder of the new zip in place of the old one and keep `--item`; close DayZ first, because a running DayZ locks `Addons\DayZ_MCP.pbo`. From 2.0 on, Steam updates the item by itself. `halves_mismatch` names the half that is behind (`direction: item_behind` is the mod; `item_ahead` is the wheel).
2. **Close DayZ and every client that has dayz-mcp** (Claude Code, Codex), then wait until the daemon has ended. This PowerShell lists it (two processes: the venv's python and its child, and `-m dayz_mcp --daemon` is passed together by the daemon's own argv), and an empty answer means it has ended:

   ```powershell
   Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" | Where-Object CommandLine -match '-m dayz_mcp --daemon' | Format-List ProcessId, CommandLine
   ```

   It ends by itself after 30 minutes without use (`idle_timeout_s`, 1800 s by default). To end it sooner, do this only with no DayZ of dayz-mcp open: read the command line of each process it lists first (`--port` and `--instance` say which installation it belongs to; another installation has a daemon of its own), then stop only that one:

   ```powershell
   Stop-Process -Id <ProcessId>,<ProcessId>
   ```

3. **Run block 2** in a normal PowerShell window, with the same `--port` and `--instance` as the first time, if they were used, and `--item` only if the mod still comes from a zip. The key, the port and both `dayz_mcp.json` files stay as they are. While anything of dayz-mcp is still running, `setup` answers exit code 2 with `runs_backup_gate_failed` and changes nothing: close it and run the block again.
4. **Open the client, call `session_status`, and run doctor**, as in a new installation.
5. **Removed tools.** Prompts, scripts and lists of allowed tools that name a tool removed in 2.0: "Removed (breaking)" in [CHANGELOG.md](CHANGELOG.md#removed-breaking) lists the 26 and what replaces each one.
6. **Going back** works with nothing of dayz-mcp running: run the `setup` of the old venv with the mod of that version in its place. Delete the folder of the old venv only when the new one works.

## Development install from a clone

The clone path (`install-mcp.ps1 -Register`, `P:`, DayZ Tools and AddonBuilder, the Knowledge Pack) remains for development. It is described in [docs/INSTALL.md](docs/INSTALL.md), "Install from a clone", with the clone quickstart in [QUICKSTART.md](QUICKSTART.md).
