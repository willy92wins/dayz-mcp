"""LFHeli PR A, third oracle: the residual races of review round 2 and its P2 findings.

Written before the fix. On Windows a folder opened without FILE_SHARE_DELETE cannot
be renamed or deleted, and neither can any folder above it (measured on this PC on
2026-11-30: rename of the held folder -> sharing violation 32, rename of its parent
-> access denied 5; files inside can still be created and replaced). profile_file
holds the folder it works in for the whole operation, so:
- a folder swapped for a junction and swapped back around os.scandir (ABA) never
  makes a list return names from outside;
- a folder swapped for a junction with the temporary file moved along never makes a
  write overwrite a file outside;
- a path segment shaped like an NTFS 8.3 short name ("~" then a digit) is bad_args,
  so a denied file created during a write cannot be reached through its short name;
- the temporary file check fails closed when its real path cannot be read;
- a write whose target disappears right after the rename (the game consumed it)
  still succeeds;
- OSError from Path.is_file / Path.is_dir, a short os.write, a lone surrogate in the
  content and a non-string control side all end as ToolError/AdapterError;
- off Windows every mode is refused with platform_unsupported (no folder hold there).
"""

from __future__ import annotations

import copy
import importlib
import os
import pathlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import tempfile
from types import SimpleNamespace

from dayz_mcp import dayz_test_tool, log_tail, server  # noqa: E402
from dayz_mcp.server import ToolError  # noqa: E402
from tests.test_lfheli_a_adapters import LFHELI, _doc, _run, _Runtime  # noqa: E402
from tests.test_lfheli_a_hardening import OUTSIDE_ORIGINAL, OUTSIDE_SECRET, _short_name  # noqa: E402

WINDOWS = sys.platform == "win32"


def _ma():
    return importlib.import_module("dayz_mcp.mod_adapters")


class _RestoringScandir:
    """os.scandir result that puts the swapped folder back once it is consumed or closed."""

    def __init__(self, inner, restore) -> None:
        self._inner = inner
        self._restore = restore

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._inner)
        except StopIteration:
            self._restore()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        try:
            self._inner.close()
        finally:
            self._restore()


class ProfileFileHoldTest(unittest.IsolatedAsyncioTestCase):
    """The same fixture as the hardening oracle: a temporary profile, a leased run and an outside folder."""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.run = _run(self.root)
        self.runtime = _Runtime(self.run)
        self.profile = Path(self.run["profiles"])
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "secret.json").write_text(OUTSIDE_SECRET, encoding="utf-8")
        self.junctions: list[Path] = []

        def _folder(policy, role, _roots, run=None):
            side = "_client" if role in {"client", "offline"} else "_server"
            return str(Path(policy.dev_root) / side / "profiles")

        self._patches = [
            patch.object(dayz_test_tool, "_close_project_policy", return_value=SimpleNamespace(dev_root=str(self.root))),
            patch.object(dayz_test_tool, "_start_role_roots", return_value={"server": "_server", "client": "_client"}),
            patch.object(dayz_test_tool, "_close_role_folder", side_effect=_folder),
        ]
        for item in self._patches:
            item.start()

    async def asyncTearDown(self) -> None:
        for item in reversed(self._patches):
            item.stop()
        for link in self.junctions:
            try:
                os.rmdir(link)
            except OSError:
                pass
        self._tmp.cleanup()

    async def call(self, mode: str, path: str, content: object = None, *, runtime=None, config=None) -> dict:
        return await server.execute_profile_file(
            runtime or self.runtime, mode=mode, path=path, content=content, config=config
        )

    async def refused(self, pattern: str, mode: str, path: str, content: object = None, **kwargs) -> str:
        with self.assertRaises(ToolError) as raised:
            await self.call(mode, path, content, **kwargs)
        message = str(raised.exception)
        self.assertRegex(message, pattern)
        return message

    def put(self, relative: str, data: str = "{}") -> Path:
        target = self.profile.joinpath(*relative.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode("utf-8"))
        return target

    def junction(self, link: Path, target: Path) -> None:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        self.junctions.append(link)

    def swap_for_junction(self, folder: Path) -> str:
        """As in the hardening oracle: "swapped", or "refused" when the call holds the folder."""
        try:
            os.rename(folder, folder.with_name(folder.name + "_moved"))
        except PermissionError:
            return "refused"
        self.junction(folder, self.outside)
        return "swapped"

    def restore_swap(self, folder: Path) -> None:
        moved = folder.with_name(folder.name + "_moved")
        if os.path.lexists(folder) and moved.exists():
            os.rmdir(folder)
            os.rename(moved, folder)

    # ------------------------------------------------------------- races

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_an_aba_swap_around_scandir_never_lists_outside(self) -> None:
        folder = self.profile / "LFHeli" / "crash"
        self.put("LFHeli/crash/5_6_7_8.json", '{"ok": 1}')
        (self.outside / "1_2_3_4.json").write_text(OUTSIDE_ORIGINAL, encoding="utf-8")
        real_scandir = os.scandir
        swapped: list[str] = []

        def aba_scandir(path=".", *args, **kwargs):
            if swapped:
                return real_scandir(path, *args, **kwargs)
            swapped.append(self.swap_for_junction(folder))
            return _RestoringScandir(real_scandir(path, *args, **kwargs), lambda: self.restore_swap(folder))

        message = ""
        with patch.object(os, "scandir", side_effect=aba_scandir):
            try:
                listed = await self.call("list", "LFHeli/crash")
            except ToolError as error:
                listed = None
                message = str(error)
        self.restore_swap(folder)
        self.assertTrue(swapped, "the list never called os.scandir")
        if listed is not None:
            self.assertEqual([item["path"] for item in listed["files"]], ["LFHeli/crash/5_6_7_8.json"])
        self.assertNotIn("1_2_3_4", message)
        self.assertNotIn("secret", message)

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_a_swap_with_the_temporary_file_moved_never_overwrites_outside(self) -> None:
        folder = self.profile / "LFHeli" / "crash"
        folder.mkdir(parents=True)
        (self.outside / "1_2_3_4.json").write_text(OUTSIDE_ORIGINAL, encoding="utf-8")
        real_replace = os.replace
        swapped: list[str] = []

        def moving_replace(source, destination, *args, **kwargs):
            if not swapped:
                outcome = self.swap_for_junction(folder)
                swapped.append(outcome)
                if outcome == "swapped":
                    moved = folder.with_name(folder.name + "_moved") / Path(source).name
                    if moved.exists():
                        os.rename(moved, self.outside / Path(source).name)
            return real_replace(source, destination, *args, **kwargs)

        with patch.object(os, "replace", side_effect=moving_replace):
            try:
                result = await self.call("write", "LFHeli/crash/1_2_3_4.json", '{"Crashed": true}')
            except ToolError:
                result = None
        self.assertTrue(swapped, "the write never renamed its temporary file with os.replace")
        self.assertEqual((self.outside / "1_2_3_4.json").read_text(encoding="utf-8"), OUTSIDE_ORIGINAL)
        if swapped == ["refused"]:
            self.assertIsNotNone(result)
            self.assertEqual((folder / "1_2_3_4.json").read_text(encoding="utf-8"), '{"Crashed": true}')

    async def test_short_name_shaped_segments_are_bad_args(self) -> None:
        before = sorted(os.listdir(self.profile))
        for mode, path, content in (
            ("read", "LFHeli/crash/1_2_3_~1.JSO", None),
            ("write", "LFHeli/crash/1_2_3_~1.JSO", "{}"),
            ("write", "LFHELI~1/force_crash", "1"),
            ("list", "LFHELI~1/crash", None),
            ("list", "LFHeli/CRASH~2", None),
        ):
            with self.subTest(mode=mode, path=path):
                await self.refused("bad_args", mode, path, content)
        self.assertEqual(sorted(os.listdir(self.profile)), before)

    @unittest.skipUnless(WINDOWS, "8.3 short names are an NTFS feature")
    async def test_a_denied_file_created_during_a_write_is_never_overwritten(self) -> None:
        probe = self.put("Mod/admin_keys_probe.cfg", "probe")
        if _short_name(probe) == probe.name:
            self.skipTest("this volume does not generate 8.3 short names")
        probe.unlink()
        mod = copy.deepcopy(LFHELI)
        mod["types"] = ["Mod_Vehicle"]
        mod["profile_paths"] = {"read": ["Mod/*.cfg"], "write": ["Mod/*.cfg"], "deny": ["Mod/admin_keys.cfg"]}
        admin = self.profile / "Mod" / "admin_keys.cfg"
        real_replace = os.replace

        def creating_replace(source, destination, *args, **kwargs):
            if not admin.exists():
                admin.write_text("ADMINKEY", encoding="utf-8")
            return real_replace(source, destination, *args, **kwargs)

        with patch.object(_ma(), "load_adapters", return_value={"mod": mod}), patch.object(
            os, "replace", side_effect=creating_replace
        ):
            with self.assertRaises(ToolError):
                await self.call("write", "Mod/ADMIN_~1.CFG", "OVERWRITTEN")
        if admin.exists():
            self.assertEqual(admin.read_text(encoding="utf-8"), "ADMINKEY")

    # ------------------------------------------------- fail-closed details

    async def test_an_unreadable_temporary_path_fails_closed(self) -> None:
        (self.profile / "LFHeli" / "crash").mkdir(parents=True)

        def unreadable(_handle):
            raise log_tail.LogTailError("log_unavailable")

        with patch.object(server, "_final_handle_path", side_effect=unreadable):
            await self.refused("profile_io_error|escapes the profile", "write", "LFHeli/crash/1_2_3_4.json", "{}")
        self.assertEqual(os.listdir(self.profile / "LFHeli" / "crash"), [])

    async def test_a_target_consumed_right_after_the_rename_still_succeeds(self) -> None:
        real_replace = os.replace

        def consuming_replace(source, destination, *args, **kwargs):
            real_replace(source, destination, *args, **kwargs)
            os.remove(destination)

        with patch.object(os, "replace", side_effect=consuming_replace):
            result = await self.call("write", "LFHeli/force_crash", "1")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["bytes"], 1)
        self.assertFalse((self.profile / "LFHeli" / "force_crash").exists())

    async def test_os_errors_from_path_checks_are_tool_errors(self) -> None:
        self.put("LFHeli/crash/1_2_3_4.json", "{}")

        def denied(self_path, *args, **kwargs):
            raise PermissionError(13, "Access is denied", str(self_path))

        for mode, path, content in (
            ("read", "LFHeli/crash/1_2_3_4.json", None),
            ("write", "LFHeli/crash/1_2_3_4.json", '{"a": 1}'),
            ("list", "LFHeli/crash", None),
        ):
            with self.subTest(mode=mode):
                with patch.object(pathlib.Path, "is_file", denied), patch.object(pathlib.Path, "is_dir", denied):
                    try:
                        await self.call(mode, path, content)
                    except ToolError:
                        pass

    async def test_a_short_os_write_still_writes_everything(self) -> None:
        payload = '{"Crashed": true, "pad": "' + "x" * 64 + '"}'
        real_write = os.write

        def one_byte(fd, data):
            return real_write(fd, bytes(data[:1]))

        with patch.object(os, "write", side_effect=one_byte):
            result = await self.call("write", "LFHeli/crash/1_2_3_4.json", payload)
        self.assertEqual(result["bytes"], len(payload.encode("utf-8")))
        self.assertEqual((self.profile / "LFHeli" / "crash" / "1_2_3_4.json").read_text(encoding="utf-8"), payload)

    async def test_a_lone_surrogate_is_bad_args(self) -> None:
        await self.refused("bad_args", "write", "LFHeli/force_crash", "\ud800")
        self.assertFalse((self.profile / "LFHeli").exists())

    async def test_other_platforms_are_refused(self) -> None:
        self.put("LFHeli/crash/1_2_3_4.json", "{}")
        for mode, path, content in (
            ("read", "LFHeli/crash/1_2_3_4.json", None),
            ("write", "LFHeli/force_crash", "1"),
            ("list", "LFHeli/crash", None),
        ):
            with self.subTest(mode=mode), patch.object(sys, "platform", "linux"):
                await self.refused("platform_unsupported", mode, path, content)
        self.assertFalse((self.profile / "LFHeli" / "force_crash").exists())


class AdapterSideTest(unittest.TestCase):
    def test_a_control_side_must_be_a_string(self) -> None:
        ma = _ma()
        for side in ([], {}, 1, None):
            with self.subTest(side=side):
                with self.assertRaises(ma.AdapterError):
                    ma.parse_adapter(
                        _doc(controls={"t": {"setter": "SetT", "min": 0, "max": 1, "side": side}}), source="fixture"
                    )


if __name__ == "__main__":
    unittest.main()
