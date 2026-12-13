"""The relative-link checker, and the pages it guards.

A moved README section leaves a stale link behind; this test keeps the user
facing pages honest and pins the checker's own detection (missing file, bad
fragment, an escaping path).
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

REPO = Path(__file__).resolve().parents[2]
CHECKER = REPO / "tools" / "checks" / "check_md_links.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("check_md_links", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MarkdownLinksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = _module()

    def test_user_facing_pages_have_no_broken_links(self) -> None:
        paths = [REPO / name for name in self.checker.DEFAULT_FILES]
        self.assertEqual(
            self.checker.check(paths, repo=REPO), [],
            "a README or docs link does not resolve; run "
            "python tools/checks/check_md_links.py",
        )

    def test_a_missing_target_bad_fragment_and_escape_are_reported(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "target.md").write_text("# A Heading\n", encoding="utf-8")
            source = root / "source.md"
            source.write_text(
                "[ok](target.md#a-heading)\n"
                "[missing](nope.md)\n"
                "[bad anchor](target.md#not-there)\n"
                "[escape](../outside.md)\n",
                encoding="utf-8",
            )
            broken = self.checker.check([source], repo=root)
        text = "\n".join(broken)
        self.assertEqual(len(broken), 3, broken)
        self.assertIn("nope.md", text)
        self.assertIn("no such heading", text)
        self.assertIn("escapes the repo", text)
        self.assertNotIn("a-heading", text)


    def test_fenced_code_and_github_line_anchors_are_not_prose_links(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "target.md").write_text("# A Heading\n", encoding="utf-8")
            source = root / "source.md"
            source.write_text(
                "```markdown\n[not a link](nope.md)\n```\n"
                "[line anchor](target.md#L42)\n"
                "[line range](target.md#L2-L10)\n"
                "[heading](target.md#a-heading)\n",
                encoding="utf-8",
            )
            broken = self.checker.check([source], repo=root)
        self.assertEqual(broken, [])

    def test_release_notes_are_checked_by_default(self) -> None:
        self.assertIn("docs/RELEASE.md", self.checker.DEFAULT_FILES)


if __name__ == "__main__":
    unittest.main()
