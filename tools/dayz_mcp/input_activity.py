"""Who is using a managed run's windows (ficha 250f, plan v2.1 §3.1).

The daemon samples, every SAMPLE_INTERVAL_S, the interactive session's
last-input tick (``GetLastInputInfo``), the process that owns the foreground
window, and -- where XInput is there -- the ``dwPacketNumber`` of the pads on
ports 0 to 3. An input counts for a run when the tick advanced, or a connected
pad's packet number moved, since the previous sample, and a window of one of
the run's registered processes was in the foreground at that sample or at the
previous one. Counting too much only delays a cut; counting too little could
cut a run a person is playing, so a doubt counts.

A tick that the empty mouse event of dayz_test_foreground left is not input
of a person: last_input_tick passes the tick through
window_foreground.person_input_tick, which gives back the tick of the
person's last input before it.

``GetLastInputInfo`` records the keyboard and the mouse, and not a pad, so
someone playing with only a pad would move no tick and read as idle while the
idle warden is watching (ficha 56f8). The packet number is XInput's own
counter of "this pad changed". A port read in both samples whose number moved
is input; a port that reads empty at either end is a pad connecting or
disconnecting, which is not input; and the epoch of a pad's input is the
sample's own instant, because the tick cannot date it. Asking an empty port is
expensive, so an empty port is only asked again every
XINPUT_EMPTY_PORT_RETRY_S. With no XInput DLL there is no pad read at all and
this module behaves as it did.

One case is not seen, and is declared (plan residue C1): a full focus
excursion shorter than one interval, where the run's window gains the focus,
gets input and loses it between two samples that both show another window.
A failed sample is bridged, so the same holds across a short gap of failed
samples. Input in other windows never counts for a run (D-81).

An identity that cannot be read is a doubt, and a doubt counts as possible
use: the lifecycle keeps such input apart and publishes the run as unknown.

Nothing here reads window titles, keys, buttons or axes: only the tick of the
last input, the pid of the foreground window, and the pads' packet numbers,
which are counters of change and not the pad state itself.
"""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from dayz_mcp import window_foreground


SAMPLE_INTERVAL_S = 0.25
# XInputGetState on a port with nothing plugged in is expensive, so an empty
# port is only asked again this often (ficha 56f8).
XINPUT_EMPTY_PORT_RETRY_S = 2.0
XINPUT_PORTS = 4
ERROR_DEVICE_NOT_CONNECTED = 1167
_TICK_MASK = 0xFFFFFFFF
_TICK_HALF = 0x80000000


@dataclass(frozen=True)
class Win32InputFns:
    """The Win32 reads, injectable so tests never touch the desktop.

    ``gamepad_packets`` is the optional one: the pads' ``dwPacketNumber`` on
    ports 0 to 3, with None for each port that is empty. It is None as a whole
    where there is no XInput DLL -- Linux included -- and then nothing but the
    tick and the foreground pid is read.
    """

    last_input_tick: Callable[[], int | None]
    tick_count: Callable[[], int]
    foreground_pid: Callable[[], int | None]
    gamepad_packets: Callable[[], tuple[int | None, ...]] | None = None


class XInputPorts:
    """The pads' ``dwPacketNumber`` on ports 0 to 3, empty ports throttled.

    ``XInputGetState`` on an empty port is expensive and most machines have
    nothing plugged in, so an empty port is only asked again every
    ``empty_retry_s``; a connected port is read at every sample, which is what
    makes a pad's movement visible. A port that answers anything but success
    (``ERROR_DEVICE_NOT_CONNECTED`` is the ordinary empty one) has no packet
    number and is throttled like an empty one, because a port that fails costs
    what an empty port costs.
    """

    def __init__(
        self,
        get_state: Callable[[int], tuple[int, int]],
        *,
        empty_retry_s: float = XINPUT_EMPTY_PORT_RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get_state = get_state
        self._empty_retry_s = empty_retry_s
        self._clock = clock
        self._asked_at: list[float | None] = [None] * XINPUT_PORTS
        self._packets: list[int | None] = [None] * XINPUT_PORTS

    def read(self) -> tuple[int | None, ...]:
        now = self._clock()
        for port in range(XINPUT_PORTS):
            asked_at = self._asked_at[port]
            if (
                self._packets[port] is None
                and asked_at is not None
                and now - asked_at < self._empty_retry_s
            ):
                continue
            self._asked_at[port] = now
            try:
                code, packet = self._get_state(port)
            except Exception:
                # A port that cannot be read has no packet number either, and
                # is retried after the interval like an empty one.
                self._packets[port] = None
                continue
            if code == 0 and isinstance(packet, int) and not isinstance(packet, bool):
                self._packets[port] = packet & _TICK_MASK
            else:
                self._packets[port] = None
        return tuple(self._packets)


def bind_real_win32() -> Win32InputFns:
    from ctypes import wintypes

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
    user32.GetLastInputInfo.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.GetTickCount.argtypes = []
    kernel32.GetTickCount.restype = wintypes.DWORD

    def last_input_tick() -> int | None:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        return window_foreground.person_input_tick(int(info.dwTime))

    def tick_count() -> int:
        return int(kernel32.GetTickCount())

    def foreground_pid() -> int | None:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            # No foreground window (activation in transit, a locked desktop):
            # nobody is using a run's window, which is a reading, not a failure.
            return None
        pid = wintypes.DWORD(0)
        if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
            # A window whose owner cannot be read is a failed read: the sample
            # must not pass for one without a run in front (review #125 F3).
            raise OSError(ctypes.get_last_error(), "GetWindowThreadProcessId failed")
        return int(pid.value)

    gamepad_packets: Callable[[], tuple[int | None, ...]] | None = None
    xinput = _load_xinput()
    if xinput is not None:
        try:
            gamepad_packets = _bind_xinput_packets(xinput)
        except (AttributeError, OSError, TypeError, ValueError):
            # An XInput DLL odd enough to not bind the call leaves the pads
            # unread instead of taking the tick and the focus down with it.
            gamepad_packets = None

    return Win32InputFns(
        last_input_tick, tick_count, foreground_pid, gamepad_packets
    )


def _load_xinput() -> Any:
    """The XInput DLL, or None: the 1.4 one first, 9.1.0 as the fallback."""

    for name in ("xinput1_4.dll", "xinput9_1_0.dll"):
        try:
            return ctypes.WinDLL(name, use_last_error=True)
        except (AttributeError, OSError):
            continue
    return None


def _as_int(value: Any) -> int:
    """An int out of a ctypes scalar or a plain int.

    Some ctypes builds give their scalar types no ``__int__``, so ``int(x)``
    on a DWORD raises there; the value is read directly instead.
    """

    return int(getattr(value, "value", value))


def _bind_xinput_packets(xinput: Any) -> Callable[[], tuple[int | None, ...]]:
    """``XInputGetState`` over ports 0 to 3, as packet numbers per port."""

    from ctypes import wintypes

    class _XINPUT_STATE(ctypes.Structure):
        # dwPacketNumber, then the XINPUT_GAMEPAD the DLL writes whether we
        # ask for it or not: 4 + 12 bytes, and only the counter is read.
        _fields_ = [
            ("dwPacketNumber", wintypes.DWORD),
            ("Gamepad", ctypes.c_ubyte * 12),
        ]

    xinput.XInputGetState.argtypes = [wintypes.DWORD, ctypes.POINTER(_XINPUT_STATE)]
    xinput.XInputGetState.restype = wintypes.DWORD

    def get_state(port: int) -> tuple[int, int]:
        state = _XINPUT_STATE()
        code = _as_int(xinput.XInputGetState(port, ctypes.byref(state)))
        return code, _as_int(state.dwPacketNumber)

    return XInputPorts(get_state).read


def real_win32() -> Win32InputFns | None:
    """The real reads on Windows; None elsewhere or when user32 cannot bind."""

    if sys.platform != "win32":
        return None
    try:
        return bind_real_win32()
    except (AttributeError, OSError):
        return None


@dataclass(frozen=True)
class InputSample:
    at: float
    ok: bool
    last_input_tick: int | None = None
    idle_ms: int | None = None
    foreground_pid: int | None = None
    gamepad_packets: tuple[int | None, ...] | None = None

    @property
    def last_input_epoch(self) -> float | None:
        if not self.ok or self.idle_ms is None:
            return None
        return self.at - self.idle_ms / 1000.0


def take_sample(fns: Win32InputFns, now: float) -> InputSample:
    """One sample. Any failed or implausible read makes it not ok.

    The pads are the exception: their read is an extra, and a failed one only
    loses the pads for this sample. The tick and the foreground pid are still
    a reading, so the sample stays ok (ficha 56f8).
    """

    try:
        last = fns.last_input_tick()
        tick = fns.tick_count()
        pid = fns.foreground_pid()
    except Exception:
        return InputSample(at=now, ok=False)
    if (
        not isinstance(last, int)
        or isinstance(last, bool)
        or not isinstance(tick, int)
        or isinstance(tick, bool)
    ):
        return InputSample(at=now, ok=False)
    idle_ms = (tick - last) & _TICK_MASK
    if idle_ms >= _TICK_HALF:
        # A last input "in the future" is not a reading this module trusts.
        return InputSample(at=now, ok=False)
    foreground = (
        pid
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
        else None
    )
    return InputSample(
        at=now,
        ok=True,
        last_input_tick=last & _TICK_MASK,
        idle_ms=idle_ms,
        foreground_pid=foreground,
        gamepad_packets=_read_packets(fns),
    )


def _read_packets(fns: Win32InputFns) -> tuple[int | None, ...] | None:
    """The pads' packet numbers, or None when there is nothing to read."""

    read = getattr(fns, "gamepad_packets", None)
    if read is None:
        return None
    try:
        packets = read()
    except Exception:
        return None
    if not isinstance(packets, tuple) or len(packets) != XINPUT_PORTS:
        return None
    return tuple(
        packet & _TICK_MASK
        if isinstance(packet, int) and not isinstance(packet, bool)
        else None
        for packet in packets
    )


def tick_advanced(before: int, after: int) -> bool:
    """True when ``after`` is a later GetTickCount value than ``before``."""

    delta = (after - before) & _TICK_MASK
    return 0 < delta < _TICK_HALF


def _pad_moved(before: InputSample, after: InputSample) -> bool:
    """True when a pad read at both samples changed its packet number.

    A port that reads None at either end is a pad that connected or
    disconnected, which is not input; a port read at both ends with the same
    number is a pad that has not moved.
    """

    left = before.gamepad_packets
    right = after.gamepad_packets
    if left is None or right is None or len(left) != len(right):
        return False
    return any(
        old is not None and new is not None and old != new
        for old, new in zip(left, right)
    )


class InputAttributor:
    """Attributes new input to the runs whose windows had the focus.

    ``owner_of(pid)`` answers ``(run_id, verified)`` for a registered process
    of an active run, or None when the pid is not (or no longer) one of them;
    a doubt about the identity comes back with ``verified`` False. It is only
    asked when there is new input.

    A failed sample never replaces the last good one, so a short gap is
    bridged: the next good sample is compared with the last good one. A gap
    longer than ``bridge_s`` attributes nothing; the lifecycle restarts the
    clocks of every run that may have been in use from the recovery instead.

    The pads are bridged the same way, over the last sample that could read
    them, because a sample whose pad read failed is still a good sample
    (ficha 56f8).
    """

    def __init__(self, bridge_s: float = 2.0) -> None:
        self._last_ok: InputSample | None = None
        self._last_pad: InputSample | None = None
        self._bridge_s = bridge_s

    def observe(
        self,
        sample: InputSample,
        owner_of: Callable[[int], tuple[str, bool] | None],
    ) -> list[tuple[str, float, bool]]:
        if not sample.ok:
            return []
        previous, self._last_ok = self._last_ok, sample
        if previous is None or sample.at - previous.at > self._bridge_s:
            # Nothing to compare with, or a gap the lifecycle already declares:
            # the pad chain starts again from here.
            self._last_pad = sample if sample.gamepad_packets is not None else None
            return []
        tick_new = (
            previous.last_input_tick is not None
            and sample.last_input_tick is not None
            and tick_advanced(previous.last_input_tick, sample.last_input_tick)
        )
        pad_peer: InputSample | None = None
        if sample.gamepad_packets is not None:
            candidate = self._last_pad
            if (
                candidate is not None
                and sample.at - candidate.at <= self._bridge_s
                and _pad_moved(candidate, sample)
            ):
                pad_peer = candidate
            self._last_pad = sample
        if not tick_new and pad_peer is None:
            return []
        epoch: float | None = sample.last_input_epoch if tick_new else None
        if epoch is None and pad_peer is not None:
            # The tick cannot date a pad's input: the sample's own instant is
            # the answer, and a doubt counts.
            epoch = sample.at
        if epoch is None:
            return []
        found: dict[str, tuple[str, float, bool]] = {}
        asked: set[int] = set()
        # Both ends count: with the focus moving from one run to another, the
        # input may belong to either, and a doubt counts (review #125 F5).
        ends: list[int | None] = [sample.foreground_pid]
        if tick_new:
            ends.append(previous.foreground_pid)
        if pad_peer is not None:
            ends.append(pad_peer.foreground_pid)
        for pid in ends:
            if pid is None or pid in asked:
                continue
            asked.add(pid)
            owner = owner_of(pid)
            if owner is None:
                continue
            run_id, verified = owner
            prior = found.get(run_id)
            if prior is None or (verified and not prior[2]):
                found[run_id] = (run_id, epoch, verified)
        return list(found.values())
