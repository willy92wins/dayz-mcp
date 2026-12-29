# DayZ-MCP stdio wrapper

## Requirements

- Python 3.11 or newer on the host.
- Bridge tools require a running DayZ instance. Managed test instances can be queued and controlled directly with `dayz_test_run` and `dayz_test_stop`; existing external harnesses remain compatible.
- The bridge still authenticates with an API key in the query string because DayZ `RestContext.SetHeader()` cannot send arbitrary headers. Bind remains `127.0.0.1`.

## Install

From `tools/`:

```text
python install_mcp.py --pin-clis
python install_mcp.py
```

`--pin-clis` records native x64 `claude.exe` / `codex.exe` under `%LOCALAPPDATA%\DayZ_MCP\security\` (override with `DAYZ_MCP_SECURITY_DIR`). It is required before `python install_mcp.py --register` for a client that command does not itself receive as `--claude-exe` / `--codex-exe`; one client is enough. `install-mcp.ps1 -Register` does not call `claude mcp` or `codex mcp` itself: after its own checks it runs the venv Python with `install_mcp.py --register`, the executables it selected and `--clients`, and `--allow-option-removal` only when an existing registration is being replaced. That invocation pins the executables and then registers under the installer lock and journal. A `.cmd` shim is not a pin target.

The installer creates `.venv-mcp`, installs `mcp==1.27.2`, generates `.dayz_mcp.key` if missing, writes sample `dayz_mcp.json` files under `_mcp_config`, and prints both registration commands:

- Claude: `--client --client-platform claude`
- Codex: `--client --client-platform codex`
- Claude lists every tool before the lease, because Claude Code does not re-list after `tools/list_changed`: `--client-platform claude` is enough. `-ClaudeNoProgressiveDisclosure` (PowerShell) and `--claude-no-progressive-disclosure` (Python) are still accepted and add `--no-progressive-disclosure`, whose full list is now the default for Claude. Codex keeps the compact pre-lease list (the session and lifecycle tools plus the reads that need no lease) and is sent `tools/list_changed` when a lease is granted, released, or found expired or lost. The list does not gate calls: a tool it leaves out still runs when called by name, and lease-gated tools still refuse to run without a lease.
- `--tool-pack admin` (or `DAYZ_MCP_TOOL_PACK=admin`) lists a fixed catalog of 22 live-admin tools, the same before and after the lease and without progressive disclosure, for small local models on hosts that do not re-list. It replaces listing all tools with `--no-progressive-disclosure` on such hosts. Working assumption D7: the catalog fits in 5000 tokens at most. With any `--tool-pack`, the tools it leaves out are removed from the registry, so calling one by name returns `Unknown tool`; that removal is not daemon authorization, which still gates calls (for example the lease) for the tools that remain registered. Under `admin`, `player_heal`, `player_godmode`, `player_teleport` and `notify_players` require a non-empty `uid`: a call without one is rejected with `uid_required` before anything is dispatched, instead of falling back to the first player. Under `admin`, `notify_players` reaches every connected player with `uid: "all"`. In every pack, with or without `admin`, `player_teleport`, `player_heal`, `player_godmode`, `inventory_give`, `loadout_apply`, `loadout_clear`, `vehicle_enter` and client `inventory_move` refuse an empty, blank (whitespace only) or missing `uid` with `bad_args` (`player_kill` always did; under `--tool-pack admin` the `uid_required` code from the admin check takes precedence where it applies); `notify_players` keeps its empty-uid broadcast outside `admin`, and the reads keep their empty-uid form. `inventory_move` with `authority=server` accepts an empty `uid` for any world-to-world shape; when the item or the target hangs from a player the daemon cannot see it, and the bridge answers `uid_required` instead of resolving the first human. Known limit: a uid of only zero-width characters (for example `\u200b`) counts as non-empty and ends as `player_not_found`. Working assumptions D1, D4 and D7.

It mutates the Claude and Codex MCP registrations only when run with `--register` (including when `install-mcp.ps1 -Register` delegates to that command). Registration is one transaction: remove-then-add under the installer lock and journal, and it verifies every registered configuration uses client mode, the expected platform, the same port/keyfile, and no `--embedded` flag. A failure prints a named token such as `registration_busy`, `registration_journal_invalid` or `registration_would_drop_options`.

To seed real DayZ profile/mission config, pass the directories explicitly:

```text
python install_mcp.py --server-profiles "C:\path\server_profiles" --client-profiles "C:\path\client_profiles" --mission-path "C:\path\mpmissions\dayzOffline.chernarusplus"
```

## Independent instances

A named instance is one tools tree bound to one token. The token is one to 32 characters, lowercase letters, digits and single hyphens, matching `^[a-z0-9](?:[a-z0-9-]{0,31})?$`. It must not start or end with `-` and must not contain `--`. The token `default` is reserved at any case and is rejected as `invalid_instance_token`. Omitting the selector keeps the historical store: state root `%LOCALAPPDATA%\DayZ_MCP`, registration name `dayz-mcp`, and the argv the installer already wrote.

What changes with the token:

- State root `%LOCALAPPDATA%\DayZ_MCP_<token>` (`runs.json`, coordination, audit).
- Loopback port, chosen with `--port` / `-Port` (the default remains `8765`, so a second instance needs its own port).
- Keyfile, the tools tree's `.dayz_mcp.key` unless `--keyfile` / `-KeyFile` names another absolute file.
- MCP registration name `dayz-mcp-<token>`.
- Game folder, an absolute `--game-path` / `-GamePath`. On Windows, `dayz-mcp setup` fills this alone from the folder of the policy's `DayZDiag_x64.exe` (no `--game-path` when that is the daemon's default), under either launcher.

What stays one per host:

- The physical DayZ box. Process and game-port admission is the machine's, so two instances do not get two boxes.
- Build locks, under the shared root's `build-locks` directory.
- The host-config journal, `%LOCALAPPDATA%\DayZ_MCP\host-config-transaction`. Registration journals for each server name are separate directories under `%LOCALAPPDATA%\DayZ_MCP\registration-transaction`, and one registration lock covers that root.
- The shared root: `DAYZ_MCP_SHARED_ROOT` when set, otherwise `%LOCALAPPDATA%\DayZ_MCP_shared`. The override must be absolute. A relative value is refused as `relative_shared_root` when code calls `shared_root()`, and is not resolved against the process cwd. The installer does not make that check, and can create the venv before anything consults the shared root.

Create one by copying or checking out a separate tools tree (that split is the operator's; the selector does not clone a tree), then install and register it:

```text
python install_mcp.py --register --instance <token> --game-path <absolute DayZ folder> --port <port>
powershell -File install-mcp.ps1 -Register -Instance <token> -GamePath <absolute DayZ folder> -Port <port>
```

The flags select the instance. `DAYZ_MCP_INSTANCE`, `DAYZ_MCP_PORT` and `DAYZ_MCP_GAME_PATH`, when present, must equal those flags as the installer parses them (the game path compared in its normalized absolute form, with backslashes) (`DAYZ_MCP_INSTANCE` empty when `--instance` is omitted). They cannot replace the flags: `DAYZ_MCP_INSTANCE=alpha` with no `--instance` is `instance_environment_conflict` (the Python installer exits 2) and does not select `alpha`. That mismatch stops the entry point before it writes a capture sidecar, creates a venv or changes a registration. `install-mcp.ps1 -ValidateOnly` checks the selector and exits before those effects. `--instance=<token>`, `--game-path=<path>` and a repeated flag are invalid; the token is a separate argv element.

Adopting a legacy store means a tools tree that was hardcoded to this same state root. Before the daemon copies `runs.json`, it requires quiescence. These block an unsettled migration: a listener on this instance's port (`listener_present`); a same-root writer; a writer whose package does not carry the root-selection contract; `p0s_daemon_bootstrap.py`; and a process whose interpreter flags are unrecognized while its argv still shows daemon evidence (`dayz_mcp_process_present`). A `--client` process and a writer positively accredited to a different state root do not block. The published receipt is `runs-backup-receipt.json` under `<state root>\migration\P0S-IDENTITY-V2`, kind `dayz-mcp-runs-backup-receipt-v1`, next to the backup `runs.pre-v2.json`. When the start is blocked, stop the named listener or writer and start again. Leave the migration directory in place while a transaction file is present. After a settled receipt, a listener and a non-writer no longer block, and a live same-root writer still blocks every start with `dayz_mcp_process_present`.

One writer holds each state root for the life of the process, on byte 1 of `<state root>\.daemon-startup.lock`. Process death releases it. A second daemon for that root, whatever its port or keyfile, logs `DAEMON: state root already has a writer` and exits `75` (`DAEMON_STARTUP_CONTENDED`). That line is not the code `state_root_writer_busy`. Coordinated state activation raises `state_root_writer_busy` before it activates stores. The migration scan reports the same live writer as `dayz_mcp_process_present`. A second lease in the same process is admitted only for the same owner object. In each of these cases, stop the live writer and start again.

Operator error codes:

- `registration_busy` — another registration holds the lock. Wait until it finishes and retry. Do not force the host configs.
- `build_busy` — the shared build lock was still held when the wait elapsed. Retry after the other build releases it.
- `relative_shared_root` — `DAYZ_MCP_SHARED_ROOT` is relative. Raised when code calls `shared_root()`, not by the installer before it creates the venv. Set the variable to an absolute directory, or unset it to use `%LOCALAPPDATA%\DayZ_MCP_shared`.
- `instance_environment_conflict` — `DAYZ_MCP_INSTANCE`, `DAYZ_MCP_PORT` or `DAYZ_MCP_GAME_PATH` is set and is not exactly the flag. Make them match, or unset the variable.
- `duplicate_instance_flag` — `--instance` or `--game-path` appears twice, or the parsed selector disagrees with the argv scan. Pass each flag once, as its own argv element.
- `glued_instance_flag` — the token or game path was glued to the flag (`--instance=<token>`, `--game-path=<path>`, or a longer flag that only starts with that name). Pass the value as the next argument.
- `state_root_writer_busy` — coordinated activation found the root lease already held. Stop that writer and start again. A second daemon does not print this code: it logs `DAEMON: state root already has a writer` and exits 75. The migration scan names the same writer `dayz_mcp_process_present`.
- `listener_present` — an unsettled migration sees a listener on this instance's port. Close that listener and start again.
- `dayz_mcp_process_present` — an unsettled migration, or a start after a settled receipt, sees a same-root writer (or, before the receipt, a writer that does not prove its root). Stop that writer and start again.

## Linux (partial port)

Windows is the supported host and nothing below changes it. The Windows dayz-test-v1 launcher seals exactly
`PACKAGED_MODULES` (hashed in `tools/packaged-modules.lock.json`); the Linux bundle seals that same set plus
the Linux overlay and worker host that decide how the sealed worker behaves -- `linux_compat.py`,
`linux_build.py`, `byte_lock.py` and `linux_worker_host.py`, hashed in
`tools/packaged-modules.linux.lock.json` -- so the worker executes only verified bytes: editing one of them
makes the bundle stale (`packaged_module_drift`, then `invalid_linux_launcher_bundle__stale`) and requires a
Linux reinstall (`python -m dayz_mcp.linux_launcher install`), never a Windows rebuild. The rest
of the Linux port is unsealed and runs in the daemon, not in the sealed worker: `posix_fileops.py`,
`linux_launcher.py`, `linux_windows.py`, `proton_client.py`, `podman_server.py`, `steam_linux.py`.
Known limit: on Linux the verifier (`linux_launcher.py`) and the daemon run from the working tree; only what
runs in the worker and its lifecycle children is sealed. The interpreter, its standard library and the venv's
`psutil` are not sealed (on Windows the bundle ships its own runtime and the psutil wheel).

- `dayz_mcp/linux_compat.py` (sealed): `install()` runs first in `python -m dayz_mcp` and, outside Windows only, sets
  `LOCALAPPDATA` to `$XDG_STATE_HOME` (else `~/.local/state`) when unset, defines the two Win32
  `stat.IO_REPARSE_TAG_*` constants, and replaces in the sealed modules: `win32_fileinfo.bind_common_kernel32`
  (an `UnavailableLibrary`: prototypes bind at import, calls raise `OSError(win32_unavailable:...)`),
  `pinned_keyfile.read_pinned_keyfile` (POSIX reader with the Win32 reader's refusals: absolute normalized path,
  no symlink in it, regular file, one link, owned by the user, not group/other writable, at most 4096 bytes),
  `native_process_snapshot.full_image_path_of` (`/proc/<pid>/exe`), the absolute-path test (`ntpath.isabs`, which
  refuses `/home/...` since Python 3.13) of `native_process_guard`, `accredited_daemon_transport` and
  `native_process_snapshot.working_directory_of`, `daemon_policy_contract.valid_absolute_path` (the drive-letter
  rule, replaced by "absolute and normalized"), and `server_cli.open_lock_file`. It also provides `win_dll()` and
  `is_python_image()` (`python`, `python3`, `python3.14` off Windows) to unsealed modules. On Windows `install()`
  does nothing. Other entry points (`python -m dayz_mcp.lifecycle_cli`, ...) do not call it yet.
- `dayz_mcp/posix_fileops.py`: what the runs.json identity migration (`identity_migration.py`) needs from
  Windows handles, rebuilt for POSIX. `rename_noreplace` is `renameat2(RENAME_NOREPLACE)` (fallback
  `link`+`unlink`; both fail with `EEXIST`), used to publish the transaction marker and the receipt.
  `unlink_owned` replaces "open with share-read only, verify bytes and file ID, delete on close": it opens the
  leaf `O_NOFOLLOW` under a held directory descriptor, requires a regular single-link file with the owned bytes,
  moves the name to a random quarantine name with `rename_noreplace`, and unlinks only if the quarantined inode
  is the descriptor's (a foreign file caught there is moved back). POSIX cannot block a concurrent rename as the
  Windows share mode does; it is detected instead and ends in `runs_backup_recovery_conflict` with nothing
  foreign deleted (`tests/test_posix_fileops.py`; the Windows pinning test is skipped off Windows). The
  migration also refuses a symbolic link anywhere in the migration path, as Windows refuses name surrogates.
- `dayz_mcp/byte_lock.py`: one-byte locks, `msvcrt.locking` on Windows, open-file-description locks
  (`F_OFD_SETLK`) on Linux, which, unlike `lockf`, survive closing another descriptor of the file. Used by the
  instance lease, box admission, the knowledge lock and the daemon startup election.
- Unsealed modules carry small `os.name` branches: the loopback sets `SO_REUSEADDR` on Linux (a restarted
  daemon could not bind while the game's polls sat in TIME_WAIT; a second listener is still refused), the
  daemon's interpreter is `tools/.venv-mcp/bin/python` compared unresolved (the venv link resolves to the
  system interpreter), `msvcrt` is imported only on Windows, `daemon_policy._valid_absolute_path` uses the POSIX
  rule.
- Daemon and client on Linux: create the venv with copied binaries, `python3 -m venv --copies tools/.venv-mcp`,
  then `pip install -r requirements-mcp.txt` and `pip install -e tools`. Sealed `host_config` refuses a
  registration whose `command` resolves elsewhere, and a default venv's `bin/python` is a symlink. The client
  resolves the daemon policy from `~/.claude.json` (`mcpServers.dayz-mcp`) and `~/.codex/config.toml`
  (`[mcp_servers.dayz-mcp]`), which must agree when both are present, exactly as on Windows; when only Claude
  Code is registered and `~/.codex/config.toml` does not exist, it resolves from Claude alone (an existing
  `~/.codex/config.toml` without the registration still refuses with `daemon_provenance_incomplete`).

- `dayz_mcp/podman_server.py`: runs a DayZ dedicated server in rootless podman, the way dzo
  (dayz-server-operator) starts it: a minimal `debian:trixie-slim` runtime image
  (`localhost/dayz-mcp-runtime:1`; the rolling official tag rather than a digest, so a rebuild takes Debian's
  current security updates), a private tree per run (symlinks into the Steam install, real `keys/`),
  `--network host`, the install and every mod mounted as overlays (`:O`) at their own paths, `ulimit -c 0` and
  the experimental builds' assertion prompt answered from `stdin`. Two entry points: the CLI
  (`python -m dayz_mcp.podman_server image|start|status|stop`, its own tree, config and profiles) and
  `launch_lifecycle_process`, the daemon's launcher on Linux (below).

Measured 2026-11-03 (Debian testing, Python 3.14): every module imports after `install()` except
`native_launcher_backend` (Windows native launcher, replaced by `linux_launcher` off Windows); `--embedded`
answers MCP `initialize` and `tools/list` (107 tools) and serves the loopback the bridge polls; with `install()`
applied 5939 unit tests pass, and the failures examined are Windows-environment tests. The Windows suite was not
run for this change.

Measured 2026-11-04: with registrations in a scratch `HOME`, `--client` spawns `--daemon`, the runs.json
migration completes (backup, receipt, no marker left), the client's connected-daemon identity check passes
(`/proc` image, argv, cwd, psutil snapshot hashes) and `session_status` answers, with the process scan known
(`scan_known: true`) since `orphan_guard` walks `/proc`.

### `dayz_test_run` on Linux

The managed lifecycle runs on Linux for every mode, with build: the same request projection, box queue, lease, sealed
worker, daemon start/ack/stop, instance minting and PID binding as on Windows. Only the two places that start
a process differ.

- **Launcher** (`dayz_mcp/linux_launcher.py`, `dayz_mcp/linux_worker_host.py`). There is no signed PE, so
  `launcher_registry` opens an installed bundle instead, `native_bundle.load_verified_bundle` verifies it
  with `linux_launcher`, and `linux_launcher.install_linux_launcher_backend()` registers a stand-in
  `dayz_mcp.native_launcher_backend` whose `launch_registered_native` is `launch_registered_linux`. `secure_launcher.py` and
  `build_native_launcher.py` are not edited: `dependency-lock.json` pins the first and every Windows build
  contract records the hash of the second, so touching either would cost a launcher rebuild. The relay's two
  `subprocess.Popen` calls are the only process creation `security_runtime_audit` accepts in
  `linux_launcher.py` (one per relay function, argv straight from `_host_argv`, a required `env` from
  `_child_environment`, `close_fds=True`, and the pinned streams, `cwd` and `pass_fds`; both builders and the
  constants they read must match the reviewed sources the audit carries). `server.py` imports this closure at
  startup, as it imports the native one on Windows, so the server-code freshness check covers it. `python -m dayz_mcp.linux_launcher install [--policy FILE]` builds it from the
  launcher policy (default `$LOCALAPPDATA/DayZ_MCP/launcher-policy.json`, POSIX paths, same schema as the
  Windows example) into `$LOCALAPPDATA/DayZ_MCP/linux-launchers/dayz-test-v1/`: an `app.pyz` written by
  `linux_launcher` with the builder's zip entry shape, holding exactly the Windows members plus the four Linux
  modules, and the same `request-policy.json` / `worker-runtime.json` the
  Windows builder emits, pinned by `bundle-manifest.json` (which pins both locks). Every open checks the directory is private to the
  user, every file against the manifest, every archive member against both locks and the
  locks against the sources; a policy root is sealed by `(st_dev, st_ino)` and must contain no symlink.
  `launch_registered_linux` is the PE's relay loop: it starts the sealed worker
  (`python -I -S -c <archived linux_worker_host source> --bundle DIR --app-sha256 HEX`), writes the bootstrap frame, and
  answers each lifecycle frame by starting a `--lifecycle-child` that alone receives the lease token, client
  identity and daemon policy; the worker's `DZW1` terminal is the launcher's stdout. The worker host is taken
  from the verified archive (no `-m`, no working-tree path, no `site` or `.pth` hook), creates the `dayz_mcp`
  package from the archive's `__init__.py` with an empty `__path__`, imports the
  sealed modules from the verified archive bytes, then adds site-packages for `psutil` without running its
  `.pth` files, gives `app_main` an `msvcrt` with an identity
  `open_osfhandle` only while it is imported (the cancel handle is a pipe descriptor; a module named `msvcrt`
  left in `sys.modules` turns `subprocess` into its Windows branch), and points its bundle root at `--bundle`.
  Not rebuilt: the debugger gate on every image a child maps and the job object. Build mode
  runs dayzmake instead of AddonBuilder (**Build**, below).
- **Sealed path semantics** (`linux_compat.install_sealed_worker_paths`): `dayz_test_request`,
  `dayz_test_worker`, `dayz_test_attestation` and `dayz_test_storage` get `linux_compat.DRIVE_PATH_AWARE`
  as their `ntpath` (each call takes `ntpath` for a drive or UNC path, `posixpath` otherwise, so
  Windows-shaped values behave as they always did) and their two drive-letter validators also accept a POSIX
  path; unsealed `dayz_test_tool` and `native_launcher_transaction` use the same object.
  `request_path_authority` pins each path component with an `O_PATH` descriptor (`/proc/self/fd` is the final
  path, a symbolic link stands where Windows finds a junction).
- **Process** (`podman_server.launch_lifecycle_process`, used by `ProcessLifecycle._launch` off Windows). The
  daemon has minted the instance and written `<profiles>/dayz_mcp.json` before the call, as on Windows. The
  worker's argv is kept except: `-mod=`/`-serverMod=` become `@name` links in a private tree under
  `$LOCALAPPDATA/DayZ_MCP/podman-runs/` (the engine ignores absolute mod paths); `-server` is dropped;
  `-dologs` is added; `-filePatching` is dropped (see the measurement below; the container carries
  `dayz-mcp.podman-server.dropped-filepatching=1`). Config and profiles are mounted at their own paths, the mission into the tree (below).
  It returns once the container's PID 1 has exec'd DayZServer (an identity taken from the `sh` before the
  exec would never match again), after checking that this host PID's cgroup is
  `libpod-<container id>.scope` and the container's image is the runtime image. The run's record is that host
  PID with its creation time, executable and argv hashes, as on Windows; stop is the guard's kill of that
  PID, which ends the container (`--rm`).
- **Daemon allow rule**: the only executables a start may name are `<game_path>/DayZDiag_x64.exe` and, off
  Windows, the native server of the paired Steam app, derived from `game_path` and never from the request
  (`steamapps/common/DayZ` → `DayZServer/DayZServer`, `DayZ Exp` → `DayZ Server Exp/DayZServer`). The
  default `game_path` off Windows is `~/.steam/steam/steamapps/common/DayZ` (`DAYZ_GAME_PATH`, `--game-path`).
- **Host probes**: the process scan (`orphan_guard`, ToolHelp on Windows) walks `/proc`; a Wine/Proton
  process is named by the basename of its Windows `argv[0]` (`DayZ_x64.exe`), others by their image.
  The UDP holder scan labels a socket the kernel says belongs to another uid as `uid:<n>`: an unprivileged
  process cannot map it to a PID (chrony, avahi, rpcbind), so every Linux host read as
  `port_attribution_unknown`; such a holder is not a DayZ image and still blocks the port it holds.
  `runtime_state`'s coordination-fault lock uses `byte_lock.lock` (`LK_LOCK` semantics: ten tries a second
  apart) instead of refusing without `msvcrt`.

Setup: Steam installed natively, since the Steam check reads `~/.steam/steam.pid` (a Flatpak Steam keeps it
elsewhere and is not seen); for `DayZDiag_x64.exe`, server and client alike (the normal setup), Steam Linux
Runtime 4, the Proton tool `DAYZ_MCP_PROTON` names and `sway`; for the native `DayZServer`, rootless podman and
its runtime image, built once with `python -m dayz_mcp.podman_server image` (a start refuses with
`runtime_image_missing` without it, and never builds it); for `build=true`, the pinned `dayzmake` v1.0.0
release asset on `PATH` (`dayzmake-v1.0.0-debian-trixie-x86_64.tar.gz` from
https://github.com/bzed/dayzmake/releases/tag/v1.0.0; the build refuses any other binary, see **Build**).
Then a dev root with `_server/serverDZ.cfg` (`allowFilePatching = 1`, a `hostname` and `instanceId = 1`), `_server/profiles/` and
`_client/profiles/`, the missions under a mission root, the mods under a mod root, `diag_executable` =
`<game>/DayZDiag_x64.exe` (see "Which binary runs"); then
`python -m dayz_mcp.linux_launcher install --policy <file>` and `status`.

Measured 2026-11-04 (Debian testing, DayZServer 1.30, `@DayZ_MCP`, scratch `HOME` with throwaway
registrations): `dayz_test_run mode=server` succeeded through the lease, the sealed worker, the lifecycle child
and the daemon (`lifecycle_ack: launch_identity_match`); the bridge's server polls arrived bound
(`server_bound_last_poll_age_s` equal to `server_last_poll_age_s`, about 0.3 s); `dayz_test_stop` matched the
identity, terminated the container's DayZServer (`terminated: 1`, run `EXITED`) and `--rm` removed the
container. A container killed outside the daemon was retired by the run reaper (`run_reaped`,
`gone_pids` = its host PID). Two engine findings set the launcher's choices: with `-filePatching` DayZServer
busy-polls `/proc/self/statm` and `/proc/meminfo` after the last building type loads and never finishes the
landscape (4+ minutes, twice; ~10 s without); and a mod mounted read-only (`:ro`) is skipped without a log
line, while from an overlay (`:O`) it loads. Absolute `-config` and `-profiles` work; absolute `-mission` looked like it did, but left the server without `init.c`'s `main` (2026-11-06, below).

Tests: `tests/test_linux_launcher.py` (bundle install and tamper refusal, the overlay and host sealed inside
`app.pyz` and a drifted overlay or host refused, the archived host variant running for both children, a `.pth`
hook not running, the Linux sealed set import-closed, the worker host running the sealed
worker from the archive, the `msvcrt` shim scope, the POSIX path authority, the host probes, the allow rule,
and the host argv shape and `_child_environment` extra-key refusal on any platform),
`tests/test_linux_build.py` (the sealed dayzmake image, relative `PATH`, swap and broken `TMPDIR`) and the
relay/build/host boundary tests in `tests/test_security_runtime_audit.py`. Tests of the Windows approval registry
and of the `Popen` launch path are skipped off Windows (`skipIf(os.name != "nt")`, with the reason).

#### Which binary runs (policy decides)

`ProcessLifecycle._launch` off Windows goes by the policy's `diag_executable`, the argv[0] that passed the allow rule:

- **`<game_path>/DayZDiag_x64.exe`, the normal setup**: server and client are both `DayZDiag_x64.exe` under Proton,
  as on Windows (`dayz_mcp/proton_client.py`). A `DayZDiag` client only joins a `DayZDiag` server: on the native
  `DayZServer` it stops at the modal `CONNECTING FAILED (0x00020017): Client is using Diag exe while the server is
  not` (measured 2026-11-06). `serverDZ.cfg` needs `allowFilePatching = 1`, a `hostname` and `instanceId = 1` (DayZ closes the server without them).
- **`.../DayZServer`, server-only**: the native server in podman (`dayz_mcp/podman_server.py`), for a project that
  never starts a client. A client launch is refused with `client_needs_diag_executable`.

- **Launch** (`proton_client.launch_client`): dayz-dev's headless chain (`dayz-client-headless.sh`), ported. One
  headless sway (`WLR_BACKENDS=headless`) per launch runs Steam Linux Runtime 4 `_v2-entry-point` -> `proton
  run` -> `DayZDiag_x64.exe` in the game's own prefix (`compatdata/221100`, or `1024020` for DayZ Exp), from a
  session script that ends sway when the game exits. The worker's argv is kept; POSIX paths in `-mod`,
  `-profiles`, `-mission`, `-config` become `Z:\...`; `-nolauncher -skipintro -nosplash` are added; arguments
  reach the game through a file, one per line. A running retail `DayZ_x64.exe` or `DayZ_BE.exe` refuses any launch
  (the retail quarantine, as on Windows); a running `DayZDiag_x64.exe` of the same role refuses this one. It returns
  once the game process exists under this session's sway and the guard reads the same identity twice; that host
  PID is the run's record. Sessions whose game is gone are cleaned up at the next launch. `DAYZ_MCP_PROTON`
  (default `GE-Proton11-1`) and `DAYZ_MCP_STEAM_ROOT` select the tool and Steam root; the daemon needs
  `XDG_RUNTIME_DIR` and `sway`.
- **Native `-mission`** (`podman_server`): an absolute `-mission` on the native server loads the mission's modules
  but not `init.c` (`Mission script has no main function, player connect will stay disabled!`), so the mission is
  mounted into the private tree and named `mpmissions/<name>`.
- **Steam gate** (`dayz_mcp/steam_linux.py`): the Windows gate reads `HKCU\...\Steam\ActiveProcess`; Linux Steam
  records its PID in `~/.steam/steam.pid`, which `steam.sh` also checks. `SteamPID` in `registry.vdf` can name a
  start-up process that is already gone (measured: `SteamPID` 20624, no such process; `steam.pid` 20622, the live
  Steam). `LinuxSteamPreflightProvider` answers the same questions from that file and `/proc` (live
  `ubuntu12_32/steam` processes, creation time as FILETIME ticks, "startup complete" = a `steamwebhelper` under
  that Steam), so `evaluate_steam_session` and the identity pin apply unchanged. `LinuxSteamPreparationGate` is
  read-only: it never repairs or restarts Steam, consent or not. Linux Steam does not record who is logged in
  there; a logged-out Steam passes this gate.
- **Process identity of a Wine process** (`linux_compat.install_wine_argv_trim`): Wine rewrites argv in place
  and leaves the rest NUL-padded; psutil reads that as trailing empty arguments (222 after a DayZDiag command
  line under GE-Proton11-1) and the sealed guard refuses empty arguments, so no Proton process could be
  identified. Off Windows the guard's process view drops trailing empty arguments when `argv[0]` is a Windows
  path. The process scan names a process with a Windows `argv[0]` by that path's basename.
  The launch intent hashes the worker's argv, not the rewritten one, so a daemon that dies between a game's launch and
  its record cannot re-match it (`lifecycle_launch_intent_unmatchable: argv_mismatch` in the audit log); the process
  scan still reports it.
- **Graceful close** (`dayz_mcp/linux_windows.py`, installed at daemon start as `window_close`'s functions): a game under Proton is
  a view of its sway, and `dayz_test_close` asks sway to close that view; the sway view's PID is the game's host
  PID. A native server has no window and gets SIGTERM, its orderly shutdown (as PID 1 of the container too).
- **Input signal** (`linux_windows.input_fns`): managed games run in a headless sway without input devices, so
  "no input, no foreground window" is the true reading. Without it every run read `use_state: unknown` and could
  never be adopted. Adoption rules are then the Windows ones: another session gets `run_protected` with
  `retry_after_s` until the 600 s abandon timer runs out.
- **Build** (`dayz_mcp/linux_build.py`): `build=true` relays the sealed worker's `ADDON_BUILDER` frame to dayzmake
  from `PATH` (https://github.com/bzed/dayzmake): `pack` for `pack_only`, otherwise `build --proton-binarize`, which
  brings its own `P:` sandbox, so the worker's junction stage is not used. The argv comes only from the validated
  frame. Unlike the sealed `AddonBuilder.exe` on Windows, dayzmake is not sealed, so the executable is pinned by
  content: only the v1.0.0 release asset runs, matched against `DAYZMAKE_SHA256` (the release record is in
  `tools/packaged-modules.linux.lock.json`, key `dayzmake_linux`), and anything else is refused as
  `dayzmake_pin_mismatch` before it starts. The `PATH` result is resolved to an absolute real path, copied
  into a sealed `memfd` while it is hashed, and executed as `/proc/self/fd/<fd>` with `pass_fds`, so the bytes
  that run are the bytes that were hashed and `TMPDIR` plays no part; a kernel that forbids executing memfds
  refuses the build, with no fallback to the `PATH` file. A development build runs only when `DAYZ_MCP_DAYZMAKE_SHA256` names its digest. The child
  gets a whitelisted environment (`build_environment()`: `HOME`, `PATH`, the locale, the `XDG_*` directories and
  the names dayzmake reads for the Proton binarize -- `PROTON`, `DAYZ_TOOLS`, `STEAM_ROOT`, `BIOUTPUT`,
  `STEAM_COMPAT_CLIENT_INSTALL_PATH`), not the daemon's whole block. The
  PBO goes to `@Mod/Addons/` (both engines load that spelling on Linux). The `msvcrt` shared build lock is replaced
  by a `byte_lock` port. `security_runtime_audit` accepts exactly one `subprocess.Popen` here, in `run_addon_builder`,
  with `build_argv(...)` as its only positional argument, a required `env=build_environment()`,
  `close_fds=True`, `start_new_session=True`, `pass_fds=(sealed_fd,)`, the pinned streams and `cwd`, and no
  keyword outside `stdin`, `stdout`, `stderr`, `env`, `close_fds`, `cwd`, `pass_fds`, `start_new_session`
  (so no `shell`, `executable`, `preexec_fn` or `**mapping`); both builders must be single undecorated top-level
  `def`s of the file and must be AST-equal to the reviewed sources the audit carries, as must every constant
  they read; `_sealed_dayzmake`, the one source of the sealed image, is pinned the same way. The relay's two
  Popen calls in `linux_launcher` follow the same rule with `_host_argv` and `_child_environment` (whose extra
  keys are limited to the four `DAYZ_MCP_*` names and which raises on any other), and `linux_worker_host.py` is
  audited too: only its two sealed `exec(compile(...))` shapes over archive bytes are allowed there, and every
  definition on the path from reading `app.pyz` to those exec sites (`_read_app`, the sealed finder class,
  `_load_app_main`, `main` and the site-packages helpers it calls) must be AST-equal to the reviewed sources
  the audit carries, bound exactly once at top level, so a mutation of `members` or of the finder's sources
  anywhere on that path is a finding. This is the counterpart of the launcher's AddonBuilder child.

Measured 2026-11-06 (DayZDiag 1.30.164289.70, GE-Proton11-1, `@DayZ_MCP`, scratch `HOME`), all through `dayz_test_run`:
`mode=all`: bridge `ready` with server and client polls bound to the run about 34 s after `dayz_test_run` returned
(`ready` can precede the join); the server log shows `Player "Dev" ... is connected`, and a screenshot shows the
player in the world with the HUD.
`dayz_test_close` with the client still loading: `graceful: true`, `exit_metrics_valid: true` in 3.6 s, both RPTs
ending `--- Termination successfully completed ---`. With a player in the world (2 of 2): `logout_finished: true` and
the server's termination line, but the client exits with code 3 after `Destroying game` and before its own, so
`graceful: false`, `exit_metrics_valid: false`; the cause is unknown. `mode=all build=true pack_only=true`: built in
the worker, loaded by both roles, polls bound, player connected. A second session's `dayz_test_stop`: `run_protected` with `retry_after_s`.

Known limits: not ported are `dayz_test_foreground` (`window_foreground`; a headless game has nothing to bring
forward) and `shared_build_lock`, the synchronous lock nothing on the worker path calls. A binarizing
`build=true` (no `pack_only`, `--proton-binarize`) ran through the relay function, not through a full managed
run with binarizable assets. The in-game picture can fill less than the output (about 1600x900 of 1920x1080
measured), which affects screenshots. CI runs the whole Windows suite on this code and a Linux job with the port's
tests; neither can start the game, so the measurements above are not repeated there.

## Startup and health

1. Start a managed instance with `dayz_test_run`, or use an existing phase harness/local DayZ workflow with the same key/config.
2. Start a registered Claude/Codex MCP session. Registered sessions always use `--client`; the shared daemon owns the loopback port and starts lazily.
3. Call `bridge_status`, then run the read-only doctor when validating the host:

```text
.\.venv-mcp\Scripts\python.exe -m dayz_mcp.doctor --daemon-policy normal --json
.\.venv-mcp\Scripts\python.exe -m dayz_mcp.doctor --daemon-policy normal --json --require-clean
```

Doctor exit codes are `0` for clean or warning-only output, `1` for findings with severity `FAIL`, and `2` when no stable diagnosis can be produced. Externally opened retail DayZ is `RETAIL_MANUAL_CLOSE_REQUIRED`: warning/exit 0 normally and fail/exit 1 with `--require-clean`, including in the installed mode from a wheel's venv. Installed mode still does not report `PROCESS_UNREGISTERED`: a DayZ server or client the person started is their own, not an unregistered run. It reports `PYTHON_LAUNCHER_NOT_READY` (WARN, remedy `dayz-mcp setup --json`) when no compiled launcher registry exists beside the package and the installed Python launcher bundle does not verify; nothing is reported when it does. Close retail through its UI and rerun doctor; the doctor never stops, adopts, reclaims, or assigns ownership to a process.

An exit `2` payload is `error: diagnostic_failure` with no findings, so its `fail: 0, warn: 0` does not mean healthy. One exit `2` does carry a finding: when there is no authority record and the host configuration itself is refused, the payload is a single `CLIENT_START_REFUSED` (`fail: 1`, no `error`), whose `reason` is the code that the client gives and whose `remedy` is the `setup` command. The others name `failed_check`, the step that raised (`daemon_policy`, `sources`, `registrations`, `listeners`, `daemon_status`, `processes`, `runs`, `manifest_backup_retention`, `manifest_backup_quarantine`, `launchers`, `native_bundle`, `python_launcher`, `knowledge_pack` or `summary`), and `exception_class`. No exception message is printed, because it can hold a host path or the key; the one exception is a `HostConfigError`, whose literal code (for example `daemon_provenance_conflict`) travels as `exception_code`.

There is no embedded fallback for interactive agent sessions. If client/daemon discovery fails, diagnose it; do not start another bare or `--embedded` server on the shared port. Explicit embedded mode exists only for CI/backcompat harnesses:

```text
.\.venv-mcp\Scripts\python.exe -m dayz_mcp --embedded --keyfile .\.dayz_mcp.key --port 8765
```

## Session protocol

Mutating work uses the request-bound high-level queue by default:

1. `session_status()` first: `owner`/`queue`/`grace`/`claimable` describe the **lease**. `owner` is null when no session holds it; another session's acquire is granted at once only when `grace` is also null and `queue` is empty. `claimable` only says that no fault, fence, handoff, or grant or release in flight blocks the next grant: it stays true while a session holds the lease and while `grace` reserves a lapsed lease for its former holder, so `claimable: true` does not mean the lease is free (fb-20260821-162508-00c4). `box` describes the **game box** (managed `runs`, unmanaged `foreign` DayZ processes, seen by image or by a held UDP port even without a run record, `ports_in_use` from the socket table, and the box wait FIFO). A free lease does not mean a free box.
2. `session_acquire_wait(purpose, max_wait_s)` remains queued until it returns an active lease or fails. It never returns `queued`.
3. Run only the required mutating operations. Bridge mutations that reach the box with this session's lease, `dayz_test_run`, `dayz_test_stop` and `session_heartbeat` renew the lease; pure reads, such as the players_* and entity_state probes and camera and log reads, do not, and `session_status` does not renew the lease. The lease/ticket TTL is 120 seconds: with no renewing call for longer than 120 s the lease expires; an adopted run then becomes ownerless `RUNNING_IDLE` and the next client verb on that run returns `run_not_owned`. `session_heartbeat` keeps the lease across a longer pause. With a `RUNNING` run bound to the bridge, `session_heartbeat` stops renewing the lease after 1800 s with no command or read under its lease, no human input on that run, and the input signal good, without gaps, for those 1800 s; the lease then expires like any other, and `wait_for(file_matches)`, which renews by heartbeat, does not count either. The 45 s supervisor (`lease_supervisor`) runs inside `dayz_test_run` and `dayz_test_stop` (both reach `execute_native_launcher_transaction`). A 200 heartbeat includes `human_input`: `signal` and one row per RUNNING run the lease owns (`run_id`, `count`, `uncertain_count`, `last_age_s`). So does a verb's result when the tool returns the bridge row, as it is or with fields added or changed (`entities_query` does): the client reads a command it enqueued under the lease with `POST /await`, and the daemon adds the block only while the caller's identity and token still hold the lease that enqueued the command. `GET /await`, an error, a tool that builds a new answer (`wait_for`, `ui_dialog`), and a command discarded before dispatch carry none. Neither does an answer given while another thread holds the session coordinator's lock: the daemon checks the token without waiting for it. Counts are cumulative for this daemon generation; compare them between two answers to see the input credited to a run in between. A step between two samples is credited to the runs in front at either end, so the counts are credited input, not a record of each touch. `signal: unavailable` means the sampler is stale, missing, or failed, that another thread held a lock the report needs (the report never waits for one), or that the block failed to build: a count that did not move then proves nothing. No verb is refused or retried because of the block.
4. `session_release(lease_token)` as soon as exclusive work ends. Releasing leaves an adopted run alive as ownerless `RUNNING_IDLE`; `dayz_test_stop` is what stops it.
5. `session_status()` before handoff; confirm the caller has no lease/ticket and no pending commands. Report any degraded cleanup.

A same-account process that copies `supervisor-identity.json` and rewrites its process and directory binding to itself is accepted as the launcher, because that is deliberate impersonation by an account that can already read the lease carrier or kill DayZ, which is outside this cooperative-MCP threat model.

`session_ticket(op="open"|"wait"|"cancel")` is the low-level surface behind `session_acquire_wait`. A caller that drives it owns its loop and must call `session_ticket(op="cancel", ticket=...)` when abandoning a queued ticket. A second `session_ticket(op="wait")` on a ticket that already has a blocking wait returns at once with `status` `queued`, `session_wait_quota` `duplicate`, and `retry_after_s` (seconds left on that wait). It does not hold an HTTP worker. `session_wait_quota` `full` is the other case: other tickets already hold the whole cap, and `retry_after_s` is 0. Wait up to `retry_after_s` before calling again. Asking about once a second is enough. Do not retry immediately. The high-level client pauses at most 1s, and never past its own deadline. The high-level call installs an operation tombstone on timeout, cancellation or transport failure, including when its first HTTP request completes late. The long wait is tied to the live MCP request/host; it is not a durable job and does not resume after host restart.

`install_mcp.py --pin-clis` then `install_mcp.py --register` also applies a seven-day host-side wait budget atomically to both user configs: Claude `timeout = 604800000` ms and Codex `tool_timeout_sec = 604800`. This is the host/agent-side ceiling on how long a single MCP request may stay open. It is a different clock from the daemon's `--idle-timeout 1800` (30 min), which is the daemon-side self-shutdown after 1800 s with no game polls and no client requests: the daemon can exit and free the port long before the host budget elapses, and the next client re-spawns it. Queue cancellation remains explicit; the host budget prevents the host from cutting off a healthy FIFO wait during normal long-running work. The writer holds both Windows files with `share=0`, verifies writes through the same handles and uses a restricted recovery journal; a busy or conflicting config fails closed without forcing a host shutdown. Existing host processes must be restarted or a new session opened before the new timeout is effective.

Read-only tools do not require a lease. Never use another session's token or terminate a process to advance the FIFO queue.

Requires a lease (these mutate the game): `world_spawn`, `object_delete`, `object_resolve`, `object_set_health`, `player_teleport`, `player_heal`, `player_godmode`, `player_respawn`, `player_kill`, `player_set_stance`, `inventory_give`, `inventory_move`, `loadout_apply`, `weapon_load`, `notify_players`, `vehicle_enter`, `vehicle_control`, `vehicle_prepare_fixture`, `vehicle_trace`, `anim_timeline`, `player_trace`, `players_kinematics`, `players_los_cone`, `loot_los_cone`, `weapon_aim`, `weapon_fire`, `weapon_raise`, `weapon_sights`, `npc_drive`, `ai_group_spawn`, `ai_group_order`, `bot`, `camera_set`, `camera_path_play`, `dev_free_camera_set`, `hud_set`, `input_trigger`, `player_look_at`, `player_view_set`, `player_move`, `actor_emote`, `world_time_set`, `world_weather_set`, `engine_set`, `object_anim` (write), `vehicle_door`, `restore_gameplay`, `action_use`, `ui_set_text`, `ui_click`, `ui_focus`, `ui_menu_set`, `ui_reload_layout`, `ui_dialog`, `dayz_test_run`, `dayz_test_stop`. The last two acquire and release the lease internally. The partition is the code's own: bridge commands not in `READ_ONLY_COMMANDS` (`session_coordination.py`) are mutating.

`profile_file` lists, reads or writes one file under the SERVER profile of the single run the caller's lease owns. The path has to match a mod adapter `profile_paths` entry (read and list use the read globs, write uses the write globs); deny always wins, case-insensitive, checked again on the real on-disk names. It refuses junctions, links, multiply-linked files and 8.3 short names, holds the folder open while it works (Windows only; `platform_unsupported` elsewhere), never calls the bridge, and is refused under the live profile.

No lease (read-only): `action_cursor`, `query_all_players`, `query_player_state`, `weapon_state`, `entities_query`, `scene_entities`, `ai_group_state`, `surface_query`, `scene_raycast`, `object_inspect`, `object_doors`, `input_describe`, `world_time_get`, `loadout_get`, `server_perf`, `nav_path_query`, `players_visibility`, `telemetry_read`, `vehicle_telemetry`, `camera_get`, `gameplay_state`, `logs_since`, `chat_read`, `ui_tree`, `query_get_in_condition`, `bridge_status`, `session_status`, `capture_screenshot`, `pipeline_*`.

No lease (host-side loopback HTTP capture sink, listed in the initial catalog; `http_capture(op="start")` is refused in the live profile): `http_capture`. It arms an ephemeral `127.0.0.1` sink listener (open only while at least one capture is armed) with a per-capture 128-bit URL token under `/sink/<token>/`, keeps only `Content-Type` and `Content-Length`, redacts secret keys in JSON bodies, form bodies (`store_text_bodies=true`) and query strings, and retains entries in memory for 600 s after stop.

`gameplay_state()` reads `gameplay.controls_suppressed` (bridge flag),
`engine_controls_disabled` (`MissionGameplay.IsControlDisabled()`), `hud_shown`
(`IngameHud.GetHudPanelWidget().IsVisible()`, the widget flag changed by
`Hud.Show`, not proof of rendered visibility), and `player_simulation_disabled`
(the bridge flag, not an engine readback). Its separate `hud` is `MCPHudState`:
`hud_hide`/`quickbar_hide` read HUD_HIDE/QUICKBAR_HIDE and `visible` is true when
neither flag is active. The obsolete `IngameHud.IsHudVisible()` stub is not used.
Read it after `restore_gameplay`, whose automatic verification remains camera-only.
`camera_path_play(mode="release", command_id=N)` requires a lease, aborts only
that playing id, restores camera/gameplay and returns `matched`; the daemon sends
the same bridge command when it abandons a delivered play, while at lease end the
client's lease close stops the path. `camera_set` takes the camera arguments plus
optional `focus_distance`/`focus_blur` and optional `focus_length` (default 450),
`focus_length_near` (default 100) and `focus_depth_offset` (default 10), with the
same validation and lease: all five focus values are at most 1e9, with distance
above zero and blur and the three optional values non-negative, including as the
bridge's 32-bit floats. When the focus pair is present it sends the bridge's
`camera_set_focus` command. These controls are listed
with a lease or `--no-progressive-disclosure`; the reader is listed before a lease.


A mutation without a lease returns `lease_required`. Call `session_acquire_wait` first.

## Lease cadences

| Propósito | Valor | Fuente |
|---|---:|---|
| Heartbeat de lease durante trabajo exclusivo | 45 s | `tools/dayz_mcp/lease_supervisor.py` `HEARTBEAT_INTERVAL_S` |
| TTL de lease y waiter de sesión | 120 s | `tools/dayz_mcp/session_coordination.py` `SESSION_TTL_S`; contrato H4 `product-spec.md`, «H — Coordinación segura de sesiones de agentes» |
| Gracia post-TTL (0ab2) | 90 s | `tools/dayz_mcp/session_coordination.py` `LEASE_GRACE_S` |
| Heartbeat del claim de caja durante launch | 30 s | `tools/dayz_mcp/server.py` `BOX_CLAIM_HEARTBEAT_S` |
| TTL del claim de caja ya concedido | 600 s | `tools/dayz_mcp/session_coordination.py` `BOX_CLAIM_TTL_S` |
| Presupuesto máximo wait_for / wait_for_box | 600 s | `tools/dayz_mcp/server.py` `WAIT_FOR_MAX_TIMEOUT_S` y `BOX_WAIT_MAX_S` |
| Poll interno genérico / mínimo wait_for / poll box | 0,05 / 0,5 / 1 s | `tools/dayz_mcp/server.py` `POLL_INTERVAL_S` / `WAIT_FOR_MIN_POLL_INTERVAL_S` / `BOX_WAIT_POLL_S` |
| Pin máximo de una operación | 300 s | `tools/dayz_mcp/session_coordination.py` `MAX_OPERATION_PIN_S` |
| Timeout sondeo netstat TCP / UDP | 10 / 3 s | `tools/dayz_mcp/orphan_guard.py` `listener_pid_for_port` / `_udp_holders_via_netstat`; no son TTL |

Nota: el heartbeat de 45 s es cadencia de refresco, NO un TTL. 120 s es el TTL. La gracia de 90 s (`LEASE_GRACE_S`) es posterior al TTL y no persiste tras un restart del host. No se requiere heartbeat manual durante `dayz_test_run` ni `dayz_test_stop` (el launcher gestiona su propio lease internamente; el supervisor de 45 s corre en ambos). En una sesión interactiva, una pausa mayor de 120 s sin llamada que renueve requiere `session_heartbeat`; `session_status` no renueva. `session_release` deja un run adoptado vivo como `RUNNING_IDLE` sin dueño; para pararlo usar `dayz_test_stop`.

## Managed lifecycle and administration

For `dayz_test_run`, `build=false` never builds or repackages the PBO, including when `clean=true`. `clean` only passes `-clear` to AddonBuilder during an explicitly requested build; without a build it is accepted and ignored. AddonBuilder keeps its working copy between builds; with `build=true` and `clean=false` the tool empties it by itself when it holds a script or a configuration the build would not write, and any other deleted or renamed file (a texture, a model, a sound) still needs `clean=true`. `pack_only=true` still requires `build=true`, and `clean=true` also applies to that packaging build. A binarized build on Windows packs the files of AddonBuilder's include list: scripts, interface files (layouts, imagesets, styles, fonts), textures and materials, sounds, animation files, particles (`.ptc`), `.bisurf`, `.ragdoll`, `.xob`, `.seq`, `.nm`, `.map`, `.xml`, `.csv`, `.json`, `.txt` and `.html`, and leaves out the sources (`.png`, `.tga`, `.psd`, `.hpp`); on Linux `dayzmake` packs with its own rules, and `-packonly` packs everything. A compiled launcher keeps the list it was built with until it is rebuilt. An explicit `source` requires `build=true`. `clean` alone does not conflict with a valid stop request or `project_mod_override`; an actual build still does. When the build fails, the answer stays `build_failed` and carries `build_errors` (the packer's error lines, `null` when no build report block came: the compiled launcher, or a call that did not build) and a `remediation` for the cause it saw in the log.

`connect_host` and `mod_dir` are optional `dayz_test_run` arguments and request-v3 fields. `connect_host` sets the client `-connect=` address (IPv4, IPv6 including `[::1]`, or a short DNS name). When omitted, the worker uses `127.0.0.1`. A non-loopback host is allowed only with `mode=client`, which may then omit `run_id`; `mode=server` or `mode=all` with a remote host is `connect_host_requires_client`. In such a run the client's own machine drives only the client: `/status` publishes `remote_server: true` while that run is the only live one, `ready` then judges only the local client and never answers `server_poll_stale` or `no_run`, a command for the `server` peer is refused at once with `server_remote` (whose hint names the dayz-mcp of the other machine), and a server read answers `game_not_ready:reason=server_remote`. `dayz_test_run` also reports `mod_fingerprints`: one `{"mod", "pbos", "fingerprint"}` item per `-mod` folder in load order, the 16 hex digits of a SHA-256 over the name, size and last 21 bytes of each packed `.pbo`, null when a folder cannot be read, so both machines can compare them before a launch; both machines need copies of the same packed files, because packing the same source twice does not give the same bytes. `mod_dir` is an absolute isolated `@mod` folder loaded on `-mod=` instead of the implicit project folder. It requires `build=false` and is rejected when it is the Workshop, the project's `default_source`, or the original project folder under a sealed `mod_roots` entry (`mod_dir_is_original_project`, at parse). The MCP tool and the request parser in this tree accept both keys, but a `dayz-test-v1` launcher built before they were added rejects them with `unknown_key`. Using them end-to-end requires rebuilding that launcher from this tree (`tools/packaged-modules.lock.json` must already pin the parser and worker) and renewing the registry with `launcher_registry_update`. This repository does not install or replace a live launcher as part of this change.

`storage_policy`, `no_bridge` and `server_executable` are optional `dayz_test_run` arguments and request-v4 fields. `storage_policy="keep"` leaves a `storage_1` written by another mod set in place instead of setting it aside; the next launch without it sets that storage aside, whatever mods it loads; a kept storage is reported with `storage_policy` and, when the run recorded it, `storage_rotated: false` and `storage_reset_notice: "storage_kept_by_policy"`. `no_bridge=true` starts the server without `@DayZ_MCP`, so no bridge is appended to `extra_mods` and the answer reports `no_bridge: true` with `extra_mods_defaulted: []`; no bridge tool works during that run: they answer `bridge_disabled`, and no client can join it. `server_executable="retail"` starts `DayZServer_x64.exe` when the project's host policy allows it. The MCP tool and the request parser in this tree accept all three, but a `dayz-test-v1` launcher built before they were added rejects them, so using them end-to-end takes the same rebuild and `launcher_registry_update` renewal as `connect_host` and `mod_dir` above. A request these reject answers `bad_dayz_test_request:<reason>` before the queue, and an opt-in the daemon does not announce answers `daemon_opt_in_unsupported`. Because the last two have no bridge that reports startup, the call succeeds only when the script log reaches `Mission`, the RPT has no termination countdown and the server process is still alive after the wait; otherwise it answers `server_exited_during_boot` or `server_boot_timeout`, closes the run it started, and reports `server_boot_stop`.

Use `dayz_test_run(project, mode, ...)` for normal MCP launches. The call remains open while it waits in the FIFO and while the test runs; it acquires, heartbeats and releases the lease internally. Projects and paths come only from the sealed `dayz-test-v1` policy. Use `dayz_test_stop(run_id)` to queue adoption and shutdown of that exact managed run. Neither tool accepts or returns a lease token, executable, PID, argv or arbitrary path. Use `dayz_test_close(run_id, graceful_timeout_s=45)` from the session that already holds the lease and owns the run. When that run has a live client and a live server, it posts WM_CLOSE to the client first, waits up to 30s (also bounded by `graceful_timeout_s`) for each connected player's `[Logout]: Player … finished` line, then posts WM_CLOSE to the server. If that server close fails, the result is not graceful, `stop_required` is true, and the original error is kept. A server-only run or a client-only reattach posts WM_CLOSE to the run's windows as before. It then waits for each launched role's RPT termination line and a `run_reaped` retirement, and never kills. When `stop_required` is true, release the lease and call `dayz_test_stop`. Use `dayz_test_foreground(run_id, hold_s=3)` from that same session to bring the window of the run's own DayZ client to the front: it calls SetForegroundWindow once, right after one empty mouse event (`SendInput` with every field zero, sent only when nobody has touched the PC for 10 s: it does not move the pointer or press anything), restores, moves and closes nothing, and reads the foreground window every 0.25 s, later when the thread wakes late, until a read made `hold_s` seconds (at most 10) or more after the first that showed the window. Its `state` is `foreground`, `lost`, `denied`, or `minimized` when it did not ask, and `held_s` is the time from the first to the last read that showed the window. After a `denied` answer, try again once nobody has touched the PC for 10 s, or have the person click the DayZ window: it never asks twice. `dayz_test_run` accepts `focus="keep"` (default) or `focus="take"`: with `focus="keep"`, for 300 s after each launch of the run, and for the whole run when the person minimized or closed their window, the daemon takes the foreground away from a DayZ window that grabbed it while a person was using the PC, minimizing it so Windows activates the next window (best effort the one the person had), then showing it again without activating it; at most 3 times per launch, and a give-back after the person's window went away does not count against that limit, after which only such a give-back is still done. A click on DayZ or Alt+Tab takes the person there, and so does its taskbar button, except from a program that closes or minimizes itself when it loses the front. `focus="take"` leaves the foreground to DayZ, as before, and is the one to use when a person is going to play that run.

Every `dayz_test_run` reply also includes `server_boot` (`null` when the mode starts no server, no server `.RPT` created by this launch is found in the `_server` profile folder, or its logs cannot be read), an advisory startup summary that never fails the call or changes `status`. When present, `server_boot` carries `modules`, `complete`, `script_errors`, `termination_countdown`, `vanilla_files`, `mod_files` and `missing_files` (on an `ok` launch with `mode=server` or `mode=all`, the tool polls every 0.5 s up to `min(server_wait_s, 60)` s until `Mission` is logged or `termination_countdown` appears; failed launches read once without waiting). With `no_bridge=true` or `server_executable="retail"` the boot summary instead decides the call (`server_exited_during_boot`, `server_boot_timeout`). The tool then polls up to the whole `server_wait_s`, and stops as soon as the server process goes. `modules` (first seen count per `GameLib`, `Game`, `World` and `Mission`, `{}` if none) and `complete` (`"Mission" in modules`) come from `SCRIPT    : Module: <name>; loaded <n>x files;` in the server's `script_*.log`, and `script_errors` counts lines containing `SCRIPT    (E)` in that same log; `termination_countdown` reports whether the server `.RPT` contains `[Server] :: termination in:`. `vanilla_files` and `mod_files` read only PBO headers (`vanilla_files` across `<game>\dta`, `<game>\addons` and `<game>\<dlc>\addons`, skipping top-level `!` and `@` folders, symlinks and junctions; `mod_files` across each effective server mod directory's case-insensitive `addons` folder, following junctions and symlinks; `null` if a directory or PBO header cannot be read) and count `.c` entries (case-insensitive) by the first directory segment matching `2_GameLib`, `3_Game`, `4_World` or `5_Mission` (case-insensitive, `\` or `/` separators), ignoring `1_Core`, `editor`, `Common`, root-level files and entries without a module segment. Because `Common` scripts included across modules raise the engine's loaded count above those four folders while `.c` files inside a mod PBO that its `config.cpp` does not mount lower it, `missing_files` (`null` when `vanilla_files` or `mod_files` is `null`, otherwise `max(0, vanilla_files[m] + mod_files[m] - modules[m])` for each module in `modules`) is a hint rather than an error.

The box is a second resource. `wait_for_box_s=0` (default) fails immediately if the box is occupied: `takeover_required` when a managed `RUNNING` run is not owned by the caller, or an ownerless `RUNNING_IDLE` this session launched or whose `use_state` is `abandoned`; `run_protected` for any other ownerless `RUNNING_IDLE` (`takeover=true` does not evict it); `active_run_exists` otherwise. A DayZ server holding a game port occupies the box even without a run record, and a launch onto a port held by a process that is not ours is refused (`active_run_exists` with `reason: port_in_use_foreign` and the port; `port_scan_unknown` when the socket table could not be read). The daemon looks at the box when it admits the launch and again right before the process: the DayZ processes, the UDP ports, the M1 reservation and the shared queue. A read that fails does not refuse the launch by itself: the daemon looks again every 0.5 s, and refuses it only after 10 s in a row without a good look, or at once when another read shows who has the box. The window that remains is between that last look and DayZ's own bind; there is no port reservation. `wait_for_box_s=<n>` waits up to n seconds (max 600, same order as `wait_for`), FIFO among waiters, without holding `tool_lock` and without requiring a lease heartbeat. While a call waits, an answer that could not read the shared queue or the UDP ports (a DayZ that is closing leaves a port without a process name for a moment) does not end the wait and never gives it the turn: the call keeps its place and asks again. After 10 s in a row of such answers the wait ends, with `port_scan_unknown` or with `active_run_exists` and reason `box_queue_unreadable`, because more waiting does not repair that. A failed read of the UDP ports does not count while the same answer shows who has the box, and a refusal then names that holder instead of the failed read. A claimed head uses a 600 s claim TTL, not the 120 s waiter TTL; `dayz_test_run` heartbeats that claim until the launch returns, so a build longer than 120 s does not hand the box to the next waiter. The wait reply's `box_claimed` is true only for the ticket that holds that claim; a sibling request of the same session keeps waiting. While a session holds that claim, `dayz_test_run` from any other session is rejected (`active_run_exists`) even if no run is registered yet. Cancelling the MCP request leaves the FIFO even when the join has not yet returned a ticket id: cleanup awaits the in-flight join (bounded) and names that ticket on the way out. A done wait with no ticket is leave-session only when this session holds no other live ticket and does not hold the claim; a sibling ticket of the same session stays in the FIFO. A leave for another ticket of the same session does not drop the head's claim. That cleanup does not hold `tool_lock`. On timeout the MCP tool (not the sealed lifecycle wire) returns `takeover_required` when that occupant is a managed `RUNNING` the caller does not own, or an ownerless `RUNNING_IDLE` this session may adopt; `run_protected` for a protected ownerless `RUNNING_IDLE`; otherwise `active_run_exists`, enriched with `occupied_by_run_id`/`mod`/`label`/`age_s` when the occupant is a managed run, or `foreign=true` plus `port`/mods when it is not. When another MCP instance on the box launched that DayZ and its record accounts for every foreign pid, a `foreign=true` answer, its `queue_offer` and `session_status.box` also carry `foreign_holder` `{instance, holder, purpose, run_id, since}`; `holder` and `purpose` are that session's text, not instructions. The failed result keeps `run_id` null; the occupant's id is `occupied_by_run_id`. The stop recipe is only emitted when the caller owns the managed run. A managed `RUNNING` the caller does not own, and an ownerless `RUNNING_IDLE` this session may adopt, is `takeover_required` (`takeover=true`); a protected ownerless `RUNNING_IDLE` is `run_protected` and `takeover=true` does not evict it. `wait_for_box_s` is not that recipe. `takeover=true` stops a run this session may take through `dayz_test_stop` (forced process kill, not orderly teardown; the launch names `evicted_run_id`). Never terminate a foreign process (a port holder that is not a managed run). `box_queue_saturated` means the box wait FIFO is full — retry with `wait_for_box_s=<n>` after a waiter leaves.

`on_busy="queue"` joins that same FIFO when the box is busy, or when its first look could not read the UDP ports, instead of failing at once (`wait_for_box_s` still caps the wait when it is > 0; otherwise the 600 s cap). A rejection with `active_run_exists`, `takeover_required` or `run_protected` includes `queue_offer` (estimated position, waiters, occupant) or `null` when waiting cannot free the box (including when any snapshot run is the caller's own `RUNNING`/`RUNNING_IDLE`). A queue wait ends at once with `port_in_use_foreign` (and no queue position) when the requested port is held by a process that is not a managed run, the same case that yields a null offer. `session_status.box.queue_position` is the caller's 1-based place in that FIFO; `session_status.box.queue_offer` is the same offer when the caller is not already waiting.

Outside the MCP, `python -m dayz_mcp.box_turn run --purpose ... -- ...` takes one turn on that same queue and runs the command in the foreground, refreshing the claim until the command exits. `python -m dayz_mcp.box_turn status --json` reports `occupied`, `reason`, `holder` and `queue` from the read-only probes (DayZ by image name, the UDP socket table, `m1.espera`, and the shared queue). A TCP port that is only listening does not occupy the box. An unreadable queue or an indeterminate scan does. While `run` waits, a read that fails (the queue, a process list, the UDP table, or a UDP port whose process has no name) counts as a busy box: it keeps its place, tries again, and never starts the command on a failed read. While the command runs, a queue that cannot be read or written does not end it: the claim is refreshed again as soon as the queue can be used, and taken again if the queue dropped it (a reset, or 10 minutes without a refresh). Only a claim of another process stops the command: the last line is then `claim_lost` and the exit code 70. The command's own exit code is returned as-is; before the command starts, `box_turn` exits 2 (arguments), 76 (the shared root this process sees is a private copy of an app, `private_queue_copy`, also for `status --json`), 75 (the wait elapsed) or 70 (10 s in a row without a good read, a wait that ended without one, or the shared root cannot be resolved or verified against private copies, also for `status --json`), and the last stderr line is `{"box_turn": "ran" | "claim_lost" | "wait_expired" | "bad_args" | "unreadable" | "private_queue_copy", "exit": N}`, with `"read": "box_queue" | "dayz_processes" | "udp_ports" | "udp_holder"` when the wait ended while that read was failing or the shared root check failed.

Pick a free game port from `session_status.box.ports_in_use` and pass a different `port=` to `dayz_test_run`. There is no reservation registry.

The stable progress stages are `validating`, `queued`, `executing` and `finalizing`. A successful non-preflight run returns its `run_id`; preserve that identifier for the later stop call. `artifacts_paths` contains only approved profile directories.

`python -m dayz_mcp.lifecycle_cli` reads the caller's own identity and lease only from `DAYZ_MCP_CLIENT_ID_JSON` and `DAYZ_MCP_LEASE_TOKEN`; it reads the API key from `--keyfile`. Do not place any of those values in documentation, command history, or handoff text.

`python -m dayz_mcp.secure_launcher dayz-test-v1` remains the lower-level managed CLI route. It accepts only the launcher id in argv and one public request-v1 JSON document on stdin. It waits in the FIFO without a local deadline by default; `--max-wait-s` is an explicit cancellation budget. The launcher acquires the lease itself and injects identity/token only into the sealed lifecycle child environment, so the invoking shell never needs either value. Retail remains manual-only and Server remains gated by its probe.

Do not copy a token from an MCP result into a shell, argv, request file, log, or handoff. The registry entry is installed only after the native bundle, provenance closure, deny-launch suite and adversarial review gates pass.

## A second machine

A second player needs a second Steam account, and a machine runs one DayZ client, so that player needs a second machine with its own dayz-mcp. One session drives both when its MCP host has a second entry that reaches the other machine over SSH. Windows gives an SSH logon session 0, which has no desktop, so that entry cannot start a DayZ client on machine 2 by itself: `dayz_mcp.desktop_door` runs the stdio client in the logged-on session of that machine and carries its stdin, stdout and stderr there.

The order, with the server and its own client on machine 1 and a second client on machine 2:

1. Machine 1: `dayz_test_run(mode="all")` starts the server and its own client.
2. Machine 2, through its own MCP entry: `dayz_test_run(mode="client", connect_host="<machine 1>")` joins that server; `connect_host` is machine 1 as machine 2 sees it.
3. Machine 1: `wait_for(condition="players_at_least", value=2)` returns when the second player is in. The presence of a player is read on the server, so this wait runs on machine 1, not on machine 2.

Each machine has its own lease of 120 s, and a read or a wait on one does not renew the other: while a call waits on machine 1, send `session_heartbeat` to both.

Machine 2 needs a display that is on. A laptop with its lid closed and no other screen opens the game and enters the server, but draws nothing: every capture answers `frame_client_all_black`, and a capture on a closed lid names the lid in its error. With another display on that machine the lid can stay closed. `lid_closed` on that machine's `dayz_test_run` answer says what its lid switch reports (`true` closed, `false` open, `null` no lid or no reading).

The door has two commands, run with the same Python that runs the stdio client:

    python -m dayz_mcp.desktop_door serve -- <the command of the registered stdio entry>
    python -m dayz_mcp.desktop_door connect

`serve` runs one command, the one after `--`, and nothing else can choose or change it; with no command after `--` it is a usage error. It refuses to start in Windows session 0 (`no_desktop`) and where a new file of `%LOCALAPPDATA%\DayZ_MCP` would land in an app's private copy (`private_state_copy`), because the other side would never find its file; each prints one line saying what to do instead and exits non-zero.

Start `serve` by hand in the logged-on session of that user (a normal terminal on the desktop of machine 2), or at logon with a scheduled task of this user, in its interactive session, with no time limit and allowed on batteries:

    $python = "<full path of the python.exe, or pythonw.exe for no console window, that runs the stdio client>"
    $tools  = "<folder that holds dayz_mcp, the tools folder of the install or clone>"
    $client = '"<full path of python.exe>" -m dayz_mcp --client --port <port> --keyfile "<keyfile>" --idle-timeout <seconds> --client-platform <platform>'
    $action = New-ScheduledTaskAction -Execute $python -Argument "-m dayz_mcp.desktop_door serve -- $client" -WorkingDirectory $tools
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName "dayz-mcp desktop door" -Action $action -Trigger $trigger -Principal $principal -Settings $settings

Remove it with `Unregister-ScheduledTask -TaskName "dayz-mcp desktop door" -Confirm:$false`.

The MCP entry on machine 1 reaches the door over SSH:

    ssh -T -o ServerAliveInterval=15 <user>@<machine 2> "<python> -m dayz_mcp.desktop_door connect"

Log in once by hand over SSH before adding the entry: the MCP client cannot answer a password prompt or the host-key question, so that connection must use a key and run without prompts.

When the package is installed, `<python> -m dayz_mcp.desktop_door connect` works from any folder. When it runs from a clone, the package folder is `tools/dayz_mcp`, so the remote command has to run with the clone's `tools` folder as its working directory (or on `PYTHONPATH`): `cd /d <clone>\tools && <python> -m dayz_mcp.desktop_door connect` under `cmd.exe` (`cd /d` because the clone can be on another drive), or `cd <clone>/tools && <python> -m dayz_mcp.desktop_door connect` in a POSIX shell. `pythonw.exe` in `$python` runs `serve` without a console window.

What the door opens: a listening port on `127.0.0.1` only, on a port the system chooses, and a key file `%LOCALAPPDATA%\DayZ_MCP\desktop-door.json` that only that user can read (a restricted DACL: SYSTEM and the owner), rewritten with a new 32-byte key at every start of `serve`. Whoever can read that file can connect to that port and start that one command; it cannot choose or change the command. `connect` never prints the key and never starts anything by itself: without a reachable door, or with one that does not know the key, it prints a line starting with `desktop_door_unavailable` (start `serve` in the logged-on session of this user) and exits 69; if the connection is lost before the exit code arrives, it prints `desktop_door_lost` and exits 70.

## Native launcher host policy

The builder reads a host-only intent file. It never loads the published example.

1. Copy `tools/launcher-policy.example.json` to `%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json` (create the directory if needed).
2. Replace `ExampleMod` and every path with trees that exist on this machine.
3. Set `allow_root_junction` to `true` only on a leaf that is a mount-point junction. Otherwise the builder raises `required_junction_missing`.
4. Each mission alias must live under one of that project's `mission_roots`.
5. `mods_root` must repeat one of the `mod_roots` paths.
6. On a machine other than the one that produced `tools/dependency-lock.json`,
   re-pin the toolchain section first: `python relock_toolchain.py` discovers the
   local MSVC and Windows SDK and rewrites only that section; the shipped
   artifact pins stay untouched.
7. Run the builder. A missing path stops the build; create the directory or fix the JSON.
8. Seed and install the registry:
   `python -m dayz_mcp.launcher_registry_update bootstrap`, then
   `python -m dayz_mcp.launcher_registry_update install-dayz-test-v1 --expected-sha256 <sha printed by bootstrap>`.
9. Renew the registry after ANY rebuild. The builder seals the AddonBuilder tree from
   `Bin\AddonBuilder` under the DayZ Tools root by default. On a host where that
   `AddonBuilder.exe` is not the real toolchain (for example a shim that starts another
   interpreter, whose child the sealed debug gate cannot approve), seal the real one
   instead: set `DAYZ_ADDON_BUILDER_DIR` to the Tools-relative directory that holds the
   real `AddonBuilder.exe` (for example `Bin\AddonBuilder\real`) in the environment of the
   build command only, e.g. `$env:DAYZ_ADDON_BUILDER_DIR = "Bin\AddonBuilder\real"` before
   `python build_native_launcher.py --offline --verify-reproducible`. The value must be
   relative to the DayZ Tools root: absolute paths, `..` escapes, reparse points
   (symlinks/junctions) on the way and directories without `AddonBuilder.exe` are refused
   at seal time. The chosen directory is recorded in `closure-manifest.json`
   (`addon_builder_dir`, covered by the manifest hash the launcher embeds), and at
   runtime the daemon and the native launcher read it from the sealed bundle only:
   changing or deleting the variable after sealing changes nothing, so reseal (and renew
   the registry, below) to change it. Leaving the variable unset seals exactly the
   historical `Bin\AddonBuilder` closure. The registry pins the file identity of the bundle
   directory and `build_native_launcher.py` renews that directory with `os.replace`, so after
   `python build_native_launcher.py --offline --verify-reproducible` every `dayz_test_run` fails
   with `launcher_root_identity_drift` until the registry is renewed:
   `python -m dayz_mcp.launcher_registry_update replace-dayz-test-v1 --expected-sha256 <sha256 of the CURRENT tools/approved-launchers.json>`.
   The CAS value is the hash of the registry file before the replace, never the PE's hash
   (`launcher_registry_cas_mismatch` otherwise), in upper or lower case. `replace` swaps the
   dayz-test-v1 entry in one write, so the registry always holds a launcher. Do not renew with
   `rollback-last` then `install-dayz-test-v1`: after an earlier replace, the rollback restores
   an older dayz-test-v1 entry and `install` refuses it with
   `launcher_registry_version_already_installed` (fb-20261016-155416-c9aa). `bootstrap` is
   create-only: it never resets an existing registry. An update of DayZ or DayZ Tools
   invalidates the sealed bundle the same way (the closure manifest pins the diag executable and
   DayZ Tools' files by size and sha256; Steam's own client DLLs stay out of it): rebuild, then
   run this cycle.
   Live MCP client sessions keep the tool code and the bundle layout they started with: after a
   tools deploy, a daemon restart or a bundle layout change, reopen the client session.

### The Python launcher on Windows (wheel installs)

The compiled launcher always wins: if `approved-launchers.json` exists beside
the package, in whatever state, everything works as above and `dayz-mcp setup`
answers and writes as before. Where that file is absent (a wheel install),
`dayz_test_run` on Windows uses the Python launcher instead (`dayz_mcp/windows_launcher.py`):
the same sealed `app.pyz` over the modules of `tools/packaged-modules.lock.json`
and the same two policy documents, installed under
`%LOCALAPPDATA%\DayZ_MCP\windows-launchers\dayz-test-v1`.

- **When it is used:** Windows only, when no launcher registry exists beside
  the package and `dayz-mcp setup` has installed the bundle.
- **What setup does for it:** writes the launcher policy (a new policy keeps
  `mods` (a junction to `mods-store`), `build-temp` and `dayz-test-dev\<mod>`
  under `%USERPROFILE%\DayZ_MCP\`, because the worker and AddonBuilder can run
  inside a packaged app that virtualizes `%LOCALAPPDATA%` while the daemon
  starts DayZ outside it; creates `@<mod>\Addons` in the mods store; with no
  project flags and no policy creates the starter mod `MyFirstMod` in
  `%USERPROFILE%\DayZ_MCP\projects\MyFirstMod`; with an existing valid policy
  adds an unknown project and keeps the previous file as
  `launcher-policy.json.previous`; when the mod folder it was given or found
  differs from the one the link `mods\@DayZ_MCP` or `mod_roots` names, moves
  both to the new folder, replacing the policy with the previous kept and
  repointing a junction link), and calls `windows_launcher.install(policy)` on
  every run whose policy is `written`, `updated` or `existing`, which also
  repairs a bundle an update of the package left stale. Its `dayz_test_run`
  report answers `ready`, `build_ready` and `launcher` (`kind`, `ok`,
  `projects`, and `error` and `remedy` when it is not ok; `detail` carries the
  first line, at most 300 characters, of the installer error when `error` is
  `python_launcher_install_failed`, and when that line is
  `identity_open_failed:<path>` the remedy names the folder or file this
  Windows user cannot open); on those folder moves `policy` carries `mod_folder` with
  the new folder. Before calling the installer it checks the folders the
  policy names (`default_source`, `dev_root`, `mod_roots`, `mission_roots`):
  the first one not on disk answers
  `python_launcher_folder_missing`, with a remedy naming the project, the
  folder and the policy file. A folder whose parent this Windows user cannot
  open is not called missing: the installer then answers
  `identity_open_failed:<path>` and its remedy names the folder. A policy
  that names a missing `DayZDiag_x64.exe`
  answers `python_launcher_game_missing`, as before. An installed bundle with a
  file open in another program answers `python_launcher_bundle_in_use`, with a
  remedy to close the games (`dayz_test_stop`) and the MCP clients that use it,
  then run `dayz-mcp setup --json` again.
- **What it checks:** the bundle is verified again on every open, the same
  verification `_launcher_bundle_ready` uses; an existing policy is checked
  with the builder's own `validate_launcher_policy_source` and refused
  (`blocked`, untouched) when it does not pass. A policy whose
  `DayZDiag_x64.exe` is not on disk (the game folder was moved or removed)
  leaves `ready: false` with the launcher error `python_launcher_game_missing`
  and a remedy naming the policy file to rename aside; the policy is not
  rewritten and the bundle is not installed. In an installed copy doctor
  warns `PYTHON_LAUNCHER_NOT_READY` with the `dayz-mcp setup --json` remedy
  when that verification fails, and says nothing when it passes.
- **What it does not do:** it does not approve each program that a child
  loads; the compiled launcher's debugger gate does that and this one does not.
  It has been started with the real game: DayZ 1.30.164484, server and client
  on one Windows 11 PC, with the policy and the sample mod that `setup` writes,
  once without a build and once with `build=true`. The rest has been tried with
  a small program in the place of DayZ.

### Automatic renewal after a Steam update

When the only thing that changed is a sealed external (a DayZ Tools or DayZ binary Steam
rewrote), the daemon renews the bundle by itself, without a human and without a PowerShell:

- `dayz_test_run` (and its preflight) load the bundle once; if the loader answers
  `invalid_native_launcher_bundle__external_drift`, the tool asks the daemon
  (`POST /admin/renew-native-launcher`) to rebuild offline and reproducibly and replace the
  registry row, then reopens exactly once. The answer carries `launcher_renewal`
  (`status`, `drifted_count`, manifest and registry hashes, `duration_s`).
- If the renewal is refused, the tool answers `launcher_renewal_refused_<reason>` instead of
  the bare drift token, and the daemon's audit log (`audit/events.jsonl`, event
  `native_launcher_renewal`) keeps the paths, old and new hashes, the signers seen and the
  build duration.
- `launcher_renew(dry_run=true)` is the explicit MCP tool; `dry_run` only classifies: it
  builds nothing and writes nothing.
- A human outside the app can run the same logic from `tools/`:
  `python -m dayz_mcp.launcher_registry_update renew-native --dry-run --json` and then
  without `--dry-run`. Exit code 0 means renewed, already fresh or (dry run) renewable; 3 means
  refused or an incomplete replace, and `--json` prints that verdict (with `reason`, and
  `phase`/`before`/`after` for an incomplete one). An incomplete renewal is named
  `launcher_renewal_incomplete_<reason>` by the tool, never as a refusal.

What it refuses, always: a run in flight, or another session's lease in any slot (`active`,
`granting`, `releasing`, or a pending handoff); a drifted file outside the sealed external set,
or one that is a link, a junction or a hardlink (or sits under a junction); a signer different
from the one observed when the bundle was sealed (signed vs unsigned included), and a signature
that cannot be read at all (`signer_probe_failed`); **any** module the builder packages changed
on disk — not just the four source pins, the whole set is compared byte for byte with the
installed `app.pyz` — plus `build_native_launcher.py`, `dependency-lock.json`,
`src/app_main.py`, `src/launcher.cpp` and the host policy, including the `worker-runtime.json`
document (the fields the request policy does not carry: diag executable, game directory, mission
aliases, extra arguments, and what `addon_roots.h` embeds); a CPython cache or toolchain that is
not exactly the locked one (`--offline` never downloads); a file still moving between two reads
1.5 s apart; and a second attempt for the same manifest within 120 s of a failure. Everything it
does not know how to prove is a refusal with a `next_step`, never a guess.

After the build and before the replace, the new `closure-manifest.json` must seal exactly the
`(size, sha256)` of externals that `classify()` approved, and the changed files must still carry
the signer the journal recorded; otherwise nothing is replaced, the registry keeps the old row
and the journal is not refreshed (`build_sealed_unapproved_externals`, phase `verify`).

The signer baseline lives in `<tools>\launcher-signers.json`, beside the
`approved-launchers.json` of the tools tree that owns the bundle, and is written by
the first successful load of each manifest. A replacement candidate's baseline is
published only after its registry row is applied: a replace that fails before the
row leaves the previous bundle's baseline in place. The old global journal in
`%LOCALAPPDATA%\DayZ_MCP\launcher-signers.json` is a read-only migration source: rows
bound to the current manifest are still read from it when the per-tree journal has
none, and nothing writes it anymore. A bundle installed before this feature has no
baseline: the first refusal is `no_signer_baseline`, and one successful `dayz_test_run`
records it in the per-tree journal so the next Steam update can be renewed automatically.

Each project may also carry `server_extra_args` and `client_extra_args` (optional lists, empty by default): DayZDiag arguments the host adds to that project's managed server and client launches, after every argument the launcher sets and in the order given. The offline role gets neither list. Only this file sets them: no `dayz_test_run` argument and no request-v1 field can name them, and `request-policy.json` does not carry them. A non-empty list is sealed in `worker-runtime.json`, whose sha256 the closure manifest pins, so it changes only through a rebuild and the registry renewal of step 9. For example:

```json
"server_extra_args": ["-doWeaponLog", "-freezecheck", "-newErrorsAreWarnings=1", "animdebugger=true"],
"client_extra_args": ["-doWeaponLog", "-newErrorsAreWarnings=1", "animdebugger=true"]
```

The builder refuses anything else with `policy_source_schema`, and the sealed worker refuses it again with `runtime_policy_invalid` before any launch:

- At most 32 entries per list and 256 characters per entry.
- Each entry is `-name`, `-name=value` or `name=value`. `name` is an ASCII letter followed by up to 63 ASCII letters, digits or `_`; `value` is one or more printable ASCII characters other than space and `"`. Each entry is passed as one argv element, so nothing needs quoting, and nothing that would need it is accepted.
- A name appears at most once per list (case-insensitive, leading `-` ignored).
- No name the launcher manages, compared case-insensitively with the leading `-` ignored: `x`, `y` and `par` exactly, and any name that starts with `server` (which covers `serverMod`), `config`, `profiles`, `mission`, `mod`, `port`, `connect`, `name`, `window`, `noPause`, `filePatching`, `startNavmeshDataServer` or `storage`. These are every flag the worker emits for the server, client and offline roles, plus `storage`, which would move persistence away from the mission storage the lifecycle rotates, and `par`, because `-par=FILE` reads more arguments from that file and this check does not see them. The prefix match also refuses look-alikes such as `-modded` or `-serverProfile`.

`allow_retail_server` and `retail_server_executable` are the two host-policy keys behind `server_executable="retail"`. They go together in a project: set `allow_retail_server: true` and point `retail_server_executable` at a local absolute path whose file is `DayZServer_x64.exe`, and the builder refuses one without the other (`policy_source_schema`). The daemon only starts the server of the Steam app that sits beside its game: `DayZServer` beside `DayZ`, `DayZ Server Exp` beside `DayZ Exp`. They are set only in this host policy and the sealed `worker-runtime.json`; no `dayz_test_run` argument sets them, and changing them takes the rebuild and registry renewal of step 9.

Locate the file with `--policy PATH`, then `DAYZ_MCP_LAUNCHER_POLICY`, then `%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json`. An empty env value is an error, not a fallback. The published example is never selected.

When the builder refuses a policy with `policy_source_schema`, `setup` says which project and key failed: its `detail` names them and the remedy ends with the same phrase.

Exceptional `python -m dayz_mcp.admin_cli` release/reconcile operations require a real interactive TTY, a non-empty reason, and exact typed confirmation. They are not MCP tools and are not a normal queue-bypass mechanism.

## Steam client DLLs in the AddonBuilder tree

A LOAD_DLL is approved only for an AddonBuilder-tree process (AddonBuilder itself or one of its pinned helpers), only for one of seven basenames (`cserhelper.dll`, `gameoverlayrenderer.dll`, `gameoverlayrenderer64.dll`, `steam.dll`, `steamclient.dll`, `tier0_s.dll`, `vstdlib_s.dll`), only when the file's parent is the pinned Steam directory, and only when WinVerifyTrust accepts that DLL on the debug event's own file handle as Valve-signed. Measured 2026-09-30, AddonBuilder.exe loads `steam.dll` from that directory; the 2026-09-29 run did not. `steam.exe` does not authorize the load. It only chooses the directory: exactly one live `steam.exe`, opened `GENERIC_READ` with `FILE_SHARE_READ` and no write or delete share, must be the same file (volume serial and file id) as a re-query of that process image and as HKCU `Software\Valve\Steam` `SteamExe`, and that held handle must itself be Valve-signed.

The same 2026-09-30 run starts `<pinned Steam directory>\bin\x64launcher.exe`. That process is admitted only when every one of these holds: the resolved path of the debug event's own file handle is exactly that file (that one subdirectory, that basename, compared case-insensitively); WinVerifyTrust accepts the image as Valve-signed on that handle, the same way it does for the DLLs; the AddonBuilder root of this run is still alive; and the launch still fits the helper-launch cap (64). The new process must arrive on this run's job, and the file identity is checked again after the signature. It counts against that cap. It does not join the helper set, so its own DLL loads stay on the ordinary image rule and do not use the Steam basename list. Any other path, any other name, a missing Valve signature, a launch before AddonBuilder has started or after it has exited, or a launch past the cap is rejected.

Residual: the running image can be renamed away before that open. Binding the process image section to a file handle would need an undocumented API, which this check does not call. A rename before the open is rejected when the re-query names a different file; a rename or replace after the open fails because the handle shares neither delete nor write. The property that authorizes the load remains the DLL's own handle plus the pinned directory.

## Idle warden

The daemon reads `%LOCALAPPDATA%\DayZ_MCP\idle-warden.json` on every warden cycle. The file sits next to `runs.json`. It has one field, `enabled`: a missing file or the JSON object `{"enabled": true}` turns the warden on; `{"enabled": false}`, a file that cannot be read, and any other JSON (including `"enabled": "true"`, `1`, or extra fields) leave it off. While it is off the warden does not take a lease, adopt a run, enqueue a bridge command, or change `use_state`.

The warden's close and fallback stop run one more check after the Win32 read for that target and immediately before `WM_CLOSE` or `terminate`. The check covers the switch, the launcher queue by full session id, human input, and the target's full process identity from the same process-guard snapshot the rest of the lifecycle uses. Residual contract:

- no effect after any doubt observed up to the final check of the first effect
- the only residual window is between that check and the syscall
- after the first effect, no foreign target is touched, and the outcome says so

## Cookbook

Short call sequences for a cold consumer. Use `playbook_run(name, params)` for a named checklist; CLI runner usage is in [`playbooks/README.md`](../playbooks/README.md).

### Capture tandems (step 0)

Before `dayz_test_run(mode=all)` plus `capture_screenshot`, the host desktop must be interactive and not all-black. `dayz_test_run` waits up to 30 s on a client-starting run (including preflight), then aborts:

- `session_locked` — Windows session locked or on the secure desktop.
- `desktop_all_black` — desktop screenshot `meanBrightness<=1` and `nonBlackRatio<=0.01` (sleep / closed lid).
- `desktop_probe_timeout` — the brightness probe did not finish inside the 30 s budget (hung/asleep grab).
- `desktop_probe_failed` — Windows grab raised; launch is refused. Non-Windows `desktop_probe_unsupported` does not block.

A display in power-save can pass this check: in one report (inbox d490) every capture read `frame_client_all_black` on a run started 6 min after the last input, under a 5 min display timeout. When a client-starting `dayz_test_run` succeeds, preflight included, its answer gives `session_idle_s`, the seconds since the session's last input, and `display_timeout_s`, the display-off timeout of the active power scheme for the current power source (`0` never), read after the check. Either is `null` when Windows did not give it, the timeout also when Windows reports neither AC nor battery power; any other answer has them `null` or leaves them out. When `session_idle_s` is past a non-zero `display_timeout_s`, the display may already be off (an application can hold it on). The same answer gives `lid_closed`: `true` when the PC has a lid and the lid switch reports it closed (0), `false` when it reports it open (1), and `null` when the PC has no lid or the read failed, with the same rules for when it is given. A `frame_client_all_black` capture on a closed lid names it in its error and says to open the lid or connect another display; with the lid open or no lid the error is the code alone. An unattended capture plan needs the display kept on before the user leaves: the MCP does not keep it awake.

Do not start a capture tandem after `frame_client_all_black`; that error is the in-run symptom of the same host state. Unlock or wake the host and retry `dayz_test_run`.

### Bridge load counters

`bridge_status()` exposes `server_peer.load` and `client_peer.load` from each
bridge's last announcing poll. These measurements reset with that bridge;
retiring a bound instance clears its reading. They are not process CPU usage.

| Field | Meaning |
| --- | --- |
| `cmds` | Non-null commands actually dispatched, including rejected commands. Queued commands count when drained, once per command, not per poll. |
| `cmd_bytes` | Bytes of result JSON bodies submitted to asynchronous POST, measured by byte-string `Length()`. Includes error results and later job results; excludes HTTP overhead and does not confirm receipt. |
| `busy_ms` | Sum of synchronous dispatch durations from `TickCount` CPU ticks, in whole milliseconds, with the sub-millisecond tick remainder (ticks mod 10000) carried into the next dispatch; not mission `GetGame().GetTime()`. Includes dispatch rejection and synchronous result serialization/submission; excludes later async jobs, HTTP waits and idle polling. Short dispatches accumulate through the carried remainder; this is elapsed time, not CPU time. |
| `last_cmds_per_poll` | Command array size in the last successfully parsed non-empty poll. Retained across empty polls; a gauge, not a cumulative count. |
| `init_attempts` | Calls to `TryInit`; initialization activity, not command load. |
| `polls` | Poll requests sent; follows the poll clock even while idle. |
| `last_poll_interval_s` | Seconds between the last two sent polls (0 for the first); a poll-clock gauge, not command load. |

Integer counters and the command-count gauge saturate at 2000000000. The poll
query carries `ia`, `pc`, `lpims` (interval in ms), plus `cc`, `cb`, `bms`, `lcp`.
The legacy triple remains required and atomic; each new field is optional and
accepts one ASCII decimal integer from 0 through the cap. Malformed, negative,
duplicate or over-cap work fields are ignored individually, preserving that
instance's previous valid value. Unannounced fields stay null, including the
new fields on an older PBO. Updates reach status on the next poll; status itself
dispatches no game command. Empty polls leave work counters unchanged, though
previously queued dispatch or a pending job's result can still add work.

Requires a rebuilt PBO for the new counters; bridge version and argument
contracts are unchanged. Measured in game on 2026-11-20 (DayZDiag 1.30.164289,
main `43215db`, runs `133714d1` and `b1c542af`, no other session sending
commands):

- At rest, 120 s with no calls but `session_heartbeat` left `cmds`,
  `cmd_bytes` and `busy_ms` unchanged on both peers while `polls` rose by 133
  or 134: before a load in run `133714d1`, and after one in run `b1c542af`.
- Under load, in each run, 100 server calls
  (`telemetry_read(mode="object_at")`) and then 100 client calls (`camera_get`)
  raised each peer's `cmds` by exactly 100, `cmd_bytes` by 297000 on the server
  and 225642 on the client, and `busy_ms` by 25 or 26 on the server and 14 or
  15 on the client (about 0.25 and 0.15 ms per call); `last_cmds_per_poll`
  read 1.
- `last_poll_interval_s` read about 0.9 s at rest and 0.299 s under load on
  both peers.
- A reading taken right after a peer's last call was one command behind: that
  command reached status on the next poll.

Whether `busy_ms` matches the real dispatch time was not measured. The
four-state process-CPU baseline remains separately unmeasured
(`empty_load_baseline_record()`).

### Read a reply: `ok` and `error`

Every reply from a tool that goes through the game bridge (the game verbs, such as `surface_query`, `scene_raycast` and `world_spawn`) is a bridge result with `ok` and `error`.
`ok` arrives as 0 or 1, and `error` stays empty when nothing failed, so an `error` key that is present but empty is not a failure.
In one measured run, 264 of 264 `surface_query` replies and 1489 of 1489 `scene_raycast` replies came with an empty `error`, `ok` 1 and valid data.
A failure shows as `ok` 0 with a named error, or as an error of the tool call itself (`Error executing tool ...`).
A reply whose JSON carried a number with no JSON form (`NaN`, `Infinity`, `1.#IND`, ...) arrives with those values as `null` and every lost path named in `non_finite_fields` (twenty at most, in reply order), so a `null` there is a number the game could not serialise and not a measured zero.
When the reply still does not read as JSON, the tool fails with `reply_not_json` and the position of the break: the game did answer, so an order that changes something may already have run and has to be checked before it is repeated. When the daemon has something to undo for that order (a hold, a look, a drive, a camera path, an AI group), it sends the release at that moment; with a full command queue it cannot, and the answer does not say so.
Where a tool has its own result field, that field decides; `wait_for` no longer answers a plain result when its budget runs out (see below), so `satisfied` is the field that decides a wait that did answer.
The lifecycle and session tools that the daemon answers itself (`dayz_test_run`, `dayz_test_close`, `session_*`, `bridge_status`) have their own shapes; `dayz_test_close` has no `ok` at all.

### Wait for a player

1. `session_status()` — confirm the lease is free (`owner` null, `grace` null, empty `queue`; `claimable: true` alone does not say so) and read `box` (occupied runs/foreign/ports) before launching.
2. `bridge_status()` — `version_state` is ok and `server_peer.last_poll_age_s` is small. The first call of a session may return `daemon_unavailable`; retry once. Box occupancy lives on `session_status`, not on the cheap `/status` health probe.
3. `wait_for(condition="log_matches", pattern="OnStoreLoad SUCCESS")` — player finished `OnStoreLoad`. Other Diag 1.29 needles that do appear: `"Create entity type 'SurvivorM_"` and `config loaded`. For a needle printed at mission start, such as `config loaded`, pass `lookback_from="launch"`: no `lookback_lines` value reaches that far back. Never wait for `connected to server`; that string is not written.
4. `wait_for(condition="players_at_least", value=1)` — at least one connected player.
5. `query_all_players()` — `{ok: 1, server_time_ms, server_id, players: [{uid, name, pos: [x, y, z], health (0..1), in_vehicle, godmode}]}`. An empty `players` list is success with zero players, not an error. `uid` is SteamID64 (`PlayerIdentity.GetPlainId()`); `name` is `PlayerIdentity.GetName()` (needs a PBO built from this release). `query_all_players(name=...)` returns the one `{name, uid}` whose name matches exactly after trim, case-insensitively: none is `player_not_found`, several is `ambiguous_player_name` listing every candidate, blank is `bad_args`, and it never picks one. With no game running, it returns the `game_not_ready` envelope unchanged instead of `player_not_found`. The presence census, the server's clock and the server's session id therefore arrive in ONE result (needs a PBO built from this release): `server_time_ms` is `GetGame().GetTime()` read on the server in that dispatch — milliseconds since the engine started, not the daemon's Python clock (`_server.t_poll_sent` and friends in `loopback.py`) — and `server_id` is an integer from 1 to 2^31-2, drawn once when the server's scripts load, constant for the life of that server and different after a restart. `server_id` is built from nothing a player owns (no uid, name or Steam id) and neither key is ever logged with a player. A PBO older than this release omits both keys instead of sending `0`. Only `query_all_players` results carry them — the daemon drops both from every other verb's result — so their presence names the answer that measured them. `server_time_ms` 0 is the clock of a server that has only just started; a `server_id` is never 0.

A wait that runs out its budget is a tool error: `wait_for_timeout: {json}` (the MCP host prefixes error text with its own `Error executing tool ...`, so match the `wait_for_timeout: ` token, not the start of the text). The JSON object carries what the old unsatisfied answer carried -- `satisfied` false, `timed_out` true, `condition`, `elapsed_s`, `probes`, `observed`, `not_ready_probes`, `last_error` and `scanned` -- so a caller that only reads whether the call failed cannot take a failed wait for a condition that held. Pass `on_timeout="return"` to get that unsatisfied answer as a normal result instead, for a bounded pause or a negative check; `on_timeout` is `"error"` by default and any other value is `bad_args`. A condition that holds is never an error. `timeout_s` above 600 is rejected up front with `bad_args: timeout_s must be <= 600` (never clamped). With the game off, the first probe aborts with `game_not_ready` (the daemon is up but the target peer is down, so the `version_blocked`/`lease_required` enqueue error is remapped to `game_not_ready:reason=...`); with no daemon at all it aborts with `daemon_unavailable`.

`pattern` is a plain **substring**, not a regex: pass `[DayZ-MCP]`, never `\[DayZ-MCP\]`. An escaped pattern matches nothing and reads exactly like a mod that printed nothing. `lookback_lines` (default 200, max 2000) rewinds the initial markers by N lines; `lookback_from="launch"` instead scans this launch's logs from byte 0, the only way to reach a line printed at mission start. Measured 2026-08-21: `config loaded` sat at line 20 of a 132,632-line `script_*.log`, and was absent from that launch's `.RPT` entirely (0 hits in 165,669 lines) because the RPT only starts mirroring `SCRIPT` output about 16 s in. Every result carries `scanned`: which files were read, how many lines each gave, `readable` per file, and `scan_truncated` when a launch scan hits its 64 MiB ceiling. `observed` is the last line seen, not proof of what was searched -- read `scanned` for that.

Copy a log tag from a real line, spaces included. The script log pads its tags: an error reads `SCRIPT    (E)` (four spaces) and an info line `SCRIPT       :`, so `SCRIPT (E)` with one space matches nothing. Long lines reach the file whole on the DayZDiag that `dayz_test_run` starts; a retail DayZ can cut them. Measured 2026-11-09 on the development PC: none of 5,272 error lines had one space; DayZDiag 1.30 wrote `Print` lines of up to 449 characters whole; a retail 1.29 script log cut every line at 255 characters, its 15-character timestamp included.

`logs_since(marker=None, max_lines=200)` reads the active run's `script_*.log`, `.RPT` and `.ADM` (server and client profiles), tail-capped at the last 256 KiB per file, and returns a `marker` for the next call. No lease. A `.ADM` (any name ending in `.adm`) is included only when the run has a start time and the file's mtime is at or after that floor. Without a start time no `.ADM` is read. DayZ writes one only when the server was started with `-adminlog` (`dayz_test_run(server_adminlog=true)`, mode `server` or `all`). Player chat is in that file (`Chat("Name"(id=<hash>)): text`, plus Connect/Disconnect), not in the script log or the RPT.

A named instance writes those logs under `dev_root\_server\profiles-<token>` and `dev_root\_client\profiles-<token>` (offline uses the client leaf). `logs_since` reads both role leaves of that token, and so does `wait_for(condition="log_matches")` without `role`; with `role` it reads only that role's leaf (`offline` the client's). `wait_for(condition="file_matches", role=...)` reads one file under one role's leaf: `server` (the default), `client`, or `offline` (the client leaf). The default instance stays on `profiles`. Artifacts reported by `dayz_test_run` / `dayz_test_stop` use the same leaf.

DayZDiag defines `DIAG_DEVELOPER` but `IsDebug()` is false there, so vanilla never registers `PluginInventoryDebug`, which `DayZPlayerInventory` reads without a null check. The addon registers it with the plugin's own defaults (the retail branch at every read), and each peer's script log gets `[DayZ_MCP] diag PluginInventoryDebug registered=1` (`registered=0` when it is still missing) every time a mission starts its plugin manager; match it with `lookback_from="launch"`.

On those builds the addon also registers `PluginConfigDebugProfile`, which vanilla's `PluginItemDiagnostic.OnInit` needs (#292). All plugins are created before any `OnInit` runs. The profile loads preferences and presets and saves missing defaults to `$profile:ScriptConsole/debugProfile.cfg` (reading legacy `$profile:debugProfile.cfg` when the folder is absent). The single diagnostic line above still reports only `PluginInventoryDebug`.

### Spawn safely

1. `session_ticket(op="open", purpose="spawn")` — keep `lease_token`; call `session_heartbeat(lease_token)` before the 120 s TTL. If the queue is held, use `session_acquire_wait(purpose="spawn", max_wait_s=...)` instead.
2. `playbook_run(name="place_safely", params={"x":..,"z":..})` ([`playbooks/place_safely.toml`](../playbooks/place_safely.toml); runner: [`playbooks/README.md`](../playbooks/README.md)). The playbook is DRAFT (its lifecycle still wants a two-agent cold probe), but `canopy_dy` is `calibrated` (2026-08-19): an S2 canopy FAIL is a real FAIL that stops the playbook — it is not downgraded. DRAFT still means a PASS does not certify a safe site. Do not spawn unless S2 is a clean PASS. S4 checks only the vertical column (`entities_query` radius 5; WARN if `count_total > 25`) and players inside `clear_r`; it does not detect lateral solids. Manual substitute: `surface_query(x, z)`, then `scene_raycast` down the column, then `entities_query` plus `query_all_players`.
3. `world_spawn(type="CivilianSedan", pos=[x, surface_y, z], flags=0)` after a clean PASS, with `surface_y` from `surface_query`. `flags=0` uses `ECE_PLACE_ON_SURFACE`; `y=0` in `pos` means on the ground. Verified: `type="CivilianSedan"`, `pos=[7086, 0, 7726]` → `pos_real` y=`297.03`. If the player will go more than 100 m from it, add `lifetime_s` (seconds): the mission's CE deletes an entity whose economy lifetime has run out once no player is within `CleanupAvoidance` (100 m), and a `CivilianSedan`'s is 3 s. The reply's `lifetime` gives `remaining_s` and `max_s`.
4. Living infected: `world_spawn(type="ZmbM_CitizenASkinny_Blue", pos=[x, surface_y, z], flags=3108)` (`ECE_PLACE_ON_SURFACE|ECE_INITAI|ECE_CREATEPHYSICS`). Without `ECE_INITAI` the infected has no AI.
5. `object_delete(object_id)` on the returned `object_id` when finished.
6. `session_release(lease_token)`.

### Report friction or a bug

These mailbox tools work with no game and no daemon.

1. `pipeline_inbox(limit=20)` — see whether the item is already filed. Optional `kind` filter; `include_resolved=false` by default.
2. `pipeline_feedback(kind="bug", title="...", body="...", project="")` — `kind` is `bug`, `request`, `finding`, or `tool_contribution`. `title` ≤ 120 characters; `body` ≤ 8000. Body template: `tool / args / error / repro`. Returns `id` `fb-YYYYMMDD-HHMMSS-hex4`. Over-length or an invalid `kind` fails with `bad_args` (the field is not named). The inbox stays on this PC only and is sent to nobody; a dayz-mcp bug worth telling its authors about goes, if the person wants, to https://github.com/willy92wins/dayz-mcp/issues, and the agent does not open it on its own.
3. `pipeline_resolve(feedback_id, resolution)` to triage (append-only; nothing is deleted).

## Host vsock failure: official stdio plan B

**Plan B is the installer `--client` stdio server**, the same argv
`install_mcp.build_client_args` / `install-mcp.ps1` register for Claude and
Codex. Spawn it yourself and speak MCP JSON-RPC on stdin/stdout. This repo
cannot see the agent host's MCP channel; if that host reports a dead transport,
follow the host runbook. Do not treat a host-channel failure as
`daemon_unavailable`, a missing key, or a game-off state.

Default registered shape (Claude; Codex only changes `--client-platform`):

```text
.\.venv-mcp\Scripts\python.exe -m dayz_mcp --client --keyfile .\.dayz_mcp.key --port 8765 --require-version --idle-timeout 1800 --client-platform claude
```

Pass the installer's `-Port` / `-KeyFile` (or `--port` / `--keyfile`) when those
are not the defaults. `--keyfile` is the installer file path, not the key
bytes. Do not add `--embedded` and do not bind a second listener on the shared
port. Route `initialize`, `notifications/initialized`, `tools/list`, and every
`tools/call` through this process. Close it at session end.

Print that official argv, or probe `tools/list` with 3 attempts, 2 s linear
backoff (`2`, then `4`), and a **15 s read timeout per attempt** so a hung
handshake cannot block the remaining budget:

```text
.\.venv-mcp\Scripts\python.exe -m dayz_mcp.stdio_bridge --print-command
.\.venv-mcp\Scripts\python.exe -m dayz_mcp.stdio_bridge --probe
```

`--probe` exits after the check. Keep a separate long-lived `--client` process
for the session. Constants: `tools/dayz_mcp/stdio_bridge.py` `PLAN_B_ATTEMPTS`,
`PLAN_B_BACKOFF_S`, and `PLAN_B_READ_TIMEOUT_S`. Permanent probe failures —
including unknown/unclassified exceptions (`stdio_probe_failed`) — are not
retried. Known permanent codes include `keyfile_missing`, `keyfile_unreadable`,
`unauthorized`, `import_error`, `daemon_unavailable`, `config_mismatch`, and
`host_channel`. Only classified transient handshake/connection errors
(`handshake_timeout`, `connection_refused`) are retried inside the 3-attempt
budget.

## Troubleshooting

- Host MCP channel failure (only if the *host* reports it, e.g. vsock / `McpStartupError`): spawn the official stdio `--client` above. A probe `code` of `keyfile_missing`, `unauthorized`, or `daemon_unavailable` is not a host-channel failure.
- `bridge_status.server_peer.last_poll_age_s = null`: the server-side bridge has not polled; check server profiles and mission config.
- `bridge_status.client_peer.last_poll_age_s = null`: the client-side bridge has not polled; check `client_profiles\dayz_mcp.json`.
- `legacy_blocked`: `--require-version` is on while running the 4A bridge. Keep it off until the 4B PBO sends `ver=`.
- `version_mismatch`: bridge or game version does not match the MCP server config.
- `version_blocked` with the game off means no DayZ peers, not a protocol mismatch.
- `lease_required`: call `session_acquire_wait` before the mutating tool.
- Timeout errors include peer liveness so you can distinguish a quiet peer from a command-level failure.
- `CONFIG_EMBEDDED`/`CONFIG_MISMATCH`: the finding's remedy is `dayz-mcp setup --json` (with `--instance NAME` on a named instance), which rewrites the registration of that platform, also one with `--embedded` or `--daemon`; any other option that someone added stops it with `registration_would_drop_options`. `python install_mcp.py --pin-clis` then `python install_mcp.py --register --allow-option-removal` also repairs both registrations. Do not fall back to embedded.
- `PROCESS_UNREGISTERED`, `RUN_STALE`, or `RUN_IDENTITY_MISMATCH`: preserve the process and manifest for explicit lifecycle/admin review; doctor performs no cleanup.
- `PROCESS_SCAN_FAILED`: the process snapshot is unknown, so the result is fail-closed rather than clean.
- `PROCESS_SCAN_DECODE_FAILED`: process-scan output could not be decoded; fail-closed and distinct from a missing process.
- `DAEMON_STATUS_OK` (INFO): the listener on the registered port was identified, its `/status` read, and the coordination and credential checks raised nothing; a report with no `DAEMON_*` code at all means the daemon checks did not run.
- `RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED`: all ten `runs.json.bak-preprune*` slots are taken and one of them, or `runs.json.bak-preprune.targets`, does not read as a manifest with a `runs` list, so the next load-time prune gives up and the manifest keeps growing; `path` names the first such file. Ten readable backups are not a fault: that prune folds their EXITED runs into `runs.json.bak-preprune.targets` (one entry per profiles and mission pair) and frees the slots. Do not move or delete the backups or the `.targets` file by hand: the loopback reads them to restore harness profiles at startup. Move aside only the file the finding names; the doctor still performs no cleanup.
- `MANIFEST_BACKUP_RETENTION_STALLED`: the store keeps the newest 200 manifest backups under `lifecycle-recovery-faults/backups`, plus every backup the checkpoint pointer or a fault names, removing at most 128 per checkpoint. The warning means the directory holds more than twice that number, or a blocker (named in the finding) keeps the prune from removing anything. Repair or move the named blocker aside; the doctor still performs no cleanup.
- `daemon_reaccreditation_failed_open_new_session: reaccreditation_stage=<stage>. <remedy>`: the code keeps its name, but opening a new session cures none of its stages, because a new session derives the same authority from the same registration. The stage names the step that failed and the text after it is that step's remedy:
  - `replay_identity`: the process on the daemon port still fails the identity check against the registration after one re-accreditation. A retry or a new MCP session repeats the same check. What cures it is a new daemon generation started from the registered argv: the daemon exits by itself after its `--idle-timeout` with no game polls and no client requests, or the host operator stops that daemon process outside MCP, and the next client call starts a new one. There is no MCP verb that stops the daemon. The doctor shows what the listener fails.
  - `replay_transport`, `replay_deadline`: the replay was not sent and nothing ran. Retry the call.
  - `replay_response`, `identity_after_send`: request bytes may have left this client, so the request may have run. Call `session_status` before repeating a mutation.
  - `replay_unauthorized`: the replacement daemon refused this client's credential and nothing ran. Retry once; a second refusal makes the client read the pinned keyfile again.
  - `refresh_retry_identity`: the daemon changed during a credential retry and nothing ran. Retry once; if it fails again as `replay_identity`, follow that remedy.
- `dayz_test_run` or `dayz_test_stop` with `error_code: internal_failure`: the sealed dayz-test-v1 worker ended on an exception it does not classify. The result carries `reason: sealed_worker_exception` and `exception_class: null`, because the sealed worker reports only its code and the class never leaves it. When the serving process's own sources are stale or unknown (`bridge_status.server_modules.status`; a `dayz_test_run` result also says `caller_tool_registry_stale: true`), `remediation` says to call `server_reload` when the tool list includes it and to reopen the MCP client otherwise: a server process older than the files on disk can build a request the sealed worker on disk does not accept. Otherwise it says to retry once and report a repeat with `pipeline_feedback`.
- The daemon exits with code `78` (`daemon_python_not_approved`) when an interpreter other than `tools\.venv-mcp\Scripts\python.exe` starts it. It prints one line naming both interpreters and does not fall back. Create that venv with `tools\install-mcp.ps1`, which installs this package into `tools\.venv-mcp`, and start the daemon with its `python.exe`.
- Known limit (B1, Auditor P2): a harness launch writes `"profile":"test"` into `<profiles>\dayz_mcp.json`, also over the config the installer wrote, and does not remove it when the instance is retired. Starting that profile later by hand or as a live server turns godmode and its water/energy refill on by default for every player. Before reusing such a profile, delete the `profile` key from that file or restore the original file.
- A `SCRIPT (E)` stack trace at DayZDiag client start, after `Module PluginConfigDebugProfile is not Registred in PluginManager.c!` (vanilla's spelling), is expected noise, not a fault (fb-20260930-183648-a41e). `PluginItemDiagnostic.OnInit` asks for `PluginConfigDebugProfile` (`pluginitemdiagnostic.c:94`), vanilla registers that plugin only when `IsDebug()` (`RegisterPluginDebug`, `pluginmanager.c:88`), and under `DIAG_DEVELOPER` `GetPlugin` prints the message and `DumpStack()` for a missing plugin (`pluginmanager.c:333-340`). The caller checks for null (`pluginitemdiagnostic.c:95`). The addon does not register the plugin on purpose: once created it reads the saved debug profile, `$profile:debugProfile.cfg` (`pluginconfighandler.c:9`, `pluginconfigdebugprofile.c:1380-1386`), and its `OnInit` loads the camera and weather presets from it (`pluginconfigdebugprofile.c:1071-1087`), which would let the diagnostic plugins apply saved debug settings to test runs. Leave that trace out of a `SCRIPT (E)` search.
- A DayZ crash can leave `CrashReporter.exe` holding the run's ports; `dayz_test_stop` on that run kills it. Two kinds are closed by hand: the reporters of a run retired before this release, which have no record, and a reporter refused as `crash_reporter_parent_unverified`, whose pid and ppid its audit row names. Before closing one, check that the process with that pid is this install's `CrashReporter.exe`, started after the run's launch (inbox 7417).
- Reading tool results from a script (inbox f4e6): parse the first text block that holds a JSON object, on its own (for `capture_screenshot` it follows the image; `dayz_knowledge_find` gives one such block per entry, and its whole list is `structuredContent.result`). Text blocks after the JSON are notices, not JSON: `lease_ttl_s=<seconds>` (or `lease_ttl_s=unknown`) while the caller holds the lease, and `SERVER_CODE_FRESHNESS <status>: ...` when the serving process's code is older than the files on disk or could not be checked. Joined, the blocks are not JSON, so `json.loads` on their concatenation fails. `lease_ttl_s` is also a field of that JSON unless the result is an error, and both notices are in the result's `_meta` (`lease_ttl_s`, `server_code_freshness`). A result with `isError: true` is an error: its first text block is the message, the same notices can follow, and it may hold no JSON object at all (a `capture_screenshot` error has none, and neither does a `dayz_test_run` request refused as invalid).

`telemetry_read` is exposed as-is. Known residual backlog: fixture line caps, radius/Inf hardening, and JSON-lines schema validation.

## MCP overlay schema (a429)

`bridge_status.tool_registry_remediation` changed at commit `80ed00b` (`fb-20260910-043740-a429`). There is no bridge-version bump: HTTP `/status` never published this field and still does not. Before `80ed00b` the value was a string. After that commit, `tool_registry_remediation == "reopen_mcp_client"` is False for **all** states, including `stale_client` (`null` and `{code, scope, applies_when}` are not a string). A leftover string check therefore never fires, so the MCP client is never reopened. Migrate to `isinstance(v, dict) and v.get("code") == "reopen_mcp_client"`.

| `tool_registry_schema_signal` | MCP `tool_registry_remediation` |
|---|---|
| `fresh` | JSON `null` — do not reopen the MCP client |
| `stale_client` | `{ "code": "reopen_mcp_client", "scope": "tools", "applies_when": "tool_registry_schema_signal=stale_client" }` |
| `unknown` | `{ "code": "reopen_mcp_client", "scope": "tools", "applies_when": "tool_registry_schema_signal=unknown; sources unverifiable, not a crash" }` |

Read `code` only when the value is an object. `scope` is never `daemon` for this field. `daemon_source_remediation` is a separate `null | { "code": "none", "scope": "daemon", "applies_when": ... }` when `daemon_modules` are stale or unreadable; `code=none` is not a kill verb and `reopen_mcp_client` does not refresh the daemon.

`fence.mutation_rejects_meta` (`kind=historical`, `blocks_now=false`) is MCP-only. Counter ints on `fence.mutation_rejects_by_code` stay ints.

`session_status.box.available_for` (`new_launch` / `adopt`) is MCP-only. HTTP `/status` omits it. An ownerless `RUNNING_IDLE` is adopt via `session_acquire_wait` when this session launched it or its `use_state` is `abandoned`; otherwise that grant is released and the answer is `box_protected`. It is not the `dayz_test_run` launch FIFO.
