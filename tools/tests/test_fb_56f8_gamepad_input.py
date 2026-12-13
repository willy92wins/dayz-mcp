"""56f8: a pad's input counts as use of a run, on a PC with no pad.

``GetLastInputInfo`` records the keyboard and the mouse, and (most likely) not
an XInput pad: someone playing with a pad only moves no tick, so the idle
warden could cut a run they are playing. The pad's ``dwPacketNumber`` -- a
counter XInput bumps when the pad's state changes -- is read instead, on ports
0 to 3, and a change between two samples counts under the same rule as the
tick: a window of the run in front at either end, a doubt counts, a failed
sample is bridged, and a pad that connects or disconnects is not input.

Every read here is a fake: nothing touches a pad, a DLL or the desktop. That
the real ``GetLastInputInfo`` ignores an XInput pad is not proven by these
tests, nor that a real ``dwPacketNumber`` moves on this machine -- there is no
pad here; both are declared in the report.
"""

from __future__ import annotations

import ctypes
import sys
import unittest
from pathlib import Path
from typing import Any, Callable, cast
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp.input_activity import (
    ERROR_DEVICE_NOT_CONNECTED,
    XINPUT_EMPTY_PORT_RETRY_S,
    InputAttributor,
    InputSample,
    Win32InputFns,
    XInputPorts,
    bind_real_win32,
    take_sample,
)


DAYZ_PID = 4242
OTHER_PID = 777
RUN = "run-1"
FOUR_PORTS = 4


def _pads(*numbers: int | None) -> tuple[int | None, ...]:
    """The four ports, with the ones not spelled out empty."""

    return tuple(numbers) + (None,) * (FOUR_PORTS - len(numbers))


def _fns(
    *,
    last: int = 1000,
    tick: int = 1500,
    pid: int | None = DAYZ_PID,
    packets: Any = None,
) -> Win32InputFns:
    return Win32InputFns(
        last_input_tick=lambda: last,
        tick_count=lambda: tick,
        foreground_pid=lambda: pid,
        gamepad_packets=None if packets is None else (lambda: packets),
    )


def _sample(
    at: float,
    last_tick: int,
    pid: int | None,
    *,
    idle_ms: int = 0,
    packets: tuple[int | None, ...] | None = None,
) -> InputSample:
    return InputSample(
        at=at,
        ok=True,
        last_input_tick=last_tick,
        idle_ms=idle_ms,
        foreground_pid=pid,
        gamepad_packets=packets,
    )


def _owner(pid: int) -> tuple[str, bool] | None:
    return (RUN, True) if pid == DAYZ_PID else None


def _two_runs(pid: int) -> tuple[str, bool] | None:
    return {DAYZ_PID: ("run-1", True), OTHER_PID: ("run-2", True)}.get(pid)


def _runs(attributions) -> list[str]:
    return sorted(run_id for run_id, _epoch, _verified in attributions)


class TakeSampleGamepadTest(unittest.TestCase):
    def test_the_packet_numbers_ride_the_sample(self) -> None:
        sample = take_sample(_fns(packets=_pads(3, None, 9)), 5.0)
        self.assertTrue(sample.ok)
        self.assertEqual(sample.gamepad_packets, (3, None, 9, None))

    def test_without_the_pad_read_nothing_changes(self) -> None:
        # Windows without an XInput DLL, and every non-Windows host, bind
        # three reads only: the sample is what it was.
        fns = Win32InputFns(
            last_input_tick=lambda: 1000,
            tick_count=lambda: 1500,
            foreground_pid=lambda: DAYZ_PID,
        )
        self.assertIsNone(fns.gamepad_packets)
        sample = take_sample(fns, 5.0)
        self.assertTrue(sample.ok)
        self.assertEqual(sample.idle_ms, 500)
        self.assertIsNone(sample.gamepad_packets)

    def test_a_failed_pad_read_keeps_the_keyboard_and_mouse_sample(self) -> None:
        def broken() -> tuple[int | None, ...]:
            raise OSError(1, "XInputGetState")

        fns = Win32InputFns(
            last_input_tick=lambda: 1000,
            tick_count=lambda: 1500,
            foreground_pid=lambda: DAYZ_PID,
            gamepad_packets=broken,
        )
        sample = take_sample(fns, 5.0)
        self.assertTrue(sample.ok)
        self.assertEqual(sample.idle_ms, 500)
        self.assertEqual(sample.foreground_pid, DAYZ_PID)
        self.assertIsNone(sample.gamepad_packets)

    def test_a_pad_read_of_the_wrong_shape_is_not_a_reading(self) -> None:
        for nonsense in ((), (1, 2), "nope", None):
            with self.subTest(nonsense=nonsense):
                fns = Win32InputFns(
                    last_input_tick=lambda: 1000,
                    tick_count=lambda: 1500,
                    foreground_pid=lambda: DAYZ_PID,
                    gamepad_packets=cast(Any, lambda nonsense=nonsense: nonsense),
                )
                sample = take_sample(fns, 5.0)
                self.assertTrue(sample.ok)
                self.assertIsNone(sample.gamepad_packets)

    def test_one_port_of_nonsense_is_an_empty_port(self) -> None:
        # The other ports' readings are still readings.
        sample = take_sample(_fns(packets=(1, True, "x", 9)), 5.0)
        self.assertTrue(sample.ok)
        self.assertEqual(sample.gamepad_packets, (1, None, None, 9))


class XInputPortsTest(unittest.TestCase):
    def test_the_default_retry_is_the_declared_two_seconds(self) -> None:
        self.assertEqual(XINPUT_EMPTY_PORT_RETRY_S, 2.0)

    def test_an_empty_port_is_asked_again_only_after_the_interval(self) -> None:
        asked: list[int] = []
        now = [0.0]

        def get_state(port: int) -> tuple[int, int]:
            asked.append(port)
            return ERROR_DEVICE_NOT_CONNECTED, 0

        ports = XInputPorts(get_state, clock=lambda: now[0])
        self.assertEqual(ports.read(), (None,) * FOUR_PORTS)
        self.assertEqual(asked, [0, 1, 2, 3])

        now[0] = XINPUT_EMPTY_PORT_RETRY_S - 0.01
        self.assertEqual(ports.read(), (None,) * FOUR_PORTS)
        self.assertEqual(asked, [0, 1, 2, 3], "an empty port was asked again too soon")

        now[0] = XINPUT_EMPTY_PORT_RETRY_S
        self.assertEqual(ports.read(), (None,) * FOUR_PORTS)
        self.assertEqual(asked, [0, 1, 2, 3] * 2)

    def test_a_connected_port_is_read_at_every_call(self) -> None:
        asked: list[int] = []
        packets = {0: 11}

        def get_state(port: int) -> tuple[int, int]:
            asked.append(port)
            if port in packets:
                return 0, packets[port]
            return ERROR_DEVICE_NOT_CONNECTED, 0

        now = [0.0]
        ports = XInputPorts(get_state, clock=lambda: now[0])
        packets[0] = 11
        self.assertEqual(ports.read()[0], 11)
        packets[0] = 12
        self.assertEqual(ports.read()[0], 12)
        self.assertEqual(asked.count(0), 2)

    def test_a_pad_that_appears_is_seen_only_after_the_interval(self) -> None:
        packets: dict[int, int] = {}
        now = [0.0]

        def get_state(port: int) -> tuple[int, int]:
            if port in packets:
                return 0, packets[port]
            return ERROR_DEVICE_NOT_CONNECTED, 0

        ports = XInputPorts(get_state, clock=lambda: now[0])
        self.assertEqual(ports.read(), (None,) * FOUR_PORTS)
        packets[2] = 1
        now[0] = 1.0
        self.assertEqual(ports.read(), (None,) * FOUR_PORTS)
        now[0] = XINPUT_EMPTY_PORT_RETRY_S
        self.assertEqual(ports.read()[2], 1)

    def test_a_code_that_is_not_a_connection_is_not_a_packet(self) -> None:
        def get_state(port: int) -> tuple[int, int]:
            return (87, 1234) if port == 1 else (ERROR_DEVICE_NOT_CONNECTED, 0)

        self.assertEqual(XInputPorts(get_state).read(), (None,) * FOUR_PORTS)


class GamepadAttributionTest(unittest.TestCase):
    def test_pad_input_with_the_tick_still_counts(self) -> None:
        # The main case: the pad moves, GetLastInputInfo does not, and the
        # run's window is in front. That is a person playing.
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        [(run_id, epoch, verified)] = attributor.observe(
            _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads(8)), _owner
        )
        self.assertEqual((run_id, verified), (RUN, True))
        # The tick cannot say when the pad's input happened: the sample's own
        # instant is the answer, and a doubt counts.
        self.assertAlmostEqual(epoch, 1.25)

    def test_pad_input_with_another_window_in_front_does_not_count(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, OTHER_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.25, 100, OTHER_PID, idle_ms=250, packets=_pads(8)), _owner
            ),
            [],
        )

    def test_the_run_in_front_at_the_previous_sample_still_counts(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            _runs(
                attributor.observe(
                    _sample(1.25, 100, OTHER_PID, idle_ms=250, packets=_pads(8)),
                    _owner,
                )
            ),
            [RUN],
        )

    def test_the_run_taking_the_focus_between_samples_counts(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, OTHER_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            _runs(
                attributor.observe(
                    _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads(8)),
                    _owner,
                )
            ),
            [RUN],
        )

    def test_connecting_a_pad_is_not_input(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads()), _owner
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads(5)), _owner
            ),
            [],
        )

    def test_disconnecting_a_pad_is_not_input(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(5)), _owner
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads()), _owner
            ),
            [],
        )

    def test_a_still_pad_with_a_still_tick_counts_nothing(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads(7)), _owner
            ),
            [],
        )

    def test_only_the_port_that_moved_counts(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7, 3)), _owner
        )
        self.assertEqual(
            _runs(
                attributor.observe(
                    _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads(7, 4)),
                    _owner,
                )
            ),
            [RUN],
        )

    def test_the_same_movement_is_only_counted_once(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            _runs(
                attributor.observe(
                    _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=_pads(8)),
                    _owner,
                )
            ),
            [RUN],
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.5, 100, DAYZ_PID, idle_ms=500, packets=_pads(8)), _owner
            ),
            [],
        )

    def test_a_sample_without_pad_reads_keeps_the_tick_rule(self) -> None:
        attributor = InputAttributor()
        attributor.observe(_sample(1.0, 100, DAYZ_PID), _owner)
        self.assertEqual(
            _runs(attributor.observe(_sample(1.25, 180, DAYZ_PID, idle_ms=50), _owner)),
            [RUN],
        )

    def test_a_failed_pad_read_is_bridged_to_the_last_one_that_read(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.25, 100, DAYZ_PID, idle_ms=250, packets=None), _owner
            ),
            [],
        )
        self.assertEqual(
            _runs(
                attributor.observe(
                    _sample(1.5, 100, DAYZ_PID, idle_ms=500, packets=_pads(8)),
                    _owner,
                )
            ),
            [RUN],
        )

    def test_a_pad_movement_past_the_bridge_counts_nothing(self) -> None:
        attributor = InputAttributor(bridge_s=2.0)
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        attributor.observe(_sample(2.0, 100, DAYZ_PID, idle_ms=1000), _owner)
        self.assertEqual(
            attributor.observe(
                _sample(3.5, 100, DAYZ_PID, idle_ms=2500, packets=_pads(8)), _owner
            ),
            [],
        )

    def test_a_pad_and_a_tick_at_once_credit_both_windows(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, DAYZ_PID, idle_ms=0, packets=_pads(7)), _two_runs
        )
        self.assertEqual(
            _runs(
                attributor.observe(
                    _sample(1.25, 180, OTHER_PID, idle_ms=50, packets=_pads(8)),
                    _two_runs,
                )
            ),
            ["run-1", "run-2"],
        )

    def test_a_pad_read_with_no_run_to_credit_credits_nothing(self) -> None:
        attributor = InputAttributor()
        attributor.observe(
            _sample(1.0, 100, OTHER_PID, idle_ms=0, packets=_pads(7)), _owner
        )
        self.assertEqual(
            attributor.observe(
                _sample(1.25, 100, OTHER_PID, idle_ms=250, packets=_pads(8)), _owner
            ),
            [],
        )


class _Native:
    """A function of a fake DLL: callable, with argtypes and restype storable."""

    def __init__(self, body: Callable[..., int]) -> None:
        self.body = body
        self.argtypes: object = None
        self.restype: object = None

    def __call__(self, *args: object) -> int:
        return self.body(*args)


def _user32() -> object:
    def last_input_info(_info: object) -> int:
        return 1

    def foreground_window() -> int:
        return 0x1234

    def window_pid(_hwnd: object, out: object) -> int:
        out._obj.value = DAYZ_PID
        return 1

    from types import SimpleNamespace

    return SimpleNamespace(
        GetLastInputInfo=_Native(last_input_info),
        GetForegroundWindow=_Native(foreground_window),
        GetWindowThreadProcessId=_Native(window_pid),
    )


def _xinput(packets: dict[int, int], seen: list[int]) -> object:
    from types import SimpleNamespace

    def get_state(port: object, state: object) -> int:
        index = int(port)
        seen.append(index)
        if index in packets:
            state._obj.dwPacketNumber = packets[index]
            return 0
        return ERROR_DEVICE_NOT_CONNECTED

    return SimpleNamespace(XInputGetState=_Native(get_state))


class BindRealWin32Test(unittest.TestCase):
    """``bind_real_win32`` with fake DLLs: no user32, no xinput, no desktop."""

    def _bind(self, *, xinput_names: list[str], packets=None) -> tuple[object, list[str]]:
        seen: list[int] = []
        asked: list[str] = []
        libraries: dict[str, object] = {
            "user32": _user32(),
            "kernel32": _kernel32(),
        }
        for name in xinput_names:
            libraries[name] = _xinput(packets or {}, seen)

        def windll(name: str, use_last_error: bool = False) -> object:
            asked.append(name)
            if name not in libraries:
                raise OSError(126, "module not found")
            return libraries[name]

        with patch("ctypes.WinDLL", create=True, side_effect=windll):
            bound = bind_real_win32()
        return bound, asked

    def test_without_xinput_the_pad_read_is_absent(self) -> None:
        bound, _asked = self._bind(xinput_names=[])
        self.assertIsNone(bound.gamepad_packets)
        sample = take_sample(bound, 5.0)
        self.assertTrue(sample.ok)
        self.assertEqual(sample.foreground_pid, DAYZ_PID)
        self.assertIsNone(sample.gamepad_packets)

    def test_the_new_dll_is_tried_first_and_the_old_one_is_the_fallback(self) -> None:
        bound, asked = self._bind(
            xinput_names=["xinput9_1_0.dll"], packets={1: 4}
        )
        self.assertIn("xinput1_4.dll", asked)
        self.assertIn("xinput9_1_0.dll", asked)
        self.assertLess(
            asked.index("xinput1_4.dll"), asked.index("xinput9_1_0.dll")
        )
        self.assertEqual(take_sample(bound, 5.0).gamepad_packets, (None, 4, None, None))

    def test_the_packet_numbers_of_the_bound_layer_read_the_ports(self) -> None:
        bound, asked = self._bind(
            xinput_names=["xinput1_4.dll"], packets={0: 41, 3: 9}
        )
        self.assertEqual(asked[:3], ["user32", "kernel32", "xinput1_4.dll"])
        self.assertNotIn("xinput9_1_0.dll", asked)
        sample = take_sample(bound, 5.0)
        self.assertEqual(sample.gamepad_packets, (41, None, None, 9))

    def test_the_bound_call_is_the_win32_one(self) -> None:
        captured: dict[str, object] = {}

        from types import SimpleNamespace

        def get_state(_port: object, state: Any) -> int:
            captured["size"] = ctypes.sizeof(state._obj)
            return ERROR_DEVICE_NOT_CONNECTED

        xinput = SimpleNamespace(XInputGetState=_Native(get_state))
        libraries = {"user32": _user32(), "kernel32": _kernel32(), "xinput1_4.dll": xinput}

        def windll(name: str, use_last_error: bool = False) -> object:
            return libraries[name]

        with patch("ctypes.WinDLL", create=True, side_effect=windll):
            bound = bind_real_win32()

        reader = cast(Callable[[], tuple[int | None, ...]], bound.gamepad_packets)
        self.assertEqual(reader(), (None,) * FOUR_PORTS)
        self.assertEqual(xinput.XInputGetState.argtypes[0], ctypes.c_ulong)
        self.assertEqual(xinput.XInputGetState.restype, ctypes.c_ulong)
        # dwPacketNumber plus the 16 bytes of XINPUT_GAMEPAD the DLL fills.
        self.assertEqual(captured["size"], 16)


def _kernel32() -> object:
    from types import SimpleNamespace

    return SimpleNamespace(GetTickCount=_Native(lambda: 5000))


if __name__ == "__main__":
    unittest.main()
