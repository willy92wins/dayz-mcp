"""LFHeli PR A, second oracle: the review findings on profile_file and mod_adapters.

Written before the fix, on top of tests/test_lfheli_a_adapters.py (whose helpers it
reuses). It pins:
- a file reached through a hard link is neither read nor listed, and a write never
  changes the file at the other end of the link;
- read refuses a junction or link anywhere in the path, as write and list do;
- the allow and deny decision is also taken on the real on-disk names (an NTFS 8.3
  short name cannot reach a denied or unlisted file);
- an ordinary OS failure (a file held open by another process) is profile_io_error,
  not an escape;
- cleanup only removes what the call itself created;
- a folder swapped for a junction during a write or a list never makes the call
  write, overwrite or list anything outside the profile;
- the serving live profile is checked again on every call, and an unknown one is
  refused even outside client mode;
- parse_adapter refuses unhashable values, dotted names, non-identifier class and
  type names, an equivalent deny/write pair, bad control bounds and malformed glob
  segments; matching folds case one character to one character.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from dayz_mcp import dayz_test_tool, server  # noqa: E402
from dayz_mcp.server import ServerConfig, ToolError  # noqa: E402
from tests.test_lfheli_a_adapters import LFHELI, _doc, _run, _Runtime  # noqa: E402

WINDOWS = sys.platform == "win32"
OUTSIDE_SECRET = '{"secret": 1}'
OUTSIDE_ORIGINAL = "OUTSIDE-ORIGINAL"


def _ma():
    return importlib.import_module("dayz_mcp.mod_adapters")


def _short_name(path: Path) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetShortPathNameW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(1024)
    if kernel32.GetShortPathNameW(str(path), buffer, 1024) == 0:
        return path.name
    return Path(buffer.value).name


class _ExclusiveHandle:
    """Hold a file open with no sharing, as a game that keeps it open would."""

    def __init__(self, path: Path) -> None:
        import ctypes
        from ctypes import wintypes

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = self._kernel32.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = create(str(path), 0x80000000, 0, None, 3, 0x80, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            raise OSError(ctypes.get_last_error(), "CreateFileW failed", str(path))
        self._handle = handle

    def close(self) -> None:
        if self._handle is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


class _KnownNormalThenLive(_Runtime):
    """A client that learned a normal serving profile from an earlier daemon."""

    def __init__(self, run: dict) -> None:
        super().__init__(run, live=None)
        self._serving_live_profile = False
        self.probes = 0

    async def probe_serving_live_profile_no_spawn(self, timeout_s: float = 0.0) -> bool:
        self.probes += 1
        self._serving_live_profile = True
        return True


class ProfileFileHardeningTest(unittest.IsolatedAsyncioTestCase):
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
        """Move a profile folder aside and put a junction to the outside folder in its place.

        Returns "swapped", or "refused" when the folder cannot be renamed because the
        call under test holds it open (the Windows sharing rules then forbid the rename).
        """
        try:
            os.rename(folder, folder.with_name(folder.name + "_moved"))
        except PermissionError:
            return "refused"
        self.junction(folder, self.outside)
        return "swapped"

    def link_or_skip(self, source: Path, link: Path) -> None:
        try:
            os.link(source, link)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"hard links unavailable here: {error}")

    def outside_files(self) -> dict[str, str]:
        return {path.name: path.read_text(encoding="utf-8") for path in sorted(self.outside.iterdir())}

    # ------------------------------------------------------------ hard links

    async def test_a_hard_link_to_an_outside_file_is_not_read_or_listed(self) -> None:
        self.put("LFHeli/crash/5_6_7_8.json", '{"ok": 1}')
        self.link_or_skip(self.outside / "secret.json", self.profile / "LFHeli" / "crash" / "1_2_3_4.json")
        message = await self.refused("escapes the profile", "read", "LFHeli/crash/1_2_3_4.json")
        self.assertNotIn("secret", message.replace("secret.json", ""))
        listed = await self.call("list", "LFHeli/crash")
        self.assertEqual([item["path"] for item in listed["files"]], ["LFHeli/crash/5_6_7_8.json"])
        try:
            await self.call("write", "LFHeli/crash/1_2_3_4.json", '{"Crashed": true}')
        except ToolError:
            pass
        self.assertEqual(self.outside_files(), {"secret.json": OUTSIDE_SECRET})

    async def test_a_hard_link_inside_the_profile_does_not_reach_a_denied_file(self) -> None:
        denied = self.put("LFHeli/crash/0_0_0_0.json", "SENTINEL")
        self.link_or_skip(denied, self.profile / "LFHeli" / "crash" / "5_6_7_8.json")
        message = await self.refused("escapes the profile|path_not_allowed", "read", "LFHeli/crash/5_6_7_8.json")
        self.assertNotIn("SENTINEL", message)

    # ------------------------------------------------- links and real names

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_a_junction_inside_the_profile_cannot_alias_another_folder(self) -> None:
        hidden = self.put("LFHeli/hidden/1_2_3_4.json", "HIDDEN")
        self.junction(self.profile / "LFHeli" / "crash", self.profile / "LFHeli" / "hidden")
        message = await self.refused("escapes the profile|path_not_allowed", "read", "LFHeli/crash/1_2_3_4.json")
        self.assertNotIn("HIDDEN", message)
        await self.refused("escapes the profile|path_not_allowed", "list", "LFHeli/crash")
        await self.refused("escapes the profile|path_not_allowed", "write", "LFHeli/crash/1_2_3_4.json", "{}")
        self.assertEqual(hidden.read_text(encoding="utf-8"), "HIDDEN")

    @unittest.skipUnless(WINDOWS, "8.3 short names are an NTFS feature")
    async def test_a_short_name_cannot_reach_a_denied_or_unlisted_file(self) -> None:
        mod = copy.deepcopy(LFHELI)
        mod["types"] = ["Mod_Vehicle"]
        mod["profile_paths"] = {"read": ["Mod/*.cfg"], "write": ["Mod/*.cfg"], "deny": ["Mod/admin_keys.cfg"]}
        admin = self.put("Mod/admin_keys.cfg", "ADMINKEY")
        backup = self.put("Mod/secret.cfg_bak", "BAKSECRET")
        self.put("Mod/notes.cfg", "NOTES")
        admin_short = _short_name(admin)
        backup_short = _short_name(backup)
        if admin_short == admin.name or backup_short == backup.name:
            self.skipTest("this volume does not generate 8.3 short names")
        with patch.object(_ma(), "load_adapters", return_value={"mod": mod}):
            # Positive control: the custom adapter is the one in force.
            notes = await self.call("read", "Mod/notes.cfg")
            self.assertEqual(notes["content"], "NOTES")
            for short in (admin_short, backup_short):
                with self.subTest(short=short):
                    # bad_args: the hold oracle refuses short-name-shaped segments up front.
                    message = await self.refused("bad_args|path_not_allowed|escapes the profile", "read", "Mod/" + short)
                    self.assertNotIn("ADMINKEY", message)
                    self.assertNotIn("BAKSECRET", message)
            await self.refused("bad_args|path_not_allowed|escapes the profile", "write", "Mod/" + admin_short, "OVERWRITTEN")
            listed = await self.call("list", "Mod")
        self.assertEqual([item["path"] for item in listed["files"]], ["Mod/notes.cfg"])
        self.assertEqual(admin.read_text(encoding="utf-8"), "ADMINKEY")
        self.assertEqual(backup.read_text(encoding="utf-8"), "BAKSECRET")

    # ------------------------------------------------------- error mapping

    @unittest.skipUnless(WINDOWS, "share-mode locks are a Windows behaviour")
    async def test_a_file_held_open_by_another_process_is_profile_io_error(self) -> None:
        target = self.put("LFHeli/crash/1_2_3_4.json", "{}")
        lock = _ExclusiveHandle(target)
        try:
            for mode, content in (("read", None), ("write", '{"Crashed": true}')):
                with self.subTest(mode=mode):
                    message = await self.refused("profile_io_error", mode, "LFHeli/crash/1_2_3_4.json", content)
                    self.assertNotIn("escapes the profile", message)
                    self.assertNotIn("bad_args", message)
        finally:
            lock.close()
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")
        self.assertEqual(sorted(os.listdir(target.parent)), ["1_2_3_4.json"], "a temporary file was left behind")

    # ------------------------------------------------------------- cleanup

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_cleanup_keeps_a_folder_this_call_did_not_create(self) -> None:
        real_mkdir = os.mkdir
        raced: list[Path] = []

        def racing_mkdir(path, *args, **kwargs):
            candidate = Path(path)
            if candidate.name == "crash":
                # Another process creates "crash" first, as a junction.
                self.junction(candidate, self.outside)
                raced.append(candidate)
                raise FileExistsError(17, "Cannot create a file when that file already exists", str(candidate))
            return real_mkdir(path, *args, **kwargs)

        with patch.object(os, "mkdir", side_effect=racing_mkdir):
            await self.refused("escapes the profile", "write", "LFHeli/crash/1_2_3_4.json", "{}")
        self.assertTrue(raced, "the write never asked for the crash folder")
        self.assertTrue(os.path.lexists(self.profile / "LFHeli" / "crash"), "cleanup removed a folder it did not create")
        self.assertEqual(self.outside_files(), {"secret.json": OUTSIDE_SECRET})

    # ------------------------------------------------- swaps during a call

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_a_swap_before_the_temporary_file_never_writes_outside(self) -> None:
        (self.profile / "LFHeli" / "crash").mkdir(parents=True)
        (self.outside / "1_2_3_4.json").write_text(OUTSIDE_ORIGINAL, encoding="utf-8")
        real_mkstemp = tempfile.mkstemp
        swapped: list[str] = []

        def swapping_mkstemp(*args, **kwargs):
            if not swapped:
                swapped.append(self.swap_for_junction(self.profile / "LFHeli" / "crash"))
            return real_mkstemp(*args, **kwargs)

        with patch.object(tempfile, "mkstemp", side_effect=swapping_mkstemp):
            await self.assert_write_survives_the_swap(swapped)
        self.assertTrue(swapped, "the write never created its temporary file through tempfile.mkstemp")
        self.assertEqual(self.outside_files(), {"1_2_3_4.json": OUTSIDE_ORIGINAL, "secret.json": OUTSIDE_SECRET})

    async def assert_write_survives_the_swap(self, swapped: list[str]) -> None:
        """Either the swap happened and the write is refused, or the call held the
        folder so the swap was refused and the write landed inside the profile."""
        try:
            result = await self.call("write", "LFHeli/crash/1_2_3_4.json", '{"Crashed": true}')
        except ToolError:
            result = None
        if swapped == ["refused"]:
            self.assertIsNotNone(result, "the swap was refused, so the write should have succeeded")
            written = self.profile / "LFHeli" / "crash" / "1_2_3_4.json"
            self.assertEqual(written.read_text(encoding="utf-8"), '{"Crashed": true}')
        else:
            self.assertIsNone(result, "a write whose folder was swapped must be refused")

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_a_swap_before_the_rename_never_writes_outside(self) -> None:
        (self.profile / "LFHeli" / "crash").mkdir(parents=True)
        (self.outside / "1_2_3_4.json").write_text(OUTSIDE_ORIGINAL, encoding="utf-8")
        real_replace = os.replace
        swapped: list[str] = []

        def swapping_replace(source, destination, *args, **kwargs):
            if not swapped:
                swapped.append(self.swap_for_junction(self.profile / "LFHeli" / "crash"))
            return real_replace(source, destination, *args, **kwargs)

        with patch.object(os, "replace", side_effect=swapping_replace):
            await self.assert_write_survives_the_swap(swapped)
        self.assertTrue(swapped, "the write never renamed its temporary file with os.replace")
        self.assertEqual(self.outside_files(), {"1_2_3_4.json": OUTSIDE_ORIGINAL, "secret.json": OUTSIDE_SECRET})

    @unittest.skipUnless(WINDOWS, "directory junctions are Windows-only")
    async def test_a_swap_during_a_list_is_refused(self) -> None:
        self.put("LFHeli/crash/5_6_7_8.json", '{"ok": 1}')
        (self.outside / "1_2_3_4.json").write_text(OUTSIDE_ORIGINAL, encoding="utf-8")
        real_scandir = os.scandir
        swapped: list[str] = []

        def swapping_scandir(path=".", *args, **kwargs):
            if not swapped:
                swapped.append(self.swap_for_junction(self.profile / "LFHeli" / "crash"))
            return real_scandir(path, *args, **kwargs)

        message = ""
        with patch.object(os, "scandir", side_effect=swapping_scandir):
            try:
                listed = await self.call("list", "LFHeli/crash")
            except ToolError as error:
                listed = None
                message = str(error)
        self.assertTrue(swapped, "the list never called os.scandir")
        if swapped == ["refused"]:
            self.assertIsNotNone(listed, "the swap was refused, so the list should have succeeded")
            self.assertEqual([item["path"] for item in listed["files"]], ["LFHeli/crash/5_6_7_8.json"])
        else:
            self.assertIsNone(listed, "a list whose folder was swapped must be refused")
            self.assertIn("escapes the profile", message)
            self.assertNotIn("1_2_3_4", message)
            self.assertNotIn("secret", message)

    # ------------------------------------------------------- live profile

    async def test_the_serving_profile_is_checked_again_on_every_call(self) -> None:
        client = ServerConfig(mode="client", key="offline-test", client_platform="codex", log_sink=lambda _m: None)
        stale = _KnownNormalThenLive(self.run)
        await self.refused("live_profile_refused", "write", "LFHeli/force_crash", "1", runtime=stale, config=client)
        self.assertGreaterEqual(stale.probes, 1)
        unknown = _Runtime(self.run, live=None)
        await self.refused("live_profile_refused", "write", "LFHeli/force_crash", "1", runtime=unknown)
        self.assertFalse((self.profile / "LFHeli" / "force_crash").exists())


class AdapterHardeningTest(unittest.TestCase):
    def test_parse_adapter_refuses_more_malformed_documents(self) -> None:
        ma = _ma()
        paths = LFHELI["profile_paths"]
        state = LFHELI["fields"]["state"]
        cases = [
            ("unhashable family", _doc(family=[])),
            ("unhashable field type", _doc(fields={"rotor": {"var": "m_RotorSpin", "type": {}}})),
            ("list field type", _doc(fields={"rotor": {"var": "m_RotorSpin", "type": ["float"]}})),
            ("dotted field name", _doc(fields={"m_Inputs.pitch": {"var": "m_Pitch", "type": "float"}})),
            ("dotted control name", _doc(controls={"a.b": {"setter": "SetA", "min": 0, "max": 1, "side": "server"}})),
            ("dotted enum label", _doc(fields={"state": {**state, "enum": {"A.B": 1}}})),
            ("dotted class", _doc(classes=["LFHeli.Base"])),
            ("type with a space", _doc(types=["LFHeli OH1"])),
            (
                "deny equal to a write in another spelling",
                _doc(profile_paths={**paths, "deny": ["LFHeli\\force_crash"]}),
            ),
            ("infinite control bound", _doc(controls={"t": {"setter": "SetT", "min": -math.inf, "max": 1, "side": "server"}})),
            ("control bounds inverted", _doc(controls={"t": {"setter": "SetT", "min": 5, "max": 1, "side": "server"}})),
            ("control side outside server/owner", _doc(controls={"t": {"setter": "SetT", "min": 0, "max": 1, "side": "x"}})),
            ("glob with a trailing space", _doc(profile_paths={**paths, "deny": ["LFHeli/crash/0_0_0_0.json "]})),
            ("glob segment with a leading space", _doc(profile_paths={**paths, "read": ["LFHeli/ crash/*.json"]})),
            ("glob segment with a trailing dot", _doc(profile_paths={**paths, "read": ["LFHeli/crash./*.json"]})),
            ("glob with a control character", _doc(profile_paths={**paths, "read": ["LFHeli/\x01.json"]})),
        ]
        for name, document in cases:
            with self.subTest(case=name):
                with self.assertRaises(ma.AdapterError):
                    ma.parse_adapter(document, source="fixture")
        self.assertEqual(ma.parse_adapter(_doc(), source="fixture"), LFHELI)

    def test_matching_folds_case_one_character_to_one(self) -> None:
        ma = _ma()
        custom = {"m": _doc(types=["M_Vehicle"], profile_paths={"read": ["Mod/paß.json", "Mod/pass.json"], "write": [], "deny": ["Mod/paß.json"]})}
        self.assertTrue(ma.profile_path_allowed("Mod/PASS.json", "read", custom))
        self.assertFalse(ma.profile_path_allowed("Mod/paß.json", "read", custom))
        only_eszett = {"m": _doc(types=["M_Vehicle"], profile_paths={"read": ["Mod/paß.json"], "write": [], "deny": []})}
        self.assertFalse(ma.profile_path_allowed("Mod/pass.json", "read", only_eszett))


if __name__ == "__main__":
    unittest.main()
