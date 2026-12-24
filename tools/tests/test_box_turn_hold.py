"""``box_turn`` while its command runs: what happens to the queue does not end the command."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from typing import Callable
from unittest.mock import patch

_TOOLS = Path(__file__).resolve().parents[1]
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from dayz_mcp import box_turn, shared_box_queue as queue
from tests.box_turn_helpers import QUEUE, Wait
from tests._tiers import slow_test

RAN = (7, {"box_turn": "ran", "exit": 7})


class Command:
    """The started command in simulated seconds. It ends by itself with ``code`` if ``box_turn`` does not stop it."""

    pid = 987654321

    def __init__(self, wait: Wait, runs_for: float, code: int) -> None:
        self._clock = wait.clock
        self._code = code
        self.ends = wait.clock.elapsed + runs_for
        self.returncode: int | None = None
        self.stopped = False

    def poll(self) -> int | None:
        if self.returncode is None and self._clock.elapsed >= self.ends:
            self.returncode = self._code
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.poll() is None:
            left = self.ends - self._clock.elapsed
            self._clock.sleep(left if timeout is None else min(timeout, left))
            if self.poll() is None:
                raise subprocess.TimeoutExpired(["command"], timeout)
        return self.returncode

    def send_signal(self, _signal: int) -> None:
        if self.poll() is None:
            # It shares the stderr of box_turn until it is stopped.
            print('"the command is stopped"', file=sys.stderr)
            self.stopped = True
            self.returncode = 1

    def terminate(self) -> None:
        self.send_signal(15)

    kill = terminate


class Hold(Wait):
    """One ``box_turn run`` over a free box: its command starts at once and is simulated."""

    def __init__(self, runs_for: float = 15.0, code: int = 7) -> None:
        super().__init__()
        self.runs_for = runs_for
        self.code = code
        self.command: Command | None = None
        self.owners: list[int] = []
        self._real_snapshot = queue.default_snapshot

    def __enter__(self) -> "Hold":
        super().__enter__()
        self._stack.enter_context(patch.object(box_turn.Turn, "_popen", lambda _turn: self._start()))
        self._stack.enter_context(patch.object(queue, "default_snapshot", self._snapshot))
        return self

    def _start(self) -> Command:
        self.command = Command(self, self.runs_for, self.code)
        return self.command

    def _snapshot(self, pid: int) -> dict:
        if pid != Command.pid:
            return self._real_snapshot(pid)
        if self.command is None or self.command.poll() is not None:
            return {"pid": pid, "identity_complete": False, "error": "process_not_found"}
        return {"pid": pid, "identity_complete": True, "creation_time_utc": "2026-01-01T00:00:00.000000Z"}

    def running(self, start: float, end: float | None = None) -> Callable[[], bool]:
        return lambda: self.command is not None and self.between(start, end)

    def note_owner(self) -> None:
        self.owners.extend(entry["owner_pid"] for entry in self.entries())

    def run(self) -> tuple[int, dict]:
        return self.main(["simulated"])


class TheQueueFails(unittest.TestCase):
    @slow_test
    def test_the_command_ends_by_itself_and_its_code_is_the_answer(self) -> None:
        for what, (_read, fail) in QUEUE.items():
            for start in (0.0, 3.0):
                with self.subTest(what, from_second=start), Hold() as hold:
                    fail(hold, hold.running(start))
                    self.assertEqual(hold.run(), RAN)
                    self.assertFalse(hold.command.stopped)

    @slow_test
    def test_the_claim_is_refreshed_again_and_belongs_to_the_command(self) -> None:
        # A claim of a wrapper that is killed would leave a free box under a command that is still alive.
        for what, (_read, fail) in QUEUE.items():
            with self.subTest(what), Hold() as hold:
                refreshed: list[float] = []
                fail(hold, hold.running(0.0, 5.0))
                failing = hold.faults.get("write done", lambda: None)

                def written() -> object:
                    outcome = failing()
                    if outcome is None and hold.command is not None:
                        refreshed.append(hold.clock.elapsed)
                    return outcome

                hold.faults["write done"] = written
                hold.plan(10.0, hold.note_owner)
                self.assertEqual(hold.run(), RAN)
                self.assertTrue(any(5.0 <= at <= 7.0 for at in refreshed), refreshed)
                self.assertEqual(hold.owners, [Command.pid])


class TheCommandEnds(unittest.TestCase):
    def test_during_a_refresh_and_its_code_is_the_answer(self) -> None:
        # The queue drops the entry of a process that is gone, and the next one can take the turn at once.
        for next_one in (False, True):
            with self.subTest(next_one=next_one), Hold(runs_for=60.0) as hold:
                ended: list[float] = []

                def the_command_ends(hold: Hold = hold, ended: list = ended, next_one: bool = next_one) -> None:
                    if hold.running(3.0)() and not ended:
                        ended.append(hold.clock.elapsed)
                        hold.command.ends = hold.clock.elapsed
                        if next_one:
                            hold.other_claims()

                hold.faults["lock"] = the_command_ends
                self.assertEqual(hold.run(), RAN)
                self.assertLess(hold.clock.elapsed, 5.0)
                self.assertEqual([entry["holder"] for entry in hold.entries()], ["other"] if next_one else [])

    def test_with_the_code_of_a_lost_turn_and_it_is_still_the_answer(self) -> None:
        with Hold(runs_for=2.0, code=70) as hold:
            self.assertEqual(hold.run(), (70, {"box_turn": "ran", "exit": 70}))


class TheQueueDropsTheClaim(unittest.TestCase):
    def test_the_turn_is_taken_again_when_nobody_has_it(self) -> None:
        # A reset of the queue, or 10 minutes without a refresh.
        with Hold() as hold:
            hold.plan(3.0, hold.drops_me)
            # One refresh later, and for good.
            hold.plan(3.4, hold.note_owner)
            hold.plan(8.0, hold.note_owner)
            self.assertEqual(hold.run(), RAN)
            self.assertFalse(hold.command.stopped)
            self.assertEqual({place.state for place in hold.places}, {"claimed"})
            self.assertEqual(hold.owners, [Command.pid, Command.pid])
            self.assertEqual(hold.entries(), [])

    @slow_test
    def test_it_is_one_turn_also_when_the_queue_fails_while_it_is_taken_again(self) -> None:
        for what, (_read, fail) in QUEUE.items():
            with self.subTest(what), Hold() as hold:
                hold.plan(3.0, hold.drops_me)
                fail(hold, hold.running(3.0, 6.0))
                hold.plan(10.0, hold.note_owner)
                self.assertEqual(hold.run(), RAN)
                self.assertFalse(hold.command.stopped)
                self.assertEqual(hold.owners, [Command.pid])

    def test_a_look_that_fails_does_not_make_a_second_entry(self) -> None:
        # The new claim reaches the disk but its answer is lost, and then the queue cannot be read once.
        with Hold() as hold:
            lost: list[str] = []

            def write_done() -> object:
                if lost or not hold.running(3.0)():
                    return None
                lost.append("answer")
                return RuntimeError("atomic_replace_identity_mismatch")

            def read() -> object:
                if lost != ["answer"]:
                    return None
                lost.append("look")
                return "unreadable"

            hold.plan(3.0, hold.drops_me)
            hold.faults.update({"write done": write_done, "read": read})
            hold.plan(10.0, hold.note_owner)
            self.assertEqual(hold.run(), RAN)
            self.assertEqual(lost, ["answer", "look"])
            self.assertFalse(hold.command.stopped)
            self.assertEqual(hold.owners, [Command.pid])

    def test_the_command_goes_on_while_the_next_one_only_waits(self) -> None:
        # A process that waits looks more often than one that has the turn, so after a reset it is the first one.
        with Hold() as hold:
            hold.plan(3.0, hold.drops_me)
            hold.plan(3.0, hold.other_waits)
            self.assertEqual(hold.run(), RAN)
            self.assertFalse(hold.command.stopped)
            self.assertEqual((hold.places[-1].position, hold.places[-1].state), (2, "waiting"))
            self.assertEqual([entry["holder"] for entry in hold.entries()], ["other"])

    def test_the_turn_is_taken_again_when_the_next_one_leaves(self) -> None:
        with Hold() as hold:
            hold.plan(3.0, hold.drops_me)
            hold.plan(3.0, hold.other_waits)
            hold.plan(6.0, hold.other_leaves)
            hold.plan(10.0, hold.note_owner)
            self.assertEqual(hold.run(), RAN)
            self.assertEqual(hold.owners, [Command.pid])
            self.assertEqual(hold.places[-1].state, "claimed")
            self.assertEqual(hold.entries(), [])

    def test_the_command_is_stopped_when_another_one_has_the_turn(self) -> None:
        for claims_at in (3.0, 6.0):
            with self.subTest(claims_at=claims_at), Hold() as hold:
                hold.plan(3.0, hold.drops_me)
                hold.plan(3.0, hold.other_waits)
                hold.plan(claims_at, hold.other_claims)
                self.assertEqual(hold.run(), (70, {"box_turn": "claim_lost", "exit": 70}))
                self.assertTrue(hold.command.stopped)
                self.assertGreaterEqual(hold.clock.elapsed, claims_at)
                self.assertLess(hold.clock.elapsed, claims_at + 2.0)
                self.assertEqual([entry["holder"] for entry in hold.entries()], ["other"])

    def test_a_lost_turn_leaves_nothing_in_the_queue(self) -> None:
        # Its new place reached the disk but the answer was lost, and then the next one claimed.
        with Hold() as hold:
            hold.plan(3.0, hold.drops_me)
            hold.plan(3.0, hold.other_waits)
            QUEUE["the queue is written and the write still fails"][1](hold, hold.running(3.0, 3.4))
            hold.plan(3.4, hold.other_claims)
            self.assertEqual(hold.run(), (70, {"box_turn": "claim_lost", "exit": 70}))
            self.assertEqual([entry["holder"] for entry in hold.entries()], ["other"])


class ARealCommand(unittest.TestCase):
    @slow_test
    def test_it_does_its_cleanup_while_the_queue_cannot_be_written(self) -> None:
        code = "import pathlib, sys, time\ntime.sleep(2)\npathlib.Path(sys.argv[1]).write_text('clean')\nsys.exit(7)\n"
        with Wait() as wait:
            started: list[subprocess.Popen] = []
            real_popen = box_turn.Turn._popen

            def popen(turn: box_turn.Turn) -> subprocess.Popen:
                started.append(real_popen(turn))
                return started[0]

            self.enterContext(patch.object(box_turn.Turn, "_popen", popen))
            wait.faults["write"] = lambda: PermissionError(13, "used by another process") if started else None
            cleanup = wait.root / "cleanup"
            self.assertEqual(wait.main([sys.executable, "-c", code, str(cleanup)]), RAN)
            self.assertEqual(cleanup.read_text(), "clean")


if __name__ == "__main__":
    unittest.main()
