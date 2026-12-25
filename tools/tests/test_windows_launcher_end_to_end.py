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

Nothing real is touched: the profile, the Steam folder, the interpreter,
the launcher registry path and the test daemon all live under the temporary
directory.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import psutil

from tests._tiers import slow_test
from tests import peer_daemon_helpers

WINDOWS = os.name == "nt"

if WINDOWS:
    import install_mcp
    import mcp_capture
    from dayz_mcp import (
        control_client,
        dayz_test_tool,
        launcher_registry,
        native_launcher_transaction,
        setup_cmd,
        steam_preflight,
        windows_launcher,
    )
    from dayz_mcp.server_cli import reset_instance_context_for_tests
    from tests import windows_launcher_helpers as helpers
    from tests.pe_helpers import write_fake_x64_pe

TOOLS = Path(__file__).resolve().parent.parent
REPO = TOOLS.parent


_ADDON_PROGRAM = r'''
import json
import sys
import time
from pathlib import Path


def main():
    here = Path(__file__).resolve().parent
    behavior = json.loads((here / "addon.json").read_text(encoding="utf-8"))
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
    output = behavior.get("output")
    if output:
        sys.stdout.write(output)
        sys.stdout.flush()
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
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(os.path.realpath(self.temporary.name))
        self.local_appdata = self.base / "profile" / "LocalAppData"
        self.home = self.base / "profile" / "home"
        self.temp = self.base / "profile" / "temp"
        for folder in (self.local_appdata, self.home, self.temp):
            folder.mkdir(parents=True)
        self.state = self.local_appdata / "DayZ_MCP"

        pbo = b"workshop-pbo"
        self.steam = helpers.make_fake_steam(
            self.base / "steamroot", pbo=pbo, item_id=setup_cmd.WORKSHOP_ITEM_ID
        )
        # The test AddonBuilder.exe packs for real through a child process.
        self._install_fake_addon_builder(self.steam.tools)
        self.claude_exe = helpers.write_cli_stub(self.base / "claude.exe")
        self.codex_exe = helpers.write_cli_stub(self.base / "codex.exe")
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        (self.venv_root / "pyvenv.cfg").write_text("home = C:\\Python\n", encoding="utf-8")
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
            mock.patch.object(
                setup_cmd, "_in_packaged_process", return_value=False
            ),
            mock.patch.object(
                install_mcp, "register_transaction", side_effect=self._record_register
            ),
            mock.patch.object(
                launcher_registry, "_CANONICAL_REGISTRY", self.launcher_registry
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

    def _run_setup(self) -> dict[str, object]:
        buffer = io.StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(buffer):
            code = setup_cmd.main(
                [
                    "--json",
                    "--steam",
                    str(self.steam.steam),
                    "--claude-exe",
                    str(self.claude_exe),
                    "--codex-exe",
                    str(self.codex_exe),
                ],
                runner=self.runner,  # type: ignore[arg-type]
                registry=lambda hive, subkey, value: None,
                token_factory=lambda: "test-key-123",
            )
        text = buffer.getvalue()
        self.assertEqual(code, 0, text)
        return json.loads(text)

    # ---------------------------------------------------------------- daemon

    def _start_daemon(self) -> object:
        server_root = self.base / "test-daemon"
        keyfile = str(self.state / "dayz_mcp.key")
        self.daemon = peer_daemon_helpers.start_daemon(
            server_root,
            python=peer_daemon_helpers.base_python(),
            keyfile=keyfile,
            env={
                "SystemRoot": os.environ.get("SystemRoot", ""),
                "TEMP": str(self.temp),
                "TMP": str(self.temp),
                "LOCALAPPDATA": str(self.local_appdata),
                "PATH": os.environ.get("PATH", ""),
                "DAYZ_MCP_TEST_LOG": str(self.daemon_log),
            },
            tools=TOOLS,
            registry=str(self.launcher_registry),
        )
        self.addCleanup(self.daemon.stop)
        return self.daemon.policy

    def _daemon_entries(self) -> list[dict[str, object]]:
        if not self.daemon_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.daemon_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # ---------------------------------------------------------------- the run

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
        report = self._run_setup()
        self.assertTrue(report["ok"], report)
        outcome = report["dayz_test_run"]
        self.assertTrue(outcome["ready"], outcome)
        self.assertEqual(
            outcome["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )
        self.assertEqual(outcome["policy"]["state"], "written")
        self.assertEqual(len(self.register_calls), 1)

        source = self.home / "DayZ_MCP" / "projects" / "MyFirstMod"
        script = source / "scripts" / "5_Mission" / "MyFirstMod.c"
        self.assertTrue(script.is_file())
        script_text = script.read_text(encoding="utf-8")
        self.assertIn("[MyFirstMod] loaded", script_text)
        # What a new modder copies: the function closes with `}`, the class keeps `};`.
        self.assertTrue(script_text.endswith("\t}\n};\n"), script_text)
        self.assertEqual(script_text.count("};"), 1)
        # The test AddonBuilder packs this source: its program and settings
        # travel with the source, as a real project's content does.
        (source / "__main__.py").write_text(_ADDON_PROGRAM, encoding="utf-8")
        (source / "addon.json").write_text(
            json.dumps({"pbo": "create", "pbo_name": "MyFirstMod", "size": 4}),
            encoding="utf-8",
        )
        self.assertTrue((self.state / "windows-launchers" / "dayz-test-v1" / "app.pyz").is_file())

        policy = self._start_daemon()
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
            result = asyncio.run(
                dayz_test_tool.execute_dayz_test_run(
                    runtime,  # type: ignore[arg-type]
                    project="MyFirstMod",
                    mode="server",
                    build=True,
                )
            )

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

        entries = self._daemon_entries()
        paths = [entry["path"] for entry in entries if "path" in entry]
        self.assertIn("/session/enqueue", paths)
        self.assertIn("/session/wait", paths)
        self.assertIn("/session/release", paths)
        starts = [entry["request"] for entry in entries if entry.get("event") == "start_run"]
        phases = {
            request["start_phase"]: request["spawn_request"]
            for request in starts
        }
        self.assertEqual(sorted(phases), ["commit", "reserve"])
        self.assertEqual(phases["reserve"]["new_run_id"], result["run_id"])
        self.assertEqual(phases["commit"]["new_run_id"], result["run_id"])
        server_argv = phases["commit"]["argv"]
        self.assertTrue(server_argv[0] == str(self.steam.dayz_diag), server_argv)
        self.assertEqual(
            phases["commit"]["label"], "@MyFirstMod server"
        )
        mods = next(argument for argument in server_argv if argument.startswith("-mod="))
        listed = [Path(item) for item in mods.split("=", 1)[1].split(";")]
        bridge = self.home / "DayZ_MCP" / "mods" / "@DayZ_MCP"
        project = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod"
        self.assertEqual(
            sorted(os.path.normcase(str(item)) for item in listed),
            sorted(os.path.normcase(str(item)) for item in (bridge, project)),
        )
        self.assertIn("/lifecycle/ack", paths)
        self.assertIn("/lifecycle/status", paths)
        self.assertIn("/lifecycle/focus", paths)

        shared = self.local_appdata / "DayZ_MCP_shared" / "build-locks"
        self.assertTrue(shared.is_dir(), shared)
        self.assertTrue(list(shared.glob("*.lock")), "the build locks are kept in the temporary profile")

    def _execute_build_run(self, runtime: object) -> dict[str, object]:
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
            return asyncio.run(
                dayz_test_tool.execute_dayz_test_run(
                    runtime,  # type: ignore[arg-type]
                    project="MyFirstMod",
                    mode="server",
                    build=True,
                )
            )

    def _prepared_build(
        self,
        settings: dict[str, object],
        *,
        pbo_bytes: bytes | None = None,
    ) -> object:
        """Setup, the starter project with the stand-in packer, and a test daemon."""
        report = self._run_setup()
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["dayz_test_run"]["ready"], report["dayz_test_run"])
        source = self.home / "DayZ_MCP" / "projects" / "MyFirstMod"
        (source / "__main__.py").write_text(_ADDON_PROGRAM, encoding="utf-8")
        (source / "addon.json").write_text(json.dumps(settings), encoding="utf-8")
        if pbo_bytes is not None:
            pbo = self._project_pbo()
            pbo.parent.mkdir(parents=True, exist_ok=True)
            pbo.write_bytes(pbo_bytes)
        policy = self._start_daemon()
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

    def _project_pbo(self) -> Path:
        return (
            self.home
            / "DayZ_MCP"
            / "mods"
            / "@MyFirstMod"
            / "Addons"
            / "MyFirstMod.pbo"
        )

    def _assert_no_build_leftovers(self) -> None:
        """The lease was released, no child of this process remains, no temp."""
        paths = [entry.get("path") for entry in self._daemon_entries()]
        self.assertIn("/session/release", paths)
        daemon_pid = None if self.daemon is None else self.daemon.process.pid
        deadline = time.monotonic() + 5.0
        leftovers: list[object] = []
        while time.monotonic() < deadline:
            leftovers = [
                (child.pid, child.name())
                for child in psutil.Process(os.getpid()).children(recursive=True)
                if child.pid != daemon_pid and child.is_running()
            ]
            if not leftovers:
                break
            time.sleep(0.05)
        self.assertEqual(leftovers, [], "a build child outlived the call")
        self.assertEqual(
            [path.name for path in self.temp.glob("dayz-mcp-native-*")], []
        )

    def test_a_broken_config_build_answers_build_failed_with_the_packer_errors(self) -> None:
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
        runtime = self._prepared_build({"pbo": "unchanged", "output": log})
        result = self._execute_build_run(runtime)
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertEqual(
            result["build_errors"],
            [
                "File C:\\dev\\MyMod\\config.cpp, line 32: '/Rota.': '{' encountered instead of '='",
                "Config : some input after EndOfFile.",
                "Error reading config file 'C:\\dev\\MyMod\\config.cpp'",
            ],
        )
        remediation = result["remediation"]
        assert isinstance(remediation, str)
        self.assertIn("config.cpp", remediation)
        self.assertIn("line 32", remediation)
        self.assertIn("repeat the call", remediation)
        self.assertFalse(self._project_pbo().exists())
        self._assert_no_build_leftovers()

    def test_a_build_that_leaves_the_old_pbo_names_it_and_keeps_it(self) -> None:
        pbo = self._project_pbo()
        log = (
            "[2026-12-25 08:46:23,983] [INFO ]: Copying PBO. "
            f"[source]=C:\\dev\\MyMod\\temp\\MyFirstMod.pbo, [dest]={pbo}\n"
            "[2026-12-25 08:46:23,987] [ERROR]: Build failed\n"
        )
        runtime = self._prepared_build(
            {"pbo": "unchanged", "output": log}, pbo_bytes=b"OLD-PBO"
        )
        result = self._execute_build_run(runtime)
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertEqual(result["build_errors"], ["Build failed"])
        remediation = result["remediation"]
        assert isinstance(remediation, str)
        self.assertIn("dayz_test_stop", remediation)
        self.assertIn("MyFirstMod.pbo", remediation)
        self.assertEqual(pbo.read_bytes(), b"OLD-PBO")
        self._assert_no_build_leftovers()

    def test_a_build_that_overruns_the_deadline_answers_its_seconds(self) -> None:
        from dayz_mcp import linux_build

        runtime = self._prepared_build({"pbo": "create", "sleep": 30})
        with mock.patch.object(linux_build, "BUILD_DEADLINE_S", 0.8):
            result = self._execute_build_run(runtime)
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error_code"], "build_failed", result)
        self.assertEqual(result["build_errors"], [])
        remediation = result["remediation"]
        assert isinstance(remediation, str)
        self.assertIn("0.8", remediation)
        self.assertIn("time limit", remediation)
        self.assertFalse(self._project_pbo().exists())
        self._assert_no_build_leftovers()

    # ---------------------------------------------------------------- helpers


if __name__ == "__main__":
    unittest.main()
