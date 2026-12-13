"""The box as the daemon answers it to a call that waits for it.

Real: the daemon's session/status handler, the shared queue in a temporary
folder, the box that the lifecycle derives and the client that asks. The test
has the clock, the DayZ processes, the UDP ports, the runs and what fails.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import tempfile
import types
import unittest
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import box_reservation, loopback, server, shared_box_queue
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore, RunRecord
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.server import ServerConfig, ToolError
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from tests.client_helpers import _fixture_client_runtime
from tests.lifecycle_helpers import stamp_launcher
from tests.mcp_helpers import _content_json
from tests.process_lifecycle_helpers import AuditSink, FakeGuard, FakeLauncher, process
from tests.steam_helpers import FakeSteamGate

NO_TABLE = "the UDP table cannot be read"
NO_NAME = "a UDP port whose process has no name"
NO_LIST = "the process list cannot be read"
NO_QUEUE = "the queue cannot be read"
LOCKED = "the queue is locked by somebody else"
NO_WRITE = "the queue cannot be written"
SLOW = "the answer only takes its time"
LATE = "the request takes its time to arrive"
BACK = "the answer takes its time to come back"
# The client gets the same error for both: the request did not arrive, or only its answer was lost.
LOST = "the request is lost"
AMBIGUOUS = "daemon_response_ambiguous"
UDP = (NO_TABLE, NO_NAME)
QUEUE = (NO_QUEUE, LOCKED)
# What leaves an answer without the state of the box, and the error of a wait that ends over it.
READS = {**dict.fromkeys(UDP, "port_scan_unknown"), **dict.fromkeys(QUEUE, "box_queue_unreadable")}

RUN_ID = "12345678-1234-4234-8234-1234567890ab"
_LAUNCHED = {
    "status": "succeeded",
    "project": "ExampleMod",
    "mode": "server",
    "run_id": RUN_ID,
    "phase": "completed",
    "elapsed_s": 0.1,
    "artifacts_paths": [],
    "error_code": None,
    "cleanup_degraded": False,
}
REFUSED = {
    **_LAUNCHED,
    "status": "failed",
    "run_id": None,
    "phase": "executing",
    "error_code": "active_run_exists",
    "server_alive": None,
    "client_alive": None,
    "reason": None,
}
_EXECUTE_WAIT_FOR_BOX = server.execute_wait_for_box


def session(name: str) -> ClientIdentity:
    return ClientIdentity("claude", 11, 1, "2026-12-04T00:00:00Z", f"{name}-{'0' * 24}", name)


@dataclass
class Failure:
    """``what`` fails from ``begin`` to ``end``, in ``times`` requests of one kind after ``skip`` of them.

    The daemon needs ``takes`` seconds for each of those answers.
    """

    what: str
    begin: float
    end: float
    request: str | None
    skip: int
    times: float
    takes: float

    def applies(self, now: float, request: str) -> bool:
        if not self.begin <= now < self.end or self.request not in (None, request):
            return False
        if self.skip > 0:
            self.skip -= 1
            return False
        self.times -= 1
        return self.times >= 0


class Box:
    """One box, the call that waits for it (``me``) and whoever else a test puts there."""

    def __init__(self, test: unittest.TestCase) -> None:
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "DayZ").mkdir()
        (root / "DayZ" / "DayZDiag_x64.exe").write_bytes(b"")
        self.now = 0.0
        self.plans: list[tuple[float, Callable[[], object]]] = []
        self.failures: list[Failure] = []
        self.failing: set[str] = set()
        # A DayZ that the daemon did not start, a retail DayZ and the M1 reservation.
        self.dayz = self.retail = self.reserved = False
        self.launches: list[dict[str, object]] = []
        self.elsewhere: asyncio.Future[object] | None = None
        self.asked = 0
        self.evicted: list[str] = []
        self.launch: Callable[[int], dict[str, object]] = lambda _count: dict(_LAUNCHED)
        self.tickets: list[str] = []
        self.queue_folder = root / "queue"
        self.coordinator = SessionCoordinator(time_fn=self.time, wall_time_fn=self.time)
        self.coordinator._box_root = self.queue_folder  # type: ignore[attr-defined]
        self.runs = RunManifestStore(RuntimePaths.from_env({"LOCALAPPDATA": folder.name}))
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.runs,
            audit=AuditSink(),
            guard=FakeGuard(),
            retail_probe=self._retail,
            diag_probe=self._dayz,
            port_probe=self._ports,
            game_path=root / "DayZ",
            launcher=FakeLauncher(),
            argv_of=lambda _pid: [],
        )
        self.state = types.SimpleNamespace(
            coordination=self.coordinator,
            coordination_store=None,
            daemon_generation="generation",
            pending_for_owner=lambda _session: [],
            # With its time given, the lifecycle does not reuse the scan of the last 1.5 s.
            lifecycle=types.SimpleNamespace(
                box_occupancy=lambda: self.lifecycle.box_occupancy(now=self.now)
            ),
            retail_probe=self._retail,
            _pending_profile_test_remains=lambda: False,
        )
        self.config = ServerConfig(
            mode="client", key="k", port=12345, client_platform="claude", log_sink=lambda _line: None
        )
        self.client = _fixture_client_runtime(self.config, time_fn=self.time)
        self.client._control_with_lazy_spawn = self._request  # type: ignore[method-assign]
        self.me = self.client.identity

    # --- the clock ------------------------------------------------------------

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        alone = self.elsewhere is None or self.elsewhere.done()
        if alone and self.client.tool_lock.locked():
            raise AssertionError("it sleeps with the lock of the session")
        self.passes(seconds)
        await asyncio.sleep(0)

    def passes(self, seconds: float) -> None:
        self.now += seconds
        while self.plans and self.plans[0][0] <= self.now:
            self.plans.pop(0)[1]()

    def at(self, when: float, do: Callable[[], object]) -> None:
        self.plans.append((when, do))
        self.plans.sort(key=lambda plan: plan[0])

    # --- what fails -----------------------------------------------------------

    def fails(
        self,
        what: str,
        begin: float = 0.0,
        end: float = math.inf,
        *,
        request: str | None = None,
        skip: int = 0,
        times: float = math.inf,
        takes: float = 0.0,
    ) -> None:
        """``request`` is ``look`` (only the state), ``touch`` (join or refresh), ``claim`` or ``leave``."""
        self.failures.append(Failure(what, begin, end, request, skip, times, takes))

    def _dayz(self) -> dict[str, object]:
        rows = [{"pid": 4242, "name": "DayZDiag_x64.exe"}] if self.dayz else []
        return {"known": NO_LIST not in self.failing, "processes": rows}

    def _retail(self) -> dict[str, object]:
        rows = [{"pid": 77, "name": "DayZ_x64.exe"}] if self.retail else []
        return {"known": True, "processes": rows}

    def _ports(self) -> dict[str, object]:
        if NO_TABLE in self.failing:
            return {"known": False, "holders": []}
        rows: list[dict[str, object]] = []
        if self.dayz:
            rows.append({"port": 2302, "pid": 4242, "name": "DayZDiag_x64.exe"})
        if NO_NAME in self.failing:
            # A DayZ that closes: its port is the one of the launch, if nobody else has it.
            rows.append({"port": 2305 if self.dayz else 2302, "pid": 5151, "name": None})
        return {"known": True, "holders": rows}

    def _broken_queue(self) -> contextlib.AbstractContextManager[object]:
        def locked(_lock: object) -> object:
            raise TimeoutError("box_queue_lock_timeout")

        def denied(_path: object, _document: object) -> None:
            raise PermissionError(13, "Access is denied")

        faults = contextlib.ExitStack()
        if NO_QUEUE in self.failing:
            faults.enter_context(patch.object(shared_box_queue, "_read", lambda _path: None))
        if LOCKED in self.failing:
            faults.enter_context(patch.object(shared_box_queue._Lock, "__enter__", locked))
        if NO_WRITE in self.failing:
            faults.enter_context(patch.object(shared_box_queue, "_write", denied))
        return faults

    # --- the daemon -----------------------------------------------------------

    async def _request(self, _call: object, *arguments: object) -> dict[str, object]:
        """What the client sends to /session/status, and its answer."""
        self.asked += 1
        await asyncio.sleep(0)
        body = arguments[1] if len(arguments) > 1 else {}
        assert isinstance(body, dict)
        request = "look"
        for key, kind in (("box_wait_done", "leave"), ("box_wait_claim", "claim"), ("box_wait", "touch")):
            if body.get(key):
                request = kind
                break
        failures = [item for item in self.failures if item.applies(self.now, request)]
        failing = {item.what for item in failures}
        self.passes(sum(item.takes for item in failures))
        for _step in range(10 if LATE in failing else 0):
            await asyncio.sleep(0)
        self.failing = failing
        if "daemon_unavailable" in self.failing:
            raise ToolError("daemon_unavailable")
        if LOST in self.failing:
            raise ToolError(AMBIGUOUS)
        answer = self.answer(self.me, body)
        if AMBIGUOUS in self.failing:
            raise ToolError(AMBIGUOUS)
        for _step in range(5 if BACK in failing else 0):
            await asyncio.sleep(0)
        return answer

    def answer(self, identity: ClientIdentity, body: dict[str, object]) -> dict[str, object]:
        answers: list[dict[str, object]] = []
        handler = loopback.Handler.__new__(loopback.Handler)
        handler.server = types.SimpleNamespace(state=self.state)  # type: ignore[assignment]
        handler._read_json = lambda: {"identity": identity.to_payload(), **body}  # type: ignore[method-assign]
        handler._json = lambda _status, payload: answers.append(payload)  # type: ignore[method-assign]
        handler._log = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
        reserved = {"path": "m1.espera", "age_s": 1.0} if self.reserved else None
        with self._broken_queue(), patch.object(
            box_reservation, "read_box_reservation", lambda: reserved
        ):
            handler._handle_session("status")
        for entry in self.entries():
            if entry["session_id"] == self.me.session_id and entry["ticket"] not in self.tickets:
                self.tickets.append(entry["ticket"])
        return json.loads(json.dumps(answers[0]))

    # --- who else is there ----------------------------------------------------

    def entries(self) -> list[dict[str, object]]:
        path = self.queue_folder / shared_box_queue.DOCUMENT_NAME
        return json.loads(path.read_text(encoding="utf-8"))["entries"] if path.exists() else []

    def queue(self) -> list[tuple[str, str]]:
        """Who is in the queue, in order, and whether it waits or has the claim."""
        return [
            ("me" if item["session_id"] == self.me.session_id else item["session_id"].split("-")[0], item["state"])
            for item in self.entries()
        ]

    def joins(self, name: str) -> None:
        self.coordinator.box_wait_touch(session(name))

    def leaves(self, name: str) -> None:
        self.coordinator.box_wait_touch(session(name), done=True)

    def gets_in_front(self, name: str) -> None:
        """The queue does not do this, and the call has to see it all the same."""
        self.joins(name)
        document = {"version": shared_box_queue.VERSION, "entries": self.entries()}
        document["entries"].insert(0, document["entries"].pop())
        shared_box_queue._write(self.queue_folder / shared_box_queue.DOCUMENT_NAME, document)

    def loses_my_place(self) -> None:
        """The places of this session go out of the queue file, and the daemon is not the one that takes them out."""
        entries = [item for item in self.entries() if item["session_id"] != self.me.session_id]
        document = {"version": shared_box_queue.VERSION, "entries": entries}
        shared_box_queue._write(self.queue_folder / shared_box_queue.DOCUMENT_NAME, document)

    def opens(self) -> None:
        self.dayz = True

    def closes(self) -> None:
        self.dayz = False

    def waits_too(self) -> None:
        """Another call of this session waits at the same time."""
        self.elsewhere = asyncio.ensure_future(self._wait(self.client, 60.0))

    def launches_elsewhere(self, seconds: float) -> None:
        """Another call of this session launches: it has the lock of the session for ``seconds``."""

        async def launch() -> None:
            async with self.client.tool_lock:
                # The wait comes to the lock in the meantime.
                for _step in range(5):
                    await asyncio.sleep(0)
                self.passes(seconds)

        self.elsewhere = asyncio.ensure_future(launch())

    def is_taken(self, seconds: float) -> None:
        """The daemon refuses the first launch: somebody else's DayZ is there by then, for ``seconds``."""
        launched = self.launch

        def launch(count: int) -> dict[str, object]:
            if count > 1:
                return launched(count)
            self.dayz = True
            self.at(self.now + seconds, self.closes)
            return dict(REFUSED)

        self.launch = launch

    def starts_run(
        self, state: str, *, owner: ClientIdentity | None = None, launcher: ClientIdentity | None = None
    ) -> None:
        lease = "lease" if owner is not None else None
        owner_id = owner.session_id if owner is not None else None
        self.runs.add(
            RunRecord(
                RUN_ID, owner_id, lease, state, "label", "@ExampleMod", "profiles", "mission", [process(6161, "server")]
            )
        )
        if launcher is not None:
            stamp_launcher(self.lifecycle, RUN_ID, launcher)

    def ends_run(self) -> None:
        [run] = self.runs.list_runs()
        run.state, run.owner_session_id, run.owner_lease_id, run.processes = "EXITED", None, None, []
        self.runs.replace(run)

    # --- the call -------------------------------------------------------------

    def wait(self, budget: float = 60.0, **options: object) -> dict[str, object]:
        """``execute_wait_for_box`` from its start to its end."""
        return asyncio.run(self._wait(self.client, budget, **options))

    def wait_after_a_cancelled_call(self, budget: float = 60.0) -> dict[str, object]:
        """Somebody cancels another call of this session during its first request, and this one starts."""

        async def calls() -> dict[str, object]:
            self.waits_too()
            await asyncio.sleep(0)
            self.elsewhere.cancel()
            return await self._wait(self.client, budget)

        return asyncio.run(calls())

    def cancelled_call(self, request: int) -> None:
        """Another call of this session from its start to its end: somebody cancels it during that request."""

        async def call() -> None:
            self.waits_too()
            while self.asked < request:
                await asyncio.sleep(0)
            self.elsewhere.cancel()
            await asyncio.wait([self.elsewhere])

        asyncio.run(call())

    async def _wait(self, client: object, budget: float, **options: object) -> dict[str, object]:
        options.setdefault("time_fn", self.time)
        return await _EXECUTE_WAIT_FOR_BOX(client, budget, sleep_fn=self.sleep, **options)

    def call(self, **arguments: object) -> dict[str, object]:
        """``dayz_test_run`` from its start to its end. Each launch notes the queue that it was sent over."""
        with patch.object(server, "ClientRuntime", return_value=self.client):
            app, _runtime = server.build_app(self.config)

        async def launch(_client: object, **options: object) -> dict[str, object]:
            self.launches.append({"at": self.now, "ticket": options["box_ticket"], "queue": self.queue()})
            return self.launch(len(self.launches))

        async def evict(_client: object, run_id: str, **_options: object) -> dict[str, object]:
            self.evicted.append(run_id)
            return {"status": "succeeded", "run_id": run_id}

        with (
            patch.object(server, "execute_wait_for_box", self._wait),
            patch.object(server.dayz_test_tool, "execute_dayz_test_run", side_effect=launch),
            patch.object(server.dayz_test_tool, "execute_dayz_test_stop", side_effect=evict),
        ):
            options = {"project": "ExampleMod", "mode": "server", **arguments}
            return _content_json(asyncio.run(app.call_tool("dayz_test_run", options)))
