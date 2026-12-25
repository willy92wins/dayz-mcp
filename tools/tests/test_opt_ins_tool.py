"""dayz_test_run with storage_policy, no_bridge and server_executable.

fb-20261202-151343-0816, 64b9 and fb-20261202-151504-2acc. Without them the tool
composes, launches and answers what it did. With one that the project, the mode or
the daemon does not admit, the call ends before the queue, a takeover or a launch.

A server without the bridge, or the retail server, has no bridge that tells when it
is up: the call answers only when its scripts are loaded and its process is still
there, and otherwise it closes the run that it started.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import time
import unittest
from collections.abc import Callable
from itertools import product
from unittest.mock import AsyncMock, Mock, patch

from dayz_mcp import dayz_test_request, dayz_test_tool, native_launcher_transaction, server
from tests.client_helpers import _fixture_client_runtime
from tests.dayz_test_tool_helpers import RUN_ID, _Bundle, _Opened, _policy, _sealed
from tests.server_boot_helpers import LAUNCHED, LIVE_PID, BootEnv, FrozenWallClock, StopRuntime, set_times
from tests._tiers import slow_test

OPT_INS: dict[str, object] = {"storage_policy": "keep", "no_bridge": True, "server_executable": "retail"}
AT_REST: dict[str, object] = {"storage_policy": "rotate", "no_bridge": False, "server_executable": "diag"}
CAPABILITY = {"storage_policy": "storage_policy_keep", "no_bridge": "no_bridge", "server_executable": "retail_server"}
KEPT = "storage_kept_by_policy"
RESET = "mission_world_and_character_reset"

RPT = "== DayZServer_x64.exe\nVersion 1.30.164423\n"
MODULES = (
    '04:36:51.817 SCRIPT       : Module: GameLib; loaded 1x files; 2x classes; defines: "x"\n'
    '04:36:52.464 SCRIPT       : Module: Game; loaded 2x files; 4x classes; defines: "x"\n'
    '04:36:54.618 SCRIPT       : Module: World; loaded 4x files; 8x classes; defines: "x"\n'
)
MISSION = '04:37:09.995  SCRIPT       : Module: Mission; loaded 3x files; 6x classes; defines: "x"\n'
MARKER = "04:36:54.701 SCRIPT    (E): Can't compile \"World\" script module!\n"
COUNTDOWN = "04:37:12.000 [Server] :: termination in: 30\n"


def _retail_policy() -> dayz_test_request.RequestProjectPolicy:
    return dataclasses.replace(_policy(), allow_retail_server=True)


# ------------------------------------------------------------------ the request


class ComposeTest(unittest.TestCase):
    def compose(self, policy: dayz_test_request.RequestProjectPolicy | None = None, **arguments: object) -> dict[str, object]:
        raw, _selected = dayz_test_tool.build_run_request(
            _sealed(policy or _policy()), **{"project": "ExampleMod", "mode": "server", **arguments}
        )
        return json.loads(raw)

    def test_at_rest_the_request_is_the_one_it_was(self) -> None:
        for arguments in (
            {},
            {"mode": "all", "build": True},
            {"project_mod_override": True, "extra_mods": ["@ExampleMod_next"]},
            {"server_only_mods": ["@DayZ_MCP"]},
            {"mod_dir": r"D:\candidates\@ExampleMod_next"},
        ):
            with self.subTest(arguments=arguments):
                before = self.compose(**arguments)
                self.assertEqual(self.compose(**arguments, **AT_REST), before)
                self.assertIn(before["version"], (1, 2, 3))
                self.assertTrue(set(OPT_INS).isdisjoint(before))

    def test_each_one_travels_in_a_version_4_request(self) -> None:
        for name, value in OPT_INS.items():
            with self.subTest(name):
                payload = self.compose(_retail_policy(), **{name: value})
                self.assertEqual((payload["version"], payload[name]), (4, value))
                self.assertTrue(set(OPT_INS) - {name} == set(OPT_INS) - set(payload))

    def test_the_other_fields_travel_with_them(self) -> None:
        for fields in (
            {"project_mod_override": True, "extra_mods": ["@ExampleMod_next"]},
            {"server_only_mods": ["@Server"]},
            {"mod_dir": r"D:\candidates\@ExampleMod_next"},
        ):
            with self.subTest(fields=fields):
                payload = self.compose(_retail_policy(), **fields, **OPT_INS)
                self.assertEqual({key: payload[key] for key in fields}, fields)
                self.assertEqual({key: payload[key] for key in OPT_INS}, OPT_INS)

    def test_without_the_bridge_no_bridge_mod_is_added_nor_asked_for(self) -> None:
        self.assertEqual(self.compose()["extra_mods"], ["@DayZ_MCP"])
        for extra in (None, [], ["@Another"]):
            with self.subTest(extra=extra):
                self.assertEqual(self.compose(no_bridge=True, extra_mods=extra)["extra_mods"], extra or [])
        for name in ("storage_policy", "server_executable"):
            self.assertEqual(self.compose(_retail_policy(), **{name: OPT_INS[name]})["extra_mods"], ["@DayZ_MCP"])

    def test_the_refusals_of_the_sealed_parser_keep_their_names(self) -> None:
        bridge = dataclasses.replace(_policy(), mod="DayZ_MCP")
        for reason, policy, arguments in (
            ("storage_policy_invalid", None, {"storage_policy": "none"}),
            ("storage_policy_requires_new_run", None, {"storage_policy": "keep", "mode": "client", "run_id": RUN_ID}),
            ("no_bridge_requires_server", None, {"no_bridge": True, "mode": "all"}),
            ("no_bridge_conflicts_with_bridge_mod", None, {"no_bridge": True, "extra_mods": ["@DayZ_MCP"]}),
            ("no_bridge_conflicts_with_bridge_mod", None, {"no_bridge": True, "server_only_mods": ["@dayz_mcp"]}),
            ("no_bridge_conflicts_with_bridge_mod", bridge, {"no_bridge": True, "project": "DayZ_MCP"}),
            ("server_executable_invalid", None, {"server_executable": "be"}),
            ("retail_server_requires_server_mode", _retail_policy, {"server_executable": "retail", "mode": "all"}),
            ("retail_server_not_allowed", None, {"server_executable": "retail"}),
            (
                "navmesh_data_server_requires_diag",
                _retail_policy,
                {"server_executable": "retail", "navmesh_data_server": True},
            ),
        ):
            with self.subTest(reason, arguments=arguments):
                with self.assertRaises(dayz_test_tool.DayzTestToolError) as refused:
                    self.compose(policy() if callable(policy) else policy, **arguments)
                self.assertEqual(refused.exception.code, "bad_dayz_test_request:" + reason)


# ------------------------------------------------------------- the whole launch


@contextlib.contextmanager
def _instant_stop_settle_wait():
    """The stop's settle wait on a clock that does not spend real seconds.

    A test that ends a server by a refusing stop is about that answer, not
    about the wait (test_dayz_test_tool.StopSettleWaitTest drives the wait).
    """
    now_s = [0.0]

    def now() -> float:
        return now_s[0]

    async def sleep(seconds: float) -> None:
        now_s[0] += seconds

    with patch.object(dayz_test_tool, "_stop_settle_clock", now), patch.object(
        dayz_test_tool, "_stop_settle_sleep", sleep
    ):
        yield


class _Launch(unittest.IsolatedAsyncioTestCase):
    async def launch(
        self,
        env: BootEnv,
        script: str | None = MODULES + MISSION,
        *,
        rpt: str = RPT,
        row: dict[str, object] | None = None,
        status: dict[str, object] | None = None,
        stop_terminal: dict[str, object] | None = None,
        when_launched: Callable[[], None] | None = None,
        **arguments: object,
    ) -> dict[str, object]:
        env.clock.speed = 20.0
        self.runtime = StopRuntime(status or {"runs": [env.run_row(alive=True, **(row or {}))]})

        def launched() -> None:
            if script is not None:
                env.write_logs(rpt, script)
            if when_launched is not None:
                when_launched()

        return await env.run(
            self.runtime,
            dict(LAUNCHED),
            on_executing=launched,
            stop_terminal=stop_terminal,
            **{"mode": "server", "server_wait_s": 60, **arguments},
        )


class KeepAnswerTest(_Launch):
    ROW = {"storage_rotated": False, "storage_backup": None, "storage_reset_notice": None}

    def storage(self, result: dict[str, object]) -> tuple[object, ...]:
        return tuple(
            result.get(key) for key in ("storage_policy", "storage_rotated", "storage_backup", "storage_reset_notice")
        )

    async def test_a_kept_storage_is_said_with_its_notice(self) -> None:
        result = await self.launch(
            BootEnv(self, mod="ExampleMod"), row={**self.ROW, "storage_keep_notice": KEPT}, storage_policy="keep"
        )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.storage(result), ("keep", False, None, KEPT))

    async def test_the_run_that_is_over_is_read_from_its_observation(self) -> None:
        env = BootEnv(self, mod="ExampleMod")
        status = {"runs": [], "storage_observations": [{"run_id": RUN_ID, **self.ROW, "storage_keep_notice": KEPT}]}
        result = await self.launch(env, status=status, storage_policy="keep")
        self.assertEqual(self.storage(result), ("keep", False, None, KEPT))

    async def test_where_nothing_was_kept_there_is_no_notice(self) -> None:
        for row in (self.ROW, {**self.ROW, "storage_keep_notice": "another_text"}, {**self.ROW, "storage_keep_notice": 1}):
            with self.subTest(row=row):
                result = await self.launch(BootEnv(self, mod="ExampleMod"), row=row, storage_policy="keep")
                self.assertEqual(self.storage(result), ("keep", False, None, None))

    async def test_a_storage_that_a_recovery_moved_is_said_as_moved(self) -> None:
        row = {"storage_rotated": True, "storage_backup": "storage_1.modset-1", "storage_reset_notice": RESET}
        result = await self.launch(BootEnv(self, mod="ExampleMod"), row=row, storage_policy="keep")
        self.assertEqual(self.storage(result), ("keep", True, "storage_1.modset-1", RESET))

    async def test_without_it_the_answer_has_no_such_key(self) -> None:
        result = await self.launch(BootEnv(self, mod="ExampleMod"), row=self.ROW)
        self.assertEqual(result["status"], "succeeded")
        for key in (*OPT_INS, "server_boot_stop"):
            self.assertNotIn(key, result)
        self.assertEqual(result["extra_mods_defaulted"], ["@DayZ_MCP"])


class BootGateTest(_Launch):
    """A server with no bridge to ask, or of another engine, is up when its log says so."""

    KINDS = {"without the bridge": {"no_bridge": True}, "retail": {"server_executable": "retail"}}

    def env(self) -> BootEnv:
        return BootEnv(self, mod="ExampleMod", retail=True)

    def assert_closed(self, env: BootEnv, result: dict[str, object], code: str, *, kills: int = 1) -> None:
        self.assertEqual((result["status"], result["error_code"], result["run_id"]), ("failed", code, RUN_ID))
        # One sealed stop of that run, as dayz_test_stop makes it, or none if it was already over.
        self.assertEqual([kill["run_id"] for kill in env.kills()], [RUN_ID] * kills)
        self.assertEqual(self.runtime.lifecycle_stop_calls, [])
        self.assertEqual(result["server_boot_stop"], {"stopped": True, "error": None})
        self.assertIs(result["server_alive"], False)
        self.assertTrue(isinstance(result["remediation"], str) and result["remediation"])
        # Nothing is left to close by hand.
        self.assertNotIn("dayz_test_stop", result["remediation"])
        self.assertNotIn("compile_error_stop", result)

    async def test_its_scripts_loaded_and_its_process_there(self) -> None:
        for label, asked in self.KINDS.items():
            with self.subTest(label):
                env = self.env()
                result = await self.launch(env, **asked)
                self.assertEqual((result["status"], result["error_code"]), ("succeeded", None))
                self.assertIs(result["server_boot"]["complete"], True)
                self.assertIs(result["server_alive"], True)
                self.assertEqual(env.kills(), [])
                self.assertNotIn("server_boot_stop", result)

    async def test_what_was_asked_is_in_the_answer(self) -> None:
        result = await self.launch(self.env(), no_bridge=True)
        self.assertIs(result["no_bridge"], True)
        self.assertEqual((result["bridge_ready"], result["extra_mods_defaulted"]), (None, []))
        self.assertNotIn("server_executable", result)
        result = await self.launch(self.env(), server_executable="retail")
        self.assertEqual(result["server_executable"], "retail")
        self.assertNotIn("no_bridge", result)
        self.assertEqual(result["extra_mods_defaulted"], ["@DayZ_MCP"])

    async def test_the_files_of_the_game_are_the_ones_of_the_server_that_starts(self) -> None:
        # The two installs of BootEnv do not have the same scripts.
        diag = await self.launch(self.env(), no_bridge=True)
        retail = await self.launch(self.env(), no_bridge=True, server_executable="retail")
        counted = [answer["server_boot"]["vanilla_files"] for answer in (diag, retail)]
        self.assertEqual([(files["Game"], files["World"]) for files in counted], [(2, 3), (1, 0)])

    async def test_a_process_that_is_gone_is_no_server_whatever_its_log_says(self) -> None:
        for label, asked in self.KINDS.items():
            for script in (MODULES + MISSION, MODULES):
                with self.subTest(label, mission=script.endswith(MISSION)):
                    env = self.env()
                    env.alive.clear()
                    result = await self.launch(env, script, **asked)
                    self.assert_closed(env, result, "server_exited_during_boot")
                    # How far it got is in the answer, though it was gone at the first look.
                    self.assertIs(result["server_boot"]["complete"], script.endswith(MISSION))

    @slow_test
    async def test_a_run_that_the_daemon_has_retired_is_a_server_that_is_gone(self) -> None:
        # Its reaper empties the row of a run whose processes are gone, and later drops it.
        for label, asked in self.KINDS.items():
            for listed, wait in product((True, False), (False, True)):
                with self.subTest(label, listed=listed, wait=wait):
                    env = self.env()
                    over: dict[str, object] = {"runs": [env.run_row(alive=False)] if listed else []}

                    def retire(count: int) -> None:
                        if count == 2:
                            self.runtime.lifecycle = over

                    if wait:
                        env.clock.on_sleep = retire
                    result = await self.launch(
                        env, MODULES, server_wait_s=600, status=None if wait else over, **asked
                    )
                    self.assert_closed(env, result, "server_exited_during_boot", kills=0)
                    # The launcher was opened for the launch only.
                    self.assertEqual(env.opened, 1)
                    self.assertLess(env.clock.elapsed, 30.0)
                    self.assertIs(result["server_boot"]["complete"], False)

    async def test_a_run_retired_while_it_is_being_closed_is_closed(self) -> None:
        # The reaper passes after the last look, and the stop finds a run that is over.
        for listed in (True, False):
            with self.subTest(listed=listed):
                env = self.env()
                env.alive.clear()

                def retire(opened: int) -> None:
                    if opened == 2:
                        self.runtime.lifecycle = {"runs": [env.run_row(alive=False)] if listed else []}

                env.on_open = retire
                result = await self.launch(env, MODULES, no_bridge=True)
                self.assert_closed(env, result, "server_exited_during_boot", kills=0)

    async def test_a_server_that_nobody_can_see_is_not_up(self) -> None:
        # Its scripts loaded, and then the daemon does not say what is there.
        for label, asked in self.KINDS.items():
            for silent in ({"side_effect": RuntimeError("down")}, {"return_value": {"error": "unavailable"}}):
                with self.subTest(label, silent=list(silent)):
                    env = self.env()

                    def fall_silent() -> None:
                        self.runtime.lifecycle_status = AsyncMock(**silent)

                    result = await self.launch(env, when_launched=fall_silent, **asked)
                    self.assertEqual(
                        (result["status"], result["error_code"], result["run_id"]),
                        ("failed", "server_boot_timeout", RUN_ID),
                    )
                    self.assertIs(result["server_boot_stop"]["stopped"], False)
                    self.assertRegex(result["server_boot_stop"]["error"], r"^[a-z][a-z0-9_]*$")
                    self.assertIsNone(result["server_alive"])
                    self.assertIn("dayz_test_stop", result["remediation"])

    @slow_test
    @unittest.skipUnless(os.name == "nt", "creation times are set through SetFileTime")
    async def test_only_the_logs_that_this_launch_wrote_count(self) -> None:
        # A server that was evicted, or that did not last, created its logs a
        # second before this launch and wrote them until just before it.
        earlier = (
            ("it announced its end", MODULES, RPT + COUNTDOWN),
            ("half its scripts", MODULES, RPT),
            ("all its scripts", MODULES + MISSION, RPT),
        )
        for (label, asked), (left, script, rpt), comes_up in product(self.KINDS.items(), earlier, (True, False)):
            with self.subTest(label, left=left, comes_up=comes_up):
                env = self.env()
                floor = time.time()
                for name, text in (("DayZServer_x64_2026-12-02_03-59-59.RPT", rpt), ("script_2026-12-02_03-59-59.log", script)):
                    (env.server_profiles / name).write_text(text, encoding="utf-8")
                    set_times(env.server_profiles / name, created=floor - 1.0, written=floor - 0.1)

                def this_one_writes(count: int) -> None:
                    if comes_up and count == 1:
                        env.write_logs(RPT, MODULES + MISSION)
                        for path in (env.rpt, env.script_log):
                            set_times(path, created=floor + 0.5, written=floor + 1.0)

                env.clock.on_sleep = this_one_writes
                with patch.object(dayz_test_tool, "time", FrozenWallClock(floor)):
                    result = await self.launch(env, None, **asked)
                if comes_up:
                    self.assertEqual((result["status"], result["error_code"], env.kills()), ("succeeded", None, []))
                    self.assertIs(result["server_boot"]["complete"], True)
                else:
                    self.assert_closed(env, result, "server_boot_timeout")

    async def test_the_process_is_read_again_after_the_scripts_load(self) -> None:
        env = self.env()

        def mission_then_gone(count: int) -> None:
            if count == 2:
                with env.script_log.open("a", encoding="utf-8") as log:
                    log.write(MISSION)
                env.alive.clear()

        env.clock.on_sleep = mission_then_gone
        result = await self.launch(env, MODULES, no_bridge=True)
        self.assert_closed(env, result, "server_exited_during_boot")

    async def test_a_process_that_goes_ends_the_wait(self) -> None:
        env = self.env()
        env.clock.on_sleep = lambda count: env.alive.clear() if count == 2 else None
        result = await self.launch(env, MODULES, no_bridge=True, server_wait_s=600)
        self.assert_closed(env, result, "server_exited_during_boot")
        self.assertLess(env.clock.elapsed, 30.0)

    @slow_test
    async def test_a_server_that_does_not_finish_loading_is_closed(self) -> None:
        for label, asked in self.KINDS.items():
            for script in (MODULES, None):
                with self.subTest(label, log=script is not None):
                    env = self.env()
                    self.assert_closed(env, await self.launch(env, script, **asked), "server_boot_timeout")

    @slow_test
    async def test_the_wait_is_the_one_that_was_asked(self) -> None:
        env = self.env()
        await self.launch(env, MODULES, no_bridge=True, server_wait_s=300)
        self.assertGreaterEqual(env.clock.elapsed, 299.0)
        self.assertLess(env.clock.elapsed, 310.0)

    async def test_a_server_that_announces_its_end_is_closed_though_its_scripts_loaded(self) -> None:
        for label, asked in self.KINDS.items():
            with self.subTest(label):
                env = self.env()
                result = await self.launch(env, rpt=RPT + COUNTDOWN, **asked)
                self.assertIs(result["server_boot"]["termination_countdown"], True)
                self.assert_closed(env, result, "server_boot_timeout")

    @slow_test
    async def test_a_stop_that_fails_is_said_and_the_run_is_left_to_dayz_test_stop(self) -> None:
        refused = {
            "cleanup_degraded": True, "error_code": "run_stop_failed", "exit_code": 2, "ok": False, "run_id": RUN_ID,
        }
        for goes in (False, True):
            with self.subTest(goes=goes):
                env = self.env()
                if goes:
                    # The server goes while the stop is being asked.
                    env.on_open = lambda opened, env=env: env.alive.clear() if opened == 2 else None
                with _instant_stop_settle_wait():
                    result = await self.launch(env, MODULES, stop_terminal=refused, no_bridge=True)
                self.assertEqual(
                    (result["status"], result["error_code"], result["run_id"]), ("failed", "server_boot_timeout", RUN_ID)
                )
                self.assertEqual(result["server_boot_stop"], {"stopped": False, "error": "run_stop_failed"})
                self.assertIs(result["server_alive"], not goes)
                self.assertIn("dayz_test_stop", result["remediation"])

    async def test_scripts_that_do_not_compile_keep_their_own_name(self) -> None:
        # Some servers stay there with the error, others go.
        for (label, asked), gone in product(self.KINDS.items(), (False, True)):
            with self.subTest(label, gone=gone):
                env = self.env()
                if gone:
                    env.alive.clear()
                result = await self.launch(env, MODULES + MARKER, **asked)
                self.assertEqual(result["error_code"], "compile_error")
                self.assertEqual(result["compile_error_stop"], {"stopped": True, "error": None})
                self.assertNotIn("server_boot_stop", result)
                self.assertEqual(len(env.kills()), 1)

    @slow_test
    async def test_a_server_with_the_bridge_is_answered_as_before(self) -> None:
        for asked in ({}, {"storage_policy": "keep"}):
            for script, rpt in ((MODULES, RPT), (MODULES + MISSION, RPT + COUNTDOWN)):
                with self.subTest(asked=asked, script=script.endswith(MISSION)):
                    env = self.env()
                    result = await self.launch(env, script, rpt=rpt, server_wait_s=600, **asked)
                    self.assertEqual((result["status"], env.kills()), ("succeeded", []))
                    self.assertLess(env.clock.elapsed, 65.0)
                    self.assertNotIn("server_boot_stop", result)


class JoinTest(_Launch):
    async def test_a_client_does_not_join_a_run_without_the_bridge(self) -> None:
        # It would never poll, and no tool could drive it. The daemon refuses it too.
        env = BootEnv(self, mod="ExampleMod")
        result = await self.launch(
            env, status={"runs": [env.run_row(alive=True, no_bridge=True)]}, mode="client", run_id=RUN_ID
        )
        self.assertEqual(
            (result["status"], result["error_code"], result.get("run_not_extensible_cause")),
            ("failed", "run_not_extensible", "no_bridge"),
        )
        self.assertEqual(env.requests, [])


class PreflightTest(unittest.IsolatedAsyncioTestCase):
    async def test_it_checks_the_request_with_them_and_launches_nothing(self) -> None:
        composed: list[dict[str, object]] = []
        real = dayz_test_tool.build_run_request

        def capture(*arguments: object, **options: object):
            raw, selected = real(*arguments, **options)
            composed.append(json.loads(raw))
            return raw, selected

        vpp = native_launcher_transaction.VppPreflightResult(error_code=None, missing=(), warnings=(), hint="fixture")
        launch = AsyncMock()
        import tempfile

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # The preflight checks the server's profile folder exists.
        os.makedirs(os.path.join(temporary.name, "_server", "profiles"))
        policy = dataclasses.replace(
            _policy(dev_root=temporary.name), allow_retail_server=True
        )
        with (
            patch.object(dayz_test_tool, "open_approved_launcher", return_value=_Opened()),
            patch.object(
                dayz_test_tool.secure_launcher, "load_verified_bundle", return_value=_Bundle(_sealed(policy))
            ),
            patch.object(dayz_test_tool, "build_run_request", side_effect=capture),
            patch.object(dayz_test_tool, "preflight_vpp_request", return_value=vpp),
            patch.object(dayz_test_tool.secure_launcher, "execute_secure_launcher_request", new=launch),
        ):
            result = await dayz_test_tool.execute_dayz_test_run(
                StopRuntime(), project="ExampleMod", mode="server", preflight=True, **OPT_INS
            )
        launch.assert_not_awaited()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual({key: composed[-1][key] for key in OPT_INS}, OPT_INS)
        self.assertEqual(composed[-1]["extra_mods"], [])


# -------------------------------------------------------------- the public tool

FOREIGN = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


class PublicToolTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        config = server.ServerConfig(
            mode="client", key="k", port=12345, client_platform="codex", log_sink=lambda _message: None
        )
        self.runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=self.runtime):
            self.app, _built = server.build_app(config)
        self.capabilities: list[str] | None = sorted(CAPABILITY.values())
        self.box = {
            "occupied": True,
            "runs": [
                {
                    "run_id": FOREIGN, "mod": "@M", "label": "lab", "age_s": 12.0, "state": "RUNNING",
                    "owner_session": "another",
                }
            ],
            "foreign": [],
            "ports_in_use": [2302],
            "queue": [],
        }
        self.execute = AsyncMock(return_value={"status": "succeeded", "run_id": RUN_ID})
        self.stop = AsyncMock(return_value={"status": "succeeded"})
        self.wait = AsyncMock(return_value={"ok": True, "ticket": None, "box": {"occupied": False}})
        self.session_status = AsyncMock(side_effect=lambda: {"box": self.box, "self": {"state": "none"}})
        self.lifecycle_status = AsyncMock(side_effect=self._lifecycle)
        self.policy = _policy()
        self.open_launcher = Mock(side_effect=lambda *_a, **_k: _Opened())
        for item in (
            patch.object(dayz_test_tool, "open_approved_launcher", new=self.open_launcher),
            patch.object(
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                side_effect=lambda *_a, **_k: _Bundle(_sealed(self.policy)),
            ),
            patch.object(dayz_test_tool, "execute_dayz_test_run", new=self.execute),
            patch.object(dayz_test_tool, "execute_dayz_test_stop", new=self.stop),
            patch.object(server, "execute_wait_for_box", new=self.wait),
            patch.object(self.runtime, "session_status", new=self.session_status),
            patch.object(self.runtime, "session_box_status", new=self.session_status),
            patch.object(self.runtime, "lifecycle_status", new=self.lifecycle_status),
        ):
            item.start()
            self.addCleanup(item.stop)

    def _lifecycle(self) -> dict[str, object]:
        status: dict[str, object] = {"runs": []}
        if self.capabilities is not None:
            status["lifecycle_capabilities"] = list(self.capabilities)
        return status

    def free_box(self) -> None:
        self.box = {"occupied": False, "runs": [], "foreign": [], "ports_in_use": [], "queue": []}

    async def call(self, **arguments: object) -> object:
        return await self.app.call_tool("dayz_test_run", {"project": "ExampleMod", "mode": "server", **arguments})

    async def refusal(self, **arguments: object) -> str:
        """The refusal of a call that has stopped, queued and launched nothing."""
        with self.assertRaises(Exception) as refused:
            await self.call(**arguments)
        for touched in (self.execute, self.stop, self.wait):
            touched.assert_not_awaited()
        return str(refused.exception)

    @slow_test
    def test_the_schema(self) -> None:
        tool = self.app._tool_manager.get_tool("dayz_test_run")
        properties = tool.parameters["properties"]
        for name, kind in (("storage_policy", "string"), ("no_bridge", "boolean"), ("server_executable", "string")):
            with self.subTest(name):
                self.assertEqual((properties[name]["type"], properties[name]["default"]), (kind, AT_REST[name]))
                self.assertNotIn(name, tool.parameters["required"])
                self.assertIn(name, tool.description)

    @slow_test
    async def test_what_is_asked_reaches_the_launch(self) -> None:
        self.free_box()
        self.policy = _retail_policy()
        for asked in (AT_REST, OPT_INS, {"storage_policy": "keep"}):
            with self.subTest(asked=asked):
                await self.call(**asked)
                sent = self.execute.await_args.kwargs
                self.assertEqual({name: sent[name] for name in OPT_INS}, {**AT_REST, **asked})

    @slow_test
    async def test_at_rest_nothing_is_read_first_and_an_older_daemon_serves(self) -> None:
        self.free_box()
        self.capabilities = None
        for asked in ({}, AT_REST):
            await self.call(**asked)
        self.assertEqual(self.execute.await_count, 2)
        self.lifecycle_status.assert_not_awaited()
        self.open_launcher.assert_not_called()

    async def test_another_type_is_not_the_tools_schema(self) -> None:
        for asked in ({"storage_policy": 11}, {"no_bridge": "true"}, {"no_bridge": 1}, {"server_executable": 123}):
            with self.subTest(asked=asked):
                await self.refusal(**asked)
                self.session_status.assert_not_awaited()

    @slow_test
    async def test_another_value_is_refused_before_anything_is_read(self) -> None:
        for name, value, reason in (
            ("storage_policy", "none", "storage_policy_invalid"),
            ("storage_policy", "", "storage_policy_invalid"),
            ("server_executable", "be", "server_executable_invalid"),
            ("server_executable", "client", "server_executable_invalid"),
        ):
            with self.subTest(name, value=value):
                text = await self.refusal(**{name: value}, takeover=True)
                self.assertIn("bad_dayz_test_request:" + reason, text)
                self.session_status.assert_not_awaited()
                self.open_launcher.assert_not_called()

    @slow_test
    async def test_a_request_that_the_project_or_the_mode_does_not_admit_touches_no_run(self) -> None:
        for reason, asked in (
            ("retail_server_not_allowed", {"server_executable": "retail"}),
            ("retail_server_requires_server_mode", {"server_executable": "retail", "mode": "all"}),
            ("no_bridge_requires_server", {"no_bridge": True, "mode": "all"}),
            ("no_bridge_conflicts_with_bridge_mod", {"no_bridge": True, "extra_mods": ["@DayZ_MCP"]}),
            ("storage_policy_requires_new_run", {"storage_policy": "keep", "mode": "client", "run_id": RUN_ID}),
        ):
            for how in ({"takeover": True}, {"on_busy": "queue"}, {"wait_for_box_s": 30.0}, {"preflight": True}, {}):
                with self.subTest(reason, how=how):
                    self.assertIn("bad_dayz_test_request:" + reason, await self.refusal(**asked, **how))

    @slow_test
    async def test_a_daemon_that_does_not_announce_it_is_not_asked(self) -> None:
        # It would take the key and ignore it.
        self.policy = _retail_policy()
        for name, value in OPT_INS.items():
            for announced in (None, [], sorted(set(CAPABILITY.values()) - {CAPABILITY[name]})):
                for how in ({"takeover": True}, {"preflight": True}):
                    with self.subTest(name, announced=announced, how=how):
                        self.capabilities = announced
                        text = await self.refusal(**{name: value}, **how)
                        self.assertIn("daemon_opt_in_unsupported", text)
                        self.assertIn(CAPABILITY[name], text)

    @slow_test
    async def test_a_daemon_that_cannot_be_read_launches_nothing(self) -> None:
        self.lifecycle_status.side_effect = RuntimeError("down")
        await self.refusal(storage_policy="keep", takeover=True)

    @slow_test
    async def test_a_failure_of_the_launcher_is_said_as_in_a_launch(self) -> None:
        # Its message can hold paths of the host, and some of its codes have a better name.
        self.free_box()
        for error in (
            FileNotFoundError(2, "No such file or directory", r"C:\Users\somebody\launcher.exe"),
            ValueError(r"C:\Users\somebody\bundle is not what it was"),
            ValueError("invalid_native_launcher_bundle"),
            ValueError("bad_mod_authority"),
            RuntimeError("somebody"),
        ):
            with self.subTest(error=repr(error)):
                self.open_launcher.side_effect = error
                checked = await self.refusal(storage_policy="keep")
                self.open_launcher.side_effect = None
                self.execute.side_effect = error
                with self.assertRaises(Exception) as launched:
                    await self.call()
                self.execute.reset_mock(side_effect=True)
                self.assertEqual(checked, str(launched.exception))
                self.assertNotIn("somebody", checked)

    @slow_test
    async def test_with_all_in_place_it_launches_as_any_other(self) -> None:
        self.policy = _retail_policy()
        await self.call(**OPT_INS, takeover=True)
        self.assertEqual([call.args[1] for call in self.stop.await_args_list], [FOREIGN])
        self.execute.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
