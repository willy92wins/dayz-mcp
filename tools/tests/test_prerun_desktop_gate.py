"""Pre-run desktop unlock + brightness gate (fb-20260918-134756-05a0 / c0e5)."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock, patch

from PIL import Image

import mcp_capture
from dayz_mcp import dayz_test_tool
from tests._tiers import (
    FAST_TIER_ONLY,
    install_fast_tier_desktop_gate_guard,
    reject_real_desktop_gate_in_fast_tier,
    slow_test,
)
from dayz_mcp import server
from dayz_mcp import steam_preflight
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
from tests.hang_guard_helpers import HANG_GUARD_S


def _bright(**_kwargs: object) -> dict[str, object]:
    return {"ok": True, "mean_brightness": 80.0, "nonblack_ratio": 0.9}


def _black(**_kwargs: object) -> dict[str, object]:
    return {"ok": True, "mean_brightness": 0.0, "nonblack_ratio": 0.0}


def _ok_desktop() -> mcp_capture.PrerunDesktopResult:
    return mcp_capture.PrerunDesktopResult(
        error_code=None,
        desktop="unlocked",
        mean_brightness=80.0,
        nonblack_ratio=0.9,
        waited_s=0.01,
        remediation="",
    )


def _locked_desktop() -> mcp_capture.PrerunDesktopResult:
    return mcp_capture.PrerunDesktopResult(
        error_code=mcp_capture.SESSION_LOCKED,
        desktop="locked",
        mean_brightness=None,
        nonblack_ratio=None,
        waited_s=30.0,
        remediation=mcp_capture.REMEDIATION_SESSION_LOCKED,
    )


def _failed_desktop() -> mcp_capture.PrerunDesktopResult:
    return mcp_capture.PrerunDesktopResult(
        error_code=mcp_capture.DESKTOP_PROBE_FAILED,
        desktop="unlocked",
        mean_brightness=None,
        nonblack_ratio=None,
        waited_s=30.0,
        remediation=mcp_capture.REMEDIATION_DESKTOP_PROBE_FAILED,
    )


class PrerunDesktopGateTest(unittest.TestCase):
    def test_unlocked_and_bright_passes_without_sleep(self) -> None:
        sleeps: list[float] = []
        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            probe_desktop=lambda: "unlocked",
            probe_brightness=_bright,
            sleeper=sleeps.append,
            clock=lambda: 0.0,
        )
        self.assertIsNone(result.error_code)
        self.assertEqual(result.desktop, "unlocked")
        self.assertEqual(result.mean_brightness, 80.0)
        self.assertEqual(sleeps, [])

    def test_locked_waits_then_aborts_session_locked(self) -> None:
        now = {"t": 0.0}

        def clock() -> float:
            return now["t"]

        def sleeper(delta: float) -> None:
            now["t"] = now["t"] + delta

        brightness = mock.Mock(side_effect=_bright)
        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            poll_s=10,
            probe_desktop=lambda: "locked",
            probe_brightness=brightness,
            sleeper=sleeper,
            clock=clock,
        )
        self.assertEqual(result.error_code, "session_locked")
        self.assertIn("Unlock", result.remediation)
        self.assertIn("frame_client_all_black", result.remediation)
        self.assertGreaterEqual(result.waited_s, 30.0)
        brightness.assert_not_called()

    def test_black_waits_then_aborts_desktop_all_black(self) -> None:
        now = {"t": 0.0}

        def clock() -> float:
            return now["t"]

        def sleeper(delta: float) -> None:
            now["t"] = now["t"] + delta

        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            poll_s=10,
            probe_desktop=lambda: "unlocked",
            probe_brightness=_black,
            sleeper=sleeper,
            clock=clock,
        )
        self.assertEqual(result.error_code, "desktop_all_black")
        self.assertIn("all-black", result.remediation)
        self.assertIn("frame_client_all_black", result.remediation)
        self.assertEqual(result.mean_brightness, 0.0)
        self.assertGreaterEqual(result.waited_s, 30.0)

    def test_locked_then_unlocks_and_bright_passes(self) -> None:
        now = {"t": 0.0}
        desktops = ["locked", "locked", "unlocked"]

        def clock() -> float:
            return now["t"]

        def sleeper(delta: float) -> None:
            now["t"] = now["t"] + delta

        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            poll_s=5,
            probe_desktop=lambda: desktops.pop(0) if desktops else "unlocked",
            probe_brightness=_bright,
            sleeper=sleeper,
            clock=clock,
        )
        self.assertIsNone(result.error_code)
        self.assertEqual(result.desktop, "unlocked")

    def test_black_then_bright_passes(self) -> None:
        now = {"t": 0.0}
        probes = [_black, _bright]

        def clock() -> float:
            return now["t"]

        def sleeper(delta: float) -> None:
            now["t"] = now["t"] + delta

        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            poll_s=5,
            probe_desktop=lambda: "unlocked",
            probe_brightness=lambda **_kwargs: probes.pop(0)(),
            sleeper=sleeper,
            clock=clock,
        )
        self.assertIsNone(result.error_code)
        self.assertEqual(result.mean_brightness, 80.0)

    def test_unsupported_probe_does_not_block(self) -> None:
        sleeps: list[float] = []
        result = mcp_capture.run_prerun_desktop_gate(
            probe_desktop=lambda: "unknown",
            probe_brightness=lambda **_kwargs: {
                "ok": False,
                "error": "desktop_probe_unsupported",
            },
            sleeper=sleeps.append,
            clock=lambda: 0.0,
        )
        self.assertIsNone(result.error_code)
        self.assertEqual(sleeps, [])

    def test_probe_failed_retries_then_fail_closed(self) -> None:
        now = {"t": 0.0}

        def clock() -> float:
            return now["t"]

        def sleeper(delta: float) -> None:
            now["t"] = now["t"] + delta

        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            poll_s=10,
            probe_desktop=lambda: "unlocked",
            probe_brightness=lambda **_kwargs: {
                "ok": False,
                "error": "desktop_probe_failed",
            },
            sleeper=sleeper,
            clock=clock,
        )
        self.assertEqual(result.error_code, "desktop_probe_failed")
        self.assertIn("refused", result.remediation)
        self.assertIn("frame_client_all_black", result.remediation)
        self.assertGreaterEqual(result.waited_s, 30.0)

    def test_wait_false_probe_failed_fail_closed(self) -> None:
        sleeps: list[float] = []
        result = mcp_capture.run_prerun_desktop_gate(
            wait=False,
            probe_desktop=lambda: "unlocked",
            probe_brightness=lambda **_kwargs: {
                "ok": False,
                "error": "desktop_probe_failed",
            },
            sleeper=sleeps.append,
            clock=lambda: 0.0,
        )
        self.assertEqual(result.error_code, "desktop_probe_failed")
        self.assertEqual(sleeps, [])

    def test_bright_probe_after_deadline_is_rejected(self) -> None:
        now = {"t": 0.0}

        def clock() -> float:
            return now["t"]

        def bright_late(**_kwargs: object) -> dict[str, object]:
            now["t"] = now["t"] + 0.10
            return _bright()

        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=0.05,
            poll_s=1.0,
            probe_desktop=lambda: "unlocked",
            probe_brightness=bright_late,
            sleeper=lambda _delta: None,
            clock=clock,
        )
        self.assertEqual(result.error_code, "desktop_probe_timeout")
        self.assertIsNotNone(result.mean_brightness)
        self.assertGreaterEqual(result.waited_s, 0.05)

    def test_wait_false_aborts_immediately_when_locked(self) -> None:
        sleeps: list[float] = []
        result = mcp_capture.run_prerun_desktop_gate(
            wait=False,
            probe_desktop=lambda: "locked",
            probe_brightness=_bright,
            sleeper=sleeps.append,
            clock=lambda: 0.0,
        )
        self.assertEqual(result.error_code, "session_locked")
        self.assertEqual(sleeps, [])

    def test_brightness_timeout_aborts_with_token(self) -> None:
        now = {"t": 0.0}

        def clock() -> float:
            return now["t"]

        def sleeper(delta: float) -> None:
            now["t"] = now["t"] + delta

        result = mcp_capture.run_prerun_desktop_gate(
            timeout_s=30,
            poll_s=10,
            probe_desktop=lambda: "unlocked",
            probe_brightness=lambda **_kwargs: {
                "ok": False,
                "error": "desktop_probe_timeout",
            },
            sleeper=sleeper,
            clock=clock,
        )
        self.assertEqual(result.error_code, "desktop_probe_timeout")
        self.assertIn("did not finish", result.remediation)
        self.assertGreaterEqual(result.waited_s, 30.0)

    def test_probe_desktop_brightness_off_windows_is_unsupported(self) -> None:
        with mock.patch.object(mcp_capture.sys, "platform", "linux"):
            result = mcp_capture.probe_desktop_brightness()
        self.assertEqual(
            {"ok": False, "error": "desktop_probe_unsupported"}, result
        )

    def test_probe_desktop_brightness_reads_imagegrab(self) -> None:
        image = Image.new("RGB", (64, 64), (80, 80, 80))
        with mock.patch.object(mcp_capture.sys, "platform", "win32"):
            with mock.patch("PIL.ImageGrab.grab", return_value=image):
                result = mcp_capture.probe_desktop_brightness()
        self.assertTrue(result.get("ok"))
        self.assertGreater(float(result["mean_brightness"]), 1.0)
        self.assertGreater(float(result["nonblack_ratio"]), 0.01)

    @slow_test
    def test_probe_desktop_brightness_timeout_does_not_wait_for_slow_worker(self) -> None:
        returned = threading.Event()
        ended = threading.Event()
        outlasted: list[bool] = []

        def slow_grab() -> Image.Image:
            # Slower than the probe: it goes on until the probe has returned.
            outlasted.append(returned.wait(HANG_GUARD_S))
            ended.set()
            return Image.new("RGB", (16, 16), (80, 80, 80))

        with mock.patch.object(mcp_capture.sys, "platform", "win32"):
            with mock.patch("PIL.ImageGrab.grab", side_effect=slow_grab):
                result = mcp_capture.probe_desktop_brightness(timeout_s=0.05)
                returned.set()
                # Inside the patch: a late worker would take a real capture.
                self.assertTrue(ended.wait(HANG_GUARD_S), "the capture did not end")
        self.assertEqual(result, {"ok": False, "error": "desktop_probe_timeout"})
        self.assertEqual(outlasted, [True], "the probe waited for the capture")

    def test_probe_desktop_brightness_hung_worker_returns_at_timeout(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def hung_grab() -> Image.Image:
            started.set()
            release.wait(10.0)
            return Image.new("RGB", (16, 16), (80, 80, 80))

        with mock.patch.object(mcp_capture.sys, "platform", "win32"):
            with mock.patch("PIL.ImageGrab.grab", side_effect=hung_grab):
                t0 = time.monotonic()
                result = mcp_capture.probe_desktop_brightness(timeout_s=0.08)
                elapsed = time.monotonic() - t0
        release.set()
        self.assertTrue(started.wait(1.0))
        self.assertEqual(result, {"ok": False, "error": "desktop_probe_timeout"})
        self.assertLess(elapsed, 0.4)
        self.assertGreaterEqual(elapsed, 0.05)

    def test_probe_desktop_brightness_grab_exception_is_failed(self) -> None:
        with mock.patch.object(mcp_capture.sys, "platform", "win32"):
            with mock.patch("PIL.ImageGrab.grab", side_effect=OSError("boom")):
                result = mcp_capture.probe_desktop_brightness()
        self.assertEqual(result, {"ok": False, "error": "desktop_probe_failed"})


class PrerunDesktopDayzTestRunTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        no_server_boot_wait(self)

    async def test_locked_desktop_refuses_before_launch(self) -> None:
        policy = _policy()
        launch = AsyncMock()
        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            new=launch,
        ), patch.object(
            dayz_test_tool, "evaluate_prerun_desktop", return_value=_locked_desktop()
        ):
            result = await dayz_test_tool.execute_dayz_test_run(
                _Runtime(),
                project="ExampleMod",
                mode="all",
                extra_mods=["@DayZ_MCP"],
            )

        launch.assert_not_awaited()
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["run_id"])
        self.assertEqual(result["phase"], "validating")
        self.assertEqual(result["error_code"], "session_locked")
        self.assertIn("Unlock", str(result["remediation"]))

    async def test_locked_desktop_refuses_preflight_before_launch(self) -> None:
        policy = _policy()
        launch = AsyncMock()
        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            new=launch,
        ), patch.object(
            dayz_test_tool, "evaluate_prerun_desktop", return_value=_locked_desktop()
        ):
            result = await dayz_test_tool.execute_dayz_test_run(
                _Runtime(),
                project="ExampleMod",
                mode="all",
                preflight=True,
                extra_mods=["@DayZ_MCP"],
            )

        launch.assert_not_awaited()
        self.assertEqual(result["error_code"], "session_locked")
        self.assertEqual(
            result.get("preflight_skipped_checks"),
            ["process_launch", "readiness", "initialization_evidence"],
        )

    async def test_server_mode_does_not_consult_desktop_gate(self) -> None:
        policy = _policy()

        async def launch(_raw_request: bytes, **kwargs: object) -> int:
            await kwargs["execution_started_cb"]()
            kwargs["output_sink"](
                "stdout",
                _terminal(
                    {
                        "cleanup_degraded": False,
                        "error_code": None,
                        "exit_code": 0,
                        "ok": True,
                        "run_id": RUN_ID,
                    }
                ),
            )
            return 0

        desktop = mock.Mock(return_value=_locked_desktop())
        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=launch,
        ), patch.object(
            dayz_test_tool, "evaluate_prerun_desktop", desktop
        ):
            result = await dayz_test_tool.execute_dayz_test_run(
                _Runtime(),
                project="ExampleMod",
                mode="server",
                extra_mods=["@DayZ_MCP"],
            )

        desktop.assert_not_called()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["run_id"], RUN_ID)

    async def test_bright_desktop_reaches_launcher(self) -> None:
        policy = _policy()

        async def launch(_raw_request: bytes, **kwargs: object) -> int:
            await kwargs["execution_started_cb"]()
            kwargs["output_sink"](
                "stdout",
                _terminal(
                    {
                        "cleanup_degraded": False,
                        "error_code": None,
                        "exit_code": 0,
                        "ok": True,
                        "run_id": RUN_ID,
                    }
                ),
            )
            return 0

        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=launch,
        ), patch.object(
            dayz_test_tool, "evaluate_prerun_desktop", return_value=_ok_desktop()
        ), patch.object(
            dayz_test_tool,
            "evaluate_steam_session",
            return_value=steam_preflight.SteamSessionResult(
                error_code=None,
                steam_registered_pid=1,
                steam_live_pids=(1,),
                remediation="ok",
            ),
        ):
            result = await dayz_test_tool.execute_dayz_test_run(
                _Runtime(),
                project="ExampleMod",
                mode="all",
                extra_mods=["@DayZ_MCP"],
            )

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["run_id"], RUN_ID)

    async def test_windows_probe_failed_refuses_before_launch(self) -> None:
        policy = _policy()
        launch = AsyncMock()
        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            new=launch,
        ), patch.object(
            dayz_test_tool, "evaluate_prerun_desktop", return_value=_failed_desktop()
        ):
            result = await dayz_test_tool.execute_dayz_test_run(
                _Runtime(),
                project="ExampleMod",
                mode="all",
                extra_mods=["@DayZ_MCP"],
            )

        launch.assert_not_awaited()
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["run_id"])
        self.assertEqual(result["phase"], "validating")
        self.assertEqual(result["error_code"], "desktop_probe_failed")
        self.assertIn("refused", str(result["remediation"]))

    @slow_test
    async def test_heartbeat_progresses_during_gate_wait(self) -> None:
        # The gate's clock passes its deadline once the loop has ticked three
        # times since the gate looked at the desktop, so its wait lasts as long
        # as those ticks need. A gate that does not wait ends before them.
        give_up_at = time.monotonic() + HANG_GUARD_S
        began = threading.Event()
        ticked = threading.Event()

        def probe_desktop() -> str:
            began.set()
            return "locked"

        def clock() -> float:
            return 1.0 if ticked.is_set() or time.monotonic() >= give_up_at else 0.0

        ticks = {"n": 0}

        async def heartbeat() -> None:
            while True:
                if began.is_set():
                    ticks["n"] = ticks["n"] + 1
                    if ticks["n"] >= 3:
                        ticked.set()
                await asyncio.sleep(0.01)

        task = asyncio.create_task(heartbeat())
        try:
            result = await asyncio.to_thread(
                mcp_capture.run_prerun_desktop_gate,
                timeout_s=0.12,
                poll_s=0.04,
                probe_desktop=probe_desktop,
                probe_brightness=_bright,
                clock=clock,
            )
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.assertEqual(result.error_code, "session_locked")
        self.assertGreaterEqual(ticks["n"], 3)

    async def test_execute_path_keeps_event_loop_alive_during_gate(self) -> None:
        # The gate holds its thread until the loop has ticked three times
        # since it began, for at most 5 s. A pause of the loop delays those
        # ticks: the test passes if the third lands before that wait runs out
        # (one heartbeat step took 0.109 s in a 3.11 CI run) and fails if it
        # does not, so what counts is the time left in the wait, not the
        # length of one pause. A gate run on the loop thread blocks the ticks,
        # and its wait ends at 5 s without them. The test does not time how
        # long the loop is blocked, so it misses a caller that runs the gate
        # in a thread but also blocks the loop, as long as the third tick
        # still lands inside the wait.
        began = threading.Event()
        ticked = threading.Event()
        seen = {"ticks": False}

        def blocking_gate(*_args: object, **_kwargs: object) -> mcp_capture.PrerunDesktopResult:
            began.set()
            seen["ticks"] = ticked.wait(5.0)
            return _locked_desktop()

        ticks = {"n": 0}

        async def heartbeat() -> None:
            while True:
                if began.is_set():
                    ticks["n"] = ticks["n"] + 1
                    if ticks["n"] >= 3:
                        ticked.set()
                await asyncio.sleep(0.01)

        policy = _policy()
        launch = AsyncMock()
        task = asyncio.create_task(heartbeat())
        try:
            with patch.object(
                dayz_test_tool, "open_approved_launcher", return_value=_Opened()
            ), patch.object(
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                return_value=_Bundle(_sealed(policy)),
            ), patch.object(
                dayz_test_tool.secure_launcher,
                "execute_secure_launcher_request",
                new=launch,
            ), patch.object(
                dayz_test_tool, "evaluate_prerun_desktop", side_effect=blocking_gate
            ):
                result = await dayz_test_tool.execute_dayz_test_run(
                    _Runtime(),
                    project="ExampleMod",
                    mode="all",
                    extra_mods=["@DayZ_MCP"],
                )
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        launch.assert_not_awaited()
        self.assertEqual(result["error_code"], "session_locked")
        self.assertTrue(seen["ticks"])


class PrerunDesktopDescriptionTest(unittest.TestCase):
    def test_readme_names_capture_tandem_step_zero(self) -> None:
        readme = Path(server.__file__).resolve().parents[1] / "README-mcp.md"
        text = readme.read_text(encoding="utf-8")
        self.assertIn("### Capture tandems (step 0)", text)
        self.assertIn("session_locked", text)
        self.assertIn("desktop_all_black", text)
        self.assertIn("desktop_probe_timeout", text)
        self.assertIn("desktop_probe_failed", text)
        self.assertIn("desktop_probe_unsupported", text)
        self.assertIn("frame_client_all_black", text)

    def test_capture_screenshot_description_names_the_prerun_gate(self) -> None:
        text = Path(server.__file__).read_text(encoding="utf-8")
        start = text.index("Capture a screenshot from the DayZDiag window.")
        end = text.index("async def capture_screenshot")
        description = text[start:end]
        self.assertIn("dayz_test_run waits up to 30 s", description)
        self.assertIn("desktop_all_black", description)
        self.assertIn("desktop_probe_timeout", description)
        self.assertIn("desktop_probe_failed", description)
        self.assertIn("frame_client_all_black", description)


class FastTierRealDesktopGateGuardTest(unittest.TestCase):
    """The fast tier must fail at once if a test reaches the real probes."""

    def test_real_probes_name_the_test(self) -> None:
        with self.assertRaises(AssertionError) as caught:
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=mcp_capture.probe_input_desktop,
                probe_brightness=mcp_capture.probe_desktop_brightness,
                test_id="tests.example.Class.test_method",
            )
        message = str(caught.exception)
        self.assertIn(
            "fast tier called the real pre-run desktop gate without faking it: ",
            message,
        )
        self.assertIn("tests.example.Class.test_method", message)

    def test_one_real_probe_is_enough_to_refuse(self) -> None:
        with self.assertRaises(AssertionError) as caught:
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=lambda: "unlocked",
                probe_brightness=mcp_capture.probe_desktop_brightness,
                test_id="tests.example.Class.test_brightness",
            )
        self.assertIn("tests.example.Class.test_brightness", str(caught.exception))
        with self.assertRaises(AssertionError):
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=mcp_capture.probe_input_desktop,
                probe_brightness=lambda **_kwargs: {"ok": True},
                test_id="tests.example.Class.test_desktop",
            )

    def test_injected_probes_are_not_refused(self) -> None:
        reject_real_desktop_gate_in_fast_tier(
            fast_tier=True,
            probe_desktop=lambda: "unlocked",
            probe_brightness=lambda **_kwargs: {
                "ok": True,
                "mean_brightness": 80.0,
                "nonblack_ratio": 0.9,
            },
            test_id="tests.example.Class.test_faked",
        )

    def test_the_whole_suite_does_not_refuse_real_probes(self) -> None:
        reject_real_desktop_gate_in_fast_tier(
            fast_tier=False,
            probe_desktop=mcp_capture.probe_input_desktop,
            probe_brightness=mcp_capture.probe_desktop_brightness,
            test_id="tests.example.Class.test_method",
        )

    def test_calling_the_real_gate_fails_fast_and_names_this_test(self) -> None:
        if not FAST_TIER_ONLY:
            self.skipTest(
                "the guard wraps the gate only when DAYZ_MCP_FAST_TESTS=1"
            )
        with self.assertRaises(AssertionError) as caught:
            mcp_capture.run_prerun_desktop_gate()
        self.assertIn(self.id(), str(caught.exception))
        self.assertIn(
            "fast tier called the real pre-run desktop gate without faking it: ",
            str(caught.exception),
        )

    def test_the_guard_is_still_there_after_the_module_is_reloaded(self) -> None:
        # test_capture_frame_stale reloads mcp_capture to simulate a new
        # process. That wipes a wrapper installed only at import time.
        if not FAST_TIER_ONLY:
            self.skipTest(
                "the guard wraps the gate only when DAYZ_MCP_FAST_TESTS=1"
            )
        import importlib

        importlib.reload(mcp_capture)
        self.addCleanup(importlib.reload, mcp_capture)
        with self.assertRaises(AssertionError) as caught:
            mcp_capture.run_prerun_desktop_gate()
        self.assertIn(self.id(), str(caught.exception))

    def test_saved_real_probes_are_refused_after_reload(self) -> None:
        # reload rebinds probe_input_desktop and probe_desktop_brightness.
        # A reference saved from the previous function is still a real probe
        # when a test passes it explicitly.
        if not FAST_TIER_ONLY:
            self.skipTest(
                "the guard wraps the gate only when DAYZ_MCP_FAST_TESTS=1"
            )
        import importlib

        original = mcp_capture.run_prerun_desktop_gate.__wrapped__
        saved_desktop = original.__kwdefaults__["probe_desktop"]
        saved_brightness = original.__kwdefaults__["probe_brightness"]
        importlib.reload(mcp_capture)
        self.addCleanup(importlib.reload, mcp_capture)
        self.assertIsNot(saved_desktop, mcp_capture.probe_input_desktop)
        self.assertIsNot(saved_brightness, mcp_capture.probe_desktop_brightness)
        with self.assertRaises(AssertionError) as caught:
            mcp_capture.run_prerun_desktop_gate(
                timeout_s=0,
                probe_desktop=saved_desktop,
                probe_brightness=saved_brightness,
            )
        message = str(caught.exception)
        self.assertIn(self.id(), message)
        self.assertIn(
            "fast tier called the real pre-run desktop gate without faking it: ",
            message,
        )
        with self.assertRaises(AssertionError):
            mcp_capture.run_prerun_desktop_gate(
                timeout_s=0,
                probe_desktop=saved_desktop,
                probe_brightness=lambda **_kwargs: {"ok": True},
            )
        with self.assertRaises(AssertionError):
            mcp_capture.run_prerun_desktop_gate(
                timeout_s=0,
                probe_desktop=lambda: "unlocked",
                probe_brightness=saved_brightness,
            )

    def test_a_fake_patched_onto_the_module_is_not_refused_later(self) -> None:
        # A check while the module name is patched must not stamp that fake.
        # A later call that passes the same fake explicitly is still a fake.
        def patched_fake() -> str:
            return "unlocked"

        def independent_fake() -> str:
            return "unlocked"

        def brightness_fake(**_kwargs: object) -> dict[str, object]:
            return {"ok": True, "mean_brightness": 80.0, "nonblack_ratio": 0.9}

        with mock.patch.object(mcp_capture, "probe_input_desktop", patched_fake):
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=independent_fake,
                probe_brightness=brightness_fake,
                test_id=self.id(),
            )
        reject_real_desktop_gate_in_fast_tier(
            fast_tier=True,
            probe_desktop=patched_fake,
            probe_brightness=brightness_fake,
            test_id=self.id(),
        )
        if not FAST_TIER_ONLY:
            return
        with mock.patch.object(mcp_capture, "probe_input_desktop", patched_fake):
            mcp_capture.run_prerun_desktop_gate(
                timeout_s=0,
                probe_desktop=independent_fake,
                probe_brightness=brightness_fake,
            )
        mcp_capture.run_prerun_desktop_gate(
            timeout_s=0,
            probe_desktop=patched_fake,
            probe_brightness=brightness_fake,
        )

    def test_an_unhashable_callable_fake_is_accepted(self) -> None:
        class UnhashableFake:
            __hash__ = None

            def __call__(self) -> str:
                return "unlocked"

        def brightness_fake(**_kwargs: object) -> dict[str, object]:
            return {"ok": True, "mean_brightness": 80.0, "nonblack_ratio": 0.9}

        fake = UnhashableFake()
        reject_real_desktop_gate_in_fast_tier(
            fast_tier=True,
            probe_desktop=fake,
            probe_brightness=brightness_fake,
            test_id=self.id(),
        )
        if not FAST_TIER_ONLY:
            return
        mcp_capture.run_prerun_desktop_gate(
            timeout_s=0,
            probe_desktop=fake,
            probe_brightness=brightness_fake,
        )

    def test_install_while_the_name_is_patched_keeps_the_real_probe(self) -> None:
        # Importing the guard while probe_input_desktop is patched used to
        # stamp the fake and leave the restored function unmarked.
        real_desktop = mcp_capture.probe_input_desktop
        real_desktop.__dict__.pop("_dayz_real_desktop_probe", None)

        def fake_desktop() -> str:
            return "unlocked"

        def fake_brightness(**_kwargs: object) -> dict[str, object]:
            return {"ok": True, "mean_brightness": 80.0, "nonblack_ratio": 0.9}

        with mock.patch.object(mcp_capture, "probe_input_desktop", fake_desktop):
            install_fast_tier_desktop_gate_guard()
        with self.assertRaises(AssertionError) as caught:
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=real_desktop,
                probe_brightness=fake_brightness,
                test_id=self.id(),
            )
        self.assertIn(self.id(), str(caught.exception))
        reject_real_desktop_gate_in_fast_tier(
            fast_tier=True,
            probe_desktop=fake_desktop,
            probe_brightness=fake_brightness,
            test_id=self.id(),
        )

    def test_a_wraps_fake_over_a_real_probe_is_accepted(self) -> None:
        import functools

        def fake_brightness(**_kwargs: object) -> dict[str, object]:
            return {"ok": True, "mean_brightness": 80.0, "nonblack_ratio": 0.9}

        @functools.wraps(mcp_capture.probe_input_desktop)
        def fake_desktop() -> str:
            return "unlocked"

        self.assertIsNot(fake_desktop, mcp_capture.probe_input_desktop)
        reject_real_desktop_gate_in_fast_tier(
            fast_tier=True,
            probe_desktop=fake_desktop,
            probe_brightness=fake_brightness,
            test_id=self.id(),
        )
        if not FAST_TIER_ONLY:
            return
        mcp_capture.run_prerun_desktop_gate(
            timeout_s=0,
            probe_desktop=fake_desktop,
            probe_brightness=fake_brightness,
        )

    def test_a_partial_of_a_real_probe_is_refused(self) -> None:
        import functools

        def fake_brightness(**_kwargs: object) -> dict[str, object]:
            return {"ok": True, "mean_brightness": 80.0, "nonblack_ratio": 0.9}

        bound = functools.partial(mcp_capture.probe_input_desktop)
        with self.assertRaises(AssertionError) as caught:
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=bound,
                probe_brightness=fake_brightness,
                test_id=self.id(),
            )
        self.assertIn(self.id(), str(caught.exception))
        nested = functools.partial(
            functools.partial(mcp_capture.probe_desktop_brightness)
        )
        with self.assertRaises(AssertionError):
            reject_real_desktop_gate_in_fast_tier(
                fast_tier=True,
                probe_desktop=lambda: "unlocked",
                probe_brightness=nested,
                test_id=self.id(),
            )
        if not FAST_TIER_ONLY:
            return
        with self.assertRaises(AssertionError):
            mcp_capture.run_prerun_desktop_gate(
                timeout_s=0,
                probe_desktop=bound,
                probe_brightness=fake_brightness,
            )


if __name__ == "__main__":
    unittest.main()
