"""fb-20261202-151504-d270: a retail DayZ on the machine is named, not worker_failed.

2026-12-02, NexoTrain, dayz_test_run(mode=server, on_busy="queue",
wait_for_box_s=600) with a retail DayZ_x64.exe and its DayZ_BE.exe open:
session_status read the box free, and 3.8 s later the call answered
worker_failed with reason null. Only the audit said retail_quarantine. The
sealed worker does not carry that code, and the daemon recorded no start error
for a start it refuses before it registers a run.

The tests go through the real pieces: the daemon's own /lifecycle and /session
routes, ProcessLifecycle, SessionCoordinator and the sealed worker. Only the
retail probe, the process guard and the launcher are fakes. Nothing here may
close a retail process: every test ends with no terminate, no kill and no
taskkill.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import mcp_capture
import psutil

from dayz_mcp import (
    dayz_test_readiness,
    dayz_test_request,
    dayz_test_tool,
    dayz_test_worker,
    loopback,
    native_broker_protocol,
    native_launcher_transaction,
    server,
    steam_preflight,
)
from dayz_mcp.server import ServerConfig
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from tests.client_helpers import _fixture_client_runtime
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _policy,
    _sealed,
    _terminal,
)
from tests.lifecycle_helpers import (
    IDENTITY,
    IDENTITY_B,
    LifecycleFixture,
    identity,
    record,
)
from tests._tiers import slow_test
from tests.mcp_helpers import _content_json

_REAL_EXECUTE_WAIT_FOR_BOX = server.execute_wait_for_box
_OPERATION_ID = "87654321-4321-4321-8321-ba0987654321"
_FREE = {"known": True, "processes": []}
# The pair a retail client leaves: the game and its BattlEye launcher. exe is
# not something the real probe reports; a path must not cross the wire if one
# ever does.
_RETAIL = {
    "known": True,
    "processes": [
        {
            "pid": 4242,
            "name": "DayZ_x64.exe",
            "exe": r"C:\Users\UsuarioFicticio\DayZ\DayZ_x64.exe",
        },
        {"pid": 4250, "name": "DayZ_BE.exe"},
    ],
}
_RETAIL_PROCESSES = [
    {"pid": 4242, "name": "DayZ_x64.exe"},
    {"pid": 4250, "name": "DayZ_BE.exe"},
]


def _reply(
    state: loopback.ServerState, route: str, action: str, body: dict[str, object]
) -> tuple[int, dict[str, object]]:
    """One /lifecycle/<action> or /session/<action> through the daemon's handler.

    No socket. The body and the answer cross JSON, as they do on the wire.
    """
    handler = loopback.Handler.__new__(loopback.Handler)
    handler.server = types.SimpleNamespace(state=state, log_sink=lambda _m: None)
    replies: list[tuple[int, dict[str, object]]] = []
    handler._read_json = lambda: json.loads(json.dumps(body))
    handler._json = lambda code, payload: replies.append(
        (code, json.loads(json.dumps(payload)))
    )
    if route == "lifecycle":
        handler._handle_lifecycle(action)
    else:
        handler._handle_session(action)
    if len(replies) != 1:
        raise AssertionError(f"{route}/{action} replied {len(replies)} times")
    return replies[0]


class _NoKills:
    """Records every way this process could end another one."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.calls: list[str] = []
        for owner, name in (
            (psutil.Process, "terminate"),
            (psutil.Process, "kill"),
            (psutil.Process, "send_signal"),
        ):
            patcher = patch.object(owner, name, self._recorder(name))
            patcher.start()
            case.addCleanup(patcher.stop)
        real_popen = subprocess.Popen.__init__
        calls = self.calls

        def popen(instance, args, *rest, **kwargs):
            text = args if isinstance(args, str) else " ".join(str(a) for a in args)
            if "taskkill" in text.lower() or "stop-process" in text.lower():
                calls.append(text)
                raise AssertionError("a kill command")
            return real_popen(instance, args, *rest, **kwargs)

        patcher = patch.object(subprocess.Popen, "__init__", popen)
        patcher.start()
        case.addCleanup(patcher.stop)

    def _recorder(self, name: str):
        def recorder(*args: object, **_kwargs: object) -> None:
            self.calls.append(name)

        return recorder


class _Daemon:
    """The daemon's routes over a real ProcessLifecycle and a scripted probe."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.kills = _NoKills(case)
        self.fixture = LifecycleFixture()
        case.addCleanup(self.fixture.close)
        self.token = self.fixture.token
        self.state = loopback.ServerState("key", coordination=self.fixture.coordinator)
        self.state.peer_accreditor = lambda _connection: True
        self.state.lifecycle = self.fixture.lifecycle
        # daemon.py wires the same probe in both places.
        self.state.retail_probe = lambda: self.fixture.lifecycle.retail_probe()

    @property
    def probe(self) -> object:
        return self.fixture.probe

    @probe.setter
    def probe(self, value: object) -> None:
        self.fixture.probe = value

    def lifecycle(self, action: str, client: ClientIdentity = IDENTITY, **body: object):
        return _reply(
            self.state, "lifecycle", action, {"identity": client.to_payload(), **body}
        )

    def launch_lease(self, case: unittest.TestCase) -> str:
        """Every launch takes a lease of its own and gives it back when it ends."""
        coordinator = self.fixture.coordinator
        coordinator.release(IDENTITY, self.token)
        status, acquired = coordinator.acquire(IDENTITY, "dayz-test")
        case.assertEqual(status, 200, acquired)
        self.token = acquired["lease_token"]
        return acquired["lease_id"]

    def refuse_another_sessions_start(self, case: unittest.TestCase) -> None:
        """IDENTITY_B takes the lease and its start is refused by the quarantine."""
        coordinator = self.fixture.coordinator
        released, _ = coordinator.release(IDENTITY, self.token)
        case.assertEqual(released, 200)
        status, acquired = coordinator.acquire(IDENTITY_B, "other")
        case.assertEqual(status, 200)
        code, body = self.lifecycle(
            "start",
            IDENTITY_B,
            lease_token=acquired["lease_token"],
            request=self.fixture.request(),
        )
        case.assertEqual((code, body.get("error")), (409, "retail_quarantine"))
        coordinator.release(IDENTITY_B, acquired["lease_token"])
        status, acquired = coordinator.acquire(IDENTITY, "again")
        case.assertEqual(status, 200)
        self.token = acquired["lease_token"]

    def start_a_run(
        self,
        case: unittest.TestCase,
        client: ClientIdentity = IDENTITY,
        token: object = None,
    ) -> None:
        """A launch of that session that succeeds."""
        launched = record(self.fixture.launcher.handle.pid)
        self.fixture.guard.snapshots[launched.pid] = identity(launched)
        code, body = self.lifecycle(
            "start",
            client,
            lease_token=token or self.token,
            request=self.fixture.request(),
        )
        case.assertEqual((code, body.get("state")), (200, "RUNNING"))

    def start_another_sessions_run(self, case: unittest.TestCase) -> None:
        """IDENTITY_B takes the lease and, with no retail any more, starts a run."""
        coordinator = self.fixture.coordinator
        case.assertEqual(coordinator.release(IDENTITY, self.token)[0], 200)
        status, acquired = coordinator.acquire(IDENTITY_B, "other")
        case.assertEqual(status, 200)
        self.probe = _FREE
        self.start_a_run(case, IDENTITY_B, acquired["lease_token"])

    def assert_untouched(self, case: unittest.TestCase) -> None:
        case.assertEqual(self.kills.calls, [])
        case.assertEqual(self.fixture.guard.terminate_calls, [])
        for pid in (4242, 4250):
            case.assertNotIn(pid, self.fixture.guard.snapshot_calls)


class _Broker:
    """The native broker of the sealed worker, over the daemon's real routes."""

    def __init__(self, daemon: _Daemon) -> None:
        self.daemon = daemon
        self.commands: list[str] = []

    async def invoke(self, frame: bytes) -> dict[str, object]:
        request = native_broker_protocol.decode_request(frame)
        if request.kind is native_broker_protocol.BrokerKind.ADDON_BUILDER:
            self.commands.append("build")
            return {"ok": True, "exit_code": 0, "pbo_size": 8192}
        command = str(request.payload["command"])
        self.commands.append(command)
        body: dict[str, object] = {"lease_token": self.daemon.token}
        if command == "start":
            body["request"] = json.loads(request.stdin)
        elif command in {"stop", "adopt", "reap"}:
            body["run_id"] = request.payload["run_id"]
        elif command == "ack":
            body["run_id"] = request.payload["run_id"]
            body["launch_operation_id"] = request.payload["launch_operation_id"]
        elif request.payload["run_id"] is not None:
            body["run_id"] = request.payload["run_id"]
        _status, reply = self.daemon.lifecycle(command, **body)
        return reply


async def _ready(_run_id: str, _port: int, _timeout_s: int) -> object:
    return dayz_test_readiness.ReadinessResult(ready=True, error_code=None)


class _Call:
    """dayz_test_run's own path with the sealed worker in this process.

    ``launch`` runs the real worker over the real daemon and hands back the
    terminal app_main writes for it. ``other_cause`` is a worker that fails
    before it asks the daemon for a start.
    """

    def __init__(self, case: unittest.TestCase, daemon: _Daemon) -> None:
        self.case = case
        self.daemon = daemon
        self.broker = _Broker(daemon)
        self.workers = 0
        temporary = tempfile.TemporaryDirectory()
        case.addCleanup(temporary.cleanup)
        base = _policy()
        source = Path(temporary.name) / base.mod
        source.mkdir()
        self.policy = dataclasses.replace(base, default_source=str(source))
        # Called with the terminal in hand, before dayz_test_run reads it.
        self.after_worker = lambda: None
        # How long a status answer takes to arrive, once the daemon wrote it,
        # and how long the daemon takes to write it.
        self.status_latency_s = 0.0
        self.status_delay_s = 0.0
        # Whether the runtime tells the lease of its launch, as ClientRuntime does.
        self.knows_its_lease = True

    def _runtime_policy(self) -> dayz_test_worker.WorkerRuntimePolicy:
        missions = self.policy.dev_root + r"\_server\mpmissions"
        game = self.daemon.fixture.game
        return dayz_test_worker.WorkerRuntimePolicy(
            dev_root=self.policy.dev_root,
            mod=self.policy.mod,
            diag_executable=str(game / "DayZDiag_x64.exe"),
            game_directory=str(game),
            mission_aliases=(
                ("chernarus", missions + r"\dayzOffline.chernarusplus"),
                ("livonia", missions + r"\dayzOffline.enoch"),
                ("sakhal", missions + r"\dayzOffline.sakhal"),
            ),
            mods_root=r"P:\Mods",
            build_temp_root=r"P:\temp",
            build_source_basename=None,
        )

    async def _started(self, kwargs: dict[str, object]) -> None:
        started = kwargs.get("execution_started_cb")
        if callable(started):
            await started()

    async def launch(self, raw_request: bytes, **kwargs: object) -> int:
        self.workers += 1
        await self._started(kwargs)
        parsed = dayz_test_request.parse_dayz_test_request(
            raw_request, policies=(self.policy,)
        )
        ids = iter((RUN_ID, _OPERATION_ID))
        body: dict[str, object] = {"build_completed": False}
        try:
            done = await dayz_test_worker.execute_dayz_test_worker(
                parsed.canonical_bytes,
                request_sha256=parsed.sha256,
                request_policies=(self.policy,),
                runtime_policy=self._runtime_policy(),
                broker=self.broker,
                id_fn=lambda: next(ids),
                readiness_probe=_ready,
                has_binarizable_assets=lambda _source: True,
                stage_build_source=nullcontext,
            )
        except dayz_test_worker.DayzTestWorkerError as error:
            # app_main.main, for this error.
            code = 2
            body.update(
                cleanup_degraded=error.cleanup_degraded,
                error_code=error.code,
                exit_code=code,
                ok=False,
                run_id=error.run_id,
            )
            if error.attempt_run_id is not None:
                body["attempt_run_id"] = error.attempt_run_id
            if error.launch_operation_id is not None:
                body["launch_operation_id"] = error.launch_operation_id
        else:
            code = int(done.exit_code)
            body.update(
                cleanup_degraded=False,
                error_code=None,
                exit_code=code,
                ok=True,
                run_id=done.run_id,
            )
        kwargs["output_sink"]("stdout", _terminal(body))
        self.after_worker()
        return code

    async def other_cause(self, _raw_request: bytes, **kwargs: object) -> int:
        self.workers += 1
        await self._started(kwargs)
        self.after_worker()
        kwargs["output_sink"](
            "stdout",
            _terminal(
                {
                    "build_completed": False,
                    "cleanup_degraded": False,
                    "error_code": "worker_failed",
                    "exit_code": 2,
                    "ok": False,
                    "run_id": None,
                }
            ),
        )
        return 2

    def patches(self, launch) -> list[object]:
        vpp = native_launcher_transaction.VppPreflightResult(
            error_code=None,
            missing=(),
            warnings=(),
            hint=native_launcher_transaction.VPP_PREFLIGHT_HINT,
        )
        # A mode that starts a client reads this PC's desktop and Steam first.
        desktop = mcp_capture.PrerunDesktopResult(
            error_code=None, desktop="unlocked", mean_brightness=80.0, nonblack_ratio=0.9, waited_s=0.01, remediation=""
        )
        steam = steam_preflight.SteamSessionResult(
            error_code=None, steam_registered_pid=1, steam_live_pids=(1,), remediation=steam_preflight.REMEDIATION
        )
        return [
            patch.object(dayz_test_tool, "evaluate_prerun_desktop", return_value=desktop),
            patch.object(dayz_test_tool, "evaluate_display_idle", return_value=None),
            patch.object(dayz_test_tool, "evaluate_steam_session", return_value=steam),
            patch.object(dayz_test_tool, "preflight_vpp_request", return_value=vpp),
            patch.object(
                dayz_test_tool, "open_approved_launcher", side_effect=lambda *_a, **_k: _Opened()
            ),
            patch.object(
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                side_effect=lambda *_a, **_k: _Bundle(_sealed(self.policy)),
            ),
            patch.object(
                dayz_test_tool.secure_launcher,
                "execute_secure_launcher_request",
                side_effect=launch,
            ),
        ]

    async def run(
        self, launch=None, mode: str = "server", **arguments: object
    ) -> dict[str, object]:
        runtime = _Runtime()
        runtime.identity = IDENTITY

        lease_id = self.daemon.launch_lease(self.case)
        if self.knows_its_lease:
            runtime._control = types.SimpleNamespace(
                active_lease_id=lease_id, active_lease_token=self.daemon.token
            )

        async def lifecycle_status() -> dict[str, object]:
            runtime.lifecycle_calls += 1
            if self.status_delay_s:
                await asyncio.sleep(self.status_delay_s)
            answer = self.daemon.lifecycle("status")[1]
            if self.status_latency_s:
                await asyncio.sleep(self.status_latency_s)
            return answer

        runtime.lifecycle_status = lifecycle_status  # type: ignore[method-assign]
        active = self.patches(launch or self.launch)
        for item in active:
            item.start()
        try:
            return await dayz_test_tool.execute_dayz_test_run(
                runtime,
                project=self.policy.mod,
                mode=mode,
                extra_mods=["@DayZ_MCP"],
                **arguments,
            )
        finally:
            for item in reversed(active):
                item.stop()


class NamedRefusalTest(unittest.IsolatedAsyncioTestCase):
    """The answer of a call whose start the retail quarantine refused."""

    def setUp(self) -> None:
        self.daemon = _Daemon(self)
        self.call = _Call(self, self.daemon)

    def _assert_retail(
        self,
        result: dict[str, object],
        reason: str = "retail_present",
        processes: object = None,
    ) -> None:
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "retail_quarantine")
        self.assertEqual(result.get("retail_reason"), reason)
        self.assertEqual(
            result.get("retail_processes"),
            _RETAIL_PROCESSES if processes is None else processes,
        )
        self.assertFalse(result["cleanup_degraded"])
        self.assertEqual(self.daemon.fixture.launcher.calls, [])
        self.daemon.assert_untouched(self)

    def _assert_not_retail(self, result: dict[str, object]) -> None:
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "worker_failed")
        self.assertNotIn("retail_reason", result)
        self.assertNotIn("retail_processes", result)
        self.daemon.assert_untouched(self)

    async def test_a_start_refused_by_a_retail_dayz_is_named(self) -> None:
        self.daemon.probe = _RETAIL

        result = await self.call.run()

        # The real refusal reached the real worker, which does not carry the
        # code: two starts and the stop of a run the daemon never registered.
        self.assertEqual(self.call.broker.commands, ["start", "start", "stop"])
        self._assert_retail(result)
        self.assertIsNone(result["run_id"])
        remediation = result.get("remediation")
        self.assertIsInstance(remediation, str)
        self.assertIn('on_busy="queue"', remediation)
        self.assertIn("retail", remediation.lower())
        self.assertIn("close", remediation.lower())
        # Fixed text: nothing of this machine is spliced into it.
        for leaked in ("4242", "4250", "UsuarioFicticio"):
            self.assertNotIn(leaked, json.dumps(result.get("remediation")))
        self.assertNotIn("UsuarioFicticio", json.dumps(result))

    async def test_a_build_refused_at_its_reservation_is_named(self) -> None:
        # build=true reserves the box before it builds (#492), and the terminal
        # of a refused reservation names no run and no operation.
        self.daemon.probe = _RETAIL

        result = await self.call.run(build=True)

        self.assertEqual(self.call.broker.commands, ["start"])
        self._assert_retail(result)

    @slow_test
    async def test_a_retail_that_opens_during_the_launch_is_named(self) -> None:
        # The quarantine that _settle_failed_launch answers: the run's row is
        # written and the retail shows up before the process is spawned.
        store = self.daemon.fixture.store
        added = store.add

        def add(run: object) -> None:
            added(run)
            self.daemon.probe = _RETAIL

        store.add = add  # type: ignore[method-assign]

        result = await self.call.run()

        self.assertEqual(self.call.broker.commands[0], "start")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "retail_quarantine")
        self.assertEqual(result.get("retail_reason"), "retail_present")
        self.assertEqual(result.get("retail_processes"), _RETAIL_PROCESSES)
        self.assertEqual(self.daemon.fixture.launcher.calls, [])
        self.daemon.assert_untouched(self)

        # That refusal is also the daemon's last_start_error. It names the call
        # it refused, not the next failure.
        store.add = added  # type: ignore[method-assign]
        self.daemon.probe = _FREE
        await asyncio.sleep(0.05)
        self._assert_not_retail(await self.call.run(self.call.other_cause))

    @slow_test
    async def test_whichever_check_of_the_start_sees_the_retail_names_it(self) -> None:
        # The daemon looks several times before it spawns. The retail shows up
        # after the first k looks; a look that refused and recorded nothing
        # would leave worker_failed.
        named = 0
        for free_looks in range(9):
            with self.subTest(free_looks=free_looks):
                daemon = _Daemon(self)
                looks = []

                def probe() -> dict[str, object]:
                    looks.append(1)
                    return _FREE if len(looks) <= free_looks else _RETAIL

                daemon.fixture.lifecycle.retail_probe = probe
                result = await _Call(self, daemon).run()
                if result["error_code"] == "storage_recovery_required":
                    # Every look of the start was free: the mission of this
                    # policy does not exist, which is what stops it.
                    continue
                named += 1
                self.assertEqual(result["error_code"], "retail_quarantine")
                self.assertEqual(result["retail_reason"], "retail_present")
                self.assertEqual(result["retail_processes"], _RETAIL_PROCESSES)
                self.assertEqual(daemon.fixture.launcher.calls, [])
                daemon.assert_untouched(self)
        self.assertGreaterEqual(named, 4)

    async def test_the_list_is_the_one_that_refused_the_start(self) -> None:
        self.daemon.probe = _RETAIL

        def closed() -> None:
            self.daemon.probe = _FREE

        self.call.after_worker = closed

        self._assert_retail(await self.call.run())

    async def test_every_reason_of_the_probe_is_named_without_a_list(self) -> None:
        def broken() -> dict[str, object]:
            raise OSError("toolhelp failed")

        remediations = set()
        for label, probe, reason in (
            ("unknown", lambda: {"known": False, "processes": []}, "probe_unknown"),
            ("error", broken, "probe_error"),
            ("not a dict", lambda: "x", "probe_malformed"),
            ("no list", lambda: {"known": True, "processes": "x"}, "probe_malformed"),
            ("no known", lambda: {"processes": []}, "probe_malformed"),
            ("no probe", None, "no_probe"),
        ):
            with self.subTest(label):
                daemon = _Daemon(self)
                daemon.fixture.lifecycle.retail_probe = probe
                result = await _Call(self, daemon).run()

                self.assertEqual(result["error_code"], "retail_quarantine")
                self.assertEqual(result.get("retail_reason"), reason)
                self.assertEqual(result.get("retail_processes"), [])
                daemon.assert_untouched(self)
                remediations.add(result.get("remediation"))
        self.assertEqual(len(remediations), 1, "the remediation is one fixed text")

    async def test_an_entry_that_is_not_pid_and_name_is_left_out(self) -> None:
        self.daemon.probe = {
            "known": True,
            "processes": [7, {"pid": "x", "name": "a"}, *_RETAIL["processes"]],
        }

        self._assert_retail(await self.call.run())

    async def test_an_earlier_refusal_does_not_rename_another_failure(self) -> None:
        self.daemon.probe = _RETAIL
        self._assert_retail(await self.call.run())
        # The retail is closed; this call's worker fails before any start.
        self.daemon.probe = _FREE
        await asyncio.sleep(0.05)

        self._assert_not_retail(await self.call.run(self.call.other_cause))

    @slow_test
    async def test_a_failure_of_another_cause_with_the_retail_still_open(self) -> None:
        self.daemon.probe = _RETAIL
        self._assert_retail(await self.call.run())
        self._assert_retail(await self.call.run(build=True))
        await asyncio.sleep(0.05)

        # Nothing refused this call's start: it never asked for one.
        self._assert_not_retail(await self.call.run(self.call.other_cause))

    async def test_another_sessions_refusal_does_not_rename_this_failure(self) -> None:
        self.daemon.probe = _RETAIL
        self.call.after_worker = lambda: self.daemon.refuse_another_sessions_start(self)

        self._assert_not_retail(await self.call.run(self.call.other_cause))

    async def test_another_sessions_refusal_does_not_take_this_one_away(self) -> None:
        # The lease is free again when the worker ends, so another session can
        # be refused before this call reads what happened to its own start.
        self.daemon.probe = _RETAIL
        self.call.after_worker = lambda: self.daemon.refuse_another_sessions_start(self)

        result = await self.call.run()

        self.assertEqual(result["error_code"], "retail_quarantine")
        self.assertEqual(result["retail_reason"], "retail_present")
        self.assertEqual(result["retail_processes"], _RETAIL_PROCESSES)

    async def test_another_sessions_good_start_does_not_clear_this_refusal(self) -> None:
        self.daemon.probe = _RETAIL
        self.call.after_worker = lambda: self.daemon.start_another_sessions_run(self)

        result = await self.call.run()

        self.assertEqual(result["error_code"], "retail_quarantine")
        self.assertEqual(result["retail_processes"], _RETAIL_PROCESSES)

    async def test_the_status_shows_a_session_its_own_refusal_only(self) -> None:
        self.daemon.probe = _RETAIL
        await self.call.run()
        own = self.daemon.lifecycle("status")[1]["retail_refusal"]
        self.assertEqual(own["session_id"], IDENTITY.session_id)
        self.assertEqual(own["lease_id"], self.daemon.fixture.coordinator.status(IDENTITY)["self"]["lease_id"])
        self.assertNotIn("retail_refusal", self.daemon.lifecycle("status", IDENTITY_B)[1])

    @slow_test
    async def test_a_late_status_answer_does_not_make_an_earlier_refusal_this_one(self) -> None:
        # Either end of the status can be slow. A refusal just before this call
        # is another launch's, under its lease.
        for knows_its_lease in (True, False):
            for before_s, after_s in ((0.0, 0.5), (0.5, 0.0), (0.0, 0.0)):
                with self.subTest(lease=knows_its_lease, before_s=before_s, after_s=after_s):
                    self.setUp()
                    self.daemon.probe = _RETAIL
                    self.assertEqual((await self.call.run())["error_code"], "retail_quarantine")
                    self.daemon.probe = _FREE
                    self.call.knows_its_lease = knows_its_lease
                    self.call.status_delay_s, self.call.status_latency_s = before_s, after_s

                    self._assert_not_retail(await self.call.run(self.call.other_cause))

    @slow_test
    async def test_a_late_status_answer_still_names_this_calls_refusal(self) -> None:
        for before_s, after_s in ((0.0, 0.5), (0.5, 0.0), (0.4, 0.4)):
            with self.subTest(before_s=before_s, after_s=after_s):
                self.setUp()
                self.daemon.probe = _RETAIL
                self.call.status_delay_s, self.call.status_latency_s = before_s, after_s

                result = await self.call.run()

                self.assertEqual(result["error_code"], "retail_quarantine")
                self.assertEqual(result["retail_processes"], _RETAIL_PROCESSES)

    async def test_a_launch_whose_lease_is_not_known_has_no_refusal(self) -> None:
        # Only the lease says which launch was refused. On Windows with Python
        # 3.11 the clock moves in steps of 15.6 ms: an earlier refusal and this
        # call can have the same time.
        self.call.knows_its_lease = False
        self.daemon.probe = _RETAIL

        self._assert_not_retail(await self.call.run())

    async def test_a_server_the_quarantine_kept_alive_is_named(self) -> None:
        # mode=all: the retail opens between the server and the client. The
        # client is refused, and so is the stop of the server it compensates
        # with: the answer is the only place that has its run_id.
        fixture = self.daemon.fixture
        launched = record(fixture.launcher.handle.pid, "server")
        fixture.guard.snapshots[launched.pid] = identity(launched)
        # The mission of this policy does not exist: there is no storage.
        fixture.lifecycle._rotate_storage_for_launch = lambda *_a, **_k: None
        spawn = fixture.lifecycle.launcher

        def launcher(*arguments: object) -> object:
            handle = spawn(*arguments)
            self.daemon.probe = _RETAIL
            return handle

        fixture.lifecycle.launcher = launcher

        result = await self.call.run(mode="all")

        self.assertEqual(result["error_code"], "retail_quarantine")
        self.assertEqual(result["run_id"], RUN_ID)
        self.assertIs(result["cleanup_degraded"], True)
        self.assertEqual(
            [(row["run_id"], row["state"]) for row in self.daemon.lifecycle("status")[1]["runs"]],
            [(RUN_ID, "RUNNING")],
        )

    async def test_a_good_start_clears_the_refusal(self) -> None:
        self.daemon.probe = _RETAIL
        self._assert_retail(await self.call.run())
        self.daemon.probe = _FREE
        self.daemon.start_a_run(self)

        self.assertNotIn("last_start_error", self.daemon.lifecycle("status")[1])
        result = await self.call.run(self.call.other_cause)
        self.assertEqual(result["error_code"], "worker_failed")
        self.assertNotIn("retail_reason", result)

    async def test_a_failure_without_quarantine_answers_as_before(self) -> None:
        # dayz_test_run's answer on origin/main 3ba64cb7 for the same calls.
        result = await self.call.run(self.call.other_cause)
        result.pop("elapsed_s")
        self.assertEqual(result, _GOLDEN_OTHER_CAUSE)

        # instance_config_missing for another cause: the fixture policy's dev_root
        # is not on disk, and the folder-missing remediation has its own tests
        # (test_instance_config_missing_remedy).
        self.daemon.fixture.lifecycle._last_start_error = "instance_config_missing"
        with patch.object(dayz_test_tool, "_instance_folder_missing", return_value=None):
            result = await self.call.run(self.call.other_cause)
        result.pop("elapsed_s")
        self.assertEqual(
            result, {**_GOLDEN_OTHER_CAUSE, "error_code": "instance_config_missing"}
        )

    async def test_a_start_refused_for_another_reason_keeps_its_own_name(self) -> None:
        # The mission of this policy does not exist, so the daemon refuses the
        # server's storage by name; no probe saw a retail.
        result = await self.call.run()

        self.assertEqual(self.call.broker.commands[0], "start")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "storage_recovery_required")
        self.assertNotIn("retail_reason", result)
        self.assertNotIn("retail_processes", result)


class RecordedRefusalTest(unittest.TestCase):
    """What one /lifecycle/start refused by the quarantine leaves in the status."""

    def test_each_look_of_a_start_records_its_refusal(self) -> None:
        # The worker sends a second start after the first one fails, and that
        # one is refused at the first look: through dayz_test_run a later look
        # that recorded nothing would not be seen.
        recorded = 0
        for free_looks in range(9):
            with self.subTest(free_looks=free_looks):
                daemon = _Daemon(self)
                launched = record(daemon.fixture.launcher.handle.pid)
                daemon.fixture.guard.snapshots[launched.pid] = identity(launched)
                looks = []

                def probe() -> dict[str, object]:
                    looks.append(1)
                    return _FREE if len(looks) <= free_looks else _RETAIL

                daemon.fixture.lifecycle.retail_probe = probe
                code, body = daemon.lifecycle(
                    "start", lease_token=daemon.token, request=daemon.fixture.request()
                )
                if code == 200:
                    continue
                recorded += 1
                self.assertEqual((code, body.get("error")), (409, "retail_quarantine"))
                self.assertEqual(daemon.fixture.launcher.calls, [])
                refusal = daemon.lifecycle("status")[1]["retail_refusal"]
                self.assertEqual(
                    refusal,
                    {
                        "lease_id": daemon.fixture.lease_id,
                        "reason": "retail_present",
                        "processes": _RETAIL_PROCESSES,
                        "session_id": IDENTITY.session_id,
                    },
                )
        self.assertGreaterEqual(recorded, 4)


class BoxStatusTest(unittest.TestCase):
    """box in /session/status, with and without a retail DayZ."""

    def setUp(self) -> None:
        self.daemon = _Daemon(self)

    def _box(self, client: ClientIdentity = IDENTITY, **body: object) -> dict[str, object]:
        status, payload = _reply(
            self.daemon.state,
            "session",
            "status",
            {"identity": client.to_payload(), **body},
        )
        self.assertEqual(status, 200)
        box = payload["box"]
        self.assertIsInstance(box, dict)
        return _stable_box(box)

    def _scenarios(self):
        """The states of the box that have nothing to do with a retail DayZ."""

        def free() -> dict[str, object]:
            return self._box()

        def waiting() -> dict[str, object]:
            return self._box(IDENTITY_B, box_wait=True)

        def running() -> dict[str, object]:
            self.daemon.fixture.add_run(record(7001, "server"))
            return self._box()

        def foreign() -> dict[str, object]:
            self.daemon.fixture.lifecycle.diag_probe = lambda: {
                "known": True,
                "processes": [{"pid": 9100, "name": "DayZDiag_x64.exe"}],
            }
            return self._box()

        def scan_unknown() -> dict[str, object]:
            self.daemon.fixture.lifecycle.diag_probe = lambda: {"known": False}
            return self._box()

        return (
            ("free", free),
            ("waiting", waiting),
            ("running", running),
            ("foreign", foreign),
            ("scan_unknown", scan_unknown),
        )

    def _fresh(self) -> None:
        self.daemon = _Daemon(self)

    def test_without_a_retail_the_box_is_the_one_main_answers(self) -> None:
        for index, (label, _read) in enumerate(self._scenarios()):
            with self.subTest(label):
                self._fresh()
                self.assertEqual(self._scenarios()[index][1](), _GOLDEN_BOX[label])

    def test_a_probe_that_is_not_a_retail_leaves_the_box_as_main_answers(self) -> None:
        def broken() -> dict[str, object]:
            raise OSError("toolhelp failed")

        for reason, probe in (
            ("unknown", lambda: {"known": False, "processes": []}),
            ("error", broken),
            ("malformed", lambda: {"known": True, "processes": "x"}),
            ("no_probe", None),
        ):
            for index, (label, _read) in enumerate(self._scenarios()):
                with self.subTest(reason=reason, box=label):
                    self._fresh()
                    self.daemon.fixture.lifecycle.retail_probe = probe
                    self.daemon.state.retail_probe = probe
                    self.assertEqual(self._scenarios()[index][1](), _GOLDEN_BOX[label])

    def test_a_retail_occupies_every_box_and_is_listed(self) -> None:
        for index, (label, _read) in enumerate(self._scenarios()):
            with self.subTest(label):
                self._fresh()
                self.daemon.probe = _RETAIL
                box = self._scenarios()[index][1]()

                self.assertIs(box["occupied"], True)
                self.assertEqual(box["reason"], "retail_quarantine")
                self.assertEqual(box["retail_processes"], _RETAIL_PROCESSES)
                self.assertNotIn("UsuarioFicticio", json.dumps(box))
                # Nothing else of the box changes.
                rest = dict(_GOLDEN_BOX[label])
                rest.pop("occupied")
                for key in ("occupied", "reason", "retail_processes"):
                    box.pop(key)
                self.assertEqual(box, rest)
                self.daemon.assert_untouched(self)

    def test_an_unreadable_queue_keeps_its_own_reason(self) -> None:
        # dayz_test_run stops on that reason by name: the wait, the launch and
        # the takeover. A retail open at the same time must not hide it.
        (self.daemon.fixture.root / "shared-root").mkdir(exist_ok=True)
        (self.daemon.fixture.root / "shared-root" / "box-queue.json").write_bytes(b"\xff\xfe\x00")
        plain = self._box()
        self.assertEqual((plain["occupied"], plain["reason"]), (True, "box_queue_unreadable"))

        self.daemon.probe = _RETAIL
        box = self._box()
        self.assertEqual((box["occupied"], box["reason"]), (True, "box_queue_unreadable"))

    def test_the_box_reads_free_again_when_the_retail_closes(self) -> None:
        self.daemon.probe = _RETAIL
        self.assertIs(self._box()["occupied"], True)
        self.daemon.probe = _FREE
        self.assertEqual(self._box(), _GOLDEN_BOX["free"])


class _ToolCase(unittest.IsolatedAsyncioTestCase):
    """The MCP tools over the daemon's routes."""

    def setUp(self) -> None:
        self.daemon = _Daemon(self)
        self.call = _Call(self, self.daemon)
        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            log_sink=lambda _message: None,
        )
        self.runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=self.runtime):
            self.app, _built = server.build_app(config)
        # The caller has no lease of its own while it waits.
        self.daemon.fixture.coordinator.release(IDENTITY, self.daemon.token)
        self.polls = 0
        self.closes_after: int | None = None
        self.claims: list[bool] = []
        # What the daemon answered to each claim, and with which ticket.
        self.granted: list[tuple[object, object]] = []
        # How many claims find a retail that opened after the free read.
        self.opens_before_claims = 0
        self.launches = 0
        self.builds: list[object] = []
        self.cleans: list[object] = []
        # What the launches answer, in order; the last one repeats.
        self.answers = ["launched"]

        async def session_status(**_kwargs: object) -> dict[str, object]:
            await asyncio.sleep(0)
            return self._status({})

        async def session_box_status(**kwargs: object) -> dict[str, object]:
            await asyncio.sleep(0)
            body: dict[str, object] = {}
            if kwargs.get("wait"):
                body["box_wait"] = True
            if kwargs.get("ticket"):
                body["box_ticket"] = kwargs["ticket"]
            if kwargs.get("done"):
                body["box_wait_done"] = True
            if kwargs.get("claim"):
                body["box_wait_claim"] = True
                if self.opens_before_claims > 0:
                    self.opens_before_claims -= 1
                    self.daemon.probe = _RETAIL
                self.claims.append(self.daemon.probe is _RETAIL)
            answer = self._status(body)
            if kwargs.get("claim"):
                self.granted.append((answer.get("box_claimed"), kwargs.get("ticket")))
            if kwargs.get("wait") and not (kwargs.get("claim") or kwargs.get("done")):
                self.polls += 1
                if self.closes_after is not None and self.polls >= self.closes_after:
                    self.daemon.probe = _FREE
            return answer

        async def lifecycle_status(**_kwargs: object) -> dict[str, object]:
            return self.daemon.lifecycle("status", self.runtime.identity)[1]

        self.runtime.session_status = session_status  # type: ignore[method-assign]
        self.runtime.session_box_status = session_box_status  # type: ignore[method-assign]
        self.runtime.lifecycle_status = lifecycle_status  # type: ignore[method-assign]

    def _status(self, body: dict[str, object]) -> dict[str, object]:
        status, payload = _reply(
            self.daemon.state,
            "session",
            "status",
            {"identity": self.runtime.identity.to_payload(), **body},
        )
        if status != 200:
            raise AssertionError(payload)
        return payload

    async def _tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        return _content_json(await self.app.call_tool(name, arguments))


class SessionStatusToolTest(_ToolCase):
    @slow_test
    async def test_session_status_shows_the_retail_and_no_free_box(self) -> None:
        self.daemon.probe = _RETAIL

        payload = await self._tool("session_status", {})

        box = payload["box"]
        self.assertIs(box["occupied"], True)
        self.assertEqual(box["reason"], "retail_quarantine")
        self.assertEqual(box["retail_processes"], _RETAIL_PROCESSES)
        # What the ticket read as free: both came from the same box.
        self.assertIs(box["available_for"]["new_launch"], False)
        self.assertIsNotNone(box["queue_offer"])
        self.assertIsNotNone(payload["blocked_on"])
        self.daemon.assert_untouched(self)

    @slow_test
    async def test_session_status_without_a_retail_reads_free(self) -> None:
        payload = await self._tool("session_status", {})

        box = payload["box"]
        self.assertIs(box["occupied"], False)
        self.assertNotIn("reason", box)
        self.assertNotIn("retail_processes", box)
        self.assertIs(box["available_for"]["new_launch"], True)
        self.assertIsNone(payload["blocked_on"])


class RunToolTest(_ToolCase):
    async def _run(self, **arguments: object) -> dict[str, object]:
        async def wait(client, wait_s, **kwargs):
            kwargs.setdefault("poll_interval_s", 0.05)
            return await _REAL_EXECUTE_WAIT_FOR_BOX(client, wait_s, **kwargs)

        async def launched(_client, **kwargs: object) -> dict[str, object]:
            self.launches += 1
            self.builds.append(kwargs.get("build"))
            self.cleans.append(kwargs.get("clean"))
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            if answer != "launched":
                # The retail opened after the grant: during the build, or
                # between the claim and the start. "server_left" is the answer
                # of test_a_server_the_quarantine_kept_alive_is_named.
                left = answer == "server_left"
                reason = "retail_present" if left else answer
                if reason == "retail_present":
                    self.daemon.probe = _RETAIL
                return {
                    "status": "failed",
                    "project": "ExampleMod",
                    "mode": "server",
                    "run_id": RUN_ID if left else None,
                    "phase": "executing",
                    "elapsed_s": 240.0,
                    "artifacts_paths": [],
                    "error_code": "retail_quarantine",
                    "cleanup_degraded": left,
                    "reason": None,
                    "build_completed": kwargs.get("build") is True,
                    "retail_reason": reason,
                    "retail_processes": _RETAIL_PROCESSES if reason == "retail_present" else [],
                    "remediation": "the fixed text",
                }
            return {
                "status": "succeeded",
                "project": "ExampleMod",
                "mode": "server",
                "run_id": RUN_ID,
                "phase": "completed",
                "elapsed_s": 1.0,
                "artifacts_paths": [],
                "error_code": None,
                "cleanup_degraded": False,
            }

        with patch.object(
            server.dayz_test_tool, "execute_dayz_test_run", side_effect=launched
        ), patch.object(server, "execute_wait_for_box", wait):
            return await self._tool(
                "dayz_test_run",
                {"project": "ExampleMod", "mode": "server", **arguments},
            )

    def _assert_fifo_left(self) -> None:
        self.assertEqual(self.daemon.fixture.coordinator.box_queue_public(), [])

    def _assert_place_kept(self, payload: dict[str, object]) -> None:
        # a6d8: a queued wait that only ran out of time keeps its FIFO place
        # for the same session's next queued call.
        self.assertEqual(payload["box_place_kept_s"], 120.0)
        self.assertEqual(len(self.daemon.fixture.coordinator.box_queue_public()), 1)

    @slow_test
    async def test_queue_waits_for_the_retail_to_close_and_launches_once(self) -> None:
        self.daemon.probe = _RETAIL
        self.closes_after = 2

        payload = await self._run(on_busy="queue", wait_for_box_s=10.0)

        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(self.launches, 1)
        self.assertGreaterEqual(self.polls, 3, "the wait saw the retail twice")
        # One claim, sent once the retail had closed.
        self.assertEqual(self.claims, [False])
        self.assertNotIn("retail_reason", payload)
        self._assert_fifo_left()
        self.daemon.assert_untouched(self)

    @slow_test
    async def test_queue_that_runs_out_names_the_retail_and_claims_nothing(self) -> None:
        self.daemon.probe = _RETAIL

        payload = await self._run(on_busy="queue", wait_for_box_s=0.3)

        self.assertEqual(payload["status"], "failed")
        # Today's answer for a wait that ran out, plus the two fields.
        self.assertEqual(payload["error_code"], "active_run_exists")
        self.assertEqual(payload["retail_reason"], "retail_present")
        self.assertEqual(payload["retail_processes"], _RETAIL_PROCESSES)
        self.assertIsNone(payload["run_id"])
        self.assertGreaterEqual(self.polls, 2)
        self.assertEqual(self.claims, [])
        self.assertEqual(self.launches, 0)
        self.assertNotIn("UsuarioFicticio", json.dumps(payload))
        self._assert_place_kept(payload)
        self.daemon.assert_untouched(self)

    @slow_test
    async def test_a_wait_that_runs_out_without_a_retail_has_no_new_fields(self) -> None:
        self.daemon.fixture.lifecycle.diag_probe = lambda: {
            "known": True,
            "processes": [{"pid": 9100, "name": "DayZDiag_x64.exe"}],
        }

        payload = await self._run(on_busy="queue", wait_for_box_s=0.2)

        self.assertEqual(payload["error_code"], "active_run_exists")
        self.assertNotIn("retail_reason", payload)
        self.assertNotIn("retail_processes", payload)
        self.assertEqual(self.launches, 0)

    @slow_test
    async def test_queue_waits_again_for_a_retail_that_opened_after_the_grant(self) -> None:
        # As for another occupant that takes the box during the build (3997):
        # back to the FIFO within the same budget, and no second build.
        self.answers = ["retail_present", "launched"]
        self.closes_after = 3

        payload = await self._run(on_busy="queue", wait_for_box_s=10.0, build=True)

        self.assertEqual(payload["status"], "succeeded")
        self.assertIs(payload["box_requeued"], True)
        self.assertEqual((self.launches, self.builds), (2, [True, False]))
        self.assertEqual(self.claims, [False, False])
        self.assertNotIn("retail_reason", payload)
        self._assert_fifo_left()
        self.daemon.assert_untouched(self)

    @slow_test
    async def test_however_often_the_retail_comes_back_one_build_is_enough(self) -> None:
        # The retry launches without build, so its own answer says it built
        # nothing. The call did, and clean would throw that build away.
        self.answers = ["retail_present", "retail_present", "retail_present", "launched"]
        self.closes_after = 2

        payload = await self._run(
            on_busy="queue", wait_for_box_s=10.0, build=True, clean=True
        )

        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(self.builds, [True, False, False, False])
        self.assertEqual(self.cleans, [True, False, False, False])
        self._assert_fifo_left()

    @slow_test
    async def test_a_retail_that_opens_before_the_claim_lands_keeps_the_turn_waiting(self) -> None:
        # The last read was free and the retail opened before the daemon got
        # the claim. It grants none, and the ticket keeps its place.
        self.opens_before_claims = 1
        self.closes_after = 3

        payload = await self._run(on_busy="queue", wait_for_box_s=10.0)

        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual([granted for granted, _ticket in self.granted], [False, True])
        self.assertEqual(len({ticket for _granted, ticket in self.granted}), 1)
        self.assertEqual(self.launches, 1)
        self.assertNotIn("box_requeued", payload)
        self._assert_fifo_left()
        self.daemon.assert_untouched(self)

    @slow_test
    async def test_an_attempt_that_may_have_left_a_run_is_answered_with_its_id(self) -> None:
        # Back in the FIFO the call would wait for its own server, and end
        # without the run_id that stops it.
        self.answers = ["server_left", "launched"]
        self.closes_after = 2

        payload = await self._run(on_busy="queue", wait_for_box_s=10.0)

        self.assertEqual(payload["error_code"], "retail_quarantine")
        self.assertEqual(payload["run_id"], RUN_ID)
        self.assertIs(payload["cleanup_degraded"], True)
        self.assertEqual(payload["retail_processes"], _RETAIL_PROCESSES)
        self.assertEqual(self.launches, 1)
        self.assertNotIn("box_requeued", payload)
        self._assert_fifo_left()

    @slow_test
    async def test_a_retail_that_opened_after_the_grant_and_stays_runs_the_wait_out(self) -> None:
        self.answers = ["retail_present"]

        payload = await self._run(on_busy="queue", wait_for_box_s=0.6)

        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["error_code"], "active_run_exists")
        self.assertEqual(payload["retail_reason"], "retail_present")
        self.assertEqual(payload["retail_processes"], _RETAIL_PROCESSES)
        self.assertIs(payload["box_requeued"], True)
        self.assertEqual((self.launches, self.claims), (1, [False]))
        self._assert_place_kept(payload)

    @slow_test
    async def test_a_named_refusal_that_waiting_cannot_end_is_answered_at_once(self) -> None:
        # Without queue, or with a probe that saw no retail: the box reads
        # free, so there is nothing to wait for.
        for reason, arguments in (
            ("retail_present", {}),
            ("probe_unknown", {"on_busy": "queue", "wait_for_box_s": 5.0}),
            ("no_probe", {"on_busy": "queue", "wait_for_box_s": 5.0}),
        ):
            with self.subTest(reason=reason, **arguments):
                self.daemon.probe = _FREE
                self.launches = 0
                self.answers = [reason]
                payload = await self._run(**arguments)
                self.assertEqual(payload["error_code"], "retail_quarantine")
                self.assertEqual(payload["retail_reason"], reason)
                self.assertEqual(payload["remediation"], "the fixed text")
                self.assertEqual(self.launches, 1)
                self.assertNotIn("box_requeued", payload)
                self._assert_fifo_left()

    @slow_test
    async def test_a_probe_that_shows_no_retail_never_keeps_a_turn_back(self) -> None:
        # A machine whose probe is broken or missing would wait for ever.
        def broken() -> dict[str, object]:
            raise OSError("toolhelp failed")

        for label, probe in (
            ("unknown", lambda: {"known": False, "processes": []}),
            ("error", broken),
            ("malformed", lambda: {"known": True, "processes": "x"}),
            ("no probe", None),
        ):
            with self.subTest(label):
                self.setUp()
                self.daemon.state.retail_probe = probe
                payload = await self._run(on_busy="queue", wait_for_box_s=5.0)
                self.assertEqual(payload["status"], "succeeded")
                self.assertEqual([granted for granted, _ticket in self.granted], [True])
                self.assertEqual(self.launches, 1)
                self._assert_fifo_left()

    @slow_test
    async def test_queue_without_a_retail_claims_and_launches_as_before(self) -> None:
        payload = await self._run(on_busy="queue", wait_for_box_s=5.0)

        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual((self.launches, self.claims), (1, [False]))
        self._assert_fifo_left()

    @slow_test
    async def test_without_queue_the_answer_is_named_at_once(self) -> None:
        # End to end: the tool, the real execute_dayz_test_run, the sealed
        # worker and the daemon.
        self.daemon.probe = _RETAIL
        caller = self.runtime.identity

        def control_request(path: str, body: dict[str, object], _timeout_s: float) -> dict[str, object]:
            status, answer = _reply(self.daemon.state, *path.strip("/").split("/", 1), body)
            self.assertIn(status, (200, 202), answer)
            return answer

        self.runtime._control._request_once = control_request  # type: ignore[method-assign]

        async def launch(raw_request: bytes, **kwargs: object) -> int:
            # The transaction takes the lease for the worker, through the
            # client's own control, and releases it.
            acquired = await self.runtime.session_acquire_wait("dayz-test")
            self.assertEqual(acquired["status"], "active", acquired)
            self.daemon.token = acquired["lease_token"]
            real = self.daemon.lifecycle
            self.daemon.lifecycle = (  # type: ignore[method-assign]
                lambda action, client=caller, **body: real(action, client, **body)
            )
            try:
                return await self.call.launch(raw_request, **kwargs)
            finally:
                self.daemon.lifecycle = real  # type: ignore[method-assign]
                await self.runtime.session_release(acquired["lease_token"])

        active = self.call.patches(launch)
        for item in active:
            item.start()
        started = time.monotonic()
        try:
            payload = await self._tool(
                "dayz_test_run",
                {
                    "project": "ExampleMod",
                    "mode": "server",
                    "extra_mods": ["@DayZ_MCP"],
                },
            )
        finally:
            for item in reversed(active):
                item.stop()

        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["error_code"], "retail_quarantine")
        self.assertEqual(payload["retail_reason"], "retail_present")
        self.assertEqual(payload["retail_processes"], _RETAIL_PROCESSES)
        self.assertIn('on_busy="queue"', payload["remediation"])
        self.assertEqual((self.polls, self.claims), (0, []))
        self.assertEqual(self.daemon.fixture.launcher.calls, [])
        self.daemon.assert_untouched(self)


_VOLATILE = {"age_s", "waiting_s", "claimed_s", "last_activity_age_s", "use_age_s"}


def _stable_box(value: object) -> object:
    """The box without clocks, so two readings of the same state compare."""
    if isinstance(value, dict):
        return {
            key: ("<clock>" if key in _VOLATILE and item is not None else _stable_box(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_stable_box(item) for item in value]
    return value


# Captured on origin/main 3ba64cb7 with the same fixtures.
_GOLDEN_OTHER_CAUSE: dict[str, object] = {'artifacts_paths': ['P:\\ExampleMod_Suite\\_server\\profiles'],
 'bridge_ready': None,
 'build_completed': False,
 'build_errors': None,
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
 'error_code': 'worker_failed',
 'focus': {'mode': 'keep', 'set': False},
 'lid_closed': None,
 'mode': 'server',
 'mod_fingerprints': None,
 'phase': 'executing',
 'process_alive': None,
 'project': 'ExampleMod',
 'reason': None,
 'remediation': None,
 'run_id': None,
 'server_alive': None,
 'server_boot': None,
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
_GOLDEN_BOX: dict[str, dict[str, object]] = {'foreign': {'foreign': [{'mods': [], 'port': None, 'profiles': None}],
             'foreign_ports': [],
             'foreign_ports_all': [],
             'foreign_ports_meta': {'count': 0,
                                    'count_all': 0,
                                    'dayz_related': 0,
                                    'kind': 'os_socket_table_ignored_for_occupancy'},
             'occupied': True,
             'port_scan_known': True,
             'port_scan_reason': None,
             'ports_in_use': [],
             'queue': [],
             'runs': [],
             'scan_known': True,
             'stuck': [],
              'stuck_closed': []},
 'free': {'foreign': [],
          'foreign_ports': [],
          'foreign_ports_all': [],
          'foreign_ports_meta': {'count': 0,
                                 'count_all': 0,
                                 'dayz_related': 0,
                                 'kind': 'os_socket_table_ignored_for_occupancy'},
          'occupied': False,
          'port_scan_known': True,
          'port_scan_reason': None,
          'ports_in_use': [],
          'queue': [],
          'runs': [],
          'scan_known': True,
           'stuck': [],
           'stuck_closed': []},
 'running': {'foreign': [],
             'foreign_ports': [],
             'foreign_ports_all': [],
             'foreign_ports_meta': {'count': 0,
                                    'count_all': 0,
                                    'dayz_related': 0,
                                    'kind': 'os_socket_table_ignored_for_occupancy'},
             'occupied': True,
             'port_scan_known': True,
             'port_scan_reason': None,
             'ports_in_use': [],
             'queue': [],
             'runs': [{'activity_state': 'unknown',
                       'age_s': '<clock>',
                       'daemon_generation_at_launch': None,
                       'daemon_generation_current': '',
                       'generation_changed': None,
                       'human_input_age_s': None,
                       'idle_s': None,
                       'label': 'red',
                       'last_activity_age_s': None,
                       'launched_by': {'platform': 'codex',
                                       'session': 'same-session',
                                       'started_at_utc': '2026-07-15T00:00:00Z',
                                       'task_label': 'task7-red'},
                       'mod': '@SameMod',
                       'owner_session': 'same-session',
                       'retry_at_utc': None,
                       'run_id': 'existing',
                       'state': 'RUNNING',
                       'use_detail': None,
                       'use_reason': None,
                       'use_state': 'agent'}],
             'scan_known': True,
             'stuck': [],
              'stuck_closed': []},
 'scan_unknown': {'foreign': [],
                  'foreign_ports': [],
                  'foreign_ports_all': [],
                  'foreign_ports_meta': {'count': 0,
                                         'count_all': 0,
                                         'dayz_related': 0,
                                         'kind': 'os_socket_table_ignored_for_occupancy'},
                  'occupied': True,
                  'port_scan_known': True,
                  'port_scan_reason': None,
                  'ports_in_use': [],
                  'queue': [],
                  'runs': [],
                  'scan_known': False,
                   'stuck': [],
                   'stuck_closed': []},
 'waiting': {'foreign': [],
             'foreign_ports': [],
             'foreign_ports_all': [],
             'foreign_ports_meta': {'count': 0,
                                    'count_all': 0,
                                    'dayz_related': 0,
                                    'kind': 'os_socket_table_ignored_for_occupancy'},
             'occupied': False,
             'port_scan_known': True,
             'port_scan_reason': None,
             'ports_in_use': [],
             'queue': [{'holder': 'other-sessio',
                        'instance': 'dayz-mcp',
                        'priority': 'normal',
                        'purpose': 'box_wait',
                        'session': 'other-sessio',
                        'waiting_s': '<clock>'}],
             'runs': [],
             'scan_known': True,
             'stuck': [],
              'stuck_closed': []}}


if __name__ == "__main__":
    unittest.main()
