"""Keep the foreground where a person left it while a DayZ run starts (inbox 5c8e).

DayZ, launched by the daemon for automated tests, activates its own window a few
seconds after it starts and keeps the keyboard focus, so what the person at the
PC types goes to the game (inbox 5c8e). Starting it without activation (#59) and
minimized (#168, reverted by #180) did not help, and the daemon has no foreground
right while a person uses the PC: its foreground lock of #253 was refused at every
launch and was removed by #361.

So this guard never asks Windows for the foreground and never injects input. When
a window of the launched run takes the foreground from a person working in another
window, it minimizes that window with ShowWindowAsync(SW_MINIMIZE): Windows itself
activates the next window in the Z order, best effort the one the person was using
("returned"), else another application ("elsewhere"). Every window it minimized is
shown again with ShowWindowAsync(SW_SHOWNOACTIVATE), without activation, and the
guard checks that the window really came back; a window that does not come back is
reported and the guard disarms. "Returned" is best effort because Windows chooses
which window to activate.

step() decides in this order: stop when disarmed; when the watch has elapsed,
stop with window_elapsed, or, with late_poll_s, go on polling every late_poll_s
and act only on the steals of the person's window going away (inbox 62f0);
record a mouse button or a switch key seen down, reading the window under the
cursor at the press (a button seen down after it was not, or on the first poll)
and not while the button stays down; a foreground window that is not
one of the run's is not a steal and becomes the person window; a run window that
takes the front is one steal. The guard remembers the person's last application
window -- the last window in front that is not the run's and that window_kind
does not call "shell" (asked as windows come to the front, and for the
first one only once it is no longer up) -- and in
every poll whether it is up (a window that exists, is not minimized and is
visible; without is_visible, one that exists and is not minimized). When that
window is not up any more and it was up at most INTENT_S ago, the person
minimized or closed it and the steal is given back whatever key or button was
pressed, without using up one of the MAX_RETURNS attempts -- unless the person
chose DayZ: a mouse button seen down within INTENT_S whose press fell in a
window of the run; a switch key seen within INTENT_S with Tab among the names
of that press (Alt+Tab or Win+Tab; without a names reader this does not apply);
or a window that only hid (it exists, is not minimized and is_visible says no)
with a mouse button seen down within INTENT_S that fell in another window. Such
a steal follows the usual path below, and in the late phase it is left alone
and not counted; the notice of the window going away is not spent. A press or
switch key counts as going to DayZ only if it started after the person's
current application window came to the front: the Tab that left DayZ is not a
new choice when the window it reached goes away. Shell windows do not move that
moment; returning to the same window after a run window does. The window
at the press and the names of the switch keys are no longer evidence only. Any
other steal: intent is checked first (a switch key seen within INTENT_S, or a
mouse button seen within INTENT_S with the window under the cursor read when the
steal is detected not the person window), then a previous window to give back
to, then presence (idle_s greater than PRESENT_S), then the attempt limit, then
identity (verify), and only then the give-back. With late_poll_s the attempt
limit ends the 300 s watch instead of the guard: the steal is logged as
max_returns, DayZ stays that time, and from then on the guard is in the late
phase; without late_poll_s it disarms as before. The window at the press is
recorded with its provenance, and whether a rule based on it would have called
the steal a switch is logged, never applied. Each steal also records
whether the person's window had gone away ("window_gone"), how long a run window
kept the front, the switch keys of the last press, which run window took the
front, and what was in front before it. Intent and presence are heuristics:
PRESENT_S is a presence heuristic, not a promise that Windows grants the
foreground.

Win32 callables are injectable so tests never touch the desktop.

The pointer (inbox 62f0): after the guard takes the foreground back from a run
window, the person is left without a usable pointer until they Alt+Tab into
DayZ and out again. So every steal entry carries a "pointer" block with three
readings: "at_steal", at the poll that saw the steal; "after_return", right
after the give-back (or right after the decision when there was no give-back);
and "later", about POINTER_LATER_S after that reading, taken by a later poll so
no reading makes the guard wait. A reading holds "clip": "none" when the clip
spans the whole virtual screen, "run_window" when it falls inside the
rectangle of one of the run's windows, "other" otherwise, and "unknown" when a
reader is missing, fails or leaves the answer undecidable; and "showing" and
"suppressed" from GetCursorInfo, booleans or "unknown". No title, class or
coordinate reaches the log. Once a give-back has left no run window in front
and that reading says "run_window", the guard releases the clip with
ClipCursor(NULL) through release_clip() and reads it again: "released" is true
when the clip is gone, false when it stayed confined or could not be read
again, and "not_needed" when there was no give-back, the clip was not one of
the run's, or a run window still had the front. A clip the guard cannot
recognise as the run's own is never released: another program may hold its
own. A cursor DayZ hid or a raw-input capture it kept (H2) is only measured.

The give-back minimizes the run window, and a minimized window answers
GetWindowRect with (-32000, -32000, ...), so on a multi-monitor desktop the
clip it left on the primary monitor falls inside none of the run's windows and
that rule alone would never release it. So the guard also keeps a reference
reading: while a window that is not one of the run's has the front, the readers
phase -- no fence, outside the lock, at most every POINTER_BASELINE_POLL_S
(0.5 s) -- reads the clip and remembers when it last read "none", with the
handle of the window that had the front then, in memory only, never in the
log. After a give-back with no run window in front, a confined clip ("none"
and "unknown" are not confined) is released when the window in front is the
one the person had before the steal and that same window read "none" inside
the POINTER_BASELINE_S (5 s) before the steal: a game of the person's own that
keeps its clip in front does not pass that reference. pointer.release_rule
says which rule released, "run_window" or "baseline", or null when none did;
"released" is true only when the clip reads "none" again after the call.

That rule only acts while the guard runs, and the guard ends with the run. A
clip that outlives the client is left by release_clip_after_exit (inbox 62f0):
the lifecycle calls it once, about EXIT_CLIP_DELAY_S after the client of a
managed run ends -- the stop that reaches EXITED or the reaper -- in a short
thread of its own, outside its locks. It reads the clip, the virtual screen,
the foreground window and that window's rectangle in the same per-monitor-DPI
context, and releases a confined clip ("none" and "unknown" are not) only when
no live window of another managed run is left and the window in front does not
cover the clip rectangle. Its report carries the clip class, whether the front
covers the clip, how many windows of other runs live, and "released": true
only when a re-read says "none", false, or "not_needed"; release_rule is
"after_exit". No handle, title or path reaches it.

The recenter (inbox 62f0, second round): the clip is not the cause, so every
pointer reading also says whether the cursor sits within RUN_CENTER_TOLERANCE_PX
of the point where DayZ holds it in a run window -- the origin of the client
area plus half the size of the window rectangle ("at_run_center", a boolean or
"unknown" when no run window is usable -- a minimized window answers no usable
rectangle, and so does a window rectangle that cannot be read, is empty or is
smaller than the client area -- or a reader is missing) -- and whether the GUI
thread of a run window holds the mouse capture ("capture", from
GetGUIThreadInfo, a boolean or "unknown"). After a give-back the guard takes
one cursor sample per readers phase for RECENTER_WINDOW_S, without waiting, and
records in "recenter" how many samples it took and how many times the cursor
came back within 2 px of that point after a sample at least
RECENTER_ESCAPE_PX away ("snaps"): a cursor DayZ recenters every frame snaps
back; one the person left alone does not. Cursor, client and window rectangles
are read in the same per-monitor-DPI context, and the point must fall inside
the virtual screen. No coordinate reaches the log.

The candidate fix (inbox 62f0, second round) is behind an environment switch of
the daemon, off by default: DAYZ_MCP_FOCUS_DEACTIVATE=1 (also true/yes/on) makes
the guard tell a run window that it is no longer active after a give-back that
leaves the front outside the run, but only when that reading says the cursor is
at a run window's held point or a capture is held. It posts, with PostMessageW
and never SendMessage, WM_CANCELMODE when a capture is held, then
WM_ACTIVATE(WA_INACTIVE, 0), WM_ACTIVATEAPP(FALSE, 0) and WM_KILLFOCUS(0, 0) to
the window that took the front; it never injects input and never asks for the
foreground. The window it posts to is the one whose capture or held point
produced the signal, else the one that took the front, and the front (readable,
not the run's, with the run's live PIDs) is asked again before every message,
with the disarm lock held for the whole sequence, so a DayZ that takes the front
back or a disarm that would let foreground_verb activate it cannot interleave
and gets no further message. The attempt lands in
pointer.deactivate: sent, failed, skipped ("no_give_back", "front_unknown",
"front_in_run", "not_needed", "no_window", "no_reader", "front_returned") and
what the two readings say afterwards. The switch changes nothing else: with it
off, no message is posted and no deactivate block is written.
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, cast

from dayz_mcp import window_foreground

FOCUS_MODES = ("keep", "take")
DEFAULT_FOCUS = "keep"
WATCH_S = 300.0
POLL_S = 0.025
# The late phase (inbox 62f0): once the watch of a launch has elapsed, the
# guard polls at this interval and acts only on the steals of a gone window.
# 0.1 s let a click or a Tab press of 80-100 ms slip through.
LATE_POLL_S = 0.05
PRESENT_S = 200.0
INTENT_S = 0.75
MAX_RETURNS = 3
SETTLE_S = 1.0
UNRESOLVED_S = 10.0
POINTER_LATER_S = 1.0
POINTER_BASELINE_S = 5.0
POINTER_BASELINE_POLL_S = 0.5
# The recenter measurement of the second round (inbox 62f0): a cursor within
# this many pixels of the point where a run window holds the pointer; a sample
# this far away counts as having left it; and how long the guard keeps sampling
# after a give-back, one sample per readers phase.
RUN_CENTER_TOLERANCE_PX = 2
RECENTER_ESCAPE_PX = 8
RECENTER_WINDOW_S = 2.0
# The candidate fix: an environment switch of the daemon, off unless it says
# otherwise. It never injects input and never asks for the foreground.
FOCUS_DEACTIVATE_ENV = "DAYZ_MCP_FOCUS_DEACTIVATE"
DEACTIVATE_ON = ("1", "true", "yes", "on")
WM_ACTIVATE = 0x0006
WM_KILLFOCUS = 0x0008
WM_ACTIVATEAPP = 0x001C
WM_CANCELMODE = 0x001F
WA_INACTIVE = 0
# The margin between the end of a run's client and the one look at the clip it
# may have left behind (inbox 62f0, after_exit): DayZ may still release it.
EXIT_CLIP_DELAY_S = 1.0
SW_MINIMIZE = 6
SW_SHOWNOACTIVATE = 4
GA_ROOT = 2
# Per-monitor-aware v2, for the pointer rects (inbox 62f0).
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
CURSOR_SHOWING = 0x0001
CURSOR_SUPPRESSED = 0x0002
MOUSE_BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)
SWITCH_KEYS = (0x12, 0x5B, 0x5C)
SWITCH_KEY_NAMES = ("alt", "win", "tab")
SWITCH_KEY_VKS = {"alt": (0x12,), "win": (0x5B, 0x5C), "tab": (0x09,)}
SHELL_APP_CLASSES = ("CabinetWClass", "ExploreWClass", "ApplicationFrameWindow")
LOG_MAX = 16


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", RECT),
    ]


@dataclass(frozen=True)
class FocusFns:
    foreground: Callable[[], int]
    window_pid: Callable[[int], int]
    is_window: Callable[[int], bool]
    is_iconic: Callable[[int], bool]
    minimize: Callable[[int], bool]
    show_no_activate: Callable[[int], bool]
    idle_s: Callable[[], float]
    mouse_down: Callable[[], bool]
    switch_keys_down: Callable[[], bool]
    cursor_window: Callable[[], int]
    switch_key_names: Callable[[], Iterable[str]] | None = None
    window_kind: Callable[[int], str] | None = None
    is_visible: Callable[[int], bool] | None = None
    clip_rect: Callable[[], tuple[int, int, int, int] | None] | None = None
    virtual_screen_rect: Callable[[], tuple[int, int, int, int] | None] | None = None
    window_rect: Callable[[int], tuple[int, int, int, int] | None] | None = None
    cursor_flags: Callable[[], int | None] | None = None
    release_clip: Callable[[], bool] | None = None
    cursor_pos: Callable[[], tuple[int, int] | None] | None = None
    client_rect: Callable[[int], tuple[int, int, int, int] | None] | None = None
    thread_capture: Callable[[int], int | None] | None = None
    post_deactivate: (
        Callable[[int, bool, Callable[[], bool]], str] | None
    ) = None


_REAL: FocusFns | None = None


def bind_real_win32() -> FocusFns:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindowAsync.restype = wintypes.BOOL
    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    user32.GetLastInputInfo.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetShellWindow.argtypes = []
    user32.GetShellWindow.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClipCursor.argtypes = [ctypes.POINTER(RECT)]
    user32.GetClipCursor.restype = wintypes.BOOL
    user32.ClipCursor.argtypes = [ctypes.POINTER(RECT)]
    user32.ClipCursor.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
    user32.GetCursorInfo.restype = wintypes.BOOL
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.GetGUIThreadInfo.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(GUITHREADINFO),
    ]
    user32.GetGUIThreadInfo.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL
    kernel32.GetTickCount.argtypes = []
    kernel32.GetTickCount.restype = wintypes.DWORD

    def foreground() -> int:
        return int(user32.GetForegroundWindow() or 0)

    def window_pid(hwnd: int) -> int:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def is_window(hwnd: int) -> bool:
        return bool(user32.IsWindow(hwnd))

    def is_iconic(hwnd: int) -> bool:
        return bool(user32.IsIconic(hwnd))

    def is_visible(hwnd: int) -> bool:
        return bool(user32.IsWindowVisible(hwnd))

    def minimize(hwnd: int) -> bool:
        return bool(user32.ShowWindowAsync(hwnd, SW_MINIMIZE))

    def show_no_activate(hwnd: int) -> bool:
        return bool(user32.ShowWindowAsync(hwnd, SW_SHOWNOACTIVATE))

    def idle_s() -> float:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        # The empty mouse event of dayz_test_foreground is not a person.
        person = window_foreground.person_input_tick(int(info.dwTime))
        return ((int(kernel32.GetTickCount()) - person) & 0xFFFFFFFF) / 1000.0

    def keys_down(vks: tuple[int, ...]) -> bool:
        down = False
        for vk in vks:
            if int(user32.GetAsyncKeyState(vk)) & 0x8000:
                down = True
        return down

    def mouse_down() -> bool:
        return keys_down(MOUSE_BUTTONS)

    def switch_keys_down() -> bool:
        return keys_down(SWITCH_KEYS)

    def cursor_window() -> int:
        point = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return 0
        hwnd = user32.WindowFromPoint(point)
        if not hwnd:
            return 0
        return int(user32.GetAncestor(hwnd, GA_ROOT) or 0)

    def switch_key_names() -> tuple[str, ...]:
        names = []
        for name in SWITCH_KEY_NAMES:
            if keys_down(SWITCH_KEY_VKS[name]):
                names.append(name)
        return tuple(names)

    def window_kind(hwnd: int) -> str:
        shell = user32.GetShellWindow()
        shell_pid = window_pid(int(shell)) if shell else 0
        pid = window_pid(hwnd)
        class_name = ""
        if shell_pid and pid == shell_pid:
            buffer = ctypes.create_unicode_buffer(256)
            if user32.GetClassNameW(hwnd, buffer, len(buffer)):
                class_name = buffer.value
        return classify_window(shell_pid, pid, class_name)

    # The daemon is DPI-unaware, and Windows scales the rects it hands such a
    # process inconsistently across monitors of different scale: measured on
    # 2026-12-10 (inbox 62f0), a free cursor read (-2293, 0, 2560, 1440) against a
    # virtual screen of (-3440, 0, 2560, 1447), so "none" could never be read.
    # Per-monitor-aware reads, both read the same (-3440, 0, 3840, 2160). The
    # rects are therefore read with this thread switched to per-monitor
    # awareness for the call only; the process keeps its own awareness.
    set_thread_dpi = getattr(user32, "SetThreadDpiAwarenessContext", None)
    if set_thread_dpi is not None:
        set_thread_dpi.argtypes = [ctypes.c_void_p]
        set_thread_dpi.restype = ctypes.c_void_p

    def physical(call: Callable[[], Any]) -> Any:
        if set_thread_dpi is None:
            return call()
        previous = set_thread_dpi(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
        try:
            return call()
        finally:
            if previous:
                set_thread_dpi(ctypes.c_void_p(previous))

    def _clip_rect() -> tuple[int, int, int, int] | None:
        rect = RECT()
        if not user32.GetClipCursor(ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def _virtual_screen_rect() -> tuple[int, int, int, int] | None:
        left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if width <= 0 or height <= 0:
            return None
        return (left, top, left + width, top + height)

    def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
        rect = RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    def clip_rect() -> tuple[int, int, int, int] | None:
        return physical(_clip_rect)

    def virtual_screen_rect() -> tuple[int, int, int, int] | None:
        return physical(_virtual_screen_rect)

    def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
        return physical(lambda: _window_rect(hwnd))

    def cursor_flags() -> int | None:
        info = CURSORINFO()
        info.cbSize = ctypes.sizeof(CURSORINFO)
        if not user32.GetCursorInfo(ctypes.byref(info)):
            return None
        return int(info.flags)

    def release_clip() -> bool:
        return bool(user32.ClipCursor(None))

    def _cursor_pos() -> tuple[int, int] | None:
        point = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return None
        return (int(point.x), int(point.y))

    def cursor_pos() -> tuple[int, int] | None:
        # The same per-monitor-aware context as the rects it is compared with.
        return physical(_cursor_pos)

    def _client_rect(hwnd: int) -> tuple[int, int, int, int] | None:
        rect = RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        origin = wintypes.POINT(0, 0)
        corner = wintypes.POINT(int(rect.right), int(rect.bottom))
        if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
            return None
        if not user32.ClientToScreen(hwnd, ctypes.byref(corner)):
            return None
        left, right = sorted((int(origin.x), int(corner.x)))
        top, bottom = sorted((int(origin.y), int(corner.y)))
        return (left, top, right, bottom)

    def client_rect(hwnd: int) -> tuple[int, int, int, int] | None:
        return physical(lambda: _client_rect(hwnd))

    def thread_capture(hwnd: int) -> int | None:
        pid = wintypes.DWORD(0)
        thread = int(
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or 0
        )
        if thread == 0:
            return None
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(GUITHREADINFO)
        if not user32.GetGUIThreadInfo(thread, ctypes.byref(info)):
            return None
        return int(info.hwndCapture or 0)

    def post_deactivate(
        hwnd: int, capture: bool, still_outside: Callable[[], bool]
    ) -> str:
        # Posted, never sent: DayZ drains its own queue and a hung client never
        # blocks the guard. The front is checked before every message, so a
        # DayZ that takes it back mid-sequence gets no further messages.
        return post_deactivation(user32.PostMessageW, hwnd, capture, still_outside)

    return FocusFns(
        foreground=foreground,
        window_pid=window_pid,
        is_window=is_window,
        is_iconic=is_iconic,
        minimize=minimize,
        show_no_activate=show_no_activate,
        idle_s=idle_s,
        mouse_down=mouse_down,
        switch_keys_down=switch_keys_down,
        cursor_window=cursor_window,
        switch_key_names=switch_key_names,
        window_kind=window_kind,
        is_visible=is_visible,
        clip_rect=clip_rect,
        virtual_screen_rect=virtual_screen_rect,
        window_rect=window_rect,
        cursor_flags=cursor_flags,
        release_clip=release_clip,
        cursor_pos=cursor_pos,
        client_rect=client_rect,
        thread_capture=thread_capture,
        post_deactivate=post_deactivate,
    )


def real_win32() -> FocusFns:
    global _REAL
    if _REAL is None:
        _REAL = bind_real_win32()
    return _REAL


def deactivate_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the daemon's environment turns the deactivation on (62f0).

    Off unless DAYZ_MCP_FOCUS_DEACTIVATE is 1, true, yes or on, ASCII case
    folded. The guard asks once, when it is built.
    """
    values = os.environ if environ is None else environ
    try:
        raw = values.get(FOCUS_DEACTIVATE_ENV, "")
    except AttributeError:
        return False
    return type(raw) is str and raw.strip().lower() in DEACTIVATE_ON


def classify_window(shell_pid: int, pid: int, class_name: str) -> str:
    if not shell_pid or not pid:
        return "unknown"
    if pid != shell_pid:
        return "app"
    if not class_name:
        return "unknown"
    if class_name in SHELL_APP_CLASSES:
        return "app"
    return "shell"


def _normalize_rect(value: object) -> tuple[int, int, int, int] | None:
    """A (left, top, right, bottom) of four plain ints, or None for anything else."""
    if value is None:
        return None
    try:
        corners = list(cast(Iterable[object], value))
    except TypeError:
        return None
    if len(corners) != 4:
        return None
    for corner in corners:
        if type(corner) is not int:
            return None
    left, top, right, bottom = cast(tuple[int, int, int, int], tuple(corners))
    if right < left or bottom < top:
        return None
    return (left, top, right, bottom)


def _covers(rect: tuple[int, int, int, int], screen: tuple[int, int, int, int]) -> bool:
    """True when the rectangle spans the whole screen: nothing is clipped away."""
    return (
        rect[0] <= screen[0]
        and rect[1] <= screen[1]
        and rect[2] >= screen[2]
        and rect[3] >= screen[3]
    )


def _contains(outer: tuple[int, int, int, int], inner: tuple[int, int, int, int]) -> bool:
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and outer[2] >= inner[2]
        and outer[3] >= inner[3]
    )


def _held_point(
    client: tuple[int, int, int, int], window: tuple[int, int, int, int]
) -> tuple[int, int] | None:
    """Where DayZ holds the pointer: the client origin plus half the window size.

    An empty window rectangle or one smaller than the client area gives None.
    """
    width = window[2] - window[0]
    height = window[3] - window[1]
    if width <= 0 or height <= 0:
        return None
    if width < client[2] - client[0] or height < client[3] - client[1]:
        return None
    return (client[0] + width // 2, client[1] + height // 2)


def _within(point: tuple[int, int], centre: tuple[int, int], pixels: int) -> bool:
    """True when the point is that many pixels or fewer from the centre."""
    dx = point[0] - centre[0]
    dy = point[1] - centre[1]
    return dx * dx + dy * dy <= pixels * pixels


def _outside(point: tuple[int, int], centre: tuple[int, int], pixels: int) -> bool:
    """True when either coordinate is that far: the sample left the centre."""
    return abs(point[0] - centre[0]) >= pixels or abs(point[1] - centre[1]) >= pixels


def deactivation_messages(capture: bool) -> tuple[tuple[int, int, int], ...]:
    """The messages a deactivation posts, in the order Windows itself uses."""
    messages: list[tuple[int, int, int]] = []
    if capture:
        # DefWindowProc(WM_CANCELMODE) releases a capture held by that thread.
        messages.append((WM_CANCELMODE, 0, 0))
    messages.extend(
        (
            (WM_ACTIVATE, WA_INACTIVE, 0),
            (WM_ACTIVATEAPP, 0, 0),
            (WM_KILLFOCUS, 0, 0),
        )
    )
    return tuple(messages)


def post_deactivation(
    post_message: Callable[..., object],
    hwnd: int,
    capture: bool,
    still_outside: Callable[[], bool],
) -> str:
    """Post the deactivation one message at a time, or stop (inbox 62f0).

    ``still_outside`` is asked before every message: the guard must still be
    armed and the front must still be a window that is not one of the run's, or
    the messages already queued could tell a DayZ that took the front back that
    it is inactive. Returns "sent" when every message was accepted, "aborted"
    when the predicate said no, and "failed" when a post was refused or raised.
    """
    for message, wparam, lparam in deactivation_messages(capture):
        if not still_outside():
            return "aborted"
        try:
            accepted = bool(post_message(hwnd, message, wparam, lparam))
        except Exception:
            return "failed"
        if not accepted:
            return "failed"
    return "sent"


def _read_rect(
    reader: Callable[..., object] | None, hwnd: int | None = None
) -> tuple[int, int, int, int] | None:
    if reader is None:
        return None
    try:
        value = reader() if hwnd is None else reader(hwnd)
    except Exception:
        return None
    return _normalize_rect(value)


def _clip_kind(
    clip: tuple[int, int, int, int] | None,
    screen: tuple[int, int, int, int] | None,
) -> str:
    """The clip classes the guard logs, for a desktop with no run window left."""
    if clip is None or screen is None:
        return "unknown"
    if _covers(clip, screen):
        return "none"
    return "other"


def release_clip_after_exit(
    fns: FocusFns,
    *,
    other_run_windows: Callable[[], Iterable[int]] = tuple,
    sleep: Callable[[float], None] = time.sleep,
    delay_s: float = EXIT_CLIP_DELAY_S,
) -> dict[str, object]:
    """One look at the cursor clip a run's client may have left confined (62f0).

    Called once when the client of a managed run ends (a stop, a close or a
    crash), after a short margin. It reads the clip, the virtual screen, the
    foreground window and that window's rectangle -- the clip and the rectangle
    come from the same per-monitor-DPI context in the real binding -- and it
    releases the clip with ClipCursor(NULL) only when all of this holds:

    * the clip is confined: "none" (it spans the virtual screen) and "unknown"
      are not;
    * no live window of another managed run is left (``other_run_windows``
      returns their handles; one that is gone does not count);
    * the window in front does not cover the clip rectangle: a full-screen
      game of the person's own that keeps its clip is left alone.

    ``released`` is "not_needed" when one of those failed, False when the
    release was missing or raised or a re-read did not say "none", and True
    only when the clip reads "none" again. The report holds no handle, title or
    path, so the caller can log it as it stands.
    """
    try:
        sleep(max(0.0, float(delay_s)))
    except Exception:
        pass
    clip = _read_rect(fns.clip_rect)
    screen = _read_rect(fns.virtual_screen_rect)
    kind = _clip_kind(clip, screen)
    other: int | None
    try:
        handles = tuple(other_run_windows())
    except Exception:
        other = None
    else:
        other = 0
        for hwnd in handles:
            try:
                alive = bool(fns.is_window(hwnd))
            except Exception:
                alive = True
            if alive:
                other += 1
    covers: bool | None
    try:
        front = int(fns.foreground())
    except Exception:
        front = None
    if front is None:
        covers = None
    elif front == 0:
        covers = False
    else:
        rect = _read_rect(fns.window_rect, front)
        covers = None if rect is None else (clip is not None and _contains(rect, clip))
    released: object = "not_needed"
    if kind == "other" and other == 0 and covers is False:
        release = fns.release_clip
        if release is None:
            released = False
        else:
            try:
                release()
            except Exception:
                released = False
            else:
                again = _read_rect(fns.clip_rect)
                again_screen = _read_rect(fns.virtual_screen_rect)
                released = _clip_kind(again, again_screen) == "none"
    return {
        "clip": kind,
        "front_covers_clip": covers,
        "other_run_windows": other,
        "released": released,
        "release_rule": "after_exit",
    }


class FocusGuard:
    def __init__(
        self,
        *,
        fns: FocusFns,
        clock: Callable[[], float] = time.perf_counter,
        sleep: Callable[[float], None] = time.sleep,
        verify: Callable[[int], bool] | None = None,
        watch_s: float = WATCH_S,
        poll_s: float = POLL_S,
        present_s: float = PRESENT_S,
        intent_s: float = INTENT_S,
        max_returns: int = MAX_RETURNS,
        settle_s: float = SETTLE_S,
        unresolved_s: float = UNRESOLVED_S,
        late_poll_s: float | None = None,
        deactivate: bool | None = None,
    ) -> None:
        self.fns = fns
        self.clock = clock
        self.sleep = sleep
        self.verify = verify
        self.watch_s = watch_s
        self.poll_s = poll_s
        self.present_s = present_s
        self.intent_s = intent_s
        self.max_returns = max_returns
        self.settle_s = settle_s
        self.unresolved_s = unresolved_s
        self.late_poll_s = None if late_poll_s is None else float(late_poll_s)
        # The candidate fix of 62f0: off unless the daemon's environment says
        # otherwise, or the caller decides it for a test.
        self.deactivate = (
            deactivate_enabled() if deactivate is None else bool(deactivate)
        )
        self._lock = threading.RLock()
        self._disarm_lock = threading.RLock()
        self._idle = threading.Event()
        self._idle.set()
        self._pids: set[int] = set()
        self._added_at: dict[int, float] = {}
        self._start: float | None = None
        self._end: float | None = None
        self._person: int | None = None
        self._person_kind_for: int | None = None
        self._person_kind: str | None = None
        self._app_window: int | None = None
        self._app_since: float | None = None
        self._app_up_at: float | None = None
        # None until a window first seen without asking its kind is classified.
        self._app_kind: str | None = None
        self._front_seen = False
        self._last_mouse: float | None = None
        self._last_key: float | None = None
        self._press_at: float | None = None
        self._press_window: int | None = None
        self._press_person: int | None = None
        self._press_released = False
        self._press_longest_gap = 0.0
        self._prev_poll_at: float | None = None
        self._mouse_was_down = False
        self._key_was_down = False
        self._key_names: set[str] = set()
        self._key_first: float | None = None
        self._key_last: float | None = None
        self._window_numbers: dict[int, int] = {}
        self._person_since: float | None = None
        self._front_entry: dict | None = None
        self._front_at: float | None = None
        self._kind_pending: tuple[dict, int] | None = None
        self._names_pending = False
        self._names_entry: dict | None = None
        self._run_windows: set[int] = set()
        self._pointer_after: list[tuple[dict, dict]] = []
        self._pointer_later: list[tuple[float, dict]] = []
        self._pointer_recenter: list[dict] = []
        self._pointer_baseline_at: float | None = None
        self._pointer_none_at: float | None = None
        self._pointer_none_front: int | None = None
        self._log: list[dict] = []
        self._dropped = 0
        self._in_steal = False
        self._give_back_running = False
        self._fence: dict[int, dict] = {}
        self._attempts = 0
        self._first_steal_s: float | None = None
        self._reason: str | None = None
        self._counters = {
            "steals": 0,
            "window_gone": 0,
            "returned": 0,
            "elsewhere": 0,
            "failed": 0,
            "user_switched": 0,
            "away": 0,
            "no_previous": 0,
            "unverified": 0,
            "restore_failed": 0,
        }

    @property
    def armed(self) -> bool:
        with self._disarm_lock:
            return self._reason is None

    def disarm(self, reason: str) -> None:
        with self._disarm_lock:
            if self._reason is None:
                self._reason = reason

    def wait_idle(self, timeout_s: float) -> bool:
        return self._idle.wait(timeout_s)

    def summary(self) -> dict:
        with self._lock:
            result = {"mode": "keep"}
            result.update(self._counters)
            result["first_steal_s"] = self._first_steal_s
            with self._disarm_lock:
                result["disarmed"] = self._reason
            return result

    def evidence(self) -> dict:
        with self._lock:
            return {
                "entries": [dict(entry) for entry in self._log],
                "dropped": self._dropped,
            }

    def add_pids(
        self,
        pids: Iterable[int],
        *,
        foreground_before: int = 0,
        arm_delay_s: float | None = None,
    ) -> None:
        now = self.clock()
        with self._lock:
            self._add_pids_locked(pids, now, foreground_before)
            self._log_arm_locked(arm_delay_s)

    def extend(
        self,
        pids: Iterable[int],
        *,
        foreground_before: int = 0,
        arm_delay_s: float | None = None,
    ) -> bool:
        now = self.clock()
        with self._lock:
            with self._disarm_lock:
                if self._reason is not None:
                    return False
                self._add_pids_locked(pids, now, foreground_before)
                self._attempts = 0
                self._log_arm_locked(arm_delay_s)
                return True

    def _at_s(self, now: float) -> float:
        start = self._start if self._start is not None else now
        return round(now - start, 2)

    def _category(self, hwnd: int, person: int | None) -> str:
        if not hwnd:
            return "none"
        if self._read_pid(hwnd) in self._pids:
            return "run"
        if person is not None and hwnd == person:
            return "person"
        return "other"

    def _append_log(self, entry: dict) -> dict:
        if len(self._log) < LOG_MAX:
            self._log.append(entry)
        else:
            self._dropped += 1
        return entry

    def _log_arm_locked(self, arm_delay_s: float | None) -> None:
        if arm_delay_s is None:
            delay: float | None = None
        else:
            try:
                delay = round(float(arm_delay_s), 2)
            except (TypeError, ValueError):
                delay = None
        entry = {
            "kind": "arm",
            "at_s": self._at_s(self.clock()),
            "arm_delay_s": delay,
            "front_at_arm": self._category(
                self._read_foreground(), self._person
            ),
        }
        self._append_log(entry)

    def _read_cursor(self) -> int:
        try:
            return int(self.fns.cursor_window() or 0)
        except Exception:
            return 0

    def _add_pids_locked(
        self, pids: Iterable[int], now: float, foreground_before: int
    ) -> None:
        for pid in pids:
            try:
                value = int(pid)
            except (TypeError, ValueError):
                continue
            if value > 0:
                self._pids.add(value)
                self._added_at[value] = now
        if self._start is None:
            self._start = now
        self._end = now + self.watch_s
        if (
            self._person is not None
            and self.fns.window_pid(self._person) in self._pids
        ):
            self._person = None
            self._person_since = None
        if (
            self._app_window is not None
            and self.fns.window_pid(self._app_window) in self._pids
        ):
            self._app_window = None
            self._app_since = None
            self._app_up_at = None
            self._app_kind = None
        if foreground_before:
            self._front_seen = True
            before = int(foreground_before)
            if self.fns.window_pid(before) not in self._pids:
                if self._person != before:
                    self._person_since = now
                self._person = before
                kind = self._read_window_kind(before)
                self._person_kind_for = before
                self._person_kind = kind
                if kind != "shell":
                    self._app_window = before
                    self._app_since = now
                    self._app_up_at = now
                    self._app_kind = kind

    def step(self) -> None:
        # The evidence readers run after the poll, without the lock, so a
        # slow reader cannot move the decision or hold up other callers.
        try:
            self._poll()
        finally:
            self._read_pointer_pending()
            self._read_pointer_baseline()
            self._read_pending()

    def _poll(self) -> None:
        with self._lock:
            now = self.clock()
            self._service_fence(now)
            self._refresh_idle()
            if not self.armed:
                return
            late = (
                self.late_poll_s is not None
                and self._end is not None
                and now >= self._end
            )
            if self._end is not None and now >= self._end and not late:
                self.disarm("window_elapsed")
                return
            gap = 0.0 if self._prev_poll_at is None else now - self._prev_poll_at
            self._prev_poll_at = now
            mouse_down = bool(self.fns.mouse_down())
            is_press = mouse_down and not self._mouse_was_down
            if is_press:
                self._press_at = now
                self._press_window = self._read_cursor()
                self._press_person = self._person
                self._press_released = False
                self._press_longest_gap = 0.0
            elif self._press_at is not None:
                self._press_longest_gap = max(self._press_longest_gap, gap)
                if not mouse_down:
                    self._press_released = True
            if mouse_down:
                self._last_mouse = now
            self._mouse_was_down = mouse_down
            keys_down = bool(self.fns.switch_keys_down())
            if keys_down:
                self._last_key = now
                if not self._key_was_down:
                    self._key_names = set()
                    self._key_first = now
                self._key_last = now
                self._names_pending = True
            self._key_was_down = keys_down
            fg = int(self.fns.foreground() or 0)
            is_run = fg != 0 and self.fns.window_pid(fg) in self._pids
            if not is_run:
                self._close_front(now)
                from_run = self._in_steal
                self._in_steal = False
                if fg != 0:
                    if self._person != fg:
                        self._person_since = now
                        self._note_front_change_locked(fg, now)
                    elif from_run and fg == self._app_window:
                        # Back to the same window after a run window held the
                        # front: it is their current application window again.
                        self._app_since = now
                    self._person = fg
            app_up = self._app_window is not None and self._window_up(
                self._app_window
            )
            if app_up:
                self._app_up_at = now
            if not is_run:
                return
            if self._in_steal:
                self._touch_front(now)
                return
            if (
                self._app_window is not None
                and not app_up
                and self._app_kind is None
            ):
                # A window first seen without asking its kind counts unless the
                # reader says "shell"; it is asked once it is no longer up.
                kind = self._read_window_kind(self._app_window)
                self._person_kind_for = self._app_window
                self._person_kind = kind
                if kind == "shell":
                    self._app_window = None
                    self._app_since = None
                    self._app_up_at = None
                else:
                    self._app_kind = kind
            gone = (
                self._app_window is not None
                and not app_up
                and self._app_up_at is not None
                and now - self._app_up_at <= self.intent_s
            )
            if gone and self._chose_dayz(now):
                # The person went to DayZ: not a window that went away on its
                # own, and the notice of it going away is not spent.
                gone = False
            if gone:
                # Consumed by this steal: a later steal inside intent_s is not
                # another disappearance of the same window.
                self._app_up_at = None
            if late and not gone:
                # Late phase: only a steal caused by the person's window going
                # away is acted on; any other is left alone, uncounted.
                self._in_steal = True
                return
            self._in_steal = True
            self._counters["steals"] += 1
            if gone:
                self._counters["window_gone"] += 1
            if self._first_steal_s is None:
                start = self._start if self._start is not None else now
                self._first_steal_s = round(now - start, 2)
            prev = self._person
            key_recent = (
                self._last_key is not None and now - self._last_key <= self.intent_s
            )
            mouse_recent = (
                self._last_mouse is not None and now - self._last_mouse <= self.intent_s
            )
            press_window = (
                self._press_window if self._press_window is not None else 0
            )
            detect = self._read_cursor()
            switched = key_recent or (mouse_recent and detect != prev)
            press_rule_switched = key_recent or (
                mouse_recent and press_window != prev
            )
            if key_recent:
                input_kind = "key"
            elif mouse_recent:
                input_kind = "mouse"
            else:
                input_kind = "none"
            keys_label = self._keys_label()
            key_down_s = (
                round(self._key_last - self._key_first, 2)
                if keys_label is not None
                and self._key_first is not None
                and self._key_last is not None
                else None
            )
            if prev is None:
                prev_kind = "none"
                prev_front = None
            else:
                prev_kind = "unknown"
                prev_front = (
                    round(now - self._person_since, 2)
                    if self._person_since is not None
                    else None
                )
            steal_entry: dict = {
                "kind": "steal",
                "at_s": self._at_s(now),
                "outcome": "pending",
                "window_gone": bool(gone),
                "input": input_kind,
                "key_age_s": (
                    round(now - self._last_key, 2)
                    if self._last_key is not None
                    else None
                ),
                "mouse_age_s": (
                    round(now - self._last_mouse, 2)
                    if self._last_mouse is not None
                    else None
                ),
                "click_age_s": (
                    round(now - self._press_at, 2)
                    if self._press_at is not None
                    else None
                ),
                "click_window": (
                    self._category(press_window, prev)
                    if self._press_at is not None
                    else None
                ),
                "click_held": (
                    not self._press_released
                    if self._press_at is not None
                    else None
                ),
                "click_person_changed": (
                    prev != self._press_person
                    if self._press_at is not None
                    else None
                ),
                "poll_gap_s": (
                    round(self._press_longest_gap, 2)
                    if self._press_at is not None
                    else None
                ),
                "detect_window": self._category(detect, prev),
                "press_rule_switched": bool(press_rule_switched),
                "front_s": 0.0,
                "front_open": True,
                "keys": keys_label,
                "key_down_s": key_down_s,
                "window_n": self._window_number(fg),
                "prev_window": prev_kind,
                "prev_front_s": prev_front,
                "pointer": {
                    "at_steal": self._read_pointer((fg,)),
                    "release_rule": None,
                },
            }
            self._append_log(steal_entry)
            self._names_entry = steal_entry
            if prev is not None:
                self._kind_pending = (steal_entry, prev)
            self._front_entry = steal_entry
            self._front_at = now
            self._run_windows.add(fg)
            pointer_state = {
                "gave_back": False,
                "steal_at": now,
                "prev": prev,
                "stolen": fg,
                "none_at": self._pointer_none_at,
                "none_front": self._pointer_none_front,
            }
            self._pointer_after.append((steal_entry, pointer_state))
            if not gone and switched:
                steal_entry["outcome"] = "user_switched"
                self._counters["user_switched"] += 1
                return
            if not gone and (prev is None or not self.fns.is_window(prev)):
                steal_entry["outcome"] = "no_previous"
                self._counters["no_previous"] += 1
                return
            if self.fns.idle_s() > self.present_s:
                steal_entry["outcome"] = "away"
                self._counters["away"] += 1
                return
            if not gone and self._attempts >= self.max_returns:
                steal_entry["outcome"] = "max_returns"
                if self.late_poll_s is None:
                    self.disarm("max_returns")
                else:
                    # The limit ends the 300 s watch, not the guard: from here
                    # only a window that goes away is still given back.
                    self._end = now
                return
            pid = self.fns.window_pid(fg)
            if not self._verified(pid):
                steal_entry["outcome"] = "unverified"
                self._counters["unverified"] += 1
                self._pids.discard(pid)
                self._added_at.pop(pid, None)
                return
            if not gone:
                self._attempts += 1
            pids = set(self._pids)
            self._give_back_running = True
            self._idle.clear()
        result: tuple[str, bool, bool, dict[int, dict]] | None = None
        try:
            result = self.give_back(fg, prev, pids, pid)
        finally:
            with self._lock:
                if result is None:
                    outcome, restored, departed, fenced = "failed", False, False, {}
                else:
                    outcome, restored, departed, fenced = result
                for window, info in fenced.items():
                    self._fence[window] = info
                self._give_back_running = False
                pointer_state["gave_back"] = True
                steal_entry["outcome"] = outcome
                self._counters[outcome] += 1
                if departed:
                    self._in_steal = False
                    self._close_front(self.clock())
                if not restored:
                    self._counters["restore_failed"] += 1
                    self.disarm("restore_failed")
                self._refresh_idle()

    def _read_foreground(self) -> int:
        try:
            return int(self.fns.foreground() or 0)
        except Exception:
            return 0

    def _read_key_names(self) -> set[str]:
        reader = self.fns.switch_key_names
        if reader is None:
            return set()
        try:
            names = reader()
        except Exception:
            return set()
        found: set[str] = set()
        try:
            for name in names:
                if type(name) is not str:
                    continue
                for known in SWITCH_KEY_NAMES:
                    if name == known:
                        found.add(known)
                        break
        except Exception:
            return found
        return found

    def _keys_label(self) -> str | None:
        if self._key_first is None:
            return None
        if not self._key_names:
            return "unknown"
        return "+".join(
            name for name in SWITCH_KEY_NAMES if name in self._key_names
        )

    def _read_window_kind(self, hwnd: int) -> str:
        reader = self.fns.window_kind
        if reader is None:
            return "unknown"
        try:
            answer = reader(hwnd)
            if type(answer) is str and answer == "shell":
                return "shell"
            if type(answer) is str and answer == "app":
                return "app"
        except Exception:
            return "unknown"
        return "unknown"

    def _note_front_change_locked(self, hwnd: int, now: float) -> None:
        # Asked once per window that comes to the front, not every poll. With
        # no reader, or an answer other than "shell", the window counts.
        if not self._front_seen:
            self._front_seen = True
            self._app_window = hwnd
            self._app_since = now
            self._app_kind = None
            return
        kind = self._read_window_kind(hwnd)
        self._person_kind_for = hwnd
        self._person_kind = kind
        if kind != "shell":
            self._app_window = hwnd
            self._app_since = now
            self._app_kind = kind

    def _window_up(self, hwnd: int) -> bool:
        """It exists, it is not minimized and it is visible."""
        try:
            if not self.fns.is_window(hwnd):
                return False
            if self.fns.is_iconic(hwnd):
                return False
        except Exception:
            return False
        reader = self.fns.is_visible
        if reader is None:
            return True
        try:
            return bool(reader(hwnd))
        except Exception:
            return False

    def _hidden_only(self, hwnd: int) -> bool:
        """It exists, it is not minimized, and is_visible says it is not visible."""
        reader = self.fns.is_visible
        if reader is None:
            return False
        try:
            if not self.fns.is_window(hwnd) or self.fns.is_iconic(hwnd):
                return False
            return not bool(reader(hwnd))
        except Exception:
            return False

    def _chose_dayz(self, now: float) -> bool:
        # Within INTENT_S, a press on a run window, Tab among the switch key
        # names of the last press (Alt+Tab, Win+Tab), or a press on another
        # window while the person's window only hid: the person chose DayZ.
        # Only a press or key that started after the person's current window
        # came to the front counts.
        press_recent = (
            self._last_mouse is not None and now - self._last_mouse <= self.intent_s
        )
        press_new = (
            press_recent
            and self._press_at is not None
            and self._app_since is not None
            and self._press_at > self._app_since
        )
        if (
            press_new
            and self._press_window is not None
            and self._is_run_window(self._press_window)
        ):
            return True
        key_recent = (
            self._last_key is not None and now - self._last_key <= self.intent_s
        )
        if (
            key_recent
            and "tab" in self._key_names
            and self._key_first is not None
            and self._app_since is not None
            and self._key_first > self._app_since
        ):
            return True
        return (
            press_new
            and self._app_window is not None
            and self._press_window is not None
            and self._press_window != self._app_window
            and self._hidden_only(self._app_window)
        )

    def _read_rect(
        self, reader: Callable[..., object] | None, hwnd: int | None = None
    ) -> tuple[int, int, int, int] | None:
        return _read_rect(reader, hwnd)

    def _read_clip(self) -> tuple[int, int, int, int] | None:
        return self._read_rect(self.fns.clip_rect)

    def _read_cursor_flags(self) -> int | None:
        reader = self.fns.cursor_flags
        if reader is None:
            return None
        try:
            flags = reader()
        except Exception:
            return None
        if type(flags) is not int or flags < 0:
            return None
        return flags

    def _window_alive(self, hwnd: int) -> bool:
        try:
            return bool(self.fns.is_window(hwnd))
        except Exception:
            return True

    def _is_run_window(self, hwnd: int) -> bool:
        # A handle can be recycled: only a live window whose process is still
        # in the watch counts as one of the run's.
        if not self._window_alive(hwnd):
            return False
        return self._read_pid(hwnd) in self._pids

    def _clip_class(
        self, clip: tuple[int, int, int, int] | None, windows: Iterable[int]
    ) -> str:
        if clip is None:
            return "unknown"
        screen = self._read_rect(self.fns.virtual_screen_rect)
        if screen is not None and _covers(clip, screen):
            return "none"
        uncertain = False
        for hwnd in windows:
            if not self._is_run_window(hwnd):
                continue
            rect = self._read_rect(self.fns.window_rect, hwnd)
            if rect is None:
                uncertain = True
                continue
            if _contains(rect, clip):
                return "run_window"
        if screen is None or uncertain:
            return "unknown"
        return "other"

    def _read_cursor_pos(self) -> tuple[int, int] | None:
        reader = self.fns.cursor_pos
        if reader is None:
            return None
        try:
            value = reader()
        except Exception:
            return None
        if value is None:
            return None
        try:
            x, y = value
        except (TypeError, ValueError):
            return None
        if type(x) is not int or type(y) is not int:
            return None
        return (x, y)

    def _usable_centres(
        self, windows: Iterable[int]
    ) -> tuple[bool, list[tuple[int, tuple[int, int]]]]:
        # A minimized window answers GetWindowRect with (-32000, ...) and its
        # client area is no target DayZ recenters to, so it is skipped; so is a
        # window whose window rectangle cannot be read, is empty or is smaller
        # than its client area; and a point outside the virtual screen is
        # skipped as well (a hidden window parked off-screen). With no usable
        # window the answer is "unknown".
        screen = self._read_rect(self.fns.virtual_screen_rect)
        centres: list[tuple[int, tuple[int, int]]] = []
        usable = False
        for hwnd in windows:
            if not self._is_run_window(hwnd):
                continue
            try:
                if bool(self.fns.is_iconic(hwnd)):
                    continue
            except Exception:
                continue
            rect = self._read_rect(self.fns.client_rect, hwnd)
            if rect is None or rect[2] <= rect[0] or rect[3] <= rect[1]:
                continue
            window = self._read_rect(self.fns.window_rect, hwnd)
            if window is None:
                continue
            centre = _held_point(rect, window)
            if centre is None:
                continue
            if screen is not None and (
                centre[0] < screen[0]
                or centre[0] > screen[2]
                or centre[1] < screen[1]
                or centre[1] > screen[3]
            ):
                continue
            usable = True
            centres.append((hwnd, centre))
        return usable, centres

    def _run_center_hit(self, windows: Iterable[int]) -> tuple[object, int]:
        point = self._read_cursor_pos()
        if point is None:
            return "unknown", 0
        usable, centres = self._usable_centres(windows)
        if not usable:
            return "unknown", 0
        for hwnd, centre in centres:
            if _within(point, centre, RUN_CENTER_TOLERANCE_PX):
                return True, hwnd
        return False, 0

    def _read_run_center(self, windows: Iterable[int]) -> object:
        return self._run_center_hit(windows)[0]

    def _capture_hit(self, windows: Iterable[int]) -> tuple[object, int]:
        reader = self.fns.thread_capture
        if reader is None:
            return "unknown", 0
        inspected = 0
        unknown = False
        for hwnd in windows:
            if not self._is_run_window(hwnd):
                continue
            inspected += 1
            try:
                value = reader(hwnd)
            except Exception:
                unknown = True
                continue
            if type(value) is not int or value < 0:
                unknown = True
                continue
            if value != 0:
                return True, hwnd
        if inspected == 0 or unknown:
            return "unknown", 0
        return False, 0

    def _read_capture(self, windows: Iterable[int]) -> object:
        return self._capture_hit(windows)[0]

    def _read_pointer(self, windows: Iterable[int]) -> dict:
        clip = self._read_clip()
        flags = self._read_cursor_flags()
        handles = tuple(windows)
        return {
            "clip": self._clip_class(clip, handles),
            "showing": "unknown" if flags is None else bool(flags & CURSOR_SHOWING),
            "suppressed": (
                "unknown" if flags is None else bool(flags & CURSOR_SUPPRESSED)
            ),
            "at_run_center": self._read_run_center(handles),
            "capture": self._read_capture(handles),
        }

    def _read_pointer_pending(self) -> None:
        # Same rule as the other evidence readers: nothing is asked while a
        # window waits to be shown again, and the read waits for a later poll.
        with self._lock:
            if self._fence:
                return
            after = self._pointer_after
            self._pointer_after = []
            now = self.clock()
            later = [item for item in self._pointer_later if item[0] <= now]
            if later:
                self._pointer_later = [
                    item for item in self._pointer_later if item[0] > now
                ]
            windows = tuple(self._run_windows)
            pids = frozenset(self._pids)
        self._sample_recenter(windows)
        for entry, state in after:
            reading = self._read_pointer(windows)
            released, rule = self._release_pointer_clip(state, reading, windows, pids)
            entry["pointer"]["after_return"] = reading
            entry["pointer"]["released"] = released
            entry["pointer"]["release_rule"] = rule
            if state["gave_back"]:
                entry["pointer"]["recenter"] = {"snaps": 0, "samples": 0}
                with self._lock:
                    self._pointer_recenter.append(
                        {
                            "entry": entry,
                            "deadline": self.clock() + RECENTER_WINDOW_S,
                            "away": False,
                        }
                    )
            self._deactivate_after_return(entry, state, reading, windows)
            # The third reading is scheduled now, a second after this one, and
            # is taken by the first poll whose clock has passed it.
            with self._lock:
                self._pointer_later.append(
                    (self.clock() + POINTER_LATER_S, entry)
                )
        for _deadline, entry in later:
            entry["pointer"]["later"] = self._read_pointer(windows)

    def _sample_recenter(self, windows: tuple[int, ...]) -> None:
        # One GetCursorPos sample per readers phase, no wait. A sample counted
        # "away" is at least RECENTER_ESCAPE_PX from every usable centre, so
        # the jitter of a hand near the centre is no snap; a sample back within
        # RUN_CENTER_TOLERANCE_PX after one of those is DayZ recentering again.
        now = self.clock()
        with self._lock:
            states = list(self._pointer_recenter)
        keep: list[dict] = []
        for state in states:
            if now >= state["deadline"]:
                continue
            point = self._read_cursor_pos()
            if point is not None:
                usable, centres = self._usable_centres(windows)
                if usable:
                    state["entry"]["pointer"]["recenter"]["samples"] += 1
                    # Away means far from every usable centre: with two run
                    # windows, a point near one is a return to that centre, not
                    # a departure from the other one.
                    if all(
                        _outside(point, centre, RECENTER_ESCAPE_PX)
                        for _hwnd, centre in centres
                    ):
                        state["away"] = True
                    elif any(
                        _within(point, centre, RUN_CENTER_TOLERANCE_PX)
                        for _hwnd, centre in centres
                    ):
                        if state["away"]:
                            state["entry"]["pointer"]["recenter"]["snaps"] += 1
                        state["away"] = False
            keep.append(state)
        with self._lock:
            self._pointer_recenter = keep

    def _deactivate_after_return(
        self,
        entry: dict,
        state: dict,
        reading: dict,
        windows: tuple[int, ...],
    ) -> None:
        # The candidate fix of 62f0, behind FOCUS_DEACTIVATE_ENV. It only runs
        # after a give-back whose front is outside the run -- the same condition
        # the clip release uses -- and only when the reading says the cursor is
        # at a run window's held point or a run thread holds the capture. The
        # messages are posted, never sent: no input, no foreground request. The
        # whole sequence runs under the disarm lock, so a disarm that would let
        # another thread activate DayZ cannot interleave with it, and the PIDs
        # of the run are read live, not from the phase's snapshot: an extend
        # that adds a window mid-sequence waits for the lock too.
        if not self.deactivate:
            return
        result: dict = {
            "sent": False,
            "failed": False,
            "skipped": None,
            "after": None,
        }
        entry["pointer"]["deactivate"] = result
        if not state["gave_back"]:
            result["skipped"] = "no_give_back"
            return
        front = self._read_foreground()
        if front == 0:
            # A front that cannot be read is not a front known to be outside.
            result["skipped"] = "front_unknown"
            return
        front_pid = self._read_pid(front)
        if front_pid == 0:
            result["skipped"] = "front_unknown"
            return
        if front_pid in self._pids:
            result["skipped"] = "front_in_run"
            return
        capture = reading["capture"] is True
        if reading["at_run_center"] is not True and not capture:
            result["skipped"] = "not_needed"
            return
        # The window that produced the signal, else the one that took the
        # front: a capture held by another window of the run is that window's.
        target = 0
        if capture:
            target = self._capture_hit(windows)[1]
        if target == 0 and reading["at_run_center"] is True:
            target = self._run_center_hit(windows)[1]
        if target == 0:
            target = int(state.get("stolen") or 0)
        if target == 0 or not self._is_run_window(target):
            result["skipped"] = "no_window"
            return
        post = self.fns.post_deactivate
        if post is None:
            result["skipped"] = "no_reader"
            return

        def still_outside() -> bool:
            # Asked before every message, with the disarm lock held: a guard
            # that disarmed, a give-back or a fence in flight, or a front that
            # is unreadable or one of the run's again (its live PIDs) stops the
            # sequence where it is.
            if self._reason is not None:
                return False
            if self._give_back_running or self._fence:
                return False
            current = self._read_foreground()
            if current == 0:
                return False
            pid = self._read_pid(current)
            if pid == 0 or pid in self._pids:
                return False
            # The front can change between the HWND read and the PID query:
            # the PID only vouches for ``current`` if it is still in front.
            # Win32 offers no atomic read, so this narrows the window to the
            # gap between this read and the post, it does not close it.
            return self._read_foreground() == current

        with self._disarm_lock:
            try:
                outcome = post(target, capture, still_outside)
            except Exception:
                outcome = "failed"
        if outcome == "sent":
            result["sent"] = True
        elif outcome == "aborted":
            result["skipped"] = "front_returned"
        else:
            result["failed"] = True
        result["after"] = {
            "at_run_center": self._read_run_center(windows),
            "capture": self._read_capture(windows),
        }

    def _release_pointer_clip(
        self,
        state: dict,
        reading: dict,
        windows: tuple[int, ...],
        pids: frozenset[int],
    ) -> tuple[object, str | None]:
        # Only a clip that belongs to the run is released, and only once no
        # window of the run has the front: another program may hold its own.
        # A clip the run confined is the run's own either because it falls
        # inside one of its windows, or because the window the person had in
        # front read a free cursor just before the steal and reads a confined
        # one when it comes back: a minimized run window answers GetWindowRect
        # with (-32000, -32000, ...) and its clip belongs to no window then.
        if not state["gave_back"]:
            return "not_needed", None
        front = self._read_foreground()
        if front != 0 and self._read_pid(front) in pids:
            return "not_needed", None
        if reading["clip"] == "run_window":
            rule: str | None = "run_window"
        elif reading["clip"] in ("none", "unknown"):
            rule = None
        elif (
            state["prev"] is not None
            and front == state["prev"]
            and self._baseline_holds(state)
        ):
            rule = "baseline"
        else:
            rule = None
        if rule is None:
            return "not_needed", None
        release = self.fns.release_clip
        if release is None:
            return False, rule
        try:
            release()
        except Exception:
            return False, rule
        return self._clip_class(self._read_clip(), windows) == "none", rule

    def _baseline_holds(self, state: dict) -> bool:
        # The reference: the very window the person had in front read a free
        # cursor inside POINTER_BASELINE_S before the steal. A person's own
        # game holding its clip does not pass it.
        none_at = state["none_at"]
        front = state["none_front"]
        if none_at is None or front is None or front != state["prev"]:
            return False
        age = state["steal_at"] - none_at
        return 0.0 <= age <= POINTER_BASELINE_S

    def _read_pointer_baseline(self) -> None:
        # The reference reading. While a window that is not one of the run's
        # has the front, the readers phase reads the clip -- no fence, outside
        # the lock, at most every POINTER_BASELINE_POLL_S -- and remembers when
        # it last read a free cursor, with the handle that had the front then.
        # In memory only: none of this goes to the log.
        with self._lock:
            if self._fence:
                return
            now = self.clock()
            if (
                self._pointer_baseline_at is not None
                and now - self._pointer_baseline_at < POINTER_BASELINE_POLL_S
            ):
                return
            self._pointer_baseline_at = now
            windows = tuple(self._run_windows)
            pids = frozenset(self._pids)
        front = self._read_foreground()
        if front == 0 or self._read_pid(front) in pids:
            return
        if self._clip_class(self._read_clip(), windows) != "none":
            return
        with self._lock:
            self._pointer_none_at = now
            self._pointer_none_front = front

    def _read_pending(self) -> None:
        with self._lock:
            names_wanted = self._names_pending
            names_entry = self._names_entry
            self._names_pending = False
            self._names_entry = None
            # No reader is asked while a window waits to be shown again.
            if self._fence:
                return
            pending = self._kind_pending
            self._kind_pending = None
            cached = (self._person_kind_for, self._person_kind)
        if names_wanted:
            found = self._read_key_names()
            with self._lock:
                self._key_names.update(found)
                if names_entry is not None:
                    names_entry["keys"] = self._keys_label()
        if pending is None:
            return
        entry, prev = pending
        if cached[0] == prev and cached[1] is not None:
            kind = cached[1]
        else:
            kind = self._read_window_kind(prev)
        with self._lock:
            entry["prev_window"] = kind

    def _window_number(self, hwnd: int) -> int:
        number = self._window_numbers.get(hwnd)
        if number is None:
            number = len(self._window_numbers) + 1
            self._window_numbers[hwnd] = number
        return number

    def _touch_front(self, now: float) -> None:
        entry = self._front_entry
        if entry is None or self._front_at is None:
            return
        if entry.get("front_open"):
            entry["front_s"] = round(now - self._front_at, 2)

    def _close_front(self, now: float) -> None:
        entry = self._front_entry
        if entry is None or self._front_at is None:
            return
        if entry.get("front_open"):
            entry["front_s"] = round(now - self._front_at, 2)
            entry["front_open"] = False

    def _read_pid(self, hwnd: int) -> int:
        try:
            return int(self.fns.window_pid(hwnd))
        except Exception:
            return 0

    def _refresh_idle(self) -> None:
        if not self._give_back_running and not self._fence:
            self._idle.set()
        else:
            self._idle.clear()

    def _service_fence(self, now: float) -> None:
        for window in list(self._fence):
            info = self._fence[window]
            pid = info["pid"]
            try:
                if not self.fns.is_window(window):
                    del self._fence[window]
                    continue
                if int(self.fns.window_pid(window)) != pid:
                    del self._fence[window]
                    continue
            except Exception:
                del self._fence[window]
                continue
            if not info["shown"]:
                try:
                    iconic = bool(self.fns.is_iconic(window))
                except Exception:
                    iconic = False
                if not iconic:
                    continue
                try:
                    owned = bool(self.fns.is_window(window)) and int(
                        self.fns.window_pid(window)
                    ) == pid
                except Exception:
                    owned = False
                if not owned:
                    del self._fence[window]
                    continue
                try:
                    accepted = bool(self.fns.show_no_activate(window))
                except Exception:
                    accepted = False
                info["shown"] = True
                info["tries"] = 1
                info["accepted"] = accepted
                info["at"] = now
                continue
            try:
                iconic = bool(self.fns.is_iconic(window))
            except Exception:
                iconic = False
            if info["accepted"] and not iconic:
                del self._fence[window]
                continue
            if (not info["accepted"]) or (now - info["at"] >= self.settle_s):
                if info["tries"] < 2:
                    try:
                        owned = bool(self.fns.is_window(window)) and int(
                            self.fns.window_pid(window)
                        ) == pid
                    except Exception:
                        owned = False
                    if not owned:
                        del self._fence[window]
                        continue
                    try:
                        accepted = bool(self.fns.show_no_activate(window))
                    except Exception:
                        accepted = False
                    info["tries"] = 2
                    info["accepted"] = accepted
                    info["at"] = now
                else:
                    del self._fence[window]

    def run(
        self,
        *,
        live_pids: Callable[[], Iterable[int]] | None = None,
        check_every_s: float = 1.0,
    ) -> dict:
        last = self.clock()
        while True:
            self.step()
            with self._lock:
                fence_empty = not self._fence
            if not self.armed:
                if fence_empty:
                    return self.summary()
                self.sleep(self.poll_s)
                continue
            if live_pids is not None and self.clock() - last >= check_every_s:
                last = self.clock()
                read_at = self.clock()
                try:
                    live = {int(pid) for pid in live_pids()}
                except Exception:
                    self.disarm("alive_unknown")
                    continue
                with self._lock:
                    keep = {
                        pid
                        for pid in self._pids
                        if pid in live or self._added_at.get(pid, 0.0) >= read_at
                    }
                    self._pids = keep
                    for pid in list(self._added_at):
                        if pid not in keep:
                            del self._added_at[pid]
                    empty = not self._pids
                if empty:
                    self.disarm("run_ended")
                    continue
            self.sleep(self._poll_sleep())

    def _poll_sleep(self) -> float:
        # After the watch the late phase polls at its own interval.
        if (
            self.late_poll_s is not None
            and self._end is not None
            and self.clock() >= self._end
        ):
            return self.late_poll_s
        return self.poll_s

    def give_back(
        self, fg: int, prev: int | None, pids: set[int], verified_pid: int
    ) -> tuple[str, bool, bool, dict[int, dict]]:
        start = self.clock()
        settle_at = start + self.settle_s
        give_up_at = start + self.unresolved_s
        posted: list[tuple[int, int]] = []
        seen: set[int] = set()
        tried: set[int] = set()
        departed = False
        target = fg
        target_pid = verified_pid

        while True:
            if target is not None and target not in tried:
                tried.add(target)
                try:
                    owner = int(self.fns.window_pid(target))
                except Exception:
                    owner = 0
                if owner == target_pid and owner in pids:
                    self._run_windows.add(target)
                    with self._disarm_lock:
                        if self._reason is None:
                            try:
                                posted_ok = bool(self.fns.minimize(target))
                            except Exception:
                                posted_ok = False
                            if posted_ok:
                                posted.append((target, owner))
                target = None
            before = self._read_foreground()
            if before != 0 and self._read_pid(before) not in pids:
                departed = True
            for window, pid in posted:
                if window in seen:
                    continue
                try:
                    if (
                        self.fns.is_window(window)
                        and int(self.fns.window_pid(window)) == pid
                        and self.fns.is_iconic(window)
                    ):
                        seen.add(window)
                except Exception:
                    pass
            after = self._read_foreground()
            after_pid = self._read_pid(after) if after != 0 else 0
            if after != 0 and after_pid not in pids:
                departed = True
            if (
                self.armed
                and after != 0
                and after_pid in pids
                and after not in tried
                and self.clock() < settle_at
            ):
                if self._verified(after_pid):
                    target = after
                    target_pid = after_pid
                    continue
            all_seen = all(
                window in seen or not self._owned(window, pid)
                for window, pid in posted
            )
            if all_seen and (departed or self.clock() >= settle_at):
                break
            if self.clock() >= give_up_at:
                break
            self.sleep(self.poll_s)

        restore_windows = [
            (window, pid) for window, pid in posted if window in seen
        ]
        fenced = {
            window: {
                "pid": pid,
                "shown": False,
                "accepted": None,
                "tries": 0,
                "at": 0.0,
            }
            for window, pid in posted
            if window not in seen and self._owned(window, pid)
        }
        accepted: dict[int, bool] = {}
        self._post_show(restore_windows, accepted)
        if self._settle(restore_windows, accepted, pids):
            departed = True
        still = [
            (window, pid)
            for window, pid in restore_windows
            if self._unresolved(window, pid, accepted)
        ]
        if still:
            self._post_show(still, accepted)
            if self._settle(restore_windows, accepted, pids):
                departed = True
        restored = (
            not any(
                self._unresolved(window, pid, accepted)
                for window, pid in restore_windows
            )
            and not fenced
        )
        front = self._read_foreground()
        if front != 0:
            front_pid = self._read_pid(front)
            if front_pid not in pids:
                departed = True
            if front == prev:
                outcome = "returned"
            elif front_pid not in pids:
                outcome = "elsewhere"
            else:
                outcome = "failed"
        else:
            outcome = "failed"
        return outcome, restored, departed, fenced

    def _owned(self, window: int, pid: int) -> bool:
        try:
            return bool(
                self.fns.is_window(window) and self.fns.window_pid(window) == pid
            )
        except Exception:
            return False

    def _unresolved(
        self, window: int, pid: int, accepted: dict[int, bool]
    ) -> bool:
        try:
            if not self.fns.is_window(window):
                return False
            if self.fns.window_pid(window) != pid:
                return False
            if accepted.get(window) is not True:
                return True
            return bool(self.fns.is_iconic(window))
        except Exception:
            return False

    def _post_show(
        self, windows: list[tuple[int, int]], accepted: dict[int, bool]
    ) -> None:
        for window, pid in windows:
            if not self._owned(window, pid):
                continue
            try:
                accepted[window] = bool(self.fns.show_no_activate(window))
            except Exception:
                accepted[window] = False

    def _settle(
        self,
        windows: list[tuple[int, int]],
        accepted: dict[int, bool],
        pids: set[int],
    ) -> bool:
        departed = False
        deadline = self.clock() + self.settle_s
        while True:
            front = self._read_foreground()
            if front != 0 and self._read_pid(front) not in pids:
                departed = True
            if any(
                accepted.get(window) is False
                for window, pid in windows
                if self._owned(window, pid)
            ):
                return departed
            if not any(
                self._unresolved(window, pid, accepted)
                for window, pid in windows
            ):
                return departed
            left = deadline - self.clock()
            if left <= 0:
                return departed
            self.sleep(min(self.poll_s, left))

    def _verified(self, pid: int) -> bool:
        if self.verify is None:
            return True
        try:
            return bool(self.verify(pid))
        except Exception:
            return False
