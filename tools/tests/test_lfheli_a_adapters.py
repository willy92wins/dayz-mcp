"""LFHeli PR A: mod adapters, profile_file, entity_state thresholds, the
players_kinematics family of adapter types, and the dayz-test-run recipe.

Written as the oracle before the implementation. No socket, daemon, Steam or
DayZ process is used: profile_file runs against a temporary profile and a
simulated leased run, through the same seams as wait_for(file_matches)
(dayz_test_tool._close_project_policy, _start_role_roots, _close_role_folder).

Contract fixed here:
- dayz_mcp.mod_adapters: AdapterError (a ValueError whose message starts with
  "bad_adapter"), parse_adapter(data, source=...) -> plain dict,
  load_adapters(directory=None) -> {file stem: plain dict} (the packaged
  dayz_mcp/adapters by default, any invalid file fails the whole load),
  family_for_type(vehicle_type, adapters=None) -> str | None, and
  profile_path_allowed(relative, access, adapters=None) -> bool, where access
  is "read" or "write", globs match one path segment per segment ("*" never
  crosses "/"), matching ignores case and deny always wins.
- dayz_mcp.server: execute_profile_file(runtime, *, mode, path, content=None,
  config=None) and PROFILE_FILE_MAX_BYTES (== log_tail.MAX_TAIL_BYTES), plus the
  public profile_file tool (closed schema: mode, path, content).
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import math
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from dayz_mcp import dayz_test_tool, log_tail, players_kinematics, server  # noqa: E402
from dayz_mcp.server import ServerConfig, ToolError, build_app, execute_wait_for  # noqa: E402


ADAPTER_FILE = TOOLS_DIR / "dayz_mcp" / "adapters" / "lfheli.json"
SKILL_FILE = TOOLS_DIR / "dayz_mcp" / "skills" / "dayz-test-run" / "SKILL.md"

LFHELI_TYPES = [
    "LFHeli_Placeholder",
    "LFHeli_OH1",
    "LFHeli_HH60G",
    "LFHeli_HH60G_V18",
    "LFHeli_OH1_W",
]

# Extracted from willy92wins/LFHeli 0358a4c9 (V1, GA284). Only plain scalar
# members and getters: the m_Inputs axes are nested and stay out.
LFHELI = {
    "classes": ["LFHeli_Base"],
    "types": list(LFHELI_TYPES),
    "family": "aircraft",
    "fields": {
        "state": {
            "var": "m_State",
            "type": "int",
            "enum": {
                "PARKED": 0,
                "SPOOLING": 1,
                "GROUND_READY": 2,
                "FLIGHT": 3,
                "EMERGENCY_RECOVERY": 4,
                "CRASHED": 5,
                "SPIKE": 6,
            },
        },
        "rotor": {"var": "m_RotorSpin", "type": "float"},
        "collective": {"var": "m_CollectiveNet", "type": "float"},
        "collective_level": {"var": "m_CollectiveLevel", "type": "int"},
        "recover_active": {"var": "m_RecoverActiveNet", "type": "bool"},
        "engine_on_synced": {"getter": "LFHeliEngineOnSynced", "type": "bool"},
        "store_crashed": {"var": "m_StoreCrashed", "type": "bool"},
        "agl": {"getter": "LFHeliHudAGL", "type": "float"},
        "vertical_speed": {"getter": "LFHeliHudVerticalSpeed", "type": "float"},
        "heading_deg": {"getter": "LFHeliHudHeadingDeg", "type": "float"},
        "ground_speed_kmh": {"getter": "LFHeliHudGroundSpeedKmh", "type": "float"},
        "fuel_fraction": {"getter": "LFHeliHudFuelFraction", "type": "float"},
    },
    "controls": {},
    "profile_paths": {
        "read": ["LFHeli/crash/*.json", "LFHeli/*.json"],
        "write": ["LFHeli/force_crash", "LFHeli/crash/*.json"],
        "deny": ["LFHeli/crash/0_0_0_0.json"],
    },
    "log_tags": [
        "[LFHELI-CRASH]",
        "[LFHELI-STORE]",
        "[LFHELI-IGNITION]",
        "[LFHELI-BOOT]",
        "[LFHELI-TUNING]",
    ],
}


def _ma():
    return importlib.import_module("dayz_mcp.mod_adapters")


def _doc(**changes: object) -> dict:
    doc = copy.deepcopy(LFHELI)
    doc.update(changes)
    return doc


# ---------------------------------------------------------------- adapters


class AdapterLoaderTest(unittest.TestCase):
    def test_packaged_lfheli_file_is_the_extracted_adapter(self) -> None:
        self.assertEqual(json.loads(ADAPTER_FILE.read_text(encoding="utf-8")), LFHELI)

    def test_load_adapters_returns_the_packaged_lfheli_as_plain_data(self) -> None:
        loaded = _ma().load_adapters()
        self.assertIn("lfheli", loaded)
        self.assertEqual(loaded["lfheli"], LFHELI)
        self.assertEqual(json.loads(json.dumps(loaded["lfheli"])), LFHELI)

    def test_parse_accepts_valid_variants(self) -> None:
        ma = _ma()
        variants = {
            "as_extracted": _doc(),
            "ground_family": _doc(family="ground"),
            "water_family": _doc(family="water"),
            "string_field": _doc(fields={"label": {"getter": "GetLabel", "type": "string"}}),
            "no_fields": _doc(fields={}),
            "with_control": _doc(
                controls={
                    "throttle": {"setter": "SetThrottle", "min": 0, "max": 1, "side": "server"}
                }
            ),
        }
        for name, doc in variants.items():
            with self.subTest(variant=name):
                self.assertEqual(ma.parse_adapter(copy.deepcopy(doc), source=name), doc)

    def test_parse_rejects_malformed_documents_with_a_clear_error(self) -> None:
        ma = _ma()
        rotor = LFHELI["fields"]["rotor"]
        paths = LFHELI["profile_paths"]
        cases = [
            ("unknown top-level key", _doc(extra=1), "extra"),
            ("unknown field key", _doc(fields={"rotor": {**rotor, "unit": "rpm"}}), "unit"),
            ("field without var or getter", _doc(fields={"rotor": {"type": "float"}}), "rotor"),
            (
                "field with var and getter",
                _doc(fields={"rotor": {"var": "m_RotorSpin", "getter": "GetRotor", "type": "float"}}),
                "rotor",
            ),
            ("field type outside the set", _doc(fields={"rotor": {"var": "m_RotorSpin", "type": "vector"}}), "vector"),
            (
                "nested var",
                _doc(fields={"pitch": {"var": "m_Inputs.m_CyclicPitch", "type": "float"}}),
                "m_Inputs.m_CyclicPitch",
            ),
            ("family outside the set", _doc(family="helicopter"), "helicopter"),
            ("missing family", {k: v for k, v in _doc().items() if k != "family"}, "family"),
            (
                "glob with ..",
                _doc(profile_paths={**paths, "read": ["LFHeli/../secrets.json"]}),
                "LFHeli/../secrets.json",
            ),
            (
                "absolute glob with a drive",
                _doc(profile_paths={**paths, "write": ["C:/LFHeli/force_crash"]}),
                "C:/LFHeli/force_crash",
            ),
            (
                "relative glob with a drive",
                _doc(profile_paths={**paths, "read": ["C:LFHeli/*.json"]}),
                "C:LFHeli/*.json",
            ),
            (
                "glob with a leading slash",
                _doc(profile_paths={**paths, "write": ["/LFHeli/force_crash"]}),
                "/LFHeli/force_crash",
            ),
            (
                "glob with a leading backslash",
                _doc(profile_paths={**paths, "read": ["\\LFHeli\\*.json"]}),
                "\\LFHeli\\*.json",
            ),
            (
                "deny identical to a write",
                _doc(profile_paths={**paths, "deny": ["LFHeli/force_crash"]}),
                "LFHeli/force_crash",
            ),
            ("unknown profile_paths key", _doc(profile_paths={**paths, "delete": []}), "delete"),
            (
                "control with a var",
                _doc(controls={"collective": {"var": "m_Collective", "min": -1, "max": 1, "side": "owner"}}),
                "collective",
            ),
        ]
        for name, doc, named in cases:
            with self.subTest(case=name):
                with self.assertRaises(ma.AdapterError) as raised:
                    ma.parse_adapter(doc, source="fixture")
                message = str(raised.exception)
                self.assertTrue(message.startswith("bad_adapter"), message)
                # A repr() of the offending value doubles its backslashes.
                self.assertIn(named, message.replace("\\\\", "\\"))
        self.assertTrue(issubclass(ma.AdapterError, ValueError))
        for not_a_document in ([], "lfheli", None, 3):
            with self.subTest(document=not_a_document):
                with self.assertRaises(ma.AdapterError):
                    ma.parse_adapter(not_a_document, source="fixture")

    def test_load_adapters_fails_closed_on_any_bad_file(self) -> None:
        ma = _ma()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "lfheli.json").write_text(json.dumps(LFHELI), encoding="utf-8")
            self.assertEqual(ma.load_adapters(folder), {"lfheli": LFHELI})
            (folder / "broken.json").write_text(json.dumps(_doc(extra=1)), encoding="utf-8")
            with self.assertRaises(ma.AdapterError) as raised:
                ma.load_adapters(folder)
            self.assertIn("broken", str(raised.exception))
            (folder / "broken.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(ma.AdapterError) as raised:
                ma.load_adapters(folder)
            self.assertIn("broken", str(raised.exception))

    def test_family_for_type(self) -> None:
        ma = _ma()
        for name in LFHELI_TYPES:
            with self.subTest(vehicle_type=name):
                self.assertEqual(ma.family_for_type(name), "aircraft")
        for other in ("CivilianSedan", "LFHeli_Unlisted", "-", "", None, 42):
            with self.subTest(vehicle_type=other):
                self.assertIsNone(ma.family_for_type(other))
        custom = {"boats": _doc(types=["MyBoat"], family="water")}
        self.assertEqual(ma.family_for_type("MyBoat", custom), "water")
        self.assertIsNone(ma.family_for_type("LFHeli_OH1", custom))


class ProfilePathPolicyTest(unittest.TestCase):
    def test_globs_deny_and_case(self) -> None:
        allowed = _ma().profile_path_allowed
        cases = [
            ("LFHeli/crash/1_2_3_4.json", "read", True),
            ("LFHeli/crash/1_2_3_4.json", "write", True),
            ("LFHeli/OH1.json", "read", True),
            ("LFHeli/OH1.json", "write", False),
            ("LFHeli/force_crash", "write", True),
            ("LFHeli/force_crash", "read", False),
            # Deny wins over both globs, whatever the case.
            ("LFHeli/crash/0_0_0_0.json", "read", False),
            ("LFHeli/crash/0_0_0_0.json", "write", False),
            ("LFHeli/crash/0_0_0_0.JSON", "read", False),
            ("LFHeli/crash/0_0_0_0.JSON", "write", False),
            ("lfheli/CRASH/0_0_0_0.Json", "write", False),
            # Matching ignores case (Windows profile folders do).
            ("lfheli/crash/1_2_3_4.JSON", "read", True),
            ("LFHELI/FORCE_CRASH", "write", True),
            # "*" stays inside one segment.
            ("LFHeli/sub/OH1.json", "read", False),
            ("LFHeli/crash/sub/1_2_3_4.json", "write", False),
            ("LFHeli/crash/1_2_3_4.txt", "write", False),
            ("Users/settings.json", "read", False),
            ("force_crash", "write", False),
        ]
        for relative, access, expected in cases:
            with self.subTest(path=relative, access=access):
                self.assertIs(allowed(relative, access), expected)


class AdapterPackagingTest(unittest.TestCase):
    def test_pyproject_ships_the_adapter_json(self) -> None:
        text = (TOOLS_DIR / "pyproject.toml").read_text(encoding="utf-8")
        line = re.search(r"^dayz_mcp\s*=\s*\[(.*)\]\s*$", text, re.M)
        self.assertIsNotNone(line, "package-data line for dayz_mcp moved")
        self.assertIn('"adapters/*.json"', line.group(1))

    def test_wheel_stage_ships_adapters_byte_for_byte(self) -> None:
        import build_wheel

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            build_wheel.stage_wheel_tree(TOOLS_DIR, REPO_ROOT / "playbooks", stage, b"{}")
            staged = stage / "dayz_mcp" / "adapters" / "lfheli.json"
            self.assertTrue(staged.is_file(), "adapters missing from the wheel stage")
            self.assertEqual(staged.read_bytes(), ADAPTER_FILE.read_bytes())
            self.assertEqual(_ma().load_adapters(staged.parent), _ma().load_adapters())


# ------------------------------------------------------------ profile_file

SESSION = "session-lfheli-a-0001"
LEASE = "lease-lfheli-a"


def _run(root: Path, *, owner: str = SESSION, lease: str = LEASE) -> dict:
    server_dir = root / "_server" / "profiles"
    client_dir = root / "_client" / "profiles"
    server_dir.mkdir(parents=True)
    client_dir.mkdir(parents=True)
    return {
        "run_id": "run-1",
        "state": "RUNNING",
        "owner_session": owner,
        "owner_lease_id": lease,
        "profiles": str(server_dir),
        "profiles_by_role": {"server": str(server_dir), "client": str(client_dir), "offline": str(client_dir)},
        "processes": [{"role": "server", "pid": 1}, {"role": "client", "pid": 2}],
    }


class _Runtime:
    """A leased caller with one owned run; ``state`` is the serving authority."""

    def __init__(self, run: dict, *, token: str | None = "tok", live: bool | None = False) -> None:
        self.identity = SimpleNamespace(session_id=SESSION)
        self.tool_lock = asyncio.Lock()
        self._control = SimpleNamespace(active_lease_token=token, active_lease_id=LEASE)
        self.runs = [run]
        self.beats: list[str] = []
        if live is not None:
            self.state = SimpleNamespace(live_profile=live)

    async def lifecycle_status(self) -> dict:
        return {"runs": list(self.runs)}

    async def session_heartbeat(self, token: str) -> dict:
        self.beats.append(token)
        return {"ok": True}

    async def call_bridge(self, *_args, **_kwargs):
        raise AssertionError("profile_file must not reach the bridge")


class _UnknownProfileRuntime(_Runtime):
    """A client whose serving profile is not learned yet."""

    def __init__(self, run: dict, *, learns: bool | None) -> None:
        super().__init__(run, live=None)
        self._serving_live_profile = None
        self._learns = learns

    async def probe_serving_live_profile_no_spawn(self, timeout_s: float = 0.0) -> bool:
        if self._learns is None:
            return False
        self._serving_live_profile = self._learns
        return True


class ProfileFileTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.run = _run(self.root)
        self.runtime = _Runtime(self.run)
        self.profile = Path(self.run["profiles"])
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "secret.json").write_text('{"secret": 1}', encoding="utf-8")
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

    async def refused(self, needle: str, mode: str, path: str, content: object = None, **kwargs) -> str:
        with self.assertRaises(ToolError) as raised:
            await self.call(mode, path, content, **kwargs)
        message = str(raised.exception)
        self.assertIn(needle, message)
        return message

    def put(self, relative: str, data: bytes | str = b"{}") -> Path:
        target = self.profile.joinpath(*relative.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        return target

    def junction(self, link: Path, target: Path) -> None:
        import _winapi

        link.parent.mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(target), str(link))
        self.junctions.append(link)

    def root_entries(self) -> set[str]:
        return set(os.listdir(self.root))

    async def test_write_creates_folders_inside_the_profile_and_writes_exact_bytes(self) -> None:
        content = '{"StoreVersion": 1, "Crashed": true}\n'
        result = await self.call("write", "LFHeli/crash/1_2_3_4.json", content)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["mode"], "write")
        self.assertEqual(result["path"], "LFHeli/crash/1_2_3_4.json")
        self.assertEqual(result["bytes"], len(content.encode("utf-8")))
        written = self.profile / "LFHeli" / "crash" / "1_2_3_4.json"
        self.assertEqual(written.read_bytes(), content.encode("utf-8"))
        self.assertTrue((self.profile / "LFHeli").is_dir())
        self.assertEqual(self.root_entries(), {"_server", "_client", "outside"})
        self.assertEqual(sorted(os.listdir(self.outside)), ["secret.json"])
        again = await self.call("write", "LFHeli/crash/1_2_3_4.json", '{"Crashed": false}')
        self.assertEqual(again["bytes"], len('{"Crashed": false}'))
        self.assertEqual(written.read_text(encoding="utf-8"), '{"Crashed": false}')

    async def test_force_crash_marker_with_backslashes_and_empty_content(self) -> None:
        result = await self.call("write", "LFHeli\\force_crash", "")
        self.assertEqual(result["path"], "LFHeli/force_crash")
        self.assertEqual(result["bytes"], 0)
        marker = self.profile / "LFHeli" / "force_crash"
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_bytes(), b"")

    async def test_read_returns_content_and_size(self) -> None:
        body = '{"StoreVersion": 1, "Crashed": true}'
        self.put("LFHeli/crash/5_6_7_8.json", body)
        self.put("LFHeli/LFHeli_OH1.json", '{"tuning": "é"}')
        result = await self.call("read", "LFHeli/crash/5_6_7_8.json")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["mode"], "read")
        self.assertEqual(result["path"], "LFHeli/crash/5_6_7_8.json")
        self.assertEqual(result["content"], body)
        self.assertEqual(result["bytes"], len(body))
        tuning = await self.call("read", "LFHeli/LFHeli_OH1.json")
        self.assertEqual(tuning["content"], '{"tuning": "é"}')
        self.assertEqual(tuning["bytes"], len('{"tuning": "é"}'.encode("utf-8")))

    async def test_read_of_a_missing_allowed_file_is_file_not_found(self) -> None:
        await self.refused("file_not_found", "read", "LFHeli/crash/9_9_9_9.json")

    async def test_list_filters_by_read_globs_and_deny(self) -> None:
        self.put("LFHeli/LFHeli_OH1.json", "{}")
        self.put("LFHeli/force_crash", "")
        self.put("LFHeli/notes.txt", "x")
        self.put("LFHeli/crash/1_2_3_4.json", '{"a": 1}')
        self.put("LFHeli/crash/5_6_7_8.json", '{"bb": 22}')
        self.put("LFHeli/crash/0_0_0_0.json", "{}")
        self.put("LFHeli/crash/notes.txt", "x")
        self.put("LFHeli/crash/sub/9_9_9_9.json", "{}")
        crash = await self.call("list", "LFHeli/crash")
        self.assertIs(crash["ok"], True)
        self.assertEqual(crash["mode"], "list")
        self.assertEqual(crash["path"], "LFHeli/crash")
        self.assertEqual(
            [(item["path"], item["bytes"]) for item in crash["files"]],
            [("LFHeli/crash/1_2_3_4.json", 8), ("LFHeli/crash/5_6_7_8.json", 10)],
        )
        top = await self.call("list", "LFHeli")
        self.assertEqual([item["path"] for item in top["files"]], ["LFHeli/LFHeli_OH1.json"])
        backslashed = await self.call("list", "LFHeli\\crash")
        self.assertEqual(backslashed["path"], "LFHeli/crash")
        self.assertEqual(backslashed["files"], crash["files"])

    async def test_list_of_a_missing_folder_is_empty(self) -> None:
        result = await self.call("list", "LFHeli/crash")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["files"], [])
        self.assertFalse((self.profile / "LFHeli").exists())

    async def test_paths_outside_profile_paths_are_refused_before_any_io(self) -> None:
        self.put("LFHeli/force_crash", "existing")
        cases = [
            ("write", "LFHeli/LFHeli_OH1.json", "{}"),
            ("write", "Users/settings.json", "{}"),
            ("write", "LFHeli/crash/sub/1_2_3_4.json", "{}"),
            ("write", "LFHeli/crash/1_2_3_4.txt", "{}"),
            ("write", "force_crash", ""),
            ("read", "LFHeli/force_crash", None),
            ("read", "LFHeli/sub/LFHeli_OH1.json", None),
            ("read", "Users/settings.json", None),
        ]
        for mode, path, content in cases:
            with self.subTest(mode=mode, path=path):
                await self.refused("path_not_allowed", mode, path, content)
        self.assertFalse((self.profile / "Users").exists())
        self.assertFalse((self.profile / "LFHeli" / "crash").exists())
        self.assertFalse((self.profile / "force_crash").exists())
        self.assertEqual((self.profile / "LFHeli" / "force_crash").read_text(encoding="utf-8"), "existing")

    async def test_deny_always_wins_whatever_the_case(self) -> None:
        sentinel = self.put("LFHeli/crash/0_0_0_0.json", "SENTINEL")
        for path in ("LFHeli/crash/0_0_0_0.json", "LFHeli/crash/0_0_0_0.JSON", "lfheli/CRASH/0_0_0_0.Json"):
            for mode, content in (("read", None), ("write", "{}")):
                with self.subTest(mode=mode, path=path):
                    message = await self.refused("path_not_allowed", mode, path, content)
                    self.assertNotIn("SENTINEL", message)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "SENTINEL")

    async def test_malformed_paths_are_bad_args(self) -> None:
        before = self.root_entries()
        paths = [
            "",
            "../outside/secret.json",
            "LFHeli/../../outside/secret.json",
            "C:\\outside\\secret.json",
            "C:secret.json",
            "/LFHeli/force_crash",
            "\\LFHeli\\force_crash",
            "LFHeli/force_crash:stream",
            "\\\\?\\C:\\outside\\secret.json",
            "LFHeli/NUL",
        ]
        for path in paths:
            for mode, content in (("read", None), ("write", "x"), ("list", None)):
                with self.subTest(mode=mode, path=path):
                    await self.refused("bad_args", mode, path, content)
        self.assertEqual(self.root_entries(), before)
        self.assertEqual(sorted(os.listdir(self.outside)), ["secret.json"])
        self.assertEqual(os.listdir(self.profile), [])

    async def test_size_cap_on_read_and_write(self) -> None:
        cap = server.PROFILE_FILE_MAX_BYTES
        self.assertEqual(cap, log_tail.MAX_TAIL_BYTES)
        at_cap = "x" * cap
        result = await self.call("write", "LFHeli/crash/1_2_3_4.json", at_cap)
        self.assertEqual(result["bytes"], cap)
        target = self.profile / "LFHeli" / "crash" / "1_2_3_4.json"
        await self.refused("file_too_large", "write", "LFHeli/crash/1_2_3_4.json", "y" * (cap + 1))
        # Characters under the cap, bytes over it: the cap counts UTF-8 bytes.
        await self.refused("file_too_large", "write", "LFHeli/crash/1_2_3_4.json", "é" * (cap // 2 + 1))
        await self.refused("file_too_large", "write", "LFHeli/crash/5_6_7_8.json", "z" * (cap + 1))
        self.assertEqual(target.read_bytes(), at_cap.encode("utf-8"))
        self.assertFalse((self.profile / "LFHeli" / "crash" / "5_6_7_8.json").exists())
        read = await self.call("read", "LFHeli/crash/1_2_3_4.json")
        self.assertEqual(read["bytes"], cap)
        self.assertEqual(len(read["content"]), cap)
        self.put("LFHeli/crash/9_9_9_9.json", b"w" * (cap + 1))
        message = await self.refused("file_too_large", "read", "LFHeli/crash/9_9_9_9.json")
        self.assertNotIn("w" * 64, message)

    async def test_requires_a_lease_and_an_owned_run(self) -> None:
        self.runtime._control.active_lease_token = None
        await self.refused("lease_required", "write", "LFHeli/force_crash", "1")
        await self.refused("lease_required", "read", "LFHeli/crash/1_2_3_4.json")
        foreign = _Runtime(dict(self.run, owner_session="other-session"))
        await self.refused("no_active_run", "write", "LFHeli/force_crash", "1", runtime=foreign)
        await self.refused("no_active_run", "list", "LFHeli/crash", runtime=foreign)
        self.assertFalse((self.profile / "LFHeli").exists())

    async def test_live_profile_refuses_every_mode(self) -> None:
        self.put("LFHeli/crash/1_2_3_4.json", "{}")
        live = _Runtime(self.run, live=True)
        for mode, path, content in (
            ("write", "LFHeli/force_crash", "1"),
            ("read", "LFHeli/crash/1_2_3_4.json", None),
            ("list", "LFHeli/crash", None),
        ):
            with self.subTest(mode=mode):
                await self.refused("live_profile_refused", mode, path, content, runtime=live)
        self.assertFalse((self.profile / "LFHeli" / "force_crash").exists())

    async def test_unknown_serving_profile_fails_closed_until_learned(self) -> None:
        client = ServerConfig(mode="client", key="offline-test", client_platform="codex", log_sink=lambda _m: None)
        unknown = _UnknownProfileRuntime(self.run, learns=None)
        await self.refused("live_profile_refused", "write", "LFHeli/force_crash", "1", runtime=unknown, config=client)
        self.assertFalse((self.profile / "LFHeli" / "force_crash").exists())
        learned_live = _UnknownProfileRuntime(self.run, learns=True)
        await self.refused("live_profile_refused", "write", "LFHeli/force_crash", "1", runtime=learned_live, config=client)
        learned_normal = _UnknownProfileRuntime(self.run, learns=False)
        result = await self.call("write", "LFHeli/force_crash", "1", runtime=learned_normal, config=client)
        self.assertIs(result["ok"], True)
        self.assertEqual((self.profile / "LFHeli" / "force_crash").read_text(encoding="utf-8"), "1")

    async def test_mode_and_content_arguments(self) -> None:
        await self.refused("bad_args", "delete", "LFHeli/force_crash")
        await self.refused("bad_args", "write", "LFHeli/force_crash", None)
        await self.refused("bad_args", "write", "LFHeli/force_crash", b"1")
        await self.refused("bad_args", "write", "LFHeli/force_crash", 1)
        await self.refused("bad_args", "read", "LFHeli/crash/1_2_3_4.json", "x")
        await self.refused("bad_args", "list", "LFHeli/crash", "x")
        self.assertFalse((self.profile / "LFHeli").exists())

    @unittest.skipUnless(sys.platform == "win32", "directory junctions are Windows-only")
    async def test_a_junction_out_of_the_profile_is_refused(self) -> None:
        self.junction(self.profile / "LFHeli", self.outside)
        await self.refused("escapes the profile", "write", "LFHeli/force_crash", "1")
        await self.refused("escapes the profile", "write", "LFHeli/crash/1_2_3_4.json", "{}")
        message = await self.refused("escapes the profile", "read", "LFHeli/secret.json")
        self.assertNotIn("secret", message.replace("secret.json", ""))
        await self.refused("escapes the profile", "list", "LFHeli")
        self.assertEqual(sorted(os.listdir(self.outside)), ["secret.json"])

    @unittest.skipUnless(sys.platform == "win32", "directory junctions are Windows-only")
    async def test_a_nested_junction_out_of_the_profile_is_refused(self) -> None:
        (self.profile / "LFHeli").mkdir()
        self.junction(self.profile / "LFHeli" / "crash", self.outside)
        await self.refused("escapes the profile", "write", "LFHeli/crash/1_2_3_4.json", "{}")
        await self.refused("escapes the profile", "read", "LFHeli/crash/secret.json")
        await self.refused("escapes the profile", "list", "LFHeli/crash")
        self.assertEqual(sorted(os.listdir(self.outside)), ["secret.json"])

    async def test_registered_tool_schema_and_forwarding(self) -> None:
        config = ServerConfig(mode="client", key="offline-test", client_platform="codex", log_sink=lambda _m: None)
        with patch.object(server, "ClientRuntime", return_value=self.runtime), patch.object(
            server, "_frozen_tool_registry_overlay", return_value={}
        ):
            app, _ = build_app(config)
        tool = app._tool_manager.get_tool("profile_file")
        self.assertIsNotNone(tool)
        properties = tool.parameters["properties"]
        self.assertEqual(set(properties), {"mode", "path", "content"})
        self.assertEqual(sorted(properties["mode"]["enum"]), ["list", "read", "write"])
        self.assertIs(tool.parameters.get("additionalProperties"), False)
        self.assertIn("adapter", tool.description)
        self.assertIn("lease", tool.description)
        result = await tool.run({"mode": "write", "path": "LFHeli/force_crash", "content": "1"})
        self.assertIs(result["ok"], True)
        self.assertEqual((self.profile / "LFHeli" / "force_crash").read_text(encoding="utf-8"), "1")
        with self.assertRaises(Exception):
            await tool.run({"mode": "write", "path": "LFHeli/force_crash", "contents": "2"})
        self.assertEqual((self.profile / "LFHeli" / "force_crash").read_text(encoding="utf-8"), "1")


# ------------------------------------------------- wait_for entity_state


def _predicate(field: str = "cargo_count", **comparison: object) -> dict:
    return {"type": "WoodenCrate", "pos": [7500.0, 10.0, 7500.0], "radius": 3.0, "field": field, **comparison}


def _reading(**fields: object) -> dict:
    return {"ok": 1, "telemetry": {"found": 1, **fields}}


class _BridgeRuntime:
    def __init__(self, responses: list) -> None:
        self.tool_lock = asyncio.Lock()
        self.responses = list(responses)
        self.calls: list = []

    async def call_bridge(self, cmd, args, peer, timeout_s):
        self.calls.append((cmd, args, peer, timeout_s))
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class EntityStateThresholdTest(unittest.IsolatedAsyncioTestCase):
    async def wait(self, runtime: _BridgeRuntime, entity: dict, timeout_s: float = 2.0) -> dict:
        clock = _Clock()
        with patch.object(server, "time", types.SimpleNamespace(monotonic=lambda: clock.now)), patch.object(
            server, "asyncio", types.SimpleNamespace(sleep=clock.sleep, timeout=asyncio.timeout)
        ):
            return await execute_wait_for(
                runtime, "entity_state", entity=entity, timeout_s=timeout_s, poll_interval_s=0.5
            )

    async def test_thresholds_poll_until_satisfied(self) -> None:
        cases = [
            ("cargo_count", {"at_least": 2}, [0, 1, 3], 3, 3),
            ("health01", {"at_most": 0.25}, [1.0, 0.5, 0.25], 3, 0.25),
            ("items_total", {"at_most": 0}, [0], 1, 0),
            ("attachment_count", {"at_least": 1}, [0, 1], 2, 1),
            ("health01", {"at_least": 0.5}, [0.1, 0.75], 2, 0.75),
        ]
        for field, comparison, values, probes, final in cases:
            with self.subTest(field=field, comparison=comparison):
                runtime = _BridgeRuntime([_reading(**{field: value}) for value in values])
                result = await self.wait(runtime, _predicate(field, **comparison))
                self.assertIs(result["satisfied"], True)
                self.assertEqual(result["probes"], probes)
                self.assertEqual(result["observed"], {"found": True, "field": field, "value": final})
                self.assertEqual(runtime.calls[0][0], "telemetry_read")

    async def test_boundaries_are_inclusive_and_misses_time_out(self) -> None:
        hit = await self.wait(_BridgeRuntime([_reading(cargo_count=2)]), _predicate(at_least=2))
        self.assertIs(hit["satisfied"], True)
        miss = await self.wait(_BridgeRuntime([_reading(cargo_count=3)]), _predicate(at_most=2), timeout_s=1.0)
        self.assertIs(miss["satisfied"], False)
        self.assertIs(miss["timed_out"], True)
        low = await self.wait(_BridgeRuntime([_reading(health01=0.49)]), _predicate("health01", at_least=0.5), timeout_s=1.0)
        self.assertIs(low["satisfied"], False)

    async def test_absence_never_satisfies_a_threshold(self) -> None:
        for field, comparison in (
            ("cargo_count", {"at_most": 0}),
            ("items_total", {"at_most": 5}),
            ("health01", {"at_most": 1.0}),
            ("attachment_count", {"at_least": 0}),
        ):
            with self.subTest(field=field, comparison=comparison):
                runtime = _BridgeRuntime([{"ok": 1, "telemetry": {"found": 0, field: 0}}])
                result = await self.wait(runtime, _predicate(field, **comparison), timeout_s=1.0)
                self.assertIs(result["satisfied"], False)
                self.assertNotIn("value", result["observed"])

    async def test_equals_is_unchanged(self) -> None:
        result = await self.wait(_BridgeRuntime([_reading(cargo_count=1)]), _predicate(equals=1))
        self.assertIs(result["satisfied"], True)
        found = await self.wait(_BridgeRuntime([{"ok": 1, "telemetry": {"found": 0}}]), _predicate("found", equals=False))
        self.assertIs(found["satisfied"], True)

    async def test_bad_comparisons_are_refused_before_any_probe(self) -> None:
        invalid = [
            _predicate(),
            _predicate(equals=1, at_least=1),
            _predicate(equals=1, at_most=1),
            _predicate(at_least=1, at_most=3),
            _predicate(equals=1, at_least=1, at_most=3),
            _predicate("found", at_least=True),
            _predicate("found", at_most=False),
            _predicate("found", at_least=1),
            _predicate("m_IsPowered", at_least=1),
            _predicate("engine_on_server", at_most=0),
            _predicate(at_least="1"),
            _predicate(at_least=True),
            _predicate(at_most=None),
            _predicate(at_least=-1),
            _predicate("health01", at_most=1.5),
            _predicate("health01", at_least=-0.1),
            _predicate("health01", at_least=float("nan")),
            _predicate("health01", at_most=math.inf),
            {**_predicate(at_least=1), "threshold": 2},
        ]
        for entity in invalid:
            runtime = _BridgeRuntime([_reading(cargo_count=1, health01=0.5)])
            with self.subTest(entity=entity):
                with self.assertRaises(ToolError) as raised:
                    await execute_wait_for(runtime, "entity_state", entity=entity, timeout_s=1.0)
                self.assertIn("bad_args", str(raised.exception))
            self.assertEqual(runtime.calls, [])

    def test_description_names_the_thresholds(self) -> None:
        app, _ = build_app(ServerConfig(key="k", port=0, log_sink=lambda _m: None))
        description = app._tool_manager.get_tool("wait_for").description
        # players_at_least / players_at_most already hold these words: only a
        # standalone entity.at_least / at_most counts.
        self.assertRegex(description, r"\bat_least\b")
        self.assertRegex(description, r"\bat_most\b")


# ---------------------------------------------------- players_kinematics

TRACE_ID = "0123456789abcdef0123456789abcdef"
FIELD = "players_kinematics"


def _wire_row(**overrides: object) -> dict:
    row = {
        "uid": "76561198000000001",
        "tick_ms": 10000,
        "gap_kind": "",
        "pos": [100.0, 5.0, 200.0],
        "expected_dt_s": 0.1,
        "observed_dt_s": 0.1,
        "vel": [1.0, 0.0, 2.0],
        "vel_engine": [1.0, 0.0, 2.0],
        "vel_engine_available": 1,
        "yaw_deg": 90.0,
        "yaw_deg_available": 1,
        "pitch_deg": 12.5,
        "pitch_deg_available": 1,
        "stance_idx": 0,
        "command": "vehicle",
        "falling": 0,
        "falling_available": 1,
        "jump": 0,
        "jump_available": 1,
        "parachute": 0,
        "parachute_available": 0,
        "in_vehicle": 1,
        "vehicle_type": "-",
        "vehicle_class": "none",
    }
    row.update(overrides)
    return row


def _wire_read(rows: list) -> dict:
    return {
        "ok": 1,
        FIELD: {
            "schema": players_kinematics.SCHEMA,
            "mode": "read",
            "trace_id": TRACE_ID,
            "active": 1,
            "overflow": 0,
            "stop_reason": "",
            "sample_hz": 10,
            "interval_ms": 100,
            "late_after_ms": 150,
            "capacity": 4096,
            "count": len(rows),
            "passes": 1,
            "budget_skips": 0,
            "pass_cost_last_ticks": 420,
            "pass_cost_max_ticks": 420,
            "pass_cost_budget_ticks": players_kinematics.PASS_BUDGET_TICKS,
            "start_tick_ms": 9900,
            "now_tick_ms": 10050,
            "uids": [],
            "cursor": 0,
            "next_cursor": len(rows),
            "eof": 0,
            "rows": rows,
        },
    }


class PlayersKinematicsFamilyTest(unittest.TestCase):
    def test_adapter_types_report_the_adapter_family(self) -> None:
        pairs = [(name, "ground") for name in LFHELI_TYPES] + [
            ("LFHeli_OH1", "unknown"),
            ("CivilianSedan", "ground"),
            ("Heli_NativeTest", "aircraft"),
            ("LFHeli_Unlisted", "ground"),
            ("Boat_01", "water"),
            ("-", "none"),
        ]
        rows = [
            _wire_row(uid=f"7656119800000{index:04d}", vehicle_type=name, vehicle_class=klass)
            for index, (name, klass) in enumerate(pairs)
        ]
        wire = _wire_read(rows)
        before = copy.deepcopy(wire)
        published = players_kinematics.normalize_bridge_result(wire)
        got = [(row["vehicle_type"], row["vehicle_class"]) for row in published["evidence"]["rows"]]
        expected = [(name, "aircraft") for name in LFHELI_TYPES] + [
            ("LFHeli_OH1", "aircraft"),
            ("CivilianSedan", "ground"),
            ("Heli_NativeTest", "aircraft"),
            ("LFHeli_Unlisted", "ground"),
            ("Boat_01", "water"),
            ("-", "none"),
        ]
        self.assertEqual(got, expected)
        self.assertEqual(wire, before, "the wire rows must not be mutated")

    def test_the_wire_vocabulary_is_checked_before_the_family(self) -> None:
        wire = _wire_read([_wire_row(vehicle_type="LFHeli_OH1", vehicle_class="tank")])
        with self.assertRaises(ValueError) as raised:
            players_kinematics.normalize_bridge_result(wire)
        self.assertEqual(
            str(raised.exception),
            "bad_bridge_kinematics_result: players_kinematics.rows[0].vehicle_class",
        )

    def test_description_says_adapters_set_the_family(self) -> None:
        app, _ = build_app(ServerConfig(key="k", port=0, log_sink=lambda _m: None))
        description = app._tool_manager.get_tool("players_kinematics").description
        self.assertIn("adapter", description)


# ------------------------------------------------------------------ recipe


class DayzTestRunRecipeTest(unittest.TestCase):
    def test_skill_carries_the_force_crash_and_restart_recipe(self) -> None:
        data = SKILL_FILE.read_bytes()
        self.assertLessEqual(len(data), 6000)
        text = data.decode("utf-8")
        for needle in ("profile_file", "LFHeli/force_crash", "800 ms", "DIAG", "[LFHELI-CRASH]", "log_matches", "storage_1"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertIn("world_spawn", text)
        # The marker must be on disk before the helicopter exists.
        self.assertLess(text.index("LFHeli/force_crash"), text.index("world_spawn"))
        anchor = text.index("storage_1")
        restart = text[max(0, anchor - 400) : anchor + 400]
        self.assertIn("dayz_test_stop", restart)
        self.assertIn("dayz_test_run", restart)
        self.assertRegex(restart, re.compile(r"pending|not yet measured|unmeasured", re.I))


if __name__ == "__main__":
    unittest.main()
