"""Ticket 688d step 4: installer-owned daemon authority record.

The daemon trusts a JSON record written by ``setup`` (protected ACL, one per
server name) that names the clients that were chosen. Codex-only, Claude-only
and both work. Every test here is offline: fake CLIs (FakeClientRunner), temp
HOME/USERPROFILE/LOCALAPPDATA, never the real configs or the real
%LOCALAPPDATA%.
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
from dayz_mcp import doctor, host_config, setup_cmd
from dayz_mcp.daemon_policy import AccreditedDaemonPolicy
from dayz_mcp.server_cli import reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe
from tests.setup_safe_helpers import FakeClientRunner


def _client_args(
    platform: str,
    keyfile: Path,
    *,
    port: int = 18765,
    idle: str = "12.5",
    command: str | None = None,
) -> list[str]:
    return [
        "-m",
        "dayz_mcp",
        "--client",
        "--port",
        str(port),
        "--keyfile",
        str(keyfile),
        "--idle-timeout",
        idle,
        "--client-platform",
        platform,
    ]


def _daemon_identity(
    *,
    launch: str,
    keyfile: Path,
    port: int = 18765,
    idle: str = "12.5",
) -> dict[str, object]:
    argv = [
        launch,
        "-m",
        "dayz_mcp",
        "--daemon",
        "--port",
        str(port),
        "--keyfile",
        str(keyfile),
        "--idle-timeout",
        idle,
    ]
    return {
        "launch_executable": launch,
        "argv": argv,
        "cwd": str(Path(host_config.__file__).resolve().parents[1]),
        "port": port,
        "keyfile": str(keyfile),
    }


def _record(
    clients: list[str],
    *,
    daemon: dict[str, object],
    server_name: str = "dayz-mcp",
    schema: object = 1,
) -> dict[str, object]:
    return {
        "schema": schema,
        "server_name": server_name,
        "clients": clients,
        "daemon": daemon,
    }


def _write_restricted_record(authority_dir: Path, record: object) -> Path:
    host_config._mkdir_restricted(authority_dir)
    path = authority_dir / "daemon-authority.json"
    payload = record if isinstance(record, bytes) else (
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    path.write_bytes(payload)
    return path


class AuthorityProvenanceTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.authority_dir = self.root / "localappdata" / "DayZ_MCP" / "daemon-authority"
        self.paths = {
            "claude": self.root / ".claude.json",
            "codex": self.root / ".codex" / "config.toml",
        }
        self.paths["codex"].parent.mkdir(parents=True, exist_ok=True)
        self.keyfile = self.root / "daemon.key"
        self.other_keyfile = self.root / "other.key"
        for path in (self.keyfile, self.other_keyfile):
            path.write_bytes(b"test-fixture-only")
            path.chmod(0o600)
        self.launch = str(Path(sys.executable).resolve())
        self.identity = _daemon_identity(launch=self.launch, keyfile=self.keyfile)
        self.entries = {
            platform: self._entry(platform) for platform in self.paths
        }

    def _entry(
        self,
        platform: str,
        *,
        port: int = 18765,
        keyfile: Path | None = None,
        idle: str = "12.5",
        command: str | None = None,
    ) -> dict[str, object]:
        entry: dict[str, object] = {
            "command": command or self.launch,
            "args": _client_args(
                platform,
                keyfile or self.keyfile,
                port=port,
                idle=idle,
            ),
        }
        if platform == "claude":
            entry.update(type="stdio", timeout=host_config.CLAUDE_TIMEOUT_MS)
        else:
            entry["tool_timeout_sec"] = host_config.CODEX_TIMEOUT_SECONDS
        return entry

    def _raw(self, platform: str, entry: dict[str, object]) -> bytes:
        if platform == "claude":
            return (json.dumps({"mcpServers": {"dayz-mcp": entry}}) + "\n").encode()
        lines = ["[mcp_servers.dayz-mcp]"]
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in entry.items())
        return ("\n".join(lines) + "\n").encode()

    def _write(self, platform: str, entry: dict[str, object] | None = None) -> None:
        path = self.paths[platform]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._raw(platform, entry or self.entries[platform]))

    def _resolve(self) -> host_config.DaemonProvenance:
        kwargs = {"authority_dir": self.authority_dir}
        if self.paths["claude"].exists():
            kwargs["claude_path"] = self.paths["claude"]
        if self.paths["codex"].exists():
            kwargs["codex_path"] = self.paths["codex"]
        if "claude_path" not in kwargs:
            kwargs["claude_path"] = self.paths["claude"]
        if "codex_path" not in kwargs:
            kwargs["codex_path"] = self.paths["codex"]
        return host_config.resolve_daemon_provenance(**kwargs)

    def _assert_invalid(self, error: host_config.HostConfigError) -> None:
        self.assertEqual(str(error), "daemon_authority_invalid")

    # -- positives -----------------------------------------------------------
    def test_codex_only_record_resolves_without_claude_config(self) -> None:
        self._write("codex")
        self.assertFalse(self.paths["claude"].exists())
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        provenance = self._resolve()
        self.assertEqual(provenance.launch_executable, self.launch)
        self.assertEqual(provenance.port, 18765)
        self.assertEqual(provenance.keyfile, str(self.keyfile))
        self.assertEqual(tuple(provenance.argv), tuple(self.identity["argv"]))
        self.assertEqual(provenance.cwd, self.identity["cwd"])
        self.assertTrue(getattr(provenance, "_codex_present", False))

    def test_claude_only_record_resolves_without_codex_entry(self) -> None:
        self._write("claude")
        if self.paths["codex"].exists():
            self.paths["codex"].unlink()
        _write_restricted_record(
            self.authority_dir, _record(["claude"], daemon=self.identity)
        )
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)
        self.assertEqual(tuple(provenance.argv), tuple(self.identity["argv"]))

    def test_both_clients_record_resolves(self) -> None:
        self._write("claude")
        self._write("codex")
        _write_restricted_record(
            self.authority_dir, _record(["claude", "codex"], daemon=self.identity)
        )
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)
        self.assertEqual(tuple(provenance.argv), tuple(self.identity["argv"]))
        self.assertTrue(getattr(provenance, "_codex_present", False))

    def test_unchosen_client_is_ignored_even_if_divergent(self) -> None:
        self._write("codex")
        self._write("claude", self._entry("claude", port=19999))
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)

    # -- negatives -----------------------------------------------------------
    def test_missing_chosen_client_entry_is_incomplete(self) -> None:
        self._write("claude")
        self.assertFalse(self.paths["codex"].exists())
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_incomplete")

    def test_chosen_entry_other_port_is_conflict(self) -> None:
        self._write("codex", self._entry("codex", port=18766))
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_chosen_entry_other_argv_is_conflict(self) -> None:
        self._write("codex", self._entry("codex", idle="13.0"))
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_chosen_entry_other_keyfile_is_conflict(self) -> None:
        self._write("codex", self._entry("codex", keyfile=self.other_keyfile))
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_record_other_interpreter_is_conflict(self) -> None:
        self._write("codex")
        other = _daemon_identity(
            launch=self.launch + ".other", keyfile=self.keyfile
        )
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=other)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_both_record_and_claude_diverges_is_conflict(self) -> None:
        self._write("claude", self._entry("claude", port=18766))
        self._write("codex")
        _write_restricted_record(
            self.authority_dir, _record(["claude", "codex"], daemon=self.identity)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_corrupt_record_is_invalid(self) -> None:
        self._write("codex")
        _write_restricted_record(self.authority_dir, b"{not json\n")
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self._assert_invalid(caught.exception)

    def test_unknown_schema_is_invalid(self) -> None:
        self._write("codex")
        _write_restricted_record(
            self.authority_dir,
            _record(["codex"], daemon=self.identity, schema=2),
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self._assert_invalid(caught.exception)

    def test_unknown_client_in_record_is_invalid(self) -> None:
        self._write("codex")
        _write_restricted_record(
            self.authority_dir, _record(["codex", "other"], daemon=self.identity)
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self._assert_invalid(caught.exception)

    def test_wrong_server_name_in_record_is_invalid(self) -> None:
        self._write("codex")
        _write_restricted_record(
            self.authority_dir,
            _record(["codex"], daemon=self.identity, server_name="dayz-mcp-other"),
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self._assert_invalid(caught.exception)

    def test_open_acl_record_is_invalid(self) -> None:
        self._write("codex")
        self.authority_dir.mkdir(parents=True)
        if os.name != "nt":
            self.authority_dir.chmod(0o755)
        (self.authority_dir / "daemon-authority.json").write_bytes(
            (
                json.dumps(
                    _record(["codex"], daemon=self.identity),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self._assert_invalid(caught.exception)

    def test_record_absent_keeps_legacy_behavior_on_codex_only(self) -> None:
        self._write("codex")
        self.assertFalse(self.paths["claude"].exists())
        self.assertFalse(self.authority_dir.exists())
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_incomplete")


class AuthorityBuilderTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-build-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)
        self.launch = Path(sys.executable).resolve()
        self.authority_dir = self.root / "LocalAppData" / "DayZ_MCP" / "daemon-authority"

    def _record(self, clients: list[str]) -> dict[str, object]:
        return host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=tuple(clients),
            launch_executable=self.launch,
            client_args={
                client: tuple(_client_args(client, self.keyfile)) for client in clients
            },
        )

    def test_builder_record_shape_and_identity(self) -> None:
        record = self._record(["codex"])
        self.assertEqual(set(record), {"schema", "server_name", "clients", "daemon"})
        self.assertEqual(record["schema"], 1)
        self.assertEqual(record["server_name"], "dayz-mcp")
        self.assertEqual(record["clients"], ["codex"])
        daemon = record["daemon"]
        self.assertEqual(
            set(daemon), {"launch_executable", "argv", "cwd", "port", "keyfile"}
        )
        self.assertEqual(
            daemon,
            _daemon_identity(launch=str(self.launch), keyfile=self.keyfile),
        )

    def test_builder_rejects_clients_disagreeing_on_identity(self) -> None:
        with self.assertRaises(host_config.HostConfigError):
            host_config.build_daemon_authority_record(
                server_name="dayz-mcp",
                clients=("claude", "codex"),
                launch_executable=self.launch,
                client_args={
                    "claude": tuple(_client_args("claude", self.keyfile)),
                    "codex": tuple(_client_args("codex", self.keyfile, port=19999)),
                },
            )

    def test_write_is_idempotent_and_read_round_trips(self) -> None:
        record = self._record(["codex"])
        host_config.write_daemon_authority(record, authority_dir=self.authority_dir)
        path = self.authority_dir / "daemon-authority.json"
        before = path.stat()
        host_config.write_daemon_authority(record, authority_dir=self.authority_dir)
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        loaded = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        self.assertEqual(loaded, record)


class AuthoritySetupTest(unittest.TestCase):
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
        self.empty_path = self.base / "empty-path"
        self.empty_path.mkdir()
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
                "PATH": str(self.empty_path),
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(reset_instance_context_for_tests)
        for patcher in (
            mock.patch.object(setup_cmd, "installed_venv_root", return_value=self.venv_root),
            mock.patch.object(setup_cmd, "_wheel_version_path", return_value=self.wheel_version_file),
            mock.patch.object(setup_cmd, "_windows_known_profile", return_value=self.home),
            mock.patch.object(setup_cmd, "_in_packaged_process", return_value=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.authority_dir = self.state / "daemon-authority"
        self.record_path = self.authority_dir / "daemon-authority.json"

    def run_setup(
        self,
        args: list[str],
        runner: FakeClientRunner | None = None,
    ) -> tuple[int, dict[str, object]]:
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
        return code, json.loads(buffer.getvalue())

    def codex_only_args(self) -> list[str]:
        return [
            "--json",
            "--dayz",
            str(self.dayz),
            "--item",
            str(self.item),
            "--codex-exe",
            str(self.codex_exe),
        ]

    def both_args(self) -> list[str]:
        return [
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

    def test_codex_only_host_writes_record_and_daemon_resolves(self) -> None:
        code, payload = self.run_setup(self.codex_only_args())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["codex"])
        self.assertTrue(self.record_path.is_file())
        self.assertFalse(self.claude_config.exists())
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])
        with mock.patch.object(
            host_config, "_local_launch_executable", return_value=str(self.venv_python.resolve())
        ):
            provenance = host_config.resolve_daemon_provenance(
                claude_path=self.claude_config,
                codex_path=self.codex_config,
                authority_dir=self.authority_dir,
            )
        self.assertEqual(provenance.port, 8765)
        self.assertEqual(
            provenance.launch_executable, str(self.venv_python.resolve())
        )

    def test_codex_only_failed_registration_creates_no_record(self) -> None:
        runner = FakeClientRunner(
            self.claude_config, self.codex_config, fail_next_codex_add=True
        )
        code, payload = self.run_setup(self.codex_only_args(), runner=runner)
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "registration_transaction_failed")
        self.assertFalse(self.authority_dir.exists())

    def test_codex_only_failed_registration_keeps_previous_record(self) -> None:
        previous = _record(
            ["claude"],
            daemon=_daemon_identity(
                launch=str(self.venv_python.resolve()),
                keyfile=self.state / "dayz_mcp.key",
                port=8765,
                idle="1800.0",
            ),
        )
        _write_restricted_record(self.authority_dir, previous)
        before = self.record_path.read_bytes()
        runner = FakeClientRunner(
            self.claude_config, self.codex_config, fail_next_codex_add=True
        )
        code, payload = self.run_setup(self.codex_only_args(), runner=runner)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "registration_transaction_failed")
        self.assertEqual(self.record_path.read_bytes(), before)

    def test_rerun_leaves_the_record_untouched(self) -> None:
        code, payload = self.run_setup(self.both_args())
        self.assertEqual(code, 0, payload)
        first = self.record_path.stat()
        first_bytes = self.record_path.read_bytes()
        code, payload = self.run_setup(self.both_args())
        self.assertEqual(code, 0, payload)
        second = self.record_path.stat()
        self.assertEqual(self.record_path.read_bytes(), first_bytes)
        self.assertEqual(
            (first.st_ino, first.st_mtime_ns), (second.st_ino, second.st_mtime_ns)
        )

    def test_explicit_clients_codex_registers_only_codex(self) -> None:
        args = [
            "--json",
            "--dayz",
            str(self.dayz),
            "--item",
            str(self.item),
            "--codex-exe",
            str(self.codex_exe),
            "--claude-exe",
            str(self.claude_exe),
            "--clients",
            "codex",
        ]
        code, payload = self.run_setup(args)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["registered"], ["codex"])
        self.assertFalse(self.claude_config.exists())
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])

    def test_explicit_client_without_cli_is_missing_with_remedy(self) -> None:
        code, payload = self.run_setup(
            [
                "--json",
                "--dayz",
                str(self.dayz),
                "--item",
                str(self.item),
                "--clients",
                "claude",
            ]
        )
        self.assertEqual(code, 2)
        missing = payload["missing"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["code"], "installer_cli_missing")
        self.assertEqual(missing[0]["role"], "claude")
        self.assertTrue(str(missing[0].get("remedy", "")).strip())
        self.assertFalse(self.authority_dir.exists())

    def test_invalid_clients_option_is_rejected_with_remedy(self) -> None:
        code, payload = self.run_setup(
            [
                "--json",
                "--dayz",
                str(self.dayz),
                "--item",
                str(self.item),
                "--clients",
                "bogus",
            ]
        )
        self.assertEqual(code, 2)
        missing = payload["missing"]
        self.assertEqual(missing[0]["code"], "invalid_clients")
        self.assertTrue(str(missing[0].get("remedy", "")).strip())
        self.assertFalse(self.authority_dir.exists())


CLAUDE_AUTHORITY_TEMPLATE = """dayz-mcp:
  Type: stdio
  Command: {command}
  Args: -m dayz_mcp --client --keyfile {keyfile} --port 8765 --client-platform claude
"""


def codex_authority_text(command: str, keyfile: str) -> str:
    return json.dumps(
        {
            "name": "dayz-mcp",
            "transport": {
                "type": "stdio",
                "command": command,
                "args": [
                    "-m",
                    "dayz_mcp",
                    "--client",
                    "--keyfile",
                    keyfile,
                    "--port",
                    "8765",
                    "--client-platform",
                    "codex",
                ],
            },
        }
    )


def clean_authority_status() -> dict[str, object]:
    return {
        "daemon_generation": "generation",
        "coordination": {
            "revision": 1,
            "captured_at_monotonic": 1000.0,
            "active": None,
            "releasing": None,
            "granting": None,
            "handoff_pending": False,
            "claimable": True,
            "audit_fault": None,
            "operation_tombstones": {"count": 0, "capacity": 128, "saturated": False},
            "queue": [],
            "cleanup_workers": {"capacity": 4, "active": 0, "saturated": 0},
        },
    }


class AuthorityDoctorTest(unittest.TestCase):
    COMMAND = r"C:\Python\python.exe"

    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-doctor-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.keyfile = self.root / "shared.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)
        self.authority_dir = self.runtime / "daemon-authority"
        claude_text = CLAUDE_AUTHORITY_TEMPLATE.format(
            command=self.COMMAND, keyfile=str(self.keyfile)
        )
        codex_text = codex_authority_text(self.COMMAND, str(self.keyfile))
        self.sources_overrides: dict[str, object] = {
            "claude_config": lambda: (0, claude_text),
            "codex_config": lambda: (0, codex_text),
            "listener_pid": lambda port: 700 if port == 8765 else None,
            "process_argv": lambda pid: [
                self.COMMAND,
                "-m",
                "dayz_mcp",
                "--daemon",
                "--port",
                "8765",
                "--keyfile",
                str(self.keyfile),
                "--idle-timeout",
                "1800.0",
            ]
            if pid == 700
            else None,
            "daemon_status": lambda port, keyfile: clean_authority_status(),
            "process_snapshot": lambda names: {"known": True, "processes": []},
            "process_identity": lambda pid: {
                "error": "process_not_found",
                "exit_code": 4,
            },
            "scan_roots": (),
        }
        daemon = {
            "launch_executable": self.COMMAND,
            "argv": [
                self.COMMAND,
                "-m",
                "dayz_mcp",
                "--daemon",
                "--port",
                "8765",
                "--keyfile",
                str(self.keyfile),
                "--idle-timeout",
                "1800.0",
            ],
            "cwd": str(Path(host_config.__file__).resolve().parents[1]),
            "port": 8765,
            "keyfile": str(self.keyfile),
        }
        self.valid_record = _record(["claude", "codex"], daemon=daemon)

    def sources(self) -> doctor.DoctorSources:
        values: dict[str, object] = dict(self.sources_overrides)
        values.update(
            {
                "runtime_paths": doctor.RuntimePaths(
                    self.runtime,
                    self.runtime / "audit",
                    self.runtime / "coordination.json",
                    self.runtime / "runs.json",
                ),
                "expected_command": self.COMMAND,
            }
        )
        return doctor.DoctorSources(**values)  # type: ignore[arg-type]

    @staticmethod
    def findings(payload: dict[str, object]) -> list[dict[str, object]]:
        return [item for item in payload["findings"] if isinstance(item, dict)]

    def authority_findings(self, payload: dict[str, object]) -> list[dict[str, object]]:
        return [
            item
            for item in self.findings(payload)
            if str(item.get("code", "")).startswith("DAEMON_AUTHORITY")
        ]

    def test_absent_record_is_reported_as_not_present(self) -> None:
        payload, _exit_code = doctor.execute(self.sources())
        self.assertEqual(
            payload["daemon_authority"],
            {"present": False, "ok": True, "clients": [], "remedy": None},
        )
        self.assertEqual(self.authority_findings(payload), [])

    def test_valid_record_reports_ok_and_the_clients(self) -> None:
        _write_restricted_record(self.authority_dir, self.valid_record)
        payload, _exit_code = doctor.execute(self.sources())
        self.assertEqual(
            payload["daemon_authority"],
            {
                "present": True,
                "ok": True,
                "clients": ["claude", "codex"],
                "remedy": None,
            },
        )
        self.assertEqual(self.authority_findings(payload), [])

    def test_mismatched_client_is_reported_with_remedy(self) -> None:
        divergent = json.loads(json.dumps(self.valid_record))
        divergent["daemon"]["port"] = 9999
        divergent["daemon"]["argv"][5] = "9999"
        _write_restricted_record(self.authority_dir, divergent)
        payload, _exit_code = doctor.execute(self.sources())
        report = payload["daemon_authority"]
        self.assertTrue(report["present"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["clients"], ["claude", "codex"])
        self.assertTrue(str(report["remedy"]).strip())
        authority = self.authority_findings(payload)
        mismatch = [item for item in authority if item["code"] == "DAEMON_AUTHORITY_MISMATCH"]
        self.assertEqual(len(mismatch), 2)
        self.assertEqual(mismatch[0]["severity"], "FAIL")
        self.assertIn(mismatch[0]["client"], ("claude", "codex"))
        self.assertTrue(str(mismatch[0].get("remedy", "")).strip())

    def test_corrupt_record_is_reported_as_invalid_with_remedy(self) -> None:
        _write_restricted_record(self.authority_dir, b"{broken\n")
        payload, _exit_code = doctor.execute(self.sources())
        report = payload["daemon_authority"]
        self.assertTrue(report["present"])
        self.assertFalse(report["ok"])
        self.assertTrue(str(report["remedy"]).strip())
        authority = self.authority_findings(payload)
        self.assertEqual(
            [item["code"] for item in authority], ["DAEMON_AUTHORITY_INVALID"]
        )
        self.assertEqual(authority[0]["severity"], "FAIL")
        self.assertTrue(str(authority[0].get("remedy", "")).strip())


if __name__ == "__main__":
    unittest.main()
