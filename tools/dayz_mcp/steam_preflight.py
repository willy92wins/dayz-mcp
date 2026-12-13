"""Fail-closed validation of Steam's registered active process.

This module is deliberately independent from launch/readiness orchestration.  Its
provider seam lets callers test the registry and process contract without
reading the local registry or enumerating real processes.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, replace
from datetime import datetime
import ntpath
import os
from pathlib import Path
import re
import subprocess
import time
from collections.abc import Callable
from typing import Protocol
from ctypes import wintypes

from dayz_mcp import wmi_host
from dayz_mcp.child_environment import whitelisted_child_environment


STEAM_SESSION_STALE = "steam_session_stale"
REMEDIATION = "restart_steam_and_wait_for_active_process_match"
# fb-20260924-011620-678b: a Steam that is not running at all is its own refusal,
# with the cause and the next step in words an agent can act on. It is named only
# on a positive read of the process list with no steam.exe in it; a host that
# cannot be read stays steam_session_stale, because unknown is not "closed".
STEAM_NOT_RUNNING = "steam_not_running"
REMEDIATION_STEAM_NOT_RUNNING = (
    "Steam is not running: no steam.exe process was found, and the DayZ client "
    "cannot start without it. Start Steam, wait until it has finished logging "
    "in, then retry dayz_test_run; or retry with auto_remediate_steam=true to "
    "let dayz-mcp start Steam before it launches the client."
)
# 296b: the early check reads the real HKCU through WMI (pywin32). Without pywin32
# it falls back to this app's virtualized copy, which may be the stale one, and the
# daemon it spawns falls back to Popen and inherits the same copy. A stale verdict
# reached that way is still a refusal, but its cause is the installation, so the
# remediation says so instead of sending the agent to restart a healthy Steam.
REAL_REGISTRY_PYWIN32_MISSING = "pywin32_missing"
REMEDIATION_PYWIN32_MISSING = (
    "pywin32 is not installed in the dayz-mcp environment, so Steam's registration "
    "could only be read through this app's private (possibly stale) registry copy. "
    "Re-run the dayz-mcp installer (requirements-mcp.txt declares pywin32), restart "
    "the MCP client, then retry dayz_test_run."
)
# 2026-10-16: an agent's own Start-Process of DayZ, from a shell inside the Claude
# app, read the app's private copy of ActiveProcess (pid 67468, a Steam gone since
# 2026-10-06) and stopped at "Unable to locate a running instance of Steam", while
# every dayz_test_run that day launched: its daemon runs outside the app and reads
# the real key (277748). Nothing told the agent its view was frozen.
# observe_app_steam_view names it; it refuses nothing.
STEAM_APP_VIEW_STALE = "steam_app_view_stale"
REMEDIATION_STEAM_APP_VIEW_STALE = (
    "The registry as this MCP client reads it does not register the running Steam "
    "that the real registry names. A key rewritten while it was read can give this "
    "warning for up to 30 seconds, as long as a reading is kept; if session_status "
    "still shows it a minute later, the likely "
    "cause is the private copy of the registry that the app the client runs in (Claude "
    "or Codex) keeps for every process it starts. A DayZ started from this app's "
    "shells reads that copy and stops at 'Unable to locate a running instance of "
    "Steam'. dayz_test_run is not affected while its daemon "
    "runs outside the app, where dayz-mcp starts it through WMI; a daemon started "
    "without WMI reads the copy too and refuses the launch. Start DayZ with "
    "dayz_test_run, or from outside the app (Steam, Explorer, or WMI's "
    "Win32_Process.Create). Never write or delete Steam's registry keys, or start "
    "Steam, from this app's shells: that is what freezes the copy. To remove the "
    "copy, see docs/INSTALL.md \"A DayZ started by hand cannot find Steam\"."
)
# How this process's view reads when Steam's key or value is not there: a
# tombstone in the app's copy hides the real key that way (LL-516).
_APP_VIEW_ABSENT = "absent"
# How it reads a pid value with no data (REG_NONE, an empty REG_BINARY), which
# winreg returns as None: a value that is not a pid, not a failed read.
_APP_VIEW_EMPTY = "empty"
_ACTIVE_PROCESS_KEY = r"Software\Valve\Steam\ActiveProcess"
_STEAM_KEY = r"Software\Valve\Steam"
_MAX_LIVE_PIDS = 8
_SHUTDOWN_WAIT_S = 15.0
_ACTIVE_WAIT_S = 20.0
_STARTUP_WAIT_S = 180.0
_STARTUP_LOG_BYTES = 128 * 1024
_STARTUP_MARKER = re.compile(
    rb"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
    rb"System startup time: [0-9]+(?:\.[0-9]+)? seconds"
)
_POLL_INTERVAL_S = 0.2
# Windows ignores CREATE_NO_WINDOW when it is combined with DETACHED_PROCESS.
# steam.exe is a GUI process, so the no-window bit would not apply anyway.
# Detaching from the caller's console is the whole intent.
_STEAM_INVOKE_FLAGS = getattr(subprocess, "DETACHED_PROCESS", 0)


@dataclass(frozen=True, slots=True)
class SteamActiveProcessSnapshot:
    """The two registry values needed to establish a Steam session."""

    pid: object
    active_user: object


@dataclass(frozen=True, slots=True)
class SteamSessionResult:
    """Closed, non-sensitive result contract exposed to future callers."""

    error_code: str | None
    steam_registered_pid: int | None
    steam_live_pids: tuple[int, ...]
    remediation: str


@dataclass(frozen=True, slots=True)
class SteamRemediationResult(SteamSessionResult):
    """Verdict and PID-repair diagnostics, separate from the evaluate contract.

    ``steam_left_down`` is true only when the restart fallback shut Steam down
    and could not bring it back. ``steam_remediation_reason`` retains the
    existing restart failure reasons; PID-repair outcomes have their own field.
    """

    steam_left_down: bool = False
    steam_remediation_reason: str | None = None
    steam_pid_repair_reason: str | None = None
    steam_previous_registered_pid: int | None = None
    steam_pid_repair_target_pid: int | None = None
    steam_pid_repair_error: str | None = None
    steam_restart_fallback: bool = False


class SteamPreflightProvider(Protocol):
    """Host operations needed to evaluate a Steam session."""

    def read_active_process(self) -> SteamActiveProcessSnapshot: ...

    def process_exists(self, pid: int) -> bool: ...

    def process_image_path(self, pid: int) -> str: ...

    def process_creation_ticks(self, pid: int) -> int:
        """Live process creation FILETIME used by admitted launch preparation."""
        ...

    def steam_process_pids(self) -> tuple[int, ...]: ...

    def steam_startup_complete(self, pid: int) -> bool:
        """Read the current process's completion marker, not an IPC guarantee."""
        ...


class WindowsSteamPreflightProvider:
    """Read Steam's ActiveProcess key, process identity and bounded startup log.

    ``real_registry`` reads the key through WMI (wmi_host.read_hkcu_dword): the user's
    real HKCU. An MCP client runs inside its app's registry virtualization (Claude
    Desktop and Codex are MSIX apps) and winreg there returns the app's private copy,
    which went stale on 2026-09-23 (pid 0 while the real key held the live Steam) and
    refused every launch. WMI failing, or the value missing there, falls back to
    winreg. Only evaluate_steam_session's default provider, the stdio check that runs
    in the MCP client, asks for it. The daemon side (steam_launch_guard,
    steam_prepare_helper, remediation, which writes through winreg) keeps winreg: it
    must judge the copy its Popen child, the DayZ client, inherits, and a daemon
    spawned through WMI already inherits the real HKCU.
    """

    _real_registry = False
    # Why the last real-registry read fell back to winreg: None when it did not,
    # REAL_REGISTRY_PYWIN32_MISSING, or "wmi_error".
    real_registry_unavailable: str | None = None

    def __init__(self, *, real_registry: bool = False) -> None:
        self._real_registry = real_registry

    def process_creation_ticks(self, pid: int) -> int:
        """FILETIME identity, checked on a live query-only process handle."""
        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess failed")
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(kernel), ctypes.byref(user),
            ):
                raise OSError(ctypes.get_last_error(), "GetProcessTimes failed")
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
                raise OSError("Steam process exited")
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            kernel32.CloseHandle(handle)

    def read_active_process(self) -> SteamActiveProcessSnapshot:
        if self._real_registry:
            self.real_registry_unavailable = None
            try:
                pid = wmi_host.read_hkcu_dword(_ACTIVE_PROCESS_KEY, "pid")
                active_user = wmi_host.read_hkcu_dword(_ACTIVE_PROCESS_KEY, "ActiveUser")
            except ImportError:
                pid = active_user = None
                self.real_registry_unavailable = REAL_REGISTRY_PYWIN32_MISSING
            except Exception:
                pid = active_user = None
                self.real_registry_unavailable = "wmi_error"
            if pid is not None and active_user is not None:
                return SteamActiveProcessSnapshot(pid=pid, active_user=active_user)
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _ACTIVE_PROCESS_KEY) as key:
            pid, _ = winreg.QueryValueEx(key, "pid")
            active_user, _ = winreg.QueryValueEx(key, "ActiveUser")
        return SteamActiveProcessSnapshot(pid=pid, active_user=active_user)

    def process_exists(self, pid: int) -> bool:
        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists.
            return False
        raise OSError(error, "OpenProcess failed")

    def process_image_path(self, pid: int) -> str:
        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            raise OSError(error, "OpenProcess failed")
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_ulong(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                error = ctypes.get_last_error()
                raise OSError(error, "QueryFullProcessImageNameW failed")
            return buffer.value
        finally:
            kernel32.CloseHandle(handle)

    def steam_process_pids(self) -> tuple[int, ...]:
        kernel32 = _kernel32()
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot failed")
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                raise OSError(ctypes.get_last_error(), "Process32FirstW failed")
            pids: list[int] = []
            while True:
                if entry.szExeFile.casefold() == "steam.exe":
                    pids.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    error = ctypes.get_last_error()
                    if error == 18:  # ERROR_NO_MORE_FILES
                        break
                    raise OSError(error, "Process32NextW failed")
            return tuple(pids)
        finally:
            kernel32.CloseHandle(snapshot)


    def steam_startup_complete(self, pid: int) -> bool:
        """Mitigation: require Steam's startup marker from this process lifetime.

        A query-only handle pins process identity across the log read. No DLL
        is loaded and no registry/process mutation is performed. Steamworks
        initialization by the actual game remains the acceptance test.
        """
        if not _is_int(pid) or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("Steam PID must be a positive DWORD")
        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess failed")
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(kernel), ctypes.byref(user),
            ):
                raise OSError(ctypes.get_last_error(), "GetProcessTimes failed")
            created_ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            started_at = (created_ticks - 116444736000000000) / 10_000_000
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                raise OSError(ctypes.get_last_error(), "QueryFullProcessImageNameW failed")
            if ntpath.basename(buffer.value).casefold() != "steam.exe":
                return False
            log_path = Path(buffer.value).parent / "logs" / "console_log.txt"
            # Ignore filesystem mtime: a still-open Steam log can contain newer
            # records. Discard a partial first/last line in the bounded tail.
            with log_path.open("rb") as stream:
                start = max(0, stream.seek(0, 2) - _STARTUP_LOG_BYTES)
                stream.seek(start)
                tail = stream.read(_STARTUP_LOG_BYTES)
            if start:
                tail = tail.partition(b"\n")[2]
            completed = _startup_marker_in_lifetime(tail, started_at, time.time())
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                raise OSError(ctypes.get_last_error(), "GetExitCodeProcess failed")
            return completed and exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)


def _startup_marker_in_lifetime(tail: bytes, started_at: float, now: float) -> bool:
    """Require a complete dated record after creation; old/future logs fail closed."""
    for line in reversed(tail.split(b"\n")[:-1]):
        match = _STARTUP_MARKER.fullmatch(line.rstrip(b"\r"))
        if match is None:
            continue
        try:
            # Steam timestamps are local wall time, with one-second precision.
            marked_at = datetime.strptime(
                match[1].decode("ascii"), "%Y-%m-%d %H:%M:%S"
            ).timestamp()
        except (ValueError, OverflowError, OSError):
            return False
        return 0 < started_at <= marked_at <= now
    return False


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _kernel32() -> ctypes.WinDLL:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4
    )
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W))
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W))
    kernel32.Process32NextW.restype = wintypes.BOOL
    return kernel32


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _stale(registered_pid: int | None, live_pids: tuple[int, ...]) -> SteamSessionResult:
    return SteamSessionResult(
        error_code=STEAM_SESSION_STALE,
        steam_registered_pid=registered_pid,
        steam_live_pids=live_pids,
        remediation=REMEDIATION,
    )


def _not_running(registered_pid: int | None) -> SteamSessionResult:
    return SteamSessionResult(
        error_code=STEAM_NOT_RUNNING,
        steam_registered_pid=registered_pid,
        steam_live_pids=(),
        remediation=REMEDIATION_STEAM_NOT_RUNNING,
    )


def is_steam_image(image_path: object) -> bool:
    """The Steam client's process image: ``steam.exe``, or off Windows also the
    native ``steam`` (``ubuntu12_32/steam``; see ``steam_linux``)."""
    if not isinstance(image_path, str):
        return False
    if ntpath.basename(image_path).casefold() == "steam.exe":
        # Windows, or a Windows-shaped value anywhere; a Linux image never is one.
        return True
    return os.name != "nt" and image_path.startswith("/") and os.path.basename(image_path) == "steam"


def default_preflight_provider(*, real_registry: bool = False) -> SteamPreflightProvider:
    """The host's provider: the Windows registry reader, or ``steam_linux``'s off Windows."""
    if os.name != "nt":
        from dayz_mcp.steam_linux import LinuxSteamPreflightProvider

        return LinuxSteamPreflightProvider()
    return WindowsSteamPreflightProvider(real_registry=real_registry)


def _registered_is_live_steam(
    provider: SteamPreflightProvider, registered_pid: int | None
) -> bool:
    """Whether the registered pid is a live steam.exe right now.

    Only used after the process list came back empty: a steam.exe that started
    between the two reads must not be reported as a closed Steam. A pid that is
    gone, reused by another program, or cannot be probed is not a live Steam.
    """
    if registered_pid is None:
        return False
    try:
        if not provider.process_exists(registered_pid):
            return False
        image_path = provider.process_image_path(registered_pid)
    except Exception:
        return False
    return is_steam_image(image_path)


def _read_stable_snapshot(provider: SteamPreflightProvider) -> SteamActiveProcessSnapshot | None:
    try:
        first = provider.read_active_process()
        second = provider.read_active_process()
    except Exception:
        return None
    if not isinstance(first, SteamActiveProcessSnapshot) or first != second:
        return None
    return first


def _all_live_pids(provider: SteamPreflightProvider) -> frozenset[int] | None:
    try:
        raw_pids = provider.steam_process_pids()
        pids = set()
        for pid in raw_pids:
            if not _is_int(pid) or pid <= 0:
                return None
            pids.add(pid)
    except Exception:
        return None
    return frozenset(pids)


def _safe_live_pids(provider: SteamPreflightProvider) -> tuple[int, ...] | None:
    pids = _all_live_pids(provider)
    return None if pids is None else tuple(sorted(pids)[:_MAX_LIVE_PIDS])


def evaluate_steam_session(
    provider: SteamPreflightProvider | None = None,
) -> SteamSessionResult:
    """Return PASS internally only for the exact registered Steam process.

    A process list that was read and holds no steam.exe, while the registered
    pid is not a live steam.exe either, fails closed as ``steam_not_running``
    (fb-20260924-011620-678b). Any other refusal, including any inability to
    obtain two identical registry snapshots, enumerate processes, or resolve
    the registered process image, fails closed as ``steam_session_stale``.

    Daemon-side callers pass a provider that reads the registry through the
    daemon's own view. The DayZ client is a Popen child of the daemon
    (ProcessLifecycle._launch) and inherits that same view, so the admission
    gate judges the copy of ActiveProcess the client will read. An app's
    registry virtualization (MSIX) can hold a different copy from the user's
    real HKCU; judging that other copy lets the gate pass while the client
    stops at Steam initialization, as on 2026-09-24.

    The default provider (``provider=None``) reads the user's real HKCU
    (``real_registry``). Its caller is the early check in dayz_test_tool, which
    runs in the MCP client process, inside that client's virtualization; the
    daemon is spawned through WMI outside it (daemon._spawn_outside_app), so the
    real HKCU is the copy the daemon's client reads, and the app's stale copy
    no longer refuses every launch. If that spawn fell back to Popen, the
    daemon-side gate still judges the inherited copy and refuses there.
    ``steam_not_running`` rests on the process list, which no registry view
    changes.

    A stale verdict reached because pywin32 is missing (the real HKCU could not
    be read) keeps its error code and carries REMEDIATION_PYWIN32_MISSING: the
    refusal stands, and its cause is named (296b).
    """

    selected_provider = (
        default_preflight_provider(real_registry=True) if provider is None else provider
    )
    result = _evaluate_with(selected_provider)
    if (
        result.error_code == STEAM_SESSION_STALE
        and getattr(selected_provider, "real_registry_unavailable", None)
        == REAL_REGISTRY_PYWIN32_MISSING
    ):
        return replace(result, remediation=REMEDIATION_PYWIN32_MISSING)
    return result


def _read_real_view(provider: SteamPreflightProvider) -> SteamActiveProcessSnapshot | None:
    """A stable snapshot of the real HKCU, or None. A real-registry provider
    that fell back to winreg read this process's own copy: the comparison
    would be with itself."""
    snapshot = _read_stable_snapshot(provider)
    if snapshot is None or getattr(provider, "real_registry_unavailable", None):
        return None
    return snapshot


def _read_app_view_pid(provider: SteamPreflightProvider) -> object:
    """The pid this process's view registers, _APP_VIEW_ABSENT when the key or
    a value is not there, _APP_VIEW_EMPTY when the pid value has no data, None
    when it cannot be read."""
    try:
        snapshot = provider.read_active_process()
    except FileNotFoundError:
        return _APP_VIEW_ABSENT
    except Exception:
        return None
    if not isinstance(snapshot, SteamActiveProcessSnapshot):
        return None
    return _APP_VIEW_EMPTY if snapshot.pid is None else snapshot.pid


def observe_app_steam_view(
    app_provider: SteamPreflightProvider | None = None,
    real_provider: SteamPreflightProvider | None = None,
) -> dict[str, object] | None:
    """This process's view of ActiveProcess against the user's real HKCU.

    Returns the steam_app_view_stale advisory when the real HKCU registers a
    running steam.exe and this process's view does not: it registers a pid that
    is gone, 0 or another program's, a value that is not a running pid, or
    nothing (the key or a value is absent). A DayZ launched from this app's
    shells will not find Steam. Running means listed in the whole process
    list as it is read. Each view is read again after the other and must read
    the same: Steam restarting writes 0, then its new pid, to the one key both
    views share when there is no copy.

    Returns None when the views agree, when the real HKCU cannot be read through
    WMI (nothing to compare against), when no running Steam is registered there
    (dayz_test_run names that itself) and on any failure: it is advice, never a
    gate.
    """
    if os.name != "nt" and app_provider is None and real_provider is None:
        # No registry virtualization outside Windows: one view, nothing to compare.
        return None
    try:
        real = (
            WindowsSteamPreflightProvider(real_registry=True)
            if real_provider is None
            else real_provider
        )
        app = WindowsSteamPreflightProvider() if app_provider is None else app_provider
        app_pid = _read_app_view_pid(app)
        real_snapshot = _read_real_view(real)
        if app_pid is None or real_snapshot is None:
            return None
        if _read_app_view_pid(app) != app_pid or _read_real_view(real) != real_snapshot:
            return None
        live_pids = _all_live_pids(real)
        real_pid = real_snapshot.pid
        # A REG_MULTI_SZ pid reads as a list, which a set cannot be asked about.
        if (
            live_pids is None
            or real_pid not in live_pids
            or (_is_int(app_pid) and app_pid in live_pids)
        ):
            return None
    except Exception:
        return None
    return {
        "code": STEAM_APP_VIEW_STALE,
        "app_view_pid": app_pid if _is_int(app_pid) else None,
        "real_pid": real_pid,
        "remediation": REMEDIATION_STEAM_APP_VIEW_STALE,
    }


def _evaluate_with(selected_provider: SteamPreflightProvider) -> SteamSessionResult:
    snapshot = _read_stable_snapshot(selected_provider)
    if snapshot is None:
        return _stale(None, ())

    registered_pid = snapshot.pid if _is_int(snapshot.pid) and snapshot.pid > 0 else None
    live_pids = _safe_live_pids(selected_provider)
    if live_pids is None:
        return _stale(registered_pid, ())
    if live_pids == () and not _registered_is_live_steam(selected_provider, registered_pid):
        return _not_running(registered_pid)
    if registered_pid is None or not _is_int(snapshot.active_user) or snapshot.active_user == 0:
        return _stale(registered_pid, live_pids)

    try:
        if not selected_provider.process_exists(registered_pid):
            return _stale(registered_pid, live_pids)
        image_path = selected_provider.process_image_path(registered_pid)
    except Exception:
        return _stale(registered_pid, live_pids)
    if not is_steam_image(image_path):
        return _stale(registered_pid, live_pids)

    return SteamSessionResult(
        error_code=None,
        steam_registered_pid=registered_pid,
        steam_live_pids=live_pids,
        remediation=REMEDIATION,
    )


class SteamRemediationHost(Protocol):
    """Mutating PID repair and Steam restart commands. Tests inject doubles."""

    def write_active_process_pid(self, pid: int) -> None: ...

    def steam_executable(self) -> str | None: ...

    def invoke_steam(self, executable: str, extra_args: tuple[str, ...]) -> None: ...

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class WindowsSteamRemediationHost:
    """Write the verified PID or launch Steam detached; never wait on the child."""

    def write_active_process_pid(self, pid: int) -> None:
        """Set only pid as REG_DWORD; the caller must verify the live Steam PID."""
        if not _is_int(pid) or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("Steam PID must be a positive DWORD")
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _ACTIVE_PROCESS_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "pid", 0, winreg.REG_DWORD, pid)

    def steam_executable(self) -> str | None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STEAM_KEY) as key:
                value, _ = winreg.QueryValueEx(key, "SteamExe")
        except OSError:
            return None
        if isinstance(value, str) and value:
            return value
        return None

    def invoke_steam(self, executable: str, extra_args: tuple[str, ...]) -> None:
        subprocess.Popen(
            [executable, *extra_args],
            close_fds=True,
            creationflags=_STEAM_INVOKE_FLAGS,
            env=whitelisted_child_environment(),
        )

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _steam_executable(
    provider: SteamPreflightProvider, host: SteamRemediationHost
) -> str | None:
    live_pids = _safe_live_pids(provider) or ()
    for pid in live_pids:
        try:
            image_path = provider.process_image_path(pid)
        except Exception:
            continue
        if (
            isinstance(image_path, str)
            and ntpath.basename(image_path).casefold() == "steam.exe"
        ):
            return image_path
    return host.steam_executable()


def _checkpoint(host: SteamRemediationHost) -> None:
    check = getattr(host, "checkpoint", None)
    if callable(check):
        check()


def _wait_until(
    host: SteamRemediationHost,
    timeout_s: float,
    predicate: Callable[[], bool],
) -> bool:
    deadline = host.monotonic() + timeout_s
    while True:
        _checkpoint(host)
        passed = predicate()
        _checkpoint(host)
        now = host.monotonic()
        if passed and now <= deadline:
            return True
        if now >= deadline:
            return False
        host.sleep(min(_POLL_INTERVAL_S, deadline - now))


def _wait_until_steam_down(
    provider: SteamPreflightProvider,
    host: SteamRemediationHost,
) -> str:
    """Distinguish down / still alive / unreadable. Never treat None as down."""

    deadline = host.monotonic() + _SHUTDOWN_WAIT_S
    while True:
        _checkpoint(host)
        live = _safe_live_pids(provider)
        if live is None:
            return "unknown"
        if live == ():
            return "down"
        now = host.monotonic()
        if now >= deadline:
            return "alive"
        host.sleep(min(_POLL_INTERVAL_S, deadline - now))


def _remediation_result(
    session: SteamSessionResult, *, steam_left_down: bool = False,
    reason: str | None = None,
) -> SteamRemediationResult:
    return SteamRemediationResult(
        error_code=STEAM_SESSION_STALE if reason is not None else session.error_code,
        steam_registered_pid=session.steam_registered_pid,
        steam_live_pids=session.steam_live_pids,
        remediation=session.remediation,
        steam_left_down=steam_left_down,
        steam_remediation_reason=reason,
    )


def _try_repair_steam_pid(
    provider: SteamPreflightProvider, host: SteamRemediationHost,
) -> SteamRemediationResult:
    """One conservative write attempt; uncertainty leaves the restart fallback."""
    snapshot = _read_stable_snapshot(provider)
    previous_pid = None
    target_pid = None
    live_pids: tuple[int, ...] = ()

    def result(
        reason: str, error: Exception | None = None,
        session: SteamSessionResult | None = None,
    ) -> SteamRemediationResult:
        verdict = _stale(previous_pid, live_pids) if session is None else session
        return replace(
            _remediation_result(verdict),
            steam_pid_repair_reason=reason,
            steam_previous_registered_pid=previous_pid,
            steam_pid_repair_target_pid=target_pid,
            steam_pid_repair_error=None if error is None else type(error).__name__,
        )

    if snapshot is None:
        return result("snapshot_unreadable_or_unstable")
    if not _is_int(snapshot.pid) or not 0 <= snapshot.pid <= 0xFFFFFFFF:
        return result("registered_pid_invalid")
    previous_pid = snapshot.pid
    if not _is_int(snapshot.active_user) or not 0 < snapshot.active_user <= 0xFFFFFFFF:
        return result("active_user_invalid")
    candidates = _safe_live_pids(provider)
    if candidates is None:
        return result("process_list_unreadable")
    live_pids = candidates
    if not candidates:
        return result("no_steam_process")
    if len(candidates) != 1:
        return result("multiple_steam_processes")
    if candidates[0] > 0xFFFFFFFF:
        return result("target_pid_invalid")
    target_pid = candidates[0]

    def target_failure() -> SteamRemediationResult | None:
        try:
            if not provider.process_exists(target_pid):
                return result("target_not_running")
            image_path = provider.process_image_path(target_pid)
        except Exception as exc:
            return result("target_probe_failed", exc)
        if not isinstance(image_path, str) or ntpath.basename(image_path).casefold() != "steam.exe":
            return result("target_not_steam")
        return None

    failure = target_failure()
    if failure is not None:
        return failure
    if _safe_live_pids(provider) != candidates:
        return result("process_list_changed")
    if _read_stable_snapshot(provider) != snapshot:
        return result("registry_changed")

    # Legacy hosts only supported a restart; preserve that contract when they
    # have not opted into the PID-repair capability (including its healthy no-op).
    writer = getattr(host, "write_active_process_pid", None)
    if not callable(writer):
        return result("writer_unavailable")

    if previous_pid == target_pid:
        session = evaluate_steam_session(provider)
        if session.error_code is None and session.steam_registered_pid == target_pid:
            return result("already_correct", session=session)
        return result("verification_failed")

    # Recheck liveness AND image immediately before mutation. These independent
    # reads cannot make process/registry changes atomic; verify again afterward.
    failure = target_failure()
    if failure is not None:
        return failure
    try:
        _checkpoint(host)
        writer(target_pid)
    except Exception as exc:
        return result("write_failed", exc)

    repaired = _read_stable_snapshot(provider)
    if repaired != SteamActiveProcessSnapshot(target_pid, snapshot.active_user):
        return result("verification_failed")
    session = evaluate_steam_session(provider)
    if session.error_code is not None or session.steam_registered_pid != target_pid:
        return result("verification_failed")
    return result("applied", session=session)


def remediate_stale_steam_session(
    provider: SteamPreflightProvider | None = None,
    host: SteamRemediationHost | None = None,
    *,
    startup_waiter: Callable | None = None,
) -> SteamRemediationResult:
    """Repair only the verified live Steam PID first, otherwise use one restart.

    The fast path needs a stable registry snapshot, a valid ActiveUser, and a
    single live steam.exe whose identity is checked before writing. An already
    correct PID is a no-op. Failure retains the bounded shutdown/silent cycle
    and its existing error reasons. Both branches then require the current
    Steam process's startup log marker within a separate bounded wait. This is
    a startup mitigation, not proof that the game can initialize Steamworks.
    Call at most once for the same launch.
    """
    selected_provider = WindowsSteamPreflightProvider() if provider is None else provider
    selected_host = WindowsSteamRemediationHost() if host is None else host
    waiter = startup_waiter or _wait_for_steam_startup
    _checkpoint(selected_host)
    # Legacy providers cannot prove even startup completion. Fail before any
    # mutation rather than silently falling back to the old registry-only gate.
    if not callable(getattr(selected_provider, "steam_startup_complete", None)):
        return _remediation_result(
            evaluate_steam_session(selected_provider), reason="startup_probe_unavailable"
        )
    repair = _try_repair_steam_pid(selected_provider, selected_host)
    if repair.error_code is None:
        return waiter(selected_provider, selected_host, repair)
    # Race guard (audit L8540 / Guillermo 2026-09-11): ActiveUser invalid while
    # steam.exe is already alive. A -shutdown/-silent cycle races another
    # bootstrap and must not run. Wait/abort with coherent identity; never
    # hand-write HKCU ActiveProcess here.
    if repair.steam_pid_repair_reason == "active_user_invalid":
        live = _safe_live_pids(selected_provider)
        if live:
            return replace(
                repair,
                steam_live_pids=live,
                steam_restart_fallback=False,
                steam_remediation_reason="active_user_invalid_live_steam",
            )
    restarted = _restart_steam_session(selected_provider, selected_host)
    restarted = replace(
        restarted,
        steam_pid_repair_reason=repair.steam_pid_repair_reason,
        steam_previous_registered_pid=repair.steam_previous_registered_pid,
        steam_pid_repair_target_pid=repair.steam_pid_repair_target_pid,
        steam_pid_repair_error=repair.steam_pid_repair_error,
        steam_restart_fallback=True,
    )
    if restarted.error_code is not None:
        return restarted
    return waiter(selected_provider, selected_host, restarted)


def _wait_for_steam_startup(
    provider: SteamPreflightProvider, host: SteamRemediationHost,
    remediated: SteamRemediationResult,
) -> SteamRemediationResult:
    """Bounded startup mitigation shared by the PID repair and restart branches."""
    expected_pid = remediated.steam_registered_pid
    last_session: SteamSessionResult = remediated
    reason = "startup_timeout"

    def startup_observed() -> bool:
        nonlocal last_session, reason
        _checkpoint(host)
        last_session = evaluate_steam_session(provider)
        if (
            last_session.error_code is not None
            or last_session.steam_registered_pid != expected_pid
            or last_session.steam_live_pids != (expected_pid,)
        ):
            reason = "startup_session_changed"
            return False
        try:
            completed = provider.steam_startup_complete(expected_pid)
        except Exception:
            reason = "startup_probe_failed"
            return False
        if type(completed) is not bool:
            reason = "startup_probe_failed"
            return False
        reason = "startup_timeout"
        if not completed:
            return False
        # The registry or process list may have changed while the log was read.
        after = evaluate_steam_session(provider)
        if after != last_session:
            last_session = after
            reason = "startup_session_changed"
            return False
        return True

    passed = _wait_until(host, _STARTUP_WAIT_S, startup_observed)
    return replace(
        remediated,
        error_code=None if passed else STEAM_SESSION_STALE,
        steam_registered_pid=last_session.steam_registered_pid,
        steam_live_pids=last_session.steam_live_pids,
        steam_remediation_reason=None if passed else reason,
    )


def _restart_steam_session(
    selected_provider: SteamPreflightProvider, selected_host: SteamRemediationHost,
) -> SteamRemediationResult:
    """Existing bounded shutdown/relaunch, including its one relaunch retry."""
    executable = _steam_executable(selected_provider, selected_host)
    if executable is None:
        return _remediation_result(
            evaluate_steam_session(selected_provider), reason="steam_executable_unavailable"
        )
    # A -shutdown aimed at a Steam that is already down does not no-op: it starts
    # one just to kill it, and the relaunch cannot begin until that detour ends.
    # Measured on a cold remediation: 8.8 s of 21.3 s. Skip it only on a positive
    # read of an empty process list; an unreadable list still takes the whole
    # cycle and keeps reporting its own reason.
    if _safe_live_pids(selected_provider) != ():
        try:
            _checkpoint(selected_host)
            selected_host.invoke_steam(executable, ("-shutdown",))
        except Exception:
            return _remediation_result(
                evaluate_steam_session(selected_provider), reason="shutdown_failed"
            )
        down_state = _wait_until_steam_down(selected_provider, selected_host)
        if down_state != "down":
            return _remediation_result(
                evaluate_steam_session(selected_provider),
                reason="shutdown_timeout" if down_state == "alive" else "process_list_unreadable",
            )
    try:
        _checkpoint(selected_host)
        selected_host.invoke_steam(executable, ("-silent",))
    except Exception:
        try:
            _checkpoint(selected_host)
            selected_host.invoke_steam(executable, ("-silent",))
        except Exception:
            return _remediation_result(
                evaluate_steam_session(selected_provider),
                steam_left_down=True,
                reason="relaunch_failed",
            )
    last_session = _stale(None, ())

    def active_process_matches() -> bool:
        nonlocal last_session
        last_session = evaluate_steam_session(selected_provider)
        return last_session.error_code is None

    matched = _wait_until(
        selected_host,
        _ACTIVE_WAIT_S,
        active_process_matches,
    )
    # Keep the verdict observed inside the budget. A fresh read after timeout
    # must not turn a failed wait into a successful remediation.
    return _remediation_result(
        last_session, reason=None if matched else "active_process_timeout"
    )


__all__ = [
    "REMEDIATION",
    "REMEDIATION_STEAM_NOT_RUNNING",
    "STEAM_NOT_RUNNING",
    "STEAM_SESSION_STALE",
    "SteamActiveProcessSnapshot",
    "SteamPreflightProvider",
    "SteamRemediationHost",
    "SteamSessionResult",
    "WindowsSteamPreflightProvider",
    "WindowsSteamRemediationHost",
    "evaluate_steam_session",
    "remediate_stale_steam_session",
]
