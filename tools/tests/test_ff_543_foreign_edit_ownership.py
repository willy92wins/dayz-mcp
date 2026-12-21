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

Sol round 1 P1s:
- recovery after the timeouts journal was released honours the completed
  rollback (rollback_removed empty) and refuses instead of putting the
  previous registration back over another writer's removal;
- recovery accepts the snapshot entry a previous rollback already merged
  into the file next to a foreign outside-entry edit;
- the Codex merge accepts a snapshot TOML section whose server name is
  quoted (``[mcp_servers."dayz-mcp"]`` or single-quoted).

Orphan timeouts journal without a registration journal (left by an older
installer): current behaviour pinned by a test -- it is not released
automatically, recovery refuses with registration_recovery_conflict and keeps
it for the documented put-back way out.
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


class QuotedCodexProvider:
    """A Codex CLI stand-in over TOML that may quote the server name."""

    def __init__(self, path: Path, name: str = "dayz-mcp") -> None:
        self.path = path
        self.name = name

    def _section_pattern(self) -> re.Pattern[str]:
        quoted = re.escape(self.name)
        table = "(?:mcp_servers|\"mcp_servers\"|'mcp_servers')"
        server = "(?:" + "|".join(
            (quoted, '"' + quoted + '"', "'" + quoted + "'")
        ) + ")"
        return re.compile(
            r"(?ms)^[ \t]*\[[ \t]*" + table + r"[ \t]*\.[ \t]*" + server
            + r"[ \t]*\][ \t]*(?:#[^\r\n]*)?$.*?(?=^[ \t]*\[|\Z)"
        )

    def get(self, role: str):
        from install_mcp import RegistrationSpec

        entry = tomllib.loads(self.path.read_text(encoding="utf-8")).get(
            "mcp_servers", {}
        ).get(self.name)
        if not isinstance(entry, dict):
            return None
        return RegistrationSpec(Path(entry["command"]), tuple(entry["args"]))

    def remove(self, role: str) -> None:
        text = (
            self.path.read_bytes().decode("utf-8")
            if self.path.exists()
            else ""
        )
        updated = self._section_pattern().sub("", text).rstrip("\n")
        self.path.write_bytes(
            (updated + ("\n" if updated else "")).encode("utf-8")
        )

    def add(self, role: str, spec) -> None:
        self.remove(role)
        existing = (
            self.path.read_bytes().decode("utf-8")
            if self.path.exists()
            else ""
        )
        if existing and not existing.endswith("\n"):
            existing += "\n"
        if existing and not existing.endswith("\n\n"):
            existing += "\n"
        quoted = ", ".join(json.dumps(arg) for arg in spec.arguments)
        section = (
            f"[mcp_servers.{self.name}]\n"
            f"command = {json.dumps(str(spec.command))}\n"
            f"args = [{quoted}]\n"
        )
        self.path.write_bytes((existing + section).encode("utf-8"))


class SubtableCodexProvider(QuotedCodexProvider):
    """A Codex CLI stand-in that rewrites the server table and its subtables."""

    def _header_is_server(self, line: str) -> bool:
        quoted = re.escape(self.name)
        table = r"(?:mcp_servers|\"mcp_servers\"|'mcp_servers')"
        server = "(?:" + "|".join(
            (quoted, '"' + quoted + '"', "'" + quoted + "'")
        ) + ")"
        return (
            re.match(
                r"^[ \t]*\[[ \t]*" + table + r"[ \t]*\.[ \t]*" + server
                + r"[ \t]*(?:\]|\.[^\]\r\n]*\])",
                line,
            )
            is not None
        )

    def remove(self, role: str) -> None:
        text = (
            self.path.read_bytes().decode("utf-8")
            if self.path.exists()
            else ""
        )
        kept: list[str] = []
        dropping = False
        for line in text.splitlines(keepends=True):
            if re.match(r"^[ \t]*\[", line):
                dropping = self._header_is_server(line)
            if not dropping:
                kept.append(line)
        updated = "".join(kept).rstrip("\n")
        self.path.write_bytes(
            (updated + ("\n" if updated else "")).encode("utf-8")
        )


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

    def test_a_timeouts_journal_without_a_registration_journal_is_not_released(
        self,
    ) -> None:
        import install_mcp

        # An older installer left only the timeouts journal in restore_conflict;
        # there is no registration journal tying it to an attempt.
        self._leave_restore_conflict(self.claude, journal_root=self.host_journal)
        self.assertFalse(self.journal.exists())
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError, "^registration_recovery_conflict$"
        ) as raised:
            self._register(
                host_configs=(self.claude,), host_journal_root=self.host_journal
            )
        self.assertEqual(
            getattr(raised.exception, "remedy", ""),
            install_mcp._RECOVERY_CONFLICT_REMEDY,
        )
        self.assertTrue(self.host_journal.exists())
        self.assertFalse(self.journal.exists())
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

    # -- Sol round 1 P1s ---------------------------------------------------

    def test_p1_recovery_after_the_timeouts_release_keeps_a_removed_entry(
        self,
    ) -> None:
        import install_mcp

        _real, apply = self._f2_stub()
        real_cleanup = install_mcp._cleanup_registration_journal
        crashed = {"once": False}

        def cut_after_release(journal):
            if not crashed["once"]:
                crashed["once"] = True
                raise install_mcp.RegistrationCrash("cut before registration cleanup")
            return real_cleanup(journal)

        with patch.object(install_mcp, "apply_host_timeouts", apply), patch.object(
            install_mcp, "_cleanup_registration_journal", cut_after_release
        ):
            with self.assertRaises(install_mcp.RegistrationCrash):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        # The timeouts journal is already released; only the registration
        # journal of the completed rollback is left.
        self.assertFalse(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["rollback_removed"], [])

        self._remove_entry()
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_recovery_conflict$",
        ):
            self._register(
                host_configs=(self.claude,), host_journal_root=self.host_journal
            )
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        self.assertTrue(self.journal.exists())

    def test_p1_recovery_accepts_the_snapshot_entry_the_rollback_merged(self) -> None:
        import install_mcp

        document = json.loads(self.claude.read_bytes())
        document["mcpServers"]["dayz-mcp"]["startup_timeout_sec"] = 30
        self.claude.write_bytes(_document_bytes(document))

        _real, apply = self._f2_stub()
        real_release = install_mcp._release_host_journal_after_rollback
        crashed = {"once": False}

        def cut_release(*args, **kwargs):
            if not crashed["once"]:
                crashed["once"] = True
                raise install_mcp.RegistrationCrash("cut after the snapshot merge")
            return real_release(*args, **kwargs)

        with patch.object(install_mcp, "apply_host_timeouts", apply), patch.object(
            install_mcp, "_release_host_journal_after_rollback", cut_release
        ):
            with self.assertRaises(install_mcp.RegistrationCrash):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        entry = self._entry()
        self.assertEqual(entry.get("startup_timeout_sec"), 30)
        self.assertEqual(entry["command"], "/opt/venv/bin/python")
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )

        # The next run must accept the merged snapshot entry, not demand the
        # reduced CLI form the rollback replaced it with.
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

    def test_p1_codex_merge_accepts_a_quoted_server_section(self) -> None:
        import install_mcp

        for header in (
            '[mcp_servers."dayz-mcp"]',
            "[mcp_servers.'dayz-mcp']",
            '[ mcp_servers . "dayz-mcp" ]',
        ):
            with self.subTest(header=header):
                snapshot = (
                    header
                    + '\ncommand = "/opt/venv/bin/python"\n'
                    + 'args = ["-m", "dayz_mcp", "--client"]\n'
                    + "startup_timeout_sec = 30\n"
                ).encode("utf-8")
                current = (
                    "[mcp_servers.dayz-mcp]\n"
                    'command = "/opt/venv/bin/python"\n'
                    'args = ["-m", "dayz_mcp", "--client"]\n'
                    "\n[mcp_servers.foreign-server]\n"
                    'command = "/bin/true"\n'
                ).encode("utf-8")
                merged = install_mcp._merge_snapshot_entry(
                    "codex", current, snapshot, "dayz-mcp"
                )
                parsed = tomllib.loads(merged.decode("utf-8"))
                self.assertEqual(
                    parsed["mcp_servers"]["dayz-mcp"]["startup_timeout_sec"], 30
                )
                self.assertEqual(
                    parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
                )

    def test_p1_recovery_merges_a_quoted_codex_snapshot(self) -> None:
        import install_mcp
        from dayz_mcp.host_config import HostConfigError

        codex = self.root / "codex.toml"
        codex.write_bytes(
            (
                '[mcp_servers."dayz-mcp"]\n'
                'command = "/opt/venv/bin/python"\n'
                'args = ["-m", "dayz_mcp", "--client"]\n'
                "startup_timeout_sec = 30\n"
            ).encode("utf-8")
        )
        provider = QuotedCodexProvider(codex)
        desired = {
            "CODEX": install_mcp.RegistrationSpec(
                Path("/opt/new/bin/python"), ("-m", "dayz_mcp", "--client")
            )
        }

        def add_foreign_and_fail(path, *, server_name="dayz-mcp"):
            text = path.read_bytes().decode("utf-8")
            path.write_bytes(
                (
                    text
                    + '\n[mcp_servers.foreign-server]\ncommand = "/bin/true"\n'
                ).encode("utf-8")
            )
            raise HostConfigError("registration_config_busy")

        with patch.object(
            install_mcp, "_apply_codex_timeout", add_foreign_and_fail
        ):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_rollback_config_conflict$",
            ):
                install_mcp.register_transaction(
                    provider,
                    desired,
                    host_configs=(codex,),
                    journal_root=self.root / "reg-journal",
                    host_journal_root=self.host_journal,
                )
        self.assertTrue(self.journal.exists())
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        self.assertNotIn("startup_timeout_sec", parsed["mcp_servers"]["dayz-mcp"])
        self.assertIn("foreign-server", parsed["mcp_servers"])

        loaded = install_mcp._load_registration_manifest(self.journal)
        self.assertIsNotNone(loaded)
        from typing import cast

        install_mcp._recover_registration_journal(
            provider,
            self.journal,
            cast("tuple[object, ...]", loaded),
        )
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        self.assertEqual(parsed["mcp_servers"]["dayz-mcp"]["startup_timeout_sec"], 30)
        self.assertEqual(
            Path(parsed["mcp_servers"]["dayz-mcp"]["command"]),
            Path("/opt/venv/bin/python"),
        )
        self.assertEqual(
            parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
        )
        self.assertFalse(self.journal.exists())

        # With the journal released, a later install registers normally.
        install_mcp.register_transaction(
            provider,
            desired,
            host_configs=(codex,),
            journal_root=self.root / "reg-journal",
            host_journal_root=self.host_journal,
        )
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        self.assertEqual(
            Path(parsed["mcp_servers"]["dayz-mcp"]["command"]),
            Path("/opt/new/bin/python"),
        )
        self.assertEqual(
            parsed["mcp_servers"]["dayz-mcp"]["tool_timeout_sec"], 604800
        )
        self.assertEqual(
            parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
        )

    # -- Sol round 2 P1s ---------------------------------------------------

    def test_p1_second_rollback_manifest_publication_clears_preserved(self) -> None:
        import install_mcp

        def fail(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                self._edit_command("/bin/edited")
                raise RuntimeError("cut into the rollback")

        real_write = install_mcp._write_registration_manifest
        edited = {"done": False}

        def write_and_restore(journal, manifest):
            real_write(journal, manifest)
            if not edited["done"] and manifest.get("preserved") == ["CLAUDE"]:
                edited["done"] = True
                self._edit_command("/opt/venv/bin/python")

        def crash(*_args, **_kwargs):
            raise install_mcp.RegistrationCrash("cut after second publication")

        with patch.object(
            install_mcp, "_write_registration_manifest", write_and_restore
        ), patch.object(install_mcp, "_rollback_registrations", crash):
            with self.assertRaises(install_mcp.RegistrationCrash):
                self._register(fault_injector=fail)
        self.assertTrue(edited["done"])
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], [])
        self.assertIn("CLAUDE", manifest["rollback_removed"])
        install_mcp._load_registration_manifest(self.journal)
        self._register()
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertFalse(self.journal.exists())

    def test_p1_recovery_after_completed_rollback_keeps_a_foreign_registration(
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
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["rollback_removed"], [])

        # Another writer registers the desired spec after the rollback
        # completed; recovery must refuse instead of restoring previous.
        desired_command = str(Path("/opt/new/bin/python"))
        self._edit_command(desired_command)
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_recovery_conflict$",
        ):
            self._register(
                host_configs=(self.claude,), host_journal_root=self.host_journal
            )
        self.assertEqual(self._entry()["command"], desired_command)
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())

    def test_p1_a_removal_during_the_rollback_verification_is_preserved(self) -> None:
        import install_mcp

        def fail(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                raise RuntimeError("cut into the rollback")

        real_add = SameFileProvider.add
        removed = {"once": False}

        def add_and_remove(provider, role, spec):
            real_add(provider, role, spec)
            if not removed["once"] and spec.command == Path("/opt/venv/bin/python"):
                removed["once"] = True
                document = json.loads(provider.path.read_bytes())
                document["mcpServers"].pop(provider.name, None)
                provider.path.write_bytes(_document_bytes(document))

        with patch.object(SameFileProvider, "add", add_and_remove):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_rollback_preserved_foreign_edit$",
            ):
                self._register(fault_injector=fail)
        self.assertTrue(removed["once"])
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], ["CLAUDE"])
        self.assertEqual(manifest["rollback_removed"], [])
        self._register()
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertFalse(self.journal.exists())

    def test_p1_codex_merge_keeps_the_server_subtables(self) -> None:
        import install_mcp

        headers = (
            "[mcp_servers.dayz-mcp]",
            '[mcp_servers."dayz-mcp"]',
            "[ mcp_servers . 'dayz-mcp' ]",
        )
        subtables = (
            "\n[mcp_servers.dayz-mcp.env]\n",
            '\n[mcp_servers."dayz-mcp".env]\nAPI_KEY = "secret"\n',
            "\n[mcp_servers.'dayz-mcp'.env]\nFLAG = true\n",
            '\n["mcp_servers"."dayz-mcp".env]\nFLAG = true\n',
            '\n[ "mcp_servers" . "dayz-mcp" . env ]\nFLAG = true\n',
            '\n["mcp_servers"."dayz-mcp".env.NESTED]\nVALUE = 1\n',
            "\n[mcp_servers.dayz-mcp.env.NESTED]\nVALUE = 1\n",
        )
        for header in headers:
            for subtable in subtables:
                with self.subTest(header=header, subtable=subtable):
                    snapshot = (
                        header
                        + "\n"
                        + 'command = "/opt/venv/bin/python"\n'
                        + 'args = ["-m", "dayz_mcp", "--client"]\n'
                        + "startup_timeout_sec = 30\n"
                        + subtable
                        + '\n[mcp_servers.foreign-server]\ncommand = "/bin/old"\n'
                    ).encode("utf-8")
                    current = (
                        "[mcp_servers.dayz-mcp]\n"
                        'command = "/opt/venv/bin/python"\n'
                        'args = ["-m", "dayz_mcp", "--client"]\n'
                        '\n[mcp_servers.foreign-server]\n'
                        'command = "/bin/new"\n'
                        "\n[otra_tabla]\nvalue = 1\n"
                    ).encode("utf-8")
                    snapshot_entry = tomllib.loads(snapshot.decode("utf-8"))[
                        "mcp_servers"
                    ]["dayz-mcp"]
                    merged = install_mcp._merge_snapshot_entry(
                        "codex", current, snapshot, "dayz-mcp"
                    )
                    parsed = tomllib.loads(merged.decode("utf-8"))
                    self.assertEqual(parsed["mcp_servers"]["dayz-mcp"], snapshot_entry)
                    self.assertIn("env", parsed["mcp_servers"]["dayz-mcp"])
                    self.assertEqual(
                        parsed["mcp_servers"]["foreign-server"]["command"], "/bin/new"
                    )
                    self.assertEqual(parsed["otra_tabla"]["value"], 1)

    def test_p1_recovery_merges_a_codex_snapshot_with_a_server_subtable(
        self,
    ) -> None:
        import install_mcp
        from dayz_mcp.host_config import HostConfigError

        codex = self.root / "codex.toml"
        codex.write_bytes(
            (
                '[mcp_servers."dayz-mcp"]\n'
                'command = "/opt/venv/bin/python"\n'
                'args = ["-m", "dayz_mcp", "--client"]\n'
                "startup_timeout_sec = 30\n"
                '\n[mcp_servers."dayz-mcp".env]\n'
            ).encode("utf-8")
        )
        provider = SubtableCodexProvider(codex)
        desired = {
            "CODEX": install_mcp.RegistrationSpec(
                Path("/opt/new/bin/python"), ("-m", "dayz_mcp", "--client")
            )
        }

        def add_foreign_and_fail(path, *, server_name="dayz-mcp"):
            text = path.read_bytes().decode("utf-8")
            path.write_bytes(
                (
                    text
                    + '\n[mcp_servers.foreign-server]\ncommand = "/bin/true"\n'
                ).encode("utf-8")
            )
            raise HostConfigError("registration_config_busy")

        with patch.object(
            install_mcp, "_apply_codex_timeout", add_foreign_and_fail
        ):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_rollback_config_conflict$",
            ):
                install_mcp.register_transaction(
                    provider,
                    desired,
                    host_configs=(codex,),
                    journal_root=self.root / "reg-journal",
                    host_journal_root=self.host_journal,
                )
        self.assertTrue(self.journal.exists())
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        self.assertNotIn("startup_timeout_sec", parsed["mcp_servers"]["dayz-mcp"])
        self.assertIn("foreign-server", parsed["mcp_servers"])

        loaded = install_mcp._load_registration_manifest(self.journal)
        self.assertIsNotNone(loaded)
        from typing import cast

        install_mcp._recover_registration_journal(
            provider,
            self.journal,
            cast("tuple[object, ...]", loaded),
        )
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        entry = parsed["mcp_servers"]["dayz-mcp"]
        self.assertEqual(entry["startup_timeout_sec"], 30)
        self.assertEqual(entry["env"], {})
        self.assertEqual(Path(entry["command"]), Path("/opt/venv/bin/python"))
        self.assertEqual(
            parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
        )
        self.assertFalse(self.journal.exists())

        install_mcp.register_transaction(
            provider,
            desired,
            host_configs=(codex,),
            journal_root=self.root / "reg-journal",
            host_journal_root=self.host_journal,
        )
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        self.assertEqual(
            Path(parsed["mcp_servers"]["dayz-mcp"]["command"]),
            Path("/opt/new/bin/python"),
        )
        self.assertEqual(
            parsed["mcp_servers"]["dayz-mcp"]["tool_timeout_sec"], 604800
        )
        self.assertEqual(
            parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
        )

    # -- Sol round 3 P1s: own remove, recovery completion, Codex merge ----

    def test_p1_own_remove_timeout_is_not_a_foreign_removal(self) -> None:
        import install_mcp

        document = json.loads(self.claude.read_bytes())
        document["mcpServers"]["dayz-mcp"]["startup_timeout_sec"] = 30
        self.claude.write_bytes(_document_bytes(document))
        snapshot_entry = document["mcpServers"]["dayz-mcp"]

        real_remove = SameFileProvider.remove
        state = {"removed": False, "intent": None}

        def remove_then_timeout(provider, role):
            manifest_path = self.journal / "manifest.json"
            if manifest_path.exists():
                state["intent"] = json.loads(manifest_path.read_bytes()).get(
                    "remove_intent"
                )
            real_remove(provider, role)
            if not state["removed"]:
                state["removed"] = True
                raise TimeoutError("mcp remove timed out after deleting the entry")

        with patch.object(SameFileProvider, "remove", remove_then_timeout):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_transaction_failed$",
            ):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
        self.assertTrue(state["removed"])
        # The intention to delete was in the journal before the CLI ran.
        self.assertEqual(state["intent"], ["CLAUDE"])
        # The removal is ours: the previous entry and the snapshot come back.
        self.assertEqual(self._entry(), snapshot_entry)
        self.assertFalse(self.journal.exists())

        with patch.object(install_mcp, "apply_host_timeouts", lambda *a, **k: None):
            self._register(
                host_configs=(self.claude,), host_journal_root=self.host_journal
            )
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertFalse(self.journal.exists())

    def test_p1_recovery_publishes_completion_before_cleanup(self) -> None:
        import install_mcp

        def cut_after_add(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                raise install_mcp.RegistrationCrash("cut before the rollback")

        with self.assertRaises(install_mcp.RegistrationCrash):
            self._register(fault_injector=cut_after_add)
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertTrue(self.journal.exists())

        real_cleanup = install_mcp._cleanup_registration_journal
        cut = {"pending": True}

        def cut_cleanup(journal):
            if cut["pending"]:
                cut["pending"] = False
                raise install_mcp.RegistrationCrash("cut before cleaning the journal")
            real_cleanup(journal)

        with patch.object(install_mcp, "_cleanup_registration_journal", cut_cleanup):
            with self.assertRaises(install_mcp.RegistrationCrash):
                self._register()
        # The first recovery restored the previous entry and published that
        # completion before it was cut, as the normal rollback does.
        self.assertEqual(
            Path(self._entry()["command"]), Path("/opt/venv/bin/python")
        )
        self.assertTrue(self.journal.exists())
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["rollback_removed"], [])

        # Another program removes the entry while the installer is stopped.
        self._remove_entry()
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_recovery_conflict$",
        ):
            self._register()
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        self.assertTrue(self.journal.exists())

    def test_p1_codex_merge_keeps_the_file_when_the_entry_already_matches(
        self,
    ) -> None:
        import install_mcp

        codex = self.root / "codex.toml"
        snapshot = (
            "[mcp_servers.dayz-mcp]\n"
            'command = "/opt/venv/bin/python"\n'
            'args = ["-m", "dayz_mcp", "--client"]\n'
            "startup_timeout_sec = 30\n"
        ).encode("utf-8")
        current = (
            "[mcp_servers]\n"
            'dayz-mcp = { command = "/opt/venv/bin/python", '
            'args = ["-m", "dayz_mcp", "--client"], startup_timeout_sec = 30 }\n'
            "\n[mcp_servers.foreign-server]\n"
            'command = "/bin/true"\n'
            'args = ["""\n'
            "[mcp_servers.dayz-mcp]\n"
            "foreign instructions\n"
            "[fin]\n"
            '"""]\n'
        ).encode("utf-8")
        codex.write_bytes(current)
        previous = install_mcp.RegistrationSpec(
            Path("/opt/venv/bin/python"), ("-m", "dayz_mcp", "--client")
        )
        self.assertEqual(
            install_mcp._merge_snapshot_entry("codex", current, snapshot, "dayz-mcp"),
            current,
        )
        install_mcp._restore_host_config_snapshot(
            codex,
            "CODEX",
            snapshot,
            "dayz-mcp",
            previous,
            tolerate_outside_entry=True,
        )
        self.assertEqual(codex.read_bytes(), current)

    def test_p1_codex_merge_rejects_an_outside_change_before_writing(self) -> None:
        import install_mcp

        codex = self.root / "codex.toml"
        snapshot = (
            "[mcp_servers.dayz-mcp]\n"
            'command = "/opt/venv/bin/python"\n'
            'args = ["-m", "dayz_mcp", "--client"]\n'
            "startup_timeout_sec = 30\n"
        ).encode("utf-8")
        current = (
            "[mcp_servers]\n"
            'dayz-mcp = { command = "/opt/venv/bin/python", '
            'args = ["-m", "dayz_mcp", "--client"] }\n'
            "\n[mcp_servers.foreign-server]\n"
            'command = "/bin/true"\n'
            'args = ["--keep-me"]\n'
        ).encode("utf-8")
        codex.write_bytes(current)
        previous = install_mcp.RegistrationSpec(
            Path("/opt/venv/bin/python"), ("-m", "dayz_mcp", "--client")
        )
        real_locator = install_mcp._toml_server_section

        def whole_file_locator(text: str, name: str) -> tuple[int, int]:
            if text == current.decode("utf-8"):
                return 0, len(text)
            return real_locator(text, name)

        with patch.object(install_mcp, "_toml_server_section", whole_file_locator):
            with self.assertRaises(ValueError) as raised:
                install_mcp._merge_snapshot_entry(
                    "codex", current, snapshot, "dayz-mcp"
                )
            self.assertEqual(str(raised.exception), "merged_codex_entry_mismatch")
            with self.assertRaises(install_mcp.RegistrationRollbackError) as conflict:
                install_mcp._restore_host_config_snapshot(
                    codex,
                    "CODEX",
                    snapshot,
                    "dayz-mcp",
                    previous,
                    tolerate_outside_entry=True,
                )
        error = conflict.exception
        self.assertEqual(str(error), "registration_rollback_config_conflict")
        self.assertEqual(
            getattr(error, "remedy", None),
            install_mcp._ROLLBACK_CONFIG_CONFLICT_REMEDY,
        )
        self.assertEqual(codex.read_bytes(), current)

    def test_p1_codex_merge_conflict_keeps_the_journal(self) -> None:
        import install_mcp
        from dayz_mcp.host_config import HostConfigError

        codex = self.root / "codex.toml"
        codex.write_bytes(
            (
                "[mcp_servers.dayz-mcp]\n"
                'command = "/opt/venv/bin/python"\n'
                'args = ["-m", "dayz_mcp", "--client"]\n'
                "startup_timeout_sec = 30\n"
            ).encode("utf-8")
        )
        provider = QuotedCodexProvider(codex)
        desired = {
            "CODEX": install_mcp.RegistrationSpec(
                Path("/opt/new/bin/python"), ("-m", "dayz_mcp", "--client")
            )
        }

        def add_foreign_and_fail(path, *, server_name="dayz-mcp"):
            text = path.read_bytes().decode("utf-8")
            path.write_bytes(
                (
                    text
                    + '\n[mcp_servers.foreign-server]\ncommand = "/bin/true"\n'
                ).encode("utf-8")
            )
            raise HostConfigError("registration_config_busy")

        with patch.object(install_mcp, "_apply_codex_timeout", add_foreign_and_fail):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_rollback_config_conflict$",
            ):
                install_mcp.register_transaction(
                    provider,
                    desired,
                    host_configs=(codex,),
                    journal_root=self.root / "reg-journal",
                    host_journal_root=self.host_journal,
                )
        self.assertTrue(self.journal.exists())
        before = codex.read_bytes()

        real_locator = install_mcp._toml_server_section

        def whole_file_locator(text: str, name: str) -> tuple[int, int]:
            if text == before.decode("utf-8"):
                return 0, len(text)
            return real_locator(text, name)

        with patch.object(install_mcp, "_toml_server_section", whole_file_locator):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_rollback_config_conflict$",
            ):
                install_mcp.register_transaction(
                    provider,
                    desired,
                    host_configs=(codex,),
                    journal_root=self.root / "reg-journal",
                    host_journal_root=self.host_journal,
                )
        # The merge was refused before writing anything and kept the journal.
        self.assertEqual(codex.read_bytes(), before)
        self.assertTrue(self.journal.exists())
        parsed = tomllib.loads(codex.read_text(encoding="utf-8"))
        self.assertEqual(
            parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
        )

    def test_p1_codex_merge_ignores_headers_inside_multiline_strings(self) -> None:
        import install_mcp

        snapshot = (
            "[mcp_servers.dayz-mcp]\n"
            'command = "/opt/venv/bin/python"\n'
            'args = ["""\n'
            "[otra_tabla]\n"
            '"""]\n'
            "startup_timeout_sec = 30\n"
            "\n[mcp_servers.foreign-server]\n"
            'command = "/bin/old"\n'
        )
        current = (
            '[mcp_servers."foreign-server"]\n'
            'command = "/bin/new"\n'
            'args = ["""\n'
            "[mcp_servers.dayz-mcp]\n"
            "foreign instructions\n"
            "[fin]\n"
            '"""]\n'
            "\n[mcp_servers.dayz-mcp]\n"
            'command = "/opt/venv/bin/python"\n'
            'args = ["-m", "dayz_mcp", "--client"]\n'
            "\n[otra_tabla]\n"
            "value = 1\n"
        )
        start, end = install_mcp._toml_server_section(current, "dayz-mcp")
        self.assertEqual(start, current.rindex("\n[mcp_servers.dayz-mcp]\n") + 1)
        self.assertEqual(end, current.rindex("\n[otra_tabla]\n") + 1)
        merged = install_mcp._merge_snapshot_entry(
            "codex", current.encode("utf-8"), snapshot.encode("utf-8"), "dayz-mcp"
        )
        parsed = tomllib.loads(merged.decode("utf-8"))
        self.assertEqual(parsed["mcp_servers"]["dayz-mcp"]["startup_timeout_sec"], 30)
        foreign_args = parsed["mcp_servers"]["foreign-server"]["args"][0]
        self.assertIn("[mcp_servers.dayz-mcp]\nforeign instructions\n[fin]", foreign_args)
        self.assertEqual(parsed["otra_tabla"]["value"], 1)

    def test_p1_codex_merge_accepts_an_escaped_server_header(self) -> None:
        import install_mcp

        escaped = '[mcp_servers."dayz-\\u006dcp"]'
        plain = "[mcp_servers.dayz-mcp]"
        for snapshot_header, current_header in (
            (escaped, plain),
            (plain, escaped),
            ('[mcp_servers."dayz-\\U0000006dcp"]', plain),
        ):
            with self.subTest(snapshot=snapshot_header, current=current_header):
                snapshot = (
                    snapshot_header
                    + "\n"
                    + 'command = "/opt/venv/bin/python"\n'
                    + 'args = ["-m", "dayz_mcp", "--client"]\n'
                    + "startup_timeout_sec = 30\n"
                ).encode("utf-8")
                current = (
                    current_header
                    + "\n"
                    + 'command = "/opt/venv/bin/python"\n'
                    + 'args = ["-m", "dayz_mcp", "--client"]\n'
                    + "\n[mcp_servers.foreign-server]\n"
                    + 'command = "/bin/true"\n'
                ).encode("utf-8")
                merged = install_mcp._merge_snapshot_entry(
                    "codex", current, snapshot, "dayz-mcp"
                )
                parsed = tomllib.loads(merged.decode("utf-8"))
                self.assertEqual(
                    parsed["mcp_servers"]["dayz-mcp"]["startup_timeout_sec"], 30
                )
                self.assertEqual(
                    parsed["mcp_servers"]["foreign-server"]["command"], "/bin/true"
                )

    def test_p1_a_journal_of_the_previous_version_still_loads(self) -> None:
        import install_mcp

        manifest = {
            "attempt": "a" * 32,
            "config_snapshots": [],
            "desired": {
                "CLAUDE": {
                    "arguments": ["-m", "dayz_mcp", "--client"],
                    "command": "/opt/new/bin/python",
                }
            },
            "host_configs": None,
            "host_journal": None,
            "preserved": [],
            "previous": {
                "CLAUDE": {
                    "arguments": ["-m", "dayz_mcp", "--client"],
                    "command": "/opt/venv/bin/python",
                }
            },
            "rollback_removed": [],
            "schema": 1,
            "server_name": "dayz-mcp",
            "status": "prepared",
        }
        self.journal.mkdir(parents=True)
        (self.journal / "manifest.json").write_bytes(
            (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
        )
        loaded = install_mcp._load_registration_manifest(self.journal)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        previous = loaded[0]["CLAUDE"]
        self.assertIsNotNone(previous)
        assert previous is not None
        self.assertEqual(previous.command, Path("/opt/venv/bin/python"))
        self.assertIsNone(loaded[11])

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
