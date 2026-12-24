"""Tests for the script log lookup and the pre-close snapshot of the logs:
what they return, what they ask the disk, and the thread they run on.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

# Make tools/ importable whether run via discover or by module name.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import dayz_test_tool


class _UnreadableEntry:
    """DirEntry double whose is_file() fails."""

    def __init__(self, entry, error) -> None:
        self._entry = entry
        self._error = error

    def __getattr__(self, name):
        return getattr(self._entry, name)

    def is_file(self) -> bool:
        raise self._error


class _ScandirDouble:
    """Scandir iterator double that hands out one unreadable entry."""

    def __init__(self, real, failing_name, error) -> None:
        self._real = real
        self._failing_name = failing_name
        self._error = error

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._real.__exit__(exc_type, exc, tb)

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._real)
        if entry.name == self._failing_name:
            return _UnreadableEntry(entry, self._error)
        return entry


@contextmanager
def _disk_asks():
    """Yield the name of every file the disk is asked about, in order."""
    asked: list[str] = []

    def noting(real):
        def wrapper(path, *args, **kwargs):
            asked.append(os.path.basename(os.fspath(path)))
            return real(path, *args, **kwargs)

        return wrapper

    with (
        patch.object(Path, "is_file", noting(Path.is_file)),
        patch.object(Path, "stat", noting(Path.stat)),
        patch.object(os, "stat", noting(os.stat)),
        patch.object(os.path, "isfile", noting(os.path.isfile)),
    ):
        yield asked


_CONNECT_LINE = (
    '1:14:03.254 Player "Dev" (steamID=1 pos=<1, 2, 3>) is connected\n'
)
_UID_LINE = "[StateMachine]: Player Dev (dpnid 1 uid uid-dev) Entering Ready\n"
_LOGOUT_LINE = "SCRIPT       : [Logout]: Player uid-dev finished\n"
_RUN_ID = "run-script-log"


class ScriptLogLookupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profiles = self.root / "profiles"
        self.profiles.mkdir()
        self.rpt = self.profiles / "DayZDiag_x64_2026-01-01_00-00-00.RPT"
        self.rpt.write_text("boot\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _touch(self, name: str, text: str = "x") -> Path:
        path = self.profiles / name
        path.write_text(text, encoding="utf-8")
        return path

    def _floor(self) -> float:
        return self.rpt.stat().st_ctime - 2.0

    def _listed(self, path: Path) -> os.stat_result:
        """What the folder listing says of ``path``.

        Do not ask about the file itself before the code under test runs: that
        brings its entry up to date, and nothing is left to tell apart.
        """
        with os.scandir(path.parent) as scan:
            return next(entry.stat() for entry in scan if entry.name == path.name)

    def _set_mtime(self, path: Path, mtime: float) -> None:
        os.utime(path, (mtime, mtime))

    def _case_dir(self, name: str) -> tuple[Path, Path]:
        folder = self.root / name
        folder.mkdir()
        rpt = folder / "DayZDiag_x64_2026-01-01_00-00-00.RPT"
        rpt.write_text("boot\n", encoding="utf-8")
        return folder, rpt

    def test_search_asks_only_for_the_rpt_and_script_logs(self) -> None:
        script_a = self._touch("script_2026-01-01_00-00-00.log")
        script_b = self._touch("script_helper.log")
        floor = self._floor()
        self._set_mtime(script_a, floor + 20.0)
        self._set_mtime(script_b, floor + 10.0)
        for name in ("error.log", "crash_x.log", "other.RPT", "notes.txt", "x.mdmp"):
            self._set_mtime(self._touch(name), floor + 50.0)
        (self.profiles / "script_dir.log").mkdir()

        with _disk_asks() as asked:
            result = dayz_test_tool._script_log_for_server_rpt(self.rpt)

        self.assertEqual(result, script_a)
        allowed = {self.rpt.name, script_a.name, script_b.name}
        self.assertTrue(
            set(asked) <= allowed,
            "asked the disk about: " + ", ".join(sorted(set(asked) - allowed)),
        )
        self.assertIn(self.rpt.name, asked)
        self.assertIn(script_a.name, asked)
        self.assertIn(script_b.name, asked)

    def test_without_current_script_log_returns_newest_other_not_crash(self) -> None:
        floor = self._floor()
        old_script = self._touch("script_old.log")
        self._set_mtime(old_script, floor - 5.0)
        self._touch("error.log")
        self._set_mtime(self.profiles / "error.log", floor + 10.0)
        newest = self._touch("game.log")
        self._set_mtime(newest, floor + 30.0)
        for name in ("crash_new.log", "CRASH_other.LOG"):
            crash = self._touch(name)
            self._set_mtime(crash, floor + 60.0)

        result = dayz_test_tool._script_log_for_server_rpt(self.rpt)

        self.assertEqual(result, newest)
        assert result is not None
        self.assertFalse(result.name.casefold().startswith("crash"))

    @unittest.skipUnless(os.name == "nt", "stale listing dates are Windows-only")
    def test_open_log_is_dated_by_the_file_not_the_listing(self) -> None:
        log = self.profiles / "script_open.log"
        floor = self._floor()
        with open(log, "ab", buffering=0) as handle:
            handle.write(b"a")
            os.utime(log, (floor - 3600.0, floor - 3600.0))
            handle.write(b"b")
            self.assertLess(self._listed(log).st_mtime, floor)

            result = dayz_test_tool._script_log_for_server_rpt(self.rpt)

        self.assertEqual(result, log)

    def test_matches_the_previous_result_in_every_folder(self) -> None:
        def previous_form(rpt: Path) -> Path | None:
            try:
                floor = rpt.stat().st_ctime - 2.0
            except OSError:
                return None
            try:
                files = [item for item in rpt.parent.iterdir() if item.is_file()]
            except OSError:
                return None
            current: list[tuple[float, Path]] = []
            for item in files:
                if item.suffix.casefold() != ".log":
                    continue
                if item.name.casefold().startswith("crash"):
                    continue
                try:
                    mtime = item.stat().st_mtime
                except OSError:
                    continue
                if mtime < floor:
                    continue
                current.append((mtime, item))
            if not current:
                return None
            scripts = [
                pair
                for pair in current
                if pair[1].name.casefold().startswith("script")
            ]
            pool = scripts or current
            return max(pool, key=lambda pair: pair[0])[1]

        def make(folder: Path, name: str, mtime: float) -> Path:
            path = folder / name
            path.write_text(name, encoding="utf-8")
            os.utime(path, (mtime, mtime))
            return path

        # Uppercase script log.
        folder, rpt = self._case_dir("upper")
        floor = rpt.stat().st_ctime - 2.0
        make(folder, "script_a.log", floor + 10.0)
        make(folder, "SCRIPT_B.LOG", floor + 20.0)
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), previous_form(rpt)
        )
        upper = dayz_test_tool._script_log_for_server_rpt(rpt)
        assert upper is not None
        self.assertEqual(upper.name, "SCRIPT_B.LOG")

        # A file named just ".log".
        folder, rpt = self._case_dir("dot_log")
        floor = rpt.stat().st_ctime - 2.0
        make(folder, ".log", floor + 10.0)
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), previous_form(rpt)
        )

        # A file named "script".
        folder, rpt = self._case_dir("script_no_ext")
        floor = rpt.stat().st_ctime - 2.0
        make(folder, "script", floor + 10.0)
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), previous_form(rpt)
        )

        # A backup name.
        folder, rpt = self._case_dir("bak")
        floor = rpt.stat().st_ctime - 2.0
        make(folder, "script.log.bak", floor + 10.0)
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), previous_form(rpt)
        )

        # A folder carrying a log name.
        folder, rpt = self._case_dir("folder_named_log")
        floor = rpt.stat().st_ctime - 2.0
        (folder / "script_dir.log").mkdir()
        make(folder, "other.log", floor + 10.0)
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), previous_form(rpt)
        )

        # Exact tie between two script logs.
        folder, rpt = self._case_dir("tie")
        floor = rpt.stat().st_ctime - 2.0
        tied = float(int(floor) + 10)
        first = make(folder, "script_a.log", tied)
        second = make(folder, "script_b.log", tied)
        self.assertEqual(first.stat().st_mtime, second.stat().st_mtime)
        result = dayz_test_tool._script_log_for_server_rpt(rpt)
        self.assertEqual(result, previous_form(rpt))
        self.assertIn(result, (first, second))

        # One just below the cutoff and one just above.
        folder, rpt = self._case_dir("cutoff")
        floor = rpt.stat().st_ctime - 2.0
        make(folder, "script_old.log", floor - 1.0)
        above = make(folder, "script_new.log", floor + 1.0)
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), previous_form(rpt)
        )
        self.assertEqual(
            dayz_test_tool._script_log_for_server_rpt(rpt), above
        )

        # The RPT goes on growing: the cutoff is its creation, not its last write.
        folder, rpt = self._case_dir("rpt_written_later")
        script = make(folder, "script_a.log", rpt.stat().st_ctime + 10.0)
        os.utime(rpt, (time.time() + 600.0, time.time() + 600.0))
        self.assertEqual(previous_form(rpt), script)
        self.assertEqual(dayz_test_tool._script_log_for_server_rpt(rpt), script)

        # Nothing valid: crash is never a script log.
        folder, rpt = self._case_dir("none")
        floor = rpt.stat().st_ctime - 2.0
        make(folder, "error.log", floor - 5.0)
        make(folder, "crash_x.log", floor + 100.0)
        self.assertIsNone(previous_form(rpt))
        self.assertIsNone(dayz_test_tool._script_log_for_server_rpt(rpt))

    def test_unreadable_entry_missing_rpt_and_unlistable_folder(self) -> None:
        with self.subTest("unreadable entry is skipped"):
            good = self._touch("script_a.log")
            self._touch("script_bad.log")
            floor = self._floor()
            self._set_mtime(good, floor + 10.0)
            self._set_mtime(self.profiles / "script_bad.log", floor + 20.0)
            real_scandir = os.scandir

            def fake_scandir(path):
                return _ScandirDouble(
                    real_scandir(path), "script_bad.log", PermissionError("denied")
                )

            with patch.object(dayz_test_tool.os, "scandir", fake_scandir):
                result = dayz_test_tool._script_log_for_server_rpt(self.rpt)
            self.assertEqual(result, good)

        with self.subTest("missing RPT"):
            self.assertIsNone(
                dayz_test_tool._script_log_for_server_rpt(
                    self.profiles / "missing.RPT"
                )
            )

        with self.subTest("folder cannot be listed"):
            def deny(path):
                raise PermissionError("denied")

            with patch.object(dayz_test_tool.os, "scandir", deny):
                self.assertIsNone(
                    dayz_test_tool._script_log_for_server_rpt(self.rpt)
                )

    def test_log_that_vanishes_after_the_listing_is_skipped(self) -> None:
        kept = self._touch("script_a.log")
        gone = self._touch("script_b.log")
        floor = self._floor()
        self._set_mtime(kept, floor + 10.0)
        self._set_mtime(gone, floor + 20.0)
        real_stat = Path.stat

        def stat(self_path, *args, **kwargs):
            if self_path.name == gone.name:
                raise FileNotFoundError(str(self_path))
            return real_stat(self_path, *args, **kwargs)

        with patch.object(Path, "stat", stat):
            result = dayz_test_tool._script_log_for_server_rpt(self.rpt)
            boundary = dayz_test_tool._logout_boundary(self.rpt)

        self.assertEqual(result, kept)
        self.assertTrue(boundary.listed)
        self.assertEqual(set(boundary.files), {str(self.rpt), str(kept)})

    def test_snapshot_asks_only_for_the_rpt_and_non_crash_logs(self) -> None:
        script = self._touch("script_a.log", "abc")
        error = self._touch("error.log", "defg")
        crash = self._touch("crash_x.log", "h")
        notes = self._touch("notes.txt", "i")
        other = self._touch("other.RPT", "j")
        (self.profiles / "script_dir.log").mkdir()

        with _disk_asks() as asked:
            boundary = dayz_test_tool._logout_boundary(self.rpt)

        self.assertTrue(boundary.listed)
        self.assertEqual(
            set(boundary.files), {str(self.rpt), str(script), str(error)}
        )
        for path in (self.rpt, script, error):
            info = os.stat(path)
            self.assertEqual(
                boundary.files[str(path)],
                (int(info.st_ino), int(info.st_size)),
            )
        allowed = {self.rpt.name, script.name, error.name}
        self.assertTrue(
            set(asked) <= allowed,
            "asked the disk about: " + ", ".join(sorted(set(asked) - allowed)),
        )
        for excluded in (crash.name, notes.name, other.name, "script_dir.log"):
            self.assertNotIn(excluded, asked)

    def test_every_file_the_search_can_return_is_in_the_snapshot(self) -> None:
        names = (
            "script_a.log",
            "SCRIPT_B.LOG",
            "script.log",
            "other.log",
            "GameLog.LOG",
        )
        for index, name in enumerate(names):
            with self.subTest(name=name):
                folder, rpt = self._case_dir(f"snap{index}")
                floor = rpt.stat().st_ctime - 2.0
                target = folder / name
                target.write_text("target\n", encoding="utf-8")
                for other_name in (
                    "script_old.log",
                    "error.log",
                    "crash_new.log",
                ):
                    other = folder / other_name
                    if other == target:
                        continue
                    other.write_text("old\n", encoding="utf-8")
                    os.utime(other, (floor - 10.0, floor - 10.0))
                os.utime(target, (floor + 10.0, floor + 10.0))

                self.assertEqual(
                    dayz_test_tool._script_log_for_server_rpt(rpt), target
                )
                boundary = dayz_test_tool._logout_boundary(rpt)
                self.assertIn(str(target), boundary.files)

    @unittest.skipUnless(os.name == "nt", "stale listing dates are Windows-only")
    def test_open_log_snapshot_has_real_size_and_file_number(self) -> None:
        log = self.profiles / "script_open.log"
        with open(log, "ab", buffering=0) as handle:
            handle.write(b"abc")
            os.utime(log, (time.time(), time.time()))
            handle.write(b"de")
            listed = self._listed(log)
            self.assertEqual((listed.st_ino, listed.st_size), (0, 3))

            boundary = dayz_test_tool._logout_boundary(self.rpt)

            info = os.stat(log)
        self.assertEqual(info.st_size, 5)
        self.assertNotEqual(info.st_ino, 0)
        self.assertEqual(
            boundary.files[str(log)], (int(info.st_ino), int(info.st_size))
        )

    def test_unlistable_folder_keeps_only_the_rpt_and_none_is_empty(self) -> None:
        self._touch("script_a.log")

        with (
            patch.object(
                dayz_test_tool.os, "scandir", side_effect=PermissionError("denied")
            ),
            patch.object(
                Path, "iterdir", side_effect=PermissionError("denied")
            ),
        ):
            boundary = dayz_test_tool._logout_boundary(self.rpt)

        info = self.rpt.stat()
        self.assertFalse(boundary.listed)
        self.assertEqual(
            boundary.files,
            {str(self.rpt): (int(info.st_ino), int(info.st_size))},
        )

        none_boundary = dayz_test_tool._logout_boundary(None)
        self.assertFalse(none_boundary.listed)
        self.assertEqual(none_boundary.files, {})

    def test_new_log_after_the_snapshot_counts_and_an_old_one_does_not(self) -> None:
        self.rpt.write_text(
            "boot\n" + _UID_LINE + _CONNECT_LINE, encoding="utf-8"
        )
        existing = self.profiles / "script_test.log"
        existing.write_text(_LOGOUT_LINE, encoding="utf-8")

        boundary = dayz_test_tool._logout_boundary(self.rpt)
        watch = dayz_test_tool._LogoutWatch(boundary)
        self.assertTrue(watch.consume_tree(self.rpt, time.monotonic() + 60.0))
        self.assertEqual(
            watch.rows(), [{"player": "Dev", "logout_finished": False}]
        )

        existing.unlink()
        boundary = dayz_test_tool._logout_boundary(self.rpt)
        watch = dayz_test_tool._LogoutWatch(boundary)
        fresh = self.profiles / "script_fresh.log"
        fresh.write_text(_LOGOUT_LINE, encoding="utf-8")

        self.assertTrue(watch.consume_tree(self.rpt, time.monotonic() + 60.0))
        self.assertEqual(
            watch.rows(), [{"player": "Dev", "logout_finished": True}]
        )

    def test_stamped_rpt_without_its_script_log_lists_nothing(self) -> None:
        stamp = "2026-11-11_04-36-48"
        rpt = self.profiles / f"DayZDiag_x64_{stamp}.RPT"
        rpt.write_text("boot\n", encoding="utf-8")
        floor = rpt.stat().st_ctime - 2.0
        for name, offset in (
            ("script_2026-11-11_04-36-55.log", 10.0),
            ("error.log", 20.0),
        ):
            path = self.profiles / name
            path.write_text("x\n", encoding="utf-8")
            os.utime(path, (floor + offset, floor + offset))

        listings: list[str] = []
        real_scandir = os.scandir
        real_iterdir = Path.iterdir

        def spy_scandir(path):
            listings.append("scandir:" + str(path))
            return real_scandir(path)

        def spy_iterdir(self_path):
            listings.append("iterdir:" + str(self_path))
            return real_iterdir(self_path)

        with (
            patch.object(dayz_test_tool.os, "scandir", spy_scandir),
            patch.object(Path, "iterdir", spy_iterdir),
        ):
            result = dayz_test_tool._server_boot_script_log(rpt)

        self.assertIsNone(result)
        self.assertEqual(listings, [])

    def test_stamped_rpt_uses_its_script_log_only_when_it_is_newest(self) -> None:
        stamp = "2026-11-11_04-36-48"
        rpt = self.profiles / f"DayZDiag_x64_{stamp}.RPT"
        rpt.write_text("boot\n", encoding="utf-8")
        floor = rpt.stat().st_ctime - 2.0
        own = self.profiles / f"script_{stamp}.log"
        own.write_text("x\n", encoding="utf-8")
        os.utime(own, (floor + 10.0, floor + 10.0))
        other = self.profiles / "script_other.log"
        other.write_text("x\n", encoding="utf-8")
        os.utime(other, (floor + 1.0, floor + 1.0))

        self.assertEqual(dayz_test_tool._server_boot_script_log(rpt), own)

        os.utime(other, (floor + 20.0, floor + 20.0))
        self.assertIsNone(dayz_test_tool._server_boot_script_log(rpt))

        with self.subTest("RPT without a stamp"):
            folder = self.root / "plain_rpt"
            folder.mkdir()
            plain = folder / "DayZServer.RPT"
            plain.write_text("boot\n", encoding="utf-8")
            (folder / "error.log").write_text("x\n", encoding="utf-8")
            self.assertIsNone(dayz_test_tool._server_boot_script_log(plain))
            script = folder / "script_plain.log"
            script.write_text("x\n", encoding="utf-8")
            self.assertEqual(
                dayz_test_tool._server_boot_script_log(plain), script
            )


class _FakeBootClock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def now(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


class _OffLoopSpy:
    """Wrap a callable: note its thread and let the loop run three turns.

    Off the loop thread the wrapper waits for three loop turns before doing
    its work, so a call the coroutine did not wait for is caught by the
    result. On the loop thread it does not wait, and the thread is recorded.
    """

    def __init__(self, loop, before=None) -> None:
        self.loop = loop
        self.loop_thread = threading.get_ident()
        self.before = before
        self.threads: list[int] = []
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self._lock = threading.Lock()

    def wrap(self, real):
        def wrapper(*args, **kwargs):
            thread = threading.get_ident()
            with self._lock:
                self.threads.append(thread)
                self.calls += 1
                call_index = self.calls
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                if thread != self.loop_thread:
                    for _ in range(3):
                        free = threading.Event()
                        self.loop.call_soon_threadsafe(free.set)
                        free.wait(5.0)
                if self.before is not None:
                    self.before(call_index, *args, **kwargs)
                return real(*args, **kwargs)
            finally:
                with self._lock:
                    self.active -= 1

        return wrapper

    def assert_off_loop(self, test: unittest.TestCase) -> None:
        test.assertTrue(self.threads, "the wrapped call never ran")
        test.assertNotIn(self.loop_thread, self.threads)


class _FakeCloseRuntime:
    """Minimal close runtime: roles, termination lines and one reap."""

    def __init__(
        self,
        root: Path,
        roles: tuple[str, ...],
        *,
        logout_on_client_close: bool = False,
    ) -> None:
        self.root = root
        self.roles = roles
        self.active_lease_token = "held-lease"
        self.client_rpt = root / "_client" / "profiles" / "client.RPT"
        self.server_rpt = root / "_server" / "profiles" / "server.RPT"
        self.script_log = self.server_rpt.parent / "script_test.log"
        self.role_calls: list[tuple[str, ...]] = []
        self.reap_calls = 0
        self.retired = False
        self.logout_on_client_close = logout_on_client_close

    def _status_payload(self) -> dict[str, object]:
        if self.retired:
            return {
                "runs": [],
                "retired_run_diagnostics": [
                    {
                        "run_id": _RUN_ID,
                        "event": "run_reaped",
                        "reason": "all_processes_gone_or_foreign",
                        "decision": "reaped",
                        "state": "EXITED",
                    }
                ],
            }
        return {
            "runs": [
                {
                    "run_id": _RUN_ID,
                    "state": "RUNNING",
                    "profiles": str(self.server_rpt.parent),
                    "processes": [
                        {"role": role, "pid": index + 1}
                        for index, role in enumerate(self.roles)
                    ],
                }
            ],
            "retired_run_diagnostics": [],
        }

    async def lifecycle_status(self) -> dict[str, object]:
        return self._status_payload()

    @staticmethod
    def _append(path: Path, data: bytes) -> None:
        with path.open("ab") as handle:
            handle.write(data)

    async def _perform_close(
        self, run_id: str, roles: tuple[str, ...]
    ) -> dict[str, object]:
        self.role_calls.append(tuple(roles))
        for role in roles:
            rpt = self.client_rpt if role == "client" else self.server_rpt
            if rpt.is_file():
                self._append(
                    rpt, dayz_test_tool._TERMINATION_LINE_BYTES + b"\n"
                )
        if "client" in roles and self.logout_on_client_close:
            self._append(self.script_log, _LOGOUT_LINE.encode("utf-8"))
        result: dict[str, object] = {"run_id": run_id}
        for index, role in enumerate(roles):
            result[role] = {
                "pid": index + 1,
                "windows_found": 1,
                "windows_posted": 1,
            }
        return result

    async def lifecycle_close(self, run_id: str) -> dict[str, object]:
        return await self._perform_close(run_id, self.roles)

    async def lifecycle_close_roles(
        self, run_id: str, roles: list[str]
    ) -> dict[str, object]:
        return await self._perform_close(run_id, tuple(roles))

    async def lifecycle_reap(self, run_id: str) -> dict[str, object]:
        self.reap_calls += 1
        self.retired = True
        return {"ok": True, "run_id": run_id, "state": "EXITED"}


class ScriptLogLookupOffLoopTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profiles = self.root / "_server" / "profiles"
        self.profiles.mkdir(parents=True)
        self.client_profiles = self.root / "_client" / "profiles"
        self.client_profiles.mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    async def test_server_boot_lookup_runs_off_the_event_loop(self) -> None:
        loop = asyncio.get_running_loop()
        stamp = "2026-11-11_04-36-48"
        rpt = self.profiles / f"DayZDiag_x64_{stamp}.RPT"
        rpt.write_text("boot\n", encoding="utf-8")
        script = self.profiles / f"script_{stamp}.log"
        script.write_text(
            '04:36:51.817 SCRIPT       : Module: GameLib; '
            'loaded 1x files; 2x classes; defines: "x"\n'
            '04:36:52.464 SCRIPT       : Module: Game; '
            'loaded 2x files; 4x classes; defines: "x"\n'
            '04:36:54.618 SCRIPT       : Module: World; '
            'loaded 4x files; 8x classes; defines: "x"\n'
            '04:37:09.995  SCRIPT      : Module: Mission; '
            'loaded 3x files; 6x classes; defines: "x"\n',
            encoding="utf-8",
        )

        spy = _OffLoopSpy(loop)
        clock = _FakeBootClock()
        policy = SimpleNamespace(dev_root=str(self.root))
        with (
            patch.object(
                dayz_test_tool,
                "_server_boot_script_log",
                spy.wrap(dayz_test_tool._server_boot_script_log),
            ),
            patch.object(
                dayz_test_tool,
                "_server_profile_root",
                lambda policy, mode: str(self.profiles),
            ),
            patch.object(
                dayz_test_tool, "_server_boot_clock", side_effect=clock.now
            ),
            patch.object(
                dayz_test_tool, "_server_boot_sleep", side_effect=clock.sleep
            ),
        ):
            result = await dayz_test_tool._collect_server_boot(
                raw_request=b"{}",
                verified_bundle=None,
                policy=policy,
                public_mode="server",
                preflight=False,
                terminal_ok=True,
                floor_s=time.time() - 60.0,
                server_wait_s=2,
            )

        spy.assert_off_loop(self)
        self.assertIsNotNone(result)
        self.assertEqual(
            result["modules"],
            {"GameLib": 1, "Game": 2, "World": 4, "Mission": 3},
        )

    async def _run_split_close(
        self,
        *,
        logout_on_client_close: bool,
        logout_on_second_lookup: bool = False,
    ):
        server_rpt = self.profiles / "server.RPT"
        server_rpt.write_text(
            "boot server\n" + _UID_LINE + _CONNECT_LINE, encoding="utf-8"
        )
        (self.client_profiles / "client.RPT").write_text(
            "boot client\n", encoding="utf-8"
        )
        script = self.profiles / "script_test.log"
        script.write_text("boot\n", encoding="utf-8")
        runtime = _FakeCloseRuntime(
            self.root,
            ("client", "server"),
            logout_on_client_close=logout_on_client_close,
        )

        def before_lookup(call_index: int, *args, **kwargs) -> None:
            if logout_on_second_lookup and call_index == 2:
                with script.open("ab") as handle:
                    handle.write(_LOGOUT_LINE.encode("utf-8"))

        boundary_spy = _OffLoopSpy(asyncio.get_running_loop())
        consume_spy = _OffLoopSpy(asyncio.get_running_loop())
        lookup_spy = _OffLoopSpy(
            asyncio.get_running_loop(), before=before_lookup
        )
        with (
            patch.object(
                dayz_test_tool,
                "_logout_boundary",
                boundary_spy.wrap(dayz_test_tool._logout_boundary),
            ),
            patch.object(
                dayz_test_tool._LogoutWatch,
                "consume_tree",
                consume_spy.wrap(dayz_test_tool._LogoutWatch.consume_tree),
            ),
            patch.object(
                dayz_test_tool,
                "_script_log_for_server_rpt",
                lookup_spy.wrap(dayz_test_tool._script_log_for_server_rpt),
            ),
            patch.object(
                dayz_test_tool,
                "_CLOSE_POLL_S",
                0.0,
            ),
            patch.object(
                dayz_test_tool,
                "_start_role_roots",
                lambda: {"server": "_server", "client": "_client"},
            ),
            patch.object(
                dayz_test_tool, "_close_project_policy", lambda run: object()
            ),
            patch.object(
                dayz_test_tool, "_profiles_match_policy", lambda policy, run: True
            ),
            patch.object(
                dayz_test_tool,
                "_close_role_folder",
                lambda policy, role, roots, run: str(
                    self.root / f"_{role}" / "profiles"
                ),
            ),
        ):
            result = await dayz_test_tool.execute_dayz_test_close(
                runtime, _RUN_ID, graceful_timeout_s=30
            )
        return result, runtime, boundary_spy, consume_spy, lookup_spy

    async def test_split_close_runs_the_reads_off_the_event_loop(self) -> None:
        (
            result,
            runtime,
            boundary_spy,
            consume_spy,
            lookup_spy,
        ) = await self._run_split_close(logout_on_client_close=True)

        boundary_spy.assert_off_loop(self)
        consume_spy.assert_off_loop(self)
        lookup_spy.assert_off_loop(self)
        self.assertEqual(len(consume_spy.threads), 1)
        self.assertEqual(runtime.role_calls, [("client",), ("server",)])
        self.assertEqual(
            result["logout_players"],
            [{"player": "Dev", "logout_finished": True}],
        )
        self.assertNotIn("warnings", result)
        self.assertTrue(result["graceful"])

    async def test_split_close_second_poll_runs_off_the_event_loop(self) -> None:
        (
            result,
            runtime,
            boundary_spy,
            consume_spy,
            lookup_spy,
        ) = await self._run_split_close(
            logout_on_client_close=False, logout_on_second_lookup=True
        )

        boundary_spy.assert_off_loop(self)
        consume_spy.assert_off_loop(self)
        lookup_spy.assert_off_loop(self)
        self.assertEqual(consume_spy.calls, 2)
        self.assertEqual(lookup_spy.calls, 2)
        for spy in (boundary_spy, consume_spy, lookup_spy):
            self.assertEqual(spy.max_active, 1)
            self.assertEqual(spy.active, 0)
        self.assertEqual(
            result["logout_players"],
            [{"player": "Dev", "logout_finished": True}],
        )
        self.assertNotIn("warnings", result)
        self.assertTrue(result["graceful"])

    async def test_server_only_close_computes_the_warning_off_the_loop(self) -> None:
        loop = asyncio.get_running_loop()
        server_rpt = self.profiles / "server.RPT"
        server_rpt.write_text(
            "boot server\n" + _UID_LINE + _CONNECT_LINE, encoding="utf-8"
        )
        runtime = _FakeCloseRuntime(self.root, ("server",))
        warning_spy = _OffLoopSpy(loop)
        lookup_spy = _OffLoopSpy(loop)
        with (
            patch.object(
                dayz_test_tool,
                "_player_state_warnings",
                warning_spy.wrap(dayz_test_tool._player_state_warnings),
            ),
            patch.object(
                dayz_test_tool,
                "_script_log_for_server_rpt",
                lookup_spy.wrap(dayz_test_tool._script_log_for_server_rpt),
            ),
            patch.object(
                dayz_test_tool,
                "_start_role_roots",
                lambda: {"server": "_server", "client": "_client"},
            ),
            patch.object(
                dayz_test_tool, "_close_project_policy", lambda run: object()
            ),
            patch.object(
                dayz_test_tool, "_profiles_match_policy", lambda policy, run: True
            ),
            patch.object(
                dayz_test_tool,
                "_close_role_folder",
                lambda policy, role, roots, run: str(
                    self.root / f"_{role}" / "profiles"
                ),
            ),
        ):
            result = await dayz_test_tool.execute_dayz_test_close(
                runtime, _RUN_ID, graceful_timeout_s=30
            )

        warning_spy.assert_off_loop(self)
        lookup_spy.assert_off_loop(self)
        self.assertTrue(result["graceful"])
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result.get("warnings"), [dayz_test_tool._PLAYER_STATE_NOT_SAVED]
        )


if __name__ == "__main__":
    unittest.main()
