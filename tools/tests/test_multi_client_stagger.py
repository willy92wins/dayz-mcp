"""PR #537: staggered client launch for mode=multi.

All clients of a multi run share one Steam account. Spawning them at once puts
every login in the server queue in the same millisecond and the server kicks
all but one (kick 179). The worker waits, before launching client K (K >= 2),
until the server has recorded the connection of client K-1, bounded by that
client's own deadline, and fails with client_connect_timeout when the bound
runs out.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import (
    dayz_test_readiness,
    dayz_test_request,
    dayz_test_worker,
    native_broker_protocol,
)
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator

from tests import dayz_test_worker_helpers as worker_helpers
from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _Broker, _raw, run_worker
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate

_CONNECT_LINE = b"[DayZ_MCP] godmode on=1 uid=76561198000000000 reason=connect\n"
IDENTITY_A = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "A", "owner")
LC_RUN_ID = "12345678-1234-4234-8234-1234567890ab"


def _stdin_of(frame: bytes) -> bytes:
    return native_broker_protocol.decode_request(frame).stdin


class _RecordingBroker(_Broker):
    """Shared broker that records spawn order as ("spawn", role) events."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, str]] = []

    async def invoke(self, frame: bytes) -> dict[str, object]:
        stdin = _stdin_of(frame)
        payload = json.loads(stdin) if stdin else {}
        if payload.get("start_phase") != "reserve":
            role = payload.get("role")
            if isinstance(role, str):
                self.events.append(("spawn", role))
        return await super().invoke(frame)


class _SlowStartBroker(_RecordingBroker):
    """Delays the broker's answer to a start of the given roles."""

    def __init__(self, delays: dict[str, float]) -> None:
        super().__init__()
        self.delays = delays

    async def invoke(self, frame: bytes) -> dict[str, object]:
        stdin = _stdin_of(frame)
        payload = json.loads(stdin) if stdin else {}
        role = payload.get("role")
        if payload.get("start_phase") != "reserve" and role in self.delays:
            await asyncio.sleep(self.delays[role])
        return await super().invoke(frame)


def _run(
    raw: bytes,
    broker: _Broker,
    *,
    policy: dayz_test_request.RequestProjectPolicy = POLICY,
    runtime: dayz_test_worker.WorkerRuntimePolicy = RUNTIME,
    connect_probe=None,
    cancel_event: asyncio.Event | None = None,
    readiness_probe=None,
    pause_s: float = 0.0,
    poll_s: float = 0.02,
) -> dayz_test_worker.WorkerResult:
    parsed = dayz_test_request.parse_dayz_test_request(raw, policies=(policy,))
    ids = iter(
        (
            "12345678-1234-4234-8234-1234567890ab",
            "87654321-4321-4321-8321-ba0987654321",
            "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        )
    )

    async def readiness(_run_id: str, _port: int, _timeout: int):
        return dayz_test_readiness.ReadinessResult(ready=True, error_code=None)

    kwargs: dict[str, object] = {
        "request_sha256": parsed.sha256,
        "request_policies": (policy,),
        "runtime_policy": runtime,
        "broker": broker,
        "id_fn": lambda: next(ids),
        "readiness_probe": readiness if readiness_probe is None else readiness_probe,
        "has_binarizable_assets": lambda _source: True,
    }
    if cancel_event is not None:
        kwargs["cancel_event"] = cancel_event
    if connect_probe is not None:
        kwargs["client_connect_probe"] = connect_probe
    kwargs["client_connect_pause_s"] = pause_s
    kwargs["client_connect_poll_s"] = poll_s
    return asyncio.run(
        dayz_test_worker.execute_dayz_test_worker(
            parsed.canonical_bytes, **kwargs  # type: ignore[arg-type]
        )
    )


def _multi_raw(policy: dayz_test_request.RequestProjectPolicy, **overrides: object) -> bytes:
    value: dict[str, object] = {
        "version": 5,
        "dev_root": policy.dev_root,
        "mod": policy.mod,
        "mode": "multi",
    }
    value.update(overrides)
    return json.dumps(value).encode("utf-8")


def _temp_policy() -> tuple[TemporaryDirectory, dayz_test_request.RequestProjectPolicy, dayz_test_worker.WorkerRuntimePolicy]:
    holder = TemporaryDirectory()
    policy = replace(POLICY, dev_root=holder.name)
    runtime = replace(RUNTIME, dev_root=holder.name)
    return holder, policy, runtime


class StaggeredMultiClientTest(unittest.TestCase):
    def test_clients_spawn_only_after_previous_connection(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        connected: list[str] = []

        def probe(_profiles: str) -> int:
            # Register the connection of the client whose spawn was the last
            # event not yet answered by the server.
            spawned = [role for kind, role in broker.events if kind == "spawn" and role.startswith("client")]
            if spawned and spawned[-1] not in connected:
                connected.append(spawned[-1])
                broker.events.append(("connected", spawned[-1]))
            return len(connected)

        result = _run(
            _multi_raw(policy, clients=3, server_wait_s=30),
            broker,
            policy=policy,
            runtime=runtime,
            connect_probe=probe,
        )

        self.assertEqual(result.exit_code, 0)
        spawns = [role for kind, role in broker.events if kind == "spawn"]
        self.assertEqual(spawns, ["server", "client", "client2", "client3"])
        order = broker.events
        self.assertLess(
            order.index(("connected", "client")),
            order.index(("spawn", "client2")),
        )
        self.assertLess(
            order.index(("connected", "client2")),
            order.index(("spawn", "client3")),
        )

    def test_default_reader_waits_for_server_script_log(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        profiles = Path(holder.name, "_server", "profiles")

        async def write_later() -> None:
            await asyncio.sleep(0.05)
            profiles.mkdir(parents=True, exist_ok=True)
            with open(profiles / "script.log", "ab") as handle:
                handle.write(_CONNECT_LINE)
            broker.events.append(("connected", "client"))

        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            result = await original(frame)
            stdin = _stdin_of(frame)
            payload = json.loads(stdin) if stdin else {}
            if payload.get("role") == "client" and payload.get("start_phase") != "reserve":
                asyncio.get_running_loop().create_task(write_later())
            return result

        broker.invoke = invoke  # type: ignore[method-assign]
        result = _run(
            _multi_raw(policy, clients=2, server_wait_s=10),
            broker,
            policy=policy,
            runtime=runtime,
        )

        self.assertEqual(result.exit_code, 0)
        self.assertLess(
            broker.events.index(("connected", "client")),
            broker.events.index(("spawn", "client2")),
        )

    def test_readiness_near_server_wait_does_not_starve_the_client_wait(self) -> None:
        # Reviewer R1 repro: readiness eats 85% of server_wait_s=1 and
        # _start(client) takes 0.25 s; the client connects 50 ms after it.
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _SlowStartBroker({"client": 0.25})
        profiles = Path(holder.name, "_server", "profiles")

        async def slow_readiness(_run_id: str, _port: int, _timeout: int):
            await asyncio.sleep(0.85)
            return dayz_test_readiness.ReadinessResult(ready=True, error_code=None)

        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            result = await original(frame)
            stdin = _stdin_of(frame)
            payload = json.loads(stdin) if stdin else {}
            if payload.get("role") == "client" and payload.get("start_phase") != "reserve":
                async def connect_later() -> None:
                    await asyncio.sleep(0.05)
                    profiles.mkdir(parents=True, exist_ok=True)
                    with open(profiles / "script.log", "ab") as handle:
                        handle.write(_CONNECT_LINE)
                asyncio.get_running_loop().create_task(connect_later())
            return result

        broker.invoke = invoke  # type: ignore[method-assign]
        result = _run(
            _multi_raw(policy, clients=2, server_wait_s=1),
            broker,
            policy=policy,
            runtime=runtime,
            readiness_probe=slow_readiness,
        )

        self.assertEqual(result.exit_code, 0)
        spawns = [role for kind, role in broker.events if kind == "spawn"]
        self.assertEqual(spawns, ["server", "client", "client2"])

    def test_three_clients_each_get_their_own_wait_quota(self) -> None:
        # Three clients, each connecting 0.6 s after its spawn: every step is
        # well inside server_wait_s=1 (and the 60 s cap) on its own, but the
        # sum exceeds 1 s, so a shared budget would starve client3.
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        spawned_at: dict[str, float] = {}
        connected: list[str] = []

        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            stdin = _stdin_of(frame)
            payload = json.loads(stdin) if stdin else {}
            role = payload.get("role")
            result = await original(frame)
            if payload.get("start_phase") != "reserve" and isinstance(role, str):
                spawned_at.setdefault(role, asyncio.get_running_loop().time())
            return result

        broker.invoke = invoke  # type: ignore[method-assign]

        def probe(_profiles: str) -> int:
            now = asyncio.get_running_loop().time()
            for role, at in list(spawned_at.items()):
                if (
                    role.startswith("client")
                    and role not in connected
                    and now - at >= 0.6
                ):
                    connected.append(role)
                    broker.events.append(("connected", role))
            return len(connected)

        result = _run(
            _multi_raw(policy, clients=3, server_wait_s=1),
            broker,
            policy=policy,
            runtime=runtime,
            connect_probe=probe,
        )

        self.assertEqual(result.exit_code, 0)
        spawns = [role for kind, role in broker.events if kind == "spawn"]
        self.assertEqual(spawns, ["server", "client", "client2", "client3"])
        for connected_role, next_role in (("client", "client2"), ("client2", "client3")):
            self.assertLess(
                broker.events.index(("connected", connected_role)),
                broker.events.index(("spawn", next_role)),
            )

    def test_timeout_fails_with_code_and_closes_run(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            _run(
                _multi_raw(policy, clients=2, server_wait_s=1),
                broker,
                policy=policy,
                runtime=runtime,
                connect_probe=lambda _profiles: 0,
            )

        self.assertEqual(caught.exception.code, "client_connect_timeout")
        self.assertIn("client_connect_timeout", dayz_test_worker.WORKER_ERROR_CODES)
        stops = [
            request.payload.get("run_id")
            for request in broker.requests
            if request.payload.get("command") == "stop"
        ]
        self.assertTrue(stops, "the timed-out attempt must close the run it created")
        self.assertNotIn(("spawn", "client2"), broker.events)

    def test_cancellation_during_wait_stops_the_run(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        cancel_event = asyncio.Event()
        calls = {"n": 0}

        def probe(_profiles: str) -> int:
            calls["n"] += 1
            if calls["n"] >= 2:
                cancel_event.set()
            return 0

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            _run(
                _multi_raw(policy, clients=2, server_wait_s=30),
                broker,
                policy=policy,
                runtime=runtime,
                connect_probe=probe,
                cancel_event=cancel_event,
            )

        self.assertEqual(caught.exception.code, "operation_cancelled")
        stops = [
            request.payload.get("run_id")
            for request in broker.requests
            if request.payload.get("command") == "stop"
        ]
        self.assertTrue(stops)
        self.assertNotIn(("spawn", "client2"), broker.events)

    def test_cancelling_during_the_pause_stops_promptly(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        cancel_event = asyncio.Event()
        scheduled = {"done": False}
        calls = {"n": 0}

        def probe(_profiles: str) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                return 0  # the baseline
            if not scheduled["done"]:
                scheduled["done"] = True
                asyncio.get_running_loop().call_later(0.05, cancel_event.set)
            return 1

        started = time.monotonic()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            _run(
                _multi_raw(policy, clients=2, server_wait_s=10),
                broker,
                policy=policy,
                runtime=runtime,
                connect_probe=probe,
                cancel_event=cancel_event,
                pause_s=1.0,
            )
        elapsed = time.monotonic() - started

        self.assertEqual(caught.exception.code, "operation_cancelled")
        self.assertLess(elapsed, 0.6, "cancellation must not wait out the whole pause")
        stops = [
            request.payload.get("run_id")
            for request in broker.requests
            if request.payload.get("command") == "stop"
        ]
        self.assertTrue(stops)
        self.assertNotIn(("spawn", "client2"), broker.events)

    def test_a_non_int_connect_baseline_is_refused(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        calls = {"n": 0}

        def probe(_profiles: str):
            calls["n"] += 1
            return True if calls["n"] == 1 else 0

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            _run(
                _multi_raw(policy, clients=2, server_wait_s=1),
                broker,
                policy=policy,
                runtime=runtime,
                connect_probe=probe,
            )

        self.assertEqual(caught.exception.code, "internal_failure")
        self.assertNotIn(("spawn", "client2"), broker.events)

    def test_single_client_mode_does_not_wait(self) -> None:
        broker = _RecordingBroker()
        calls: list[str] = []

        def probe(profiles: str) -> int:
            calls.append(profiles)
            return 0

        result = _run(
            _raw(mode="all", server_wait_s=1),
            broker,
            connect_probe=probe,
        )

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(calls, [])
        spawns = [role for kind, role in broker.events if kind == "spawn"]
        self.assertEqual(spawns, ["server", "client"])


class WorkerHelperSentinelTest(unittest.TestCase):
    def test_connect_probe_none_asks_run_worker_for_the_real_reader(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        broker = _RecordingBroker()
        with patch.object(worker_helpers, "POLICY", policy), patch.object(
            worker_helpers, "RUNTIME", runtime
        ):
            with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
                run_worker(
                    _multi_raw(policy, clients=2, server_wait_s=1),
                    broker,
                    connect_probe=None,
                    connect_poll_s=0.02,
                )

        self.assertEqual(caught.exception.code, "client_connect_timeout")
        self.assertNotIn(("spawn", "client2"), broker.events)

    def test_old_server_script_logs_do_not_count_before_the_run(self) -> None:
        holder, policy, runtime = _temp_policy()
        self.addCleanup(holder.cleanup)
        profiles = Path(holder.name, "_server", "profiles")
        profiles.mkdir(parents=True)
        (profiles / "script_2026-12-01_10-00-00.log").write_bytes(_CONNECT_LINE * 2)
        broker = _RecordingBroker()

        original = broker.invoke

        async def invoke(frame: bytes) -> dict[str, object]:
            result = await original(frame)
            stdin = _stdin_of(frame)
            payload = json.loads(stdin) if stdin else {}
            if payload.get("role") == "client" and payload.get("start_phase") != "reserve":
                async def connect_later() -> None:
                    await asyncio.sleep(0.05)
                    with open(profiles / "script_2026-12-17_16-00-00.log", "ab") as handle:
                        handle.write(_CONNECT_LINE)
                    broker.events.append(("connected", "client"))
                asyncio.get_running_loop().create_task(connect_later())
            return result

        broker.invoke = invoke  # type: ignore[method-assign]
        with patch.object(worker_helpers, "POLICY", policy), patch.object(
            worker_helpers, "RUNTIME", runtime
        ):
            result = run_worker(
                _multi_raw(policy, clients=2, server_wait_s=10),
                broker,
                connect_probe=None,
                connect_poll_s=0.02,
            )

        self.assertEqual(result.exit_code, 0)
        self.assertLess(
            broker.events.index(("connected", "client")),
            broker.events.index(("spawn", "client2")),
        )


class _RealStatusBroker:
    """Hands the wait the real ProcessLifecycle status for a real run."""

    def __init__(self, lifecycle: ProcessLifecycle, identity: ClientIdentity) -> None:
        self.lifecycle = lifecycle
        self.identity = identity
        self.status_calls = 0
        self.before_status = None

    async def invoke(self, frame: bytes) -> dict[str, object]:
        request = native_broker_protocol.decode_request(frame)
        if request.payload.get("command") == "status":
            if self.before_status is not None:
                self.before_status(self.status_calls)
            self.status_calls += 1
            return self.lifecycle.status(self.identity)
        return {"ok": True}


class RealLifecycleEarlyExitTest(unittest.TestCase):
    """P1 R1: the early exit must work against ProcessLifecycle.status()."""

    def _lifecycle(self, *records) -> tuple[ProcessLifecycle, FakeGuard]:
        holder = TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        game = root / "DayZ"
        game.mkdir()
        for name in ("DayZDiag_x64.exe", "DayZ_x64.exe"):
            (game / name).write_bytes(b"")
        paths = RuntimePaths(
            root / "runtime",
            root / "runtime" / "audit",
            root / "runtime" / "coordination.json",
            root / "runtime" / "runs.json",
        )
        audit = AuditSink()
        coordinator = SessionCoordinator(
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=audit,
        )
        acquired_status, _acquired = coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(acquired_status, 200)
        store = RunManifestStore(paths)
        guard = FakeGuard()
        lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=coordinator,
            manifest=store,
            audit=audit,
            guard=guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
        )
        run = RunRecord(
            LC_RUN_ID,
            "A",
            "lease-A",
            "RUNNING",
            "same",
            "@SameMod",
            "profiles",
            "mission",
            list(records),
        )
        store.add(run)
        return lifecycle, guard

    @staticmethod
    async def _wait(
        broker,
        *,
        timeout_s: float = 0.5,
        poll_s: float = 0.02,
        **extra: object,
    ) -> None:
        await dayz_test_worker._wait_for_client_connection(
            probe=lambda _profiles: 0,
            server_profiles="",
            wanted=1,
            baseline=0,
            timeout_s=timeout_s,
            pause_s=0.0,
            poll_s=poll_s,
            cancelled=lambda: False,
            broker=broker,
            run_id=LC_RUN_ID,
            previous_role="client",
            **extra,
        )

    def test_dead_client_with_live_server_fails_within_a_status_poll(self) -> None:
        server = process(4100, "server")
        client = process(4200, "client")
        lifecycle, guard = self._lifecycle(server, client)
        guard.snapshots[4100] = snapshot(server)
        guard.snapshots[4200] = snapshot(client)
        broker = _RealStatusBroker(lifecycle, IDENTITY_A)

        def kill_the_client(index: int) -> None:
            if index >= 1:
                guard.snapshots[4200] = {"error": "process_not_found", "exit_code": 4}

        broker.before_status = kill_the_client
        started = time.monotonic()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            asyncio.run(self._wait(broker, timeout_s=0.6, status_poll_s=0.05))
        elapsed = time.monotonic() - started

        self.assertEqual(caught.exception.code, "client_connect_timeout")
        self.assertLess(elapsed, 0.3)

    def test_client_dead_before_the_first_poll_fails_immediately(self) -> None:
        server = process(4100, "server")
        client = process(4200, "client")
        lifecycle, guard = self._lifecycle(server, client)
        guard.snapshots[4100] = snapshot(server)
        guard.snapshots[4200] = {"error": "process_not_found", "exit_code": 4}
        broker = _RealStatusBroker(lifecycle, IDENTITY_A)

        started = time.monotonic()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            asyncio.run(self._wait(broker, timeout_s=0.5))
        elapsed = time.monotonic() - started

        self.assertEqual(caught.exception.code, "client_connect_timeout")
        self.assertLess(elapsed, 0.25)
        self.assertEqual(broker.status_calls, 1)

    def test_reaped_exited_run_fails_immediately(self) -> None:
        server = process(4100, "server")
        client = process(4200, "client")
        lifecycle, guard = self._lifecycle(server, client)
        guard.snapshots[4100] = {"error": "process_not_found", "exit_code": 4}
        guard.snapshots[4200] = {"error": "process_not_found", "exit_code": 4}
        self.assertEqual(lifecycle.reap_dead_runs(), [LC_RUN_ID])
        broker = _RealStatusBroker(lifecycle, IDENTITY_A)

        started = time.monotonic()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            asyncio.run(self._wait(broker, timeout_s=0.5))
        elapsed = time.monotonic() - started

        self.assertEqual(caught.exception.code, "client_connect_timeout")
        self.assertLess(elapsed, 0.25)
        self.assertEqual(broker.status_calls, 1)

    def test_status_is_polled_at_intervals_and_never_after_the_deadline(self) -> None:
        def counting_broker() -> _Broker:
            broker = _Broker()
            broker.current_run_id = LC_RUN_ID
            broker.processes = [
                {"pid": 4100, "role": "server"},
                {"pid": 4200, "role": "client"},
            ]
            return broker

        def status_requests(broker: _Broker) -> list[object]:
            return [
                request
                for request in broker.requests
                if request.payload.get("command") == "status"
            ]

        broker = counting_broker()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            asyncio.run(self._wait(broker, timeout_s=0.4))
        self.assertEqual(caught.exception.code, "client_connect_timeout")
        calls = len(status_requests(broker))
        self.assertGreaterEqual(calls, 1)
        self.assertLessEqual(calls, 2, "status must be polled about every 2 s, not every 0.5 s")

        exhausted = counting_broker()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            asyncio.run(self._wait(exhausted, timeout_s=0.0))
        self.assertEqual(caught.exception.code, "client_connect_timeout")
        self.assertEqual(status_requests(exhausted), [])


class ConnectLogCounterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.holder = TemporaryDirectory()
        self.addCleanup(self.holder.cleanup)
        self.dir = Path(self.holder.name)
        self.dir.mkdir(exist_ok=True)

    def test_missing_file_is_zero_until_it_appears(self) -> None:
        counter = dayz_test_worker._ConnectLogCounter(str(self.dir))
        self.assertEqual(counter.count(), 0)
        (self.dir / "script.log").write_bytes(_CONNECT_LINE)
        self.assertEqual(counter.count(), 1)

    def test_line_split_between_reads_is_counted_once(self) -> None:
        path = self.dir / "script.log"
        path.write_bytes(b"")
        counter = dayz_test_worker._ConnectLogCounter(str(self.dir))
        self.assertEqual(counter.count(), 0)
        half = len(_CONNECT_LINE) // 2
        path.write_bytes(_CONNECT_LINE[:half])
        self.assertEqual(counter.count(), 0)
        with open(path, "ab") as handle:
            handle.write(_CONNECT_LINE[half:])
        self.assertEqual(counter.count(), 1)
        self.assertEqual(counter.count(), 1)

    def test_rotation_and_other_logs(self) -> None:
        path = self.dir / "script.log"
        path.write_bytes(_CONNECT_LINE)
        counter = dayz_test_worker._ConnectLogCounter(str(self.dir))
        self.assertEqual(counter.count(), 1)
        # Another log in the folder (RPT, crash, admin log) is not the server
        # script log and never counts.
        (self.dir / "other.log").write_bytes(_CONNECT_LINE)
        (self.dir / "crash_1.log").write_bytes(_CONNECT_LINE)
        self.assertEqual(counter.count(), 1)
        # Rotation: the live script log is renamed and a fresh one takes over.
        path.rename(self.dir / "script_1.log")
        (self.dir / "script.log").write_bytes(_CONNECT_LINE)
        with open(self.dir / "script.log", "ab") as handle:
            handle.write(_CONNECT_LINE)
        self.assertEqual(counter.count(), 3)

    def test_seed_baseline_skips_history_and_reads_only_new_lines(self) -> None:
        old = self.dir / "script_2026-12-01_10-00-00.log"
        old.write_bytes(_CONNECT_LINE * 2)
        counter = dayz_test_worker._ConnectLogCounter(str(self.dir))

        counter.seed_baseline()
        self.assertEqual(counter.count(), 0)
        with open(old, "ab") as handle:
            handle.write(_CONNECT_LINE)
        self.assertEqual(counter.count(), 1)

    def test_old_log_unreadable_at_baseline_is_not_rescanned(self) -> None:
        # Reviewer REPRO3: a historical script log raises OSError while the
        # baseline is taken; once readable again its old lines must not count.
        old = self.dir / "script_old.log"
        old.write_bytes(_CONNECT_LINE * 2)
        counter = dayz_test_worker._ConnectLogCounter(str(self.dir))
        real_getsize = os.path.getsize

        def flaky_getsize(path: object) -> int:
            if str(path).endswith("script_old.log"):
                raise OSError("sharing violation")
            return real_getsize(path)

        dayz_test_worker.os.path.getsize = flaky_getsize
        try:
            counter.seed_baseline()
        finally:
            dayz_test_worker.os.path.getsize = real_getsize

        self.assertEqual(counter.count(), 0)
        with open(old, "ab") as handle:
            handle.write(_CONNECT_LINE)
        self.assertEqual(counter.count(), 1)


    def test_rotated_seeded_name_counts_the_new_file(self) -> None:
        # Review R2 B1: a log readable at the baseline and then rotated keeps
        # its name, but the new file under that name is not history.
        path = self.dir / "script.log"
        path.write_bytes(_CONNECT_LINE * 2)
        counter = dayz_test_worker._ConnectLogCounter(str(self.dir))
        counter.seed_baseline()
        self.assertEqual(counter.count(), 0)
        path.rename(self.dir / "script_1.log")
        (self.dir / "script.log").write_bytes(_CONNECT_LINE)
        self.assertEqual(counter.count(), 1)


class PreviousClientGoneTest(unittest.TestCase):
    # Review R2 P1: a lifecycle error answer has no "runs" list. It says
    # nothing about the client, so it must not fail a healthy run.
    def test_an_error_answer_without_runs_is_not_a_dead_client(self) -> None:
        for answer in (
            {"ok": False, "error": "broker_child_failed"},
            {"ok": False, "error": "lifecycle_timeout"},
            {},
        ):
            with self.subTest(answer=answer):
                gone, seen = dayz_test_worker._previous_client_gone(
                    answer, "run-1", "client", True
                )
                self.assertFalse(gone)
                self.assertTrue(seen)

    def test_a_run_list_without_this_run_still_fails(self) -> None:
        gone, _seen = dayz_test_worker._previous_client_gone(
            {"ok": True, "runs": []}, "run-1", "client", False
        )
        self.assertTrue(gone)


if __name__ == "__main__":
    unittest.main()
