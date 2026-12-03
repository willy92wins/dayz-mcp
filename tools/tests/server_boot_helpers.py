"""A whole dayz_test_run call over temporary folders, with real server logs.

Moved from test_nt_compile_error.py so tests stop importing each other. Steam,
the desktop, the admin-tools gate, the clock, the process table and the sealed
launcher are fakes: the launcher parses the sealed request and answers with the
terminal the test gives it.
"""

from __future__ import annotations

import os
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import mcp_capture
from dayz_mcp import dayz_test_request, dayz_test_tool, native_launcher_transaction, steam_preflight
from dayz_mcp.control_client import ControlClientError
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _sealed,
    _terminal,
)

LIVE_PID = 4242
STAMP = "2026-12-02_04-00-00"
LAUNCHED = {"cleanup_degraded": False, "error_code": None, "exit_code": 0, "ok": True, "run_id": RUN_ID}


def boot_pbo_bytes(entries: list[str]) -> bytes:
    buf = bytearray(b"\x00" + struct.pack("<5I", 0x56657273, 0, 0, 0, 0))
    buf.extend(b"prefix\x00scripts\x00\x00")
    for item in entries:
        buf.extend(item.encode("utf-8") + b"\x00" + struct.pack("<5I", 0, 16, 0, 0, 16))
    buf.extend(b"\x00" + struct.pack("<5I", 0, 0, 0, 0, 0))
    return bytes(buf)


class FakeBootClock:
    def __init__(self) -> None:
        self.elapsed = 0.0
        # How much the clock moves for each second slept: a long wait in few polls.
        self.speed = 1.0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds * self.speed
        if self.on_sleep is not None:
            self.on_sleep(len(self.sleeps))


class FrozenWallClock:
    """dayz_test_tool's ``time`` module with time() pinned, so the launch floor is known."""

    def __init__(self, value: float) -> None:
        self._value = value

    def time(self) -> float:
        return self._value

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)


def set_times(path: Path, *, created: float, written: float) -> None:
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


class TempBundle(_Bundle):
    def __init__(
        self, sealed_policies: tuple[object, ...], *, game_directory: str, retail_server_executable: str | None = None
    ) -> None:
        super().__init__(sealed_policies)
        self._game_directory = game_directory
        self._retail_server_executable = retail_server_executable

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
            **(
                {"retail_server_executable": self._retail_server_executable}
                if self._retail_server_executable is not None
                else {}
            ),
        )
        if not runtime_policy_acceptable(built):
            raise ValueError("runtime_policy_invalid")
        return built


class StopRuntime(_Runtime):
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


class BootEnv:
    """A temporary dev root, game folder and mods folder, with the patches the
    server_boot tests of test_dayz_test_tool use (steam, desktop, vpp, clock)."""

    def __init__(self, case: unittest.TestCase, *, mod: str = "DayZ_MCP", retail: bool = False) -> None:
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
            boot_pbo_bytes(
                [r"2_GameLib\g.c", r"3_Game\a.c", r"3_Game\b.c", r"4_World\w1.c",
                 r"4_World\w2.c", r"4_World\w3.c", r"5_Mission\m1.c"]
            )
        )
        (self.mods_dir / "@DayZ_MCP" / "addons").mkdir(parents=True)
        (self.mods_dir / "@DayZ_MCP" / "addons" / "dayz_mcp.pbo").write_bytes(
            boot_pbo_bytes([r"DayZ_MCP\scripts\5_Mission\mm1.c"])
        )
        self.server_profiles = self.dev_root / "_server" / "profiles"
        self.server_profiles.mkdir(parents=True)
        # The retail dedicated server has a game folder of its own, with fewer files here.
        self.retail_exe = self.root / "DayZServer" / "DayZServer_x64.exe"
        self.retail = retail
        if retail:
            (self.retail_exe.parent / "dta").mkdir(parents=True)
            self.retail_exe.write_bytes(b"MZ")
            (self.retail_exe.parent / "dta" / "scripts.pbo").write_bytes(boot_pbo_bytes([r"3_Game\a.c", r"5_Mission\m1.c"]))
        # The processes of the run that are still there.
        self.alive = {LIVE_PID}
        self.policy = dayz_test_request.RequestProjectPolicy(
            mod=mod,
            dev_root=str(self.dev_root),
            default_source=str(self.root / "DayZ_MCP_src"),
            default_base_mods=(),
            mission_roots=(str(self.dev_root / "_server" / "mpmissions"),),
            mod_roots=(str(self.mods_dir),),
            **({"allow_retail_server": True} if retail else {}),
        )
        self.clock = FakeBootClock()
        self.requests: list[dict[str, object]] = []
        # Called with how many times the launcher has been opened: the launch is
        # the first, and the stop of its run the second.
        self.opened = 0
        self.on_open = None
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
            patch.object(dayz_test_tool, "_pid_alive", side_effect=lambda pid: pid in self.alive),
        ]
        for item in patches:
            item.start()
            case.addCleanup(item.stop)

    @property
    def rpt(self) -> Path:
        return self.server_profiles / f"{'DayZServer_x64' if self.retail else 'DayZDiag_x64'}_{STAMP}.RPT"

    @property
    def script_log(self) -> Path:
        return self.server_profiles / f"script_{STAMP}.log"

    def write_logs(self, rpt_text: str, script_text: str | None) -> None:
        self.rpt.write_text(rpt_text, encoding="utf-8")
        if script_text is not None:
            self.script_log.write_text(script_text, encoding="utf-8")

    def run_row(self, *, alive: bool, **more: object) -> dict[str, object]:
        """The row of the run. One that is over has no processes: the daemon empties it."""
        return {
            "run_id": RUN_ID,
            "state": "RUNNING_IDLE" if alive else "EXITED",
            "mod": "@" + self.policy.mod,
            "profiles": str(self.server_profiles),
            "processes": [{"role": "server", "pid": LIVE_PID}] if alive else [],
            **more,
        }

    def _open(self, *_arguments: object, **_options: object) -> _Opened:
        self.opened += 1
        if self.on_open is not None:
            self.on_open(self.opened)
        return _Opened()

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
            dayz_test_tool, "open_approved_launcher", side_effect=self._open
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=TempBundle(
                _sealed(self.policy),
                game_directory=str(self.game_dir),
                retail_server_executable=str(self.retail_exe) if self.retail else None,
            ),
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
