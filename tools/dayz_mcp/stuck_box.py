"""Detect and clear a DayZ test process that is stuck in a modal state.

A DayZ test process can stop being usable while still being alive: an engine
dialog (class ``#32770``) waits for a click nobody gives, its main window stops
responding (``IsHungAppWindow``), or a ``CrashReporter*.exe`` child inherits its
ports and keeps the box busy.  None of those is visible in the RPT log, so the
box scan reads them from the OS.

Every Win32 call is injectable (:class:`StuckWin32Fns`) so tests drive the scan
and the close sequence without real windows or processes.  Off Windows the
entry points answer ``unsupported`` and act on nothing.
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable, Iterable, Mapping, Sequence

from dayz_mcp import client_steam_bootstrap, window_close

WM_CLOSE = window_close.WM_CLOSE
WM_COMMAND = 0x0111
IDABORT = 3
BN_CLICKED = 0
DIALOG_CLASS = "#32770"
STATIC_CLASS = "Static"
# DayZDiag -server opens its console as a #32770 with one RichEdit20A child and
# this title (fb-20261222-202436-5fc7). It is a normal window, not a dialog.
CONSOLE_TITLE_PREFIX = "DayZ Console version"
CONSOLE_CHILD_CLASS = "RichEdit20A"
# A starting DayZDiag shows #32770 windows with this title and no Static text:
# the splash of the client and the server (gone 7-10 s after the start), and the
# server console until it gets its own title (16 s). They are ignored only while
# the process is this young: one that stays is reported.
STARTUP_TITLE = "DayZ"
STARTUP_MAX_AGE_S = 60.0

ENGINE_DIALOG_REASON = "engine_dialog"
DIALOG_REASON = "dialog"
NOT_RESPONDING_REASON = "not_responding"
CRASH_REPORTER_REASON = "crash_reporter"

# Positive evidence of a terminal engine error, checked against the dialog
# title and Static text (case-insensitive).  Without one of these an engine
# dialog is only diagnostic and never enables the forced close.
# "Can't compile" covers the closed compile markers of server_boot.py
# (``Can't compile "X" script module!`` and ``Can't compile mission init
# script``); ``SCRIPT    (E)`` is its script-error marker.
TERMINAL_DIALOG_MARKERS: tuple[str, ...] = (
    "compile error",
    "can't compile",
    "can\u2019t compile",
    "assertion",
    "script error",
    "script    (e)",
    "fatal",
    "crash",
    "out of memory",
)

# bridge_status process states of a peer that is not polling.  ``dialog`` is a
# window without a terminal marker: published, never a reason by itself.
PROCESS_STUCK_STATE = "stuck"
PROCESS_GONE_STATE = "gone"
PROCESS_DIALOG_STATE = "dialog"
# Stuck reasons a person has to close.  not_responding is left out: a client
# that loads its map does not pump messages for tens of seconds.
PEER_STUCK_REASONS: tuple[str, ...] = (ENGINE_DIALOG_REASON, CRASH_REPORTER_REASON)

# Auto-close grace, from the first time the scan sees the condition.
ENGINE_DIALOG_GRACE_S = 120.0
CRASH_REPORTER_GRACE_S = 120.0
NOT_RESPONDING_GRACE_S = 300.0
GRACE_BY_REASON: dict[str, float] = {
    ENGINE_DIALOG_REASON: ENGINE_DIALOG_GRACE_S,
    CRASH_REPORTER_REASON: CRASH_REPORTER_GRACE_S,
    NOT_RESPONDING_REASON: NOT_RESPONDING_GRACE_S,
}

DIALOG_TEXT_MAX = 500
HINT_TEXT_MAX = 160
STOP_WAIT_S = 15.0
STOP_POLL_S = 0.25
# The client waits UNSTICK_CLIENT_TIMEOUT_S for one unstick call.  The daemon
# bounds the whole batch to UNSTICK_BATCH_BUDGET_S measured from the request
# entry and checked after every probe and before every action; what it does
# not reach answers ``deferred``, so the batch answers well inside the client
# timeout.
UNSTICK_CLIENT_TIMEOUT_S = 90.0
UNSTICK_BATCH_BUDGET_S = 40.0
STUCK_CLOSED_BOUND = 10
STUCK_JOURNAL_NAME = "stuck-closed.jsonl"

# Only the test images can get stuck on the box.  DayZ_x64.exe and DayZ_BE.exe
# are the owner's game and are never touched.
_CANDIDATE_IMAGE = re.compile(r"^(?:dayzdiag_x64|dayzserver.*_x64)\.exe$", re.IGNORECASE)
_CRASH_REPORTER_IMAGE = re.compile(r"^crashreporter.*\.exe$", re.IGNORECASE)


def is_stuck_candidate_image(name: object) -> bool:
    return isinstance(name, str) and bool(_CANDIDATE_IMAGE.fullmatch(name.strip()))


def is_crash_reporter_image(name: object) -> bool:
    return isinstance(name, str) and bool(_CRASH_REPORTER_IMAGE.fullmatch(name.strip()))


def stuck_candidate_rows(
    entries: Iterable[tuple[int, str]],
) -> list[dict[str, object]]:
    """Stuck detector's own process rows: every candidate image, not exact names."""
    rows = [
        {"pid": int(pid), "name": name}
        for pid, name in entries
        if is_stuck_candidate_image(name)
    ]
    rows.sort(key=lambda item: int(item["pid"]))
    return rows


def crash_reporter_child_rows(
    entries: Iterable[tuple[int, int, str]],
) -> list[dict[str, object]]:
    """Stuck detector's own CrashReporter* child rows with parent pid."""
    rows = [
        {"pid": int(pid), "ppid": int(ppid), "name": name}
        for pid, ppid, name in entries
        if is_crash_reporter_image(name)
    ]
    rows.sort(key=lambda item: int(item["pid"]))
    return rows


def grace_for_reason(reason: object) -> float | None:
    if not isinstance(reason, str):
        return None
    return GRACE_BY_REASON.get(reason)


def is_terminal_reason(reason: object) -> bool:
    """A reason the daemon may close on its own after its grace."""
    return grace_for_reason(reason) is not None


def is_terminal_dialog(dialog: Mapping[str, object]) -> bool:
    """True when the dialog title or text carries a terminal engine marker."""
    haystack = f"{dialog.get('title') or ''} {dialog.get('text') or ''}".casefold()
    return any(marker in haystack for marker in TERMINAL_DIALOG_MARKERS)


def _iso_to_epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, rest = text.split(".", 1)
        digits = ""
        suffix = rest
        for offset, char in enumerate(rest):
            if char.isdigit():
                digits += char
                continue
            suffix = rest[offset:]
            break
        else:
            suffix = ""
        text = f"{head}.{(digits + '000000')[:6]}{suffix}"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def same_creation_time(left: object, right: object) -> bool:
    """True when two ISO creation stamps name the same instant."""
    left_epoch = _iso_to_epoch(left)
    right_epoch = _iso_to_epoch(right)
    if left_epoch is not None and right_epoch is not None:
        return abs(left_epoch - right_epoch) <= 1e-3
    return str(left) == str(right)


def _cap(text: object, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = " ".join(text.split())
    return cleaned[:limit]


def _image_name(path: object) -> str:
    if not isinstance(path, str) or not path:
        return ""
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _norm_path(path: object) -> str:
    if not isinstance(path, str):
        return ""
    return os.path.normcase(path.replace("/", "\\"))


def iso_utc(epoch: float) -> str:
    return (
        datetime.fromtimestamp(float(epoch), UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def creation_epoch(value: object) -> float | None:
    """Epoch seconds of an ISO creation stamp, or None when it is not one."""
    return _iso_to_epoch(value)


def newest_error_dump_name(profiles_dir: object, since_epoch: object) -> str | None:
    """Name of the newest ``ErrorMessage_*.mdmp`` written at or after a time.

    The list comes from ``client_steam_bootstrap._scan_error_mdmps``, which
    only stats; a dump is never opened.  None when the folder holds no such
    file, none recent enough, or cannot be read.
    """
    if not isinstance(profiles_dir, str) or not profiles_dir:
        return None
    if (
        not isinstance(since_epoch, (int, float))
        or isinstance(since_epoch, bool)
        or not math.isfinite(float(since_epoch))
    ):
        return None
    found = client_steam_bootstrap._scan_error_mdmps(profiles_dir)
    if not found:
        return None
    floor_ns = int(float(since_epoch) * 1_000_000_000)
    newest: tuple[int, str] | None = None
    for name, _file_id, _size, written_ns in found:
        if written_ns < floor_ns:
            continue
        rank = (written_ns, name)
        if newest is None or rank > newest:
            newest = rank
    return None if newest is None else str(newest[1])


def _identity_from_handle(handle: int, fns: "StuckWin32Fns") -> dict[str, object] | None:
    try:
        create_time = fns.process_create_time(handle)
        image_path = fns.process_image_path(handle)
        parent_pid = fns.process_parent_pid(handle)
    except Exception:
        return None
    if (
        not isinstance(create_time, (int, float))
        or isinstance(create_time, bool)
        or not (create_time > 0)
        or not isinstance(image_path, str)
        or not image_path
    ):
        return None
    ppid = (
        int(parent_pid)
        if isinstance(parent_pid, int)
        and not isinstance(parent_pid, bool)
        and parent_pid > 0
        else None
    )
    return {
        "create_time": iso_utc(float(create_time)),
        "create_time_epoch": float(create_time),
        "image_path": image_path,
        "image": _image_name(image_path),
        "parent_pid": ppid,
    }


def read_process_identity(pid: int, fns: "StuckWin32Fns") -> dict[str, object] | None:
    """Open one handle and read creation time and executable path from it."""
    handle = fns.open_process(int(pid))
    if handle is None:
        return None
    try:
        return _identity_from_handle(handle, fns)
    finally:
        try:
            fns.close_handle(handle)
        except Exception:
            pass


@dataclass(frozen=True)
class StuckWin32Fns:
    # windows
    enum_windows: Callable[[Callable[[int], bool]], bool]
    window_pid: Callable[[int], int]
    is_visible: Callable[[int], bool]
    class_name: Callable[[int], str]
    window_text: Callable[[int], str]
    enum_child_windows: Callable[[int], list[int]]
    is_hung: Callable[[int], bool]
    post_message: Callable[[int, int, int, int], bool]
    # process identity and termination (all process calls take a handle except
    # open_process and process_alive, which take a pid)
    open_process: Callable[[int], int | None]
    process_create_time: Callable[[int], float | None]
    process_image_path: Callable[[int], str | None]
    process_parent_pid: Callable[[int], int | None]
    terminate_process: Callable[[int], bool]
    close_handle: Callable[[int], None]
    process_alive: Callable[[int], bool]


_REAL: StuckWin32Fns | None = None


def bind_real_win32() -> StuckWin32Fns:
    if os.name != "nt":
        raise RuntimeError("stuck_box_requires_windows")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumChildWindows.argtypes = [wintypes.HWND, enum_proc, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsHungAppWindow.argtypes = [wintypes.HWND]
    user32.IsHungAppWindow.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    PROCESS_TERMINATE = 0x0001
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 0x00000102
    ERROR_ACCESS_DENIED = 5
    ERROR_INVALID_PARAMETER = 87

    def enum_windows(callback: Callable[[int], bool]) -> bool:
        @enum_proc
        def _cb(hwnd: int, _lparam: int) -> bool:
            return bool(callback(int(hwnd)))

        return bool(user32.EnumWindows(_cb, 0))

    def window_pid(hwnd: int) -> int:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def is_visible(hwnd: int) -> bool:
        return bool(user32.IsWindowVisible(hwnd))

    def class_name(hwnd: int) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        length = user32.GetClassNameW(hwnd, buffer, len(buffer))
        return buffer.value[:length] if length > 0 else ""

    def window_text(hwnd: int) -> str:
        buffer = ctypes.create_unicode_buffer(4096)
        length = user32.GetWindowTextW(hwnd, buffer, len(buffer))
        return buffer.value[:length] if length > 0 else ""

    def enum_child_windows(hwnd: int) -> list[int]:
        found: list[int] = []

        @enum_proc
        def _cb(child: int, _lparam: int) -> bool:
            found.append(int(child))
            return True

        user32.EnumChildWindows(hwnd, _cb, 0)
        return found

    def is_hung(hwnd: int) -> bool:
        return bool(user32.IsHungAppWindow(hwnd))

    def post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
        return bool(user32.PostMessageW(hwnd, msg, wparam, lparam))

    def open_process(pid: int) -> int | None:
        # Termination needs PROCESS_TERMINATE; a read-only caller still gets a
        # handle when the process grants only query and synchronize.
        handle = kernel32.OpenProcess(
            PROCESS_TERMINATE
            | PROCESS_QUERY_LIMITED_INFORMATION
            | SYNCHRONIZE,
            False,
            int(pid),
        )
        if not handle and ctypes.get_last_error() == ERROR_ACCESS_DENIED:
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
                False,
                int(pid),
            )
        return int(handle) if handle else None

    def process_create_time(handle: int) -> float | None:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return ticks / 10_000_000.0 - 11644473600.0

    def process_image_path(handle: int) -> str | None:
        buffer = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, buffer, ctypes.byref(length)
        ):
            return None
        return buffer.value[: length.value] or None

    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    class _ProcessBasicInformation(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_void_p),
            ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ]

    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    def process_parent_pid(handle: int) -> int | None:
        info = _ProcessBasicInformation()
        status = ntdll.NtQueryInformationProcess(
            int(handle),
            0,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if status != 0:
            return None
        parent = int(info.InheritedFromUniqueProcessId or 0)
        return parent if parent > 0 else None

    def terminate_process(handle: int) -> bool:
        return bool(kernel32.TerminateProcess(handle, 1))

    def close_handle(handle: int) -> None:
        kernel32.CloseHandle(handle)

    def process_alive(pid: int) -> bool:
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if not handle:
            # Access denied is a live pid this process may not open; only an
            # invalid pid is gone (same rule as orphan_guard.is_pid_alive).
            return ctypes.get_last_error() != ERROR_INVALID_PARAMETER
        try:
            return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)

    return StuckWin32Fns(
        enum_windows=enum_windows,
        window_pid=window_pid,
        is_visible=is_visible,
        class_name=class_name,
        window_text=window_text,
        enum_child_windows=enum_child_windows,
        is_hung=is_hung,
        post_message=post_message,
        open_process=open_process,
        process_create_time=process_create_time,
        process_image_path=process_image_path,
        process_parent_pid=process_parent_pid,
        terminate_process=terminate_process,
        close_handle=close_handle,
        process_alive=process_alive,
    )


def supported() -> bool:
    """The stuck scan and close sequence exist on Windows only."""
    return os.name == "nt"


def real_win32() -> StuckWin32Fns | None:
    global _REAL
    if not supported():
        return None
    if _REAL is None:
        _REAL = bind_real_win32()
    return _REAL


def list_dialogs(pid: int, fns: StuckWin32Fns) -> list[dict[str, object]]:
    """Visible top-level ``#32770`` windows of ``pid`` with title and Static text."""
    handles: list[int] = []

    def _collect(hwnd: int) -> bool:
        if (
            int(fns.window_pid(hwnd)) == int(pid)
            and fns.is_visible(hwnd)
            and fns.class_name(hwnd) == DIALOG_CLASS
        ):
            handles.append(int(hwnd))
        return True

    fns.enum_windows(_collect)
    return [_dialog_from_hwnd(hwnd, fns) for hwnd in handles]


def _dialog_from_hwnd(hwnd: int, fns: StuckWin32Fns) -> dict[str, object]:
    title = _cap(fns.window_text(hwnd), DIALOG_TEXT_MAX)
    texts: list[str] = []
    for child in fns.enum_child_windows(hwnd) or ():
        if fns.class_name(child) != STATIC_CLASS:
            continue
        text = fns.window_text(child)
        if isinstance(text, str) and text.strip():
            texts.append(text.strip())
    return {
        "hwnd": int(hwnd),
        "title": title,
        "text": _cap(" ".join(texts), DIALOG_TEXT_MAX),
    }


def is_server_console(hwnd: int, fns: StuckWin32Fns) -> bool:
    """True for the console window that a healthy DayZDiag server keeps open."""
    title = fns.window_text(hwnd)
    if not isinstance(title, str) or not title.startswith(CONSOLE_TITLE_PREFIX):
        return False
    return any(
        fns.class_name(child) == CONSOLE_CHILD_CLASS
        for child in fns.enum_child_windows(hwnd) or ()
    )


def is_startup_window(dialog: Mapping[str, object], age_s: float) -> bool:
    """True for the textless "DayZ" window of a process that has just started."""
    return (
        dialog.get("title") == STARTUP_TITLE
        and not dialog.get("text")
        and 0.0 <= age_s <= STARTUP_MAX_AGE_S
    )


def dialog_still_matches(hwnd: int, pid: int, fns: StuckWin32Fns) -> bool:
    """True while ``hwnd`` is a visible #32770 of ``pid`` with a terminal marker."""
    if int(fns.window_pid(int(hwnd))) != int(pid):
        return False
    if not fns.is_visible(int(hwnd)):
        return False
    if fns.class_name(int(hwnd)) != DIALOG_CLASS:
        return False
    return is_terminal_dialog(_dialog_from_hwnd(int(hwnd), fns))


def main_window(pid: int, fns: StuckWin32Fns) -> int | None:
    """First visible non-dialog top-level window of ``pid``, else any visible one."""
    visible: list[tuple[int, str]] = []

    def _collect(hwnd: int) -> bool:
        if int(fns.window_pid(hwnd)) == int(pid) and fns.is_visible(hwnd):
            visible.append((int(hwnd), fns.class_name(hwnd)))
        return True

    fns.enum_windows(_collect)
    for hwnd, cls in visible:
        if cls != DIALOG_CLASS:
            return hwnd
    return visible[0][0] if visible else None


def is_not_responding(pid: int, fns: StuckWin32Fns) -> bool:
    hwnd = main_window(pid, fns)
    if hwnd is None:
        return False
    return bool(fns.is_hung(hwnd))


def crash_reporter_children(
    pid: int,
    child_rows: Iterable[Mapping[str, object]],
    *,
    fns: StuckWin32Fns | None = None,
    parent_create_time: float | None = None,
) -> list[dict[str, object]]:
    """CrashReporter children of ``pid``, with identity verified.

    The PID/PPID list only proposes candidates.  For each one the candidate's
    handle is opened first and its PPID, creation time and image path are read
    from that same handle: a snapshot row can outlive its process and a new
    CrashReporter.exe can reuse the PID with another parent and another
    creation time.  Only a handle whose PPID is ``pid`` and whose creation is
    at or after the parent's is a child.  Without injected Win32 or the
    parent's creation time nothing is attributed (fail closed).
    """
    if fns is None or not isinstance(parent_create_time, (int, float)):
        return []
    if isinstance(parent_create_time, bool):
        return []
    found: list[dict[str, object]] = []
    seen: set[int] = set()
    for row in child_rows or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("ppid") != pid:
            continue
        if not is_crash_reporter_image(row.get("name")):
            continue
        child_pid = row.get("pid")
        if not isinstance(child_pid, int) or isinstance(child_pid, bool) or child_pid <= 0:
            continue
        if child_pid in seen:
            continue
        handle = fns.open_process(int(child_pid))
        if handle is None:
            continue
        try:
            ident = _identity_from_handle(handle, fns)
        finally:
            try:
                fns.close_handle(handle)
            except Exception:
                pass
        if ident is None:
            continue
        if ident.get("parent_pid") != int(pid):
            continue
        if not is_crash_reporter_image(ident.get("image")):
            continue
        if float(ident["create_time_epoch"]) < float(parent_create_time):
            continue
        seen.add(child_pid)
        found.append(
            {
                "pid": int(child_pid),
                "name": _image_name(str(ident.get("image"))),
                "create_time": str(ident["create_time"]),
                "image_path": str(ident["image_path"]),
            }
        )
    return found


def detect_stuck(
    candidates: Sequence[Mapping[str, object]],
    *,
    child_rows: Iterable[Mapping[str, object]] = (),
    fns: StuckWin32Fns | None = None,
    now: float | None = None,
) -> dict[str, object]:
    """Scan DayZ candidates for a dialog, a hang or a CrashReporter child.

    Returns ``{"known": bool, "stuck": [row, ...]}``.  A candidate whose
    identity cannot be read is skipped; the image name comes from the process
    handle, so an owner's ``DayZ_x64.exe`` is never reported.
    """
    api = fns if fns is not None else real_win32()
    if api is None:
        return {"known": False, "stuck": []}
    stuck: list[dict[str, object]] = []
    seen: set[int] = set()
    if not supported():
        return {"known": False, "stuck": []}
    for candidate in candidates or ():
        if not isinstance(candidate, Mapping):
            continue
        raw_pid = candidate.get("pid")
        if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
            continue
        pid = int(raw_pid)
        if pid in seen:
            continue
        ident = read_process_identity(pid, api)
        if ident is None:
            continue
        image = str(ident["image"])
        if not is_stuck_candidate_image(image):
            continue
        seen.add(pid)
        reason = None
        title = ""
        text = ""
        dialog_hwnd: int | None = None
        reporters: list[dict[str, object]] = []
        dialogs = list_dialogs(pid, api)
        terminal = [dialog for dialog in dialogs if is_terminal_dialog(dialog)]
        reporters = list(
            crash_reporter_children(
                pid,
                child_rows,
                fns=api,
                parent_create_time=float(ident["create_time_epoch"]),
            )
        )
        if terminal:
            reason = ENGINE_DIALOG_REASON
            dialog_hwnd = int(terminal[0]["hwnd"])
            title = str(terminal[0]["title"])
            text = str(terminal[0]["text"])
        elif reporters:
            reason = CRASH_REPORTER_REASON
        elif is_not_responding(pid, api):
            reason = NOT_RESPONDING_REASON
        else:
            # A dialog without a terminal marker is only diagnostic: it is
            # published as ``dialog`` and never closed on its own.
            age_s = (time.time() if now is None else now) - float(
                ident["create_time_epoch"]
            )
            for dialog in dialogs:
                if is_server_console(int(dialog["hwnd"]), api):
                    continue
                if is_startup_window(dialog, age_s):
                    continue
                reason = DIALOG_REASON
                title = str(dialog["title"])
                text = str(dialog["text"])
                break
        if reason is None:
            continue
        run_id = candidate.get("run_id")
        owner = candidate.get("owner")
        expected_create = candidate.get("create_time")
        if (
            owner == "managed"
            and isinstance(expected_create, str)
            and expected_create
            and not same_creation_time(ident["create_time"], expected_create)
        ):
            # A registered PID now belongs to another process (recycled PID):
            # it is foreign, never attributed to the run that lost it.
            owner = "foreign"
            run_id = None
        stuck.append(
            {
                "pid": pid,
                "create_time": str(ident["create_time"]),
                "image": image,
                "image_path": str(ident["image_path"]),
                "run_id": run_id if isinstance(run_id, str) and run_id else None,
                "owner": owner if owner in {"managed", "foreign"} else "foreign",
                "reason": reason,
                "title": title,
                "text": text,
                "hwnd": dialog_hwnd,
                "reporters": reporters,
            }
        )
    stuck.sort(key=lambda row: (int(row["pid"]), str(row["reason"])))
    return {"known": True, "stuck": stuck}


def _read_first(hint: str, reason: object) -> str:
    """A dialog without a terminal marker can be harmless: read it before a stop."""
    if reason == DIALOG_REASON:
        return f"read the dialog; only if it is an error, {hint}"
    return hint


def managed_run_hint(run_id: object, reason: object = None) -> str | None:
    """The hint for a stuck run of the manifest: its owner stops it."""
    if isinstance(run_id, str) and run_id:
        return _read_first(f"call dayz_test_stop(run_id={run_id})", reason)
    return None


def other_instance_run_hint(
    instance: object, run_id: object, reason: object = None
) -> str | None:
    """The hint for a stuck run held by another dayz-mcp instance."""
    if (
        isinstance(instance, str)
        and instance
        and isinstance(run_id, str)
        and run_id
    ):
        return _read_first(f"stop run {run_id} from instance {instance}", reason)
    if isinstance(instance, str) and instance:
        return _read_first(f"stop the run from instance {instance}", reason)
    return managed_run_hint(run_id, reason)


def unknown_holder_hint(record_name: object = None) -> str:
    """The hint when UNKNOWN_HOLDER refused a process; names the record file."""
    name = _cap(record_name, HINT_TEXT_MAX) if isinstance(record_name, str) else ""
    if name:
        return f"cannot tell who holds this process; inspect box-holder record {name}"
    return "cannot tell who holds this process; inspect the box-holder records"


def stuck_box_hint(box: object) -> str | None:
    """One clear ``stuck: <reason> ...`` sentence per stuck row, or None."""
    if not isinstance(box, dict):
        return None
    stuck = box.get("stuck")
    if not isinstance(stuck, list) or not stuck:
        return None
    parts: list[str] = []
    for row in stuck:
        if not isinstance(row, dict):
            continue
        reason = row.get("reason")
        pid = row.get("pid")
        if not isinstance(reason, str) or not reason:
            continue
        detail = _cap(row.get("title"), HINT_TEXT_MAX)
        text = _cap(row.get("text"), HINT_TEXT_MAX)
        if text:
            detail = f"{detail}: {text}" if detail else text
        owner = row.get("owner")
        run_id = row.get("run_id")
        where = f"owner {owner}" if isinstance(owner, str) and owner else "owner unknown"
        if isinstance(run_id, str) and run_id:
            where += f", run {run_id}"
        sentence = (
            f"stuck: {reason} pid={pid} ({row.get('image') or 'DayZ'}, {where})"
        )
        if detail:
            sentence += f' "{detail}"'
        auto_close = row.get("auto_close_at_utc")
        managed_hint = row.get("hint")
        if isinstance(managed_hint, str) and managed_hint:
            sentence += f"; next: {managed_hint}"
        else:
            sentence += f"; next: dayz_test_unstick(pid={pid})"
            if isinstance(auto_close, str) and auto_close:
                sentence += f" (daemon closes it at {auto_close})"
        parts.append(sentence)
    return "; ".join(parts) if parts else None


def _verify_identity(
    pid: int, entry: Mapping[str, object], fns: StuckWin32Fns
) -> str:
    """Compare pid + creation time + executable path with the observed entry."""
    handle = fns.open_process(int(pid))
    if handle is None:
        if fns.process_alive(int(pid)):
            return "identity_unavailable"
        return "gone"
    try:
        ident = _identity_from_handle(handle, fns)
    finally:
        try:
            fns.close_handle(handle)
        except Exception:
            pass
    if ident is None:
        return "identity_unavailable"
    if str(ident["create_time"]) != str(entry.get("create_time")):
        return "identity_changed"
    if _norm_path(ident["image_path"]) != _norm_path(entry.get("image_path")):
        return "identity_changed"
    return "ok"


def _same_identity(entry: Mapping[str, object], ident: Mapping[str, object] | None) -> bool:
    if not isinstance(ident, Mapping):
        return False
    return (
        str(ident.get("create_time")) == str(entry.get("create_time"))
        and _norm_path(ident.get("image_path")) == _norm_path(entry.get("image_path"))
    )


def _reporter_alive_with_identity(
    row: Mapping[str, object], fns: StuckWin32Fns
) -> bool:
    """True while this captured CrashReporter is alive with its own identity."""
    rpid = row.get("pid")
    expected_create = row.get("create_time")
    expected_path = row.get("image_path")
    if (
        not isinstance(rpid, int)
        or isinstance(rpid, bool)
        or rpid <= 0
        or not isinstance(expected_create, str)
        or not expected_create
        or not isinstance(expected_path, str)
        or not expected_path
    ):
        return False
    if not fns.process_alive(int(rpid)):
        return False
    ident = read_process_identity(int(rpid), fns)
    if ident is None:
        return False
    if not is_crash_reporter_image(ident.get("image")):
        return False
    if str(ident.get("create_time")) != expected_create:
        return False
    return _norm_path(ident.get("image_path")) == _norm_path(expected_path)


def _parent_reason_holds(evidence: Mapping[str, object], fns: StuckWin32Fns) -> bool:
    """Fresh local read of the evidence reason: no process scan, no UDP probe."""
    reason = evidence.get("reason")
    try:
        parent_pid = int(evidence.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if parent_pid <= 0:
        return False
    if reason == NOT_RESPONDING_REASON:
        return is_not_responding(parent_pid, fns)
    if reason == ENGINE_DIALOG_REASON:
        hwnd = evidence.get("hwnd")
        if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
            return False
        return dialog_still_matches(hwnd, parent_pid, fns)
    if reason == CRASH_REPORTER_REASON:
        reporters = evidence.get("reporters")
        rows = reporters if isinstance(reporters, (list, tuple)) else ()
        return any(
            isinstance(row, Mapping) and _reporter_alive_with_identity(row, fns)
            for row in rows
        )
    return False


def _close_windows_for(
    pid: int,
    fns: StuckWin32Fns,
    *,
    before_post: Callable[[], bool],
) -> dict[str, int]:
    """Post WM_CLOSE to the visible non-dialog windows of pid.

    Dialogs are not touched here: only the captured terminal dialog of the
    evidence is posted to, and any other dialog of the process is left alone.
    ``before_post`` is the final gate of ``post_wm_close``: it runs after that
    helper's PID read; the owner is read again right before PostMessageW.
    """
    handles: list[int] = []

    def _collect(hwnd: int) -> bool:
        if int(fns.window_pid(hwnd)) == int(pid) and fns.is_visible(hwnd):
            handles.append(int(hwnd))
        return True

    fns.enum_windows(_collect)
    posted = 0
    for hwnd in handles:
        if fns.class_name(hwnd) == DIALOG_CLASS:
            continue
        if window_close.post_wm_close(
            hwnd,
            fns=fns,  # type: ignore[arg-type]
            expected_pid=int(pid),
            before_post=before_post,
        ):
            posted += 1
    return {"windows_found": len(handles), "windows_posted": posted}


def close_stuck_process(
    entry: Mapping[str, object],
    *,
    fns: StuckWin32Fns | None = None,
    wait_s: float = STOP_WAIT_S,
    poll_s: float = STOP_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    manifest_run: Callable[[int, object], str | Mapping[str, str] | None] | None = None,
    deadline: float | None = None,
) -> dict[str, object]:
    """Run the stuck close sequence for a foreign process, on captured evidence.

    Steps: the captured terminal dialog (WM_COMMAND IDABORT, then WM_CLOSE on
    its captured hwnd), wait, WM_CLOSE to its windows, wait, TerminateProcess
    on a handle whose identity was verified, then WM_CLOSE to the CrashReporter
    children captured in the evidence (no report is sent).  Another dialog of
    the process is never touched.  Every destructive step is preceded by
    ``authorize_effect``; ``manifest_run(pid, create_time)`` re-reads the
    manifest and returns the run id registering that process, a holder mapping
    (run_id, instance, unknown_file), or None (an empty string means the
    manifest could not be read: fail closed).
    ``deadline`` is an absolute ``monotonic()`` instant checked last.
    """
    api = fns if fns is not None else real_win32()
    if api is None:
        return {"status": "unsupported", "steps": [], "closed_reporters": []}
    pid = int(entry.get("pid") or 0)
    reason = entry.get("reason")
    steps: list[dict[str, object]] = []
    outcome: dict[str, object] = {
        "status": "unchanged",
        "steps": steps,
        "closed_reporters": [],
        "terminated": False,
    }
    if pid <= 0:
        outcome["status"] = "invalid_pid"
        return outcome
    if not is_terminal_reason(reason):
        outcome["status"] = "not_stuck"
        return outcome

    def expired() -> bool:
        return deadline is not None and monotonic() >= deadline

    def identity() -> str:
        return _verify_identity(pid, entry, api)

    def authorize_effect(recipient, evidence, deadline):
        """Authorize ONE effect immediately before it is executed.

        Fixed order:
        a. re-read the manifest for PID+creation of the recipient and of the
           stuck parent (both when the recipient is a CrashReporter); a match
           answers ``"managed_run"`` with its hint (and sets ``outcome["hint"]``).
        b. check the reason with a fresh local read, no UDP probe: the
           recipient identity still matches its captured evidence, then
           ``IsHungAppWindow`` for ``not_responding``, captured
           ``hwnd``+PID+terminal marker for ``engine_dialog``, or a captured
           reporter alive with its own captured identity for ``crash_reporter``.
           A reason that no longer holds answers ``"not_stuck"``.  When the
           stuck parent already exited through our own close, the reason for
           its captured CrashReporter recipients is their own captured
           identity (the parent dialog or hang no longer exists to re-read).
        c. last, the deadline answers ``"deferred"``.
        """
        try:
            recipient_pid = int(recipient.get("pid") or 0)
            parent_pid = int(evidence.get("pid") or 0)
        except (TypeError, ValueError):
            return "not_stuck"
        targets = [recipient]
        if recipient_pid != parent_pid:
            targets.append(evidence)
        if manifest_run is not None:
            for target in targets:
                raw_pid = target.get("pid")
                if (
                    not isinstance(raw_pid, int)
                    or isinstance(raw_pid, bool)
                    or raw_pid <= 0
                ):
                    continue
                try:
                    run_id = manifest_run(int(raw_pid), target.get("create_time"))
                except Exception:
                    run_id = ""
                if run_id is not None:
                    instance = None
                    unknown_file = None
                    unknown = False
                    if isinstance(run_id, Mapping):
                        instance = run_id.get("instance")
                        unknown_file = run_id.get("unknown_file")
                        unknown = "unknown_file" in run_id
                        run_id = run_id.get("run_id") or ""
                    if unknown or unknown_file:
                        outcome["hint"] = unknown_holder_hint(unknown_file)
                    elif isinstance(instance, str) and instance:
                        hint = other_instance_run_hint(
                            instance, run_id, entry.get("reason")
                        )
                        if hint is not None:
                            outcome["hint"] = hint
                    elif run_id:
                        hint = managed_run_hint(run_id)
                        if hint is not None:
                            outcome["hint"] = hint
                    return "managed_run"
        if recipient_pid == parent_pid:
            recipient_state = _verify_identity(recipient_pid, recipient, api)
            if recipient_state != "ok":
                return recipient_state
            if not _parent_reason_holds(evidence, api):
                return "not_stuck"
        else:
            if not _reporter_alive_with_identity(recipient, api):
                return "not_stuck"
            parent_state = _verify_identity(parent_pid, evidence, api)
            if parent_state == "ok":
                if not _parent_reason_holds(evidence, api):
                    return "not_stuck"
            elif parent_state != "gone":
                return "not_stuck"
        if deadline is not None and monotonic() >= deadline:
            return "deferred"
        return None

    def wait_for_exit(budget_s: float) -> tuple[str, float]:
        started = monotonic()
        local_deadline = started + max(0.0, budget_s)
        while True:
            if not api.process_alive(pid):
                return "gone", monotonic() - started
            state = identity()
            if state in {"identity_changed", "gone", "identity_unavailable"}:
                return state, monotonic() - started
            if expired():
                return "deferred", monotonic() - started
            now = monotonic()
            if now >= local_deadline:
                return "alive", now - started
            limit = local_deadline if deadline is None else min(local_deadline, deadline)
            sleep(min(poll_s, max(0.0, limit - now)))

    def close_reporters() -> str | None:
        captured = entry.get("reporters")
        rows = captured if isinstance(captured, (list, tuple)) else ()
        reporters: list[dict[str, object]] = []
        closed: list[int] = []
        first_blocker: str | None = None
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            rpid = row.get("pid")
            expected_create = row.get("create_time")
            expected_path = row.get("image_path")
            if (
                not isinstance(rpid, int)
                or isinstance(rpid, bool)
                or rpid <= 0
                or not isinstance(expected_create, str)
                or not expected_create
                or not isinstance(expected_path, str)
                or not expected_path
            ):
                continue
            if not api.process_alive(rpid):
                continue
            blocked: list[str] = []

            def reporter_gate(
                row: Mapping[str, object] = row, blocked: list[str] = blocked
            ) -> bool:
                blocker = authorize_effect(row, entry, deadline)
                if blocker is not None:
                    blocked.append(blocker)
                    return False
                return True

            listed = window_close.list_visible_top_level_windows(
                (rpid,), fns=api  # type: ignore[arg-type]
            )
            posted = 0
            for hwnd, _owner in listed:
                if window_close.post_wm_close(
                    hwnd,
                    fns=api,  # type: ignore[arg-type]
                    expected_pid=int(rpid),
                    before_post=reporter_gate,
                ):
                    posted += 1
                if blocked:
                    break
            if blocked and first_blocker is None:
                first_blocker = blocked[0]
            entry_row = {
                "pid": rpid,
                "windows_found": len(listed),
                "windows_posted": posted,
                "alive_after": bool(api.process_alive(rpid)),
            }
            reporters.append(entry_row)
            if not entry_row["alive_after"]:
                closed.append(rpid)
        steps.append({"step": "crash_reporters", "reporters": reporters})
        outcome["closed_reporters"] = closed
        return first_blocker

    def finish(status: str, *, close_reporters_after: bool = True) -> dict[str, object]:
        outcome["status"] = status
        if close_reporters_after and status in {"closed", "still_alive"}:
            reporter_blocker = close_reporters()
            if reporter_blocker in {"managed_run", "deferred"}:
                outcome["status"] = reporter_blocker
        return outcome

    posted_dialog = False
    if reason == ENGINE_DIALOG_REASON:
        raw_hwnd = entry.get("hwnd")
        hwnd = (
            raw_hwnd
            if isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool) and raw_hwnd > 0
            else 0
        )
        step: dict[str, object] = {
            "step": "dialog",
            "hwnd": hwnd or None,
            "command_posted": False,
            "close_posted": False,
        }
        blocker = authorize_effect(entry, entry, deadline)
        if blocker is not None:
            step["result"] = blocker
        else:
            step["command_posted"] = bool(
                api.post_message(hwnd, WM_COMMAND, IDABORT, BN_CLICKED)
            )
            blocker = authorize_effect(entry, entry, deadline)
            if blocker is not None:
                step["result"] = blocker
            else:
                step["close_posted"] = bool(
                    api.post_message(hwnd, WM_CLOSE, 0, 0)
                )
        posted_dialog = bool(step["command_posted"] or step["close_posted"])
        steps.append(step)
        if step.get("result") is not None:
            return finish(str(step["result"]), close_reporters_after=False)

    if posted_dialog:
        state, waited = wait_for_exit(wait_s)
        steps.append(
            {"step": "wait_after_dialog", "result": state, "waited_s": round(waited, 3)}
        )
        if state in {"identity_changed", "identity_unavailable", "deferred"}:
            return finish(state, close_reporters_after=False)
        if state == "gone":
            return finish("closed")

    window_blocker: list[str] = []

    def window_gate() -> bool:
        blocker = authorize_effect(entry, entry, deadline)
        if blocker is not None:
            window_blocker.append(blocker)
            return False
        return True

    windows = _close_windows_for(pid, api, before_post=window_gate)
    steps.append({"step": "wm_close_windows", **windows})
    if window_blocker:
        return finish(window_blocker[0], close_reporters_after=False)
    if windows["windows_posted"] > 0:
        state, waited = wait_for_exit(wait_s)
        steps.append(
            {"step": "wait_after_windows", "result": state, "waited_s": round(waited, 3)}
        )
        if state in {"identity_changed", "identity_unavailable", "deferred"}:
            return finish(state, close_reporters_after=False)
        if state == "gone":
            return finish("closed")

    terminate_step: dict[str, object] = {"step": "terminate", "result": "not_attempted"}
    handle = api.open_process(pid)
    if handle is None:
        terminate_step["result"] = (
            "gone" if not api.process_alive(pid) else "identity_unavailable"
        )
    else:
        try:
            ident = _identity_from_handle(handle, api)
            if not _same_identity(entry, ident):
                terminate_step["result"] = "identity_changed"
            else:
                blocker = authorize_effect(entry, entry, deadline)
                if blocker is not None:
                    terminate_step["result"] = blocker
                elif api.terminate_process(handle):
                    terminate_step["result"] = "terminated"
                    outcome["terminated"] = True
                else:
                    terminate_step["result"] = "failed"
        finally:
            try:
                api.close_handle(handle)
            except Exception:
                pass
    steps.append(terminate_step)
    if terminate_step["result"] in {
        "identity_changed",
        "identity_unavailable",
        "managed_run",
        "not_stuck",
        "revalidation_failed",
        "deferred",
    }:
        return finish(str(terminate_step["result"]), close_reporters_after=False)
    if outcome["terminated"]:
        state, waited = wait_for_exit(min(wait_s, 5.0))
        steps.append(
            {"step": "wait_after_terminate", "result": state, "waited_s": round(waited, 3)}
        )
        if state in {"identity_changed", "deferred"}:
            return finish(state, close_reporters_after=False)
        if state == "gone":
            return finish("closed")
        return finish("still_alive")
    if not api.process_alive(pid):
        return finish("closed")
    return finish("still_alive")
