"""dayz_test_run(build=True, pack_only=True) packs the mod and then opens DayZ.

`pack_only` only skips binarization: every call without preflight=true opens
DayZ, also with build=true and pack_only=true. The published tool description
and the dayz-test-run skill both say so, so an agent does not read `pack_only`
as "only pack" and open a server it did not want.
"""
from __future__ import annotations

import functools
import re
import unittest

from dayz_mcp import skills_catalog
from dayz_mcp.effective_schema import resolve_effective_schemas
from tests._tiers import slow_test
from tests._tool_models import real_tool_models

SENTENCE = (
    "Every call without preflight=true opens DayZ, also with build=true and "
    "pack_only=true; pack_only only skips binarization."
)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("`", "")).strip()


@functools.lru_cache(maxsize=1)
@real_tool_models
def _published() -> dict[str, dict]:
    return resolve_effective_schemas()


class PackOnlyWordingTest(unittest.TestCase):
    @slow_test
    def test_published_description_says_pack_only_still_opens_dayz(self) -> None:
        description = _published()["dayz_test_run"]["description"]
        self.assertIn(SENTENCE, _flat(description))

    def test_the_dayz_test_run_skill_says_pack_only_still_opens_dayz(self) -> None:
        catalog = skills_catalog.SkillCatalog.load()
        data, _mime = catalog.read("skill://dayz-test-run/SKILL.md")
        self.assertIn(SENTENCE, _flat(data.decode("utf-8")))


if __name__ == "__main__":
    unittest.main()
