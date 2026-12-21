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
import os
import re
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable, Iterable, Mapping, Sequence

from dayz_mcp import window_close

WM_CLOSE = window_close.WM_CLOSE
WM_COMMAND = 0x0111
IDABORT = 3
BN_CLICKED = 0
DIALOG_CLASS = "#32770"
STATIC_CLASS = "Static"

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
)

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
# The client timeout covers one full close sequence (soft close + 15 s + 15 s
# + termination wait + margin).  A batch is bounded on the daemon side to
# UNSTICK_BATCH_BUDGET_S and reports every PID, so this timeout covers it too.
UNSTICK_CLIENT_TIMEOUT_S = 3 * STOP_WAIT_S + 15.0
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
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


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


def _identity_from_handle(handle: object, fns: "StuckWin32Fns") -> dict[str, object] | None:
    try:
        create_time = fns.process_create_time(handle)
        image_path = fns.process_image_path(handle)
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
    return {
        "create_time": iso_utc(float(create_time)),
        "create_time_epoch": float(create_time),
        "image_path": image_path,
        "image": _image_name(image_path),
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
        handle = kernel32.OpenProcess(
            PROCESS_TERMINATE
            | PROCESS_QUERY_LIMITED_INFORMATION
            | SYNCHRONIZE,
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

    def terminate_process(handle: int) -> bool:
        return bool(kernel32.TerminateProcess(handle, 1))

    def close_handle(handle: int) -> None:
        kernel32.CloseHandle(handle)

    def process_alive(pid: int) -> bool:
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if not handle:
            return False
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
    dialogs: list[dict[str, object]] = []
    for hwnd in handles:
        title = _cap(fns.window_text(hwnd), DIALOG_TEXT_MAX)
        texts: list[str] = []
        for child in fns.enum_child_windows(hwnd) or ():
            if fns.class_name(child) != STATIC_CLASS:
                continue
            text = fns.window_text(child)
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        dialogs.append(
            {
                "hwnd": hwnd,
                "title": title,
                "text": _cap(" ".join(texts), DIALOG_TEXT_MAX),
            }
        )
    return dialogs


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

    A probe row naming a CrashReporter is not enough: the PID may already
    belong to another image (the owner's ``DayZ_x64.exe``), or an orphan
    reporter may have had its PPID reassigned to a healthy process.  The
    child's own image must be a CrashReporter image and it must have been
    created at or after its parent.  Without injected Win32 or the parent's
    creation time nothing is attributed (fail closed).
    """
    if fns is None or not isinstance(parent_create_time, (int, float)):
        return []
    if isinstance(parent_create_time, bool):
        return []
    found: list[dict[str, object]] = []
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
        ident = read_process_identity(int(child_pid), fns)
        if ident is None:
            continue
        if not is_crash_reporter_image(ident.get("image")):
            continue
        if float(ident["create_time_epoch"]) < float(parent_create_time):
            continue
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
        dialogs = list_dialogs(pid, api)
        terminal = [dialog for dialog in dialogs if is_terminal_dialog(dialog)]
        if terminal:
            reason = ENGINE_DIALOG_REASON
            title = str(terminal[0]["title"])
            text = str(terminal[0]["text"])
        elif crash_reporter_children(
            pid,
            child_rows,
            fns=api,
            parent_create_time=float(ident["create_time_epoch"]),
        ):
            reason = CRASH_REPORTER_REASON
        elif is_not_responding(pid, api):
            reason = NOT_RESPONDING_REASON
        elif dialogs:
            # A dialog without a terminal marker is only diagnostic: it is
            # published as ``dialog`` and never closed on its own.
            reason = DIALOG_REASON
            title = str(dialogs[0]["title"])
            text = str(dialogs[0]["text"])
        if reason is None:
            continue
        run_id = candidate.get("run_id")
        owner = candidate.get("owner")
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
            }
        )
    stuck.sort(key=lambda row: (int(row["pid"]), str(row["reason"])))
    return {"known": True, "stuck": stuck}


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
        sentence += f"; next: dayz_test_unstick(pid={pid})"
        if row.get("leased") is True:
            sentence += " (leased run: its owner uses dayz_test_stop)"
        elif isinstance(auto_close, str) and auto_close:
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


def _close_windows_for(
    pid: int,
    entry: Mapping[str, object],
    fns: StuckWin32Fns,
    *,
    guard: Callable[[], str] | None = None,
) -> dict[str, int]:
    """Post WM_CLOSE to visible windows of pid, re-checking identity per post."""

    def allowed(target: int) -> bool:
        if target != int(pid):
            return False
        if _verify_identity(int(pid), entry, fns) != "ok":
            return False
        if guard is not None and guard() != "ok":
            return False
        return True

    result = window_close.close_visible_windows(
        (int(pid),),
        fns=fns,  # type: ignore[arg-type]
        before_post=allowed,
    )
    row = result.get(int(pid)) or {}
    return {
        "windows_found": int(row.get("windows_found", 0)),
        "windows_posted": int(row.get("windows_posted", 0)),
    }


def close_stuck_process(
    entry: Mapping[str, object],
    *,
    fns: StuckWin32Fns | None = None,
    child_rows: Iterable[Mapping[str, object]] = (),
    wait_s: float = STOP_WAIT_S,
    poll_s: float = STOP_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    guard: Callable[[], str] | None = None,
    still_stuck: Callable[[], bool] | None = None,
) -> dict[str, object]:
    """Run the stuck close sequence, re-checking identity at every step.

    Steps: dialog (WM_COMMAND IDABORT, then WM_CLOSE), wait, WM_CLOSE to its
    windows, wait, TerminateProcess on a handle whose identity was verified,
    then WM_CLOSE to its CrashReporter children (no report is sent).

    ``guard()`` runs immediately before every destructive message and returns
    ``"ok"`` or the status that stops the sequence (``"run_leased"``).
    ``still_stuck()`` re-validates the stuck condition before the first
    message and before each escalation; a recovered process stops the sequence
    with ``"not_stuck"``.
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

    def identity() -> str:
        return _verify_identity(pid, entry, api)

    def blocked_reason() -> str | None:
        if guard is None:
            return None
        try:
            answer = guard()
        except Exception:
            return "guard_failed"
        if answer is True or answer == "ok":
            return None
        return str(answer) if isinstance(answer, str) and answer else "blocked"

    def stop_reason() -> str | None:
        blocked = blocked_reason()
        if blocked is not None:
            return blocked
        if still_stuck is None:
            return None
        try:
            stuck_now = bool(still_stuck())
        except Exception:
            return "revalidation_failed"
        if not stuck_now:
            return "not_stuck"
        return None

    def wait_for_exit(budget_s: float) -> tuple[str, float]:
        started = monotonic()
        deadline = started + max(0.0, budget_s)
        while True:
            if not api.process_alive(pid):
                return "gone", monotonic() - started
            state = identity()
            if state == "identity_changed":
                return "identity_changed", monotonic() - started
            if state == "gone":
                return "gone", monotonic() - started
            if state == "identity_unavailable":
                return "identity_unavailable", monotonic() - started
            now = monotonic()
            if now >= deadline:
                return "alive", now - started
            sleep(min(poll_s, max(0.0, deadline - now)))

    def close_reporters() -> None:
        rows = list(child_rows or ())
        parent_epoch = _iso_to_epoch(entry.get("create_time"))
        reporters: list[dict[str, object]] = []
        closed: list[int] = []
        children = (
            crash_reporter_children(
                pid, rows, fns=api, parent_create_time=parent_epoch
            )
            if parent_epoch is not None
            else []
        )
        for row in children:
            rpid = int(row["pid"])
            expected_create = str(row.get("create_time") or "")
            expected_path = row.get("image_path")
            if not api.process_alive(rpid):
                continue

            def reporter_allowed(
                target: int,
                rpid: int = rpid,
                expected_create: str = expected_create,
                expected_path: object = expected_path,
            ) -> bool:
                if target != rpid:
                    return False
                ident = read_process_identity(rpid, api)
                if ident is None:
                    return False
                if not is_crash_reporter_image(ident.get("image")):
                    return False
                if str(ident.get("create_time")) != expected_create:
                    return False
                if _norm_path(ident.get("image_path")) != _norm_path(expected_path):
                    return False
                if parent_epoch is None or float(ident["create_time_epoch"]) < parent_epoch:
                    return False
                if blocked_reason() is not None:
                    return False
                return True

            counts = window_close.close_visible_windows(
                (rpid,),
                fns=api,  # type: ignore[arg-type]
                before_post=reporter_allowed,
            ).get(rpid) or {}
            entry_row = {
                "pid": rpid,
                "windows_found": int(counts.get("windows_found", 0)),
                "windows_posted": int(counts.get("windows_posted", 0)),
                "alive_after": bool(api.process_alive(rpid)),
            }
            reporters.append(entry_row)
            if not entry_row["alive_after"]:
                closed.append(rpid)
        steps.append({"step": "crash_reporters", "reporters": reporters})
        outcome["closed_reporters"] = closed

    def finish(status: str, *, close_reporters_after: bool = True) -> dict[str, object]:
        if close_reporters_after and status in {"closed", "still_alive"}:
            close_reporters()
        outcome["status"] = status
        return outcome

    state = identity()
    steps.append({"step": "identity", "result": state})
    if state == "gone":
        return finish("gone", close_reporters_after=False)
    if state != "ok":
        return finish(state, close_reporters_after=False)

    stopped = stop_reason()
    if stopped is not None:
        steps.append({"step": "stuck_revalidation", "result": stopped})
        return finish(stopped, close_reporters_after=False)

    posted_dialog = False
    if reason in {ENGINE_DIALOG_REASON, DIALOG_REASON}:
        dialogs = list_dialogs(pid, api)
        step: dict[str, object] = {
            "step": "dialog",
            "dialogs": len(dialogs),
            "command_posted": False,
            "close_posted": False,
        }
        if dialogs:
            hwnd = int(dialogs[0]["hwnd"])
            if identity() != "ok":
                step["result"] = "identity_changed"
            else:
                stopped = stop_reason()
                if stopped is not None:
                    step["result"] = stopped
                else:
                    step["command_posted"] = bool(
                        api.post_message(hwnd, WM_COMMAND, IDABORT, BN_CLICKED)
                    )
                    if identity() != "ok":
                        step["result"] = "identity_changed"
                    else:
                        stopped = stop_reason()
                        if stopped is not None:
                            step["result"] = stopped
                        elif identity() == "ok":
                            step["close_posted"] = bool(
                                api.post_message(hwnd, WM_CLOSE, 0, 0)
                            )
                        else:
                            step["result"] = "identity_changed"
            posted_dialog = bool(step["command_posted"] or step["close_posted"])
        elif identity() != "ok":
            step["result"] = identity()
        steps.append(step)
        if step.get("result") == "identity_changed":
            return finish("identity_changed", close_reporters_after=False)
        if step.get("result") in {"run_leased", "not_stuck", "revalidation_failed"}:
            return finish(str(step["result"]), close_reporters_after=False)

    if posted_dialog:
        state, waited = wait_for_exit(wait_s)
        steps.append(
            {"step": "wait_after_dialog", "result": state, "waited_s": round(waited, 3)}
        )
        if state in {"identity_changed", "identity_unavailable"}:
            return finish(state, close_reporters_after=False)
        if state == "gone":
            return finish("closed")

    state = identity()
    if state != "ok":
        return finish(state if state != "gone" else "closed")
    stopped = stop_reason()
    if stopped is not None:
        steps.append({"step": "stuck_revalidation", "result": stopped})
        return finish(stopped, close_reporters_after=False)
    windows = _close_windows_for(pid, entry, api, guard=guard)
    steps.append({"step": "wm_close_windows", **windows})
    blocked = blocked_reason()
    if blocked is not None:
        steps.append({"step": "stuck_revalidation", "result": blocked})
        return finish(blocked, close_reporters_after=False)
    if windows["windows_posted"] > 0:
        state, waited = wait_for_exit(wait_s)
        steps.append(
            {"step": "wait_after_windows", "result": state, "waited_s": round(waited, 3)}
        )
        if state in {"identity_changed", "identity_unavailable"}:
            return finish(state, close_reporters_after=False)
        if state == "gone":
            return finish("closed")

    state = identity()
    terminate_step: dict[str, object] = {"step": "terminate", "result": "not_attempted"}
    stopped = stop_reason() if state == "ok" else None
    if state != "ok":
        terminate_step["result"] = state
    elif stopped is not None:
        terminate_step["result"] = stopped
    else:
        handle = api.open_process(pid)
        if handle is None:
            terminate_step["result"] = "gone" if not api.process_alive(pid) else "identity_unavailable"
        else:
            try:
                ident = _identity_from_handle(handle, api)
                if not _same_identity(entry, ident):
                    terminate_step["result"] = "identity_changed"
                else:
                    stopped = stop_reason()
                    if stopped is not None:
                        terminate_step["result"] = stopped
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
    if terminate_step["result"] == "identity_changed":
        return finish("identity_changed", close_reporters_after=False)
    if terminate_step["result"] in {"run_leased", "not_stuck", "revalidation_failed"}:
        return finish(str(terminate_step["result"]), close_reporters_after=False)
    if outcome["terminated"]:
        state, waited = wait_for_exit(min(wait_s, 5.0))
        steps.append(
            {"step": "wait_after_terminate", "result": state, "waited_s": round(waited, 3)}
        )
        if state == "identity_changed":
            return finish("identity_changed", close_reporters_after=False)
        if state == "gone":
            return finish("closed")
        return finish("still_alive")
    if not api.process_alive(pid):
        return finish("closed")
    return finish("still_alive")
