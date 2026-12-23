"""A start of the daemon while it cannot read who has the box.

Real: the lifecycle and its manifest, the lease of the session and the shared queue, in a
temporary folder. The test has the clock, the processes, the UDP ports, the M1 reservation
and what fails. No process starts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import box_reservation, shared_box_queue
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore, RunRecord
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from dayz_mcp.steam_launch_guard import Preparation, SteamIdentity
from tests.box_wait_helpers import LOCKED, NO_LIST, NO_NAME, NO_QUEUE, NO_TABLE, NO_WRITE
from tests.process_lifecycle_helpers import (
    IDENTITY_A,
    IDENTITY_B,
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate

NO_NAME_HERE = "the port of the launch, whose process has no name"
# What the daemon notes over a read of the box that fails for good.
FAILED = {
    NO_TABLE: "port_scan_unknown",
    NO_NAME: "port_attribution_unknown",
    NO_NAME_HERE: "port_attribution_unknown",
    NO_LIST: "diag_snapshot_unknown",
    NO_QUEUE: "box_queue_unreadable",
    LOCKED: "box_queue_unreadable",
}

LISTED = "a DayZ that has no port yet"
SERVER = "a DayZ server"
ONLY_PORT = "a DayZ that only its port shows"
PROGRAM = "another program on the port of the launch"
REPORTER = "the error window of a DayZ, on the port of the launch"
OTHER_REPORTER = "the error window of a DayZ, on another port"
RETAIL = "a retail DayZ"
RESERVED = "the M1 reservation"
QUEUED = "another session with the first place of the queue"
# Who can have the box, and what the daemon notes over each of them. Over a retail DayZ it
# notes nothing here: its error says it.
HOLDERS = {
    LISTED: "foreign_diag_process",
    SERVER: "foreign_diag_process",
    ONLY_PORT: "port_in_use_foreign",
    PROGRAM: "port_in_use_foreign",
    REPORTER: "port_held_by_crash_reporter",
    OTHER_REPORTER: "port_held_by_crash_reporter",
    RETAIL: None,
    RESERVED: "box_reserved",
    QUEUED: "box_queue_ahead",
}

RUN_ID = "11111111-1111-4111-8111-111111111111"
LAUNCH_ID = "22222222-2222-4222-8222-222222222222"
MINE = "my run"
_SERVER_PID, _CLIENT_PID = 6161, 9001


class _Audit(AuditSink):
    def __init__(self, admitted: Callable[[], None]) -> None:
        super().__init__()
        self.admitted = admitted

    def __call__(self, event: dict[str, object]) -> bool:
        noted = super().__call__(event)
        if (event.get("event"), event.get("decision")) == ("lifecycle_start", "allowed"):
            self.admitted()
        return noted


class Start:
    """The session that starts a DayZ, the box and whoever else a test puts there."""

    def __init__(self, test: unittest.TestCase) -> None:
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.game = self.root / "DayZ"
        self.mission = self.root / "mission"
        self.game.mkdir()
        self.mission.mkdir()
        (self.game / "DayZDiag_x64.exe").write_bytes(b"")
        self.now = 0.0
        # The lifecycle has no seam for the date that it gives to the queue.
        self.began = time.time()
        self.pauses: list[float] = []
        self.plans: list[tuple[float, Callable[[], object]]] = []
        self.failures: list[tuple[str, float, float]] = []
        self.there: set[str] = set()
        self.asked: dict[str, int] = {}
        # What happens between the admission of a start and its last look at the box.
        self.then: list[Callable[[], object]] = []
        # What happens during the next read of the list, of the ports or of the queue.
        self.during: dict[str, Callable[[], object]] = {}
        # When each process started, and who was in the box.
        self.launches: list[tuple[float, set[str]]] = []
        self.steam_takes = 0.0
        # Another session writes in the queue: what fails is only for the start.
        self.others = False
        # The start asks the queue for its turn.
        self.asking = False
        self.locks = 0
        # Who wrote the queue without its lock.
        self.unlocked: list[str] = []
        self.audit = _Audit(self._admitted)
        self.shared = self.root / "shared"
        self.coordinator = SessionCoordinator(time_fn=self.time, wall_time_fn=self.date, audit=self.audit)
        self.coordinator._box_root = self.shared  # type: ignore[attr-defined]
        _status, lease = self.coordinator.acquire(IDENTITY_A, "start")
        self.token = lease["lease_token"]
        self.lease_id = lease["lease_id"]
        self.runs = RunManifestStore(RuntimePaths.from_env({"LOCALAPPDATA": folder.name}))
        self.launcher = FakeLauncher(_CLIENT_PID)
        self.guard = FakeGuard()
        steam = FakeSteamGate()
        steam.action = self._steam
        self.lifecycle = ProcessLifecycle(
            steam_gate=steam,
            coordinator=self.coordinator,
            manifest=self.runs,
            audit=self.audit,
            guard=self.guard,
            retail_probe=self._retail,
            diag_probe=self._list,
            port_probe=self._ports,
            child_probe=self._children,
            game_path=self.game,
            launcher=self._launch,
            argv_of=lambda _pid: [],
        )
        self.lifecycle.monotonic_fn = self.time
        self.lifecycle._start_pause = self._pause  # type: ignore[method-assign]

    # --- the clock ------------------------------------------------------------

    def time(self) -> float:
        return self.now

    def date(self) -> float:
        return self.began + self.now

    def passes(self, seconds: float) -> None:
        end = self.now + seconds
        while self.plans and self.plans[0][0] <= end:
            when, do = self.plans.pop(0)
            self.now = max(self.now, when)
            do()
        self.now = max(self.now, end)

    def at(self, when: float, do: Callable[[], object]) -> None:
        self.plans.append((when, do))
        self.plans.sort(key=lambda plan: plan[0])

    def _pause(self, seconds: float, cancelled: threading.Event | None) -> bool:
        """The time between two looks of a start."""
        self.pauses.append(seconds)
        if cancelled is None or not cancelled.is_set():
            self.passes(seconds)
        return cancelled is not None and cancelled.is_set()

    # --- what fails -----------------------------------------------------------

    def fails(self, what: str, begin: float = 0.0, end: float = math.inf) -> None:
        self.failures.append((what, begin, end))

    def fails_later(self, what: str, seconds: float = math.inf) -> None:
        """It fails from the admission of the start on."""
        self.then.append(lambda: self.fails(what, self.now, self.now + seconds))

    def _is_failing(self, what: str) -> bool:
        if self.others:
            return False
        return any(kind == what and begin <= self.now < end for kind, begin, end in self.failures)

    def _admitted(self) -> None:
        while self.then:
            self.then.pop(0)()

    def _asked(self, what: str) -> None:
        self.asked[what] = self.asked.get(what, 0) + 1
        if self.asked[what] > 300:
            raise SystemExit("the start looks again and again, and the time does not pass")
        self.during.pop(what, lambda: None)()

    def _host(self) -> contextlib.AbstractContextManager[object]:
        """What the daemon reads outside the lifecycle: the files of the queue and the reservation."""
        read, write = shared_box_queue._read, shared_box_queue._write
        lock, unlock = shared_box_queue._Lock.__enter__, shared_box_queue._Lock.__exit__
        read_text, write_text = Path.read_text, Path.write_text

        def asks(question: Callable[..., object]) -> Callable[..., object]:
            def asked(*args: object, **options: object) -> object:
                self.asking = True
                try:
                    return question(*args, **options)
                finally:
                    self.asking = False

            return asked

        def read_queue(path: Path) -> dict | None:
            self._asked("queue")
            return None if self._is_failing(NO_QUEUE) else read(path)

        def write_queue(path: Path, document: dict) -> None:
            if self._is_failing(NO_WRITE):
                raise PermissionError(13, "Access is denied")
            if not self.locks:
                self.unlocked.append("_write")
            write(path, document)

        def read_file(path: Path, *args: object, **options: object) -> str:
            if path.name == shared_box_queue.DOCUMENT_NAME and self._is_failing(NO_QUEUE):
                raise PermissionError(13, "Access is denied")
            return read_text(path, *args, **options)

        def write_file(path: Path, *args: object, **options: object) -> int:
            if path.name == shared_box_queue.DOCUMENT_NAME and not self.locks:
                self.unlocked.append("write_text")
            return write_text(path, *args, **options)

        def lock_queue(held: shared_box_queue._Lock) -> shared_box_queue._Lock:
            # The other reads of a start decide nothing: each would only take its 5 s.
            if self.asking and self._is_failing(LOCKED):
                self.passes(held.wait_s)
                raise TimeoutError("box_queue_lock_timeout")
            entered = lock(held)
            self.locks += 1
            return entered

        def unlock_queue(held: shared_box_queue._Lock, *error: object) -> None:
            self.locks -= 1
            unlock(held, *error)

        host = contextlib.ExitStack()
        host.enter_context(patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(self.shared)}))
        host.enter_context(patch.object(box_reservation, "read_box_reservation", self._reservation))
        host.enter_context(patch.object(shared_box_queue, "admit", asks(shared_box_queue.admit)))
        host.enter_context(patch.object(shared_box_queue, "bind_run", asks(shared_box_queue.bind_run)))
        host.enter_context(
            patch.object(
                shared_box_queue,
                "external_turn_refusal",
                asks(shared_box_queue.external_turn_refusal),
            )
        )
        host.enter_context(patch.object(shared_box_queue, "_read", read_queue))
        host.enter_context(patch.object(shared_box_queue, "_write", write_queue))
        host.enter_context(patch.object(shared_box_queue._Lock, "__enter__", lock_queue))
        host.enter_context(patch.object(shared_box_queue._Lock, "__exit__", unlock_queue))
        host.enter_context(patch.object(Path, "read_text", read_file))
        host.enter_context(patch.object(Path, "write_text", write_file))
        return host

    # --- what the daemon reads ------------------------------------------------

    def _list(self) -> dict[str, object]:
        self._asked("list")
        pids = {LISTED: 4242, SERVER: 4343}
        rows = [{"pid": pid, "name": "DayZDiag_x64.exe"} for who, pid in pids.items() if who in self.there]
        if MINE in self.there:
            rows.append({"pid": _SERVER_PID, "name": "DayZDiag_x64.exe"})
        return {"known": not self._is_failing(NO_LIST), "processes": rows}

    def _ports(self) -> dict[str, object]:
        self._asked("ports")
        if self._is_failing(NO_TABLE):
            return {"known": False, "holders": []}
        # The ports without a name come first: whoever has a name has to be seen after them.
        rows: list[dict[str, object]] = []
        if self._is_failing(NO_NAME):
            rows.append({"port": 2305, "pid": 5151, "name": None})
        if self._is_failing(NO_NAME_HERE):
            rows.append({"port": 2302, "pid": 5252, "name": None})
        named = {
            SERVER: (2402, 4343, "DayZDiag_x64.exe"),
            ONLY_PORT: (2502, 4444, "DayZServer_x64.exe"),
            PROGRAM: (2302, 4545, "python.exe"),
            REPORTER: (2302, 4646, None),
            OTHER_REPORTER: (2540, 4848, None),
            MINE: (2302, _SERVER_PID, "DayZDiag_x64.exe"),
        }
        rows += [
            {"port": port, "pid": pid, "name": name}
            for who, (port, pid, name) in named.items()
            if who in self.there
        ]
        return {"known": True, "holders": rows}

    def _children(self) -> dict[str, object]:
        # The window that Windows opens over a DayZ that broke keeps the ports of its pid.
        broken = {REPORTER: 4646, OTHER_REPORTER: 4848}
        rows = [
            {"pid": pid + 1, "ppid": pid, "name": "CrashReporter.exe"}
            for who, pid in broken.items()
            if who in self.there
        ]
        return {"known": True, "processes": rows}

    def _retail(self) -> dict[str, object]:
        rows = [{"pid": 77, "name": "DayZ_x64.exe"}] if RETAIL in self.there else []
        return {"known": True, "processes": rows}

    def _reservation(self) -> dict[str, object] | None:
        return {"path": "m1.espera", "age_s": 1.0} if RESERVED in self.there else None

    def _steam(self, **_options: object) -> Preparation:
        self.passes(self.steam_takes)
        return Preparation(identity=SteamIdentity(41, 134000000000000000), startup="observed")

    # --- who else is there ----------------------------------------------------

    def comes(self, who: str) -> None:
        self.there.add(who)
        if who == QUEUED:
            self._other_session(done=False)

    def goes(self, who: str) -> None:
        self.there.remove(who)
        if who == QUEUED:
            self._other_session(done=True)

    def _other_session(self, *, done: bool) -> None:
        self.others = True
        if not done:
            # The place of this session is gone, as after 600 s without a sign of it.
            shared_box_queue.leave_session(IDENTITY_A.session_id, now=self.date, root=self.shared)
        self.coordinator.box_wait_touch(IDENTITY_B, done=done)
        self.others = False

    # --- the start ------------------------------------------------------------

    def claims(self) -> None:
        """This session has the turn of the queue, and its start has the ticket of that turn."""
        ticket = self.coordinator.box_wait_touch(IDENTITY_A)["box_ticket"]
        claimed = self.coordinator.box_wait_touch(IDENTITY_A, ticket, claim=True)
        assert claimed["box_claimed"] is True, claimed
        self.coordinator.bind_next_start_ticket(IDENTITY_A, ticket, operation_id=self.lease_id)

    def refuses_another(self) -> str | None:
        """Why the queue refuses another start with the same lease, or None."""
        return self.coordinator.box_admit_start(IDENTITY_A, None, operation_id=self.lease_id)

    def request(self, **changes: object) -> dict[str, object]:
        """A server that creates its run."""
        request: dict[str, object] = {
            "argv": [str(self.game / "DayZDiag_x64.exe"), "-server", "-port=2302"],
            "cwd": str(self.game),
            "role": "server",
            "window_style": "normal",
            "label": "start",
            "mod": "@ExampleMod",
            "profiles": "profiles",
            "mission": str(self.mission),
            "storage_seal": "a" * 64,
            "new_run_id": RUN_ID,
            "launch_operation_id": LAUNCH_ID,
            **changes,
        }
        text = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        request["launch_request_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return request

    def client_request(self) -> dict[str, object]:
        """A client that creates its run. Only a client needs Steam."""
        return self.request(role="client", argv=[str(self.game / "DayZDiag_x64.exe"), "-port=2302"])

    def starts(self, request: dict[str, object] | None = None) -> dict[str, object]:
        request = self.request() if request is None else request
        return self._start_run(request, str(request["role"]))

    def _start_run(self, request: dict[str, object], role: str) -> dict[str, object]:
        self.guard.snapshots[_CLIENT_PID] = snapshot(process(_CLIENT_PID, role))
        with self._host():
            return self.lifecycle.start_run(IDENTITY_A, self.token, request)

    def phase(self, name: str, request: dict[str, object] | None = None) -> dict[str, object]:
        """One of the two requests of a call that builds: ``reserve`` before the build and ``commit`` after it."""
        envelope = {
            "start_envelope_version": 1,
            "start_phase": name,
            "spawn_request": self.request() if request is None else request,
            "shared_lock_root": str(self.shared),
            "build_lock_wait_s": 30.0,
            "server_wait_s": 0.0,
            "launch_mode": "server",
        }
        return self._start_run(envelope, "server")

    def booking_ends(self, when: float) -> None:
        self.lifecycle._starting_deadlines[RUN_ID] = when

    def joins_my_run(self) -> dict[str, object]:
        """A client that joins the server of this session."""
        self.there.add(MINE)
        server = process(_SERVER_PID, "server")
        self.guard.snapshots[_SERVER_PID] = snapshot(server)
        self.runs.add(
            RunRecord(
                RUN_ID, IDENTITY_A.session_id, self.lease_id, "RUNNING", "start", "@ExampleMod", "profiles", "mission", [server]
            )
        )
        request = {
            "argv": [str(self.game / "DayZDiag_x64.exe"), "-connect=127.0.0.1", "-port=2302"],
            "cwd": str(self.game),
            "role": "client",
            "window_style": "normal",
            "run_id": RUN_ID,
        }
        return self.starts(request)

    def stops(self) -> threading.Thread:
        """A stop of this session while its start has the lock. It returns once the stop asked for the end."""
        self.stopped: dict[str, object] = {}
        stop = threading.Thread(
            target=lambda: self.stopped.update(self.lifecycle.stop_run(IDENTITY_A, self.token, RUN_ID)), daemon=True
        )
        stop.start()
        cancel = self.lifecycle._launch_cancel_for(RUN_ID)
        assert cancel is not None and cancel.requested.wait(10.0), "the stop did not reach the launch"
        return stop

    def _launch(self, argv: list[str], cwd: str, window_style: str) -> FakeLauncher:
        self.launches.append((self.now, self.there - {MINE}))
        return self.launcher(argv, cwd, window_style)

    # --- what is left ---------------------------------------------------------

    def refusals(self) -> list[tuple[object, object]]:
        """What the daemon noted over each start that it refused: the reason and the stage."""
        return [
            (event.get("reason"), event.get("stage"))
            for event in self.audit.events
            if event.get("event") == "lifecycle_start_rejected"
        ]

    def retail_reason(self) -> object:
        """Why the daemon refused a start of this session over the retail DayZ."""
        return self.lifecycle._retail_refusal_by_session.get(IDENTITY_A.session_id, {}).get("reason")

    def active_runs(self) -> list[str]:
        return [run.state for run in self.runs.list_runs() if run.state != "EXITED"]

    def _entries(self) -> list[dict[str, object]]:
        path = self.shared / shared_box_queue.DOCUMENT_NAME
        return json.loads(path.read_text(encoding="utf-8"))["entries"] if path.exists() else []

    def queue(self) -> list[tuple[object, object, object]]:
        """Who is in the queue, in order: the session, if it waits or has the claim, and its run."""
        return [(entry["session_id"], entry["state"], entry["run_id"]) for entry in self._entries()]

    def claim_age(self) -> float:
        """How long ago the first place of the queue gave a sign. The queue drops a claim after 600 s."""
        return self.date() - float(str(self._entries()[0]["touched_at"]))
