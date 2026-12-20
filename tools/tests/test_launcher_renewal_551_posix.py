"""Issue #551: POSIX first-use race of the private policy directory.

The Windows DACL tests in ``test_launcher_renewal_551`` are skipped off
Windows; these two are skipped on Windows, so they live in their own module
and the CI Linux job runs it (the Linux port list in tests.yml) instead of
losing that coverage to a skip.
"""

from __future__ import annotations

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import native_bundle_renewal as renewal


@unittest.skipUnless(os.name != "nt", "POSIX mkdir race")
class PosixPolicyRootRaceTest(unittest.TestCase):
    """First use race: FileExistsError accepted only after lstat validation."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.root = self.base / "dayz-mcp-policy-root-1"

    def _losing_mkdir(self, target: Path):
        """Raise FileExistsError for the root only; tempfile.mkdtemp still works.

        Patching ``renewal.os.mkdir`` patches the shared ``os`` module, so a
        blanket FileExistsError would also break mkdtemp's own mkdir of the
        per-run directory. Delegate every other path to the real mkdir.
        """
        real_mkdir = os.mkdir

        def create(path, mode=0o777, *args, **kwargs):
            if os.fspath(path) == os.fspath(target):
                raise FileExistsError(errno.EEXIST, "File exists", os.fspath(path))
            return real_mkdir(path, mode, *args, **kwargs)

        return create

    def test_losing_the_mkdir_race_accepts_a_validated_root(self) -> None:
        os.mkdir(self.root, 0o700)
        with patch.object(
            renewal, "_posix_policy_root", return_value=self.root
        ), patch.object(renewal.os, "mkdir", side_effect=self._losing_mkdir(self.root)):
            directory = renewal._posix_private_policy_directory()
        try:
            self.assertEqual(directory.parent, self.root)
            self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
        finally:
            renewal._discard_private_directory(directory)

    def test_losing_the_mkdir_race_to_an_unprivate_root_is_refused(self) -> None:
        os.mkdir(self.root, 0o755)
        with patch.object(
            renewal, "_posix_policy_root", return_value=self.root
        ), patch.object(renewal.os, "mkdir", side_effect=self._losing_mkdir(self.root)):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._posix_private_policy_directory()
        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        self.assertTrue(self.root.is_dir())


if __name__ == "__main__":
    unittest.main()
