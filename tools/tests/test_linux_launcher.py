"""The Linux dayz-test-v1 path: bundle, worker host, path authority, host probes."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch
from tests._tiers import slow_test
from tests import peer_daemon_helpers

POSIX = os.name != "nt"

if POSIX:
    from dayz_mcp import linux_compat

    linux_compat.install()
    from dayz_mcp import host_config, linux_launcher, orphan_guard, request_path_authority
    from dayz_mcp.process_lifecycle import ProcessLifecycle, _holder_unattributed
    from dayz_mcp.session_coordination import ClientIdentity

TOOLS = Path(__file__).resolve().parent.parent


def _write_policy(root: Path) -> Path:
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
                "mod": "DayZ_MCP",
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
    path = root / "launcher-policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path


@unittest.skipUnless(POSIX, "the Linux launcher bundle")
class LinuxBundleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.root = Path(os.path.realpath(self.temporary.name))
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        patcher = patch.dict(os.environ, {"LOCALAPPDATA": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.policy = _write_policy(self.root / "project")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def install_and_open(self) -> object:
        linux_launcher.install(self.policy)
        opened = linux_launcher.open_launcher()
        return linux_launcher.load_verified_bundle(opened)

    def test_installed_bundle_verifies_and_carries_the_policy(self) -> None:
        bundle = self.install_and_open()
        self.assertEqual([item.policy.mod for item in bundle.sealed_policies], ["DayZ_MCP"])
        runtime = bundle.validated_worker_runtime("DayZ_MCP", str(self.root / "project" / "dev"))
        self.assertTrue(runtime.diag_executable.endswith("/DayZServer"))

    def test_reinstall_replaces_the_bundle(self) -> None:
        first = self.install_and_open().manifest_sha256
        second = self.install_and_open().manifest_sha256
        self.assertEqual(first, second)
        self.assertEqual(
            sorted(entry.name for entry in (self.state / "DayZ_MCP" / "linux-launchers").iterdir()),
            ["dayz-test-v1"],
        )

    def test_tampered_or_extra_files_are_refused(self) -> None:
        self.install_and_open()
        root = self.state / "DayZ_MCP" / "linux-launchers" / "dayz-test-v1"
        for name in ("app.pyz", "worker-runtime.json", "request-policy.json"):
            original = (root / name).read_bytes()
            (root / name).write_bytes(original + b" ")
            with self.subTest(name=name), self.assertRaises(ValueError):
                linux_launcher.load_verified_bundle(linux_launcher.open_launcher())
            (root / name).write_bytes(original)
        (root / "extra").write_bytes(b"x")
        with self.assertRaises(ValueError):
            linux_launcher.load_verified_bundle(linux_launcher.open_launcher())

    def test_group_writable_bundle_is_refused(self) -> None:
        self.install_and_open()
        root = self.state / "DayZ_MCP" / "linux-launchers" / "dayz-test-v1"
        os.chmod(root, 0o770)
        with self.assertRaises(ValueError):
            linux_launcher.open_launcher()

    def test_worker_host_runs_the_sealed_worker_from_the_archive(self) -> None:
        bundle = self.install_and_open()
        argv = linux_launcher._host_argv(bundle, lifecycle=False)
        read, write = os.pipe()
        try:
            env = dict(os.environ, DAYZ_MCP_CANCEL_HANDLE=str(read), PYTHONPATH=str(TOOLS))
            done = subprocess.run(
                argv, input=b"", capture_output=True, env=env, pass_fds=(read,), timeout=60
            )
        finally:
            os.close(read)
            os.close(write)
        # No bootstrap frame on stdin: the sealed app_main answers with its terminal.
        size = struct.unpack("<I", done.stdout[:4])[0]
        body = done.stdout[4 : 4 + size]
        self.assertTrue(body.startswith(b"DZW1"), done.stderr[-2000:])
        terminal = json.loads(body[4:])
        self.assertEqual(terminal["error_code"], "internal_failure")
        self.assertEqual(done.returncode, 2)

    def test_worker_host_refuses_an_archive_with_another_hash(self) -> None:
        bundle = self.install_and_open()
        argv = linux_launcher._host_argv(bundle, lifecycle=False)
        argv[argv.index("--app-sha256") + 1] = "0" * 64
        done = subprocess.run(
            argv, input=b"", capture_output=True, env=dict(os.environ, PYTHONPATH=str(TOOLS)), timeout=60
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn(b"DZW1", done.stdout)

    def _variant_bundle(self, marker_source: bytes) -> object:
        real = linux_launcher.sealed_sources()
        variant = dict(real)
        variant["dayz_mcp/linux_worker_host.py"] = marker_source
        with patch.object(linux_launcher, "sealed_sources", return_value=variant):
            linux_launcher.install(self.policy)
            return linux_launcher.load_verified_bundle(linux_launcher.open_launcher())

    def test_archived_host_variant_runs_for_both_children(self) -> None:
        marker = b"import sys\nprint('ARCHIVED_HOST_MARKER', flush=True)\nsys.exit(7)\n"
        bundle = self._variant_bundle(marker)
        for lifecycle in (False, True):
            with self.subTest(lifecycle=lifecycle):
                argv = linux_launcher._host_argv(bundle, lifecycle=lifecycle)
                self.assertNotIn("-m", argv)
                done = subprocess.run(argv, input=b"", capture_output=True, timeout=60)
                self.assertEqual(done.returncode, 7, done.stderr[-2000:])
                self.assertIn(b"ARCHIVED_HOST_MARKER", done.stdout)

    def test_a_pth_hook_in_site_packages_does_not_run(self) -> None:
        marker = b"import sys\nprint('ARCHIVED_HOST_MARKER', flush=True)\nsys.exit(7)\n"
        bundle = self._variant_bundle(marker)
        venv = self.root / "venv"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(venv)],
            check=True,
            capture_output=True,
            timeout=120,
        )
        site_packages = next(venv.glob("lib/python*/site-packages"))
        hook_marker = self.root / "pth-ran"
        (site_packages / "startup_hook.pth").write_text(
            f"import pathlib; pathlib.Path({str(hook_marker)!r}).write_text('x')\n"
        )
        python = venv / "bin" / "python"
        for lifecycle in (False, True):
            with self.subTest(lifecycle=lifecycle):
                argv = linux_launcher._host_argv(bundle, lifecycle=lifecycle)
                argv[0] = str(python)
                done = subprocess.run(argv, input=b"", capture_output=True, timeout=60)
                self.assertIn(b"ARCHIVED_HOST_MARKER", done.stdout)
                self.assertFalse(hook_marker.exists())

    def test_the_linux_sealed_set_is_import_closed(self) -> None:
        import ast

        from dayz_mcp import native_bundle

        sealed = set(native_bundle._APP_PACKAGED_MODULES) | set(linux_launcher.LINUX_EXTRA_MODULES)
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

    def test_the_linux_overlay_is_sealed_inside_app_pyz(self) -> None:
        # The overlay decides how the sealed worker behaves (paths, locks, the
        # build relay). Outside app.pyz an edit would change the worker while the
        # bundle still verified, so the three modules must be members.
        bundle = self.install_and_open()
        root = self.state / "DayZ_MCP" / "linux-launchers" / "dayz-test-v1"
        import zipfile

        from dayz_mcp import linux_worker_host

        with zipfile.ZipFile(root / "app.pyz") as archive:
            members = set(archive.namelist())
        for name in ("linux_compat.py", "linux_build.py", "byte_lock.py", "linux_worker_host.py"):
            with self.subTest(name=name):
                self.assertIn(f"dayz_mcp/{name}", members)
        # And the worker host's finder is what serves them: it is inserted at
        # meta_path[0], ahead of the working tree.
        app_members = linux_worker_host._read_app(root, bundle.app_sha256)
        finder = linux_worker_host._SealedModuleFinder(app_members, str(root / "app.pyz"))
        for name in ("linux_compat", "linux_build", "byte_lock", "linux_worker_host"):
            with self.subTest(name=name):
                self.assertIsNotNone(finder.find_spec(f"dayz_mcp.{name}"))

    def test_a_drifted_overlay_is_refused_before_the_worker_starts(self) -> None:
        # Editing linux_compat.py must invalidate the bundle, not silently change
        # what the sealed worker does. sealed_sources() is the check that runs.
        lock = json.loads((TOOLS / "packaged-modules.linux.lock.json").read_text())
        relative = "tools/dayz_mcp/linux_compat.py"
        self.assertIn(relative, lock["files"])
        lock["files"][relative] = "0" * 64
        with tempfile.TemporaryDirectory() as holder:
            drifted = Path(holder) / "packaged-modules.linux.lock.json"
            drifted.write_text(json.dumps(lock))
            with patch.object(linux_launcher, "_LINUX_LOCK_PATH", drifted):
                with self.assertRaises(ValueError) as caught:
                    linux_launcher.sealed_sources()
        self.assertIn("packaged_module_drift", str(caught.exception))
        self.assertIn(relative, str(caught.exception))

    def test_a_drifted_host_is_refused_and_a_matching_lock_is_stale(self) -> None:
        # Same check for the worker host, and: a lock updated to match a
        # drifted tree no longer matches the installed manifest.
        self.install_and_open()
        lock = json.loads((TOOLS / "packaged-modules.linux.lock.json").read_text())
        relative = "tools/dayz_mcp/linux_worker_host.py"
        lock["files"][relative] = "0" * 64
        with tempfile.TemporaryDirectory() as holder:
            drifted = Path(holder) / "packaged-modules.linux.lock.json"
            drifted.write_text(json.dumps(lock))
            with patch.object(linux_launcher, "_LINUX_LOCK_PATH", drifted):
                with self.assertRaises(ValueError) as caught:
                    linux_launcher.sealed_sources()
        self.assertIn("packaged_module_drift", str(caught.exception))
        with tempfile.TemporaryDirectory() as holder:
            matched = Path(holder) / "packaged-modules.linux.lock.json"
            matched.write_text(json.dumps(lock))
            with patch.object(linux_launcher, "_LINUX_LOCK_PATH", matched):
                with self.assertRaises(ValueError) as caught:
                    linux_launcher.load_verified_bundle(linux_launcher.open_launcher())
        self.assertIn("invalid_linux_launcher_bundle__stale", str(caught.exception))


@unittest.skipUnless(POSIX, "the msvcrt shim of the Linux worker host")
class WorkerHostShimTest(unittest.TestCase):
    def test_msvcrt_exists_only_while_app_main_is_imported(self) -> None:
        from dayz_mcp import linux_worker_host

        seen: dict[str, object] = {}
        source = b"import msvcrt, sys\nSEEN = msvcrt.open_osfhandle(7, 0)\n"
        module = linux_worker_host._load_app_main({"__main__.py": source}, Path("/bundle"))
        seen["value"] = module.SEEN
        self.assertEqual(seen["value"], 7)
        self.assertNotIn("msvcrt", sys.modules)
        self.assertEqual(module._bundle_root(), Path("/bundle"))
        sys.modules.pop("dayz_test_app_main", None)


@unittest.skipUnless(POSIX, "sealed worker site-packages without site")
class SealedHostSitePackagesTest(unittest.TestCase):
    def test_add_site_packages_finds_psutil_without_site(self) -> None:
        host = TOOLS / "dayz_mcp" / "linux_worker_host.py"
        code = (
            "import pathlib\n"
            f"source = pathlib.Path({str(host)!r}).read_text(encoding='utf-8')\n"
            "namespace = {'__name__': 'linux_worker_host_under_test', '__file__': "
            f"{str(host)!r}}}\n"
            "exec(compile(source, 'linux_worker_host.py', 'exec'), namespace)\n"
            "namespace['_add_site_packages']()\n"
            "import psutil\n"
            "print(psutil.__file__)\n"
        )
        done = subprocess.run(
            [sys.executable, "-I", "-S", "-c", code],
            input=b"",
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn("site-packages", done.stdout.decode("utf-8", "replace"))


@unittest.skipUnless(POSIX, "request_path_authority on POSIX")
class PosixPathAuthorityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.root = Path(os.path.realpath(self.temporary.name))
        (self.root / "root" / "a" / "b").mkdir(parents=True)
        (self.root / "other").mkdir()
        (self.root / "root" / "link").symlink_to(self.root / "other")
        (self.root / "rootlink").symlink_to(self.root / "root")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def capture(self, name: str, *, junction: bool = False) -> object:
        return request_path_authority._capture_root_for_test(
            str(self.root / name), allow_root_junction=junction
        )

    def test_descendant_is_accredited_and_pinned(self) -> None:
        root = self.capture("root")
        with request_path_authority.accredit_exact_paths((str(self.root / "root/a/b"),), (root,)) as paths:
            self.assertEqual(len(paths.identities["exact"]), 1)
            self.assertGreater(paths.handle_count, 0)

    def test_symlink_below_root_missing_path_and_outside_path_are_refused(self) -> None:
        root = self.capture("root")
        for path in ("root/link", "root/missing", "other"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                request_path_authority.accredit_exact_paths((str(self.root / path),), (root,))

    def test_symlinked_root_needs_the_junction_allowance(self) -> None:
        with self.assertRaises(ValueError):
            self.capture("rootlink")
        root = self.capture("rootlink", junction=True)
        with request_path_authority.accredit_exact_paths((str(self.root / "rootlink/a"),), (root,)):
            pass

    def test_root_replaced_after_sealing_is_refused(self) -> None:
        root = self.capture("root")
        os.rename(self.root / "root", self.root / "moved")
        (self.root / "root" / "a" / "b").mkdir(parents=True)
        with self.assertRaises(ValueError):
            request_path_authority.accredit_exact_paths((str(self.root / "root/a/b"),), (root,))


@unittest.skipUnless(POSIX, "Linux host probes")
class HostProbeTest(unittest.TestCase):
    def test_other_users_sockets_are_labelled_by_count(self) -> None:
        rows = [
            {"port": 323, "pid": None, "name": None},
            {"port": 5353, "pid": 11, "name": "brave"},
            {"port": 5353, "pid": None, "name": None},
            {"port": 9000, "pid": None, "name": None},
            {"port": 9001, "pid": None, "name": None},
            {"port": 9001, "pid": None, "name": None},
        ]
        foreign = {323: [0], 5353: [102], 9001: [0]}
        with patch.object(orphan_guard, "_udp_foreign_sockets_by_port", return_value=foreign):
            orphan_guard._label_other_users_sockets(rows)
        self.assertEqual(rows[0]["name"], "uid:0")
        self.assertEqual(rows[2]["name"], "uid:102")
        # Port 9000: no foreign socket, so it is this user's and stays unnamed.
        self.assertIsNone(rows[3]["name"])
        # Port 9001: two unnamed rows, one foreign socket: neither can be named.
        self.assertEqual([rows[4]["name"], rows[5]["name"]], [None, None])

    def test_uid_label_is_attributed_only_without_a_pid(self) -> None:
        self.assertFalse(_holder_unattributed(None, "uid:0"))
        self.assertTrue(_holder_unattributed(None, None))
        self.assertTrue(_holder_unattributed(None, "zsh"))
        self.assertTrue(_holder_unattributed(5, None))
        self.assertFalse(_holder_unattributed(5, "DayZServer"))

    def test_proc_image_name_uses_the_windows_argv0_under_wine(self) -> None:
        def fake_readlink(path: str) -> str:
            return "/usr/lib/wine/wine64-preloader"

        cmdline = b"Z:\\home\\u\\DayZ\\DayZ_x64.exe\0-connect=127.0.0.1\0"
        with patch.object(orphan_guard.os, "readlink", fake_readlink), patch(
            "builtins.open", unittest.mock.mock_open(read_data=cmdline)
        ):
            self.assertEqual(orphan_guard._proc_image_name(4242), "DayZ_x64.exe")

    def test_this_process_is_listed_with_its_parent(self) -> None:
        entries = orphan_guard._proc_process_entries()
        mine = [entry for entry in entries if entry[0] == os.getpid()]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0][1], os.getppid())

    def test_linux_server_executable_is_derived_from_the_game_path(self) -> None:
        def derived(game_path: str) -> object:
            stub = types.SimpleNamespace(
                game_path=Path(game_path), _LINUX_SERVER_APPS=ProcessLifecycle._LINUX_SERVER_APPS
            )
            return ProcessLifecycle._linux_server_executable(stub)

        self.assertEqual(
            derived("/s/steamapps/common/DayZ"), Path("/s/steamapps/common/DayZServer/DayZServer").resolve()
        )
        self.assertEqual(
            derived("/s/steamapps/common/DayZ Exp"),
            Path("/s/steamapps/common/DayZ Server Exp/DayZServer").resolve(),
        )
        self.assertIsNone(derived("/s/steamapps/common/Other"))


@unittest.skipUnless(POSIX, "the Linux packaged-modules lock check")
class LinuxLockCheckTest(unittest.TestCase):
    def test_check_linux_runs_from_tools_without_the_windows_builder(self) -> None:
        done = subprocess.run(
            [sys.executable, "write_packaged_modules_lock.py", "--check-linux"],
            cwd=TOOLS,
            input=b"",
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn(b"packaged modules linux lock ok", done.stdout)


class LinuxHostArgvShapeTest(unittest.TestCase):
    """The sealed-host argv shape and the extra-key refusal, on any platform."""

    def _launcher(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "linux_launcher_under_test", TOOLS / "dayz_mcp" / "linux_launcher.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def test_host_argv_uses_sealed_source_without_site_or_module(self) -> None:
        launcher = self._launcher()
        bundle = types.SimpleNamespace(
            host_source=b"print('host')\n", root=Path("/bundle"), app_sha256="AB" * 32
        )
        for lifecycle in (False, True):
            argv = launcher._host_argv(bundle, lifecycle=lifecycle)
            self.assertEqual(argv[1:4], ["-I", "-S", "-c"])
            self.assertNotIn("-m", argv)
            self.assertEqual(argv[4], "print('host')\n")
            self.assertEqual(argv[argv.index("--app-sha256") + 1], "AB" * 32)
            self.assertEqual(argv[-1] == "--lifecycle-child", lifecycle)

    def test_child_environment_refuses_an_extra_key(self) -> None:
        launcher = self._launcher()
        secrets_env = {"DAYZ_MCP_LEASE_TOKEN": "token"}
        secrets_env.update({"LD_PRELOAD": "/tmp/x.so"})
        with self.assertRaises(ValueError):
            launcher._child_environment(secrets_env)
        allowed = launcher._child_environment({"DAYZ_MCP_CANCEL_HANDLE": "3"})
        self.assertEqual(allowed["DAYZ_MCP_CANCEL_HANDLE"], "3")


class _FakeStream:
    def __init__(self, descriptor: int) -> None:
        self.descriptor = descriptor

    def fileno(self) -> int:
        return self.descriptor

    def close(self) -> None:
        if self.descriptor >= 0:
            os.close(self.descriptor)
            self.descriptor = -1

    def read1(self, _size: int) -> bytes:
        return b""


class _StuckWorker:
    """A worker that took the request and then never writes nor exits."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        to_worker_read, to_worker_write = os.pipe()
        from_worker_read, from_worker_write = os.pipe()
        # The worker's ends stay open: no EOF ever reaches the relay.
        self.held = [to_worker_read, from_worker_write]
        self.stdin = _FakeStream(to_worker_write)
        self.stdout = _FakeStream(from_worker_read)
        self.stderr = _FakeStream(-1)
        self.killed = False
        self.wait_timeouts: list[object] = []

    def poll(self) -> int | None:
        return -9 if self.killed else None

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if not self.killed:
            raise subprocess.TimeoutExpired("worker", timeout)
        return -9

    def kill(self) -> None:
        self.killed = True

    def release(self) -> None:
        for stream in (self.stdin, self.stdout):
            stream.close()
        while self.held:
            os.close(self.held.pop())


class SuperviseWorkerCancelMidReadTest(unittest.TestCase):
    """Sol #411 [P1]: a cancel that lands while _read_exact waits still ends the relay.

    The worker is stuck (it never answers nor exits) and the cancel arrives after
    the relay is already blocked reading the next frame header. The grace that
    cancel starts must bound that same read; the relay then kills the worker and
    returns, so the operation can finish and release its lease.
    """

    GRACE_S = 0.4

    def setUp(self) -> None:
        if POSIX:
            self.launcher = linux_launcher
        else:
            from dayz_mcp import linux_launcher as launcher

            self.launcher = launcher
        self.workers: list[_StuckWorker] = []
        self.reading = threading.Event()
        self.select_calls = 0

        def popen(*args: object, **kwargs: object) -> _StuckWorker:
            worker = _StuckWorker(*args, **kwargs)
            self.workers.append(worker)
            return worker

        def never_ready(readable, _writable, _errors, timeout):
            # Nothing ever arrives from the worker: wait out the timeout.
            self.select_calls += 1
            self.reading.set()
            time.sleep(min(timeout, 0.02))
            return [], [], []

        for patcher in (
            patch.object(self.launcher, "_CANCEL_GRACE_S", self.GRACE_S),
            patch.object(self.launcher, "_EXIT_WAIT_S", 0.05),
            patch.object(self.launcher.subprocess, "Popen", popen),
            patch.object(self.launcher.select, "select", never_ready),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        for worker in self.workers:
            worker.release()

    def _bundle(self) -> object:
        return self.launcher.VerifiedLinuxBundle(
            sealed_policies=(), manifest_sha256="0" * 64, app_sha256="0" * 64, root=Path("/bundle")
        )

    @slow_test
    def test_a_cancel_during_the_header_read_is_bounded_by_its_grace(self) -> None:
        cancel = threading.Event()
        result: dict[str, object] = {}

        def run() -> None:
            started = time.monotonic()
            result["code"] = self.launcher._supervise_worker(
                self._bundle(),
                canonical_request=b"request",
                secrets_env={},
                cancel_signal=cancel,
                output_sink=None,
            )
            result["elapsed"] = time.monotonic() - started

        relay = threading.Thread(target=run, daemon=True)
        relay.start()
        # Mid-read: the relay is already waiting on the worker when the cancel lands.
        self.assertTrue(self.reading.wait(5.0))
        calls_before_cancel = self.select_calls
        cancelled_at = time.monotonic()
        cancel.set()
        relay.join(timeout=self.GRACE_S + 10.0)
        self.assertFalse(relay.is_alive(), "the relay kept waiting after its cancel grace")
        self.assertGreater(calls_before_cancel, 0)
        # Ended by the grace, not before it: the worker had that long to stop.
        self.assertGreaterEqual(time.monotonic() - cancelled_at, self.GRACE_S)
        self.assertEqual(result["code"], 1)
        [worker] = self.workers
        self.assertTrue(worker.killed)

    @slow_test
    def test_launch_registered_linux_returns_after_a_cancel_mid_read(self) -> None:
        import asyncio

        async def scenario() -> int:
            cancel_event = asyncio.Event()

            async def cancel_once_reading() -> None:
                while not self.reading.is_set():
                    await asyncio.sleep(0.01)
                cancel_event.set()

            canceller = asyncio.ensure_future(cancel_once_reading())
            opened = self.launcher.LinuxOpenedLauncher("dayz-test-v1", Path("/bundle"))
            try:
                return await asyncio.wait_for(
                    self.launcher.launch_registered_linux(
                        opened,
                        verified_bundle=self._bundle(),
                        identity_json="{}",
                        lease_token="lease-token-for-test",
                        daemon_policy_json="{}",
                        canonical_request=b"request",
                        cancel_event=cancel_event,
                    ),
                    timeout=self.GRACE_S + 10.0,
                )
            finally:
                canceller.cancel()

        # An external bound wait_for cannot provide: wait_for cancels the
        # launch task, but launch_registered_linux catches CancelledError and
        # keeps waiting on the executor under asyncio.shield, and the stuck
        # worker never exits unless that code kills it. Run asyncio.run on a
        # daemon thread and join it with a deadline; if it is still alive,
        # unblock the worker and fail instead of hanging the suite forever.
        outcome: dict[str, object] = {}

        def run() -> None:
            try:
                with patch.object(self.launcher.LinuxOpenedLauncher, "revalidate"):
                    outcome["code"] = asyncio.run(scenario())
            except BaseException as error:  # re-raised on the test thread below
                outcome["error"] = error

        runner = threading.Thread(target=run, daemon=True)
        runner.start()
        runner.join(timeout=self.GRACE_S + 10.0)
        if runner.is_alive():
            for worker in list(self.workers):
                worker.kill()
                worker.release()
            runner.join(timeout=5.0)
            self.fail(
                "launch_registered_linux did not return after a cancel mid-read"
                f" within {self.GRACE_S + 10.0:.1f}s"
                f" (runner still alive: {runner.is_alive()})"
            )
        if "error" in outcome:
            raise outcome["error"]  # type: ignore[misc]
        self.assertEqual(outcome.get("code"), 1)
        [worker] = self.workers
        self.assertTrue(worker.killed)

    def test_read_exact_reads_the_deadline_again_on_every_wait(self) -> None:
        limits: list[float | None] = [None, None, time.monotonic() - 1.0]

        def deadline() -> float | None:
            return limits.pop(0) if len(limits) > 1 else limits[0]

        read, write = os.pipe()
        try:
            with self.assertRaisesRegex(self.launcher.LinuxLauncherError, "relay_timeout"):
                self.launcher._read_exact(read, 4, deadline=deadline, stop=lambda: False)
        finally:
            os.close(read)
            os.close(write)


class _ScriptedWorker:
    """A worker whose frames are already written and that accepts any reply."""

    def __init__(self, output: bytes) -> None:
        self.to_worker_read, self.to_worker_write = os.pipe()
        self.from_worker_read, self.from_worker_write = os.pipe()
        os.write(self.from_worker_write, output)
        self.stdin = _FakeStream(self.to_worker_write)
        self.stdout = _FakeStream(self.from_worker_read)
        self.stderr = _FakeStream(-1)

    def poll(self) -> int | None:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass

    def release(self) -> None:
        for stream in (self.stdin, self.stdout):
            stream.close()
        for descriptor in (self.to_worker_read, self.from_worker_write):
            try:
                os.close(descriptor)
            except OSError:
                pass


class SuperviseWorkerCancelWithMessageTest(unittest.TestCase):
    """A cancel that arrives with the message does not start its lifecycle child."""

    RUN = "11111111-1111-4111-8111-111111111111"

    def setUp(self) -> None:
        if POSIX:
            self.launcher = linux_launcher
        else:
            from dayz_mcp import linux_launcher as launcher

            self.launcher = launcher

    def test_a_cancel_that_arrives_with_the_start_command_does_not_start(self) -> None:
        from dayz_mcp.native_broker_protocol import BrokerKind, encode_request

        request = b"request"
        start = encode_request(
            BrokerKind.LIFECYCLE_CLI,
            {
                "command": "start",
                "launch_operation_id": None,
                "run_id": self.RUN,
            },
            stdin=b'{"action":"start"}',
        )
        terminal = b'{"ok":true,"cancelled":true}'
        frames = (
            struct.pack("<I", len(start)) + start
            + struct.pack("<I", 4 + len(terminal)) + self.launcher._TERMINAL_MAGIC + terminal
        )
        worker = _ScriptedWorker(frames)
        self.addCleanup(worker.release)
        cancel = threading.Event()
        started: list[str] = []
        real_read_exact = self.launcher._read_exact
        reads: list[int] = []

        def read_exact(
            descriptor: int,
            size: int,
            *,
            deadline: Callable[[], float | None],
            stop: Callable[[], bool],
        ) -> bytes:
            data = real_read_exact(descriptor, size, deadline=deadline, stop=stop)
            reads.append(size)
            if len(reads) == 2:
                cancel.set()
            return data

        def run_lifecycle(*args: object) -> bytes:
            started.append("start")
            return b'{"ok":true}'

        bundle = self.launcher.VerifiedLinuxBundle(
            sealed_policies=(),
            manifest_sha256="0" * 64,
            app_sha256="0" * 64,
            root=Path("/bundle"),
        )
        with (
            patch.object(self.launcher.subprocess, "Popen", return_value=worker),
            patch.object(self.launcher, "_read_exact", side_effect=read_exact),
            patch.object(self.launcher, "_run_lifecycle_child", side_effect=run_lifecycle),
            patch.object(
                self.launcher.select,
                "select",
                side_effect=lambda readable, *args: (list(readable), [], []),
            ),
        ):
            code = self.launcher._supervise_worker(
                bundle,
                canonical_request=request,
                secrets_env={},
                cancel_signal=cancel,
                output_sink=None,
            )
        self.assertEqual(code, 0)
        self.assertEqual(started, [])
        reply = bytearray()
        while True:
            chunk = os.read(worker.to_worker_read, 65536)
            if not chunk:
                break
            reply.extend(chunk)
        self.assertTrue(reply.startswith(request), bytes(reply))
        body = bytes(reply[len(request) :])
        size = struct.unpack("<I", body[:4])[0]
        self.assertEqual(body[4 : 4 + size], self.launcher._BROKER_FAILURE)


@slow_test
@unittest.skipUnless(POSIX, "the Linux Python launcher peer")
class LinuxLauncherPeerTest(unittest.TestCase):
    """The daemon's real handler and accreditor against real lifecycle children."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory(dir="/tmp")
        cls.root = Path(os.path.realpath(cls.temporary.name))
        cls.state = cls.root / "state"
        cls.state.mkdir(mode=0o700)
        cls.temp = cls.root / "temp"
        cls.temp.mkdir()
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.environ = patch.dict(os.environ, {"LOCALAPPDATA": str(cls.state)})
        cls.environ.start()
        linux_launcher.install(_write_policy(cls.root / "project"))
        cls.bundle = linux_launcher.load_verified_bundle(linux_launcher.open_launcher())
        cls.keyfile = cls.state / "dayz_mcp.key"
        host_config._write_private(cls.keyfile, b"peer-test-key")
        cls.key = "peer-test-key"
        cls.daemon = peer_daemon_helpers.start_daemon(
            cls.root / "daemon",
            python=sys.executable,
            keyfile=str(cls.keyfile),
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(cls.home),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "TEMP": str(cls.temp),
                "TMP": str(cls.temp),
                "TMPDIR": str(cls.temp),
                "LOCALAPPDATA": str(cls.state),
            },
            tools=TOOLS,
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
        return linux_launcher._host_argv(self.bundle, lifecycle=True)

    def _child_env(self) -> dict[str, str]:
        env = {
            key: os.environ[key]
            for key in ("HOME", "PATH", "LANG", "LC_ALL", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")
            if os.environ.get(key)
        }
        env.update(
            {
                "DAYZ_MCP_CLIENT_ID_JSON": json.dumps(self.identity.to_payload()),
                "DAYZ_MCP_LEASE_TOKEN": "lease-token-for-test",
                "DAYZ_MCP_NORMAL_POLICY_JSON": self.daemon.policy_json,
            }
        )
        return env

    def _start(
        self,
        phase: str,
        spawn: dict[str, object] | None = None,
        *,
        argv: list[str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        envelope = peer_daemon_helpers.start_envelope(
            phase, spawn or peer_daemon_helpers.spawn_request(self.root)
        )
        frame = peer_daemon_helpers.start_frame(
            peer_daemon_helpers.PEER_RUN, peer_daemon_helpers.PEER_OPERATION, envelope
        )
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
        self.assertEqual(done.returncode, 1, (done.stdout[-2000:], done.stderr[-2000:]))
        self.assertEqual(self._answer(done), {"error": "sealed_launcher_required"})

    # ------------------------------------------------------------ admitted

    def test_a_real_lifecycle_child_reserves_and_commits(self) -> None:
        reserved = self._start("reserve")
        self.assertEqual(reserved.returncode, 0, (reserved.stdout[-2000:], reserved.stderr[-2000:]))
        answer = self._answer(reserved)
        self.assertEqual(
            (answer.get("ok"), answer.get("run_id"), answer.get("state"), answer.get("starting_phase")),
            (True, peer_daemon_helpers.PEER_RUN, "STARTING", "reserved"),
        )
        committed = self._start("commit")
        self.assertEqual(committed.returncode, 0, (committed.stdout[-2000:], committed.stderr[-2000:]))
        answer = self._answer(committed)
        self.assertEqual(
            (answer.get("ok"), answer.get("run_id"), answer.get("state")),
            (True, peer_daemon_helpers.PEER_RUN, "RUNNING"),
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
        spawner.write_text(peer_daemon_helpers.SPAWNER_PROGRAM, encoding="utf-8")
        spec = self.root / "spawn.json"
        spec.write_text(
            json.dumps({"argv": self._argv(), "env": self._child_env()}), encoding="utf-8"
        )
        done = peer_daemon_helpers.retry_transport_miss(
            lambda: subprocess.run(
                [sys.executable, str(spawner), str(spec)],
                input=peer_daemon_helpers.start_frame(
                    peer_daemon_helpers.PEER_RUN,
                    peer_daemon_helpers.PEER_OPERATION,
                    peer_daemon_helpers.start_envelope(
                        "commit", peer_daemon_helpers.spawn_request(self.root)
                    ),
                ),
                capture_output=True,
                timeout=120,
            )
        )
        self._assert_refused(done)

    def test_a_plain_http_client_with_the_key_is_refused(self) -> None:
        import http.client

        connection = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=120)
        try:
            body = peer_daemon_helpers.canonical_request(
                {
                    "identity": self.identity.to_payload(),
                    "lease_token": "lease-token-for-test",
                    "request": peer_daemon_helpers.start_envelope(
                        "reserve", peer_daemon_helpers.spawn_request(self.root)
                    ),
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
        done = self._start(
            "reserve", peer_daemon_helpers.spawn_request(self.root, exe=retail)
        )
        self._assert_refused(done)

    def test_a_symlinked_interpreter_alias_in_another_folder_is_refused(self) -> None:
        argv = self._argv()
        alias = self.root / "alias"
        (alias / "bin").mkdir(parents=True, exist_ok=True)
        link = alias / "bin" / "python"
        if not link.is_symlink():
            # The base interpreter: a link to a copied venv interpreter cannot
            # start (CPython resolves it inside the venv, where there is no stdlib).
            link.symlink_to(peer_daemon_helpers.base_python())
        home = Path(peer_daemon_helpers.base_python()).parent
        (alias / "pyvenv.cfg").write_text(f"home = {home}\n", encoding="utf-8")
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site = alias / "lib" / version / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        (site / "psutil.py").write_text(
            peer_daemon_helpers.ROGUE_PSUTIL_PROGRAM, encoding="utf-8"
        )
        done = peer_daemon_helpers.rogue_child(
            alias,
            str(link),
            argv,
            port=self.daemon.port,
            key=self.key,
            body={
                "identity": self.identity.to_payload(),
                "lease_token": "lease-token-for-test",
                "request": peer_daemon_helpers.start_envelope(
                    "reserve", peer_daemon_helpers.spawn_request(self.root)
                ),
            },
        )
        self._assert_refused(done)
        # Not normalized, and collapses in writing to the expected interpreter.
        collapse = f"{alias}{'/..' * len(alias.parts)}{argv[0]}"
        self.assertEqual(os.path.normpath(collapse), argv[0])
        self._assert_refused(self._start("reserve", argv=[collapse, *argv[1:]]))

    def test_an_orphaned_lifecycle_child_is_refused(self) -> None:
        answer = peer_daemon_helpers.orphan_answer(
            self.root,
            python=peer_daemon_helpers.base_python(),
            argv=self._argv(),
            env=self._child_env(),
            frame=peer_daemon_helpers.start_frame(
                peer_daemon_helpers.PEER_RUN,
                peer_daemon_helpers.PEER_OPERATION,
                peer_daemon_helpers.start_envelope(
                    "reserve", peer_daemon_helpers.spawn_request(self.root)
                ),
            ),
        )
        self.assertEqual(answer, {"error": "sealed_launcher_required"})

    def test_only_the_compiled_caller_publishes_a_sealed_peer(self) -> None:
        from dayz_mcp import box_reserve

        python_caller = box_reserve.SealedCaller(1, 1.0, "ab" * 32, sealed=False)
        compiled_caller = box_reserve.SealedCaller(1, 1.0, "ab" * 32)
        for verdict, expected in (
            (python_caller, False),
            (compiled_caller, True),
            (True, True),
            (False, False),
            (None, False),
        ):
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


if __name__ == "__main__":
    unittest.main()
