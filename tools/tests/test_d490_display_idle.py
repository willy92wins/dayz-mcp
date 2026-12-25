"""dayz_test_run reports the session's idle time and the display timeout (d490).

fb-20261002-043444-d490: every capture of an unattended run read
frame_client_all_black. The user had been idle past the 300 s display
timeout, the session was not locked, and the desktop gate let the run start.
The two numbers are a report: they refuse nothing and keep nothing awake.

The same read also says whether a laptop lid is closed (ba3e0f4d): a laptop
with its lid closed and no other display answered frame_client_all_black on
every capture of a run whose player was in the server. The capture error
says so when it is.

No test calls a Win32 function: the Windows read runs on fake bindings, and
the dayz_test_run wiring patches evaluate_display_idle.
"""
from __future__ import annotations

import ctypes
import struct
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mcp_capture
from dayz_mcp import dayz_test_tool, server, server_cli, steam_preflight
from tests._frame_state_isolation import isolate_capture_frame_state
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _policy,
    _sealed,
    _terminal,
    no_server_boot_wait,
)

# The GUIDs Microsoft documents for the display-off timeout (powercfg VIDEOIDLE).
VIDEO_SUBGROUP = "7516b95f-f776-4464-8c53-06167f40cc99"
VIDEO_POWERDOWN_TIMEOUT = "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e"
SCHEME = uuid.UUID("381b4222-f694-41f0-9685-ff5bb260df2e")
AC_TIMEOUT_S = 300
DC_TIMEOUT_S = 120
# The GUID Microsoft documents for the lid switch (GUID_LIDSWITCH_STATE_CHANGE).
LIDSWITCH_STATE_CHANGE = "ba3e0f4d-b817-4094-a2d1-d56379e6a0f3"
DEVICE_NOTIFY_CALLBACK = 2


class _Call:
    """One bound Win32 function: records its arguments, answers ``answer``."""

    def __init__(self, name: str, log: list[str], answer) -> None:
        self.argtypes = None
        self.restype = None
        self.name = name
        self.log = log
        self.answer = answer
        self.args: list[tuple] = []

    def __call__(self, *args):
        self.log.append(self.name)
        self.args.append(args)
        return self.answer(*args) if callable(self.answer) else self.answer


def _raises(*_args):
    raise OSError("the call raised")


def _value(seconds: int):
    """A PowerRead*ValueIndex that answers ``seconds``."""

    def read(_root, _scheme, _subgroup, _setting, ref) -> int:
        ref._obj.value = seconds
        return 0

    return read


class _Host:
    """user32, kernel32 and powrprof as the read binds them, no Win32 behind.

    The last input was at tick 0xFFFFFF00 and the tick count is now 1000, so
    the idle time crosses the 32-bit wrap: 1.256 s.
    """

    def __init__(self, line_status: int = 1) -> None:
        self.log: list[str] = []
        self.sizes: list[tuple[int, int]] = []
        self.line_status = line_status
        self.scheme = (ctypes.c_ubyte * 16).from_buffer_copy(SCHEME.bytes_le)

        def call(name: str, answer) -> _Call:
            return _Call(name, self.log, answer)

        self.user32 = SimpleNamespace(
            GetLastInputInfo=call("GetLastInputInfo", self._last_input),
        )
        self.kernel32 = SimpleNamespace(
            GetTickCount=call("GetTickCount", 1000),
            GetSystemPowerStatus=call("GetSystemPowerStatus", self._power_status),
            LocalFree=call("LocalFree", None),
        )
        self.powrprof = SimpleNamespace(
            PowerGetActiveScheme=call("PowerGetActiveScheme", self._active_scheme),
            PowerReadACValueIndex=call("PowerReadACValueIndex", _value(AC_TIMEOUT_S)),
            PowerReadDCValueIndex=call("PowerReadDCValueIndex", _value(DC_TIMEOUT_S)),
        )

    def _last_input(self, ref) -> int:
        self.sizes.append((ref._obj.cbSize, ctypes.sizeof(ref._obj)))
        ref._obj.dwTime = 0xFFFFFF00
        return 1

    def _power_status(self, ref) -> int:
        ref._obj.ACLineStatus = self.line_status
        return 1

    def _active_scheme(self, _root, ref) -> int:
        ref._obj.contents = self.scheme
        return 0


class ReadDisplayIdleTest(unittest.TestCase):
    def read(self, host: _Host) -> mcp_capture.DisplayIdle:
        libraries = {
            "user32": host.user32,
            "kernel32": host.kernel32,
            "powrprof": host.powrprof,
        }
        with patch.object(mcp_capture.sys, "platform", "win32"), patch(
            "ctypes.WinDLL",
            create=True,
            side_effect=lambda name, **_kwargs: libraries[name],
        ) as windll:
            result = mcp_capture.read_display_idle()
        self.assertEqual(
            {made.args for made in windll.call_args_list},
            {("user32",), ("kernel32",), ("powrprof",)},
        )
        for made in windll.call_args_list:
            self.assertEqual(made.kwargs, {"use_last_error": True})
        return result

    def assert_timeout_read_with(self, host: _Host, read: _Call) -> None:
        ((root, scheme, subgroup, setting, _value_ref),) = read.args
        self.assertIsNone(root)
        self.assertEqual(
            ctypes.addressof(scheme.contents), ctypes.addressof(host.scheme)
        )
        self.assertEqual(
            str(uuid.UUID(bytes_le=bytes(subgroup._obj))), VIDEO_SUBGROUP
        )
        self.assertEqual(
            str(uuid.UUID(bytes_le=bytes(setting._obj))), VIDEO_POWERDOWN_TIMEOUT
        )
        # The scheme PowerGetActiveScheme allocated is freed once, after the read.
        ((freed,),) = host.kernel32.LocalFree.args
        self.assertEqual(
            ctypes.addressof(freed.contents), ctypes.addressof(host.scheme)
        )
        self.assertEqual(
            host.log,
            [
                "GetLastInputInfo",
                "GetTickCount",
                "GetSystemPowerStatus",
                "PowerGetActiveScheme",
                read.name,
                "LocalFree",
            ],
        )

    def test_off_windows_both_are_none_and_nothing_is_bound(self) -> None:
        with patch.object(mcp_capture.sys, "platform", "linux"), patch(
            "ctypes.WinDLL", create=True
        ) as windll:
            self.assertEqual(
                mcp_capture.read_display_idle(),
                mcp_capture.DisplayIdle(None, None, None),
            )
        windll.assert_not_called()

    def test_idle_s_counts_32_bit_ticks_across_the_wrap(self) -> None:
        self.assertEqual(mcp_capture._idle_s(595_500, 1_500), 594.0)
        self.assertEqual(mcp_capture._idle_s(1000, 0xFFFFFF00), 1.256)
        self.assertEqual(mcp_capture._idle_s(1_234_567, 1), 1234.566)

    def test_on_ac_power_it_reads_the_ac_timeout(self) -> None:
        host = _Host(line_status=1)
        self.assertEqual(
            self.read(host), mcp_capture.DisplayIdle(1.256, AC_TIMEOUT_S, None)
        )
        self.assert_timeout_read_with(host, host.powrprof.PowerReadACValueIndex)
        self.assertEqual(host.powrprof.PowerReadDCValueIndex.args, [])
        # A LASTINPUTINFO whose cbSize is set.
        self.assertEqual(host.sizes, [(8, 8)])

    def test_on_battery_it_reads_the_dc_timeout(self) -> None:
        host = _Host(line_status=0)
        self.assertEqual(
            self.read(host), mcp_capture.DisplayIdle(1.256, DC_TIMEOUT_S, None)
        )
        self.assert_timeout_read_with(host, host.powrprof.PowerReadDCValueIndex)
        self.assertEqual(host.powrprof.PowerReadACValueIndex.args, [])

    def test_a_source_windows_does_not_name_reads_no_timeout(self) -> None:
        # 255 is unknown, 2 is no value Microsoft documents, and the structure
        # a failed call leaves behind reads ACLineStatus 0, battery power.
        for label, line_status, answer in (
            ("unknown", 255, None),
            ("undocumented", 2, None),
            ("failed call", 0, 0),
        ):
            with self.subTest(label):
                host = _Host(line_status)
                if answer is not None:
                    host.kernel32.GetSystemPowerStatus.answer = answer
                self.assertEqual(
                    self.read(host), mcp_capture.DisplayIdle(1.256, None, None)
                )
                self.assertEqual(
                    host.log,
                    ["GetLastInputInfo", "GetTickCount", "GetSystemPowerStatus"],
                )

    def test_a_timeout_of_zero_is_never_not_unread(self) -> None:
        host = _Host()
        host.powrprof.PowerReadACValueIndex.answer = _value(0)
        self.assertEqual(self.read(host), mcp_capture.DisplayIdle(1.256, 0, None))

    def test_a_failed_input_read_leaves_the_timeout_as_read(self) -> None:
        for label, answer in (("returns 0", 0), ("raises", _raises)):
            with self.subTest(label):
                host = _Host()
                host.user32.GetLastInputInfo.answer = answer
                self.assertEqual(
                    self.read(host),
                    mcp_capture.DisplayIdle(None, AC_TIMEOUT_S, None),
                )
                self.assertEqual(host.kernel32.GetTickCount.args, [])

    def test_a_failed_timeout_read_leaves_the_idle_time_as_read(self) -> None:
        for label, name, answer, freed in (
            ("no active scheme", "PowerGetActiveScheme", 5, 0),
            ("scheme raises", "PowerGetActiveScheme", _raises, 0),
            ("read error", "PowerReadACValueIndex", 2, 1),
            ("read raises", "PowerReadACValueIndex", _raises, 1),
        ):
            with self.subTest(label):
                host = _Host()
                getattr(host.powrprof, name).answer = answer
                self.assertEqual(
                    self.read(host), mcp_capture.DisplayIdle(1.256, None, None)
                )
                # A scheme Windows allocated is freed; one it never gave is not.
                self.assertEqual(len(host.kernel32.LocalFree.args), freed)

    def test_every_function_is_bound_with_argtypes_and_restype(self) -> None:
        host = _Host()
        self.read(host)
        bound = {
            name: (function.argtypes, function.restype)
            for library in (host.user32, host.kernel32, host.powrprof)
            for name, function in vars(library).items()
        }
        info_p = bound["GetLastInputInfo"][0][0]
        status_p = bound["GetSystemPowerStatus"][0][0]
        guid_p = ctypes.POINTER(ctypes.c_ubyte * 16)
        dword_p = ctypes.POINTER(ctypes.c_uint)
        read = ([ctypes.c_void_p, guid_p, guid_p, guid_p, dword_p], ctypes.c_uint)
        self.assertEqual(
            bound,
            {
                "GetLastInputInfo": ([info_p], ctypes.c_int),
                "GetTickCount": ([], ctypes.c_uint),
                "GetSystemPowerStatus": ([status_p], ctypes.c_int),
                "LocalFree": ([ctypes.c_void_p], ctypes.c_void_p),
                "PowerGetActiveScheme": (
                    [ctypes.c_void_p, ctypes.POINTER(guid_p)],
                    ctypes.c_uint,
                ),
                "PowerReadACValueIndex": read,
                "PowerReadDCValueIndex": read,
            },
        )
        # Pointers to LASTINPUTINFO and SYSTEM_POWER_STATUS.
        self.assertIs(info_p, ctypes.POINTER(info_p._type_))
        self.assertEqual(
            info_p._type_._fields_,
            [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)],
        )
        self.assertIs(status_p, ctypes.POINTER(status_p._type_))
        self.assertEqual(
            status_p._type_._fields_,
            [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_uint),
                ("BatteryFullLifeTime", ctypes.c_uint),
            ],
        )
        self.assertEqual(ctypes.sizeof(status_p._type_), 12)

    def test_evaluate_display_idle_is_the_capture_read(self) -> None:
        read = mcp_capture.DisplayIdle(594.0, AC_TIMEOUT_S, False)
        with patch.object(
            mcp_capture, "read_display_idle", return_value=read
        ) as call:
            self.assertIs(dayz_test_tool.evaluate_display_idle(), read)
        call.assert_called_once_with()


class _LidSubscribeParameters(ctypes.Structure):
    """DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS as PowerSettingRegisterNotification
    reads it with DEVICE_NOTIFY_CALLBACK."""

    _fields_ = [("Callback", ctypes.c_void_p), ("Context", ctypes.c_void_p)]


_NOTIFY_CALLBACK = ctypes.WINFUNCTYPE(
    ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p
)
PBT_POWERSETTINGCHANGE = 0x8013


def _power_broadcast(setting: str, data: int) -> ctypes.Array:
    """A POWERBROADCAST_SETTING whose Data is the DWORD ``data`` (0 closed,
    1 open for the lid switch)."""
    raw = uuid.UUID(setting).bytes_le + struct.pack(
        "<II", ctypes.sizeof(ctypes.c_uint), data
    )
    return ctypes.create_string_buffer(raw, len(raw))


class _LidHost(_Host):
    """_Host plus the powrprof calls the lid read makes. ``on_register`` is
    called from inside PowerSettingRegisterNotification with the arguments
    the read gave it."""

    def __init__(self, lid_present: int = 1, *, line_status: int = 1) -> None:
        super().__init__(line_status)
        self.lid_present = lid_present
        self.on_register = None
        self.register_rc = 0
        self.register_calls: list[tuple[object, ...]] = []
        self.unregistered: list[object] = []
        self.after_unregister: list = []

        def get_capabilities(ref):
            ref._obj.LidPresent = self.lid_present
            return 1

        def register(guid, flags, recipient, handle_ref):
            self.register_calls.append((guid, flags, recipient, handle_ref))
            if self.on_register is not None:
                self.on_register(guid, flags, recipient, handle_ref)
            return self.register_rc

        def unregister(handle):
            self.unregistered.append(getattr(handle, "value", handle))
            for action in list(self.after_unregister):
                action()
            return 0

        self.powrprof.GetPwrCapabilities = _Call(
            "GetPwrCapabilities", self.log, get_capabilities
        )
        self.powrprof.PowerSettingRegisterNotification = _Call(
            "PowerSettingRegisterNotification", self.log, register
        )
        self.powrprof.PowerSettingUnregisterNotification = _Call(
            "PowerSettingUnregisterNotification", self.log, unregister
        )


class LidReadTest(unittest.TestCase):
    """read_display_idle's lid_closed: True closed, False open, None no lid
    or a failed read."""

    def read(self, host: _Host) -> mcp_capture.DisplayIdle:
        libraries = {
            "user32": host.user32,
            "kernel32": host.kernel32,
            "powrprof": host.powrprof,
        }
        with patch.object(mcp_capture.sys, "platform", "win32"), patch(
            "ctypes.WinDLL",
            create=True,
            side_effect=lambda name, **_kwargs: libraries[name],
        ):
            return mcp_capture.read_display_idle()

    def test_the_wait_is_one_second(self) -> None:
        self.assertEqual(1.0, mcp_capture.LID_STATE_WAIT_S)
        self.assertEqual(
            "ba3e0f4d-b817-4094-a2d1-d56379e6a0f3",
            mcp_capture.GUID_LIDSWITCH_STATE_CHANGE,
        )

    def test_without_a_lid_nothing_is_registered_and_nothing_waits(self) -> None:
        host = _LidHost(lid_present=0)
        started = time.monotonic()
        result = self.read(host)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(
            result, mcp_capture.DisplayIdle(1.256, AC_TIMEOUT_S, None)
        )
        self.assertEqual(host.register_calls, [])
        self.assertEqual(host.unregistered, [])
        self.assertEqual(host.log[-1], "GetPwrCapabilities")

    def test_an_open_lid_is_false_from_the_callback_it_receives_at_once(self) -> None:
        host = _LidHost(lid_present=1)
        seen: dict[str, object] = {}

        def on_register(guid, flags, recipient, handle_ref):
            handle_ref._obj.value = 0x1234
            parameters = recipient._obj
            buffer = _power_broadcast(LIDSWITCH_STATE_CHANGE, 1)
            seen["guid"] = str(uuid.UUID(bytes_le=bytes(guid._obj)))
            seen["flags"] = flags
            seen["callback"] = parameters.Callback
            seen["rc"] = parameters.Callback(
                None, PBT_POWERSETTINGCHANGE, ctypes.cast(buffer, ctypes.c_void_p)
            )

        host.on_register = on_register
        result = self.read(host)
        self.assertEqual(
            result, mcp_capture.DisplayIdle(1.256, AC_TIMEOUT_S, False)
        )
        self.assertEqual(seen["guid"], LIDSWITCH_STATE_CHANGE)
        self.assertEqual(seen["flags"], DEVICE_NOTIFY_CALLBACK)
        self.assertEqual(seen["rc"], 0)
        self.assertEqual(host.unregistered, [0x1234])
        self.assertEqual(
            host.log[-1], "PowerSettingUnregisterNotification"
        )

    def test_a_closed_lid_is_true_when_another_thread_calls_back(self) -> None:
        host = _LidHost(lid_present=1)
        threads: list[threading.Thread] = []

        def on_register(_guid, _flags, recipient, handle_ref):
            handle_ref._obj.value = 0x99
            parameters = recipient._obj
            buffer = _power_broadcast(LIDSWITCH_STATE_CHANGE, 0)

            def send() -> None:
                parameters.Callback(
                    None, PBT_POWERSETTINGCHANGE, ctypes.cast(buffer, ctypes.c_void_p)
                )

            thread = threading.Thread(target=send)
            thread.start()
            threads.append(thread)

        host.on_register = on_register
        result = self.read(host)
        for thread in threads:
            thread.join(2.0)
        self.assertEqual(
            result, mcp_capture.DisplayIdle(1.256, AC_TIMEOUT_S, True)
        )
        self.assertEqual(host.unregistered, [0x99])

    def test_a_callback_that_never_comes_is_none_and_still_unregisters(self) -> None:
        host = _LidHost(lid_present=1)
        host.on_register = lambda _guid, _flags, _recipient, handle_ref: setattr(
            handle_ref._obj, "value", 0x77
        )
        with patch.object(mcp_capture, "LID_STATE_WAIT_S", 0.05):
            started = time.monotonic()
            result = self.read(host)
            elapsed = time.monotonic() - started
        self.assertIsNone(result.lid_closed)
        self.assertEqual((result.session_idle_s, result.display_timeout_s), (1.256, AC_TIMEOUT_S))
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(host.unregistered, [0x77])

    def test_a_notification_of_another_setting_does_not_answer(self) -> None:
        host = _LidHost(lid_present=1)

        def on_register(_guid, _flags, recipient, handle_ref):
            handle_ref._obj.value = 0x55
            parameters = recipient._obj
            buffer = _power_broadcast(
                "5d3e9a8a-1b2c-4c3d-8e9f-0a1b2c3d4e5f", 0
            )
            parameters.Callback(
                None, PBT_POWERSETTINGCHANGE, ctypes.cast(buffer, ctypes.c_void_p)
            )

        host.on_register = on_register
        with patch.object(mcp_capture, "LID_STATE_WAIT_S", 0.05):
            result = self.read(host)
        self.assertIsNone(result.lid_closed)
        self.assertEqual(host.unregistered, [0x55])

    def test_a_notification_of_another_kind_does_not_answer(self) -> None:
        host = _LidHost(lid_present=1)

        def on_register(_guid, _flags, recipient, handle_ref):
            handle_ref._obj.value = 0x56
            parameters = recipient._obj
            buffer = _power_broadcast(LIDSWITCH_STATE_CHANGE, 0)
            parameters.Callback(
                None,
                PBT_POWERSETTINGCHANGE - 1,
                ctypes.cast(buffer, ctypes.c_void_p),
            )

        host.on_register = on_register
        with patch.object(mcp_capture, "LID_STATE_WAIT_S", 0.05):
            result = self.read(host)
        self.assertIsNone(result.lid_closed)
        self.assertEqual(host.unregistered, [0x56])

    def test_a_failed_lid_read_is_none_and_keeps_the_other_two(self) -> None:
        for label, setup, unregistered in (
            ("no capabilities", lambda host: setattr(host.powrprof.GetPwrCapabilities, "answer", 0), 0),
            ("capabilities raise", lambda host: setattr(host.powrprof.GetPwrCapabilities, "answer", _raises), 0),
            ("register error", lambda host: setattr(host.powrprof.PowerSettingRegisterNotification, "answer", 5), 0),
            ("register raises", lambda host: setattr(host.powrprof.PowerSettingRegisterNotification, "answer", _raises), 0),
        ):
            with self.subTest(label):
                host = _LidHost(lid_present=1)
                setup(host)
                result = self.read(host)
                self.assertEqual(
                    result, mcp_capture.DisplayIdle(1.256, AC_TIMEOUT_S, None)
                )
                self.assertEqual(len(host.unregistered), unregistered)

    def test_the_callback_is_alive_until_after_the_unregister(self) -> None:
        host = _LidHost(lid_present=1)
        answers: list[object] = []

        def on_register(_guid, _flags, recipient, handle_ref):
            handle_ref._obj.value = 0x42
            parameters = recipient._obj
            first = _power_broadcast(LIDSWITCH_STATE_CHANGE, 0)
            answers.append(
                parameters.Callback(
                    None, PBT_POWERSETTINGCHANGE, ctypes.cast(first, ctypes.c_void_p)
                )
            )
            later = _power_broadcast(LIDSWITCH_STATE_CHANGE, 1)

            def again() -> None:
                answers.append(
                    parameters.Callback(
                        None,
                        PBT_POWERSETTINGCHANGE,
                        ctypes.cast(later, ctypes.c_void_p),
                    )
                )

            host.after_unregister.append(again)

        host.on_register = on_register
        result = self.read(host)
        self.assertEqual(
            result, mcp_capture.DisplayIdle(1.256, AC_TIMEOUT_S, True)
        )
        self.assertEqual(answers, [0, 0])
        self.assertEqual(host.unregistered, [0x42])


_IDLE = mcp_capture.DisplayIdle(594.0, AC_TIMEOUT_S, False)


def _desktop(error_code: str | None = None) -> mcp_capture.PrerunDesktopResult:
    black = error_code is not None
    return mcp_capture.PrerunDesktopResult(
        error_code=error_code,
        desktop="unlocked",
        mean_brightness=0.0 if black else 80.0,
        nonblack_ratio=0.0 if black else 0.9,
        waited_s=0.01,
        remediation=mcp_capture.REMEDIATION_DESKTOP_ALL_BLACK if black else "",
    )


def _steam(error_code: str | None = None) -> steam_preflight.SteamSessionResult:
    return steam_preflight.SteamSessionResult(
        error_code=error_code,
        steam_registered_pid=1,
        steam_live_pids=(1,),
        remediation="ok" if error_code is None else steam_preflight.REMEDIATION,
    )


class DisplayIdleWiringTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        no_server_boot_wait(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # A dev root whose role roots and default leaves exist, so the
        # preflight's instance-folder check passes (test_instance_config_
        # missing_remedy covers the check itself).
        dev_root = Path(temporary.name)
        for root in ("_server", "_client"):
            (dev_root / root / "profiles").mkdir(parents=True)
        self.terminal = {
            "cleanup_degraded": False,
            "error_code": None,
            "exit_code": 0,
            "ok": True,
            "run_id": RUN_ID,
        }
        self.launch = AsyncMock(side_effect=self._launch)
        self.desktop = Mock(return_value=_desktop())
        self.display = Mock(return_value=_IDLE)
        self.steam = Mock(return_value=_steam())
        bundle = _Bundle(_sealed(_policy(dev_root=str(dev_root))))
        for owner, name, value in (
            (dayz_test_tool, "open_approved_launcher", Mock(return_value=_Opened())),
            (
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                Mock(return_value=bundle),
            ),
            (
                dayz_test_tool.secure_launcher,
                "execute_secure_launcher_request",
                self.launch,
            ),
            (dayz_test_tool, "evaluate_prerun_desktop", self.desktop),
            (dayz_test_tool, "evaluate_display_idle", self.display),
            (dayz_test_tool, "evaluate_steam_session", self.steam),
            # The sealed request takes a Windows lock root, which the test
            # temp root is not on a POSIX host. A pure path opens nothing.
            (
                server_cli,
                "shared_root",
                Mock(return_value=PureWindowsPath(r"C:\d490")),
            ),
        ):
            patcher = patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _launch(self, _raw_request: bytes, **kwargs: object) -> int:
        await kwargs["execution_started_cb"]()
        kwargs["output_sink"]("stdout", _terminal(self.terminal))
        return self.terminal["exit_code"]

    async def run_tool(self, mode: str, **kwargs: object) -> dict[str, object]:
        return await dayz_test_tool.execute_dayz_test_run(
            _Runtime(),
            project="ExampleMod",
            mode=mode,
            extra_mods=["@DayZ_MCP"],
            **kwargs,
        )

    def assertIdle(self, result: dict[str, object], expected: tuple) -> None:
        self.assertEqual(
            (
                result["session_idle_s"],
                result["display_timeout_s"],
                result["lid_closed"],
            ),
            expected,
        )

    async def test_a_client_starting_launch_answers_what_was_read(self) -> None:
        result = await self.run_tool("all")
        self.assertEqual(
            (result["status"], result["run_id"]), ("succeeded", RUN_ID)
        )
        self.assertIdle(result, (594.0, AC_TIMEOUT_S, False))
        self.desktop.assert_called_once_with()
        self.display.assert_called_once_with()
        self.launch.assert_awaited_once()

    async def test_a_closed_lid_is_published_next_to_the_idle_time(self) -> None:
        for mode, preflight, run_id in (
            ("all", False, None),
            ("all", True, None),
            ("client", True, RUN_ID),
        ):
            with self.subTest(mode=mode, preflight=preflight, run_id=run_id):
                self.display.return_value = mcp_capture.DisplayIdle(
                    594.0, AC_TIMEOUT_S, True
                )
                result = await self.run_tool(
                    mode, preflight=preflight, run_id=run_id
                )
                self.assertEqual(result["status"], "succeeded")
                self.assertIdle(result, (594.0, AC_TIMEOUT_S, True))

    async def test_a_client_mode_preflight_answers_what_was_read(self) -> None:
        for mode, run_id in (("all", None), ("client", RUN_ID)):
            with self.subTest(mode=mode):
                self.display.reset_mock()
                result = await self.run_tool(mode, preflight=True, run_id=run_id)
                self.assertEqual(
                    (result["status"], result["preflight"]), ("succeeded", True)
                )
                self.assertIdle(result, (594.0, AC_TIMEOUT_S, False))
                self.display.assert_called_once_with()
        self.launch.assert_not_awaited()

    async def test_a_server_only_run_reads_nothing_and_answers_null(self) -> None:
        for preflight in (False, True):
            with self.subTest(preflight=preflight):
                result = await self.run_tool("server", preflight=preflight)
                self.assertEqual(result["status"], "succeeded")
                self.assertIdle(result, (None, None, None))
        self.desktop.assert_not_called()
        self.display.assert_not_called()

    async def test_a_desktop_gate_refusal_reads_nothing_and_answers_null(
        self,
    ) -> None:
        self.desktop.return_value = _desktop(mcp_capture.DESKTOP_ALL_BLACK)
        for preflight in (False, True):
            with self.subTest(preflight=preflight):
                result = await self.run_tool("all", preflight=preflight)
                self.assertEqual(result["error_code"], mcp_capture.DESKTOP_ALL_BLACK)
                self.assertIdle(result, (None, None, None))
        self.display.assert_not_called()
        self.launch.assert_not_awaited()

    async def test_a_refusal_after_the_gate_answers_null(self) -> None:
        self.steam.return_value = _steam(steam_preflight.STEAM_SESSION_STALE)
        for preflight in (False, True):
            with self.subTest(preflight=preflight):
                result = await self.run_tool("all", preflight=preflight)
                self.assertEqual(
                    result["error_code"], steam_preflight.STEAM_SESSION_STALE
                )
                self.assertIdle(result, (None, None, None))
        self.assertEqual(self.display.call_count, 2)
        self.launch.assert_not_awaited()

    async def test_a_failure_after_the_gate_answers_null(self) -> None:
        self.terminal = {
            "cleanup_degraded": False,
            "error_code": "readiness_timeout",
            "exit_code": 1,
            "ok": False,
            "run_id": None,
        }
        result = await self.run_tool("all")
        self.assertEqual(
            (result["status"], result["error_code"]),
            ("failed", "readiness_timeout"),
        )
        self.assertIdle(result, (None, None, None))
        self.display.assert_called_once_with()
        self.launch.assert_awaited_once()

    def test_every_compact_result_has_both_keys(self) -> None:
        for ok in (True, False):
            with self.subTest(ok=ok):
                terminal = dayz_test_tool.WorkerTerminal(
                    cleanup_degraded=False,
                    error_code=None if ok else "readiness_timeout",
                    exit_code=0 if ok else 2,
                    ok=ok,
                    run_id=RUN_ID if ok else None,
                )
                common = dict(
                    terminal=terminal,
                    project="ExampleMod",
                    mode="all",
                    started_at=0.0,
                    artifacts_paths=[],
                )
                self.assertIdle(
                    dayz_test_tool._compact_result(**common), (None, None, None)
                )


def _black_frame_capture(lid_closed: bool | None) -> object:
    """grab_stable_frame's payload for an all-black frame with that lid read."""

    def black_frame(output_path: str, **_: object) -> dict[str, object]:
        from PIL import Image

        Image.new("RGB", (200, 120), (0, 0, 0)).save(output_path, format="PNG")
        return {
            "ok": True,
            "error": "",
            "method": "printwindow",
            "window": {
                "pid": 4242,
                "class": "DayZ",
                "title": "DayZ",
                "left": 0,
                "top": 0,
                "width": 200,
                "height": 120,
            },
            "client": {"left": 0, "top": 20, "width": 200, "height": 100},
            "clientStats": {"meanBrightness": 0.0, "nonBlackRatio": 0.0},
            "sha256": "0" * 64,
        }

    read = mcp_capture.DisplayIdle(10.0, 0, lid_closed)
    with patch.object(
        mcp_capture, "_run_window_capture", side_effect=black_frame
    ), patch.object(mcp_capture, "read_display_idle", return_value=read):
        return mcp_capture.grab_stable_frame(frames=1, cmdline_match=r"P:\profiles")


class AllBlackLidClosedCaptureTest(unittest.TestCase):
    """A frame_client_all_black capture on a closed lid says so."""

    def setUp(self) -> None:
        isolate_capture_frame_state(self)

    def test_a_closed_lid_keeps_the_code_and_carries_the_sentence(self) -> None:
        payload = _black_frame_capture(True)
        self.assertIsInstance(payload, dict)
        self.assertIs(True, payload.get("isError"))
        self.assertEqual("frame_client_all_black", payload.get("error"))
        self.assertEqual(
            mcp_capture.LID_CLOSED_CAPTURE_TEXT, payload.get("remediation")
        )
        self.assertIn("open the lid", mcp_capture.LID_CLOSED_CAPTURE_TEXT)
        self.assertIn(
            "connect another display", mcp_capture.LID_CLOSED_CAPTURE_TEXT
        )

    def test_an_open_or_absent_lid_carries_no_sentence(self) -> None:
        for lid in (False, None):
            with self.subTest(lid_closed=lid):
                payload = _black_frame_capture(lid)
                self.assertEqual("frame_client_all_black", payload.get("error"))
                self.assertNotIn("remediation", payload)
                self.assertNotIn("lid_closed", payload)

    def test_a_non_black_capture_reads_no_lid(self) -> None:
        from PIL import Image

        def live_frame(output_path: str, **_: object) -> dict[str, object]:
            Image.new("RGB", (200, 120), (80, 100, 120)).save(
                output_path, format="PNG"
            )
            return {
                "ok": True,
                "error": "",
                "method": "printwindow",
                "window": {
                    "pid": 4242,
                    "class": "DayZ",
                    "title": "DayZ",
                    "left": 0,
                    "top": 0,
                    "width": 200,
                    "height": 120,
                },
                "client": {"left": 0, "top": 20, "width": 200, "height": 100},
                "clientStats": {"meanBrightness": 96.0, "nonBlackRatio": 1.0},
                "sha256": "0" * 64,
            }

        with patch.object(
            mcp_capture, "_run_window_capture", side_effect=live_frame
        ), patch.object(mcp_capture, "read_display_idle") as read:
            result = mcp_capture.grab_stable_frame(
                frames=1, cmdline_match=r"P:\profiles"
            )
        self.assertIsInstance(result, Image.Image)
        if isinstance(result, Image.Image):
            result.close()
        read.assert_not_called()


class CaptureErrorTextTest(unittest.IsolatedAsyncioTestCase):
    """What the MCP client sees when capture_screenshot fails on a black frame."""

    def setUp(self) -> None:
        isolate_capture_frame_state(self)
        self.app, self.runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        self.runtime.lifecycle_status = AsyncMock(return_value={"runs": []})

    async def error_text(self, payload: object) -> str:
        with patch.object(
            server.mcp_capture, "capture_dual", return_value=payload
        ):
            with self.assertRaises(Exception) as caught:
                await self.app.call_tool("capture_screenshot", {"frames": 1})
        text = str(caught.exception)
        prefix = "Error executing tool capture_screenshot: "
        return text[len(prefix) :] if text.startswith(prefix) else text

    async def test_a_closed_lid_error_says_it_and_what_to_do(self) -> None:
        payload = _black_frame_capture(True)
        text = await self.error_text(payload)
        self.assertEqual(
            f"frame_client_all_black; {mcp_capture.LID_CLOSED_CAPTURE_TEXT}", text
        )
        self.assertIn("open the lid", text)
        self.assertIn("connect another display", text)

    async def test_an_open_or_absent_lid_error_is_the_one_of_today(self) -> None:
        for lid in (False, None):
            with self.subTest(lid_closed=lid):
                payload = _black_frame_capture(lid)
                text = await self.error_text(payload)
                self.assertEqual("frame_client_all_black", text)

    async def test_a_remediation_other_than_the_lid_text_does_not_reach_the_client(
        self,
    ) -> None:
        # Only the known constant passes the filter; any other text could
        # carry a host path, so the error is the bare code.
        payload = _black_frame_capture(True)
        assert isinstance(payload, dict)
        payload["remediation"] = r"See C:\Games\DayZ\profiles\_client\dayz_mcp.json."
        text = await self.error_text(payload)
        self.assertEqual("frame_client_all_black", text)
        self.assertNotIn("dayz_mcp.json", text)


if __name__ == "__main__":
    unittest.main()
