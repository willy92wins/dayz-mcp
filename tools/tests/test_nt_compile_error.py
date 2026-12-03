"""dayz_test_run names a server whose scripts do not compile (ficha f89a).

A DayZDiag server whose scripts do not compile writes ``Can't compile ...`` to its
RPT and its ``script_*.log`` and leaves the modal "Compile error" dialog on the
desktop. This module is the frozen contract of how ``dayz_test_run`` reports it.

Pure parser, in ``server_boot``:

- ``is_compile_error_marker(line) -> bool``: true for a line that contains
  ``Can't compile "X" script module!`` with X exactly one of GameLib, Game,
  World or Mission, or that contains ``Can't compile mission init script``.
  Nothing else is a marker.
- ``has_compile_error(text) -> bool``: some line of ``text`` is a marker.
- ``sanitize_log_line(line) -> str``: every absolute Windows path prefix (a drive
  letter, a colon and a backslash, or two backslashes at the start of the line)
  is replaced by its last segment, also when a folder of the path holds
  spaces; the result is cut to its first 300 characters. The Windows user
  name is replaced by ``***`` in one pass, case-insensitively: masking always
  ends, also for a single-letter name, and the pieces around a hit never
  rebuild the name.
- ``compile_error_lines(text) -> list[str]``: the lines of ``text`` that contain
  ``SCRIPT    (E)`` or are a marker, in file order, each sanitized, at most 8.

``dayz_test_run`` reads the RPT and the script log of THIS launch, the ones the
server_boot probe already selects (an RPT created before the launch is not this
launch):

- A failed call whose code is readiness_timeout, server_start_hung,
  readiness_run_not_running, readiness_server_pid_dead or worker_failed, with a
  marker in either file, answers ``error_code: compile_error`` instead. No other
  code ever changes. The worker already closed that run: nothing is stopped.
- A succeeded call whose server_boot poll meets a marker stops polling at once.
  The answer is failed with ``compile_error``, keeps ``run_id``, and carries
  ``compile_error_stop``. Exactly one of two outcomes:
  (a) it closes that run the way ``dayz_test_stop`` does: one sealed kill
      request for that run_id through the launcher (the launch transaction has
      released its lease by then, and the daemon refuses ``/lifecycle/stop``
      without one); ``server_alive`` is read after the close and
      ``compile_error_stop`` is ``{"stopped": true, "error": null}``, or
      ``{"stopped": false, "error": <code>}`` when that close failed;
  (b) when calling that route from inside dayz_test_run would need more than
      calling it (releasing tool_lock, skipping _require_idle_session, or a
      sealed module), it closes nothing: the run stays alive,
      ``server_alive`` is true, ``compile_error_stop`` is
      ``{"stopped": false, "error": <code>}``, and the remediation says to close
      it with ``dayz_test_stop``.
  Any other close (``/lifecycle/stop``, a kill of another run, a process kill
  outside the lifecycle guard) is wrong.
- Only with ``error_code == "compile_error"``: ``compile_error_lines`` (1 to 8
  sanitized strings, the marker among them when it fits) and a fixed
  ``remediation`` that names ``compile_error_lines``.
- Without a marker every answer is what main returns, field for field.

Plus the data-only NexoTrain adapter ``adapters/nexotrain.json``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import mcp_capture
from dayz_mcp import dayz_test_request, dayz_test_tool, native_launcher_transaction
from dayz_mcp import server_boot, steam_preflight
from dayz_mcp.control_client import ControlClientError
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _sealed,
    _terminal,
)

FAKE_USER = "UsuarioFicticio"
LIVE_PID = 4242
DEAD_PID = 4243
STAMP = "2026-12-02_04-00-00"
FIVE_CODES = (
    "readiness_timeout",
    "server_start_hung",
    "readiness_run_not_running",
    "readiness_server_pid_dead",
    "worker_failed",
)
_ABS_PATH = re.compile(r"(?:[A-Za-z]:\\|\\\\)")

MODULE_LINES = (
    '04:36:51.817 SCRIPT       : Module: GameLib; loaded 1x files; 2x classes; defines: "x"\n'
    '04:36:52.464 SCRIPT       : Module: Game; loaded 2x files; 4x classes; defines: "x"\n'
    '04:36:54.618 SCRIPT       : Module: World; loaded 4x files; 8x classes; defines: "x"\n'
)
MISSION_LINE = (
    '04:37:09.995  SCRIPT       : Module: Mission; loaded 3x files; 6x classes; defines: "x"\n'
)
DETAIL_LINE = (
    "04:36:54.700 SCRIPT    (E): C:\\Users\\" + FAKE_USER
    + "\\OneDrive\\Documentos\\DayZ Projects\\NexoTrain\\scripts\\4_World\\x.c(12): Unknown type 'Y'\n"
)
MARKER_LINE = "04:36:54.701 SCRIPT    (E): Can't compile \"World\" script module!\n"
RPT_HEADER = (
    "=====================================================================\n"
    "== DayZDiag_x64.exe\n"
    "== -server -profiles=C:\\Users\\" + FAKE_USER + "\\Suite\\_server\\profiles\n"
    "=====================================================================\n"
    "Version 1.30.164423\n"
)


# --------------------------------------------------------------------- parser


class CompileErrorMarkerTest(unittest.TestCase):
    def test_both_marker_forms_with_and_without_rpt_time_and_script_padding(self) -> None:
        lines = [
            'Can\'t compile "World" script module!',
            'SCRIPT    (E): Can\'t compile "World" script module!',
            '04:36:54.701 SCRIPT    (E): Can\'t compile "World" script module!',
            '04:36:54.701 Can\'t compile "Mission" script module!',
            'SCRIPT    (E): Can\'t compile "GameLib" script module!',
            'SCRIPT    (E): Can\'t compile "Game" script module!',
            "Can't compile mission init script",
            "SCRIPT    (E): Can't compile mission init script!",
            "04:37:01.002 SCRIPT    (E): Can't compile mission init script!",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertIs(server_boot.is_compile_error_marker(line), True)

    def test_other_lines_are_not_markers(self) -> None:
        lines = [
            "SCRIPT    (E): Leaked 'BunkerBroadcastManager' script instance (1x)!",
            "04:36:54.701 SCRIPT    (E): Can't find variable 'm_Foo'",
            'SCRIPT    (E): Can\'t compile "Foo" script module!',
            'SCRIPT    (E): Can\'t compile "world" script module!',
            'SCRIPT    (E): Can\'t compile "Core" script module!',
            "SCRIPT    (E): Can't compile",
            'SCRIPT       : Module: World; loaded 4x files; 8x classes; defines: "x"',
            "",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.assertIs(server_boot.is_compile_error_marker(line), False)

    def test_has_compile_error_looks_at_every_line(self) -> None:
        self.assertIs(
            server_boot.has_compile_error(MODULE_LINES + DETAIL_LINE + MARKER_LINE),
            True,
        )
        self.assertIs(
            server_boot.has_compile_error(
                MODULE_LINES
                + "SCRIPT    (E): Leaked 'BunkerBroadcastManager' script instance (1x)!\n"
                + "SCRIPT    (E): Can't find variable 'm_Foo'\n"
                + 'SCRIPT    (E): Can\'t compile "Foo" script module!\n'
            ),
            False,
        )
        self.assertIs(server_boot.has_compile_error(""), False)


class SanitizeLogLineTest(unittest.TestCase):
    def test_drive_path_with_spaces_becomes_its_last_segment(self) -> None:
        line = (
            "C:\\Users\\" + FAKE_USER + "\\OneDrive\\Documentos\\DayZ Projects\\NexoTrain"
            "\\scripts\\4_World\\x.c(12): Unknown type 'Y'"
        )
        self.assertEqual(server_boot.sanitize_log_line(line), "x.c(12): Unknown type 'Y'")

    def test_unc_path_at_the_start_becomes_its_last_segment(self) -> None:
        line = "\\\\server\\share\\" + FAKE_USER + "\\NexoTrain\\scripts\\4_World\\x.c(12): Unknown type 'Y'"
        self.assertEqual(server_boot.sanitize_log_line(line), "x.c(12): Unknown type 'Y'")

    def test_a_path_after_a_prefix_keeps_the_prefix(self) -> None:
        self.assertEqual(
            server_boot.sanitize_log_line(DETAIL_LINE.rstrip("\n")),
            "04:36:54.700 SCRIPT    (E): x.c(12): Unknown type 'Y'",
        )

    def test_a_relative_pbo_path_is_kept(self) -> None:
        for line in (
            "NexoTrain/scripts/4_World/x.c(12): Unknown type 'Y'",
            'SCRIPT    (E): @"NexoTrain/scripts/4_World/x.c,12": Unknown type \'Y\'',
            MARKER_LINE.rstrip("\n"),
        ):
            with self.subTest(line=line):
                self.assertEqual(server_boot.sanitize_log_line(line), line)

    def test_cut_to_300_characters(self) -> None:
        line = "SCRIPT    (E): " + "y" * 1000
        result = server_boot.sanitize_log_line(line)
        self.assertEqual(len(result), 300)
        self.assertEqual(result, line[:300])
        short = "SCRIPT    (E): short"
        self.assertEqual(server_boot.sanitize_log_line(short), short)

    def test_the_user_never_survives_a_path(self) -> None:
        lines = (
            "Opening C:\\Users\\" + FAKE_USER + "\\Suite\\x.c failed",
            "C:\\Users\\" + FAKE_USER + "\\a b\\c d\\x.c(1): e",
            "\\\\localhost\\C$\\Users\\" + FAKE_USER + "\\x.c(1): e",
        )
        for line in lines:
            with self.subTest(line=line):
                cleaned = server_boot.sanitize_log_line(line)
                self.assertNotIn(FAKE_USER, cleaned)
                self.assertIsNone(_ABS_PATH.search(cleaned))


class CompileErrorLinesTest(unittest.TestCase):
    def test_error_and_marker_lines_in_file_order_sanitized(self) -> None:
        text = (
            MODULE_LINES
            + "SCRIPT    (E): Leaked 'X' script instance (1x)!\n"
            + DETAIL_LINE
            + "SCRIPT       : not an error\n"
            + MARKER_LINE
        )
        self.assertEqual(
            server_boot.compile_error_lines(text),
            [
                "SCRIPT    (E): Leaked 'X' script instance (1x)!",
                "04:36:54.700 SCRIPT    (E): x.c(12): Unknown type 'Y'",
                "04:36:54.701 SCRIPT    (E): Can't compile \"World\" script module!",
            ],
        )

    def test_a_marker_without_the_script_prefix_is_kept(self) -> None:
        text = "x\n04:36:54.701 Can't compile mission init script\ny\n"
        self.assertEqual(
            server_boot.compile_error_lines(text),
            ["04:36:54.701 Can't compile mission init script"],
        )

    def test_at_most_eight_lines_each_at_most_300(self) -> None:
        text = "".join(
            "SCRIPT    (E): error %d %s\n" % (index, "z" * 400) for index in range(20)
        ) + MARKER_LINE
        lines = server_boot.compile_error_lines(text)
        self.assertEqual(len(lines), 8)
        for index, line in enumerate(lines):
            self.assertTrue(line.startswith("SCRIPT    (E): error %d " % index))
            self.assertEqual(len(line), 300)

    def test_no_line_holds_the_user(self) -> None:
        text = RPT_HEADER + DETAIL_LINE + DETAIL_LINE.replace("x.c", "y.c") + MARKER_LINE
        lines = server_boot.compile_error_lines(text)
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertNotIn(FAKE_USER, line)
            self.assertIsNone(_ABS_PATH.search(line))


# ------------------------------------------------------------ dayz_test_run


def _boot_pbo_bytes(entries: list[str]) -> bytes:
    buf = bytearray(b"\x00" + struct.pack("<5I", 0x56657273, 0, 0, 0, 0))
    buf.extend(b"prefix\x00scripts\x00\x00")
    for item in entries:
        buf.extend(item.encode("utf-8") + b"\x00" + struct.pack("<5I", 0, 16, 0, 0, 16))
    buf.extend(b"\x00" + struct.pack("<5I", 0, 0, 0, 0, 0))
    return bytes(buf)


def _backdate(path: Path, unix_ts: float) -> None:
    """Set the access, write and creation times (the probe compares st_ctime)."""
    os.utime(path, (unix_ts, unix_ts))
    if os.name != "nt":
        return
    import ctypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_file_time = kernel32.SetFileTime
    set_file_time.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    set_file_time.restype = ctypes.c_int
    stamp = ctypes.c_uint64(int(unix_ts * 10_000_000) + 116_444_736_000_000_000)
    with open(path, "r+b") as handle:
        osf = msvcrt.get_osfhandle(handle.fileno())
        if not set_file_time(
            ctypes.c_void_p(osf), ctypes.byref(stamp), ctypes.byref(stamp), ctypes.byref(stamp)
        ):
            raise ctypes.WinError(ctypes.get_last_error())


class _FakeBootClock:
    def __init__(self) -> None:
        self.elapsed = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds
        if self.on_sleep is not None:
            self.on_sleep(len(self.sleeps))


class _TempBundle(_Bundle):
    def __init__(self, sealed_policies: tuple[object, ...], *, game_directory: str) -> None:
        super().__init__(sealed_policies)
        self._game_directory = game_directory

    def validated_worker_runtime(self, mod: str, dev_root: str):
        policy = self.sealed_policies[0].policy
        if policy.mod != mod or policy.dev_root != dev_root:
            raise ValueError("runtime_policy_invalid")
        from dayz_mcp.dayz_test_worker import WorkerRuntimePolicy, runtime_policy_acceptable

        built = WorkerRuntimePolicy(
            dev_root=dev_root,
            mod=mod,
            diag_executable=self._game_directory + r"\DayZDiag_x64.exe",
            game_directory=self._game_directory,
            mission_aliases=(
                ("chernarus", dev_root + r"\_server\mpmissions\dayzOffline.chernarusplus"),
                ("livonia", dev_root + r"\_server\mpmissions\dayzOffline.enoch"),
                ("sakhal", dev_root + r"\_server\mpmissions\dayzOffline.sakhal"),
            ),
            mods_root=policy.mod_roots[0],
            build_temp_root=dev_root + r"\_build",
            build_source_basename=None,
        )
        if not runtime_policy_acceptable(built):
            raise ValueError("runtime_policy_invalid")
        return built


class _StopRuntime(_Runtime):
    """The shared fake runtime plus the daemon's answer to a lease-less stop."""

    def __init__(self, lifecycle: dict[str, object] | None = None) -> None:
        super().__init__(lifecycle)
        self.lifecycle_stop_calls: list[tuple[str, object]] = []

    async def lifecycle_stop(self, run_id: str) -> dict[str, object]:
        token = self.active_lease_token
        self.lifecycle_stop_calls.append((run_id, token))
        if not (isinstance(token, str) and token):
            raise ControlClientError(
                "lease_required", request_stage="post_request", http_bytes_sent=1
            )
        raise ControlClientError(
            "lease_invalid", request_stage="post_request", http_bytes_sent=1
        )


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, (list, tuple)):
        return [s for item in value for s in _strings(item)]
    return []


def _normalize(value: object, root: str) -> object:
    if isinstance(value, str):
        return value.replace(root, "<root>")
    if isinstance(value, dict):
        return {key: _normalize(item, root) for key, item in value.items() if key != "elapsed_s"}
    if isinstance(value, list):
        return [_normalize(item, root) for item in value]
    return value


class _Env:
    """A temporary dev root, game folder and mods folder, with the patches the
    server_boot tests of test_dayz_test_tool use (steam, desktop, vpp, clock)."""

    def __init__(self, case: unittest.TestCase) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        case.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dev_root = self.root / "Suite"
        self.game_dir = self.root / "DayZ"
        self.mods_dir = self.root / "Mods"
        (self.game_dir / "dta").mkdir(parents=True)
        (self.game_dir / "DayZDiag_x64.exe").write_bytes(b"MZ")
        mission = self.dev_root / "_server" / "mpmissions" / "dayzOffline.chernarusplus"
        mission.mkdir(parents=True)
        (mission / "init.c").write_text("// init\n", encoding="utf-8")
        (self.game_dir / "dta" / "scripts.pbo").write_bytes(
            _boot_pbo_bytes(
                [r"2_GameLib\g.c", r"3_Game\a.c", r"3_Game\b.c", r"4_World\w1.c",
                 r"4_World\w2.c", r"4_World\w3.c", r"5_Mission\m1.c"]
            )
        )
        (self.mods_dir / "@DayZ_MCP" / "addons").mkdir(parents=True)
        (self.mods_dir / "@DayZ_MCP" / "addons" / "dayz_mcp.pbo").write_bytes(
            _boot_pbo_bytes([r"DayZ_MCP\scripts\5_Mission\mm1.c"])
        )
        self.server_profiles = self.dev_root / "_server" / "profiles"
        self.server_profiles.mkdir(parents=True)
        self.policy = dayz_test_request.RequestProjectPolicy(
            mod="DayZ_MCP",
            dev_root=str(self.dev_root),
            default_source=str(self.root / "DayZ_MCP_src"),
            default_base_mods=(),
            mission_roots=(str(self.dev_root / "_server" / "mpmissions"),),
            mod_roots=(str(self.mods_dir),),
        )
        self.clock = _FakeBootClock()
        self.requests: list[dict[str, object]] = []
        patches = [
            patch.object(
                dayz_test_tool,
                "evaluate_steam_session",
                return_value=steam_preflight.SteamSessionResult(
                    error_code=None,
                    steam_registered_pid=1,
                    steam_live_pids=(1,),
                    remediation=steam_preflight.REMEDIATION,
                ),
            ),
            patch.object(
                dayz_test_tool,
                "evaluate_prerun_desktop",
                return_value=mcp_capture.PrerunDesktopResult(
                    error_code=None,
                    desktop="unlocked",
                    mean_brightness=80.0,
                    nonblack_ratio=0.9,
                    waited_s=0.01,
                    remediation="",
                ),
            ),
            patch.object(
                dayz_test_tool,
                "preflight_vpp_request",
                return_value=native_launcher_transaction.VppPreflightResult(
                    error_code=None,
                    missing=(),
                    warnings=(),
                    hint=native_launcher_transaction.VPP_PREFLIGHT_HINT,
                ),
            ),
            patch.object(dayz_test_tool, "_server_boot_clock", side_effect=self.clock.now),
            patch.object(dayz_test_tool, "_server_boot_sleep", side_effect=self.clock.sleep),
            patch.object(dayz_test_tool, "_pid_alive", side_effect=lambda pid: pid == LIVE_PID),
        ]
        for item in patches:
            item.start()
            case.addCleanup(item.stop)

    @property
    def rpt(self) -> Path:
        return self.server_profiles / f"DayZDiag_x64_{STAMP}.RPT"

    @property
    def script_log(self) -> Path:
        return self.server_profiles / f"script_{STAMP}.log"

    def write_logs(self, rpt_text: str, script_text: str | None) -> None:
        self.rpt.write_text(rpt_text, encoding="utf-8")
        if script_text is not None:
            self.script_log.write_text(script_text, encoding="utf-8")

    def run_row(self, *, alive: bool) -> dict[str, object]:
        return {
            "run_id": RUN_ID,
            "state": "RUNNING_IDLE" if alive else "EXITED",
            "mod": "@DayZ_MCP",
            "profiles": str(self.server_profiles),
            "processes": [{"role": "server", "pid": LIVE_PID if alive else DEAD_PID}],
        }

    async def run(
        self,
        runtime: _Runtime,
        terminal: dict[str, object],
        *,
        on_executing=None,
        stop_terminal: dict[str, object] | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        launches = 0

        async def launch(raw_request: bytes, **launch_kwargs: object) -> int:
            nonlocal launches
            parsed = dayz_test_request.parse_dayz_test_request(
                raw_request, policies=(self.policy,)
            )
            payload = dict(parsed.payload)
            self.requests.append(payload)
            if payload.get("kill") is True:
                answer = stop_terminal or {
                    "cleanup_degraded": False,
                    "error_code": None,
                    "exit_code": 0,
                    "ok": True,
                    "run_id": payload.get("run_id"),
                }
                if answer.get("ok") is True and isinstance(runtime.lifecycle, dict):
                    runtime.lifecycle = {"runs": [self.run_row(alive=False)]}
                await launch_kwargs["execution_started_cb"]()
                launch_kwargs["output_sink"]("stdout", _terminal(answer))
                return int(answer["exit_code"])
            launches += 1
            await launch_kwargs["execution_started_cb"]()
            if on_executing is not None:
                on_executing()
            launch_kwargs["output_sink"]("stdout", _terminal(terminal))
            return int(terminal["exit_code"])

        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_TempBundle(_sealed(self.policy), game_directory=str(self.game_dir)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=launch,
        ):
            return await dayz_test_tool.execute_dayz_test_run(
                runtime, project=self.policy.mod, **kwargs
            )

    def kills(self) -> list[dict[str, object]]:
        return [item for item in self.requests if item.get("kill") is True]


def _failed(code: str, run_id: str | None = None) -> dict[str, object]:
    return {
        "cleanup_degraded": False,
        "error_code": code,
        "exit_code": 2,
        "ok": False,
        "run_id": run_id,
    }


_OK = {"cleanup_degraded": False, "error_code": None, "exit_code": 0, "ok": True, "run_id": RUN_ID}


def _hung_status() -> dict[str, object]:
    return {
        "runs": [{"run_id": RUN_ID, "state": "EXITED", "processes": []}],
        "server_start_verdict": {
            "run_id": RUN_ID,
            "code": "server_start_hung",
            "rpt_stalled_s": 160.0,
        },
    }


def _status_for(code: str) -> dict[str, object]:
    if code == "server_start_hung":
        return _hung_status()
    return {"runs": [{"run_id": RUN_ID, "state": "EXITED", "processes": []}]}


def _terminal_for(code: str) -> dict[str, object]:
    return _failed("readiness_timeout" if code == "server_start_hung" else code)


async def scenario_failed(case: unittest.TestCase, code: str, rpt: str, script: str | None):
    env = _Env(case)
    runtime = _StopRuntime(_status_for(code))
    result = await env.run(
        runtime,
        _terminal_for(code),
        on_executing=lambda: env.write_logs(rpt, script),
        mode="server",
    )
    return env, runtime, result


async def scenario_ok(
    case: unittest.TestCase,
    script_first: str,
    *,
    append_at_sleep: int | None = None,
    append_text: str = "",
    stop_terminal: dict[str, object] | None = None,
):
    env = _Env(case)
    runtime = _StopRuntime({"runs": [env.run_row(alive=True)]})

    def grow(count: int) -> None:
        if append_at_sleep is not None and count == append_at_sleep:
            with env.script_log.open("a", encoding="utf-8") as handle:
                handle.write(append_text)

    env.clock.on_sleep = grow
    result = await env.run(
        runtime,
        dict(_OK),
        on_executing=lambda: env.write_logs(RPT_HEADER, script_first),
        stop_terminal=stop_terminal,
        mode="server",
    )
    return env, runtime, result


class _ToolCase(unittest.IsolatedAsyncioTestCase):
    def assert_compile_error_lines(self, result: dict[str, object]) -> list[str]:
        lines = result.get("compile_error_lines")
        self.assertIsInstance(lines, list)
        self.assertTrue(1 <= len(lines) <= 8, lines)
        for line in lines:
            self.assertIsInstance(line, str)
            self.assertLessEqual(len(line), 300)
            self.assertNotIn(FAKE_USER, line)
            self.assertIsNone(_ABS_PATH.search(line), line)
        self.assertTrue(any("Can't compile" in line for line in lines), lines)
        remediation = result.get("remediation")
        self.assertIsInstance(remediation, str)
        self.assertIn("compile_error_lines", remediation)
        self.assertNotIn(FAKE_USER, remediation)
        return lines

    def assert_no_compile_error(self, result: dict[str, object]) -> None:
        self.assertNotEqual(result.get("error_code"), "compile_error")
        self.assertNotIn("compile_error_lines", result)
        self.assertNotIn("compile_error_stop", result)

    def assert_closed_or_left(
        self,
        result: dict[str, object],
        env: "_Env",
        runtime: "_StopRuntime",
        *,
        close_fails: bool = False,
    ) -> str:
        """Outcome (a) or (b) of a succeeded call that met a marker; returns which."""
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "compile_error")
        self.assertEqual(result["run_id"], RUN_ID)
        self.assertEqual(runtime.lifecycle_stop_calls, [])
        launches = [item for item in env.requests if item.get("kill") is not True]
        self.assertEqual(len(launches), 1, env.requests)
        stop = result.get("compile_error_stop")
        self.assertIsInstance(stop, dict)
        self.assertEqual(set(stop), {"stopped", "error"})
        kills = env.kills()
        if kills:
            self.assertEqual(len(kills), 1, kills)
            self.assertEqual(kills[0].get("run_id"), RUN_ID)
            if close_fails:
                self.assertIs(stop["stopped"], False)
                self.assertIsInstance(stop["error"], str)
                self.assertRegex(stop["error"], r"^[a-z][a-z0-9_]*$")
                self.assertIs(result["server_alive"], True)
            else:
                self.assertEqual(stop, {"stopped": True, "error": None})
                self.assertIs(result["server_alive"], False)
            return "closed"
        self.assertIs(stop["stopped"], False)
        self.assertIsInstance(stop["error"], str)
        self.assertRegex(stop["error"], r"^[a-z][a-z0-9_]*$")
        self.assertIs(result["server_alive"], True)
        self.assertIn("dayz_test_stop", str(result.get("remediation")))
        return "left"


class FailedCallTest(_ToolCase):
    async def test_each_of_the_five_codes_with_a_script_log_marker_is_compile_error(self) -> None:
        for code in FIVE_CODES:
            with self.subTest(code=code):
                env, runtime, result = await scenario_failed(
                    self, code, RPT_HEADER, MODULE_LINES + DETAIL_LINE + MARKER_LINE
                )
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error_code"], "compile_error")
                lines = self.assert_compile_error_lines(result)
                self.assertIn("04:36:54.700 SCRIPT    (E): x.c(12): Unknown type 'Y'", lines)
                self.assertEqual(env.kills(), [])
                self.assertEqual(runtime.lifecycle_stop_calls, [])

    async def test_each_of_the_five_codes_with_an_rpt_marker_only_is_compile_error(self) -> None:
        for code in FIVE_CODES:
            with self.subTest(code=code):
                env, runtime, result = await scenario_failed(
                    self, code, RPT_HEADER + DETAIL_LINE + MARKER_LINE, MODULE_LINES
                )
                self.assertEqual(result["error_code"], "compile_error")
                self.assert_compile_error_lines(result)
                self.assertEqual(env.kills(), [])
                self.assertEqual(runtime.lifecycle_stop_calls, [])

    async def test_each_of_the_five_codes_without_a_marker_stays(self) -> None:
        for code in FIVE_CODES:
            for label, script in (
                ("no errors", MODULE_LINES),
                (
                    "errors but no marker",
                    MODULE_LINES
                    + "SCRIPT    (E): Leaked 'BunkerBroadcastManager' script instance (1x)!\n"
                    + "SCRIPT    (E): Can't find variable 'm_Foo'\n"
                    + 'SCRIPT    (E): Can\'t compile "Foo" script module!\n',
                ),
                ("no script log", None),
            ):
                with self.subTest(code=code, case=label):
                    _env, _runtime, result = await scenario_failed(self, code, RPT_HEADER, script)
                    self.assertEqual(result["error_code"], code)
                    self.assert_no_compile_error(result)

    async def test_readiness_timeout_without_a_marker_is_main_field_for_field(self) -> None:
        env, _runtime, result = await scenario_failed(
            self, "readiness_timeout", RPT_HEADER, MODULE_LINES
        )
        self.assertEqual(_normalize(result, str(env.root)), GOLDEN_FAILED_NO_MARKER)

    async def test_a_marker_in_an_rpt_from_before_the_launch_does_not_count(self) -> None:
        for code in FIVE_CODES:
            with self.subTest(code=code):
                env = _Env(self)
                env.write_logs(
                    RPT_HEADER + DETAIL_LINE + MARKER_LINE,
                    MODULE_LINES + DETAIL_LINE + MARKER_LINE,
                )
                for path in (env.rpt, env.script_log):
                    _backdate(path, 1_600_000_000.0)
                runtime = _StopRuntime(_status_for(code))
                result = await env.run(runtime, _terminal_for(code), mode="server")
                self.assertEqual(result["error_code"], code)
                self.assert_no_compile_error(result)

    async def test_other_failure_codes_never_become_compile_error(self) -> None:
        for code in ("client_dead_after_ack", "steam_not_running", "run_stop_failed", "mod_dir_invalid"):
            with self.subTest(code=code):
                env = _Env(self)
                env.write_logs(RPT_HEADER + MARKER_LINE, MODULE_LINES + MARKER_LINE)
                runtime = _StopRuntime({"runs": []})
                try:
                    result = await env.run(runtime, _failed(code), mode="server")
                except dayz_test_tool.DayzTestToolError as error:
                    self.assertNotIn("compile_error", str(error.code))
                    continue
                self.assertNotEqual(result.get("error_code"), "compile_error")
                self.assertNotIn("compile_error_lines", result)

    async def test_mod_list_invalid_with_a_marker_stays_mod_list_invalid(self) -> None:
        env = _Env(self)
        env.write_logs(RPT_HEADER + MARKER_LINE, MODULE_LINES + MARKER_LINE)
        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            await env.run(
                _StopRuntime(),
                dict(_OK),
                mode="server",
                extra_mods=["@DayZ_MCP"],
                server_only_mods=["@Audit", "@audit"],
            )
        self.assertIn("bad_dayz_test_request:mod_list_invalid", str(caught.exception.code))
        self.assertNotIn("compile_error", str(caught.exception.code))
        self.assertEqual(env.requests, [])


class SucceededCallTest(_ToolCase):
    async def test_a_marker_mid_poll_stops_the_poll_and_closes_that_run_once(self) -> None:
        env, runtime, result = await scenario_ok(
            self,
            MODULE_LINES,
            append_at_sleep=2,
            append_text=DETAIL_LINE + MARKER_LINE,
        )
        self.assertLessEqual(len(env.clock.sleeps), 3, env.clock.sleeps)
        self.assert_closed_or_left(result, env, runtime)
        lines = self.assert_compile_error_lines(result)
        self.assertEqual(lines[-1], "04:36:54.701 SCRIPT    (E): Can't compile \"World\" script module!")

    async def test_a_marker_already_in_the_first_read_stops_at_once(self) -> None:
        env, runtime, result = await scenario_ok(
            self, MODULE_LINES + DETAIL_LINE + MARKER_LINE
        )
        self.assertEqual(env.clock.sleeps, [])
        self.assert_closed_or_left(result, env, runtime)
        self.assert_compile_error_lines(result)

    async def test_an_rpt_marker_mid_poll_also_closes(self) -> None:
        env = _Env(self)
        runtime = _StopRuntime({"runs": [env.run_row(alive=True)]})

        def grow(count: int) -> None:
            if count == 2:
                with env.rpt.open("a", encoding="utf-8") as handle:
                    handle.write(MARKER_LINE)

        env.clock.on_sleep = grow
        result = await env.run(
            runtime,
            dict(_OK),
            on_executing=lambda: env.write_logs(RPT_HEADER, MODULE_LINES),
            mode="server",
        )
        self.assertLessEqual(len(env.clock.sleeps), 3, env.clock.sleeps)
        self.assert_closed_or_left(result, env, runtime)

    async def test_a_failed_close_is_still_compile_error_and_says_so(self) -> None:
        env, runtime, result = await scenario_ok(
            self,
            MODULE_LINES + MARKER_LINE,
            stop_terminal=_failed("worker_failed", RUN_ID),
        )
        self.assert_closed_or_left(result, env, runtime, close_fails=True)
        self.assert_compile_error_lines(result)

    async def test_both_scenarios_take_the_same_outcome(self) -> None:
        """One implementation, one outcome: (a) everywhere or (b) everywhere."""
        env_a, runtime_a, result_a = await scenario_ok(self, MODULE_LINES + MARKER_LINE)
        env_b, runtime_b, result_b = await scenario_ok(
            self, MODULE_LINES, append_at_sleep=1, append_text=MARKER_LINE
        )
        self.assertEqual(
            self.assert_closed_or_left(result_a, env_a, runtime_a),
            self.assert_closed_or_left(result_b, env_b, runtime_b),
        )

    async def test_the_close_never_uses_a_lease_less_lifecycle_stop(self) -> None:
        _env, runtime, _result = await scenario_ok(self, MODULE_LINES + MARKER_LINE)
        self.assertEqual(
            [call for call in runtime.lifecycle_stop_calls if not call[1]], []
        )

    async def test_without_a_marker_the_answer_is_main_field_for_field(self) -> None:
        env, runtime, result = await scenario_ok(self, MODULE_LINES + MISSION_LINE)
        self.assertEqual(result["status"], "succeeded")
        self.assert_no_compile_error(result)
        self.assertEqual(env.kills(), [])
        self.assertEqual(runtime.lifecycle_stop_calls, [])
        self.assertEqual(_normalize(result, str(env.root)), GOLDEN_OK_NO_MARKER)

    async def test_script_errors_without_a_marker_do_not_close(self) -> None:
        env, runtime, result = await scenario_ok(
            self,
            MODULE_LINES
            + "SCRIPT    (E): Leaked 'BunkerBroadcastManager' script instance (1x)!\n"
            + 'SCRIPT    (E): Can\'t compile "Foo" script module!\n'
            + MISSION_LINE,
        )
        self.assertEqual(result["status"], "succeeded")
        self.assert_no_compile_error(result)
        self.assertEqual(env.kills(), [])


class NoForeignKillTest(unittest.TestCase):
    """No new process kill outside the lifecycle guard in the touched modules."""

    def test_dayz_test_tool_and_server_boot_call_no_kill_primitive(self) -> None:
        """Main has none of these call sites in either module; the change adds none."""
        banned_calls = {"kill", "terminate", "TerminateProcess", "send_signal", "killpg"}
        for module in (dayz_test_tool, server_boot):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            hits: list[tuple[int, str]] = []
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in banned_calls
                ):
                    hits.append((node.lineno, ast.unparse(node.func)))
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if "taskkill" in node.value.casefold():
                        hits.append((node.lineno, "taskkill"))
            with self.subTest(module=module.__name__):
                self.assertEqual(hits, [])


# ------------------------------------------------------------ the adapter

NEXOTRAIN = {
    "classes": [],
    "types": [],
    "family": "ground",
    "fields": {},
    "controls": {},
    "profile_paths": {
        "read": [
            "NexoTrain/*/*.jsonl",
            "NexoTrain/config.json",
            "NexoTrain/*/run.json",
            "NexoTrain/f4/*.json",
            "NexoTrain/state.*.json",
        ],
        "write": ["NexoTrain/config.json", "NexoTrain/*/run.json", "NexoTrain/f4/*.json"],
        "deny": [],
    },
    "log_tags": ["[NT]"],
}
ADAPTER_FILE = _TOOLS_DIR / "dayz_mcp" / "adapters" / "nexotrain.json"


def _ma():
    from dayz_mcp import mod_adapters

    return mod_adapters


class NexoTrainAdapterTest(unittest.TestCase):
    def test_the_file_is_exactly_the_data(self) -> None:
        self.assertEqual(json.loads(ADAPTER_FILE.read_text(encoding="utf-8")), NEXOTRAIN)

    def test_load_adapters_loads_it_next_to_lfheli(self) -> None:
        adapters = _ma().load_adapters()
        self.assertEqual(adapters.get("nexotrain"), NEXOTRAIN)
        self.assertIn("lfheli", adapters)

    def test_profile_paths(self) -> None:
        allowed = _ma().profile_path_allowed
        cases = (
            ("NexoTrain/run1/x.jsonl", "read", True),
            ("NexoTrain/f2/f2-9.jsonl", "read", True),
            ("nexotrain/F2/F2-9.JSONL", "read", True),
            ("NexoTrain/run1/x.jsonl", "write", False),
            ("NexoTrain/x.txt", "read", False),
            ("NexoTrain/x.jsonl", "read", False),
            ("NexoTrain/run1/sub/x.jsonl", "read", False),
            ("NexoTrain/run1/x.txt", "read", False),
        )
        for relative, access, expected in cases:
            with self.subTest(path=relative, access=access):
                self.assertIs(allowed(relative, access), expected)

    def test_the_wheel_stage_ships_it_byte_for_byte(self) -> None:
        import build_wheel

        repo_root = _TOOLS_DIR.parent
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            build_wheel.stage_wheel_tree(_TOOLS_DIR, repo_root / "playbooks", stage, b"{}")
            staged = stage / "dayz_mcp" / "adapters" / "nexotrain.json"
            self.assertTrue(staged.is_file(), "nexotrain.json missing from the wheel stage")
            self.assertEqual(staged.read_bytes(), ADAPTER_FILE.read_bytes())

    def test_no_mod_name_in_the_compile_error_code(self) -> None:
        source = Path(server_boot.__file__).read_text(encoding="utf-8")
        self.assertNotIn("NexoTrain", source)
        self.assertNotIn("LFHeli", source)


# ------------------------------------------------- review round 1 (Sol, P1/P2)

CLIENT_PID = 4244


def _set_times(path: Path, *, created: float, written: float) -> None:
    """Set creation and last-write times apart (Windows only)."""
    import ctypes
    import msvcrt

    os.utime(path, (written, written))
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_file_time = kernel32.SetFileTime
    set_file_time.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    set_file_time.restype = ctypes.c_int

    def ticks(value: float) -> ctypes.c_uint64:
        return ctypes.c_uint64(int(value * 10_000_000) + 116_444_736_000_000_000)

    creation, write = ticks(created), ticks(written)
    with open(path, "r+b") as handle:
        osf = msvcrt.get_osfhandle(handle.fileno())
        if not set_file_time(
            ctypes.c_void_p(osf), ctypes.byref(creation), ctypes.byref(write), ctypes.byref(write)
        ):
            raise ctypes.WinError(ctypes.get_last_error())


@unittest.skipUnless(os.name == "nt", "creation times are set through SetFileTime")
class MarkerOfThisLaunchOnlyTest(_ToolCase):
    """A marker counts only in a file created at or after this launch started.

    The server_boot probe admits an RPT created up to 2 s before the launch and
    picks the newest by write time, and pairs the script log by its stamp and
    write time. A file created before the launch must not turn this launch
    into compile_error, nor close it.
    """

    def _older_rpt_with_marker(self, env: "_Env") -> None:
        import time

        now = time.time()
        old = env.server_profiles / "DayZDiag_x64_2026-12-02_03-59-59.RPT"
        old.write_text(RPT_HEADER + DETAIL_LINE + MARKER_LINE, encoding="utf-8")
        old_script = env.server_profiles / "script_2026-12-02_03-59-59.log"
        old_script.write_text(MODULE_LINES + DETAIL_LINE + MARKER_LINE, encoding="utf-8")
        env.write_logs(RPT_HEADER, MODULE_LINES + MISSION_LINE)
        _set_times(old, created=now - 1.0, written=now + 5.0)
        _set_times(old_script, created=now - 1.0, written=now + 5.0)
        _set_times(env.rpt, created=now, written=now + 1.0)
        _set_times(env.script_log, created=now, written=now + 1.0)

    async def test_an_older_rpt_inside_the_slack_does_not_close_a_good_launch(self) -> None:
        env = _Env(self)
        runtime = _StopRuntime({"runs": [env.run_row(alive=True)]})
        result = await env.run(
            runtime, dict(_OK), on_executing=lambda: self._older_rpt_with_marker(env), mode="server"
        )
        self.assert_no_compile_error(result)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(env.kills(), [])

    async def test_an_older_rpt_inside_the_slack_does_not_rename_a_failure(self) -> None:
        env = _Env(self)
        runtime = _StopRuntime(_status_for("readiness_timeout"))
        result = await env.run(
            runtime,
            _terminal_for("readiness_timeout"),
            on_executing=lambda: self._older_rpt_with_marker(env),
            mode="server",
        )
        self.assertEqual(result["error_code"], "readiness_timeout")
        self.assert_no_compile_error(result)

    async def test_a_script_log_of_the_same_stamp_created_before_the_launch(self) -> None:
        import time

        env = _Env(self)

        def write() -> None:
            now = time.time()
            env.write_logs(RPT_HEADER, MODULE_LINES + DETAIL_LINE + MARKER_LINE)
            _set_times(env.script_log, created=now - 1.0, written=now + 1.0)
            _set_times(env.rpt, created=now, written=now + 0.5)

        runtime = _StopRuntime({"runs": [env.run_row(alive=True)]})
        result = await env.run(runtime, dict(_OK), on_executing=write, mode="server")
        self.assert_no_compile_error(result)
        self.assertEqual(env.kills(), [])

    async def test_a_marker_created_after_the_launch_still_counts(self) -> None:
        """Positive control for the three cases above."""
        import time

        env = _Env(self)

        def write() -> None:
            now = time.time()
            env.write_logs(RPT_HEADER, MODULE_LINES + DETAIL_LINE + MARKER_LINE)
            _set_times(env.script_log, created=now, written=now + 1.0)
            _set_times(env.rpt, created=now, written=now + 0.5)

        runtime = _StopRuntime({"runs": [env.run_row(alive=True)]})
        result = await env.run(runtime, dict(_OK), on_executing=write, mode="server")
        self.assert_closed_or_left(result, env, runtime)


class SanitizeReviewTest(unittest.TestCase):
    def test_forward_slash_drive_paths(self) -> None:
        line = "SCRIPT    (E): C:/Users/ReviewUser/My Project/init.c(3): Unknown type 'Y'"
        self.assertEqual(
            server_boot.sanitize_log_line(line), "SCRIPT    (E): init.c(3): Unknown type 'Y'"
        )

    def test_unc_path_inside_the_line(self) -> None:
        line = "SCRIPT    (E): \\\\filesrv\\share\\Users\\ReviewUser\\My Project\\init.c(3): Unknown type 'Y'"
        self.assertEqual(
            server_boot.sanitize_log_line(line), "SCRIPT    (E): init.c(3): Unknown type 'Y'"
        )

    def test_the_windows_user_name_never_survives(self) -> None:
        lines = (
            "SCRIPT    (E): cannot open C:\\Users\\ReviewUser",
            "SCRIPT    (E): cannot open C:/Users/ReviewUser",
            "SCRIPT    (E): owner reviewuser of the file",
            "SCRIPT    (E): \\\\filesrv\\home\\ReviewUser",
        )
        with patch.dict(os.environ, {"USERNAME": "ReviewUser", "USERPROFILE": "C:\\Users\\ReviewUser"}):
            for line in lines:
                with self.subTest(line=line):
                    cleaned = server_boot.sanitize_log_line(line)
                    self.assertNotIn("reviewuser", cleaned.casefold())
                    self.assertIsNone(_ABS_PATH.search(cleaned), cleaned)
                    self.assertIsNone(re.search(r"[A-Za-z]:/", cleaned), cleaned)

    def test_compile_error_lines_apply_the_same_rules(self) -> None:
        text = (
            "SCRIPT    (E): C:/Users/ReviewUser/My Project/init.c(3): Unknown type 'Y'\n"
            "SCRIPT    (E): \\\\filesrv\\share\\ReviewUser\\x.c(1): e\n"
            + MARKER_LINE
        )
        with patch.dict(os.environ, {"USERNAME": "ReviewUser", "USERPROFILE": "C:\\Users\\ReviewUser"}):
            lines = server_boot.compile_error_lines(text)
        self.assertEqual(
            lines,
            [
                "SCRIPT    (E): init.c(3): Unknown type 'Y'",
                "SCRIPT    (E): x.c(1): e",
                "04:36:54.701 SCRIPT    (E): Can't compile \"World\" script module!",
            ],
        )


class ModeAllCloseTest(_ToolCase):
    async def test_after_a_close_the_client_is_not_reported_alive(self) -> None:
        env = _Env(self)
        row = env.run_row(alive=True)
        row["processes"] = [
            {"role": "server", "pid": LIVE_PID},
            {"role": "client", "pid": CLIENT_PID},
        ]
        runtime = _StopRuntime({"runs": [row]})
        with patch.object(
            dayz_test_tool, "_pid_alive", side_effect=lambda pid: pid in {LIVE_PID, CLIENT_PID}
        ):
            result = await env.run(
                runtime,
                dict(_OK),
                on_executing=lambda: env.write_logs(RPT_HEADER, MODULE_LINES + MARKER_LINE),
                mode="all",
            )
        outcome = self.assert_closed_or_left(result, env, runtime)
        if outcome == "closed":
            self.assertIsNot(result["client_alive"], True)
            self.assertIsNot(result["process_alive"], True)


# ------------------------------------------------- review round 2 (Sol, P1/P2)

import time as _real_time


class _FrozenWallClock:
    """dayz_test_tool's ``time`` module with time() pinned, so the launch floor is known."""

    def __init__(self, value: float) -> None:
        self._value = value

    def time(self) -> float:
        return self._value

    def __getattr__(self, name: str) -> object:
        return getattr(_real_time, name)


@unittest.skipUnless(os.name == "nt", "creation times are set through SetFileTime")
class FloorToleranceTest(_ToolCase):
    """The allowance under the launch floor covers the coarse file clock (~16 ms), no more."""

    async def _run_with_files(self, created_offset: float, *, failed: bool) -> tuple["_Env", "_StopRuntime", dict]:
        env = _Env(self)
        floor = _real_time.time()

        def write() -> None:
            env.write_logs(RPT_HEADER, MODULE_LINES + DETAIL_LINE + MARKER_LINE)
            for path in (env.rpt, env.script_log):
                _set_times(path, created=floor + created_offset, written=floor + 1.0)

        runtime = _StopRuntime(
            _status_for("readiness_timeout") if failed else {"runs": [env.run_row(alive=True)]}
        )
        terminal = _terminal_for("readiness_timeout") if failed else dict(_OK)
        with patch.object(dayz_test_tool, "time", _FrozenWallClock(floor)):
            result = await env.run(runtime, terminal, on_executing=write, mode="server")
        return env, runtime, result

    async def test_a_file_created_50_ms_before_the_floor_does_not_count(self) -> None:
        for failed in (False, True):
            with self.subTest(failed=failed):
                env, _runtime, result = await self._run_with_files(-0.05, failed=failed)
                self.assert_no_compile_error(result)
                self.assertEqual(env.kills(), [])

    async def test_a_file_created_5_ms_before_the_floor_still_counts(self) -> None:
        env, runtime, result = await self._run_with_files(-0.005, failed=False)
        self.assert_closed_or_left(result, env, runtime)
        _env, _runtime, failed = await self._run_with_files(-0.005, failed=True)
        self.assertEqual(failed["error_code"], "compile_error")


class SanitizeReviewR2Test(unittest.TestCase):
    def test_unc_with_forward_slashes(self) -> None:
        self.assertEqual(server_boot.sanitize_log_line("//filesrv/share/Dept/init.c(3): e"), "init.c(3): e")
        self.assertEqual(
            server_boot.sanitize_log_line("SCRIPT    (E): //filesrv/share/x.c(1): e"),
            "SCRIPT    (E): x.c(1): e",
        )

    def test_masking_never_rejoins_the_user_name(self) -> None:
        with patch.dict(os.environ, {"USERNAME": "ReviewUser", "USERPROFILE": "C:\\Users\\ReviewUser"}):
            for line in ("SCRIPT    (E): ReviewREVIEWUSERUser", "SCRIPT    (E): xReviewUserReviewUserx"):
                with self.subTest(line=line):
                    self.assertNotIn("reviewuser", server_boot.sanitize_log_line(line).casefold())

    def test_the_profile_alias_with_a_trailing_slash_is_masked(self) -> None:
        for profile in ("C:\\Users\\OtherAlias\\", "C:/Users/OtherAlias/", "C:\\Users\\OtherAlias"):
            with self.subTest(profile=profile):
                with patch.dict(os.environ, {"USERNAME": "ReviewUser", "USERPROFILE": profile}):
                    cleaned = server_boot.sanitize_log_line("SCRIPT    (E): owner otheralias here")
                self.assertNotIn("otheralias", cleaned.casefold())

    def test_a_path_ends_before_the_message_that_follows_it(self) -> None:
        with patch.dict(os.environ, {"USERNAME": "SomeoneElse", "USERPROFILE": "C:\\Users\\SomeoneElse"}):
            cases = (
                ("C:\\Project\\init.c(3): Unknown operator '/'", "init.c(3): Unknown operator '/'"),
                (
                    "SCRIPT    (E): C:/Users/ReviewUser/My Project/init.c(3): Unknown operator '/'",
                    "SCRIPT    (E): init.c(3): Unknown operator '/'",
                ),
                (
                    "SCRIPT    (E): \\\\filesrv\\share\\My Project\\x.c(1): can't use a\\b here",
                    "SCRIPT    (E): x.c(1): can't use a\\b here",
                ),
            )
            for line, expected in cases:
                with self.subTest(line=line):
                    self.assertEqual(server_boot.sanitize_log_line(line), expected)


class MaskTerminatesTest(unittest.TestCase):
    """A user name that is a piece of the placeholder, or a single letter, still ends."""

    LINE = "SCRIPT    (E): UserActionsComponent.c(12): Undefined variable 'user'"
    CHILD = (
        "import json, os, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "os.environ['USERNAME'] = sys.argv[2]\n"
        "os.environ['USERPROFILE'] = 'C:\\\\Users\\\\' + sys.argv[2]\n"
        "from dayz_mcp import server_boot\n"
        "print(json.dumps(server_boot.sanitize_log_line(sys.argv[3])))\n"
    )
    LIMIT_S = 20

    def _sanitize_in_child(self, name: str, line: str | None = None) -> str:
        # A child process, so a masking loop that never ends fails this test
        # instead of hanging the suite.
        try:
            done = subprocess.run(
                [sys.executable, "-B", "-c", self.CHILD, str(_TOOLS_DIR), name, line or self.LINE],
                capture_output=True,
                text=True,
                timeout=self.LIMIT_S,
            )
        except subprocess.TimeoutExpired:
            self.fail(f"sanitize_log_line did not end within {self.LIMIT_S} s with USERNAME={name!r}")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_a_name_inside_the_placeholder_or_a_single_letter_ends_and_is_gone(self) -> None:
        for name in ("User", "user", "s", "u", "e", "r", "se"):
            with self.subTest(name=name):
                cleaned = self._sanitize_in_child(name)
                self.assertNotIn(name.casefold(), cleaned.casefold())

    def test_only_the_name_is_masked(self) -> None:
        cleaned = self._sanitize_in_child("User")
        self.assertIn("ActionsComponent.c(12): Undefined variable '", cleaned)

    def test_a_name_outside_the_placeholder_is_a_control(self) -> None:
        cleaned = self._sanitize_in_child("ReviewUser")
        self.assertIn("UserActionsComponent.c(12): Undefined variable 'user'", cleaned)

    def test_masking_never_rebuilds_the_name(self) -> None:
        # Deleting "User" from "UsUserer" leaves "User"; the *** placeholder
        # keeps the pieces apart.
        cleaned = self._sanitize_in_child("User", "SCRIPT    (E): UsUserer")
        self.assertNotIn("user", cleaned.casefold())
        self.assertEqual(cleaned, "SCRIPT    (E): Us***er")


# Answers of main 0c6edb06 for the two no-marker scenarios above, normalized
# (temporary root replaced by <root>, elapsed_s dropped).
GOLDEN_FAILED_NO_MARKER: dict[str, object] = {'artifacts_paths': ['<root>\\Suite\\_server\\profiles'],
 'bridge_ready': None,
 'build_completed': False,
 'cleanup_degraded': False,
 'client_alive': None,
 'client_death_diagnosis': None,
 'client_exit': None,
 'client_last_poll_age_s': None,
 'client_record_age_s': None,
 'client_relaunched': None,
 'client_replace_reason': None,
 'client_terminated': None,
 'display_timeout_s': None,
 'error_code': 'readiness_timeout',
 'focus': {'mode': 'keep', 'set': False},
 'mode': 'server',
 'phase': 'executing',
 'process_alive': None,
 'project': 'DayZ_MCP',
 'reason': None,
 'remediation': None,
 'run_id': None,
 'server_alive': None,
 'server_boot': {'complete': False,
                 'missing_files': {'Game': 0, 'GameLib': 0, 'World': 0},
                 'mod_files': {'Game': 0, 'GameLib': 0, 'Mission': 1, 'World': 0},
                 'modules': {'Game': 2, 'GameLib': 1, 'World': 4},
                 'script_errors': 0,
                 'termination_countdown': False,
                 'vanilla_files': {'Game': 2, 'GameLib': 1, 'Mission': 1, 'World': 3}},
 'session_idle_s': None,
 'status': 'failed',
 'steam_live_pids': None,
 'steam_pid_repair': None,
 'steam_registered_pid': None,
 'steam_restarted': None,
 'steam_startup': None,
 'storage_backup': None,
 'storage_recovery_reason': None,
 'storage_reset_notice': None,
 'storage_rotated': None,
 'vpp_missing': [],
 'vpp_warnings': []}
GOLDEN_OK_NO_MARKER: dict[str, object] = {'artifacts_paths': ['<root>\\Suite\\_server\\profiles'],
 'bridge_ready': None,
 'build_completed': False,
 'cleanup_degraded': False,
 'client_alive': None,
 'client_death_diagnosis': None,
 'client_exit': None,
 'client_last_poll_age_s': None,
 'client_record_age_s': None,
 'client_relaunched': None,
 'client_replace_reason': None,
 'client_terminated': None,
 'display_timeout_s': None,
 'error_code': None,
 'focus': {'mode': 'keep', 'set': False},
 'mode': 'server',
 'phase': 'completed',
 'process_alive': None,
 'project': 'DayZ_MCP',
 'reason': None,
 'remediation': None,
 'run_id': '12345678-1234-4234-8234-1234567890ab',
 'server_alive': True,
 'server_boot': {'complete': True,
                 'missing_files': {'Game': 0, 'GameLib': 0, 'Mission': 0, 'World': 0},
                 'mod_files': {'Game': 0, 'GameLib': 0, 'Mission': 1, 'World': 0},
                 'modules': {'Game': 2, 'GameLib': 1, 'Mission': 3, 'World': 4},
                 'script_errors': 0,
                 'termination_countdown': False,
                 'vanilla_files': {'Game': 2, 'GameLib': 1, 'Mission': 1, 'World': 3}},
 'session_idle_s': None,
 'status': 'succeeded',
 'steam_live_pids': None,
 'steam_pid_repair': None,
 'steam_registered_pid': None,
 'steam_restarted': None,
 'steam_startup': None,
 'storage_backup': None,
 'storage_recovery_reason': None,
 'storage_reset_notice': None,
 'storage_rotated': None,
 'vpp_missing': [],
 'vpp_warnings': []}


if __name__ == "__main__":
    unittest.main()
