"""Ticket 688d step 3: setup safe -- remedies everywhere, rollback without
data loss, CLI config home guard, packaged shell refusal and CLAUDE_CONFIG_DIR.

All offline: the Claude and Codex CLIs are FakeClientRunner, which edits the
config files it resolves itself, never the real user's files.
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
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from dayz_mcp import setup_cmd
from dayz_mcp.server_cli import InstanceSelectionError, reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe
from tests.setup_safe_helpers import FakeClientRunner

PREVIOUS_CODEX_CONFIG = (
    "[mcp_servers.dayz-mcp]\n"
    'command = "C:\\\\old\\\\venv\\\\Scripts\\\\python.exe"\n'
    'args = ["-m", "dayz_mcp", "--client", "--port", "8765"]\n'
    "tool_timeout_sec = 604800\n"
    "startup_timeout_sec = 45\n"
)

# Every error code dayz-mcp setup --json can print in its error/missing payload.
SETUP_ERROR_CODES = (
    # phase 1
    "not_installed_from_wheel",
    "packaged_shell_unsupported",
    "port_out_of_range",
    "invalid_instance_token",
    "invalid_game_path",
    "instance_context_conflict",
    "instance_environment_conflict",
    "steam_missing",
    "dayz_missing",
    "workshop_item_missing",
    "profiles_missing",
    "version_json_missing",
    "version_json_invalid",
    "workshop_item_unreadable",
    "halves_mismatch",
    "codex_home_unsupported",
    "claude_config_dir_unsupported",
    "client_home_mismatch",
    "client_home_unverifiable",
    "installer_cli_missing",
    # installer / host_config errors surfaced from phase 2
    "ambiguous_claude_registration",
    "ambiguous_codex_dayz_mcp",
    "ambiguous_codex_timeout",
    "config_write_failed",
    "daemon_provenance_conflict",
    "daemon_provenance_incomplete",
    "daemon_provenance_unavailable",
    "empty_keyfile",
    "installer_cli_byte_drift",
    "installer_cli_hash_drift",
    "installer_cli_manifest_missing",
    "installer_cli_not_elf",
    "installer_cli_not_executable",
    "installer_cli_not_native_exe",
    "installer_cli_not_native_regular_file",
    "installer_cli_not_native_x64_pe",
    "installer_cli_not_pe",
    "installer_cli_path_not_absolute",
    "installer_cli_path_not_absolute_exe",
    "installer_cli_path_not_canonical",
    "installer_cli_probe_timeout",
    "installer_cli_role_path_mismatch",
    "installer_cli_unreadable",
    "installer_no_clients",
    "installer_source_incomplete",
    "invalid_claude_config",
    "invalid_claude_registration",
    "invalid_claude_registration_args",
    "invalid_claude_registration_command",
    "invalid_claude_target",
    "invalid_client_platform",
    "invalid_codex_config",
    "invalid_codex_registration",
    "invalid_codex_target",
    "invalid_host_config_contract",
    "invalid_installer_cli_arguments",
    "invalid_installer_cli_manifest",
    "invalid_installer_not_found_fixture",
    "invalid_registration_cli_result",
    "invalid_registration_contract",
    "invalid_registration_lock_timeout",
    "invalid_registration_name",
    "invalid_registration_provider_contract",
    "invalid_registration_role",
    "invalid_registration_spec",
    "key_generation_failed",
    "keyfile_path_invalid",
    "keyfile_permissions_unsafe",
    "keyfile_unreadable",
    "keyfile_write_failed",
    "local_app_data_missing",
    "missing_claude_dayz_mcp",
    "missing_codex_dayz_mcp",
    "invalid_psutil_vendor_manifest",
    "posix_required",
    "psutil_vendor_contract_drift",
    "psutil_vendor_wheel_byte_drift",
    "psutil_vendor_wheel_hash_drift",
    "psutil_vendor_wheel_missing",
    "python_executable_missing",
    "python_executable_not_executable",
    "python_path_not_canonical",
    "python_path_not_exact",
    "windows_required",
    "registration_add_failed",
    "registration_busy",
    "registration_config_busy",
    "registration_config_concurrent_edit",
    "registration_config_drift",
    "registration_config_io_failed",
    "registration_config_paths_conflict",
    "registration_config_read_failed",
    "registration_config_rollback_conflict",
    "registration_config_rollback_failed",
    "registration_config_transaction_failed",
    "registration_config_verify_failed",
    "registration_config_write_failed",
    "registration_journal_acl_failed",
    "registration_journal_cleanup_failed",
    "registration_journal_invalid",
    "registration_journal_owner_mismatch",
    "registration_journal_unavailable",
    "registration_journal_write_failed",
    "registration_preserved_foreign_edit",
    "registration_probe_ambiguous",
    "registration_probe_failed",
    "registration_recovery_conflict",
    "registration_recovery_restore_failed",
    "registration_remove_failed",
    "registration_rollback_conflict",
    "registration_rollback_config_conflict",
    "registration_rollback_config_write_failed",
    "registration_rollback_failed",
    "registration_rollback_preserved_foreign_edit",
    "registration_rollback_verify_failed",
    "registration_transaction_failed",
    "registration_verify_mismatch",
    "relative_host_journal_root",
    "relative_journal_root",
    "required_command_failed",
    "runs_backup_gate_failed",
    "runs_backup_gate_invalid",
    "runs_backup_gate_invalid_output",
    "runs_backup_gate_missing",
    "runtime_install_result_invalid",
    "unsupported_claude_registration",
    "unsupported_codex_registration",
    "installer_failed",
)


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class SetupSafeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.local_appdata = self.base / "LocalAppData"
        self.local_appdata.mkdir()
        self.state = self.local_appdata / "DayZ_MCP"
        self.home = self.base / "home"
        (self.home / ".codex").mkdir(parents=True)
        self.claude_config = self.home / ".claude.json"
        self.codex_config = self.home / ".codex" / "config.toml"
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
        self.dayz = self.base / "DayZ"
        self.dayz.mkdir()
        (self.dayz / "DayZ_x64.exe").write_bytes(b"dayz")
        self.item = self.base / "WorkshopItem"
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
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local_appdata),
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "PATH": str(self.cli_dir),
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(reset_instance_context_for_tests)
        for patcher in (
            mock.patch.object(setup_cmd, "installed_venv_root", return_value=self.venv_root),
            mock.patch.object(setup_cmd, "_wheel_version_path", return_value=self.wheel_version_file),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self._patch_guard("_windows_known_profile", return_value=self.home)
        self._patch_guard("_in_packaged_process", return_value=False)

    def _patch_guard(self, name: str, **kwargs: object) -> None:
        if hasattr(setup_cmd, name):
            patcher = mock.patch.object(setup_cmd, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_setup(
        self,
        *,
        runner: FakeClientRunner | None = None,
        args: list[str] | None = None,
    ) -> tuple[int, dict[str, object], str]:
        if args is None:
            args = [
                "--json",
                "--dayz",
                str(self.dayz),
                "--item",
                str(self.item),
                "--claude-exe",
                str(self.claude_exe),
                "--codex-exe",
                str(self.codex_exe),
            ]
        if runner is None:
            runner = FakeClientRunner(self.claude_config, self.codex_config)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = setup_cmd.main(
                args,
                runner=runner,  # type: ignore[arg-type]
                registry=lambda *_args: None,
                token_factory=lambda: "test-key-123",
            )
        text = buffer.getvalue()
        return code, json.loads(text), text

    def assert_no_state_writes(self) -> None:
        self.assertEqual(list(self.local_appdata.rglob("*")), [])

    # -- point 2: rollback keeps the user's entry byte for byte ------------
    def _failing_runner(self) -> FakeClientRunner:
        self.codex_config.write_bytes(PREVIOUS_CODEX_CONFIG.encode("utf-8"))
        return FakeClientRunner(
            self.claude_config, self.codex_config, fail_next_codex_add=True
        )

    def test_failed_registration_carries_a_remedy(self) -> None:
        runner = self._failing_runner()
        code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "registration_transaction_failed")
        remedy = payload["error"].get("remedy", "")
        self.assertIsInstance(remedy, str)
        self.assertTrue(remedy.strip())

    def test_rollback_restores_previous_codex_entry_byte_identical(self) -> None:
        runner = self._failing_runner()
        before = self.codex_config.read_bytes()
        code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        after = self.codex_config.read_bytes()
        self.assertEqual(
            after,
            before,
            "rollback rewrote the user's previous dayz-mcp entry with fewer keys:\n"
            + after.decode("utf-8"),
        )

    def test_rollback_snapshot_refuses_a_foreign_edit_outside_the_entry(self) -> None:
        import install_mcp as installer

        snapshot = (
            "model = \"o4\"\n"
            "[mcp_servers.dayz-mcp]\n"
            'command = "C:\\\\old\\\\python.exe"\n'
            'args = ["-m", "dayz_mcp"]\n'
            "tool_timeout_sec = 604800\n"
        ).encode("utf-8")
        # Rollback's re-add dropped the key; another program also changed a
        # different section of the same file in the meantime.
        current = (
            "model = \"gpt-5\"\n"
            "[mcp_servers.dayz-mcp]\n"
            'command = "C:\\\\old\\\\python.exe"\n'
            'args = ["-m", "dayz_mcp"]\n'
        ).encode("utf-8")
        self.codex_config.write_bytes(current)
        with self.assertRaises(installer.RegistrationRollbackError) as raised:
            installer._restore_host_config_snapshot(
                self.codex_config, "CODEX", snapshot, "dayz-mcp"
            )
        self.assertEqual(
            str(raised.exception), "registration_rollback_config_conflict"
        )
        self.assertTrue(str(getattr(raised.exception, "remedy", "")).strip())
        self.assertEqual(self.codex_config.read_bytes(), current)

    # -- point 3: every error code carries a remedy -------------------------
    def test_instance_selection_error_carries_remedy(self) -> None:
        with mock.patch.object(
            setup_cmd,
            "reject_conflicting_environment",
            side_effect=InstanceSelectionError("instance_environment_conflict"),
        ):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "instance_environment_conflict")
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())

    def test_every_phase_two_error_code_gets_a_remedy(self) -> None:
        for error_code in SETUP_ERROR_CODES:
            with self.subTest(code=error_code):
                failure = install_mcp.InstallerContractError(error_code)
                with mock.patch.object(
                    install_mcp, "pin_installer_clis", side_effect=failure
                ):
                    code, payload, _text = self.run_setup()
                self.assertEqual(code, 2)
                self.assertEqual(payload["error"]["code"], error_code)
                remedy = payload["error"].get("remedy")
                self.assertIsInstance(remedy, str, error_code)
                self.assertTrue(remedy.strip(), error_code)

    def test_journal_error_remedy_names_the_journal_path(self) -> None:
        for error_code in (
            "registration_transaction_failed",
            "registration_config_transaction_failed",
            "registration_rollback_failed",
            "registration_config_rollback_failed",
            "registration_config_rollback_conflict",
            "registration_recovery_conflict",
        ):
            with self.subTest(code=error_code):
                failure = install_mcp.InstallerContractError(error_code)
                with mock.patch.object(
                    install_mcp, "pin_installer_clis", side_effect=failure
                ):
                    _code, payload, _text = self.run_setup()
                remedy = str(payload["error"].get("remedy", ""))
                self.assertIn("%LOCALAPPDATA%\\DayZ_MCP\\", remedy, error_code)

    # -- point 4: codex writes where setup and the daemon read --------------
    def test_refuses_when_userprofile_differs_from_the_real_profile(self) -> None:
        if not hasattr(setup_cmd, "_windows_known_profile"):
            self.fail("setup does not verify the CLI config home")
        real_profile = self.base / "RealProfile"
        real_profile.mkdir()
        with mock.patch.object(
            setup_cmd, "_windows_known_profile", return_value=real_profile
        ):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        codes = [item["code"] for item in payload["missing"]]  # type: ignore[index]
        self.assertIn("client_home_mismatch", codes)
        problem = next(
            item for item in payload["missing"] if item["code"] == "client_home_mismatch"  # type: ignore[index]
        )
        self.assertTrue(str(problem.get("remedy", "")).strip())
        self.assert_no_state_writes()

    def test_refuses_when_the_real_profile_cannot_be_resolved(self) -> None:
        if not hasattr(setup_cmd, "_windows_known_profile"):
            self.fail("setup does not verify the CLI config home")
        with mock.patch.object(setup_cmd, "_windows_known_profile", return_value=None):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        codes = [item["code"] for item in payload["missing"]]  # type: ignore[index]
        self.assertIn("client_home_unverifiable", codes)
        self.assert_no_state_writes()

    def test_profile_matching_home_allows_registration(self) -> None:
        code, payload, _text = self.run_setup()
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])

    # -- point 5: packaged (virtualized) shell ------------------------------
    def test_refuses_a_packaged_shell(self) -> None:
        if not hasattr(setup_cmd, "_in_packaged_process"):
            self.fail("setup does not detect a packaged shell")
        with mock.patch.object(setup_cmd, "_in_packaged_process", return_value=True):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        problem = payload["error"]  # type: ignore[assignment]
        self.assertEqual(problem["code"], "packaged_shell_unsupported")  # type: ignore[index]
        self.assertTrue(str(problem.get("remedy", "")).strip())  # type: ignore[union-attr]
        self.assert_no_state_writes()

    def test_allow_packaged_shell_option_overrides_the_refusal(self) -> None:
        if not hasattr(setup_cmd, "_in_packaged_process"):
            self.fail("setup does not detect a packaged shell")
        args = [
            "--json",
            "--allow-packaged-shell",
            "--dayz",
            str(self.dayz),
            "--item",
            str(self.item),
            "--claude-exe",
            str(self.claude_exe),
            "--codex-exe",
            str(self.codex_exe),
        ]
        with mock.patch.object(setup_cmd, "_in_packaged_process", return_value=True):
            code, payload, _text = self.run_setup(args=args)
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])

    # -- point 6: CLAUDE_CONFIG_DIR ----------------------------------------
    def test_reject_claude_config_dir_unsupported(self) -> None:
        elsewhere = self.base / "elsewhere" / ".claude"
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(elsewhere)}):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        codes = [item["code"] for item in payload["missing"]]  # type: ignore[index]
        self.assertIn("claude_config_dir_unsupported", codes)
        problem = next(
            item
            for item in payload["missing"]  # type: ignore[index]
            if item["code"] == "claude_config_dir_unsupported"
        )
        self.assertEqual(problem["path"], str(elsewhere))
        self.assertTrue(str(problem.get("remedy", "")).strip())
        self.assert_no_state_writes()

    def test_claude_config_dir_at_default_passes(self) -> None:
        value = str(self.home / ".claude").upper()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": value}):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])


if __name__ == "__main__":
    unittest.main()
