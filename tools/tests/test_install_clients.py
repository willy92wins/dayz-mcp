"""Per-client registration: Claude Code, Codex, or both.

The installer used to require both clients. It now registers whichever it can
resolve, and ``--clients`` / ``-Clients`` selects explicitly. These tests use
fake x64 PE files and a fake ``mcp get`` probe; they never touch a real client
configuration (``~/.claude.json``, ``~/.codex``) or the real pinned manifest.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp as installer
from install_mcp import (
    InstallerContractError,
    RegistrationSpec,
    installer_cli_manifest_path,
    installer_not_found_fixtures_path,
    load_installer_cli_manifest,
    parse_args,
    pin_installer_clis,
    register_clients,
    register_transaction,
)
from install_mcp import CliRegistrationProvider, load_installer_not_found_fixtures
from tests.pe_helpers import write_fake_x64_pe


def absent_probe_runner(argv: list[str], **_kwargs: object) -> object:
    """A pin probe that answers "not found" for whatever role it was run as."""

    role = Path(argv[0]).stem.upper()
    return type(
        "Completed",
        (),
        {
            "returncode": 7 if role == "CLAUDE" else 8,
            "stdout": f"{role}-absent\n",
            "stderr": "",
        },
    )()


class _RecordingProvider:
    """Records provider calls; starts with whatever ``initial`` holds."""

    def __init__(self, initial: dict[str, RegistrationSpec | None] | None = None) -> None:
        self.current: dict[str, RegistrationSpec | None] = dict(initial or {})
        self.calls: list[tuple[str, str]] = []

    def get(self, role: str) -> RegistrationSpec | None:
        return self.current.get(role)

    def remove(self, role: str) -> None:
        self.calls.append(("remove", role))
        self.current[role] = None

    def add(self, role: str, spec: RegistrationSpec) -> None:
        self.calls.append(("add", role))
        self.current[role] = spec


class ClientSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.security = self.root / "security"
        self.security.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".codex").mkdir()
        self.claude = self.root / "claude.exe"
        self.codex = self.root / "codex.exe"
        write_fake_x64_pe(self.claude)
        write_fake_x64_pe(self.codex)
        self.codex_config = self.home / ".codex" / "config.toml"
        # Codex writes LF. (build_codex_target does not accept a CRLF header;
        # that is a separate, pre-existing case.)
        self.codex_config.write_bytes(
            b'[mcp_servers.dayz-mcp]\ncommand = "python.exe"\n'
            b'args = ["-m", "dayz_mcp", "--client"]\n'
        )
        self.claude_config = self.home / ".claude.json"
        self.env = patch.dict(
            os.environ, {"DAYZ_MCP_SECURITY_DIR": str(self.security)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        home = patch.object(installer.Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def _pin(self, *, clients: tuple[str, ...] | None, claude: bool, codex: bool) -> None:
        pin_installer_clis(
            claude_exe=self.claude if claude else None,
            codex_exe=self.codex if codex else None,
            clients=clients,
            runner=absent_probe_runner,
        )

    def _register(
        self, argv: list[str], *, managed_options: frozenset[str] = frozenset()
    ) -> tuple[dict[str, Any], dict[str, object]]:
        from dataclasses import replace

        options = parse_args(["--register", *argv], tools_root=self.root)
        if managed_options:
            options = replace(options, managed_options=managed_options)
        seen: dict[str, object] = {}

        def transaction(
            _provider: object,
            desired: dict[str, RegistrationSpec],
            *,
            host_configs: tuple[Path, ...] | None = None,
            allow_option_removal: bool = False,
            server_name: str = "dayz-mcp",
            managed_options: frozenset[str] = frozenset(),
        ) -> None:
            seen["desired"] = set(desired)
            seen["host_configs"] = host_configs
            seen["server_name"] = server_name
            seen["managed_options"] = managed_options

        with (
            patch.object(installer, "register_transaction", side_effect=transaction),
            patch.object(
                installer,
                "run_runs_backup_gate",
                return_value={"status": "verified", "source_absent": False},
            ),
        ):
            report = register_clients(
                options, self.root / "python.exe", runner=absent_probe_runner
            )
        return report, seen

    # -- parsing ---------------------------------------------------------

    def test_clients_option_parses_names_and_auto(self) -> None:
        codex_only = parse_args(
            ["--register", "--clients", "codex", "--codex-exe", str(self.codex)],
            tools_root=self.root,
        )
        self.assertEqual(codex_only.clients, ("codex",))
        both = parse_args(
            ["--register", "--clients", "CODEX,claude"], tools_root=self.root
        )
        self.assertEqual(both.clients, ("claude", "codex"))
        auto = parse_args(["--register", "--clients", "auto"], tools_root=self.root)
        self.assertIsNone(auto.clients)
        self.assertIsNone(parse_args(["--register"], tools_root=self.root).clients)

    def test_unknown_client_is_an_argument_error(self) -> None:
        for value in ("shell", "claude,shell", "claude,,codex", "auto,claude"):
            with self.subTest(value=value):
                with self.assertRaises(SystemExit) as raised:
                    parse_args(
                        ["--register", "--clients", value], tools_root=self.root
                    )
                self.assertEqual(raised.exception.code, 2)

    def test_exe_for_an_unselected_client_is_refused(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            parse_args(
                [
                    "--register",
                    "--clients",
                    "claude",
                    "--codex-exe",
                    str(self.codex),
                ],
                tools_root=self.root,
            )
        self.assertEqual(raised.exception.code, 2)

    # -- pinning ---------------------------------------------------------

    def test_pin_codex_only_writes_no_claude_entry(self) -> None:
        entries = pin_installer_clis(
            codex_exe=self.codex,
            clients=("codex",),
            runner=absent_probe_runner,
        )
        self.assertEqual([entry.role for entry in entries], ["CODEX"])
        manifest = load_installer_cli_manifest(installer_cli_manifest_path())
        self.assertEqual(set(manifest.entries), {"CODEX"})
        fixtures = load_installer_not_found_fixtures(
            installer_not_found_fixtures_path(),
            installer_cli_manifest_path(),
        )
        self.assertEqual(set(fixtures.entries), {"CODEX"})

    def test_pin_with_no_client_refuses_by_name(self) -> None:
        with patch.object(installer.shutil, "which", return_value=None), patch.object(
            installer, "_claude_config_exists", return_value=False
        ), patch.object(installer, "_codex_config_exists", return_value=False):
            with self.assertRaises(InstallerContractError) as raised:
                pin_installer_clis(runner=absent_probe_runner)
        self.assertEqual(raised.exception.code, "installer_no_clients")
        self.assertIn("--claude-exe", str(raised.exception))

    # -- registration ----------------------------------------------------

    def test_register_codex_only_uses_the_codex_host_file(self) -> None:
        self._pin(clients=("codex",), claude=False, codex=True)
        report, seen = self._register(["--clients", "codex"])
        self.assertEqual(report["clients"], ["codex"])
        self.assertEqual(
            report["skipped"], [{"client": "claude", "reason": "not_requested"}]
        )
        self.assertEqual(
            [item["code"] for item in report["warnings"]],
            ["daemon_provenance_incomplete"],
        )
        self.assertEqual(seen["desired"], {"CODEX"})
        self.assertEqual(seen["host_configs"], (self.codex_config,))

    def test_register_both_reports_both(self) -> None:
        self._pin(clients=("claude", "codex"), claude=True, codex=True)
        report, seen = self._register(["--clients", "claude,codex"])
        self.assertEqual(report["clients"], ["claude", "codex"])
        self.assertEqual(report["skipped"], [])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(seen["desired"], {"CLAUDE", "CODEX"})
        self.assertEqual(
            seen["host_configs"], (self.claude_config, self.codex_config)
        )

    def test_managed_options_reach_the_default_and_the_named_transaction(self) -> None:
        self._pin(clients=("claude", "codex"), claude=True, codex=True)
        for argv, server_name in (
            (["--clients", "claude,codex"], "dayz-mcp"),
            (["--instance", "7a"], "dayz-mcp-7a"),
        ):
            with self.subTest(argv=argv):
                _report, seen = self._register(
                    argv, managed_options=frozenset({"--game-path"})
                )
                self.assertEqual(
                    seen["managed_options"], frozenset({"--game-path"})
                )
                self.assertEqual(seen["server_name"], server_name)

    def test_register_codex_only_is_quiet_when_claude_is_registered(self) -> None:
        self.claude_config.write_text(
            json.dumps({"mcpServers": {"dayz-mcp": {"type": "stdio"}}}),
            encoding="utf-8",
        )
        self._pin(clients=("codex",), claude=False, codex=True)
        report, _seen = self._register(["--clients", "codex"])
        self.assertEqual(report["warnings"], [])

    def test_register_claude_only_warns_when_the_codex_file_has_no_entry(self) -> None:
        # resolve_daemon_provenance refuses when ~/.codex/config.toml exists but
        # carries no dayz-mcp entry, even with Claude registered (host_config.py:425).
        self.codex_config.write_bytes(b'model = "gpt"\n')
        self._pin(clients=("claude",), claude=True, codex=False)
        report, _seen = self._register(["--clients", "claude"])
        self.assertEqual(
            [item["code"] for item in report["warnings"]],
            ["daemon_provenance_incomplete"],
        )
        self.assertIn("config.toml", report["warnings"][0]["detail"])

    def test_pin_one_client_keeps_the_other_pin(self) -> None:
        self._pin(clients=("claude", "codex"), claude=True, codex=True)
        self._pin(clients=("codex",), claude=False, codex=True)
        manifest = load_installer_cli_manifest(installer_cli_manifest_path())
        self.assertEqual(set(manifest.entries), {"CLAUDE", "CODEX"})

    def test_pin_one_client_keeps_the_other_pin_after_hash_drift(self) -> None:
        # Re-pinning is exactly what a CLI update requires: the role being
        # pinned fails the old manifest's hash, and that must not drop the
        # entry of the client this run did not select.
        self._pin(clients=("claude", "codex"), claude=True, codex=True)
        with self.codex.open("ab") as handle:
            handle.write(b"\x00" * 16)
        self._pin(clients=("codex",), claude=False, codex=True)
        manifest = load_installer_cli_manifest(installer_cli_manifest_path())
        self.assertEqual(set(manifest.entries), {"CLAUDE", "CODEX"})

    def test_auto_registers_only_the_pinned_client_and_says_why(self) -> None:
        self._pin(clients=("claude",), claude=True, codex=False)
        with patch.object(installer, "_claude_present", return_value=True), patch.object(
            installer, "_codex_present", return_value=False
        ):
            report, seen = self._register([])
        self.assertEqual(report["clients"], ["claude"])
        self.assertEqual(
            report["skipped"], [{"client": "codex", "reason": "not_found"}]
        )
        self.assertEqual(seen["desired"], {"CLAUDE"})
        self.assertEqual(seen["host_configs"], (self.claude_config,))

    def test_requested_client_that_is_not_pinned_refuses(self) -> None:
        self._pin(clients=("claude",), claude=True, codex=False)
        with self.assertRaises(InstallerContractError) as raised:
            self._register(["--clients", "codex"])
        self.assertEqual(raised.exception.code, "installer_cli_missing")
        self.assertIn("--codex-exe", str(raised.exception))

    def test_auto_refuses_a_client_that_is_present_but_unpinned(self) -> None:
        # Fix-forward #464: a client that appeared after the pin is not dropped.
        self._pin(clients=("claude",), claude=True, codex=False)
        with patch.object(installer, "_claude_present", return_value=True), patch.object(
            installer, "_codex_present", return_value=True
        ):
            with self.assertRaises(InstallerContractError) as raised:
                self._register([])
        self.assertEqual(raised.exception.code, "installer_cli_missing")
        self.assertIn("--codex-exe", str(raised.exception))

    def test_pin_main_honours_the_clients_selection(self) -> None:
        stdout = io.StringIO()
        with (
            patch.object(
                installer,
                "invoke_manifest_cli",
                side_effect=lambda entry, arguments, _runner: absent_probe_runner(
                    [str(getattr(entry, "path", "unknown.exe")), *list(arguments)]
                ),
            ),
            redirect_stdout(stdout),
        ):
            code = installer.main(
                [
                    "--pin-clis",
                    "--clients",
                    "codex",
                    "--codex-exe",
                    str(self.codex),
                ]
            )
        self.assertEqual(code, 0)
        lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("CODEX "), lines)
        manifest = load_installer_cli_manifest(installer_cli_manifest_path())
        self.assertEqual(set(manifest.entries), {"CODEX"})

    def test_installer_run_reports_registered_clients_and_skips(self) -> None:
        self._pin(clients=("codex",), claude=False, codex=True)
        options = parse_args(
            ["--register", "--clients", "codex", "--skip-knowledge-pack"],
            tools_root=self.root,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(
                installer,
                "install_runtime",
                return_value={"venv_python": str(self.root / "python.exe")},
            ),
            patch.object(
                installer,
                "run_runs_backup_gate",
                return_value={"status": "verified", "source_absent": False},
            ),
            patch.object(installer, "register_transaction"),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = installer.main(
                ["--register", "--clients", "codex", "--skip-knowledge-pack"]
            )
        self.assertEqual(code, 0, stderr.getvalue())
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["status"], "installed_and_registered")
        self.assertTrue(summary["registered"])
        self.assertEqual(summary["clients"], ["codex"])
        self.assertEqual(
            summary["skipped"], [{"client": "claude", "reason": "not_requested"}]
        )
        self.assertEqual(
            [item["code"] for item in summary["warnings"]],
            ["daemon_provenance_incomplete"],
        )


class CodexOnlyRegistrationTransactionTest(unittest.TestCase):
    """register_transaction accepts any non-empty client subset."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.security = self.root / "security"
        self.security.mkdir()
        self.env = patch.dict(
            os.environ, {"DAYZ_MCP_SECURITY_DIR": str(self.security)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".codex").mkdir()
        self.codex_config = self.home / ".codex" / "config.toml"
        self.codex_config.write_bytes(
            b'[mcp_servers.dayz-mcp]\ncommand = "python.exe"\n'
            b'args = ["-m", "dayz_mcp", "--client"]\n'
        )
        self.codex = self.root / "codex.exe"
        write_fake_x64_pe(self.codex)
        self.spec = RegistrationSpec(
            self.root / "python.exe", ("-m", "dayz_mcp", "--client")
        )

    def test_codex_only_writes_the_codex_timeout_and_no_claude_file(self) -> None:
        provider = _RecordingProvider()
        register_transaction(
            provider,
            {"CODEX": self.spec},
            host_configs=(self.codex_config,),
            journal_root=self.root / "reg-journal",
            host_journal_root=self.root / "host-journal",
        )
        self.assertEqual(provider.current["CODEX"], self.spec)
        text = self.codex_config.read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.dayz-mcp]", text)
        self.assertIn("tool_timeout_sec", text)
        self.assertFalse((self.home / ".claude.json").exists())

    def test_recovery_refuses_a_journal_role_the_provider_cannot_read(self) -> None:
        # A both-client attempt cut before a retry that only pinned Codex leaves
        # a journal with CLAUDE; provider.get would raise a bare
        # invalid_registration_role. Refuse with the recovery conflict instead.
        class _Manifest:
            entries = {"CODEX": object()}

        class _Provider:
            manifest = _Manifest()

            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []
                self.current: dict[str, RegistrationSpec | None] = {}

            def get(self, role: str) -> RegistrationSpec | None:
                self.calls.append(("get", role))
                if role not in self.manifest.entries:
                    raise InstallerContractError("invalid_registration_role")
                return self.current.get(role)

            def remove(self, role: str) -> None:
                self.calls.append(("remove", role))
                self.current[role] = None

            def add(self, role: str, spec: RegistrationSpec) -> None:
                self.calls.append(("add", role))
                self.current[role] = spec

        foreign = RegistrationSpec(
            self.root / "other" / "python.exe", ("-m", "dayz_mcp", "--client")
        )
        journal = self.root / "reg-journal-stale"
        journal.mkdir()
        for preserved in (frozenset(), frozenset({"CLAUDE"})):
            with self.subTest(preserved=sorted(preserved)):
                provider = _Provider()
                # The live entry of the role this run can read: the pre-fix
                # recovery rewrote it before asking for the missing role.
                provider.current = {"CODEX": foreign}
                loaded: Any = (
                    {"CLAUDE": self.spec, "CODEX": self.spec},
                    False,
                    "owner",
                    None,
                    None,
                    None,
                    preserved,
                    None,
                    frozenset(),
                )
                with self.assertRaises(installer.RegistrationTransactionError) as raised:
                    installer._recover_registration_journal(provider, journal, loaded)  # type: ignore[arg-type]
                self.assertEqual(
                    str(raised.exception), "registration_recovery_conflict"
                )
                self.assertTrue(getattr(raised.exception, "remedy", ""))
                self.assertEqual(provider.calls, [])
                self.assertEqual(provider.current, {"CODEX": foreign})
                self.assertTrue(journal.exists())

    def test_pending_host_journal_refuses_before_reading_a_missing_role(self) -> None:
        # R2 P1-2 case B: the timeouts journal left in restore_conflict by an
        # attempt that kept CLAUDE, retried with a Codex-only manifest. The
        # release/verify steps used to call provider.get("CLAUDE") and die on a
        # bare invalid_registration_role; the role set must be checked first.
        claude = self.root / "claude.json"
        current_claude = (
            b'{"mcpServers":{"dayz-mcp":{"type":"stdio",'
            b'"command":"C:/foreign/python.exe"}}}\n'
        )
        claude.write_bytes(current_claude)
        journal = self.root / "host-journal"
        journal.mkdir()
        original_claude = b'{"mcpServers":{}}\n'

        def digest(value: bytes) -> str:
            return hashlib.sha256(value).hexdigest().upper()

        def file_entry(path: Path, original: bytes) -> dict[str, object]:
            return {
                "path": str(path.resolve()),
                "identity": {"volume_serial": 0, "file_id": "0"},
                "original_sha256": digest(original),
                "target_sha256": digest(b"target"),
                "original": base64.b64encode(original).decode("ascii"),
                "target": base64.b64encode(b"target").decode("ascii"),
            }

        codex = self.codex_config.read_bytes()
        manifest = {
            "schema": 1,
            "status": "restore_conflict",
            "files": {
                "claude": file_entry(claude, original_claude),
                "codex": file_entry(self.codex_config, codex),
            },
            "attempt": "a" * 32,
            "recovery_source": {
                "codex": {
                    "bytes": base64.b64encode(codex).decode("ascii"),
                    "sha256": digest(codex),
                }
            },
            "restore_roles": ["codex"],
            "conflict_roles": ["claude"],
        }
        (journal / "manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

        class _Manifest:
            entries = {"CODEX": object()}

        class _Provider:
            manifest = _Manifest()

            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []
                self.current: dict[str, RegistrationSpec | None] = {}

            def get(self, role: str) -> RegistrationSpec | None:
                self.calls.append(("get", role))
                if role not in self.manifest.entries:
                    raise InstallerContractError("invalid_registration_role")
                return self.current.get(role)

            def remove(self, role: str) -> None:
                self.calls.append(("remove", role))
                self.current[role] = None

            def add(self, role: str, spec: RegistrationSpec) -> None:
                self.calls.append(("add", role))
                self.current[role] = spec

        provider = _Provider()
        provider.current = {"CODEX": self.spec}
        loaded: Any = (
            {"CLAUDE": self.spec, "CODEX": self.spec},
            False,
            "owner",
            (claude, self.codex_config),
            journal,
            {"CLAUDE": self.spec, "CODEX": self.spec},
            frozenset({"CLAUDE"}),
            "a" * 32,
            frozenset(),
        )
        with self.assertRaises(installer.RegistrationTransactionError) as raised:
            installer._recover_pending_host_configs(  # type: ignore[arg-type]
                (claude, self.codex_config),
                journal,
                ("claude", "codex"),
                provider,
                loaded,
            )
        self.assertEqual(str(raised.exception), "registration_recovery_conflict")
        self.assertEqual(
            getattr(raised.exception, "remedy", ""), installer._OTHER_JOURNAL_REMEDY
        )
        self.assertEqual(provider.calls, [])
        self.assertEqual(provider.current, {"CODEX": self.spec})
        self.assertTrue((journal / "manifest.json").exists())
        self.assertEqual(claude.read_bytes(), current_claude)

    def test_empty_and_unknown_role_sets_are_invalid_contracts(self) -> None:
        provider = _RecordingProvider()
        for desired in ({}, {"SHELL": self.spec}):
            with self.subTest(desired=sorted(desired)):
                with self.assertRaises(InstallerContractError) as raised:
                    register_transaction(
                        provider,
                        desired,  # type: ignore[arg-type]
                        host_configs=(self.codex_config,),
                        journal_root=self.root / "reg-journal",
                        host_journal_root=self.root / "host-journal",
                    )
                self.assertEqual(
                    raised.exception.code, "invalid_registration_contract"
                )

    def test_codex_only_timeout_writer_honours_a_named_instance(self) -> None:
        self.codex_config.write_bytes(
            b'[mcp_servers.dayz-mcp-7a]\ncommand = "python.exe"\n'
            b'args = ["-m", "dayz_mcp", "--client"]\n'
        )
        installer._apply_codex_timeout(self.codex_config, server_name="dayz-mcp-7a")
        text = self.codex_config.read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.dayz-mcp-7a]", text)
        self.assertIn("tool_timeout_sec = 604800", text)
        self.assertNotIn("[mcp_servers.dayz-mcp]", text)

    def test_codex_only_transaction_refuses_a_pending_host_journal(self) -> None:
        journal = self.root / "host-journal"
        journal.mkdir()
        (journal / "manifest.json").write_text("{}", encoding="utf-8")
        provider = _RecordingProvider()
        with self.assertRaises(installer.InstallerExecutionError) as raised:
            register_transaction(
                provider,
                {"CODEX": self.spec},
                host_configs=(self.codex_config,),
                journal_root=self.root / "reg-journal-2",
                host_journal_root=journal,
            )
        self.assertEqual(
            str(raised.exception), "registration_recovery_conflict"
        )
        self.assertIn("Interrupted install", getattr(raised.exception, "remedy", ""))
        self.assertIsNone(provider.current.get("CODEX"))
        self.assertNotIn(
            "tool_timeout_sec", self.codex_config.read_text(encoding="utf-8")
        )

    def test_provider_accepts_a_codex_only_manifest(self) -> None:
        pin_installer_clis(
            codex_exe=self.codex, clients=("codex",), runner=absent_probe_runner
        )
        manifest = load_installer_cli_manifest(installer_cli_manifest_path())
        fixtures = load_installer_not_found_fixtures(
            installer_not_found_fixtures_path(),
            installer_cli_manifest_path(),
        )
        provider = CliRegistrationProvider(
            manifest, fixtures, runner=absent_probe_runner
        )
        self.assertEqual(set(manifest.entries), {"CODEX"})
        self.assertIsNotNone(provider)

    def test_codex_only_timeout_writer_keeps_the_rest_of_the_file(self) -> None:
        original = self.codex_config.read_text(encoding="utf-8")
        installer._apply_codex_timeout(self.codex_config)
        written = self.codex_config.read_text(encoding="utf-8")
        self.assertIn("tool_timeout_sec = 604800", written)
        self.assertIn("[mcp_servers.dayz-mcp]", written)
        self.assertIn('command = "python.exe"', written)
        self.assertIn("args = [", written)
        # Idempotent: the second call leaves the same bytes.
        installer._apply_codex_timeout(self.codex_config)
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), written)
        self.assertNotEqual(written, original)

    def test_codex_only_timeout_writer_refuses_a_toml_without_the_entry(self) -> None:
        self.codex_config.write_bytes(b"[other]\nkey = 1\n")
        from dayz_mcp.host_config import HostConfigError

        with self.assertRaises(HostConfigError) as raised:
            installer._apply_codex_timeout(self.codex_config)
        self.assertEqual(str(raised.exception), "missing_codex_dayz_mcp")
        # The failed attempt left the bytes it found.
        self.assertEqual(
            self.codex_config.read_bytes(), b"[other]\nkey = 1\n"
        )


class DivergentClientRegistrationTest(unittest.TestCase):
    """#545: --register must not leave the two registrations at odds.

    With both clients registered for the same server_name, the daemon resolves
    its provenance from both files and refuses to start with
    daemon_provenance_conflict when the two registrations differ
    (tools/dayz_mcp/host_config.py:446). Registering only the selected client
    would leave exactly that state, so --register refuses before the
    registration transaction touches either host file. ``~/.claude.json`` and
    ``~/.codex/config.toml`` are seeded here, the two files the daemon reads,
    and both must come out byte-identical.
    """

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.security = self.root / "security"
        self.security.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".codex").mkdir()
        self.claude = self.root / "claude.exe"
        self.codex = self.root / "codex.exe"
        write_fake_x64_pe(self.claude)
        write_fake_x64_pe(self.codex)
        self.venv_python = self.root / "venv" / "Scripts" / "python.exe"
        self.claude_config = self.home / ".claude.json"
        self.codex_config = self.home / ".codex" / "config.toml"
        self.env = patch.dict(
            os.environ, {"DAYZ_MCP_SECURITY_DIR": str(self.security)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        home = patch.object(installer.Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        # Both clients resolved, as an install that registered both leaves
        # them. --clients picks from this manifest without re-pinning.
        pin_installer_clis(
            claude_exe=self.claude,
            codex_exe=self.codex,
            clients=("claude", "codex"),
            runner=absent_probe_runner,
        )

    def _requested(self, client: str, *, port: int) -> RegistrationSpec:
        """The spec this installer writes for ``client`` at ``port``."""
        options = parse_args(
            ["--register", "--port", str(port), "--skip-knowledge-pack"],
            tools_root=installer.TOOLS_ROOT,
        )
        return RegistrationSpec(
            self.venv_python, tuple(installer.build_client_args(options, client))
        )

    def _seed_claude(self, spec: RegistrationSpec) -> None:
        self.claude_config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "dayz-mcp": {
                            "type": "stdio",
                            "command": str(spec.command),
                            "args": list(spec.arguments),
                            "timeout": installer.CLAUDE_TIMEOUT_MS,
                        }
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def _seed_codex(self, spec: RegistrationSpec) -> None:
        arguments = ", ".join(json.dumps(value) for value in spec.arguments)
        self.codex_config.write_text(
            "[mcp_servers.dayz-mcp]\n"
            f"command = {json.dumps(str(spec.command))}\n"
            f"args = [{arguments}]\n"
            f"tool_timeout_sec = {installer.CODEX_TIMEOUT_SECONDS}\n",
            encoding="utf-8",
        )

    def _seed(self, *, claude_port: int, codex_port: int) -> None:
        self._seed_claude(self._requested("claude", port=claude_port))
        self._seed_codex(self._requested("codex", port=codex_port))

    def _run(
        self, argv: list[str]
    ) -> tuple[int, dict[str, Any], str, list[dict[str, RegistrationSpec]]]:
        """Run main() with the runtime install, gate and transaction recorded."""
        transactions: list[dict[str, RegistrationSpec]] = []

        def transaction(
            _provider: object, desired: dict[str, RegistrationSpec], **_kwargs: object
        ) -> None:
            transactions.append(desired)

        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(
                installer,
                "install_runtime",
                return_value={"venv_python": str(self.venv_python)},
            ),
            patch.object(
                installer,
                "run_runs_backup_gate",
                return_value={"status": "verified", "source_absent": False},
            ),
            patch.object(
                installer, "register_transaction", side_effect=transaction
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = installer.main(argv)
        text = stdout.getvalue() if code == 0 else stderr.getvalue()
        return code, json.loads(text), text, transactions

    def test_a_divergent_client_left_out_refuses_before_any_write(self) -> None:
        self._seed(claude_port=8765, codex_port=8765)
        before = {
            "claude": self.claude_config.read_bytes(),
            "codex": self.codex_config.read_bytes(),
        }
        # Either client can be the one left out, and any field the daemon
        # compares counts: the port here, the keyfile too. The registered spec
        # stays at 8765 with the default keyfile.
        other_keyfile = self.root / "other.key"
        scenarios = (
            (
                "claude",
                "codex",
                ["--port", "8766"],
                "--port: registered 8765, requested 8766",
            ),
            (
                "codex",
                "claude",
                ["--port", "8766"],
                "--port: registered 8765, requested 8766",
            ),
            (
                "claude",
                "codex",
                ["--keyfile", str(other_keyfile)],
                "--keyfile: registered",
            ),
        )
        for selected, other, extra, difference in scenarios:
            with self.subTest(selected=selected, extra=extra):
                code, payload, _text, transactions = self._run(
                    [
                        "--register",
                        "--clients",
                        selected,
                        *extra,
                        "--skip-knowledge-pack",
                    ]
                )
                self.assertNotEqual(code, 0)
                self.assertEqual(payload["status"], "error")
                self.assertEqual(
                    payload["error"], "installer_client_registration_conflict"
                )
                # (a) the client in conflict, (b) both values, (c) the way out.
                self.assertIn(other, payload["detail"])
                self.assertIn(difference, payload["detail"])
                self.assertIn("requested", payload["detail"])
                self.assertIn("--clients claude,codex", payload["remedy"])
                self.assertIn(f"{other} mcp remove", payload["remedy"])
                # Nothing was written and no client was re-registered.
                self.assertEqual(transactions, [])
                self.assertEqual(
                    {
                        "claude": self.claude_config.read_bytes(),
                        "codex": self.codex_config.read_bytes(),
                    },
                    before,
                )

    def test_the_same_spec_there_registers_the_selected_client(self) -> None:
        # The unselected client holds the requested spec, so it does not
        # conflict; the selected one holds another spec, so it is registered.
        self._seed(claude_port=8766, codex_port=8765)
        codex_before = self.codex_config.read_bytes()
        claude_before = self.claude_config.read_bytes()
        code, payload, _text, transactions = self._run(
            ["--register", "--clients", "claude", "--skip-knowledge-pack"]
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["status"], "installed_and_registered")
        self.assertEqual(payload["clients"], ["claude"])
        self.assertEqual(len(transactions), 1)
        self.assertEqual(set(transactions[0]), {"CLAUDE"})  # type: ignore[arg-type]
        # The other client's file is untouched, and so is the one just written
        # by the transaction this test records instead of running.
        self.assertEqual(self.codex_config.read_bytes(), codex_before)
        self.assertEqual(self.claude_config.read_bytes(), claude_before)


if __name__ == "__main__":
    unittest.main()
