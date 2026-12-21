"""Ticket 688d step 5: user guides explain the setup dayz_test_run object."""

from __future__ import annotations

import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


class DayzTestRunDocsTest(unittest.TestCase):
    def test_quickstart_and_llms_install_explain_the_object_and_flags(self) -> None:
        for name in ("QUICKSTART.md", "llms-install.md"):
            with self.subTest(doc=name):
                body = (REPO / name).read_text(encoding="utf-8")
                self.assertIn("dayz_test_run", body)
                self.assertIn("--project-mod", body)
                self.assertIn("--project-source", body)
                self.assertIn(
                    "tools/README-mcp.md#native-launcher-host-policy", body
                )
        llms = (REPO / "llms-install.md").read_text(encoding="utf-8")
        for token in ("prerequisites", "needs_project", "existing", "blocked"):
            self.assertIn(token, llms)


if __name__ == "__main__":
    unittest.main()
