"""L6: semantic provenance, fail-closed controls, and safe cause metadata.

The within-resolution handles are explicit race doubles: Windows' production
FILE_SHARE_READ pins forbid that race. The between-request case uses real handles.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import control_client, daemon_policy, host_config
from tests._tiers import slow_test


class ProvenanceGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="provenance-l6-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = {"claude": self.root / ".claude.json",
                      "codex": self.root / "config.toml"}
        self.keyfile = self.root / "daemon.key"
        self.other_keyfile = self.root / "other.key"
        self.other_command = self.root / "other.exe"
        for path in (self.keyfile, self.other_keyfile, self.other_command):
            self._write(path, b"test-fixture-only")
        # Keys are private (0600); the POSIX reader refuses group/other read (#464).
        self.keyfile.chmod(0o600)
        self.other_keyfile.chmod(0o600)
        self.entries = {}
        for platform in self.paths:
            entry = {"command": str(Path(sys.executable).resolve()), "args": [
                "-m", "dayz_mcp", "--client", "--port", "18765",
                "--keyfile", str(self.keyfile), "--idle-timeout", "12.5",
                "--client-platform", platform]}
            if platform == "claude":
                entry.update(type="stdio", timeout=host_config.CLAUDE_TIMEOUT_MS)
            else:
                entry["tool_timeout_sec"] = host_config.CODEX_TIMEOUT_SECONDS
            self.entries[platform] = entry
        self._reset()
        resolve = host_config.resolve_daemon_provenance
        self.addCleanup(patch.stopall)
        patch.object(host_config, "resolve_daemon_provenance", side_effect=lambda: resolve(
            claude_path=self.paths["claude"], codex_path=self.paths["codex"])).start()
        self.policy = daemon_policy.load_normal_daemon_policy()
        identity = control_client.ControlIdentity(
            platform="codex", pid=os.getpid(), ppid=os.getppid(),
            started_at_utc="2026-09-08T00:00:00Z", session_id="provenance-l6")
        self.client = control_client.ControlClient(policy=self.policy, identity=identity)
        # The public ControlClient method runs; no sockets or daemon are used.
        self.send = patch.object(self.client._credential_provider, "request_with_refresh",
                                 return_value=(200, b'{"status":"ok"}')).start()

    def _write(self, path, raw):
        path.write_bytes(raw)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(path.stat().st_size, len(raw))

    def _raw(self, platform, entry, *, unrelated=False):
        if platform == "claude":
            obj = {"mcpServers": {"dayz-mcp": entry}}
            if unrelated:
                obj["uiState"] = {"lastOpened": "changed"}
                obj["mcpServers"]["unrelated"] = {"command": "unrelated-command"}
            return (json.dumps(obj, indent=2 if unrelated else None) + "\n").encode()
        prefix = 'model = "irrelevant-change"\n# rewritten\n' if unrelated else ''
        lines = [prefix + "[mcp_servers.dayz-mcp]"]
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in entry.items())
        if unrelated:
            lines.extend(['[mcp_servers.unrelated]', 'command = "unrelated-command"'])
        return ("\n".join(lines) + "\n").encode()

    def _reset(self):
        for platform, path in self.paths.items():
            self._write(path, self._raw(platform, self.entries[platform]))

    def _replace(self, platform, raw):
        path = self.paths[platform]
        old = path.stat()
        candidate = path.with_suffix(path.suffix + ".replacement")
        self._write(candidate, raw)
        candidate.replace(path)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(path.stat().st_size, len(raw))
        self.assertNotEqual((old.st_dev, old.st_ino),
                            (path.stat().st_dev, path.stat().st_ino))

    def _status(self):
        return asyncio.run(self.client.session_status())

    @contextmanager
    def _race(self, changes, *, reread=False):
        """Isolate content drift on one file; Windows pins forbid real concurrent writes."""
        owner = self
        opened = []
        class SnapshotHandle:
            def __init__(self, path):
                self.path = Path(path)
                self.raw = self.path.read_bytes()
                stat = self.path.stat()
                self.file_id = (stat.st_dev, stat.st_ino)
                self.closed = False
                opened.append(self)
            def read(self):
                return self.path.read_bytes() if reread else self.raw
            def identity(self):
                return self.file_id
            def close(self):
                self.closed = True
        native = host_config._local_native_executable()
        def rewrite_after_parse():
            for platform, raw in changes.items():
                path = owner.paths[platform]
                before = path.stat()
                owner._write(path, raw)
                after = path.stat()
                owner.assertEqual((before.st_dev, before.st_ino),
                                  (after.st_dev, after.st_ino))
            return native
        with patch.object(host_config, "_PinnedConfigFile", SnapshotHandle), patch.object(
            host_config, "_local_native_executable", side_effect=rewrite_after_parse
        ):
            try:
                yield
            finally:
                self.assertTrue(opened)
                self.assertTrue(all(handle.closed for handle in opened))

    def test_t1_same_registration_survives_whole_file_replacement(self):
        # This already passes on the old code: snapshots do not span requests.
        for platform in self.paths:
            self._replace(platform, self._raw(platform, self.entries[platform], unrelated=True))
        self.assertEqual(self._status(), {"status": "ok"})
        self.send.assert_called_once()
        # Within a resolution, formatting may drift but file identity must stay pinned.
        for platform in self.paths:
            for reread in (False, True):
                with self.subTest(platform=platform, phase="reread" if reread else "reopen"):
                    self._reset()
                    self.send.reset_mock()
                    raw = self._raw(platform, self.entries[platform], unrelated=True)
                    with self._race({platform: raw}, reread=reread):
                        self.assertEqual(self._status(), {"status": "ok"})
                    self.send.assert_called_once()

    @slow_test
    def test_t2_changed_registration_is_rejected_without_http(self):
        for platform in self.paths:
            for mutation in ("command", "keyfile", "timeout", "idle_timeout", "missing",
                             "unknown_field", "malformed", "bool_timeout"):
                entry = copy.deepcopy(self.entries[platform])
                timeout_key = "timeout" if platform == "claude" else "tool_timeout_sec"
                if mutation == "command":
                    entry["command"] = str(self.other_command)
                elif mutation == "keyfile":
                    entry["args"][entry["args"].index("--keyfile") + 1] = str(self.other_keyfile)
                elif mutation == "timeout":
                    entry[timeout_key] -= 1
                elif mutation == "idle_timeout":
                    entry["args"][entry["args"].index("--idle-timeout") + 1] = "13.0"
                elif mutation == "unknown_field":
                    entry["untrusted"] = "extra"
                elif mutation == "bool_timeout":
                    entry[timeout_key] = True
                raw = self._raw(platform, entry)
                if mutation == "missing":
                    raw = b'{}' if platform == "claude" else b'# removed\n'
                elif mutation == "malformed":
                    raw = b'\xff invalid file'
                for phase in ("between_requests", "reopen", "reread"):
                    with self.subTest(platform=platform, mutation=mutation, phase=phase):
                        self._reset()
                        self.send.reset_mock()
                        with self.assertRaises(control_client.ControlClientError) as caught:
                            if phase == "between_requests":
                                self._replace(platform, raw)
                                self._status()
                            else:
                                with self._race({platform: raw}, reread=phase == "reread"):
                                    self._status()
                        self.assertEqual(caught.exception.code,
                                         "client_policy_untrusted_open_new_session")
                        self.assertEqual(caught.exception.request_stage, "pre_request")
                        self.assertEqual(caught.exception.http_bytes_sent, 0)
                        self.send.assert_not_called()
        # Both hosts may agree on a different valid key: policy drift still rejects it.
        self._reset()
        for platform in self.paths:
            entry = copy.deepcopy(self.entries[platform])
            entry["args"][entry["args"].index("--keyfile") + 1] = str(self.other_keyfile)
            self._replace(platform, self._raw(platform, entry))
        with self.assertRaises(control_client.ControlClientError):
            self._status()
        self.send.assert_not_called()

    @slow_test
    def test_t3_rejection_cause_is_separate_safe_and_actionable(self):
        # Real loader paths: missing registration versus an I/O failure.
        self.paths["codex"].unlink()
        with self.assertRaises(control_client.ControlClientError) as caught:
            self._status()
        self.assertEqual(caught.exception.policy_cause,
                         "HostConfigError:daemon_provenance_incomplete")
        self._reset()
        if os.name == "nt":
            for api, failure, number in (
                ("CreateFileW", host_config._INVALID_HANDLE_VALUE, 32),
                ("SetFilePointerEx", 0, 5),
                ("ReadFile", 0, 5),
            ):
                with self.subTest(native_failure=api), patch.object(
                    host_config._kernel32, api, return_value=failure
                ), patch.object(host_config.ctypes, "get_last_error", return_value=number):
                    with self.assertRaises(control_client.ControlClientError) as caught:
                        self._status()
                    self.assertEqual(caught.exception.code,
                                     "client_policy_untrusted_open_new_session")
                    self.assertEqual(caught.exception.policy_cause, f"HostConfigError:{number}")
                    self.assertEqual(caught.exception.http_bytes_sent, 0)
        cases = [
            (host_config.HostConfigError("daemon_provenance_conflict"),
             "HostConfigError:daemon_provenance_conflict"),
            (host_config.HostConfigError("daemon_provenance_incomplete"),
             "HostConfigError:daemon_provenance_incomplete"),
            (ValueError("daemon_policy_drift"), "ValueError:daemon_policy_drift"),
            (PermissionError(13, "denied", str(self.keyfile)), "PermissionError:13"),
            (RuntimeError("sensitive/path and credentials"), "RuntimeError"),
        ]
        causes = []
        for exception, expected in cases:
            with self.subTest(cause=expected):
                with patch.object(host_config, "resolve_daemon_provenance", side_effect=exception):
                    with self.assertRaises(control_client.ControlClientError) as caught:
                        self._status()
                error = caught.exception
                self.assertEqual(error.code, "client_policy_untrusted_open_new_session")
                self.assertEqual(error.policy_cause, expected)
                self.assertEqual(error.request_stage, "pre_request")
                self.assertEqual(error.http_bytes_sent, 0)
                self.assertIn("host/operator", error.hint)
                self.assertIn("cannot open", error.hint)
                self.assertNotIn(str(self.keyfile), str(error))
                self.assertNotIn("sensitive", str(error))
                causes.append(error.policy_cause)
        self.assertEqual(len(set(causes)), len(cases))
        self.send.assert_not_called()



class SupervisedFlagRegistrationTests(unittest.TestCase):
    """--supervised may be registered, and widening that allowlist opened nothing else.

    The registrable options are a closed set (host_config._scan_raw_options). Adding a
    flag to it is the step that has to reach every client BEFORE any registration
    carries it: a client with the older list rejects the whole file with
    daemon_provenance_conflict, which is how a machine loses its MCP everywhere.
    Measured on 2026-09-10 by doing exactly that and reverting.
    """

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="supervised-reg-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = {"claude": self.root / ".claude.json",
                      "codex": self.root / "config.toml"}
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)

    def _entry(self, platform, extra=()):
        entry = {"command": str(Path(sys.executable).resolve()),
                 "args": ["-m", "dayz_mcp", "--client", *extra, "--port", "18765",
                          "--keyfile", str(self.keyfile), "--idle-timeout", "12.5",
                          "--client-platform", platform]}
        if platform == "claude":
            entry.update(type="stdio", timeout=host_config.CLAUDE_TIMEOUT_MS)
        else:
            entry["tool_timeout_sec"] = host_config.CODEX_TIMEOUT_SECONDS
        return entry

    def _write_pair(self, claude_extra=(), codex_extra=(), codex_lines=(), name="dayz-mcp"):
        claude = {"mcpServers": {name: self._entry("claude", claude_extra)}}
        self.paths["claude"].write_bytes((json.dumps(claude) + chr(10)).encode())
        entry = self._entry("codex", codex_extra)
        lines = [f"[mcp_servers.{name}]",
                 f"command = {json.dumps(entry['command'])}",
                 f"args = {json.dumps(entry['args'])}",
                 f"tool_timeout_sec = {host_config.CODEX_TIMEOUT_SECONDS}", *codex_lines, ""]
        self.paths["codex"].write_bytes(chr(10).join(lines).encode())

    def _resolve(self):
        return host_config.resolve_daemon_provenance(
            claude_path=self.paths["claude"], codex_path=self.paths["codex"]
        )

    def test_the_pair_without_the_flag_is_the_control_and_resolves(self):
        self._write_pair()
        self.assertEqual(self._resolve().port, 18765)

    def test_supervised_in_both_registrations_resolves(self):
        self._write_pair(("--supervised",), ("--supervised",))
        self.assertEqual(self._resolve().port, 18765)

    def test_supervised_may_differ_between_the_two_registrations(self):
        # Deliberate, and checked because it is easy to "fix" by mistake: --supervised
        # is a client-side concern that never reaches the daemon's argv, so it is not
        # part of _ClientRegistration and the two files may disagree about it. That is
        # what makes a per-platform rollout possible -- Claude supervised, Codex not --
        # while both still pin the same daemon.
        self._write_pair(("--supervised",), ())
        self.assertEqual(self._resolve().port, 18765)
        self._write_pair((), ("--supervised",))
        self.assertEqual(self._resolve().port, 18765)

    def test_a_real_daemon_difference_between_the_two_still_conflicts(self):
        # The control for the test above: what DOES reach the daemon still has to match,
        # or the widening would have quietly turned the pair check into a formality.
        other = self.root / "other.key"
        other.write_bytes(b"test-fixture-only")
        claude = {"mcpServers": {"dayz-mcp": self._entry("claude")}}
        self.paths["claude"].write_bytes((json.dumps(claude) + chr(10)).encode())
        entry = self._entry("codex")
        entry["args"][entry["args"].index(str(self.keyfile))] = str(other)
        lines = ["[mcp_servers.dayz-mcp]",
                 f"command = {json.dumps(entry['command'])}",
                 f"args = {json.dumps(entry['args'])}",
                 f"tool_timeout_sec = {host_config.CODEX_TIMEOUT_SECONDS}", ""]
        self.paths["codex"].write_bytes(chr(10).join(lines).encode())
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_the_allowlist_did_not_become_open(self):
        # LL-343: widening a filter opens the symmetric false negative. An unknown flag
        # must still be refused, or the registration stops being a closed contract.
        self._write_pair(("--totally-made-up",), ("--totally-made-up",))
        with self.assertRaises(host_config.HostConfigError):
            self._resolve()

    def test_the_flag_still_cannot_be_repeated(self):
        self._write_pair(("--supervised", "--supervised"), ("--supervised", "--supervised"))
        with self.assertRaises(host_config.HostConfigError):
            self._resolve()

    # fb-20261009-215009-ace5: the Codex app adds `enabled = true` to its entries.
    # True is Codex's own default, so the entry still pins the same daemon and must
    # resolve. Any other value, and the key on a Claude entry, stays a conflict.
    def test_codex_enabled_true_resolves(self):
        self._write_pair(codex_lines=("enabled = true",))
        self.assertEqual(self._resolve().port, 18765)

    def test_codex_enabled_other_values_conflict(self):
        for value in ("false", "1", '"true"', "[true]"):
            with self.subTest(value=value):
                self._write_pair(codex_lines=(f"enabled = {value}",))
                with self.assertRaises(host_config.HostConfigError) as caught:
                    self._resolve()
                self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_claude_enabled_key_still_conflicts(self):
        self._write_pair(codex_lines=("enabled = true",))
        claude = json.loads(self.paths["claude"].read_bytes())
        claude["mcpServers"]["dayz-mcp"]["enabled"] = True
        self.paths["claude"].write_bytes((json.dumps(claude) + chr(10)).encode())
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_codex_enabled_true_resolves_on_the_130_registration(self):
        # ace5 hit both entries; the 1.30 one is dayz-mcp-130 (--instance 130).
        instance = ("--instance", "130")
        self._write_pair(claude_extra=instance, codex_extra=instance,
                         codex_lines=("enabled = true",), name="dayz-mcp-130")
        provenance = host_config.resolve_daemon_provenance(
            claude_path=self.paths["claude"], codex_path=self.paths["codex"],
            server_name="dayz-mcp-130",
        )
        self.assertEqual(provenance.port, 18765)

    # fb-20261211-213409-60e0: choosing "always approve" for a tool in the Codex app
    # writes [mcp_servers.<name>.tools.<tool>] approval_mode = "...". That is a
    # client-side approval and never reaches the daemon, so the entry must resolve.
    def test_codex_tool_approval_written_by_the_app_resolves(self):
        self._write_pair(codex_lines=(
            "[mcp_servers.dayz-mcp.tools.bridge_status]", 'approval_mode = "approve"'))
        self.assertEqual(self._resolve().port, 18765)

    def test_codex_several_tool_approvals_and_enabled_resolve(self):
        self._write_pair(codex_lines=(
            "enabled = true",
            "[mcp_servers.dayz-mcp.tools.bridge_status]", 'approval_mode = "approve"',
            "[mcp_servers.dayz-mcp.tools.session_status]", 'approval_mode = "prompt"'))
        self.assertEqual(self._resolve().port, 18765)

    def test_codex_tool_approval_resolves_on_the_130_registration(self):
        instance = ("--instance", "130")
        self._write_pair(claude_extra=instance, codex_extra=instance, name="dayz-mcp-130",
                         codex_lines=("[mcp_servers.dayz-mcp-130.tools.bridge_status]",
                                      'approval_mode = "approve"'))
        provenance = host_config.resolve_daemon_provenance(
            claude_path=self.paths["claude"], codex_path=self.paths["codex"],
            server_name="dayz-mcp-130",
        )
        self.assertEqual(provenance.port, 18765)

    def test_codex_tools_other_shapes_still_conflict(self):
        # Only {tool: {approval_mode: <string>}} is tolerated; anything else under
        # `tools` could carry something the daemon contract does not know about.
        for lines in (
            ('tools = "approve"',),
            ("tools = []",),
            ('tools = { bridge_status = "approve" }',),
            ("[mcp_servers.dayz-mcp.tools.bridge_status]", "approval_mode = true"),
            ("[mcp_servers.dayz-mcp.tools.bridge_status]", 'approval_mode = "approve"',
             'command = "other.exe"'),
            ("[mcp_servers.dayz-mcp.tools.bridge_status]",),
        ):
            with self.subTest(lines=lines):
                self._write_pair(codex_lines=lines)
                with self.assertRaises(host_config.HostConfigError) as caught:
                    self._resolve()
                self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_claude_tools_key_still_conflicts(self):
        self._write_pair()
        claude = json.loads(self.paths["claude"].read_bytes())
        claude["mcpServers"]["dayz-mcp"]["tools"] = {"bridge_status": {"approval_mode": "approve"}}
        self.paths["claude"].write_bytes((json.dumps(claude) + chr(10)).encode())
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_a_second_unknown_codex_key_still_conflicts(self):
        self._write_pair(codex_lines=("enabled = true", 'untrusted = "extra"'))
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")


class ClaudeOnlyProvenanceTests(unittest.TestCase):
    """Issue #422: Claude-only hosts resolve when no Codex config file exists."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="claude-only-prov-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = {
            "claude": self.root / ".claude.json",
            "codex": self.root / "config.toml",
        }
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)

    def _entry(self, platform: str, *, port: int = 18765) -> dict:
        entry = {
            "command": str(Path(sys.executable).resolve()),
            "args": [
                "-m",
                "dayz_mcp",
                "--client",
                "--port",
                str(port),
                "--keyfile",
                str(self.keyfile),
                "--idle-timeout",
                "12.5",
                "--client-platform",
                platform,
            ],
        }
        if platform == "claude":
            entry.update(type="stdio", timeout=host_config.CLAUDE_TIMEOUT_MS)
        else:
            entry["tool_timeout_sec"] = host_config.CODEX_TIMEOUT_SECONDS
        return entry

    def _write_claude(self, *, port: int = 18765, name: str = "dayz-mcp") -> None:
        claude = {"mcpServers": {name: self._entry("claude", port=port)}}
        self.paths["claude"].write_bytes((json.dumps(claude) + "\n").encode("utf-8"))

    def _write_codex(self, *, port: int = 18765, name: str = "dayz-mcp") -> None:
        entry = self._entry("codex", port=port)
        lines = [
            f"[mcp_servers.{name}]",
            f"command = {json.dumps(entry['command'])}",
            f"args = {json.dumps(entry['args'])}",
            f"tool_timeout_sec = {host_config.CODEX_TIMEOUT_SECONDS}",
            "",
        ]
        self.paths["codex"].write_bytes("\n".join(lines).encode("utf-8"))

    def _resolve(self):
        return host_config.resolve_daemon_provenance(
            claude_path=self.paths["claude"], codex_path=self.paths["codex"]
        )

    def test_claude_only_without_codex_file_resolves_with_claude_argv(self):
        self._write_claude()
        self.assertFalse(os.path.lexists(self.paths["codex"]))
        claude_only = self._resolve()
        self.assertEqual(claude_only.port, 18765)
        self.assertEqual(claude_only.keyfile, str(self.keyfile))
        self.assertEqual(
            claude_only.launch_executable, str(Path(sys.executable).resolve())
        )
        self.assertIn("--daemon", claude_only.argv)
        self.assertIn("18765", claude_only.argv)
        self.assertIn(str(self.keyfile), claude_only.argv)

        # Same argv/cwd/fields as when Codex is also present and matches.
        self._write_codex()
        dual = self._resolve()
        self.assertEqual(claude_only, dual)

        # Normal daemon policy loads and revalidates cleanly in Claude-only mode.
        self.paths["codex"].unlink()
        real_resolve = host_config.resolve_daemon_provenance
        with patch.object(
            host_config,
            "resolve_daemon_provenance",
            side_effect=lambda: real_resolve(
                claude_path=self.paths["claude"], codex_path=self.paths["codex"]
            ),
        ):
            policy = daemon_policy.load_normal_daemon_policy()
            policy.revalidate()

    def test_codex_file_exists_without_entry_still_incomplete(self):
        self._write_claude()
        for raw in (b"", b'[mcp_servers.other]\ncommand = "x"\nargs = []\n'):
            with self.subTest(raw=raw):
                self.paths["codex"].write_bytes(raw)
                with self.assertRaises(host_config.HostConfigError) as caught:
                    self._resolve()
                self.assertEqual(str(caught.exception), "daemon_provenance_incomplete")

    def test_only_codex_registered_without_claude_still_incomplete(self):
        self._write_codex()
        self.assertFalse(os.path.lexists(self.paths["claude"]))
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_incomplete")

    def test_both_registered_different_still_conflict(self):
        self._write_claude(port=18765)
        self._write_codex(port=18766)
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_neither_registered_still_unavailable(self):
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_unavailable")

        self.paths["claude"].write_bytes(b'{"mcpServers": {}}\n')
        self.paths["codex"].write_bytes(b"")
        with self.assertRaises(host_config.HostConfigError) as caught:
            self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_unavailable")

    def test_codex_file_appearing_between_reads_still_conflicts(self):
        self._write_claude()
        real_native = host_config._local_native_executable

        def appear_mid_resolution() -> str:
            self._write_codex()
            return real_native()

        with patch.object(
            host_config, "_local_native_executable", side_effect=appear_mid_resolution
        ):
            with self.assertRaises(host_config.HostConfigError) as caught:
                self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")


class CodexInspectionFailClosedTests(unittest.TestCase):
    """Issue #422 round 3: fail closed when the Codex path or parents cannot be inspected."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="codex-fail-closed-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.codex_dir = self.root / ".codex"
        self.paths = {
            "claude": self.root / ".claude.json",
            "codex": self.codex_dir / "config.toml",
        }
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)

    def _write_claude(self, *, port: int = 18765) -> None:
        entry = {
            "type": "stdio",
            "command": str(Path(sys.executable).resolve()),
            "args": [
                "-m",
                "dayz_mcp",
                "--client",
                "--port",
                str(port),
                "--keyfile",
                str(self.keyfile),
                "--idle-timeout",
                "12.5",
                "--client-platform",
                "claude",
            ],
            "timeout": host_config.CLAUDE_TIMEOUT_MS,
        }
        claude = {"mcpServers": {"dayz-mcp": entry}}
        self.paths["claude"].write_bytes((json.dumps(claude) + "\n").encode("utf-8"))

    def _resolve(self):
        return host_config.resolve_daemon_provenance(
            claude_path=self.paths["claude"], codex_path=self.paths["codex"]
        )

    def test_claude_registered_without_codex_file_resolves_claude_only(self):
        self._write_claude()
        self.assertFalse(os.path.lexists(self.codex_dir))
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)
        self.assertEqual(provenance.keyfile, str(self.keyfile))
        self.assertFalse(getattr(provenance, "_codex_present", True))

        # Existing empty .codex directory without config.toml also resolves Claude-only.
        self.codex_dir.mkdir()
        provenance = self._resolve()
        self.assertEqual(provenance.port, 18765)
        self.assertFalse(getattr(provenance, "_codex_present", True))

    def test_lstat_permission_error_on_codex_path_conflicts(self):
        self._write_claude()
        codex_target = Path(os.path.abspath(self.paths["codex"]))
        real_lstat = os.lstat

        def deny_codex_lstat(path, *args, **kwargs):
            if (
                isinstance(path, (str, os.PathLike))
                and Path(os.path.abspath(path)) == codex_target
            ):
                raise PermissionError(13, "Permission denied", str(path))
            return real_lstat(path, *args, **kwargs)

        with patch.object(host_config.os, "lstat", side_effect=deny_codex_lstat):
            with self.assertRaises(host_config.HostConfigError) as caught:
                self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

        # Also fail closed if PermissionError happens on the re-check loop.
        seen_codex = 0

        def deny_second_codex_lstat(path, *args, **kwargs):
            nonlocal seen_codex
            if (
                isinstance(path, (str, os.PathLike))
                and Path(os.path.abspath(path)) == codex_target
            ):
                seen_codex += 1
                if seen_codex >= 2:
                    raise PermissionError(13, "Permission denied", str(path))
            return real_lstat(path, *args, **kwargs)

        with patch.object(host_config.os, "lstat", side_effect=deny_second_codex_lstat):
            with self.assertRaises(host_config.HostConfigError) as caught:
                self._resolve()
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")
        self.assertGreaterEqual(seen_codex, 2)

    def test_get_file_attributes_non_absent_error_on_codex_parent_conflicts(self):
        self._write_claude()
        codex_parent = Path(os.path.abspath(self.codex_dir))
        codex_abs = Path(os.path.abspath(self.paths["codex"]))

        if os.name == "nt":
            real_attrs = host_config._win_file_attributes

            for winerror in (5, 32):
                with self.subTest(winerror=winerror):
                    def fail_parent(path: Path, code: int = winerror) -> tuple[int, int]:
                        if Path(os.path.abspath(path)) == codex_parent:
                            return host_config._INVALID_FILE_ATTRIBUTES, code
                        return real_attrs(path)

                    with patch.object(
                        host_config, "_win_file_attributes", side_effect=fail_parent
                    ):
                        with self.assertRaises(host_config.HostConfigError) as caught:
                            self._resolve()
                    self.assertEqual(str(caught.exception), "daemon_provenance_conflict")
                    self.assertEqual(caught.exception.winerror, winerror)

            # Control: ERROR_FILE_NOT_FOUND (2) and ERROR_PATH_NOT_FOUND (3) count as absent.
            for winerror in (2, 3):
                with self.subTest(absent_winerror=winerror):
                    def absent_parent(path: Path, code: int = winerror) -> tuple[int, int]:
                        if Path(os.path.abspath(path)) == codex_parent:
                            return host_config._INVALID_FILE_ATTRIBUTES, code
                        return real_attrs(path)

                    with patch.object(
                        host_config, "_win_file_attributes", side_effect=absent_parent
                    ):
                        provenance = self._resolve()
                    self.assertEqual(provenance.port, 18765)
        else:
            for winerror in (5, 32):
                with self.subTest(winerror=winerror):
                    def fail_parent(path: Path, code: int = winerror) -> tuple[int, int]:
                        if Path(os.path.abspath(path)) == codex_parent:
                            return host_config._INVALID_FILE_ATTRIBUTES, code
                        return 0x10, 0

                    with patch.object(
                        host_config, "_win_file_attributes", side_effect=fail_parent
                    ):
                        with self.assertRaises(host_config.HostConfigError) as caught:
                            host_config._assert_no_reparse_parents_win(codex_abs)
                    self.assertEqual(str(caught.exception), "daemon_provenance_conflict")
                    self.assertEqual(caught.exception.winerror, winerror)

            for winerror in (2, 3):
                with self.subTest(absent_winerror=winerror):
                    def absent_parent(path: Path, code: int = winerror) -> tuple[int, int]:
                        if Path(os.path.abspath(path)) == codex_parent:
                            return host_config._INVALID_FILE_ATTRIBUTES, code
                        return 0x10, 0

                    with patch.object(
                        host_config, "_win_file_attributes", side_effect=absent_parent
                    ):
                        with self.assertRaises(host_config._PinnedConfigMissing):
                            host_config._assert_no_reparse_parents_win(codex_abs)

            # On POSIX, PermissionError on a parent directory also conflicts end-to-end.
            real_lstat = os.lstat

            def deny_parent_lstat(path, *args, **kwargs):
                if (
                    isinstance(path, (str, os.PathLike))
                    and Path(os.path.abspath(path)) == codex_parent
                ):
                    raise PermissionError(13, "Permission denied", str(path))
                return real_lstat(path, *args, **kwargs)

            with patch.object(host_config.os, "lstat", side_effect=deny_parent_lstat):
                with self.assertRaises(host_config.HostConfigError) as caught:
                    self._resolve()
            self.assertEqual(str(caught.exception), "daemon_provenance_conflict")


if __name__ == "__main__":
    unittest.main()
