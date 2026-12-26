"""The Windows Python launcher relay: real children and a small fake host.

Every test starts real processes through ``windows_relay`` with a fake host
source taken as ``verified_bundle.host_source``: a few kilobytes of Python
that speaks the broker protocol (four-byte length frames, ``DZW1`` terminal)
and records the arguments, environment and working folder each child
received. AddonBuilder is a copy of the base interpreter renamed
``AddonBuilder.exe`` that runs the ``__main__.py`` of the build source folder.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

from tests._tiers import slow_test

WINDOWS = os.name == "nt"

if WINDOWS:
    import _winapi

    from dayz_mcp import (
        native_launcher_backend,
        server_cli,
        windows_launcher,
        windows_relay,
    )
    from dayz_mcp import dayz_tools_paths
    from dayz_mcp.native_broker_protocol import BrokerKind, encode_request
    import build_native_launcher

TOOLS = Path(__file__).resolve().parent.parent

IDENTITY = '{"client":"relay-test-client"}'
LEASE = "lease-token-for-relay-tests"
POLICY = '{"normal":true}'
RUN_ID = "11111111-1111-4111-8111-111111111111"
RUN_ID_2 = "22222222-2222-4222-8222-222222222222"
BROKER_FAILURE = b'{"error":"broker_child_failed","ok":false}'


def _base_python() -> str:
    return getattr(sys, "_base_executable", "") or sys.executable


def _running(pid: int) -> bool:
    """Whether the process is still there after five seconds.

    A killed process ends a moment after the call that kills it. On a busy
    machine that is longer than the short waits these tests patch in.
    """
    deadline = time.monotonic() + 5.0
    while True:
        try:
            running = psutil.Process(pid).is_running()
        except psutil.NoSuchProcess:
            running = False
        if not running or time.monotonic() >= deadline:
            return running
        time.sleep(0.02)


def _b16(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


_FAKE_HOST = r'''
import base64
import json
import os
import struct
import sys
import threading
import time
from pathlib import Path

_HEADER = struct.Struct("<4sBBHII32s")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _read_exact(stream, size):
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise SystemExit(3)
        data += chunk
    return data


def _read_frame(stream):
    header = _read_exact(stream, _HEADER.size)
    _magic, _version, _kind, _flags, payload_size, stdin_size, _sha = _HEADER.unpack(header)
    return header + _read_exact(stream, payload_size + stdin_size)


def _options(argv):
    parsed = {"lifecycle": "--lifecycle-child" in argv}
    index = 0
    while index < len(argv):
        if argv[index] == "--lifecycle-child":
            index += 1
            continue
        parsed[argv[index]] = argv[index + 1]
        index += 2
    return parsed


def _command_line():
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.GetCommandLineW.restype = ctypes.c_wchar_p
    return kernel32.GetCommandLineW()


def _write_json(path, value):
    # A test polls for these files: it must never see one half written.
    partial = path.with_suffix(".partial")
    partial.write_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    os.replace(partial, path)


def _observe(bundle, role, extra=None):
    out = {
        "argv": list(sys.argv),
        "command_line": _command_line(),
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "pid": os.getpid(),
        "role": role,
    }
    if extra:
        out.update(extra)
    folder = bundle / "obs"
    folder.mkdir(parents=True, exist_ok=True)
    _write_json(folder / ("%s-%d.json" % (role, os.getpid())), out)
    return out


def _watch_cancel(bundle, handle_text, flag):
    import msvcrt

    try:
        descriptor = msvcrt.open_osfhandle(int(handle_text), os.O_RDONLY)
    except OSError:
        flag.set()
        return
    try:
        os.read(descriptor, 1)
    except OSError:
        pass
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
    folder = bundle / "obs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ("cancel-%d.txt" % os.getpid())).write_text(repr(time.time()), encoding="utf-8")
    flag.set()


def _worker(bundle, config):
    cancel = threading.Event()
    handle = os.environ.get("DAYZ_MCP_CANCEL_HANDLE")
    if handle is not None:
        threading.Thread(
            target=_watch_cancel, args=(bundle, handle, cancel), daemon=True
        ).start()
    observed = {}
    if config.get("read_bootstrap", True):
        frame = _read_frame(sys.stdin.buffer)
        observed["bootstrap_size"] = len(frame)
    _observe(bundle, "worker", observed)
    responses = []
    responses_path = bundle / "obs" / ("responses-%d.json" % os.getpid())
    for step in config.get("steps", []):
        op = step["op"]
        if op == "send":
            frame = base64.b64decode(step["frame"])
            sys.stdout.buffer.write(struct.pack("<I", len(frame)) + frame)
            sys.stdout.buffer.flush()
            if step.get("expect_response", True):
                size = struct.unpack("<I", _read_exact(sys.stdin.buffer, 4))[0]
                responses.append(_read_exact(sys.stdin.buffer, size).decode("utf-8"))
                _write_json(responses_path, {"responses": responses})
        elif op == "terminal":
            body = b"DZW1" + _canonical(step["body"])
            sys.stdout.buffer.write(struct.pack("<I", len(body)) + body)
            sys.stdout.buffer.flush()
        elif op == "raw":
            sys.stdout.buffer.write(base64.b64decode(step["data"]))
            sys.stdout.buffer.flush()
        elif op == "sleep":
            time.sleep(float(step["seconds"]))
        elif op == "wait_cancel":
            deadline = time.monotonic() + float(step.get("timeout", 10.0))
            while not cancel.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
        elif op == "close_stdout":
            sys.stdout.buffer.close()
        elif op == "exit":
            raise SystemExit(int(step["code"]))
    return 0


def _lifecycle(bundle, config):
    frame = _read_frame(sys.stdin.buffer)
    _observe(bundle, "lifecycle", {"frame": base64.b64encode(frame).decode("ascii")})
    sleep = float(config.get("sleep", 0))
    if sleep:
        time.sleep(sleep)
    if "raw" in config:
        data = base64.b64decode(config["raw"])
    else:
        data = _canonical(config.get("response", {"ok": True}))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return int(config.get("exit", 0))


def main():
    options = _options(sys.argv[1:])
    bundle = Path(options["--bundle"])
    config = json.loads((bundle / "fake-host.json").read_text(encoding="utf-8"))
    if options["lifecycle"]:
        return _lifecycle(bundle, config.get("lifecycle", {}))
    return _worker(bundle, config.get("worker", {}))


if __name__ == "__main__":
    raise SystemExit(main())
'''

_ADDON_PROGRAM = r'''
import base64
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _command_line():
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCommandLineW.restype = ctypes.c_wchar_p
    return kernel32.GetCommandLineW()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _note(folder, name, value):
    # A test polls for these files: it must never see one half written.
    path = folder / ("%s-%d.json" % (name, os.getpid()))
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    os.replace(partial, path)


def main():
    here = Path(__file__).resolve().parent
    behavior = json.loads((here / "addon.json").read_text(encoding="utf-8"))
    arguments = list(sys.argv[1:])
    target = None
    prefix = None
    temp = None
    include = None
    flags = []
    for argument in arguments:
        if argument.startswith("-prefix="):
            prefix = argument.split("=", 1)[1]
        elif argument.startswith("-temp="):
            temp = Path(argument.split("=", 1)[1])
        elif argument.startswith("-include="):
            include = argument.split("=", 1)[1]
        elif argument in ("-clear", "-packonly"):
            flags.append(argument)
        elif target is None:
            target = Path(argument)
    if temp is not None:
        temp.mkdir(parents=True, exist_ok=True)
    observed = {
        "argv": arguments,
        "command_line": _command_line(),
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "flags": flags,
        "include": None,
        "pid": os.getpid(),
        "prefix": prefix,
        "target": None if target is None else str(target),
        "temp": None if temp is None else str(temp),
    }
    if include is not None:
        try:
            raw = Path(include).read_bytes()
        except OSError:
            observed["include"] = {"present": False}
        else:
            observed["include"] = {
                "present": True,
                "length": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "path": include,
            }
    if temp is not None:
        _note(temp, "addon-observed", observed)
        _note(temp, "addon-started", {"pid": os.getpid(), "parent": os.getppid()})
    if behavior.get("grandchild"):
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if temp is not None:
            _note(temp, "grandchild", {"pid": child.pid, "parent": os.getpid()})
    sleep = float(behavior.get("sleep", 0))
    if sleep:
        time.sleep(sleep)
    output = behavior.get("output")
    if output:
        sys.stdout.write(output)
        sys.stdout.flush()
    action = behavior.get("pbo", "create")
    pbo_name = behavior.get("pbo_name", prefix)
    pbo = None if target is None or pbo_name is None else target / (pbo_name + ".pbo")
    if action == "create" and pbo is not None:
        target.mkdir(parents=True, exist_ok=True)
        pbo.write_bytes(b"PBO" * int(behavior.get("size", 4)))
    elif action == "empty" and pbo is not None:
        target.mkdir(parents=True, exist_ok=True)
        pbo.write_bytes(b"")
    return int(behavior.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
'''


@unittest.skipUnless(WINDOWS, "the Windows Python launcher relay")
class AddonBuilderLookupTest(unittest.TestCase):
    """The layout must be the one of the candidate whose builder was validated."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def _tools(self, name: str) -> Path:
        return self.root / name / "steamapps" / "common" / "DayZ Tools"

    def _complete(self, name: str) -> Path:
        tools = self._tools(name)
        (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / name / dayz_tools_paths.STEAM_CLIENT_DLL).write_bytes(b"")
        dayz = self.root / name / "steamapps" / "common" / "DayZ"
        dayz.mkdir(parents=True, exist_ok=True)
        (dayz / dayz_tools_paths.DIAG_NAME).write_bytes(b"")
        return tools

    def _builder(self, tools: Path, *, parts: tuple[str, ...] = ("Bin", "AddonBuilder")) -> Path:
        expected = tools.joinpath(*parts, dayz_tools_paths.ADDON_BUILDER_EXE_NAME)
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_bytes(b"builder")
        return expected

    def _lookup_with(
        self,
        environ: dict[str, str],
        read: object,
        game_directories: list[str] | None = None,
    ) -> str | None:
        nowhere = self.root / "not-installed"
        with (
            patch.object(dayz_tools_paths, "read_registry_string", side_effect=read),
            patch.multiple(
                dayz_tools_paths,
                DEFAULT_TOOLS_ROOT=nowhere / "tools",
                DEFAULT_STEAM_ROOT=nowhere / "steam",
                DEFAULT_DAYZ_ROOT=nowhere / "dayz",
            ),
        ):
            return windows_relay._find_addon_builder(
                environ, game_directories=game_directories
            )

    def _lookup(self, environ: dict[str, str], registered: Path) -> str | None:
        key = dayz_tools_paths.REGISTRY_TOOLS_KEYS[0]

        def read(hive: str, subkey: str, value: str) -> str | None:
            return str(registered) if (hive, subkey, value) == key else None

        return self._lookup_with(environ, read)

    def test_the_candidate_that_passed_the_reparse_check_provides_the_program(self) -> None:
        rejected = self._complete("first")
        junction = rejected / "Bin" / "AddonBuilder" / "custom"
        junction.parent.mkdir(parents=True)
        target = self.root / "outside"
        target.mkdir()
        (target / dayz_tools_paths.ADDON_BUILDER_EXE_NAME).write_bytes(b"rejected")
        _winapi.CreateJunction(str(target), str(junction))
        accepted = self._complete("second")
        expected = (
            accepted
            / "Bin"
            / "AddonBuilder"
            / "custom"
            / dayz_tools_paths.ADDON_BUILDER_EXE_NAME
        )
        expected.parent.mkdir(parents=True)
        expected.write_bytes(b"accepted")
        found = self._lookup(
            {
                dayz_tools_paths.TOOLS_ENV: str(rejected),
                dayz_tools_paths.ADDON_BUILDER_DIR_ENV: r"Bin\AddonBuilder\custom",
            },
            accepted,
        )
        assert found is not None
        self.assertEqual(Path(found), expected)

    def test_a_dayz_in_a_second_library_does_not_hide_the_addon_builder(self) -> None:
        # Case (a): Steam and DayZ Tools under the default Steam folder, DayZ in
        # another library whose libraryfolders.vdf the relay never reads.
        steam = self.root / "first"
        (steam / "steamapps" / "common").mkdir(parents=True)
        (steam / dayz_tools_paths.STEAM_CLIENT_DLL).write_bytes(b"steamclient")
        tools = self._tools("first")
        expected = self._builder(tools)
        library = self.root / "library-two" / "steamapps" / "common" / "DayZ"
        library.mkdir(parents=True)
        (library / dayz_tools_paths.DIAG_NAME).write_bytes(b"diag")
        key = dayz_tools_paths.REGISTRY_TOOLS_KEYS[0]

        def read(hive: str, subkey: str, value: str) -> str | None:
            return str(tools) if (hive, subkey, value) == key else None

        found = self._lookup_with({}, read)
        self.assertIsNotNone(found)
        self.assertEqual(Path(str(found)), expected)

    def test_a_steam_on_another_drive_does_not_hide_the_addon_builder(self) -> None:
        # Case (b): Steam on its own drive, DayZ and DayZ Tools together in
        # another library named by DAYZ_TOOLS_PATH; no library has the client DLL
        # beside the Tools.
        library = self.root / "library-two"
        (library / "steamapps" / "common" / "DayZ").mkdir(parents=True)
        (library / "steamapps" / "common" / "DayZ" / dayz_tools_paths.DIAG_NAME).write_bytes(
            b"diag"
        )
        tools = library / "steamapps" / "common" / "DayZ Tools"
        expected = self._builder(tools)
        steam = self.root / "steam-e"
        (steam / "steamapps").mkdir(parents=True)
        (steam / dayz_tools_paths.STEAM_CLIENT_DLL).write_bytes(b"steamclient")
        steam_key = dayz_tools_paths.REGISTRY_STEAM_KEYS[0]

        def read(hive: str, subkey: str, value: str) -> str | None:
            return str(steam) if (hive, subkey, value) == steam_key else None

        found = self._lookup_with({dayz_tools_paths.TOOLS_ENV: str(tools)}, read)
        self.assertIsNotNone(found)
        self.assertEqual(Path(str(found)), expected)

    def test_a_dayz_in_a_second_library_provides_the_tools_through_its_game_directory(self) -> None:
        # DayZ and DayZ Tools together in another library, named only by the
        # bundle's game_directory: no DAYZ_TOOLS_PATH and no registry entry.
        common = self.root / "library-two" / "steamapps" / "common"
        dayz = common / "DayZ"
        dayz.mkdir(parents=True)
        expected = self._builder(common / "DayZ Tools")

        def read(hive: str, subkey: str, value: str) -> str | None:
            return None

        self.assertIsNone(self._lookup_with({}, read))
        found = self._lookup_with({}, read, game_directories=[str(dayz)])
        self.assertIsNotNone(found)
        self.assertEqual(Path(str(found)), expected)

    def test_a_candidate_with_its_builder_is_used_without_steam_or_diag(self) -> None:
        # Building needs AddonBuilder alone; the Steam client and DayZDiag are
        # prerequisites of a run, not of finding the builder.
        tools = self._tools("first")
        expected = self._builder(tools)
        found = self._lookup({dayz_tools_paths.TOOLS_ENV: str(tools)}, tools)
        self.assertIsNotNone(found)
        self.assertEqual(Path(str(found)), expected)

    def test_a_candidate_without_its_builder_falls_through_to_the_next(self) -> None:
        incomplete = self._tools("first")
        (incomplete / "Bin" / "AddonBuilder").mkdir(parents=True)
        accepted = self._complete("second")
        expected = self._builder(accepted)
        found = self._lookup({dayz_tools_paths.TOOLS_ENV: str(incomplete)}, accepted)
        self.assertIsNotNone(found)
        self.assertEqual(Path(str(found)), expected)


@slow_test
@unittest.skipUnless(WINDOWS, "the Windows Python launcher relay")
class WindowsRelayTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(os.path.realpath(self._temporary.name))
        self.private_parent = self.root / "temp"
        self.private_parent.mkdir()
        self.bundle_root = self.root / "bundle"
        self.bundle_root.mkdir()
        self.obs = self.bundle_root / "obs"
        self.obs.mkdir()
        self.shared = self.root / "shared"
        self.lifecycle_config: dict[str, object] = {}
        environ = patch.dict(
            os.environ,
            {
                "TEMP": str(self.private_parent),
                "TMP": str(self.private_parent),
                "TMPDIR": str(self.private_parent),
                "DAYZ_MCP_SHARED_ROOT": str(self.shared),
                "DAYZ_TOOLS_PATH": str(self.root / "missing-tools"),
            },
        )
        environ.start()
        self.addCleanup(environ.stop)
        cached = patch.object(tempfile, "tempdir", str(self.private_parent))
        cached.start()
        self.addCleanup(cached.stop)
        revalidate = patch.object(
            windows_launcher.WindowsOpenedLauncher,
            "revalidate",
            lambda self: None,
        )
        revalidate.start()
        self.addCleanup(revalidate.stop)
        self.opened = windows_launcher.WindowsOpenedLauncher("dayz-test-v1", self.bundle_root)
        self.bundle = windows_launcher.VerifiedWindowsBundle(
            sealed_policies=(),
            manifest_sha256="0" * 64,
            app_sha256="AB" * 32,
            root=self.bundle_root,
            host_source=_FAKE_HOST.encode("utf-8"),
        )
        self.source: Path | None = None
        self.target: Path | None = None
        self.build_temp: Path | None = None

    # ------------------------------------------------------------ fixtures

    def reset_observations(self) -> None:
        if self.obs.exists():
            shutil.rmtree(self.obs, ignore_errors=True)
        self.obs.mkdir(parents=True, exist_ok=True)

    def configure(
        self,
        *,
        worker: dict[str, object] | None = None,
        lifecycle: dict[str, object] | None = None,
    ) -> None:
        self.lifecycle_config = lifecycle or {}
        payload = {"worker": worker or {}, "lifecycle": self.lifecycle_config}
        (self.bundle_root / "fake-host.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def bootstrap(self, body: object = None) -> bytes:
        raw = json.dumps(body if body is not None else {"request": "test"}).encode("utf-8")
        return encode_request(
            BrokerKind.PRIVATE_WORKER,
            {"request_sha256": hashlib.sha256(raw).hexdigest()},
            stdin=raw,
        )

    @staticmethod
    def lifecycle_frame(command: str = "start", *, run_id: str | None = None) -> bytes:
        run = run_id if run_id is not None else RUN_ID
        payload: dict[str, object] = {
            "command": command,
            "launch_operation_id": None,
            "run_id": run,
        }
        stdin = b""
        if command == "start":
            stdin = b'{"action":"start"}'
        if command in ("stop", "adopt", "reap", "ack") and run_id is None:
            payload["run_id"] = RUN_ID
        return encode_request(BrokerKind.LIFECYCLE_CLI, payload, stdin=stdin)

    def _addon_payload(self, **overrides: object) -> dict[str, object]:
        assert self.source is not None and self.target is not None and self.build_temp is not None
        payload: dict[str, object] = {
            "clear": False,
            "pack_only": False,
            "prefix": "Test",
            "source": str(self.source),
            "target": str(self.target),
            "temp": str(self.build_temp),
        }
        payload.update(overrides)
        return payload

    def addon_frame(self, **overrides: object) -> bytes:
        return encode_request(BrokerKind.ADDON_BUILDER, self._addon_payload(**overrides))

    def prepare_addon_build(
        self,
        *,
        prefix: str = "Test",
        behavior: dict[str, object] | None = None,
        marker: bytes | None = None,
        leaf: str | None = None,
    ) -> None:
        source = self.root / "src" / (leaf or prefix)
        source.mkdir(parents=True, exist_ok=True)
        (source / "__main__.py").write_text(_ADDON_PROGRAM, encoding="utf-8")
        settings = dict(behavior or {})
        settings.setdefault("pbo_name", prefix)
        (source / "addon.json").write_text(json.dumps(settings), encoding="utf-8")
        if marker is not None:
            (source / "$PBOPREFIX$").write_bytes(marker)
        self.source = source
        self.target = self.root / "mods" / ("@" + prefix) / "Addons"
        self.target.mkdir(parents=True, exist_ok=True)
        self.build_temp = self.root / "build" / prefix
        self.build_temp.mkdir(parents=True, exist_ok=True)

    def _install_fake_addon_program(self, tools: Path) -> None:
        builder = tools / "Bin" / "AddonBuilder"
        builder.mkdir(parents=True, exist_ok=True)
        base = Path(sys.base_prefix)
        dll_name = "python%d%d.dll" % (sys.version_info.major, sys.version_info.minor)
        shutil.copyfile(
            base / "python.exe" if (base / "python.exe").is_file() else _base_python(),
            builder / "AddonBuilder.exe",
        )
        shutil.copyfile(base / dll_name, builder / dll_name)
        for name in ("vcruntime140.dll", "vcruntime140_1.dll"):
            if (base / name).is_file():
                shutil.copyfile(base / name, builder / name)
        (builder / (Path(dll_name).stem + "._pth")).write_text(
            str(base / "Lib") + "\n" + str(base / "DLLs") + "\n", encoding="utf-8"
        )

    def install_fake_dayz_tools(self, *, with_program: bool = True) -> Path:
        steam = self.root / "steam"
        common = steam / "steamapps" / "common"
        tools = common / "DayZ Tools"
        builder = tools / "Bin" / "AddonBuilder"
        builder.mkdir(parents=True, exist_ok=True)
        (common / "DayZ").mkdir(parents=True, exist_ok=True)
        (common / "DayZ" / "DayZDiag_x64.exe").write_bytes(b"MZ")
        (steam / "steamclient.dll").write_bytes(b"MZ")
        if with_program:
            self._install_fake_addon_program(tools)
        os.environ["DAYZ_TOOLS_PATH"] = str(tools)
        return tools

    def _runtime_document(self, game_directory: Path) -> dict[str, object]:
        dev_root = self.root / "dev"
        missions = dev_root / "_server" / "mpmissions"
        mods_root = self.root / "mods"
        build_temp_root = self.root / "build"
        for folder in (
            missions / "dayzOffline.chernarusplus",
            missions / "dayzOffline.enoch",
            missions / "dayzOffline.sakhal",
            mods_root,
            build_temp_root,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        return {
            "format_version": 1,
            "projects": [
                {
                    "build_source_basename": "Test",
                    "build_temp_root": str(build_temp_root),
                    "dev_root": str(dev_root),
                    "diag_executable": str(game_directory / "DayZDiag_x64.exe"),
                    "game_directory": str(game_directory),
                    "mission_aliases": {
                        "chernarus": str(missions / "dayzOffline.chernarusplus"),
                        "livonia": str(missions / "dayzOffline.enoch"),
                        "sakhal": str(missions / "dayzOffline.sakhal"),
                    },
                    "mod": "TestMod",
                    "mods_root": str(mods_root),
                }
            ],
        }

    # ------------------------------------------------------------ assertions

    def _observations(self, role: str) -> list[dict[str, object]]:
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(self.obs.glob(role + "-*.json"))
        ]

    def _responses(self) -> list[str]:
        files = sorted(self.obs.glob("responses-*.json"))
        self.assertEqual(len(files), 1, files)
        return list(json.loads(files[0].read_text(encoding="utf-8"))["responses"])

    def _cancel_observed_at(self) -> float | None:
        files = sorted(self.obs.glob("cancel-*.txt"))
        if not files:
            return None
        return float(files[0].read_text(encoding="utf-8"))

    def _child_processes(self) -> list[psutil.Process]:
        return psutil.Process(os.getpid()).children(recursive=True)

    def _relay_threads(self) -> list[str]:
        return [
            thread.name
            for thread in threading.enumerate()
            if thread.name.startswith("dayz-windows-relay")
        ]

    def assert_no_leftovers(self) -> None:
        deadline = time.monotonic() + 3.0
        children = self._child_processes()
        while children and time.monotonic() < deadline:
            time.sleep(0.02)
            children = self._child_processes()
        self.assertEqual(
            [(child.pid, child.name()) for child in children], [], "child processes remain"
        )
        self.assertEqual(self._relay_threads(), [], "relay threads remain")
        self.assertEqual(
            [path.name for path in self.private_parent.glob("dayz-mcp-native-*")],
            [],
            "the private launch folder remains",
        )

    # ------------------------------------------------------------ harness

    def launch(
        self,
        *,
        request: bytes | None = None,
        output_sink: object = None,
        build: tuple[str, str] | None = None,
        timeout: float = 30.0,
    ) -> int:
        self.reset_observations()

        async def run() -> int:
            cancel = asyncio.Event()
            token = None
            if build is not None:
                token = native_launcher_backend.publish_supervisor_build_paths(*build)
            try:
                return await windows_relay.launch_registered_windows(
                    self.opened,
                    verified_bundle=self.bundle,
                    identity_json=IDENTITY,
                    lease_token=LEASE,
                    daemon_policy_json=POLICY,
                    canonical_request=request if request is not None else self.bootstrap(),
                    cancel_event=cancel,
                    output_sink=output_sink,
                )
            finally:
                if token is not None:
                    native_launcher_backend.reset_supervisor_build_paths(token)

        return asyncio.run(asyncio.wait_for(run(), timeout))

    async def _launch_with_cancel(
        self,
        start: object,
        *,
        build: tuple[str, str] | None = None,
        output_sink: object = None,
    ) -> int:
        cancel = asyncio.Event()
        token = None
        if build is not None:
            token = native_launcher_backend.publish_supervisor_build_paths(*build)
        try:
            setter = asyncio.ensure_future(start(cancel))
            try:
                return await windows_relay.launch_registered_windows(
                    self.opened,
                    verified_bundle=self.bundle,
                    identity_json=IDENTITY,
                    lease_token=LEASE,
                    daemon_policy_json=POLICY,
                    canonical_request=self.bootstrap(),
                    cancel_event=cancel,
                    output_sink=output_sink,
                )
            finally:
                setter.cancel()
                try:
                    await setter
                except asyncio.CancelledError:
                    pass
        finally:
            if token is not None:
                native_launcher_backend.reset_supervisor_build_paths(token)

    # ------------------------------------------------------------ whole launch

    def test_whole_launch_gives_each_child_its_arguments_and_environment(self) -> None:
        outputs: list[tuple[str, bytes]] = []
        start = self.lifecycle_frame("start")
        stop = self.lifecycle_frame("stop")
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(start)},
                    {"op": "send", "frame": _b16(stop)},
                    {"op": "terminal", "body": {"ok": True, "exit_code": 0}},
                    {"op": "exit", "code": 0},
                ]
            },
            lifecycle={"response": {"ok": True, "seen": True}, "exit": 0},
        )
        code = self.launch(output_sink=lambda channel, chunk: outputs.append((channel, chunk)))
        self.assertEqual(code, 0)

        stdout = b"".join(chunk for channel, chunk in outputs if channel == "stdout")
        self.assertEqual(json.loads(stdout), {"exit_code": 0, "ok": True})
        self.assertEqual([channel for channel, _chunk in outputs], ["stdout"])

        [worker] = self._observations("worker")
        self.assertEqual(
            set(worker["env"]),
            {"SYSTEMROOT", "TEMP", "TMP", "DAYZ_MCP_CANCEL_HANDLE"},
        )
        self.assertEqual(worker["env"]["TEMP"], worker["cwd"])
        self.assertEqual(worker["env"]["TMP"], worker["cwd"])
        self.assertEqual(Path(worker["cwd"]).parent, self.private_parent)
        self.assertTrue(Path(worker["cwd"]).name.startswith("dayz-mcp-native-"))
        self.assertEqual(worker["argv"][0], "-c")
        self.assertEqual(
            worker["argv"][1:],
            [
                "--bundle",
                str(self.bundle_root),
                "--app-sha256",
                "AB" * 32,
                "--site-packages",
                str(Path(psutil.__file__).resolve().parent.parent),
            ],
        )
        self.assertNotIn("--lifecycle-child", worker["argv"])
        interpreter = _base_python()
        self.assertTrue(
            worker["command_line"].startswith(
                (interpreter + " -I -S -c ", '"' + interpreter + '" -I -S -c ')
            ),
            worker["command_line"][:200],
        )
        self.assertNotIn(LEASE, json.dumps(worker))
        self.assertNotIn(IDENTITY, json.dumps(worker))

        lifecycle_children = self._observations("lifecycle")
        self.assertEqual(len(lifecycle_children), 2)
        by_frame = {item["frame"]: item for item in lifecycle_children}
        self.assertEqual(set(by_frame), {_b16(start), _b16(stop)})
        for child in lifecycle_children:
            self.assertEqual(
                set(child["env"]),
                {
                    "SYSTEMROOT",
                    "TEMP",
                    "TMP",
                    "USERPROFILE",
                    "DAYZ_MCP_CLIENT_ID_JSON",
                    "DAYZ_MCP_LEASE_TOKEN",
                    "DAYZ_MCP_NORMAL_POLICY_JSON",
                },
            )
            self.assertEqual(child["env"]["DAYZ_MCP_LEASE_TOKEN"], LEASE)
            self.assertEqual(child["env"]["DAYZ_MCP_CLIENT_ID_JSON"], IDENTITY)
            self.assertEqual(child["env"]["DAYZ_MCP_NORMAL_POLICY_JSON"], POLICY)
            self.assertEqual(child["env"]["USERPROFILE"], str(Path.home().resolve(strict=True)))
            self.assertEqual(child["env"]["TEMP"], child["cwd"])
            self.assertEqual(child["env"]["TMP"], child["cwd"])
            self.assertEqual(child["cwd"], worker["cwd"])
            self.assertEqual(child["argv"][0], "-c")
            self.assertIn("--lifecycle-child", child["argv"])
            self.assertIn("--site-packages", child["argv"])
            self.assertNotIn(LEASE, child["command_line"])

        self.assertEqual(
            self._responses(),
            [
                '{"ok":true,"seen":true}',
                '{"ok":true,"seen":true}',
            ],
        )
        self.assert_no_leftovers()

    def test_launch_registered_native_routes_the_windows_bundle_to_the_relay(self) -> None:
        self.configure(
            worker={
                "steps": [
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        code = asyncio.run(
            asyncio.wait_for(
                native_launcher_backend.launch_registered_native(
                    self.opened,
                    verified_bundle=self.bundle,
                    identity_json=IDENTITY,
                    lease_token=LEASE,
                    daemon_policy_json=POLICY,
                    canonical_request=self.bootstrap(),
                    cancel_event=asyncio.Event(),
                ),
                30.0,
            )
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(self._observations("worker")), 1)
        self.assert_no_leftovers()

    def test_invalid_runtime_inputs_are_refused_before_a_process_starts(self) -> None:
        async def call(**overrides: object) -> int:
            arguments: dict[str, object] = {
                "verified_bundle": self.bundle,
                "identity_json": IDENTITY,
                "lease_token": LEASE,
                "daemon_policy_json": POLICY,
                "canonical_request": self.bootstrap(),
                "cancel_event": asyncio.Event(),
            }
            arguments.update(overrides)
            return await windows_relay.launch_registered_windows(self.opened, **arguments)

        fixtures: dict[str, dict[str, object]] = {
            "empty_token": {"lease_token": ""},
            "token_in_request": {"canonical_request": b"x" + LEASE.encode("utf-8")},
            "identity_in_request": {"canonical_request": b"x" + IDENTITY.encode("utf-8")},
            "oversized_request": {"canonical_request": b"x" * 65_537},
            "wrong_sink": {"output_sink": "not-callable"},
            "closed_bundle": {"verified_bundle": windows_launcher.VerifiedWindowsBundle(
                sealed_policies=(), manifest_sha256="0" * 64, app_sha256="AB" * 32,
                root=self.bundle_root, host_source=_FAKE_HOST.encode("utf-8"), _closed=True,
            )},
        }
        for label, overrides in fixtures.items():
            with self.subTest(label=label):
                with self.assertRaises(native_launcher_backend.NativeLauncherBackendError) as caught:
                    asyncio.run(call(**overrides))
                self.assertEqual(caught.exception.code, "invalid_windows_launcher_runtime")
        self.assert_no_leftovers()

    # ------------------------------------------------------------ cancel

    def test_cancel_closes_the_pipe_and_only_stop_still_reaches_the_daemon(self) -> None:
        start = self.lifecycle_frame("start")
        stop = self.lifecycle_frame("stop")
        self.configure(
            worker={
                "steps": [
                    {"op": "wait_cancel", "timeout": 15},
                    {"op": "send", "frame": _b16(start)},
                    {"op": "send", "frame": _b16(stop)},
                    {"op": "terminal", "body": {"ok": True, "cancelled": True}},
                    {"op": "exit", "code": 0},
                ]
            },
            lifecycle={"response": {"ok": True, "cleanup": True}, "exit": 0},
        )
        self.reset_observations()
        set_at: dict[str, float] = {}

        async def start_cancel(cancel: asyncio.Event) -> None:
            while not self._observations("worker"):
                await asyncio.sleep(0.01)
            set_at["value"] = time.time()
            cancel.set()

        code = asyncio.run(asyncio.wait_for(self._launch_with_cancel(start_cancel), 30.0))
        self.assertEqual(code, 0)
        responses = self._responses()
        self.assertEqual(len(responses), 2)
        self.assertEqual(json.loads(responses[0]), {"error": "broker_child_failed", "ok": False})
        self.assertEqual(json.loads(responses[1]), {"cleanup": True, "ok": True})

        lifecycle_children = self._observations("lifecycle")
        self.assertEqual(len(lifecycle_children), 1)
        self.assertEqual(lifecycle_children[0]["frame"], _b16(stop))
        observed_at = self._cancel_observed_at()
        self.assertIsNotNone(observed_at)
        self.assertGreaterEqual(observed_at - set_at["value"], 0.0)
        self.assertLess(observed_at - set_at["value"], 2.0)
        self.assert_no_leftovers()

    def test_a_cancel_that_arrives_with_the_start_command_does_not_start(self) -> None:
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(self.lifecycle_frame("start"))},
                    {"op": "terminal", "body": {"ok": True, "cancelled": True}},
                    {"op": "exit", "code": 0},
                ]
            },
            lifecycle={"response": {"ok": True}, "exit": 0},
        )
        supervise = windows_relay._supervise_in_temp
        signals: list[threading.Event] = []

        def watched(*args: object, cancel_signal: threading.Event, **kwargs: object) -> object:
            signals.append(cancel_signal)
            return supervise(*args, cancel_signal=cancel_signal, **kwargs)

        class CancelWithTheFrame(queue.Queue):
            def get(self, *args: object, **kwargs: object) -> object:
                item = super().get(*args, **kwargs)
                signals[0].set()
                return item

        with (
            patch.object(windows_relay, "_supervise_in_temp", watched),
            patch.object(windows_relay.queue, "Queue", CancelWithTheFrame),
        ):
            code = self.launch()
        self.assertEqual(code, 0)
        self.assertEqual(
            [json.loads(answer) for answer in self._responses()],
            [{"error": "broker_child_failed", "ok": False}],
        )
        self.assertEqual(self._observations("lifecycle"), [])
        self.assert_no_leftovers()

    def test_a_worker_that_ignores_the_cancel_dies_after_the_grace(self) -> None:
        self.configure(worker={"steps": [{"op": "sleep", "seconds": 30}]})
        self.reset_observations()
        cancelled_at: dict[str, float] = {}
        with patch.object(windows_relay, "_CANCEL_GRACE_S", 0.4), patch.object(
            windows_relay, "_EXIT_WAIT_S", 0.3
        ):
            async def start_cancel(cancel: asyncio.Event) -> None:
                while not self._observations("worker"):
                    await asyncio.sleep(0.01)
                cancelled_at["value"] = time.monotonic()
                cancel.set()

            code = asyncio.run(asyncio.wait_for(self._launch_with_cancel(start_cancel), 30.0))
            elapsed = time.monotonic() - cancelled_at["value"]
        self.assertEqual(code, 1)
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 10.0)
        [worker] = self._observations("worker")
        self.assertFalse(_running(worker["pid"]))
        self.assert_no_leftovers()

    def test_a_cancelled_coroutine_waits_for_the_cleanup(self) -> None:
        self.configure(worker={"steps": [{"op": "sleep", "seconds": 30}]})
        self.reset_observations()
        with patch.object(windows_relay, "_CANCEL_GRACE_S", 0.5), patch.object(
            windows_relay, "_EXIT_WAIT_S", 0.3
        ):

            async def scenario() -> None:
                task = asyncio.ensure_future(
                    windows_relay.launch_registered_windows(
                        self.opened,
                        verified_bundle=self.bundle,
                        identity_json=IDENTITY,
                        lease_token=LEASE,
                        daemon_policy_json=POLICY,
                        canonical_request=self.bootstrap(),
                        cancel_event=asyncio.Event(),
                    )
                )
                while not self._observations("worker"):
                    await asyncio.sleep(0.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                # Check here, not after asyncio.run: that waits for the relay thread,
                # so the cleanup would always have finished by then.
                self.assertEqual(
                    [path.name for path in self.private_parent.glob("dayz-mcp-native-*")],
                    [],
                    "the call returned before its cleanup",
                )

            asyncio.run(asyncio.wait_for(scenario(), 30.0))
        [worker] = self._observations("worker")
        self.assertFalse(_running(worker["pid"]))
        self.assert_no_leftovers()

    # ------------------------------------------------------------ worker failures

    def test_worker_failures_end_the_launch_and_leave_nothing_behind(self) -> None:
        cases: dict[str, tuple[dict[str, object], int]] = {
            "dies": ({"steps": [{"op": "exit", "code": 5}]}, 5),
            "wrong_size_low": (
                {
                    "steps": [
                        {"op": "raw", "data": _b16(struct.pack("<I", 3))},
                        {"op": "sleep", "seconds": 0.1},
                        {"op": "exit", "code": 0},
                    ]
                },
                1,
            ),
            "wrong_size_high": (
                {
                    "steps": [
                        {"op": "raw", "data": _b16(struct.pack("<I", 70_000))},
                        {"op": "sleep", "seconds": 0.1},
                        {"op": "exit", "code": 0},
                    ]
                },
                1,
            ),
            "closes_output": (
                {
                    "steps": [
                        {"op": "close_stdout"},
                        {"op": "sleep", "seconds": 0.1},
                        {"op": "exit", "code": 4},
                    ]
                },
                4,
            ),
        }
        for label, (worker, expected) in cases.items():
            with self.subTest(label=label):
                self.configure(worker=worker)
                code = self.launch()
                self.assertEqual(code, expected)
                self.assert_no_leftovers()

    def test_a_worker_that_never_reads_the_request_is_killed_and_leaves_nothing(self) -> None:
        self.configure(worker={"read_bootstrap": False, "steps": [{"op": "sleep", "seconds": 30}]})
        body = b"x" * 65_000
        request = encode_request(
            BrokerKind.PRIVATE_WORKER,
            {"request_sha256": hashlib.sha256(body).hexdigest()},
            stdin=body,
        )
        started_children: list[subprocess.Popen[bytes]] = []
        start_child = windows_relay._start_child

        def recorded(process: subprocess.Popen[bytes], **limits: object) -> object:
            # Taken here: on a busy machine the worker can die before its own note.
            started_children.append(process)
            return start_child(process, **limits)

        started = time.monotonic()
        with (
            patch.object(windows_relay, "_WRITE_TIMEOUT_S", 1.5),
            patch.object(windows_relay, "_start_child", recorded),
        ):
            code = self.launch(request=request)
        elapsed = time.monotonic() - started
        self.assertEqual(code, 1)
        self.assertGreaterEqual(elapsed, 1.5)
        self.assertLess(elapsed, 15.0)
        [worker] = started_children
        self.assertIsNotNone(worker.poll(), "the worker is still running")
        self.assert_no_leftovers()

    def test_a_failure_between_creating_and_resuming_a_child_leaves_no_process(self) -> None:
        self.configure(
            worker={"steps": [{"op": "terminal", "body": {"ok": True}}, {"op": "exit", "code": 0}]}
        )
        self.reset_observations()
        with patch.object(psutil.Process, "resume", side_effect=OSError("injected resume failure")):
            with self.assertRaises(native_launcher_backend.NativeLauncherBackendError) as caught:
                self.launch()
        self.assertEqual(caught.exception.code, "windows_launcher_create_failed")
        self.assertEqual(self._observations("worker"), [])
        self.assert_no_leftovers()

    # ------------------------------------------------------------ lifecycle child

    def test_lifecycle_child_failures_become_the_broker_failure(self) -> None:
        status = self.lifecycle_frame("status", run_id=None)
        cases: dict[str, dict[str, object]] = {
            "non_canonical_json": {"raw": _b16(b'{"ok": true, "a": 1}')},
            "not_an_object": {"raw": _b16(b"[1,2,3]")},
            "not_json": {"raw": _b16(b"not json")},
            "too_large": {"raw": _b16(b"{" + b" " * 70_000 + b"}")},
            "empty_output_with_error_exit": {"raw": _b16(b""), "exit": 2},
        }
        for label, config in cases.items():
            with self.subTest(label=label):
                self.configure(
                    worker={
                        "steps": [
                            {"op": "send", "frame": _b16(status)},
                            {"op": "terminal", "body": {"ok": False}},
                            {"op": "exit", "code": 0},
                        ]
                    },
                    lifecycle=config,
                )
                self.launch()
                responses = self._responses()
                self.assertEqual(json.loads(responses[0]), {"error": "broker_child_failed", "ok": False})
                self.assert_no_leftovers()

    def test_a_lifecycle_reader_that_never_starts_still_closes_the_child_streams(self) -> None:
        status = self.lifecycle_frame("status", run_id=None)
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(status)},
                    {"op": "terminal", "body": {"ok": False}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        spawned: list[subprocess.Popen[bytes]] = []
        real_spawn = windows_relay._spawn_lifecycle_child

        def capture_spawn(bundle, *, temp, secrets_env):
            child = real_spawn(bundle, temp=temp, secrets_env=secrets_env)
            spawned.append(child)
            return child

        def refuse_start(_reader) -> None:
            raise RuntimeError("can't start new thread")

        with patch.object(
            windows_relay, "_spawn_lifecycle_child", side_effect=capture_spawn
        ), patch.object(windows_relay._OutputReader, "start", refuse_start):
            code = self.launch()
        self.assertEqual(code, 0)
        responses = self._responses()
        self.assertEqual(json.loads(responses[0]), {"error": "broker_child_failed", "ok": False})
        self.assertEqual(len(spawned), 1)
        self.assertTrue(spawned[0].stdin.closed, "lifecycle stdin left open")
        self.assertTrue(spawned[0].stdout.closed, "lifecycle stdout left open")
        self.assert_no_leftovers()

    def test_a_lifecycle_child_that_overruns_its_deadline_is_killed(self) -> None:
        status = self.lifecycle_frame("status", run_id=None)
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(status)},
                    {"op": "terminal", "body": {"ok": False}},
                    {"op": "exit", "code": 0},
                ]
            },
            lifecycle={"sleep": 30, "response": {"ok": True}},
        )
        with patch.object(windows_relay, "_LIFECYCLE_DEFAULT_DEADLINE_S", 1.5):
            code = self.launch()
        self.assertEqual(code, 0)
        responses = self._responses()
        self.assertEqual(json.loads(responses[0]), {"error": "broker_child_failed", "ok": False})
        [child] = self._observations("lifecycle")
        self.assertFalse(_running(child["pid"]))
        self.assert_no_leftovers()

    # ------------------------------------------------------------ AddonBuilder

    def _addon_command(
        self,
        *,
        clear: bool,
        pack_only: bool,
        namespace: str = "Test",
        source: str | None = None,
        target: str | None = None,
        temp: str | None = None,
        include: str | None = None,
    ) -> str:
        command = '"%s" "%s" "%s" "-prefix=%s" "-temp=%s"' % (
            self._builder_exe(),
            source if source is not None else str(self.source),
            target if target is not None else str(self.target),
            namespace,
            temp if temp is not None else str(self.build_temp),
        )
        if not pack_only:
            command += ' "-include=%s"' % include
        if clear:
            command += " -clear"
        if pack_only:
            command += " -packonly"
        return command

    def _builder_exe(self) -> str:
        tools = self.root / "steam" / "steamapps" / "common" / "DayZ Tools"
        return str(tools / "Bin" / "AddonBuilder" / "AddonBuilder.exe")

    def _run_addon(self, **frame_overrides: object) -> tuple[int, list[str]]:
        frame = self.addon_frame(**frame_overrides)
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True, "exit_code": 0}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        code = self.launch(
            request=self.bootstrap({"build": True}),
            build=(str(self.target), str(self.build_temp)),
        )
        return code, self._responses()

    def _addon_observations(self) -> list[dict[str, object]]:
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(self.build_temp.glob("addon-observed-*.json"))
        ]

    def test_addon_builder_command_line_in_the_four_flag_combinations(self) -> None:
        for clear in (False, True):
            for pack_only in (False, True):
                with self.subTest(clear=clear, pack_only=pack_only):
                    self.prepare_addon_build()
                    code, responses = self._run_addon(clear=clear, pack_only=pack_only)
                    self.assertEqual(code, 0)
                    [observed] = self._addon_observations()
                    include = None
                    if not pack_only:
                        include = str(
                            Path(observed["cwd"]) / build_native_launcher.ADDONBUILDER_INCLUDE_NAME
                        )
                    self.assertEqual(
                        observed["command_line"],
                        self._addon_command(clear=clear, pack_only=pack_only, include=include),
                    )
                    self.assertEqual(
                        set(observed["env"]), {"SYSTEMROOT", "TEMP", "TMP"}
                    )
                    self.assertEqual(observed["env"]["TEMP"], observed["cwd"])
                    self.assertTrue(Path(observed["cwd"]).name.startswith("dayz-mcp-native-"))
                    self.assertNotIn("--lifecycle-child", observed["argv"])
                    self.assertEqual(
                        sorted(observed["flags"]),
                        sorted(
                            (["-clear"] if clear else []) + (["-packonly"] if pack_only else [])
                        ),
                    )
                    if pack_only:
                        self.assertIsNone(observed["include"])
                    else:
                        self.assertEqual(
                            observed["include"]["length"],
                            len(build_native_launcher.ADDONBUILDER_INCLUDE_BYTES),
                        )
                        self.assertEqual(
                            observed["include"]["sha256"],
                            hashlib.sha256(build_native_launcher.ADDONBUILDER_INCLUDE_BYTES).hexdigest(),
                        )
                        self.assertEqual(Path(observed["include"]["path"]).parent, Path(observed["cwd"]))
                    self.assertEqual(
                        json.loads(responses[0]),
                        {"exit_code": 0, "ok": True, "pbo_size": len(b"PBO" * 4)},
                    )
                    self.assert_no_leftovers()
                    for path in self.build_temp.glob("addon-*.json"):
                        path.unlink()
                    for path in self.target.glob("*.pbo"):
                        path.unlink()

    def test_addon_builder_publishes_only_the_build_paths_the_frame_names(self) -> None:
        self.prepare_addon_build()
        other_target = self.root / "elsewhere" / "@Test" / "Addons"
        other_target.mkdir(parents=True)
        cases = {
            "other_target": {"target": str(other_target)},
            "other_temp": {"temp": str(self.root / "elsewhere-temp")},
            "other_prefix": {"prefix": "Other"},
        }
        for label, overrides in cases.items():
            with self.subTest(label=label):
                code, responses = self._run_addon(**overrides)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(responses[0]), {"error": "broker_child_failed", "ok": False})
                self.assertEqual(self._addon_observations(), [])
                self.assert_no_leftovers()

    def test_addon_builder_namespace_from_the_marker_or_the_prefix(self) -> None:
        cases: dict[str, tuple[dict[str, object], bytes | None, bool]] = {
            "no_marker_matches_folder": ({}, None, True),
            "marker_matches_folder": ({}, b"Test\n", True),
            "marker_mismatch_is_refused": ({}, b"Other\n", False),
            "marker_mismatch_pack_only_builds": ({"pack_only": True}, b"Other\n", True),
            "multi_segment_marker_is_refused": ({}, b"Test\\Sub\n", False),
        }
        for label, (frame_overrides, marker, accepted) in cases.items():
            with self.subTest(label=label):
                self.prepare_addon_build(marker=marker)
                pack_only = bool(frame_overrides.get("pack_only", False))
                code, responses = self._run_addon(**frame_overrides)
                self.assertEqual(code, 0)
                if accepted:
                    expected_namespace = "Test" if marker is None else marker.decode("utf-8").strip()
                    [observed] = self._addon_observations()
                    include = (
                        None
                        if pack_only
                        else str(
                            Path(observed["cwd"]) / build_native_launcher.ADDONBUILDER_INCLUDE_NAME
                        )
                    )
                    self.assertEqual(
                        observed["command_line"],
                        self._addon_command(
                            clear=False,
                            pack_only=pack_only,
                            namespace=expected_namespace,
                            include=include,
                        ),
                    )
                    self.assertEqual(
                        json.loads(responses[0]),
                        {"exit_code": 0, "ok": True, "pbo_size": 12},
                    )
                else:
                    self.assertEqual(
                        json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
                    )
                    self.assertEqual(self._addon_observations(), [])
                self.assert_no_leftovers()
                for path in self.build_temp.glob("addon-*.json"):
                    path.unlink()
                for path in self.build_temp.glob("*.pbo"):
                    path.unlink()
                for path in self.target.glob("*.pbo"):
                    path.unlink()

    def test_addon_builder_is_found_from_the_bundle_game_directory_without_env_or_registry(self) -> None:
        common = self.root / "library-two" / "steamapps" / "common"
        dayz = common / "DayZ"
        dayz.mkdir(parents=True)
        tools = common / "DayZ Tools"
        self._install_fake_addon_program(tools)
        document = self._runtime_document(dayz)
        from dayz_mcp import dayz_test_worker

        dayz_test_worker.worker_runtime_from_document(
            document, "TestMod", str(self.root / "dev")
        )
        self.bundle = windows_launcher.VerifiedWindowsBundle(
            sealed_policies=(),
            manifest_sha256="0" * 64,
            app_sha256="AB" * 32,
            root=self.bundle_root,
            host_source=_FAKE_HOST.encode("utf-8"),
            worker_runtime_document=document,
        )
        self.prepare_addon_build()
        os.environ.pop("DAYZ_TOOLS_PATH", None)
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        nowhere = self.root / "not-installed"
        with (
            patch.object(dayz_tools_paths, "read_registry_string", return_value=None),
            patch.multiple(
                dayz_tools_paths,
                DEFAULT_TOOLS_ROOT=nowhere / "tools",
                DEFAULT_STEAM_ROOT=nowhere / "steam",
                DEFAULT_DAYZ_ROOT=nowhere / "dayz",
            ),
        ):
            code = self.launch(
                request=self.bootstrap({"build": True}),
                build=(str(self.target), str(self.build_temp)),
            )
        self.assertEqual(code, 0)
        responses = self._responses()
        self.assertEqual(
            json.loads(responses[0]),
            {"exit_code": 0, "ok": True, "pbo_size": len(b"PBO" * 4)},
        )
        self.assert_no_leftovers()

    def test_addon_builder_missing_program_is_a_failed_build_with_a_stderr_line(self) -> None:
        self.prepare_addon_build()
        outputs: list[tuple[str, bytes]] = []
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": False}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        empty_tools = self.root / "empty-tools"
        empty_tools.mkdir()
        with patch.object(dayz_tools_paths, "tools_root_candidates", return_value=[empty_tools]):
            code = self.launch(
                request=self.bootstrap({"build": True}),
                build=(str(self.target), str(self.build_temp)),
                output_sink=lambda channel, chunk: outputs.append((channel, chunk)),
            )
        self.assertEqual(code, 0)
        responses = self._responses()
        self.assertEqual(json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0})
        stderr = b"".join(chunk for channel, chunk in outputs if channel == "stderr")
        lines = stderr.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1, stderr)
        self.assertIn("DayZ Tools", lines[0])
        self.assertIn("DAYZ_TOOLS_PATH", lines[0])
        from dayz_mcp import build_report

        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_ADDON_BUILDER_MISSING)
        self.assertIn("DAYZ_TOOLS_PATH", build_report.remediation(report))
        self.assertEqual(self._addon_observations(), [])
        self.assert_no_leftovers()

    def test_addon_builder_pbo_missing_empty_unchanged_or_failed(self) -> None:
        # The program creates a fresh PBO: success.
        self.prepare_addon_build(behavior={"pbo": "create", "size": 5})
        code, responses = self._run_addon()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(responses[0]), {"exit_code": 0, "ok": True, "pbo_size": 15})
        self.assert_no_leftovers()

        # The program leaves the PBO empty: failed build, output on stderr.
        self.prepare_addon_build(behavior={"pbo": "empty", "output": "ADDON_OUTPUT_MARKER\n"})
        outputs: list[tuple[str, bytes]] = []
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        code = self.launch(
            request=self.bootstrap({"build": True}),
            build=(str(self.target), str(self.build_temp)),
            output_sink=lambda channel, chunk: outputs.append((channel, chunk)),
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(self._responses()[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        stderr = b"".join(chunk for channel, chunk in outputs if channel == "stderr")
        from dayz_mcp import build_report

        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(list(report.errors), ["ADDON_OUTPUT_MARKER"])
        self.assertIn("named no error", build_report.remediation(report))
        self.assertIn(b"ADDON_OUTPUT_MARKER", stderr)
        self.assert_no_leftovers()
        for path in self.build_temp.glob("addon-*.json"):
            path.unlink()

        # The PBO that already exists is not changed by the program: failed build.
        self.prepare_addon_build(behavior={"pbo": "unchanged"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        code, responses = self._run_addon()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0})
        self.assert_no_leftovers()
        for path in self.build_temp.glob("addon-*.json"):
            path.unlink()
        pbo.unlink()

        # An existing invalid PBO (empty) refuses the frame before any process.
        self.prepare_addon_build(behavior={"pbo": "create"})
        (self.target / "Test.pbo").write_bytes(b"")
        code, responses = self._run_addon()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(responses[0]), {"error": "broker_child_failed", "ok": False})
        self.assertEqual(self._addon_observations(), [])
        self.assert_no_leftovers()
        (self.target / "Test.pbo").unlink()

        # A nonzero exit code of the program with its output on stderr.
        output = "A" * 20_000 + "TAIL_MARKER"
        self.prepare_addon_build(behavior={"pbo": "create", "exit": 2, "output": output})
        outputs.clear()
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        code = self.launch(
            request=self.bootstrap({"build": True}),
            build=(str(self.target), str(self.build_temp)),
            output_sink=lambda channel, chunk: outputs.append((channel, chunk)),
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(self._responses()[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        stderr = b"".join(chunk for channel, chunk in outputs if channel == "stderr")
        from dayz_mcp import build_report

        self.assertLessEqual(len(stderr), build_report.MAX_BLOCK_BYTES)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(list(report.errors), ["A" * build_report.MAX_LINE_CHARS])
        self.assertNotIn(b"TAIL_MARKER", stderr)

    def _launch_addon_with_output(
        self,
        *,
        terminal_body: dict[str, object] | None = None,
        request: bytes | None = None,
        frame_overrides: dict[str, object] | None = None,
    ) -> tuple[int, list[tuple[str, bytes]], list[str]]:
        outputs: list[tuple[str, bytes]] = []
        frame = self.addon_frame(**(frame_overrides or {}))
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": terminal_body or {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        code = self.launch(
            request=self.bootstrap({"build": True}) if request is None else request,
            build=(str(self.target), str(self.build_temp)),
            output_sink=lambda channel, chunk: outputs.append((channel, chunk)),
        )
        return code, outputs, self._responses()

    @staticmethod
    def _stderr_of(outputs: list[tuple[str, bytes]]) -> bytes:
        return b"".join(chunk for channel, chunk in outputs if channel == "stderr")

    def test_addon_builder_broken_config_becomes_a_build_report_block(self) -> None:
        from dayz_mcp import build_report

        log = (
            "[2026-12-25 08:46:24,770] [INFO ]:  - Converting cfg \"C:\\dev\\MyMod\\config.cpp\"\n"
            "[2026-12-25 08:46:24,798] [ERROR]: CfgConvert returned error. Canceling... [result]=1\n"
            "[2026-12-25 08:46:24,798] [ERROR]: Process ended with non-zero code. Exit code: 1\n"
            "log4net:WARN Exception while rendering format [!> File C:\\dev\\MyMod\\config.cpp, line 32]\n"
            "[2026-12-25 08:46:24,799] [ERROR]: <log4net.Error>Exception during StringFormat: "
            "Error in the application. <format>!> File C:\\dev\\MyMod\\config.cpp, line 32: "
            "'/Rota.': '{' encountered instead of '='</format><args>{}</args></log4net.Error>\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> Config : some input after EndOfFile.\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> Error reading config file 'C:\\dev\\MyMod\\config.cpp'\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> \n"
            "[2026-12-25 08:46:24,805] [ERROR]: Build failed\n"
        )
        # The stand-in exits 0 and writes no .pbo, as AddonBuilder does on failure.
        self.prepare_addon_build(behavior={"pbo": "unchanged", "output": log})
        code, outputs, responses = self._launch_addon_with_output(terminal_body={"ok": False})
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        stderr = self._stderr_of(outputs)
        self.assertLessEqual(len(stderr), build_report.MAX_BLOCK_BYTES)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        self.assertEqual(
            list(report.errors),
            [
                "File C:\\dev\\MyMod\\config.cpp, line 32: '/Rota.': '{' encountered instead of '='",
                "Config : some input after EndOfFile.",
                "Error reading config file 'C:\\dev\\MyMod\\config.cpp'",
            ],
        )
        self.assertIn("config.cpp", build_report.remediation(report))
        self.assertIn("line 32", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_a_staged_build_error_names_the_projects_source(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "unchanged"})
        staged = self.root / "stage" / "dayz-mcp-build-17gvki_c" / "Test"
        staged.mkdir(parents=True)
        for name in ("__main__.py", "addon.json"):
            shutil.copyfile(self.source / name, staged / name)
        self.source = staged
        project = self.root / "projects" / "Test"
        log = (
            "[2026-12-25 08:46:24,799] [ERROR]: <log4net.Error>Exception during StringFormat: "
            f"bad <format>!> File {staged}\\config.cpp, line 5: "
            "'/CfgPatches/Test.units': 'w' encountered instead of ';'</format>"
            "<args>{}</args></log4net.Error>\n"
            f"[2026-12-25 08:46:24,805] [ERROR]: !> Error reading config file '{staged}\\config.cpp'\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> Build failed\n"
        )
        (staged / "addon.json").write_text(
            json.dumps({"pbo": "unchanged", "pbo_name": "Test", "output": log}),
            encoding="utf-8",
        )
        request = self.bootstrap({"build": True, "source": str(project)})
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}, request=request
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        stderr = self._stderr_of(outputs)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        self.assertTrue(
            report.errors[0].startswith(f"File {project}\\config.cpp, line 5:"),
            report.errors,
        )
        self.assertIn(f"'{project}\\config.cpp'", report.errors[1])
        self.assertIn(str(project) + "\\config.cpp", build_report.remediation(report))
        self.assertIn("line 5", build_report.remediation(report))
        self.assertNotIn("dayz-mcp-build-17gvki_c", " ".join(report.errors))
        self.assertNotIn("dayz-mcp-build-17gvki_c", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_a_source_folder_named_differently_from_the_mod_blocks_the_build(self) -> None:
        from dayz_mcp import build_report

        mod = "OtroMod"
        folder = "mi-mod de prueba"
        self.prepare_addon_build(
            prefix=mod,
            leaf=folder,
            behavior={"pbo": "create", "pbo_name": folder},
        )
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False},
            frame_overrides={"pack_only": True, "prefix": mod},
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        self.assertEqual(self._addon_observations(), [])
        self.assertEqual(list(self.target.glob("*.pbo")), [])
        stderr = self._stderr_of(outputs)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_FOLDER_NAME)
        self.assertEqual(list(report.errors), [str(self.source), mod])
        text = build_report.remediation(report)
        self.assertIn(str(self.source), text)
        self.assertIn(f"--project-mod {mod}", text)
        new_folder = self.source.parent / mod
        self.assertIn(f'--project-source "{new_folder}"', text)
        self.assertIn("repeat the call", text)
        self.assert_no_leftovers()

    def test_a_source_folder_with_another_case_still_builds(self) -> None:
        self.prepare_addon_build(prefix="Test", leaf="test")
        code, responses = self._run_addon()
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 0, "ok": True, "pbo_size": 12}
        )
        [observed] = self._addon_observations()
        self.assertEqual(observed["prefix"], "Test")
        command_line = str(observed["command_line"])
        self.assertIn(str(self.source), command_line)
        self.assertEqual(Path(command_line.split('"')[3]).name, "test")
        self.assert_no_leftovers()

    def test_a_staged_source_folder_mismatch_names_the_projects_folder(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(prefix="Test", leaf="mi-mod", marker=b"mi-mod\n")
        staged = self.root / "stage" / "dayz-mcp-build-17gvki_c" / "mi-mod"
        staged.mkdir(parents=True)
        for name in ("__main__.py", "addon.json", "$PBOPREFIX$"):
            shutil.copyfile(self.source / name, staged / name)
        (staged / "addon.json").write_text(
            json.dumps({"pbo": "create", "pbo_name": "mi-mod"}),
            encoding="utf-8",
        )
        self.source = staged
        project = self.root / "projects" / "mi-mod"
        request = self.bootstrap({"build": True, "source": str(project)})
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}, request=request
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        self.assertEqual(self._addon_observations(), [])
        self.assertEqual(list(self.target.glob("*.pbo")), [])
        stderr = self._stderr_of(outputs)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_FOLDER_NAME)
        self.assertEqual(list(report.errors), [str(project), "Test"])
        text = build_report.remediation(report)
        self.assertIn(str(project), text)
        self.assertNotIn("dayz-mcp-build-17gvki_c", text)
        self.assertIn("--project-mod Test", text)
        self.assert_no_leftovers()

    def _hold_pbo_open(
        self, path: Path, share_mode: int, access: int = 0x80000000
    ) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.CreateFileW(
            str(path), access, share_mode, None, 3, 0x80, None
        )
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        self.addCleanup(kernel32.CloseHandle, handle)

    def test_a_pbo_held_with_delete_access_is_reported_as_locked(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        self._hold_pbo_open(pbo, 7, access=0x00010000)
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
        )
        self.assertEqual(self._addon_observations(), [])
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, str(pbo))
        self.assertIn("Windows error 32", report.errors[0])
        self.assertIn("dayz_test_stop", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_a_pbo_held_without_sharing_is_reported_as_locked(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        self._hold_pbo_open(pbo, 0)
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
        )
        self.assertEqual(self._addon_observations(), [])
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, str(pbo))
        self.assertTrue(report.errors)
        self.assertIn(str(pbo), report.errors[0])
        self.assertIn("Windows error 32", report.errors[0])
        self.assertIn(str(pbo), build_report.remediation(report))
        self.assertIn("dayz_test_stop", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_a_pbo_a_game_holds_for_reading_is_a_copy_failure(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "unchanged"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        log = (
            "[2026-12-25 08:46:23,983] [INFO ]: Copying PBO. "
            f"[source]=C:\\dev\\MyMod\\temp\\Test.pbo, [dest]={pbo}\n"
            "[2026-12-25 08:46:23,987] [ERROR]: Build failed\n"
        )
        (self.source / "addon.json").write_text(
            json.dumps({"pbo": "unchanged", "pbo_name": "Test", "output": log}),
            encoding="utf-8",
        )
        self._hold_pbo_open(pbo, 1)
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        self.assertEqual(len(self._addon_observations()), 1)
        self.assertEqual(pbo.read_bytes(), b"EXISTING-PBO")
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, str(pbo))
        self.assertIn("dayz_test_stop", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_an_empty_pbo_in_place_is_named_and_told_to_delete(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"")
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
        )
        self.assertEqual(self._addon_observations(), [])
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertEqual(len(report.errors), 1)
        self.assertIn(str(pbo), report.errors[0])
        self.assertIn("0 bytes", report.errors[0])
        self.assertIn("delete", report.errors[0])
        self.assertIn("repeat", report.errors[0])
        remedy = build_report.remediation(report)
        self.assertIn("the packer did not run", remedy)
        self.assertIn("the reason is in build_errors", remedy)
        self.assert_no_leftovers()

    def test_a_pbo_with_another_hard_link_is_named_and_told_to_delete(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        os.link(pbo, self.root / "another-name.bin")
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
        )
        self.assertEqual(self._addon_observations(), [])
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertIn(str(pbo), report.errors[0])
        self.assertIn("2 hard links", report.errors[0])
        self.assertIn("delete", report.errors[0])
        self.assertIn("repeat", report.errors[0])
        remedy = build_report.remediation(report)
        self.assertIn("the packer did not run", remedy)
        self.assertIn("repeat the call", remedy)
        self.assert_no_leftovers()

    def test_a_pbo_that_cannot_be_read_says_the_windows_error(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        with (
            patch.object(windows_relay, "_pbo_open_winerror", return_value=5, create=True),
            patch.object(windows_relay, "_pbo_snapshot", return_value=None),
        ):
            code, outputs, responses = self._launch_addon_with_output(
                terminal_body={"ok": False}
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
        )
        self.assertEqual(self._addon_observations(), [])
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertIn(str(pbo), report.errors[0])
        self.assertIn("could not be read", report.errors[0])
        self.assertIn("access is denied", report.errors[0])
        self.assertIn("Windows error 5", report.errors[0])
        remedy = build_report.remediation(report)
        self.assertIn("the packer did not run", remedy)
        self.assertIn("the reason is in build_errors", remedy)
        self.assertNotIn("dayz_test_stop", remedy)
        self.assert_no_leftovers()

    def test_a_folder_named_like_the_pbo_is_not_an_access_denied_file(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.mkdir()
        code, outputs, responses = self._launch_addon_with_output(
            terminal_body={"ok": False}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"error": "broker_child_failed", "ok": False}
        )
        self.assertEqual(self._addon_observations(), [])
        rest, report = build_report.decode(self._stderr_of(outputs))
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertEqual(len(report.errors), 1)
        self.assertIn(str(pbo), report.errors[0])
        self.assertIn("is not a regular file", report.errors[0])
        self.assertNotIn("access is denied", report.errors[0])
        self.assertIn("the packer did not run", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_a_locked_pbo_that_lstat_cannot_read_is_still_a_locked_pbo(self) -> None:
        from dayz_mcp import build_report

        pbo = self.root / "Test.pbo"
        with (
            patch.object(
                windows_relay.os, "lstat", side_effect=PermissionError(13, "denied")
            ),
            patch.object(windows_relay, "_pbo_open_winerror", return_value=32),
        ):
            report = windows_relay._snapshot_failure_report(pbo, ())
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, str(pbo))
        self.assertIn("Windows error 32", report.errors[0])

    def test_the_snapshot_failures_that_never_ran_the_packer_carry_its_reason(self) -> None:
        from dayz_mcp import build_report

        pbo = self.root / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        report = windows_relay._snapshot_failure_report(pbo, ())
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertIn("changed while the build was reading it", report.errors[0])
        self.assertEqual(
            build_report.remediation(report), build_report.PACKER_NOT_RUN_REMEDIATION
        )
        with patch.object(
            windows_relay.os, "lstat", side_effect=PermissionError(13, "denied")
        ):
            report = windows_relay._snapshot_failure_report(pbo, ())
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertIn("could not be checked", report.errors[0])
        self.assertIn("denied", report.errors[0])
        self.assertIn("the packer did not run", build_report.remediation(report))

    def _direct_addon_request(self) -> windows_relay._AddonRequest:
        class _Pin:
            def close(self) -> None:
                pass

        self.prepare_addon_build(prefix="Test")
        assert (
            self.source is not None
            and self.target is not None
            and self.build_temp is not None
        )
        return windows_relay._AddonRequest(
            clear=False,
            pack_only=True,
            prefix="Test",
            source=str(self.source),
            target=str(self.target),
            temp=str(self.build_temp),
            namespace="Test",
            pin=_Pin(),
        )

    def _assert_packer_not_run_failure(self, request: windows_relay._AddonRequest) -> None:
        from dayz_mcp import build_report

        with patch.object(
            windows_relay,
            "_find_addon_builder",
            return_value=str(self.root / "AddonBuilder.exe"),
        ):
            with self.assertRaises(windows_relay._BuildReportedFailure) as caught:
                windows_relay._run_addon_builder(
                    request,
                    temp=str(self.build_temp),
                    cancel_signal=threading.Event(),
                    output_sink=None,
                )
        report = caught.exception.report
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertIn("AddonBuilder could not be started", report.errors[0])
        self.assertIn("the packer did not run", build_report.remediation(report))

    def test_a_build_whose_log_cannot_be_opened_reports_that_the_packer_never_ran(self) -> None:
        request = self._direct_addon_request()
        assert self.build_temp is not None
        (self.build_temp / "addonbuilder.log").mkdir()
        self._assert_packer_not_run_failure(request)

    def test_a_build_whose_child_cannot_be_started_reports_that_the_packer_never_ran(self) -> None:
        class _Child:
            def wait(self, timeout: float | None = None) -> int:
                return 0

        request = self._direct_addon_request()
        with patch.object(
            windows_relay, "_spawn_addon_builder", return_value=_Child()
        ), patch.object(
            windows_relay,
            "_start_child",
            side_effect=native_launcher_backend.NativeLauncherBackendError(
                "backend_broken"
            ),
        ):
            self._assert_packer_not_run_failure(request)

    def test_no_build_failure_from_an_exception_goes_without_a_report(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "create"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        cases = [
            (
                "prepare raises",
                patch.object(
                    windows_relay,
                    "_prepare_addon_request",
                    side_effect=RuntimeError("the marker cannot be read"),
                ),
                "the marker cannot be read",
            ),
            (
                "run raises an OSError",
                patch.object(
                    windows_relay,
                    "_run_addon_builder",
                    side_effect=OSError(13, "Permission denied"),
                ),
                "Permission denied",
            ),
            (
                "run raises a launcher code",
                patch.object(
                    windows_relay,
                    "_run_addon_builder",
                    side_effect=native_launcher_backend.NativeLauncherBackendError(
                        "backend_broken"
                    ),
                ),
                "backend_broken",
            ),
            (
                "AddonBuilder cannot be started",
                patch.object(
                    windows_relay,
                    "_spawn_addon_builder",
                    side_effect=OSError(193, "not a valid Win32 application"),
                ),
                "AddonBuilder could not be started",
            ),
        ]
        for label, patcher, expected in cases:
            with self.subTest(label=label):
                with patcher:
                    code, outputs, responses = self._launch_addon_with_output(
                        terminal_body={"ok": False}
                    )
                self.assertEqual(code, 0, label)
                response = json.loads(responses[0])
                self.assertIs(response.get("ok"), False, label)
                rest, report = build_report.decode(self._stderr_of(outputs))
                self.assertEqual(rest, b"", label)
                self.assertIsNotNone(report, label)
                assert report is not None
                self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN, label)
                self.assertTrue(report.errors, label)
                self.assertIn(expected, report.errors[0], label)
                remedy = build_report.remediation(report)
                self.assertIn("the packer did not run", remedy, label)
                self.assertIn("the reason is in build_errors", remedy, label)
                self.assert_no_leftovers()

    def test_a_cancelled_build_failure_leaves_no_report_on_stderr(self) -> None:
        from dayz_mcp import build_report

        class _Child:
            def wait(self, timeout: float | None = None) -> int:
                return 1

        class _Job:
            def close(self) -> None:
                pass

        real_basename = windows_relay.ntpath.basename

        def run(
            *,
            cancel: bool,
            exe_missing: bool = False,
            folder_mismatch: bool = False,
            exit_code: int = 1,
        ) -> tuple[bytes, bytes]:
            request = self._direct_addon_request()
            assert self.target is not None and self.build_temp is not None
            pbo = self.target / "Test.pbo"
            pbo.write_bytes(b"EXISTING-PBO")
            signal = threading.Event()
            outputs: list[tuple[str, bytes]] = []
            triggered = {"done": False}

            def wait_addon_builder(*args: object) -> int:
                if cancel:
                    signal.set()
                return exit_code

            def basename(path: str) -> str:
                if (
                    folder_mismatch
                    and not triggered["done"]
                    and path == request.source.rstrip("\\/")
                ):
                    triggered["done"] = True
                    if cancel:
                        signal.set()
                    return "Other"
                return real_basename(path)

            if cancel and exe_missing:
                signal.set()
            with (
                patch.object(
                    windows_relay,
                    "_find_addon_builder",
                    return_value=None
                    if exe_missing
                    else str(self.root / "AddonBuilder.exe"),
                ),
                patch.object(windows_relay, "_spawn_addon_builder", return_value=_Child()),
                patch.object(windows_relay, "_start_child", return_value=_Job()),
                patch.object(
                    windows_relay, "_wait_addon_builder", side_effect=wait_addon_builder
                ),
                patch.object(windows_relay.ntpath, "basename", side_effect=basename),
            ):
                response = windows_relay._run_addon_builder(
                    request,
                    temp=str(self.build_temp),
                    cancel_signal=signal,
                    output_sink=lambda channel, chunk: outputs.append((channel, chunk)),
                )
            self.assertEqual(response, windows_relay._addon_response(False))
            self.assertEqual(pbo.read_bytes(), b"EXISTING-PBO")
            stderr = b"".join(chunk for channel, chunk in outputs if channel == "stderr")
            stdout = b"".join(chunk for channel, chunk in outputs if channel == "stdout")
            return stderr, stdout

        failure_cases = (
            ("exit_error", 1, False),
            ("unchanged_pbo", 0, False),
            ("source_folder_name", 1, True),
        )
        for label, exit_code, folder_mismatch in failure_cases:
            with self.subTest(label=label):
                stderr, stdout = run(
                    cancel=True, exit_code=exit_code, folder_mismatch=folder_mismatch
                )
                self.assertEqual(stderr, b"")
                self.assertEqual(stdout, b"")
                stderr, _ = run(
                    cancel=False, exit_code=exit_code, folder_mismatch=folder_mismatch
                )
                rest, report = build_report.decode(stderr)
                self.assertEqual(rest, b"")
                self.assertIsNotNone(report)
        with self.subTest(label="exe_missing"):
            stderr, stdout = run(cancel=True, exe_missing=True)
            self.assertEqual(stderr, b"")
            self.assertEqual(stdout, b"")
            stderr, _ = run(cancel=False, exe_missing=True)
            rest, report = build_report.decode(stderr)
            self.assertEqual(rest, b"")
            assert report is not None
            self.assertEqual(report.cause, build_report.CAUSE_ADDON_BUILDER_MISSING)

    def test_addon_builder_leaving_the_old_pbo_names_the_pbo_to_stop(self) -> None:
        from dayz_mcp import build_report

        self.prepare_addon_build(behavior={"pbo": "unchanged"})
        pbo = self.target / "Test.pbo"
        pbo.write_bytes(b"EXISTING-PBO")
        log = (
            "[2026-12-25 08:46:23,939] [INFO ]: Packing \"C:\\dev\\MyMod\\temp\\mymod\"...\n"
            "[2026-12-25 08:46:23,983] [INFO ]: Done.\n"
            "[2026-12-25 08:46:23,983] [INFO ]: Copying PBO. "
            f"[source]=C:\\dev\\MyMod\\temp\\Test.pbo, [dest]={pbo}\n"
            "[2026-12-25 08:46:23,987] [ERROR]: Build failed\n"
        )
        settings = json.dumps(
            {"pbo": "unchanged", "pbo_name": "Test", "output": log}
        )
        (self.source / "addon.json").write_text(settings, encoding="utf-8")
        code, outputs, responses = self._launch_addon_with_output(terminal_body={"ok": False})
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        self.assertEqual(pbo.read_bytes(), b"EXISTING-PBO")
        stderr = self._stderr_of(outputs)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, str(pbo))
        self.assertIn("dayz_test_stop", build_report.remediation(report))
        self.assertIn(str(pbo), build_report.remediation(report))
        pbo.unlink()
        self.assert_no_leftovers()

    def test_addon_builder_deadline_becomes_a_timeout_block(self) -> None:
        from dayz_mcp import build_report, linux_build

        self.prepare_addon_build(behavior={"pbo": "create", "sleep": 30})
        with patch.object(linux_build, "BUILD_DEADLINE_S", 0.6):
            code, outputs, responses = self._launch_addon_with_output(
                terminal_body={"ok": False}
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        stderr = self._stderr_of(outputs)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        self.assertEqual(report.cause, build_report.CAUSE_BUILD_TIMEOUT)
        self.assertEqual(report.deadline_s, 0.6)
        self.assertEqual(report.errors, ())
        self.assertIn("0.6", build_report.remediation(report))
        self.assert_no_leftovers()

    def test_the_build_report_never_carries_the_lease_token_or_the_identity(self) -> None:
        from dayz_mcp import build_report

        log = (
            f"[2026-12-25 00:00:00,000] [ERROR]: !> bad build for {LEASE} and {IDENTITY}\n"
            f"[2026-12-25 00:00:00,001] [ERROR]: !> again {IDENTITY}\n"
        )
        self.prepare_addon_build(behavior={"pbo": "unchanged", "output": log})
        code, outputs, responses = self._launch_addon_with_output(terminal_body={"ok": False})
        self.assertEqual(code, 0)
        stderr = self._stderr_of(outputs)
        self.assertNotIn(LEASE.encode("utf-8"), stderr)
        self.assertNotIn(IDENTITY.encode("utf-8"), stderr)
        rest, report = build_report.decode(stderr)
        self.assertEqual(rest, b"")
        assert report is not None
        for field in (*report.errors, build_report.remediation(report), report.pbo or ""):
            self.assertNotIn(LEASE, field)
            self.assertNotIn(IDENTITY, field)
        self.assertIn("[REDACTED]", report.errors[0])
        self.assert_no_leftovers()

    def test_addon_builder_cancel_in_the_middle_kills_the_builder(self) -> None:
        self.prepare_addon_build(behavior={"pbo": "create", "sleep": 30, "grandchild": True})
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        self.reset_observations()

        async def start_cancel(cancel: asyncio.Event) -> None:
            # The last file the builder writes: "addon-started" comes before the
            # grandchild, which a cancel at that moment can keep from starting.
            while not list(self.build_temp.glob("grandchild-*.json")):
                await asyncio.sleep(0.01)
            cancel.set()

        code = asyncio.run(
            asyncio.wait_for(
                self._launch_with_cancel(
                    start_cancel, build=(str(self.target), str(self.build_temp))
                ),
                30.0,
            )
        )
        self.assertEqual(code, 0)
        responses = self._responses()
        self.assertEqual(
            json.loads(responses[0]), {"exit_code": 1, "ok": False, "pbo_size": 0}
        )
        started = json.loads(
            next(iter(self.build_temp.glob("addon-started-*.json"))).read_text(encoding="utf-8")
        )
        grandchild = json.loads(
            next(iter(self.build_temp.glob("grandchild-*.json"))).read_text(encoding="utf-8")
        )
        for pid in (started["pid"], grandchild["pid"]):
            self.assertFalse(_running(pid), pid)
        self.assert_no_leftovers()

    def test_build_lock_byte1_is_held_during_the_build_and_free_afterwards(self) -> None:
        self.prepare_addon_build(behavior={"pbo": "create", "sleep": 1.0})
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        self.reset_observations()
        busy: dict[str, object] = {}
        target, temp = str(self.target), str(self.build_temp)

        async def probe(cancel: asyncio.Event) -> None:
            while not list(self.build_temp.glob("addon-started-*.json")):
                await asyncio.sleep(0.01)
            busy["held"] = server_cli.try_hold_supervisor_byte(target, temp, root=self.shared)
            busy["saw"] = True

        code = asyncio.run(
            asyncio.wait_for(
                self._launch_with_cancel(probe, build=(target, temp)),
                30.0,
            )
        )
        self.assertEqual(code, 0)
        self.assertTrue(busy.get("saw"))
        self.assertIsNone(busy.get("held"))
        free = server_cli.try_hold_supervisor_byte(target, temp, root=self.shared)
        self.assertIsNotNone(free)
        server_cli.release_supervisor_byte(free)
        self.assert_no_leftovers()

    def test_build_lock_byte1_busy_ends_the_launch(self) -> None:
        self.prepare_addon_build(behavior={"pbo": "create"})
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "terminal", "body": {"ok": True}},
                    {"op": "exit", "code": 0},
                ]
            }
        )
        self.install_fake_dayz_tools()
        self.reset_observations()
        held = server_cli.try_hold_supervisor_byte(
            str(self.target), str(self.build_temp), root=self.shared
        )
        self.assertIsNotNone(held)
        try:
            with self.assertRaises(native_launcher_backend.NativeLauncherBackendError) as caught:
                self.launch(
                    request=self.bootstrap({"build": True}),
                    build=(str(self.target), str(self.build_temp)),
                )
        finally:
            server_cli.release_supervisor_byte(held)
        self.assertEqual(caught.exception.code, "build_lock_byte1_busy")
        self.assertEqual(self._addon_observations(), [])
        self.assert_no_leftovers()

    # ------------------------------------------------------------ relay killed

    def test_killing_the_relay_process_kills_its_worker_and_the_addon_tree(self) -> None:
        self.prepare_addon_build(
            behavior={"pbo": "create", "sleep": 30, "grandchild": True}
        )
        self.install_fake_dayz_tools()
        frame = self.addon_frame()
        self.configure(
            worker={
                "steps": [
                    {"op": "send", "frame": _b16(frame)},
                    {"op": "sleep", "seconds": 30},
                ]
            }
        )
        self.reset_observations()
        runner = self.root / "relay_runner.py"
        runner.write_text(
            "import asyncio, base64, json, sys\n"
            "from pathlib import Path\n"
            "from dayz_mcp import windows_launcher, windows_relay, native_launcher_backend\n"
            "arguments = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
            "windows_launcher.WindowsOpenedLauncher.revalidate = lambda self: None\n"
            "opened = windows_launcher.WindowsOpenedLauncher('dayz-test-v1', Path(arguments['bundle']))\n"
            "bundle = windows_launcher.VerifiedWindowsBundle(\n"
            "    sealed_policies=(), manifest_sha256='0' * 64, app_sha256='AB' * 32,\n"
            "    root=Path(arguments['bundle']), host_source=Path(arguments['host']).read_bytes())\n"
            "request = base64.b64decode(arguments['request'])\n"
            "native_launcher_backend.publish_supervisor_build_paths(arguments['target'], arguments['temp'])\n"
            "async def main():\n"
            "    cancel = asyncio.Event()\n"
            "    return await windows_relay.launch_registered_windows(\n"
            "        opened, verified_bundle=bundle, identity_json=arguments['identity'],\n"
            "        lease_token=arguments['lease'], daemon_policy_json=arguments['policy'],\n"
            "        canonical_request=request, cancel_event=cancel)\n"
            "sys.exit(asyncio.run(main()))\n",
            encoding="utf-8",
        )
        host_file = self.root / "fake_host.py"
        host_file.write_bytes(_FAKE_HOST.encode("utf-8"))
        arguments_file = self.root / "runner_arguments.json"
        arguments_file.write_text(
            json.dumps(
                {
                    "bundle": str(self.bundle_root),
                    "host": str(host_file),
                    "request": _b16(self.bootstrap({"build": True})),
                    "target": str(self.target),
                    "temp": str(self.build_temp),
                    "identity": IDENTITY,
                    "lease": LEASE,
                    "policy": POLICY,
                }
            ),
            encoding="utf-8",
        )
        environment = dict(os.environ, PYTHONPATH=str(TOOLS))
        relay = subprocess.Popen(
            [sys.executable, str(runner), str(arguments_file)],
            env=environment,
            cwd=str(self.root),
        )
        try:
            deadline = time.monotonic() + 30.0
            pids: dict[str, int] = {}
            while time.monotonic() < deadline:
                workers = self._observations("worker")
                started = list(self.build_temp.glob("addon-started-*.json"))
                grandchildren = list(self.build_temp.glob("grandchild-*.json"))
                if workers and started and grandchildren:
                    pids["worker"] = workers[0]["pid"]
                    pids["addon"] = json.loads(started[0].read_text(encoding="utf-8"))["pid"]
                    pids["grandchild"] = json.loads(
                        grandchildren[0].read_text(encoding="utf-8")
                    )["pid"]
                    break
                if relay.poll() is not None:
                    self.fail("the relay process ended before the children were observed")
                time.sleep(0.05)
            self.assertEqual(set(pids), {"worker", "addon", "grandchild"}, pids)
            for pid in pids.values():
                self.assertTrue(psutil.pid_exists(pid), pid)
            relay.kill()
            relay.wait(timeout=10)
            deadline = time.monotonic() + 10.0
            alive: list[int] = []
            while time.monotonic() < deadline:
                alive = [pid for pid in pids.values() if _running(pid)]
                if not alive:
                    break
                time.sleep(0.05)
            self.assertEqual(alive, [], pids)
        finally:
            if relay.poll() is None:
                relay.kill()
                relay.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
