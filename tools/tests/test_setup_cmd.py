from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from dayz_mcp import entry, host_config, launcher_registry, setup_cmd
from dayz_mcp.server_cli import InstanceSelectionError, reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe

# setUp patches install_mcp.register_transaction with a recorder; the tests of
# the embedded rewrite restore this real transaction to exercise the guard.
_REAL_REGISTER_TRANSACTION = install_mcp.register_transaction


class _FakeRegistrationProvider:
    """In-memory stand-in for install_mcp.CliRegistrationProvider."""

    def __init__(self, initial: dict[str, object], *args: object, **kwargs: object) -> None:
        self.states = dict(initial)
        self.events: list[tuple[str, str]] = []

    def get(self, role: str) -> object:
        self.events.append(("get", role))
        return self.states.get(role)

    def remove(self, role: str) -> None:
        self.events.append(("remove", role))
        self.states.pop(role, None)

    def add(self, role: str, spec: object) -> None:
        self.events.append(("add", role))
        self.states[role] = spec


def _completed(returncode: int, stdout: str, stderr: str) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail_gate = False
        # (returncode, stdout, stderr) the gate answers with when it refuses.
        self.gate_refusal: tuple[int, str, str] | None = None

    def __call__(self, argv: object, **_kwargs: object) -> SimpleNamespace:
        command = [str(part) for part in argv]  # type: ignore[arg-type]
        self.calls.append(command)
        if any(part.endswith("p0s_gate.py") for part in command):
            if self.gate_refusal is not None:
                return _completed(*self.gate_refusal)
            if self.fail_gate:
                return _completed(1, "", "gate failed\n")
            return _completed(0, '{"source_absent":true,"status":"verified"}\n', "")
        name = Path(command[0]).name.casefold()
        if name in {"claude.exe", "codex.exe"}:
            role = name.removesuffix(".exe")
            probe = "p0s-absent-fixture-do-not-create"
            if role == "claude":
                return _completed(
                    1, "", f'No MCP server named "{probe}". Run `claude mcp add` to add one.\n'
                )
            return _completed(1, "", f"Error: No MCP server named '{probe}' found.\n")
        raise AssertionError(f"unexpected runner command: {command!r}")


class EntryPlatformTest(unittest.TestCase):
    def test_platform_unsupported_is_exact_and_writes_nothing(self) -> None:
        with TemporaryDirectory() as temporary:
            local = Path(temporary) / "LocalAppData"
            local.mkdir()
            buffer = io.StringIO()
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local)}):
                with redirect_stdout(buffer):
                    code = entry.main(["setup", "--json"], platform="linux")
            expected = {
                "error": {
                    "code": "platform_unsupported",
                    "remedy": "dayz-mcp setup and doctor run only on Windows; on Linux, run python -m dayz_mcp from a clone as before",
                },
                "missing": [],
                "ok": False,
            }
            self.assertEqual(code, 2)
            self.assertEqual(buffer.getvalue(), json.dumps(expected, sort_keys=True) + "\n")
            self.assertEqual(list(local.rglob("*")), [])

    def test_entry_without_a_subcommand_exits_2(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            entry.main([], platform="win32")
        self.assertEqual(raised.exception.code, 2)

    def test_setup_subcommand_forwards_the_arguments_without_setup(self) -> None:
        with mock.patch.object(setup_cmd, "main") as fake:
            fake.return_value = 7
            code = entry.main(["setup", "--json", "--port", "1"], platform="win32")
        self.assertEqual(code, 7)
        fake.assert_called_once_with(["--json", "--port", "1"])

    def test_doctor_subcommand_forwards_the_arguments_without_doctor(self) -> None:
        from dayz_mcp import doctor

        with mock.patch.object(doctor, "main") as fake:
            fake.return_value = 9
            code = entry.main(["doctor", "--json"], platform="win32")
        self.assertEqual(code, 9)
        fake.assert_called_once_with(["--daemon-policy", "normal", "--json"])

    def test_doctor_subcommand_keeps_an_explicit_daemon_policy(self) -> None:
        from dayz_mcp import doctor

        with mock.patch.object(doctor, "main") as fake:
            fake.return_value = 9
            code = entry.main(
                ["doctor", "--daemon-policy", "bootstrap", "--json"], platform="win32"
            )
        self.assertEqual(code, 9)
        fake.assert_called_once_with(["--daemon-policy", "bootstrap", "--json"])

    def test_doctor_subcommand_keeps_a_glued_daemon_policy(self) -> None:
        from dayz_mcp import doctor

        with mock.patch.object(doctor, "main") as fake:
            fake.return_value = 9
            code = entry.main(["doctor", "--daemon-policy=bootstrap"], platform="win32")
        self.assertEqual(code, 9)
        fake.assert_called_once_with(["--daemon-policy=bootstrap"])


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class SetupCmdTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.local_appdata = self.base / "LocalAppData"
        self.local_appdata.mkdir()
        self.state = self.local_appdata / "DayZ_MCP"
        self.home = self.base / "home"
        self.home.mkdir()
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        (self.venv_root / "pyvenv.cfg").write_text("home = C:\\Python\n", encoding="utf-8")
        self.venv_python = self.venv_root / "Scripts" / "python.exe"
        write_fake_x64_pe(self.venv_python)
        self.cli_dir = self.base / "clis"
        self.cli_dir.mkdir()
        self.claude_exe = self.cli_dir / "claude.exe"
        self.codex_exe = self.cli_dir / "codex.exe"
        write_fake_x64_pe(self.claude_exe)
        write_fake_x64_pe(self.codex_exe)
        self.steam = self.base / "Steam"
        self.lib_one = self.base / "LibraryOne"
        self.lib_two = self.base / "LibraryTwo"
        self._write_libraryfolders()
        self.dayz = self.lib_two / "steamapps" / "common" / "DayZ"
        self.dayz.mkdir(parents=True)
        (self.dayz / "DayZ_x64.exe").write_bytes(b"dayz")
        self.item = (
            self.lib_two / "steamapps" / "workshop" / "content" / "221100" / "123"
        )
        (self.item / "Addons").mkdir(parents=True)
        self.pbo_bytes = b"fake-pbo-bytes"
        (self.item / "Addons" / "DayZ_MCP.pbo").write_bytes(self.pbo_bytes)
        self.pbo_sha = hashlib.sha256(self.pbo_bytes).hexdigest()
        self.write_item_version("1.6", self.pbo_sha)
        self.wheel_version_file = self.base / "wheel_VERSION.json"
        self.write_wheel_version("1.6", self.pbo_sha)
        # A compiled launcher registry beside the package: these tests pin the
        # compiled path, which always wins over the Python launcher.
        self.launcher_registry = self.base / "compiled-registry" / "approved-launchers.json"
        self.launcher_registry.parent.mkdir()
        self.launcher_registry.write_text("{}", encoding="utf-8")
        self.runner = FakeRunner()
        self.registry_calls: list[tuple[str, str, str]] = []
        self.register_calls: list[dict[str, object]] = []
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local_appdata),
                "USERPROFILE": str(self.home),
                "PATH": str(self.cli_dir),
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(reset_instance_context_for_tests)
        self._patches = [
            mock.patch.object(setup_cmd, "installed_venv_root", return_value=self.venv_root),
            mock.patch.object(setup_cmd, "_wheel_version_path", return_value=self.wheel_version_file),
            mock.patch.object(setup_cmd, "WORKSHOP_ITEM_ID", "123"),
            mock.patch.object(
                install_mcp, "register_transaction", side_effect=self._fake_register
            ),
            mock.patch.object(
                setup_cmd, "_windows_known_profile", return_value=self.home
            ),
            mock.patch.object(
                setup_cmd, "_in_packaged_process", return_value=False
            ),
            mock.patch.object(
                launcher_registry, "_CANONICAL_REGISTRY", self.launcher_registry
            ),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_register(self, provider: object, desired: object, **kwargs: object) -> None:
        self.register_calls.append(
            {"provider": provider, "desired": desired, "kwargs": kwargs}
        )

    def _write_libraryfolders(self) -> None:
        steamapps = self.steam / "steamapps"
        steamapps.mkdir(parents=True)

        def escaped(path: Path) -> str:
            return str(path).replace("\\", "\\\\")

        text = (
            '"libraryfolders"\n{\n'
            f'    "0"\n    {{\n        "path"    "{escaped(self.lib_one)}"\n'
            '        "apps"\n        {\n            "228980"    "100"\n        }\n    }\n'
            f'    "1"\n    {{\n        "path"    "{escaped(self.lib_two)}"\n'
            '        "apps"\n        {\n            "221100"    "200"\n        }\n    }\n'
            "}\n"
        )
        (steamapps / "libraryfolders.vdf").write_text(text, encoding="utf-8")

    def write_wheel_version(self, version: object, sha: object) -> None:
        self.wheel_version_file.write_text(
            json.dumps({"version": version, "pbo_sha256": sha}), encoding="utf-8"
        )

    def write_item_version(self, version: object, sha: object) -> None:
        (self.item / "VERSION.json").write_text(
            json.dumps({"version": version, "pbo_sha256": sha}), encoding="utf-8"
        )

    def fake_registry(self, hive: str, subkey: str, value: str) -> str | None:
        self.registry_calls.append((hive, subkey, value))
        if (hive, subkey, value) == setup_cmd.dayz_tools_paths.REGISTRY_STEAM_KEYS[0]:
            return str(self.steam)
        return None

    def exploding_registry(self, hive: str, subkey: str, value: str) -> str | None:
        raise AssertionError("registry must not be read")

    def run_setup(
        self,
        args: list[str] | None = None,
        *,
        registry: object = None,
        runner: FakeRunner | None = None,
    ) -> tuple[int, dict[str, object], str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = setup_cmd.main(
                ["--json"] if args is None else args,
                runner=self.runner if runner is None else runner,  # type: ignore[arg-type]
                registry=self.fake_registry if registry is None else registry,  # type: ignore[arg-type]
                token_factory=lambda: "test-key-123",
            )
        text = buffer.getvalue()
        return code, json.loads(text), text

    def good_args(self) -> list[str]:
        return [
            "--json",
            "--claude-exe",
            str(self.claude_exe),
            "--codex-exe",
            str(self.codex_exe),
        ]

    def expected_success(self, *, port: int = 8765) -> dict[str, object]:
        server = self.state / "profiles" / "server"
        client = self.state / "profiles" / "client"
        options = install_mcp.InstallerOptions(
            port=port,
            keyfile=self.state / "dayz_mcp.key",
            server_profiles=server,
            client_profiles=client,
            mission_path=None,
            expected_game_version="",
            idle_timeout_seconds=1800.0,
            allow_legacy=False,
            register=True,
            pin_clis=False,
            claude_exe=None,
            codex_exe=None,
            tools_root=Path(install_mcp.__file__).resolve().parent,
            skip_knowledge_pack=True,
            instance_token=None,
            clients=("claude", "codex"),
            daemon_authority=True,
        )
        stdio_args = install_mcp.build_client_args(options, "claude")
        missing = [
            "dayz_tools",
            "dayz_diag",
            "steam_client",
            "dayz_server_missions",
            "msvc",
            "windows_sdk",
        ]
        remedies = {
            name: setup_cmd._DAYZ_TEST_RUN_REMEDIES[name] for name in missing
        }
        return {
            "client_profiles_arg": f"-profiles={client}",
            "dayz_test_run": {
                "build_ready": False,
                "launcher": {
                    "error": "launcher_not_verified",
                    "kind": "compiled",
                    "ok": False,
                    "projects": [],
                    "remedy": setup_cmd._LAUNCHER_BUILD_STEP,
                },
                "missing": missing,
                "next_steps": [remedies[name] for name in missing]
                + [setup_cmd._LAUNCHER_BUILD_STEP],
                "policy": {
                    "path": str(self.state / "launcher-policy.json"),
                    "remedy": setup_cmd._POLICY_NEEDS_PROJECT_REMEDY,
                    "state": "needs_project",
                },
                "prerequisites": {
                    name: {"ok": False, "path": None, "remedy": remedies[name]}
                    for name in missing
                },
                "ready": False,
            },
            "item": str(self.item),
            "keyfile": str(self.state / "dayz_mcp.key"),
            "missing": [],
            "mod_arg": f"-mod={self.item}",
            "ok": True,
            "port": port,
            "python": str(self.venv_python),
            "registered": ["claude", "codex"],
            "server_name": "dayz-mcp",
            "server_profiles_arg": f"-profiles={server}",
            "stdio_entry": {
                "name": "dayz-mcp",
                "command": str(self.venv_python),
                "args": stdio_args,
                "mcpServers": {
                    "dayz-mcp": {
                        "command": str(self.venv_python),
                        "args": stdio_args,
                    }
                },
            },
            "version": "1.6",
        }

    def assert_no_state_writes(self) -> None:
        self.assertEqual(list(self.local_appdata.rglob("*")), [])

    def venv_snapshot(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.venv_root)): path.read_bytes()
            for path in self.venv_root.rglob("*")
            if path.is_file()
        }

    def test_good_case_registers_and_writes_state(self) -> None:
        before = self.venv_snapshot()
        code, payload, text = self.run_setup(self.good_args())
        expected = self.expected_success()
        self.assertEqual(code, 0)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")
        keyfile = self.state / "dayz_mcp.key"
        self.assertEqual(keyfile.read_text(encoding="ascii"), "test-key-123\n")
        payload_text = install_mcp.config_payload(8765, "test-key-123")
        for leaf in ("server", "client"):
            config = self.state / "profiles" / leaf / "dayz_mcp.json"
            self.assertEqual(config.read_bytes(), (payload_text + "\n").encode("ascii"))
        manifest = install_mcp.load_installer_cli_manifest(
            install_mcp.installer_cli_manifest_path()
        )
        self.assertEqual(manifest.entries["CLAUDE"].path, self.claude_exe.resolve())
        self.assertEqual(manifest.entries["CODEX"].path, self.codex_exe.resolve())
        self.assertEqual(len(self.register_calls), 1)
        # setup never asks to drop options. It declares as its own only the two
        # modes that --client replaces (the embedded-rewrite tests below).
        self.assertEqual(
            self.register_calls[0]["kwargs"],
            {
                "allow_option_removal": False,
                "host_configs": (
                    self.home / ".claude.json",
                    self.home / ".codex" / "config.toml",
                ),
                "managed_options": frozenset(
                    {"--game-path", "--embedded", "--daemon"}
                ),
            },
        )
        desired = self.register_calls[0]["desired"]
        options = install_mcp.InstallerOptions(
            port=8765,
            keyfile=keyfile,
            server_profiles=self.state / "profiles" / "server",
            client_profiles=self.state / "profiles" / "client",
            mission_path=None,
            expected_game_version="",
            idle_timeout_seconds=1800.0,
            allow_legacy=False,
            register=True,
            pin_clis=False,
            claude_exe=None,
            codex_exe=None,
            tools_root=Path(install_mcp.__file__).resolve().parent,
            skip_knowledge_pack=True,
            instance_token=None,
        )
        self.assertEqual(
            desired,
            {
                "CLAUDE": install_mcp.RegistrationSpec(
                    self.venv_python, tuple(install_mcp.build_client_args(options, "claude"))
                ),
                "CODEX": install_mcp.RegistrationSpec(
                    self.venv_python, tuple(install_mcp.build_client_args(options, "codex"))
                ),
            },
        )
        self.assertEqual(self.venv_snapshot(), before)

    def _desired_options(self) -> install_mcp.InstallerOptions:
        return install_mcp.InstallerOptions(
            port=8765,
            keyfile=self.state / "dayz_mcp.key",
            server_profiles=self.state / "profiles" / "server",
            client_profiles=self.state / "profiles" / "client",
            mission_path=None,
            expected_game_version="",
            idle_timeout_seconds=1800.0,
            allow_legacy=False,
            register=True,
            pin_clis=False,
            claude_exe=None,
            codex_exe=None,
            tools_root=Path(install_mcp.__file__).resolve().parent,
            skip_knowledge_pack=True,
            instance_token=None,
            clients=("claude", "codex"),
            daemon_authority=True,
        )

    def _previous_registration(
        self, client_flag: str, *, extra: tuple[str, ...] = ()
    ) -> dict[str, object]:
        options = self._desired_options()
        states: dict[str, object] = {}
        for role, platform in (("CLAUDE", "claude"), ("CODEX", "codex")):
            arguments = [
                "--embedded" if argument == "--client" and client_flag == "--embedded"
                else "--daemon" if argument == "--client" and client_flag == "--daemon"
                else argument
                for argument in install_mcp.build_client_args(options, platform)
            ]
            arguments.extend(extra)
            states[role] = install_mcp.RegistrationSpec(
                self.venv_python, tuple(arguments)
            )
        return states

    def _run_setup_with_real_registration(
        self, previous: dict[str, object]
    ) -> tuple[int, dict[str, object], _FakeRegistrationProvider]:
        provider = _FakeRegistrationProvider(previous)
        with (
            mock.patch.object(
                install_mcp, "register_transaction", _REAL_REGISTER_TRANSACTION
            ),
            mock.patch.object(
                install_mcp, "CliRegistrationProvider", lambda *_a, **_k: provider
            ),
            mock.patch.object(
                install_mcp, "apply_host_timeouts", lambda *_a, **_k: {}
            ),
        ):
            code, payload, _text = self.run_setup(self.good_args())
        return code, payload, provider

    def test_setup_rewrites_an_embedded_registration_to_client(self) -> None:
        previous = self._previous_registration("--embedded")
        code, payload, provider = self._run_setup_with_real_registration(previous)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload, self.expected_success())
        for role in ("CLAUDE", "CODEX"):
            spec = provider.states[role]
            assert isinstance(spec, install_mcp.RegistrationSpec)
            self.assertEqual(spec.command, self.venv_python)
            self.assertIn("--client", spec.arguments)
            self.assertNotIn("--embedded", spec.arguments)
            self.assertNotIn("--daemon", spec.arguments)
            self.assertIn("--client-platform", spec.arguments)

    def test_setup_rewrites_a_daemon_registration_to_client(self) -> None:
        previous = self._previous_registration("--daemon")
        code, payload, provider = self._run_setup_with_real_registration(previous)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload, self.expected_success())
        for role in ("CLAUDE", "CODEX"):
            spec = provider.states[role]
            assert isinstance(spec, install_mcp.RegistrationSpec)
            self.assertEqual(spec.command, self.venv_python)
            self.assertIn("--client", spec.arguments)
            self.assertNotIn("--embedded", spec.arguments)
            self.assertNotIn("--daemon", spec.arguments)

    def test_setup_still_refuses_to_drop_an_option_of_the_user(self) -> None:
        previous = self._previous_registration(
            "--embedded", extra=("--no-progressive-disclosure",)
        )
        code, payload, provider = self._run_setup_with_real_registration(previous)
        self.assertNotEqual(code, 0)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(
            payload["error"]["code"], "registration_would_drop_options"
        )
        self.assertEqual(provider.states, previous)
        self.assertNotIn(("add", "CLAUDE"), provider.events)
        self.assertNotIn(("add", "CODEX"), provider.events)

    def test_setup_still_refuses_a_foreign_flag_it_does_not_manage(self) -> None:
        previous = self._previous_registration(
            "--client", extra=("--exec-audit-path", r"C:\audit")
        )
        code, payload, provider = self._run_setup_with_real_registration(previous)
        self.assertNotEqual(code, 0)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(
            payload["error"]["code"], "registration_would_drop_options"
        )
        self.assertEqual(provider.states, previous)
        self.assertNotIn(("add", "CLAUDE"), provider.events)
        self.assertNotIn(("add", "CODEX"), provider.events)

    def test_phase_two_passes_the_exact_options_to_register_clients(self) -> None:
        seen: dict[str, object] = {}

        def fake_register_clients(options: object, venv_python: object, *, runner: object) -> None:
            seen["options"] = options
            seen["venv_python"] = venv_python
            seen["runner"] = runner

        with mock.patch.object(
            install_mcp, "register_clients", side_effect=fake_register_clients
        ):
            code, _payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 0)
        self.assertEqual(seen["venv_python"], self.venv_python)
        self.assertIs(seen["runner"], self.runner)
        self.assertEqual(
            seen["options"],
            install_mcp.InstallerOptions(
                port=8765,
                keyfile=self.state / "dayz_mcp.key",
                server_profiles=self.state / "profiles" / "server",
                client_profiles=self.state / "profiles" / "client",
                mission_path=None,
                expected_game_version="",
                idle_timeout_seconds=1800.0,
                allow_legacy=False,
                register=True,
                pin_clis=False,
                claude_exe=None,
                codex_exe=None,
                tools_root=Path(install_mcp.__file__).resolve().parent,
                skip_knowledge_pack=True,
                instance_token=None,
                clients=("claude", "codex"),
                daemon_authority=True,
                managed_options=frozenset(
                    {"--game-path", "--embedded", "--daemon"}
                ),
            ),
        )

    def test_good_case_finds_the_clis_on_the_path(self) -> None:
        code, payload, text = self.run_setup(["--json"])
        expected = self.expected_success()
        self.assertEqual(code, 0)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")
        manifest = install_mcp.load_installer_cli_manifest(
            install_mcp.installer_cli_manifest_path()
        )
        self.assertEqual(manifest.entries["CLAUDE"].path, self.claude_exe.resolve())
        self.assertEqual(manifest.entries["CODEX"].path, self.codex_exe.resolve())

    def test_good_case_finds_codex_behind_the_npm_shim(self) -> None:
        npm_dir = self.base / "npm"
        npm_dir.mkdir()
        shim = npm_dir / "codex.cmd"
        shim.write_text(
            "@echo off\n"
            'node "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\n',
            encoding="utf-8",
        )
        codex_exe = (
            npm_dir
            / "node_modules"
            / "@openai"
            / "codex"
            / "node_modules"
            / "@openai"
            / "codex-win32-x64"
            / "vendor"
            / "x86_64-pc-windows-msvc"
            / "bin"
            / "codex.exe"
        )
        codex_exe.parent.mkdir(parents=True)
        write_fake_x64_pe(codex_exe)
        args = ["--json", "--claude-exe", str(self.claude_exe)]
        with mock.patch.dict(os.environ, {"PATH": str(npm_dir)}):
            code, payload, text = self.run_setup(args)
        expected = self.expected_success()
        self.assertEqual(code, 0)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")
        manifest = install_mcp.load_installer_cli_manifest(
            install_mcp.installer_cli_manifest_path()
        )
        self.assertEqual(manifest.entries["CLAUDE"].path, self.claude_exe.resolve())
        self.assertEqual(manifest.entries["CODEX"].path, codex_exe.resolve())

    def test_good_case_writes_the_literal_config_bytes(self) -> None:
        code, _payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 0)
        expected = b'{"url":"http://127.0.0.1:8765/","key":"test-key-123","pollHz":5}\n'
        for leaf in ("server", "client"):
            config = self.state / "profiles" / leaf / "dayz_mcp.json"
            self.assertEqual(config.read_bytes(), expected)

    def test_phase_two_failure_keeps_the_error_remedy(self) -> None:
        failure = install_mcp.InstallerExecutionError("pin_step_failed")
        failure.remedy = "close the client CLIs, then run dayz-mcp setup --json again"
        with mock.patch.object(
            install_mcp, "pin_installer_clis", side_effect=failure
        ):
            code, payload, text = self.run_setup(self.good_args())
        expected = {
            "error": {
                "code": "pin_step_failed",
                "remedy": "close the client CLIs, then run dayz-mcp setup --json again",
            },
            "missing": [],
            "ok": False,
        }
        self.assertEqual(code, 2)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")

    def test_register_clients_pins_whenever_an_exe_is_set(self) -> None:
        def options(
            claude_exe: Path | None, codex_exe: Path | None
        ) -> install_mcp.InstallerOptions:
            return install_mcp.InstallerOptions(
                port=8765,
                keyfile=self.state / "dayz_mcp.key",
                server_profiles=self.state / "profiles" / "server",
                client_profiles=self.state / "profiles" / "client",
                mission_path=None,
                expected_game_version="",
                idle_timeout_seconds=1800.0,
                allow_legacy=False,
                register=True,
                pin_clis=False,
                claude_exe=claude_exe,
                codex_exe=codex_exe,
                tools_root=Path(install_mcp.__file__).resolve().parent,
                skip_knowledge_pack=True,
                instance_token=None,
            )

        for patcher in (
            mock.patch.object(
                install_mcp, "load_installer_cli_manifest", return_value=object()
            ),
            mock.patch.object(
                install_mcp, "load_installer_not_found_fixtures", return_value=object()
            ),
            mock.patch.object(
                install_mcp, "CliRegistrationProvider", return_value=object()
            ),
            mock.patch.object(install_mcp, "run_runs_backup_gate", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # One resolved client is enough now: a Claude-only host must not need a
        # Codex path. Nothing set is still no pin in this process.
        with mock.patch.object(install_mcp, "pin_installer_clis") as pin:
            install_mcp.register_clients(
                options(self.claude_exe, None), self.venv_python, runner=self.runner
            )
        pin.assert_called_once_with(
            claude_exe=self.claude_exe,
            codex_exe=None,
            clients=None,
            runner=self.runner,
        )
        with mock.patch.object(install_mcp, "pin_installer_clis") as pin:
            install_mcp.register_clients(
                options(None, None), self.venv_python, runner=self.runner
            )
        pin.assert_not_called()
        with mock.patch.object(install_mcp, "pin_installer_clis") as pin:
            install_mcp.register_clients(
                options(self.claude_exe, self.codex_exe),
                self.venv_python,
                runner=self.runner,
            )
        pin.assert_called_once_with(
            claude_exe=self.claude_exe,
            codex_exe=self.codex_exe,
            clients=None,
            runner=self.runner,
        )

    def test_second_pass_is_idempotent(self) -> None:
        first_code, _first, _text = self.run_setup(self.good_args())
        self.assertEqual(first_code, 0)
        key_before = (self.state / "dayz_mcp.key").read_bytes()
        configs_before = {
            leaf: (self.state / "profiles" / leaf / "dayz_mcp.json").read_bytes()
            for leaf in ("server", "client")
        }
        desired_before = self.register_calls[-1]["desired"]
        code, payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 0)
        self.assertEqual(payload, self.expected_success())
        self.assertEqual((self.state / "dayz_mcp.key").read_bytes(), key_before)
        self.assertEqual(
            {
                leaf: (self.state / "profiles" / leaf / "dayz_mcp.json").read_bytes()
                for leaf in ("server", "client")
            },
            configs_before,
        )
        self.assertEqual(self.register_calls[-1]["desired"], desired_before)
        self.assertEqual(len(self.register_calls), 2)

    def assert_rejected(
        self,
        args: list[str],
        expected_missing: list[dict[str, object]],
        *,
        registry: object = None,
    ) -> None:
        code, payload, text = self.run_setup(args, registry=registry)
        expected = {"error": expected_missing[0], "missing": expected_missing, "ok": False}
        self.assertEqual(code, 2)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")
        self.assert_no_state_writes()
        self.assertEqual(self.register_calls, [])

    def test_reject_not_installed_from_wheel(self) -> None:
        with mock.patch.object(setup_cmd, "installed_venv_root", return_value=None):
            self.assert_rejected(
                self.good_args(),
                [
                    {
                        "code": "not_installed_from_wheel",
                        "remedy": "run setup from the venv that has the dayz-mcp wheel installed; from a clone, follow QUICKSTART.md",
                    }
                ],
            )

    def test_reject_instance_selection_error_alone(self) -> None:
        self.assert_rejected(
            ["--json", "--instance", "Invalid_Token"],
            [
                {
                    "code": "invalid_instance_token",
                    "remedy": setup_cmd._INSTANCE_REMEDIES["invalid_instance_token"],
                }
            ],
        )

    def test_reject_instance_error_from_the_environment_check(self) -> None:
        with mock.patch.object(
            setup_cmd,
            "reject_conflicting_environment",
            side_effect=InstanceSelectionError("instance_environment_conflict"),
        ) as check:
            self.assert_rejected(
                self.good_args(),
                [
                    {
                        "code": "instance_environment_conflict",
                        "remedy": setup_cmd._INSTANCE_REMEDIES[
                            "instance_environment_conflict"
                        ],
                    }
                ],
            )
        check.assert_called_once_with(None, 8765)

    def test_reject_steam_missing(self) -> None:
        self.assert_rejected(
            self.good_args(),
            [{"code": "steam_missing", "remedy": "install Steam, or pass --steam PATH"}],
            registry=lambda *_args: None,
        )

    def test_reject_dayz_missing(self) -> None:
        (self.dayz / "DayZ_x64.exe").unlink()
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "dayz_missing",
                    "remedy": "install DayZ from Steam and start it once, or pass --dayz PATH",
                }
            ],
        )

    def test_reject_dayz_missing_when_no_library_holds_the_game(self) -> None:
        escaped = str(self.lib_one).replace("\\", "\\\\")
        text = (
            '"libraryfolders"\n{\n'
            f'    "0"\n    {{\n        "path"    "{escaped}"\n'
            '        "apps"\n        {\n            "228980"    "100"\n        }\n    }\n'
            "}\n"
        )
        (self.steam / "steamapps" / "libraryfolders.vdf").write_text(
            text, encoding="utf-8"
        )
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "dayz_missing",
                    "remedy": "install DayZ from Steam and start it once, or pass --dayz PATH",
                },
                {
                    "code": "workshop_item_missing",
                    "remedy": "subscribe to the DayZ-MCP item in the Steam Workshop, let Steam download it, then run dayz-mcp setup --json again; or pass --item PATH",
                    "url": "https://steamcommunity.com/sharedfiles/filedetails/?id=123",
                },
            ],
        )

    def test_reject_workshop_item_missing_with_url(self) -> None:
        (self.item / "Addons" / "DayZ_MCP.pbo").unlink()
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "workshop_item_missing",
                    "path": str(self.item),
                    "remedy": "subscribe to the DayZ-MCP item in the Steam Workshop, let Steam download it, then run dayz-mcp setup --json again; or pass --item PATH",
                    "url": "https://steamcommunity.com/sharedfiles/filedetails/?id=123",
                }
            ],
        )

    def test_reject_profiles_missing_server(self) -> None:
        missing_dir = self.base / "no-server-profiles"
        self.assert_rejected(
            self.good_args() + ["--server-profiles", str(missing_dir)],
            [
                {
                    "code": "profiles_missing",
                    "path": str(missing_dir),
                    "remedy": "create that folder or leave the option out",
                    "which": "server",
                }
            ],
        )

    def test_reject_profiles_missing_client(self) -> None:
        missing_dir = self.base / "no-client-profiles"
        self.assert_rejected(
            self.good_args() + ["--client-profiles", str(missing_dir)],
            [
                {
                    "code": "profiles_missing",
                    "path": str(missing_dir),
                    "remedy": "create that folder or leave the option out",
                    "which": "client",
                }
            ],
        )

    def test_reject_version_json_missing_wheel(self) -> None:
        self.wheel_version_file.unlink()
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "version_json_missing",
                    "path": str(self.wheel_version_file),
                    "remedy": "reinstall the dayz-mcp wheel of this release, then run dayz-mcp setup --json again",
                    "which": "wheel",
                }
            ],
        )

    def test_reject_version_json_missing_item(self) -> None:
        (self.item / "VERSION.json").unlink()
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "version_json_missing",
                    "path": str(self.item / "VERSION.json"),
                    "remedy": "let Steam download the DayZ-MCP Workshop item of this release, then run dayz-mcp setup --json again",
                    "which": "item",
                }
            ],
        )

    def test_reject_version_json_invalid(self) -> None:
        self.wheel_version_file.write_text("[]", encoding="utf-8")
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "version_json_invalid",
                    "path": str(self.wheel_version_file),
                    "remedy": "reinstall the dayz-mcp wheel of this release, then run dayz-mcp setup --json again",
                    "which": "wheel",
                }
            ],
        )

    def test_reject_version_json_invalid_when_the_sha_is_not_a_string(self) -> None:
        self.write_wheel_version("1.6", 5)
        self.assert_rejected(
            self.good_args(),
            [
                {
                    "code": "version_json_invalid",
                    "path": str(self.wheel_version_file),
                    "remedy": "reinstall the dayz-mcp wheel of this release, then run dayz-mcp setup --json again",
                    "which": "wheel",
                }
            ],
        )

    def _halves_problem(self, direction: str, item_version: str, wheel_version: str) -> dict[str, object]:
        if direction == "item_ahead":
            remedy = f"install the dayz-mcp wheel of release {item_version}, then run dayz-mcp setup --json again"
        elif direction == "item_behind":
            remedy = "let Steam update the DayZ-MCP Workshop item, then run dayz-mcp setup --json again"
        else:
            remedy = "install the dayz-mcp wheel and the Workshop item of the same release, then run dayz-mcp setup --json again"
        return {
            "code": "halves_mismatch",
            "direction": direction,
            "item_version": item_version,
            "remedy": remedy,
            "wheel_version": wheel_version,
        }

    def test_reject_halves_item_ahead(self) -> None:
        self.write_item_version("1.7", self.pbo_sha)
        self.write_wheel_version("1.6", "0" * 64)
        self.assert_rejected(self.good_args(), [self._halves_problem("item_ahead", "1.7", "1.6")])

    def test_reject_halves_item_behind(self) -> None:
        self.write_item_version("1.5", self.pbo_sha)
        self.write_wheel_version("1.6", "0" * 64)
        self.assert_rejected(self.good_args(), [self._halves_problem("item_behind", "1.5", "1.6")])

    def test_reject_halves_differs(self) -> None:
        self.write_wheel_version("1.6", "0" * 64)
        self.assert_rejected(self.good_args(), [self._halves_problem("differs", "1.6", "1.6")])

    def test_reject_workshop_item_unreadable(self) -> None:
        pbo_path = self.item / "Addons" / "DayZ_MCP.pbo"
        real_read_bytes = Path.read_bytes

        def fake_read_bytes(
            path: Path, *args: object, **kwargs: object
        ) -> bytes:
            if path == pbo_path:
                raise PermissionError("the PBO is locked")
            return real_read_bytes(path, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(Path, "read_bytes", fake_read_bytes):
            self.assert_rejected(
                self.good_args(),
                [
                    {
                        "code": "workshop_item_unreadable",
                        "path": str(pbo_path),
                        "remedy": "close whatever holds DayZ_MCP.pbo open (Steam may still be updating the item), then run dayz-mcp setup --json again",
                    }
                ],
            )

    def test_reject_port_zero(self) -> None:
        self.assert_rejected(
            self.good_args() + ["--port", "0"],
            [
                {
                    "code": "port_out_of_range",
                    "remedy": "pass --port between 1 and 65535",
                }
            ],
        )

    def test_reject_port_above_65535(self) -> None:
        self.assert_rejected(
            self.good_args() + ["--port", "65536"],
            [
                {
                    "code": "port_out_of_range",
                    "remedy": "pass --port between 1 and 65535",
                }
            ],
        )

    def test_port_65535_passes(self) -> None:
        code, payload, text = self.run_setup(
            self.good_args() + ["--port", "65535"]
        )
        expected = self.expected_success(port=65535)
        self.assertEqual(code, 0)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")

    def test_reject_halves_with_a_non_decimal_digit_version(self) -> None:
        self.write_item_version("1.\u00b2", self.pbo_sha)
        self.write_wheel_version("1.6", "0" * 64)
        self.assert_rejected(
            self.good_args(),
            [self._halves_problem("differs", "1.\u00b2", "1.6")],
        )

    def test_reject_codex_home_unsupported(self) -> None:
        elsewhere = self.base / "elsewhere" / ".codex"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(elsewhere)}):
            self.assert_rejected(
                self.good_args(),
                [
                    {
                        "code": "codex_home_unsupported",
                        "path": str(elsewhere),
                        "remedy": "unset CODEX_HOME or set it to %USERPROFILE%\\.codex: the daemon reads only that Codex config",
                    }
                ],
            )

    def test_codex_home_at_userprofile_with_other_case_passes(self) -> None:
        value = str(self.home / ".codex").upper()
        with mock.patch.dict(os.environ, {"CODEX_HOME": value}):
            code, payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 0)
        self.assertEqual(payload, self.expected_success())

    def test_codex_home_defined_but_empty_passes(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            code, payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 0)
        self.assertEqual(payload, self.expected_success())

    def test_codex_only_host_registers_without_the_claude_cli(self) -> None:
        # Ticket 688d step 4: a host with only Codex (no claude.exe and no
        # ~/.claude.json entry) registers Codex and writes the authority record.
        empty = self.base / "empty-path"
        empty.mkdir()
        args = ["--json", "--codex-exe", str(self.codex_exe)]
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            code, payload, _text = self.run_setup(args)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["codex"])
        self.assertFalse((self.home / ".claude.json").exists())
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.state / "daemon-authority"
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])

    def test_reject_installer_cli_missing_codex(self) -> None:
        empty = self.base / "empty-path"
        empty.mkdir()
        codex_dir = self.home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text("", encoding="utf-8")
        args = ["--json", "--claude-exe", str(self.claude_exe)]
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            self.assert_rejected(
                args,
                [
                    {
                        "code": "installer_cli_missing",
                        "remedy": "install the native codex CLI, or pass --codex-exe PATH",
                        "role": "codex",
                    }
                ],
            )

    def _path_with_only(self, executable: Path, name: str) -> Path:
        directory = self.base / f"path-{name}"
        directory.mkdir()
        write_fake_x64_pe(directory / executable.name)
        return directory

    def test_guide_setup_registers_codex_alone_from_the_path(self) -> None:
        # llms-install.md: "Either one is enough: dayz-mcp setup registers
        # every client it finds" and "setup looks for both on the PATH".
        path_dir = self._path_with_only(self.codex_exe, "codex-only")
        with mock.patch.dict(os.environ, {"PATH": str(path_dir)}):
            code, payload, _text = self.run_setup(["--json"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["codex"])
        self.assertEqual(payload["missing"], [])
        manifest = install_mcp.load_installer_cli_manifest(
            install_mcp.installer_cli_manifest_path()
        )
        self.assertEqual(set(manifest.entries), {"CODEX"})
        self.assertEqual(
            manifest.entries["CODEX"].path, (path_dir / "codex.exe").resolve()
        )
        desired = self.register_calls[0]["desired"]
        assert isinstance(desired, dict)
        self.assertEqual(set(desired), {"CODEX"})

    def test_guide_setup_finds_an_npm_codex_alone_on_the_path(self) -> None:
        # llms-install.md: "a Codex installed with npm needs nothing more: it
        # finds the codex.exe inside that package".
        npm_dir = self.base / "npm-only"
        npm_dir.mkdir()
        (npm_dir / "codex.cmd").write_text(
            "@echo off\n"
            'node "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\n',
            encoding="utf-8",
        )
        codex_exe = (
            npm_dir
            / "node_modules"
            / "@openai"
            / "codex"
            / "codex-win32-x64"
            / "vendor"
            / "x86_64-pc-windows-msvc"
            / "bin"
            / "codex.exe"
        )
        codex_exe.parent.mkdir(parents=True)
        write_fake_x64_pe(codex_exe)
        with mock.patch.dict(os.environ, {"PATH": str(npm_dir)}):
            code, payload, _text = self.run_setup(["--json"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["codex"])
        manifest = install_mcp.load_installer_cli_manifest(
            install_mcp.installer_cli_manifest_path()
        )
        self.assertEqual(set(manifest.entries), {"CODEX"})
        self.assertEqual(manifest.entries["CODEX"].path, codex_exe.resolve())

    def test_guide_clients_option_chooses_claude_only(self) -> None:
        # llms-install.md: "--clients claude", "--clients codex" or
        # "--clients claude,codex" chooses explicitly.
        code, payload, _text = self.run_setup(
            self.good_args() + ["--clients", "claude"]
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["claude"])
        desired = self.register_calls[0]["desired"]
        assert isinstance(desired, dict)
        self.assertEqual(set(desired), {"CLAUDE"})

    def test_guide_clients_option_chooses_codex_only(self) -> None:
        code, payload, _text = self.run_setup(
            self.good_args() + ["--clients", "codex"]
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["codex"])
        desired = self.register_calls[0]["desired"]
        assert isinstance(desired, dict)
        self.assertEqual(set(desired), {"CODEX"})

    def test_guide_clients_option_chooses_both(self) -> None:
        code, payload, _text = self.run_setup(
            self.good_args() + ["--clients", "claude,codex"]
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["claude", "codex"])
        desired = self.register_calls[0]["desired"]
        assert isinstance(desired, dict)
        self.assertEqual(set(desired), {"CLAUDE", "CODEX"})

    def test_guide_invalid_clients_value_is_rejected(self) -> None:
        self.assert_rejected(
            self.good_args() + ["--clients", "bogus"],
            [
                {
                    "code": "invalid_clients",
                    "remedy": setup_cmd._PHASE_TWO_REMEDIES["invalid_clients"],
                }
            ],
        )

    def test_guide_chosen_client_without_native_exe_names_its_role(self) -> None:
        # llms-install.md: "A chosen client with no native executable stops
        # with installer_cli_missing for its role; --claude-exe and
        # --codex-exe pass the executable path."
        cases = (
            ("codex", "claude", "codex"),
            ("claude", "codex", "claude"),
        )
        for clients, present_role, missing_role in cases:
            with self.subTest(clients=clients):
                path_dir = self._path_with_only(
                    self.claude_exe if present_role == "claude" else self.codex_exe,
                    f"{present_role}-for-{clients}",
                )
                with mock.patch.dict(os.environ, {"PATH": str(path_dir)}):
                    code, payload, _text = self.run_setup(
                        ["--json", "--clients", clients]
                    )
                self.assertEqual(code, 2)
                self.assertFalse(payload["ok"])
                self.assertEqual(
                    payload["missing"],
                    [
                        {
                            "code": "installer_cli_missing",
                            "remedy": (
                                f"install the native {missing_role} CLI, or pass "
                                f"--{missing_role}-exe PATH"
                            ),
                            "role": missing_role,
                        }
                    ],
                )
        self.assert_no_state_writes()
        self.assertEqual(self.register_calls, [])

    def test_guide_neither_client_installed_reports_the_claude_role(self) -> None:
        # llms-install.md: "with neither Claude Code nor Codex installed it
        # stops with installer_cli_missing for the claude role".
        empty = self.base / "nothing-on-path"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            self.assert_rejected(
                ["--json"],
                [
                    {
                        "code": "installer_cli_missing",
                        "remedy": "install the native claude CLI, or pass --claude-exe PATH",
                        "role": "claude",
                    }
                ],
            )

    def test_multiple_problems_keep_the_fixed_order(self) -> None:
        (self.dayz / "DayZ_x64.exe").unlink()
        missing_client = self.base / "no-client-profiles"
        elsewhere = self.base / "elsewhere" / ".codex"
        empty = self.base / "empty-path"
        empty.mkdir()
        args = [
            "--json",
            "--client-profiles",
            str(missing_client),
            "--codex-exe",
            str(self.codex_exe),
        ]
        expected = [
            {
                "code": "dayz_missing",
                "remedy": "install DayZ from Steam and start it once, or pass --dayz PATH",
            },
            {
                "code": "profiles_missing",
                "path": str(missing_client),
                "remedy": "create that folder or leave the option out",
                "which": "client",
            },
            {
                "code": "codex_home_unsupported",
                "path": str(elsewhere),
                "remedy": "unset CODEX_HOME or set it to %USERPROFILE%\\.codex: the daemon reads only that Codex config",
            },
        ]
        with mock.patch.dict(
            os.environ, {"PATH": str(empty), "CODEX_HOME": str(elsewhere)}
        ):
            self.assert_rejected(args, expected)

    def test_workshop_item_root_with_an_empty_id_reads_no_registry(self) -> None:
        with mock.patch.object(setup_cmd, "WORKSHOP_ITEM_ID", ""):
            self.assertIsNone(setup_cmd.workshop_item_root(self.exploding_registry))
        self.assertEqual(self.registry_calls, [])

    def test_workshop_item_root_is_in_the_second_library(self) -> None:
        self.assertEqual(setup_cmd.workshop_item_root(self.fake_registry), self.item)

    def test_workshop_item_root_without_steam_in_the_registry(self) -> None:
        self.assertIsNone(setup_cmd.workshop_item_root(lambda *_args: None))

    def test_workshop_item_root_skips_a_steam_without_libraryfolders(self) -> None:
        bare = self.base / "BareSteam"
        bare.mkdir()

        def reader(hive: str, subkey: str, value: str) -> str | None:
            key = (hive, subkey, value)
            if key == setup_cmd.dayz_tools_paths.REGISTRY_STEAM_KEYS[0]:
                return str(bare)
            if key == setup_cmd.dayz_tools_paths.REGISTRY_STEAM_KEYS[1]:
                return str(self.steam)
            return None

        self.assertEqual(setup_cmd.workshop_item_root(reader), self.item)

    def test_workshop_item_root_without_the_game_in_any_library(self) -> None:
        escaped = str(self.lib_one).replace("\\", "\\\\")
        text = (
            '"libraryfolders"\n{\n'
            f'    "0"\n    {{\n        "path"    "{escaped}"\n'
            '        "apps"\n        {\n            "228980"    "100"\n        }\n    }\n'
            "}\n"
        )
        (self.steam / "steamapps" / "libraryfolders.vdf").write_text(
            text, encoding="utf-8"
        )
        self.assertIsNone(setup_cmd.workshop_item_root(self.fake_registry))

    def test_explicit_dayz_and_item_never_read_the_registry(self) -> None:
        args = self.good_args() + [
            "--dayz",
            str(self.dayz),
            "--item",
            str(self.item),
        ]
        code, payload, _text = self.run_setup(args, registry=self.exploding_registry)
        self.assertEqual(code, 0)
        self.assertEqual(payload, self.expected_success())

    def test_phase_two_gate_failure_reports_and_registers_nothing(self) -> None:
        self.runner.fail_gate = True
        code, payload, text = self.run_setup(self.good_args())
        expected = {
            "error": {
                "code": "runs_backup_gate_failed",
                "remedy": setup_cmd._PHASE_TWO_REMEDIES[
                    "runs_backup_gate_failed"
                ],
            },
            "missing": [],
            "ok": False,
        }
        self.assertEqual(code, 2)
        self.assertEqual(payload, expected)
        self.assertEqual(text, json.dumps(expected, sort_keys=True) + "\n")
        self.assertEqual(self.register_calls, [])

    def test_gate_refusal_with_listener_present_names_the_running_daemon(self) -> None:
        for reason in ("listener_present", "dayz_mcp_process_present"):
            with self.subTest(reason=reason):
                self.runner.gate_refusal = (
                    2,
                    json.dumps({"status": "rejected", "error": reason}) + "\n",
                    "",
                )
                code, payload, _text = self.run_setup(self.good_args())
                self.assertEqual(code, 2)
                problem = payload["error"]
                self.assertEqual(problem["code"], "runs_backup_gate_failed")
                self.assertEqual(problem["gate"], reason)
                remedy = problem["remedy"]
                self.assertIn("dayz-mcp is running on this machine", remedy)
                self.assertIn("Close the MCP clients", remedy)
                self.assertNotIn("printed", remedy)
                self.assertEqual(self.register_calls, [])

    def test_gate_refusal_with_an_unreadable_process_scan_names_what_to_close(
        self,
    ) -> None:
        for reason in ("process_scan_incomplete", "process_scan_failed"):
            with self.subTest(reason=reason):
                self.runner.gate_refusal = (
                    2,
                    json.dumps({"status": "rejected", "error": reason}) + "\n",
                    "",
                )
                code, payload, _text = self.run_setup(self.good_args())
                self.assertEqual(code, 2)
                problem = payload["error"]
                self.assertEqual(problem["code"], "runs_backup_gate_failed")
                self.assertEqual(problem["gate"], reason)
                remedy = problem["remedy"]
                self.assertEqual(
                    remedy, setup_cmd._RUNS_BACKUP_GATE_PROCESS_SCAN_REMEDY
                )
                self.assertNotIn("writable", remedy)
                self.assertIn("Python", remedy)
                self.assertIn("DayZ", remedy)
                self.assertIn("administrator", remedy)
                self.assertIn("service", remedy)
                self.assertIn("restart", remedy)
                self.assertIn("dayz-mcp setup --json again", remedy)
                self.assertEqual(self.register_calls, [])

    def test_gate_refusal_with_another_reason_does_not_speak_of_printed_output(
        self,
    ) -> None:
        self.runner.gate_refusal = (
            2,
            json.dumps({"status": "rejected", "error": "runs_backup_drift"}) + "\n",
            "",
        )
        code, payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 2)
        problem = payload["error"]
        self.assertEqual(problem["code"], "runs_backup_gate_failed")
        self.assertEqual(problem["gate"], "runs_backup_drift")
        remedy = problem["remedy"]
        self.assertNotIn("printed", remedy)
        self.assertIn("dayz-mcp setup --json again", remedy)
        self.assertIn(r"%LOCALAPPDATA%\DayZ_MCP_<instance>", remedy)
        self.assertEqual(
            remedy, setup_cmd._PHASE_TWO_REMEDIES["runs_backup_gate_failed"]
        )

    def test_gate_failure_without_json_carries_no_gate_reason(self) -> None:
        self.runner.fail_gate = True
        code, payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 2)
        problem = payload["error"]
        self.assertEqual(problem["code"], "runs_backup_gate_failed")
        self.assertNotIn("gate", problem)
        self.assertNotIn("printed", problem["remedy"])
        self.assertEqual(
            problem["remedy"], setup_cmd._PHASE_TWO_REMEDIES["runs_backup_gate_failed"]
        )

    def test_gate_reason_that_is_not_a_code_is_not_reported(self) -> None:
        self.runner.gate_refusal = (
            2,
            json.dumps({"status": "rejected", "error": "Listener Present"}) + "\n",
            "",
        )
        code, payload, _text = self.run_setup(self.good_args())
        self.assertEqual(code, 2)
        problem = payload["error"]
        self.assertEqual(problem["code"], "runs_backup_gate_failed")
        self.assertNotIn("gate", problem)
        self.assertNotIn("printed", problem["remedy"])

    def test_reject_workshop_item_missing_without_url(self) -> None:
        with mock.patch.object(setup_cmd, "WORKSHOP_ITEM_ID", ""):
            self.assert_rejected(
                self.good_args(),
                [
                    {
                        "code": "workshop_item_missing",
                        "remedy": "subscribe to the DayZ-MCP item in the Steam Workshop, let Steam download it, then run dayz-mcp setup --json again; or pass --item PATH",
                    }
                ],
            )

    def test_claude_only_when_no_codex_cli_and_no_config_toml(self) -> None:
        empty = self.base / "empty-path"
        empty.mkdir()
        args = ["--json", "--claude-exe", str(self.claude_exe)]
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            code, payload, _text = self.run_setup(args)
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["claude"])
        self.assertEqual(payload["missing"], [])
        manifest = install_mcp.load_installer_cli_manifest(
            install_mcp.installer_cli_manifest_path()
        )
        self.assertEqual(set(manifest.entries), {"CLAUDE"})
        self.assertEqual(len(self.register_calls), 1)
        self.assertEqual(set(self.register_calls[0]["desired"]), {"CLAUDE"})
        self.assertEqual(
            self.register_calls[0]["kwargs"]["host_configs"],
            (self.home / ".claude.json",),
        )

    def test_reject_missing_codex_cli_when_config_toml_exists(self) -> None:
        empty = self.base / "empty-path"
        empty.mkdir()
        codex_dir = self.home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text("", encoding="utf-8")
        args = ["--json", "--claude-exe", str(self.claude_exe)]
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            self.assert_rejected(
                args,
                [
                    {
                        "code": "installer_cli_missing",
                        "remedy": "install the native codex CLI, or pass --codex-exe PATH",
                        "role": "codex",
                    }
                ],
            )


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class FindNativeCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()

    def _find(self, path_dirs: list[Path], role: str = "codex") -> Path | None:
        path_value = os.pathsep.join(str(path_dir) for path_dir in path_dirs)
        with mock.patch.dict(os.environ, {"PATH": path_value}):
            return setup_cmd.find_native_cli(role)

    def _npm_dirs(self, name: str = "npm") -> tuple[Path, Path]:
        npm_dir = self.base / name
        npm_dir.mkdir(parents=True)
        shim = npm_dir / "codex.cmd"
        shim.write_text(
            "@echo off\n"
            'node "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\n',
            encoding="utf-8",
        )
        return npm_dir, npm_dir / "node_modules" / "@openai" / "codex"

    def _write_exe(self, exe: Path) -> Path:
        exe.parent.mkdir(parents=True, exist_ok=True)
        write_fake_x64_pe(exe)
        return exe

    def test_npm_codex_in_the_current_location(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        exe = self._write_exe(
            pkg
            / "node_modules"
            / "@openai"
            / "codex-win32-x64"
            / "vendor"
            / "x86_64-pc-windows-msvc"
            / "bin"
            / "codex.exe"
        )
        found = self._find([npm_dir])
        self.assertEqual(found, exe.resolve())

    def test_npm_codex_in_the_older_location(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        exe = self._write_exe(
            pkg / "vendor" / "x86_64-pc-windows-msvc" / "codex" / "codex.exe"
        )
        found = self._find([npm_dir])
        self.assertEqual(found, exe.resolve())

    def test_npm_codex_sorted_first_wins(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        first = self._write_exe(pkg / "a" / "codex.exe")
        self._write_exe(pkg / "b" / "codex.exe")
        found = self._find([npm_dir])
        self.assertEqual(found, first.resolve())

    def test_npm_codex_non_pe_is_skipped_for_the_next_one(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        bad = pkg / "a" / "codex.exe"
        bad.parent.mkdir(parents=True)
        bad.write_text("not a pe", encoding="utf-8")
        good = self._write_exe(pkg / "b" / "codex.exe")
        found = self._find([npm_dir])
        self.assertEqual(found, good.resolve())

    def test_npm_codex_with_only_a_non_pe_is_none(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        bad = pkg / "a" / "codex.exe"
        bad.parent.mkdir(parents=True)
        bad.write_text("not a pe", encoding="utf-8")
        found = self._find([npm_dir])
        self.assertIsNone(found)

    def test_npm_codex_pkg_without_any_exe_is_none(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        pkg.mkdir(parents=True)
        found = self._find([npm_dir])
        self.assertIsNone(found)

    def test_npm_without_node_modules_is_none(self) -> None:
        npm_dir, _pkg = self._npm_dirs()
        found = self._find([npm_dir])
        self.assertIsNone(found)

    def test_npm_tree_that_cannot_be_read_is_ignored(self) -> None:
        npm_dir, _pkg = self._npm_dirs()
        with mock.patch.object(Path, "rglob", side_effect=OSError("unreadable")):
            found = self._find([npm_dir])
        self.assertIsNone(found)

    def test_npm_tree_without_a_cmd_shim_is_not_searched(self) -> None:
        npm_dir = self.base / "npm"
        pkg = npm_dir / "node_modules" / "@openai" / "codex"
        self._write_exe(pkg / "a" / "codex.exe")
        found = self._find([npm_dir])
        self.assertIsNone(found)

    def test_exe_beside_the_shim_wins_over_npm(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        beside = self._write_exe(npm_dir / "codex.exe")
        self._write_exe(pkg / "a" / "codex.exe")
        found = self._find([npm_dir])
        self.assertEqual(found, beside.resolve())

    def test_exe_named_in_the_shim_wins_over_npm(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        other = self.base / "other"
        named = self._write_exe(other / "codex.exe")
        self._write_exe(pkg / "a" / "codex.exe")
        shim = npm_dir / "codex.cmd"
        shim.write_text(
            'node "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\n'
            f'"{named}" %*\n',
            encoding="utf-8",
        )
        found = self._find([npm_dir])
        self.assertEqual(found, named.resolve())

    def test_exe_on_the_path_wins_over_npm(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        first_dir = self.base / "first"
        first = self._write_exe(first_dir / "codex.exe")
        self._write_exe(pkg / "a" / "codex.exe")
        found = self._find([first_dir, npm_dir])
        self.assertEqual(found, first.resolve())

    def test_claude_does_not_search_the_npm_tree(self) -> None:
        npm_dir, pkg = self._npm_dirs()
        shim = npm_dir / "claude.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        self._write_exe(pkg / "a" / "claude.exe")
        found = self._find([npm_dir], role="claude")
        self.assertIsNone(found)

    def test_exe_beside_the_cmd_shim(self) -> None:
        shim_dir = self.base / "shim"
        shim_dir.mkdir()
        exe = shim_dir / "codex.exe"
        write_fake_x64_pe(exe)
        shim = shim_dir / "codex.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        found = self._find([shim_dir])
        self.assertEqual(found, exe.resolve())

    def test_exe_named_inside_the_shim_text(self) -> None:
        shim_dir = self.base / "shim"
        shim_dir.mkdir()
        other = self.base / "other"
        other.mkdir()
        exe = other / "codex.exe"
        write_fake_x64_pe(exe)
        shim = shim_dir / "codex.cmd"
        shim.write_text(f'@echo off\n"{exe}" %*\n', encoding="utf-8")
        found = self._find([shim_dir])
        self.assertEqual(found, exe.resolve())

    def test_non_pe_candidate_is_skipped_for_the_next_one(self) -> None:
        bad = self.base / "bad" / "claude.exe"
        bad.parent.mkdir()
        bad.write_text("not a pe", encoding="utf-8")
        good_dir = self.base / "good"
        good_dir.mkdir()
        good = good_dir / "claude.exe"
        write_fake_x64_pe(good)
        shim = good_dir / "claude.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        found = self._find([bad.parent, good_dir], role="claude")
        self.assertEqual(found, good.resolve())

    def test_exe_on_the_path_wins_over_the_shim(self) -> None:
        first_dir = self.base / "first"
        first_dir.mkdir()
        first = first_dir / "codex.exe"
        write_fake_x64_pe(first)
        shim_dir = self.base / "shim"
        shim_dir.mkdir()
        second = shim_dir / "codex.exe"
        write_fake_x64_pe(second)
        shim = shim_dir / "codex.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        found = self._find([first_dir, shim_dir])
        self.assertEqual(found, first.resolve())

    def test_exe_in_the_current_folder_is_not_found(self) -> None:
        current = self.base / "current"
        current.mkdir()
        write_fake_x64_pe(current / "codex.exe")
        empty = self.base / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            self.addCleanup(os.chdir, os.getcwd())
            os.chdir(current)
            self.assertIsNotNone(shutil.which("codex.exe"))
            found = self._find([empty])
        self.assertIsNone(found)

    def test_cmd_in_the_current_folder_is_not_found(self) -> None:
        current = self.base / "current"
        current.mkdir()
        other = self.base / "other"
        other.mkdir()
        exe = other / "codex.exe"
        write_fake_x64_pe(exe)
        shim = current / "codex.cmd"
        shim.write_text(f'@echo off\n"{exe}" %*\n', encoding="utf-8")
        empty = self.base / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            self.addCleanup(os.chdir, os.getcwd())
            os.chdir(current)
            self.assertIsNotNone(shutil.which("codex.cmd"))
            found = self._find([empty])
        self.assertIsNone(found)

    def test_relative_path_entry_is_not_searched(self) -> None:
        current = self.base / "current"
        current.mkdir()
        write_fake_x64_pe(current / "codex.exe")
        empty = self.base / "empty"
        empty.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(current)
        found = self._find([Path("."), empty])
        self.assertIsNone(found)


class PolicyMissingFolderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.folder = self.base / "MissingMod"
        self.policy_path = self.base / "launcher-policy.json"
        self.policy_path.write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "mod": "ExampleMod",
                            "dev_root": {"path": str(self.folder)},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.policy = {"path": str(self.policy_path)}

    def test_a_missing_folder_is_still_reported(self) -> None:
        self.assertEqual(
            setup_cmd._policy_missing_folder(self.policy),
            ("ExampleMod", str(self.folder)),
        )

    def test_a_permission_error_does_not_make_the_folder_missing(self) -> None:
        with mock.patch.object(
            setup_cmd.os, "stat", side_effect=PermissionError(13, "denied")
        ):
            self.assertIsNone(setup_cmd._policy_missing_folder(self.policy))
        with mock.patch.object(
            setup_cmd.os.path, "exists", side_effect=PermissionError(13, "denied")
        ):
            self.assertIsNone(setup_cmd._policy_missing_folder(self.policy))

    def test_another_error_still_reports_the_folder_as_missing(self) -> None:
        with mock.patch.object(
            setup_cmd.os, "stat", side_effect=OSError(5, "other")
        ):
            self.assertEqual(
                setup_cmd._policy_missing_folder(self.policy),
                ("ExampleMod", str(self.folder)),
            )


class RegistrationProbeFailedRemedyTest(unittest.TestCase):
    """The probe remedy names both causes and the exact commands install_mcp runs."""

    def test_remedy_names_the_silent_cli_and_the_foreign_entry(self) -> None:
        remedy = setup_cmd._PHASE_TWO_REMEDIES["registration_probe_failed"]
        self.assertIn("did not answer", remedy)
        self.assertIn("something that dayz-mcp did not write", remedy)
        self.assertIn("claude mcp remove -s user dayz-mcp", remedy)
        self.assertIn("codex mcp remove dayz-mcp", remedy)

    def test_the_removal_commands_match_install_mcp(self) -> None:
        remedy = setup_cmd._PHASE_TWO_REMEDIES["registration_probe_failed"]
        self.assertIn(install_mcp._remove_registration_command("claude", "dayz-mcp"), remedy)
        self.assertIn(install_mcp._remove_registration_command("codex", "dayz-mcp"), remedy)


if __name__ == "__main__":
    unittest.main()

