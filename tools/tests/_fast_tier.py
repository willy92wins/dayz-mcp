"""Run the fast tier with a time limit and its 30 slowest tests.

With DAYZ_MCP_FAST_TESTS=1, from tools/:

    python -B -m tests._fast_tier

It runs the same discovery as `python -m unittest discover -s tests -t .` and
adds three things: it prints the 30 slowest tests, it times setUpClass itself
because unittest does not, and it exits 1 when a test or a setUpClass took 1 s
or more.

The tier's rule is 0.2 s (tools/tests/_tiers.py), and the limit here is 1 s
because one run is not a measurement. A GitHub runner can be 1.6 times slower
than another, and a garbage collection adds up to 0.4 s to whichever test it
lands on. In some 30 runs on GitHub's runners (2026-12-24) the slowest unmarked
test took 0.72 s.

tearDownClass and the module fixtures are not timed: in the 16 of those runs
that did time them, the slowest took 1 ms. unittest times tests since 3.12, so
CI's 3.11 job keeps the plain unittest command.
"""

from __future__ import annotations

import sys
import time
import unittest

from tests._tiers import FAST_TIER_ONLY

LIMIT_S = 1.0
SLOWEST_SHOWN = 30

_HEAD = (
    "FAILED: the fast tier ran something that took %g s or more:\n" % LIMIT_S
)
_TAIL = (
    "Make it faster, or mark it @slow_test (tools/tests/_tiers.py): "
    "then only the whole suite runs it.\n"
    "For a setUpClass the mark goes on the class.\n"
)


class _TimedSuite(unittest.TestSuite):
    """A TestSuite that adds setUpClass to result.collectedDurations."""

    def _handleClassSetUp(
        self, test: unittest.TestCase, result: unittest.TestResult
    ) -> None:
        started = time.perf_counter()
        super()._handleClassSetUp(test, result)
        seconds = time.perf_counter() - started
        if test.__class__ is not result._previousTestClass:
            name = "setUpClass (%s)" % unittest.util.strclass(test.__class__)
            result.collectedDurations.append((name, seconds))


class _FastTierLoader(unittest.TestLoader):
    suiteClass = _TimedSuite


class _FastTierRunner(unittest.TextTestRunner):
    def run(self, test: unittest.TestSuite) -> unittest.TestResult:
        result = super().run(test)
        if not result.wasSuccessful():
            return result
        slow = sorted(
            (
                (seconds, name)
                for name, seconds in result.collectedDurations
                if seconds >= LIMIT_S
            ),
            reverse=True,
        )
        if slow:
            lines = [_HEAD]
            lines.extend("%7.2f s  %s\n" % item for item in slow)
            # On stdout, so that it comes last. What the tests printed is still
            # in that buffer, and GitHub reads stdout and stderr apart: sent to
            # stderr, the message would be buried under it.
            sys.stdout.write("".join(lines) + _TAIL)
            sys.exit(1)
        return result


def main() -> None:
    if not FAST_TIER_ONLY:
        sys.exit(
            "DAYZ_MCP_FAST_TESTS=1 is required: without it the slow tier runs "
            "too and every slow test would break the limit."
        )
    unittest.main(
        module=None,
        argv=[
            sys.argv[0],
            "discover",
            "-s",
            "tests",
            "-t",
            ".",
            "--durations",
            str(SLOWEST_SHOWN),
        ],
        testRunner=_FastTierRunner,
        testLoader=_FastTierLoader(),
    )


if __name__ == "__main__":
    main()
