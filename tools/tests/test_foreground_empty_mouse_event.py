"""dayz_test_foreground sends one empty mouse event right before the ask (8b1c).

On the two Windows 11 PCs (23H2 and 26H2) where it was measured,
SPI_GETFOREGROUNDLOCKTIMEOUT read 2147483647 ms, so the foreground lock time-out
never lets the background daemon take the foreground and the verb answered denied
every time. Measured in the game: one SendInput mouse event with every field at
zero right before SetForegroundWindow makes the calling process the one that
received the last input event, another case Microsoft documents, and the window
came to the front at the first try.

Contract pinned here, through the real foreground_run path with a fake Win32 layer:
- the empty mouse event is sent once, right before the single ask, and only when
  the input_idle_s read first is at least window_foreground.MIN_IDLE_FOR_EVENT_S (10 s);
- a shorter idle time, an idle read that fails, or a layer without that read or
  without the event sends no event and asks once, as before;
- an event that answers 0 or raises changes nothing: one ask, same answer;
- a window of another pid, a minimized window and a window that is gone are not
  asked for, so no event is sent;
- the event counts as input for GetLastInputInfo, so window_foreground keeps one
  tuple of event windows (the two GetTickCount reads around SendInput and the
  person's tick before it) and person_input_tick gives that tick back for the
  ticks a window holds, with EVENT_TICK_SLACK_MS at the end, modulo 2**32; a
  person's later input, a tick outside every window and an event that did not go
  in are not translated;
- the new window is in the tuple before SendInput runs, open at the end (after
  is None: any tick from its first read on is ours until SendInput returns) and
  the memory is put back as it was when SendInput answers 0 or raises; the
  tuple never holds more than two windows, the new one and the one holding the
  tick read just before the send, so a second event whose SendInput answers 1
  without Windows recording it (UIPI) or whose tick lands after SendInput
  returns, and a reader that held the first event's tick, still read the
  person's tick;
- the three readers of the last-input tick (window_foreground's input_idle_s,
  input_activity's last_input_tick and launch_focus's idle_s) pass it through
  person_input_tick: a denied answer carries the person's idle time, a second
  call decides its 10 s with the person's time, a sample of input_activity
  after the event adds nothing to human_input and a person's input afterwards
  does;
- on Windows bind_real_win32 binds SendInput with its argument types, the INPUT
  structure is 40 bytes in 64 bits and 28 in 32, and the event it passes has type
  0 and every field at zero.

Nothing here touches the real desktop: Win32 is a fake, the module's memory of
the last event is left as it was at the end of each test, and the module builds
its own lifecycle and fake desktop from the shared helper modules (the suite does
not let one test module import another: test_suite_structure).
"""

from __future__ import annotations

import ctypes
import dataclasses
import sys
import unittest
from ctypes import wintypes
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable
from unittest import mock

from dayz_mcp import input_activity, launch_focus, window_close, window_foreground
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore, RunRecord
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.process_lifecycle_helpers import (
    IDENTITY_A,
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate
from tests._tiers import slow_test

RUN_ID = "run-front"
OTHER = 7
CLIENT_WINDOW = 420
# sizeof(INPUT) of this process: DWORD type, padding and MOUSEINPUT.
INPUT_SIZE = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
_TICK_MASK = 0xFFFFFFFF


class _Desktop:
    """Top-level windows, the foreground window and every call the verb makes on the layer, in order."""

    def __init__(self) -> None:
        self.windows = {
            410: {"pid": 41, "cls": "DayZ", "area": 99999, "iconic": False},
            CLIENT_WINDOW: {"pid": 42, "cls": "DayZ", "area": 5000, "iconic": False},
            421: {"pid": 42, "cls": "ConsoleWindowClass", "area": 9000, "iconic": False},
        }
        self.front = OTHER
        self.grant = True
        self.shows = True
        # Idle times the layer answers in turn; self.idle once they run out.
        self.idles: list[float] = []
        self.idle = 3545.0
        self.idle_fails = False
        # What the empty mouse event answers; false is SendInput's 0.
        self.sends = True
        self.send_fails = False
        # A pid the window passes to between the listing and the ask.
        self.passes_to: int | None = None
        self.calls: list[str] = []
        self.asks: list[int] = []

    def window_fns(self) -> window_close.Win32WindowFns:
        def enum_windows(callback) -> bool:
            for hwnd in list(self.windows):
                if not callback(hwnd):
                    return False
            return True

        def post_message(*_args) -> bool:
            raise AssertionError("the verb posted a window message")

        return window_close.Win32WindowFns(
            enum_windows=enum_windows,
            window_pid=lambda hwnd: int(self.windows.get(hwnd, {}).get("pid", 0)),
            is_visible=lambda hwnd: hwnd in self.windows,
            post_message=post_message,
        )

    def foreground_fns(
        self, *, with_read: bool = True, with_event: bool = True
    ) -> window_foreground.Win32ForegroundFns:
        def is_iconic(hwnd: int) -> bool:
            self.calls.append("iconic")
            if self.passes_to is not None:
                self.windows[hwnd]["pid"] = self.passes_to
            return bool(self.windows[hwnd]["iconic"])

        def set_foreground(hwnd: int) -> bool:
            self.calls.append("ask")
            self.asks.append(hwnd)
            if self.shows:
                self.front = hwnd
            return self.grant

        def foreground() -> int:
            self.calls.append("front")
            return self.front

        def input_idle_s() -> float:
            self.calls.append("idle")
            if self.idle_fails:
                raise OSError("GetLastInputInfo failed")
            if self.idles:
                return self.idles.pop(0)
            return self.idle

        def send_input() -> bool:
            self.calls.append("send")
            if self.send_fails:
                raise OSError("SendInput failed")
            return self.sends

        base = window_foreground.Win32ForegroundFns(
            class_name=lambda hwnd: str(self.windows[hwnd]["cls"]),
            area=lambda hwnd: int(self.windows[hwnd]["area"]),
            is_iconic=is_iconic,
            set_foreground=set_foreground,
            foreground=foreground,
        )
        return dataclasses.replace(
            base,
            input_idle_s=input_idle_s if with_read else None,
            send_input=send_input if with_event else None,
        )


class _EventMemoryCase(unittest.TestCase):
    """Starts each test with no remembered event and leaves the module as it was."""

    def setUp(self) -> None:
        saved: tuple[tuple[int, int | None, int], ...] = getattr(
            window_foreground, "_EMPTY_EVENT_WINDOWS", ()
        )
        window_foreground._EMPTY_EVENT_WINDOWS = ()
        self.addCleanup(self._restore_event_memory, saved)

    @staticmethod
    def _restore_event_memory(saved: tuple[tuple[int, int | None, int], ...]) -> None:
        window_foreground._EMPTY_EVENT_WINDOWS = saved


class _LifecycleCase(_EventMemoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        game = root / "DayZ"
        game.mkdir()
        for name in ("DayZDiag_x64.exe", "DayZ_BE.exe", "DayZ_x64.exe", "DayZServer_x64.exe"):
            (game / name).write_bytes(b"")
        paths = RuntimePaths(root / "runtime", root / "runtime" / "audit", root / "runtime" / "coordination.json",
                             root / "runtime" / "runs.json")
        audit = AuditSink()
        self.coordinator = SessionCoordinator(token_fn=lambda: "token-A", id_fn=lambda: "lease-A", audit=audit)
        status, acquired = self.coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(status, 200)
        self.token = acquired["lease_token"]
        store = RunManifestStore(paths)
        self.guard = FakeGuard()
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=store,
            audit=audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
        )
        self.desktop = _Desktop()
        self.lifecycle.window_fns = self.desktop.window_fns()
        self.lifecycle.foreground_fns = self.desktop.foreground_fns()
        records = (process(41, role="server"), process(42))
        for record in records:
            self.guard.snapshots[record.pid] = snapshot(record)
        store.add(RunRecord(RUN_ID, "A", "lease-A", "RUNNING", "same", "@SameMod", "profiles", "mission",
                            list(records)))

    def foreground(self, hold_s: float = 0.0) -> dict[str, object]:
        return self.lifecycle.foreground_run(IDENTITY_A, self.token, RUN_ID, hold_s)

    def deny(self) -> None:
        self.desktop.grant = False
        self.desktop.shows = False


class _Tick:
    """A fake GetTickCount and GetLastInputInfo, modulo 2**32, and a fake clock step."""

    def __init__(self, tick: int, person_idle_ms: int) -> None:
        self.tick = tick & _TICK_MASK
        self.last_input = (self.tick - person_idle_ms) & _TICK_MASK
        # What the fake SendInput answers: 1, 0, or the exception it raises.
        self.send: object = 1
        # Milliseconds the system clock moves during the SendInput call.
        self.during_send_ms = 0
        # False: SendInput answers 1 and GetLastInputInfo keeps what it had,
        # as when UIPI discards the event.
        self.record = True
        # Called inside SendInput once the event is recorded, before it returns.
        self.during_send: Callable[[], None] | None = None
        self.sent = 0

    def advance(self, ms: int) -> None:
        self.tick = (self.tick + ms) & _TICK_MASK

    def person_types(self) -> None:
        self.last_input = self.tick


class _Function:
    """A function of the fake DLLs: callable, and argtypes and restype can be set on it."""

    def __init__(self, body: Callable[..., int] | None = None) -> None:
        self.body = body

    def __call__(self, *args: object) -> int:
        return 0 if self.body is None else self.body(*args)


class _Dll:
    """A fake DLL: the named functions are given, any other returns 0."""

    def __init__(self, **functions: Callable[..., int]) -> None:
        for name, body in functions.items():
            setattr(self, name, _Function(body))

    def __getattr__(self, name: str) -> _Function:
        function = _Function()
        setattr(self, name, function)
        return function


def _fake_windll(
    tick: _Tick,
    *,
    hwnd: int = CLIENT_WINDOW,
    pid: int = 42,
    tick_count: Callable[[], int] | None = None,
):
    """A fake ctypes.WinDLL over ``tick``: user32 and kernel32, nothing real."""

    def send_input(count: int, events: Any, size: int) -> int:
        tick.sent += 1
        if isinstance(tick.send, BaseException):
            raise tick.send
        if not tick.send:
            return 0
        # The empty mouse event becomes the last input, as Windows records it.
        tick.advance(tick.during_send_ms)
        if tick.record:
            tick.last_input = tick.tick
        if tick.during_send is not None:
            tick.during_send()
        return 1

    def get_last_input_info(ref: Any) -> int:
        ref._obj.dwTime = tick.last_input
        return 1

    def foreground_window() -> int:
        return hwnd

    def window_pid(_hwnd: int, ref: Any) -> int:
        ref._obj.value = pid
        return 77

    libraries = {
        "user32": _Dll(
            SendInput=send_input,
            GetLastInputInfo=get_last_input_info,
            GetForegroundWindow=foreground_window,
            GetWindowThreadProcessId=window_pid,
        ),
        "kernel32": _Dll(GetTickCount=tick_count or (lambda: tick.tick)),
    }

    def windll(name: str, use_last_error: bool = False) -> _Dll:
        if name not in libraries:
            raise OSError("no such library: " + name)
        return libraries[name]

    return windll


class EmptyMouseEventTest(_LifecycleCase):
    def test_the_event_goes_right_before_the_ask_once_the_pc_has_been_idle_10_s(self) -> None:
        self.assertEqual(window_foreground.MIN_IDLE_FOR_EVENT_S, 10.0)
        result = self.foreground()
        self.assertEqual(result, {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0})
        self.assertEqual(self.desktop.calls, ["iconic", "idle", "send", "ask", "front"])
        self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_exactly_10_s_of_idle_still_sends_the_event(self) -> None:
        self.desktop.idle = window_foreground.MIN_IDLE_FOR_EVENT_S
        self.foreground()
        self.assertEqual(self.desktop.calls, ["iconic", "idle", "send", "ask", "front"])

    def test_a_person_at_the_pc_keeps_the_event_away(self) -> None:
        for idle in (3.0, window_foreground.MIN_IDLE_FOR_EVENT_S - 0.001):
            with self.subTest(idle=idle):
                self.desktop = _Desktop()
                self.desktop.idle = idle
                self.lifecycle.window_fns = self.desktop.window_fns()
                self.lifecycle.foreground_fns = self.desktop.foreground_fns()
                result = self.foreground()
                self.assertEqual(result["state"], "foreground")
                self.assertEqual(self.desktop.calls, ["iconic", "idle", "ask", "front"])
                self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_an_idle_time_that_cannot_be_read_asks_without_the_event(self) -> None:
        self.desktop.idle_fails = True
        result = self.foreground()
        self.assertEqual(result, {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0})
        self.assertEqual(self.desktop.calls, ["iconic", "idle", "ask", "front"])
        self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_an_idle_time_that_is_not_a_number_asks_without_the_event(self) -> None:
        self.desktop.idle = float("nan")
        result = self.foreground()
        self.assertEqual(result, {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0})
        self.assertEqual(self.desktop.calls, ["iconic", "idle", "ask", "front"])
        self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    @slow_test
    def test_denied_without_a_readable_idle_time_is_the_same_as_before(self) -> None:
        self.desktop.idle_fails = True
        self.deny()
        self.assertEqual(
            self.foreground(),
            {
                "run_id": RUN_ID,
                "state": "denied",
                "granted": False,
                "held_s": 0.0,
                "last_error": None,
                "foreground_lock_timeout_ms": None,
                "input_idle_s": None,
                "minimized": False,
            },
        )
        self.assertEqual(self.desktop.calls.count("send"), 0)
        self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_a_layer_without_the_read_or_without_the_event_is_as_before(self) -> None:
        for label, read, event, calls in (
            ("no idle read", False, True, ["iconic", "ask", "front"]),
            ("no event", True, False, ["iconic", "ask", "front"]),
        ):
            with self.subTest(layer=label):
                self.desktop = _Desktop()
                self.lifecycle.window_fns = self.desktop.window_fns()
                self.lifecycle.foreground_fns = self.desktop.foreground_fns(
                    with_read=read, with_event=event
                )
                result = self.foreground()
                self.assertEqual(
                    result, {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0}
                )
                self.assertEqual(self.desktop.calls, calls)
                self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_an_event_that_answers_zero_or_raises_changes_nothing(self) -> None:
        for label, fails, answer, calls in (
            ("zero", False, False, ["iconic", "idle", "send", "ask", "front"]),
            ("raises", True, True, ["iconic", "idle", "send", "ask", "front"]),
        ):
            with self.subTest(event=label):
                self.desktop = _Desktop()
                self.desktop.send_fails = fails
                self.desktop.sends = answer
                self.lifecycle.window_fns = self.desktop.window_fns()
                self.lifecycle.foreground_fns = self.desktop.foreground_fns()
                result = self.foreground()
                self.assertEqual(
                    result, {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0}
                )
                self.assertEqual(self.desktop.calls, calls)
                self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    @slow_test
    def test_a_denied_answer_after_a_failed_event_is_the_same_as_before(self) -> None:
        for label, fails, answer in (("zero", False, False), ("raises", True, True)):
            with self.subTest(event=label):
                self.desktop = _Desktop()
                self.desktop.send_fails = fails
                self.desktop.sends = answer
                self.lifecycle.window_fns = self.desktop.window_fns()
                self.lifecycle.foreground_fns = self.desktop.foreground_fns()
                self.deny()
                result = self.foreground()
                self.assertEqual(
                    result,
                    {
                        "run_id": RUN_ID,
                        "state": "denied",
                        "granted": False,
                        "held_s": 0.0,
                        "last_error": None,
                        "foreground_lock_timeout_ms": None,
                        "input_idle_s": 3545.0,
                        "minimized": False,
                    },
                )
                self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_a_window_that_is_not_the_clients_gets_no_event(self) -> None:
        self.desktop.passes_to = 43
        result = self.foreground()
        self.assertEqual((result.get("error"), result.get("_http_status")), ("window_not_found", 404))
        self.assertEqual(self.desktop.calls, ["iconic"])
        self.assertEqual(self.desktop.asks, [])

    def test_a_minimized_window_gets_no_event(self) -> None:
        self.desktop.windows[CLIENT_WINDOW]["iconic"] = True
        result = self.foreground()
        self.assertEqual(result, {"run_id": RUN_ID, "state": "minimized", "granted": None, "held_s": 0.0})
        self.assertEqual(self.desktop.calls, ["iconic"])
        self.assertEqual(self.desktop.asks, [])

    def test_a_window_that_is_gone_gets_no_event(self) -> None:
        del self.desktop.windows[CLIENT_WINDOW]
        result = self.foreground()
        self.assertEqual((result.get("error"), result.get("_http_status")), ("window_not_found", 404))
        self.assertEqual(self.desktop.calls, [])
        self.assertEqual(self.desktop.asks, [])

    def use_real_idle_and_event(self, tick: _Tick) -> None:
        """The layer's idle read and event are the real ones over ``tick``."""

        patcher = mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        bound = window_foreground.bind_real_win32()
        self.lifecycle.foreground_fns = dataclasses.replace(
            self.desktop.foreground_fns(),
            input_idle_s=bound.input_idle_s,
            send_input=bound.send_input,
        )

    @slow_test
    def test_a_denied_answer_carries_the_persons_idle_and_not_the_events(self) -> None:
        # After the event the raw read would give 0.0; the answer must carry
        # the person's idle time, as the real layer's input_idle_s reads it.
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        self.use_real_idle_and_event(tick)
        self.deny()
        result = self.foreground()
        self.assertEqual(
            result,
            {
                "run_id": RUN_ID,
                "state": "denied",
                "granted": False,
                "held_s": 0.0,
                "last_error": None,
                "foreground_lock_timeout_ms": None,
                "input_idle_s": 3545.0,
                "minimized": False,
            },
        )
        self.assertEqual(tick.sent, 1)
        self.assertEqual(self.desktop.asks, [CLIENT_WINDOW])

    def test_a_second_call_soon_after_the_event_decides_its_10_s_with_the_persons_time(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        self.use_real_idle_and_event(tick)
        self.assertEqual(self.foreground()["state"], "foreground")
        self.assertEqual(tick.sent, 1)
        tick.advance(2_000)
        self.assertEqual(self.foreground()["state"], "foreground")
        self.assertEqual(tick.sent, 2)
        self.assertEqual(self.desktop.asks, [CLIENT_WINDOW, CLIENT_WINDOW])


class PersonInputTickTest(_EventMemoryCase):
    def bind(self, tick: _Tick) -> window_foreground.Win32ForegroundFns:
        patcher = mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return window_foreground.bind_real_win32()

    def test_with_no_event_the_tick_is_returned_as_given(self) -> None:
        self.assertEqual(window_foreground._EMPTY_EVENT_WINDOWS, ())
        for value in (0, 500, 5_000_000, 0xFFFFFFFF):
            with self.subTest(tick=value):
                self.assertEqual(window_foreground.person_input_tick(value), value)

    def test_the_event_tick_reads_as_the_persons_previous_input(self) -> None:
        self.assertEqual(window_foreground.EVENT_TICK_SLACK_MS, 16)
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        tick.during_send_ms = 15
        fns = self.bind(tick)
        self.assertEqual(fns.input_idle_s(), 3545.0)
        self.assertIs(fns.send_input(), True)
        # The fake event put last_input at the tick read after SendInput.
        self.assertEqual(tick.last_input, 5_000_015)
        person = 5_000_000 - 3_545_000
        # The start, the end and the 16 ms margin of the event read as the
        # person's; the tick after the margin is a reading of its own.
        for at in (5_000_000, 5_000_007, 5_000_015, 5_000_015 + 16):
            with self.subTest(tick=at):
                self.assertEqual(window_foreground.person_input_tick(at), person)
        self.assertEqual(window_foreground.person_input_tick(5_000_015 + 17), 5_000_032)
        # The person's own tick, before the event, is theirs.
        self.assertEqual(window_foreground.person_input_tick(person), person)
        # After the event the idle time is still the person's.
        self.assertEqual(fns.input_idle_s(), 3545.015)

    def test_a_persons_input_after_the_event_reads_as_itself(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        tick.advance(17)
        tick.person_types()
        self.assertEqual(window_foreground.person_input_tick(tick.last_input), 5_000_017)
        self.assertEqual(fns.input_idle_s(), 0.0)

    def test_two_events_in_a_row_keep_the_persons_tick(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        first = window_foreground._EMPTY_EVENT_WINDOWS
        self.assertEqual(first, ((5_000_000, 5_000_000, 1_455_000),))
        tick.advance(500)
        self.assertIs(fns.send_input(), True)
        second = window_foreground._EMPTY_EVENT_WINDOWS
        self.assertEqual(second, ((5_000_500, 5_000_500, 1_455_000), first[0]))
        self.assertEqual(window_foreground.person_input_tick(5_000_500), 1_455_000)
        self.assertEqual(fns.input_idle_s(), 3545.5)

    def test_a_person_between_two_events_is_the_tick_kept(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        tick.advance(200)
        tick.person_types()
        typed = tick.tick
        # The person is at the PC: a send this soon is refused.
        tick.advance(300)
        self.assertIs(fns.send_input(), False)
        # Once the person has been idle MIN_IDLE_FOR_EVENT_S, the kept tick is theirs.
        tick.advance(10_000)
        self.assertIs(fns.send_input(), True)
        self.assertEqual(
            window_foreground._EMPTY_EVENT_WINDOWS, ((5_010_500, 5_010_500, typed),)
        )
        self.assertEqual(window_foreground.person_input_tick(tick.tick), typed)

    def test_the_ticks_wrap_modulo_2_to_32(self) -> None:
        tick = _Tick(tick=0xFFFFF000, person_idle_ms=61_440)
        tick.during_send_ms = 0x1100
        fns = self.bind(tick)
        self.assertEqual(tick.last_input, 0xFFFF0000)
        self.assertIs(fns.send_input(), True)
        self.assertEqual(tick.tick, 0x100)
        person = 0xFFFF0000
        self.assertEqual(window_foreground.person_input_tick(0xFFFFF000), person)
        self.assertEqual(window_foreground.person_input_tick(0x100), person)
        self.assertEqual(window_foreground.person_input_tick(0x100 + 16), person)
        self.assertEqual(window_foreground.person_input_tick(0x100 + 17), 0x100 + 17)
        self.assertEqual(fns.input_idle_s(), 65.792)

    def test_an_event_that_did_not_go_in_is_not_remembered(self) -> None:
        for label, answer in (("zero", 0), ("raises", OSError("SendInput failed"))):
            with self.subTest(answer=label):
                tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
                tick.send = answer
                fns = self.bind(tick)
                if isinstance(answer, BaseException):
                    with self.assertRaises(OSError):
                        fns.send_input()
                else:
                    self.assertIs(fns.send_input(), False)
                self.assertEqual(window_foreground._EMPTY_EVENT_WINDOWS, ())
                self.assertEqual(window_foreground.person_input_tick(5_000_000), 5_000_000)

    def test_a_reader_during_send_input_reads_the_persons_tick(self) -> None:
        # The daemon's sampler can read between SendInput recording the event
        # and SendInput returning to this module.
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        while_sending: list[tuple[int, float]] = []

        def read_while_sending() -> None:
            while_sending.append(
                (window_foreground.person_input_tick(tick.last_input), fns.input_idle_s())
            )
            newest = window_foreground._EMPTY_EVENT_WINDOWS[0]
            self.assertIsNone(newest[1])

        tick.during_send = read_while_sending
        self.assertIs(fns.send_input(), True)
        self.assertEqual(while_sending, [(1_455_000, 3545.0)])
        self.assertEqual(window_foreground.person_input_tick(5_000_000), 1_455_000)
        self.assertEqual(fns.input_idle_s(), 3545.0)

    def test_a_reader_holding_the_first_events_tick_still_finds_it_after_the_second_is_recorded(self) -> None:
        # take_sample reads the tick first and translates it afterwards.
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        held = tick.last_input
        self.assertEqual(held, 5_000_000)
        tick.advance(2_000)
        self.assertIs(fns.send_input(), True)
        self.assertEqual(tick.last_input, 5_002_000)
        self.assertEqual(window_foreground.person_input_tick(held), 1_455_000)
        self.assertEqual(len(window_foreground._EMPTY_EVENT_WINDOWS), 2)
        self.assertEqual(window_foreground.person_input_tick(5_002_000), 1_455_000)
        self.assertEqual(fns.input_idle_s(), 3547.0)

    def test_a_second_event_windows_does_not_record_keeps_the_first_events_window(self) -> None:
        # As under UIPI: SendInput answers 1 and discards the event, so
        # GetLastInputInfo still gives the first event's tick.
        tick = _Tick(tick=5_000_500, person_idle_ms=3_545_500)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        person = 5_000_500 - 3_545_500
        tick.advance(2_000)
        tick.record = False
        self.assertIs(fns.send_input(), True)
        self.assertEqual(tick.last_input, 5_000_500)
        self.assertEqual(window_foreground.person_input_tick(5_000_500), person)
        self.assertEqual(fns.input_idle_s(), 3547.5)

    def test_a_second_event_whose_tick_lands_after_send_input_keeps_the_first_events_window(self) -> None:
        # The read right after SendInput still gives the first event's tick and
        # the second event's tick lands on the next step.
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        person = 1_455_000
        tick.advance(2_000)
        tick.record = False
        self.assertIs(fns.send_input(), True)
        self.assertEqual(window_foreground.person_input_tick(5_000_000), person)
        tick.last_input = tick.tick
        self.assertEqual(window_foreground.person_input_tick(5_002_000), person)
        self.assertEqual(fns.input_idle_s(), 3547.0)
        tick.advance(200)
        tick.person_types()
        self.assertEqual(window_foreground.person_input_tick(5_002_200), 5_002_200)

    def test_a_failed_event_keeps_the_previous_memory(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        saved = window_foreground._EMPTY_EVENT_WINDOWS
        tick.advance(500)
        tick.send = 0
        self.assertIs(fns.send_input(), False)
        self.assertEqual(window_foreground._EMPTY_EVENT_WINDOWS, saved)


class LaunchFocusIdleTest(_EventMemoryCase):
    def test_idle_s_is_the_persons_time_and_not_our_event(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        patcher = mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        focus = launch_focus.bind_real_win32()
        fg = window_foreground.bind_real_win32()
        self.assertEqual(focus.idle_s(), 3545.0)
        tick.advance(100)
        self.assertIs(fg.send_input(), True)
        # Without the translation the raw read would give 0.0 here.
        self.assertEqual(focus.idle_s(), 3545.1)
        tick.advance(200)
        tick.person_types()
        self.assertEqual(focus.idle_s(), 0.0)

    def test_idle_s_while_the_event_is_sent_is_still_the_persons(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        patcher = mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        focus = launch_focus.bind_real_win32()
        fg = window_foreground.bind_real_win32()
        while_sending: list[float] = []
        tick.during_send = lambda: while_sending.append(focus.idle_s())
        self.assertIs(fg.send_input(), True)
        self.assertEqual(while_sending, [3545.0])
        self.assertEqual(focus.idle_s(), 3545.0)

    def test_idle_s_after_a_second_event_that_did_not_record_is_the_persons(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        patcher = mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        focus = launch_focus.bind_real_win32()
        fg = window_foreground.bind_real_win32()
        self.assertIs(fg.send_input(), True)
        tick.advance(2_000)
        tick.record = False
        self.assertIs(fg.send_input(), True)
        self.assertEqual(focus.idle_s(), 3547.0)
        tick.advance(200)
        tick.person_types()
        self.assertEqual(focus.idle_s(), 0.0)


class HumanInputTest(_LifecycleCase):
    def test_our_event_adds_nothing_to_human_input_and_a_persons_input_does(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        with mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True):
            foreground = window_foreground.bind_real_win32()
            input_fns = input_activity.bind_real_win32()
            self.lifecycle.foreground_fns = dataclasses.replace(
                self.desktop.foreground_fns(),
                input_idle_s=foreground.input_idle_s,
                send_input=foreground.send_input,
            )
            before = input_activity.take_sample(input_fns, 100.0)
            self.assertTrue(before.ok)
            self.assertEqual(before.last_input_tick, tick.last_input)
            self.assertEqual(before.idle_ms, 3_545_000)
            self.assertEqual(self.lifecycle.record_input_sample(before), [])
            # dayz_test_foreground sends the empty mouse event before its ask.
            self.assertEqual(
                self.foreground(),
                {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0},
            )
            self.assertEqual(tick.sent, 1)
            self.assertEqual(tick.last_input, 5_000_000)
            tick.advance(250)
            after = input_activity.take_sample(input_fns, 100.25)
            self.assertEqual(after.last_input_tick, before.last_input_tick)
            self.assertEqual(after.last_input_epoch, before.last_input_epoch)
            self.assertEqual(self.lifecycle.record_input_sample(after), [])
            key = self.lifecycle._activity_key(RUN_ID)
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 0)
            self.assertNotIn(key, self.lifecycle._human_input_at)
            # A person at the keyboard afterwards is human input, as always.
            tick.advance(250)
            tick.person_types()
            typed = input_activity.take_sample(input_fns, 100.5)
            self.assertEqual(typed.last_input_tick, 5_000_500)
            self.assertEqual(self.lifecycle.record_input_sample(typed), [RUN_ID])
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 1)
            self.assertEqual(self.lifecycle._human_input_at.get(key), typed.last_input_epoch)
            self.assertAlmostEqual(self.lifecycle._human_input_at[key], 100.5)

    def _bind_real_layers(
        self, tick: _Tick
    ) -> tuple[window_foreground.Win32ForegroundFns, input_activity.Win32InputFns]:
        foreground = window_foreground.bind_real_win32()
        self.lifecycle.foreground_fns = dataclasses.replace(
            self.desktop.foreground_fns(),
            input_idle_s=foreground.input_idle_s,
            send_input=foreground.send_input,
        )
        return foreground, input_activity.bind_real_win32()

    def test_a_sample_taken_while_the_event_is_sent_is_not_human_input(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        with mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True):
            _foreground, input_fns = self._bind_real_layers(tick)
            before = input_activity.take_sample(input_fns, 100.0)
            self.assertEqual(before.last_input_tick, 1_455_000)
            self.assertEqual(self.lifecycle.record_input_sample(before), [])
            while_sending: list[input_activity.InputSample] = []
            tick.during_send = lambda: while_sending.append(
                input_activity.take_sample(input_fns, 100.25)
            )
            self.assertEqual(
                self.foreground(),
                {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0},
            )
            self.assertEqual(len(while_sending), 1)
            sample = while_sending[0]
            self.assertTrue(sample.ok)
            self.assertEqual(sample.last_input_tick, before.last_input_tick)
            self.assertEqual(sample.idle_ms, 3_545_000)
            self.assertEqual(self.lifecycle.record_input_sample(sample), [])
            key = self.lifecycle._activity_key(RUN_ID)
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 0)
            self.assertNotIn(key, self.lifecycle._human_input_at)

    def test_a_second_event_that_windows_does_not_record_is_not_human_input(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        with mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True):
            _foreground, input_fns = self._bind_real_layers(tick)
            before = input_activity.take_sample(input_fns, 100.0)
            self.assertEqual(before.last_input_tick, 1_455_000)
            self.assertEqual(self.lifecycle.record_input_sample(before), [])
            self.assertEqual(self.foreground()["state"], "foreground")
            tick.advance(2_000)
            tick.record = False
            self.assertEqual(self.foreground()["state"], "foreground")
            self.assertEqual(tick.sent, 2)
            self.assertEqual(tick.last_input, 5_000_000)
            after = input_activity.take_sample(input_fns, 102.0)
            self.assertEqual(after.last_input_tick, before.last_input_tick)
            self.assertEqual(self.lifecycle.record_input_sample(after), [])
            key = self.lifecycle._activity_key(RUN_ID)
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 0)
            self.assertNotIn(key, self.lifecycle._human_input_at)

    def test_an_event_recorded_40_ms_after_before_reads_as_the_person_in_all_three_readers(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        with mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True):
            foreground, input_fns = self._bind_real_layers(tick)
            focus = launch_focus.bind_real_win32()
            before = input_activity.take_sample(input_fns, 100.0)
            self.assertEqual(before.last_input_tick, 1_455_000)
            self.assertEqual(self.lifecycle.record_input_sample(before), [])
            tick.during_send_ms = 40
            while_sending: list[tuple[int, int, float, float, input_activity.InputSample]] = []

            def read_while_sending() -> None:
                while_sending.append(
                    (
                        tick.last_input,
                        window_foreground.person_input_tick(tick.last_input),
                        foreground.input_idle_s(),
                        focus.idle_s(),
                        input_activity.take_sample(input_fns, 100.25),
                    )
                )
                self.assertIsNone(window_foreground._EMPTY_EVENT_WINDOWS[0][1])

            tick.during_send = read_while_sending
            self.assertEqual(
                self.foreground(),
                {"run_id": RUN_ID, "state": "foreground", "granted": True, "held_s": 0.0},
            )
            self.assertEqual(len(while_sending), 1)
            recorded, person, fg_idle, focus_idle, sample = while_sending[0]
            self.assertEqual(recorded, 5_000_040)
            self.assertEqual(person, 1_455_000)
            self.assertEqual(fg_idle, 3545.04)
            self.assertEqual(focus_idle, 3545.04)
            self.assertTrue(sample.ok)
            self.assertEqual(sample.last_input_tick, 1_455_000)
            self.assertEqual(sample.idle_ms, 3_545_040)
            self.assertEqual(self.lifecycle.record_input_sample(sample), [])
            key = self.lifecycle._activity_key(RUN_ID)
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 0)
            self.assertEqual(
                window_foreground._EMPTY_EVENT_WINDOWS,
                ((5_000_000, 5_000_040, 1_455_000),),
            )
            self.assertEqual(foreground.input_idle_s(), 3545.04)
            self.assertEqual(focus.idle_s(), 3545.04)
            self.assertEqual(input_fns.last_input_tick(), 1_455_000)

    def test_twenty_events_windows_does_not_record_keep_two_windows_and_read_as_the_person(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        with mock.patch.object(ctypes, "WinDLL", _fake_windll(tick), create=True):
            _foreground, input_fns = self._bind_real_layers(tick)
            focus = launch_focus.bind_real_win32()
            before = input_activity.take_sample(input_fns, 100.0)
            self.assertEqual(before.last_input_tick, 1_455_000)
            self.assertEqual(self.lifecycle.record_input_sample(before), [])
            self.assertEqual(self.foreground()["state"], "foreground")
            self.assertEqual(
                window_foreground._EMPTY_EVENT_WINDOWS,
                ((5_000_000, 5_000_000, 1_455_000),),
            )
            tick.record = False
            at = 100.0
            for _ in range(20):
                tick.advance(500)
                self.assertEqual(self.foreground()["state"], "foreground")
                windows = window_foreground._EMPTY_EVENT_WINDOWS
                self.assertEqual(len(windows), 2)
                self.assertEqual(windows[1], (5_000_000, 5_000_000, 1_455_000))
                person = 1_455_000
                self.assertEqual(window_foreground.person_input_tick(tick.last_input), person)
                self.assertEqual(input_fns.last_input_tick(), person)
                self.assertEqual(focus.idle_s(), (tick.tick - person) / 1000.0)
                at += 0.25
                sample = input_activity.take_sample(input_fns, at)
                self.assertEqual(sample.last_input_tick, person)
                self.assertEqual(self.lifecycle.record_input_sample(sample), [])
            key = self.lifecycle._activity_key(RUN_ID)
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 0)
            # A person at the keyboard afterwards is human input, as always.
            tick.advance(250)
            tick.person_types()
            typed = input_activity.take_sample(input_fns, at + 0.25)
            self.assertEqual(typed.last_input_tick, tick.last_input)
            self.assertEqual(window_foreground.person_input_tick(tick.last_input), tick.last_input)
            self.assertEqual(focus.idle_s(), 0.0)
            self.assertEqual(self.lifecycle.record_input_sample(typed), [RUN_ID])
            self.assertEqual(self.lifecycle._human_input_count.get(key, 0), 1)


class SendLockPersonCheckTest(_EventMemoryCase):
    """The event is not sent with a person at the PC, and a failed closing read still closes the window."""

    def bind(
        self, tick: _Tick, *, tick_count: Callable[[], int] | None = None
    ) -> window_foreground.Win32ForegroundFns:
        patcher = mock.patch.object(
            ctypes, "WinDLL", _fake_windll(tick, tick_count=tick_count), create=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return window_foreground.bind_real_win32()

    def test_an_input_idle_time_from_a_last_input_in_the_future_is_zero(self) -> None:
        # A last input "in the future" is not a reading to trust: 49 days
        # would send the event with somebody at the PC.
        tick = _Tick(tick=5_000_000, person_idle_ms=-1_000)
        fns = self.bind(tick)
        self.assertEqual(fns.input_idle_s(), 0.0)
        tick = _Tick(tick=5_000_000, person_idle_ms=-window_foreground._TICK_HALF)
        fns = self.bind(tick)
        self.assertEqual(fns.input_idle_s(), 0.0)
        tick = _Tick(tick=5_000_000, person_idle_ms=window_foreground._TICK_HALF - 1)
        fns = self.bind(tick)
        self.assertEqual(fns.input_idle_s(), (window_foreground._TICK_HALF - 1) / 1000.0)

    def test_the_event_is_refused_inside_the_lock_when_the_person_is_not_idle(self) -> None:
        for idle_ms in (0, 3_000, int(window_foreground.MIN_IDLE_FOR_EVENT_S * 1000) - 1):
            with self.subTest(idle_ms=idle_ms):
                tick = _Tick(tick=5_000_000, person_idle_ms=idle_ms)
                fns = self.bind(tick)
                self.assertIs(fns.send_input(), False)
                self.assertEqual(tick.sent, 0)
                self.assertEqual(window_foreground._EMPTY_EVENT_WINDOWS, ())

    def test_the_event_is_sent_inside_the_lock_at_exactly_the_minimum_idle(self) -> None:
        tick = _Tick(
            tick=5_000_000,
            person_idle_ms=int(window_foreground.MIN_IDLE_FOR_EVENT_S * 1000),
        )
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), True)
        self.assertEqual(tick.sent, 1)

    def test_the_event_is_refused_inside_the_lock_for_a_person_tick_in_the_future(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=-1_000)
        fns = self.bind(tick)
        self.assertIs(fns.send_input(), False)
        self.assertEqual(tick.sent, 0)
        self.assertEqual(window_foreground._EMPTY_EVENT_WINDOWS, ())

    def test_a_closing_tick_count_failure_still_closes_the_window_and_answers_true(self) -> None:
        tick = _Tick(tick=5_000_000, person_idle_ms=3_545_000)
        reads = 0

        def get_tick_count() -> int:
            nonlocal reads
            reads += 1
            if reads > 1:
                raise OSError("GetTickCount failed")
            return tick.tick

        fns = self.bind(tick, tick_count=get_tick_count)
        self.assertIs(fns.send_input(), True)
        self.assertEqual(tick.sent, 1)
        # The window is closed with the tick read before SendInput.
        self.assertEqual(
            window_foreground._EMPTY_EVENT_WINDOWS, ((5_000_000, 5_000_000, 1_455_000),)
        )
        self.assertEqual(window_foreground.person_input_tick(5_000_000), 1_455_000)


class _FakeUser32:
    """user32 with SendInput as given; every other function returns 0."""

    def __init__(self, send: Callable[..., int], *, tick: int = 1000, last_input: int = 500) -> None:
        self.SendInput = _Function(send)

        def get_tick_count() -> int:
            return tick

        def get_last_input_info(ref: Any) -> int:
            ref._obj.dwTime = last_input
            return 1

        self.GetTickCount = _Function(get_tick_count)
        self.GetLastInputInfo = _Function(get_last_input_info)

    def __getattr__(self, name: str) -> _Function:
        function = _Function()
        setattr(self, name, function)
        return function


@unittest.skipUnless(sys.platform == "win32", "binds user32")
class RealBindingTest(_EventMemoryCase):
    def test_the_input_structure_is_40_bytes_in_64_bits_and_28_in_32(self) -> None:
        pointer_bytes = ctypes.sizeof(ctypes.c_void_p)
        expected = 40 if pointer_bytes == 8 else 28
        self.assertEqual(ctypes.sizeof(window_foreground._Input), expected)

    def test_send_input_is_bound_and_passes_type_0_with_every_field_at_zero(self) -> None:
        sent: list[tuple[int, bytes, int]] = []

        def send(count: int, events: Any, size: int) -> int:
            sent.append((count, ctypes.string_at(events, size), size))
            return 1

        fake = _FakeUser32(send)
        with mock.patch.object(ctypes, "WinDLL", lambda *args, **kwargs: fake):
            bound = window_foreground.bind_real_win32()
        self.assertEqual(
            (fake.SendInput.argtypes, fake.SendInput.restype),
            (
                [wintypes.UINT, ctypes.POINTER(window_foreground._Input), ctypes.c_int],
                wintypes.UINT,
            ),
        )
        self.assertIsNotNone(bound.send_input)
        send_event = bound.send_input
        if send_event is None:
            self.fail("bind_real_win32 bound no send_input")
        self.assertIs(send_event(), True)
        self.assertEqual(sent, [(1, bytes(INPUT_SIZE), INPUT_SIZE)])

    def test_send_input_answering_zero_is_false(self) -> None:
        fake = _FakeUser32(lambda count, events, size: 0)
        with mock.patch.object(ctypes, "WinDLL", lambda *args, **kwargs: fake):
            bound = window_foreground.bind_real_win32()
        send_event = bound.send_input
        if send_event is None:
            self.fail("bind_real_win32 bound no send_input")
        self.assertIs(send_event(), False)


if __name__ == "__main__":
    unittest.main()
