"""Bring a run's own DayZ client window to the front, once (inbox 8b1c).

capture_screenshot reads pixels without asking for the foreground: once it was
forced, with AttachThreadInput, ShowWindow and SetForegroundWindow as
fb-20260904-025027-8f76 records it, the live client kept running and
responding but showed no window and stopped polling, and no one call was
found to cause it. A client left behind other windows can keep its
terrain grey until someone brings it forward (8b1c). So this asks Windows once
with SetForegroundWindow, and reads GetForegroundWindow to say whether the
window came to the front and whether it was there at each read after that.

Windows grants that call to a background process only in the cases Microsoft
documents. The foreground lock time-out, once expired after the person's last
input, is one of them, but measured on two Windows 11 PCs (23H2 and 26H2)
SPI_GETFOREGROUNDLOCKTIMEOUT read 2147483647 ms, so it never expired and the
answer was denied every time. Another case is that the calling process
received the last input event: so, when the layer has the event (send_input),
one mouse event with every field at zero (INPUT_MOUSE: it moves nothing and
presses nothing) is sent with SendInput right before the ask, and only when
the idle time read first (input_idle_s) is at least MIN_IDLE_FOR_EVENT_S:
with less, the refusal protects a person typing or clicking in another
window. GetLastInputInfo records the event as the last input, so this module
remembers the event it sent that went in (written before SendInput runs, so a
reader that sees the tick while the call has not returned still gets the
person's, and the windows of earlier events of the same person tick are kept
until one is seen recorded or the person's tick moves) and
person_input_tick() gives back the tick of the person's last input for the
ticks it left; the three readers of that tick (this module's input_idle_s,
input_activity and launch_focus) pass it through it, and the event never
reads as input of a person. An event that fails changes nothing. A refusal
is the answer, and nothing here asks again: after a denial it is worth
trying again once nobody has touched the PC for MIN_IDLE_FOR_EVENT_S
seconds, or having the person click the DayZ window.
A minimized window is not asked for: bringing it back takes SW_RESTORE. The
windows of a process are the ones window_close lists. Win32 callables are
injectable so tests never touch the desktop.
"""

from __future__ import annotations

import ctypes
import math
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

from dayz_mcp import window_close

# The class of DayZ's render window, as mcp-grab.ps1 selects it.
DAYZ_WINDOW_CLASS = "DayZ"
MAX_HOLD_S = 10.0
SAMPLE_INTERVAL_S = 0.25
# How long the answer may take to show in GetForegroundWindow.
SETTLE_S = 0.5
# The empty mouse event counts as the last input: send it only once the person
# has been away this long, so a refusal still protects someone at the PC.
MIN_IDLE_FOR_EVENT_S = 10.0
# GetTickCount moves in steps of 15.625 ms, so the tick GetLastInputInfo gives
# for the empty mouse event can land one step after the read made right after
# SendInput.
EVENT_TICK_SLACK_MS = 16
_TICK_MASK = 0xFFFFFFFF


@dataclass(frozen=True)
class Win32ForegroundFns:
    class_name: Callable[[int], str]
    area: Callable[[int], int]
    is_iconic: Callable[[int], bool]
    set_foreground: Callable[[int], bool]
    foreground: Callable[[], int]
    last_error: Callable[[], int] | None = None
    foreground_lock_timeout_ms: Callable[[], int] | None = None
    input_idle_s: Callable[[], float] | None = None
    send_input: Callable[[], bool] | None = None


_REAL: Win32ForegroundFns | None = None

# The last empty mouse event that went in: the GetTickCount read right before
# SendInput, the one read right after it, and the tick of the last input by a
# person before it (translated, if an earlier event of ours left that tick).
# While SendInput runs it holds (before, before, person).
_LAST_EMPTY_EVENT: tuple[int, int, int] | None = None
# Events of the same person tick sent before the last one. SendInput can
# answer 1 without Windows recording the event (UIPI discards it, or the tick
# lands late), and the tick of the earlier event is still the last input then.
_EARLIER_EMPTY_EVENTS: tuple[tuple[int, int, int], ...] = ()
# One SendInput at a time: the in-flight entry is not another sender's to
# overwrite or restore.
_SEND_LOCK = threading.Lock()


def person_input_tick(tick: int) -> int:
    """The tick GetLastInputInfo would give if only a person touched the PC.

    GetLastInputInfo records the empty mouse event this module sends as
    input. A tick between the two GetTickCount reads taken around SendInput,
    with EVENT_TICK_SLACK_MS at the end, is that event: the tick of the
    person's last input before it is returned instead. Events of the same
    person tick sent before it keep their windows too. Any other tick is
    returned as given. Subtractions are modulo 2**32, as GetTickCount wraps
    there every 49.7 days.
    """

    event = _LAST_EMPTY_EVENT
    if event is None:
        return tick
    for before, after, person in (event, *_EARLIER_EMPTY_EVENTS):
        elapsed = (tick - before) & _TICK_MASK
        span = ((after - before) & _TICK_MASK) + EVENT_TICK_SLACK_MS
        if elapsed <= span:
            return person
    return tick


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", wintypes.DWORD)]


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _Input(ctypes.Structure):
    # The union of INPUT with its largest member, MOUSEINPUT: 40 bytes in 64
    # bits and 28 in 32, as SendInput expects.
    class _InputUnion(ctypes.Union):
        _fields_ = [("mi", _MouseInput)]

    _fields_ = [("type", wintypes.DWORD), ("u", _InputUnion)]


def bind_real_win32() -> Win32ForegroundFns:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    system_parameters_info = getattr(user32, "SystemParametersInfoW", None)
    if system_parameters_info is not None:
        system_parameters_info.argtypes = [
            wintypes.UINT,
            wintypes.UINT,
            wintypes.LPVOID,
            wintypes.UINT,
        ]
        system_parameters_info.restype = wintypes.BOOL
    get_last_input_info = getattr(user32, "GetLastInputInfo", None)
    if get_last_input_info is not None:
        get_last_input_info.argtypes = [ctypes.POINTER(_LastInputInfo)]
        get_last_input_info.restype = wintypes.BOOL
    send_input = getattr(user32, "SendInput", None)
    if send_input is not None:
        send_input.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
        send_input.restype = wintypes.UINT
    kernel32: ctypes.WinDLL | None = None

    def class_name(hwnd: int) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        if not user32.GetClassNameW(hwnd, buffer, len(buffer)):
            return ""
        return buffer.value

    def area(hwnd: int) -> int:
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return 0
        return max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)

    def set_foreground(hwnd: int) -> bool:
        # Clear the per-thread copy so a refusal that sets nothing reads 0.
        ctypes.set_last_error(0)
        return bool(user32.SetForegroundWindow(hwnd))

    def foreground_lock_timeout_ms() -> int:
        value = wintypes.DWORD()
        if not user32.SystemParametersInfoW(0x2000, 0, ctypes.byref(value), 0):
            raise OSError("SystemParametersInfoW failed")
        return int(value.value)

    def tick_count() -> int:
        nonlocal kernel32
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetTickCount.argtypes = []
            kernel32.GetTickCount.restype = wintypes.DWORD
        return int(kernel32.GetTickCount())

    def last_input_tick() -> int:
        info = _LastInputInfo()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            raise OSError("GetLastInputInfo failed")
        return int(info.dwTime)

    def input_idle_s() -> float:
        person = person_input_tick(last_input_tick())
        return ((tick_count() - person) & _TICK_MASK) / 1000.0

    def send_empty_mouse_input() -> bool:
        global _LAST_EMPTY_EVENT, _EARLIER_EMPTY_EVENTS
        event = _Input()
        event.type = 0  # INPUT_MOUSE: no movement, no button, every field zero
        with _SEND_LOCK:
            person = person_input_tick(last_input_tick())
            before = tick_count()
            prior = _LAST_EMPTY_EVENT
            saved = (_LAST_EMPTY_EVENT, _EARLIER_EMPTY_EVENTS)
            earlier = (
                (prior, *_EARLIER_EMPTY_EVENTS)
                if prior is not None and prior[2] == person
                else ()
            )
            # In flight: SendInput sets the tick before it returns, so a
            # reader in between must already find this window.
            _EARLIER_EMPTY_EVENTS = earlier
            _LAST_EMPTY_EVENT = (before, before, person)
            try:
                sent = user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(event))
            except BaseException:
                _LAST_EMPTY_EVENT, _EARLIER_EMPTY_EVENTS = saved
                raise
            if not sent:
                _LAST_EMPTY_EVENT, _EARLIER_EMPTY_EVENTS = saved
                return False
            after = tick_count()
            _LAST_EMPTY_EVENT = (before, after, person)
            try:
                recorded = last_input_tick()
            except Exception:
                return True
            if ((recorded - before) & _TICK_MASK) <= (
                ((after - before) & _TICK_MASK) + EVENT_TICK_SLACK_MS
            ):
                # Windows recorded this event: the earlier windows are out of
                # reach until the tick wraps.
                _EARLIER_EMPTY_EVENTS = ()
            return True

    return Win32ForegroundFns(
        class_name=class_name,
        area=area,
        is_iconic=lambda hwnd: bool(user32.IsIconic(hwnd)),
        set_foreground=set_foreground,
        foreground=lambda: int(user32.GetForegroundWindow() or 0),
        last_error=lambda: int(ctypes.get_last_error()),
        foreground_lock_timeout_ms=foreground_lock_timeout_ms,
        input_idle_s=input_idle_s,
        send_input=send_empty_mouse_input if send_input is not None else None,
    )


def real_win32() -> Win32ForegroundFns:
    global _REAL
    if _REAL is None:
        _REAL = bind_real_win32()
    return _REAL


def client_window(
    pid: int,
    *,
    windows: window_close.Win32WindowFns | None = None,
    fns: Win32ForegroundFns | None = None,
) -> int | None:
    """The largest visible DayZ window of ``pid``, as the window grab picks it."""

    api = fns if fns is not None else real_win32()
    found: list[tuple[int, int]] = []
    for hwnd, _pid in window_close.list_visible_top_level_windows((pid,), fns=windows):
        if api.class_name(hwnd) != DAYZ_WINDOW_CLASS:
            continue
        size = api.area(hwnd)
        if size > 0:
            found.append((size, hwnd))
    if not found:
        return None
    return max(found)[1]


def is_minimized(hwnd: int, *, fns: Win32ForegroundFns | None = None) -> bool:
    api = fns if fns is not None else real_win32()
    return bool(api.is_iconic(hwnd))


def _send_empty_mouse_event(api: Win32ForegroundFns) -> None:
    """Send the empty mouse event when the layer has it and the PC is idle.

    Read input_idle_s first: the event counts as the last input for
    GetLastInputInfo, so only MIN_IDLE_FOR_EVENT_S of it or more sends it.
    An event that fails changes nothing.
    """

    if api.send_input is None or api.input_idle_s is None:
        return
    try:
        idle_s = float(api.input_idle_s())
    except Exception:
        return
    if not (idle_s >= MIN_IDLE_FOR_EVENT_S):
        return
    try:
        api.send_input()
    except Exception:
        pass


def set_foreground(
    hwnd: int,
    pid: int,
    *,
    windows: window_close.Win32WindowFns | None = None,
    fns: Win32ForegroundFns | None = None,
) -> bool | None:
    """Call SetForegroundWindow once while ``hwnd`` still belongs to ``pid``.

    The window's pid is read right before the call, and the empty mouse event
    goes right before it (see _send_empty_mouse_event). None means it was not
    asked: the window is gone or belongs to another process now.
    """

    listing = windows if windows is not None else window_close.real_win32()
    api = fns if fns is not None else real_win32()
    if int(listing.window_pid(hwnd)) != int(pid):
        return None
    _send_empty_mouse_event(api)
    return bool(api.set_foreground(hwnd))


def set_foreground_with_last_error(
    hwnd: int,
    pid: int,
    *,
    windows: window_close.Win32WindowFns | None = None,
    fns: Win32ForegroundFns | None = None,
) -> tuple[bool | None, int | None]:
    """Call SetForegroundWindow once, as set_foreground does, and read the
    last error right after the call, before any other call on the layer.

    The granted value is what set_foreground returns, and None for it means
    the window was not asked. The last error is None when the layer has no
    such read or that read fails.
    """

    listing = windows if windows is not None else window_close.real_win32()
    api = fns if fns is not None else real_win32()
    if int(listing.window_pid(hwnd)) != int(pid):
        return None, None
    _send_empty_mouse_event(api)
    granted = bool(api.set_foreground(hwnd))
    if api.last_error is None:
        return granted, None
    try:
        return granted, int(api.last_error())
    except Exception:
        return granted, None


def read_limit(hold_s: float) -> int:
    """More reads than one watch makes while its clock runs (Codex F9): each
    sleep lasts at least what it asks for, and 8 spare reads cover a reading
    that lands a hair before a deadline."""

    return math.ceil((SETTLE_S + hold_s) / SAMPLE_INTERVAL_S) + 8


def watch(
    hwnd: int,
    hold_s: float,
    *,
    fns: Win32ForegroundFns | None = None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, float]:
    """Read the foreground window until a read made ``hold_s`` seconds or more
    after the first one that showed ``hwnd``.

    The first read is made at once. Between two reads it sleeps
    SAMPLE_INTERVAL_S, less before a read due at a deadline, and a thread that
    wakes late reads late, so that read can come after its deadline, never
    before it (Codex F1). ``denied`` when no read showed ``hwnd`` up to the
    first one made SETTLE_S or more after the first, and a window that read
    sees counts (Codex F10). After the first read that showed ``hwnd``,
    ``foreground`` when every read showed it up to the first one made
    ``hold_s`` or more after it, and ``lost`` when one showed another window.
    held_s is the time from the first to the last read that showed ``hwnd``,
    rounded to hundredths. A change between two reads is not seen. The clock
    is perf_counter: time.monotonic of Python 3.11 on Windows ticks every
    15.625 ms, which let a read come before its deadline and held_s count
    more than passed (Codex F8). A clock that has not reached the deadlines
    after read_limit(hold_s) reads is not running, and RuntimeError says so
    (Codex F9).
    """

    api = fns if fns is not None else real_win32()
    reads = read_limit(hold_s)

    def next_read(deadline: float) -> float:
        nonlocal reads
        reads -= 1
        if reads < 0:
            raise RuntimeError("foreground_clock_stalled")
        # One clock reading sets the sleep, so it is never negative (Codex F6).
        left = deadline - clock()
        if left > 0:
            sleep(min(SAMPLE_INTERVAL_S, left))
        return clock()

    read_at = clock()
    settle = read_at + SETTLE_S
    while api.foreground() != hwnd:
        if read_at >= settle:
            return "denied", 0.0
        read_at = next_read(settle)
    shown = last_seen = read_at = clock()
    deadline = shown + hold_s
    while read_at < deadline:
        read_at = next_read(deadline)
        if api.foreground() != hwnd:
            return "lost", round(last_seen - shown, 2)
        last_seen = read_at
    return "foreground", round(last_seen - shown, 2)
