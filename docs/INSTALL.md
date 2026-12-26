# Install and run on this machine

DayZ-MCP runs on Windows, next to the game it drives. This page is the
reference: the steps, what the installer does, and the host problems that fail
closed. The user install — Workshop item plus the v2.0 release wheel, finished
with `dayz-mcp setup --json` — is [llms-install.md](../llms-install.md); the
short version is [QUICKSTART.md](../QUICKSTART.md). The clone path described
below is the development install. To remove dayz-mcp from the PC, see
[Removing it](../llms-install.md#removing-it).

## What you need

- Windows, with DayZ, DayZ Tools and DayZ Server installed from Steam (the server talks to
  `DayZDiag_x64`; a run loads the vanilla missions of DayZ Server, a free tool in the Steam library)
- DayZ 1.30 (1.30.164484)
- Python **3.11 or newer**
- **Claude Code or Codex** installed as a native Windows executable — either
  one is enough, or both. The installed wheel path (`dayz-mcp setup`) registers
  the clients it finds, and `--clients claude`, `--clients codex` or
  `--clients claude,codex` chooses; see [llms-install.md](../llms-install.md).
  The clone installer registers whichever client it finds too, but it writes no
  daemon authority record: a Codex-only clone install registers and then stops
  at startup, because the daemon's provenance check still requires a Claude Code
  registration (see "Partial registrations and the provenance gate" below).
- A DayZ server you are allowed to run mods on. The daemon binds `127.0.0.1`
  only and sits on the same machine as the game it drives — there is no remote
  mode and no multi-user mode, by design. The reference deployment is a local
  DayZDiag server plus a client for visual capture; the server-side verbs need
  only the bridge mod loaded.

AddonBuilder also needs the **Visual C++ runtimes**. Without any of them it
dies with `System.BadImageFormatException: Could not load file or assembly
'SteamHelper.dll' ... (0x800700C1)` (exit `-532462766`) before packing
anything. Steam ships the installers under
`<Steam>\steamapps\common\Steamworks Shared\_CommonRedist\vcredist\{2010,2012,2013,2019}`,
but only runs them the first time a game is launched from its UI; on a clean
machine, run those installers yourself first.

## Choose the setup

- **Recommended:** DayZ-MCP with the
  [DayZ Modding Knowledge Pack](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack).
  The MCP exposes the live engine and the pack says how to write the mod. The
  clone installer pairs them by default; pass `-SkipKnowledgePack` to opt out.
- **DayZ-MCP by itself:** it also works alone, for example for an agent with its
  own DayZ knowledge. Its runtime responses remain actionable: `bad_args` names
  the rejected field and expected unit or scale; `wait_for` reports `satisfied`, `timed_out`,
  `observed` and `scanned`, and a wait that runs out is a `wait_for_timeout`
  error carrying them, so a failed wait cannot pass for a condition that held;
  `bridge_status.reason` names the readiness cause.

## Install from a clone

This is the development path: the Python environment is built from the checkout
and the addon is packed from `addon/`. The user path does not need a clone:
subscribe to the Workshop item, install the release wheel with `uv`, and finish
with `dayz-mcp setup --json`, as in [llms-install.md](../llms-install.md). The
rest of this section is the clone path.

```powershell
cd tools
.\install-mcp.ps1 -Register
```

`.\install-mcp.ps1 -Register` registers **Claude Code, Codex, or both** — by
default every client it finds. `-Clients claude`, `-Clients codex` or
`-Clients claude,codex` selects explicitly. It refuses only when no client is
installed (`installer_no_clients`), or when a client named in `-Clients` is not
installed: `registration check failed for Codex: command missing` (or the
Claude equivalent). A client it does not register is printed with the reason.
The pre-check uses `claude` / `codex.cmd`; registration then needs the native
`claude.exe` / `codex.exe`, and a selected client without one refuses with
`installer_cli_not_native_exe`. The `claude mcp add` / `codex.cmd mcp add`
lines the printed output shows are only for doing it by hand
(`tools/install-mcp.ps1`).

It creates `tools\.venv-mcp`, installs the pinned dependencies plus this
package, generates an API key, and writes the client configuration.

If a registration already exists, or a probe cannot be read, the script stops
and does not remove it. The Python installer's registration is one lock, one
journal and one recovery; re-register with
`python tools/install_mcp.py --register` from the repository root, or pass
`-ReplaceExistingRegistration` when you really want this script to remove and
replace the current registration (that drops options it already carries).

### The hardened Python path

`python install_mcp.py --register` talks only to native x64 `claude.exe` /
`codex.exe` recorded on this machine. Pin those first (writes under
`%LOCALAPPDATA%\DayZ_MCP\security\`):

```powershell
cd tools
python install_mcp.py --pin-clis
python install_mcp.py --register
```

`--pin-clis` records the clients it finds; `--clients codex` (or
`--clients claude`) limits it to one. If `claude` / `codex` on PATH are shims
(`.cmd` / `.ps1`), pass the native x64 executables with `--claude-exe` and
`--codex-exe`. Re-run `--pin-clis` after those binaries change.
`.\install-mcp.ps1 -Register` does not read that pin: it resolves the
executables itself and hands them to the Python installer.

A client that is installed but was never pinned is not dropped silently: with
no `--clients`, `--register` stops with `installer_cli_missing` and names the
`--claude-exe` / `--codex-exe` to pass.

### Partial registrations and the provenance gate

`-Clients codex` (or `--clients codex`) records a Codex-only registration and
writes its `tool_timeout_sec`. When the other client will still be missing at
the end of the run, the installer adds a `daemon_provenance_incomplete` warning
to its JSON result, and `install-mcp.ps1` prints it as
`warning: daemon_provenance_incomplete: …` (Python alone only emits the JSON);
`-Clients claude` on a host whose `~/.codex/config.toml` exists without a
`dayz-mcp` entry warns the same way. The warning is computed from the host
files (`~/.claude.json`, `~/.codex/config.toml`), not from the pinned manifest.

The clone installer writes no daemon authority record, so this gate is what its
daemon applies: the provenance check is sealed into the native launcher and
needs a Claude Code registration; when `~/.codex/config.toml` exists it also
needs the Codex registration. A Codex-only clone host registers and then stops
at client startup with `daemon_provenance_incomplete`, and so does a
Claude-only clone install on a machine whose Codex config exists without the
entry. Register both clients (or, for the second case, remove/rename that Codex
file) until the gate is relaxed; opening it needs a launcher rebuild and the
owner's approval. With a record from `dayz-mcp setup`, the daemon asks only for
the clients that were chosen.

`--pin-clis` keeps the other client's pinned entry when its executable is still
there and unchanged, so pinning one client does not break `dayz-mcp doctor` or
a later `--register` in auto mode.

### Client mode and progressive disclosure

In client mode the first tool list is compact: the session and lifecycle tools
plus the reads that need no lease. A lease reveals the rest; releasing it, or a
call that finds it expired or lost, hides them again, and the server sends
`tools/list_changed` each time. Claude Code does not re-list tools after
`tools/list_changed` (#93), so a client registered with `--client-platform
claude` lists every tool from the start, as `--no-progressive-disclosure` does:
that is now the default for Claude.
`.\install-mcp.ps1 -Register -ClaudeNoProgressiveDisclosure` and
`python install_mcp.py --register --claude-no-progressive-disclosure`, which
add the flag, are still accepted. Codex keeps the compact list. The list does
not gate calls: a tool it leaves out still runs when called by name, and
lease-gated tools refuse to run without a lease whatever the list shows.

### The supervisor

Both installers register the client with `--supervised`: it serves the host
from a worker the supervisor can replace, so `server_reload` picks up edited
sources without the host reconnecting, and the lease crosses each replacement.
With a positive `--idle-timeout`, 1800 seconds by default and never less than
125, the supervisor also retires its worker once that long has passed with no
host line, no answer, no call in flight and no request of the worker's that the
host has not answered, and starts a new one on the next host line, which waits
for it to start: a host that leaves a finished thread's stdin open keeps only
the supervisor. The lease has run out by then, so the next call that needs it
reads `lease_required`. `--no-supervised` / `-NoSupervised` opts out.

Neither the reload nor the retirement works yet for a client that speaks MCP
`2026-07-28`, which recent Claude Code versions do when the server answers in
time: its worker stays up, and `server_reload` answers
`modern_protocol_unsupported`. To pick up edited sources there, reconnect the
server from the client.

`python install_mcp.py --register` refuses to drop an option the current
registrations carry (`registration_would_drop_options` names each one) unless
you add `--allow-option-removal`. `.\install-mcp.ps1 -Register` only adds
`dayz-mcp` when the selected clients do not already have it, and that path
never removes a name. If one of them does, the check cannot be read, or the
name appears before the add, the script stops.

### Pack and load the addon from the clone

The addon source is `addon/` in the checkout. DayZ Tools resolve it through `P:\`,
and `$PBOPREFIX$` is read relative to it; point `P:` at the folder that contains
`addon`:

```powershell
subst P: "C:\path\to\the\clone"
```

Pack it into `<DayZ>\!Workshop\@DayZ_MCP\Addons\DayZ_MCP.pbo`. Set
`DAYZ_TOOLS_PATH` if DayZ Tools are not under `C:\Program Files (x86)`; the script
names every path it tried before failing. It packs the git-tracked `addon/` of the
commit named by `-Ref` (default `HEAD`) through a stage folder under
`P:\temp\dayz-pack-stage`, so commit first: uncommitted edits and untracked files
are not packed. `-Source <folder>` packs a plain folder instead and copies every
file except editor backups and Markdown:

```powershell
.\pack-addon.ps1 -ModName DayZ_MCP
```

If AddonBuilder logs `[ERROR]: DayZ Tools path is unknown, Steam must be running
or specify -toolsDirectory.` and exits 0 without writing the PBO, add
`-toolsDirectory=<DayZ Tools folder>` (the folder containing
`Bin\AddonBuilder\AddonBuilder.exe`); writing the
`HKCU\Software\Bohemia Interactive\Dayz Tools` registry key does not fix this on
its own. `pack-addon.ps1` passes `-toolsDirectory` itself, so packing works from
a session that cannot see a running Steam (SSH, a service, another logon session).

Load the PBO with `-mod=<DayZ>\!Workshop\@DayZ_MCP` on the existing server command
line; nothing else changes. Retail works for everything here; `DayZDiag_x64.exe`
is only needed for `-filePatching`. If the path contains spaces (the default Steam
location does), quote **the whole argument**:
`"-mod=C:\Program Files (x86)\Steam\steamapps\common\DayZ\!Workshop\@DayZ_MCP"`.
To load the addon only on the server, see [SERVERMOD.md](SERVERMOD.md)
(`-serverMod=`). The Visual C++ runtimes AddonBuilder needs are listed under
"What you need" above.

The optional paired installer under "Choose the setup" also installs the
[DayZ Modding Knowledge Pack](https://github.com/willy92wins/DayZ-Modding-Knowledge-Pack)
by default; pass `-SkipKnowledgePack` to opt out. The same clone steps, in short
form, are in [QUICKSTART.md](../QUICKSTART.md).

## Run modes

Three run modes (`python -m dayz_mcp`; `tools/dayz_mcp/server_cli.py:96-118`):

- `--client` — what the installer registers. Does not bind; proxies to the
  daemon and starts it lazily. Lets several agent sessions share one running
  game. It is also the official stdio fallback (plan B): spawn the same process
  the installer registers, speak MCP JSON-RPC on stdin/stdout, and close it at
  session end. See
  [tools/README-mcp.md#host-vsock-failure-official-stdio-plan-b](../tools/README-mcp.md#host-vsock-failure-official-stdio-plan-b).
- `--daemon` — the single owner of the port; the only process that talks to the
  game.
- no flag — embedded single-session mode.

## Before the first test run

Each of these fails closed with a named error instead of guessing (#93):

- **Server config and profiles.** Each project's `dev_root\_server` and
  `dev_root\_client` roots must already exist, and so must
  `dev_root\_server\serverDZ.cfg`. The default instance also requires the
  legacy leaves `dev_root\_server\profiles` and `dev_root\_client\profiles`
  (offline uses the client leaf); this batch does not create those. A named
  instance (`--instance <token>`) creates only the missing leaf
  `profiles-<token>` under the existing role root during launch preparation,
  and seeds `dayz_mcp.json` there. An existing file at that leaf, a missing
  role root, or a `dayz_mcp.json` whose endpoint or key belongs to another
  daemon is rejected and nothing above the leaf is created. Named VPP
  SuperAdmins and credentials are not copied; put them in the named server
  leaf when that instance should have them. Without the server config the
  server exits with "Could not find server config". The file also needs a
  `hostname` and `instanceId = 1` (DayZ closes the server without them). A profile the launcher
  cannot seed is `instance_config_missing`.
- **Mission storage that does not classify.** A launch refuses with
  `storage_recovery_required` and does not delete world bytes. The precise
  reason and the repair steps are in [STORAGE_RECOVERY.md](STORAGE_RECOVERY.md).
  Stop retries, inventory the mission, and restore only artifacts you can
  authenticate.
- **One `mod` name per project.** Shared `mod` names are `bad_project`. The PBO file name is not the `$PBOPREFIX$` namespace. `build_namespace_source_mismatch`: "Binarize requires the source folder name to match the PBO namespace, ignoring ASCII case. Use pack_only=true if binarization is unnecessary; for a single-segment namespace, rename the source folder compatibly with the project's registered source policy; otherwise use the project's own build." `pack_only` is exempt.
- **No retail client.** A running `DayZ_x64.exe` or `DayZ_BE.exe` blocks every
  test run with `retail_quarantine`. Close it first.
- **Which DayZDiag.** The daemon starts only the `DayZDiag_x64.exe` under
  `DAYZ_GAME_PATH` (default: `C:\Program Files (x86)\Steam\steamapps\common\DayZ`).
  Any other executable is `executable_not_allowed` (the retail executables of
  that install give `retail_manual_lifecycle_required`). For a second install
  such as `DayZ Exp`, start the daemon with `DAYZ_GAME_PATH` set to it.
- **DayZ Tools on another drive.** The bundle builder and the bundle verifier
  find DayZ Tools the same way: `DAYZ_TOOLS_PATH` if it points at them, then
  the registry, then the default `C:` path. `dayz_test_run(build=true)` runs the
  AddonBuilder sealed into the compiled native launcher when it was built, or,
  with the Python launcher, the AddonBuilder found in DayZ Tools the same way,
  so the daemon must find the same DayZ Tools. Without DayZ Tools a run without
  a build still works (`build_ready` is false). If DayZ Tools move, build and
  register the compiled launcher again (steps 2 and 3 under "What is
  deliberately not in this repo").

## A DayZ started by hand cannot find Steam

Claude Desktop and Codex keep a private copy of the registry for every process
they start. Once a Steam started from one of their shells has written its keys
there, that copy keeps naming that Steam after it exits. A DayZ you start later
from the app's shells reads it and stops at "Unable to locate a running
instance of Steam", while `dayz_test_run` still launches as long as its daemon
runs outside the app (dayz-mcp starts it through WMI). `session_status`,
`session_acquire_wait` and `session_ticket(op="open")` name it with the warning
`steam_app_view_stale`.

- Start that DayZ from outside the app: from Steam, from Explorer, or through
  WMI (`Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments
  @{CommandLine='"<exe>" <args>'; CurrentDirectory='<dir>'}`).
- Never start Steam, or write or delete its registry keys, from the app's
  shells: that is what freezes the copy.
- To remove the copy, close the app fully and run
  `tools\clear-app-steam-shadow.ps1` from an elevated PowerShell. It backs up
  the app's hive and lists the Valve keys in it; `-Apply` deletes them.

## Files created from the app's shells

Claude Desktop also virtualizes `%LOCALAPPDATA%` for every process it starts
(Codex was not checked). A new file or folder that such a process creates under
it lands in the app's own copy,
`%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Local\`, and the
app's processes see it in its usual place. Processes outside the app see only
the real folder. So does the daemon when dayz-mcp starts it through WMI, which
it tries first; with `DAYZ_MCP_DAEMON_SPAWN_WMI=0`, or when WMI fails, the
client starts it directly, inside the app, and that daemon sees the copy as
well. The client's stderr names the way it took, on a line that starts with
`SPAWN:`: `created through WMI` for WMI; for a direct start,
`created with CREATE_BREAKAWAY_FROM_JOB` or `launched job-bound`, after a line
that ends in `launching directly` if WMI was tried and failed.

A change to a file that only the real folder has goes to the real file:
`runs.json` and `coordination.json` were updated in place on 2026-10-08. A
file that the copy already has opens in the copy for the app's processes, so
their changes stay there. For one, an installer run again from the app updates
the knowledge pack in the copy and leaves the real folder as it was.

So what the installers or the doctor create from the app's shells can be
missing for the daemon. On 2026-10-08 the knowledge pack installed by
`install_mcp.py --register --instance 130` from Claude's Bash was in the app's
copy, and the doctor run there reported `PACK_SKILLS_UNREGISTERED` with a
manifest path inside it. Lock files under `DayZ_MCP_shared\build-locks` had
been created there as well: a lock file made inside the app and the one the
daemon makes are two files, and they do not exclude each other.

This is why, for the Python launcher, a policy that setup writes keeps `mods`
(a junction to `mods-store`), `build-temp` and the dev root
(`dayz-test-dev\<mod>`) under `%USERPROFILE%\DayZ_MCP\`, which the app's shells
do not virtualize: the worker and AddonBuilder run inside the app, and DayZ is
started by the daemon outside it. The policy file itself stays at
`%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json`. A policy that already exists
keeps the folders it names.

`python -m dayz_mcp.box_turn` refuses to join the shared queue from the app's
shells with `private_queue_copy` (exit code 76): a new file in the shared root
lands in the app's copy, so this process sees a queue nobody else sees and the
turn would exclude nobody. `dayz-mcp setup` refuses the same condition with
`packaged_shell_unsupported` unless `--allow-packaged-shell` is passed. Run
`box_turn` from outside the app, for example through WMI:
`Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine='"<python>" -m dayz_mcp.box_turn run --purpose <purpose> -- <command>'; CurrentDirectory='<dir>'}`.

- Run `install-mcp.ps1`, `install_mcp.py`, `python -m dayz_mcp.doctor` and any
  `python -m dayz_mcp` you start by hand from a PowerShell opened outside the
  app, for example from the Start menu.
- A path with `\Packages\` and `\LocalCache\` in their output is a sign that
  the command ran inside the app, unless a setting such as `DAYZ_MCP_PACK_DIR`
  or `LOCALAPPDATA` points there: check those, then run it again from outside.
- `Get-ChildItem "$env:LOCALAPPDATA\Packages\*\LocalCache\Local\*" -Directory -Filter 'DayZ_MCP*'`
  lists the folders left in an app's copy. Do not delete them: they can also
  hold files that the app's own processes wrote and the real folder lacks,
  such as an `inbox`, a `launcher-policy.json` or a `capture-frame-state.json`.
  To bring what you need back into the real folder, from a PowerShell outside
  the app:
  1. Stop what writes to either folder. Close every Claude and Codex session
     that uses dayz-mcp, then wait for the daemon, which can outlive the
     session that started it. With a positive `--idle-timeout`, 1800 seconds
     by default, it exits by itself once that long has passed with no game
     polls and no client requests; with `--idle-timeout 0` it never does, and
     only stopping its process outside MCP ends it. Go on when
     `Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object CommandLine -Match '-m dayz_mcp --daemon' | Format-List ProcessId, CommandLine`
     prints nothing. It matches text in the command line, which it prints
     with the `--idle-timeout`: read the line of a process it lists before you
     stop that process.
  2. Compare each folder with its real one:
     `robocopy "<folder>" "$env:LOCALAPPDATA\<its name>" /E /L /XX /NJH /NJS /NDL /FP`
     copies nothing (`/L`) and lists every file of the copy that the real
     folder lacks or holds with another size or time, older or newer.
  3. Copy the real folder to a folder of your own before you change it, so
     that a file you replace can be put back.
  4. Copy into the real folder by hand what you keep. For a file that both
     hold, compare the two first and keep the content you need: the real one
     may be the newer.
  5. Move the copy to a folder of your own, from where it can be moved back.
     If the move fails, or the listing shows the folder again, something is
     still using it.

## What is deliberately not in this repo — and how to generate it

Three pieces are machine-local by design. Each one is generated on your
machine, in this order. They belong to the compiled native launcher. A wheel
installed with `dayz-mcp setup` needs none of them: with no
`approved-launchers.json` beside the package, setup writes the launcher policy,
creates the starter mod `MyFirstMod` (`%USERPROFILE%\DayZ_MCP\projects\MyFirstMod`)
when no project was given, and installs the Python launcher bundle under
`%LOCALAPPDATA%\DayZ_MCP\windows-launchers\dayz-test-v1`; `dayz_test_run` then
starts DayZ through it. Where the registry exists the compiled launcher always
wins. The Python launcher does not approve each program that a child loads.

1. **The launcher policy.** The builder reads a host file outside the repo and
   never loads the published example. Copy `tools/launcher-policy.example.json`
   to `%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json` and replace `ExampleMod`
   and every path with trees that exist on your machine —
   [tools/README-mcp.md](../tools/README-mcp.md) ("Native launcher host policy")
   walks each field.
2. **The built native launcher.** Its source is under
   `tools/native-launchers/dayz-test-v1/src/`; the build output is 40+ MB of
   compiled launcher and embedded CPython, sealed against the machine that
   built it (`.gitignore:15-16`). The shipped dependency lock pins the author's
   MSVC and Windows SDK, so re-pin it to yours, then build:

   ```powershell
   cd tools
   .\.venv-mcp\Scripts\python.exe relock_toolchain.py
   .\.venv-mcp\Scripts\python.exe build_native_launcher.py --verify-reproducible
   ```

   The relock rewrites only the toolchain description; every shipped
   supply-chain pin (vendored psutil wheel, embedded CPython URL and hash)
   stays byte-identical. The build downloads the pinned CPython once, verifies
   it against the lock, and builds twice to prove the output reproducible.
3. **The launcher registry.** Only the empty baseline ships. Seed the live
   registry from it, then install the bundle you just built:

   ```powershell
   .\.venv-mcp\Scripts\python.exe -m dayz_mcp.launcher_registry_update bootstrap
   .\.venv-mcp\Scripts\python.exe -m dayz_mcp.launcher_registry_update install-dayz-test-v1 --expected-sha256 <sha printed by bootstrap>
   ```

## Updating

The wheel install: follow "Updating from an earlier version" in
[llms-install.md](../llms-install.md#updating-from-an-earlier-version).

The clone: after `git pull`, do these again:

- **`tools\.venv-mcp`.** From `tools`, `.\install-mcp.ps1` reuses the existing venv, reinstalls the pinned `requirements-mcp.txt` and the package
  (`pip install -e`) and keeps the keyfile. It runs the knowledge pack (`git pull --ff-only` on an existing folder; `--sync` for `~/.agents/skills` only
  with `-Register` and no `-Instance`) unless `-SkipKnowledgePack`. With `-Register`, an existing registration stops it: re-register with `python tools/install_mcp.py --register`
  from the repository root, or pass `-ReplaceExistingRegistration`.
- **The addon.** `.\pack-addon.ps1 -ModName DayZ_MCP` packs the git-tracked `addon/` of `-Ref` (default `HEAD`) again.
- **The built launcher.** `dayz_test_run` renews by itself only when Steam drifted a sealed external (`invalid_native_launcher_bundle__external_drift`):
  if `launcher_renew` then refuses that external drift, it answers `launcher_renewal_refused_<reason>`. A changed pinned module (`dayz_test_readiness.py`,
  `dayz_test_request.py`, `dayz_test_worker.py`, `native_broker_protocol.py`) fails as `invalid_native_launcher_bundle__<pin_key>`, and a changed `src/app_main.py`
  or `src/launcher.cpp` as `invalid_native_launcher_bundle`; the other packaged modules, `build_native_launcher.py` and `dependency-lock.json` are
  not compared on load, so the old bundle keeps running until you rebuild and replace it. From `tools`, rebuild with
  `.\.venv-mcp\Scripts\python.exe relock_toolchain.py` first if `dependency-lock.json` changed (drop `--offline` once if the pinned CPython did), then
  `.\.venv-mcp\Scripts\python.exe build_native_launcher.py --offline --verify-reproducible`, then
  `.\.venv-mcp\Scripts\python.exe -m dayz_mcp.launcher_registry_update replace-dayz-test-v1 --expected-sha256 <sha256 of tools/approved-launchers.json>`.
- **The client session.** Reopen it: a live session keeps the tool code it started with, and a running `--daemon` keeps the pre-pull daemon code
  until its idle timeout or until you stop it; while it runs, registering an entry that changes with `python tools/install_mcp.py --register` fails
  with `runs_backup_gate_failed` (an entry that is already right is left as it is).

## Tests

The MCP server and its test suite are Windows-only.

```powershell
cd tools
.\.venv-mcp\Scripts\python.exe -m unittest discover -s tests -t .
```

Tests that need a built launcher, an installed registry or development-only
evidence skip with the reason named. Everything else passes on a fresh clone,
so anything red is worth reporting.

For the edit-run loop there is a fast tier. With `DAYZ_MCP_FAST_TESTS=1` the
tests marked `@slow_test` in `tools/tests/_tiers.py` skip with their reason:
about 1,800 that take 0.2 s or more, start real processes or wait on real
time, and most of the suite's run time. The rest takes two to three minutes
on a GitHub runner. On a pull request CI runs the tier on Python 3.14 as
`python -B -m tests._fast_tier`, which prints the 30 slowest tests and fails
when one of them takes 1 s or more. The tier is a subset, not a verdict: CI
runs the whole suite on every pull request, as four jobs per interpreter,
each with three shards at the same time
(`python -B tests/_shards_at_once.py <i>/4 3` from `tools/`), and that run is
the one that has to pass. On main it runs again only if the merge left
something the pull request had not tested. `1/1 4` runs the whole suite on
one machine, in four processes.

Shards of one machine run at the same time, so a test cannot use a fixed
folder, port or drive letter. Take a port from `tools/tests/_ports.py`, put the
process ID in the name of a folder inside the repository, or name both modules
in `SAME_SHARD` (`tools/tests/_shard.py`).

```powershell
$env:DAYZ_MCP_FAST_TESTS = "1"
.\.venv-mcp\Scripts\python.exe -m unittest discover -s tests -t .
Remove-Item Env:DAYZ_MCP_FAST_TESTS   # back to the whole suite
```

The virtualenv has to be the one the installer creates, at `tools/.venv-mcp`:
the daemon resolves that path when it checks its own identity, and an
environment somewhere else fails at startup rather than falling back. The
daemon then prints one line naming the interpreter it expects and exits with
code 78.
