"""Bounds that only protect a test from hanging.

No test that uses HANG_GUARD_S measures it: the waits it bounds end as soon
as the thing they wait for happens, and the value only has to be far above
what a machine at 100 % CPU needs and below the timeout of the CI job that
would otherwise be spent waiting.
"""

from __future__ import annotations

# Only a guard against a hang: no test measures it. It sits above the longest
# bounded wait of one test here (test_bug046_startup_deadlock: 4 x (17 + 40 +
# 25) s = 328 s) and below the shortest CI job timeout (15 min for the Linux
# tier, 25 for the fast tier, 30 for a shard of the whole suite,
# .github/workflows/tests.yml).
HANG_GUARD_S = 480.0
