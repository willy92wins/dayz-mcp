"""Ticket 688d step 3: setup safe -- remedies everywhere, rollback without
data loss, CLI config home guard, packaged shell refusal and CLAUDE_CONFIG_DIR.

All offline: the Claude and Codex CLIs are FakeClientRunner, which edits the
config files it resolves itself, never the real user's files.
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from dayz_mcp import setup_cmd
from dayz_mcp.host_config import HostConfigError
from dayz_mcp.identity_migration import listener_present
from dayz_mcp.server_cli import InstanceSelectionError, reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe
from tests.setup_safe_helpers import FakeClientRunner, completed
from tests._tiers import slow_test

# Error codes that host_config.py raises as HostConfigError (not as an
# installer contract/execution error); setup --json must still print them.
HOST_CONFIG_ERROR_CODES = frozenset(
    {
        "ambiguous_codex_dayz_mcp",
        "ambiguous_codex_timeout",
        "daemon_authority_acl_failed",
        "daemon_authority_write_failed",
        "daemon_provenance_conflict",
        "daemon_provenance_incomplete",
        "daemon_provenance_unavailable",
        "invalid_claude_config",
        "invalid_claude_target",
        "invalid_codex_config",
        "invalid_codex_target",
        "local_app_data_missing",
        "missing_claude_dayz_mcp",
        "missing_codex_dayz_mcp",
        "posix_required",
        "windows_required",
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
        "registration_journal_acl_failed",
        "registration_journal_cleanup_failed",
        "registration_journal_invalid",
        "registration_journal_write_failed",
        "registration_recovery_conflict",
        "registration_recovery_restore_failed",
    }
)

ROLLBACK_ERROR_CODES = frozenset(
    {
        "registration_rollback_conflict",
        "registration_rollback_config_conflict",
        "registration_rollback_config_write_failed",
        "registration_rollback_failed",
        "registration_rollback_preserved_foreign_edit",
        "registration_rollback_verify_failed",
    }
)

EXECUTION_ERROR_CODES = frozenset(
    {
        "invalid_registration_cli_result",
        "registration_add_failed",
        "registration_busy",
        "registration_journal_invalid",
        "registration_journal_owner_mismatch",
        "registration_host_config_foreign_edit",
        "registration_preserved_foreign_edit",
        "registration_probe_ambiguous",
        "registration_probe_failed",
        "registration_recovery_conflict",
        "registration_remove_failed",
        "registration_transaction_failed",
        "registration_verify_mismatch",
        "required_command_failed",
        "runs_backup_gate_failed",
        "runs_backup_gate_invalid_output",
        "runtime_install_result_invalid",
    }
)


def real_failure_for_code(code: str) -> BaseException:
    """Raise the exception type the installer really uses for ``code``."""
    if code in HOST_CONFIG_ERROR_CODES:
        return HostConfigError(code)
    if code in ROLLBACK_ERROR_CODES:
        return install_mcp.RegistrationRollbackError(code)
    if code in EXECUTION_ERROR_CODES:
        return install_mcp.RegistrationTransactionError(code)
    if code == "installer_failed":
        return ValueError("unexpected failure")
    return install_mcp.InstallerContractError(code)


def short_path(path: Path) -> str:
    buffer = ctypes.create_unicode_buffer(1024)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    if length == 0 or length >= len(buffer):
        raise AssertionError(f"GetShortPathNameW failed for {path}")
    return buffer.value


class _FakePackageFunction:
    """Stands in for kernel32.GetCurrentPackageFullName."""

    def __init__(self, results: list[int], lengths: list[int] | None = None) -> None:
        self.results = list(results)
        self.lengths = list(lengths or [])
        self.calls = 0

    def __call__(self, length_pointer: object, buffer: object) -> int:
        index = self.calls
        self.calls += 1
        if index < len(self.lengths):
            length_pointer._obj.value = self.lengths[index]  # type: ignore[attr-defined]
        if index < len(self.results):
            return self.results[index]
        return self.results[-1]


class _FakeKernel32:
    def __init__(self, function: _FakePackageFunction) -> None:
        self.GetCurrentPackageFullName = function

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
    "daemon_authority_acl_failed",
    "daemon_authority_write_failed",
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
    "registration_host_config_foreign_edit",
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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def _listening(port: int):
    """A socket of the test listening on the port, like an open client's daemon."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    if exclusive is not None:
        listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
    try:
        listener.bind(("127.0.0.1", port))
        listener.listen(1)
        yield listener
    finally:
        listener.close()


@contextmanager
def _held_for_reading(path: Path):
    """A handle that lets others read the file but not write it, like a reader."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x1, None, 3, 0x80, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise AssertionError(f"CreateFileW failed: {ctypes.get_last_error()}")
    try:
        yield
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


class ListenerGateRunner(FakeClientRunner):
    """Gate that refuses like p0s_gate.py while a socket listens on the port."""

    def __call__(self, argv: object, **kwargs: object):
        command = [str(part) for part in argv]  # type: ignore[attr-defined]
        if any(part.endswith("p0s_gate.py") for part in command):
            self.calls.append(command)
            port = int(command[command.index("--port") + 1])
            if listener_present(port):
                return completed(2, '{"status": "rejected", "error": "listener_present"}\n')
            return completed(0, '{"source_absent":true,"status":"verified"}\n')
        return super().__call__(argv, **kwargs)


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
        self._real_in_packaged_process = setup_cmd._in_packaged_process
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
        previous = installer.RegistrationSpec(
            Path("C:\\old\\python.exe"), ("-m", "dayz_mcp")
        )
        self.codex_config.write_bytes(current)
        with self.assertRaises(installer.RegistrationRollbackError) as raised:
            installer._restore_host_config_snapshot(
                self.codex_config, "CODEX", snapshot, "dayz-mcp", previous
            )
        self.assertEqual(
            str(raised.exception), "registration_rollback_config_conflict"
        )
        self.assertTrue(str(getattr(raised.exception, "remedy", "")).strip())
        self.assertEqual(self.codex_config.read_bytes(), current)

    def test_rollback_conflict_in_one_role_still_restores_the_other(self) -> None:
        claude_before = {
            "numStartups": 1,
            "mcpServers": {
                "dayz-mcp": {
                    "type": "stdio",
                    "command": "C:\\old\\venv\\Scripts\\python.exe",
                    "args": ["-m", "dayz_mcp", "--client", "--port", "8765"],
                    "timeout": 604800000,
                }
            },
        }
        self.claude_config.write_text(
            json.dumps(claude_before, indent=2) + "\n", encoding="utf-8"
        )
        self.codex_config.write_bytes(PREVIOUS_CODEX_CONFIG.encode("utf-8"))
        codex_before = self.codex_config.read_bytes()

        def bump_num_startups() -> None:
            value = json.loads(self.claude_config.read_text(encoding="utf-8"))
            value["numStartups"] = 2
            self.claude_config.write_text(
                json.dumps(value, indent=2) + "\n", encoding="utf-8"
            )

        runner = FakeClientRunner(
            self.claude_config,
            self.codex_config,
            fail_next_codex_add=True,
            on_codex_add_failed=bump_num_startups,
        )
        code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(
            payload["error"]["code"], "registration_rollback_config_conflict"
        )
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())
        self.assertEqual(
            self.codex_config.read_bytes(),
            codex_before,
            "a conflict on the Claude config must not skip restoring the Codex one",
        )

    def test_rollback_snapshot_refuses_a_foreign_edit_inside_the_entry(self) -> None:
        installer = install_mcp
        snapshot = (
            'model = "o4"\n'
            "[mcp_servers.dayz-mcp]\n"
            'command = "C:\\\\old\\\\venv\\\\Scripts\\\\python.exe"\n'
            'args = ["-m", "dayz_mcp", "--client", "--port", "8765"]\n'
            "tool_timeout_sec = 604800\n"
        ).encode("utf-8")
        current = (
            'model = "o4"\n'
            "[mcp_servers.dayz-mcp]\n"
            'command = "C:\\\\foreign\\\\other.exe"\n'
            'args = ["--foreign"]\n'
            "enabled = false\n"
        ).encode("utf-8")
        previous = installer.RegistrationSpec(
            Path("C:\\old\\venv\\Scripts\\python.exe"),
            ("-m", "dayz_mcp", "--client", "--port", "8765"),
        )
        self.codex_config.write_bytes(current)
        with self.assertRaises(installer.RegistrationRollbackError) as raised:
            installer._restore_host_config_snapshot(
                self.codex_config, "CODEX", snapshot, "dayz-mcp", previous
            )
        self.assertEqual(
            str(raised.exception), "registration_rollback_config_conflict"
        )
        self.assertEqual(self.codex_config.read_bytes(), current)

    def test_rollback_snapshot_restores_when_the_entry_is_what_rollback_wrote(
        self,
    ) -> None:
        installer = install_mcp
        snapshot = (
            'model = "o4"\n'
            "[mcp_servers.dayz-mcp]\n"
            'command = "C:\\\\old\\\\venv\\\\Scripts\\\\python.exe"\n'
            'args = ["-m", "dayz_mcp", "--client", "--port", "8765"]\n'
            "tool_timeout_sec = 604800\n"
        ).encode("utf-8")
        current = (
            'model = "o4"\n'
            "[mcp_servers.dayz-mcp]\n"
            'command = "C:\\\\old\\\\venv\\\\Scripts\\\\python.exe"\n'
            'args = ["-m", "dayz_mcp", "--client", "--port", "8765"]\n'
        ).encode("utf-8")
        previous = installer.RegistrationSpec(
            Path("C:\\old\\venv\\Scripts\\python.exe"),
            ("-m", "dayz_mcp", "--client", "--port", "8765"),
        )
        self.codex_config.write_bytes(current)
        installer._restore_host_config_snapshot(
            self.codex_config, "CODEX", snapshot, "dayz-mcp", previous
        )
        self.assertEqual(self.codex_config.read_bytes(), snapshot)

    def test_a_rerun_rollback_accepts_claude_env_and_pinned_timeouts(self) -> None:
        # Final review: the real Claude CLI writes "env": {} and our own
        # apply_host_timeouts pins the timeouts, so a rerun whose Codex add
        # fails must roll back cleanly and the next run must succeed.
        runner = FakeClientRunner(self.claude_config, self.codex_config)
        code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 0, payload)
        before = json.loads(self.claude_config.read_text(encoding="utf-8"))
        self.assertEqual(before["mcpServers"]["dayz-mcp"].get("env"), {})
        self.assertIn("timeout", before["mcpServers"]["dayz-mcp"])
        runner.fail_next_codex_add = True
        args = [
            "--json", "--dayz", str(self.dayz), "--item", str(self.item),
            "--claude-exe", str(self.claude_exe), "--codex-exe", str(self.codex_exe),
            "--port", "9999",
        ]
        code, payload, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "registration_transaction_failed", payload)
        after = json.loads(self.claude_config.read_text(encoding="utf-8"))
        self.assertEqual(after["mcpServers"]["dayz-mcp"], before["mcpServers"]["dayz-mcp"])
        code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 0, payload)

    def test_rollback_result_check_accepts_only_default_env_and_pinned_budgets(self) -> None:
        import install_mcp as installer

        previous = installer.RegistrationSpec(Path("C:\\p.exe"), ("-m", "dayz_mcp"))
        base = {"command": "C:\\p.exe", "args": ["-m", "dayz_mcp"]}
        ok = installer._entry_is_rollback_result
        self.assertTrue(ok("claude", {**base, "type": "stdio", "env": {}}, previous))
        self.assertTrue(ok("claude", {**base, "timeout": installer.CLAUDE_TIMEOUT_MS}, previous))
        self.assertTrue(ok("codex", {**base, "tool_timeout_sec": installer.CODEX_TIMEOUT_SECONDS}, previous))
        self.assertTrue(ok("codex", {**base, "tool_timeout_sec": float(installer.CODEX_TIMEOUT_SECONDS)}, previous))
        self.assertFalse(ok("claude", {**base, "env": {"A": "1"}}, previous))
        self.assertFalse(ok("claude", {**base, "timeout": 5}, previous))
        self.assertFalse(ok("claude", {**base, "timeout": True}, previous))
        self.assertFalse(ok("codex", {**base, "tool_timeout_sec": 60}, previous))
        self.assertFalse(ok("codex", {**base, "env": {}}, previous))
        self.assertFalse(ok("codex", {**base, "enabled": False}, previous))

    def test_recovery_restores_the_snapshot_before_releasing_the_journal(self) -> None:
        original = PREVIOUS_CODEX_CONFIG.encode("utf-8")
        self.codex_config.write_bytes(original)
        runner = FakeClientRunner(
            self.claude_config, self.codex_config, fail_next_codex_add=True
        )
        real_replace = os.replace
        failed = {"once": False}

        def flaky_replace(src: object, dst: object, *args: object, **kwargs: object) -> object:
            if not failed["once"] and os.path.normcase(
                os.path.abspath(str(dst))
            ) == os.path.normcase(os.path.abspath(str(self.codex_config))):
                failed["once"] = True
                raise PermissionError("config briefly locked")
            return real_replace(src, dst, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(install_mcp.os, "replace", side_effect=flaky_replace):
            code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(
            payload["error"]["code"], "registration_rollback_config_write_failed"
        )
        journal = self.state / "registration-transaction" / "dayz-mcp"
        self.assertTrue(journal.is_dir())
        self.assertTrue(
            any(entry.name.startswith("config-snapshot-") for entry in journal.iterdir())
        )
        runner.fail_next_codex_add = True
        code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "registration_transaction_failed")
        after = self.codex_config.read_bytes()
        self.assertIn(b"tool_timeout_sec = 604800", after)
        self.assertIn(b"startup_timeout_sec = 45", after)
        self.assertEqual(after, original)

    # -- point 2: Windows junctions and 8.3 short paths ---------------------
    @slow_test
    def test_profile_junction_to_the_same_target_allows_registration(self) -> None:
        real = self.base / "RealTargetProfile"
        (real / ".codex").mkdir(parents=True)
        (real / ".claude").mkdir()
        junction = self.base / "JunctionProfile"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        runner = FakeClientRunner(
            junction / ".claude.json", junction / ".codex" / "config.toml"
        )
        with mock.patch.object(
            setup_cmd, "_windows_known_profile", return_value=real.resolve()
        ), mock.patch.dict(
            os.environ,
            {"USERPROFILE": str(junction), "HOME": str(junction)},
        ):
            code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])

    def test_profile_short_path_matches_the_real_profile(self) -> None:
        real = self.base / "RealTargetProfileLong"
        (real / ".codex").mkdir(parents=True)
        (real / ".claude").mkdir()
        short = short_path(real)
        if os.path.normcase(short) == os.path.normcase(str(real.resolve())):
            self.skipTest("8.3 short names are disabled on this volume")
        runner = FakeClientRunner(
            Path(short) / ".claude.json", Path(short) / ".codex" / "config.toml"
        )
        with mock.patch.object(
            setup_cmd, "_windows_known_profile", return_value=real.resolve()
        ), mock.patch.dict(
            os.environ, {"USERPROFILE": short, "HOME": short}
        ):
            code, payload, _text = self.run_setup(runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])

    def test_claude_config_dir_short_path_passes(self) -> None:
        (self.home / ".claude").mkdir(parents=True, exist_ok=True)
        short = short_path(self.home / ".claude")
        if os.path.normcase(short) == os.path.normcase(
            str((self.home / ".claude").resolve())
        ):
            self.skipTest("8.3 short names are disabled on this volume")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": short}):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])

    # -- point 3: packaged shell probe fails closed -------------------------
    def _call_packaged_probe(
        self, function: _FakePackageFunction
    ) -> bool | None:
        kernel = _FakeKernel32(function)
        with mock.patch("ctypes.WinDLL", return_value=kernel):
            return self._real_in_packaged_process()

    def test_packaged_probe_fails_closed_when_ctypes_fails(self) -> None:
        with mock.patch("ctypes.WinDLL", side_effect=OSError("kernel32 missing")):
            self.assertIsNone(self._real_in_packaged_process())

    def test_packaged_probe_denied_status_is_unverifiable(self) -> None:
        self.assertIsNone(self._call_packaged_probe(_FakePackageFunction([5])))

    def test_packaged_probe_insufficient_buffer_twice_is_unverifiable(self) -> None:
        function = _FakePackageFunction([122, 122], lengths=[32])
        self.assertIsNone(self._call_packaged_probe(function))

    def test_packaged_probe_clear_answers_are_still_bool(self) -> None:
        self.assertFalse(
            self._call_packaged_probe(_FakePackageFunction([15700]))
        )
        self.assertTrue(self._call_packaged_probe(_FakePackageFunction([0])))

    def test_denied_package_status_refuses_setup_with_its_own_code(self) -> None:
        kernel = _FakeKernel32(_FakePackageFunction([5]))
        with mock.patch.object(
            setup_cmd, "_in_packaged_process", self._real_in_packaged_process
        ), mock.patch("ctypes.WinDLL", return_value=kernel):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "packaged_shell_unverifiable")
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())
        self.assert_no_state_writes()

    def test_allow_packaged_shell_overrides_an_unverifiable_probe(self) -> None:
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
        with mock.patch.object(
            setup_cmd, "_in_packaged_process", return_value=None
        ):
            code, payload, _text = self.run_setup(args=args)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])

    # -- point 4: setup --json never prints a traceback ---------------------
    def test_host_config_journal_errors_become_json_with_remedy(self) -> None:
        host_journal = self.state / "host-config-transaction"
        host_journal.mkdir(parents=True)
        (host_journal / "manifest.json").write_bytes(b"NOT JSON{{{")
        code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "registration_journal_invalid")
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())

    def test_missing_localappdata_becomes_json_with_remedy(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("LOCALAPPDATA", None)
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "local_app_data_missing")
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())

    def test_missing_home_becomes_json_with_remedy(self) -> None:
        with mock.patch.dict(os.environ):
            for name in ("USERPROFILE", "HOME", "HOMEPATH", "HOMEDRIVE"):
                os.environ.pop(name, None)
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "client_home_unverifiable")
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())

    def test_any_unexpected_exception_becomes_json_with_remedy(self) -> None:
        with mock.patch.object(
            install_mcp, "pin_installer_clis", side_effect=KeyError("boom")
        ):
            code, payload, _text = self.run_setup()
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "installer_failed")
        self.assertTrue(str(payload["error"].get("remedy", "")).strip())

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

    @slow_test
    def test_every_phase_two_error_code_gets_a_remedy(self) -> None:
        for error_code in SETUP_ERROR_CODES:
            with self.subTest(code=error_code):
                # Each code is raised with the exception type the installer
                # really uses for it (HostConfigError, RegistrationRollbackError,
                # RegistrationTransactionError, InstallerContractError).
                failure = real_failure_for_code(error_code)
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
                failure = real_failure_for_code(error_code)
                with mock.patch.object(
                    install_mcp, "pin_installer_clis", side_effect=failure
                ):
                    _code, payload, _text = self.run_setup()
                remedy = str(payload["error"].get("remedy", ""))
                self.assertIn("%LOCALAPPDATA%\\DayZ_MCP\\", remedy, error_code)

    def test_phase_two_remedies_cover_every_code(self) -> None:
        self.assertIn("registration_would_drop_options", setup_cmd._PHASE_TWO_REMEDIES)
        for error_code in SETUP_ERROR_CODES:
            with self.subTest(code=error_code):
                remedy = setup_cmd._phase_two_remedy(error_code)
                self.assertTrue(remedy.strip(), error_code)

    def test_remedies_never_claim_the_previous_entry_was_not_rewritten(self) -> None:
        for remedy in (
            setup_cmd._phase_two_remedy("registration_rollback_config_conflict"),
            install_mcp._ROLLBACK_CONFIG_CONFLICT_REMEDY,
        ):
            lowered = remedy.lower()
            self.assertNotIn("not rewritten with fewer keys", lowered)
            self.assertIn("snapshot", lowered)

    def test_journal_deletion_remedies_only_after_checking_for_a_running_install(
        self,
    ) -> None:
        deletion_markers = (
            "delete %localappdata%\\dayz_mcp\\registration-transaction",
            "delete %localappdata%\\dayz_mcp\\host-config-transaction",
            "delete the journal",
            "delete only the server",
            "remove the journal",
            "remove that journal",
            "remove the stale journal",
        )
        check_phrase = "check no other dayz-mcp setup is running"
        found = 0
        for code, remedy in setup_cmd._PHASE_TWO_REMEDIES.items():
            lowered = remedy.lower()
            positions = [
                lowered.find(marker) for marker in deletion_markers if marker in lowered
            ]
            if not positions:
                continue
            found += 1
            with self.subTest(code=code):
                check_at = lowered.find(check_phrase)
                self.assertGreaterEqual(check_at, 0, code)
                self.assertLess(check_at, min(positions), code)
        self.assertGreaterEqual(found, 3)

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

    # -- setup again while an MCP client has the daemon open ---------------
    def _setup_args(self, port: int) -> list[str]:
        return [
            "--json",
            "--port",
            str(port),
            "--dayz",
            str(self.dayz),
            "--item",
            str(self.item),
            "--claude-exe",
            str(self.claude_exe),
            "--codex-exe",
            str(self.codex_exe),
        ]

    def _phase_two_bytes(self) -> dict[str, bytes]:
        return {
            str(path): path.read_bytes()
            for path in (
                self.state / "security" / "installer-cli-manifest-v1.json",
                self.state / "security" / "installer-not-found-fixtures-v1.json",
                self.state / "dayz_mcp.key",
                self.state / "profiles" / "server" / "dayz_mcp.json",
                self.state / "profiles" / "client" / "dayz_mcp.json",
                self.state / "daemon-authority" / "daemon-authority.json",
                self.claude_config,
                self.codex_config,
            )
        }

    @staticmethod
    def _adds_or_removes(calls: list[list[str]]) -> list[list[str]]:
        return [
            command
            for command in calls
            if command[1:3] in (["mcp", "add"], ["mcp", "remove"])
        ]

    @staticmethod
    def _gate_calls(calls: list[list[str]]) -> list[list[str]]:
        return [
            command
            for command in calls
            if any(part.endswith("p0s_gate.py") for part in command)
        ]

    def test_second_setup_while_a_client_listens_on_the_port_succeeds(self) -> None:
        port = _free_port()
        args = self._setup_args(port)
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, first, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, first)
        self.assertTrue(first["ok"])
        before = self._phase_two_bytes()
        calls_before = len(runner.calls)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
            _listening(port),
        ):
            code, second, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        self.assertEqual(second, first)
        self.assertEqual(self._phase_two_bytes(), before)
        second_calls = runner.calls[calls_before:]
        self.assertEqual(self._gate_calls(second_calls), [])
        self.assertEqual(self._adds_or_removes(second_calls), [])

    def test_second_setup_while_a_client_listens_reaches_the_launcher_policy(
        self,
    ) -> None:
        port = _free_port()
        project = self.base / "MyProject"
        project.mkdir()
        args = self._setup_args(port) + [
            "--project-mod",
            "MyProject",
            "--project-source",
            str(project),
        ]
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, first, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, first)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
            _listening(port),
        ):
            code, payload, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["path"], str(self.state / "launcher-policy.json"))
        self.assertEqual(policy["state"], "blocked")
        self.assertNotIn("project_mod", policy.get("missing", []))
        self.assertNotIn("project_source", policy.get("missing", []))

    def test_a_changed_registration_refuses_while_a_client_listens(self) -> None:
        port = _free_port()
        args = self._setup_args(port)
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, payload, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, payload)
        # One entry no longer matches the requested spec.
        written = json.loads(self.claude_config.read_text(encoding="utf-8"))
        entry = written["mcpServers"]["dayz-mcp"]
        args_written = list(entry["args"])
        args_written[args_written.index("--idle-timeout") + 1] = "900"
        entry["args"] = args_written
        self.claude_config.write_text(json.dumps(written), encoding="utf-8")
        host_before = (self.claude_config.read_bytes(), self.codex_config.read_bytes())
        calls_before = len(runner.calls)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
            _listening(port),
        ):
            code, payload, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        error = payload["error"]
        self.assertEqual(error["code"], "runs_backup_gate_failed")
        self.assertEqual(error["gate"], "listener_present")
        self.assertIn("is running on this machine", error["remedy"])
        self.assertIn("Close the MCP clients", error["remedy"])
        self.assertEqual(
            (self.claude_config.read_bytes(), self.codex_config.read_bytes()),
            host_before,
        )
        self.assertEqual(self._adds_or_removes(runner.calls[calls_before:]), [])

    def test_second_setup_repairs_an_entry_with_an_env_variable(self) -> None:
        port = _free_port()
        args = self._setup_args(port)
        runner = FakeClientRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, first, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, first)
        written = json.loads(self.claude_config.read_text(encoding="utf-8"))
        written["mcpServers"]["dayz-mcp"]["env"] = {"X": "1"}
        self.claude_config.write_text(json.dumps(written), encoding="utf-8")
        calls_before = len(runner.calls)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, second, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        repaired = json.loads(self.claude_config.read_text(encoding="utf-8"))
        self.assertEqual(repaired["mcpServers"]["dayz-mcp"].get("env"), {})
        second_calls = runner.calls[calls_before:]
        self.assertNotEqual(self._gate_calls(second_calls), [])
        self.assertNotEqual(self._adds_or_removes(second_calls), [])

    @staticmethod
    def _profile_config_paths(root: Path) -> tuple[Path, Path]:
        return (
            root / "profiles" / "server" / "dayz_mcp.json",
            root / "profiles" / "client" / "dayz_mcp.json",
        )

    def test_refused_registration_leaves_existing_profile_configs_untouched(self) -> None:
        first_port = _free_port()
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, first, _text = self.run_setup(
                runner=runner, args=self._setup_args(first_port)
            )
        self.assertEqual(code, 0, first)
        configs = self._profile_config_paths(self.state)
        before = tuple(config.read_bytes() for config in configs)
        key_before = (self.state / "dayz_mcp.key").read_bytes()
        second_port = _free_port()
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
            _listening(second_port),
        ):
            code, payload, _text = self.run_setup(
                runner=runner, args=self._setup_args(second_port)
            )
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "runs_backup_gate_failed")
        self.assertEqual(tuple(config.read_bytes() for config in configs), before)
        self.assertEqual((self.state / "dayz_mcp.key").read_bytes(), key_before)

    def test_refused_first_registration_creates_no_profile_configs(self) -> None:
        port = _free_port()
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
            _listening(port),
        ):
            code, payload, _text = self.run_setup(
                runner=runner, args=self._setup_args(port)
            )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "runs_backup_gate_failed")
        self.assertEqual(payload["error"]["gate"], "listener_present")
        for config in self._profile_config_paths(self.state):
            self.assertFalse(config.exists(), config)

    def test_registration_with_a_new_port_writes_both_profile_configs(self) -> None:
        first_port = _free_port()
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, first, _text = self.run_setup(
                runner=runner, args=self._setup_args(first_port)
            )
        self.assertEqual(code, 0, first)
        key_before = (self.state / "dayz_mcp.key").read_bytes()
        second_port = _free_port()
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, second, _text = self.run_setup(
                runner=runner, args=self._setup_args(second_port)
            )
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        self.assertEqual((self.state / "dayz_mcp.key").read_bytes(), key_before)
        expected = (
            install_mcp.config_payload(second_port, "test-key-123") + "\n"
        ).encode("ascii")
        for config in self._profile_config_paths(self.state):
            self.assertEqual(config.read_bytes(), expected)

    def test_second_setup_keeps_configs_another_reader_holds_open(self) -> None:
        port = _free_port()
        args = self._setup_args(port)
        runner = ListenerGateRunner(self.claude_config, self.codex_config)
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
        ):
            code, first, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, first)
        before = self._phase_two_bytes()
        with (
            mock.patch.object(setup_cmd, "_launcher_bundle_ready", return_value=False),
            mock.patch.object(setup_cmd, "_probe_toolchains", return_value=(None, None)),
            _held_for_reading(self.state / "profiles" / "server" / "dayz_mcp.json"),
            _held_for_reading(self.state / "profiles" / "client" / "dayz_mcp.json"),
        ):
            code, second, _text = self.run_setup(runner=runner, args=args)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        self.assertEqual(self._phase_two_bytes(), before)

    OLD_GAME_PATH = r"D:\Old\DayZ"

    def _write_entries_with_old_game_path(self, *extra: str) -> None:
        # An earlier setup on another disk wrote --game-path into both entries.
        common = [
            "-m", "dayz_mcp", "--client", "--supervised", "--port", "8765",
            "--client-platform",
        ]
        claude_args = common + ["claude", "--game-path", self.OLD_GAME_PATH, *extra]
        codex_args = common + ["codex", "--game-path", self.OLD_GAME_PATH, *extra]
        self.claude_config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "dayz-mcp": {
                            "type": "stdio",
                            "command": r"C:\old\python.exe",
                            "args": claude_args,
                            "env": {},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        quoted = ", ".join(json.dumps(argument) for argument in codex_args)
        old_command = json.dumps(r"C:\old\python.exe")
        self.codex_config.write_text(
            "[mcp_servers.dayz-mcp]\n"
            f"command = {old_command}\n"
            f"args = [{quoted}]\n",
            encoding="utf-8",
        )

    def test_setup_registers_again_when_the_game_is_in_the_default_folder(self) -> None:
        self._write_entries_with_old_game_path()
        runner = FakeClientRunner(self.claude_config, self.codex_config)
        code, payload, _text = self.run_setup(
            runner=runner, args=self._setup_args(_free_port())
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        claude_args = json.loads(
            self.claude_config.read_text(encoding="utf-8")
        )["mcpServers"]["dayz-mcp"]["args"]
        self.assertNotIn("--game-path", claude_args)
        self.assertNotIn(self.OLD_GAME_PATH, claude_args)
        self.assertNotIn("--game-path", self.codex_config.read_text(encoding="utf-8"))

    def test_setup_refuses_another_dropped_option_next_to_the_game_path(self) -> None:
        self._write_entries_with_old_game_path("--exec-audit-path", r"C:\audit")
        runner = FakeClientRunner(self.claude_config, self.codex_config)
        code, payload, _text = self.run_setup(
            runner=runner, args=self._setup_args(_free_port())
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "registration_would_drop_options")


if __name__ == "__main__":
    unittest.main()
