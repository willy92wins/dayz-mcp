"""Ticket 688d step 6: setup prints the stdio_entry for generic MCP clients.

All offline and deterministic: fake x64 PEs, temporary %LOCALAPPDATA%, fake
registry and an injected registration transaction. Nothing here touches the
real machine's Steam, DayZ, client configs or daemon authority record.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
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
from dayz_mcp import host_config, setup_cmd
from dayz_mcp.server_cli import parse_server_tail_silent, reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe

FAKE_KEY = "fake-secret-key-688d-step-6"


def _completed(returncode: int, stdout: str, stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: object, **_kwargs: object) -> SimpleNamespace:
        command = [str(part) for part in argv]  # type: ignore[arg-type]
        self.calls.append(command)
        if any(part.endswith("p0s_gate.py") for part in command):
            return _completed(0, '{"source_absent":true,"status":"verified"}\n', "")
        name = Path(command[0]).name.casefold()
        if name == "claude.exe":
            return _completed(
                1,
                "",
                'No MCP server named "p0s-absent-fixture-do-not-create". Run `claude mcp add` to add one.\n',
            )
        if name == "codex.exe":
            return _completed(
                1,
                "",
                "Error: No MCP server named 'p0s-absent-fixture-do-not-create' found.\n",
            )
        raise AssertionError(f"unexpected runner command: {command!r}")


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class SetupStdioEntryTest(unittest.TestCase):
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
        (self.item / "VERSION.json").write_text(
            json.dumps({"version": "1.6", "pbo_sha256": self.pbo_sha}),
            encoding="utf-8",
        )
        self.wheel_version_file = self.base / "wheel_VERSION.json"
        self.wheel_version_file.write_text(
            json.dumps({"version": "1.6", "pbo_sha256": self.pbo_sha}),
            encoding="utf-8",
        )
        self.program_files_x86 = self.base / "ProgramFilesX86"
        self.program_files = self.base / "ProgramFiles"
        self.program_files_x86.mkdir()
        self.program_files.mkdir()

        self.runner = FakeRunner()
        self.register_calls: list[dict[str, object]] = []
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local_appdata),
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "PATH": str(self.cli_dir),
                "ProgramFiles(x86)": str(self.program_files_x86),
                "ProgramFiles": str(self.program_files),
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
            mock.patch.object(setup_cmd, "_windows_known_profile", return_value=self.home),
            mock.patch.object(setup_cmd, "_in_packaged_process", return_value=False),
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

    def fake_registry(self, hive: str, subkey: str, value: str) -> str | None:
        if (hive, subkey, value) == setup_cmd.dayz_tools_paths.REGISTRY_STEAM_KEYS[0]:
            return str(self.steam)
        return None

    def run_setup(
        self,
        args: list[str] | None = None,
        *,
        token_factory: object = None,
    ) -> tuple[int, dict[str, object], str]:
        factory = (lambda: FAKE_KEY) if token_factory is None else token_factory
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = setup_cmd.main(
                ["--json", "--claude-exe", str(self.claude_exe), "--codex-exe", str(self.codex_exe)]
                + ([] if args is None else args),
                runner=self.runner,  # type: ignore[arg-type]
                registry=self.fake_registry,  # type: ignore[arg-type]
                token_factory=factory,  # type: ignore[arg-type]
                launcher_probe=lambda: False,  # type: ignore[arg-type]
            )
        text = buffer.getvalue()
        return code, json.loads(text), text

    def keyfile(self) -> Path:
        return self.state / "dayz_mcp.key"

    def test_success_stdio_entry_matches_the_registered_claude_args(self) -> None:
        code, payload, _text = self.run_setup()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        entry = payload["stdio_entry"]
        self.assertEqual(set(entry), {"name", "command", "args", "mcpServers"})
        self.assertEqual(entry["name"], "dayz-mcp")
        self.assertEqual(entry["command"], str(self.venv_python))
        self.assertIsInstance(entry["args"], list)
        self.assertTrue(all(isinstance(part, str) for part in entry["args"]))
        # The registration the runner really received for the claude role.
        desired = self.register_calls[0]["desired"]
        self.assertIsInstance(desired, dict)
        claude_spec = desired["CLAUDE"]
        self.assertEqual(entry["args"], list(claude_spec.arguments))
        self.assertEqual(entry["command"], str(claude_spec.command))
        self.assertEqual(
            entry["mcpServers"],
            {"dayz-mcp": {"command": str(self.venv_python), "args": list(claude_spec.arguments)}},
        )
        self.assertNotIn("env", entry["mcpServers"]["dayz-mcp"])
        platform_index = entry["args"].index("--client-platform")
        self.assertEqual(entry["args"][platform_index + 1], "claude")

    def test_codex_only_entry_uses_the_registered_codex_args(self) -> None:
        code, payload, _text = self.run_setup(
            ["--clients", "codex", "--codex-exe", str(self.codex_exe)]
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["registered"], ["codex"])
        entry = payload["stdio_entry"]
        desired = self.register_calls[0]["desired"]
        self.assertEqual(list(desired), ["CODEX"])
        codex_spec = desired["CODEX"]
        self.assertEqual(entry["args"], list(codex_spec.arguments))
        platform_index = entry["args"].index("--client-platform")
        self.assertEqual(entry["args"][platform_index + 1], "codex")
        self.assertEqual(
            entry["mcpServers"], {"dayz-mcp": {"command": str(self.venv_python), "args": list(codex_spec.arguments)}}
        )

    def test_stdio_entry_args_are_accepted_by_the_server_and_the_daemon_authority(self) -> None:
        _code, payload, _text = self.run_setup()
        entry = payload["stdio_entry"]
        self.assertEqual(entry["args"][:2], ["-m", "dayz_mcp"])
        parsed = parse_server_tail_silent(list(entry["args"][2:]))
        self.assertEqual(parsed.status, "parsed")
        namespace = parsed.namespace
        self.assertIsNotNone(namespace)
        self.assertEqual(namespace.mode, "client")
        self.assertEqual(namespace.client_platform, "claude")
        # The same validation the daemon authority record applies to a
        # registration: the emitted argv passes it for the platform used.
        record = host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=("claude",),
            launch_executable=self.venv_python,
            client_args={"claude": tuple(entry["args"])},
        )
        self.assertEqual(record["clients"], ["claude"])
        self.assertEqual(record["daemon"]["launch_executable"], str(self.venv_python.resolve()))
        self.assertTrue(
            host_config.daemon_authority_matches_record(
                record,
                launch_executable=str(self.venv_python),
                port=payload["port"],
                keyfile=str(self.keyfile()),
                idle_timeout_s=1800.0,
                require_version=True,
            )
        )

    def test_success_output_never_carries_the_key_or_the_keyfile_content(self) -> None:
        code, payload, text = self.run_setup()
        self.assertEqual(code, 0, payload)
        keyfile = self.keyfile()
        self.assertEqual(keyfile.read_text(encoding="ascii"), FAKE_KEY + "\n")
        entry = payload["stdio_entry"]
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn(FAKE_KEY, json.dumps(entry))
        entry_text = json.dumps(entry)
        self.assertNotIn(keyfile.read_text(encoding="ascii").strip(), entry_text)
        # The keyfile path is allowed (and needed) in the args; the key is not.
        keyfile_index = entry["args"].index("--keyfile")
        self.assertEqual(entry["args"][keyfile_index + 1], str(keyfile))
        self.assertNotIn("--key", entry["args"])
        self.assertEqual(
            entry["mcpServers"]["dayz-mcp"]["args"], entry["args"]
        )

    def test_entry_only_carries_tokens_the_registered_entry_already_has(self) -> None:
        code, payload, _text = self.run_setup()
        self.assertEqual(code, 0, payload)
        entry = payload["stdio_entry"]
        self.assertNotIn("--instance", entry["args"])
        desired = self.register_calls[-1]["desired"]
        self.assertEqual(entry["args"], list(desired["CLAUDE"].arguments))
        # A named instance is in the registered entry, so it may appear.
        code, payload, _text = self.run_setup(["--instance", "box"])
        self.assertEqual(code, 0, payload)
        entry = payload["stdio_entry"]
        self.assertEqual(entry["name"], "dayz-mcp-box")
        self.assertEqual(
            entry["mcpServers"]["dayz-mcp-box"]["args"], entry["args"]
        )
        instance_index = entry["args"].index("--instance")
        self.assertEqual(entry["args"][instance_index + 1], "box")
        desired = self.register_calls[-1]["desired"]
        self.assertEqual(entry["args"], list(desired["CLAUDE"].arguments))

    def test_success_keeps_ok_exit_code_and_every_other_key(self) -> None:
        code, payload, text = self.run_setup()
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            set(payload),
            {
                "client_profiles_arg",
                "dayz_test_run",
                "item",
                "keyfile",
                "missing",
                "mod_arg",
                "ok",
                "port",
                "python",
                "registered",
                "server_name",
                "server_profiles_arg",
                "stdio_entry",
                "version",
            },
        )
        self.assertEqual(text, json.dumps(payload, sort_keys=True) + "\n")

    def test_error_payloads_never_carry_stdio_entry(self) -> None:
        failure = install_mcp.InstallerExecutionError("pin_step_failed")
        failure.remedy = "close the client CLIs, then run dayz-mcp setup --json again"
        with mock.patch.object(install_mcp, "pin_installer_clis", side_effect=failure):
            code, payload, text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "pin_step_failed")
        self.assertNotIn("stdio_entry", payload)
        self.assertNotIn("stdio_entry", text)
        # A phase-1 rejection too.
        code, payload, text = self.run_setup(["--dayz", str(self.base / "missing-dayz")])
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertNotIn("stdio_entry", payload)
        self.assertNotIn("stdio_entry", text)


class SetupStdioEntryDocsTest(unittest.TestCase):
    def test_guides_and_changelog_describe_stdio_entry_and_the_client_requirement(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        for name in ("QUICKSTART.md", "llms-install.md", "CHANGELOG.md"):
            with self.subTest(doc=name):
                body = (repo / name).read_text(encoding="utf-8")
                self.assertIn("stdio_entry", body)
        for name in ("QUICKSTART.md", "llms-install.md"):
            with self.subTest(doc=name):
                body = (repo / name).read_text(encoding="utf-8")
                self.assertIn("mcpServers", body)
                self.assertIn("installer_no_clients", body)


if __name__ == "__main__":
    unittest.main()
