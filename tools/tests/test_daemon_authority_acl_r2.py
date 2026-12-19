"""R2 review fixes for the 688d daemon-authority Windows ACL code.

Covers the four fail-closed and replacement findings from REVIEW_R1:
a missing user SID never creates or mutates anything, a stale staging file
with an old security descriptor is replaced instead of reused, a directory
already owned by the user is repaired without WRITE_OWNER, and an unreadable
authority record is replaced through staging.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from dayz_mcp import host_config
from tests.authority_owner_helpers import (
    create_directory_with_sddl,
    owner_sid,
    security_sddl,
)


def _client_args(keyfile: Path) -> list[str]:
    return [
        "-m",
        "dayz_mcp",
        "--client",
        "--port",
        "18765",
        "--keyfile",
        str(keyfile),
        "--idle-timeout",
        "12.5",
        "--client-platform",
        "codex",
    ]


class _WindowsAuthorityCase(unittest.TestCase):
    def setUp(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows ACL test")
        temp = TemporaryDirectory(prefix="daemon-authority-acl-r2-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.sid = host_config._windows_current_user_sid()
        self.assertIsInstance(self.sid, str)

    def _record(self) -> dict[str, object]:
        keyfile = self.root / "daemon.key"
        keyfile.write_bytes(b"test-fixture-only")
        keyfile.chmod(0o600)
        return host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=("codex",),
            launch_executable=Path(sys.executable).resolve(),
            client_args={"codex": tuple(_client_args(keyfile))},
        )


class FailClosedWithoutUserSidTest(_WindowsAuthorityCase):
    def test_mkdir_restricted_creates_nothing_and_fails_closed(self) -> None:
        target = self.root / "no-sid-dir"
        with mock.patch.object(
            host_config, "_windows_current_user_sid", return_value=None
        ):
            with self.assertRaises(host_config.HostConfigError) as caught:
                host_config._mkdir_restricted(target)
        self.assertEqual(str(caught.exception), "registration_journal_acl_failed")
        self.assertFalse(target.exists())

    def test_write_private_creates_nothing_and_fails_closed(self) -> None:
        target = self.root / "no-sid-file"
        with mock.patch.object(
            host_config, "_windows_current_user_sid", return_value=None
        ):
            with self.assertRaises(host_config.HostConfigError) as caught:
                host_config._write_private(target, b"hello")
        self.assertEqual(
            str(caught.exception), "registration_journal_write_failed"
        )
        self.assertFalse(target.exists())

    def test_repair_without_sid_leaves_directory_acl_untouched(self) -> None:
        directory = self.root / "open-dir"
        directory.mkdir()
        before = security_sddl(directory)
        with mock.patch.object(
            host_config, "_windows_current_user_sid", return_value=None
        ):
            self.assertFalse(
                host_config._repair_authority_directory_acl(directory)
            )
        self.assertEqual(security_sddl(directory), before)
        (directory / "still-usable").write_bytes(b"ok")

    def test_direct_apply_without_sid_returns_false(self) -> None:
        directory = self.root / "open-dir-direct"
        directory.mkdir()
        before = security_sddl(directory)
        pinned = host_config._PinnedAuthorityPath(
            directory,
            directory=True,
            access=host_config._READ_CONTROL
            | host_config._WRITE_DAC
            | host_config._WRITE_OWNER,
            share=host_config._FILE_SHARE_READ
            | host_config._FILE_SHARE_WRITE
            | host_config._FILE_SHARE_DELETE,
        )
        try:
            with mock.patch.object(
                host_config, "_windows_current_user_sid", return_value=None
            ):
                self.assertFalse(pinned.apply_restricted_directory_dacl())
        finally:
            pinned.close()
        self.assertEqual(security_sddl(directory), before)


class StaleStagingReplacementTest(_WindowsAuthorityCase):
    def test_open_dacl_staging_is_replaced_not_reused(self) -> None:
        journal = self.root / "journal"
        host_config._mkdir_restricted(journal)
        staging = journal / "manifest.staging"
        fd = host_config._windows_create_private_file(
            staging, f"O:{self.sid}D:P(A;;FA;;;WD)"
        )
        os.write(fd, b"partial")
        os.close(fd)
        manifest: dict[str, object] = {"schema": 1, "status": "prepared"}
        install_mcp._write_registration_manifest(journal, manifest)
        published = journal / "manifest.json"
        self.assertTrue(
            host_config._authority_path_acl_restricted(
                published, directory=False
            )
        )
        self.assertEqual(owner_sid(published), self.sid)
        self.assertEqual(json.loads(published.read_bytes()), manifest)

    def test_inaccessible_staging_is_replaced_after_unlink(self) -> None:
        journal = self.root / "journal-inaccessible"
        host_config._mkdir_restricted(journal)
        staging = journal / "manifest.staging"
        fd = host_config._windows_create_private_file(
            staging, "D:P(A;;FA;;;SY)"
        )
        os.write(fd, b"stale")
        os.close(fd)
        host_config._write_private(staging, b"new_data")
        self.assertEqual(staging.read_bytes(), b"new_data")
        self.assertTrue(
            host_config._authority_path_acl_restricted(staging, directory=False)
        )
        self.assertEqual(owner_sid(staging), self.sid)

    def test_directory_at_private_path_is_refused_and_kept(self) -> None:
        target = self.root / "occupied"
        target.mkdir()
        with self.assertRaises(host_config.HostConfigError) as caught:
            host_config._write_private(target, b"data")
        self.assertEqual(
            str(caught.exception), "registration_journal_write_failed"
        )
        self.assertTrue(target.is_dir())


@contextlib.contextmanager
def _write_owner_open_denied():
    """Make an open that asks for WRITE_OWNER fail like a plain user's would.

    The agent token may hold SeRestorePrivilege (which bypasses the DACL), so
    the access-denied open is simulated on the pinned-path seam; the retry and
    the handle-owner check still run against the real directory.
    """
    real = host_config._PinnedAuthorityPath

    class _DeniedWriteOwnerPath:
        def __init__(self, path, *, directory=False, access=None, share=None):
            if access is not None and access & host_config._WRITE_OWNER:
                raise host_config.HostConfigError(
                    "daemon_authority_invalid", winerror=5
                )
            self._pinned = real(
                path, directory=directory, access=access, share=share
            )

        def __getattr__(self, name):
            return getattr(self._pinned, name)

    with mock.patch.object(
        host_config, "_PinnedAuthorityPath", _DeniedWriteOwnerPath
    ):
        yield


class RepairWithoutWriteOwnerTest(_WindowsAuthorityCase):
    def _modify_only_sddl(self) -> str:
        return (
            f"O:{self.sid}"
            f"D:(A;OICI;0x1301bf;;;{self.sid})(A;OICI;FR;;;WD)"
        )

    def test_owner_user_without_write_owner_grant_is_repaired(self) -> None:
        directory = self.root / "modify-only"
        create_directory_with_sddl(directory, self._modify_only_sddl())
        with _write_owner_open_denied():
            self.assertTrue(
                host_config._repair_authority_directory_acl(directory)
            )
        self.assertTrue(
            host_config._authority_path_acl_restricted(directory, directory=True)
        )
        self.assertEqual(owner_sid(directory), self.sid)

    def test_write_owner_denied_without_sid_fails_closed(self) -> None:
        directory = self.root / "modify-only-nosid"
        create_directory_with_sddl(directory, self._modify_only_sddl())
        before = security_sddl(directory)
        with _write_owner_open_denied():
            with mock.patch.object(
                host_config, "_windows_current_user_sid", return_value=None
            ):
                self.assertFalse(
                    host_config._repair_authority_directory_acl(directory)
                )
        self.assertEqual(security_sddl(directory), before)

    def test_write_owner_denied_for_other_expected_owner_fails_closed(
        self,
    ) -> None:
        directory = self.root / "modify-only-other-owner"
        create_directory_with_sddl(directory, self._modify_only_sddl())
        before = security_sddl(directory)
        with _write_owner_open_denied():
            with mock.patch.object(
                host_config,
                "_windows_current_user_sid",
                return_value="S-1-5-21-0-0-0-9999",
            ):
                self.assertFalse(
                    host_config._repair_authority_directory_acl(directory)
                )
        self.assertEqual(security_sddl(directory), before)


class UnreadableRecordReplacementTest(_WindowsAuthorityCase):
    def test_write_replaces_record_that_denies_read(self) -> None:
        directory = self.root / "authority"
        host_config._mkdir_restricted(directory)
        record = self._record()
        path = directory / "daemon-authority.json"
        fd = host_config._windows_create_private_file(
            path, "D:P(A;;FA;;;SY)"
        )
        os.write(fd, b"{}")
        os.close(fd)
        host_config.write_daemon_authority(record, authority_dir=directory)
        self.assertEqual(
            host_config.read_daemon_authority(
                "dayz-mcp", authority_dir=directory
            ),
            record,
        )
        self.assertTrue(
            host_config._authority_path_acl_restricted(path, directory=False)
        )
        self.assertEqual(owner_sid(path), self.sid)



@unittest.skipUnless(os.name == "nt", "Windows SDDL aliases")
class BuiltinAccountAliasOwnerTest(unittest.TestCase):
    """SDDL prints RID 500/501 owners as LA/LG, not as their S-1-5-21 SID.

    GitHub's Windows runners run as the renamed built-in Administrator, so an
    owner check against the raw SID string rejected every correctly owned
    object there (daemon_authority_acl_failed in CI).
    """

    def setUp(self) -> None:
        sid = host_config._windows_current_user_sid()
        self.assertIsNotNone(sid)
        self.domain = sid.rsplit("-", 1)[0]

    def _owner_for(self, sid: str | None) -> str | None:
        with mock.patch.object(
            host_config, "_windows_current_user_sid", return_value=sid
        ):
            return host_config._windows_current_user_sddl_owner()

    def test_builtin_administrator_owner_is_the_la_alias(self) -> None:
        self.assertEqual(self._owner_for(self.domain + "-500"), "LA")

    def test_builtin_guest_owner_is_the_lg_alias(self) -> None:
        self.assertEqual(self._owner_for(self.domain + "-501"), "LG")

    def test_ordinary_account_owner_is_the_full_sid(self) -> None:
        sid = self.domain + "-1001"
        self.assertEqual(self._owner_for(sid), sid)

    def test_unknown_sid_stays_fail_closed(self) -> None:
        self.assertIsNone(self._owner_for(None))

    def test_la_owned_restricted_dacl_matches_the_builtin_administrator(self) -> None:
        expected = self._owner_for(self.domain + "-500")
        self.assertTrue(
            host_config._sddl_dacl_restricted(
                "O:LAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)",
                require_protected=True,
                expected_owner=expected,
            )
        )
        self.assertFalse(
            host_config._sddl_dacl_restricted(
                "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)",
                require_protected=True,
                expected_owner=expected,
            )
        )


if __name__ == "__main__":
    unittest.main()
