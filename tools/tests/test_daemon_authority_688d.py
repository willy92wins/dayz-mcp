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
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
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
from tests.authority_owner_helpers import (
    create_administrators_directory,
    create_administrators_file,
    elevated_default_owner,
    owner_sid,
)
from tests.pe_helpers import write_fake_x64_pe
from tests.setup_safe_helpers import FakeClientRunner
from tests._tiers import slow_test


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
    auto_spawn: bool = True,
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
        "auto_spawn_daemon": auto_spawn,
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
    # Same writer as production: a plain write_bytes under an elevated token
    # leaves BUILTIN\Administrators as owner and the reader rejects it.
    host_config._write_private(path, payload)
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
        self.identity = host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=("codex",),
            launch_executable=Path(self.launch),
            client_args={"codex": tuple(_client_args("codex", self.keyfile))},
        )["daemon"]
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

    # -- round 2 findings ---------------------------------------------------
    def test_unchosen_broken_claude_config_is_ignored_with_record(self) -> None:
        self._write("codex")
        self.paths["claude"].write_bytes(b"{broken json\n")
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)

    def test_corrupt_record_with_broken_unchosen_config_is_invalid(self) -> None:
        self._write("codex")
        self.paths["claude"].write_bytes(b"{broken json\n")
        _write_restricted_record(self.authority_dir, b"{not json\n")
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self._assert_invalid(caught.exception)

    def test_read_does_not_follow_path_swap_before_read(self) -> None:
        self._write("codex")
        _write_restricted_record(
            self.authority_dir, _record(["codex"], daemon=self.identity)
        )
        record_path = self.authority_dir / "daemon-authority.json"
        other = host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=("codex",),
            launch_executable=Path(self.launch),
            client_args={
                "codex": tuple(
                    _client_args("codex", self.keyfile, port=18766)
                )
            },
        )["daemon"]
        swapped = self.authority_dir / "swapped.json"
        swapped.write_bytes(
            (
                json.dumps(
                    _record(["codex"], daemon=other),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
        )
        original = Path.read_bytes

        def read_and_swap(path_self: Path) -> bytes:
            if path_self == record_path:
                os.replace(swapped, record_path)
            return original(path_self)

        with mock.patch.object(Path, "read_bytes", read_and_swap):
            record = host_config.read_daemon_authority(
                "dayz-mcp", authority_dir=self.authority_dir
            )
        assert record is not None
        self.assertEqual(record["daemon"]["port"], 18765)

    @slow_test
    def test_read_rejects_junction_ancestor(self) -> None:
        if os.name != "nt":
            self.skipTest("NTFS junction test")
        self._write("codex")
        target_local = self.root / "target" / "DayZ_MCP"
        _write_restricted_record(
            target_local / "daemon-authority",
            _record(["codex"], daemon=self.identity),
        )
        link_root = self.root / "linked"
        link_root.mkdir()
        link = link_root / "DayZ_MCP"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target_local)],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest("could not create a junction")

        def remove_link() -> None:
            try:
                os.rmdir(link)
            except OSError:
                pass

        self.addCleanup(remove_link)
        with self.assertRaises(host_config.HostConfigError) as caught:
            host_config.read_daemon_authority(
                "dayz-mcp", authority_dir=link / "daemon-authority"
            )
        self._assert_invalid(caught.exception)

    def test_auto_spawn_mismatch_between_chosen_clients_is_conflict(self) -> None:
        self._write("claude")
        codex_entry = self._entry("codex")
        args = list(codex_entry["args"])  # type: ignore[arg-type]
        args.append("--no-daemon-autospawn")
        codex_entry["args"] = args
        self._write("codex", codex_entry)
        _write_restricted_record(
            self.authority_dir,
            _record(["claude", "codex"], daemon=self.identity),
        )
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_nonexistent_exec_audit_path_is_accepted_by_record_and_match(self) -> None:
        missing = self.root / "audit-missing" / "audit.jsonl"
        args = _client_args("codex", self.keyfile) + [
            "--enable-exec-enforce",
            "--exec-audit-path",
            str(missing),
        ]
        record = host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=("codex",),
            launch_executable=Path(self.launch),
            client_args={"codex": tuple(args)},
        )
        self.assertTrue(
            host_config.daemon_authority_matches_record(
                record,
                launch_executable=self.launch,
                port=18765,
                keyfile=str(self.keyfile),
                idle_timeout_s=12.5,
                enable_exec_enforce=True,
                exec_audit_path=str(missing),
            )
        )
        entry = self._entry("codex")
        entry["args"] = args
        self._write("codex", entry)
        _write_restricted_record(self.authority_dir, record)
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)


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
            set(daemon),
            {
                "launch_executable",
                "argv",
                "cwd",
                "port",
                "keyfile",
                "auto_spawn_daemon",
            },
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

    def test_builder_rejects_clients_disagreeing_on_auto_spawn(self) -> None:
        with self.assertRaises(host_config.HostConfigError) as caught:
            host_config.build_daemon_authority_record(
                server_name="dayz-mcp",
                clients=("claude", "codex"),
                launch_executable=self.launch,
                client_args={
                    "claude": tuple(_client_args("claude", self.keyfile)),
                    "codex": tuple(
                        _client_args("codex", self.keyfile)
                        + ["--no-daemon-autospawn"]
                    ),
                },
            )
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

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

    # -- round 2 findings ---------------------------------------------------
    def test_codex_only_setup_ignores_divergent_unchosen_claude(self) -> None:
        claude_entry = {
            "type": "stdio",
            "command": str(self.venv_python.resolve()),
            "args": [
                "-m",
                "dayz_mcp",
                "--client",
                "--keyfile",
                str(self.state / "dayz_mcp.key"),
                "--port",
                "8765",
                "--client-platform",
                "claude",
            ],
            "timeout": host_config.CLAUDE_TIMEOUT_MS,
        }
        self.claude_config.write_text(
            json.dumps({"mcpServers": {"dayz-mcp": claude_entry}}, indent=2) + "\n",
            encoding="utf-8",
        )
        before = self.claude_config.read_bytes()
        args = self.codex_only_args() + ["--clients", "codex", "--port", "8766"]
        code, payload = self.run_setup(args)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["registered"], ["codex"])
        self.assertEqual(self.claude_config.read_bytes(), before)
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])
        self.assertEqual(record["daemon"]["port"], 8766)

    def test_setup_repairs_open_acl_directory_and_succeeds(self) -> None:
        self.authority_dir.mkdir(parents=True)
        if os.name != "nt":
            self.authority_dir.chmod(0o755)
        else:
            self.assertFalse(
                host_config._authority_path_acl_restricted(
                    self.authority_dir, directory=True
                )
            )
        code, payload = self.run_setup(
            self.codex_only_args() + ["--clients", "codex"]
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                self.authority_dir, directory=True
            )
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                self.record_path, directory=False
            )
        )
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])

    def test_setup_acl_failure_remedy_names_the_folder_to_delete(self) -> None:
        self.authority_dir.mkdir(parents=True)
        with mock.patch.object(
            host_config, "_authority_path_acl_restricted", return_value=False
        ):
            code, payload = self.run_setup(
                self.codex_only_args() + ["--clients", "codex"]
            )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "daemon_authority_acl_failed")
        remedy = str(payload["error"]["remedy"])
        self.assertIn("daemon-authority", remedy)
        self.assertIn("Delete", remedy)

    def test_setup_repairs_split_state_after_failed_authority_write(self) -> None:
        code, payload = self.run_setup(self.codex_only_args())
        self.assertEqual(code, 0, payload)
        first = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert first is not None
        self.assertEqual(first["daemon"]["port"], 8765)
        args = self.codex_only_args() + ["--clients", "codex", "--port", "8766"]
        with mock.patch.object(
            host_config,
            "write_daemon_authority",
            side_effect=host_config.HostConfigError(
                "daemon_authority_write_failed"
            ),
        ):
            code, payload = self.run_setup(args)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "daemon_authority_write_failed")
        stale = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert stale is not None
        self.assertEqual(stale["daemon"]["port"], 8765)
        self.assertIn("8766", self.codex_config.read_text(encoding="utf-8"))
        code, payload = self.run_setup(args)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        repaired = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert repaired is not None
        self.assertEqual(repaired["daemon"]["port"], 8766)

    # -- owner independent of elevation -------------------------------------
    def _assert_owned_by_current_user(self, path: Path) -> None:
        self.assertEqual(owner_sid(path), host_config._windows_current_user_sid(), path)

    def test_setup_under_elevated_default_owner_writes_user_owned_record(
        self,
    ) -> None:
        """An elevated token owns new objects as Administrators; setup must
        still publish a record owned by the user."""
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        with elevated_default_owner():
            code, payload = self.run_setup(self.codex_only_args())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self._assert_owned_by_current_user(self.authority_dir)
        self._assert_owned_by_current_user(self.record_path)
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])

    def test_setup_repairs_administrators_owned_directory_and_record(self) -> None:
        """A folder and record left by an earlier elevated run are repaired in
        place (owner = user, restricted ACL) and setup succeeds."""
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        create_administrators_directory(self.authority_dir)
        create_administrators_file(self.record_path, b"{}\n")
        self.assertEqual(owner_sid(self.authority_dir), "BA")
        self.assertEqual(owner_sid(self.record_path), "BA")
        code, payload = self.run_setup(self.codex_only_args())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self._assert_owned_by_current_user(self.authority_dir)
        self._assert_owned_by_current_user(self.record_path)
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                self.authority_dir, directory=True
            )
        )
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.authority_dir
        )
        assert record is not None
        self.assertEqual(record["clients"], ["codex"])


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


class AuthorityAclRepairTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-repair-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)
        self.launch = Path(sys.executable).resolve()
        self.authority_dir = (
            self.root / "LocalAppData" / "DayZ_MCP" / "daemon-authority"
        )
        self.record = host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=("codex",),
            launch_executable=self.launch,
            client_args={
                "codex": tuple(_client_args("codex", self.keyfile)),
            },
        )
        self.record_path = self.authority_dir / "daemon-authority.json"

    @slow_test
    def test_write_repairs_open_acl_on_existing_record_file(self) -> None:
        host_config.write_daemon_authority(
            self.record, authority_dir=self.authority_dir
        )
        if os.name == "nt":
            result = subprocess.run(
                [
                    "icacls",
                    str(self.record_path),
                    "/grant",
                    "*S-1-5-32-545:(R)",
                ],
                capture_output=True,
                check=False,
            )
            if result.returncode != 0:
                self.skipTest("icacls could not open the file ACL")
        else:
            self.record_path.chmod(0o644)
        self.assertFalse(
            host_config._authority_path_acl_restricted(
                self.record_path, directory=False
            )
        )
        host_config.write_daemon_authority(
            self.record, authority_dir=self.authority_dir
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                self.record_path, directory=False
            )
        )
        self.assertEqual(
            host_config.read_daemon_authority(
                "dayz-mcp", authority_dir=self.authority_dir
            ),
            self.record,
        )

    def test_write_repairs_open_acl_on_existing_directory(self) -> None:
        self.authority_dir.mkdir(parents=True)
        if os.name != "nt":
            self.authority_dir.chmod(0o755)
        self.assertFalse(
            host_config._authority_path_acl_restricted(
                self.authority_dir, directory=True
            )
        )
        host_config.write_daemon_authority(
            self.record, authority_dir=self.authority_dir
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                self.authority_dir, directory=True
            )
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                self.record_path, directory=False
            )
        )
        self.assertEqual(
            host_config.read_daemon_authority(
                "dayz-mcp", authority_dir=self.authority_dir
            ),
            self.record,
        )

    def test_unrepairable_directory_acl_failed_remedy_names_what_to_delete(
        self,
    ) -> None:
        from dayz_mcp import setup_cmd

        self.authority_dir.mkdir(parents=True)
        with mock.patch.object(
            host_config, "_authority_path_acl_restricted", return_value=False
        ):
            with self.assertRaises(host_config.HostConfigError) as caught:
                host_config.write_daemon_authority(
                    self.record, authority_dir=self.authority_dir
                )
        self.assertEqual(str(caught.exception), "daemon_authority_acl_failed")
        remedy = setup_cmd._PHASE_TWO_REMEDIES["daemon_authority_acl_failed"]
        self.assertIn("Delete", remedy)
        self.assertIn("daemon-authority", remedy)


class AuthorityFailClosedTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-fail-closed-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)
        self.launch = str(Path(sys.executable).resolve())
        self.authority_dir = self.root / "LocalAppData" / "DayZ_MCP" / "daemon-authority"
        self.record = _record(
            ["codex"],
            daemon=host_config.build_daemon_authority_record(
                server_name="dayz-mcp",
                clients=("codex",),
                launch_executable=Path(self.launch),
                client_args={"codex": tuple(_client_args("codex", self.keyfile))},
            )["daemon"],
        )

    def test_sddl_rejects_missing_expected_owner(self) -> None:
        sddl = (
            "O:S-1-5-21-999-999-999-1001"
            "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;S-1-5-21-999-999-999-1001)"
        )
        self.assertFalse(
            host_config._sddl_dacl_restricted(
                sddl, require_protected=True, expected_owner=None
            )
        )

    def test_current_user_sid_none_is_not_cached(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows token SID test")
        old_sid = host_config._AUTHORITY_USER_SID
        old_read = host_config._AUTHORITY_USER_SID_READ

        def restore() -> None:
            host_config._AUTHORITY_USER_SID = old_sid
            host_config._AUTHORITY_USER_SID_READ = old_read

        self.addCleanup(restore)
        host_config._AUTHORITY_USER_SID = None
        host_config._AUTHORITY_USER_SID_READ = False
        with mock.patch.object(
            host_config._authority_advapi32, "OpenProcessToken", return_value=0
        ):
            self.assertIsNone(host_config._windows_current_user_sid())
        self.assertFalse(host_config._AUTHORITY_USER_SID_READ)
        self.assertIsInstance(host_config._windows_current_user_sid(), str)

    def test_read_denies_when_user_sid_unavailable(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        host_config.write_daemon_authority(
            self.record, authority_dir=self.authority_dir
        )
        with mock.patch.object(
            host_config, "_windows_current_user_sid", return_value=None
        ):
            with self.assertRaises(host_config.HostConfigError) as caught:
                host_config.read_daemon_authority(
                    "dayz-mcp", authority_dir=self.authority_dir
                )
        self.assertEqual(str(caught.exception), "daemon_authority_invalid")

    def test_write_denies_when_user_sid_unavailable(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        with mock.patch.object(
            host_config, "_windows_current_user_sid", return_value=None
        ):
            with self.assertRaises(host_config.HostConfigError) as caught:
                host_config.write_daemon_authority(
                    self.record, authority_dir=self.authority_dir
                )
        self.assertEqual(str(caught.exception), "daemon_authority_acl_failed")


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
            "auto_spawn_daemon": True,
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

    def test_codex_only_installed_does_not_expect_claude(self) -> None:
        _write_restricted_record(
            self.authority_dir,
            _record(["codex"], daemon=self.valid_record["daemon"]),
        )
        with mock.patch.dict(self.sources_overrides, {"claude_config": None}):
            base = self.sources()
        sources = replace(base, installed=True)
        with mock.patch.object(doctor, "_check_halves", return_value=None):
            payload, exit_code = doctor.execute(sources)
        codes = [item.get("code") for item in self.findings(payload)]
        self.assertNotIn("CLI_NOT_PINNED", codes)
        self.assertEqual(self.authority_findings(payload), [])
        self.assertTrue(payload["daemon_authority"]["ok"])
        self.assertEqual(exit_code, 0)

    def test_claude_only_does_not_probe_codex(self) -> None:
        _write_restricted_record(
            self.authority_dir,
            _record(["claude"], daemon=self.valid_record["daemon"]),
        )
        calls: list[int] = []

        def codex_probe() -> tuple[int, str]:
            calls.append(1)
            return (0, codex_authority_text(self.COMMAND, str(self.keyfile)))

        with mock.patch.dict(self.sources_overrides, {"codex_config": codex_probe}):
            payload, _exit_code = doctor.execute(self.sources())
        self.assertEqual(calls, [])
        codes = [item.get("code") for item in self.findings(payload)]
        self.assertNotIn("CONFIG_PROBE_FAILED", codes)
        self.assertEqual(self.authority_findings(payload), [])


class AuthorityDoctorCliTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-cli-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.local_appdata = self.root / "LocalAppData"
        self.local_appdata.mkdir()
        self.state = self.local_appdata / "DayZ_MCP"
        self.authority_dir = self.state / "daemon-authority"
        self.home = self.root / "home"
        (self.home / ".codex").mkdir(parents=True)
        self.empty_path = self.root / "empty-path"
        self.empty_path.mkdir()
        self.keyfile = self.root / "shared.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)
        self.command = str(sys.executable)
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
        claude_text = CLAUDE_AUTHORITY_TEMPLATE.format(
            command=self.command, keyfile=str(self.keyfile)
        )
        self.claude_text = claude_text
        self.codex_text = codex_authority_text(self.command, str(self.keyfile))

    def make_sources(self) -> doctor.DoctorSources:
        return doctor.DoctorSources(
            claude_config=lambda: (0, self.claude_text),
            codex_config=lambda: (0, self.codex_text),
            listener_pid=lambda _port: None,
            process_argv=lambda _pid: None,
            daemon_status=lambda _port, _keyfile: clean_authority_status(),
            process_snapshot=lambda _names: {"known": True, "processes": []},
            process_identity=lambda _pid: {
                "error": "process_not_found",
                "exit_code": 4,
            },
            runtime_paths=doctor.RuntimePaths(
                self.state,
                self.state / "audit",
                self.state / "coordination.json",
                self.state / "runs.json",
            ),
            scan_roots=(),
            expected_command=self.command,
        )

    def run_main(self) -> tuple[int, dict[str, object]]:
        def fake_default_sources(
            policy: object, *, item: object = None, renewal_policy_path: object = None
        ) -> doctor.DoctorSources:
            return self.make_sources()

        buffer = io.StringIO()
        with mock.patch.object(
            doctor, "installed_venv_root", return_value=None
        ), mock.patch.object(
            doctor, "default_sources", side_effect=fake_default_sources
        ), redirect_stdout(buffer):
            code = doctor.main(["--daemon-policy", "normal", "--json"])
        return code, json.loads(buffer.getvalue())

    @staticmethod
    def findings(payload: dict[str, object]) -> list[dict[str, object]]:
        return [item for item in payload.get("findings", []) if isinstance(item, dict)]

    def write_codex_registration(self, port: int) -> None:
        args = _client_args("codex", self.keyfile, port=port, idle="12.5")
        quoted = ", ".join(json.dumps(argument) for argument in args)
        self.paths_codex().write_text(
            "[mcp_servers.dayz-mcp]\n"
            f"command = {json.dumps(self.command)}\n"
            f"args = [{quoted}]\n"
            f"tool_timeout_sec = {host_config.CODEX_TIMEOUT_SECONDS}\n",
            encoding="utf-8",
        )

    def paths_codex(self) -> Path:
        return self.home / ".codex" / "config.toml"

    def test_corrupt_record_main_reports_invalid_finding_with_remedy(self) -> None:
        _write_restricted_record(self.authority_dir, b"{corrupt\n")
        code, payload = self.run_main()
        self.assertEqual(code, 1, payload)
        findings = [item for item in self.findings(payload) if item.get("code") == "DAEMON_AUTHORITY_INVALID"]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], "FAIL")
        self.assertTrue(str(findings[0].get("remedy", "")).strip())
        self.assertFalse(payload["daemon_authority"]["ok"])

    def test_open_acl_record_main_reports_invalid_finding_with_remedy(self) -> None:
        self.authority_dir.mkdir(parents=True)
        (self.authority_dir / "daemon-authority.json").write_bytes(b"{corrupt\n")
        code, payload = self.run_main()
        self.assertEqual(code, 1, payload)
        findings = [item for item in self.findings(payload) if item.get("code") == "DAEMON_AUTHORITY_INVALID"]
        self.assertEqual(len(findings), 1)
        self.assertTrue(str(findings[0].get("remedy", "")).strip())

    def test_split_state_main_reports_mismatch_with_setup_remedy(self) -> None:
        self.write_codex_registration(8766)
        record = _record(
            ["codex"],
            daemon=_daemon_identity(
                launch=self.command, keyfile=self.keyfile, port=8765, idle="12.5"
            ),
        )
        _write_restricted_record(self.authority_dir, record)
        code, payload = self.run_main()
        self.assertEqual(code, 1, payload)
        findings = [
            item
            for item in self.findings(payload)
            if item.get("code") == "DAEMON_AUTHORITY_MISMATCH"
        ]
        self.assertEqual(len(findings), 1)
        self.assertIn("setup", str(findings[0].get("remedy", "")))
        self.assertFalse(payload["daemon_authority"]["ok"])

    def run_main_installed(self) -> tuple[int, dict[str, object]]:
        """doctor.main as on an installed wheel (installed_venv_root set)."""

        def fake_default_sources(
            policy: object, *, item: object = None, renewal_policy_path: object = None
        ) -> doctor.DoctorSources:
            return self.make_sources()

        buffer = io.StringIO()
        with mock.patch.object(
            doctor, "installed_venv_root", return_value=self.root / "venv"
        ), mock.patch.object(
            doctor, "default_sources", side_effect=fake_default_sources
        ), redirect_stdout(buffer):
            code = doctor.main(["--daemon-policy", "normal", "--json"])
        return code, json.loads(buffer.getvalue())

    def write_stale_unchosen_claude(self) -> None:
        # setup --clients codex leaves an older Claude entry untouched; it
        # points at another interpreter.
        stale = self.root / "old-venv" / "Scripts" / "python.exe"
        (self.home / ".claude.json").write_text(
            json.dumps(
                {"mcpServers": {"dayz-mcp": {"command": str(stale), "args": []}}}
            ),
            encoding="utf-8",
        )

    def test_installed_split_state_is_not_hijacked_by_unchosen_claude(self) -> None:
        self.write_stale_unchosen_claude()
        self.write_codex_registration(8766)
        record = _record(
            ["codex"],
            daemon=_daemon_identity(
                launch=self.command, keyfile=self.keyfile, port=8765, idle="12.5"
            ),
        )
        _write_restricted_record(self.authority_dir, record)
        code, payload = self.run_main_installed()
        self.assertEqual(code, 1, payload)
        codes = [item.get("code") for item in self.findings(payload)]
        self.assertNotIn("REGISTRATION_POINTS_ELSEWHERE", codes, payload)
        self.assertIn("DAEMON_AUTHORITY_MISMATCH", codes, payload)
        self.assertIn("daemon_authority", payload)

    def test_installed_corrupt_record_is_not_hijacked_by_unchosen_claude(self) -> None:
        self.write_stale_unchosen_claude()
        self.write_codex_registration(8765)
        _write_restricted_record(self.authority_dir, b"{corrupt\n")
        code, payload = self.run_main_installed()
        self.assertEqual(code, 1, payload)
        codes = [item.get("code") for item in self.findings(payload)]
        self.assertNotIn("REGISTRATION_POINTS_ELSEWHERE", codes, payload)
        self.assertIn("DAEMON_AUTHORITY_INVALID", codes, payload)

    def test_installed_without_record_keeps_registration_elsewhere(self) -> None:
        # Legacy (no record): the points-elsewhere diagnosis is unchanged.
        self.write_stale_unchosen_claude()
        self.write_codex_registration(8765)
        code, payload = self.run_main_installed()
        codes = [item.get("code") for item in self.findings(payload)]
        self.assertEqual(code, 1, payload)
        self.assertIn("REGISTRATION_POINTS_ELSEWHERE", codes, payload)

    @slow_test
    def test_junctioned_authority_dir_main_reports_invalid_not_failure(self) -> None:
        if os.name != "nt":
            self.skipTest("NTFS junction test")
        self.write_codex_registration(8765)
        target = self.root / "elsewhere-empty"
        target.mkdir()
        self.state.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(self.authority_dir), str(target)],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest("could not create a junction")
        self.addCleanup(lambda: os.path.isdir(self.authority_dir) and os.rmdir(self.authority_dir))
        code, payload = self.run_main()
        self.assertEqual(code, 1, payload)
        self.assertNotEqual(payload.get("error"), "diagnostic_failure", payload)
        findings = [
            item
            for item in self.findings(payload)
            if item.get("code") == "DAEMON_AUTHORITY_INVALID"
        ]
        self.assertEqual(len(findings), 1, payload)
        self.assertTrue(str(findings[0].get("remedy", "")).strip())


class AuthorityOwnerTest(unittest.TestCase):
    """The restricted folder and private file are born owned by the user."""

    def setUp(self) -> None:
        temp = TemporaryDirectory(prefix="daemon-authority-owner-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_mkdir_restricted_creates_folder_owned_by_current_user(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        target = self.root / "restricted"
        host_config._mkdir_restricted(target)
        self.assertEqual(
            owner_sid(target), host_config._windows_current_user_sid()
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(target, directory=True)
        )

    def test_mkdir_restricted_under_elevated_default_owner_is_user_owned(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        target = self.root / "elevated-default"
        with elevated_default_owner():
            host_config._mkdir_restricted(target)
        self.assertEqual(
            owner_sid(target), host_config._windows_current_user_sid()
        )

    def test_write_private_under_elevated_default_owner_is_user_owned(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows owner SID test")
        target = self.root / "record.staging"
        with elevated_default_owner():
            host_config._write_private(target, b"payload")
        self.assertEqual(target.read_bytes(), b"payload")
        self.assertEqual(
            owner_sid(target), host_config._windows_current_user_sid()
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(target, directory=False)
        )


if __name__ == "__main__":
    unittest.main()
