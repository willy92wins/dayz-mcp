# Install DayZ-MCP with an AI agent

DayZ-MCP is an MCP server and in-game bridge mod that lets an AI agent inspect and control a local DayZ game. Everything stays on this machine: the daemon listens only on `127.0.0.1`, and `setup` generates a separate API key for each installation. This guide is for an AI agent (Claude Code or Codex) installing DayZ-MCP on Windows for a person.

## What the person does

You cannot do these steps from a shell, so ask the person to handle them:

- Subscribe to the [DayZ-MCP Workshop item](https://steamcommunity.com/sharedfiles/filedetails/?id=3846741037) in Steam and wait for Steam to download it (no command can subscribe without their click).
- Have Steam with DayZ installed, a DayZ server on this same machine that they may load mods on (retail `DayZServer` works), and Claude Code installed as a native Windows executable: `setup` refuses with `installer_cli_missing` without one. Codex is optional: when neither a Codex CLI nor `~/.codex/config.toml` is present, `setup` registers Claude only; when that config file exists it needs the Codex CLI too, because the daemon's provenance check reads both (see "Partial registrations and the provenance gate" in [docs/INSTALL.md](docs/INSTALL.md#partial-registrations-and-the-provenance-gate)).
- Restart the MCP client when you ask, and start the game with the launch arguments `setup` prints.

No repository clone and no pre-installed Python are needed. The clone path and the host traps are in [docs/INSTALL.md](docs/INSTALL.md).

## Commands

```powershell
winget install --id astral-sh.uv -e
$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path', 'User'); uv python install 3.14 --no-bin --no-registry
$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path', 'User'); & (uv python find --managed-python 3.14) -c "import os, subprocess, sys; subprocess.run([os.path.realpath(sys.executable), '-m', 'venv', '--without-pip', sys.argv[1]], check=True)" "$env:LOCALAPPDATA\DayZ_MCP\venv-1.6"
$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path', 'User'); uv pip install --python "$env:LOCALAPPDATA\DayZ_MCP\venv-1.6\Scripts\python.exe" --link-mode=copy --require-hashes -r https://github.com/willy92wins/dayz-mcp/releases/download/v1.6/dayz-mcp-requirements.txt
& "$env:LOCALAPPDATA\DayZ_MCP\venv-1.6\Scripts\dayz-mcp.exe" setup --json
```

Run the first line only if `uv` is not already on `PATH`. The next three lines first add the user `PATH` to the shell's own: `winget` puts `uv` on the user `PATH`, and the shell you run commands in may still have the `PATH` it had before.
The virtual environment is created from the real path of uv's Python rather than with `uv venv`, because the `python.exe` that `uv venv` makes is a launcher that runs from another folder: the daemon cannot tell which instance that process belongs to, so while it runs, any other DayZ-MCP daemon on the machine waits 30 s and exits (`tools/dayz_mcp/identity_migration.py`, `tools/dayz_mcp/daemon.py`). `uv python find` prints a junction to the version folder, not the folder itself, so this line resolves the real path before it creates the venv. The daemon also refuses an interpreter whose path passes through a link or a junction (`daemon_python_not_approved`, exit code 78), and `--no-bin --no-registry` keep that Python off `PATH` and out of the Windows registry. `--link-mode=copy` copies the files instead of hard-linking them to uv's cache, so changing one in the venv does not change the cache.
The requirements file pins the wheel and every dependency by hash, so if even one byte changes, `uv` installs nothing.
The venv folder carries the release version (`venv-1.6` for this release), so an upgrade runs the same commands with the new version into a new folder.

## Reading the setup JSON

When `dayz-mcp setup --json` exits `0` with `ok: true`, give the launch details to the person:

- `mod_arg` is the `-mod=` argument for both the server and the client; if the path contains spaces (the default Steam library path does), quote the whole argument (`"-mod=..."`), never just the value.
- `server_profiles_arg` and `client_profiles_arg` are the `-profiles=` arguments whose folders contain `dayz_mcp.json`.
- `registered` lists which MCP clients now have the server (`server_name`) registered.
- If the server verifies signatures (`verifySignatures = 2`, the default on retail `DayZServer`), have the person copy `Keys\DayZ_MCP.bikey` from the Workshop item folder into the server's `keys` folder.

`setup` writes only `url`, `key` and `pollHz` into each `dayz_mcp.json`; it does not write an `instance` field (see the limitation below).

An exit code 2 means `ok` is not true. When `missing` is a non-empty list, each entry has a `code` and a `remedy`: follow the `remedy` and run the `setup --json` line again. When `missing` is empty, read `error` instead (its `code`, and its `remedy` when present).

## Limitation in v1.6: a hand-started game stays legacy_unbound

The in-game bridges add `inst=` to their polls only when `dayz_mcp.json` contains a non-empty `instance` field (`addon/scripts/5_Mission/MCPBridge.c`, `MCPClientBridge.c`). In v1.6 nothing in this no-clone recipe writes that field: `setup` writes `url`, `key` and `pollHz` only (`tools/install_mcp.py`, `config_payload`), and `doctor` only checks the installation. A server and client the person starts by hand with the printed `-mod=` and `-profiles=` arguments therefore poll without `inst=`; the daemon classifies both peers `LEGACY_UNBOUND`, `bridge_status` returns `ready.ready: false` with `reason: legacy_unbound`, and mutations are refused with 409 `legacy_unbound`.

The only v1.6 code that writes `instance` into the profile is the lifecycle launch preparation (`tools/dayz_mcp/loopback.py`, `ServerState.prepare`, called while `dayz_test_run` starts a run). That path needs a repository clone, the machine-local `dayz-test-v1` native launcher and its `launcher-policy.json` project; this no-clone recipe does not install or register any of them, and v1.6 has no `setup` or `doctor` flag that adds `instance`. Do not report the bridge as ready after this recipe on v1.6. The clone path in [docs/INSTALL.md](docs/INSTALL.md) reaches `ready: true` by starting the game through `dayz_test_run` so both profiles carry `instance`.

## Finish and verify

Ask the person to restart the MCP client, because the newly registered server appears only after a restart. Once the game is running with those arguments, call `session_status`, which starts the daemon, and then `bridge_status`. On v1.6, with a game started by hand using the profiles `setup` wrote, expect `ready.ready: false` and `reason: legacy_unbound`: that is the limitation above, not a failed setup, and this no-clone installation stops at the Python half and the MCP registration. A `ready.ready: true` bridge needs the clone path and a `dayz_test_run` launch; otherwise do not tell the person the bridge is ready.

## Checking the installation later

From the venv's `Scripts` folder (`$env:LOCALAPPDATA\DayZ_MCP\venv-1.6\Scripts`), run `.\dayz-mcp.exe doctor --daemon-policy normal --json` to check whether the Workshop item and the wheel still match. In a clean PowerShell the `.\` prefix is required: `dayz-mcp` or `dayz-mcp.exe` without it is not found. When they do not match, each finding carries a `remedy` that says what to do.
