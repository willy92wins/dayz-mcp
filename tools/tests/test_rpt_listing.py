"""Tests for the RPT folder listing: its result and the thread it runs on."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import unittest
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

    def __init__(self, entry, error, asked: list[str] | None = None) -> None:
        self._entry = entry
        self._error = error
        self._asked = asked

    def __getattr__(self, name):
        return getattr(self._entry, name)

    def is_file(self) -> bool:
        if self._asked is not None:
            self._asked.append(self._entry.name)
        raise self._error


class _ScandirDouble:
    """Scandir iterator double, usable as context manager and iterator."""

    def __init__(self, real, failing_name, error, asked: list[str] | None = None) -> None:
        self._real = real
        self._failing_name = failing_name
        self._error = error
        self._asked = asked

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
            return _UnreadableEntry(entry, self._error, self._asked)
        return entry


class RptListingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profiles = self.root / "profiles"
        self.profiles.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _touch(self, name: str) -> None:
        (self.profiles / name).write_text("x", encoding="utf-8")

    def _patch_failing_entry(self, name: str, error: Exception, asked=None):
        real_scandir = os.scandir

        def fake_scandir(path):
            return _ScandirDouble(real_scandir(path), name, error, asked)

        return patch.object(dayz_test_tool.os, "scandir", fake_scandir)

    def test_does_not_ask_the_disk_per_entry(self) -> None:
        for name in ("a.rpt", "b.RPT", "script.log", "notes.txt", "crash.mdmp"):
            self._touch(name)
        (self.profiles / "sub").mkdir()

        asked: list[str] = []
        real_is_file = Path.is_file
        real_path_stat = Path.stat
        real_os_stat = os.stat
        real_isfile = os.path.isfile

        def record_path_is_file(self_path, *args, **kwargs):
            asked.append(self_path.name)
            return real_is_file(self_path, *args, **kwargs)

        def record_path_stat(self_path, *args, **kwargs):
            asked.append(self_path.name)
            return real_path_stat(self_path, *args, **kwargs)

        def record_os_stat(path, *args, **kwargs):
            asked.append(os.path.basename(os.fspath(path)))
            return real_os_stat(path, *args, **kwargs)

        def record_isfile(path):
            asked.append(os.path.basename(os.fspath(path)))
            return real_isfile(path)

        with (
            patch.object(Path, "is_file", record_path_is_file),
            patch.object(Path, "stat", record_path_stat),
            patch.object(os, "stat", record_os_stat),
            patch.object(os.path, "isfile", record_isfile),
        ):
            result = dayz_test_tool._list_rpt_files(self.profiles)

        assert result is not None
        self.assertEqual(
            asked,
            [],
            "asked the disk about: " + ", ".join(sorted(asked)),
        )
        self.assertEqual(
            sorted(item.name for item in result),
            ["a.rpt", "b.RPT"],
        )

    def test_matches_the_previous_result_and_order(self) -> None:
        for name in (
            "a.rpt",
            "B.RPT",
            "c.Rpt",
            "f.x.rpt",
            "e .rpt",
            "x.rpt.bak",
            ".rpt",
            "..rpt",
            "rpt",
            "noext",
            "notes.txt",
            "d.log",
        ):
            self._touch(name)
        (self.profiles / "dir.rpt").mkdir()

        def previous_form(profiles_dir: Path) -> list[Path] | None:
            try:
                return [
                    item
                    for item in profiles_dir.iterdir()
                    if item.is_file() and item.suffix.casefold() == ".rpt"
                ]
            except OSError:
                return None

        expected = previous_form(self.profiles)
        result = dayz_test_tool._list_rpt_files(self.profiles)

        self.assertEqual(result, expected)

        assert result is not None
        found = [item.name for item in result]
        for safe_name in ("a.rpt", "B.RPT", "c.Rpt", "f.x.rpt", "e .rpt"):
            self.assertIn(safe_name, found)
        for excluded in ("dir.rpt", "x.rpt.bak", ".rpt"):
            self.assertNotIn(excluded, found)

    def test_unreadable_entry_is_skipped_and_rest_kept(self) -> None:
        for name in ("a.rpt", "bad.rpt", "z.rpt"):
            self._touch(name)

        with self._patch_failing_entry("bad.rpt", PermissionError("denied")):
            result = dayz_test_tool._list_rpt_files(self.profiles)

        assert result is not None
        self.assertEqual(
            sorted(item.name for item in result),
            ["a.rpt", "z.rpt"],
        )

    def test_unreadable_non_rpt_entry_is_not_asked(self) -> None:
        self._touch("a.rpt")
        self._touch("notes.txt")
        asked: list[str] = []

        with self._patch_failing_entry("notes.txt", PermissionError("denied"), asked):
            result = dayz_test_tool._list_rpt_files(self.profiles)

        assert result is not None
        self.assertEqual(asked, [])
        self.assertEqual([item.name for item in result], ["a.rpt"])

    def test_folder_that_cannot_be_listed_returns_none(self) -> None:
        with self.subTest("missing folder"):
            self.assertIsNone(
                dayz_test_tool._list_rpt_files(self.root / "absent")
            )

        file_in_place = self.root / "not_a_dir"
        file_in_place.write_text("x", encoding="utf-8")
        with self.subTest("file in place of folder"):
            self.assertIsNone(dayz_test_tool._list_rpt_files(file_in_place))

        self._touch("a.rpt")

        with self.subTest("scandir raises PermissionError"):
            def deny(path):
                raise PermissionError("denied")

            with patch.object(dayz_test_tool.os, "scandir", deny):
                self.assertIsNone(dayz_test_tool._list_rpt_files(self.profiles))

        with self.subTest("iteration fails after one entry"):
            real_scandir = os.scandir

            class _FailsAfterOne:
                def __init__(self, real) -> None:
                    self._real = real
                    self._yielded = False

                def __enter__(self):
                    self._real.__enter__()
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return self._real.__exit__(exc_type, exc, tb)

                def __iter__(self):
                    return self

                def __next__(self):
                    if self._yielded:
                        raise PermissionError("failed mid walk")
                    self._yielded = True
                    return next(self._real)

            with patch.object(
                dayz_test_tool.os,
                "scandir",
                lambda path: _FailsAfterOne(real_scandir(path)),
            ):
                self.assertIsNone(dayz_test_tool._list_rpt_files(self.profiles))

    def test_real_symlinks(self) -> None:
        self._touch("real.rpt")
        (self.profiles / "subdir").mkdir()
        try:
            os.symlink("real.rpt", self.profiles / "link.rpt")
            os.symlink("missing.txt", self.profiles / "broken.rpt")
            os.symlink("self.rpt", self.profiles / "self.rpt")
            os.symlink(
                "subdir",
                self.profiles / "dirlink.rpt",
                target_is_directory=True,
            )
        except OSError as error:
            self.skipTest(f"cannot create symlinks here: {error}")

        result = dayz_test_tool._list_rpt_files(self.profiles)

        assert result is not None
        self.assertEqual(
            sorted(item.name for item in result),
            ["link.rpt", "real.rpt"],
        )


_RUN_ID = "rpt-listing-run"


class _FakeBootClock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def now(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


class _CloseRuntimeDouble:
    """Minimal runtime for execute_dayz_test_close with scripted status answers."""

    def __init__(self, statuses: list[dict[str, object]]) -> None:
        self.active_lease_token = "held-lease"
        self.statuses = statuses
        self.status_calls = 0
        self.reap_calls = 0

    async def lifecycle_status(self) -> dict[str, object]:
        index = min(self.status_calls, len(self.statuses) - 1)
        self.status_calls += 1
        return self.statuses[index]

    async def lifecycle_close(self, run_id: str) -> dict[str, object]:
        return {
            "run_id": run_id,
            "server": {"pid": 1, "windows_found": 1, "windows_posted": 1},
        }

    async def lifecycle_reap(self, run_id: str) -> dict[str, object]:
        self.reap_calls += 1
        return {"ok": True, "run_id": run_id, "state": "EXITED"}


def _running_status(profiles: Path) -> dict[str, object]:
    return {
        "runs": [
            {
                "run_id": _RUN_ID,
                "state": "RUNNING",
                "profiles": str(profiles),
                "processes": [{"role": "server", "pid": 1}],
            }
        ],
        "retired_run_diagnostics": [],
    }


def _reaped_status() -> dict[str, object]:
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


class RptListingOffLoopTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profiles = self.root / "_server" / "profiles"
        self.profiles.mkdir(parents=True)
        self.rpt = self.profiles / "DayZDiag_x64_2026-01-01_00-00-00.RPT"
        self.rpt.write_text("boot\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _listing_spy(self, ends_at: int | None = None):
        """Note the thread of each listing; the RPT ends at listing ``ends_at``."""
        seen: list[int] = []
        real_list = dayz_test_tool._list_rpt_files
        loop = asyncio.get_running_loop()

        def wrapper(profiles_dir):
            seen.append(threading.get_ident())
            if len(seen) == ends_at:
                # Go on once the loop is free. An answer given without waiting
                # for this read is out by then, and does not know the RPT ended.
                free = threading.Event()
                loop.call_soon_threadsafe(free.set)
                free.wait(5.0)
                with self.rpt.open("ab") as handle:
                    handle.write(dayz_test_tool._TERMINATION_LINE_BYTES + b"\n")
            return real_list(profiles_dir)

        return seen, patch.object(dayz_test_tool, "_list_rpt_files", wrapper)

    def _assert_off_loop(self, seen: list[int]) -> None:
        self.assertTrue(seen, "no RPT listing was recorded")
        self.assertNotIn(threading.get_ident(), seen)

    async def test_server_boot_lists_off_the_event_loop(self) -> None:
        seen, spy = self._listing_spy()
        clock = _FakeBootClock()
        floor_s = time.time() + 3600.0
        policy = SimpleNamespace(dev_root=str(self.root))
        with (
            spy,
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
                floor_s=floor_s,
                server_wait_s=2,
            )
        self.assertIsNone(result)
        self._assert_off_loop(seen)
        # One listing per probe pass until the fake clock reaches the deadline.
        self.assertGreaterEqual(len(seen), 2)

    async def _close(self, *statuses: dict[str, object]) -> _CloseRuntimeDouble:
        """Close a run whose RPT ends just when the last of two reads starts."""
        runtime = _CloseRuntimeDouble(list(statuses))
        seen, spy = self._listing_spy(ends_at=4)
        with (
            spy,
            patch.object(
                dayz_test_tool, "_start_role_roots", lambda: {"server": "_server"}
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
                lambda policy, role, roots, run: str(self.profiles),
            ),
        ):
            result = await dayz_test_tool.execute_dayz_test_close(
                runtime, _RUN_ID, graceful_timeout_s=30
            )
        self._assert_off_loop(seen)
        # One listing to start watching, and two in each read: its own and the
        # one of _newest_rpt.
        self.assertEqual(len(seen), 5)
        # The end of the RPT counts only if the close waited for the last read.
        self.assertIs(result["graceful"], True)
        return runtime

    async def test_close_lists_off_the_event_loop_when_already_reaped(self) -> None:
        runtime = await self._close(_running_status(self.profiles), _reaped_status())
        self.assertEqual(runtime.reap_calls, 0)

    async def test_close_lists_off_the_event_loop_after_its_own_reap(self) -> None:
        running = _running_status(self.profiles)
        runtime = await self._close(running, running, _reaped_status())
        self.assertEqual(runtime.reap_calls, 1)


if __name__ == "__main__":
    unittest.main()
