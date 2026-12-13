"""#543: the install rollback must not claim, or lose, another writer's edit.

F1: the post-add verification added whatever it observed to the set of specs
the transaction calls its own *before* checking that the value was the one it
wrote. A foreign edit of the dayz-mcp entry made right after our add was
therefore recorded as ours, and the outer rollback restored the previous
registration over it.

F2: a foreign edit of another ``mcpServers`` key (another server added, or
Claude Code updating its own keys) leaves the timeouts journal in
restore_conflict but leaves the dayz-mcp entry equal to the desired one, so no
registration role was preserved and the rollback deleted the registration
journal that ties the timeouts journal to the attempt. Every later --register
refused with registration_recovery_conflict.

Round 1 of review (Sol) found two more ways to lose or wedge the same state:

P1-A: the add of a client returns, then another writer removes the dayz-mcp
entry. The verification reads ``None``, that readback was attributed to the
installer (as if our own add had removed it) and the rollback put the previous
registration back: the removal of the other writer was undone.

P1-B: the release of the timeouts journal can fail transiently (another
program holds the config file: registration_config_busy). Both journals are
then kept with ``preserved`` empty, and recovery used to refuse that state with
registration_recovery_conflict forever, even once the lock was gone.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

FOREIGN = "foreign-server"


def _document_bytes(document: dict) -> bytes:
    return (json.dumps(document, indent=2) + "\n").encode()


class SameFileProvider:
    """A provider whose entry is the dayz-mcp entry of one .claude.json.

    The same shape as the round-2 tests use: the provider and the host-config
    transaction write the same file, so an edit made through the provider is an
    edit another program could make.
    """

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
        # The other writer's command is the live one: the rollback never
        # restored the previous registration over it.
        self.assertEqual(self._entry()["command"], "/bin/edited-command")
        # And the journal records the decision, so the next run knows.
        self.assertTrue(self.journal.exists())
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], ["CLAUDE"])

    def test_f1_the_kept_edit_is_never_registered_over_by_the_next_run(self) -> None:
        import install_mcp

        def edit(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                self._edit_command("/bin/edited-command")

        with self.assertRaises(install_mcp.InstallerExecutionError):
            self._register(fault_injector=edit)
        for _attempt in range(2):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_preserved_foreign_edit$",
            ):
                self._register()
            self.assertEqual(self._entry()["command"], "/bin/edited-command")

    # -- F2 ---------------------------------------------------------------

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
        """Leave the bytes and the timeouts journal a foreign edit leaves behind.

        The sealed builder writes its target through an exclusive handle and
        then re-reads the file; only a POSIX host lets another program write to
        that inode in between, so the real conflict cannot be produced here.
        This writes what that transaction finds afterwards: its target with the
        other writer's server added, and the journal persisted as
        restore_conflict for claude, tied to this attempt.
        """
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

    def test_f2_a_foreign_key_in_the_timeouts_file_does_not_wedge_register(self) -> None:
        import install_mcp
        from dayz_mcp.host_config import HostConfigError

        real_apply = install_mcp.apply_host_timeouts
        calls = {"count": 0}

        def apply(claude_path, codex_path=None, **kwargs):
            calls["count"] += 1
            if calls["count"] > 1:
                return real_apply(claude_path, codex_path, **kwargs)
            self._leave_restore_conflict(claude_path, codex_path, **kwargs)
            raise HostConfigError("registration_config_rollback_conflict")

        with patch.object(install_mcp, "apply_host_timeouts", apply):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError,
                "^registration_host_config_foreign_edit$",
            ) as raised:
                self._register(host_configs=(self.claude,), host_journal_root=self.host_journal)
            self.assertIn(
                "again", getattr(raised.exception, "remedy", "") or ""
            )
            # Nothing of the other writer's edit was overwritten, and no
            # journal that would wedge the next run was left behind.
            self.assertEqual(
                json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
                "/bin/true",
            )
            self.assertFalse(self.host_journal.exists())
            self.assertFalse(self.journal.exists())

        # The next run registers, and keeps the other server.
        self._register(host_configs=(self.claude,), host_journal_root=self.host_journal)
        entry = self._entry()
        self.assertEqual(entry["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", entry)
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())

    def test_f2_a_timeouts_journal_of_another_attempt_is_never_released(self) -> None:
        import install_mcp
        from dayz_mcp.host_config import HostConfigError

        real_apply = install_mcp.apply_host_timeouts
        calls = {"count": 0}

        def apply(claude_path, codex_path=None, **kwargs):
            calls["count"] += 1
            if calls["count"] > 1:
                return real_apply(claude_path, codex_path, **kwargs)
            foreign_attempt = dict(kwargs, attempt="0" * 32)
            self._leave_restore_conflict(claude_path, codex_path, **foreign_attempt)
            raise HostConfigError("registration_config_rollback_conflict")

        with patch.object(install_mcp, "apply_host_timeouts", apply):
            with self.assertRaisesRegex(
                install_mcp.InstallerExecutionError, "^registration_transaction_failed$"
            ):
                self._register(host_configs=(self.claude,), host_journal_root=self.host_journal)
        # Fail-closed: the journal is not ours, so it is left alone and the
        # registration journal stays with it (the tie recovery needs).
        self.assertEqual(self._entry()["command"], str(Path("/opt/venv/bin/python")))
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError, "^registration_recovery_conflict$"
        ) as raised:
            self._register(host_configs=(self.claude,), host_journal_root=self.host_journal)
        self.assertIn("another", getattr(raised.exception, "remedy", "") or "")
        self.assertTrue(self.host_journal.exists())
        self.assertTrue(self.journal.exists())
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )

    # -- P1-A: a removal made after our add returned ----------------------

    def _remove_entry(self) -> None:
        document = json.loads(self.claude.read_bytes())
        document["mcpServers"].pop("dayz-mcp", None)
        self.claude.write_bytes(_document_bytes(document))

    def test_p1_a_removal_made_after_our_add_is_not_undone_by_the_rollback(self) -> None:
        import install_mcp

        def remove_after_our_add(phase: str) -> None:
            if phase == "after_add_CLAUDE":
                # The add of this client has returned: from here on, an empty
                # readback is not this transaction's own removal.
                self._remove_entry()

        with self.assertRaisesRegex(
            install_mcp.InstallerExecutionError,
            "^registration_rollback_preserved_foreign_edit$",
        ):
            self._register(fault_injector=remove_after_our_add)
        # The removal is the other writer's edit: the rollback never put the
        # previous registration back.
        self.assertNotIn("dayz-mcp", json.loads(self.claude.read_bytes())["mcpServers"])
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["preserved"], ["CLAUDE"])
        self.assertEqual(manifest["rollback_removed"], [])
        # An absent entry is a resolved preserved role, so the next run recovers
        # and registers instead of refusing.
        self._register()
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertFalse(self.journal.exists())

    # -- P1-B: a transient lock while the timeouts journal is released ----

    def test_p1_b_a_transient_lock_while_releasing_the_timeouts_journal_recovers(self) -> None:
        import install_mcp
        from dayz_mcp import host_config
        from dayz_mcp.host_config import HostConfigError

        real_apply = install_mcp.apply_host_timeouts
        real_open_both = host_config._open_both
        state = {"apply_calls": 0, "release_armed": False, "busy": 0}

        def apply(claude_path, codex_path=None, **kwargs):
            state["apply_calls"] += 1
            if state["apply_calls"] > 1:
                return real_apply(claude_path, codex_path, **kwargs)
            self._leave_restore_conflict(claude_path, codex_path, **kwargs)
            state["release_armed"] = True
            raise HostConfigError("registration_config_rollback_conflict")

        def open_both(paths, *args, **kwargs):
            # The timeouts write is stubbed above, so the first pair opened here
            # is the one the release opens.
            if state["release_armed"] and state["busy"] == 0:
                state["busy"] = 1
                raise HostConfigError("registration_config_busy")
            return real_open_both(paths, *args, **kwargs)

        with patch.object(install_mcp, "apply_host_timeouts", apply), patch.object(
            host_config, "_open_both", open_both
        ):
            with self.assertRaises(install_mcp.InstallerExecutionError):
                self._register(
                    host_configs=(self.claude,), host_journal_root=self.host_journal
                )
            # The lock was transient: both journals are kept, tied by the same
            # attempt id, and no registration role is preserved (the edit is in
            # another key of the file).
            self.assertEqual(state["busy"], 1)
            self.assertTrue(self.host_journal.exists())
            self.assertTrue(self.journal.exists())
            manifest = json.loads((self.journal / "manifest.json").read_bytes())
            self.assertEqual(manifest.get("preserved", []), [])

        # The lock is gone: the same attempt (the id both journals carry)
        # completes the recovery, and the register goes through. It must not
        # keep refusing with registration_recovery_conflict.
        self._register(host_configs=(self.claude,), host_journal_root=self.host_journal)
        self.assertEqual(self._entry()["command"], str(Path("/opt/new/bin/python")))
        self.assertIn("timeout", self._entry())
        self.assertEqual(
            json.loads(self.claude.read_bytes())["mcpServers"][FOREIGN]["command"],
            "/bin/true",
        )
        self.assertFalse(self.host_journal.exists())
        self.assertFalse(self.journal.exists())


if __name__ == "__main__":
    unittest.main()
