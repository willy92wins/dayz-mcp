"""Ticket 688d step 5: setup reports dayz_test_run readiness and writes the launcher policy.

All offline and deterministic: fake x64 PEs, temporary %LOCALAPPDATA%,
fake registry, fake Program Files trees, and injected probes. Nothing here
touches the real machine's Steam, DayZ, toolchain or launcher registry.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from dayz_mcp import setup_cmd
from dayz_mcp.server_cli import reset_instance_context_for_tests
from tests.pe_helpers import write_fake_x64_pe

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


@contextmanager
def _opener(root: Path | None, error: BaseException | None = None):
    if error is not None:
        raise error
    yield SimpleNamespace(root=root)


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
            set(obj), {"prerequisites", "ready", "missing", "next_steps", "policy"}
        )
        self.assertEqual(set(obj["prerequisites"]), set(PREREQUISITE_ORDER))
        self.assertTrue(obj["ready"])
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
        self.assertEqual(project["default_base_mods"], [str(self.item)])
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

    # -- launcher bundle readiness -------------------------------------------

    def test_launcher_bundle_ready_requires_the_sealed_request_policy(self) -> None:
        bundle = self.base / "bundle"
        bundle.mkdir()
        policy_bytes = b'{"format_version":1,"projects":[{"mod":"ExampleMod"}]}'
        digest = hashlib.sha256(policy_bytes).hexdigest().upper()
        (bundle / "request-policy.json").write_bytes(policy_bytes)
        manifest = bundle / "closure-manifest.json"
        manifest.write_text(
            json.dumps({"request_policy_sha256": digest}), encoding="utf-8"
        )
        seen: list[str] = []

        def recording_opener(launcher_id: str):
            seen.append(launcher_id)
            return _opener(bundle)

        self.assertTrue(setup_cmd._launcher_bundle_ready(opener=recording_opener))
        self.assertEqual(seen, ["dayz-test-v1"])
        manifest.write_text(
            json.dumps({"request_policy_sha256": "0" * 64}), encoding="utf-8"
        )
        self.assertFalse(setup_cmd._launcher_bundle_ready(opener=lambda _id: _opener(bundle)))
        manifest.write_text(
            json.dumps({"request_policy_sha256": digest}), encoding="utf-8"
        )
        (bundle / "request-policy.json").unlink()
        self.assertFalse(setup_cmd._launcher_bundle_ready(opener=lambda _id: _opener(bundle)))
        self.assertFalse(
            setup_cmd._launcher_bundle_ready(
                opener=lambda _id: _opener(None, ValueError("launcher_not_approved"))
            )
        )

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


if __name__ == "__main__":
    unittest.main()
