"""The relay of the Python dayz-test-v1 launcher on Windows.

``windows_launcher`` opens and verifies the installed bundle; this module is its
relay, as ``linux_launcher.launch_registered_linux`` is outside Windows: it
starts the sealed worker from ``verified_bundle.host_source``, supervises its
broker frames, runs one ``--lifecycle-child`` per lifecycle frame and runs
AddonBuilder for an ``ADDON_BUILDER`` frame.

Each child is created suspended and without a window, assigned to its own job
object with kill-on-close, and only then resumed. The Python children never
start another process (the job's active-process limit is one); AddonBuilder's
job has no such limit because it starts Binarize and others. A process that
dies takes its whole tree with it. The launch's private folder is the working
directory, ``TEMP`` and ``TMP`` of every child.

The secrets travel only in the lifecycle child's environment: never in an
argument, a log, the text of an exception or ``output_sink``.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import ntpath
import os
import queue
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import msvcrt
import psutil

from dayz_mcp import build_report, linux_build, native_launcher_backend
from dayz_mcp.linux_launcher import (
    _BROKER_FAILURE,
    _CANCEL_GRACE_S,
    _EXIT_WAIT_S,
    _LIFECYCLE_DEADLINE_S,
    _LIFECYCLE_DEFAULT_DEADLINE_S,
    _MAX_MESSAGE,
    _TERMINAL_MAGIC,
    _addon_builder_payload,
    _canonical,
    _lifecycle_command,
    _write_all,
)
from dayz_mcp.native_launcher_backend import NativeLauncherBackendError
from dayz_mcp.windows_launcher import VerifiedWindowsBundle, WindowsOpenedLauncher

_WRITE_TIMEOUT_S = native_launcher_backend._REQUEST_WRITE_SECONDS
_BUILD_POLL_S = 0.2
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
CREATE_SUSPENDED = 0x00000004
_CHILD_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW | CREATE_SUSPENDED
_CHILD_EXTRA_ENV_KEYS = frozenset(
    {
        "TEMP",
        "TMP",
        "USERPROFILE",
        "DAYZ_MCP_CANCEL_HANDLE",
        "DAYZ_MCP_CLIENT_ID_JSON",
        "DAYZ_MCP_LEASE_TOKEN",
        "DAYZ_MCP_NORMAL_POLICY_JSON",
    }
)
_ADDON_BUILDER_MISSING = (
    b"AddonBuilder not found: DayZ Tools is missing or incomplete; set "
    b"DAYZ_TOOLS_PATH to the DayZ Tools folder (DAYZ_ADDON_BUILDER_DIR chooses "
    b"another AddonBuilder directory under it)\n"
)
_ADDON_LOG_NAME = "addonbuilder.log"
_GENERIC_READ = 0x80000000
_FILE_SHARE_ALL = 0x00000007
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
_SHARING_VIOLATION_CODES = (32, 33)

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
]
_kernel32.SetInformationJobObject.restype = wintypes.BOOL
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE


# ---------------------------------------------------------------- child builders


def _child_argv(bundle: VerifiedWindowsBundle, *, lifecycle: bool) -> list[str]:
    """The host command line: ``-I -S -c <host source> --bundle ...``."""
    interpreter = getattr(sys, "_base_executable", "") or sys.executable
    site_packages = Path(psutil.__file__).resolve().parent.parent
    argv = [
        interpreter,
        "-I",
        "-S",
        "-c",
        bundle.host_source.decode("utf-8"),
        "--bundle",
        str(bundle.root),
        "--app-sha256",
        bundle.app_sha256,
        "--site-packages",
        str(site_packages),
    ]
    if lifecycle:
        argv.append("--lifecycle-child")
    return argv


def _child_environment(extra: dict[str, str]) -> dict[str, str]:
    if not set(extra) <= _CHILD_EXTRA_ENV_KEYS:
        raise ValueError("child_environment_extra_key")
    env = {"SystemRoot": os.environ["SystemRoot"]}
    env.update(extra)
    return env


def _worker_startupinfo(handle: int) -> subprocess.STARTUPINFO:
    """Only the cancel pipe's read end is added to the inherited handles."""
    info = subprocess.STARTUPINFO()
    info.lpAttributeList = {"handle_list": [handle]}
    return info


def _addon_argv(
    exe: str,
    source: str,
    target: str,
    namespace: str,
    build_temp: str,
    include_path: str | None,
    clear: bool,
    pack_only: bool,
) -> str:
    """BuildAddonCommand from launcher.cpp, composed as one command line."""
    values = [exe, source, target, namespace, build_temp]
    if not pack_only:
        values.append(include_path or "")
    if any(
        character == '"' or character < " "
        for value in values
        for character in value
    ):
        raise ValueError("addon_builder_command_invalid")
    command = f'"{exe}" "{source}" "{target}" "-prefix={namespace}" "-temp={build_temp}"'
    if not pack_only:
        command += f' "-include={include_path}"'
    if clear:
        command += " -clear"
    if pack_only:
        command += " -packonly"
    return command


def _spawn_worker(
    bundle: VerifiedWindowsBundle, *, temp: str, cancel_handle: int
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _child_argv(bundle, lifecycle=False),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_child_environment(
            {"TEMP": temp, "TMP": temp, "DAYZ_MCP_CANCEL_HANDLE": str(cancel_handle)}
        ),
        close_fds=True,
        cwd=temp,
        creationflags=_CHILD_CREATION_FLAGS,
        startupinfo=_worker_startupinfo(cancel_handle),
    )


def _spawn_lifecycle_child(
    bundle: VerifiedWindowsBundle, *, temp: str, secrets_env: dict[str, str]
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _child_argv(bundle, lifecycle=True),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_child_environment(secrets_env),
        close_fds=True,
        cwd=temp,
        creationflags=_CHILD_CREATION_FLAGS,
    )


def _spawn_addon_builder(
    exe: str,
    source: str,
    target: str,
    namespace: str,
    build_temp: str,
    include_path: str | None,
    clear: bool,
    pack_only: bool,
    temp: str,
    stream: object,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _addon_argv(exe, source, target, namespace, build_temp, include_path, clear, pack_only),
        executable=exe,
        stdin=subprocess.DEVNULL,
        stdout=stream,
        stderr=subprocess.STDOUT,
        env=_child_environment({"TEMP": temp, "TMP": temp}),
        close_fds=True,
        cwd=temp,
        creationflags=_CHILD_CREATION_FLAGS,
    )


# ---------------------------------------------------------------- jobs


class ChildJob:
    """Kill-on-close job object for one child and its whole tree."""

    def __init__(self, process: subprocess.Popen[bytes], *, active_process_limit: int | None) -> None:
        self.handle = 0
        raw = _kernel32.CreateJobObjectW(None, None)
        if not raw:
            raise NativeLauncherBackendError("windows_launcher_job_failed")
        self.handle = int(raw)
        limits = native_launcher_backend.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if active_process_limit is not None:
            flags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            limits.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        limits.BasicLimitInformation.LimitFlags = flags
        if not _kernel32.SetInformationJobObject(
            wintypes.HANDLE(self.handle),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ) or not _kernel32.AssignProcessToJobObject(
            wintypes.HANDLE(self.handle), wintypes.HANDLE(int(process._handle))
        ):
            self.close()
            raise NativeLauncherBackendError("windows_launcher_job_failed")

    def close(self) -> None:
        if self.handle:
            _kernel32.CloseHandle(wintypes.HANDLE(self.handle))
            self.handle = 0


def _resume_process(process: subprocess.Popen[bytes]) -> None:
    psutil.Process(process.pid).resume()


def _kill_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=_EXIT_WAIT_S)
    except subprocess.TimeoutExpired:
        pass


def _reap(process: subprocess.Popen[bytes]) -> int:
    try:
        return process.wait(timeout=_EXIT_WAIT_S)
    except subprocess.TimeoutExpired:
        _kill_process(process)
        try:
            return process.wait(timeout=_EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            return 1


def _start_child(process: subprocess.Popen[bytes], *, active_process_limit: int | None) -> ChildJob:
    """Assign the suspended child to its job and resume it; kill it on any failure."""
    job: ChildJob | None = None
    try:
        job = ChildJob(process, active_process_limit=active_process_limit)
        _resume_process(process)
    except BaseException as error:
        if job is not None:
            job.close()
        _kill_process(process)
        if isinstance(error, NativeLauncherBackendError):
            raise
        raise NativeLauncherBackendError("windows_launcher_create_failed") from error
    return job


# ---------------------------------------------------------------- pipes


def _bounded_write(descriptor: int, data: bytes, job: ChildJob) -> bool:
    """Write all of ``data``; a child that does not take it in time is broken."""
    done = threading.Event()
    result = [False]

    def write() -> None:
        try:
            _write_all(descriptor, data)
        except OSError:
            result[0] = False
        else:
            result[0] = True
        finally:
            done.set()

    thread = threading.Thread(target=write, name="dayz-windows-relay-write", daemon=True)
    thread.start()
    if done.wait(_WRITE_TIMEOUT_S):
        thread.join()
        return result[0]
    job.close()
    thread.join(timeout=_WRITE_TIMEOUT_S)
    return False


def _read_exact_fd(descriptor: int, size: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_worker_frames(descriptor: int, frames: queue.Queue) -> None:
    """One thread for the worker's stdout: four-byte length frames into a queue."""
    try:
        while True:
            header = _read_exact_fd(descriptor, 4)
            if header is None:
                frames.put(("closed", 0))
                return
            size = struct.unpack("<I", header)[0]
            if not 4 <= size <= _MAX_MESSAGE:
                frames.put(("bad_size", size))
                return
            message = _read_exact_fd(descriptor, size)
            if message is None:
                frames.put(("closed", 0))
                return
            frames.put(("frame", message))
    except OSError:
        frames.put(("closed", 0))


def _drain_stderr(stream: object, output_sink: Callable[[str, bytes], None] | None) -> None:
    kept = 0
    try:
        while True:
            chunk = stream.read1(4096)
            if not chunk:
                break
            if output_sink is not None and kept < _MAX_MESSAGE:
                piece = chunk[: _MAX_MESSAGE - kept]
                output_sink("stderr", piece)
                kept += len(piece)
    except (OSError, ValueError):
        pass


class _OutputReader:
    """Read a child's stdout to EOF on its own thread, up to ``limit`` bytes."""

    def __init__(self, descriptor: int, limit: int) -> None:
        self.data = bytearray()
        self.overflow = False
        self._descriptor = descriptor
        self._limit = limit
        self._done = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="dayz-windows-relay-output", daemon=True
        )

    def start(self) -> None:
        self.thread.start()

    def wait(self, timeout: float) -> bool:
        return self._done.wait(timeout)

    def join(self) -> None:
        self.thread.join()

    def _run(self) -> None:
        try:
            while True:
                chunk = os.read(self._descriptor, 65_536)
                if not chunk:
                    break
                if len(self.data) + len(chunk) > self._limit:
                    self.overflow = True
                    break
                self.data.extend(chunk)
        except OSError:
            pass
        finally:
            self._done.set()


# ---------------------------------------------------------------- lifecycle child


def _run_lifecycle_child(
    bundle: VerifiedWindowsBundle,
    frame: bytes,
    command: str,
    secrets_env: dict[str, str],
    temp: str,
) -> bytes:
    deadline = time.monotonic() + _LIFECYCLE_DEADLINE_S.get(
        command, _LIFECYCLE_DEFAULT_DEADLINE_S
    )
    child = _spawn_lifecycle_child(bundle, temp=temp, secrets_env=secrets_env)
    job: ChildJob | None = None
    reader: _OutputReader | None = None
    raw = b""
    try:
        job = _start_child(child, active_process_limit=1)
        if child.stdin is None or child.stdout is None:
            raise NativeLauncherBackendError("windows_launcher_create_failed")
        output_reader = _OutputReader(child.stdout.fileno(), _MAX_MESSAGE)
        output_reader.start()
        reader = output_reader
        if not _bounded_write(child.stdin.fileno(), frame, job):
            raise NativeLauncherBackendError("lifecycle_child_write_failed")
        try:
            child.stdin.close()
        except OSError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not reader.wait(remaining):
            raise NativeLauncherBackendError("lifecycle_child_timeout")
        if reader.overflow:
            raise NativeLauncherBackendError("lifecycle_child_output_too_large")
        try:
            child.wait(timeout=max(deadline - time.monotonic(), 0.1))
        except subprocess.TimeoutExpired:
            raise NativeLauncherBackendError("lifecycle_child_timeout") from None
        raw = bytes(reader.data)
    finally:
        if job is not None:
            job.close()
        _reap(child)
        if reader is not None:
            reader.join()
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    value = json.loads(raw.decode("utf-8"))
    if type(value) is not dict or _canonical(value) != raw:
        raise NativeLauncherBackendError("lifecycle_response_invalid")
    return raw


# ---------------------------------------------------------------- AddonBuilder


@dataclass
class _AddonRequest:
    clear: bool
    pack_only: bool
    prefix: str
    source: str
    target: str
    temp: str
    namespace: str
    pin: object


def _prepare_addon_request(
    payload: dict[str, object], build_paths: tuple[str, str] | None
) -> _AddonRequest | None:
    """Check an ADDON_BUILDER frame against the published build; None refuses it."""
    from dayz_mcp import dayz_test_worker

    if build_paths is None:
        return None
    published_target, published_temp = build_paths
    clear = payload.get("clear")
    pack_only = payload.get("pack_only")
    prefix = payload.get("prefix")
    source = payload.get("source")
    target = payload.get("target")
    folder = payload.get("temp")
    if (
        type(clear) is not bool
        or type(pack_only) is not bool
        or type(prefix) is not str
        or type(source) is not str
        or type(target) is not str
        or type(folder) is not str
    ):
        return None
    if (
        target.casefold() != published_target.casefold()
        or folder.casefold() != published_temp.casefold()
    ):
        return None
    suffix = "\\@" + prefix.casefold() + "\\addons"
    if len(target) <= len(suffix) or not target.casefold().endswith(suffix):
        return None
    pin = dayz_test_worker._PrefixPin()
    try:
        namespace = dayz_test_worker._read_pbo_namespace(source, prefix, pin)
        if not pack_only and not dayz_test_worker._binarize_namespace_matches(namespace, source):
            raise ValueError("addon_namespace_mismatch")
    except Exception:
        pin.close()
        return None
    return _AddonRequest(
        clear=clear,
        pack_only=pack_only,
        prefix=prefix,
        source=source,
        target=target,
        temp=folder,
        namespace=namespace,
        pin=pin,
    )


def _find_addon_builder(
    environ: dict[str, str] | None = None,
    game_directories: tuple[str, ...] | list[str] | None = None,
) -> str | None:
    from dayz_mcp import dayz_tools_paths

    candidates = list(dayz_tools_paths.tools_root_candidates(environ))
    for game_directory in game_directories or ():
        if type(game_directory) is not str or not game_directory:
            continue
        parent = Path(game_directory).parent
        if parent.name.casefold() == "common":
            candidates.append(parent / "DayZ Tools")
    for candidate in candidates:
        try:
            parts = dayz_tools_paths.resolve_addon_builder_dir(environ, tools_root=candidate)
        except ValueError:
            continue
        exe = candidate.joinpath(*parts, dayz_tools_paths.ADDON_BUILDER_EXE_NAME)
        if exe.is_file():
            return str(exe)
    return None


def _bundle_game_directories(bundle: VerifiedWindowsBundle) -> tuple[str, ...]:
    """The ``game_directory`` of each project in the verified bundle's runtime document."""
    document = bundle.worker_runtime_document
    if not isinstance(document, dict):
        return ()
    projects = document.get("projects")
    if not isinstance(projects, list):
        return ()
    directories: list[str] = []
    for project in projects:
        if isinstance(project, dict):
            directory = project.get("game_directory")
            if type(directory) is str and directory:
                directories.append(directory)
    return tuple(directories)


def _bundle_default_sources(bundle: VerifiedWindowsBundle) -> dict[str, str]:
    """Each project's ``default_source``, by mod, from the bundle's sealed policies."""
    sources: dict[str, str] = {}
    for sealed in getattr(bundle, "sealed_policies", ()) or ():
        policy = getattr(sealed, "policy", None)
        mod = getattr(policy, "mod", None)
        default_source = getattr(policy, "default_source", None)
        if (
            isinstance(mod, str)
            and mod
            and isinstance(default_source, str)
            and default_source
        ):
            sources[mod.casefold()] = default_source
    return sources


def _source_is_subfolder(source: str, default_source: str | None) -> bool:
    """True when ``source`` is a folder inside the project's own, not the project's."""
    if not default_source:
        return False
    try:
        inner = ntpath.normcase(ntpath.normpath(source))
        root = ntpath.normcase(ntpath.normpath(default_source))
        if inner == root:
            return False
        return ntpath.commonpath((inner, root)) == root
    except (TypeError, ValueError):
        return False


def _pbo_snapshot(path: Path, *, allow_missing: bool) -> dict[str, object] | None:
    """CapturePboSnapshot: identity, times, size and hash of a regular file."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return {"exists": False} if allow_missing else None
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or info.st_size <= 0
    ):
        return None
    try:
        descriptor = os.open(
            path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
        )
    except OSError:
        return None
    digest = hashlib.sha256()
    try:
        opened = os.fstat(descriptor)
        if (
            opened.st_dev != info.st_dev
            or opened.st_ino != info.st_ino
            or opened.st_size != info.st_size
            or opened.st_nlink != 1
            or getattr(opened, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return None
        while True:
            chunk = os.read(descriptor, 1_048_576)
            if not chunk:
                break
            digest.update(chunk)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return {
        "exists": True,
        "device": info.st_dev,
        "file_id": info.st_ino,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
        "size": info.st_size,
        "sha256": digest.hexdigest(),
    }


def _pbo_snapshot_changed(before: dict[str, object], after: dict[str, object] | None) -> bool:
    if after is None or not after.get("exists"):
        return False
    if not before.get("exists"):
        return True
    return any(
        before[key] != after[key]
        for key in ("device", "file_id", "mtime_ns", "ctime_ns", "size", "sha256")
    )


def _addon_response(ok: bool, size: int = 0) -> bytes:
    return _canonical(
        {"exit_code": 0 if ok else 1, "ok": ok, "pbo_size": size if ok else 0}
    )


class _BuildReportedFailure(Exception):
    """A failed build whose report is already known: there is no log to parse."""

    def __init__(self, report: build_report.BuildReport) -> None:
        super().__init__(report.cause)
        self.report = report


def _pbo_open_winerror(path: Path) -> int | None:
    """The Windows error that keeps a file from being opened to read."""
    handle = _kernel32.CreateFileW(
        str(path),
        _GENERIC_READ,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        return ctypes.get_last_error() or None
    _kernel32.CloseHandle(handle)
    return None


def _pbo_file_state(info: os.stat_result) -> str | None:
    if getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return "is a link, not a regular file"
    if not stat.S_ISREG(info.st_mode):
        return "is not a regular file"
    if info.st_nlink != 1:
        return f"has {info.st_nlink} hard links, not one"
    if info.st_size <= 0:
        return "is empty (0 bytes)"
    return None


def _snapshot_failure_report(
    pbo: Path, secrets: tuple[str, ...]
) -> build_report.BuildReport:
    """Why an existing packed file cannot be taken as the snapshot of a build."""
    failure: OSError | None = None
    try:
        info = os.lstat(pbo)
    except OSError as error:
        failure = error
    else:
        state = _pbo_file_state(info)
        if state is not None:
            return build_report.packer_not_run_report(
                f'the packed file "{pbo}" {state}: delete it and repeat the call',
                secrets=secrets,
            )
    # Opening comes after the state: a folder in its place opens as error 5.
    error = _pbo_open_winerror(pbo)
    if error in _SHARING_VIOLATION_CODES:
        return build_report.pbo_copy_locked_report(
            str(pbo),
            f'the packed file "{pbo}" is open in another program '
            f"(Windows error {error})",
            secrets=secrets,
        )
    if error is not None:
        reason = "access is denied" if error == 5 else "it cannot be opened"
        return build_report.packer_not_run_report(
            f'the packed file "{pbo}" could not be read: {reason} '
            f"(Windows error {error})",
            secrets=secrets,
        )
    if failure is not None:
        return build_report.packer_not_run_report(
            f'the packed file "{pbo}" could not be checked: {failure}',
            secrets=secrets,
        )
    return build_report.packer_not_run_report(
        f'the packed file "{pbo}" changed while the build was reading it: '
        "repeat the call",
        secrets=secrets,
    )


def _emit_addon_failure(
    log_path: Path,
    output_sink: Callable[[str, bytes], None] | None,
    pbo: Path,
    secrets: tuple[str, ...] = (),
    *,
    staged_source: str | None = None,
    source: str | None = None,
) -> None:
    """Publish the packer's errors as one build report block, not its log."""
    if output_sink is None:
        return
    try:
        raw = log_path.read_bytes()
    except OSError:
        raw = b""
    report = build_report.addon_builder_report(
        raw,
        pbo=str(pbo),
        secrets=secrets,
        staged_source=staged_source,
        source=source,
    )
    output_sink("stderr", build_report.encode(report))


def _request_source(canonical_request: bytes) -> str | None:
    """The project's own source folder, as the canonical request names it."""
    try:
        body = native_launcher_backend._decode_supervisor_request_body(canonical_request)
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    source = body.get("source")
    return source if isinstance(source, str) and source else None


def _failure_detail(failure: BaseException) -> str:
    if isinstance(failure, NativeLauncherBackendError):
        return failure.code or str(failure)
    return str(failure).strip() or type(failure).__name__


def _broker_build_failure(
    failure: BaseException,
    output_sink: Callable[[str, bytes], None] | None,
    secrets: tuple[str, ...],
    *,
    cancelled: bool,
) -> bytes:
    """The one answer for a build that raised: its block, then the failure."""
    report = getattr(failure, "report", None)
    if not isinstance(report, build_report.BuildReport):
        report = build_report.packer_not_run_report(
            f"AddonBuilder could not be started: {_failure_detail(failure)}",
            secrets=secrets,
        )
    if not cancelled and output_sink is not None:
        output_sink("stderr", build_report.encode(report))
    return _BROKER_FAILURE


def _wait_addon_builder(
    child: subprocess.Popen[bytes], job: ChildJob, cancel_signal: threading.Event
) -> int | None:
    deadline = time.monotonic() + linux_build.BUILD_DEADLINE_S
    while True:
        if cancel_signal.is_set():
            job.close()
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            job.close()
            return None
        try:
            return child.wait(timeout=min(_BUILD_POLL_S, left))
        except subprocess.TimeoutExpired:
            continue


def _run_addon_builder(
    request: _AddonRequest,
    *,
    temp: str,
    cancel_signal: threading.Event,
    output_sink: Callable[[str, bytes], None] | None,
    secrets: tuple[str, ...] = (),
    game_directories: tuple[str, ...] = (),
    project_source: str | None = None,
    project_default_sources: dict[str, str] | None = None,
) -> bytes:
    try:
        exe = _find_addon_builder(game_directories=game_directories)
        if exe is None:
            if output_sink is not None:
                output_sink(
                    "stderr",
                    build_report.encode(
                        build_report.missing_report(
                            _ADDON_BUILDER_MISSING.decode("utf-8").strip()
                        )
                    ),
                )
            return _addon_response(False)
        if cancel_signal.is_set():
            return _addon_response(False)
        # AddonBuilder names the .pbo after its source folder, which may be the
        # staged copy (same last name); a mismatch would leave a stray .pbo.
        folder = ntpath.basename(request.source.rstrip("\\/"))
        if folder.casefold() != request.prefix.casefold():
            if output_sink is not None:
                shown = project_source or request.source
                default_source = (project_default_sources or {}).get(
                    request.prefix.casefold()
                )
                output_sink(
                    "stderr",
                    build_report.encode(
                        build_report.source_folder_name_report(
                            shown,
                            request.prefix,
                            subfolder=_source_is_subfolder(shown, default_source),
                            secrets=secrets,
                        )
                    ),
                )
            return _addon_response(False)
        pbo = Path(request.target) / f"{request.prefix}.pbo"
        before = _pbo_snapshot(pbo, allow_missing=True)
        if before is None:
            raise _BuildReportedFailure(_snapshot_failure_report(pbo, secrets))
        include_path: str | None = None
        if not request.pack_only:
            import build_native_launcher

            include_path = str(Path(temp) / build_native_launcher.ADDONBUILDER_INCLUDE_NAME)
            Path(include_path).write_bytes(build_native_launcher.ADDONBUILDER_INCLUDE_BYTES)
        log_path = Path(temp) / _ADDON_LOG_NAME
        try:
            stream = open(log_path, "wb")
        except OSError as failure:
            raise _BuildReportedFailure(
                build_report.packer_not_run_report(
                    f"AddonBuilder could not be started: {failure}", secrets=secrets
                )
            ) from failure
        with stream:
            try:
                child = _spawn_addon_builder(
                    exe,
                    request.source,
                    request.target,
                    request.namespace,
                    request.temp,
                    include_path,
                    request.clear,
                    request.pack_only,
                    temp,
                    stream,
                )
            except Exception as failure:
                raise _BuildReportedFailure(
                    build_report.packer_not_run_report(
                        f"AddonBuilder could not be started: {failure}", secrets=secrets
                    )
                ) from failure
            job: ChildJob | None = None
            try:
                try:
                    job = _start_child(child, active_process_limit=None)
                except NativeLauncherBackendError as failure:
                    raise _BuildReportedFailure(
                        build_report.packer_not_run_report(
                            f"AddonBuilder could not be started: "
                            f"{failure.code or failure}",
                            secrets=secrets,
                        )
                    ) from failure
                code = _wait_addon_builder(child, job, cancel_signal)
            finally:
                if job is not None:
                    job.close()
                _reap(child)
        if code is None:
            # Cancel stays as it was and leaves no text; the deadline names itself.
            if not cancel_signal.is_set() and output_sink is not None:
                output_sink(
                    "stderr",
                    build_report.encode(
                        build_report.timeout_report(linux_build.BUILD_DEADLINE_S)
                    ),
                )
            return _addon_response(False)
        if code != 0:
            _emit_addon_failure(
                log_path,
                output_sink,
                pbo,
                secrets,
                staged_source=request.source,
                source=project_source,
            )
            return _addon_response(False)
        after = _pbo_snapshot(pbo, allow_missing=False)
        if after is None or not _pbo_snapshot_changed(before, after):
            _emit_addon_failure(
                log_path,
                output_sink,
                pbo,
                secrets,
                staged_source=request.source,
                source=project_source,
            )
            return _addon_response(False)
        return _addon_response(True, int(after["size"]))
    finally:
        request.pin.close()


# ---------------------------------------------------------------- supervisor


def _supervise_in_temp(
    bundle: VerifiedWindowsBundle,
    *,
    temp: str,
    canonical_request: bytes,
    secrets_env: dict[str, str],
    cancel_signal: threading.Event,
    output_sink: Callable[[str, bytes], None] | None,
    build_paths: tuple[str, str] | None,
) -> int:
    report: Callable[[str, bytes], None] | None = None
    if output_sink is not None:
        output_lock = threading.Lock()
        target_sink = output_sink

        # stderr is emitted by the drain thread while this thread reports
        # AddonBuilder failures; the sink behind the relay is not reentrant.
        def _send(channel: str, chunk: bytes) -> None:
            with output_lock:
                target_sink(channel, chunk)

        report = _send
    build_secrets = tuple(
        value
        for key, value in secrets_env.items()
        if key in ("DAYZ_MCP_LEASE_TOKEN", "DAYZ_MCP_CLIENT_ID_JSON") and value
    )
    project_source = _request_source(canonical_request)
    project_default_sources = _bundle_default_sources(bundle)
    cancel_read, cancel_write = os.pipe()
    worker: subprocess.Popen[bytes] | None = None
    job: ChildJob | None = None
    threads: list[threading.Thread] = []
    supervisor_byte: list[int] | None = None
    cancel_deadline: float | None = None
    terminal: bytes | None = None
    try:
        handle = msvcrt.get_osfhandle(cancel_read)
        os.set_handle_inheritable(handle, True)
        worker = _spawn_worker(bundle, temp=temp, cancel_handle=handle)
        os.close(cancel_read)
        cancel_read = -1
        job = _start_child(worker, active_process_limit=1)
        assert worker.stdin is not None and worker.stdout is not None and worker.stderr is not None
        frames: queue.Queue = queue.Queue()
        stdout_thread = threading.Thread(
            target=_read_worker_frames,
            args=(worker.stdout.fileno(), frames),
            name="dayz-windows-relay-stdout",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_drain_stderr,
            args=(worker.stderr, report),
            name="dayz-windows-relay-stderr",
            daemon=True,
        )
        stdout_thread.start()
        threads.append(stdout_thread)
        stderr_thread.start()
        threads.append(stderr_thread)
        to_worker = worker.stdin.fileno()

        def note_cancel() -> bool:
            """Start the grace on the first cancel; True once that grace is spent."""
            nonlocal cancel_deadline, cancel_write
            if cancel_signal.is_set() and cancel_deadline is None:
                cancel_deadline = time.monotonic() + _CANCEL_GRACE_S
                if cancel_write >= 0:
                    os.close(cancel_write)
                    cancel_write = -1
            return cancel_deadline is not None and time.monotonic() >= cancel_deadline

        written = _bounded_write(to_worker, canonical_request, job)
        while written:
            if note_cancel():
                break
            timeout = 0.1
            if cancel_deadline is not None:
                left = cancel_deadline - time.monotonic()
                if left <= 0:
                    break
                timeout = min(timeout, left)
            try:
                kind, value = frames.get(timeout=timeout)
            except queue.Empty:
                continue
            if kind != "frame":
                break
            note_cancel()  # it may have arrived during that wait
            message = value
            if message.startswith(_TERMINAL_MAGIC):
                terminal = message[len(_TERMINAL_MAGIC) :]
                break
            response = _BROKER_FAILURE
            try:
                command = _lifecycle_command(message)
            except Exception:
                command = None
            if command is not None:
                # After a cancel only the cleanup stop still reaches the daemon.
                if cancel_deadline is None or command == "stop":
                    lifecycle_env = dict(secrets_env)
                    lifecycle_env["TEMP"] = temp
                    lifecycle_env["TMP"] = temp
                    lifecycle_env["USERPROFILE"] = str(Path.home().resolve(strict=True))
                    try:
                        response = _run_lifecycle_child(
                            bundle, message, command, lifecycle_env, temp
                        )
                    except Exception:
                        response = _BROKER_FAILURE
            elif cancel_deadline is None:
                try:
                    addon_payload = _addon_builder_payload(message)
                except Exception:
                    addon_payload = None
                if addon_payload is not None:
                    prepared: _AddonRequest | None = None
                    holding_byte = False
                    try:
                        prepared = _prepare_addon_request(addon_payload, build_paths)
                        if prepared is not None:
                            holding_byte = True
                            if supervisor_byte is None:
                                held = native_launcher_backend._supervisor_build_byte(
                                    canonical_request, build_paths=build_paths
                                )
                                if held is None:
                                    raise NativeLauncherBackendError("build_lock_byte1_busy")
                                if held:
                                    supervisor_byte = held
                            holding_byte = False
                            response = _run_addon_builder(
                                prepared,
                                temp=temp,
                                cancel_signal=cancel_signal,
                                output_sink=report,
                                secrets=build_secrets,
                                game_directories=_bundle_game_directories(bundle),
                                project_source=project_source,
                                project_default_sources=project_default_sources,
                            )
                    except Exception as failure:
                        if prepared is not None:
                            prepared.pin.close()
                        if holding_byte:
                            raise
                        response = _broker_build_failure(
                            failure,
                            report,
                            build_secrets,
                            cancelled=cancel_signal.is_set(),
                        )
                    except BaseException:
                        if prepared is not None:
                            prepared.pin.close()
                        raise
            note_cancel()
            if not _bounded_write(
                to_worker, struct.pack("<I", len(response)) + response, job
            ):
                break
        try:
            worker.stdin.close()
        except OSError:
            pass
        try:
            code = worker.wait(timeout=_EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            job.close()
            _kill_process(worker)
            code = 1
            terminal = None
        if terminal is None or not terminal:
            return (int(code) & 0xFF) or 1
        if report is not None:
            report("stdout", terminal)
        return int(code) & 0xFF
    finally:
        if job is not None:
            job.close()
        if worker is not None:
            _reap(worker)
        for thread in threads:
            thread.join()
        if worker is not None:
            for stream in (worker.stdin, worker.stdout, worker.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        for descriptor in (cancel_read, cancel_write):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        if supervisor_byte is not None:
            from dayz_mcp.server_cli import release_supervisor_byte

            release_supervisor_byte(supervisor_byte)
            supervisor_byte = None


def _supervise_worker(
    bundle: VerifiedWindowsBundle,
    *,
    canonical_request: bytes,
    secrets_env: dict[str, str],
    cancel_signal: threading.Event,
    output_sink: Callable[[str, bytes], None] | None,
    build_paths: tuple[str, str] | None,
) -> int:
    owner = tempfile.TemporaryDirectory(prefix="dayz-mcp-native-")
    try:
        try:
            temp = str(Path(owner.name).resolve(strict=True))
        except OSError as error:
            raise NativeLauncherBackendError("windows_launcher_create_failed") from error
        return _supervise_in_temp(
            bundle,
            temp=temp,
            canonical_request=canonical_request,
            secrets_env=secrets_env,
            cancel_signal=cancel_signal,
            output_sink=output_sink,
            build_paths=build_paths,
        )
    finally:
        try:
            owner.cleanup()
        except OSError:
            pass


async def launch_registered_windows(
    opened_launcher: object,
    *,
    verified_bundle: object,
    identity_json: str,
    lease_token: str,
    daemon_policy_json: str,
    canonical_request: bytes,
    cancel_event: asyncio.Event,
    output_sink: Callable[[str, bytes], None] | None = None,
) -> int:
    """``native_launcher_backend.launch_registered_native`` for the Windows bundle."""
    if (
        type(opened_launcher) is not WindowsOpenedLauncher
        or type(verified_bundle) is not VerifiedWindowsBundle
        or verified_bundle._closed
        or not isinstance(cancel_event, asyncio.Event)
        or not isinstance(canonical_request, bytes)
        or len(canonical_request) > _MAX_MESSAGE
        or not isinstance(lease_token, str)
        or not lease_token
        or not isinstance(identity_json, str)
        or not isinstance(daemon_policy_json, str)
        or (output_sink is not None and not callable(output_sink))
        or lease_token.encode("utf-8") in canonical_request
        or identity_json.encode("utf-8") in canonical_request
    ):
        raise NativeLauncherBackendError("invalid_windows_launcher_runtime")
    opened_launcher.revalidate()
    secrets_env = {
        "DAYZ_MCP_CLIENT_ID_JSON": identity_json,
        "DAYZ_MCP_LEASE_TOKEN": lease_token,
        "DAYZ_MCP_NORMAL_POLICY_JSON": daemon_policy_json,
    }
    cancel_signal = threading.Event()
    # ContextVar values do not cross Thread; the transaction publishes them on this task.
    published_build_paths = native_launcher_backend._SUPERVISOR_BUILD_PATHS.get()
    loop = asyncio.get_running_loop()
    task = loop.run_in_executor(
        None,
        lambda: _supervise_worker(
            verified_bundle,
            canonical_request=canonical_request,
            secrets_env=secrets_env,
            cancel_signal=cancel_signal,
            output_sink=output_sink,
            build_paths=published_build_paths,
        ),
    )
    watcher = asyncio.ensure_future(cancel_event.wait())
    delayed_cancel: asyncio.CancelledError | None = None
    try:
        try:
            done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                cancel_signal.set()
        except asyncio.CancelledError as error:
            delayed_cancel = error
            cancel_signal.set()
        # As launch_registered_native: a cancelled caller still waits for the
        # worker's cleanup (its stop of the run it minted), then sees the cancel.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                delayed_cancel = error
                cancel_signal.set()
        value = task.result()
    finally:
        watcher.cancel()
    if delayed_cancel is not None:
        raise delayed_cancel
    return value
