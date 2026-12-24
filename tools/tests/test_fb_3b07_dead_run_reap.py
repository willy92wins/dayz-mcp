"""fb-20261212-123521-3b07: a run with no live process stays RUNNING_IDLE.

Two refusals keep the box occupied after the ticket's run lost every process:

A. The stop path. ``dayz_test_stop`` adopts the run first; when the adopt
   answers ``run_processes_gone`` the worker read that refusal as "the run is
   already stopped" and answered success without retiring the durable record,
   so ``session_status`` went on listing it RUNNING_IDLE and every session saw
   ``available_for.adopt`` over a run nobody could adopt. The worker now
   retires the record (reap) and answers success only on EXITED.

   The reaper's own refusal in this state is *pinned here, not changed*: while
   an unattributable ``CrashReporter.exe`` row lives, the crash-reporter gate
   of inbox 7417 keeps the run (a name-only row it denies still holds a
   retirement, which is that contract's fail-closed choice). The tests below
   record the boundary the ticket's daemon could not cross on its own.

B. The documented client extension. ``mode=client`` with the caller's own
   released RUNNING_IDLE run replaces only the client, but every refusal over
   that row was published as ``takeover_required``, which names an eviction
   the caller does not need and hides why the extension did not apply.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import (
    box_occupancy,
    dayz_test_tool,
    dayz_test_worker,
    native_broker_protocol,
    server,
)
from dayz_mcp.native_process_guard import identity_hashes
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.server import ServerConfig, build_app
from dayz_mcp.session_coordination import SessionCoordinator
from tests.client_helpers import _fixture_client_runtime
from tests.dayz_test_worker_helpers import _Broker, run_worker
from tests.lifecycle_helpers import stamp_launcher
from tests.mcp_helpers import _content_json
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate
from tests._tiers import slow_test


# --------------------------------------------------------------------------
# A, first half: the stop path of a run whose processes are all gone.
# --------------------------------------------------------------------------

_KILL_RUN_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


class _AdoptGoneBroker(_Broker):
    """The daemon's answer to an adopt of a run with no live owned process."""

    def __init__(self, *, reap=None, status=None) -> None:
        super().__init__()
        self.reap_answer = reap
        self.status_answer = status

    async def invoke(self, frame: bytes) -> dict[str, object]:
        request = native_broker_protocol.decode_request(frame)
        self.requests.append(request)
        command = request.payload.get("command")
        if command == "adopt":
            return {
                "ok": False,
                "error": "run_processes_gone",
                "run_id": _KILL_RUN_ID,
            }
        if command == "reap":
            return self.reap_answer or {
                "ok": True,
                "state": "EXITED",
                "run_id": _KILL_RUN_ID,
            }
        if command == "status":
            return self.status_answer or {"runs": []}
        if command == "stop":
            return {"ok": True, "state": "EXITED", "run_id": _KILL_RUN_ID}
        return {"ok": True}

    def commands(self) -> list[object]:
        return [request.payload.get("command") for request in self.requests]


def _kill_request() -> bytes:
    return json.dumps(
        {
            "version": 1,
            "dev_root": "P:\\ExampleMod_Suite",
            "mod": "ExampleMod",
            "mode": "offline",
            "kill": True,
            "run_id": _KILL_RUN_ID,
        }
    ).encode("utf-8")


def _run_kill(broker: _AdoptGoneBroker) -> dayz_test_worker.WorkerResult:
    return run_worker(_kill_request(), broker)


class StopOfADeadRunTest(unittest.TestCase):
    def test_stop_retires_the_record_the_adopt_could_not_take(self) -> None:
        broker = _AdoptGoneBroker()
        result = _run_kill(broker)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.run_id, _KILL_RUN_ID)
        self.assertEqual(broker.commands(), ["adopt", "reap"])

    def test_stop_refuses_success_when_the_reap_cannot_retire_the_run(self) -> None:
        broker = _AdoptGoneBroker(
            reap={"ok": False, "error": "run_not_reapable", "run_id": _KILL_RUN_ID},
            status={
                "runs": [
                    {
                        "run_id": _KILL_RUN_ID,
                        "state": "RUNNING_IDLE",
                        "processes": [{"pid": 57116, "role": "server"}],
                    }
                ]
            },
        )
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            _run_kill(broker)
        self.assertEqual(caught.exception.code, "run_stop_failed")
        self.assertTrue(caught.exception.cleanup_degraded)
        self.assertEqual(caught.exception.run_id, _KILL_RUN_ID)

    def test_a_transient_row_with_no_processes_is_not_a_finished_stop(self) -> None:
        """The row still occupies the box: RUNNING_IDLE with no process is not
        the retirement this call has to prove."""

        broker = _AdoptGoneBroker(
            reap={"ok": False, "error": "run_not_reapable", "run_id": _KILL_RUN_ID},
            status={
                "runs": [
                    {
                        "run_id": _KILL_RUN_ID,
                        "state": "RUNNING_IDLE",
                        "processes": [],
                    }
                ]
            },
        )
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            _run_kill(broker)
        self.assertEqual(caught.exception.code, "run_stop_failed")


# --------------------------------------------------------------------------
# A, second half: the reaper and a CrashReporter.exe row it denied.
# --------------------------------------------------------------------------

_RUN_ID = "run-0a281366"
_GONE = {"error": "process_not_found", "exit_code": 4}


class _Anchors:
    def __init__(self) -> None:
        self.opened: list[int] = []
        self.closed: list[object] = []

    def open(self, pid: int) -> object:
        self.opened.append(pid)
        return object()

    def close(self, token: object) -> None:
        self.closed.append(token)


class ReaperUnattributedReporterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in (
            "DayZDiag_x64.exe",
            "DayZ_BE.exe",
            "DayZ_x64.exe",
            "DayZServer_x64.exe",
            "CrashReporter.exe",
        ):
            (self.game / name).write_bytes(b"")
        reporter = str(self.game / "CrashReporter.exe")
        self.reporter_hash = identity_hashes(reporter, [reporter])[
            "executable_sha256"
        ]
        paths = RuntimePaths(
            self.root / "runtime",
            self.root / "runtime" / "audit",
            self.root / "runtime" / "coordination.json",
            self.root / "runtime" / "runs.json",
        )
        self.audit = AuditSink()
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=self.audit,
        )
        status, acquired = self.coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(status, 200)
        self.token_a = acquired["lease_token"]
        self.store = RunManifestStore(paths)
        self.guard = FakeGuard()
        self.anchors = _Anchors()
        self.child_rows: list[dict[str, object]] = []
        self.child_known = True
        self.server = process(57116, "server")
        self.record = RunRecord(
            _RUN_ID,
            None,
            None,
            "RUNNING_IDLE",
            "same",
            "@SameMod",
            "profiles",
            "mission",
            [self.server],
        )
        self.store.add(self.record)
        # Every process this run registered is verified dead by pid and start
        # time: the ticket's run has no live process and no DayZDiag of its own.
        self.guard.snapshots[self.server.pid] = dict(_GONE)
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=self.game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
            child_probe=lambda: {
                "known": self.child_known,
                "processes": list(self.child_rows),
            },
            parent_anchor=(self.anchors.open, self.anchors.close),
        )
        stamp_launcher(self.lifecycle, _RUN_ID, IDENTITY_A)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _reporter_snapshot(self, pid: int, created: str) -> dict[str, object]:
        return {
            "pid": pid,
            "creation_time_utc": created,
            "executable_sha256": self.reporter_hash,
            "command_line_sha256": "c" * 64,
            "identity_scheme": "psutil-argv-v2",
            "identity_complete": True,
        }

    def _an_unattributed_reporter(self) -> None:
        # The crash reporter of a crashed DayZ: its parent (this run's server)
        # is already gone, so no anchor was ever taken and the row cannot be
        # attributed to the run. The ticket's box looked exactly like this.
        self.child_rows = [
            {"pid": 40784, "ppid": self.server.pid, "name": "CrashReporter.exe"}
        ]
        self.guard.snapshots[40784] = self._reporter_snapshot(
            40784, "2026-07-15T00:01:00.0000000Z"
        )

    def _state(self) -> str:
        record = self.store.get(_RUN_ID)
        assert record is not None
        return record.state

    def test_the_reaper_holds_the_run_while_an_unattributed_reporter_lives(self) -> None:
        """Pinned, not fixed: the crash-reporter gate of inbox 7417 holds it.

        A row whose parent is gone and was never anchored is denied (it is not
        registered and never killed), and the denial keeps the retirement too.
        That is the fail-closed half the 3b07 brief protects; the ticket's run
        cannot leave this state through the daemon's own periodic pass.
        """

        self._an_unattributed_reporter()

        self.assertEqual(self.lifecycle.reap_dead_runs(), [])

        self.assertEqual(self._state(), "RUNNING_IDLE")
        events = [event.get("event") for event in self.audit.events]
        self.assertIn("crash_reporter_parent_unverified", events)
        self.assertNotIn("run_reaped", events)

    def test_the_agent_reap_refuses_the_same_run(self) -> None:
        """The operator's reap refuses with the same reason (no silent pass)."""

        self._an_unattributed_reporter()

        result = self.lifecycle.reap_dead_run(IDENTITY_A, self.token_a, _RUN_ID)

        self.assertEqual(result.get("error"), "run_not_reapable")
        self.assertEqual(self._state(), "RUNNING_IDLE")

    def test_an_unknown_crash_reporter_scan_still_holds_the_run(self) -> None:
        self.child_known = False
        self.assertEqual(self.lifecycle.reap_dead_runs(), [])
        self.assertEqual(self._state(), "RUNNING_IDLE")

    def test_an_attributable_reporter_is_registered_and_holds_the_run(self) -> None:
        # A reporter that can be attributed is a live process of the run: the
        # reaper registers it and does not retire behind its back.
        self.guard.snapshots[self.server.pid] = snapshot(self.server)
        self.guard.snapshots[40784] = self._reporter_snapshot(
            40784, "2026-07-15T00:01:00.0000000Z"
        )
        self.child_rows = [
            {"pid": 40784, "ppid": self.server.pid, "name": "CrashReporter.exe"}
        ]

        self.assertEqual(self.lifecycle.reap_dead_runs(), [])

        stored = self.store.get(_RUN_ID)
        assert stored is not None
        self.assertEqual(stored.state, "RUNNING_IDLE")
        self.assertIn("crash_reporter", [item.role for item in stored.processes])


# --------------------------------------------------------------------------
# B: the refusal over the caller's own released run.
# --------------------------------------------------------------------------

_EXTENSION_RUN_ID = "0a281366-0000-4000-8000-000000000000"
_SESSION = "sess-3b07-owner"


def _released_box(caller_session: str = _SESSION) -> dict[str, object]:
    return {
        "occupied": True,
        "scan_known": True,
        "port_scan_known": True,
        "foreign": [],
        "ports_in_use": [],
        "queue": [],
        "runs": [
            {
                "run_id": _EXTENSION_RUN_ID,
                "state": "RUNNING_IDLE",
                "mod": "@ExampleMod",
                "label": "@ExampleMod server",
                "owner_session": None,
                "use_state": "idle",
                "use_reason": None,
                "idle_s": 12.0,
                "age_s": 900.0,
                "launched_by": {"session": caller_session},
            }
        ],
    }


class ClientExtensionRefusalTest(unittest.TestCase):
    def test_the_documented_exception_is_recognised_on_the_released_row(self) -> None:
        row = server._explicit_client_extension_row(
            _released_box(),
            mode="client",
            run_id=_EXTENSION_RUN_ID,
            project="ExampleMod",
            caller_session=_SESSION,
        )
        self.assertIsNotNone(row)

    def test_a_refusal_over_the_callers_own_released_run_is_not_takeover_required(self) -> None:
        box = _released_box()
        row = server._explicit_client_extension_row(
            box,
            mode="client",
            run_id=_EXTENSION_RUN_ID,
            project="ExampleMod",
            caller_session=_SESSION,
        )
        payload = box_occupancy._enrich_active_run_result(
            {"status": "failed", "error_code": "active_run_exists"},
            box,
            caller_session=_SESSION,
            client_extension_row=row,
        )
        self.assertNotEqual(payload.get("error_code"), box_occupancy.TAKEOVER_REQUIRED)
        self.assertEqual(payload.get("error_code"), "run_not_extensible")
        self.assertEqual(payload.get("run_not_extensible_cause"), "released_run")
        hint = str(payload.get("hint"))
        # The remedy this call has is its own: it adopts the run and takes its
        # own lease. Adopting first with session_acquire_wait holds a lease and
        # the next call is refused as session_transition_conflict (3b07 item 2),
        # so the hint must send the caller to dayz_test_stop, not there.
        self.assertIn("dayz_test_stop", hint)
        self.assertIn("do not adopt the run first", hint)

    def test_a_fresh_launch_over_the_same_row_is_still_takeover_required(self) -> None:
        box = _released_box()
        payload = box_occupancy._enrich_active_run_result(
            {"status": "failed", "error_code": "active_run_exists"},
            box,
            caller_session=_SESSION,
        )
        self.assertEqual(payload.get("error_code"), box_occupancy.TAKEOVER_REQUIRED)


class ClientExtensionWorkerTest(unittest.TestCase):
    """The adopt the extension needs, refused because the run has no process.

    mode=client with a run_id adopts the run before it starts the client. A run
    whose every process is verified dead answers run_processes_gone, and the
    worker used to collapse that to worker_failed: the caller got an opaque
    code and no remedy (3b07 item 2).
    """

    def test_a_client_extension_of_a_dead_run_is_not_worker_failed(self) -> None:
        broker = _AdoptGoneBroker()
        request = json.dumps(
            {
                "version": 1,
                "dev_root": "P:\\ExampleMod_Suite",
                "mod": "ExampleMod",
                "mode": "client",
                "run_id": _KILL_RUN_ID,
            }
        ).encode("utf-8")
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            run_worker(request, broker)
        self.assertEqual(caught.exception.code, "run_not_adoptable")
        # This call created no run, so it carries no run_id; the attempted one
        # rides attempt_run_id for correlation (as the stop paths already do).
        self.assertIsNone(caught.exception.run_id)
        self.assertEqual(caught.exception.attempt_run_id, _KILL_RUN_ID)
        self.assertEqual(broker.commands(), ["adopt"])
        # The sealed launcher serialises that exception into the terminal the
        # tool reads back; the code has to survive that boundary, and the
        # terminal has to stay valid (no run_id without cleanup_degraded).
        terminal = json.dumps(
            {
                "attempt_run_id": caught.exception.attempt_run_id,
                "cleanup_degraded": caught.exception.cleanup_degraded,
                "error_code": caught.exception.code,
                "exit_code": 2,
                "ok": False,
                "run_id": caught.exception.run_id,
            },
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        parsed = dayz_test_tool.parse_worker_terminal(terminal, b"", 2)
        self.assertEqual(parsed.error_code, "run_not_adoptable")
        self.assertFalse(parsed.ok)


class ClientExtensionAnswerTest(unittest.IsolatedAsyncioTestCase):
    """The answer dayz_test_run publishes for that refusal (real tool).

    The extension over the caller's own released row is exempt from the box
    refusals, so the daemon's refusal arrives as a failed execute. It must be
    published as the documented run_not_extensible with a remedy the caller can
    take, not as an opaque code and not as takeover_required.
    """

    def _config(self) -> ServerConfig:
        return ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            auto_spawn_daemon=False,
            log_sink=lambda _message: None,
        )

    async def _refusal(self, result: dict, *, box_builder=None) -> dict[str, object]:
        config = self._config()
        runtime = _fixture_client_runtime(config)
        session = runtime.identity.session_id
        box = (box_builder or _released_box)(session)

        async def session_status() -> dict[str, object]:
            return {"box": box}

        async def execute(_client: object, **_kwargs: object) -> dict[str, object]:
            # The real execute_dayz_test_run returns a failed result dict; it
            # does not raise for a launch failure (round 2 of the review).
            return result

        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _built = build_app(config)
        with (
            patch.object(
                runtime, "session_status", new=AsyncMock(side_effect=session_status)
            ),
            patch.object(
                runtime,
                "session_box_status",
                new=AsyncMock(side_effect=session_status),
            ),
            patch.object(server.dayz_test_tool, "execute_dayz_test_run", execute),
        ):
            return _content_json(
                await app.call_tool(
                    "dayz_test_run",
                    {
                        "project": "ExampleMod",
                        "mode": "client",
                        "run_id": _EXTENSION_RUN_ID,
                        "takeover": False,
                        "on_busy": "fail",
                        "wait_for_box_s": 0.0,
                    },
                )
            )

    @slow_test
    async def test_a_dead_run_adopt_refusal_names_what_the_caller_can_do(self) -> None:
        payload = await self._refusal(
            {
                "status": "failed",
                "error_code": "run_not_adoptable",
                "run_id": None,
                "phase": "executing",
            }
        )
        self.assertEqual(payload.get("error_code"), "run_not_extensible")
        self.assertEqual(payload.get("run_not_extensible_cause"), "released_run")
        hint = str(payload.get("hint"))
        self.assertIn("dayz_test_stop", hint)
        self.assertIn("do not adopt the run first", hint)

    @slow_test
    async def test_a_blocker_before_the_box_read_keeps_its_own_reason(self) -> None:
        def foreign(session: str) -> dict[str, object]:
            box = _released_box(session)
            box["foreign"] = [{"mods": ["@Foreign"], "port": 2302}]
            return box

        payload = await self._refusal(
            {
                "status": "failed",
                "error_code": "active_run_exists",
                "run_id": None,
            },
            box_builder=foreign,
        )
        self.assertEqual(payload.get("error_code"), "takeover_required")

    @slow_test
    async def test_a_run_not_adoptable_outside_the_extension_keeps_its_code(self) -> None:
        """Only the recognised extension row is renamed (no widening)."""

        def free_box(_session: str) -> dict[str, object]:
            return {
                "occupied": False,
                "scan_known": True,
                "port_scan_known": True,
                "foreign": [],
                "ports_in_use": [],
                "queue": [],
                "runs": [],
            }

        payload = await self._refusal(
            {
                "status": "failed",
                "error_code": "run_not_adoptable",
                "run_id": None,
            },
            box_builder=free_box,
        )
        self.assertEqual(payload.get("error_code"), "run_not_adoptable")
        self.assertNotIn("run_not_extensible_cause", payload)


class ClientExtensionDescriptionTest(unittest.IsolatedAsyncioTestCase):
    @slow_test
    async def test_the_description_names_the_adoption_the_extension_needs(self) -> None:
        app, _runtime = build_app(
            ServerConfig(key="k", port=0, log_sink=lambda _m: None)
        )
        tools = {tool.name: tool for tool in await app.list_tools()}
        description = tools["dayz_test_run"].description or ""
        start = description.index("Abandoned, or the session that launched it")
        paragraph = description[start : description.index("port_scan_unknown means")]
        # No impossible remedy: acquiring the lease first is refused
        # (session_transition_conflict), so it is named only as what not to do.
        self.assertNotIn("names session_acquire_wait", paragraph)
        self.assertIn("session_transition_conflict", paragraph)
        self.assertIn("run_not_extensible", paragraph)
        self.assertIn("dayz_test_stop", paragraph)
        self.assertIn("RUNNING_IDLE", paragraph)


if __name__ == "__main__":
    unittest.main()
