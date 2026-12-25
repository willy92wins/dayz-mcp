"""The joined Windows Python launcher, proven together (Windows only).

In one temporary profile (LOCALAPPDATA, USERPROFILE, TEMP) and against a
made-up Steam folder:

1. ``setup``'s own functions write the launcher policy and the first project
   and install the launcher bundle (``windows_launcher.install`` is real).
2. ``dayz_test_run``'s real path starts a run with ``build=True,
   mode="server"``: the bundle's sealed worker, the relay, the host, a test
   ``AddonBuilder.exe`` that really packs through a child process, and a real
   lifecycle child. The lifecycle child talks over HTTP to a small test daemon
   described by the accredited policy (executable, arguments, folder, port,
   key file), so the real peer check of ``accredited_daemon_transport`` runs.

The same real parts are then driven through the ways a run ends badly: no DayZ
Tools, a build that fails, a daemon that refuses the start, a cancel during the
build, and a bundle changed or stale after it was installed.

Nothing real is touched: the profile, the Steam folder, the interpreter,
the launcher registry path, the registry and the test daemon all live under
the temporary directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tests._tiers import slow_test
from tests import peer_daemon_helpers

WINDOWS = os.name == "nt"

if WINDOWS:
    import install_mcp
    import mcp_capture
    from dayz_mcp import (
        control_client,
        dayz_test_tool,
        dayz_tools_paths,
        launcher_registry,
        linux_launcher,
        native_launcher_transaction,
        server_cli,
        setup_cmd,
        steam_preflight,
        windows_launcher,
    )
    from dayz_mcp.server_cli import reset_instance_context_for_tests
    from tests import windows_launcher_helpers as helpers
    from tests.pe_helpers import write_fake_x64_pe

TOOLS = Path(__file__).resolve().parent.parent
REPO = TOOLS.parent

# The product's default port: a test must never take it.
_PRODUCT_PORT = 8765
_BUNDLE_DIR = "windows-launchers"
_LAUNCHER_ID = "dayz-test-v1"


_ADDON_PROGRAM = r'''
import json
import sys
import time
from pathlib import Path


def main():
    here = Path(__file__).resolve().parent
    behavior = json.loads((here / "addon.json").read_text(encoding="utf-8"))
    marker = behavior.get("marker")
    if marker:
        Path(marker).write_text("started", encoding="utf-8")
    output = behavior.get("output")
    if output:
        sys.stderr.write(output)
        sys.stderr.flush()
    arguments = list(sys.argv[1:])
    target = None
    prefix = None
    temp = None
    for argument in arguments:
        if argument.startswith("-prefix="):
            prefix = argument.split("=", 1)[1]
        elif argument.startswith("-temp="):
            temp = Path(argument.split("=", 1)[1])
        elif argument in ("-clear", "-packonly"):
            continue
        elif target is None:
            target = Path(argument)
    if temp is not None:
        temp.mkdir(parents=True, exist_ok=True)
    sleep = float(behavior.get("sleep", 0))
    if sleep:
        time.sleep(sleep)
    pbo_name = behavior.get("pbo_name", prefix)
    pbo = None if target is None or pbo_name is None else target / (pbo_name + ".pbo")
    if pbo is not None and behavior.get("pbo", "create") == "create":
        target.mkdir(parents=True, exist_ok=True)
        pbo.write_bytes(b"PBO" * int(behavior.get("size", 4)))
    return int(behavior.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
'''


@slow_test
@unittest.skipUnless(WINDOWS, "the Windows Python launcher end to end")
class WindowsLauncherEndToEndTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        # Other modules of the same process may leave threads of their own.
        self.threads_before = set(threading.enumerate())
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(os.path.realpath(self.temporary.name))
        self.local_appdata = self.base / "profile" / "LocalAppData"
        self.home = self.base / "profile" / "home"
        self.temp = self.base / "profile" / "temp"
        for folder in (self.local_appdata, self.home, self.temp):
            folder.mkdir(parents=True)
        self.state = self.local_appdata / "DayZ_MCP"

        self.pbo = b"workshop-pbo"
        self.steam = helpers.make_fake_steam(
            self.base / "steamroot", pbo=self.pbo, item_id=setup_cmd.WORKSHOP_ITEM_ID
        )
        # The test AddonBuilder.exe packs for real through a child process.
        self._install_fake_addon_builder(self.steam.tools)
        self.claude_exe = helpers.write_cli_stub(self.base / "claude.exe")
        self.codex_exe = helpers.write_cli_stub(self.base / "codex.exe")
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        (self.venv_root / "pyvenv.cfg").write_text("home = C:\\\\Python\n", encoding="utf-8")
        write_fake_x64_pe(self.venv_root / "Scripts" / "python.exe")
        self.wheel_version = self.base / "wheel_VERSION.json"
        self.wheel_version.write_bytes(self.steam.version)
        self.launcher_registry = self.base / "absent" / "approved-launchers.json"
        self.daemon_log = self.base / "daemon.jsonl"

        environ = {
            "LOCALAPPDATA": str(self.local_appdata),
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "TMPDIR": str(self.temp),
            "DAYZ_TOOLS_PATH": str(self.steam.tools),
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "PATH": os.environ.get("PATH", ""),
        }
        self.env_patch = mock.patch.dict(os.environ, environ, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        cached_tempdir = tempfile.tempdir
        tempfile.tempdir = str(self.temp)
        self.addCleanup(setattr, tempfile, "tempdir", cached_tempdir)
        self.addCleanup(reset_instance_context_for_tests)

        self.runner = helpers.console_runner()
        self.register_calls: list[object] = []
        nowhere = self.base / "not-installed"
        self._patches = [
            mock.patch.object(
                setup_cmd, "installed_venv_root", return_value=self.venv_root
            ),
            mock.patch.object(
                setup_cmd, "_wheel_version_path", return_value=self.wheel_version
            ),
            mock.patch.object(
                setup_cmd, "_windows_known_profile", return_value=self.home
            ),
            mock.patch.object(setup_cmd, "_in_packaged_process", return_value=False),
            mock.patch.object(
                install_mcp, "register_transaction", side_effect=self._record_register
            ),
            mock.patch.object(
                launcher_registry, "_CANONICAL_REGISTRY", self.launcher_registry
            ),
            # No real machine registry or default Steam path: the relay's
            # AddonBuilder lookup must answer from this test's environment.
            mock.patch.object(
                dayz_tools_paths, "read_registry_string", return_value=None
            ),
            mock.patch.multiple(
                dayz_tools_paths,
                DEFAULT_TOOLS_ROOT=nowhere / "tools",
                DEFAULT_STEAM_ROOT=nowhere / "steam",
                DEFAULT_DAYZ_ROOT=nowhere / "dayz",
            ),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.daemon: peer_daemon_helpers.TestDaemon | None = None

    # ---------------------------------------------------------------- setup

    def _record_register(self, provider: object, desired: object, **kwargs: object) -> None:
        self.register_calls.append(desired)

    def _install_fake_addon_builder(self, tools: Path) -> None:
        builder = tools / "Bin" / "AddonBuilder"
        base = Path(sys.base_prefix)
        dll_name = "python%d%d.dll" % (sys.version_info.major, sys.version_info.minor)
        source = base / "python.exe"
        if not source.is_file():
            source = Path(getattr(sys, "_base_executable", "") or sys.executable)
        shutil.copyfile(source, builder / "AddonBuilder.exe")
        shutil.copyfile(base / dll_name, builder / dll_name)
        for name in ("vcruntime140.dll", "vcruntime140_1.dll"):
            if (base / name).is_file():
                shutil.copyfile(base / name, builder / name)
        (builder / (Path(dll_name).stem + "._pth")).write_text(
            str(base / "Lib") + "\n" + str(base / "DLLs") + "\n", encoding="utf-8"
        )

    def _release_item(self) -> Path:
        """A release-zip Workshop item: its folder is named ``@DayZ_MCP``."""
        item = self.base / "release" / "@DayZ_MCP"
        (item / "Addons").mkdir(parents=True)
        (item / "Addons" / "DayZ_MCP.pbo").write_bytes(self.pbo)
        (item / "VERSION.json").write_bytes(self.steam.version)
        return item

    def _run_setup(self, item: Path | None = None) -> dict[str, object]:
        buffer = io.StringIO()
        from contextlib import redirect_stdout

        arguments = [
            "--json",
            "--steam",
            str(self.steam.steam),
            "--claude-exe",
            str(self.claude_exe),
            "--codex-exe",
            str(self.codex_exe),
        ]
        if item is not None:
            arguments += ["--item", str(item)]
        with redirect_stdout(buffer):
            code = setup_cmd.main(
                arguments,
                runner=self.runner,  # type: ignore[arg-type]
                registry=lambda hive, subkey, value: None,
                token_factory=lambda: "test-key-123",
            )
        text = buffer.getvalue()
        self.assertEqual(code, 0, text)
        return json.loads(text)

    def _source(self) -> Path:
        return self.home / "DayZ_MCP" / "projects" / "MyFirstMod"

    def _prepare_starter_project(self) -> Path:
        source = self._source()
        source.joinpath("__main__.py").write_text(_ADDON_PROGRAM, encoding="utf-8")
        self._set_addon_behavior({"pbo": "create", "pbo_name": "MyFirstMod", "size": 4})
        return source

    def _set_addon_behavior(self, behavior: dict[str, object]) -> None:
        self._source().joinpath("addon.json").write_text(
            json.dumps(behavior), encoding="utf-8"
        )

    # ---------------------------------------------------------------- daemon

    def _start_daemon(self, env_extra: dict[str, str] | None = None) -> object:
        server_root = self.base / "test-daemon"
        keyfile = str(self.state / "dayz_mcp.key")
        env = {
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "LOCALAPPDATA": str(self.local_appdata),
            "PATH": os.environ.get("PATH", ""),
            "DAYZ_MCP_TEST_LOG": str(self.daemon_log),
        }
        env.update(env_extra or {})
        self.daemon = peer_daemon_helpers.start_daemon(
            server_root,
            python=peer_daemon_helpers.base_python(),
            keyfile=keyfile,
            env=env,
            tools=TOOLS,
            registry=str(self.launcher_registry),
        )
        self.addCleanup(self.daemon.stop)
        self.assertNotEqual(self.daemon.port, _PRODUCT_PORT)
        return self.daemon.policy

    def _runtime(self, policy: object) -> control_client.ControlClient:
        identity = control_client.ControlIdentity(
            platform="claude",
            pid=os.getpid(),
            ppid=os.getppid(),
            started_at_utc="2026-12-24T00:00:00.000000Z",
            session_id=str(uuid.uuid4()),
            task_label="launcher-end-to-end",
        )
        runtime = control_client.ControlClient(policy=policy, identity=identity)
        setattr(runtime, "daemon_policy", policy)
        setattr(runtime, "_control", runtime)
        return runtime

    def _daemon_entries(self) -> list[dict[str, object]]:
        if not self.daemon_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.daemon_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # ---------------------------------------------------------------- run

    @contextlib.contextmanager
    def _run_environment(self):
        with (
            mock.patch.object(
                dayz_test_tool,
                "evaluate_steam_session",
                return_value=steam_preflight.SteamSessionResult(
                    error_code=None,
                    steam_registered_pid=1,
                    steam_live_pids=(1,),
                    remediation=steam_preflight.REMEDIATION,
                ),
            ),
            mock.patch.object(
                dayz_test_tool,
                "evaluate_prerun_desktop",
                return_value=mcp_capture.PrerunDesktopResult(
                    error_code=None,
                    desktop="unlocked",
                    mean_brightness=80.0,
                    nonblack_ratio=0.9,
                    waited_s=0.01,
                    remediation="",
                ),
            ),
            mock.patch.object(
                dayz_test_tool,
                "preflight_vpp_request",
                return_value=native_launcher_transaction.VppPreflightResult(
                    error_code=None,
                    missing=(),
                    warnings=(),
                    hint=native_launcher_transaction.VPP_PREFLIGHT_HINT,
                ),
            ),
            mock.patch.object(dayz_test_tool, "_SERVER_BOOT_MAX_WAIT_S", 0.0),
        ):
            yield

    def _run_tool(self, runtime: object, **kwargs: object) -> dict[str, object]:
        with self._run_environment():
            return asyncio.run(
                dayz_test_tool.execute_dayz_test_run(
                    runtime,  # type: ignore[arg-type]
                    project="MyFirstMod",
                    mode="server",
                    **kwargs,
                )
            )

    def _projects(self) -> dict[str, object]:
        document = json.loads((self.state / "launcher-policy.json").read_text(encoding="utf-8"))
        return document["projects"][0]

    # ---------------------------------------------------------------- checks

    def _processes_under_base(self, baseline: set[int]) -> list[str]:
        import psutil

        found: list[str] = []
        for process in psutil.process_iter(["pid", "name", "cmdline", "exe"]):
            try:
                info = process.info
                pid = int(info["pid"])
                if pid in baseline:
                    continue
                exe = str(info.get("exe") or "")
                command = " ".join(info.get("cmdline") or [])
                needle = str(self.base).casefold()
                if needle in exe.casefold() or needle in command.casefold():
                    found.append(f"{pid}:{info.get('name')}")
            except (psutil.Error, OSError, ValueError):
                continue
        return found

    def _assert_nothing_left(self, baseline: set[int]) -> None:
        excluded = set(baseline)
        if self.daemon is not None:
            excluded.add(self.daemon.process.pid)
        self.assertEqual(self._processes_under_base(excluded), [], "a test process is still alive")
        leftovers = [
            thread.name
            for thread in threading.enumerate()
            if thread not in self.threads_before and thread.name.startswith("dayz-")
        ]
        self.assertEqual(leftovers, [], "a launcher thread is still alive")
        self.assertEqual(list(self.temp.glob("dayz-mcp-native-*")), [], "a launcher temp folder is left")
        project = self._projects()
        mods_root = Path(str(project["mods_root"]))
        target = str(mods_root / ("@" + str(project["mod"])) / "Addons")
        temp = str(Path(str(project["build_temp_root"])) / str(project["mod"]))
        shared = self.local_appdata / "DayZ_MCP_shared"
        locks = shared / "build-locks"
        if locks.is_dir():
            self.assertTrue(list(locks.glob("*.lock")), "the build locks live in the temporary profile")
        held = server_cli.try_hold_supervisor_byte(target, temp, root=shared)
        self.assertIsNotNone(held, "the build lock byte is still held")
        server_cli.release_supervisor_byte(held)

    def _assert_bridge_once(self, server_argv: list[str], bridge: Path) -> None:
        mods = next(argument for argument in server_argv if argument.startswith("-mod="))
        listed = [Path(item) for item in mods.split("=", 1)[1].split(";")]
        folded_bridge = os.path.normcase(str(bridge))
        self.assertEqual(
            [os.path.normcase(str(item)) for item in listed].count(folded_bridge),
            1,
            f"the bridge is named exactly once on -mod=: {listed}",
        )

    def _happy_path(self, item: Path | None = None) -> tuple[dict[str, object], list[dict[str, object]]]:
        report = self._run_setup(item)
        self.assertTrue(report["ok"], report)
        outcome = report["dayz_test_run"]
        self.assertTrue(outcome["ready"], outcome)
        self.assertEqual(
            outcome["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )
        self.assertEqual(outcome["policy"]["state"], "written")
        self.assertEqual(len(self.register_calls), 1)

        source = self._source()
        script = source / "scripts" / "5_Mission" / "MyFirstMod.c"
        self.assertTrue(script.is_file())
        script_text = script.read_text(encoding="utf-8")
        self.assertIn("[MyFirstMod] loaded", script_text)
        # What a new modder copies: the function closes with `}`, the class keeps `};`.
        self.assertTrue(script_text.endswith("\t}\n};\n"), script_text)
        self.assertEqual(script_text.count("};"), 1)
        # The test AddonBuilder packs this source: its program and settings
        # travel with the source, as a real project's content does.
        self._prepare_starter_project()
        self.assertTrue(
            (self.state / _BUNDLE_DIR / _LAUNCHER_ID / "app.pyz").is_file()
        )

        policy = self._start_daemon()
        runtime = self._runtime(policy)
        result = self._run_tool(runtime, build=True)
        return result, self._daemon_entries()

    # ---------------------------------------------------------------- the happy path

    def test_the_test_daemon_ignores_the_clone_launcher_registry(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "dayz_mcp.key").write_text("test-key-123", encoding="utf-8")
        self._start_daemon()
        registries = [
            entry["path"]
            for entry in self._daemon_entries()
            if entry.get("event") == "launcher_registry"
        ]
        self.assertEqual(registries, [str(self.launcher_registry)])

    def test_setup_then_a_real_dayz_test_run_builds_and_starts_the_server(self) -> None:
        import psutil

        baseline = {process.pid for process in psutil.process_iter()}
        result, entries = self._happy_path()
        self.assertEqual(result["status"], "succeeded", result)
        self.assertIsNone(result["error_code"], result)
        self.assertEqual(result["project"], "MyFirstMod")
        self.assertEqual(result["mode"], "server")
        self.assertIsInstance(result["run_id"], str)
        self.assertTrue(result["build_completed"])
        self.assertTrue(result["server_alive"], result)

        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        self.assertTrue(pbo.is_file())
        self.assertEqual(pbo.read_bytes(), b"PBO" * 4)

        paths = [entry["path"] for entry in entries if "path" in entry]
        self.assertIn("/session/enqueue", paths)
        self.assertIn("/session/wait", paths)
        self.assertIn("/session/release", paths)
        starts = [entry["request"] for entry in entries if entry.get("event") == "start_run"]
        phases = {request["start_phase"]: request["spawn_request"] for request in starts}
        self.assertEqual(sorted(phases), ["commit", "reserve"])
        self.assertEqual(phases["reserve"]["new_run_id"], result["run_id"])
        self.assertEqual(phases["commit"]["new_run_id"], result["run_id"])
        self.assertEqual(phases["commit"]["role"], "server")
        self.assertEqual(phases["commit"]["label"], "@MyFirstMod server")
        self.assertEqual(phases["commit"]["mod"], "@MyFirstMod")
        server_argv = phases["commit"]["argv"]
        self.assertEqual(server_argv[0], str(self.steam.dayz_diag), server_argv)
        bridge = self.home / "DayZ_MCP" / "mods" / "@DayZ_MCP"
        project = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod"
        mods = next(argument for argument in server_argv if argument.startswith("-mod="))
        listed = [Path(item) for item in mods.split("=", 1)[1].split(";")]
        self.assertEqual(
            sorted(os.path.normcase(str(item)) for item in listed),
            sorted(os.path.normcase(str(item)) for item in (bridge, project)),
        )
        self._assert_bridge_once(server_argv, bridge)

        # The lease token reached the daemon only in the authenticated
        # lifecycle payloads: never in a start body, an argv or the answer.
        auth = [entry for entry in entries if entry.get("event") == "lease_token"]
        self.assertTrue(auth, entries)
        tokens = [entry.get("token") for entry in auth]
        self.assertTrue(all(isinstance(token, str) and token for token in tokens), auth)
        self.assertEqual(len(set(tokens)), 1, auth)
        token = str(tokens[0])
        self.assertNotEqual(token, "test-key-123")
        self.assertEqual({entry.get("command") for entry in auth}, {"start", "ack"})
        for entry in entries:
            if entry.get("event") == "start_run":
                self.assertNotIn(token, json.dumps(entry, sort_keys=True))
        self.assertNotIn(token, json.dumps(result, default=str))

        self.assertIn("/lifecycle/ack", paths)
        self.assertIn("/lifecycle/status", paths)
        self.assertIn("/lifecycle/focus", paths)
        self._assert_nothing_left(baseline)

    def test_a_release_item_folder_named_dayz_mcp_names_the_bridge_once(self) -> None:
        import psutil

        item = self._release_item()
        baseline = {process.pid for process in psutil.process_iter()}
        result, entries = self._happy_path(item)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(result["build_completed"])
        self.assertTrue(result["server_alive"], result)
        starts = [entry["request"] for entry in entries if entry.get("event") == "start_run"]
        commit = next(request for request in starts if request["start_phase"] == "commit")
        server_argv = commit["spawn_request"]["argv"]
        bridge = self.home / "DayZ_MCP" / "mods" / "@DayZ_MCP"
        self._assert_bridge_once(server_argv, bridge)
        mods = next(argument for argument in server_argv if argument.startswith("-mod="))
        listed = [os.path.normcase(item) for item in mods.split("=", 1)[1].split(";")]
        self.assertNotIn(os.path.normcase(str(item)), listed)
        self._assert_nothing_left(baseline)

    # ---------------------------------------------------------------- the ways a run ends badly

    def test_a_missing_addon_builder_is_an_actionable_build_failure(self) -> None:
        import psutil

        report = self._run_setup()
        self.assertTrue(report["dayz_test_run"]["build_ready"], report)
        self._prepare_starter_project()
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        builder = self.steam.addon_builder
        disabled = builder.with_name("AddonBuilder.exe.disabled")
        os.rename(builder, disabled)
        self.addCleanup(
            lambda: disabled.exists() and not builder.exists() and os.rename(disabled, builder)
        )
        baseline = {process.pid for process in psutil.process_iter()}

        result = self._run_tool(runtime, build=True)

        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertFalse(result["build_completed"])
        self.assertIsNone(result["run_id"])
        remediation = result["remediation"]
        self.assertIsInstance(remediation, str, result)
        self.assertIn("AddonBuilder not found", remediation)
        self.assertIn("DAYZ_TOOLS_PATH", remediation)
        build_errors = result["build_errors"]
        self.assertIsInstance(build_errors, list, result)
        self.assertEqual(len(build_errors), 1, result)
        self.assertIn("AddonBuilder not found", build_errors[0])
        self.assertEqual(remediation, build_errors[0])
        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        self.assertFalse(pbo.exists())
        self._assert_nothing_left(baseline)

    def test_a_failing_addon_builder_is_an_actionable_build_failure(self) -> None:
        import psutil

        self._run_setup()
        self._prepare_starter_project()
        self._set_addon_behavior({"exit": 3, "output": "MyFirstMod: config.cpp, line 7: syntax error\n"})
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        baseline = {process.pid for process in psutil.process_iter()}

        result = self._run_tool(runtime, build=True)

        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertFalse(result["build_completed"], result)
        # The stand-in wrote no [ERROR] line: the block carries the packer's last
        # log line and the answer says the packer named no error.
        self.assertEqual(
            result["build_errors"],
            ["MyFirstMod: config.cpp, line 7: syntax error"],
            result,
        )
        remediation = result["remediation"]
        self.assertIsInstance(remediation, str)
        self.assertIn("named no error", remediation)
        self.assertIn("last lines", remediation)
        self._assert_nothing_left(baseline)

    def test_a_broken_config_build_answers_build_failed_with_the_packer_errors(self) -> None:
        import psutil

        log = (
            "[2026-12-25 08:46:24,770] [INFO ]:  - Converting cfg \"config.cpp\"\n"
            "[2026-12-25 08:46:24,798] [ERROR]: CfgConvert returned error. Canceling... [result]=1\n"
            "[2026-12-25 08:46:24,799] [ERROR]: <log4net.Error>Exception during StringFormat: "
            "bad <format>!> File C:\\dev\\MyMod\\config.cpp, line 32: '/Rota.': '{' "
            "encountered instead of '='</format><args>{}</args></log4net.Error>\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> Config : some input after EndOfFile.\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> Error reading config file 'C:\\dev\\MyMod\\config.cpp'\n"
            "[2026-12-25 08:46:24,805] [ERROR]: Build failed\n"
        )
        self._run_setup()
        self._prepare_starter_project()
        self._set_addon_behavior({"pbo": "unchanged", "output": log})
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        baseline = {process.pid for process in psutil.process_iter()}

        result = self._run_tool(runtime, build=True)

        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertEqual(
            result["build_errors"],
            [
                "File C:\\dev\\MyMod\\config.cpp, line 32: '/Rota.': '{' encountered instead of '='",
                "Config : some input after EndOfFile.",
                "Error reading config file 'C:\\dev\\MyMod\\config.cpp'",
            ],
            result,
        )
        remediation = result["remediation"]
        self.assertIsInstance(remediation, str)
        self.assertIn("config.cpp", remediation)
        self.assertIn("line 32", remediation)
        self.assertIn("repeat the call", remediation)
        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        self.assertFalse(pbo.exists())
        self._assert_nothing_left(baseline)

    def test_a_build_that_leaves_the_old_pbo_names_it_and_keeps_it(self) -> None:
        import psutil

        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        log = (
            "[2026-12-25 08:46:23,983] [INFO ]: Copying PBO. "
            f"[source]=C:\\dev\\MyMod\\temp\\MyFirstMod.pbo, [dest]={pbo}\n"
            "[2026-12-25 08:46:23,987] [ERROR]: Build failed\n"
        )
        self._run_setup()
        self._prepare_starter_project()
        self._set_addon_behavior({"pbo": "unchanged", "output": log})
        pbo.parent.mkdir(parents=True, exist_ok=True)
        pbo.write_bytes(b"OLD-PBO")
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        baseline = {process.pid for process in psutil.process_iter()}

        result = self._run_tool(runtime, build=True)

        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertEqual(result["build_errors"], ["Build failed"], result)
        remediation = result["remediation"]
        self.assertIsInstance(remediation, str)
        self.assertIn("dayz_test_stop", remediation)
        self.assertIn("MyFirstMod.pbo", remediation)
        self.assertEqual(pbo.read_bytes(), b"OLD-PBO")
        self._assert_nothing_left(baseline)

    def test_a_build_that_overruns_the_deadline_answers_its_seconds(self) -> None:
        import psutil
        from dayz_mcp import linux_build

        self._run_setup()
        self._prepare_starter_project()
        self._set_addon_behavior({"pbo": "create", "sleep": 30})
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        baseline = {process.pid for process in psutil.process_iter()}

        with mock.patch.object(linux_build, "BUILD_DEADLINE_S", 0.8):
            result = self._run_tool(runtime, build=True)

        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertEqual(result["build_errors"], [], result)
        remediation = result["remediation"]
        self.assertIsInstance(remediation, str)
        self.assertIn("0.8", remediation)
        self.assertIn("time limit", remediation)
        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        self.assertFalse(pbo.exists())
        self._assert_nothing_left(baseline)

    def test_a_daemon_that_refuses_the_start_is_named_with_its_remedy(self) -> None:
        import psutil

        self._run_setup()
        self._prepare_starter_project()
        policy = self._start_daemon(
            env_extra={"DAYZ_MCP_TEST_REFUSE_START": "executable_not_allowed"}
        )
        runtime = self._runtime(policy)
        baseline = {process.pid for process in psutil.process_iter()}

        result = self._run_tool(runtime, build=True)

        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "executable_not_allowed", result)
        self.assertFalse(result["build_completed"])
        remediation = result["remediation"]
        self.assertIsInstance(remediation, str, result)
        self.assertIn("dayz-mcp setup --json", remediation)
        refused = [entry for entry in self._daemon_entries() if entry.get("event") == "start_refused"]
        self.assertTrue(refused, self._daemon_entries())
        self.assertEqual(refused[0]["error"], "executable_not_allowed")
        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        self.assertFalse(pbo.exists())
        self._assert_nothing_left(baseline)

    def test_a_cancel_during_the_build_leaves_nothing_and_a_retry_builds(self) -> None:
        import psutil

        self._run_setup()
        self._prepare_starter_project()
        marker = self.base / "addon-started.flag"
        self._set_addon_behavior({"sleep": 60, "marker": str(marker)})
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        baseline = {process.pid for process in psutil.process_iter()}

        async def attempt() -> None:
            with self._run_environment():
                task = asyncio.ensure_future(
                    dayz_test_tool.execute_dayz_test_run(
                        runtime,  # type: ignore[arg-type]
                        project="MyFirstMod",
                        mode="server",
                        build=True,
                    )
                )
                deadline = time.monotonic() + 120.0
                while not marker.exists():
                    if time.monotonic() > deadline:
                        task.cancel()
                        raise AssertionError("the test AddonBuilder never started")
                    await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(attempt())

        # The caller's own cancellation is the error; what matters is that the
        # build stopped and nothing of it is left for the next call.
        self._assert_nothing_left(baseline)
        self._set_addon_behavior({"pbo": "create", "pbo_name": "MyFirstMod", "size": 4})
        retry = self._run_tool(runtime, build=True)
        self.assertEqual(retry["status"], "succeeded", retry)
        self.assertTrue(retry["build_completed"])
        self._assert_nothing_left(baseline)

    def test_a_changed_bundle_after_install_names_the_setup_remedy(self) -> None:
        self._run_setup()
        self._prepare_starter_project()
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        bundle = self.state / _BUNDLE_DIR / _LAUNCHER_ID
        with open(bundle / "request-policy.json", "ab") as stream:
            stream.write(b" ")

        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            self._run_tool(runtime, build=True)

        code = caught.exception.code
        self.assertIn("invalid_windows_launcher_bundle", code)
        self.assertIn("dayz-mcp setup --json", code)

    def test_a_stale_bundle_after_install_names_the_setup_remedy(self) -> None:
        self._run_setup()
        self._prepare_starter_project()
        policy = self._start_daemon()
        runtime = self._runtime(policy)
        manifest_path = self.state / _BUNDLE_DIR / _LAUNCHER_ID / "bundle-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["packaged_modules_lock_sha256"] = "0" * 64
        manifest_path.write_bytes(linux_launcher._canonical(manifest))

        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            self._run_tool(runtime, build=True)

        code = caught.exception.code
        self.assertIn("invalid_windows_launcher_bundle__stale", code)
        self.assertIn("dayz-mcp setup --json", code)

    # ---------------------------------------------------------------- helpers


if __name__ == "__main__":
    unittest.main()
