"""The audit log is appended to in place, one row at a time.

Before, every row read events.jsonl whole and wrote it back through a temporary
file: about 20 ms per row near the 5 MiB rotation size, and between 12 and
29 GB written in a working day for a few MB of rows. These tests pin what the
append has to keep and what it adds:

- a row costs its own bytes, whatever the size of the file;
- the bytes on disk, the rotation rule, the flush to disk and the refusal of a
  reparse point are the ones the rewriting writer had;
- a repeated write_once confirms a row only after flushing the file that holds
  it, whether that file is the log or one of its backups;
- a row is written whole or not at all, also when the write or the flush fails;
- a row that a dead writer left half-written is set aside before anything else,
  so it neither swallows the next row, nor reaches a backup, nor poisons
  write_once; its copy is on disk, in a file of its own, before it is cut, and
  that file's name keeps it out of "events.jsonl*";
- a row only goes to the file its name points at, and a log or a lock file
  that has a second name (a hard link) is refused like a reparse point, because
  an append in place would write into the other file;
- two writers on one file, in one process or in two, lose and corrupt nothing;
- the fault store, whose locking code the audit log now shares, keeps
  reporting its own error, and that code refuses a lock file with a second
  name for both;
- that code takes the lock before it writes the lock file's first byte, so the
  second of two processes on a new folder waits instead of failing.
"""

from __future__ import annotations

import builtins
import collections
import errno
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from unittest.mock import patch

from dayz_mcp import runtime_state
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    JsonlAuditWriter,
    RuntimePaths,
)
from tests._tiers import slow_test

FIXED_NOW = "2026-12-21T00:00:00Z"
LOCK_NAME = ".events.jsonl.lock"
# The copy of a half-written row. Like the lock file, its name starts with a
# dot: the tools that read "events.jsonl*" parse every line of what they find.
TORN_PREFIX = ".events.jsonl.torn."


def _writer(temp_dir: str, generation: str = "generation-a") -> JsonlAuditWriter:
    return JsonlAuditWriter(
        RuntimePaths.from_env({"LOCALAPPDATA": temp_dir}),
        generation,
        utc_now_fn=lambda: FIXED_NOW,
    )


def _event(n: int, **extra: object) -> dict[str, object]:
    return {
        "event": "session_heartbeat",
        "decision": "allowed",
        "reason": "request",
        "duration_s": 0.0,
        "n": n,
        **extra,
    }


def _row(event: dict[str, object], generation: str = "generation-a") -> bytes:
    """The bytes one audit row has on disk."""
    payload = dict(event)
    payload["timestamp_utc"] = FIXED_NOW
    payload["daemon_generation"] = generation
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    return text.encode("utf-8")


def _seed(writer: JsonlAuditWriter, rows: int) -> bytes:
    """Put complete rows in the audit file without going through the writer."""
    data = b"".join(
        _row(_event(-1 - index, filler="x" * 300), "generation-seed")
        for index in range(rows)
    )
    writer.current_path.parent.mkdir(parents=True, exist_ok=True)
    writer.current_path.write_bytes(data)
    return data


def _torn_sidecars(writer: JsonlAuditWriter) -> list[Path]:
    return sorted(writer.current_path.parent.glob(TORN_PREFIX + "*"))


def _folder(writer: JsonlAuditWriter) -> list[str]:
    return sorted(path.name for path in writer.current_path.parent.iterdir())


def _same_path(candidate: object, target: Path) -> bool:
    try:
        named = os.path.abspath(os.fspath(candidate))  # type: ignore[arg-type]
    except TypeError:
        return False
    return os.path.normcase(named) == os.path.normcase(os.path.abspath(target))


def _second_name(test: unittest.TestCase, source: Path, name: Path) -> None:
    """Make ``name`` a hard link to ``source``; skip where the volume has none."""
    try:
        os.link(source, name)
    except (OSError, NotImplementedError) as error:
        test.skipTest(f"no hard links on this volume: {type(error).__name__}")


def _hard_links_or_skip(test: unittest.TestCase, folder: Path) -> None:
    source = folder / "link-probe-source"
    source.write_bytes(b"probe")
    _second_name(test, source, folder / "link-probe-name")
    (folder / "link-probe-name").unlink()
    source.unlink()


@contextmanager
def _second_name_just_before_an_open(
    target: Path, source: Path, nth: int = 1
) -> Iterator[list[int]]:
    """Turn ``target`` into a hard link to ``source`` at its ``nth`` ``os.open``.

    What a swap between the look at the name and the open does: the name is a
    plain file with one name when it is checked, and the open lands on a file
    that has two. Yields a list that holds ``nth`` once the swap is made, and
    stays empty when the name is opened fewer times than that.
    """
    real_open = os.open
    opens = 0
    swaps: list[int] = []

    def swap_then_open(path: Any, flags: int, *rest: Any, **named: Any) -> int:
        nonlocal opens
        if _same_path(path, target):
            opens += 1
            if opens == nth:
                if os.path.lexists(target):
                    os.unlink(target)
                os.link(source, target)
                swaps.append(nth)
        return real_open(path, flags, *rest, **named)

    with patch.object(os, "open", swap_then_open):
        yield swaps


@contextmanager
def _byte_held_until_the_lock_is_asked_for(lock: Path) -> Iterator[list[int]]:
    """Hold byte 0 of ``lock`` through another descriptor until the code under
    test asks for the lock.

    What a second process sees when the first one is ahead of it: the lock
    file is there and its byte is taken. On Windows a write into a byte that
    another handle holds is refused, so whatever the code under test writes
    into the file before it asks for the lock fails. Yields the offsets the
    lock was asked for.
    """
    from dayz_mcp import byte_lock

    real_lock = byte_lock.lock
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    holder = os.open(lock, flags, 0o600)
    asked: list[int] = []
    held = False

    def let_go_then_lock(descriptor: int, offset: int = 0) -> None:
        nonlocal held
        asked.append(offset)
        if held:
            byte_lock.unlock(holder, 0)
            held = False
        real_lock(descriptor, offset)

    try:
        byte_lock.try_lock(holder, 0)
        held = True
        try:
            with patch("dayz_mcp.byte_lock.lock", side_effect=let_go_then_lock):
                yield asked
        finally:
            if held:
                byte_lock.unlock(holder, 0)
    finally:
        os.close(holder)


class _IoMeter:
    """Counts what one call moves through os.write and os.read, and every
    open() of the audit file: the append talks to it through descriptors."""

    def __init__(self, audit_path: Path) -> None:
        self.audit_path = audit_path
        self.written = 0
        self.read = 0
        self.opened: list[str] = []
        self._real_write = os.write
        self._real_read = os.read
        self._real_open = builtins.open

    def count_write(self, descriptor: int, data: bytes) -> int:
        count = self._real_write(descriptor, data)
        self.written += count
        return count

    def count_read(self, descriptor: int, length: int) -> bytes:
        data = self._real_read(descriptor, length)
        self.read += len(data)
        return data

    def watch_open(self, file: object, mode: str = "r", *args: object, **kwargs: object):
        if _same_path(file, self.audit_path):
            self.opened.append(mode)
        return self._real_open(file, mode, *args, **kwargs)  # type: ignore[arg-type]


class _ReparseStat:
    """An lstat result that also carries FILE_ATTRIBUTE_REPARSE_POINT."""

    def __init__(self, wrapped: os.stat_result) -> None:
        self._wrapped = wrapped
        self.st_file_attributes = getattr(wrapped, "st_file_attributes", 0) | 0x400

    def __getattr__(self, name: str) -> object:
        return getattr(self._wrapped, name)


def _lstat_marking_reparse(target: Path):
    real_lstat = Path.lstat

    def lstat(path: Path) -> object:
        value = real_lstat(path)
        if path == target:
            return _ReparseStat(value)
        return value

    return patch.object(Path, "lstat", autospec=True, side_effect=lstat)


class AuditAppendCostTest(unittest.TestCase):
    def _cost_of_one_row(self, seeded_rows: int) -> tuple[int, int, list[str]]:
        row = _row(_event(1))
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, seeded_rows)
            meter = _IoMeter(writer.current_path)

            with patch.object(os, "write", meter.count_write), patch.object(
                os, "read", meter.count_read
            ), patch.object(builtins, "open", meter.watch_open), patch.object(
                io, "open", meter.watch_open
            ):
                self.assertTrue(writer.write(_event(1)))

            self.assertEqual(writer.current_path.read_bytes(), seed + row)
        return meter.written, meter.read, meter.opened

    def test_a_row_costs_the_same_on_a_small_file_and_on_a_large_one(self) -> None:
        row = _row(_event(1))

        small = self._cost_of_one_row(600)
        large = self._cost_of_one_row(2400)

        self.assertEqual(small, large)
        written, _read, opened = large
        self.assertLess(written, 2 * len(row))
        self.assertEqual(opened, [])

    def test_a_row_is_appended_in_place(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 4)
            before = os.stat(writer.current_path)

            self.assertTrue(writer.write(_event(1)))

            after = os.stat(writer.current_path)
            self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
            self.assertEqual(writer.current_path.read_bytes(), seed + _row(_event(1)))

    def test_a_reader_holding_the_file_open_does_not_fail_the_row(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 4)

            with open(writer.current_path, "rb") as reader:
                reader.read(16)
                self.assertTrue(writer.write(_event(1)))

            self.assertEqual(writer.current_path.read_bytes(), seed + _row(_event(1)))

    def test_only_the_log_and_its_lock_are_left_in_the_folder(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)

            for n in range(3):
                self.assertTrue(writer.write(_event(n)))
            self.assertTrue(writer.write_once("fault-1:repaired", _event(3)))

            self.assertEqual(_folder(writer), [LOCK_NAME, "events.jsonl"])
            lock = writer.current_path.with_name(LOCK_NAME)
            self.assertLessEqual(lock.stat().st_size, 1)


class AuditAppendFormatTest(unittest.TestCase):
    def test_rows_keep_their_exact_bytes(self) -> None:
        events = [
            _event(1),
            _event(2, player="Peñalver", note="línea – ñ"),
            _event(3, nested={"position": [1.5, 2, 3], "ok": True, "none": None}),
        ]
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertFalse(writer.current_path.parent.exists())

            for event in events:
                self.assertTrue(writer.write(event))

            data = writer.current_path.read_bytes()
            self.assertEqual(data, b"".join(_row(event) for event in events))
            self.assertNotIn(b"\r", data)
            self.assertIn("Peñalver".encode("utf-8"), data)

    def test_an_empty_file_takes_the_row(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            writer.current_path.parent.mkdir(parents=True)
            writer.current_path.write_bytes(b"")

            self.assertTrue(writer.write(_event(1)))

            self.assertEqual(writer.current_path.read_bytes(), _row(_event(1)))
            self.assertEqual(_torn_sidecars(writer), [])

    def test_a_rejected_event_touches_nothing(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)

            with self.assertRaisesRegex(ValueError, "^invalid_audit_event$"):
                writer.write({"event": "session_heartbeat", "duration_s": 0.0})
            with self.assertRaisesRegex(ValueError, "^invalid_audit_event$"):
                writer.write_once(
                    "fault-1:repaired", {"event": "x", "reason": "request"}
                )
            with self.assertRaisesRegex(ValueError, "^invalid_audit_event_id$"):
                writer.write_once("", _event(1))

            self.assertFalse(writer.current_path.parent.exists())

    def test_rotation_is_decided_by_the_size_the_row_would_leave(self) -> None:
        row = _row(_event(1))
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 3)
            with patch.object(runtime_state, "AUDIT_MAX_BYTES", len(seed) + len(row)):
                writer.write(_event(1))
            self.assertEqual(writer.current_path.read_bytes(), seed + row)
            self.assertFalse(Path(f"{writer.current_path}.1").exists())

        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 3)
            with patch.object(
                runtime_state, "AUDIT_MAX_BYTES", len(seed) + len(row) - 1
            ):
                writer.write(_event(1))
            self.assertEqual(writer.current_path.read_bytes(), row)
            self.assertEqual(Path(f"{writer.current_path}.1").read_bytes(), seed)

    def test_one_writer_rotates_three_times_without_losing_a_row(self) -> None:
        rows = [_row(_event(n)) for n in range(101, 113)]
        self.assertEqual(len({len(row) for row in rows}), 1)
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            with patch.object(runtime_state, "AUDIT_MAX_BYTES", 3 * len(rows[0])):
                for n in range(101, 113):
                    self.assertTrue(writer.write(_event(n)))

            current = writer.current_path
            self.assertEqual(Path(f"{current}.3").read_bytes(), b"".join(rows[0:3]))
            self.assertEqual(Path(f"{current}.2").read_bytes(), b"".join(rows[3:6]))
            self.assertEqual(Path(f"{current}.1").read_bytes(), b"".join(rows[6:9]))
            self.assertEqual(current.read_bytes(), b"".join(rows[9:12]))
            self.assertFalse(Path(f"{current}.4").exists())

    def test_a_row_is_flushed_to_disk_before_write_returns(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            _seed(writer, 2)
            flushed: list[tuple[int, int, int]] = []
            real_fsync = os.fsync

            def record(descriptor: int) -> None:
                value = os.fstat(descriptor)
                flushed.append((value.st_dev, value.st_ino, value.st_size))
                real_fsync(descriptor)

            with patch.object(os, "fsync", record):
                self.assertTrue(writer.write(_event(1)))

            after = os.stat(writer.current_path)
            self.assertIn((after.st_dev, after.st_ino, after.st_size), flushed)


class AuditAppendSafetyTest(unittest.TestCase):
    def test_a_reparse_point_in_place_of_the_file_is_refused(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            writer.current_path.parent.mkdir(parents=True)
            outside = Path(temp_dir) / "outside.jsonl"
            outside.write_bytes(b"outside-evidence\n")
            try:
                os.symlink(outside, writer.current_path)
            except (OSError, NotImplementedError):
                # No privilege to link on this host: mark the real file as a
                # reparse point where the writer looks at it.
                writer.current_path.write_bytes(b"existing-evidence\n")
                with _lstat_marking_reparse(writer.current_path):
                    with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                        writer.write(_event(1))
                self.assertEqual(
                    writer.current_path.read_bytes(), b"existing-evidence\n"
                )
                return

            with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                writer.write(_event(1))
            self.assertEqual(outside.read_bytes(), b"outside-evidence\n")

    def test_a_reparse_point_in_place_of_the_folder_is_refused(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)

            with _lstat_marking_reparse(writer.current_path.parent):
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write(_event(1))

            self.assertEqual(writer.current_path.read_bytes(), seed)

    def test_a_reparse_point_in_place_of_the_lock_is_refused(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            lock = writer.current_path.with_name(LOCK_NAME)
            lock.write_bytes(b"\0")

            with _lstat_marking_reparse(lock):
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write(_event(1))
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write_once("fault-1:repaired", _event(2))

            self.assertEqual(writer.current_path.read_bytes(), seed)
            self.assertEqual(lock.read_bytes(), b"\0")

    def test_a_failed_flush_leaves_the_file_as_it_was(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write(_event(1)))
            before = writer.current_path.read_bytes()

            with patch.object(
                os, "fsync", side_effect=OSError("simulated fsync failure")
            ):
                with self.assertRaisesRegex(OSError, "simulated fsync failure"):
                    writer.write(_event(2))

            self.assertEqual(writer.current_path.read_bytes(), before)
            self.assertTrue(writer.write(_event(3)))
            self.assertEqual(
                writer.current_path.read_bytes(), before + _row(_event(3))
            )

    def test_a_write_that_stops_half_way_leaves_the_file_as_it_was(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write(_event(1)))
            before = writer.current_path.read_bytes()
            real_write = os.write
            calls = 0

            def half_then_fail(descriptor: int, data: bytes) -> int:
                nonlocal calls
                calls += 1
                if calls >= 2:
                    raise OSError("simulated disk full")
                return real_write(descriptor, bytes(data)[: max(1, len(data) // 2)])

            with patch.object(os, "write", half_then_fail):
                with self.assertRaisesRegex(OSError, "simulated disk full"):
                    writer.write(_event(2))

            self.assertEqual(calls, 2)
            self.assertEqual(writer.current_path.read_bytes(), before)
            self.assertEqual(_torn_sidecars(writer), [])
            self.assertTrue(writer.write(_event(3)))
            self.assertEqual(
                writer.current_path.read_bytes(), before + _row(_event(3))
            )

    def test_without_the_cross_process_lock_no_row_is_written(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write(_event(1)))
            before = writer.current_path.read_bytes()

            with patch(
                "dayz_mcp.byte_lock.lock", side_effect=OSError("simulated lock held")
            ):
                with self.assertRaisesRegex(RuntimeError, "^audit_lock_unavailable$"):
                    writer.write(_event(2))
                with self.assertRaisesRegex(RuntimeError, "^audit_lock_unavailable$"):
                    writer.write_once("fault-1:repaired", _event(3))

            self.assertEqual(writer.current_path.read_bytes(), before)
            self.assertTrue(writer.write(_event(4)))
            self.assertEqual(
                writer.current_path.read_bytes(), before + _row(_event(4))
            )

    def test_a_row_only_goes_to_the_file_its_name_points_at(self) -> None:
        # What a link swapped in between the look at the name and the open
        # does: the name is a plain file when it is checked, and the open lands
        # on another file.
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            outside = Path(temp_dir) / "outside.jsonl"
            outside.write_bytes(b"outside-evidence\n")
            real_open = os.open
            landed_outside = 0

            def open_lands_outside(
                path: Any, flags: int, *rest: Any, **named: Any
            ) -> int:
                nonlocal landed_outside
                if not _same_path(path, writer.current_path):
                    return real_open(path, flags, *rest, **named)
                if flags & os.O_EXCL:
                    raise FileExistsError(
                        errno.EEXIST, os.strerror(errno.EEXIST), str(path)
                    )
                landed_outside += 1
                return real_open(outside, flags, *rest, **named)

            with patch.object(os, "open", open_lands_outside):
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write(_event(1))
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write_once("fault-1:repaired", _event(2))

            self.assertGreaterEqual(landed_outside, 2)
            self.assertEqual(outside.read_bytes(), b"outside-evidence\n")
            self.assertEqual(writer.current_path.read_bytes(), seed)
            self.assertEqual(_torn_sidecars(writer), [])


class AuditDedupeDurabilityTest(unittest.TestCase):
    """A repeated write_once confirms a row only once the file holding it is on
    disk. A harness that dies between its write and its flush leaves a whole
    row that is not yet flushed; the retry that finds it flushes it, whether
    the row is still in the log or has already been rotated into a backup."""

    @staticmethod
    def _writing_fsyncs(
        flushed: list[tuple[int, int, int]],
    ) -> Any:
        real_fsync = os.fsync

        def record(descriptor: int) -> None:
            value = os.fstat(descriptor)
            flushed.append((value.st_dev, value.st_ino, value.st_size))
            real_fsync(descriptor)

        return patch.object(os, "fsync", record)

    def test_a_repeated_write_once_flushes_the_current_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))
            flushed: list[tuple[int, int, int]] = []

            with self._writing_fsyncs(flushed):
                self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))

            after = os.stat(writer.current_path)
            self.assertIn((after.st_dev, after.st_ino, after.st_size), flushed)

    def test_a_repeated_write_once_flushes_the_backup_that_holds_the_row(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))
            row = _row(_event(8, event_id="fault-1:repaired"))
            backup = Path(f"{writer.current_path}.1")
            with patch.object(runtime_state, "AUDIT_MAX_BYTES", len(row) + 1):
                self.assertTrue(writer.write(_event(9)))
            self.assertEqual(backup.read_bytes(), row)
            flushed: list[tuple[int, int, int]] = []

            with self._writing_fsyncs(flushed):
                self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))

            after = os.stat(backup)
            self.assertIn((after.st_dev, after.st_ino, after.st_size), flushed)

    def test_a_failed_flush_of_a_confirmed_row_is_raised_and_changes_nothing(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))
            before = writer.current_path.read_bytes()
            was = os.stat(writer.current_path)

            with patch.object(
                os, "fsync", side_effect=OSError("simulated fsync failure")
            ):
                with self.assertRaisesRegex(OSError, "simulated fsync failure"):
                    writer.write_once("fault-1:repaired", _event(8))

            self.assertEqual(writer.current_path.read_bytes(), before)
            now = os.stat(writer.current_path)
            self.assertEqual(
                (now.st_dev, now.st_ino, now.st_size),
                (was.st_dev, was.st_ino, was.st_size),
            )


class AuditHardLinkTest(unittest.TestCase):
    """A log or a lock file with a second name is somebody else's file too.

    The rewriting writer replaced the name and never wrote through it. An
    append in place writes into the file itself, so a file with more than one
    hard link is refused like a reparse point, before anything is read from
    it, written to it or cut from it.
    """

    def test_a_log_with_a_second_name_is_refused(self) -> None:
        for label, content in (
            ("half-written tail", b"outside-evidence"),
            ("whole lines", b"outside-evidence\n"),
            ("empty", b""),
        ):
            with self.subTest(label), TemporaryDirectory() as temp_dir:
                writer = _writer(temp_dir)
                writer.current_path.parent.mkdir(parents=True)
                outside = Path(temp_dir) / "outside.bin"
                outside.write_bytes(content)
                _second_name(self, outside, writer.current_path)

                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write(_event(1))
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write_once("fault-1:repaired", _event(2))

                self.assertEqual(outside.read_bytes(), content)
                self.assertEqual(_torn_sidecars(writer), [])

    def test_a_second_name_given_to_the_log_just_before_an_open_is_refused(
        self,
    ) -> None:
        # One call opens the log more than once: to look at its tail and to
        # append. The swap is tried before each of those opens in turn. Where
        # it is made the call is refused and nothing outside changes; past the
        # last open there is nothing to swap and the row lands as usual.
        calls = {
            "write": lambda writer: writer.write(_event(1)),
            "write_once": lambda writer: writer.write_once(
                "fault-1:repaired", _event(1)
            ),
        }
        for name, call in calls.items():
            made = 0
            for nth in range(1, 7):
                with self.subTest(call=name, open=nth), TemporaryDirectory() as temp_dir:
                    _hard_links_or_skip(self, Path(temp_dir))
                    writer = _writer(temp_dir)
                    seed = _seed(writer, 2)
                    outside = Path(temp_dir) / "outside.bin"
                    outside.write_bytes(b"outside-evidence")
                    refused = False

                    with _second_name_just_before_an_open(
                        writer.current_path, outside, nth
                    ) as swaps:
                        try:
                            call(writer)
                        except RuntimeError as error:
                            self.assertEqual(str(error), "unsafe_runtime_path")
                            refused = True

                    made += len(swaps)
                    self.assertEqual(refused, bool(swaps))
                    self.assertEqual(outside.read_bytes(), b"outside-evidence")
                    self.assertEqual(_torn_sidecars(writer), [])
                    if not swaps:
                        landed = writer.current_path.read_bytes()
                        self.assertTrue(landed.startswith(seed))
                        self.assertEqual(landed.count(b"\n"), seed.count(b"\n") + 1)
            # The first open of the log, at the very least, is one of them.
            self.assertGreaterEqual(made, 1, name)

    def test_a_lock_file_with_a_second_name_is_refused(self) -> None:
        for label, content in (("empty", b""), ("in use", b"outside-evidence")):
            with self.subTest(label), TemporaryDirectory() as temp_dir:
                writer = _writer(temp_dir)
                seed = _seed(writer, 2)
                outside = Path(temp_dir) / "outside.bin"
                outside.write_bytes(content)
                lock = writer.current_path.with_name(LOCK_NAME)
                _second_name(self, outside, lock)

                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write(_event(1))
                with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                    writer.write_once("fault-1:repaired", _event(2))

                self.assertEqual(outside.read_bytes(), content)
                self.assertEqual(writer.current_path.read_bytes(), seed)

    def test_a_second_name_given_to_the_lock_file_just_before_the_open_is_refused(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            _hard_links_or_skip(self, Path(temp_dir))
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            outside = Path(temp_dir) / "outside.bin"
            outside.write_bytes(b"")
            lock = writer.current_path.with_name(LOCK_NAME)
            lock.write_bytes(b"\0")

            with _second_name_just_before_an_open(lock, outside) as swaps:
                with self.assertRaisesRegex(RuntimeError, "^audit_lock_unavailable$"):
                    writer.write(_event(1))

            self.assertEqual(swaps, [1])
            # Not even the first byte of a lock file was written into it.
            self.assertEqual(outside.read_bytes(), b"")
            self.assertEqual(writer.current_path.read_bytes(), seed)


class AuditTornTailTest(unittest.TestCase):
    def test_a_half_written_row_is_set_aside_and_the_next_lands_whole(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            fragment = _row(_event(7))[:40]
            self.assertNotIn(b"\n", fragment)
            writer.current_path.write_bytes(seed + fragment)

            self.assertTrue(writer.write(_event(8)))

            self.assertEqual(writer.current_path.read_bytes(), seed + _row(_event(8)))
            sidecars = _torn_sidecars(writer)
            self.assertEqual(len(sidecars), 1)
            self.assertEqual(sidecars[0].read_bytes(), fragment)
            # The copy is not a file of rows: a reader of the log and its
            # backups by "events.jsonl*" must not come across it.
            self.assertEqual(
                sorted(
                    path.name
                    for path in writer.current_path.parent.glob("events.jsonl*")
                ),
                ["events.jsonl"],
            )

            self.assertTrue(writer.write(_event(9)))
            self.assertEqual(
                writer.current_path.read_bytes(),
                seed + _row(_event(8)) + _row(_event(9)),
            )
            self.assertEqual(_torn_sidecars(writer), sidecars)

    def test_a_half_written_row_of_any_length_is_set_aside_whole(self) -> None:
        for length in (1, 65_535, 65_536, 65_537, 200_000):
            with self.subTest(length=length), TemporaryDirectory() as temp_dir:
                writer = _writer(temp_dir)
                seed = _seed(writer, 2)
                fragment = b"y" * length
                writer.current_path.write_bytes(seed + fragment)

                self.assertTrue(writer.write(_event(8)))

                self.assertEqual(
                    writer.current_path.read_bytes(), seed + _row(_event(8))
                )
                self.assertEqual(
                    [path.read_bytes() for path in _torn_sidecars(writer)], [fragment]
                )

    def test_write_once_still_works_after_a_half_written_row(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            fragment = _row(_event(7))[:40]
            writer.current_path.write_bytes(seed + fragment)

            self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))
            self.assertTrue(writer.write_once("fault-1:repaired", _event(8)))

            lines = writer.current_path.read_bytes().splitlines()
            self.assertEqual(len(lines), 3)
            parsed = [json.loads(line) for line in lines]
            self.assertEqual(parsed[-1]["event_id"], "fault-1:repaired")
            self.assertEqual(
                [path.read_bytes() for path in _torn_sidecars(writer)], [fragment]
            )

    def test_a_half_written_row_never_reaches_a_backup(self) -> None:
        row = _row(_event(8))
        fragment = _row(_event(7))[:40]

        # Rotation counts whole rows only: with the fragment gone this row fits.
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 3)
            writer.current_path.write_bytes(seed + fragment)
            with patch.object(runtime_state, "AUDIT_MAX_BYTES", len(seed) + len(row)):
                self.assertTrue(writer.write(_event(8)))
            self.assertEqual(writer.current_path.read_bytes(), seed + row)
            self.assertFalse(Path(f"{writer.current_path}.1").exists())

        # And when it does not fit, the backup holds whole rows and nothing else.
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 3)
            writer.current_path.write_bytes(seed + fragment)
            with patch.object(
                runtime_state, "AUDIT_MAX_BYTES", len(seed) + len(row) - 1
            ):
                self.assertTrue(writer.write(_event(8)))
            self.assertEqual(Path(f"{writer.current_path}.1").read_bytes(), seed)
            self.assertEqual(writer.current_path.read_bytes(), row)
            self.assertEqual(
                [path.read_bytes() for path in _torn_sidecars(writer)], [fragment]
            )
            self.assertTrue(writer.write_once("fault-1:repaired", _event(9)))

    def test_a_file_with_no_line_end_at_all_is_set_aside_whole(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            writer.current_path.parent.mkdir(parents=True)
            writer.current_path.write_bytes(b"\x00\x00not-a-row")

            self.assertTrue(writer.write(_event(1)))

            self.assertEqual(writer.current_path.read_bytes(), _row(_event(1)))
            self.assertEqual(
                [path.read_bytes() for path in _torn_sidecars(writer)],
                [b"\x00\x00not-a-row"],
            )

    def test_a_complete_file_leaves_nothing_aside(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)

            self.assertTrue(writer.write(_event(1)))
            self.assertTrue(writer.write_once("fault-1:repaired", _event(2)))

            self.assertEqual(_torn_sidecars(writer), [])
            self.assertTrue(writer.current_path.read_bytes().startswith(seed))

    def test_the_copy_of_a_half_written_row_is_on_disk_before_the_cut(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            fragment = _row(_event(7))[:40]
            writer.current_path.write_bytes(seed + fragment)
            log = os.stat(writer.current_path)
            steps: list[tuple[str, int, int, int]] = []
            real_fsync = os.fsync
            real_ftruncate = os.ftruncate

            def flush(descriptor: int) -> None:
                real_fsync(descriptor)
                value = os.fstat(descriptor)
                steps.append(("flushed", value.st_dev, value.st_ino, value.st_size))

            def cut(descriptor: int, length: int) -> None:
                value = os.fstat(descriptor)
                steps.append(("cut", value.st_dev, value.st_ino, length))
                real_ftruncate(descriptor, length)

            with patch.object(os, "fsync", flush), patch.object(
                os, "ftruncate", cut
            ):
                self.assertTrue(writer.write(_event(8)))

            sidecars = _torn_sidecars(writer)
            self.assertEqual(len(sidecars), 1)
            copy = os.stat(sidecars[0])
            the_cut = ("cut", log.st_dev, log.st_ino, len(seed))
            self.assertIn(the_cut, steps)
            self.assertIn(
                ("flushed", copy.st_dev, copy.st_ino, len(fragment)),
                steps[: steps.index(the_cut)],
            )

    def test_the_copy_of_a_half_written_row_never_replaces_a_file(self) -> None:
        # The name picked for the copy turns out to be taken. Whatever holds it
        # is evidence too, and the half-written row is still not lost.
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            seed = _seed(writer, 2)
            fragment = _row(_event(7))[:40]
            writer.current_path.write_bytes(seed + fragment)
            real_open = os.open
            taken: list[Path] = []

            def name_is_taken(
                path: Any, flags: int, *rest: Any, **named: Any
            ) -> int:
                copy = Path(str(path))
                if copy.name.startswith(TORN_PREFIX) and not taken:
                    taken.append(copy)
                    copy.write_bytes(b"older-evidence")
                return real_open(path, flags, *rest, **named)

            with patch.object(os, "open", name_is_taken):
                try:
                    writer.write(_event(8))
                except OSError:
                    pass

            self.assertEqual(len(taken), 1)
            self.assertEqual(taken[0].read_bytes(), b"older-evidence")
            kept = [writer.current_path.read_bytes()]
            kept += [path.read_bytes() for path in _torn_sidecars(writer)]
            self.assertTrue(any(fragment in data for data in kept))


_CHILD = """
import sys
import time
from pathlib import Path

from dayz_mcp.runtime_state import JsonlAuditWriter, RuntimePaths

root, generation, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
writer = JsonlAuditWriter(RuntimePaths.from_env({"LOCALAPPDATA": root}), generation)
Path(root, generation + ".ready").write_text("ready", encoding="utf-8")
go = Path(root, "go")
deadline = time.monotonic() + 60.0
while not go.exists():
    if time.monotonic() > deadline:
        sys.exit(3)
    time.sleep(0.005)
for n in range(count):
    writer.write(
        {
            "event": "session_heartbeat",
            "decision": "allowed",
            "reason": "request",
            "duration_s": 0.0,
            "n": n,
        }
    )
"""


class AuditAppendConcurrencyTest(unittest.TestCase):
    def _assert_every_row_once(
        self, path: Path, generations: tuple[str, ...], count: int
    ) -> None:
        lines = path.read_bytes().splitlines()
        seen: collections.Counter = collections.Counter()
        for line in lines:
            row = json.loads(line)
            seen[(row["daemon_generation"], row["n"])] += 1
        expected = collections.Counter(
            (generation, n) for generation in generations for n in range(count)
        )
        self.assertEqual(seen, expected)
        self.assertEqual(len(lines), len(generations) * count)

    @slow_test
    def test_two_writers_in_one_process_lose_no_row(self) -> None:
        count = 150
        with TemporaryDirectory() as temp_dir:
            writers = {
                generation: _writer(temp_dir, generation)
                for generation in ("generation-a", "generation-b")
            }
            barrier = threading.Barrier(len(writers))
            errors: list[BaseException] = []

            def produce(writer: JsonlAuditWriter) -> None:
                try:
                    barrier.wait(timeout=10.0)
                    for n in range(count):
                        writer.write(_event(n))
                except BaseException as error:  # noqa: BLE001 - reported below
                    errors.append(error)

            threads = [
                threading.Thread(target=produce, args=(writer,), daemon=True)
                for writer in writers.values()
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120.0)

            self.assertEqual([thread.is_alive() for thread in threads], [False, False])
            self.assertEqual(errors, [])
            self._assert_every_row_once(
                writers["generation-a"].current_path, tuple(writers), count
            )

    @slow_test
    def test_two_processes_on_one_file_lose_no_row(self) -> None:
        count = 60
        generations = ("generation-a", "generation-b")
        tools_dir = Path(runtime_state.__file__).resolve().parents[1]
        environment = dict(os.environ)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        with TemporaryDirectory() as temp_dir:
            children = [
                subprocess.Popen(
                    [sys.executable, "-B", "-c", _CHILD, temp_dir, generation, str(count)],
                    cwd=tools_dir,
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                for generation in generations
            ]
            try:
                ready = False
                deadline = time.monotonic() + 60.0
                while time.monotonic() < deadline:
                    if all(
                        Path(temp_dir, generation + ".ready").exists()
                        for generation in generations
                    ):
                        ready = True
                        break
                    if any(child.poll() is not None for child in children):
                        break
                    time.sleep(0.01)
                Path(temp_dir, "go").write_text("go", encoding="utf-8")
                outputs = [child.communicate(timeout=120.0) for child in children]
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.communicate()

            errors = [error.decode("utf-8", "replace")[-600:] for _, error in outputs]
            self.assertTrue(ready, errors)
            self.assertEqual([child.returncode for child in children], [0, 0], errors)
            self._assert_every_row_once(
                _writer(temp_dir).current_path, generations, count
            )


class FaultStoreLockTest(unittest.TestCase):
    """The audit log takes its lock through the fault store's locking code,
    under a name and an error of its own. The fault store keeps its own."""

    def test_the_fault_store_still_reports_its_own_lock_error(self) -> None:
        with TemporaryDirectory() as temp_dir:
            store = CoordinationFaultStore(
                RuntimePaths.from_env({"LOCALAPPDATA": temp_dir})
            )

            with patch(
                "dayz_mcp.byte_lock.lock", side_effect=OSError("simulated lock held")
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "^coordination_fault_lock_unavailable$"
                ):
                    store.clear("fault-1", "0" * 64)

            # With the lock back, the same call gets as far as the store itself.
            with self.assertRaisesRegex(
                RuntimeError, "^coordination_fault_cas_conflict$"
            ):
                store.clear("fault-1", "0" * 64)

    def test_the_fault_store_refuses_a_lock_file_with_a_second_name(self) -> None:
        with TemporaryDirectory() as temp_dir:
            store = CoordinationFaultStore(
                RuntimePaths.from_env({"LOCALAPPDATA": temp_dir})
            )
            store.path.parent.mkdir(parents=True, exist_ok=True)
            outside = Path(temp_dir) / "outside.bin"
            outside.write_bytes(b"")
            lock = store.path.with_name(f".{store.path.name}.lock")
            _second_name(self, outside, lock)

            with self.assertRaisesRegex(RuntimeError, "^unsafe_runtime_path$"):
                store.clear("fault-1", "0" * 64)

            self.assertEqual(outside.read_bytes(), b"")

    def test_the_fault_store_refuses_a_second_name_given_just_before_the_open(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            _hard_links_or_skip(self, Path(temp_dir))
            store = CoordinationFaultStore(
                RuntimePaths.from_env({"LOCALAPPDATA": temp_dir})
            )
            store.path.parent.mkdir(parents=True, exist_ok=True)
            outside = Path(temp_dir) / "outside.bin"
            outside.write_bytes(b"")
            lock = store.path.with_name(f".{store.path.name}.lock")
            lock.write_bytes(b"\0")

            with _second_name_just_before_an_open(lock, outside) as swaps:
                with self.assertRaisesRegex(
                    RuntimeError, "^coordination_fault_lock_unavailable$"
                ):
                    store.clear("fault-1", "0" * 64)

            self.assertEqual(swaps, [1])
            self.assertEqual(outside.read_bytes(), b"")


class LockFirstByteTest(unittest.TestCase):
    """The lock is one byte of the lock file. Two processes that reach a folder
    without a lock file both find it empty: the one that comes second must wait
    for the lock, so nothing is written into the file before the lock is held."""

    def test_a_first_row_waits_for_the_lock_of_an_empty_lock_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            writer.current_path.parent.mkdir(parents=True, exist_ok=True)
            lock = writer.current_path.with_name(LOCK_NAME)
            lock.write_bytes(b"")

            with _byte_held_until_the_lock_is_asked_for(lock) as asked:
                self.assertTrue(writer.write(_event(1)))

            self.assertEqual(asked, [0])
            self.assertEqual(writer.current_path.read_bytes(), _row(_event(1)))
            # The byte is still written, by whoever holds the lock.
            self.assertEqual(lock.read_bytes(), b"\0")

    def test_a_row_waits_for_the_lock_of_a_lock_file_that_has_its_byte(self) -> None:
        with TemporaryDirectory() as temp_dir:
            writer = _writer(temp_dir)
            self.assertTrue(writer.write(_event(1)))
            lock = writer.current_path.with_name(LOCK_NAME)
            self.assertEqual(lock.read_bytes(), b"\0")

            with _byte_held_until_the_lock_is_asked_for(lock) as asked:
                self.assertTrue(writer.write(_event(2)))

            self.assertEqual(asked, [0])
            self.assertEqual(
                writer.current_path.read_bytes(), _row(_event(1)) + _row(_event(2))
            )
            self.assertEqual(lock.read_bytes(), b"\0")

    def test_the_fault_store_waits_for_the_lock_of_an_empty_lock_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            store = CoordinationFaultStore(
                RuntimePaths.from_env({"LOCALAPPDATA": temp_dir})
            )
            store.path.parent.mkdir(parents=True, exist_ok=True)
            lock = store.path.with_name(f".{store.path.name}.lock")
            lock.write_bytes(b"")

            with _byte_held_until_the_lock_is_asked_for(lock) as asked:
                # With the lock taken, the call gets as far as the store itself.
                with self.assertRaisesRegex(
                    RuntimeError, "^coordination_fault_cas_conflict$"
                ):
                    store.clear("fault-1", "0" * 64)

            self.assertEqual(asked, [0])
            self.assertEqual(lock.read_bytes(), b"\0")


if __name__ == "__main__":
    unittest.main()
