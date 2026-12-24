"""wait_for looks again as soon as the file it waits on changes (adaptive polling).

The contract this module pins (optimization plan, `wait_for` item; decided on
2026-12-21):

* ``log_matches`` and ``file_matches`` keep their regular checks at
  ``poll_interval_s``. Between two regular checks they look at the size of the
  files they watch about every 0.1 s, and when a size changed the next check
  runs at once: an early check. A line written 0.2 s into a wait is found
  about 0.1 s later, not at the next ``poll_interval_s``.
* An early check counts in ``probes``. A wait whose files never change makes
  exactly the regular checks it made before.
* ``file_matches`` renews the lease on its regular checks only. An early check
  reads the file and neither renews the lease nor asks the daemon for the
  runs, so a wait that never matches renews once per ``poll_interval_s``
  whatever the file does.
* ``players_*`` and ``entity_state`` are unchanged: each of their probes is a
  trip to the game, so they keep one probe per ``poll_interval_s`` and sleep
  the whole interval between probes.
* A look only brings a check forward. A file that cannot be read gets one
  early check per change of its size, not one per look; a look that fails
  turns the looks off and leaves the regular checks; a look that waits for a
  busy worker until the deadline still ends in ``log_paths_timeout``; and a
  look that hangs does not keep the call past ``timeout_s``.
* An early match of ``file_matches`` answers for the lease and the run like
  any other: a wait that lost either does not succeed.
* A spent budget is still the ``wait_for_timeout`` error with its fields, and
  the deadline still ends the wait at ``timeout_s``, between two looks too.

The clock is fake (``_ScheduledClock``): time moves only when wait_for sleeps,
and a write scheduled at a time runs inside the sleep that reaches it, so the
``elapsed_s`` and the counts below are exact.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import statistics
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import dayz_test_tool, server
from tests.wait_for_helpers import PinnedClosePolicy, _ExactWaitClock
from tests._tiers import slow_test

# The tool's default poll_interval_s.
POLL_S = 2.0
TIMEOUT_S = 10.0
# The regular checks of a 10 s wait polled every 2 s: at 0, 2, 4, 6 and 8 s.
REGULAR_CHECKS = 5
# When the awaited line is written, as in an action followed by wait_for.
ARRIVAL_S = 0.2
# A write before the first look, which has only the last check to compare with.
BEFORE_FIRST_LOOK_S = 0.05
# "Well before poll_interval_s": a quarter of it. The early check comes about
# 0.1 s after the write; before this change the line was found at POLL_S.
EARLY_S = POLL_S / 4
# A late write, between the regular checks at 4 and 6 s, and the time it may
# take to be seen: two looks.
LATE_ARRIVAL_S = 5.3
LATE_SLACK_S = 0.2
# The longest sleep between two looks at the log, and the float slack on it.
LOOK_S = 0.1
FLOAT_SLACK = 1e-6
# The sleeps of a wait whose files never change: one per look, and one more
# per regular check for the rounding of the fake clock.
QUIET_SLEEPS = round(TIMEOUT_S / LOOK_S) + REGULAR_CHECKS
# file_matches reads in a thread that gets the fake time left as its budget on
# the real clock: the last write comes a poll interval before the deadline, so
# that a loaded machine has time to read it.
LAST_WRITE_S = TIMEOUT_S - POLL_S
# On the real clock: the budgets tried, in turn, for a wait whose look hangs. A
# loaded machine can spend a short one on the first check, before any look.
HUNG_TIMEOUTS_S = (1.0, 5.0, 20.0)
# How long the look stays blocked, and how soon the call has to end all the same.
HANG_S = 60.0
ENDS_WITHIN_S = HANG_S / 2
# A wait that sleeps this many times is looping on a zero delay: fail it
# instead of hanging the run.
MAX_SLEEPS = 5000
# Arrival times spread over one poll interval, for the mean delay.
SPREAD = tuple(0.05 + 0.1 * index for index in range(20))
# Mean delay between the write and the answer over SPREAD: about 0.05 s with
# a look every 0.1 s; 1.0 s when the line waits for the next regular check.
MEAN_DELAY_BOUND_S = 0.15

NEEDLE = "[MCP-ADAPTIVE] needle line"
FILE_PATTERN = "MARKER"
SESSION = "session-adaptive-0001"
LEASE = "lease-adaptive"

# lifecycle_status calls of a 10 s log_matches wait polled every 2 s whose
# log never changes, as origin/main@090774a82 makes them: the resolution
# before polling, the refresh on the first probe and the refresh after 5 s.
LOG_STATUS_CALLS = 3
# lifecycle_status calls of a 10 s file_matches wait polled every 2 s that
# never matches: one before polling and one per regular check.
FILE_STATUS_CALLS = 1 + REGULAR_CHECKS


class _ServerLoopCase(unittest.IsolatedAsyncioTestCase):
    """Async tests on a loop without asyncio's debug mode, as the server runs.

    IsolatedAsyncioTestCase turns that mode on. It takes a stack trace for every
    callback, which on Python 3.11 is most of the time of a wait with many looks.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        asyncio.get_running_loop().set_debug(False)


class _ScheduledClock(_ExactWaitClock):
    """_ExactWaitClock that also runs actions scheduled at fake times.

    An action scheduled at ``when`` runs inside the first sleep whose end
    reaches ``when``, after the clock moved: the wait's next look sees it.
    """

    def __init__(self) -> None:
        super().__init__()
        self._pending: list[tuple[float, int, Callable[[], None]]] = []

    def at(self, when: float, action: Callable[[], None]) -> None:
        self._pending.append((when, len(self._pending), action))
        self._pending.sort(key=lambda item: (item[0], item[1]))

    def every(
        self,
        start: float,
        step: float,
        until: float,
        action: Callable[[int], None],
    ) -> None:
        index = 0
        while start + index * step < until:
            self.at(start + index * step, lambda index=index: action(index))
            index += 1

    async def sleep(self, delay: float) -> None:
        if len(self.sleeps) >= MAX_SLEEPS:
            raise AssertionError(
                f"wait_for slept {MAX_SLEEPS} times; last delays "
                f"{self.sleeps[-5:]}: a loop on a zero delay?"
            )
        await super().sleep(delay)
        while self._pending and self._pending[0][0] <= self.now + 1e-9:
            _when, _order, action = self._pending.pop(0)
            action()


@contextmanager
def _installed(clock: _ScheduledClock) -> Iterator[_ScheduledClock]:
    with (
        patch("dayz_mcp.server.time.monotonic", clock),
        patch("dayz_mcp.server.asyncio.sleep", clock.sleep),
    ):
        yield clock


def _append(path: Path, *lines: str) -> None:
    """Append LF-terminated lines as bytes, the way the game appends its logs."""

    with path.open("ab") as handle:
        handle.write("".join(line + "\n" for line in lines).encode("utf-8"))


def _payload(message: str) -> dict[str, Any]:
    """The JSON object a ``wait_for_timeout`` error carries after its code."""

    prefix = "wait_for_timeout: "
    if not message.startswith(prefix):
        raise AssertionError(f"not a wait_for_timeout error: {message!r}")
    return json.loads(message[len(prefix):])


def _live_process(pid: int = 4242) -> dict[str, Any]:
    """A process stamp recent enough that files written now pass the floor."""

    stamp = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    return {"pid": pid, "creation_time_utc": stamp}


class _CountingLock(asyncio.Lock):
    """asyncio.Lock that counts the times it was taken."""

    def __init__(self) -> None:
        super().__init__()
        self.taken = 0

    async def acquire(self) -> bool:
        acquired = await super().acquire()
        self.taken += 1
        return acquired


class _LogRuntime:
    """What ``wait_for(log_matches)`` needs from a runtime, and no bridge."""

    def __init__(self, profiles: Path) -> None:
        self.tool_lock = asyncio.Lock()
        self.status_calls = 0
        snapshot = [
            {
                "run_id": "run-a",
                "mod": "@ExampleMod",
                "profiles": str(profiles),
                "processes": [_live_process()],
            }
        ]

        async def lifecycle_status() -> dict[str, Any]:
            self.status_calls += 1
            return {"runs": snapshot}

        self.lifecycle_status = lifecycle_status

    async def call_bridge(
        self, cmd: str, args: dict, peer: str, timeout_s: float
    ) -> dict:
        raise AssertionError(f"log_matches must not call the bridge (got {cmd})")


class _LogCase:
    """A server profile with a live script log, a runtime and a fake clock."""

    def make(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.profiles = Path(self._tmp.name) / "_server" / "profiles"
        self.profiles.mkdir(parents=True)
        self.log = self.profiles / "script.log"
        _append(self.log, "SCRIPT : mission init", "SCRIPT : bridge loaded")
        self.runtime = _LogRuntime(self.profiles)
        self.clock = _ScheduledClock()

    async def wait(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("timeout_s", TIMEOUT_S)
        kwargs.setdefault("poll_interval_s", POLL_S)
        kwargs.setdefault("lookback_lines", 0)
        with _installed(self.clock):
            return await server.execute_wait_for(
                self.runtime, "log_matches", pattern=NEEDLE, **kwargs
            )


class LogMatchesLooksBetweenChecksTest(
    _LogCase, PinnedClosePolicy, _ServerLoopCase
):
    def setUp(self) -> None:
        super().setUp()
        self.make()

    async def test_a_line_written_0_2_s_in_is_found_well_before_poll_interval(
        self,
    ) -> None:
        self.clock.at(ARRIVAL_S, lambda: _append(self.log, f"SCRIPT : {NEEDLE}"))
        result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertIn(NEEDLE, result["observed"])
        self.assertGreaterEqual(result["elapsed_s"], ARRIVAL_S - FLOAT_SLACK)
        self.assertLessEqual(
            result["elapsed_s"],
            EARLY_S,
            f"a line written at {ARRIVAL_S} s was found at {result['elapsed_s']} s "
            f"with poll_interval_s={POLL_S}; the wait slept {self.clock.sleeps}",
        )

    async def test_a_line_written_between_two_late_checks_is_found_within_a_look(
        self,
    ) -> None:
        self.clock.at(
            LATE_ARRIVAL_S, lambda: _append(self.log, f"SCRIPT : {NEEDLE}")
        )
        result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertGreaterEqual(result["elapsed_s"], LATE_ARRIVAL_S - FLOAT_SLACK)
        self.assertLessEqual(
            result["elapsed_s"],
            LATE_ARRIVAL_S + LATE_SLACK_S,
            f"a line written at {LATE_ARRIVAL_S} s was found at "
            f"{result['elapsed_s']} s: looks between regular checks must go on "
            "for the whole wait, not only after it starts",
        )

    async def test_a_log_that_never_changes_gets_only_the_regular_checks(
        self,
    ) -> None:
        result = await self.wait(on_timeout="return")

        self.assertFalse(result["satisfied"])
        self.assertAlmostEqual(result["elapsed_s"], TIMEOUT_S, delta=FLOAT_SLACK)
        self.assertEqual(result["probes"], REGULAR_CHECKS)
        self.assertEqual(self.runtime.status_calls, LOG_STATUS_CALLS)
        self.assertLessEqual(len(self.clock.sleeps), QUIET_SLEEPS)

    async def test_a_log_that_grows_without_the_needle_times_out_with_its_fields(
        self,
    ) -> None:
        self.clock.every(
            0.3, 0.4, TIMEOUT_S, lambda index: _append(self.log, f"SCRIPT : tick {index}")
        )
        with self.assertRaises(server.ToolError) as caught:
            await self.wait()
        payload = _payload(str(caught.exception))

        self.assertEqual(payload["condition"], "log_matches")
        self.assertIs(payload["satisfied"], False)
        self.assertIs(payload["timed_out"], True)
        self.assertAlmostEqual(payload["elapsed_s"], TIMEOUT_S, delta=FLOAT_SLACK)
        self.assertEqual(payload["not_ready_probes"], 0)
        self.assertIn("observed", payload)
        self.assertIn("scanned", payload)
        self.assertNotIn("ok", payload)
        # Each write brought a check forward, and those early checks count.
        self.assertGreater(payload["probes"], REGULAR_CHECKS)
        # None of them resolved the log paths again.
        self.assertEqual(self.runtime.status_calls, LOG_STATUS_CALLS)

    async def test_the_deadline_still_ends_the_wait_between_two_looks(self) -> None:
        result = await self.wait(timeout_s=0.95, on_timeout="return")

        self.assertFalse(result["satisfied"])
        self.assertAlmostEqual(result["elapsed_s"], 0.95, delta=FLOAT_SLACK)
        self.assertLessEqual(
            max(self.clock.sleeps),
            LOOK_S + FLOAT_SLACK,
            f"the wait slept {self.clock.sleeps}: it did not look at the log "
            f"every {LOOK_S} s between checks",
        )
        # A look that starts at the deadline would find no time for a worker
        # and blame the log paths for a wait that only ran out.
        self.assertIsNone(result.get("last_error"))

    async def test_a_change_in_any_log_of_the_launch_brings_the_check_forward(
        self,
    ) -> None:
        for name in ("script.log", "DayZServer_x64.RPT"):
            with self.subTest(log=name):
                self.make()
                _append(self.profiles / "DayZServer_x64.RPT", "RPT : start")
                # The logs are read oldest first. A fixed order makes one of the
                # two cases change a log that is not the first.
                older = self.log.stat().st_mtime - 1.0
                os.utime(self.log, (older, older))
                target = self.profiles / name
                self.clock.at(
                    ARRIVAL_S,
                    lambda target=target: _append(target, f"SCRIPT : {NEEDLE}"),
                )
                result = await self.wait()

                self.assertTrue(result["satisfied"])
                self.assertLessEqual(
                    result["elapsed_s"],
                    EARLY_S,
                    f"a line written to {name} at {ARRIVAL_S} s was found at "
                    f"{result['elapsed_s']} s",
                )

    async def test_a_log_rewritten_shorter_is_read_early_too(self) -> None:
        self.clock.at(
            ARRIVAL_S,
            lambda: self.log.write_bytes(f"S : {NEEDLE}\n".encode("utf-8")),
        )
        result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertLessEqual(result["elapsed_s"], EARLY_S)

    async def test_a_log_deleted_during_the_wait_does_not_stop_the_looks(
        self,
    ) -> None:
        gone = self.profiles / "DayZServer_x64.RPT"
        _append(gone, "RPT : start")
        self.clock.at(0.15, gone.unlink)
        self.clock.at(0.5, lambda: _append(self.log, f"SCRIPT : {NEEDLE}"))
        result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertLessEqual(
            result["elapsed_s"],
            0.5 + LATE_SLACK_S,
            f"with one log of the launch deleted, a line written to another at "
            f"0.5 s was found at {result['elapsed_s']} s",
        )

    async def test_an_early_check_takes_the_tool_lock_like_every_probe(self) -> None:
        self.runtime.tool_lock = _CountingLock()
        self.clock.every(
            0.3, 0.4, TIMEOUT_S, lambda index: _append(self.log, f"SCRIPT : tick {index}")
        )
        result = await self.wait(on_timeout="return")

        self.assertGreater(result["probes"], REGULAR_CHECKS)
        # Once to resolve the logs before polling, then once per probe.
        self.assertEqual(self.runtime.tool_lock.taken, 1 + result["probes"])

    async def test_an_early_check_does_not_list_the_profiles_folder_again(
        self,
    ) -> None:
        real = server._current_launch_logs
        listings: dict[bool, int] = {}
        for grows in (False, True):
            self.make()
            if grows:
                self.clock.every(
                    0.3,
                    0.4,
                    TIMEOUT_S,
                    lambda index: _append(self.log, f"SCRIPT : tick {index}"),
                )
            calls: list[str] = []

            def counted(
                profiles_dir: str,
                start_epoch: float | None,
                calls: list[str] = calls,
            ) -> list[str]:
                calls.append(profiles_dir)
                return real(profiles_dir, start_epoch)

            with patch.object(server, "_current_launch_logs", counted):
                result = await self.wait(on_timeout="return")
            listings[grows] = len(calls)
        # The last wait is the one whose log grew: its early checks happened.
        self.assertGreater(result["probes"], REGULAR_CHECKS)
        self.assertGreater(listings[False], 0)
        self.assertEqual(listings[True], listings[False])

    async def test_a_log_that_cannot_be_read_gets_one_early_check_per_change(
        self,
    ) -> None:
        # Every read fails, so the marker stays at the size before the write.
        # A look that compared sizes with the marker alone would check again
        # on every look until the deadline.
        def unreadable(
            _paths: list[str], markers: dict[str, Any]
        ) -> tuple[list[str], dict[str, Any], dict[str, int], bool]:
            return [], dict(markers), {}, False

        self.clock.at(0.3, lambda: _append(self.log, "SCRIPT : tick"))
        with patch.object(server, "_new_log_lines", unreadable):
            result = await self.wait(on_timeout="return")

        self.assertFalse(result["satisfied"])
        self.assertEqual(result["probes"], REGULAR_CHECKS + 1)

    async def test_a_look_that_fails_leaves_the_regular_checks(self) -> None:
        pool_run = server._LOG_WORK_POOL.run
        looks: list[float] = []

        async def run(fn: Callable[[Any], Any], deadline: float | None) -> Any:
            # Between the first two regular checks the only work is a look.
            if 0.0 < self.clock.now < POLL_S:
                looks.append(self.clock.now)
                raise RuntimeError("the look failed")
            return await pool_run(fn, deadline)

        self.clock.at(
            POLL_S + 0.3, lambda: _append(self.log, f"SCRIPT : {NEEDLE}")
        )
        with patch.object(server._LOG_WORK_POOL, "run", run):
            result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertEqual(len(looks), 1, "a look that failed was tried again")
        self.assertAlmostEqual(result["elapsed_s"], 2 * POLL_S, delta=FLOAT_SLACK)

    async def test_a_busy_worker_pool_still_ends_in_log_paths_timeout(self) -> None:
        # Both workers stay busy after the first check, so the next file work
        # waits for one until the deadline: a regular check before this
        # change, a look now. The answer has to name the same cause.
        pool_run = server._LOG_WORK_POOL.run

        async def run(fn: Callable[[Any], Any], deadline: float) -> Any:
            if self.clock.now > 0.0:
                self.clock.now = deadline
                raise server._LogSlotTimeoutError
            return await pool_run(fn, deadline)

        with patch.object(server._LOG_WORK_POOL, "run", run):
            result = await self.wait(on_timeout="return")

        self.assertFalse(result["satisfied"])
        self.assertEqual(result.get("last_error"), "log_paths_timeout")
        self.assertAlmostEqual(result["elapsed_s"], TIMEOUT_S, delta=FLOAT_SLACK)

    @slow_test
    async def test_a_look_that_hangs_ends_with_the_call(self) -> None:
        for timeout_s in HUNG_TIMEOUTS_S:
            looked, result = await self._wait_with_a_hung_look(timeout_s)
            if looked:
                break

        self.assertTrue(looked)
        self.assertFalse(result["satisfied"])
        self.assertLess(result["elapsed_s"], ENDS_WITHIN_S)

    async def _wait_with_a_hung_look(
        self, timeout_s: float
    ) -> tuple[bool, dict[str, Any]]:
        """Whether a look started, and the answer of the wait it was part of.

        Real clock: the look blocks in its thread past the deadline. The next
        regular check is due after it, so what blocks can only be a look.
        """
        pool_run = server._LOG_WORK_POOL.run
        new_lines = server._new_log_lines
        first_read_done = threading.Event()
        in_a_look = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def read(paths: list[str], markers: dict[str, Any]) -> Any:
            answer = new_lines(paths, markers)
            first_read_done.set()
            return answer

        async def run(fn: Callable[[Any], Any], deadline: float | None) -> Any:
            if not first_read_done.is_set():
                return await pool_run(fn, deadline)

            def blocked(stop: Any) -> Any:
                in_a_look.set()
                release.wait(HANG_S)
                return fn(stop)

            return await pool_run(blocked, deadline)

        with (
            patch.object(server, "_new_log_lines", read),
            patch.object(server._LOG_WORK_POOL, "run", run),
        ):
            result = await server.execute_wait_for(
                self.runtime,
                "log_matches",
                pattern=NEEDLE,
                timeout_s=timeout_s,
                poll_interval_s=2 * timeout_s,
                lookback_lines=0,
                on_timeout="return",
            )
        return in_a_look.is_set(), result

    @slow_test
    async def test_cancelling_the_call_during_a_look_ends_it(self) -> None:
        # Real clock: the look has to be in flight when the cancel comes. The
        # next regular check is due after the deadline, so it is a look.
        pool_run = server._LOG_WORK_POOL.run
        new_lines = server._new_log_lines
        first_read_done = threading.Event()
        in_a_look = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def read(paths: list[str], markers: dict[str, Any]) -> Any:
            answer = new_lines(paths, markers)
            first_read_done.set()
            return answer

        async def run(fn: Callable[[Any], Any], deadline: float | None) -> Any:
            if not first_read_done.is_set() or in_a_look.is_set():
                return await pool_run(fn, deadline)

            def blocked(stop: Any) -> Any:
                in_a_look.set()
                release.wait(HANG_S)
                return fn(stop)

            return await pool_run(blocked, deadline)

        with (
            patch.object(server, "_new_log_lines", read),
            patch.object(server._LOG_WORK_POOL, "run", run),
        ):
            waiting = asyncio.create_task(
                server.execute_wait_for(
                    self.runtime,
                    "log_matches",
                    pattern=NEEDLE,
                    timeout_s=HANG_S,
                    poll_interval_s=2 * HANG_S,
                    lookback_lines=0,
                )
            )
            self.assertTrue(await asyncio.to_thread(in_a_look.wait, ENDS_WITHIN_S))
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, ENDS_WITHIN_S)


class MeanDelayTest(PinnedClosePolicy, _ServerLoopCase):
    async def test_the_mean_delay_over_one_poll_interval_of_writes(self) -> None:
        delays = await log_matches_delays(self, SPREAD)

        mean = statistics.fmean(delays)
        self.assertLessEqual(
            mean,
            MEAN_DELAY_BOUND_S,
            f"mean delay {mean:.3f} s over {len(delays)} writes spread over "
            f"{POLL_S} s; per write: {[round(value, 3) for value in delays]}",
        )


async def log_matches_delays(
    case: unittest.TestCase, arrivals: tuple[float, ...]
) -> list[float]:
    """For each arrival time, elapsed_s of a log_matches wait minus that time."""

    delays: list[float] = []
    for arrival in arrivals:
        with tempfile.TemporaryDirectory() as directory:
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script.log"
            _append(log, "SCRIPT : mission init")
            clock = _ScheduledClock()
            clock.at(arrival, lambda log=log: _append(log, f"SCRIPT : {NEEDLE}"))
            with _installed(clock):
                result = await server.execute_wait_for(
                    _LogRuntime(profiles),
                    "log_matches",
                    pattern=NEEDLE,
                    timeout_s=TIMEOUT_S,
                    poll_interval_s=POLL_S,
                    lookback_lines=0,
                )
            case.assertTrue(result["satisfied"])
            delays.append(result["elapsed_s"] - arrival)
    return delays


def _file_run(root: Path) -> dict[str, Any]:
    server_dir = root / "_server" / "profiles"
    client_dir = root / "_client" / "profiles"
    server_dir.mkdir(parents=True)
    client_dir.mkdir(parents=True)
    return {
        "run_id": "run-1",
        "state": "RUNNING",
        "owner_session": SESSION,
        "owner_lease_id": LEASE,
        "profiles": str(server_dir),
        "profiles_by_role": {
            "server": str(server_dir),
            "client": str(client_dir),
            "offline": str(client_dir),
        },
        "processes": [{"role": "server", "pid": 1}, {"role": "client", "pid": 2}],
    }


class _FileRuntime:
    """What ``wait_for(file_matches)`` needs: a lease, one owned run, beats."""

    def __init__(self, run: dict[str, Any]) -> None:
        self.identity = SimpleNamespace(session_id=SESSION)
        self.tool_lock = asyncio.Lock()
        self._control = SimpleNamespace(
            active_lease_token="tok", active_lease_id=LEASE
        )
        self.runs = [run]
        self.beats: list[str] = []
        self.status_calls = 0

    async def lifecycle_status(self) -> dict[str, Any]:
        self.status_calls += 1
        return {"runs": list(self.runs)}

    async def session_heartbeat(self, token: str) -> dict[str, Any]:
        self.beats.append(token)
        return {"ok": True}

    async def session_acquire_wait(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("file_matches must not acquire")

    async def call_bridge(
        self, cmd: str, args: dict, peer: str, timeout_s: float
    ) -> dict:
        raise AssertionError(f"file_matches must not call the bridge (got {cmd})")


class FileMatchesLooksBetweenRenewalsTest(_ServerLoopCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.run = _file_run(self.root)
        self.runtime = _FileRuntime(self.run)
        self.file = Path(self.run["profiles_by_role"]["server"]) / "mission.log"
        self.clock = _ScheduledClock()

        def _folder(policy: Any, role: str, _roots: Any, run: Any = None) -> str:
            side = "_client" if role in {"client", "offline"} else "_server"
            return str(Path(policy.dev_root) / side / "profiles")

        for patcher in (
            patch.object(
                dayz_test_tool,
                "_close_project_policy",
                return_value=SimpleNamespace(dev_root=str(self.root)),
            ),
            patch.object(
                dayz_test_tool,
                "_start_role_roots",
                return_value={"server": "_server", "client": "_client"},
            ),
            patch.object(dayz_test_tool, "_close_role_folder", side_effect=_folder),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def wait(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("timeout_s", TIMEOUT_S)
        kwargs.setdefault("poll_interval_s", POLL_S)
        kwargs.setdefault("lookback_lines", 0)
        with _installed(self.clock):
            return await server.execute_wait_for(
                self.runtime,
                "file_matches",
                pattern=FILE_PATTERN,
                profile_file="mission.log",
                **kwargs,
            )

    def _write(self, text: str) -> None:
        with self.file.open("a", encoding="utf-8") as handle:
            handle.write(text)

    def _start_over(self) -> None:
        """A new run and clock for the next case of the same test."""
        self.file.unlink(missing_ok=True)
        self.runtime = _FileRuntime(self.run)
        self.clock = _ScheduledClock()

    async def test_a_line_written_0_2_s_in_is_found_before_the_next_renewal(
        self,
    ) -> None:
        for arrival in (BEFORE_FIRST_LOOK_S, ARRIVAL_S):
            with self.subTest(arrival=arrival):
                self._start_over()
                self.file.write_text("idle\n", encoding="utf-8")
                self.clock.at(arrival, lambda: self._write(f"ready {FILE_PATTERN}\n"))
                result = await self.wait()

                self.assertTrue(result["satisfied"])
                self.assertIn(FILE_PATTERN, result["observed"])
                self.assertGreaterEqual(result["elapsed_s"], arrival - FLOAT_SLACK)
                self.assertLessEqual(
                    result["elapsed_s"],
                    EARLY_S,
                    f"a line written at {arrival} s was found at "
                    f"{result['elapsed_s']} s with poll_interval_s={POLL_S}; the "
                    f"wait slept {self.clock.sleeps}",
                )
                # Only the first regular check renewed the lease.
                self.assertEqual(len(self.runtime.beats), 1)

    async def test_a_file_that_appears_0_2_s_in_is_found_early(self) -> None:
        for arrival in (BEFORE_FIRST_LOOK_S, ARRIVAL_S):
            with self.subTest(arrival=arrival):
                self._start_over()
                self.clock.at(
                    arrival,
                    lambda: self.file.write_text(
                        f"late {FILE_PATTERN}\n", encoding="utf-8"
                    ),
                )
                result = await self.wait(lookback_lines=50)

                self.assertTrue(result["satisfied"])
                self.assertGreaterEqual(result["elapsed_s"], arrival - FLOAT_SLACK)
                self.assertLessEqual(
                    result["elapsed_s"],
                    EARLY_S,
                    f"a file created at {arrival} s was found at "
                    f"{result['elapsed_s']} s",
                )
                self.assertEqual(len(self.runtime.beats), 1)

    async def test_a_file_that_never_changes_renews_once_per_poll_interval(
        self,
    ) -> None:
        for exists in (True, False):
            with self.subTest(exists=exists):
                self._start_over()
                if exists:
                    self.file.write_text("idle\n", encoding="utf-8")
                result = await self.wait(on_timeout="return")

                self.assertFalse(result["satisfied"])
                self.assertAlmostEqual(
                    result["elapsed_s"], TIMEOUT_S, delta=FLOAT_SLACK
                )
                self.assertEqual(result["probes"], REGULAR_CHECKS)
                self.assertEqual(len(self.runtime.beats), REGULAR_CHECKS)
                self.assertEqual(self.runtime.status_calls, FILE_STATUS_CALLS)
                self.assertLessEqual(len(self.clock.sleeps), QUIET_SLEEPS)

    async def test_a_file_that_grows_without_the_pattern_renews_no_more_than_before(
        self,
    ) -> None:
        self.file.write_text("idle\n", encoding="utf-8")
        self.clock.every(
            0.3, 0.4, LAST_WRITE_S, lambda index: self._write(f"tick {index}\n")
        )
        with self.assertRaises(server.ToolError) as caught:
            await self.wait()
        payload = _payload(str(caught.exception))

        self.assertEqual(payload["condition"], "file_matches")
        self.assertIs(payload["satisfied"], False)
        self.assertIs(payload["timed_out"], True)
        self.assertAlmostEqual(payload["elapsed_s"], TIMEOUT_S, delta=FLOAT_SLACK)
        self.assertEqual(payload["role"], "server")
        self.assertEqual(payload["profile_file"], "mission.log")
        self.assertIn("cursor", payload)
        self.assertIn("scanned", payload)
        # Renewals stay one per regular check whatever the file does.
        self.assertEqual(len(self.runtime.beats), REGULAR_CHECKS)
        # Each write brought a check forward, and those early checks count.
        self.assertGreater(payload["probes"], REGULAR_CHECKS)
        # Early checks do not ask the daemon for the runs.
        self.assertEqual(self.runtime.status_calls, FILE_STATUS_CALLS)

    async def test_the_renewals_keep_their_cadence_whatever_the_file_does(
        self,
    ) -> None:
        self.file.write_text("idle\n", encoding="utf-8")
        self.clock.every(
            0.3, 0.4, LAST_WRITE_S, lambda index: self._write(f"tick {index}\n")
        )
        beat = self.runtime.session_heartbeat
        renewed_at: list[float] = []

        async def timed(token: str) -> dict[str, Any]:
            renewed_at.append(self.clock.now)
            return await beat(token)

        self.runtime.session_heartbeat = timed
        await self.wait(on_timeout="return")

        expected = [POLL_S * index for index in range(REGULAR_CHECKS)]
        self.assertEqual(len(renewed_at), len(expected), f"renewed at {renewed_at}")
        for got, want in zip(renewed_at, expected):
            self.assertAlmostEqual(got, want, delta=FLOAT_SLACK)

    async def test_a_file_rewritten_shorter_is_read_early_too(self) -> None:
        self.file.write_text("a long idle line, longer than the next text\n", encoding="utf-8")
        self.clock.at(
            ARRIVAL_S,
            lambda: self.file.write_text(f"{FILE_PATTERN}\n", encoding="utf-8"),
        )
        result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertLessEqual(result["elapsed_s"], EARLY_S)

    async def test_a_file_that_cannot_be_read_gets_one_early_check_per_change(
        self,
    ) -> None:
        self.file.write_text("idle\n", encoding="utf-8")
        self.clock.at(0.3, lambda: self._write("tick\n"))
        unreadable = {"state": "unreadable", "path": str(self.file)}
        with patch.object(server, "_read_contained_handle", return_value=unreadable):
            result = await self.wait(on_timeout="return")

        self.assertFalse(result["satisfied"])
        self.assertEqual(result["probes"], REGULAR_CHECKS + 1)
        self.assertEqual(len(self.runtime.beats), REGULAR_CHECKS)

    async def test_a_rewrite_that_ends_at_the_old_size_is_seen_after_a_failed_read(
        self,
    ) -> None:
        # A writer that holds the file while it rewrites it: the read in the
        # middle fails, and the final text is as long as the one read first.
        # A look that compared with that first size would not see the change.
        self.file.write_text(f"{'idle':<20}\n", encoding="utf-8")
        read = server._read_contained_handle

        def read_unless_held(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if 0.25 <= self.clock.now < 0.55:
                return {"state": "unreadable", "path": str(self.file)}
            return read(*args, **kwargs)

        self.clock.at(0.25, lambda: self._write("half of the new text"))
        self.clock.at(
            0.55,
            lambda: self.file.write_text(f"{FILE_PATTERN:<20}\n", encoding="utf-8"),
        )
        with patch.object(server, "_read_contained_handle", read_unless_held):
            result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertLessEqual(result["elapsed_s"], 0.55 + LATE_SLACK_S)

    async def test_an_early_match_without_the_lease_or_the_run_is_refused(
        self,
    ) -> None:
        # An early check reads the file without renewing the lease or reading
        # the runs first, so its match has to ask for both.
        def lose_the_lease() -> None:
            self.runtime._control.active_lease_id = "another-lease"

        def lose_the_run() -> None:
            self.runtime.runs = []

        for lose, error in (
            (lose_the_lease, "lease_expired"),
            (lose_the_run, "no_active_run"),
        ):
            with self.subTest(error=error):
                self._start_over()
                self.file.write_text("idle\n", encoding="utf-8")
                self.clock.at(0.15, lose)
                self.clock.at(
                    ARRIVAL_S, lambda: self._write(f"ready {FILE_PATTERN}\n")
                )
                with self.assertRaises(server.ToolError) as caught:
                    await self.wait()

                self.assertIn(error, str(caught.exception))
                # The early check refused it, not the next regular one.
                self.assertLess(self.clock.now, POLL_S)

    async def test_a_size_the_reads_disagree_with_brings_one_check_forward(
        self,
    ) -> None:
        # The size by name can lag behind the size of the open handle (cached
        # metadata). Every size a look sees brings at most one check forward;
        # otherwise this wait would check on every look.
        self.file.write_text("idle\n", encoding="utf-8")
        read = server._read_contained_handle

        def read_one_byte_more(*args: Any, **kwargs: Any) -> dict[str, Any]:
            answer = read(*args, **kwargs)
            marker = answer.get("marker")
            if marker is not None:
                answer["marker"] = dataclasses.replace(marker, size=marker.size + 1)
            return answer

        with patch.object(server, "_read_contained_handle", read_one_byte_more):
            result = await self.wait(on_timeout="return")

        self.assertFalse(result["satisfied"])
        self.assertEqual(result["probes"], REGULAR_CHECKS + 1)

    async def test_a_look_that_fails_leaves_the_regular_checks(self) -> None:
        self.file.write_text("idle\n", encoding="utf-8")
        walk = server._walk_profile_parent
        failed: list[float] = []

        def walk_or_fail(root_final: Path, parts: tuple[str, ...]) -> Path | None:
            # Between the first two regular checks only a look walks the path.
            if 0.0 < self.clock.now < POLL_S:
                failed.append(self.clock.now)
                raise server.ToolError("bad_args: profile_file escapes the profile")
            return walk(root_final, parts)

        self.clock.at(POLL_S + 0.3, lambda: self._write(f"ready {FILE_PATTERN}\n"))
        with patch.object(server, "_walk_profile_parent", walk_or_fail):
            result = await self.wait()

        self.assertTrue(result["satisfied"])
        self.assertEqual(len(failed), 1, "a look that failed was tried again")
        self.assertAlmostEqual(result["elapsed_s"], 2 * POLL_S, delta=FLOAT_SLACK)
        self.assertEqual(len(self.runtime.beats), 3)

    async def test_a_file_deleted_while_a_look_sizes_it_is_a_missing_file(
        self,
    ) -> None:
        # Deleted after the look found it and before the look read its size:
        # a missing file, not a failed look. The file that comes back at
        # 0.5 s is still found early.
        self.file.write_text("idle\n", encoding="utf-8")
        walk = server._walk_profile_parent
        deleted: list[float] = []

        def walk_then_delete(root_final: Path, parts: tuple[str, ...]) -> Path | None:
            found = walk(root_final, parts)
            if not deleted and 0.0 < self.clock.now < POLL_S:
                self.file.unlink()
                deleted.append(self.clock.now)
            return found

        self.clock.at(
            0.5,
            lambda: self.file.write_text(f"back {FILE_PATTERN}\n", encoding="utf-8"),
        )
        with patch.object(server, "_walk_profile_parent", walk_then_delete):
            result = await self.wait(lookback_lines=50)

        self.assertEqual(len(deleted), 1)
        self.assertTrue(result["satisfied"])
        self.assertLessEqual(
            result["elapsed_s"],
            0.5 + LATE_SLACK_S,
            f"the file that came back at 0.5 s was found at {result['elapsed_s']} s",
        )

    @slow_test
    async def test_a_look_that_hangs_ends_with_the_call(self) -> None:
        self.file.write_text("idle\n", encoding="utf-8")
        for timeout_s in HUNG_TIMEOUTS_S:
            looked, result = await self._wait_with_a_hung_look(timeout_s)
            if looked:
                break

        self.assertTrue(looked)
        self.assertFalse(result["satisfied"])
        self.assertLess(result["elapsed_s"], ENDS_WITHIN_S)
        # The thread is still in the look: the answer says so, as for a read.
        self.assertIs(result["scanned"].get("reader_alive_at_return"), True)

    async def _wait_with_a_hung_look(
        self, timeout_s: float
    ) -> tuple[bool, dict[str, Any]]:
        """Whether a look started, and the answer of the wait it was part of.

        Real clock: the look blocks in its thread past the deadline. The next
        regular check is due after it, so what blocks can only be a look.
        """
        read = server._read_contained_handle
        walk = server._walk_profile_parent
        first_read_done = threading.Event()
        in_a_look = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def read_once(*args: Any, **kwargs: Any) -> dict[str, Any]:
            answer = read(*args, **kwargs)
            first_read_done.set()
            return answer

        def walk_or_block(root_final: Path, parts: tuple[str, ...]) -> Path | None:
            if first_read_done.is_set():
                in_a_look.set()
                release.wait(HANG_S)
            return walk(root_final, parts)

        with (
            patch.object(server, "_read_contained_handle", read_once),
            patch.object(server, "_walk_profile_parent", walk_or_block),
        ):
            result = await server.execute_wait_for(
                self.runtime,
                "file_matches",
                pattern=FILE_PATTERN,
                profile_file="mission.log",
                timeout_s=timeout_s,
                poll_interval_s=2 * timeout_s,
                lookback_lines=0,
                on_timeout="return",
            )
        return in_a_look.is_set(), result

    @slow_test
    async def test_cancelling_the_call_during_a_look_ends_it(self) -> None:
        # Real clock: the look has to be in flight when the cancel comes. The
        # next regular check is due after the deadline, so it is a look.
        self.file.write_text("idle\n", encoding="utf-8")
        read = server._read_contained_handle
        walk = server._walk_profile_parent
        first_read_done = threading.Event()
        in_a_look = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def read_once(*args: Any, **kwargs: Any) -> dict[str, Any]:
            answer = read(*args, **kwargs)
            first_read_done.set()
            return answer

        def walk_or_block(root_final: Path, parts: tuple[str, ...]) -> Path | None:
            if first_read_done.is_set() and not in_a_look.is_set():
                in_a_look.set()
                release.wait(HANG_S)
            return walk(root_final, parts)

        with (
            patch.object(server, "_read_contained_handle", read_once),
            patch.object(server, "_walk_profile_parent", walk_or_block),
        ):
            waiting = asyncio.create_task(
                server.execute_wait_for(
                    self.runtime,
                    "file_matches",
                    pattern=FILE_PATTERN,
                    profile_file="mission.log",
                    timeout_s=HANG_S,
                    poll_interval_s=2 * HANG_S,
                    lookback_lines=0,
                )
            )
            self.assertTrue(await asyncio.to_thread(in_a_look.wait, ENDS_WITHIN_S))
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, ENDS_WITHIN_S)
        self.assertEqual(len(self.runtime.beats), 1)


class _PlayerRuntime:
    """Answers ``query_all_players``: no player before ``joins_at`` fake seconds."""

    def __init__(self, clock: _ScheduledClock, joins_at: float | None) -> None:
        self.tool_lock = asyncio.Lock()
        self.lifecycle_status = None
        self.bridge_calls = 0
        self._clock = clock
        self._joins_at = joins_at

    async def call_bridge(
        self, cmd: str, args: dict, peer: str, timeout_s: float
    ) -> dict:
        self.bridge_calls += 1
        if cmd != "query_all_players":
            raise AssertionError(f"players_at_least must not call {cmd}")
        joined = self._joins_at is not None and self._clock.now >= self._joins_at
        return {"ok": 1, "players": [{}] if joined else []}


class _EntityRuntime:
    """Answers ``telemetry_read`` with a crate whose cargo never reaches 1."""

    def __init__(self) -> None:
        self.tool_lock = asyncio.Lock()
        self.bridge_calls = 0

    async def call_bridge(
        self, cmd: str, args: dict, peer: str, timeout_s: float
    ) -> dict:
        self.bridge_calls += 1
        if cmd != "telemetry_read":
            raise AssertionError(f"entity_state must not call {cmd}")
        return {"ok": 1, "telemetry": {"found": 1, "cargo_count": 0}}


class GameProbesKeepTheirCadenceTest(
    PinnedClosePolicy, _ServerLoopCase
):
    async def test_players_at_least_probes_once_per_poll_interval(self) -> None:
        clock = _ScheduledClock()
        runtime = _PlayerRuntime(clock, joins_at=None)
        with _installed(clock):
            result = await server.execute_wait_for(
                runtime,
                "players_at_least",
                value=1,
                timeout_s=TIMEOUT_S,
                poll_interval_s=POLL_S,
                on_timeout="return",
            )

        self.assertFalse(result["satisfied"])
        self.assertEqual(result["probes"], REGULAR_CHECKS)
        self.assertEqual(runtime.bridge_calls, REGULAR_CHECKS)
        self.assertEqual(clock.sleeps, [POLL_S] * REGULAR_CHECKS)

    async def test_a_player_who_joins_0_2_s_in_is_seen_at_the_next_probe(
        self,
    ) -> None:
        clock = _ScheduledClock()
        runtime = _PlayerRuntime(clock, joins_at=ARRIVAL_S)
        with _installed(clock):
            result = await server.execute_wait_for(
                runtime,
                "players_at_least",
                value=1,
                timeout_s=TIMEOUT_S,
                poll_interval_s=POLL_S,
            )

        self.assertTrue(result["satisfied"])
        self.assertAlmostEqual(result["elapsed_s"], POLL_S, delta=FLOAT_SLACK)
        self.assertEqual(runtime.bridge_calls, 2)

    async def test_entity_state_probes_once_per_poll_interval(self) -> None:
        clock = _ScheduledClock()
        runtime = _EntityRuntime()
        entity = {
            "type": "WoodenCrate",
            "pos": [7500.0, 10.0, 7500.0],
            "radius": 3.0,
            "field": "cargo_count",
            "equals": 1,
        }
        with _installed(clock):
            result = await server.execute_wait_for(
                runtime,
                "entity_state",
                entity=entity,
                timeout_s=TIMEOUT_S,
                poll_interval_s=POLL_S,
                on_timeout="return",
            )

        self.assertFalse(result["satisfied"])
        self.assertEqual(result["probes"], REGULAR_CHECKS)
        self.assertEqual(runtime.bridge_calls, REGULAR_CHECKS)
        self.assertEqual(clock.sleeps, [POLL_S] * REGULAR_CHECKS)


if __name__ == "__main__":
    unittest.main()
