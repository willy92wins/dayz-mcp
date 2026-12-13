"""fb-20261207-185020-d3ce: sellar el AddonBuilder real, no el shim.

On this host ``Bin\\AddonBuilder\\AddonBuilder.exe`` is a shim that starts an
unapproved ``python.exe`` child, so the sealed debug gate kills the run. The
seal may choose another Tools-relative AddonBuilder directory through
``DAYZ_ADDON_BUILDER_DIR``; the choice is recorded in closure-manifest.json
and runtime approval follows the sealed bundle, never the environment again.

These tests use fake Tools trees under a temp directory only. On origin/main
they fail: the env var, the manifest key and the sealed-direction approval do
not exist there.
"""

from __future__ import annotations

import ntpath
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import build_native_launcher as builder
from dayz_mcp import dayz_tools_paths, native_bundle
from dayz_mcp.bridge_errors import _opaque_dayz_test_failure
from dayz_mcp.dayz_tools_paths import (
    ADDON_BUILDER_DIR_ENV,
    DEFAULT_ADDON_BUILDER_DIR,
    DayZLayout,
    TOOLS_ENV,
    external_file_paths,
    parse_addon_builder_dir,
    resolve_addon_builder_dir,
    selected_layout,
    tools_relative_files,
)
from dayz_mcp.native_broker_protocol import BrokerKind
from dayz_mcp.native_child_announcement import ChildAnnouncement, ChildAnnouncementDecoder
from dayz_mcp.request_path_authority import PathIdentity

REAL_DIR = ("Bin", "AddonBuilder", "real")
SHIM_EXE_BYTES = b"shim-exe"
REAL_EXE_BYTES = b"real-exe"


def _null_registry(_hive: str, _subkey: str, _value: str) -> None:
    return None


def _make_tools_tree(root: Path) -> Path:
    """A fake Steam layout holding both the shim and the real toolchain."""
    steam = root
    tools = steam / "steamapps" / "common" / "DayZ Tools"
    dayz = steam / "steamapps" / "common" / "DayZ"
    for parts in tools_relative_files(DEFAULT_ADDON_BUILDER_DIR):
        path = tools.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(SHIM_EXE_BYTES if path.name == "AddonBuilder.exe" else b"shim-tree")
    for parts in tools_relative_files(REAL_DIR):
        path = tools.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(REAL_EXE_BYTES if path.name == "AddonBuilder.exe" else b"real-tree")
    (steam / "steamclient.dll").write_bytes(b"steam")
    dayz.mkdir(parents=True, exist_ok=True)
    (dayz / dayz_tools_paths.DIAG_NAME).write_bytes(b"diag")
    return tools


def _seal_env(tools: Path, addon_dir: str | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in {TOOLS_ENV, ADDON_BUILDER_DIR_ENV}}
    env[TOOLS_ENV] = str(tools)
    if addon_dir is not None:
        env[ADDON_BUILDER_DIR_ENV] = addon_dir
    return env


class SealClosureTest(unittest.TestCase):
    """(a) and (e): what the seal puts in the closure, default unchanged."""

    def test_seal_with_real_dir_seals_real_tree_only(self) -> None:
        with TemporaryDirectory() as directory:
            tools = _make_tools_tree(Path(directory))
            shim_exe = tools.joinpath(*DEFAULT_ADDON_BUILDER_DIR, "AddonBuilder.exe")
            real_exe = tools.joinpath(*REAL_DIR, "AddonBuilder.exe")
            with patch.dict(os.environ, _seal_env(tools, r"Bin\AddonBuilder\real"), clear=True), patch.object(
                dayz_tools_paths, "read_registry_string", side_effect=_null_registry
            ):
                sealed = builder.external_files()
            sealed_strings = [str(path) for path in sealed]
            self.assertIn(str(real_exe), sealed_strings)
            self.assertNotIn(str(shim_exe), sealed_strings)
            self.assertEqual(len(sealed), 23)
            # The whole AddonBuilder tree follows the chosen directory, the
            # rest of the closure (Binarize/CfgConvert/PboUtils/DayZDiag)
            # does not move.
            layout = DayZLayout(
                tools=tools,
                steam=Path(directory),
                dayz=Path(directory) / "steamapps" / "common" / "DayZ",
            )
            self.assertEqual(sealed, external_file_paths(layout, REAL_DIR))
            for path in sealed:
                text = str(path)
                if "AddonBuilder" in text:
                    self.assertIn(str(Path(*REAL_DIR)), text)
            self.assertEqual(real_exe.read_bytes(), REAL_EXE_BYTES)
            self.assertEqual(shim_exe.read_bytes(), SHIM_EXE_BYTES)

    def test_manifest_records_the_sealed_directory(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            tools = _make_tools_tree(root / "steam")
            staging = root / "staging"
            staging.mkdir()
            (staging / "request-policy.json").write_bytes(b"{}\n")
            (staging / "worker-runtime.json").write_bytes(b"{}\n")
            builder.write_addonbuilder_include(staging)
            with patch.dict(os.environ, _seal_env(tools, r"Bin\AddonBuilder\real"), clear=True), patch.object(
                dayz_tools_paths, "read_registry_string", side_effect=_null_registry
            ):
                externals = builder.external_files()
                with patch.object(builder, "external_files", return_value=externals):
                    manifest = builder._manifest(staging)
            self.assertEqual(manifest["addon_builder_dir"], "Bin/AddonBuilder/real")
            external_paths = [item["path"] for item in manifest["entries"] if item["kind"] == "external"]
            self.assertEqual(external_paths, sorted((str(p) for p in externals), key=str.casefold))
            self.assertNotIn(
                str(tools.joinpath(*DEFAULT_ADDON_BUILDER_DIR, "AddonBuilder.exe")),
                external_paths,
            )

    def test_default_seal_is_the_historical_closure(self) -> None:
        # (e) No variable: same relative set, same order, same default paths.
        self.assertEqual(tools_relative_files(), dayz_tools_paths.TOOLS_RELATIVE_FILES)
        self.assertEqual(parse_addon_builder_dir(None), DEFAULT_ADDON_BUILDER_DIR)
        self.assertEqual(parse_addon_builder_dir(""), DEFAULT_ADDON_BUILDER_DIR)
        self.assertEqual(parse_addon_builder_dir("   "), DEFAULT_ADDON_BUILDER_DIR)
        layout = selected_layout(environ={})
        files = external_file_paths(layout)
        self.assertEqual(len(files), 23)
        self.assertEqual(
            str(files[0]),
            r"C:\Program Files (x86)\Steam\steamapps\common\DayZ Tools\Bin\AddonBuilder\AddonBuilder.exe",
        )
        self.assertTrue(
            all(
                str(path).startswith(
                    r"C:\Program Files (x86)\Steam\steamapps\common\DayZ Tools\Bin\AddonBuilder"
                )
                for path in files[:12]
            )
        )
        with TemporaryDirectory() as directory:
            staging = Path(directory)
            (staging / "request-policy.json").write_bytes(b"{}\n")
            (staging / "worker-runtime.json").write_bytes(b"{}\n")
            builder.write_addonbuilder_include(staging)
            env = {key: value for key, value in os.environ.items() if key != ADDON_BUILDER_DIR_ENV}
            with patch.dict(os.environ, env, clear=True), patch.object(
                builder, "external_files", return_value=()
            ):
                manifest = builder._manifest(staging)
            self.assertEqual(manifest["addon_builder_dir"], "Bin/AddonBuilder")
            self.assertTrue(
                manifest["entries"]
                and all(item["kind"] == "bundle" for item in manifest["entries"])
            )


class SealedRuntimeTest(unittest.TestCase):
    """(b) and (c): runtime approval follows the sealed bundle, not the env."""

    F_TOOLS = Path(r"F:\SteamLibrary\steamapps\common\DayZ Tools")

    def _layout(self) -> DayZLayout:
        tools = self.F_TOOLS
        return DayZLayout(
            tools=tools,
            steam=tools.parents[2],
            dayz=tools.parent / "DayZ",
        )

    def _manifest(self, addon_dir: tuple[str, ...]) -> dict[str, object]:
        externals = native_bundle._external_paths(addon_dir)
        entries = [
            {
                "identity": {"file_id": "00" * 16, "volume_serial_number": 7},
                "kind": "external",
                "path": path,
                "sha256": "AB" * 32,
                "size": 1,
            }
            for path in sorted(externals, key=str.casefold)
        ]
        manifest: dict[str, object] = {
            "bundle_id": "dayz-test-v1",
            "entries": entries,
            "format_version": 1,
            **{key: "AB" * 32 for key in native_bundle._HASHED_MODULES},
            "request_policy_sha256": "AB" * 32,
            "worker_runtime_sha256": "AB" * 32,
        }
        if addon_dir != DEFAULT_ADDON_BUILDER_DIR:
            manifest["addon_builder_dir"] = "/".join(addon_dir)
        return manifest

    def _patched_layout(self):
        return patch.object(
            native_bundle, "resolved_layout", return_value=self._layout()
        )

    def test_sealed_real_dir_is_accepted_and_shim_is_rejected(self) -> None:
        tools = self.F_TOOLS
        real_path = str(tools.joinpath(*REAL_DIR, "AddonBuilder.exe"))
        shim_path = str(tools.joinpath(*DEFAULT_ADDON_BUILDER_DIR, "AddonBuilder.exe"))
        with self._patched_layout():
            manifest = self._manifest(REAL_DIR)
            native_bundle._parse_manifest(manifest)
            sealed = native_bundle._sealed_addon_builder_dir(manifest)
            self.assertEqual(sealed, REAL_DIR)
            self.assertEqual(
                ntpath.normcase(native_bundle._addon_builder_path(sealed)),
                ntpath.normcase(real_path),
            )
            externals = native_bundle._external_paths(sealed)
            self.assertIn(ntpath.normcase(real_path), externals)
            self.assertNotIn(ntpath.normcase(shim_path), externals)
            # A manifest whose entries name the shim while recording real\ is
            # not the sealed bundle and must not verify.
            with self.assertRaises(ValueError):
                native_bundle._parse_manifest(self._manifest(DEFAULT_ADDON_BUILDER_DIR) | {"addon_builder_dir": "Bin/AddonBuilder/real"})

        identity = PathIdentity(3, "0A" * 16)
        descriptor = native_bundle.DebugProcessDescriptor(
            kind=BrokerKind.ADDON_BUILDER,
            announced_path=real_path,
            final_path=real_path,
            image_sha256="CD" * 32,
            identity=identity,
        )
        authority = native_bundle.DebugImageAuthority(
            process_identities=frozenset({identity}),
            module_identities=frozenset(),
            system_directory=r"C:\Windows\System32",
            process_descriptors=(descriptor,),
        )
        real_announcement = ChildAnnouncement(
            sequence=1,
            kind=BrokerKind.ADDON_BUILDER,
            announced_path=real_path,
            image_sha256="CD" * 32,
            identity=identity,
        )
        with patch.object(native_bundle, "_file_identity", return_value=identity), patch.object(
            native_bundle, "_final_handle_path", return_value=real_path
        ):
            self.assertTrue(authority.approve_announced_process(11, real_announcement))
            self.assertFalse(
                authority.approve_announced_process(
                    11, replace(real_announcement, announced_path=shim_path)
                )
            )
        # The announcement decoder, fed from the bundle by the backend, does
        # the same: real is the expected path, the shim is refused.
        from dayz_mcp import native_launcher_backend as backend

        self.assertEqual(
            backend._captured_addon_builder_path(authority), real_path
        )
        decoder = ChildAnnouncementDecoder(addon_builder_path=real_path)
        frame_path = real_path.encode("utf-8")
        frame = native_child_frame(frame_path, identity)
        self.assertEqual(decoder.feed(frame)[0].announced_path, real_path)
        with self.assertRaisesRegex(ValueError, "invalid_native_child_announcement"):
            ChildAnnouncementDecoder(addon_builder_path=real_path).feed(
                native_child_frame(shim_path.encode("utf-8"), identity)
            )

    def test_changing_the_variable_after_sealing_changes_nothing(self) -> None:
        with self._patched_layout():
            manifest = self._manifest(REAL_DIR)
            for value in (None, r"Bin\AddonBuilder", r"Bin\AddonBuilder\other"):
                env = dict(os.environ)
                if value is None:
                    env.pop(ADDON_BUILDER_DIR_ENV, None)
                else:
                    env[ADDON_BUILDER_DIR_ENV] = value
                with patch.dict(os.environ, env, clear=True):
                    # The sealed manifest still verifies and still names real\.
                    native_bundle._parse_manifest(manifest)
                    self.assertEqual(
                        native_bundle._sealed_addon_builder_dir(manifest), REAL_DIR
                    )


def native_child_frame(path: bytes, identity: PathIdentity) -> bytes:
    from dayz_mcp import native_child_announcement

    return native_child_announcement._HEADER.pack(
        native_child_announcement._MAGIC,
        native_child_announcement._VERSION,
        int(BrokerKind.ADDON_BUILDER),
        0,
        1,
        len(path),
        bytes.fromhex("CD" * 32),
        identity.volume_serial_number,
        bytes.fromhex(identity.file_id),
    ) + path


class SealRejectionTest(unittest.TestCase):
    """(d) Fail-closed at seal time."""

    def test_absolute_and_escaping_directories_are_rejected(self) -> None:
        for raw in (
            r"C:\Steam\DayZ Tools\Bin\AddonBuilder\real",
            r"\\server\share\real",
            "/absolute/real",
            r"..\outside",
            r"Bin\..\..\outside",
            r"Bin\AddonBuilder\..\..\outside",
            "C:relative",
            r"Bin\.\AddonBuilder",
            "Bin//AddonBuilder",
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(
                ValueError, "addon_builder_dir_invalid"
            ):
                parse_addon_builder_dir(raw)

    def test_missing_exe_and_reparse_points_are_rejected_at_seal(self) -> None:
        with TemporaryDirectory() as directory:
            tools = Path(directory) / "DayZ Tools"
            real = tools.joinpath(*REAL_DIR)
            real.mkdir(parents=True)
            environ = {ADDON_BUILDER_DIR_ENV: r"Bin\AddonBuilder\real"}
            with self.assertRaisesRegex(ValueError, "addon_builder_dir_invalid"):
                resolve_addon_builder_dir(environ, tools_root=tools)
            (real / "AddonBuilder.exe").write_bytes(REAL_EXE_BYTES)
            self.assertEqual(
                resolve_addon_builder_dir(environ, tools_root=tools), REAL_DIR
            )
            with self.assertRaisesRegex(ValueError, "addon_builder_dir_invalid"):
                resolve_addon_builder_dir(
                    environ,
                    tools_root=tools,
                    is_reparse=lambda path: path.name == "real",
                )
            with self.assertRaisesRegex(ValueError, "addon_builder_dir_invalid"):
                resolve_addon_builder_dir(
                    environ,
                    tools_root=tools,
                    is_reparse=lambda path: path.name == "AddonBuilder",
                )

    def test_builder_rejects_an_absolute_variable(self) -> None:
        with TemporaryDirectory() as directory:
            tools = _make_tools_tree(Path(directory))
            env = _seal_env(tools, r"C:\absolute\real")
            with patch.dict(os.environ, env, clear=True), patch.object(
                dayz_tools_paths, "read_registry_string", side_effect=_null_registry
            ), self.assertRaisesRegex(ValueError, "addon_builder_dir_invalid"):
                builder.external_files()


def _make_shim_only_tree(root: Path) -> Path:
    """Installation A: the historical shim, steam and diag, but no real\\."""
    steam = root
    tools = steam / "steamapps" / "common" / "DayZ Tools"
    dayz = steam / "steamapps" / "common" / "DayZ"
    shim = tools.joinpath(*DEFAULT_ADDON_BUILDER_DIR, "AddonBuilder.exe")
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.write_bytes(SHIM_EXE_BYTES)
    (steam / "steamclient.dll").write_bytes(b"steam")
    dayz.mkdir(parents=True, exist_ok=True)
    (dayz / dayz_tools_paths.DIAG_NAME).write_bytes(b"diag")
    return tools


def _registry_for(tools: Path):
    def registry(hive: str, subkey: str, value: str) -> str | None:
        if (hive, subkey, value) == (
            "HKEY_CURRENT_USER",
            r"Software\Bohemia Interactive\DayZ Tools",
            "path",
        ):
            return str(tools)
        return None

    return registry


class TwoToolsRootsTest(unittest.TestCase):
    """(r2-1) Runtime resolves the Tools root with the sealed marker."""

    def test_runtime_follows_the_sealed_root_not_the_env_shim_root(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            tools_a = _make_shim_only_tree(base / "a")
            tools_b = _make_tools_tree(base / "b")
            registry = _registry_for(tools_b)
            env = _seal_env(tools_a, r"Bin\AddonBuilder\real")
            with patch.dict(os.environ, env, clear=True), patch.object(
                dayz_tools_paths, "read_registry_string", side_effect=registry
            ):
                sealed_files = builder.external_files()
                # The seal chose B (A has no real\): every path is under B.
                self.assertTrue(all(str(p).startswith(str(base / "b")) for p in sealed_files))
                externals = native_bundle._external_paths(REAL_DIR)
                self.assertIn(
                    ntpath.normcase(str(tools_b.joinpath(*REAL_DIR, "AddonBuilder.exe"))),
                    externals,
                )
                self.assertNotIn(
                    ntpath.normcase(str(tools_a.joinpath(*DEFAULT_ADDON_BUILDER_DIR, "AddonBuilder.exe"))),
                    externals,
                )
                self.assertEqual(
                    ntpath.normcase(native_bundle._addon_builder_path(REAL_DIR)),
                    ntpath.normcase(str(tools_b.joinpath(*REAL_DIR, "AddonBuilder.exe"))),
                )
                helpers = native_bundle._addon_helper_paths(REAL_DIR)
                self.assertIn(
                    ntpath.normcase(str(tools_b.joinpath("Bin", "Binarize", "binarize.exe"))),
                    helpers,
                )
                entries = [
                    {
                        "identity": {"file_id": "00" * 16, "volume_serial_number": 7},
                        "kind": "external",
                        "path": path,
                        "sha256": "AB" * 32,
                        "size": 1,
                    }
                    for path in sorted(externals, key=str.casefold)
                ]
                manifest: dict[str, object] = {
                    "addon_builder_dir": "Bin/AddonBuilder/real",
                    "bundle_id": "dayz-test-v1",
                    "entries": entries,
                    "format_version": 1,
                    **{key: "AB" * 32 for key in native_bundle._HASHED_MODULES},
                    "request_policy_sha256": "AB" * 32,
                    "worker_runtime_sha256": "AB" * 32,
                }
                # Without the fix this rejects: the runtime resolved A.
                native_bundle._parse_manifest(manifest)


class SingleSealReadTest(unittest.TestCase):
    """(r2-3) One read of the variable; the manifest names the sealed tree."""

    def test_manifest_reads_the_variable_once(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            tools = _make_tools_tree(root / "steam")
            staging = root / "staging"
            staging.mkdir()
            (staging / "request-policy.json").write_bytes(b"{}\n")
            (staging / "worker-runtime.json").write_bytes(b"{}\n")
            builder.write_addonbuilder_include(staging)
            env = _seal_env(tools, r"Bin\AddonBuilder\real")

            class CountingEnviron(dict):
                def __init__(self, values: dict[str, str]) -> None:
                    super().__init__(values)
                    self.addon_reads = 0

                def get(self, key: object, default: object = None):  # type: ignore[override]
                    if key == ADDON_BUILDER_DIR_ENV:
                        self.addon_reads += 1
                    return super().get(key, default)  # type: ignore[arg-type]

            counting = CountingEnviron(env)
            with patch.object(os, "environ", counting), patch.object(
                dayz_tools_paths, "read_registry_string", side_effect=_null_registry
            ):
                manifest = builder._manifest(staging)
            self.assertEqual(counting.addon_reads, 1)
            self.assertEqual(manifest["addon_builder_dir"], "Bin/AddonBuilder/real")
            external_paths = [item["path"] for item in manifest["entries"] if item["kind"] == "external"]  # type: ignore[attr-defined]
            real_prefix = str(tools.joinpath(*REAL_DIR)) + os.sep
            tree_paths = [p for p in external_paths if "AddonBuilder" in str(p)]
            self.assertTrue(tree_paths)
            self.assertTrue(all(str(p).startswith(real_prefix) for p in tree_paths))

    def test_verify_rejects_a_manifest_naming_real_but_sealing_the_shim(self) -> None:
        with TemporaryDirectory() as directory:
            bundle_dir = Path(directory)
            tools = Path(r"C:\Steam\steamapps\common\DayZ Tools")
            entries = []
            for parts in tools_relative_files(DEFAULT_ADDON_BUILDER_DIR):
                entries.append(
                    {
                        "identity": {"file_id": "00" * 16, "volume_serial_number": 7},
                        "kind": "external",
                        "path": str(tools.joinpath(*parts)),
                        "sha256": "AB" * 32,
                        "size": 1,
                    }
                )
            manifest: dict[str, object] = {
                "addon_builder_dir": "Bin/AddonBuilder/real",
                "bundle_id": "dayz-test-v1",
                "entries": entries,
                "format_version": 1,
                **{key: "AB" * 32 for key in ("dayz_test_readiness_sha256", "dayz_test_request_sha256", "dayz_test_worker_sha256", "native_broker_protocol_sha256")},
                "request_policy_sha256": "AB" * 32,
                "worker_runtime_sha256": "AB" * 32,
            }
            raw = builder.canonical_json_bytes(manifest)
            (bundle_dir / "closure-manifest.json").write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "closure_addon_builder_tree_mismatch"):
                builder.verify_bundle(bundle_dir, require_pe=False, require_receipt=False)


class SealParsingHardeningTest(unittest.TestCase):
    """(r2-4, r2-6) Trailing dot/space, DOS devices, tree reparse, null."""

    def test_trailing_dot_space_and_dos_devices_are_rejected(self) -> None:
        for raw in (
            r"Bin\AddonBuilder.\real",
            r"Bin\AddonBuilder \real",
            r"Bin\AddonBuilder\real.",
            "Bin/AddonBuilder/real ",
            "CON",
            r"Bin\con.txt\real",
            r"Bin\NUL\real",
            r"Bin\aux\real",
            r"Bin\PRN\real",
            r"Bin\COM1\real",
            r"Bin\com9.txt\real",
            r"Bin\LPT1\real",
            r"Bin\lpt9.dat\real",
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(
                ValueError, "addon_builder_dir_invalid"
            ):
                parse_addon_builder_dir(raw)
        self.assertEqual(parse_addon_builder_dir(r"Bin\conifer\real"), ("Bin", "conifer", "real"))
        self.assertEqual(parse_addon_builder_dir(r"Bin\AddonBuilder\real"), REAL_DIR)

    def test_reparse_below_the_chosen_directory_is_rejected(self) -> None:
        with TemporaryDirectory() as directory:
            tools = Path(directory) / "DayZ Tools"
            real = tools.joinpath(*REAL_DIR)
            (real / "en-US").mkdir(parents=True)
            (real / "AddonBuilder.exe").write_bytes(REAL_EXE_BYTES)
            environ = {ADDON_BUILDER_DIR_ENV: r"Bin\AddonBuilder\real"}
            self.assertEqual(resolve_addon_builder_dir(environ, tools_root=tools), REAL_DIR)
            with self.assertRaisesRegex(ValueError, "addon_builder_dir_invalid"):
                resolve_addon_builder_dir(
                    environ,
                    tools_root=tools,
                    is_reparse=lambda path: path.name == "en-US",
                )

    def test_loader_rejects_a_null_addon_builder_dir(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid_native_launcher_bundle"):
            native_bundle._sealed_addon_builder_dir({"addon_builder_dir": None})
        self.assertEqual(
            native_bundle._sealed_addon_builder_dir({}), DEFAULT_ADDON_BUILDER_DIR
        )


class GateRejectionLogTest(unittest.TestCase):
    """The gate detail stays on the error; nothing blocking is written."""

    def test_gate_rejection_detail_is_local_only_and_writes_nothing(self) -> None:
        import logging
        import threading

        from dayz_mcp import native_launcher_backend as backend
        from dayz_mcp.native_debug_state import NativeDebugDecision, NativeDebugEvent

        decision = NativeDebugDecision(
            continue_status=0x00010002,
            failure_code="unapproved_debug_image",
        )
        event = NativeDebugEvent("CREATE_PROCESS", pid=4242, tid=43, file_handle=0)
        # A handler that would block forever if the rejection path logged:
        # close_job() runs right after this in the supervisor, so a blocking
        # write there would stall the cleanup. No record may reach it.
        entered: list[bool] = []
        release = threading.Event()

        class BlockingHandler(logging.Handler):
            def emit(self, record: object) -> None:
                entered.append(True)
                release.wait(30)

        handler = BlockingHandler(level=logging.WARNING)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.WARNING)
        result: dict[str, object] = {}
        try:
            worker = threading.Thread(
                target=lambda: result.__setitem__(
                    "error", backend._native_debug_gate_rejection(decision, event)
                ),
                daemon=True,
            )
            worker.start()
            worker.join(5)
            self.assertFalse(worker.is_alive(), "gate rejection blocked on a log write")
        finally:
            release.set()
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertEqual(entered, [])
        error = result["error"]  # type: ignore[assignment]
        self.assertIn("unapproved_debug_image", error.detail)  # type: ignore[attr-defined]
        self.assertIn("kind=CREATE_PROCESS", error.detail)  # type: ignore[attr-defined]
        self.assertIn("pid=4242", error.detail)  # type: ignore[attr-defined]
        self.assertEqual(error.code, "native_debug_gate_rejected")  # type: ignore[attr-defined]
        self.assertEqual(error.fine_code, "unapproved_debug_image")  # type: ignore[attr-defined]
        self.assertFalse(hasattr(backend, "_LOG"))
        # Across the MCP wire only the opaque codes travel, never the detail.
        self.assertEqual(
            _opaque_dayz_test_failure(error),  # type: ignore[arg-type]
            "dayz_test_failed:NativeLauncherBackendError:"
            "native_debug_gate_rejected:unapproved_debug_image",
        )
        self.assertNotIn("4242", _opaque_dayz_test_failure(error))  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
