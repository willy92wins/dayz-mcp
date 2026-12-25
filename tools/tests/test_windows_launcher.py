"""The Windows Python dayz-test-v1 path: bundle, worker host, launcher choice, wheel."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from tests._tiers import slow_test

WINDOWS = os.name == "nt"

if WINDOWS:
    from dayz_mcp import (
        dayz_test_tool,
        host_config,
        launcher_registry,
        native_bundle,
        native_broker_protocol,
        registry_lock,
        secure_launcher,
        windows_launcher,
        windows_relay,
        windows_worker_host,
    )
    from dayz_mcp.session_coordination import ClientIdentity

from tests import peer_daemon_helpers

TOOLS = Path(__file__).resolve().parent.parent
REPO = TOOLS.parent


_WHEEL_DRIVER = r'''
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

PROFILE, STEAM, CLAUDE, CODEX, CLONE_TOOLS, MODE = sys.argv[1:7]
ITEM = Path(sys.argv[7]) if len(sys.argv) > 7 else None

import dayz_mcp
import dayz_mcp.setup_cmd as setup_cmd
import install_mcp

HOME = Path(PROFILE) / "home"
assert os.path.normcase(dayz_mcp.__file__).startswith(os.path.normcase(sys.prefix)), dayz_mcp.__file__
assert os.path.normcase(CLONE_TOOLS) not in [
    os.path.normcase(os.path.abspath(entry)) for entry in sys.path if entry
], sys.path
# SHGetKnownFolderPath(FOLDERID_Profile) cannot be pointed at a temporary
# profile; the rest of the profile check runs against the temporary folder.
setup_cmd._windows_known_profile = lambda: HOME


class _Completed:
    def __init__(self, code, out, err):
        self.returncode, self.stdout, self.stderr = code, out, err


def runner(argv, **_kwargs):
    command = [str(entry) for entry in argv]
    if any(entry.endswith("p0s_gate.py") for entry in command):
        return _Completed(0, '{"source_absent":true,"status":"verified"}\n', "")
    name = Path(command[0]).name.casefold()
    if name == "claude.exe":
        return _Completed(
            1,
            "",
            'No MCP server named "p0s-absent-fixture-do-not-create". Run `claude mcp add` to add one.\n',
        )
    if name == "codex.exe":
        return _Completed(
            1, "", "Error: No MCP server named 'p0s-absent-fixture-do-not-create' found.\n"
        )
    raise AssertionError(command)


registered = []


def record_transaction(provider, desired, **kwargs):
    # The real transaction runs the claude.exe and codex.exe CLIs; the wheel
    # test pins stub PEs that must never be executed.
    registered.append(
        {role: [str(spec.command), list(spec.arguments)] for role, spec in desired.items()}
    )


install_mcp.register_transaction = record_transaction

if MODE == "setup":
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = setup_cmd.main(
            [
                "--json",
                "--steam", STEAM,
                "--claude-exe", CLAUDE,
                "--codex-exe", CODEX,
            ],
            runner=runner,
        )
    print(json.dumps({
        "code": code,
        "payload": json.loads(buffer.getvalue()),
        "registered": registered,
        "module": dayz_mcp.__file__,
    }))
elif MODE == "doctor":
    from dayz_mcp import doctor

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = doctor.main(["--daemon-policy", "normal", "--json", "--item", str(ITEM)])
    print(json.dumps({"code": code, "payload": json.loads(buffer.getvalue())}))
elif MODE == "projects":
    from dayz_mcp import dayz_test_tool

    print(json.dumps({
        "module": dayz_test_tool.__file__,
        "projects": dayz_test_tool.list_project_names(),
    }))
else:
    raise SystemExit(2)
'''


def _write_policy(root: Path, mod: str = "DayZ_MCP") -> Path:
    """A launcher policy whose roots are real directories under ``root``."""
    missions = root / "dev" / "_server" / "mpmissions"
    for path in (root / "source", root / "mods", root / "temp", missions):
        path.mkdir(parents=True, exist_ok=True)
    for name in ("dayzOffline.chernarusplus", "dayzOffline.enoch", "dayzOffline.sakhal"):
        (missions / name).mkdir()
    server = root / "DayZServer"
    server.mkdir()
    (server / "DayZServer").write_bytes(b"")

    def intent(path: Path) -> dict[str, object]:
        return {"path": str(path), "allow_root_junction": False}

    policy = {
        "format_version": 1,
        "projects": [
            {
                "mod": mod,
                "default_base_mods": [],
                "default_source": intent(root / "source"),
                "dev_root": intent(root / "dev"),
                "mission_roots": [intent(missions)],
                "mod_roots": [intent(root / "mods")],
                "build_temp_root": str(root / "temp"),
                "build_source_basename": None,
                "diag_executable": str(server / "DayZServer"),
                "game_directory": str(server),
                "mission_aliases": {
                    "chernarus": str(missions / "dayzOffline.chernarusplus"),
                    "livonia": str(missions / "dayzOffline.enoch"),
                    "sakhal": str(missions / "dayzOffline.sakhal"),
                },
                "mods_root": str(root / "mods"),
                "server_extra_args": [],
                "client_extra_args": [],
            }
        ],
    }
    path = root.parent / "launcher-policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path


def with_psutil_site(argv: list[str], site: str) -> list[str]:
    """The host command line with ``--site-packages`` naming ``site``."""
    replaced = list(argv)
    replaced[replaced.index("--site-packages") + 1] = site
    return replaced


def _minimal_env(**extra: str) -> dict[str, str]:
    env = {
        "SystemRoot": os.environ.get("SystemRoot", ""),
        "TEMP": tempfile.gettempdir(),
        "TMP": tempfile.gettempdir(),
    }
    env.update(extra)
    return env


@slow_test
@unittest.skipUnless(WINDOWS, "the Windows launcher bundle")
class WindowsBundleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.temporary.name))
        self.state = self.root / "state"
        self.state.mkdir()
        patcher = patch.dict(os.environ, {"LOCALAPPDATA": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.policy = _write_policy(self.root / "project")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def install_and_open(self):
        windows_launcher.install(self.policy)
        opened = windows_launcher.open_launcher()
        return windows_launcher.load_verified_bundle(opened)

    def bundle_root(self) -> Path:
        return self.state / "DayZ_MCP" / "windows-launchers" / "dayz-test-v1"

    def test_installed_bundle_verifies_and_carries_the_policy(self) -> None:
        bundle = self.install_and_open()
        self.assertEqual([item.policy.mod for item in bundle.sealed_policies], ["DayZ_MCP"])
        runtime = bundle.validated_worker_runtime("DayZ_MCP", str(self.root / "project" / "dev"))
        self.assertTrue(runtime.diag_executable.endswith("DayZServer"))
        self.assertEqual(
            sorted(entry.name for entry in self.bundle_root().iterdir()),
            ["app.pyz", "bundle-manifest.json", "request-policy.json", "worker-runtime.json"],
        )

    def test_reinstall_replaces_the_bundle(self) -> None:
        first = self.install_and_open().manifest_sha256
        second = self.install_and_open().manifest_sha256
        self.assertEqual(first, second)
        self.assertEqual(
            sorted(entry.name for entry in (self.state / "DayZ_MCP" / "windows-launchers").iterdir()),
            ["dayz-test-v1"],
        )

    def test_the_bundle_folder_is_private_and_not_a_reparse_point(self) -> None:
        self.install_and_open()
        root = self.bundle_root()
        from dayz_mcp import host_config

        self.assertTrue(host_config._authority_path_acl_restricted(root, directory=True))

    def test_tampered_extra_or_missing_files_are_refused(self) -> None:
        self.install_and_open()
        root = self.bundle_root()
        for name in ("app.pyz", "worker-runtime.json", "request-policy.json", "bundle-manifest.json"):
            original = (root / name).read_bytes()
            (root / name).write_bytes(original + b" ")
            with self.subTest(name=name), self.assertRaises(ValueError) as caught:
                windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
                self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")
            (root / name).write_bytes(original)
        (root / "extra").write_bytes(b"x")
        with self.assertRaises(ValueError):
            windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        (root / "extra").unlink()
        for name in ("app.pyz", "worker-runtime.json", "request-policy.json"):
            original = (root / name).read_bytes()
            (root / name).unlink()
            with self.subTest(missing=name), self.assertRaises(ValueError):
                windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
            (root / name).write_bytes(original)
        (root / "bundle-manifest.json").unlink()
        with self.assertRaises(ValueError) as caught:
            windows_launcher.open_launcher()
        self.assertEqual(str(caught.exception), "windows_launcher_not_installed")

    def test_manifest_with_another_key_or_launcher_id_is_refused(self) -> None:
        self.install_and_open()
        manifest_path = self.bundle_root() / "bundle-manifest.json"
        original = manifest_path.read_bytes()
        manifest = json.loads(original.decode("utf-8"))
        manifest["unexpected"] = 1
        manifest_path.write_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        with self.assertRaises(ValueError) as caught:
            windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")
        manifest = json.loads(original.decode("utf-8"))
        manifest["launcher_id"] = "another-launcher"
        manifest_path.write_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        with self.assertRaises(ValueError) as caught:
            windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")
        manifest_path.write_bytes(original)

    def test_a_boolean_format_version_or_extra_file_keys_are_refused(self) -> None:
        self.install_and_open()
        manifest_path = self.bundle_root() / "bundle-manifest.json"
        original = manifest_path.read_bytes()

        def rewritten(change) -> bytes:
            manifest = json.loads(original.decode("utf-8"))
            change(manifest)
            return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")

        changes = {
            "boolean_format_version": lambda manifest: manifest.__setitem__("format_version", True),
            "extra_file_key": lambda manifest: manifest["files"]["app.pyz"].__setitem__("extra", 1),
        }
        for label, change in changes.items():
            with self.subTest(label=label):
                manifest_path.write_bytes(rewritten(change))
                try:
                    with self.assertRaises(ValueError) as caught:
                        windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
                    self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")
                finally:
                    manifest_path.write_bytes(original)

    def test_a_schema_invalid_policy_with_a_matching_hash_is_a_damaged_bundle(self) -> None:
        self.install_and_open()
        root = self.bundle_root()
        policy_path = root / "request-policy.json"
        manifest_path = root / "bundle-manifest.json"
        original_policy = policy_path.read_bytes()
        original_manifest = manifest_path.read_bytes()
        try:
            policy = json.loads(original_policy.decode("utf-8"))
            policy.pop("projects")
            changed = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode("utf-8")
            manifest = json.loads(original_manifest.decode("utf-8"))
            manifest["files"]["request-policy.json"] = {
                "sha256": windows_launcher.linux_launcher._sha256(changed),
                "size": len(changed),
            }
            policy_path.write_bytes(changed)
            manifest_path.write_bytes(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
            )
            with self.assertRaises(ValueError) as caught:
                windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        finally:
            policy_path.write_bytes(original_policy)
            manifest_path.write_bytes(original_manifest)
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")

    def test_an_unreadable_bundle_folder_is_a_damaged_bundle(self) -> None:
        self.install_and_open()
        with patch("os.scandir", side_effect=PermissionError("injected_denied")):
            with self.assertRaises(ValueError) as caught:
                windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")

    def test_hard_link_is_refused(self) -> None:
        self.install_and_open()
        root = self.bundle_root()
        target = root / "request-policy.json"
        outside = self.root / "shared-policy.json"
        outside.write_bytes(target.read_bytes())
        target.unlink()
        os.link(outside, target)
        self.assertGreaterEqual(os.stat(target).st_nlink, 2)
        with self.assertRaises(ValueError) as caught:
            windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")

    def test_junction_in_place_of_the_folder_is_refused(self) -> None:
        import _winapi

        self.install_and_open()
        root = self.bundle_root()
        moved = root.parent / ".dayz-test-v1.moved"
        os.rename(root, moved)
        _winapi.CreateJunction(str(moved), str(root))
        try:
            with self.assertRaises(ValueError) as caught:
                windows_launcher.open_launcher()
            self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")
        finally:
            os.rmdir(root)

    def _unprotected_bundle_copy(self, mod: str) -> Path:
        """A valid bundle of another policy in a folder anyone can write."""
        state = self.root / "other-state"
        state.mkdir()
        policy = _write_policy(self.root / "other-project", mod=mod)
        with patch.dict(os.environ, {"LOCALAPPDATA": str(state)}):
            windows_launcher.install(policy)
        source = state / "DayZ_MCP" / "windows-launchers" / "dayz-test-v1"
        target = self.root / "unprotected-bundle"
        shutil.copytree(source, target)
        return target

    def test_a_folder_swap_after_revalidation_is_refused(self) -> None:
        import _winapi

        from dayz_mcp import host_config

        self.install_and_open()
        root = self.bundle_root()
        evil = self._unprotected_bundle_copy("EVIL_MOD")
        self.assertFalse(host_config._authority_path_acl_restricted(evil, directory=True))
        aside = root.parent / ".dayz-test-v1.aside"
        real_revalidate = windows_launcher.WindowsOpenedLauncher.revalidate
        swapped: list[bool] = []

        def swapping(opened) -> None:
            real_revalidate(opened)
            if not swapped:
                swapped.append(True)
                os.rename(root, aside)
                _winapi.CreateJunction(str(evil), str(root))

        try:
            with patch.object(windows_launcher.WindowsOpenedLauncher, "revalidate", swapping):
                with self.assertRaises(ValueError) as caught:
                    windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
            self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")
        finally:
            if os.path.lexists(root) and os.lstat(root).st_file_attributes & 0x400:
                os.rmdir(root)
            if os.path.lexists(aside):
                os.rename(aside, root)

    def test_the_bundle_folder_cannot_be_renamed_while_it_verifies(self) -> None:
        self.install_and_open()
        root = self.bundle_root()
        aside = root.parent / ".dayz-test-v1.aside"
        real_read = windows_launcher._read_pinned
        attempts: list[object] = []

        def probing(path, *args, **kwargs) -> bytes:
            raw = real_read(path, *args, **kwargs)
            if not attempts:
                try:
                    os.rename(root, aside)
                except OSError as error:
                    attempts.append(error)
                else:
                    attempts.append(None)
                    os.rename(aside, root)
            return raw

        with patch.object(windows_launcher, "_read_pinned", probing):
            bundle = windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual([item.policy.mod for item in bundle.sealed_policies], ["DayZ_MCP"])
        self.assertIsInstance(attempts[0], OSError)

    def test_every_bundle_file_has_the_private_protected_acl(self) -> None:
        from dayz_mcp import host_config

        self.install_and_open()
        root = self.bundle_root()
        for name in ("app.pyz", "request-policy.json", "worker-runtime.json", "bundle-manifest.json"):
            with self.subTest(name=name):
                pinned = host_config._PinnedAuthorityPath(root / name, directory=False)
                try:
                    self.assertTrue(pinned.acl_restricted(require_protected=True))
                finally:
                    pinned.close()

    def test_a_file_moved_in_from_an_open_folder_is_refused(self) -> None:
        self.install_and_open()
        root = self.bundle_root()
        loose = self.root / "loose-policy.json"
        shutil.copyfile(root / "request-policy.json", loose)
        os.replace(loose, root / "request-policy.json")
        with self.assertRaises(ValueError) as caught:
            windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle")

    def test_changed_lock_or_worker_host_is_stale_not_damaged(self) -> None:
        self.install_and_open()
        lock_path, app_main_path = windows_launcher._source_paths()
        drifted = json.loads(lock_path.read_text(encoding="utf-8"))
        key = next(name for name in drifted["files"] if name.startswith("tools/dayz_mcp/"))
        drifted["files"][key] = "0" * 64
        drifted_lock = self.root / "drifted-lock.json"
        drifted_lock.write_text(json.dumps(drifted), encoding="utf-8")
        with patch.object(
            windows_launcher, "_source_paths", return_value=(drifted_lock, app_main_path)
        ):
            with self.assertRaises(ValueError) as caught:
                windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle__stale")
        with patch.object(windows_launcher, "_worker_host_bytes", return_value=b"# other host\n"):
            with self.assertRaises(ValueError) as caught:
                windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(str(caught.exception), "invalid_windows_launcher_bundle__stale")

    def _assert_previous_bundle_loads(self, manifest_sha256: str) -> None:
        bundle = windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertEqual(bundle.manifest_sha256, manifest_sha256)
        self.assertEqual(
            sorted(entry.name for entry in (self.state / "DayZ_MCP" / "windows-launchers").iterdir()),
            ["dayz-test-v1"],
        )

    def test_failed_install_before_the_first_rename_keeps_the_previous_bundle(self) -> None:
        previous = self.install_and_open().manifest_sha256
        with patch.object(
            windows_launcher, "_verify_app_bytes", side_effect=ValueError("injected_before_rename")
        ):
            with self.assertRaisesRegex(ValueError, "injected_before_rename"):
                windows_launcher.install(self.policy)
        self._assert_previous_bundle_loads(previous)

    def test_failed_second_rename_keeps_the_previous_bundle(self) -> None:
        previous = self.install_and_open().manifest_sha256
        real_rename = windows_launcher._rename
        calls: list[tuple[Path, Path]] = []

        def failing(source: Path, destination: Path) -> None:
            calls.append((source, destination))
            if len(calls) == 2:
                raise OSError("injected_second_rename")
            real_rename(source, destination)

        with patch.object(windows_launcher, "_rename", failing):
            with self.assertRaisesRegex(OSError, "injected_second_rename"):
                windows_launcher.install(self.policy)
        self.assertEqual(len(calls), 2)
        self._assert_previous_bundle_loads(previous)

    def test_busy_second_rename_names_the_error_and_keeps_the_previous_bundle(self) -> None:
        previous = self.install_and_open().manifest_sha256
        real_rename = os.rename
        calls: list[int] = []

        def busy(source: object, destination: object) -> None:
            calls.append(1)
            if len(calls) == 2:
                raise PermissionError("injected_busy")
            real_rename(source, destination)

        with patch("os.rename", busy):
            with self.assertRaises(windows_launcher.WindowsLauncherError) as caught:
                windows_launcher.install(self.policy)
        self.assertIn("windows_launcher_bundle_in_use", str(caught.exception))
        self.assertIn("try again", str(caught.exception))
        self.assertEqual(len(calls), 3)
        self._assert_previous_bundle_loads(previous)

    def test_a_folder_with_an_open_file_is_in_use_and_the_old_bundle_stays(self) -> None:
        previous = self.install_and_open().manifest_sha256
        handle = open(self.bundle_root() / "app.pyz", "rb")
        try:
            with self.assertRaises(windows_launcher.WindowsLauncherError) as caught:
                windows_launcher.install(self.policy)
            self.assertIn("windows_launcher_bundle_in_use", str(caught.exception))
            self.assertIn("try again", str(caught.exception))
        finally:
            handle.close()
        self._assert_previous_bundle_loads(previous)

    def test_open_launcher_errors(self) -> None:
        with self.assertRaises(ValueError) as caught:
            windows_launcher.open_launcher("other-launcher")
        self.assertEqual(str(caught.exception), "unknown_launcher")
        with self.assertRaises(ValueError) as caught:
            windows_launcher.open_launcher()
        self.assertEqual(str(caught.exception), "windows_launcher_not_installed")
        with patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            with self.assertRaises(ValueError) as caught:
                windows_launcher.launchers_root()
            self.assertEqual(str(caught.exception), "local_cache_unavailable")
        with self.assertRaises(ValueError) as caught:
            windows_launcher.install(self.policy, "other-launcher")
        self.assertEqual(str(caught.exception), "unknown_launcher")
        self.assertFalse((self.state / "DayZ_MCP" / "windows-launchers" / "other-launcher").exists())

    def test_the_app_pyz_holds_the_lock_members_and_the_running_host(self) -> None:
        bundle = self.install_and_open()
        expected = windows_launcher.sealed_sources()
        with zipfile.ZipFile(self.bundle_root() / "app.pyz") as archive:
            members = {item.filename: archive.read(item) for item in archive.infolist()}
        self.assertEqual(set(members), set(expected))
        self.assertEqual(members, expected)
        self.assertNotIn("dayz_mcp/launcher.cpp", members)
        self.assertEqual(
            members["__main__.py"],
            (TOOLS / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py").read_bytes(),
        )
        self.assertEqual(
            members["dayz_mcp/windows_worker_host.py"],
            (TOOLS / "dayz_mcp" / "windows_worker_host.py").read_bytes(),
        )
        self.assertEqual(bundle.host_source, members["dayz_mcp/windows_worker_host.py"])

    def test_native_bundle_and_secure_launcher_hand_the_python_bundle_over(self) -> None:
        self.install_and_open()
        opened = windows_launcher.open_launcher()
        bundle = native_bundle.load_verified_bundle(opened, record_signers=False)
        self.assertIsInstance(bundle, windows_launcher.VerifiedWindowsBundle)
        self.assertEqual([item.policy.mod for item in bundle.sealed_policies], ["DayZ_MCP"])
        via_secure = secure_launcher.load_verified_bundle(windows_launcher.open_launcher())
        self.assertIsInstance(via_secure, windows_launcher.VerifiedWindowsBundle)

    def test_the_windows_sealed_set_is_import_closed(self) -> None:
        import ast

        sealed = set(native_bundle._APP_PACKAGED_MODULES) | {
            "__init__.py",
            "windows_worker_host.py",
        }
        package = TOOLS / "dayz_mcp"
        missing: list[str] = []

        def runtime_nodes(tree: ast.AST):
            """Every node except the bodies of `if TYPE_CHECKING:` blocks."""
            for node in ast.iter_child_nodes(tree):
                if isinstance(node, ast.If) and (
                    (isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING")
                    or (isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING")
                ):
                    for branch in node.orelse:
                        yield branch
                        yield from runtime_nodes(branch)
                    continue
                yield node
                yield from runtime_nodes(node)

        for name in sorted(sealed):
            tree = ast.parse((package / name).read_text(encoding="utf-8"), filename=name)
            for node in runtime_nodes(tree):
                imported: list[str] = []
                if isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    if node.level:
                        if module:
                            imported.append(module.split(".")[0] + ".py")
                        else:
                            imported.extend(alias.name + ".py" for alias in node.names)
                    elif module == "dayz_mcp":
                        imported.extend(alias.name + ".py" for alias in node.names)
                    elif module.startswith("dayz_mcp."):
                        imported.append(module.split(".")[1] + ".py")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if parts[0] == "dayz_mcp" and len(parts) > 1:
                            imported.append(parts[1] + ".py")
                for sibling in imported:
                    if sibling not in sealed and (package / sibling).is_file():
                        missing.append(f"{name} imports {sibling}, which is not sealed")
        self.assertEqual(missing, [])

    def test_the_cli_installs_and_reports_status(self) -> None:
        env = dict(os.environ, LOCALAPPDATA=str(self.state))
        installed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "dayz_mcp.windows_launcher",
                "install",
                "--policy",
                str(self.policy),
            ],
            cwd=str(TOOLS),
            input=b"",
            capture_output=True,
            env=env,
            timeout=120,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr[-2000:])
        result = json.loads(installed.stdout.decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["projects"], ["DayZ_MCP"])
        status = subprocess.run(
            [sys.executable, "-B", "-m", "dayz_mcp.windows_launcher", "status"],
            cwd=str(TOOLS),
            input=b"",
            capture_output=True,
            env=env,
            timeout=120,
        )
        self.assertEqual(status.returncode, 0, status.stderr[-2000:])
        report = json.loads(status.stdout.decode("utf-8"))
        self.assertTrue(report["ok"])
        self.assertEqual(report["projects"], ["DayZ_MCP"])
        self.assertEqual(report["manifest_sha256"], result["manifest_sha256"])
        empty = dict(env, LOCALAPPDATA=str(self.root / "empty-state"))
        (self.root / "empty-state").mkdir()
        missing = subprocess.run(
            [sys.executable, "-B", "-m", "dayz_mcp.windows_launcher", "status"],
            cwd=str(TOOLS),
            input=b"",
            capture_output=True,
            env=empty,
            timeout=120,
        )
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(
            json.loads(missing.stdout.decode("utf-8")),
            {"ok": False, "error": "windows_launcher_not_installed"},
        )

    def test_list_project_names_reads_the_installed_bundle(self) -> None:
        self.install_and_open()
        registry = self.root / "approved-launchers.json"
        with patch.object(launcher_registry, "_CANONICAL_REGISTRY", registry):
            self.assertEqual(
                dayz_test_tool.list_project_names(), {"projects": [{"name": "DayZ_MCP"}]}
            )

    def test_python_launcher_errors_carry_the_remedy(self) -> None:
        class _Runtime:
            pass

        class _Opened:
            def validate_native_pe(self) -> None:
                pass

        @asynccontextmanager
        async def fake_open():
            yield _Opened()

        for token in sorted(dayz_test_tool._PYTHON_LAUNCHER_ERRORS):
            with self.subTest(token=token):

                async def scenario() -> str:
                    with patch.object(dayz_test_tool, "_open_launcher", fake_open), patch.object(
                        dayz_test_tool.secure_launcher,
                        "load_verified_bundle",
                        side_effect=ValueError(token),
                    ):
                        try:
                            async with dayz_test_tool._verified_bundle(_Runtime(), renew=False):
                                pass
                        except dayz_test_tool.DayzTestToolError as error:
                            return error.code
                    return "no error"

                code = asyncio.run(scenario())
                self.assertTrue(code.startswith(token + ": "), code)
                self.assertIn("dayz-mcp setup --json again", code)
                self.assertIn("python -m dayz_mcp.windows_launcher install", code)

    def test_stop_publishes_the_python_launcher_remedy(self) -> None:
        class _Opened:
            def __init__(self, error: str | None = None) -> None:
                self.error = error

            def validate_native_pe(self) -> None:
                if self.error is not None:
                    raise ValueError(self.error)

        @asynccontextmanager
        async def open_with(error: str | None = None):
            yield _Opened(error)

        @asynccontextmanager
        async def open_raises():
            raise ValueError("windows_launcher_not_installed")
            yield  # pragma: no cover

        scenarios = {
            "load_verified_bundle": (open_with(), "invalid_windows_launcher_bundle__stale"),
            "validate_native_pe": (open_with("invalid_windows_launcher_bundle"), None),
            "open_launcher": (open_raises(), None),
        }
        for site, (context, bundle_error) in scenarios.items():
            with self.subTest(site=site):

                async def scenario() -> str:
                    with patch.object(
                        dayz_test_tool, "_open_launcher", return_value=context
                    ), patch.object(
                        dayz_test_tool.secure_launcher,
                        "load_verified_bundle",
                        side_effect=(
                            ValueError(bundle_error) if bundle_error is not None else _Opened()
                        ),
                    ):
                        try:
                            await dayz_test_tool.execute_dayz_test_stop(
                                types.SimpleNamespace(), "run-id"
                            )  # type: ignore[arg-type]
                        except dayz_test_tool.DayzTestToolError as error:
                            return error.code
                    return "no error"

                code = asyncio.run(scenario())
                token = bundle_error or (
                    "windows_launcher_not_installed"
                    if site == "open_launcher"
                    else "invalid_windows_launcher_bundle"
                )
                self.assertTrue(code.startswith(token + ": "), code)
                self.assertIn("dayz-mcp setup --json again", code)
                self.assertIn("python -m dayz_mcp.windows_launcher install", code)

    def test_the_python_bundle_satisfies_the_doctor_closure_and_source_pin_probe(self) -> None:
        from dayz_mcp import doctor

        self.install_and_open()
        registry = self.root / "approved-launchers.json"
        with patch.object(launcher_registry, "_CANONICAL_REGISTRY", registry):
            self.assertEqual(
                native_bundle.installed_source_pin_status(),
                {"status": "not_applicable", "failures": []},
            )
            findings: list[dict[str, object]] = []
            doctor._check_native_bundle_closure(
                types.SimpleNamespace(native_launcher_id="dayz-test-v1"),  # type: ignore[arg-type]
                findings,
            )
        self.assertEqual(findings, [])

    def _worker_argv(self, bundle, *, lifecycle: bool) -> list[str]:
        return windows_relay._child_argv(bundle, lifecycle=lifecycle)

    def test_the_real_host_refuses_a_wrong_frame_as_worker_and_lifecycle_child(self) -> None:
        bundle = self.install_and_open()
        worker_frame = native_broker_protocol.encode_request(
            native_broker_protocol.BrokerKind.LIFECYCLE_CLI,
            {"command": "status", "launch_operation_id": None, "run_id": None},
        )
        done = subprocess.run(
            self._worker_argv(bundle, lifecycle=False),
            input=worker_frame,
            capture_output=True,
            env=_minimal_env(DAYZ_MCP_CANCEL_HANDLE="999999"),
            timeout=120,
        )
        self.assertEqual(done.returncode, 2, done.stderr[-2000:])
        size = int.from_bytes(done.stdout[:4], "little")
        body = done.stdout[4 : 4 + size]
        self.assertTrue(body.startswith(b"DZW1"), done.stderr[-2000:])
        terminal = json.loads(body[4:])
        self.assertEqual(terminal["error_code"], "internal_failure")

        stdin = b"not the worker"
        lifecycle_frame = native_broker_protocol.encode_request(
            native_broker_protocol.BrokerKind.PRIVATE_WORKER,
            {"request_sha256": __import__("hashlib").sha256(stdin).hexdigest()},
            stdin=stdin,
        )
        child = subprocess.run(
            self._worker_argv(bundle, lifecycle=True),
            input=lifecycle_frame,
            capture_output=True,
            env=_minimal_env(
                DAYZ_MCP_CLIENT_ID_JSON="{}", DAYZ_MCP_LEASE_TOKEN="lease-token-for-test"
            ),
            timeout=120,
        )
        self.assertEqual(child.returncode, 2, child.stderr[-2000:])
        self.assertNotIn(b"DZW1", child.stdout)

    def test_a_planted_package_and_pth_are_not_what_runs(self) -> None:
        bundle = self.install_and_open()
        planted = self.root / "planted"
        site = planted / "site-packages"
        cwd = planted / "cwd"
        markers = [planted / "cwd-ran", planted / "site-ran", planted / "pth-ran"]
        for target, marker in ((cwd, markers[0]), (site, markers[1])):
            package = target / "dayz_mcp"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text(
                f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n"
                "raise RuntimeError('planted')\n",
                encoding="utf-8",
            )
            (package / "windows_worker_host.py").write_text(
                "raise RuntimeError('planted host')\n", encoding="utf-8"
            )
        (site / "startup_hook.pth").write_text(
            f"import pathlib; pathlib.Path({str(markers[2])!r}).write_text('x')\n",
            encoding="utf-8",
        )
        frame = native_broker_protocol.encode_request(
            native_broker_protocol.BrokerKind.LIFECYCLE_CLI,
            {"command": "status", "launch_operation_id": None, "run_id": None},
        )
        done = subprocess.run(
            with_psutil_site(
                self._worker_argv(bundle, lifecycle=False),
                str(site),
            ),
            input=frame,
            capture_output=True,
            env=_minimal_env(DAYZ_MCP_CANCEL_HANDLE="999999"),
            cwd=str(cwd),
            timeout=120,
        )
        self.assertEqual(done.returncode, 2, done.stderr[-2000:])
        size = int.from_bytes(done.stdout[:4], "little")
        self.assertTrue(done.stdout[4 : 4 + size].startswith(b"DZW1"))
        for marker in markers:
            self.assertFalse(marker.exists(), marker)

    def test_the_host_command_line_fits_windows_limit_with_260_char_folders(self) -> None:
        bundle = self.install_and_open()
        long_bundle = "C:\\" + "b" * 257
        long_site = "C:\\" + "s" * 257
        self.assertEqual(len(long_bundle), 260)
        self.assertEqual(len(long_site), 260)
        stub = types.SimpleNamespace(
            host_source=bundle.host_source,
            app_sha256=bundle.app_sha256,
            root=long_bundle,
        )
        for lifecycle in (False, True):
            with self.subTest(lifecycle=lifecycle):
                argv = with_psutil_site(
                    windows_relay._child_argv(stub, lifecycle=lifecycle), long_site
                )
                self.assertEqual(argv[1:4], ["-I", "-S", "-c"])
                self.assertNotIn("-m", argv)
                self.assertEqual(argv[4], bundle.host_source.decode("utf-8"))
                self.assertEqual(argv[argv.index("--app-sha256") + 1], bundle.app_sha256)
                self.assertEqual(argv[argv.index("--site-packages") + 1], long_site)
                self.assertEqual(argv[-1] == "--lifecycle-child", lifecycle)
                command_line = subprocess.list2cmdline(argv)
                self.assertLess(len(command_line), 32_767)
                self.assertLess(len(command_line), len(bundle.host_source) + 2 * 260 + 512)

    def test_the_host_refuses_an_archive_with_another_hash(self) -> None:
        bundle = self.install_and_open()
        argv = self._worker_argv(bundle, lifecycle=False)
        argv[argv.index("--app-sha256") + 1] = "0" * 64
        done = subprocess.run(
            argv,
            input=b"",
            capture_output=True,
            env=_minimal_env(DAYZ_MCP_CANCEL_HANDLE="999999"),
            timeout=120,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn(b"DZW1", done.stdout)

    def test_the_host_refuses_a_site_packages_that_is_not_absolute_normalized_or_there(self) -> None:
        bundle = self.install_and_open()
        for bad in ("relative\\site", str(self.root) + "\\", str(self.root / "missing")):
            with self.subTest(bad=bad):
                argv = with_psutil_site(
                    windows_relay._child_argv(bundle, lifecycle=False), bad
                )
                done = subprocess.run(
                    argv,
                    input=b"",
                    capture_output=True,
                    env=_minimal_env(DAYZ_MCP_CANCEL_HANDLE="999999"),
                    timeout=120,
                )
                self.assertEqual(done.returncode, 2)
                self.assertEqual(done.stdout, b"")


_PEER_RUN = peer_daemon_helpers.PEER_RUN
_PEER_OPERATION = peer_daemon_helpers.PEER_OPERATION
_peer_spawn = peer_daemon_helpers.spawn_request
_peer_envelope = peer_daemon_helpers.start_envelope
_SPAWNER_PROGRAM = peer_daemon_helpers.SPAWNER_PROGRAM

# The line ``windows_relay._child_argv(bundle, lifecycle=True)`` builds.
_LAUNCHER_ARGV = [
    "C:\\Python314\\python.exe",
    "-I",
    "-S",
    "-c",
    "import host",
    "--bundle",
    "C:\\bundle",
    "--app-sha256",
    "ab" * 32,
    "--site-packages",
    "C:\\site-packages",
    "--lifecycle-child",
]


class PythonLauncherArgvTest(unittest.TestCase):
    """The peer check's line: flags and source exact, only the two paths fold case."""

    def setUp(self) -> None:
        from dayz_mcp import box_reserve

        self.matches = box_reserve._python_launcher_argv_matches
        self.expected = list(_LAUNCHER_ARGV)

    def _replace(self, position: int, value: str) -> list[str]:
        argv = list(self.expected)
        argv[position] = value
        return argv

    def test_the_launcher_line_as_built_is_admitted(self) -> None:
        self.assertTrue(self.matches(self.expected, self.expected))

    def test_every_element_that_is_not_a_path_keeps_its_case(self) -> None:
        changes = {
            "-I": "-i",
            "-S": "-s",
            "-c": "-C",
            "import host": "import Host",
            "--bundle": "--BUNDLE",
            "--app-sha256": "--APP-SHA256",
            "ab" * 32: "AB" * 32,
            "--site-packages": "--SITE-PACKAGES",
            "--lifecycle-child": "--LIFECYCLE-CHILD",
        }
        for original, changed in changes.items():
            with self.subTest(element=original):
                position = self.expected.index(original)
                self.assertFalse(
                    self.matches(self._replace(position, changed), self.expected)
                )

    def test_the_bundle_and_site_packages_fold_case_and_separator_on_windows(self) -> None:
        values = {
            "--bundle": "c:/BUNDLE",
            "--site-packages": "c:/SITE-PACKAGES",
        }
        for option, value in values.items():
            with self.subTest(option=option):
                argv = self._replace(self.expected.index(option) + 1, value)
                self.assertEqual(self.matches(argv, self.expected), WINDOWS)

    def test_one_element_more_or_less_is_refused(self) -> None:
        for argv in (self.expected + ["--lifecycle-child"], self.expected[:-1]):
            with self.subTest(elements=len(argv)):
                self.assertFalse(self.matches(argv, self.expected))


@slow_test
@unittest.skipUnless(WINDOWS, "the Windows Python launcher peer")
class PythonLauncherPeerTest(unittest.TestCase):
    """The daemon's real handler and accreditor against real lifecycle children."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        cls.state = cls.root / "state"
        cls.state.mkdir()
        cls.temp = cls.root / "temp"
        cls.temp.mkdir()
        cls.environ = patch.dict(
            os.environ,
            {"LOCALAPPDATA": str(cls.state), "TEMP": str(cls.temp), "TMP": str(cls.temp)},
        )
        cls.environ.start()
        windows_launcher.install(_write_policy(cls.root / "project"))
        cls.bundle = windows_launcher.load_verified_bundle(windows_launcher.open_launcher())
        cls.keyfile = cls.state / "dayz_mcp.key"
        host_config._write_private(cls.keyfile, b"peer-test-key")
        cls.key = "peer-test-key"
        cls.registry = cls.root / "approved-launchers.json"
        cls.daemon = peer_daemon_helpers.start_daemon(
            cls.root / "daemon",
            python=peer_daemon_helpers.base_python(),
            keyfile=str(cls.keyfile),
            env={
                "SystemRoot": os.environ.get("SystemRoot", ""),
                "TEMP": str(cls.temp),
                "TMP": str(cls.temp),
                "LOCALAPPDATA": str(cls.state),
                "PATH": os.environ.get("PATH", ""),
                "DAYZ_MCP_SHARED_ROOT": str(cls.root / "shared"),
            },
            tools=TOOLS,
            registry=str(cls.registry),
        )
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.addClassCleanup(cls.environ.stop)
        cls.addClassCleanup(cls.daemon.stop)

    def setUp(self) -> None:
        self.identity = ClientIdentity(
            "unknown", 21, 1, "2026-12-24T00:00:00Z", "peer-session", "peer"
        )

    # ------------------------------------------------------------ helpers

    def _argv(self) -> list[str]:
        return windows_relay._child_argv(self.bundle, lifecycle=True)

    def _child_env(self) -> dict[str, str]:
        return {
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "DAYZ_MCP_CLIENT_ID_JSON": json.dumps(self.identity.to_payload()),
            "DAYZ_MCP_LEASE_TOKEN": "lease-token-for-test",
            "DAYZ_MCP_NORMAL_POLICY_JSON": self.daemon.policy_json,
        }

    def _start(
        self,
        phase: str,
        spawn: dict[str, object] | None = None,
        *,
        argv: list[str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        envelope = _peer_envelope(phase, spawn or _peer_spawn(self.root))
        frame = peer_daemon_helpers.start_frame(_PEER_RUN, _PEER_OPERATION, envelope)
        run_argv = argv or self._argv()
        env = self._child_env()

        def run() -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                run_argv, input=frame, capture_output=True, env=env, timeout=120
            )

        return peer_daemon_helpers.retry_transport_miss(run)

    def _answer(self, done: subprocess.CompletedProcess[bytes]) -> dict[str, object]:
        return json.loads(done.stdout.decode("utf-8"))

    def _assert_refused(self, done: subprocess.CompletedProcess[bytes]) -> None:
        self.assertEqual(done.returncode, 1, done.stderr[-2000:])
        self.assertEqual(self._answer(done), {"error": "sealed_launcher_required"})

    # ------------------------------------------------------------ admitted

    def test_a_real_lifecycle_child_reserves_and_commits(self) -> None:
        reserved = self._start("reserve")
        self.assertEqual(reserved.returncode, 0, (reserved.stdout[-2000:], reserved.stderr[-2000:]))
        answer = self._answer(reserved)
        self.assertEqual(
            (answer.get("ok"), answer.get("run_id"), answer.get("state"), answer.get("starting_phase")),
            (True, _PEER_RUN, "STARTING", "reserved"),
        )
        committed = self._start("commit")
        self.assertEqual(committed.returncode, 0, (committed.stdout[-2000:], committed.stderr[-2000:]))
        answer = self._answer(committed)
        self.assertEqual(
            (answer.get("ok"), answer.get("run_id"), answer.get("state")),
            (True, _PEER_RUN, "RUNNING"),
        )

    # ------------------------------------------------------------ refused

    def test_a_child_with_another_app_hash_is_refused(self) -> None:
        argv = self._argv()
        argv[argv.index("--app-sha256") + 1] = "0" * 64
        done = self._start("reserve", argv=argv)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")

    def test_a_bundle_changed_after_the_install_is_refused(self) -> None:
        policy = self.bundle.root / "request-policy.json"
        original = policy.read_bytes()
        policy.write_bytes(original + b" ")
        try:
            done = self._start("reserve")
        finally:
            policy.write_bytes(original)
        self._assert_refused(done)

    def test_the_same_command_line_plus_one_argument_is_refused(self) -> None:
        done = self._start("reserve", argv=self._argv() + ["--lifecycle-child"])
        self._assert_refused(done)

    def test_a_commit_from_another_parent_is_refused(self) -> None:
        reserved = self._start("reserve")
        self.assertEqual(reserved.returncode, 0, (reserved.stdout[-2000:], reserved.stderr[-2000:]))
        self.assertEqual(self._answer(reserved).get("starting_phase"), "reserved")
        spawner = self.root / "spawner.py"
        spawner.write_text(_SPAWNER_PROGRAM, encoding="utf-8")
        spec = self.root / "spawn.json"
        spec.write_text(
            json.dumps({"argv": self._argv(), "env": self._child_env()}), encoding="utf-8"
        )
        done = peer_daemon_helpers.retry_transport_miss(
            lambda: subprocess.run(
                [peer_daemon_helpers.base_python(), str(spawner), str(spec)],
                input=peer_daemon_helpers.start_frame(
                    _PEER_RUN, _PEER_OPERATION, _peer_envelope("commit", _peer_spawn(self.root))
                ),
                capture_output=True,
                timeout=120,
            )
        )
        self._assert_refused(done)

    def test_a_plain_http_client_with_the_key_is_refused(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=120)
        try:
            body = peer_daemon_helpers.canonical_request(
                {
                    "identity": self.identity.to_payload(),
                    "lease_token": "lease-token-for-test",
                    "request": _peer_envelope("reserve", _peer_spawn(self.root)),
                }
            )
            connection.request(
                "POST",
                f"/lifecycle/start?key={self.key}",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            self.assertEqual(
                json.loads(response.read().decode("utf-8")),
                {"error": "sealed_launcher_required"},
            )
        finally:
            connection.close()

    def test_a_retail_server_start_is_refused(self) -> None:
        retail = str(self.root / "game" / "DayZServer_x64.exe")
        done = self._start("reserve", _peer_spawn(self.root, exe=retail))
        self._assert_refused(done)

    def test_an_interpreter_alias_in_another_folder_is_refused(self) -> None:
        # The alias runs the real lifecycle child. What a pyvenv.cfg beside it can
        # make the interpreter load depends on the CPython release: 3.14.11 no
        # longer reads its ``home`` when the base executable has the library.
        argv = self._argv()
        scripts = self.root / "alias" / "Scripts"
        if not scripts.exists():
            scripts.parent.mkdir()
            subprocess.run(
                [
                    "cmd",
                    "/c",
                    "mklink",
                    "/J",
                    str(scripts),
                    str(Path(argv[0]).resolve().parent),
                ],
                check=True,
                capture_output=True,
            )
        done = self._start(
            "reserve", argv=[str(scripts / Path(argv[0]).name), *argv[1:]]
        )
        self._assert_refused(done)

    def test_a_child_with_i_and_s_instead_of_I_and_S_is_refused(self) -> None:
        argv = self._argv()
        self.assertEqual(argv[1:3], ["-I", "-S"])
        argv[1:3] = ["-i", "-s"]
        site = self.root / "rogue-site"
        site.mkdir(exist_ok=True)
        (site / "sitecustomize.py").write_text(
            peer_daemon_helpers.ROGUE_PSUTIL_PROGRAM, encoding="utf-8"
        )
        spec = self.root / "rogue.json"
        spec.write_text(
            json.dumps(
                {
                    "port": self.daemon.port,
                    "path": f"/lifecycle/start?key={self.key}",
                    "body": {
                        "identity": self.identity.to_payload(),
                        "lease_token": "lease-token-for-test",
                        "request": _peer_envelope("reserve", _peer_spawn(self.root)),
                    },
                }
            ),
            encoding="utf-8",
        )
        env = self._child_env()
        env["PYTHONPATH"] = str(site)
        env["DAYZ_MCP_TEST_ROGUE"] = str(spec)
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=120
        )
        self.assertEqual(
            self._answer(done), {"error": "sealed_launcher_required"}, done.stderr[-2000:]
        )
        self.assertEqual(done.returncode, 1, done.stderr[-2000:])

    def test_a_present_launcher_registry_refuses_the_python_child(self) -> None:
        states = {
            "broken_json": lambda: self.registry.write_bytes(b"{broken"),
            "directory": self.registry.mkdir,
            # A junction to a folder that is not there: lexists still sees it.
            "broken_link": lambda: subprocess.run(
                [
                    "cmd",
                    "/c",
                    "mklink",
                    "/J",
                    str(self.registry),
                    str(self.root / "gone"),
                ],
                check=True,
                capture_output=True,
            ),
        }
        for label, create in states.items():
            with self.subTest(registry=label):
                create()
                try:
                    self._assert_refused(self._start("reserve"))
                finally:
                    if label == "broken_json":
                        self.registry.unlink()
                    else:
                        os.rmdir(self.registry)

    def test_only_the_compiled_caller_publishes_a_sealed_peer(self) -> None:
        from dayz_mcp import box_reserve

        python_caller = box_reserve.SealedCaller(1, 1.0, "ab" * 32, sealed=False)
        compiled_caller = box_reserve.SealedCaller(1, 1.0, "ab" * 32)
        cases = (
            (python_caller, False),
            (compiled_caller, True),
            (True, True),
            (False, False),
            (None, False),
        )
        for verdict, expected in cases:
            with self.subTest(verdict=verdict):
                token = box_reserve.publish_sealed_peer(verdict)
                try:
                    self.assertIs(box_reserve.sealed_peer_verified(), expected)
                finally:
                    box_reserve.reset_sealed_peer(token)

    def test_a_connection_psutil_cannot_follow_is_refused(self) -> None:
        from dayz_mcp import box_reserve

        class Connection:
            def getpeername(self) -> tuple[str, int]:
                return ("127.0.0.1", 1)

            def getsockname(self) -> tuple[str, int]:
                return ("127.0.0.1", 2)

        self.assertIs(box_reserve.production_peer_accreditor(Connection()), False)
        self.assertIs(box_reserve.production_peer_accreditor(object()), False)
        with patch.object(box_reserve, "_client_pid", return_value=0x7FFFFFFF):
            self.assertIs(box_reserve.production_peer_accreditor(Connection()), False)
            self.assertIs(box_reserve._python_launcher_peer(Connection()), False)


class PythonLauncherPeerImageTest(unittest.TestCase):
    """The lifecycle child's image must be the same file and resolved path."""

    class _Process:
        def __init__(self, pid: int, image: str, argv: list[str], created: float) -> None:
            self.pid = pid
            self._image = image
            self._argv = argv
            self._created = created
            self._parent: "PythonLauncherPeerImageTest._Process | None" = None

        def exe(self) -> str:
            return self._image

        def cmdline(self) -> list[str]:
            return list(self._argv)

        def create_time(self) -> float:
            return self._created

        def parent(self) -> "PythonLauncherPeerImageTest._Process | None":
            return self._parent

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(os.path.realpath(self.temporary.name))
        self.real_dir = self.root / "runtime"
        self.real_dir.mkdir()
        self.real_exe = self.real_dir / "python.exe"
        self.real_exe.write_bytes(b"interpreter")

    def _check(self, image: Path, expected: Path | None = None) -> object:
        from dayz_mcp import box_reserve

        expected_exe = str(self.real_exe if expected is None else expected)
        argv = [expected_exe, "-I", "-S"]
        parent = self._Process(2, expected_exe, argv, 10.0)
        child = self._Process(1, str(image), argv, 11.0)
        child._parent = parent

        class Connection:
            def getpeername(self) -> tuple[str, int]:
                return ("127.0.0.1", 1)

            def getsockname(self) -> tuple[str, int]:
                return ("127.0.0.1", 2)

        with patch.dict(
            sys.modules, {"psutil": types.SimpleNamespace(Process=lambda pid: child)}
        ), patch.object(
            box_reserve,
            "_python_launcher_lifecycle",
            return_value=(argv, "ab" * 32),
        ), patch.object(box_reserve, "_client_pid", return_value=1):
            return box_reserve._python_launcher_peer_checked(Connection())

    def _alias_folder(self) -> Path:
        link = self.root / "linked"
        if WINDOWS:
            import _winapi

            _winapi.CreateJunction(str(self.real_dir), str(link))
        else:
            os.symlink(self.real_dir, link, target_is_directory=True)
        return link

    def test_a_hard_link_in_another_folder_is_refused(self) -> None:
        from dayz_mcp import box_reserve

        other = self.root / "other"
        other.mkdir()
        image = other / "python.exe"
        os.link(self.real_exe, image)
        self.assertIs(self._check(image), False)
        self.assertIs(self._check(self.real_exe, expected=image), False)
        self.assertIsInstance(self._check(self.real_exe), box_reserve.SealedCaller)

    def test_a_junction_or_symlink_to_the_runtime_folder_is_admitted(self) -> None:
        from dayz_mcp import box_reserve

        linked = self._alias_folder() / "python.exe"
        self.assertIsInstance(self._check(linked), box_reserve.SealedCaller)
        self.assertIsInstance(
            self._check(self.real_exe, expected=linked), box_reserve.SealedCaller
        )


class _FakeLock:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@unittest.skipUnless(WINDOWS, "the launcher registry choice of Windows")
class LauncherChoiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.temporary.name))
        self.state = self.root / "state"
        self.state.mkdir()
        self.registry = self.root / "approved-launchers.json"
        patcher = patch.dict(os.environ, {"LOCALAPPDATA": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (
            ("_CANONICAL_REGISTRY", self.registry),
            ("acquire_registry_lock", lambda **_kw: _FakeLock()),
            ("acquire_registry_lock_with_retry", lambda **_kw: _FakeLock()),
        ):
            patcher = patch.object(
                registry_lock if name != "_CANONICAL_REGISTRY" else launcher_registry, name, value
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        self.policy = _write_policy(self.root / "project")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def install_bundle(self) -> None:
        windows_launcher.install(self.policy)

    def write_registry(self, content: bytes) -> None:
        self.registry.write_bytes(content)

    def write_valid_registry(self) -> None:
        launcher_root = self.root / "compiled"
        launcher_root.mkdir()
        (launcher_root / "dayz-test-launcher.exe").write_bytes(b"MZ-compiled")
        entry = launcher_registry._create_registry_entry_for_test(
            "dayz-test-v1", launcher_root, "dayz-test-launcher.exe"
        )
        self.write_registry(
            json.dumps({"format_version": 1, "launchers": [entry]}).encode("utf-8")
        )

    def open_all(self) -> list[object]:
        results: list[object] = [
            launcher_registry.open_approved_launcher("dayz-test-v1"),
            launcher_registry.read_approved_launcher("dayz-test-v1"),
            launcher_registry.try_open_approved_launcher("dayz-test-v1"),
        ]

        async def open_async() -> object:
            async with launcher_registry.open_approved_launcher_async("dayz-test-v1") as opened:
                return opened

        results.append(asyncio.run(open_async()))
        return results

    def error_all(self) -> list[tuple[str, str]]:
        errors: list[tuple[str, str]] = []

        def record(name: str, call) -> None:
            try:
                call()
            except Exception as error:  # noqa: BLE001 - the agreement is the point
                errors.append((name, f"{type(error).__name__}:{error}"))
            else:
                errors.append((name, "no error"))

        record("open", lambda: launcher_registry.open_approved_launcher("dayz-test-v1"))
        record("read", lambda: launcher_registry.read_approved_launcher("dayz-test-v1"))
        record("try_open", lambda: launcher_registry.try_open_approved_launcher("dayz-test-v1"))

        async def open_async() -> None:
            async with launcher_registry.open_approved_launcher_async("dayz-test-v1"):
                pass

        record("open_async", lambda: asyncio.run(open_async()))
        return errors

    def test_no_registry_and_no_bundle_keeps_todays_answer(self) -> None:
        self.assertFalse(launcher_registry.python_launcher_applies())
        errors = self.error_all()
        self.assertEqual(len(errors), 4)
        for name, error in errors:
            self.assertEqual(error, "ValueError:invalid_launcher_registry", name)

    @slow_test
    def test_launcher_choice_is_one_question_for_setup_doctor_and_the_tool(self) -> None:
        # Setup asks before installing: the registry question alone.
        self.assertTrue(launcher_registry.python_launcher_selected())
        # The tool's bundle accessor also needs the installed bundle.
        self.assertFalse(launcher_registry.python_launcher_applies())
        self.install_bundle()
        self.assertTrue(launcher_registry.python_launcher_selected())
        self.assertTrue(launcher_registry.python_launcher_applies())
        # Anything at the registry path, a directory included, is compiled.
        self.registry.mkdir()
        self.assertFalse(launcher_registry.python_launcher_selected())
        self.assertFalse(launcher_registry.python_launcher_applies())

    @slow_test
    def test_no_registry_and_a_bundle_opens_the_python_launcher_from_all_four(self) -> None:
        self.install_bundle()
        self.assertTrue(launcher_registry.python_launcher_applies())
        with patch.object(
            registry_lock, "acquire_registry_lock", side_effect=AssertionError("lock taken")
        ), patch.object(
            registry_lock,
            "acquire_registry_lock_with_retry",
            side_effect=AssertionError("lock taken"),
        ):
            opened = self.open_all()
        for item in opened:
            self.assertIsInstance(item, windows_launcher.WindowsOpenedLauncher)
            item.close()
        self.assertFalse((self.root / "approved-launchers.lock").exists())

    def test_a_registry_wins_and_the_python_bundle_is_not_opened(self) -> None:
        self.install_bundle()
        self.write_valid_registry()
        self.assertFalse(launcher_registry.python_launcher_applies())
        with patch.object(
            windows_launcher, "open_launcher", side_effect=AssertionError("python launcher opened")
        ):
            opened = self.open_all()
        for item in opened:
            self.assertIsInstance(item, launcher_registry._OpenedLauncher)
            item.close()

    @slow_test
    def test_a_broken_registry_fails_closed_and_the_python_bundle_is_not_opened(self) -> None:
        self.install_bundle()
        self.write_registry(b"{broken")
        self.assertFalse(launcher_registry.python_launcher_applies())
        with patch.object(
            windows_launcher, "open_launcher", side_effect=AssertionError("python launcher opened")
        ):
            errors = self.error_all()
        self.assertEqual(len(errors), 4)
        for name, error in errors:
            self.assertEqual(error, "ValueError:invalid_launcher_registry", name)

    def test_a_directory_in_place_of_the_registry_counts_as_present(self) -> None:
        self.install_bundle()
        self.registry.mkdir()
        self.assertFalse(launcher_registry.python_launcher_applies())
        with patch.object(
            windows_launcher, "open_launcher", side_effect=AssertionError("python launcher opened")
        ):
            errors = self.error_all()
        self.assertEqual(len(errors), 4)
        for name, error in errors:
            self.assertEqual(error, "ValueError:invalid_launcher_registry", name)


@unittest.skipUnless(WINDOWS, "the Windows wheel")
class WindowsWheelTest(unittest.TestCase):
    @slow_test
    def test_stage_copies_the_launcher_sources_from_their_only_place(self) -> None:
        import build_wheel

        self.assertFalse((TOOLS / "dayz_mcp" / "launcher_src").exists())
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "stage"
            build_wheel.stage_wheel_tree(TOOLS, REPO / "playbooks", stage, b"{}")
            self.assertEqual(
                (stage / "build_native_launcher.py").read_bytes(),
                (TOOLS / "build_native_launcher.py").read_bytes(),
            )
            launcher_src = stage / "dayz_mcp" / "launcher_src"
            self.assertEqual(
                (launcher_src / "packaged-modules.lock.json").read_bytes(),
                (TOOLS / "packaged-modules.lock.json").read_bytes(),
            )
            self.assertEqual(
                (launcher_src / "app_main.py").read_bytes(),
                (TOOLS / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py").read_bytes(),
            )

    @slow_test
    def test_the_wheel_installs_and_loads_without_the_clone(self) -> None:
        import build_wheel

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(os.path.realpath(temporary))
            stage = build_wheel.stage_wheel_tree(
                TOOLS, REPO / "playbooks", base / "stage", b'{"version":"test"}'
            )
            wheel = build_wheel.build_wheel(stage, base / "out")
            unpacked = base / "unpacked"
            with zipfile.ZipFile(wheel) as archive:
                archive.extractall(unpacked)
            state = base / "state"
            state.mkdir()
            elsewhere = base / "elsewhere"
            elsewhere.mkdir()
            policy = _write_policy(base / "project")
            script = (
                "import json, os, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "os.environ['LOCALAPPDATA'] = sys.argv[2]\n"
                "tools = os.path.normcase(os.path.abspath(sys.argv[4]))\n"
                "assert tools not in [os.path.normcase(os.path.abspath(p)) for p in sys.path], sys.path\n"
                "from dayz_mcp import windows_launcher\n"
                "result = windows_launcher.install(sys.argv[3])\n"
                "bundle = windows_launcher.load_verified_bundle(windows_launcher.open_launcher())\n"
                "print(json.dumps({'module': windows_launcher.__file__,\n"
                "  'root': str(bundle.root), 'app_sha256': bundle.app_sha256,\n"
                "  'mods': [item.policy.mod for item in bundle.sealed_policies],\n"
                "  'projects': result['projects']}))\n"
            )
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-I",
                    "-c",
                    script,
                    str(unpacked),
                    str(state),
                    str(policy),
                    str(TOOLS),
                ],
                cwd=str(elsewhere),
                input=b"",
                capture_output=True,
                env={"SystemRoot": os.environ.get("SystemRoot", ""), "TEMP": str(base), "TMP": str(base)},
                timeout=600,
            )
            self.assertEqual(done.returncode, 0, done.stderr[-3000:])
            result = json.loads(done.stdout.decode("utf-8"))
            self.assertTrue(
                os.path.normcase(result["module"]).startswith(os.path.normcase(str(unpacked)))
            )
            self.assertEqual(result["mods"], ["DayZ_MCP"])
            self.assertEqual(result["projects"], ["DayZ_MCP"])
            installed_root = Path(result["root"])
            expected = windows_launcher.sealed_sources()
            with zipfile.ZipFile(installed_root / "app.pyz") as archive:
                members = {item.filename: archive.read(item) for item in archive.infolist()}
            self.assertEqual(members, expected)

            import_script = (
                "import os, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "os.chdir(sys.argv[2])\n"
                "import build_native_launcher\n"
                "print(build_native_launcher.__file__)\n"
            )
            clean = base / "clean-cwd"
            clean.mkdir()
            imported = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-I",
                    "-c",
                    import_script,
                    str(unpacked),
                    str(clean),
                ],
                cwd=str(clean),
                input=b"",
                capture_output=True,
                env={"SystemRoot": os.environ.get("SystemRoot", ""), "TEMP": str(base), "TMP": str(base)},
                timeout=180,
            )
            self.assertEqual(imported.returncode, 0, imported.stderr[-3000:])
            self.assertEqual(
                os.path.normcase(imported.stdout.decode("utf-8").strip()),
                os.path.normcase(str(unpacked / "build_native_launcher.py")),
            )
            self.assertEqual(list(clean.iterdir()), [])

    @slow_test
    def test_the_installed_wheel_answers_setup_doctor_and_list_projects(self) -> None:
        """setup --json, a second setup, doctor and list_projects from a fresh venv.

        The wheel is built from this tree and installed offline into a new
        virtual environment; the dependencies (mcp, psutil) come from the
        interpreter running the tests through a .pth file. Everything else
        lives under the temporary directory: the profile (LOCALAPPDATA,
        USERPROFILE, TEMP) and the made-up Steam folder. The two host seams a
        temporary profile cannot redirect are stubbed in the driver: the
        Windows known-folder profile, and the installer transaction that would
        run the real claude.exe and codex.exe CLIs.
        """
        import install_mcp
        import build_wheel
        from dayz_mcp import setup_cmd
        from tests import windows_launcher_helpers as helpers

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(os.path.realpath(temporary))
            pbo = b"fake-pbo-bytes"
            version = helpers.version_document(pbo)
            stage = build_wheel.stage_wheel_tree(
                TOOLS, REPO / "playbooks", base / "stage", version
            )
            wheel = build_wheel.build_wheel(stage, base / "out")

            venv = base / "venv"
            created = subprocess.run(
                [sys.executable, "-m", "venv", str(venv)],
                capture_output=True,
                text=True,
                timeout=600,
            )
            self.assertEqual(created.returncode, 0, created.stderr[-3000:])
            venv_python = venv / "Scripts" / "python.exe"
            install_env = {
                "SystemRoot": os.environ.get("SystemRoot", ""),
                "TEMP": str(base),
                "TMP": str(base),
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            }
            installed = subprocess.run(
                [
                    str(venv_python),
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--no-deps",
                    "--disable-pip-version-check",
                    str(wheel),
                ],
                capture_output=True,
                text=True,
                env=install_env,
                timeout=600,
            )
            self.assertEqual(installed.returncode, 0, installed.stderr[-3000:])
            # The interpreter that runs the tests carries mcp and psutil.
            import mcp
            import psutil

            dependencies = []
            for module in (mcp, psutil):
                site = Path(module.__file__).resolve().parent.parent
                if str(site) not in dependencies:
                    dependencies.append(str(site))
            (venv / "Lib" / "site-packages" / "_dayz_mcp_test_deps.pth").write_text(
                "\n".join(dependencies) + "\n", encoding="utf-8"
            )

            profile = base / "profile"
            for folder in (profile / "LocalAppData", profile / "home", profile / "temp"):
                folder.mkdir(parents=True)
            steam = helpers.make_fake_steam(
                base, pbo=pbo, item_id=setup_cmd.WORKSHOP_ITEM_ID, version=version
            )
            claude = helpers.write_cli_stub(base / "claude.exe")
            codex = helpers.write_cli_stub(base / "codex.exe")

            driver = base / "driver.py"
            driver.write_text(_WHEEL_DRIVER, encoding="utf-8")
            run_env = {
                "SystemRoot": os.environ.get("SystemRoot", ""),
                "LOCALAPPDATA": str(profile / "LocalAppData"),
                "USERPROFILE": str(profile / "home"),
                "HOME": str(profile / "home"),
                "TEMP": str(profile / "temp"),
                "TMP": str(profile / "temp"),
                "PYTHONNOUSERSITE": "1",
                "PATH": os.environ.get("PATH", ""),
                "SystemDrive": os.environ.get("SystemDrive", ""),
                "COMSPEC": os.environ.get("COMSPEC", ""),
                "PATHEXT": os.environ.get("PATHEXT", ""),
            }

            def drive(mode: str, *extra: str):
                done = subprocess.run(
                    [
                        str(venv_python),
                        "-B",
                        str(driver),
                        str(profile),
                        str(steam.steam),
                        str(claude),
                        str(codex),
                        str(TOOLS),
                        mode,
                        *extra,
                    ],
                    cwd=str(profile),
                    capture_output=True,
                    text=True,
                    env=run_env,
                    timeout=600,
                )
                self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-4000:])
                return json.loads(done.stdout)

            first = drive("setup")
            self.assertEqual(first["code"], 0)
            self.assertTrue(
                os.path.normcase(str(first["module"])).startswith(
                    os.path.normcase(str(venv))
                ),
                first["module"],
            )
            payload = first["payload"]
            self.assertTrue(payload["ok"], payload)
            report = payload["dayz_test_run"]
            self.assertTrue(report["ready"], report)
            self.assertTrue(report["build_ready"], report)
            self.assertEqual(
                report["launcher"],
                {"kind": "python", "ok": True, "projects": ["MyFirstMod"]},
            )
            self.assertEqual(report["policy"]["state"], "written")
            self.assertEqual(report["missing"], [])
            self.assertEqual(report["next_steps"], [])
            self.assertEqual(sorted(first["registered"][0]), ["CLAUDE", "CODEX"])
            self.assertIn("--client-platform", first["registered"][0]["CLAUDE"][1])
            self.assertIn("claude", first["registered"][0]["CLAUDE"][1])
            self.assertIn("codex", first["registered"][0]["CODEX"][1])

            home = profile / "home"
            policy_path = profile / "LocalAppData" / "DayZ_MCP" / "launcher-policy.json"
            self.assertEqual(report["policy"]["path"], str(policy_path))
            document = json.loads(policy_path.read_text(encoding="utf-8"))
            project = document["projects"][0]
            self.assertEqual(project["mod"], "MyFirstMod")
            self.assertEqual(project["default_base_mods"], [])
            self.assertEqual(project["default_source"]["path"], str(home / "DayZ_MCP" / "projects" / "MyFirstMod"))
            self.assertEqual(
                project["mod_roots"],
                [
                    {
                        "path": str(home / "DayZ_MCP" / "mods"),
                        "allow_root_junction": True,
                    },
                    {"path": str(steam.item), "allow_root_junction": False},
                ],
            )
            script = (home / "DayZ_MCP" / "projects" / "MyFirstMod" / "scripts" / "5_Mission" / "MyFirstMod.c")
            self.assertTrue(script.is_file())
            self.assertIn("[MyFirstMod] loaded", script.read_text(encoding="utf-8"))
            self.assertTrue((home / "DayZ_MCP" / "mods" / "@DayZ_MCP").exists())

            before_policy = policy_path.read_bytes()
            before_policy_mtime = policy_path.stat().st_mtime_ns
            before_home = helpers.tree_state(home)
            second = drive("setup")
            self.assertEqual(second["code"], 0)
            self.assertTrue(second["payload"]["ok"], second["payload"])
            second_report = second["payload"]["dayz_test_run"]
            self.assertEqual(second_report["policy"], {"state": "existing", "path": str(policy_path)})
            self.assertTrue(second_report["ready"])
            self.assertEqual(
                second_report["launcher"],
                {"kind": "python", "ok": True, "projects": ["MyFirstMod"]},
            )
            self.assertEqual(policy_path.read_bytes(), before_policy)
            self.assertEqual(policy_path.stat().st_mtime_ns, before_policy_mtime)
            self.assertEqual(helpers.tree_state(home), before_home)

            doctor = drive("doctor", str(steam.item))
            codes = [finding.get("code") for finding in doctor["payload"]["findings"]]
            self.assertNotIn("PYTHON_LAUNCHER_NOT_READY", codes)
            self.assertIn("findings", doctor["payload"])

            projects = drive("projects")
            self.assertTrue(
                os.path.normcase(str(projects["module"])).startswith(
                    os.path.normcase(str(venv))
                ),
                projects["module"],
            )
            self.assertEqual(projects["projects"], {"projects": [{"name": "MyFirstMod"}]})

            # Doctor's silence means the bundle was there and verified: without
            # it, the same doctor warns about the Python launcher.
            shutil.rmtree(profile / "LocalAppData" / "DayZ_MCP" / "windows-launchers")
            missing = drive("doctor", str(steam.item))
            self.assertIn(
                "PYTHON_LAUNCHER_NOT_READY",
                [finding.get("code") for finding in missing["payload"]["findings"]],
            )


if __name__ == "__main__":
    unittest.main()
