"""Ticket 688d step 5: setup reports dayz_test_run readiness and writes the launcher policy.

All offline and deterministic: fake x64 PEs, temporary %LOCALAPPDATA%,
fake registry, fake Program Files trees, and injected probes. Nothing here
touches the real machine's Steam, DayZ, toolchain or launcher registry.
"""

from __future__ import annotations

import errno
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from dayz_mcp import launcher_registry, setup_cmd, windows_launcher
from dayz_mcp.server_cli import reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe
from tests.launcher_policy_helpers import make_fixture_source
from tests._tiers import slow_test

VANILLA_MISSIONS = (
    "dayzOffline.chernarusplus",
    "dayzOffline.enoch",
    "dayzOffline.sakhal",
)
PREREQUISITE_ORDER = [
    "dayz_tools",
    "dayz_diag",
    "steam_client",
    "dayz_server_missions",
    "msvc",
    "windows_sdk",
]
LAUNCHER_BUILD_STEP = (
    "build and register the native launcher for dayz_test_run: see "
    "tools/README-mcp.md#native-launcher-host-policy"
)


def _completed(returncode: int, stdout: str, stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


_PROBE_BUDGET_S = 60.0


class _HeldJoinThread:
    """A Thread whose join returns without spending the budget on the clock.

    ``join(timeout)`` returns when the worker has ended or when this worker is
    one of those inside the held read (``held``). A missing timeout, or
    one over the budget, fails the test: an unbounded join would hang, and a
    join over the budget would give a probe more than it was promised. The
    second of slack is for rounding: the product passes ``(now + budget) - now``,
    which can be 60.00000000000011 when the clock did not move between the two
    reads (on Windows it moves every 15.6 ms before Python 3.13).
    """

    def __init__(
        self,
        target: Callable[[], None],
        held: list[threading.Thread],
        budget_s: float,
        *,
        name: str | None = None,
        daemon: bool | None = None,
    ) -> None:
        self._held = held
        self._budget_s = budget_s
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(target,), name=name, daemon=daemon
        )

    def _run(self, target: Callable[[], None]) -> None:
        try:
            target()
        finally:
            self._done.set()

    def start(self) -> None:
        self._thread.start()

    def is_alive(self) -> bool:
        # _done is set inside the worker just before it ends, so the thread
        # can still be alive for a moment after its target has returned.
        return not self._done.is_set() and self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        if timeout is None or timeout > self._budget_s + 1.0:
            raise AssertionError(
                f"join(timeout={timeout!r}) is not within the {self._budget_s:g}s budget"
            )
        if timeout < self._budget_s / 2.0:
            raise AssertionError(
                f"join(timeout={timeout!r}) is under half the {self._budget_s:g}s "
                "budget: the read was not given the budget this test asked for"
            )
        limit = time.monotonic() + timeout
        while not self._done.is_set():
            if self._thread in self._held:
                return
            left = limit - time.monotonic()
            if left <= 0.0:
                return
            self._done.wait(min(0.005, left))


@contextmanager
def _held_joins(held: list[threading.Thread], budget_s: float):
    """setup_cmd.threading with the join of ``_HeldJoinThread``."""

    class _Threading:
        def __getattr__(self, name: str) -> object:
            return getattr(threading, name)

        def Thread(
            self,
            *,
            target: Callable[[], None],
            name: str | None = None,
            daemon: bool | None = None,
        ) -> _HeldJoinThread:
            return _HeldJoinThread(target, held, budget_s, name=name, daemon=daemon)

    with mock.patch.object(setup_cmd, "threading", _Threading()):
        yield


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: object, **_kwargs: object) -> SimpleNamespace:
        command = [str(part) for part in argv]  # type: ignore[arg-type]
        self.calls.append(command)
        if any(part.endswith("p0s_gate.py") for part in command):
            return _completed(0, '{"source_absent":true,"status":"verified"}\n', "")
        name = Path(command[0]).name.casefold()
        if name == "claude.exe":
            return _completed(
                1,
                "",
                'No MCP server named "p0s-absent-fixture-do-not-create". Run `claude mcp add` to add one.\n',
            )
        if name == "codex.exe":
            return _completed(
                1,
                "",
                "Error: No MCP server named 'p0s-absent-fixture-do-not-create' found.\n",
            )
        raise AssertionError(f"unexpected runner command: {command!r}")


def _dacl_sddl(path: Path) -> str:
    """The DACL of ``path`` in SDDL, as Windows formats it."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = (
        wintypes.BOOL
    )
    kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
    kernel32.LocalFree.restype = wintypes.HLOCAL
    dacl_security_information = 0x00000004
    descriptor = ctypes.c_void_p()
    result = advapi32.GetNamedSecurityInfoW(
        str(path),
        1,  # SE_FILE_OBJECT
        dacl_security_information,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result != 0 or not descriptor.value:
        raise OSError(result, f"cannot read the DACL of {path}")
    try:
        text = ctypes.c_void_p()
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, dacl_security_information, ctypes.byref(text), None
        ) or not text.value:
            raise OSError(ctypes.get_last_error(), f"cannot format the DACL of {path}")
        try:
            return ctypes.wstring_at(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.LocalFree(descriptor)


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class SetupDayzTestRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import importlib

        cls.builder = importlib.import_module("build_native_launcher")

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.local_appdata = self.base / "LocalAppData"
        self.local_appdata.mkdir()
        self.state = self.local_appdata / "DayZ_MCP"
        self.home = self.base / "home"
        self.home.mkdir()
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        (self.venv_root / "pyvenv.cfg").write_text("home = C:\\Python\n", encoding="utf-8")
        self.venv_python = self.venv_root / "Scripts" / "python.exe"
        write_fake_x64_pe(self.venv_python)
        self.cli_dir = self.base / "clis"
        self.cli_dir.mkdir()
        self.claude_exe = self.cli_dir / "claude.exe"
        self.codex_exe = self.cli_dir / "codex.exe"
        write_fake_x64_pe(self.claude_exe)
        write_fake_x64_pe(self.codex_exe)

        self.steam = self.base / "Steam"
        self.lib_one = self.base / "LibraryOne"
        self.lib_two = self.base / "LibraryTwo"
        self._write_libraryfolders()
        self.dayz = self.lib_two / "steamapps" / "common" / "DayZ"
        self.dayz.mkdir(parents=True)
        (self.dayz / "DayZ_x64.exe").write_bytes(b"dayz")
        self.item = (
            self.lib_two / "steamapps" / "workshop" / "content" / "221100" / "123"
        )
        (self.item / "Addons").mkdir(parents=True)
        self.pbo_bytes = b"fake-pbo-bytes"
        (self.item / "Addons" / "DayZ_MCP.pbo").write_bytes(self.pbo_bytes)
        self.pbo_sha = hashlib.sha256(self.pbo_bytes).hexdigest()
        (self.item / "VERSION.json").write_text(
            json.dumps({"version": "1.6", "pbo_sha256": self.pbo_sha}),
            encoding="utf-8",
        )
        self.wheel_version_file = self.base / "wheel_VERSION.json"
        self.wheel_version_file.write_text(
            json.dumps({"version": "1.6", "pbo_sha256": self.pbo_sha}),
            encoding="utf-8",
        )
        self.program_files_x86 = self.base / "ProgramFilesX86"
        self.program_files = self.base / "ProgramFiles"
        self.program_files_x86.mkdir()
        self.program_files.mkdir()
        self.source = self.base / "ExampleModSource"
        self.source.mkdir()
        # A compiled launcher registry beside the package: this class pins the
        # compiled path, which always wins over the Python launcher.
        self.launcher_registry = self.base / "compiled-registry" / "approved-launchers.json"
        self.launcher_registry.parent.mkdir()
        self.launcher_registry.write_text("{}", encoding="utf-8")

        self.runner = FakeRunner()
        self.register_calls: list[dict[str, object]] = []
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local_appdata),
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "PATH": str(self.cli_dir),
                "ProgramFiles(x86)": str(self.program_files_x86),
                "ProgramFiles": str(self.program_files),
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(reset_instance_context_for_tests)
        self._patches = [
            mock.patch.object(setup_cmd, "installed_venv_root", return_value=self.venv_root),
            mock.patch.object(setup_cmd, "_wheel_version_path", return_value=self.wheel_version_file),
            mock.patch.object(setup_cmd, "WORKSHOP_ITEM_ID", "123"),
            mock.patch.object(
                install_mcp, "register_transaction", side_effect=self._fake_register
            ),
            mock.patch.object(setup_cmd, "_windows_known_profile", return_value=self.home),
            mock.patch.object(setup_cmd, "_in_packaged_process", return_value=False),
            mock.patch.object(
                launcher_registry, "_CANONICAL_REGISTRY", self.launcher_registry
            ),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_register(self, provider: object, desired: object, **kwargs: object) -> None:
        self.register_calls.append(
            {"provider": provider, "desired": desired, "kwargs": kwargs}
        )

    def _write_libraryfolders(self) -> None:
        steamapps = self.steam / "steamapps"
        steamapps.mkdir(parents=True)

        def escaped(path: Path) -> str:
            return str(path).replace("\\", "\\\\")

        text = (
            '"libraryfolders"\n{\n'
            f'    "0"\n    {{\n        "path"    "{escaped(self.lib_one)}"\n'
            '        "apps"\n        {\n            "228980"    "100"\n        }\n    }\n'
            f'    "1"\n    {{\n        "path"    "{escaped(self.lib_two)}"\n'
            '        "apps"\n        {\n            "221100"    "200"\n        }\n    }\n'
            "}\n"
        )
        (steamapps / "libraryfolders.vdf").write_text(text, encoding="utf-8")

    def fake_registry(self, hive: str, subkey: str, value: str) -> str | None:
        if (hive, subkey, value) == setup_cmd.dayz_tools_paths.REGISTRY_STEAM_KEYS[0]:
            return str(self.steam)
        return None

    # -- prerequisite fixtures ------------------------------------------------

    @property
    def tools_root(self) -> Path:
        return self.steam / "steamapps" / "common" / "DayZ Tools"

    @property
    def missions_root(self) -> Path:
        return self.lib_two / "steamapps" / "common" / "DayZServer" / "mpmissions"

    @property
    def msvc_root(self) -> Path:
        return (
            self.program_files_x86
            / "Microsoft Visual Studio"
            / "2022"
            / "BuildTools"
            / "VC"
            / "Tools"
            / "MSVC"
            / "14.44.35207"
        )

    @property
    def sdk_root(self) -> Path:
        return self.program_files_x86 / "Windows Kits" / "10"

    def install_prerequisites(self) -> None:
        addon_builder = self.tools_root / "Bin" / "AddonBuilder" / "AddonBuilder.exe"
        addon_builder.parent.mkdir(parents=True, exist_ok=True)
        addon_builder.write_bytes(b"addon-builder")
        (self.steam / "steamclient.dll").write_bytes(b"steam-client")
        (self.dayz / "DayZDiag_x64.exe").write_bytes(b"dayz-diag")
        for mission in VANILLA_MISSIONS:
            (self.missions_root / mission).mkdir(parents=True, exist_ok=True)
        (self.msvc_root / "bin" / "Hostx64" / "x64").mkdir(parents=True, exist_ok=True)
        (self.msvc_root / "bin" / "Hostx64" / "x64" / "cl.exe").write_bytes(b"cl")
        (self.msvc_root / "lib" / "x64").mkdir(parents=True, exist_ok=True)
        (self.msvc_root / "lib" / "x64" / "libcmt.lib").write_bytes(b"libcmt")
        sdk_version = "10.0.22621.0"
        (self.sdk_root / "Include" / sdk_version / "um").mkdir(parents=True, exist_ok=True)
        sdk_lib = self.sdk_root / "Lib" / sdk_version / "um" / "x64"
        sdk_lib.mkdir(parents=True, exist_ok=True)
        for name in ("kernel32.lib", "bcrypt.lib", "BufferOverflowU.lib"):
            (sdk_lib / name).write_bytes(b"lib")

    def run_setup(
        self,
        args: list[str] | None = None,
        *,
        launcher_probe: object = False,
        **kwargs: object,
    ) -> tuple[int, dict[str, object], str]:
        if args is None:
            args = []
        probe = launcher_probe if callable(launcher_probe) else (lambda: bool(launcher_probe))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = setup_cmd.main(
                ["--json", "--claude-exe", str(self.claude_exe), "--codex-exe", str(self.codex_exe)]
                + args,
                runner=self.runner,  # type: ignore[arg-type]
                registry=self.fake_registry,  # type: ignore[arg-type]
                token_factory=lambda: "test-key-123",
                launcher_probe=probe,  # type: ignore[arg-type]
                **kwargs,  # type: ignore[arg-type]
            )
        text = buffer.getvalue()
        return code, json.loads(text), text

    def policy_path(self) -> Path:
        return self.state / "launcher-policy.json"

    # -- object shape ---------------------------------------------------------

    def test_success_object_reports_everything_present(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(
            set(obj),
            {
                "build_ready",
                "launcher",
                "missing",
                "next_steps",
                "policy",
                "prerequisites",
                "ready",
            },
        )
        self.assertEqual(set(obj["prerequisites"]), set(PREREQUISITE_ORDER))
        self.assertTrue(obj["ready"])
        self.assertTrue(obj["build_ready"])
        self.assertEqual(
            obj["launcher"], {"kind": "compiled", "ok": True, "projects": []}
        )
        self.assertEqual(obj["missing"], [])
        self.assertEqual(obj["next_steps"], [])
        expected_paths = {
            "dayz_tools": str(self.tools_root),
            "dayz_diag": str(self.dayz / "DayZDiag_x64.exe"),
            "steam_client": str(self.steam),
            "dayz_server_missions": str(self.missions_root),
            "msvc": str(self.msvc_root),
            "windows_sdk": str(self.sdk_root),
        }
        for name in PREREQUISITE_ORDER:
            with self.subTest(prerequisite=name):
                self.assertEqual(
                    obj["prerequisites"][name],
                    {"ok": True, "path": expected_paths[name], "remedy": None},
                )
        self.assertEqual(obj["policy"]["state"], "needs_project")
        self.assertEqual(obj["policy"]["path"], str(self.policy_path()))
        self.assertIsInstance(obj["policy"]["remedy"], str)
        self.assertTrue(obj["policy"]["remedy"].strip())
        self.assertFalse(self.policy_path().exists())

    def test_each_missing_prerequisite_has_its_remedy_and_ok_stays_true(self) -> None:
        def break_dayz_tools() -> None:
            (self.tools_root / "Bin" / "AddonBuilder" / "AddonBuilder.exe").unlink()

        def break_dayz_diag() -> None:
            (self.dayz / "DayZDiag_x64.exe").unlink()

        def break_steam_client() -> None:
            (self.steam / "steamclient.dll").unlink()

        def break_missions() -> None:
            (self.missions_root / "dayzOffline.enoch").rmdir()

        def break_msvc() -> None:
            (self.msvc_root / "bin" / "Hostx64" / "x64" / "cl.exe").unlink()

        def break_sdk() -> None:
            (self.sdk_root / "Lib" / "10.0.22621.0" / "um" / "x64" / "bcrypt.lib").unlink()

        breakers = {
            "dayz_tools": break_dayz_tools,
            "dayz_diag": break_dayz_diag,
            "steam_client": break_steam_client,
            "dayz_server_missions": break_missions,
            "msvc": break_msvc,
            "windows_sdk": break_sdk,
        }
        for name in PREREQUISITE_ORDER:
            with self.subTest(prerequisite=name):
                self.install_prerequisites()
                breakers[name]()
                code, payload, _text = self.run_setup(launcher_probe=False)
                self.assertEqual(code, 0, payload)
                self.assertTrue(payload["ok"])
                obj = payload["dayz_test_run"]
                self.assertFalse(obj["ready"])
                entry = obj["prerequisites"][name]
                self.assertFalse(entry["ok"])
                self.assertIsNone(entry["path"])
                self.assertIsInstance(entry["remedy"], str)
                self.assertTrue(entry["remedy"].strip())
                self.assertEqual(obj["missing"], [name])
                self.assertIn(entry["remedy"], obj["next_steps"])
                self.assertEqual(obj["next_steps"][-1], LAUNCHER_BUILD_STEP)
                for other in PREREQUISITE_ORDER:
                    if other == name:
                        continue
                    self.assertTrue(
                        obj["prerequisites"][other]["ok"],
                        f"{other} should still be ok when only {name} is missing",
                    )

    def test_missing_every_prerequisite_lists_remedies_then_launcher_step(self) -> None:
        code, payload, _text = self.run_setup(launcher_probe=False)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertFalse(obj["ready"])
        self.assertEqual(obj["missing"], PREREQUISITE_ORDER)
        remedies = [
            obj["prerequisites"][name]["remedy"] for name in PREREQUISITE_ORDER
        ]
        self.assertTrue(all(isinstance(item, str) and item.strip() for item in remedies))
        self.assertEqual(obj["next_steps"], remedies + [LAUNCHER_BUILD_STEP])

    def test_no_project_flags_reports_needs_project(self) -> None:
        self.install_prerequisites()
        for extra in ([], ["--project-mod", "ExampleMod"], ["--project-source", str(self.source)]):
            with self.subTest(extra=extra):
                code, payload, _text = self.run_setup(extra, launcher_probe=True)
                self.assertEqual(code, 0, payload)
                policy = payload["dayz_test_run"]["policy"]
                self.assertEqual(policy["state"], "needs_project")
                self.assertEqual(policy["path"], str(self.policy_path()))
                self.assertTrue(str(policy.get("remedy", "")).strip())
                self.assertFalse(self.policy_path().exists())

    # -- policy writing -------------------------------------------------------

    def policy_args(self) -> list[str]:
        return [
            "--project-mod",
            "ExampleMod",
            "--project-source",
            str(self.source),
        ]

    def test_policy_written_with_flags_is_valid_for_the_builder(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "written")
        self.assertEqual(policy["path"], str(self.policy_path()))
        path = self.policy_path()
        self.assertTrue(path.is_file())
        raw = path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "policy written with a BOM")
        document = json.loads(raw.decode("utf-8"))
        # The exact validator the builder uses must accept what setup wrote.
        self.builder.validate_launcher_policy_source(document)
        self.assertEqual(document["format_version"], 1)
        project = document["projects"][0]
        self.assertEqual(project["mod"], "ExampleMod")
        self.assertEqual(
            project["default_source"],
            {"path": str(self.source), "allow_root_junction": False},
        )
        dev_root = self.state / "dayz-test-dev" / "ExampleMod"
        self.assertEqual(
            project["dev_root"],
            {"path": str(dev_root), "allow_root_junction": False},
        )
        self.assertNotEqual(
            Path(project["dev_root"]["path"]).resolve(), self.source.resolve()
        )
        self.assertFalse(
            str(project["dev_root"]["path"]).casefold().startswith(
                str(self.source).casefold() + "\\"
            )
        )
        self.assertEqual(
            project["mission_roots"],
            [
                {
                    "path": str(self.missions_root),
                    "allow_root_junction": False,
                }
            ],
        )
        self.assertEqual(
            project["mission_aliases"],
            {
                "chernarus": str(self.missions_root / "dayzOffline.chernarusplus"),
                "livonia": str(self.missions_root / "dayzOffline.enoch"),
                "sakhal": str(self.missions_root / "dayzOffline.sakhal"),
            },
        )
        self.assertEqual(project["default_base_mods"], [])
        local_mods = self.state / "mods"
        self.assertEqual(project["mods_root"], str(local_mods))
        self.assertIn(str(local_mods), [item["path"] for item in project["mod_roots"]])
        self.assertIn(str(self.item), [item["path"] for item in project["mod_roots"]])
        self.assertEqual(project["build_temp_root"], str(self.state / "build-temp"))
        self.assertEqual(
            project["diag_executable"], str(self.dayz / "DayZDiag_x64.exe")
        )
        self.assertEqual(project["game_directory"], str(self.dayz))
        self.assertIsNone(project["build_source_basename"])
        for created in (dev_root, local_mods, self.state / "build-temp"):
            self.assertTrue(created.is_dir(), f"setup did not create {created}")

    def test_explicit_project_dev_root_is_used_and_created(self) -> None:
        self.install_prerequisites()
        dev_root = self.base / "CustomDev"
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(dev_root)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        document = json.loads(self.policy_path().read_text(encoding="utf-8"))
        self.builder.validate_launcher_policy_source(document)
        self.assertEqual(document["projects"][0]["dev_root"]["path"], str(dev_root))
        self.assertTrue(dev_root.is_dir())
        self.assertTrue((dev_root / "_server" / "profiles").is_dir())
        self.assertTrue((dev_root / "_client" / "profiles").is_dir())
        self.assertTrue((dev_root / "_server" / "serverDZ.cfg").is_file())

    def test_dev_root_equal_to_source_is_blocked(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(self.source)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("project_dev_root", policy["missing"])
        self.assertFalse(self.policy_path().exists())

    def test_existing_policy_is_left_untouched(self) -> None:
        self.install_prerequisites()
        path = self.policy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        sentinel = b'{"sentinel": true}\n'
        path.write_bytes(sentinel)
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy, {"state": "existing", "path": str(path)})
        after = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(after, before)
        self.assertEqual(path.read_bytes(), sentinel)

    def test_second_pass_is_idempotent(self) -> None:
        self.install_prerequisites()
        first_code, first, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(first_code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        raw_before = self.policy_path().read_bytes()
        sha_before = hashlib.sha256(raw_before).hexdigest()
        second_code, second, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(second_code, 0, second)
        second_obj = second["dayz_test_run"]
        self.assertEqual(second_obj["policy"], {"state": "existing", "path": str(self.policy_path())})
        self.assertEqual(
            hashlib.sha256(self.policy_path().read_bytes()).hexdigest(), sha_before
        )
        self.assertEqual(self.policy_path().read_bytes(), raw_before)
        first_obj = dict(first["dayz_test_run"])
        first_obj["policy"] = second_obj["policy"]
        self.assertEqual(second_obj, first_obj)

    def test_policy_path_honours_the_environment_variable(self) -> None:
        self.install_prerequisites()
        custom = self.base / "custom-policy" / "policy.json"
        with mock.patch.dict(
            os.environ, {"DAYZ_MCP_LAUNCHER_POLICY": str(custom)}
        ):
            code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy, {"state": "written", "path": str(custom)})
        self.assertTrue(custom.is_file())
        self.assertFalse(self.policy_path().exists())
        self.builder.validate_launcher_policy_source(
            json.loads(custom.read_text(encoding="utf-8"))
        )

    def test_policy_is_blocked_when_a_route_prerequisite_is_missing(self) -> None:
        self.install_prerequisites()
        (self.dayz / "DayZDiag_x64.exe").unlink()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["path"], str(self.policy_path()))
        self.assertIn("dayz_diag", policy["missing"])
        self.assertFalse(self.policy_path().exists())

    # -- policy publication (review R1 P1-1, P2 residual temp) ----------------

    def test_policy_publish_is_create_only_when_another_writer_wins_the_race(self) -> None:
        directory = self.base / "publish"
        directory.mkdir()
        target = directory / "launcher-policy.json"
        target.write_bytes(b"winner\n")
        # Another writer published between the existence check and the publish.
        with mock.patch.object(setup_cmd.os.path, "lexists", return_value=False):
            result = setup_cmd._write_policy_create_only(target, b"loser\n")
        written = result[0] if isinstance(result, tuple) else result
        self.assertFalse(written)
        self.assertEqual(target.read_bytes(), b"winner\n")
        self.assertEqual([entry.name for entry in directory.iterdir()], [target.name])

    def test_policy_publish_reports_a_temp_cleanup_failure(self) -> None:
        directory = self.base / "publish-cleanup"
        directory.mkdir()
        target = directory / "launcher-policy.json"
        with mock.patch.object(
            setup_cmd.os, "unlink", side_effect=PermissionError("denied")
        ):
            result = setup_cmd._write_policy_create_only(target, b"payload\n")
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"payload\n")
        self.assertEqual(result, (True, True))

    def test_policy_report_surfaces_the_temp_cleanup_failure(self) -> None:
        self.install_prerequisites()
        with mock.patch.object(
            setup_cmd, "_write_policy_create_only", return_value=(True, True)
        ):
            code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(
            payload["dayz_test_run"]["policy"],
            {
                "state": "written",
                "path": str(self.policy_path()),
                "temp_cleanup_failed": True,
            },
        )

    # -- informative probes: deadline and isolation (review R1 P1-2) ----------

    @slow_test
    def test_probe_timeout_is_reported_per_prerequisite_and_keeps_ok(self) -> None:
        self.install_prerequisites()
        release = threading.Event()
        self.addCleanup(release.set)

        def hanging_toolchain():
            release.wait(10)
            return (None, None)

        code, payload, _text = self.run_setup(
            launcher_probe=True,
            toolchain_probe=hanging_toolchain,
            probe_timeout_s=1.0,
        )
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertFalse(obj["ready"])
        for name in ("msvc", "windows_sdk"):
            self.assertEqual(
                obj["prerequisites"][name],
                {
                    "ok": False,
                    "path": None,
                    "remedy": setup_cmd._DAYZ_TEST_RUN_REMEDIES[name],
                    "error": "probe_timeout",
                },
            )
        self.assertTrue(obj["prerequisites"]["dayz_tools"]["ok"])
        self.assertTrue(obj["prerequisites"]["steam_client"]["ok"])

    def test_probe_exception_is_diagnosed_and_keeps_ok(self) -> None:
        self.install_prerequisites()

        def broken_toolchain():
            raise RuntimeError("boom")

        code, payload, _text = self.run_setup(
            launcher_probe=True, toolchain_probe=broken_toolchain
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertFalse(obj["ready"])
        for name in ("msvc", "windows_sdk"):
            self.assertFalse(obj["prerequisites"][name]["ok"])
            self.assertEqual(obj["prerequisites"][name]["error"], "probe_failed")
        self.assertTrue(obj["prerequisites"]["dayz_tools"]["ok"])

    def test_launcher_probe_failure_is_diagnosed_and_keeps_ok(self) -> None:
        self.install_prerequisites()

        def broken_launcher():
            raise RuntimeError("registry down")

        code, payload, _text = self.run_setup(launcher_probe=broken_launcher)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertFalse(obj["ready"])
        self.assertFalse(obj["build_ready"])
        self.assertEqual(
            obj.get("launcher"),
            {
                "error": "probe_failed",
                "kind": "compiled",
                "ok": False,
                "projects": [],
                "remedy": LAUNCHER_BUILD_STEP,
            },
        )
        self.assertEqual(obj["next_steps"][-1], LAUNCHER_BUILD_STEP)

    @slow_test
    def test_compiled_launcher_projects_read_runs_inside_the_probe_budget(self) -> None:
        self.install_prerequisites()
        calls: list[bool] = []
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_projects() -> list[str]:
            calls.append(threading.current_thread() is threading.main_thread())
            release.wait(30.0)
            return []

        with mock.patch.object(
            setup_cmd, "_compiled_launcher_projects", side_effect=slow_projects
        ):
            code, payload, _text = self.run_setup(
                launcher_probe=True, probe_timeout_s=1.0
            )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(calls, [False])
        self.assertFalse(obj["launcher"]["ok"])
        self.assertEqual(obj["launcher"]["error"], "probe_timeout")
        self.assertFalse(obj["ready"])

    # -- bridge junction and consumer accreditation (review R1 P1-3) -----------

    def test_policy_bridge_junction_is_accredited_by_the_consumer(self) -> None:
        from dayz_mcp import (
            dayz_test_request,
            dayz_test_tool,
            native_bundle,
            request_path_authority,
        )

        self.install_prerequisites()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        document = json.loads(self.policy_path().read_text(encoding="utf-8"))
        self.builder.validate_launcher_policy_source(document)
        mods_dir = self.state / "mods"
        bridge = mods_dir / "@DayZ_MCP"
        self.assertTrue(setup_cmd._is_junction(mods_dir))
        self.assertTrue(setup_cmd._is_junction(bridge))
        self.assertEqual(Path(mods_dir).resolve(), (self.state / "mods-store").resolve())
        self.assertEqual(Path(bridge).resolve(), self.item.resolve())
        project = document["projects"][0]
        self.assertEqual(
            project["mod_roots"],
            [
                {"path": str(mods_dir), "allow_root_junction": True},
                {"path": str(self.item), "allow_root_junction": False},
            ],
        )
        self.assertEqual(project["mods_root"], str(mods_dir))
        # The policy sets no default base mods: the bridge is the junction
        # mods\@DayZ_MCP the default extra_mods names.
        self.assertEqual(project["default_base_mods"], [])
        # The consumer's own sealing, request composer and accreditation
        # (dayz_test_tool._execute_preflight calls accredit_request_paths)
        # over the policy setup wrote, without launching anything.
        sealed = self.builder.seal_request_policy(document)
        sealed_policies = native_bundle._parse_policy(sealed)
        canonical, _policy = dayz_test_tool.build_run_request(
            sealed_policies, project="ExampleMod", mode="all", preflight=True
        )
        self.assertEqual(json.loads(canonical)["extra_mods"], ["@DayZ_MCP"])
        parsed = dayz_test_request.parse_dayz_test_request(
            canonical, policies=tuple(entry.policy for entry in sealed_policies)
        )
        with request_path_authority.accredit_request_paths(
            parsed, policies=sealed_policies
        ) as accredited:
            self.assertEqual(accredited.identities["base_mods"], ())
            self.assertEqual(len(accredited.identities["extra_mods"]), 1)

    def test_existing_plain_mods_directory_is_blocked_not_replaced(self) -> None:
        self.install_prerequisites()
        mods_dir = self.state / "mods"
        mods_dir.mkdir(parents=True)
        sentinel = mods_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_root_junction", policy["missing"])
        self.assertFalse(setup_cmd._is_junction(mods_dir))
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertFalse((mods_dir / "@DayZ_MCP").exists())
        self.assertFalse(self.policy_path().exists())

    # -- dev root workspace resources (review R1 P1-4) -------------------------

    def test_setup_creates_dev_root_profiles_and_server_config(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        dev_root = self.state / "dayz-test-dev" / "ExampleMod"
        self.assertTrue((dev_root / "_server" / "profiles").is_dir())
        self.assertTrue((dev_root / "_client" / "profiles").is_dir())
        config = dev_root / "_server" / "serverDZ.cfg"
        self.assertTrue(config.is_file())
        self.assertEqual(
            config.read_bytes(),
            b'hostname = "DayZ-MCP test server";\n'
            b'password = "";\n'
            b'passwordAdmin = "";\n'
            b"maxPlayers = 10;\n"
            b"verifySignatures = 0;\n"
            b"forceSameBuild = 0;\n"
            b"disableVoN = 1;\n"
            b"allowFilePatching = 1;\n"
            b"instanceId = 1;\n"
            b"vppDisablePassword = 1;\n"
            b"class Missions\n"
            b"{\n"
            b"    class DayZ\n"
            b"    {\n"
            b'        template = "dayzOffline.chernarusplus";\n'
            b"    };\n"
            b"};\n",
        )

    @slow_test
    def test_setup_server_config_can_start_dayz(self) -> None:
        from dayz_mcp import dayz_test_storage, native_launcher_transaction

        self.install_prerequisites()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        dev_root = self.state / "dayz-test-dev" / "ExampleMod"
        config_text = (dev_root / "_server" / "serverDZ.cfg").read_text(encoding="ascii")

        hostname = re.search(r'^\s*hostname\s*=\s*"([^"]*)"\s*;', config_text, re.M)
        self.assertIsNotNone(hostname, config_text)
        assert hostname is not None
        self.assertTrue(hostname.group(1).strip())
        instance = re.search(r"^\s*instanceId\s*=\s*(\d+)\s*;", config_text, re.M)
        self.assertIsNotNone(instance, config_text)
        assert instance is not None
        self.assertEqual(
            f"storage_{int(instance.group(1))}",
            dayz_test_storage.STORAGE_NAME,
        )
        self.assertRegex(config_text, r"(?m)^\s*allowFilePatching\s*=\s*1\s*;")
        self.assertTrue(native_launcher_transaction._vpp_password_is_disabled(config_text))

    def test_setup_never_overwrites_existing_dev_root_files(self) -> None:
        self.install_prerequisites()
        dev_root = self.state / "dayz-test-dev" / "ExampleMod"
        for role in ("_server", "_client"):
            profiles = dev_root / role / "profiles"
            profiles.mkdir(parents=True)
            (profiles / "keep.txt").write_text("keep", encoding="utf-8")
        config = dev_root / "_server" / "serverDZ.cfg"
        config.write_text("sentinel = 1;\n", encoding="ascii")
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        self.assertEqual(config.read_text(encoding="ascii"), "sentinel = 1;\n")
        for role in ("_server", "_client"):
            self.assertEqual(
                (dev_root / role / "profiles" / "keep.txt").read_text(encoding="utf-8"),
                "keep",
            )

    # -- launcher bundle readiness (review R1 P1-5, P2 registry lock) ---------

    def _write_loadable_launcher_registry(self):
        from dayz_mcp import launcher_registry, native_bundle
        from tests.native_bundle_helpers import write_loadable_bundle

        bundle_root = self.base / "bundle"
        externals = write_loadable_bundle(bundle_root, self.base / "sealed-externals")
        entry = launcher_registry._create_registry_entry_for_test(
            "dayz-test-v1", bundle_root, "dayz-test-launcher.exe"
        )
        registry_dir = self.base / "registry"
        registry_dir.mkdir()
        registry = registry_dir / "approved-launchers.json"
        registry.write_text(
            json.dumps({"format_version": 1, "launchers": [entry]}), encoding="utf-8"
        )
        return bundle_root, externals, registry, launcher_registry, native_bundle

    def test_launcher_bundle_ready_requires_the_verified_closure(self) -> None:
        bundle_root, externals, registry, launcher_registry, native_bundle = (
            self._write_loadable_launcher_registry()
        )
        externals_set = frozenset(os.path.normcase(str(path)) for path in externals)
        with mock.patch.object(
            launcher_registry, "_CANONICAL_REGISTRY", registry
        ), mock.patch.object(
            native_bundle, "_external_paths", return_value=externals_set
        ), mock.patch.object(
            native_bundle,
            "_resolve_addon_tree_steam_directory",
            return_value=None,
        ):
            self.assertTrue(setup_cmd._launcher_bundle_ready())
            self.assertFalse(
                (self.base / "launcher-signers.json").exists(),
                "the read-only probe must not write the signer journal",
            )
            self.assertTrue(setup_cmd._launcher_bundle_ready(project_mod="Example"))
            self.assertFalse(setup_cmd._launcher_bundle_ready(project_mod="OtherMod"))
            # Sol's P1-5: the manifest, PE and request-policy still match, but
            # worker-runtime.json is gone -> the consumer refuses the closure.
            (bundle_root / "worker-runtime.json").unlink()
            self.assertFalse(setup_cmd._launcher_bundle_ready())

    def test_registry_query_does_not_create_the_lock_file(self) -> None:
        from dayz_mcp import launcher_registry

        registry_dir = self.base / "registry-query"
        registry_dir.mkdir()
        registry = registry_dir / "approved-launchers.json"
        with mock.patch.object(launcher_registry, "_CANONICAL_REGISTRY", registry):
            with self.assertRaises(ValueError):
                launcher_registry.read_approved_launcher("dayz-test-v1")
        self.assertEqual(list(registry_dir.iterdir()), [])

    def test_setup_probe_never_takes_the_registry_lock(self) -> None:
        from dayz_mcp import launcher_registry

        calls: list[str] = []

        def forbidden_open(launcher_id: str):
            calls.append(launcher_id)
            raise AssertionError("open_approved_launcher must not be called")

        registry_dir = self.base / "registry-missing"
        registry_dir.mkdir()
        with mock.patch.object(
            launcher_registry, "open_approved_launcher", forbidden_open
        ), mock.patch.object(
            launcher_registry,
            "_CANONICAL_REGISTRY",
            registry_dir / "approved-launchers.json",
        ):
            self.assertFalse(setup_cmd._launcher_bundle_ready())
        self.assertEqual(calls, [])
        self.assertEqual(list(registry_dir.iterdir()), [])

    # -- toolchain detection seams -------------------------------------------

    def test_msvc_detection_uses_injected_vswhere_runner(self) -> None:
        installer = self.program_files / "Microsoft Visual Studio" / "Installer"
        installer.mkdir(parents=True)
        (installer / "vswhere.exe").write_bytes(b"vswhere")
        install_root = self.base / "BuildTools"
        msvc = install_root / "VC" / "Tools" / "MSVC" / "14.44.35207"
        (msvc / "bin" / "Hostx64" / "x64").mkdir(parents=True)
        (msvc / "bin" / "Hostx64" / "x64" / "cl.exe").write_bytes(b"cl")
        (msvc / "lib" / "x64").mkdir(parents=True)
        (msvc / "lib" / "x64" / "libcmt.lib").write_bytes(b"libcmt")
        calls: list[list[str]] = []

        def runner(argv: object, **_kwargs: object) -> SimpleNamespace:
            calls.append([str(part) for part in argv])  # type: ignore[arg-type]
            return _completed(0, str(install_root) + "\r\n", "")

        found = setup_cmd._discover_msvc(
            [self.program_files, self.program_files_x86], runner=runner
        )
        self.assertEqual(found, msvc)
        self.assertEqual(len(calls), 1)
        self.assertIn("Microsoft.VisualCpp.Tools.Host.x64", calls[0])
        self.assertIn("-property", calls[0])
        self.assertEqual(calls[0][calls[0].index("-property") + 1], "installationPath")

    def test_msvc_detection_without_vswhere_result_is_none(self) -> None:
        self.assertIsNone(
            setup_cmd._discover_msvc([self.program_files, self.program_files_x86])
        )

    def test_windows_sdk_detection_reads_given_program_files_roots(self) -> None:
        sdk_version = "10.0.22621.0"
        sdk = self.program_files_x86 / "Windows Kits" / "10"
        (sdk / "Include" / sdk_version / "um").mkdir(parents=True)
        libs = sdk / "Lib" / sdk_version / "um" / "x64"
        libs.mkdir(parents=True)
        for name in ("kernel32.lib", "bcrypt.lib", "BufferOverflowU.lib"):
            (libs / name).write_bytes(b"lib")
        self.assertEqual(
            setup_cmd._discover_windows_sdk([self.program_files, self.program_files_x86]),
            (sdk, sdk_version),
        )
        (libs / "bcrypt.lib").unlink()
        self.assertIsNone(
            setup_cmd._discover_windows_sdk([self.program_files, self.program_files_x86])
        )


    # -- review round 2 (SOL-R2.md) -------------------------------------------

    # -- P1-5: duplicate project names in the sealed bundle --------------------

    def test_launcher_bundle_ready_rejects_duplicate_project_names(self) -> None:
        from dayz_mcp import dayz_test_tool, native_bundle
        from dayz_mcp.dayz_test_request import RequestProjectPolicy

        dev_a = str(self.base / "dev-a")
        dev_b = str(self.base / "dev-b")
        dev_c = str(self.base / "dev-c")
        roots = (r"C:\Windows",)

        def policy(mod: str, dev_root: str) -> RequestProjectPolicy:
            return RequestProjectPolicy(
                mod=mod,
                dev_root=dev_root,
                default_source=r"C:\Windows",
                default_base_mods=(),
                mission_roots=roots,
                mod_roots=roots,
            )

        sealed = (
            SimpleNamespace(policy=policy("Sample", dev_a)),
            SimpleNamespace(policy=policy("Sample", dev_b)),
            SimpleNamespace(policy=policy("Unique", dev_c)),
        )

        @contextmanager
        def fake_loader(_opened: object, *, record_signers: bool = True):
            yield SimpleNamespace(sealed_policies=sealed)

        class _Opened:
            def __enter__(self) -> object:
                return object()

            def __exit__(self, *args: object) -> None:
                return None

        with mock.patch.object(
            native_bundle, "load_verified_bundle", side_effect=fake_loader
        ):
            self.assertFalse(
                setup_cmd._launcher_bundle_ready(
                    opener=lambda _launcher_id: _Opened(), project_mod="Sample"
                )
            )
            self.assertTrue(
                setup_cmd._launcher_bundle_ready(
                    opener=lambda _launcher_id: _Opened(), project_mod="Unique"
                )
            )
        # The consumer refuses the same document with bad_project.
        with self.assertRaises(dayz_test_tool.DayzTestToolError) as raised:
            dayz_test_tool._selected_policy(sealed, "Sample")
        self.assertIn("bad_project", str(raised.exception))

    # -- R2 P1: junction type and physical destination -------------------------

    def test_mods_junction_to_a_foreign_destination_is_blocked(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        foreign = self.base / "Datos"
        foreign.mkdir()
        self.assertTrue(
            setup_cmd._create_directory_link(self.state / "mods", foreign)
        )
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_root_junction", policy["missing"])
        self.assertFalse((foreign / "@DayZ_MCP").exists())
        self.assertEqual([entry.name for entry in foreign.iterdir()], [])
        self.assertFalse(self.policy_path().exists())

    def test_mods_store_reparse_point_is_blocked(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        foreign = self.base / "StoreTarget"
        foreign.mkdir()
        self.assertTrue(
            setup_cmd._create_directory_link(self.state / "mods-store", foreign)
        )
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_store", policy["missing"])
        self.assertFalse(os.path.lexists(str(self.state / "mods")))
        self.assertEqual([entry.name for entry in foreign.iterdir()], [])
        self.assertFalse(self.policy_path().exists())

    def test_bridge_junction_to_a_foreign_destination_is_blocked(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        store.mkdir()
        mods = self.state / "mods"
        self.assertTrue(setup_cmd._create_directory_link(mods, store))
        foreign = self.base / "OtherBridge"
        foreign.mkdir()
        self.assertTrue(
            setup_cmd._create_directory_link(mods / "@DayZ_MCP", foreign)
        )
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_bridge_junction", policy["missing"])
        self.assertEqual([entry.name for entry in foreign.iterdir()], [])
        self.assertFalse(self.policy_path().exists())

    def test_existing_plain_bridge_directory_is_blocked(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        store.mkdir()
        mods = self.state / "mods"
        self.assertTrue(setup_cmd._create_directory_link(mods, store))
        (mods / "@DayZ_MCP").mkdir()
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_bridge_junction", policy["missing"])
        self.assertFalse(self.policy_path().exists())

    def test_valid_existing_mods_layout_is_reused(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        store.mkdir()
        mods = self.state / "mods"
        self.assertTrue(setup_cmd._create_directory_link(mods, store))
        self.assertTrue(
            setup_cmd._create_directory_link(mods / "@DayZ_MCP", self.item)
        )
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        self.assertTrue(setup_cmd._is_junction(mods))
        self.assertTrue(setup_cmd._is_junction(mods / "@DayZ_MCP"))
        self.assertEqual(Path(mods / "@DayZ_MCP").resolve(), self.item.resolve())

    def test_store_bridge_junction_without_mods_is_reused(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        store.mkdir()
        stored_bridge = store / "@DayZ_MCP"
        self.assertTrue(setup_cmd._create_directory_link(stored_bridge, self.item))
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "written")
        mods = self.state / "mods"
        self.assertTrue(setup_cmd._is_junction(mods))
        self.assertEqual(Path(mods).resolve(), store.resolve())
        self.assertTrue(setup_cmd._is_junction(stored_bridge))
        self.assertEqual(Path(stored_bridge).resolve(), self.item.resolve())
        self.assertTrue(obj["ready"])

    def test_a_real_folder_at_the_store_bridge_blocks_a_new_compiled_policy(self) -> None:
        self.install_prerequisites()
        stored_bridge = self.state / "mods-store" / "@DayZ_MCP"
        stored_bridge.mkdir(parents=True)
        sentinel = stored_bridge / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, payload, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_bridge_junction"])
        self.assertEqual(policy["blocked_path"], str(stored_bridge))
        self.assertFalse(os.path.lexists(str(self.state / "mods")))
        self.assertFalse(self.policy_path().exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    @slow_test
    def test_compiled_launcher_answers_as_before_when_the_item_moves(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args(), launcher_probe=True)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        before = self.policy_path().read_bytes()
        item_b = self.base / "ItemB"
        shutil.copytree(self.item, item_b)
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--item", str(item_b)], launcher_probe=True
        )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(
            obj["policy"], {"state": "existing", "path": str(self.policy_path())}
        )
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(
            Path(self.state / "mods" / "@DayZ_MCP").resolve(), self.item.resolve()
        )
        self.assertEqual(obj["launcher"]["kind"], "compiled")
        self.assertTrue(obj["ready"])

    # -- R2 P1: a build must not target the bridge PBO -------------------------

    def test_project_mod_named_like_the_bridge_is_blocked_with_remedy(self) -> None:
        self.install_prerequisites()
        for name in ("DayZ_MCP", "dayz_mcp", "@DayZ_MCP"):
            with self.subTest(project_mod=name):
                code, payload, _text = self.run_setup(
                    ["--project-mod", name, "--project-source", str(self.source)],
                    launcher_probe=True,
                )
                self.assertEqual(code, 0, payload)
                policy = payload["dayz_test_run"]["policy"]
                self.assertEqual(policy["state"], "blocked")
                self.assertIn("project_mod", policy["missing"])
                self.assertIsInstance(policy.get("remedy"), str)
                self.assertTrue(policy["remedy"].strip())
                self.assertFalse(self.policy_path().exists())
                self.assertFalse(os.path.lexists(str(self.state / "mods")))

    def test_blocked_policy_remedy_does_not_lead_next_steps_with_a_compiled_launcher(
        self,
    ) -> None:
        self.install_prerequisites()
        for probe in (True, False):
            with self.subTest(launcher_probe=probe):
                code, payload, _text = self.run_setup(
                    ["--project-mod", "DayZ_MCP", "--project-source", str(self.source)],
                    launcher_probe=probe,
                )
                self.assertEqual(code, 0, payload)
                obj = payload["dayz_test_run"]
                policy = obj["policy"]
                self.assertEqual(policy["state"], "blocked")
                self.assertIsInstance(policy.get("remedy"), str)
                self.assertTrue(policy["remedy"].strip())
                self.assertNotIn(policy["remedy"], obj["next_steps"])
                self.assertEqual(
                    obj["next_steps"],
                    [] if probe else [LAUNCHER_BUILD_STEP],
                )

    # -- R2 P1: dev_root/junctions never reach inside the source ---------------

    def test_dev_root_server_component_junction_inside_source_is_blocked(self) -> None:
        self.install_prerequisites()
        dev_root = self.base / "DevRoot"
        dev_root.mkdir()
        self.assertTrue(
            setup_cmd._create_directory_link(dev_root / "_server", self.source)
        )
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(dev_root)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("project_dev_root", policy["missing"])
        self.assertFalse((self.source / "profiles").exists())
        self.assertFalse((self.source / "serverDZ.cfg").exists())
        self.assertEqual([entry.name for entry in self.source.iterdir()], [])
        self.assertFalse((dev_root / "_client").exists())
        self.assertFalse(self.policy_path().exists())

    def test_dev_root_reparse_point_is_blocked(self) -> None:
        self.install_prerequisites()
        real = self.base / "RealDev"
        real.mkdir()
        link = self.base / "DevLink"
        self.assertTrue(setup_cmd._create_directory_link(link, real))
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(link)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("project_dev_root", policy["missing"])
        self.assertEqual([entry.name for entry in real.iterdir()], [])
        self.assertFalse(self.policy_path().exists())

    def test_dev_root_that_contains_the_source_is_blocked(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(self.base)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("project_dev_root", policy["missing"])
        self.assertFalse(self.policy_path().exists())

    # -- R2 P1: preparation runs on the main thread, no write in a probe thread -

    @slow_test
    def test_policy_preparation_runs_in_main_thread_after_probe_timeout(self) -> None:
        self.install_prerequisites()
        release = threading.Event()
        self.addCleanup(release.set)

        def hanging_toolchain() -> tuple[object, object]:
            release.wait(10)
            return (None, None)

        threads: list[bool] = []
        real_write = setup_cmd._write_policy_create_only

        def recording_write(path: Path, payload: bytes):
            threads.append(threading.current_thread() is threading.main_thread())
            return real_write(path, payload)

        with mock.patch.object(
            setup_cmd, "_write_policy_create_only", side_effect=recording_write
        ):
            code, payload, _text = self.run_setup(
                self.policy_args(),
                launcher_probe=True,
                toolchain_probe=hanging_toolchain,
                probe_timeout_s=1.0,
            )
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["prerequisites"]["msvc"]["error"], "probe_timeout")
        self.assertEqual(obj["policy"]["state"], "written")
        self.assertTrue(self.policy_path().is_file())
        self.assertEqual(threads, [True])

    # -- R2 P1: no partial destination on a failed publication -----------------

    def test_policy_publication_never_leaves_a_partial_destination(self) -> None:
        directory = self.base / "publish-partial"
        directory.mkdir()
        target = directory / "launcher-policy.json"
        payload = b'{"format_version":1,"projects":[]}\n'
        real_fsync = os.fsync
        calls = {"count": 0}

        def flaky_fsync(descriptor: int) -> None:
            calls["count"] += 1
            if calls["count"] >= 2:
                raise OSError(errno.ENOSPC, "no space left on device")
            real_fsync(descriptor)

        with mock.patch.object(
            setup_cmd.os,
            "link",
            side_effect=OSError(errno.EOPNOTSUPP, "no hard links"),
        ), mock.patch.object(setup_cmd.os, "fsync", side_effect=flaky_fsync):
            try:
                result = setup_cmd._write_policy_create_only(target, payload)
            except OSError:
                self.assertFalse(
                    os.path.lexists(str(target)),
                    "a failed publication left a partial policy behind",
                )
            else:
                self.assertTrue(result[0])
                self.assertEqual(target.read_bytes(), payload)
        written, _cleanup = setup_cmd._write_policy_create_only(target, payload)
        self.assertEqual(json.loads(target.read_bytes().decode("utf-8")),
                         {"format_version": 1, "projects": []})
        self.assertFalse(written)
        self.assertEqual([entry.name for entry in directory.iterdir()], [target.name])

    def test_policy_publication_without_create_only_primitive_raises(self) -> None:
        directory = self.base / "publish-unsupported"
        directory.mkdir()
        target = directory / "launcher-policy.json"
        unsupported = OSError(errno.EOPNOTSUPP, "operation not supported")
        with mock.patch.object(
            setup_cmd.os, "rename", side_effect=unsupported
        ), mock.patch.object(
            setup_cmd.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "no links")
        ):
            with self.assertRaises(OSError):
                setup_cmd._write_policy_create_only(target, b"{}\n")
        self.assertFalse(os.path.lexists(str(target)))
        self.assertEqual(list(directory.iterdir()), [])

    def test_server_config_publication_never_leaves_a_partial_file(self) -> None:
        dev_root = self.base / "DevCfg"
        with mock.patch.object(
            setup_cmd.os,
            "fsync",
            side_effect=OSError(errno.ENOSPC, "no space left on device"),
        ):
            ok = setup_cmd._prepare_dev_root(dev_root)
        self.assertFalse(ok)
        config = dev_root / "_server" / "serverDZ.cfg"
        self.assertFalse(os.path.lexists(str(config)))
        leftovers = [
            entry.name for entry in (dev_root / "_server").iterdir()
            if entry.name != "profiles"
        ]
        self.assertEqual(leftovers, [])

    # -- review round 3 (SOL-R3.md) -------------------------------------------

    def _install_valid_mods_layout(self) -> Path:
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        store.mkdir()
        mods = self.state / "mods"
        self.assertTrue(setup_cmd._create_directory_link(mods, store))
        return mods

    def test_build_output_addons_junction_into_the_workshop_item_is_blocked(self) -> None:
        self.install_prerequisites()
        mods = self._install_valid_mods_layout()
        (mods / "@Sample").mkdir()
        self.assertTrue(
            setup_cmd._create_directory_link(
                mods / "@Sample" / "Addons", self.item / "Addons"
            )
        )
        code, payload, _text = self.run_setup(
            ["--project-mod", "Sample", "--project-source", str(self.source)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("build_output", policy["missing"])
        self.assertTrue(str(policy.get("blocked_path", "")).strip())
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(os.path.lexists(str(self.state / "build-temp")))
        self.assertFalse(os.path.lexists(str(self.state / "dayz-test-dev")))

    def test_build_output_project_junction_into_the_workshop_item_is_blocked(self) -> None:
        self.install_prerequisites()
        mods = self._install_valid_mods_layout()
        self.assertTrue(setup_cmd._create_directory_link(mods / "@Sample", self.item))
        code, payload, _text = self.run_setup(
            ["--project-mod", "Sample", "--project-source", str(self.source)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("build_output", policy["missing"])
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(os.path.lexists(str(self.state / "build-temp")))

    def test_dev_root_under_a_junction_alias_into_the_source_is_blocked(self) -> None:
        self.install_prerequisites()
        alias = self.base / "Alias"
        self.assertTrue(setup_cmd._create_directory_link(alias, self.source))
        dev_root = alias / "Dev"
        self.assertFalse(os.path.lexists(str(dev_root)))
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(dev_root)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("project_dev_root", policy["missing"])
        self.assertEqual(
            os.path.normcase(str(alias)),
            os.path.normcase(str(policy.get("blocked_path"))),
        )
        self.assertFalse(os.path.lexists(str(dev_root)))
        self.assertEqual([entry.name for entry in self.source.iterdir()], [])
        self.assertFalse(self.policy_path().exists())

    def test_policy_destination_under_a_junction_alias_into_the_source_is_blocked(self) -> None:
        self.install_prerequisites()
        alias = self.base / "Alias"
        self.assertTrue(setup_cmd._create_directory_link(alias, self.source))
        dev_root = self.base / "DevOutside"
        custom_policy = alias / "out" / "launcher-policy.json"
        with mock.patch.dict(
            os.environ, {"DAYZ_MCP_LAUNCHER_POLICY": str(custom_policy)}
        ):
            code, payload, _text = self.run_setup(
                self.policy_args() + ["--project-dev-root", str(dev_root)],
                launcher_probe=True,
            )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("policy_write", policy["missing"])
        self.assertEqual(
            os.path.normcase(str(alias)),
            os.path.normcase(str(policy.get("blocked_path"))),
        )
        self.assertFalse(self.policy_path().exists())
        self.assertEqual([entry.name for entry in self.source.iterdir()], [])
        self.assertFalse(os.path.lexists(str(dev_root)))
        self.assertFalse(os.path.lexists(str(self.state / "build-temp")))
        self.assertFalse(os.path.lexists(str(self.state / "mods")))

    def test_build_temp_root_junction_into_the_source_blocks_before_any_write(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        temp_dir = self.state / "build-temp"
        self.assertTrue(setup_cmd._create_directory_link(temp_dir, self.source))
        dev_root = self.base / "DevOutside"
        code, payload, _text = self.run_setup(
            self.policy_args() + ["--project-dev-root", str(dev_root)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("build_temp_root", policy["missing"])
        self.assertEqual(
            os.path.normcase(str(temp_dir)),
            os.path.normcase(str(policy.get("blocked_path"))),
        )
        self.assertEqual([entry.name for entry in self.source.iterdir()], [])
        self.assertFalse(os.path.lexists(str(dev_root)))
        self.assertFalse(os.path.lexists(str(self.state / "mods")))
        self.assertFalse(self.policy_path().exists())


    @slow_test
    def test_existing_policy_read_runs_under_the_probe_deadline(self) -> None:
        self.install_prerequisites()
        path = self.policy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        sentinel = b'{"sentinel": true}\n'
        path.write_bytes(sentinel)
        release = threading.Event()
        self.addCleanup(release.set)
        real_lexists = os.path.lexists
        target = os.path.normcase(os.path.normpath(str(path)))

        def hanging_lexists(candidate: object) -> bool:
            if os.path.normcase(os.path.normpath(str(candidate))) == target:
                release.wait(10)
            return real_lexists(str(candidate))

        started = time.monotonic()
        with mock.patch.object(
            setup_cmd.os.path, "lexists", side_effect=hanging_lexists
        ):
            code, payload, _text = self.run_setup(
                self.policy_args(), launcher_probe=True, probe_timeout_s=1.0
            )
        elapsed = time.monotonic() - started
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy.get("error"), "probe_timeout")
        self.assertEqual(policy.get("path"), str(path))
        self.assertLess(elapsed, 8)
        self.assertEqual(path.read_bytes(), sentinel)
        for name in ("mods", "mods-store", "build-temp", "dayz-test-dev"):
            self.assertFalse(os.path.lexists(str(self.state / name)))

    @slow_test
    def test_policy_layout_read_runs_under_the_probe_deadline(self) -> None:
        self.install_prerequisites()
        release = threading.Event()
        self.addCleanup(release.set)
        real_physical = setup_cmd._physical_path
        source_folded = os.path.normcase(str(self.source))

        def hanging_physical(path: Path) -> str | None:
            if os.path.normcase(str(path)) == source_folded:
                release.wait(10)
            return real_physical(path)

        started = time.monotonic()
        with mock.patch.object(
            setup_cmd, "_physical_path", side_effect=hanging_physical
        ):
            code, payload, _text = self.run_setup(
                self.policy_args(),
                launcher_probe=True,
                probe_timeout_s=1.0,
            )
        elapsed = time.monotonic() - started
        release.set()
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy.get("error"), "probe_timeout")
        self.assertLess(elapsed, 8)
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(os.path.lexists(str(self.state / "build-temp")))
        self.assertFalse(os.path.lexists(str(self.state / "mods")))

    # -- review round 4 (SOL-R4.md) -------------------------------------------

    def _create_real_junction_or_skip(self, link: Path, target: Path) -> None:
        if os.name != "nt":
            self.skipTest("requires Windows junctions (_winapi.CreateJunction)")
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        except (ImportError, AttributeError, OSError) as error:
            self.skipTest(f"cannot create a real junction in this temporary: {error}")

    def test_directory_link_detects_a_real_junction_without_os_path_isjunction(
        self,
    ) -> None:
        # Python 3.11 has no os.path.isjunction; a rerun must still see the
        # junctions setup made, or it blocks a valid layout.
        target = self.state / "junction-target"
        target.mkdir(parents=True)
        link = self.state / "junction-link"
        self._create_real_junction_or_skip(link, target)
        with mock.patch.object(setup_cmd.os.path, "isjunction", None, create=True):
            self.assertTrue(setup_cmd._is_junction(link))
            self.assertTrue(setup_cmd._is_directory_link(link))
            self.assertFalse(setup_cmd._is_directory_link(target))

    def test_build_output_under_mods_store_junction_into_the_workshop_item_is_blocked(
        self,
    ) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        (store / "@Sample").mkdir(parents=True)
        addons = store / "@Sample" / "Addons"
        self._create_real_junction_or_skip(addons, self.item / "Addons")
        self.assertFalse(os.path.lexists(str(self.state / "mods")))
        code, payload, _text = self.run_setup(
            ["--project-mod", "Sample", "--project-source", str(self.source)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("build_output", policy["missing"])
        self.assertEqual(
            os.path.normcase(os.path.normpath(str(addons))),
            os.path.normcase(os.path.normpath(str(policy.get("blocked_path")))),
        )
        self.assertFalse(os.path.lexists(str(self.state / "mods")))
        self.assertFalse(os.path.lexists(str(self.state / "build-temp")))
        self.assertFalse(os.path.lexists(str(self.state / "dayz-test-dev")))
        self.assertFalse(self.policy_path().exists())
        self.assertEqual(
            sorted(entry.name for entry in (self.item / "Addons").iterdir()),
            ["DayZ_MCP.pbo"],
        )

    def test_build_output_through_an_existing_mods_junction_into_the_workshop_item_is_blocked(
        self,
    ) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        store = self.state / "mods-store"
        store.mkdir()
        mods = self.state / "mods"
        self._create_real_junction_or_skip(mods, store)
        (mods / "@Sample").mkdir()
        addons = mods / "@Sample" / "Addons"
        self._create_real_junction_or_skip(addons, self.item / "Addons")
        code, payload, _text = self.run_setup(
            ["--project-mod", "Sample", "--project-source", str(self.source)],
            launcher_probe=True,
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("build_output", policy["missing"])
        self.assertTrue(str(policy.get("blocked_path", "")).strip())
        self.assertFalse(self.policy_path().exists())
        self.assertEqual(
            sorted(entry.name for entry in (self.item / "Addons").iterdir()),
            ["DayZ_MCP.pbo"],
        )

    def _lexists_held_on_call(
        self, target: Path, held_from_call: int
    ) -> tuple[threading.Event, dict[str, int], object, list[threading.Thread]]:
        release = threading.Event()
        real_lexists = os.path.lexists
        normalized = os.path.normcase(os.path.normpath(str(target)))
        calls = {"count": 0}
        held: list[threading.Thread] = []
        lock = threading.Lock()

        def release_and_join() -> None:
            release.set()
            for thread in held:
                # The abandoned read would otherwise run on while the
                # temporary directory is cleaned up.
                thread.join()

        self.addCleanup(release_and_join)

        def hanging_lexists(candidate: object) -> bool:
            if os.path.normcase(os.path.normpath(str(candidate))) == normalized:
                with lock:
                    calls["count"] += 1
                    position = calls["count"]
                if position >= held_from_call:
                    held.append(threading.current_thread())
                    # The read waits out the whole probe budget: a stall that
                    # lets it finish would already fail the test's bound.
                    release.wait(_PROBE_BUDGET_S)
            return real_lexists(str(candidate))

        return release, calls, hanging_lexists, held

    @slow_test
    def test_repeated_policy_rule_check_runs_under_the_probe_deadline(self) -> None:
        self.install_prerequisites()
        release, calls, hanging_lexists, held = self._lexists_held_on_call(
            self.state / "build-temp", 2
        )
        started = time.monotonic()
        with (
            _held_joins(held, _PROBE_BUDGET_S),
            mock.patch.object(
                setup_cmd.os.path, "lexists", side_effect=hanging_lexists
            ),
        ):
            code, payload, _text = self.run_setup(
                self.policy_args(),
                launcher_probe=True,
                probe_timeout_s=_PROBE_BUDGET_S,
            )
        elapsed = time.monotonic() - started
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(calls["count"], 2)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy.get("error"), "probe_timeout")
        self.assertLess(elapsed, _PROBE_BUDGET_S / 2.0)
        self.assertFalse(self.policy_path().exists())
        for name in ("mods", "mods-store", "build-temp", "dayz-test-dev"):
            self.assertFalse(os.path.lexists(str(self.state / name)))

    @slow_test
    def test_post_junction_policy_rule_check_runs_under_the_probe_deadline(self) -> None:
        self.install_prerequisites()
        release, calls, hanging_lexists, held = self._lexists_held_on_call(
            self.state / "build-temp", 3
        )
        started = time.monotonic()
        with (
            _held_joins(held, _PROBE_BUDGET_S),
            mock.patch.object(
                setup_cmd.os.path, "lexists", side_effect=hanging_lexists
            ),
        ):
            code, payload, _text = self.run_setup(
                self.policy_args(),
                launcher_probe=True,
                probe_timeout_s=_PROBE_BUDGET_S,
            )
        elapsed = time.monotonic() - started
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy.get("error"), "probe_timeout")
        self.assertGreaterEqual(calls["count"], 3)
        self.assertLess(elapsed, _PROBE_BUDGET_S / 2.0)
        self.assertFalse(self.policy_path().exists())
        dev_root = self.state / "dayz-test-dev" / "ExampleMod"
        self.assertFalse(os.path.lexists(str(dev_root / "_server")))
        self.assertFalse(os.path.lexists(str(dev_root / "_client")))


class PythonPolicyExistingOnlyTest(unittest.TestCase):
    """A policy without project flags is validated even with no mod folder."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.policy_path = self.root / "launcher-policy.json"
        self.environ = {"USERPROFILE": str(self.root / "home")}

    def plan(
        self,
        item_root: Path | None = None,
        environ: dict[str, str] | None = None,
    ) -> dict[str, object]:
        return setup_cmd._plan_python_existing_policy_only(
            environ=self.environ if environ is None else environ,
            policy_path=self.policy_path,
            item_root=item_root,
        )

    def test_a_damaged_policy_is_invalid_without_a_mod_folder_or_user_base(self) -> None:
        self.policy_path.write_bytes(b"not json\n")
        for item_root, environ in (
            (None, self.environ),
            (self.root / "item", {"USERPROFILE": ""}),
            (None, {"USERPROFILE": ""}),
        ):
            with self.subTest(item_root=item_root, environ=environ):
                result = self.plan(item_root, environ)
                self.assertEqual(result["state"], "blocked")
                self.assertEqual(result["missing"], ["policy_invalid"])
                self.assertIsInstance(result.get("remedy"), str)
                self.assertNotIn("detail", result)
                self.assertEqual(result["remedy"], setup_cmd._POLICY_INVALID_REMEDY)

    def test_a_policy_the_builder_refuses_is_invalid_without_a_mod_folder(self) -> None:
        self.policy_path.write_text(
            '{"format_version": 1, "projects": []}\n', encoding="utf-8"
        )
        result = self.plan()
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["missing"], ["policy_invalid"])

    def test_a_policy_the_builder_refuses_says_which_key_failed(self) -> None:
        self.policy_path.write_text(
            '{"format_version": 1, "projects": []}\n', encoding="utf-8"
        )
        result = self.plan()
        where = "projects: must be a list of 1 to 128 projects"
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["missing"], ["policy_invalid"])
        self.assertEqual(result["detail"], where)
        self.assertEqual(result["remedy"], f"{setup_cmd._POLICY_INVALID_REMEDY}: {where}")

    def test_the_detail_names_the_project_and_the_missing_aliases(self) -> None:
        source = make_fixture_source(self.root)
        project = source["projects"][0]
        del project["mission_aliases"]["livonia"]
        del project["mission_aliases"]["sakhal"]
        self.policy_path.write_text(json.dumps(source), encoding="utf-8")
        result = self.plan()
        where = "projects[0] (ExampleMod): mission_aliases: missing livonia, sakhal"
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["detail"], where)
        self.assertTrue(result["remedy"].endswith(f": {where}"))

    def test_a_missing_builder_blocks_without_a_mod_folder(self) -> None:
        self.policy_path.write_text("{}\n", encoding="utf-8")
        with mock.patch.object(setup_cmd, "_policy_document_valid", return_value=None):
            result = self.plan()
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["missing"], [setup_cmd._LAUNCHER_BUILDER_MISSING])

    def test_a_good_policy_stays_existing_without_a_mod_folder(self) -> None:
        self.policy_path.write_text("{}\n", encoding="utf-8")
        before = self.policy_path.read_bytes()
        with mock.patch.object(setup_cmd, "_policy_document_valid", return_value=True):
            for item_root, environ in (
                (None, self.environ),
                (self.root / "item", {"USERPROFILE": ""}),
            ):
                with self.subTest(item_root=item_root, environ=environ):
                    result = self.plan(item_root, environ)
                    self.assertEqual(
                        result,
                        {"state": "existing", "path": str(self.policy_path)},
                    )
        self.assertEqual(self.policy_path.read_bytes(), before)


class PythonPolicyPlanDetailTest(unittest.TestCase):
    """The other policy_invalid answers of the plan carry the same detail."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.local = self.root / "local"
        self.policy_path = self.local / "DayZ_MCP" / "launcher-policy.json"
        self.policy_path.parent.mkdir(parents=True)
        self.home = self.root / "home"
        self.source = self.root / "ExampleMod"
        self.source.mkdir()
        self.environ = {"LOCALAPPDATA": str(self.local), "USERPROFILE": str(self.home)}
        self.prerequisites = {
            name: {"ok": True, "path": str(self.root / name)}
            for name in setup_cmd._PYTHON_POLICY_PREREQUISITES
        }

    def plan(self) -> dict[str, object]:
        return setup_cmd._plan_python_launcher_policy(
            environ=self.environ,
            prerequisites=self.prerequisites,
            item_root=self.root / "item",
            project_mod="ExampleMod",
            project_source=str(self.source),
            project_dev_root=None,
        )

    def test_an_existing_policy_the_builder_refuses_says_which_key_failed(self) -> None:
        self.policy_path.write_text(
            '{"format_version": 1, "projects": []}\n', encoding="utf-8"
        )
        result = self.plan()
        where = "projects: must be a list of 1 to 128 projects"
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["missing"], ["policy_invalid"])
        self.assertEqual(result["detail"], where)
        self.assertEqual(result["remedy"], f"{setup_cmd._POLICY_INVALID_REMEDY}: {where}")

    def test_a_policy_full_of_projects_says_where_when_one_more_is_added(self) -> None:
        source = make_fixture_source(
            self.root / "fixture", mods=tuple(f"Mod{index}" for index in range(128))
        )
        self.policy_path.write_text(json.dumps(source), encoding="utf-8")
        result = self.plan()
        where = "projects: must be a list of 1 to 128 projects"
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["missing"], ["policy_invalid"])
        self.assertEqual(result["detail"], where)
        self.assertTrue(result["remedy"].endswith(f": {where}"))


@unittest.skipUnless(sys.platform == "win32", "requires Windows")
class PythonLauncherSetupTest(unittest.TestCase):
    """The Python launcher: starter project, policy updates, install and report."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.builder = importlib.import_module("build_native_launcher")

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.local_appdata = self.base / "LocalAppData"
        self.local_appdata.mkdir()
        self.state = self.local_appdata / "DayZ_MCP"
        self.home = self.base / "home"
        self.home.mkdir()
        self.user_base = self.home / "DayZ_MCP"
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        (self.venv_root / "pyvenv.cfg").write_text("home = C:\\Python\n", encoding="utf-8")
        self.venv_python = self.venv_root / "Scripts" / "python.exe"
        write_fake_x64_pe(self.venv_python)
        self.cli_dir = self.base / "clis"
        self.cli_dir.mkdir()
        self.claude_exe = self.cli_dir / "claude.exe"
        self.codex_exe = self.cli_dir / "codex.exe"
        write_fake_x64_pe(self.claude_exe)
        write_fake_x64_pe(self.codex_exe)

        self.steam = self.base / "Steam"
        self.lib_one = self.base / "LibraryOne"
        self.lib_two = self.base / "LibraryTwo"
        self._write_libraryfolders()
        self.dayz = self.lib_two / "steamapps" / "common" / "DayZ"
        self.dayz.mkdir(parents=True)
        (self.dayz / "DayZ_x64.exe").write_bytes(b"dayz")
        self.item = (
            self.lib_two / "steamapps" / "workshop" / "content" / "221100" / "123"
        )
        (self.item / "Addons").mkdir(parents=True)
        self.pbo_bytes = b"fake-pbo-bytes"
        (self.item / "Addons" / "DayZ_MCP.pbo").write_bytes(self.pbo_bytes)
        self.pbo_sha = hashlib.sha256(self.pbo_bytes).hexdigest()
        (self.item / "VERSION.json").write_text(
            json.dumps({"version": "1.6", "pbo_sha256": self.pbo_sha}),
            encoding="utf-8",
        )
        self.wheel_version_file = self.base / "wheel_VERSION.json"
        self.wheel_version_file.write_text(
            json.dumps({"version": "1.6", "pbo_sha256": self.pbo_sha}),
            encoding="utf-8",
        )
        self.program_files_x86 = self.base / "ProgramFilesX86"
        self.program_files = self.base / "ProgramFiles"
        self.program_files_x86.mkdir()
        self.program_files.mkdir()
        self.source = self.base / "ExampleMod"
        self.source.mkdir()
        self.source_two = self.base / "SecondMod"
        self.source_two.mkdir()
        self.source_third = self.base / "ThirdMod"
        self.source_third.mkdir()
        self.source_elsewhere = self.base / "elsewhere" / "ExampleMod"
        self.source_elsewhere.mkdir(parents=True)
        self.runner = FakeRunner()
        self.register_calls: list[dict[str, object]] = []
        # No approved-launchers.json beside the package: the Python launcher.
        self.launcher_registry = self.base / "registry-absent" / "approved-launchers.json"
        self.install_calls: list[tuple[str, str, bool]] = []
        self.install_error: BaseException | None = None

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local_appdata),
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "PATH": str(self.cli_dir),
                "ProgramFiles(x86)": str(self.program_files_x86),
                "ProgramFiles": str(self.program_files),
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(reset_instance_context_for_tests)
        self._patches = [
            mock.patch.object(setup_cmd, "installed_venv_root", return_value=self.venv_root),
            mock.patch.object(setup_cmd, "_wheel_version_path", return_value=self.wheel_version_file),
            mock.patch.object(setup_cmd, "WORKSHOP_ITEM_ID", "123"),
            mock.patch.object(
                install_mcp, "register_transaction", side_effect=self._fake_register
            ),
            mock.patch.object(setup_cmd, "_windows_known_profile", return_value=self.home),
            mock.patch.object(setup_cmd, "_in_packaged_process", return_value=False),
            mock.patch.object(
                launcher_registry, "_CANONICAL_REGISTRY", self.launcher_registry
            ),
            mock.patch.object(windows_launcher, "install", new=self._fake_install),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_register(self, provider: object, desired: object, **kwargs: object) -> None:
        self.register_calls.append(
            {"provider": provider, "desired": desired, "kwargs": kwargs}
        )

    def _fake_install(
        self, policy_path: object, launcher_id: str = "dayz-test-v1"
    ) -> dict[str, object]:
        path = Path(policy_path)
        self.install_calls.append(
            (str(path), launcher_id, threading.current_thread() is threading.main_thread())
        )
        if self.install_error is not None:
            raise self.install_error
        document = json.loads(path.read_text(encoding="utf-8"))
        return {
            "launcher_id": launcher_id,
            "root": str(
                self.local_appdata / "DayZ_MCP" / "windows-launchers" / launcher_id
            ),
            "policy_source": str(path),
            "manifest_sha256": "0" * 64,
            "projects": [project["mod"] for project in document["projects"]],
        }

    def _write_libraryfolders(self) -> None:
        steamapps = self.steam / "steamapps"
        steamapps.mkdir(parents=True)

        def escaped(path: Path) -> str:
            return str(path).replace("\\", "\\\\")

        text = (
            '"libraryfolders"\n{\n'
            f'    "0"\n    {{\n        "path"    "{escaped(self.lib_one)}"\n'
            '        "apps"\n        {\n            "228980"    "100"\n        }\n    }\n'
            f'    "1"\n    {{\n        "path"    "{escaped(self.lib_two)}"\n'
            '        "apps"\n        {\n            "221100"    "200"\n        }\n    }\n'
            "}\n"
        )
        (steamapps / "libraryfolders.vdf").write_text(text, encoding="utf-8")

    def fake_registry(self, hive: str, subkey: str, value: str) -> str | None:
        if (hive, subkey, value) == setup_cmd.dayz_tools_paths.REGISTRY_STEAM_KEYS[0]:
            return str(self.steam)
        return None

    @property
    def tools_root(self) -> Path:
        return self.steam / "steamapps" / "common" / "DayZ Tools"

    @property
    def missions_root(self) -> Path:
        return self.lib_two / "steamapps" / "common" / "DayZServer" / "mpmissions"

    @property
    def msvc_root(self) -> Path:
        return (
            self.program_files_x86
            / "Microsoft Visual Studio"
            / "2022"
            / "BuildTools"
            / "VC"
            / "Tools"
            / "MSVC"
            / "14.44.35207"
        )

    @property
    def sdk_root(self) -> Path:
        return self.program_files_x86 / "Windows Kits" / "10"

    def install_prerequisites(self) -> None:
        addon_builder = self.tools_root / "Bin" / "AddonBuilder" / "AddonBuilder.exe"
        addon_builder.parent.mkdir(parents=True, exist_ok=True)
        addon_builder.write_bytes(b"addon-builder")
        (self.steam / "steamclient.dll").write_bytes(b"steam-client")
        (self.dayz / "DayZDiag_x64.exe").write_bytes(b"dayz-diag")
        for mission in VANILLA_MISSIONS:
            (self.missions_root / mission).mkdir(parents=True, exist_ok=True)
        (self.msvc_root / "bin" / "Hostx64" / "x64").mkdir(parents=True, exist_ok=True)
        (self.msvc_root / "bin" / "Hostx64" / "x64" / "cl.exe").write_bytes(b"cl")
        (self.msvc_root / "lib" / "x64").mkdir(parents=True, exist_ok=True)
        (self.msvc_root / "lib" / "x64" / "libcmt.lib").write_bytes(b"libcmt")
        sdk_version = "10.0.22621.0"
        (self.sdk_root / "Include" / sdk_version / "um").mkdir(parents=True, exist_ok=True)
        sdk_lib = self.sdk_root / "Lib" / sdk_version / "um" / "x64"
        sdk_lib.mkdir(parents=True, exist_ok=True)
        for name in ("kernel32.lib", "bcrypt.lib", "BufferOverflowU.lib"):
            (sdk_lib / name).write_bytes(b"lib")

    def run_setup(
        self,
        args: list[str] | None = None,
        *,
        launcher_probe: object = True,
        **kwargs: object,
    ) -> tuple[int, dict[str, object], str]:
        if args is None:
            args = []
        probe: Callable[[], bool] | None
        if launcher_probe is None:
            probe = None
        elif callable(launcher_probe):
            probe = launcher_probe  # type: ignore[assignment]
        else:
            probe = lambda: bool(launcher_probe)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = setup_cmd.main(
                ["--json", "--claude-exe", str(self.claude_exe), "--codex-exe", str(self.codex_exe)]
                + args,
                runner=self.runner,  # type: ignore[arg-type]
                registry=self.fake_registry,  # type: ignore[arg-type]
                token_factory=lambda: "test-key-123",
                launcher_probe=probe,  # type: ignore[arg-type]
                **kwargs,  # type: ignore[arg-type]
            )
        text = buffer.getvalue()
        return code, json.loads(text), text

    def policy_path(self) -> Path:
        return self.state / "launcher-policy.json"

    def previous_policy(self) -> Path:
        return self.state / "launcher-policy.json.previous"

    def starter_source(self, mod: str = "MyFirstMod") -> Path:
        return self.user_base / "projects" / mod

    def policy_args(self, mod: str = "ExampleMod", source: Path | None = None) -> list[str]:
        return [
            "--project-mod",
            mod,
            "--project-source",
            str(self.source if source is None else source),
        ]

    def policy_document(self) -> dict[str, object]:
        document = json.loads(self.policy_path().read_text(encoding="utf-8"))
        self.builder.validate_launcher_policy_source(document)
        return document

    def tree_state(self, root: Path) -> dict[str, tuple[int, int, bytes | None]]:
        state: dict[str, tuple[int, int, bytes | None]] = {}
        for current, dirs, files in os.walk(root, followlinks=False):
            base = Path(current)
            for name in sorted(dirs) + sorted(files):
                path = base / name
                info = path.lstat()
                content = None
                if path.is_file() and not path.is_symlink():
                    content = path.read_bytes()
                state[str(path.relative_to(root))] = (
                    info.st_mode,
                    info.st_mtime_ns,
                    content,
                )
        return state

    def hashed_tree(self, root: Path) -> dict[str, tuple[int, str]]:
        result: dict[str, tuple[int, str]] = {}
        for current, dirs, files in os.walk(root, followlinks=False):
            base = Path(current)
            for name in sorted(dirs):
                path = base / name
                result[str(path.relative_to(root)) + "\\"] = (0, "dir")
            for name in sorted(files):
                path = base / name
                content = path.read_bytes()
                result[str(path.relative_to(root))] = (
                    len(content),
                    hashlib.sha256(content).hexdigest(),
                )
        return result

    def plain_tree(self, root: Path) -> dict[str, tuple[int, str]]:
        result: dict[str, tuple[int, str]] = {}
        for current, dirs, files in os.walk(root, followlinks=False):
            base = Path(current)
            dirs[:] = [name for name in dirs if not setup_cmd._is_junction(base / name)]
            for name in sorted(dirs):
                result[str((base / name).relative_to(root)) + "\\"] = (0, "dir")
            for name in sorted(files):
                path = base / name
                content = path.read_bytes()
                result[str(path.relative_to(root))] = (
                    len(content),
                    hashlib.sha256(content).hexdigest(),
                )
        return result

    def copy_item(self, name: str) -> Path:
        destination = self.base / name
        shutil.copytree(self.item, destination)
        return destination

    def bridge_paths(self) -> tuple[Path, Path]:
        mods_dir = self.user_base / "mods"
        return mods_dir, mods_dir / "@DayZ_MCP"

    def read_link_target(self, link: Path) -> str:
        target = os.readlink(str(link))
        for prefix in ("\\\\?\\", "\\??\\"):
            if target.startswith(prefix):
                target = target[len(prefix) :]
                break
        return target

    def assert_link_to(self, link: Path, target: Path) -> None:
        self.assertTrue(setup_cmd._is_junction(link), link)
        self.assertEqual(
            os.path.normcase(os.path.normpath(self.read_link_target(link))),
            os.path.normcase(os.path.normpath(str(target))),
        )

    def replace_bridge(self, target: Path) -> None:
        mods_dir, bridge = self.bridge_paths()
        self.assertTrue(setup_cmd._is_junction(mods_dir))
        os.rmdir(str(bridge))
        self.assertTrue(setup_cmd._create_directory_link(bridge, target))

    def edit_policy(self, change: Callable[[dict[str, object]], None]) -> bytes:
        document = self.policy_document()
        change(document)
        self.builder.validate_launcher_policy_source(document)
        payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        self.policy_path().write_bytes(payload)
        return payload

    @slow_test
    def test_explicit_steam_is_used_with_explicit_game_and_item(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(
            [
                "--steam",
                str(self.steam),
                "--dayz",
                str(self.dayz),
                "--item",
                str(self.item),
            ]
        )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertTrue(obj["prerequisites"]["steam_client"]["ok"])
        self.assertTrue(obj["prerequisites"]["dayz_tools"]["ok"])
        self.assertEqual(obj["policy"]["state"], "written")

    # -- daemon game folder ---------------------------------------------------

    @slow_test
    def test_game_in_another_folder_reaches_the_daemon_entry(self) -> None:
        from dayz_mcp import daemon, dayz_tools_paths, host_config, process_lifecycle
        from dayz_mcp.server_cli import parse_server_tail_silent

        self.install_prerequisites()
        expected = str(self.dayz)
        with mock.patch.object(
            dayz_tools_paths, "default_game_path", return_value=self.base / "not-default"
        ):
            code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        entry = payload["stdio_entry"]
        args = list(entry["args"])
        self.assertIn("--game-path", args)
        self.assertEqual(args[args.index("--game-path") + 1], expected)
        desired = self.register_calls[0]["desired"]
        spec = desired["CLAUDE"]
        spec_args = list(spec.arguments)
        self.assertIn("--game-path", spec_args)
        self.assertEqual(spec_args[spec_args.index("--game-path") + 1], expected)
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.state / "daemon-authority"
        )
        self.assertIsNotNone(record)
        assert isinstance(record, dict)
        daemon_block = record["daemon"]
        self.assertIsInstance(daemon_block, dict)
        assert isinstance(daemon_block, dict)
        argv = list(daemon_block["argv"])
        self.assertIn("--game-path", argv)
        self.assertEqual(argv[argv.index("--game-path") + 1], expected)

        parsed = parse_server_tail_silent(args[2:])
        self.assertEqual(parsed.status, "parsed")
        namespace = parsed.namespace
        self.assertIsNotNone(namespace)
        assert namespace is not None
        game_path = daemon._lifecycle_game_path(
            SimpleNamespace(game_path=namespace.game_path)
        )
        lifecycle = object.__new__(process_lifecycle.ProcessLifecycle)
        lifecycle.game_path = Path(game_path).resolve()
        project = self.policy_document()["projects"][0]
        diag = Path(str(project["diag_executable"]))
        self.assertEqual(diag.resolve(), (self.dayz / "DayZDiag_x64.exe").resolve())
        self.assertIsNone(lifecycle._canonical_error(diag))

    @slow_test
    def test_default_game_folder_gets_no_game_path(self) -> None:
        from dayz_mcp import dayz_tools_paths

        self.install_prerequisites()
        steam_lower = str(self.dayz).replace("\\", "/").lower()
        with mock.patch.object(
            dayz_tools_paths,
            "default_game_path",
            return_value=Path(steam_lower),
        ):
            code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        args = list(payload["stdio_entry"]["args"])
        self.assertNotIn("--game-path", args)

    @slow_test
    def test_policy_naming_a_missing_dayz_is_not_ready(self) -> None:
        from dayz_mcp import host_config

        self.install_prerequisites()
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        document = self.policy_document()
        project = document["projects"][0]
        missing_diag = self.base / "MovedDrive" / "DayZ" / "DayZDiag_x64.exe"
        project["diag_executable"] = str(missing_diag)
        project["game_directory"] = str(missing_diag.parent)
        self.builder.validate_launcher_policy_source(document)
        self.policy_path().write_text(json.dumps(document), encoding="utf-8")
        before = self.policy_path().read_bytes()
        installs_before = list(self.install_calls)

        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "existing")
        self.assertFalse(obj["ready"])
        self.assertIn("launcher", obj["missing"])
        launcher = obj["launcher"]
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["error"], setup_cmd._PYTHON_LAUNCHER_GAME_MISSING)
        remedy = launcher["remedy"]
        self.assertIsInstance(remedy, str)
        self.assertIn(str(self.policy_path()), remedy)
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertNotIn("&&", remedy)
        self.assertNotIn(".previous", remedy)
        self.assertIn(remedy, obj["next_steps"])
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(self.install_calls, installs_before)
        record = host_config.read_daemon_authority(
            "dayz-mcp", authority_dir=self.state / "daemon-authority"
        )
        self.assertIsNotNone(record)
        assert isinstance(record, dict)
        argv = list(record["daemon"]["argv"])
        if "--game-path" in argv:
            value = argv[argv.index("--game-path") + 1]
            self.assertNotEqual(
                os.path.normcase(value), os.path.normcase(str(missing_diag.parent))
            )
            self.assertEqual(os.path.normcase(value), os.path.normcase(str(self.dayz)))
        fields = list(payload["stdio_entry"]["args"])
        if "--game-path" in fields:
            value = fields[fields.index("--game-path") + 1]
            self.assertEqual(os.path.normcase(value), os.path.normcase(str(self.dayz)))
        self.assertTrue(self.register_calls)
        spec_args = list(self.register_calls[0]["desired"]["CLAUDE"].arguments)
        if "--game-path" in spec_args:
            value = spec_args[spec_args.index("--game-path") + 1]
            self.assertEqual(os.path.normcase(value), os.path.normcase(str(self.dayz)))

    def test_an_invalid_policy_does_not_fail_setup_or_register_a_relative_game_path(
        self,
    ) -> None:
        from dayz_mcp import host_config, server_cli

        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        self.policy_path().write_text(
            json.dumps(
                {
                    "format_version": 1,
                    "projects": [
                        {
                            "mod": "ExampleMod",
                            "default_source": {
                                "path": str(self.source),
                                "allow_root_junction": False,
                            },
                            "diag_executable": r"relative\DayZDiag_x64.exe",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        before = self.policy_path().read_bytes()

        code, payload, _text = self.run_setup(self.policy_args())

        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"], payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        self.assertIn("policy_invalid", obj["policy"]["missing"])
        self.assertEqual(self.policy_path().read_bytes(), before)
        for args in (
            list(payload["stdio_entry"]["args"]),
            list(host_config.read_daemon_authority(
                "dayz-mcp", authority_dir=self.state / "daemon-authority"
            )["daemon"]["argv"]),
            list(self.register_calls[0]["desired"]["CLAUDE"].arguments),
        ):
            if "--game-path" in args:
                value = args[args.index("--game-path") + 1]
                self.assertIsNotNone(server_cli.validate_game_path(value))
                self.assertTrue(os.path.isabs(value), value)
                self.assertTrue(Path(value).is_dir(), value)

    # -- first setup ----------------------------------------------------------

    @slow_test
    def test_first_setup_without_flags_creates_the_starter_project_and_installs(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(
            set(obj),
            {
                "build_ready",
                "launcher",
                "missing",
                "next_steps",
                "policy",
                "prerequisites",
                "ready",
            },
        )
        self.assertEqual(
            set(obj["prerequisites"]),
            {"dayz_tools", "dayz_diag", "steam_client", "dayz_server_missions"},
        )
        for name in ("dayz_tools", "dayz_diag", "steam_client", "dayz_server_missions"):
            self.assertTrue(obj["prerequisites"][name]["ok"], name)
        self.assertTrue(obj["ready"])
        self.assertTrue(obj["build_ready"])
        self.assertEqual(obj["missing"], [])
        self.assertEqual(obj["next_steps"], [])
        starter = self.starter_source()
        self.assertEqual(
            obj["policy"],
            {
                "state": "written",
                "path": str(self.policy_path()),
                "project": {"mod": "MyFirstMod", "source": str(starter)},
            },
        )
        self.assertEqual(
            self.install_calls, [(str(self.policy_path()), "dayz-test-v1", True)]
        )
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )
        self.assertFalse((self.user_base / "launcher-policy.json").exists())
        document = self.policy_document()
        project = document["projects"][0]
        self.assertEqual(project["mod"], "MyFirstMod")
        self.assertEqual(
            project["default_source"], {"path": str(starter), "allow_root_junction": False}
        )
        self.assertEqual(
            project["dev_root"],
            {
                "path": str(self.user_base / "dayz-test-dev" / "MyFirstMod"),
                "allow_root_junction": False,
            },
        )
        self.assertEqual(project["mods_root"], str(self.user_base / "mods"))
        self.assertEqual(project["build_temp_root"], str(self.user_base / "build-temp"))
        self.assertEqual(
            project["mod_roots"],
            [
                {"path": str(self.user_base / "mods"), "allow_root_junction": True},
                {"path": str(self.item), "allow_root_junction": False},
            ],
        )
        self.assertEqual(project["default_base_mods"], [])
        mods_dir = self.user_base / "mods"
        store = self.user_base / "mods-store"
        self.assertTrue(setup_cmd._is_junction(mods_dir))
        self.assertTrue(setup_cmd._is_junction(mods_dir / "@DayZ_MCP"))
        self.assertEqual(Path(mods_dir).resolve(), store.resolve())
        self.assertEqual((mods_dir / "@DayZ_MCP").resolve(), self.item.resolve())
        self.assertTrue((store / "@MyFirstMod" / "Addons").is_dir())
        self.assertTrue((self.user_base / "build-temp").is_dir())
        dev_root = self.user_base / "dayz-test-dev" / "MyFirstMod"
        self.assertTrue((dev_root / "_server" / "profiles").is_dir())
        self.assertTrue((dev_root / "_client" / "profiles").is_dir())
        self.assertTrue((dev_root / "_server" / "serverDZ.cfg").is_file())
        from dayz_mcp import starter_project

        starter_files = starter_project.files("MyFirstMod")
        self.assertIn("config.cpp", starter_files)
        for relative, content in starter_files.items():
            self.assertEqual((starter / relative).read_bytes(), content, relative)

    @slow_test
    def test_second_setup_without_flags_changes_no_file_and_installs_again(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup([])
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        before_user = self.tree_state(self.user_base)
        before_policy = (
            self.policy_path().read_bytes(),
            self.policy_path().stat().st_mtime_ns,
        )
        code, second, _text = self.run_setup([])
        self.assertEqual(code, 0, second)
        obj = second["dayz_test_run"]
        self.assertEqual(
            obj["policy"], {"state": "existing", "path": str(self.policy_path())}
        )
        self.assertEqual(self.tree_state(self.user_base), before_user)
        self.assertEqual(
            (self.policy_path().read_bytes(), self.policy_path().stat().st_mtime_ns),
            before_policy,
        )
        self.assertFalse(self.previous_policy().exists())
        self.assertEqual(len(self.install_calls), 2)
        self.assertEqual(
            self.install_calls[1], (str(self.policy_path()), "dayz-test-v1", True)
        )
        self.assertTrue(obj["ready"])
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )

    @slow_test
    def test_existing_starter_folder_is_used_as_it_is(self) -> None:
        self.install_prerequisites()
        starter = self.starter_source()
        starter.mkdir(parents=True)
        sentinel = starter / "own.txt"
        sentinel.write_text("keep", encoding="utf-8")
        before = self.tree_state(starter)
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        self.assertEqual(self.tree_state(starter), before)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertFalse((starter / "config.cpp").exists())

    @slow_test
    def test_project_folder_that_cannot_be_created_writes_no_policy(self) -> None:
        self.install_prerequisites()
        self.user_base.mkdir(parents=True)
        blocker = self.user_base / "projects"
        blocker.write_text("not a folder", encoding="utf-8")
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        self.assertEqual(obj["policy"]["missing"], ["project_folder"])
        self.assertEqual(obj["policy"]["path"], str(self.policy_path()))
        self.assertFalse(self.policy_path().exists())
        self.assertEqual(self.install_calls, [])

    # -- the starter files themselves -----------------------------------------

    def test_starter_mod_files_have_the_shape_of_a_loadable_mod(self) -> None:
        from dayz_mcp import starter_project

        files = starter_project.files("MyFirstMod")
        config = files["config.cpp"].decode("utf-8")
        scripts = [name for name in files if name.endswith(".c")]
        self.assertEqual(len(scripts), 1)
        script = files[scripts[0]].decode("utf-8")
        for text in (config, script):
            self.assertEqual(text.count("{"), text.count("}"))
        self.assertIn("class CfgPatches", config)
        self.assertIn("class CfgMods", config)
        self.assertIn("class MyFirstMod", config)
        self.assertIn('dir = "MyFirstMod";', config)
        self.assertIn("missionScriptModule", config)
        referenced = re.findall(r'files\[\]\s*=\s*\{"([^"]+)"\}', config)
        self.assertTrue(referenced)
        for entry in referenced:
            self.assertTrue(entry.startswith("MyFirstMod/"), entry)
            relative = entry.split("/", 1)[1]
            self.assertTrue(
                any(name.startswith(relative + "/") for name in files),
                f"no starter file under {relative}",
            )
        self.assertIn("[MyFirstMod] loaded", script)
        self.assertIn("modded class MissionServer", script)
        self.assertIn("OnMissionStart", script)
        # The game's own scripts close functions with `}`; only the class
        # keeps `};`, which is what a new modder copies from here.
        self.assertTrue(script.endswith("\t}\n};\n"), script)
        self.assertEqual(script.count("};"), 1)

    def test_starter_folder_and_files_inherit_the_permissions_of_a_plain_one(
        self,
    ) -> None:
        from dayz_mcp import starter_project

        projects = self.base / "inherited-projects"
        projects.mkdir()
        starter = projects / "MyFirstMod"
        self.assertTrue(
            setup_cmd._prepare_starter_project(
                starter, starter_project.files("MyFirstMod")
            )
        )
        plain_folder = projects / "plain-folder"
        os.mkdir(plain_folder)
        plain_file = projects / "plain-file.txt"
        with open(plain_file, "wb") as handle:
            handle.write(b"plain")
        self.assertEqual(_dacl_sddl(starter), _dacl_sddl(plain_folder))
        self.assertEqual(
            _dacl_sddl(starter / "config.cpp"), _dacl_sddl(plain_file)
        )

    # -- flagged project and policy updates -----------------------------------

    @slow_test
    def test_setup_with_flags_writes_the_policy_and_the_mod_folder(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(
            obj["policy"],
            {
                "state": "written",
                "path": str(self.policy_path()),
                "project": {"mod": "ExampleMod", "source": str(self.source)},
            },
        )
        document = self.policy_document()
        self.assertEqual(len(document["projects"]), 1)
        self.assertTrue(
            (self.user_base / "mods-store" / "@ExampleMod" / "Addons").is_dir()
        )
        self.assertTrue((self.user_base / "mods" / "@ExampleMod" / "Addons").is_dir())
        dev_root = self.user_base / "dayz-test-dev" / "ExampleMod"
        self.assertEqual(document["projects"][0]["dev_root"]["path"], str(dev_root))
        self.assertTrue((dev_root / "_server" / "serverDZ.cfg").is_file())
        self.assertEqual(
            self.install_calls, [(str(self.policy_path()), "dayz-test-v1", True)]
        )

    @slow_test
    def test_setup_with_flags_adds_another_project_and_keeps_the_previous_policy(self) -> None:
        self.install_prerequisites()
        first_code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(first_code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        original_bytes = self.policy_path().read_bytes()
        first_project = json.loads(original_bytes.decode("utf-8"))["projects"][0]

        second_args = self.policy_args("SecondMod", self.source_two)
        code, second, _text = self.run_setup(second_args)
        self.assertEqual(code, 0, second)
        obj = second["dayz_test_run"]
        self.assertEqual(
            obj["policy"],
            {
                "state": "updated",
                "path": str(self.policy_path()),
                "project": {"mod": "SecondMod", "source": str(self.source_two)},
            },
        )
        document = self.policy_document()
        self.assertEqual([p["mod"] for p in document["projects"]], ["ExampleMod", "SecondMod"])
        self.assertEqual(document["projects"][0], first_project)
        added = document["projects"][1]
        self.assertEqual(added["default_source"]["path"], str(self.source_two))
        self.assertEqual(
            added["dev_root"]["path"],
            str(self.user_base / "dayz-test-dev" / "SecondMod"),
        )
        self.assertEqual(added["mods_root"], str(self.user_base / "mods"))
        self.assertTrue(
            (self.user_base / "mods-store" / "@SecondMod" / "Addons").is_dir()
        )
        self.assertTrue((self.user_base / "mods-store" / "@ExampleMod" / "Addons").is_dir())
        self.assertEqual(self.previous_policy().read_bytes(), original_bytes)
        self.assertEqual(len(self.install_calls), 2)
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["ExampleMod", "SecondMod"]}
        )
        # The same flags again are existing, for good.
        after_update = self.policy_path().read_bytes()
        third_code, third, _text = self.run_setup(second_args)
        self.assertEqual(third_code, 0, third)
        self.assertEqual(
            third["dayz_test_run"]["policy"],
            {"state": "existing", "path": str(self.policy_path())},
        )
        self.assertEqual(self.policy_path().read_bytes(), after_update)
        self.assertEqual(self.policy_document()["projects"][0], first_project)

    @slow_test
    def test_same_mod_with_another_source_is_blocked_with_a_remedy(self) -> None:
        self.install_prerequisites()
        first_code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(first_code, 0, first)
        before = self.policy_path().read_bytes()
        code, payload, _text = self.run_setup(
            self.policy_args("ExampleMod", self.source_elsewhere)
        )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["project_source"])
        remedy = policy.get("remedy")
        self.assertIsInstance(remedy, str)
        self.assertIn(str(self.source), remedy)
        self.assertIn("--project-mod", remedy)
        self.assertIn("move", remedy.casefold())
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertFalse(self.previous_policy().exists())
        # The installed policy still serves the project the report names.
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["ExampleMod"]}
        )
        self.assertEqual(len(self.install_calls), 2)

    @slow_test
    def test_project_source_folder_must_be_named_like_the_mod(self) -> None:
        self.install_prerequisites()
        other = self.base / "otra_carpeta"
        other.mkdir()
        spaced = self.base / "mi-mod de prueba"
        spaced.mkdir()
        for folder, proposes_mod_flag in ((other, True), (spaced, False)):
            with self.subTest(folder=folder.name):
                code, payload, _text = self.run_setup(
                    self.policy_args("OtroMod", folder)
                )
                self.assertEqual(code, 0, payload)
                policy = payload["dayz_test_run"]["policy"]
                self.assertEqual(policy["state"], "blocked")
                self.assertEqual(policy["missing"], ["project_source"])
                remedy = policy.get("remedy")
                self.assertIsInstance(remedy, str)
                self.assertIn(str(folder), remedy)
                self.assertIn("OtroMod", remedy)
                if proposes_mod_flag:
                    self.assertIn("--project-mod otra_carpeta", remedy)
                else:
                    self.assertNotIn("--project-mod", remedy)
                self.assertFalse(self.policy_path().exists())

    @slow_test
    def test_project_source_folder_name_matches_the_mod_ignoring_case(self) -> None:
        self.install_prerequisites()
        folder = self.base / "lower-case" / "examplemod"
        folder.mkdir(parents=True)
        code, payload, _text = self.run_setup(self.policy_args("ExampleMod", folder))
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "written")
        document = self.policy_document()
        self.assertEqual(
            document["projects"][0]["default_source"]["path"], str(folder)
        )

    @slow_test
    def test_renamed_project_folder_updates_the_policy(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")

        def change(document: dict[str, object]) -> None:
            document["projects"][0]["client_extra_args"] = ["-dologs"]

        before = self.edit_policy(change)
        old_project = json.loads(json.dumps(self.policy_document()["projects"][0]))
        moved = self.base / "renamed" / "ExampleMod"
        moved.parent.mkdir()
        shutil.move(str(self.source), str(moved))
        installs = len(self.install_calls)
        code, payload, _text = self.run_setup(self.policy_args("ExampleMod", moved))
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(
            obj["policy"],
            {
                "state": "updated",
                "path": str(self.policy_path()),
                "project": {"mod": "ExampleMod", "source": str(moved)},
            },
        )
        document = self.policy_document()
        self.assertEqual(len(document["projects"]), 1)
        project = document["projects"][0]
        old_project["default_source"]["path"] = str(moved)
        self.assertEqual(project, old_project)
        self.assertEqual(project["client_extra_args"], ["-dologs"])
        self.assertEqual(self.previous_policy().read_bytes(), before)
        self.assertEqual(len(self.install_calls), installs + 1)
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["ExampleMod"]}
        )
        self.assertTrue(obj["ready"])
        # The same flags again change nothing.
        after_update = self.policy_path().read_bytes()
        after_mtime = self.policy_path().stat().st_mtime_ns
        code, repeat, _text = self.run_setup(self.policy_args("ExampleMod", moved))
        self.assertEqual(code, 0, repeat)
        self.assertEqual(
            repeat["dayz_test_run"]["policy"],
            {"state": "existing", "path": str(self.policy_path())},
        )
        self.assertEqual(self.policy_path().read_bytes(), after_update)
        self.assertEqual(self.policy_path().stat().st_mtime_ns, after_mtime)

    @slow_test
    def test_the_source_folder_name_remedy_updates_the_policy_when_followed(self) -> None:
        import shlex

        from dayz_mcp import build_report

        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        registered = self.base / "registered-elsewhere"
        shutil.move(str(self.source), str(registered))

        def register_other_name(document: dict[str, object]) -> None:
            document["projects"][0]["default_source"]["path"] = str(registered)

        self.edit_policy(register_other_name)
        report = build_report.source_folder_name_report(str(registered), "ExampleMod")
        text = build_report.remediation(report)
        tokens = shlex.split(text, posix=False)
        start = tokens.index("setup") + 1
        args: list[str] = []
        takes_value = False
        for token in tokens[start:]:
            if token.startswith("--"):
                args.append(token)
                takes_value = token in ("--project-mod", "--project-source")
            elif takes_value:
                args.append(token.strip('"'))
                takes_value = False
            else:
                break
        self.assertEqual(args[:2], ["--json", "--project-mod"])
        self.assertEqual(args[2], "ExampleMod")
        self.assertEqual(args[3], "--project-source")
        moved = Path(args[4])
        self.assertIn(str(moved), text)
        self.assertEqual(moved.name, "ExampleMod")
        registered.rename(moved)
        code, payload, _text = self.run_setup(args)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "updated")
        self.assertTrue(moved.is_dir())
        self.assertEqual(self.policy_document()["projects"][0]["default_source"]["path"], str(moved))

    @slow_test
    def test_invalid_policy_is_blocked_and_left_untouched(self) -> None:
        self.install_prerequisites()
        self.state.mkdir(parents=True, exist_ok=True)
        for sentinel in (b'{"format_version": 1, "projects": []}\n', b"not json\n"):
            with self.subTest(sentinel=sentinel):
                self.policy_path().write_bytes(sentinel)
                before = self.policy_path().stat().st_mtime_ns
                code, payload, _text = self.run_setup(self.policy_args())
                self.assertEqual(code, 0, payload)
                policy = payload["dayz_test_run"]["policy"]
                self.assertEqual(policy["state"], "blocked")
                self.assertEqual(policy["missing"], ["policy_invalid"])
                self.assertIsInstance(policy.get("remedy"), str)
                self.assertEqual(self.policy_path().read_bytes(), sentinel)
                self.assertEqual(self.policy_path().stat().st_mtime_ns, before)
                self.assertFalse(self.previous_policy().exists())
                self.assertFalse((self.user_base / "mods").exists())
                self.assertEqual(self.install_calls, [])

    @slow_test
    def test_policy_that_changed_since_it_was_read_is_not_overwritten(self) -> None:
        self.install_prerequisites()
        first_code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(first_code, 0, first)
        racing_writer = b'{"changed": true}\n'
        real_prepare = setup_cmd._prepare_dev_root

        def racing_prepare(dev_root: Path, **kwargs: object) -> bool:
            ok = real_prepare(dev_root, **kwargs)  # type: ignore[arg-type]
            self.policy_path().write_bytes(racing_writer)
            return ok

        with mock.patch.object(setup_cmd, "_prepare_dev_root", side_effect=racing_prepare):
            code, payload, _text = self.run_setup(
                self.policy_args("SecondMod", self.source_two)
            )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["policy_changed"])
        self.assertIsInstance(policy.get("remedy"), str)
        self.assertEqual(self.policy_path().read_bytes(), racing_writer)
        self.assertFalse(self.previous_policy().exists())

    @slow_test
    def test_interrupted_policy_replace_keeps_the_previous_policy(self) -> None:
        self.install_prerequisites()
        first_code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(first_code, 0, first)
        original = self.policy_path().read_bytes()
        real_replace = os.replace
        target = os.path.normcase(os.path.normpath(str(self.policy_path())))

        def failing_replace(src: object, dst: object) -> None:
            if os.path.normcase(os.path.normpath(str(dst))) == target:
                raise OSError("simulated interruption")
            real_replace(src, dst)

        with mock.patch.object(setup_cmd.os, "replace", side_effect=failing_replace):
            code, payload, _text = self.run_setup(
                self.policy_args("SecondMod", self.source_two)
            )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["policy_write"])
        self.assertEqual(self.policy_path().read_bytes(), original)
        leftovers = [
            entry.name
            for entry in self.state.iterdir()
            if entry.name.endswith(".tmp") or entry.name.startswith(".")
        ]
        self.assertEqual(leftovers, [])
        if self.previous_policy().exists():
            self.assertEqual(self.previous_policy().read_bytes(), original)

    # -- the consumer of the layout -------------------------------------------

    @slow_test
    def test_first_run_layout_is_accredited_by_the_consumer(self) -> None:
        from dayz_mcp import (
            dayz_test_request,
            dayz_test_tool,
            dayz_test_worker,
            native_bundle,
            request_path_authority,
        )

        self.install_prerequisites()
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        document = self.policy_document()
        sealed = self.builder.seal_request_policy(document)
        sealed_policies = native_bundle._parse_policy(sealed)
        canonical, _policy = dayz_test_tool.build_run_request(
            sealed_policies, project="MyFirstMod", mode="all", preflight=True
        )
        parsed = dayz_test_request.parse_dayz_test_request(
            canonical, policies=tuple(entry.policy for entry in sealed_policies)
        )
        with request_path_authority.accredit_request_paths(
            parsed, policies=sealed_policies
        ) as accredited:
            # The policy sets no default base mods: the bridge is the junction
            # mods\@DayZ_MCP the default extra_mods names, accredited once.
            self.assertEqual(accredited.identities["base_mods"], ())
            self.assertEqual(len(accredited.identities["extra_mods"]), 1)
        selected = next(
            entry for entry in sealed_policies if entry.policy.mod == "MyFirstMod"
        )
        runtime_document = self.builder.derive_worker_runtime(document)
        runtime = dayz_test_worker.worker_runtime_from_document(
            runtime_document,
            "MyFirstMod",
            document["projects"][0]["dev_root"]["path"],
        )
        directories = dayz_test_worker._effective_directories(parsed.payload, runtime)
        mission = dayz_test_worker._mission(parsed.payload, runtime)
        expected_mod_dir = str(self.user_base / "mods" / "@MyFirstMod")
        self.assertIn(
            os.path.normcase(expected_mod_dir),
            [os.path.normcase(item) for item in directories],
        )
        with request_path_authority.accredit_runtime_resolved_paths(
            selected, directories=directories, mission=mission
        ):
            pass
        # The first run of a project that was never built needs the project's
        # mod folder: without it the consumer refuses the layout.
        shutil.rmtree(self.user_base / "mods-store" / "@MyFirstMod")
        with self.assertRaises(ValueError) as raised:
            with request_path_authority.accredit_runtime_resolved_paths(
                selected, directories=directories, mission=mission
            ):
                pass
        self.assertEqual(str(raised.exception), "invalid_dayz_test_path_authority")

    # -- what can be absent or fail -------------------------------------------

    @slow_test
    def test_without_dayz_tools_the_policy_is_written_and_build_ready_is_false(self) -> None:
        self.install_prerequisites()
        (self.tools_root / "Bin" / "AddonBuilder" / "AddonBuilder.exe").unlink()
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "written")
        self.assertFalse(obj["prerequisites"]["dayz_tools"]["ok"])
        self.assertTrue(obj["ready"])
        self.assertFalse(obj["build_ready"])
        self.assertEqual(obj["missing"], [])
        self.assertEqual(len(obj["next_steps"]), 1)
        step = obj["next_steps"][0]
        self.assertIn(setup_cmd._DAYZ_TEST_RUN_REMEDIES["dayz_tools"], step)
        self.assertIn("build mods", step)
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )

    @slow_test
    def test_failing_installer_is_reported_and_keeps_ok_and_exit_code(self) -> None:
        self.install_prerequisites()
        self.install_error = RuntimeError("bundle could not be written")
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "written")
        self.assertFalse(obj["ready"])
        self.assertIn("launcher", obj["missing"])
        launcher = obj["launcher"]
        self.assertEqual(launcher["kind"], "python")
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["projects"], [])
        self.assertEqual(launcher["error"], "python_launcher_install_failed")
        self.assertIsInstance(launcher["remedy"], str)
        self.assertIn("dayz-mcp setup --json", launcher["remedy"])
        self.assertIn(launcher["remedy"], obj["next_steps"])
        self.assertEqual(launcher["detail"], "bundle could not be written")
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_an_identity_open_failure_reports_its_detail_and_names_the_folder(
        self,
    ) -> None:
        self.install_prerequisites()
        folder = (
            "C:\\Users\\someone\\AppData\\Local\\..\\..\\..\\..\\DayZ_MCP"
            "\\projects\\MyFirstMod"
        )
        self.install_error = ValueError(
            f"identity_open_failed:{folder}\nsecond line of the error"
        )
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        launcher = obj["launcher"]
        self.assertEqual(launcher["error"], "python_launcher_install_failed")
        self.assertEqual(launcher["detail"], f"identity_open_failed:{folder}")
        remedy = launcher["remedy"]
        self.assertIn(folder, remedy)
        self.assertIn("cannot open", remedy)
        self.assertIn(f'icacls "{folder}" /reset /T', remedy)
        self.assertNotIn("remove", remedy)
        self.assertIn("dayz-mcp setup --json again", remedy)
        self.assertIn(remedy, obj["next_steps"])
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_a_long_installer_message_is_cut_to_its_first_line_and_300_chars(
        self,
    ) -> None:
        self.install_prerequisites()
        self.install_error = ValueError("x" * 500 + "\nTraceback (most recent call last)")
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        launcher = payload["dayz_test_run"]["launcher"]
        self.assertEqual(launcher["error"], "python_launcher_install_failed")
        self.assertEqual(launcher["detail"], "x" * 300)
        self.assertEqual(
            launcher["remedy"], setup_cmd._PYTHON_LAUNCHER_INSTALL_REMEDY
        )

    @slow_test
    def test_a_busy_installed_bundle_names_its_own_error_and_remedy(self) -> None:
        self.install_prerequisites()
        self.install_error = windows_launcher.WindowsLauncherError(
            "windows_launcher_bundle_in_use: a file of the installed bundle is "
            "open in another process; close it and try again"
        )
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "written")
        self.assertFalse(obj["ready"])
        launcher = obj["launcher"]
        self.assertEqual(launcher["kind"], "python")
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["error"], "python_launcher_bundle_in_use")
        self.assertNotIn("detail", launcher)
        remedy = launcher["remedy"]
        self.assertIsInstance(remedy, str)
        self.assertIn("dayz_test_stop", remedy)
        self.assertIn("MCP clients", remedy)
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertIn(remedy, obj["next_steps"])
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_not_verified_python_launcher_stops_ready(self) -> None:
        self.install_prerequisites()
        code, payload, _text = self.run_setup([], launcher_probe=False)
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertFalse(obj["ready"])
        self.assertFalse(obj["build_ready"])
        self.assertEqual(obj["missing"], ["launcher"])
        launcher = obj["launcher"]
        self.assertEqual(launcher["kind"], "python")
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["projects"], [])
        self.assertEqual(launcher["error"], "python_launcher_not_verified")
        self.assertIsInstance(launcher["remedy"], str)
        self.assertTrue(launcher["remedy"].strip())
        self.assertEqual(obj["next_steps"], [launcher["remedy"]])

    @slow_test
    def test_a_probe_that_fails_or_times_out_after_install_reports_no_projects(self) -> None:
        self.install_prerequisites()

        def failing() -> bool:
            raise RuntimeError("the probe could not read the bundle")

        release = threading.Event()
        self.addCleanup(release.set)

        def stuck() -> bool:
            release.wait(30.0)
            return True

        # The same budget bounds every read of the disk before the probe: a
        # tenth of a second was too short for them on a busy machine.
        for label, probe, budget in (
            ("failed", failing, 5.0),
            ("timeout", stuck, 1.0),
        ):
            with self.subTest(probe=label):
                if self.policy_path().exists():
                    self.policy_path().unlink()
                code, payload, _text = self.run_setup(
                    [], launcher_probe=probe, probe_timeout_s=budget
                )
                self.assertEqual(code, 0, payload)
                obj = payload["dayz_test_run"]
                self.assertEqual(obj["policy"]["state"], "written")
                launcher = obj["launcher"]
                self.assertEqual(launcher["kind"], "python")
                self.assertFalse(launcher["ok"])
                self.assertEqual(launcher["projects"], [])
                self.assertEqual(
                    launcher["error"],
                    "probe_timeout" if label == "timeout" else "probe_failed",
                )
                self.assertFalse(obj["ready"])
                self.assertIn("launcher", obj["missing"])

    # -- an installation without the builder leaves the policy alone ----------

    @slow_test
    def test_installed_copy_without_the_builder_blocks_and_keeps_the_policy(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        sentinel = self.policy_path().read_bytes()
        # A wheel install always carries build_native_launcher; without it the
        # installation is incomplete and setup must not touch the policy.
        with mock.patch.dict(sys.modules, {"build_native_launcher": None}):
            code, payload, _text = self.run_setup(
                self.policy_args("SecondMod", self.source_two)
            )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], [setup_cmd._LAUNCHER_BUILDER_MISSING])
        self.assertIn("reinstall", policy["remedy"])
        self.assertIn("incomplete", policy["remedy"])
        self.assertEqual(self.policy_path().read_bytes(), sentinel)
        self.assertFalse(self.previous_policy().exists())
        self.assertFalse((self.user_base / "mods-store" / "@SecondMod").exists())
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_a_missing_builder_writes_no_policy_at_all(self) -> None:
        self.install_prerequisites()
        with mock.patch.dict(sys.modules, {"build_native_launcher": None}):
            code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], [setup_cmd._LAUNCHER_BUILDER_MISSING])
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(self.starter_source().exists())
        self.assertEqual(self.install_calls, [])
        self.assertFalse(obj["ready"])
        self.assertEqual(obj["launcher"]["projects"], [])

    # -- the starter project is written under the single write rule ------------

    def _junction_or_skip(self, link: Path, target: Path) -> None:
        if os.name != "nt":
            self.skipTest("requires Windows junctions")
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        except (ImportError, AttributeError, OSError) as error:
            self.skipTest(f"cannot create a real junction in this temporary: {error}")

    @slow_test
    def test_starter_creation_blocks_when_projects_becomes_a_junction_to_the_item(
        self,
    ) -> None:
        self.install_prerequisites()
        real_prepare = setup_cmd._prepare_dev_root
        projects = self.user_base / "projects"

        def racing_prepare(dev_root: Path, **kwargs: object) -> bool:
            ok = real_prepare(dev_root, **kwargs)  # type: ignore[arg-type]
            self._junction_or_skip(projects, self.item)
            return ok

        with mock.patch.object(setup_cmd, "_prepare_dev_root", side_effect=racing_prepare):
            code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["project_folder"])
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(os.path.lexists(str(self.item / "MyFirstMod")))
        self.assertEqual(self.install_calls, [])

    @slow_test
    def test_starter_creation_blocks_when_projects_path_becomes_a_plain_file(
        self,
    ) -> None:
        self.install_prerequisites()
        real_prepare = setup_cmd._prepare_dev_root
        projects = self.user_base / "projects"

        def racing_prepare(dev_root: Path, **kwargs: object) -> bool:
            ok = real_prepare(dev_root, **kwargs)  # type: ignore[arg-type]
            projects.mkdir()
            (projects / "MyFirstMod").write_text("not a folder", encoding="utf-8")
            return ok

        with mock.patch.object(setup_cmd, "_prepare_dev_root", side_effect=racing_prepare):
            code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["project_folder"])
        self.assertFalse(self.policy_path().exists())
        self.assertEqual(
            (projects / "MyFirstMod").read_text(encoding="utf-8"), "not a folder"
        )
        self.assertEqual(self.install_calls, [])

    @slow_test
    def test_starter_creation_reads_no_path_on_the_main_thread(self) -> None:
        self.install_prerequisites()
        source = self.starter_source()
        normalized = os.path.normcase(os.path.normpath(str(source)))
        real_lexists = os.path.lexists
        main_thread_reads: list[str] = []

        def tracking_lexists(candidate: object) -> bool:
            if (
                os.path.normcase(os.path.normpath(str(candidate))) == normalized
                and threading.current_thread() is threading.main_thread()
            ):
                main_thread_reads.append(str(candidate))
            return real_lexists(str(candidate))

        with mock.patch.object(
            setup_cmd.os.path, "lexists", side_effect=tracking_lexists
        ):
            code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "written")
        self.assertEqual(main_thread_reads, [])

    # -- updating a policy protects the projects already in it -----------------

    @slow_test
    def test_updating_a_policy_never_writes_into_an_existing_project_source(
        self,
    ) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before = self.policy_path().read_bytes()
        code, payload, _text = self.run_setup(
            self.policy_args("SecondMod", self.source_two)
            + ["--project-dev-root", str(self.source)]
        )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["project_dev_root"])
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertFalse((self.source / "_server").exists())
        self.assertFalse((self.source / "_client").exists())
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["ExampleMod"]}
        )
        self.assertEqual(len(self.install_calls), 2)

    # -- the report and the launcher probe budget -------------------------------

    @slow_test
    def test_blocked_policy_reports_the_installed_python_launcher(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup([])
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        before = self.policy_path().read_bytes()
        other = self.base / "elsewhere" / "MyFirstMod"
        other.mkdir(parents=True)
        installs = len(self.install_calls)
        code, payload, _text = self.run_setup(self.policy_args("MyFirstMod", other))
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        self.assertEqual(obj["policy"]["missing"], ["project_source"])
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(len(self.install_calls), installs + 1)
        self.assertTrue(obj["ready"])
        self.assertEqual(obj["missing"], [])
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )

    @slow_test
    def test_bad_new_project_reports_the_installed_launcher_not_a_missing_one(
        self,
    ) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        bad = self.base / "mal nombre"
        bad.mkdir()
        code, payload, _text = self.run_setup(self.policy_args("ThirdMod", bad))
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        self.assertEqual(obj["policy"]["missing"], ["project_source"])
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["ExampleMod"]}
        )
        self.assertTrue(obj["ready"])
        # The installed policy names a folder that is gone: that is the report.
        moved = self.base / "old-away" / "ExampleMod"
        moved.parent.mkdir()
        shutil.move(str(self.source), str(moved))
        code, payload, _text = self.run_setup(self.policy_args("ThirdMod", bad))
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        self.assertEqual(obj["policy"]["missing"], ["project_source"])
        launcher = obj["launcher"]
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["error"], "python_launcher_folder_missing")
        self.assertIn(str(self.source), launcher["remedy"])
        self.assertIn("ExampleMod", launcher["remedy"])

    @slow_test
    def test_bad_new_project_checks_the_installed_bundle_without_that_project(
        self,
    ) -> None:
        self.install_prerequisites()
        calls: list[str | None] = []

        def bundle_ready(
            opener: object = None, *, project_mod: str | None = None
        ) -> bool:
            calls.append(project_mod)
            return project_mod is None or project_mod == "ExampleMod"

        with mock.patch.object(
            setup_cmd, "_launcher_bundle_ready", side_effect=bundle_ready
        ):
            code, first, _text = self.run_setup(
                self.policy_args("ExampleMod", self.source), launcher_probe=None
            )
            self.assertEqual(code, 0, first)
            self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
            self.assertEqual(calls, ["ExampleMod"])
            bad = self.base / "mal nombre"
            bad.mkdir()
            code, payload, _text = self.run_setup(
                self.policy_args("OtroMod", bad), launcher_probe=None
            )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["project_source"])
        self.assertIsInstance(policy.get("remedy"), str)
        self.assertTrue(policy["remedy"].strip())
        self.assertEqual(
            obj["launcher"], {"kind": "python", "ok": True, "projects": ["ExampleMod"]}
        )
        self.assertTrue(obj["ready"])
        self.assertEqual(obj["missing"], [])
        self.assertEqual(obj["next_steps"], [policy["remedy"]])
        self.assertEqual(calls, ["ExampleMod", None])

    @slow_test
    def test_bad_first_project_puts_the_policy_remedy_first(self) -> None:
        self.install_prerequisites()
        bad = self.base / "mal nombre"
        bad.mkdir()

        def bundle_ready(
            opener: object = None, *, project_mod: str | None = None
        ) -> bool:
            return project_mod is None

        with mock.patch.object(
            setup_cmd, "_launcher_bundle_ready", side_effect=bundle_ready
        ):
            code, payload, _text = self.run_setup(
                self.policy_args("OtroMod", bad), launcher_probe=None
            )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["project_source"])
        self.assertIsInstance(policy.get("remedy"), str)
        launcher = obj["launcher"]
        self.assertEqual(launcher["error"], "python_launcher_not_installed")
        self.assertEqual(obj["next_steps"], [policy["remedy"], launcher["remedy"]])

    @slow_test
    def test_accepted_projects_check_the_requested_project(self) -> None:
        self.install_prerequisites()
        calls: list[str | None] = []

        def bundle_ready(
            opener: object = None, *, project_mod: str | None = None
        ) -> bool:
            calls.append(project_mod)
            return project_mod is None or project_mod in {"ExampleMod", "SecondMod"}

        with mock.patch.object(
            setup_cmd, "_launcher_bundle_ready", side_effect=bundle_ready
        ):
            code, first, _text = self.run_setup(
                self.policy_args("ExampleMod", self.source), launcher_probe=None
            )
            self.assertEqual(code, 0, first)
            self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
            code, second, _text = self.run_setup(
                self.policy_args("SecondMod", self.source_two), launcher_probe=None
            )
        self.assertEqual(code, 0, second)
        self.assertEqual(second["dayz_test_run"]["policy"]["state"], "updated")
        self.assertEqual(calls, ["ExampleMod", "SecondMod"])

    @slow_test
    def test_bad_first_project_reports_python_launcher_not_installed(self) -> None:
        self.install_prerequisites()
        bad = self.base / "mal nombre"
        bad.mkdir()
        code, payload, _text = self.run_setup(self.policy_args("ThirdMod", bad))
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        launcher = obj["launcher"]
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["error"], "python_launcher_not_installed")
        self.assertEqual(self.install_calls, [])
        self.assertFalse(self.policy_path().exists())

    @slow_test
    def test_launcher_probe_after_a_slow_install_gets_its_own_budget(self) -> None:
        self.install_prerequisites()
        real_install = self._fake_install

        def slow_install(
            policy_path: object, launcher_id: str = "dayz-test-v1"
        ) -> dict[str, object]:
            time.sleep(1.2)
            return real_install(policy_path, launcher_id)

        probe_calls: list[bool] = []

        def probe() -> bool:
            probe_calls.append(True)
            return True

        with mock.patch.object(windows_launcher, "install", new=slow_install):
            code, payload, _text = self.run_setup(
                [], launcher_probe=probe, probe_timeout_s=1.0
            )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "written")
        self.assertEqual(probe_calls, [True])
        self.assertTrue(obj["launcher"]["ok"])
        self.assertTrue(obj["ready"])

    # -- the mod folder follows the item and the policy -----------------------

    @slow_test
    def test_moved_mod_folder_policy_and_link_follow_the_item(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        original = self.policy_path().read_bytes()
        moved = self.base / "ItemMoved"
        shutil.move(str(self.item), str(moved))
        before = self.hashed_tree(moved)
        code, payload, _text = self.run_setup(["--item", str(moved)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(moved))
        self.assertTrue((self.state / "launcher-policy.json.previous").read_bytes() == original)
        self.assert_link_to(self.bridge_paths()[1], moved)
        document = self.policy_document()
        project = document["projects"][0]
        self.assertEqual(project["mod_roots"][1]["path"], str(moved))
        self.assertEqual(self.hashed_tree(moved), before)
        self.assertTrue(obj["ready"])
        self.assertTrue(obj["launcher"]["ok"])

    @slow_test
    def test_item_beside_the_old_one_repoints_policy_and_link(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assert_link_to(self.bridge_paths()[1], item_b)
        project = self.policy_document()["projects"][0]
        self.assertEqual(project["mod_roots"][1]["path"], str(item_b))
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertTrue(obj["ready"])

    @slow_test
    def test_adding_a_project_with_a_new_item_repoints_policy_and_link(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        code, payload, _text = self.run_setup(
            self.policy_args("ThirdMod", self.source_third) + ["--item", str(item_b)]
        )
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assertEqual(
            policy["project"], {"mod": "ThirdMod", "source": str(self.source_third)}
        )
        self.assert_link_to(self.bridge_paths()[1], item_b)
        document = self.policy_document()
        self.assertEqual([p["mod"] for p in document["projects"]], ["ExampleMod", "ThirdMod"])
        for project in document["projects"]:
            self.assertEqual(project["mod_roots"][1]["path"], str(item_b))
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertTrue(obj["ready"])

    @slow_test
    def test_link_already_right_updates_the_old_policy(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        original = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        self.replace_bridge(item_b)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assertEqual(self.previous_policy().read_bytes(), original)
        self.assert_link_to(self.bridge_paths()[1], item_b)
        project = self.policy_document()["projects"][0]
        self.assertEqual(project["mod_roots"][1]["path"], str(item_b))
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)

    @slow_test
    def test_policy_already_right_repoints_the_old_link(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")

        def change(document: dict[str, object]) -> None:
            project = document["projects"][0]
            project["mod_roots"][1]["path"] = str(item_b)

        self.edit_policy(change)
        before = self.policy_path().read_bytes()
        before_mtime = self.policy_path().stat().st_mtime_ns
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "existing")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(self.policy_path().stat().st_mtime_ns, before_mtime)
        self.assertFalse(self.previous_policy().exists())
        self.assert_link_to(self.bridge_paths()[1], item_b)

    @slow_test
    def test_policy_write_failure_puts_the_old_link_back(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        with mock.patch.object(
            setup_cmd,
            "_replace_policy_with_previous",
            return_value={
                "state": "blocked",
                "path": str(self.policy_path()),
                "missing": ["policy_write"],
            },
        ):
            code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["policy_write"])
        self.assertNotIn("mod_folder", policy)
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assert_link_to(self.bridge_paths()[1], self.item)
        self.assertFalse(payload["dayz_test_run"]["ready"])
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_real_folder_in_place_of_the_bridge_is_blocked_with_remedy(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before_policy = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        bridge.mkdir()
        sentinel = bridge / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_bridge_junction", policy["missing"])
        remedy = policy.get("remedy")
        self.assertIsInstance(remedy, str)
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertIn("move", remedy.casefold())
        self.assertFalse(setup_cmd._is_junction(bridge))
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.policy_path().read_bytes(), before_policy)
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_other_roots_and_other_projects_stay_as_they_were(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        code, second, _text = self.run_setup(self.policy_args("SecondMod", self.source_two))
        self.assertEqual(code, 0, second)
        item_b = self.copy_item("ItemB")
        extra_root = self.base / "ExtraModRoot"
        extra_root.mkdir()

        def change(document: dict[str, object]) -> None:
            first_project, second_project = document["projects"]
            first_project["mod_roots"].append(
                {"path": str(extra_root), "allow_root_junction": False}
            )
            first_project["default_base_mods"] = [str(self.item), str(extra_root)]
            second_project["mod_roots"][1]["path"] = str(item_b)
            second_project["mod_roots"].append(
                {"path": str(extra_root), "allow_root_junction": False}
            )
            second_project["default_base_mods"] = [str(item_b), str(extra_root)]

        self.edit_policy(change)
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        first_project, second_project = self.policy_document()["projects"]
        self.assertEqual(
            [entry["path"] for entry in first_project["mod_roots"]],
            [str(self.user_base / "mods"), str(item_b), str(extra_root)],
        )
        self.assertEqual(
            first_project["default_base_mods"], [str(item_b), str(extra_root)]
        )
        self.assertEqual(
            [entry["path"] for entry in second_project["mod_roots"]],
            [str(self.user_base / "mods"), str(item_b), str(extra_root)],
        )
        self.assertEqual(
            second_project["default_base_mods"], [str(item_b), str(extra_root)]
        )
        self.assert_link_to(self.bridge_paths()[1], item_b)
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertEqual([entry.name for entry in extra_root.iterdir()], [])

    @slow_test
    def test_policy_of_a_project_with_another_mods_root_is_untouched(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        other_mods = self.base / "OtherModsRoot"
        other_mods.mkdir()

        def change(document: dict[str, object]) -> None:
            project = document["projects"][0]
            project["mods_root"] = str(other_mods)
            project["mod_roots"][0]["path"] = str(other_mods)

        self.edit_policy(change)
        before = self.policy_path().read_bytes()
        before_mtime = self.policy_path().stat().st_mtime_ns
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "existing")
        self.assertNotIn("mod_folder", policy)
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(self.policy_path().stat().st_mtime_ns, before_mtime)
        self.assert_link_to(self.bridge_paths()[1], self.item)

    @slow_test
    def test_new_policy_repoints_a_link_left_by_an_earlier_policy(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup([])
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        self.policy_path().unlink()
        item_b = self.copy_item("ItemB")
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "written")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assert_link_to(self.bridge_paths()[1], item_b)
        project = self.policy_document()["projects"][0]
        self.assertEqual(project["mod_roots"][1]["path"], str(item_b))
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertTrue(obj["ready"])

    @slow_test
    def test_bridge_chain_into_the_project_source_is_still_refused(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        before_source = self.hashed_tree(self.source)
        self.replace_bridge(self.source)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertIn("mods_bridge_junction", policy["missing"])
        self.assertNotIn("remedy", policy)
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assert_link_to(self.bridge_paths()[1], self.source)
        self.assertEqual(self.hashed_tree(self.source), before_source)
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_bridge_looping_to_the_mods_root_is_blocked(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        self.assertTrue(setup_cmd._create_directory_link(bridge, mods_dir))
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_bridge_junction"])
        self.assertNotIn("remedy", policy)
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_missing_folder_in_policy_reports_the_project_and_remedy(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        code, second, _text = self.run_setup(self.policy_args("SecondMod", self.source_two))
        self.assertEqual(code, 0, second)
        extra_root = self.base / "ExtraRootMissing"
        extra_root.mkdir()
        extra_missions = self.base / "ExtraMissionsMissing"
        extra_missions.mkdir()

        def change(document: dict[str, object]) -> None:
            second_project = document["projects"][1]
            second_project["mod_roots"].append(
                {"path": str(extra_root), "allow_root_junction": False}
            )
            second_project["mission_roots"].append(
                {"path": str(extra_missions), "allow_root_junction": False}
            )

        self.edit_policy(change)
        dev_root = self.user_base / "dayz-test-dev" / "SecondMod"
        cases = (
            ("default_source", self.source_two, None),
            ("dev_root", dev_root, None),
            ("mod_roots", extra_root, None),
            ("mission_roots", extra_missions, None),
        )
        for kind, folder, _unused in cases:
            with self.subTest(kind=kind):
                backup = self.base / ("Backup" + kind)
                shutil.move(str(folder), str(backup))
                installs = len(self.install_calls)
                code, payload, _text = self.run_setup([])
                self.assertEqual(code, 0, payload)
                obj = payload["dayz_test_run"]
                self.assertEqual(obj["policy"]["state"], "existing")
                self.assertFalse(obj["ready"])
                launcher = obj["launcher"]
                self.assertFalse(launcher["ok"])
                self.assertEqual(launcher["error"], "python_launcher_folder_missing")
                remedy = launcher["remedy"]
                self.assertIsInstance(remedy, str)
                self.assertIn("SecondMod", remedy)
                self.assertIn(str(folder), remedy)
                self.assertIn(str(self.policy_path()), remedy)
                self.assertIn("put the folder back", remedy)
                self.assertIn("take that project out", remedy)
                self.assertIn("dayz-mcp setup --json", remedy)
                self.assertEqual(len(self.install_calls), installs)
                shutil.move(str(backup), str(folder))
                code, payload, _text = self.run_setup([])
                self.assertEqual(code, 0, payload)
                obj = payload["dayz_test_run"]
                self.assertTrue(obj["ready"], obj)
                self.assertTrue(obj["launcher"]["ok"])
                self.assertNotIn("error", obj["launcher"])

    @slow_test
    def test_a_hanging_policy_missing_check_is_bounded_and_reported(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup([])
        self.assertEqual(code, 0, first)
        installs = len(self.install_calls)
        real_diag = setup_cmd._policy_missing_diag
        real_folder = setup_cmd._policy_missing_folder

        def slow(probe: Callable[[dict[str, object]], object]) -> Callable[[dict[str, object]], object]:
            def waiting(policy: dict[str, object]) -> object:
                time.sleep(2.0)
                return probe(policy)

            return waiting

        for name, patched in (
            ("_policy_missing_diag", slow(real_diag)),
            ("_policy_missing_folder", slow(real_folder)),
        ):
            with self.subTest(probe=name):
                with mock.patch.object(setup_cmd, name, patched):
                    code, payload, _text = self.run_setup([], probe_timeout_s=1.0)
                self.assertEqual(code, 0, payload)
                obj = payload["dayz_test_run"]
                self.assertFalse(obj["ready"])
                self.assertIn("launcher", obj["missing"])
                launcher = obj["launcher"]
                self.assertEqual(launcher["kind"], "python")
                self.assertFalse(launcher["ok"])
                self.assertEqual(launcher["projects"], [])
                self.assertEqual(launcher["error"], "probe_timeout")
                self.assertIsInstance(launcher["remedy"], str)
                self.assertTrue(launcher["remedy"].strip())
                self.assertIn(launcher["remedy"], obj["next_steps"])
        self.assertEqual(len(self.install_calls), installs)

    @slow_test
    def test_a_hanging_bridge_state_read_in_the_policy_write_is_bounded(self) -> None:
        self.install_prerequisites()
        release = threading.Event()
        self.addCleanup(release.set)
        real_state = setup_cmd._bridge_link_state
        calls = {"count": 0}

        def hanging_state(mods_dir: Path, item_root: Path) -> dict[str, object]:
            calls["count"] += 1
            if calls["count"] >= 2:
                release.wait(10)
            return real_state(mods_dir, item_root)

        started = time.monotonic()
        with mock.patch.object(
            setup_cmd, "_bridge_link_state", side_effect=hanging_state
        ):
            code, payload, _text = self.run_setup(
                self.policy_args(), launcher_probe=True, probe_timeout_s=1.0
            )
        elapsed = time.monotonic() - started
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy.get("error"), "probe_timeout")
        self.assertEqual(policy.get("path"), str(self.policy_path()))
        self.assertLess(elapsed, 8.0)
        self.assertGreaterEqual(calls["count"], 2)
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(os.path.lexists(str(self.state / "mods")))

    @slow_test
    def test_a_hanging_project_policy_check_is_bounded_and_reported(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup([])
        self.assertEqual(code, 0, first)
        self.assertEqual(first["dayz_test_run"]["policy"]["state"], "written")
        other = self.base / "elsewhere" / "MyFirstMod"
        other.mkdir(parents=True)
        installs = len(self.install_calls)
        release = threading.Event()
        self.addCleanup(release.set)

        def hanging(policy_path: str) -> bool:
            release.wait(10)
            return True

        started = time.monotonic()
        with mock.patch.object(
            setup_cmd, "_installed_policy_valid", side_effect=hanging
        ):
            code, payload, _text = self.run_setup(
                self.policy_args("MyFirstMod", other), probe_timeout_s=1.0
            )
        elapsed = time.monotonic() - started
        release.set()
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        obj = payload["dayz_test_run"]
        self.assertEqual(obj["policy"]["state"], "blocked")
        self.assertEqual(obj["policy"]["missing"], ["project_source"])
        launcher = obj["launcher"]
        self.assertEqual(launcher["kind"], "python")
        self.assertFalse(launcher["ok"])
        self.assertEqual(launcher["error"], "probe_timeout")
        self.assertEqual(launcher["projects"], [])
        self.assertTrue(launcher["remedy"].strip())
        self.assertIn(launcher["remedy"], obj["next_steps"])
        self.assertLess(elapsed, 8.0)
        self.assertEqual(len(self.install_calls), installs)
        self.assertFalse(obj["ready"])

    @slow_test
    def test_deleted_link_with_a_good_policy_is_created(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        before = self.policy_path().read_bytes()
        before_mtime = self.policy_path().stat().st_mtime_ns
        code, payload, _text = self.run_setup(["--item", str(self.item)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "existing")
        self.assertEqual(policy["mod_folder"], str(self.item))
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertEqual(self.policy_path().stat().st_mtime_ns, before_mtime)
        self.assertFalse(self.previous_policy().exists())
        self.assert_link_to(bridge, self.item)
        self.assertTrue(obj["ready"])
        self.assertTrue(obj["launcher"]["ok"])
        self.assertEqual(len(self.install_calls), 2)

    @slow_test
    def test_deleted_link_with_an_old_policy_updates_policy_and_link(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        original = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assertEqual(self.previous_policy().read_bytes(), original)
        self.assert_link_to(bridge, item_b)
        project = self.policy_document()["projects"][0]
        self.assertEqual(project["mod_roots"][1]["path"], str(item_b))
        self.assertTrue(obj["ready"])

    @slow_test
    def test_deleted_mods_junction_is_recreated_without_touching_the_store(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        mods_dir, bridge = self.bridge_paths()
        store = self.user_base / "mods-store"
        sentinel = store / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        before_store = self.plain_tree(store)
        before_policy = self.policy_path().read_bytes()
        before_mtime = self.policy_path().stat().st_mtime_ns
        os.rmdir(str(mods_dir))
        self.assertFalse(os.path.lexists(str(mods_dir)))
        code, payload, _text = self.run_setup(["--item", str(self.item)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "existing")
        self.assertEqual(policy["mod_folder"], str(self.item))
        self.assertTrue(setup_cmd._is_junction(mods_dir))
        self.assert_link_to(bridge, self.item)
        self.assertEqual(self.policy_path().read_bytes(), before_policy)
        self.assertEqual(self.policy_path().stat().st_mtime_ns, before_mtime)
        self.assertEqual(self.plain_tree(store), before_store)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertTrue(obj["ready"])

    @slow_test
    def test_deleted_mods_junction_with_another_item_updates_policy_and_link(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        mods_dir, bridge = self.bridge_paths()
        item_b = self.copy_item("ItemB")
        os.rmdir(str(mods_dir))
        self.assertFalse(os.path.lexists(str(mods_dir)))
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assertTrue(setup_cmd._is_junction(mods_dir))
        self.assert_link_to(bridge, item_b)
        project = self.policy_document()["projects"][0]
        self.assertEqual(project["mod_roots"][1]["path"], str(item_b))
        self.assertTrue(obj["ready"])

    @slow_test
    def test_deleted_mods_junction_with_a_real_folder_at_the_store_bridge_is_blocked(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before_policy = self.policy_path().read_bytes()
        mods_dir, _bridge = self.bridge_paths()
        stored_bridge = self.user_base / "mods-store" / "@DayZ_MCP"
        os.rmdir(str(mods_dir))
        os.rmdir(str(stored_bridge))
        stored_bridge.mkdir()
        sentinel = stored_bridge / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_bridge_junction"])
        remedy = policy.get("remedy")
        self.assertIsInstance(remedy, str)
        self.assertIn(str(stored_bridge), remedy)
        self.assertIn("move", remedy.casefold())
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertFalse(os.path.lexists(str(mods_dir)))
        self.assertFalse(setup_cmd._is_junction(stored_bridge))
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.policy_path().read_bytes(), before_policy)

    @slow_test
    def test_a_real_folder_at_the_store_bridge_blocks_a_new_policy_before_writing(self) -> None:
        self.install_prerequisites()
        stored_bridge = self.user_base / "mods-store" / "@DayZ_MCP"
        stored_bridge.mkdir(parents=True)
        sentinel = stored_bridge / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_bridge_junction"])
        remedy = policy.get("remedy")
        self.assertIsInstance(remedy, str)
        self.assertIn(str(stored_bridge), remedy)
        self.assertIn("move", remedy.casefold())
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertFalse(os.path.lexists(str(self.user_base / "mods")))
        self.assertFalse(self.policy_path().exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    @slow_test
    def test_deleted_mods_junction_with_a_bridge_into_the_project_source_is_refused(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before_policy = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        before_source = self.hashed_tree(self.source)
        mods_dir, _bridge = self.bridge_paths()
        stored_bridge = self.user_base / "mods-store" / "@DayZ_MCP"
        os.rmdir(str(mods_dir))
        os.rmdir(str(stored_bridge))
        self.assertTrue(setup_cmd._create_directory_link(stored_bridge, self.source))
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_bridge_junction"])
        self.assertNotIn("remedy", policy)
        self.assert_link_to(stored_bridge, self.source)
        self.assertFalse(os.path.lexists(str(mods_dir)))
        self.assertEqual(self.policy_path().read_bytes(), before_policy)
        self.assertEqual(self.hashed_tree(self.source), before_source)

    @slow_test
    def test_a_cut_link_creation_is_healed_by_the_next_run(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        calls = {"count": 0}
        real_create = setup_cmd._create_directory_link

        def fail_first(link: Path, target: Path) -> bool:
            calls["count"] += 1
            if calls["count"] == 1:
                return False
            return real_create(link, target)

        with mock.patch.object(
            setup_cmd, "_create_directory_link", side_effect=fail_first
        ):
            code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertFalse(os.path.lexists(str(bridge)))
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assert_link_to(bridge, item_b)
        self.assertEqual(
            self.policy_document()["projects"][0]["mod_roots"][1]["path"],
            str(item_b),
        )
        self.assertTrue(obj["ready"])

    @slow_test
    def test_missing_link_with_removed_old_target_blocks_then_heals(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        moved = self.base / "ItemMoved"
        shutil.move(str(self.item), str(moved))
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        before = self.policy_path().read_bytes()
        with mock.patch.object(
            setup_cmd,
            "_replace_policy_with_previous",
            return_value={
                "state": "blocked",
                "path": str(self.policy_path()),
                "missing": ["policy_write"],
            },
        ):
            code, payload, _text = self.run_setup(["--item", str(moved)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["policy_write"])
        self.assertEqual(self.policy_path().read_bytes(), before)
        self.assertFalse(os.path.lexists(str(bridge)))
        code, payload, _text = self.run_setup(["--item", str(moved)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(moved))
        self.assert_link_to(bridge, moved)
        self.assertEqual(
            self.policy_document()["projects"][0]["mod_roots"][1]["path"],
            str(moved),
        )
        self.assertTrue(obj["ready"])

    @slow_test
    def test_a_user_root_before_the_old_one_is_kept_when_link_is_absent(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        user_root = self.base / "UserModRoot"
        user_root.mkdir()
        (user_root / "mine.txt").write_text("mine", encoding="utf-8")

        def change(document: dict[str, object]) -> None:
            project = document["projects"][0]
            mods_entry = project["mod_roots"][0]
            project["mod_roots"] = [
                mods_entry,
                {"path": str(user_root), "allow_root_junction": False},
                {"path": str(self.item), "allow_root_junction": False},
            ]
            project["default_base_mods"] = [str(user_root), str(self.item)]

        self.edit_policy(change)
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        before_user = self.plain_tree(user_root)
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        project = self.policy_document()["projects"][0]
        self.assertEqual(
            [entry["path"] for entry in project["mod_roots"]],
            [str(self.user_base / "mods"), str(user_root), str(item_b)],
        )
        self.assertEqual(
            project["default_base_mods"], [str(user_root), str(item_b)]
        )
        self.assertEqual(self.plain_tree(user_root), before_user)
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assert_link_to(bridge, item_b)
        self.assertTrue(obj["ready"])

    @slow_test
    def test_an_unknown_old_root_does_not_turn_the_bridge_into_a_base_mod(self) -> None:
        # default_base_mods is empty in a policy that setup wrote. The bridge
        # there would keep @DayZ_MCP out of the default extra_mods, and every
        # run would answer bridge_mod_missing.
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        gone = [self.base / "GoneRootOne", self.base / "GoneRootTwo"]

        def change(document: dict[str, object]) -> None:
            project = document["projects"][0]
            project["mod_roots"] = [
                project["mod_roots"][0],
                *({"path": str(path), "allow_root_junction": False} for path in gone),
            ]

        self.edit_policy(change)
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["dayz_test_run"]["policy"]["state"], "updated")
        project = self.policy_document()["projects"][0]
        self.assertIn(str(item_b), [entry["path"] for entry in project["mod_roots"]])
        self.assertEqual(project["default_base_mods"], [])
        self.assert_link_to(bridge, item_b)

    @slow_test
    def test_an_unknown_old_root_adds_the_new_root_and_keeps_the_others(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        first_root = self.base / "FirstUserModRoot"
        second_root = self.base / "SecondUserModRoot"
        first_root.mkdir()
        second_root.mkdir()
        (first_root / "one.txt").write_text("one", encoding="utf-8")
        (second_root / "two.txt").write_text("two", encoding="utf-8")

        def change(document: dict[str, object]) -> None:
            project = document["projects"][0]
            mods_entry = project["mod_roots"][0]
            project["mod_roots"] = [
                mods_entry,
                {"path": str(first_root), "allow_root_junction": False},
                {"path": str(second_root), "allow_root_junction": False},
            ]
            project["default_base_mods"] = [str(first_root), str(second_root)]

        self.edit_policy(change)
        _mods_dir, bridge = self.bridge_paths()
        os.rmdir(str(bridge))
        before_first = self.plain_tree(first_root)
        before_second = self.plain_tree(second_root)
        before_a = self.hashed_tree(self.item)
        before_b = self.hashed_tree(item_b)
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        project = self.policy_document()["projects"][0]
        self.assertEqual(
            [entry["path"] for entry in project["mod_roots"]],
            [
                str(self.user_base / "mods"),
                str(first_root),
                str(second_root),
                str(item_b),
            ],
        )
        self.assertEqual(
            project["default_base_mods"],
            [str(first_root), str(second_root)],
        )
        self.assertEqual(self.plain_tree(first_root), before_first)
        self.assertEqual(self.plain_tree(second_root), before_second)
        self.assertEqual(self.hashed_tree(self.item), before_a)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assert_link_to(bridge, item_b)
        self.assertTrue(obj["ready"])

    @slow_test
    def test_reconcile_policy_under_a_junction_alias_into_the_source_is_blocked(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        original = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        before_b = self.hashed_tree(item_b)
        alias = self.base / "AliasToSource"
        self.assertTrue(setup_cmd._create_directory_link(alias, self.source))
        policy_in_source = self.source / "launcher-policy.json"
        previous_in_source = self.source / "launcher-policy.json.previous"
        alias_policy = alias / "launcher-policy.json"
        cases = (
            ("item_only", ["--item", str(item_b)]),
            ("project_flags", self.policy_args() + ["--item", str(item_b)]),
        )
        for label, flags in cases:
            with self.subTest(case=label):
                policy_in_source.write_bytes(original)
                if previous_in_source.exists():
                    previous_in_source.unlink()
                before_source = self.plain_tree(self.source)
                with mock.patch.dict(
                    os.environ, {"DAYZ_MCP_LAUNCHER_POLICY": str(alias_policy)}
                ):
                    code, payload, _text = self.run_setup(flags)
                self.assertEqual(code, 0, payload)
                policy = payload["dayz_test_run"]["policy"]
                self.assertEqual(policy["state"], "blocked")
                self.assertEqual(policy["missing"], ["policy_write"])
                self.assertEqual(
                    os.path.normcase(str(policy.get("blocked_path"))),
                    os.path.normcase(str(alias)),
                )
                self.assertEqual(policy_in_source.read_bytes(), original)
                self.assertFalse(previous_in_source.exists())
                self.assertEqual(self.plain_tree(self.source), before_source)
                self.assertEqual(self.hashed_tree(item_b), before_b)
        policy_in_source.unlink()

    @slow_test
    def test_reconcile_policy_inside_the_new_item_folder_is_blocked(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        original = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        policy_in_item = item_b / "launcher-policy.json"
        policy_in_item.write_bytes(original)
        before_b = self.hashed_tree(item_b)
        with mock.patch.dict(
            os.environ, {"DAYZ_MCP_LAUNCHER_POLICY": str(policy_in_item)}
        ):
            code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["policy_write"])
        self.assertEqual(policy_in_item.read_bytes(), original)
        self.assertFalse((item_b / "launcher-policy.json.previous").exists())
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertEqual(self.policy_path().read_bytes(), original)

    def _foreign_store_layout(self, dangling: bool) -> tuple[Path, Path]:
        mods_dir, _bridge = self.bridge_paths()
        store = self.user_base / "mods-store"
        os.rmdir(str(mods_dir))
        for entry in list(store.iterdir()):
            if setup_cmd._is_junction(entry):
                os.rmdir(str(entry))
            else:
                shutil.rmtree(entry)
        os.rmdir(str(store))
        item_a = self.copy_item("ItemA")
        target = self.base / "OtherBridgeTarget"
        target.mkdir()
        foreign_bridge = item_a / "@DayZ_MCP"
        self.assertTrue(setup_cmd._create_directory_link(foreign_bridge, target))
        if dangling:
            os.rmdir(str(target))
        self.assertTrue(setup_cmd._create_directory_link(store, item_a))
        self.assertTrue(setup_cmd._create_directory_link(mods_dir, store))
        return foreign_bridge, store

    def _assert_foreign_store_untouched(self, dangling: bool) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        before_policy = self.policy_path().read_bytes()
        before_b = self.hashed_tree(item_b)
        foreign_bridge, store = self._foreign_store_layout(dangling)
        before_link = self.read_link_target(foreign_bridge)
        before_item_a = self.plain_tree(foreign_bridge.parent)
        foreign_info = os.lstat(foreign_bridge)
        foreign_id = (foreign_info.st_dev, foreign_info.st_ino)
        real_rmdir = os.rmdir
        removed: list[tuple[int, int]] = []

        def spy_rmdir(path: object) -> None:
            try:
                info = os.lstat(str(path))
            except OSError:
                info = None
            if info is not None:
                removed.append((info.st_dev, info.st_ino))
            real_rmdir(str(path))

        with mock.patch.object(os, "rmdir", side_effect=spy_rmdir):
            code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_store"])
        self.assertEqual(
            os.path.normcase(str(policy.get("blocked_path"))),
            os.path.normcase(str(store)),
        )
        self.assertNotIn(foreign_id, removed)
        self.assertTrue(os.path.lexists(str(foreign_bridge)))
        self.assertEqual(self.read_link_target(foreign_bridge), before_link)
        self.assertEqual(self.plain_tree(foreign_bridge.parent), before_item_a)
        self.assertEqual(self.policy_path().read_bytes(), before_policy)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertEqual(len(self.install_calls), 1)

    @slow_test
    def test_reconcile_leaves_a_foreign_mods_store_untouched(self) -> None:
        self._assert_foreign_store_untouched(dangling=False)

    @slow_test
    def test_reconcile_leaves_a_dangling_foreign_bridge_untouched(self) -> None:
        self._assert_foreign_store_untouched(dangling=True)

    @slow_test
    def test_reconcile_with_a_deleted_mods_store_reports_the_mods_root(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before_policy = self.policy_path().read_bytes()
        before_mtime = self.policy_path().stat().st_mtime_ns
        store = self.user_base / "mods-store"
        for entry in list(store.iterdir()):
            if setup_cmd._is_junction(entry):
                os.rmdir(str(entry))
            else:
                shutil.rmtree(entry)
        os.rmdir(str(store))
        mods_dir, bridge = self.bridge_paths()
        self.assertTrue(os.path.lexists(str(mods_dir)))
        self.assertFalse(os.path.lexists(str(bridge)))
        code, payload, _text = self.run_setup([])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_root_junction"])
        self.assertNotIn("remedy", policy)
        self.assertEqual(self.policy_path().read_bytes(), before_policy)
        self.assertEqual(self.policy_path().stat().st_mtime_ns, before_mtime)
        self.assertEqual(len(self.install_calls), 1)
        self.assertFalse(obj["ready"])

    @slow_test
    def test_reconcile_with_a_real_mods_folder_reports_the_mods_root(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        before_policy = self.policy_path().read_bytes()
        item_b = self.copy_item("ItemB")
        before_b = self.hashed_tree(item_b)
        mods_dir, _bridge = self.bridge_paths()
        os.rmdir(str(mods_dir))
        mods_dir.mkdir()
        sentinel = mods_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        policy = obj["policy"]
        self.assertEqual(policy["state"], "blocked")
        self.assertEqual(policy["missing"], ["mods_root_junction"])
        self.assertNotIn("remedy", policy)
        self.assertTrue(mods_dir.is_dir())
        self.assertFalse(setup_cmd._is_junction(mods_dir))
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.policy_path().read_bytes(), before_policy)
        self.assertEqual(self.hashed_tree(item_b), before_b)
        self.assertEqual(len(self.install_calls), 1)
        self.assertFalse(obj["ready"])

    @slow_test
    def test_reconcile_update_reports_the_project(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        item_b = self.copy_item("ItemB")
        code, payload, _text = self.run_setup(["--item", str(item_b)])
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(policy["mod_folder"], str(item_b))
        self.assertEqual(
            policy["project"], {"mod": "ExampleMod", "source": str(self.source)}
        )

    @slow_test
    def test_reconcile_update_with_flags_reports_the_named_project(self) -> None:
        self.install_prerequisites()
        code, first, _text = self.run_setup(self.policy_args())
        self.assertEqual(code, 0, first)
        code, second, _text = self.run_setup(self.policy_args("SecondMod", self.source_two))
        self.assertEqual(code, 0, second)
        item_b = self.copy_item("ItemB")
        code, payload, _text = self.run_setup(
            self.policy_args("SecondMod", self.source_two) + ["--item", str(item_b)]
        )
        self.assertEqual(code, 0, payload)
        policy = payload["dayz_test_run"]["policy"]
        self.assertEqual(policy["state"], "updated")
        self.assertEqual(
            policy["project"], {"mod": "SecondMod", "source": str(self.source_two)}
        )

    @slow_test
    def test_registry_present_answers_and_writes_as_before(self) -> None:
        self.install_prerequisites()
        self.launcher_registry.parent.mkdir(parents=True, exist_ok=True)
        self.launcher_registry.write_text("{}", encoding="utf-8")
        code, payload, _text = self.run_setup([], launcher_probe=True)
        self.assertEqual(code, 0, payload)
        obj = payload["dayz_test_run"]
        self.assertEqual(
            obj["policy"]["state"], "needs_project"
        )
        self.assertEqual(obj["policy"]["remedy"], setup_cmd._POLICY_NEEDS_PROJECT_REMEDY)
        self.assertFalse(self.policy_path().exists())
        self.assertFalse(self.user_base.exists())
        self.assertEqual(self.install_calls, [])
        self.assertEqual(obj["launcher"]["kind"], "compiled")
        self.assertTrue(obj["launcher"]["ok"])
        self.assertEqual(set(obj["prerequisites"]), set(PREREQUISITE_ORDER))
        self.assertTrue(obj["ready"])
        self.assertTrue(obj["build_ready"])


if __name__ == "__main__":
    unittest.main()
