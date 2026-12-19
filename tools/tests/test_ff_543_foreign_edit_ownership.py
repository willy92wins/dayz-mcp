"""#543: the install rollback must not claim, or lose, another writer's edit.

F1: the post-add verification never records a different readback as its own
(merged in #552; kept here as a regression guard).

F2: a foreign edit of another ``mcpServers`` key (another server added, or
Claude Code updating its own keys) leaves the timeouts journal in
restore_conflict but leaves the dayz-mcp entry equal to the desired one, so no
registration role was preserved. The rollback now releases both journals of
that attempt instead of orphaning the timeouts journal, keeps the foreign edit,
restores the previous dayz-mcp registration, and stops with
``registration_host_config_foreign_edit``; the next run registers normally.

P1-A: the add of a client returns, then another writer removes the dayz-mcp
entry. The removal is preserved instead of undone by the rollback.

P1-B: the release of the timeouts journal can fail transiently (another
program holds the config file: registration_config_busy) or be cut by a crash.
Both journals are kept tied to the same attempt, and the next run completes
the release instead of refusing with registration_recovery_conflict forever.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

FOREIGN = "foreign-server"
POSIX = os.name != "nt"


def _document_bytes(document: dict) -> bytes:
    return (json.dumps(document, indent=2) + "\n").encode()


class SameFileProvider:
    """A provider whose entry is the dayz-mcp entry of one .claude.json."""

    def __init__(self, path: Path, name: str = "dayz-mcp") -> None:
        self.path = path
        self.name = name

    def get(self, role: str):
        from install_mcp import RegistrationSpec

        entry = json.loads(self.path.read_bytes()).get("mcpServers", {}).get(self.name)
        if not isinstance(entry, dict):
            return None
        return RegistrationSpec(Path(entry["command"]), tuple(entry["args"]))

    def _store(self, document: dict) -> None:
        self.path.write_bytes(_document_bytes(document))

    def remove(self, role: str) -> None:
        document = json.loads(self.path.read_bytes())
        document["mcpServers"].pop(self.name, None)
        self._store(document)

    def add(self, role: str, spec) -> None:
        document = json.loads(self.path.read_bytes())
        document.setdefault("mcpServers", {})[self.name] = {
            "type": "stdio",
            "command": str(spec.command),
            "args": list(spec.arguments),
        }
        self._store(document)


class TwoFileProvider:
    """Claude JSON and Codex TOML keeping every other key and server."""

    def __init__(self, claude: Path, codex: Path, name: str = "dayz-mcp") -> None:
        self.claude = claude
        self.codex = codex
        self.name = name

    def get(self, role: str):
        from install_mcp import RegistrationSpec

        if role == "CLAUDE":
            entry = json.loads(self.claude.read_bytes()).get("mcpServers", {}).get(self.name)
        else:
            entry = tomllib.loads(self.codex.read_text(encoding="utf-8")).get(
                "mcp_servers", {}
            ).get(self.name)
        if not isinstance(entry, dict):
            return None
        return RegistrationSpec(Path(entry["command"]), tuple(entry["args"]))

    def _codex_pattern(self) -> re.Pattern[str]:
        return re.compile(
            r"(?ms)^\s*\[mcp_servers\." + re.escape(self.name) + r"\]\s*(?:#.*)?$.*?(?=^[ \t]*\[|\Z)"
        )

    def remove(self, role: str) -> None:
        if role == "CLAUDE":
            document = json.loads(self.claude.read_bytes())
            document["mcpServers"].pop(self.name, None)
            self.claude.write_bytes(_document_bytes(document))
            return
        text = self.codex.read_text(encoding="utf-8")
        updated = self._codex_pattern().sub("", text).rstrip("\n")
        self.codex.write_text(updated + ("\n" if updated else ""), encoding="utf-8")

    def add(self, role: str, spec) -> None:
        if role == "CLAUDE":
            document = json.loads(self.claude.read_bytes())
            document.setdefault("mcpServers", {})[self.name] = {
                "type": "stdio",
                "command": str(spec.command),
                "args": list(spec.arguments),
            }
            self.claude.write_bytes(_document_bytes(document))
            return
        self.remove("CODEX")
        existing = self.codex.read_text(encoding="utf-8") if self.codex.exists() else ""
        if existing and not existing.endswith("\n"):
            existing += "\n"
        quoted = ", ".join(json.dumps(arg) for arg in spec.arguments)
        section = (
            f"[mcp_servers.{self.name}]\n"
            f"command = {json.dumps(str(spec.command))}\n"
            f"args = [{quoted}]\n"
        )
        self.codex.write_text(existing + section, encoding="utf-8")


class _CliConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(os.path.realpath(self.temporary.name))
        self.claude = self.root / ".claude.json"
        self.claude.write_bytes(
            _document_bytes(
                {
                    "mcpServers": {
                        "dayz-mcp": {
                            "type": "stdio",
                            "command": "/opt/venv/bin/python",
                            "args": ["-m", "dayz_mcp", "--client"],
                        }
                    }
                }
            )
        )
        self.journal = self.root / "reg-journal" / "dayz-mcp"
        self.host_journal = self.root / "host-journal"

    def _desired(self):
        from install_mcp import RegistrationSpec

        return {
            "CLAUDE": RegistrationSpec(
                Path("/opt/new/bin/python"), ("-m", "dayz_mcp", "--client")
            )
        }

    def _entry(self) -> dict:
        return json.loads(self.claude.read_bytes())["mcpServers"]["dayz-mcp"]

    def _edit_command(self, command: str) -> None:
        document = json.loads(self.claude.read_bytes())
        document["mcpServers"]["dayz-mcp"]["command"] = command
        self.claude.write_bytes(_document_bytes(document))

    def _remove_entry(self) -> None:
        document = json.loads(self.claude.read_bytes())
        document["mcpServers"].pop("dayz-mcp", None)
        self.claude.write_bytes(_document_bytes(document))

    def _add_foreign_server(self) -> None:
        document = json.loads(self.claude.read_bytes())
        document["mcpServers"][FOREIGN] = {
            "type": "stdio",
            "command": "/bin/true",
            "args": [],
        }
        self.claude.write_bytes(_document_bytes(document))

    def _register(self, **kwargs):
        import install_mcp

        return install_mcp.register_transaction(
            SameFileProvider(self.claude),
            self._desired(),
            journal_root=self.root / "reg-journal",
            **kwargs,
        )

    # -- F1 ---------------------------------------------------------------

    def test_f1_an_edit_made_right_after_our_add_is_kept_by_the_rollback(self) -> None:
        import install_mcp

        def edit(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                self._edit_command("/bin/edited-command")

        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_rollback_preserved_foreign_edit$",
        ):
            self._register(fault_injector=edit)
        self.assertEqual(self._entry()["command"], "/bin/edited-command")
        self.assertTrue(self.journal.exists())
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], ["CLAUDE"])

    # -- F2: real host-config transaction ---------------------------------

    @unittest.skipUnless(POSIX, "the POSIX host-config transaction")
    def test_f2_a_foreign_server_added_during_the_timeouts_write_is_kept_and_does_not_wedge(
        self,
    ) -> None:
        import install_mcp

        def edit(phase: str) -> None:
            if phase == "after_write_claude":
                self._add_foreign_server()

        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_host_config_foreign_edit$",
        ) as raised:
            self._register(
                host_configs=(self.claude,),
                host_journal_root=self.host_journal,
                fault_injector=edit,
            )
        self.assertIn("again", getattr(raised.exception, "remedy", "") or "")
        # The foreign server is kept and the previous dayz-mcp entry is back.
        document = json.loads(self.claude.read_bytes())
        self.assertEqual(document["mcpServers"][FOREIGN]["command"], "/bin/true")
        self.assertEqual(
            document["mcpServers"]["dayz-mcp"]["command"], "/opt/venv/bin/python"
        )
        # No orphaned journal is left behind to wedge later runs.
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

        # The next run registers and keeps the other server.
        self._register(
            host_configs=(self.claude,),
            host_journal_root=self.host_journal,
        )
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

    # -- F2: timeouts journal left in restore_conflict --------------------

    def _leave_restore_conflict(
        self,
        claude_path: Path,
        codex_path: Path | None = None,
        *,
        journal_root: Path | None = None,
        server_name: str = "dayz-mcp",
        attempt: str | None = None,
        fault_injector=None,
    ) -> None:
        """Leave the bytes and timeouts journal a foreign key edit leaves."""
        from dayz_mcp import host_config

        claude_path = Path(claude_path)
        original = claude_path.read_bytes()
        target = host_config.build_claude_target(original, server_name)
        journal = (
            Path(journal_root)
            if journal_root is not None
            else host_config._default_journal_root()
        )
        host_config._mkdir_restricted(journal)
        manifest = host_config._journal_payload(
            {"claude": claude_path},
            {"claude": {"volume_serial": 0, "file_id": "0"}},
            {"claude": original},
            {"claude": target},
        )
        if attempt is not None:
            manifest["attempt"] = attempt
        manifest["status"] = "restore_conflict"
        manifest["restore_roles"] = []
        manifest["conflict_roles"] = ["claude"]
        manifest["recovery_source"] = host_config._encode_recovery_sources({})
        host_config._persist_manifest(journal, manifest)
        document = json.loads(target)
        document["mcpServers"][FOREIGN] = {
            "type": "stdio",
            "command": "/bin/true",
            "args": [],
        }
        claude_path.write_bytes(_document_bytes(document))

    def _f2_stub(self, *, foreign_attempt: str | None = None):
        import install_mcp
        from dayz_mcp.host_config import HostConfigError

        real_apply = install_mcp.apply_host_timeouts
        calls = {"count": 0}

        def apply(claude_path, codex_path=None, **kwargs):
            calls["count"] += 1
            if calls["count"] > 1:
                return real_apply(claude_path, codex_path, **kwargs)
            values = dict(kwargs)
            if foreign_attempt is not None:
                values["attempt"] = foreign_attempt
            self._leave_restore_conflict(claude_path, codex_path, **values)
            raise HostConfigError("registration_config_rollback_conflict")

        return real_apply, apply

    # -- P1: a tolerated outside-entry edit still restores the entry -----

    def test_p1_a_tolerated_outside_edit_keeps_the_snapshot_entry_keys(self) -> None:
        import install_mcp

        document = json.loads(self.claude.read_bytes())
        document["mcpServers"]["dayz-mcp"]["timeout"] = 604800000
        self.claude.write_bytes(_document_bytes(document))

        _real, apply = self._f2_stub()
        with patch.object(install_mcp, "apply_host_timeouts", apply):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_host_config_foreign_edit$",
            ):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        document = json.loads(self.claude.read_bytes())
        entry = document["mcpServers"]["dayz-mcp"]
        self.assertEqual(entry["timeout"], 604800000)
        self.assertEqual(entry["command"], "/opt/venv/bin/python")
        self.assertEqual(entry["args"], ["-m", "dayz_mcp", "--client"])
        self.assertEqual(document["mcpServers"][FOREIGN]["command"], "/bin/true")
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

        self._register(
            host_configs=(self.claude,), host_journal_root=self.host_journal
        )
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

    def test_p1_a_foreign_removal_during_the_rollback_manifest_is_preserved(
        self,
    ) -> None:
        import install_mcp

        def fail(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                raise RuntimeError("cut into the rollback")

        real_write = install_mcp._write_registration_manifest
        removed = {"done": False}

        def write_and_remove(journal, manifest):
            if not removed["done"] and manifest.get("rollback_removed"):
                removed["done"] = True
                self._remove_entry()
            real_write(journal, manifest)

        with patch.object(
            install_mcp, "_write_registration_manifest", write_and_remove
        ):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_rollback_preserved_foreign_edit$",
            ):
                self._register(fault_injector=fail)
        self.assertTrue(removed["done"])
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], ["CLAUDE"])
        self.assertEqual(manifest["rollback_removed"], [])
        self._register()
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertFalse(self.journal.exists())

    def test_f2_a_stubbed_restore_conflict_releases_both_journals(self) -> None:
        import install_mcp

        _real, apply = self._f2_stub()
        with patch.object(install_mcp, "apply_host_timeouts", apply):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_host_config_foreign_edit$",
            ):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

        self._register(
            host_configs=(self.claude,), host_journal_root=self.host_journal
        )
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )

    def test_f2_a_timeouts_journal_of_another_attempt_is_never_released(self) -> None:
        import install_mcp

        _real, apply = self._f2_stub(foreign_attempt="0" * 32)
        with patch.object(install_mcp, "apply_host_timeouts", apply):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError, "^registration_transaction_failed$"
            ):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        self.assertEqual(
            Path(self._entry()["command"]), Path("/opt/venv/bin/python")
        )
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError, "^registration_recovery_conflict$"
        ) as raised:
            self._register(
                host_configs=(self.claude,), host_journal_root=self.host_journal
            )
        self.assertIn("another", getattr(raised.exception, "remedy", "") or "")
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )

    # -- P1-A: a removal made after our add returned ----------------------

    def test_p1_a_removal_made_after_our_add_is_not_undone_by_the_rollback(self) -> None:
        import install_mcp

        def remove_after_our_add(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                self._remove_entry()

        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_rollback_preserved_foreign_edit$",
        ):
            self._register(fault_injector=remove_after_our_add)
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], ["CLAUDE"])
        self.assertEqual(manifest["rollback_removed"], [])
        # An absent entry is a resolved preserved role, so the next run
        # recovers and registers instead of refusing.
        self._register()
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertFalse(self.journal.exists())

    # -- P1-B: transient lock or crash while releasing the journals -------

    def test_p1_b_a_transient_lock_release_is_completed_by_the_next_run(self) -> None:
        import install_mcp
        from dayz_mcp import host_config

        _real, apply = self._f2_stub()
        real_open_both = host_config._open_both
        state = {"busy": 0}
        host_activity = {"armed": False}

        def tracking_open_both(paths, *args, **kwargs):
            if host_activity["armed"] and state["busy"] == 0:
                state["busy"] = 1
                raise host_config.HostConfigError("registration_config_busy")
            return real_open_both(paths, *args, **kwargs)

        def apply_arming(claude_path, codex_path=None, **kwargs):
            host_activity["armed"] = True
            return apply(claude_path, codex_path, **kwargs)

        with patch.object(install_mcp, "apply_host_timeouts", apply_arming), patch.object(
            host_config, "_open_both", tracking_open_both
        ):
            with self.assertRaises(install_mcp.InstallerExecutionError):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        self.assertEqual(state["busy"], 1)
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest.get("preserved", []), [])

        # The lock is gone: the next run completes the release and registers.
        self._register(
            host_configs=(self.claude,), host_journal_root=self.host_journal
        )
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

    @unittest.skipUnless(POSIX, "the POSIX host-config transaction")
    def test_p1_b_a_crash_after_release_is_recovered_by_the_next_run(self) -> None:
        import install_mcp

        def edit(phase: str) -> None:
            if phase == "after_write_claude":
                self._add_foreign_server()

        real_cleanup = install_mcp._cleanup_registration_journal
        crashed = {"once": False}

        def cut_after_release(journal):
            if not crashed["once"]:
                crashed["once"] = True
                raise install_mcp.RegistrationCrash("cut before registration cleanup")
            return real_cleanup(journal)

        with patch.object(
            install_mcp, "_cleanup_registration_journal", cut_after_release
        ):
            with self.assertRaises(install_mcp.RegistrationCrash):
                self._register(
                    host_configs=(self.claude,),
                    host_journal_root=self.host_journal,
                    fault_injector=edit,
                )
        # The timeouts journal was released; only the registration journal is
        # left, and the foreign edit is still there.
        self.assertFalse(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )

        self._register(
            host_configs=(self.claude,), host_journal_root=self.host_journal
        )
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

    @unittest.skipUnless(POSIX, "the POSIX host-config transaction")
    def test_p1_b_a_crash_before_release_recovers_an_old_wedge_without_rollback_removed(
        self,
    ) -> None:
        import install_mcp

        def edit(phase: str) -> None:
            if phase == "after_write_claude":
                self._add_foreign_server()

        def cut(*_args, **_kwargs):
            raise install_mcp.RegistrationCrash("cut before release")

        with patch.object(install_mcp, "_release_host_journal_after_rollback", cut):
            with self.assertRaises(install_mcp.RegistrationCrash):
                self._register(
                    host_configs=(self.claude,),
                    host_journal_root=self.host_journal,
                    fault_injector=edit,
                )
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        # Strip the field the pre-fix installer did not write: the next run
        # must still recover the journals instead of refusing forever.
        manifest_path = self.journal / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest.pop("rollback_removed", None)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        self._register(
            host_configs=(self.claude,), host_journal_root=self.host_journal
        )
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

    def test_p1_b_a_removal_after_the_rollback_is_not_reactivated_by_the_retry(
        self,
    ) -> None:
        import install_mcp
        from dayz_mcp import host_config

        _real, apply = self._f2_stub()
        real_open_both = host_config._open_both
        state = {"busy": 0}
        host_activity = {"armed": False}

        def tracking_open_both(paths, *args, **kwargs):
            if host_activity["armed"] and state["busy"] == 0:
                state["busy"] = 1
                raise host_config.HostConfigError("registration_config_busy")
            return real_open_both(paths, *args, **kwargs)

        def apply_arming(claude_path, codex_path=None, **kwargs):
            host_activity["armed"] = True
            return apply(claude_path, codex_path, **kwargs)

        with patch.object(install_mcp, "apply_host_timeouts", apply_arming), patch.object(
            host_config, "_open_both", tracking_open_both
        ):
            with self.assertRaises(install_mcp.InstallerExecutionError):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        self.assertEqual(state["busy"], 1)
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        self.assertEqual(
            Path(self._entry()["command"]), Path("/opt/venv/bin/python")
        )

        # Another program removes the restored entry after the rollback
        # completed; the retry must not put the previous registration back.
        self._remove_entry()
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_recovery_conflict$",
        ):
            self._register(
                host_configs=(self.claude,), host_journal_root=self.host_journal
            )
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())

    # -- Dual client: one file conflicts, the other keeps its snapshot -----

    @unittest.skipUnless(POSIX, "the POSIX host-config transaction")
    def test_f2_dual_client_restores_the_other_file_and_keeps_the_foreign_edit(
        self,
    ) -> None:
        import install_mcp

        codex = self.root / "codex.toml"
        codex.write_text(
            "[mcp_servers.dayz-mcp]\n"
            'command = "/opt/venv/bin/python"\n'
            'args = ["-m", "dayz_mcp", "--client"]\n'
            "tool_timeout_sec = 604800\n",
            encoding="utf-8",
        )
        # Give Claude's pre-install entry a key the CLI drops, so restoring its
        # snapshot is observable while Codex keeps the foreign section.
        document = json.loads(self.claude.read_bytes())
        document["mcpServers"]["dayz-mcp"]["timeout"] = 604800000
        self.claude.write_bytes(_document_bytes(document))
        claude_before = self.claude.read_bytes()
        provider = TwoFileProvider(self.claude, codex)
        desired = {
            "CLAUDE": install_mcp.RegistrationSpec(
                Path("/opt/new/bin/python"), ("-m", "dayz_mcp", "--client")
            ),
            "CODEX": install_mcp.RegistrationSpec(
                Path("/opt/new/bin/python"), ("-m", "dayz_mcp", "--client")
            ),
        }

        def edit(phase: str) -> None:
            if phase == "after_write_codex":
                text = codex.read_text(encoding="utf-8")
                codex.write_text(
                    text
                    + '\n[mcp_servers.foreign-server]\ncommand = "/bin/true"\n',
                    encoding="utf-8",
                )

        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_host_config_foreign_edit$",
        ):
            install_mcp.register_transaction(
                provider,
                desired,
                host_configs=(self.claude, codex),
                journal_root=self.root / "reg-journal",
                host_journal_root=self.host_journal,
                fault_injector=edit,
            )
        # Claude's pre-install snapshot came back (including the timeout key),
        # Codex keeps the foreign server and its snapshot timeout key, and no
        # journal is left.
        self.assertEqual(self.claude.read_bytes(), claude_before)
        codex_text = codex.read_text(encoding="utf-8")
        codex_document = tomllib.loads(codex_text)
        self.assertEqual(
            codex_document["mcp_servers"]["dayz-mcp"]["tool_timeout_sec"], 604800
        )
        self.assertIn("foreign-server", codex_document["mcp_servers"])
        self.assertIn("[mcp_servers.foreign-server]", codex_text)
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

        install_mcp.register_transaction(
            provider,
            desired,
            host_configs=(self.claude, codex),
            journal_root=self.root / "reg-journal",
            host_journal_root=self.host_journal,
        )
        self.assertEqual(provider.get("CLAUDE").command, Path("/opt/new/bin/python"))
        self.assertEqual(provider.get("CODEX").command, Path("/opt/new/bin/python"))
        self.assertIn("timeout", json.loads(self.claude.read_bytes())["mcpServers"]["dayz-mcp"])
        self.assertIn("tool_timeout_sec", codex.read_text(encoding="utf-8"))
        self.assertIn("[mcp_servers.foreign-server]", codex.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
