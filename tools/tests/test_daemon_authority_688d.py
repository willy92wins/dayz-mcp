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
