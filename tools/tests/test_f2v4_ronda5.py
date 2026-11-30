"""Round 5 gates. None of these inject the peer accreditor or the supervisor."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

_TOOLS_DIR = str(Path(__file__).resolve().parents[1])


class RealClosureManifestTests(unittest.TestCase):
    @unittest.skipUnless(
        os.name == "nt",
        "build_native_launcher._manifest requires Windows kernel32 file identity APIs",
    )
    def test_real_entries_manifest_matches_members_and_a_changed_sha_does_not(self) -> None:
        if _TOOLS_DIR not in sys.path:
            sys.path.insert(0, _TOOLS_DIR)
        import build_native_launcher
        from dayz_mcp import box_reserve

        root = Path(tempfile.mkdtemp(prefix="f2v4-r5-manifest-"))
        self.addCleanup(shutil.rmtree, root, True)
        bundle = root / "bundle"
        bundle.mkdir()
        written: dict[str, Path] = {}
        for relative in ("runtime\\python.exe", "app.pyz"):
            target = bundle / Path(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"member:" + relative.encode("utf-8"))
            written[relative] = target
        (bundle / "request-policy.json").write_bytes(
            b'{"format_version":1,"projects":[]}\n'
        )
        (bundle / "worker-runtime.json").write_bytes(
            b'{"format_version":1,"projects":[]}\n'
        )
        external = root / "external" / "AddonBuilder.exe"
        external.parent.mkdir(parents=True, exist_ok=True)
        external.write_bytes(b"external:addonbuilder")

        with mock.patch.object(
            build_native_launcher, "external_files", return_value=(external,)
        ):
            document = build_native_launcher._manifest(bundle)

        self.assertIsInstance(document.get("entries"), list)
        manifest = bundle / "closure-manifest.json"
        manifest.write_bytes(build_native_launcher.canonical_json_bytes(document))

        for relative, image in written.items():
            self.assertTrue(
                box_reserve._bundle_member_matches(str(bundle), relative, str(image))
            )
        self.assertFalse(
            box_reserve._bundle_member_matches(
                str(bundle), str(external), str(external)
            )
        )
        altered = json.loads(manifest.read_text(encoding="utf-8"))
        for row in altered["entries"]:
            if isinstance(row, dict) and str(row.get("path", "")).lower().endswith("app.pyz"):
                row["sha256"] = "0" * 64
        manifest.write_bytes(build_native_launcher.canonical_json_bytes(altered))
        self.assertFalse(
            box_reserve._bundle_member_matches(
                str(bundle), "app.pyz", str(written["app.pyz"])
            )
        )
        peer = box_reserve._windows_sealed_peer
        self.assertIn("_bundle_member_matches", peer.__code__.co_names)


class LaunchThreadBuildPathTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name == "nt", "Windows launch thread")
    async def test_real_launch_thread_does_not_report_build_lock_byte1_busy(self) -> None:
        from dayz_mcp import native_launcher_backend as backend
        from dayz_mcp.server_cli import release_supervisor_byte

        root = Path(tempfile.mkdtemp(prefix="f2v4-r5-thread-"))
        self.addCleanup(shutil.rmtree, root, True)
        target = str(root / "mods" / "@Mod" / "Addons")
        temp = str(root / "temp" / "Mod")
        canonical = json.dumps(
            {"build": True, "shared_lock_root": str(root)}
        ).encode("utf-8")
        token = backend.publish_supervisor_build_paths(target, temp)
        original_create = backend._create_registered_launcher
        original_supervise = backend._supervise_created_launcher
        original_pipes = backend._create_runtime_pipes

        def fake_create(*_args: object, **_kwargs: object) -> object:
            return object()

        def forward_supervise(*_args: object, **kwargs: object) -> int:
            # The worker must pass the paths captured before the thread.
            # This does not invent them and does not replace that capture.
            request = kwargs["canonical_request"]
            if "build_paths" in kwargs and kwargs["build_paths"] is not None:
                held = backend._supervisor_build_byte(
                    request, build_paths=kwargs["build_paths"]
                )
            else:
                held = backend._supervisor_build_byte(request)
            if held is None:
                raise backend.NativeLauncherBackendError("build_lock_byte1_busy")
            release_supervisor_byte(held)
            return 0

        def fake_pipes() -> object:
            return backend.NativeRuntimePipes(11, 21, 22, 12, 23, 13, 14, 24, 15, 25)

        class CloseOnly:
            def CloseHandle(self, _handle: object) -> bool:
                return True

        original_kernel = backend._kernel32
        backend._kernel32 = CloseOnly()
        backend._create_registered_launcher = fake_create
        backend._supervise_created_launcher = forward_supervise
        backend._create_runtime_pipes = fake_pipes
        try:
            result = await backend.launch_registered_native(
                object(),
                verified_bundle=types.SimpleNamespace(
                    debug_image_authority=types.SimpleNamespace(
                        approve_debug_image=lambda *_a, **_k: True,
                        approve_announced_process=lambda *_a, **_k: True,
                        approve_addon_helper_process=lambda *_a, **_k: True,
                    )
                ),
                identity_json="identity",
                lease_token="lease",
                daemon_policy_json="{}",
                canonical_request=canonical,
                cancel_event=asyncio.Event(),
            )
        finally:
            backend.reset_supervisor_build_paths(token)
            backend._kernel32 = original_kernel
            backend._create_registered_launcher = original_create
            backend._supervise_created_launcher = original_supervise
            backend._create_runtime_pipes = original_pipes
        self.assertEqual(result, 0)
        self.assertNotEqual(threading.current_thread().name, "dayz-native-launcher")


class PosixBuildLockWithoutMsvcrtTests(unittest.TestCase):
    def test_shared_build_lock_uses_posix_when_msvcrt_is_absent(self) -> None:
        from dayz_mcp import server_cli

        fake = types.ModuleType("fcntl")
        fake.F_SETLK = 1
        fake.F_WRLCK = 1
        fake.F_UNLCK = 2

        def _fcntl(_fd: int, _cmd: int, _payload: bytes) -> int:
            return 0

        fake.fcntl = _fcntl
        root = Path(tempfile.mkdtemp(prefix="f2v4-r5-posix-"))
        self.addCleanup(shutil.rmtree, root, True)
        with mock.patch.dict(sys.modules, {"msvcrt": None, "fcntl": fake}):
            with server_cli.shared_build_lock(
                "target", "temp", root=root, wait_s=0
            ):
                lock = root / "build-locks"
                self.assertTrue(any(lock.glob("*.lock")))


if __name__ == "__main__":
    unittest.main()
