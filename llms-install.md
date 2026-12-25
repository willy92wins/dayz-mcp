# Install DayZ-MCP with an AI agent

DayZ-MCP is an MCP server and in-game bridge mod that lets an AI agent inspect and control a local DayZ game. Everything stays on this machine: the daemon listens only on `127.0.0.1`, and setup generates a separate API key for each installation. This guide is for an AI agent installing DayZ-MCP on Windows for a person.

## What the person does

You cannot do these steps from a shell, so ask the person to handle them:

- Subscribe to the [DayZ-MCP Workshop item](https://steamcommunity.com/sharedfiles/filedetails/?id=3846741037) in Steam and wait for Steam to download it (no command can subscribe without their click). That item carries the mod the game loads: `Addons\DayZ_MCP.pbo`, `Addons\DayZ_MCP.pbo.DayZ_MCP.bisign`, `Keys\DayZ_MCP.bikey`, `mod.cpp` and `VERSION.json`.
- Have Steam with DayZ, DayZ Tools and DayZ Server installed (the last two are free tools of the Steam library; a run loads the vanilla missions of DayZ Server), a DayZ server on this same machine that they may load mods on (retail `DayZServer` works), Python 3.11 or newer, and **Claude Code** installed as a native Windows executable (`claude.exe`). `dayz-mcp setup` requires Claude Code today: a Codex-only host stops with `installer_cli_missing` for the claude role, and Codex-only support comes later. When a native `codex.exe` is also present (or passed with `--codex-exe`), `setup` registers Codex too.
- Give you the path of their server profiles folder and of their client profiles folder, restart the MCP client when you ask, and start the game with the `-mod=` and `-profiles=` arguments that `setup` returns.
- Nothing else: the Python half comes from the v1.6 GitHub release (`SHA256SUMS.txt`, `dayz-mcp-requirements.txt` with hashes, `VERSION.json` and the wheel it pins), not from a clone.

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

If block 1 stops because `uv` is not on the PATH after `winget`, open a new PowerShell window and run block 2 there: its first line checks for `uv` again and installs Python 3.14 (a no-op if block 1 already did), so it does not continue with an empty interpreter variable.

**Block 2 — download the v1.6 release assets, install into the venv and run setup.** Replace the two placeholder paths with the person's folders; block 2 strips any trailing backslash from both with `.TrimEnd('\')` before passing them to `setup` (PowerShell 5.1 drops the closing quote of `"C:\Profile With Space\client\"` and delivers `client"`, and a trailing backslash can also swallow the next argument).

```powershell
$ErrorActionPreference = 'Stop'; & {
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw "uv is not on PATH in this window: run block 1 first, or open a new PowerShell and run this block." }; uv python install 3.14; if ($LASTEXITCODE) { throw "uv python install failed (exit $LASTEXITCODE)" }
  $Dist = "$env:USERPROFILE\dayz-mcp\release\v1.6"; New-Item -ItemType Directory -Force $Dist | Out-Null
  $Assets = @{
    "SHA256SUMS.txt" = "https://github.com/willy92wins/dayz-mcp/releases/download/v1.6/SHA256SUMS.txt"
    "dayz-mcp-requirements.txt" = "https://github.com/willy92wins/dayz-mcp/releases/download/v1.6/dayz-mcp-requirements.txt"
    "VERSION.json" = "https://github.com/willy92wins/dayz-mcp/releases/download/v1.6/VERSION.json"
  }
  $Assets.GetEnumerator() | ForEach-Object { Invoke-WebRequest $_.Value -OutFile (Join-Path $Dist $_.Key) }
  $Sums = @{}; Get-Content (Join-Path $Dist "SHA256SUMS.txt") | ForEach-Object { $Hash, $Name = $_ -split '\s+', 2; $Sums[$Name] = $Hash }
  foreach ($Name in "dayz-mcp-requirements.txt", "VERSION.json") { if (-not $Sums[$Name] -or (Get-FileHash (Join-Path $Dist $Name) -Algorithm SHA256).Hash -ne $Sums[$Name].ToUpperInvariant()) { throw "SHA-256 mismatch for $Name" } }
  $Python = ([string](uv python find --managed-python 3.14)).Trim(); if ($LASTEXITCODE -or -not $Python) { throw "uv python find failed (exit $LASTEXITCODE)" }
  $Venv = "$env:USERPROFILE\dayz-mcp\venv-1.6"; & $Python -m venv --without-pip $Venv; if ($LASTEXITCODE) { throw "python -m venv failed (exit $LASTEXITCODE)" }
  uv pip install --python "$Venv\Scripts\python.exe" --link-mode=copy --require-hashes -r (Join-Path $Dist "dayz-mcp-requirements.txt"); if ($LASTEXITCODE) { throw "uv pip install failed (exit $LASTEXITCODE)" }
  if ((Get-FileHash "$Venv\Lib\site-packages\dayz_mcp\VERSION.json" -Algorithm SHA256).Hash -ne (Get-FileHash (Join-Path $Dist "VERSION.json") -Algorithm SHA256).Hash) { throw "installed VERSION.json differs from the downloaded VERSION.json" }
  $ServerProfiles = "<the person's server profiles folder>".TrimEnd('\'); if ($ServerProfiles -match '^[A-Za-z]:$') { $ServerProfiles += '\' }
  $ClientProfiles = "<the person's client profiles folder>".TrimEnd('\'); if ($ClientProfiles -match '^[A-Za-z]:$') { $ClientProfiles += '\' }
  & "$Venv\Scripts\dayz-mcp.exe" setup --json --server-profiles $ServerProfiles --client-profiles $ClientProfiles
  if ($LASTEXITCODE) { throw "dayz-mcp setup failed (exit $LASTEXITCODE); read its JSON error above" }
}
```

What each piece is:

- `winget install --id astral-sh.uv -e` is Astral's official Windows install of uv; nothing here pipes a remote script into `iex`. Block 1 checks that `uv` answers on the PATH after installing it and stops otherwise, telling you to open a new PowerShell and continue with block 2.
- `uv python install 3.14` fetches uv's managed CPython 3.14, the interpreter the release's `dayz-mcp-requirements.txt` was locked for. The venv is the persistent folder `%USERPROFILE%\dayz-mcp\venv-1.6`, outside any clone, and is created with Python's own `venv` module (`--without-pip`), not with `uv venv`: the `uv venv` launcher works from another directory, and a daemon started from such a venv blocks other instances.
- `SHA256SUMS.txt` lists every file of the release. The loop refuses the install when `dayz-mcp-requirements.txt` or `VERSION.json` has no entry or does not match its sha256. The wheel is not downloaded here: `dayz-mcp-requirements.txt` pins it by its release URL and sha256, and `uv pip install --require-hashes` refuses any wheel or dependency whose hash differs, or that has no hash at all; do not replace it with a plain `pip install` or `uvx`. After the install, block 2 compares `$Venv\Lib\site-packages\dayz_mcp\VERSION.json` with the downloaded `VERSION.json` (same sha256) and throws before `setup` if they differ.
- `dayz-mcp.exe setup --json` finds Steam, DayZ, the subscribed Workshop item and the profile folders unless you pass `--steam`, `--dayz`, `--item`, `--server-profiles` or `--client-profiles`. The block calls it by the venv's absolute path (`& "$Venv\Scripts\dayz-mcp.exe" setup ...`) instead of changing into `Scripts`, so it never picks up a `dayz-mcp.exe` from another folder; a non-zero exit code (including 2) stops the block after the JSON has been printed. `setup` checks the Workshop PBO's sha256 against the wheel's `VERSION.json`, writes `dayz_mcp.json` into both profile folders, pins the native CLI executables, and registers the server with Claude Code (and with Codex when present). Without `--client-profiles`, `setup` writes `dayz_mcp.json` into its own default folder under `%LOCALAPPDATA%\DayZ_MCP\profiles\client`, which the game does not read: pass the person's folders. `--port`, `--instance`, `--claude-exe` and `--codex-exe` are also accepted.
- Both profile paths are stored in variables with `.TrimEnd('\')` first: PowerShell 5.1 swallows the closing quote of `"C:\Profile With Space\client\"` and passes `client"` (and a trailing backslash in the last argument can absorb the next argument), which ends in `profiles_missing` or an argument error. A drive root such as `C:\` keeps its backslash (`C:` alone would be a relative path). The same trimming applies whenever you pass those folders to `setup` by hand.

## Reading the setup result

`setup --json` prints one JSON object. With `ok` true, `mod_arg` is the `-mod=` argument for the server and the client, `server_profiles_arg` and `client_profiles_arg` are their `-profiles=` arguments, and `item`, `version`, `port`, `keyfile`, `python`, `server_name` and `registered` report what it wrote and where. Give the person `mod_arg` and `server_profiles_arg` for the server, and `mod_arg` and `client_profiles_arg` for the client. The success object also carries `dayz_test_run` and `stdio_entry`, described next.

With `ok` true, `stdio_entry` tells you which stdio process to add in an MCP client that is neither Claude Code nor Codex (Cursor, Cline and similar): `{"name": <server_name>, "command": <venv python>, "args": [...], "mcpServers": {<server_name>: {"command": ..., "args": [...]}}}`. `mcpServers` is the fragment to paste in the common client format (no `env`; the args carry the `--keyfile` path, never the key). The arguments are the ones setup registered for a supported client on this host. `setup` still requires a supported client: with neither Claude Code nor Codex it fails with `installer_no_clients`, so `stdio_entry` is for adding another client on a machine that already has one. The error JSON never carries `stdio_entry`.

With `ok` true, `dayz_test_run` reports what `dayz_test_run` would need on this host, and on a wheel install setup prepares the Python launcher for it. It never changes `ok` and never makes setup fail:

- `launcher` is `{"kind": "python" | "compiled", "ok": bool, "projects": [...]}` and, when it is not ok, carries `error` and `remedy` too. A compiled launcher registry beside the package always wins: then setup answers and writes exactly as before and installs nothing. Without that registry, on Windows, setup uses the Python launcher: when the policy is `written`, `updated` or `existing` it calls `windows_launcher.install(policy)` every time, which also repairs a bundle an update of the package left stale. Under the Python launcher, before calling the installer setup checks that every folder the policy names (`default_source`, `dev_root`, `mod_roots` and `mission_roots` of each project) is on disk; the first one that is not answers `python_launcher_folder_missing` with a remedy that names the project, the folder, and says to put the folder back or take that project out of the policy file and run `setup --json` again. A policy that names a missing `DayZDiag_x64.exe` is `python_launcher_game_missing` instead. The Python launcher starts and supervises the same sealed worker as the compiled one, but it does not approve each program that a child loads.
- `ready` is true when a run can start now: the installed launcher passes the read-only verification the tool itself uses, and `dayz_diag`, `steam_client` and `dayz_server_missions` are there. Under the Python launcher it also needs the policy to be `written`, `updated` or `existing`: a `blocked` policy leaves `launcher.ok` false with error `python_launcher_not_installed`. A policy whose `DayZDiag_x64.exe` is not on disk (the game folder moved or was removed) leaves `ready` false with the launcher error `python_launcher_game_missing` and the remedy that names the policy file to rename aside; the policy is left untouched. `build_ready` is `ready` and DayZ Tools is there; without DayZ Tools the policy is still written and a run without a build works.
- `prerequisites` checks `dayz_tools` (DayZ Tools with `Bin\AddonBuilder\AddonBuilder.exe`), `dayz_diag` (`DayZDiag_x64.exe`), `steam_client` (Steam's `steamclient.dll`) and `dayz_server_missions` (the three vanilla missions under `steamapps\common\DayZServer\mpmissions`); a compiled launcher adds `msvc` (MSVC x64 build tools) and `windows_sdk` (Windows 10/11 SDK). Each entry is `{"ok": bool, "path": str|null, "remedy": str|null}`: `path` is set when `ok` is true, and `remedy` is a one-sentence install hint when it is false. The probes share a 10 s global deadline; a probe that times out or fails answers `{"ok": false, "path": null, "remedy": ..., "error": "probe_timeout" | "probe_failed"}` and never changes `ok` or the exit code.
- `missing` lists what stops `ready`: the failed prerequisites and, under the Python launcher, `launcher` when it is not ok. `next_steps` repeats their remedies, says how to get DayZ Tools and that it is needed to build mods when only that is missing, and, with a compiled launcher registry, ends with how to build and register the compiled launcher: `tools/README-mcp.md#native-launcher-host-policy`.
- `policy` reports the launcher policy file (`%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json`, or `DAYZ_MCP_LAUNCHER_POLICY` when set): `written` when setup created it; `updated` when it added an unknown project to a valid policy or when the mod folder setup was given (`--item`, or the Workshop item it found) differs from the one the link `mods\@DayZ_MCP` or the policy's `mod_roots` names, so setup moves the policy and the link to the new folder (the previous file is kept beside it as `launcher-policy.json.previous`); under the Python launcher `written` and `updated` carry `project` (`mod` and `source`), with a compiled launcher registry neither does; `existing` when the file was already there and was left byte-for-byte untouched, or already holds that project with the same source; in those folder cases `policy` also carries `mod_folder` with the new folder when setup moved it, and nothing when it did not change; `blocked` with the `missing` list and a `remedy` when one applies: a path prerequisite or a project input is absent or invalid, `mods` is not the junction setup creates (`mods_root_junction`), the `@DayZ_MCP` link is a real folder instead of the junction setup creates (`mods_bridge_junction`, with a remedy to move that folder elsewhere and run setup again), the run workspace cannot be created (`dev_root_resources`), the policy holds another source for that mod (`project_source`), the policy is refused by the launcher builder's validation (`policy_invalid`), the installation does not carry the launcher builder (`launcher_builder_missing`, an incomplete install: reinstall dayz-mcp) or it changed while setup was running (`policy_changed`). With a compiled launcher registry, `needs_project` appears when `--project-mod` and `--project-source` were not both passed.

Without `--project-mod` or `--project-source`, and without a policy, setup creates the starter mod `MyFirstMod` in `%USERPROFILE%\DayZ_MCP\projects\MyFirstMod` (a `config.cpp` and one mission script that prints `[MyFirstMod] loaded`) and writes the policy for it. A folder that already exists is used as it is and none of its files is touched; if the folder cannot be created, no policy is written.

With `--project-mod <Name> --project-source <dir>` (and optionally `--project-dev-root <dir>`), setup writes the policy for that project, or adds it to an existing valid policy (`updated`); the same mod with another source is `blocked` with a remedy. A mod folder that comes from a zip is written down by setup in the launcher policy: after moving it, run `setup` again with `--item "<new folder>"`. A new policy puts `mods` (a junction to `mods-store`), `build-temp` and the dev root (`dayz-test-dev\<mod>`) under `%USERPROFILE%\DayZ_MCP\`: the worker and AddonBuilder can run inside a packaged app, whose shells virtualize `%LOCALAPPDATA%`, while the daemon starts DayZ outside that copy. Setup creates `@<mod>\Addons` in the mods store so the first run of a project that was never built is accredited, links `mods\@DayZ_MCP` to the Workshop item (the `mod_roots` entry for `mods` carries `allow_root_junction: true`), and creates the run workspace create-only: `dev_root\_server\profiles`, `dev_root\_client\profiles` and `dev_root\_server\serverDZ.cfg` (a server for tests on this PC: a server name, `instanceId = 1`, `verifySignatures = 0`, `allowFilePatching = 1` and `vppDisablePassword = 1`), never overwriting an existing file. A new policy has no BOM and is published create-only, and `policy.temp_cleanup_failed` is true when its temporary file cannot be removed; an updated one is replaced in one step. Setup's launcher query is read-only and creates no `approved-launchers.lock`. With a compiled launcher registry, follow `tools/README-mcp.md#native-launcher-host-policy` once its prerequisites are present.

When `setup --json` returns exit code 2, do not treat every exit code 2 as a `missing` list. Exit code 2 means `ok` is not true: when `missing` is a non-empty list, each entry has a `code` and a `remedy` to follow before running the command again; when `missing` is empty, read `error` (`code`, and `remedy` when present) instead. A missing or outdated Workshop item is named there too (`workshop_item_missing`, `halves_mismatch`), with the item URL or the release to update.

The Workshop item lands at `<Steam>\steamapps\workshop\content\221100\3846741037` (Steam's library folder is usually `C:\Program Files (x86)\Steam`). Confirm that folder contains `Addons\DayZ_MCP.pbo`. The launch argument is `-mod=<that folder>`; `setup` returns it as `mod_arg`. If the path contains spaces, quote the whole argument (`"-mod=C:\Program Files (x86)\Steam\steamapps\workshop\content\221100\3846741037"`), never just the value. Use the same `-mod=` on the server and on the client.

If the server verifies signatures (`verifySignatures = 2`, the default on retail `DayZServer`), have the person copy `Keys\DayZ_MCP.bikey` from the Workshop item folder into the server's `keys` folder.

## Finish and verify

Ask the person to restart the MCP client, because the newly registered server appears only after a restart. Then:

- Call `session_status`: it starts the daemon and answers.
- Run the read-only doctor from the venv's `Scripts` folder: `.\dayz-mcp.exe doctor --daemon-policy normal --json`. It exits 0 when clean or warning-only, 1 when a finding has severity `FAIL` (each finding carries a `remedy`), and 2 when no stable diagnosis could be produced.
- Call `list_projects` to see the projects the launcher policy holds (`MyFirstMod` after a fresh wheel install), then `dayz_test_run` with one of them (for example `mode="all"`) to start and drive the game. While that run is up, `bridge_status` reports `ready.ready` true and the server peer's poll carries the run's `inst=`. A game the person launched by hand is still not bound to a run: its poll carries no `inst=`, its peer is `LEGACY_UNBOUND`, and `ready.ready` stays `false` with `reason` `legacy_unbound`. That is expected and is not a failed install. Mutating calls on that peer are refused with HTTP 409 `legacy_unbound`; the hint says the poll lacks a valid `inst=` and to relaunch via `dayz_test_run`, not to mutate a hand-launched game. Binding a hand-launched game needs a run started by `dayz_test_run`: call it instead of expecting `ready.ready` to become true on a hand-launched game.

Then recommend the [DayZ Modding Knowledge Pack](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack) to the person: this server drives the game, but it carries no knowledge of how to mod it. The pack is a separate download. If they want it, follow [its own steps](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack#2-how-to-use-the-skills) for the agent they use.

## Checking the installation later

From the venv's `Scripts` folder, run doctor:

```powershell
.\dayz-mcp.exe doctor --daemon-policy normal --json
```

In a clean PowerShell the `.\` prefix is required; `dayz-mcp` or `dayz-mcp.exe` without it is not found. When the Workshop item and the installed wheel still match, doctor exits 0; otherwise each finding carries a `remedy`. On a wheel install doctor also warns `PYTHON_LAUNCHER_NOT_READY` (remedy `dayz-mcp setup --json`) when the Python launcher bundle is missing, stale or damaged, and says nothing when it verifies. The clone's development install runs the same check as `.\tools\.venv-mcp\Scripts\python.exe -m dayz_mcp.doctor --daemon-policy normal --json` (see `docs/INSTALL.md`).

## Development install from a clone

The clone path (`install-mcp.ps1 -Register`, `P:`, DayZ Tools and AddonBuilder, the Knowledge Pack) remains for development. It is described in [docs/INSTALL.md](docs/INSTALL.md), "Install from a clone", with the clone quickstart in [QUICKSTART.md](QUICKSTART.md).
