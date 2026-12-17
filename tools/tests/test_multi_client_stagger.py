"""PR #537: staggered client launch for mode=multi.

All clients of a multi run share one Steam account. Spawning them at once puts
every login in the server queue in the same millisecond and the server kicks
all but one (kick 179). The worker now waits, before launching client K
(K >= 2), until the server has recorded the connection of client K-1, bounded
by the time left in the run, and fails with client_connect_timeout when the
bound runs out.
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import (
    dayz_test_readiness,
    dayz_test_request,
    dayz_test_worker,
    native_broker_protocol,
)

from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _Broker, _raw

_CONNECT_LINE = b"[DayZ_MCP] godmode on=1 uid=76561198000000000 reason=connect\n"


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


def _run(
    raw: bytes,
    broker: _Broker,
    *,
    policy: dayz_test_request.RequestProjectPolicy = POLICY,
    runtime: dayz_test_worker.WorkerRuntimePolicy = RUNTIME,
    connect_probe=None,
    cancel_event: asyncio.Event | None = None,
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
        "readiness_probe": readiness,
        "has_binarizable_assets": lambda _source: True,
    }
    if cancel_event is not None:
        kwargs["cancel_event"] = cancel_event
    if connect_probe is not None:
        kwargs["client_connect_probe"] = connect_probe
    kwargs["client_connect_pause_s"] = 0.0
    kwargs["client_connect_poll_s"] = 0.02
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


if __name__ == "__main__":
    unittest.main()
