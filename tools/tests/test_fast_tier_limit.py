"""The fast tier's time limit in tests._fast_tier, on a fake clock.

Each case builds a small tests package in a temporary folder with copies of
the real _tiers.py and _fast_tier.py. Its __init__ replaces time.perf_counter,
so the suite measures exact values without waiting.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests._tiers import slow_test
from tests.hang_guard_helpers import HANG_GUARD_S

_HERE = Path(__file__).resolve().parent

_CLOCK = """\
import time

_now = 0.0


def spend(seconds):
    global _now
    _now += seconds


time.perf_counter = lambda: _now
"""

_IMPORTS = """\
import unittest

import tests
from tests._tiers import slow_test
"""

_MARKED = (
    _IMPORTS
    + """
@slow_test
class MarkedFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tests.spend(21.0)

    def test_marked(self) -> None:
        pass


class MarkedSample(unittest.TestCase):
    @slow_test
    def test_marked(self) -> None:
        tests.spend(1.0)

    def test_quick(self) -> None:
        tests.spend(0.75)
"""
)

_UNMARKED = (
    _IMPORTS
    + """
class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tests.spend(21.0)

    def test_quick(self) -> None:
        pass


class Sample(unittest.TestCase):
    def test_x(self) -> None:
        print("printed by a test")
        tests.spend(1.0)
"""
)

_QUICK = """\
import unittest

import tests


class Quick(unittest.TestCase):
    pass


for number in range(35):
    setattr(Quick, f"test_{number}", lambda self: tests.spend(0.25))
"""

_FAILING = """\
import unittest

import tests


class Sample(unittest.TestCase):
    def test_fails(self) -> None:
        self.fail("boom")

    def test_slow(self) -> None:
        tests.spend(1.0)
"""


def _run_package(modules: dict[str, str], *, fast: bool) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tests_dir = root / "tests"
        tests_dir.mkdir()
        (tests_dir / "__init__.py").write_text(_CLOCK, encoding="utf-8", newline="\n")
        for name in ("_tiers.py", "_fast_tier.py"):
            shutil.copyfile(_HERE / name, tests_dir / name)
        for name, source in modules.items():
            (tests_dir / name).write_text(source, encoding="utf-8", newline="\n")
        env = dict(os.environ)
        if fast:
            env["DAYZ_MCP_FAST_TESTS"] = "1"
        else:
            env.pop("DAYZ_MCP_FAST_TESTS", None)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tests._fast_tier"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=HANG_GUARD_S,
        )
    return result.returncode, result.stdout


@slow_test
@unittest.skipIf(
    sys.version_info < (3, 12),
    "unittest collects test durations since Python 3.12",
)
class FastTierLimitTest(unittest.TestCase):
    def test_unmarked_and_slow_is_red(self) -> None:
        code, output = _run_package(
            {"test_marked.py": _MARKED, "test_unmarked.py": _UNMARKED},
            fast=True,
        )
        expected = (
            "FAILED: the fast tier ran something that took 1 s or more:\n"
            "  21.00 s  setUpClass (tests.test_unmarked.Fixture)\n"
            "   1.00 s  test_x (tests.test_unmarked.Sample.test_x)\n"
            "Make it faster, or mark it @slow_test (tools/tests/_tiers.py): "
            "then only the whole suite runs it.\n"
            "For a setUpClass the mark goes on the class.\n"
        )
        self.assertEqual(code, 1, output)
        self.assertIn("printed by a test\n", output)
        self.assertTrue(output.endswith(expected), output)

    def test_marked_is_green(self) -> None:
        code, output = _run_package(
            {"test_marked.py": _MARKED, "test_quick.py": _QUICK},
            fast=True,
        )
        self.assertEqual(code, 0, output)
        self.assertNotIn("FAILED", output)
        rows = re.findall(r"^\d+\.\d{3}s ", output, re.MULTILINE)
        self.assertEqual(len(rows), 30, output)

    def test_failed_run_stays_failed_and_says_only_that(self) -> None:
        code, output = _run_package({"test_fail.py": _FAILING}, fast=True)
        self.assertEqual(code, 1, output)
        self.assertNotIn("FAILED: the fast tier", output)
        self.assertNotIn("@slow_test", output)

    def test_without_the_variable_it_refuses(self) -> None:
        code, output = _run_package(
            {"test_marked.py": _MARKED, "test_unmarked.py": _UNMARKED},
            fast=False,
        )
        self.assertNotEqual(code, 0, output)
        self.assertIn("DAYZ_MCP_FAST_TESTS", output)
        self.assertNotIn("Ran ", output)
        self.assertNotIn("Slowest test durations", output)
        self.assertNotIn("FAILED: the fast tier", output)


if __name__ == "__main__":
    unittest.main()
