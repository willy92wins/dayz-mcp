"""``box_turn`` while it waits: a read that fails once does not cost the place, and it never starts the command."""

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
from tests.box_turn_helpers import DAYZ_NAMES, DAYZ_UDP, FREE_NAMES, FREE_UDP, UNNAMED_UDP, Wait


def _refused() -> PermissionError:
    return PermissionError(13, "The process cannot access the file because it is being used by another process")


def _answer(value: object) -> object:
    if isinstance(value, BaseException):
        raise value
    return value


def _names(wait: Wait, broken: object, during: Callable[[], bool]) -> None:
    good = wait.names
    wait.names = lambda: _answer(broken) if during() else good()


def _udp(wait: Wait, broken: object, during: Callable[[], bool]) -> None:
    good = wait.udp
    wait.udp = lambda: _answer(broken) if during() else good()


def _queue(wait: Wait, kind: str, make: Callable[[], object], during: Callable[[], bool]) -> None:
    wait.faults[kind] = lambda: make() if during() else None


Fault = Callable[[Wait, Callable[[], bool]], None]

# What the last line calls each failure, and how to cause it while ``during()`` is true.
SCANS: dict[str, tuple[str, Fault]] = {
    "the process list is not known": (
        "dayz_processes",
        lambda wait, during: _names(wait, [{"known": False, "processes": []}], during),
    ),
    "one of the two process lists is not a list": (
        "dayz_processes",
        lambda wait, during: _names(wait, [*FREE_NAMES, {"known": True, "processes": None}], during),
    ),
    "the process list cannot be asked for": ("dayz_processes", lambda wait, during: _names(wait, _refused(), during)),
    "the UDP table is not known": (
        "udp_ports",
        lambda wait, during: _udp(wait, {"known": False, "holders": []}, during),
    ),
    "the UDP table is not a table": (
        "udp_ports",
        lambda wait, during: _udp(wait, {"known": True, "holders": [7]}, during),
    ),
    "the UDP table cannot be asked for": ("udp_ports", lambda wait, during: _udp(wait, _refused(), during)),
    "a UDP port of a process without a name": ("udp_holder", lambda wait, during: _udp(wait, UNNAMED_UDP, during)),
}
QUEUE: dict[str, tuple[str, Fault]] = {
    "the queue cannot be read": ("box_queue", lambda wait, during: _queue(wait, "read", lambda: "unreadable", during)),
    "the queue cannot be written": ("box_queue", lambda wait, during: _queue(wait, "write", _refused, during)),
    "the temporary file of the queue changed": (
        "box_queue",
        lambda wait, during: _queue(wait, "write", lambda: RuntimeError("atomic_temporary_changed"), during),
    ),
    "the queue is written and the write still fails": (
        "box_queue",
        lambda wait, during: _queue(
            wait, "write done", lambda: RuntimeError("atomic_replace_identity_mismatch"), during
        ),
    ),
    "the lock of the queue does not come": (
        "box_queue",
        lambda wait, during: _queue(wait, "lock", lambda: TimeoutError("box_queue_lock_timeout"), during),
    ),
}


def _dayz_until(wait: Wait, end: float) -> None:
    wait.names = lambda: DAYZ_NAMES if wait.between(0.0, end) else FREE_NAMES


def _touch_file(path: Path, code: int = 0) -> list[str]:
    return [sys.executable, "-c", f"import pathlib, sys; pathlib.Path({str(path)!r}).touch(); sys.exit({code})"]


class OneFailedRead(unittest.TestCase):
    def test_a_udp_port_without_a_name_keeps_the_place_and_the_command_starts(self) -> None:
        # The other holder leaves at 3 s. The unnamed port shows up once while it is there and once just after.
        with Wait() as wait:
            marker = wait.root / "started"
            wait.other_claims()
            wait.plan(3.0, wait.other_leaves)
            _udp(wait, UNNAMED_UDP, lambda: wait.between(1.0, 1.5) or wait.between(3.0, 3.5))
            code, line = wait.main(_touch_file(marker, 7))
            self.assertEqual((code, line), (7, {"box_turn": "ran", "exit": 7}))
            self.assertTrue(marker.exists())
            self.assertGreaterEqual(wait.clock.elapsed, 3.5)
            self.assertEqual(len({place.ticket for place in wait.places}), 1, wait.places)
            self.assertEqual({place.position for place in wait.places if place.at < 3.0}, {2})
            self.assertEqual({place.position for place in wait.places if place.at >= 3.0}, {1})
            self.assertEqual({place.state for place in wait.places if place.at < 3.5}, {"waiting"})
            self.assertEqual(wait.entries(), [])

    def test_any_read_may_fail_for_a_while(self) -> None:
        for what, (_read, fail) in {**SCANS, **QUEUE}.items():
            with self.subTest(what), Wait() as wait:
                _dayz_until(wait, 1.0)
                fail(wait, lambda wait=wait: wait.between(1.0, 8.0))
                turn = wait.turn()
                self.assertIsNone(turn.wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 8.0)
                self.assertLess(wait.clock.elapsed, 11.0)
                self.assertEqual({place.ticket for place in wait.places}, {turn.ticket})
                self.assertEqual({place.state for place in wait.places if place.at < 1.0}, {"waiting"})
                self.assertEqual([entry["state"] for entry in wait.entries()], ["claimed"])

    def test_the_queue_may_fail_before_the_first_place(self) -> None:
        for what, (_read, fail) in QUEUE.items():
            with self.subTest(what), Wait() as wait:
                fail(wait, lambda wait=wait: wait.between(0.0, 3.0))
                turn = wait.turn()
                self.assertIsNone(turn.wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 3.0)
                entries = wait.entries()
                self.assertEqual([(entry["ticket"], entry["state"]) for entry in entries], [(turn.ticket, "claimed")])


class NothingStartsOnAFailedRead(unittest.TestCase):
    def test_a_free_box_is_not_taken_until_every_read_is_good(self) -> None:
        for what, (_read, fail) in SCANS.items():
            with self.subTest(what), Wait() as wait:
                fail(wait, lambda wait=wait: wait.between(0.0, 5.0))
                self.assertIsNone(wait.turn().wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 5.0)
                self.assertEqual({place.state for place in wait.places if place.at < 5.0}, {"waiting"})

    def test_a_claim_that_is_already_written_does_not_start_either(self) -> None:
        # The write that claims can reach the disk and fail afterwards: the next look finds its own claim there.
        for what, (_read, fail) in SCANS.items():
            with self.subTest(what), Wait() as wait:
                turn = wait.turn()
                turn._remember(turn._touch(claim=True))
                self.assertEqual([entry["state"] for entry in wait.entries()], ["claimed"])
                fail(wait, lambda wait=wait: wait.between(0.0, 5.0))
                self.assertIsNone(turn.wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 5.0)
                self.assertEqual([entry["ticket"] for entry in wait.entries()], [turn.ticket])


class TwoThatArriveTogether(unittest.TestCase):
    def test_the_one_that_claims_first_starts_and_the_other_one_waits(self) -> None:
        with Wait() as wait:
            locks: list[float] = []

            def lock() -> None:
                # The queue is empty when this process looks, and the other one claims just before it does.
                locks.append(wait.clock.elapsed)
                if len(locks) == 2:
                    wait.other_claims()

            wait.faults["lock"] = lock
            wait.plan(3.0, wait.other_leaves)
            self.assertIsNone(wait.turn().wait_turn())
            self.assertGreaterEqual(wait.clock.elapsed, 3.0)


class ReadsThatKeepFailing(unittest.TestCase):
    def test_after_10_s_in_a_row_it_leaves_and_says_which_read(self) -> None:
        for what, (read, fail) in {**SCANS, **QUEUE}.items():
            with self.subTest(what), Wait() as wait:
                marker = wait.root / "started"
                _dayz_until(wait, 1.0)
                fail(wait, lambda wait=wait: wait.between(1.0, None))
                code, line = wait.main(_touch_file(marker))
                self.assertEqual((code, line), (70, {"box_turn": "unreadable", "exit": 70, "read": read}))
                self.assertGreaterEqual(wait.clock.elapsed, 10.0)
                self.assertLess(wait.clock.elapsed, 15.0)
                self.assertFalse(marker.exists())
                if read != "box_queue":
                    self.assertEqual(wait.entries(), [])

    def test_a_place_that_cannot_be_written_down_is_a_failed_read(self) -> None:
        def the_second_read_of_each_pass_fails(wait: Wait) -> None:
            reads: list[float] = []

            def read() -> object:
                # The first one is the look and the second one is for the place.
                reads.append(wait.clock.elapsed)
                return "unreadable" if len(reads) % 2 == 0 else None

            wait.faults["read"] = read

        def its_own_process_cannot_be_identified(_wait: Wait) -> None:
            unknown = {"identity_complete": False, "error": "access_denied"}
            self.enterContext(patch.object(queue, "default_snapshot", lambda pid: {"pid": pid, **unknown}))

        for fail in (the_second_read_of_each_pass_fails, its_own_process_cannot_be_identified):
            with self.subTest(fail.__name__), Wait() as wait:
                fail(wait)
                code, line = wait.main(["not-started"], wait_s=20.0)
                self.assertEqual((code, line), (70, {"box_turn": "unreadable", "exit": 70, "read": "box_queue"}))
                self.assertLess(wait.clock.elapsed, 15.0)

    def test_a_good_read_starts_the_count_again(self) -> None:
        # Two stretches of 6 s, with 1 s between them in which every read is good and a DayZ is seen.
        for what, (_read, fail) in {**SCANS, **QUEUE}.items():
            with self.subTest(what), Wait() as wait:
                seen = lambda wait=wait: wait.between(0.0, 1.0) or wait.between(7.0, 8.0)
                wait.names = lambda seen=seen: DAYZ_NAMES if seen() else FREE_NAMES
                wait.udp = lambda seen=seen: DAYZ_UDP if seen() else FREE_UDP
                fail(wait, lambda wait=wait: wait.between(1.0, 7.0) or wait.between(8.0, 14.0))
                turn = wait.turn()
                self.assertIsNone(turn.wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 14.0)
                self.assertEqual({place.ticket for place in wait.places}, {turn.ticket})

    def test_a_failed_scan_does_not_count_while_something_else_shows_who_has_the_box(self) -> None:
        def another_in_the_queue(wait: Wait) -> None:
            wait.other_claims()
            wait.plan(13.0, wait.other_leaves)

        def a_dayz_process(wait: Wait) -> None:
            _dayz_until(wait, 13.0)

        def a_dayz_port(wait: Wait) -> None:
            wait.udp = lambda: DAYZ_UDP if wait.between(0.0, 13.0) else FREE_UDP

        def the_reservation(wait: Wait) -> None:
            wait.reserved = lambda: {"holder": "m1"} if wait.between(0.0, 13.0) else None

        def a_reservation_that_cannot_be_asked_for(wait: Wait) -> None:
            wait.reserved = lambda: _answer(_refused() if wait.between(0.0, 13.0) else None)

        same_read = {a_dayz_process: {"dayz_processes"}, a_dayz_port: {"udp_ports", "udp_holder"}}
        takers = (
            another_in_the_queue,
            a_dayz_process,
            a_dayz_port,
            the_reservation,
            a_reservation_that_cannot_be_asked_for,
        )
        for taken_by in takers:
            for what, (read, fail) in SCANS.items():
                if read in same_read.get(taken_by, set()):
                    continue
                with self.subTest(what, taken_by=taken_by.__name__), Wait() as wait:
                    taken_by(wait)
                    fail(wait, lambda wait=wait: wait.between(1.0, 13.0))
                    turn = wait.turn()
                    self.assertIsNone(turn.wait_turn())
                    self.assertGreaterEqual(wait.clock.elapsed, 13.0)
                    self.assertEqual({place.ticket for place in wait.places}, {turn.ticket})

    def test_one_of_the_two_process_lists_is_enough_to_see_a_dayz(self) -> None:
        unknown, dayz = {"known": False, "processes": []}, DAYZ_NAMES[1]
        for lists in ([unknown, dayz], [dayz, unknown]):
            with self.subTest(lists=lists), Wait() as wait:
                wait.names = lambda lists=lists, wait=wait: lists if wait.between(0.0, 13.0) else FREE_NAMES
                self.assertIsNone(wait.turn().wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 13.0)

    def test_a_dayz_port_next_to_a_port_without_a_name_is_a_dayz(self) -> None:
        dayz, unnamed = DAYZ_UDP["holders"], UNNAMED_UDP["holders"]
        for holders in ([*dayz, *unnamed], [*unnamed, *dayz]):
            with self.subTest(holders=holders), Wait() as wait:
                both = {"known": True, "holders": holders}
                wait.udp = lambda both=both, wait=wait: both if wait.between(0.0, 13.0) else FREE_UDP
                self.assertIsNone(wait.turn().wait_turn())
                self.assertGreaterEqual(wait.clock.elapsed, 13.0)


class ADroppedPlace(unittest.TestCase):
    def test_it_joins_again_at_the_end_and_the_command_starts(self) -> None:
        with Wait() as wait:
            wait.other_claims()
            wait.plan(2.0, wait.drops_me)
            wait.plan(5.0, wait.other_leaves)
            code, line = wait.main([sys.executable, "-c", "import sys; sys.exit(7)"], wait_s=30.0)
            self.assertEqual((code, line), (7, {"box_turn": "ran", "exit": 7}))
            self.assertGreaterEqual(wait.clock.elapsed, 5.0)
            self.assertEqual(len({place.ticket for place in wait.places}), 2, wait.places)
            self.assertEqual({place.position for place in wait.places if place.at < 5.0}, {2})


class ItsOwnPlace(unittest.TestCase):
    """A write of the queue can reach the disk and fail, so a process may have to find its place there."""

    def test_the_claim_of_another_process_that_had_the_same_pid_is_not_its_own(self) -> None:
        # A ``box_turn`` that is killed leaves its claim on its command, and Windows can use its pid again.
        command = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(command.communicate)
        with Wait() as wait:
            killed = wait.turn()
            killed._remember(killed._touch(claim=True))
            killed._attach_child(command)
            self.assertEqual([entry["owner_pid"] for entry in wait.entries()], [command.pid])
            wait.plan(3.0, killed._leave)
            turn = wait.turn()
            self.assertIsNone(turn.wait_turn())
            self.assertGreaterEqual(wait.clock.elapsed, 3.0)
            self.assertEqual([entry["ticket"] for entry in wait.entries()], [turn.ticket])
            self.assertNotEqual(turn.ticket, killed.ticket)

    def test_the_place_of_a_dead_process_that_had_the_same_pid_is_not_its_own(self) -> None:
        # The queue keeps a place while nobody can say which process has its pid now.
        before = {"identity_complete": True, "creation_time_utc": "2020-01-01T00:00:00.000000Z"}
        unknown = {"identity_complete": False, "error": "identity_unavailable"}
        with Wait() as wait:
            with patch.object(queue, "default_snapshot", lambda pid: {"pid": pid, **before}):
                wait.turn()._touch(claim=False)
            with patch.object(queue, "default_snapshot", lambda pid: {"pid": pid, **unknown}):
                code, line = wait.main(["not-started"], wait_s=20.0)
            self.assertEqual((code, line), (70, {"box_turn": "unreadable", "exit": 70, "read": "box_queue"}))
            self.assertEqual([entry["state"] for entry in wait.entries()], ["waiting"])

    def test_a_first_place_whose_write_failed_is_kept_behind_another_one(self) -> None:
        _read, fail = QUEUE["the queue is written and the write still fails"]
        with Wait() as wait:
            wait.other_claims()
            wait.plan(3.0, wait.other_leaves)
            fail(wait, lambda: wait.between(0.0, 0.1))
            turn = wait.turn()
            self.assertIsNone(turn.wait_turn())
            self.assertEqual({place.position for place in wait.places if place.at < 3.0}, {2})
            self.assertEqual({place.ticket for place in wait.places}, {turn.ticket})

    def test_two_places_of_its_own_do_not_block_each_other(self) -> None:
        # It joined, the answer was lost, the next look failed and it joined again.
        with Wait() as wait:
            turn = wait.turn(wait_s=5.0)
            turn._touch(claim=False)
            turn._remember(turn._touch(claim=False))
            self.assertEqual(len(wait.entries()), 2)
            self.assertIsNone(turn.wait_turn())


class TheEndOfTheWait(unittest.TestCase):
    def test_the_line_names_the_read_that_was_failing(self) -> None:
        for what, (read, fail) in {**SCANS, **QUEUE}.items():
            with self.subTest(what), Wait() as wait:
                _dayz_until(wait, 1.0)
                fail(wait, lambda wait=wait: wait.between(1.0, None))
                code, line = wait.main(["not-started"], wait_s=5.0)
                self.assertEqual((code, line), (75, {"box_turn": "wait_expired", "exit": 75, "read": read}))
                self.assertGreaterEqual(wait.clock.elapsed, 5.0)
                if read != "box_queue":
                    self.assertEqual(wait.entries(), [])

    def test_a_read_that_is_good_again_is_not_named(self) -> None:
        for what, (_read, fail) in {**SCANS, **QUEUE}.items():
            with self.subTest(what), Wait() as wait:
                seen = lambda wait=wait: wait.between(0.0, 1.0) or wait.between(3.0, None)
                wait.names = lambda seen=seen: DAYZ_NAMES if seen() else FREE_NAMES
                wait.udp = lambda seen=seen: DAYZ_UDP if seen() else FREE_UDP
                fail(wait, lambda wait=wait: wait.between(1.0, 3.0))
                code, line = wait.main(["not-started"], wait_s=5.0)
                self.assertEqual((code, line), (75, {"box_turn": "wait_expired", "exit": 75}))

    def test_a_claim_that_comes_after_the_end_does_not_start(self) -> None:
        with Wait() as wait:

            def slow_scan() -> list[dict]:
                wait.clock.elapsed += 2.0
                return FREE_NAMES

            wait.names = slow_scan
            code, line = wait.main(["not-started"], wait_s=1.0)
            self.assertEqual((code, line), (75, {"box_turn": "wait_expired", "exit": 75}))
            self.assertEqual(wait.entries(), [])

    def test_a_short_wait_without_one_good_read_is_unreadable(self) -> None:
        for what, (read, fail) in {**SCANS, **QUEUE}.items():
            with self.subTest(what), Wait() as wait:
                fail(wait, lambda: True)
                code, line = wait.main(["not-started"], wait_s=3.0)
                self.assertEqual((code, line), (70, {"box_turn": "unreadable", "exit": 70, "read": read}))
                self.assertGreaterEqual(wait.clock.elapsed, 3.0)


class TheStatus(unittest.TestCase):
    def test_a_dayz_that_only_a_udp_port_shows_occupies_the_box(self) -> None:
        with Wait() as wait:
            wait.udp = lambda: DAYZ_UDP
            status = box_turn.collect_status()
            self.assertEqual((status["occupied"], status["reason"]), (True, "dayz"))


if __name__ == "__main__":
    unittest.main()
