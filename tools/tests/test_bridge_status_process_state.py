"""bridge_status and wait_for say when the run's own process is stuck or gone.

A DayZ server stuck on an engine error box (``Out of memory ...``) keeps its
console while it never polls the bridge again, and a server whose process is
gone leaves a live client behind. Both used to read binding_not_ready,
server_poll_stale or client_not_polling, the same as a normal start. These
tests drive the real functions with the fake Win32 layer of the stuck tests:
detect_stuck, the daemon's status provider, compute_bridge_ready, wait_for
and the lifecycle's box.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from tests.steam_helpers import FakeSteamGate
from tests._tiers import slow_test

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import bridge_errors, bridge_readiness, daemon, loopback, server, stuck_box
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    ProcessRecord,
    RunManifestStore,
    RunRecord,
    _registered_process_state,
    attach_peer_process_fields,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process_at,
    snapshot,
)
from tests.stuck_box_helpers import (
    CREATE_TIME,
    FakeClock,
    FakeStuckWin32,
    GAME_PATH,
    MANAGED_PID,
)

SERVER_PID = MANAGED_PID
CLIENT_PID = 5252
RUN_ID = "run-stuck"
VERSION = "13~1.30.0"
OOM_RAW_TEXT = "Out of memory (requested 1039 KB).  footprint 3239673041 KB."
OOM_TEXT = "Out of memory (requested 1039 KB). footprint 3239673041 KB."
STOP_HINT = f"call dayz_test_stop(run_id={RUN_ID})"
DUMP_NAME = "ErrorMessage_DayZDiag_x64_2026-12-25_10-00-00.mdmp"


def _peer(**values: object) -> dict[str, object]:
    peer: dict[str, object] = {
        "last_poll_age_s": None,
        "queue_depth": 0,
        "version": None,
        "binding_state": None,
        "instance_prefix": None,
        "run_id": None,
        "bound_last_poll_age_s": None,
        "capabilities": None,
        "load": None,
    }
    peer.update(values)
    return peer


POLLING: dict[str, object] = {
    "binding_state": "BOUND",
    "version": VERSION,
    "run_id": RUN_ID,
    "last_poll_age_s": 0.2,
    "bound_last_poll_age_s": 0.2,
    "capabilities": {"state": "match"},
}
NOT_POLLED: dict[str, object] = {
    "binding_state": "BOUND",
    "version": VERSION,
    "run_id": RUN_ID,
    "bound_last_poll_age_s": None,
}
STALE: dict[str, object] = {
    "binding_state": "BOUND",
    "version": VERSION,
    "run_id": RUN_ID,
    "last_poll_age_s": 900.0,
    "bound_last_poll_age_s": 900.0,
}


class _DaemonState:
    """The /status inputs the daemon's status provider reads."""

    def __init__(
        self,
        lifecycle: object,
        *,
        server_peer: dict[str, object] | None = None,
        client_peer: dict[str, object] | None = None,
        remote_server: bool = False,
    ) -> None:
        self.lifecycle = lifecycle
        self.coordination = None
        self.daemon_generation = "gen-1"
        self.retail_probe = None
        self._peers = {
            "server": _peer(**(server_peer or {})),
            "client": _peer(**(client_peer or {})),
        }
        self._remote_server = remote_server

    def status_snapshot(self, now: float | None = None, *, expire: bool = True):
        snapshot_row: dict[str, object] = {
            "peers": {name: dict(row) for name, row in self._peers.items()},
            "results_pending": 0,
            "fence": {},
            "daemon_generation": self.daemon_generation,
        }
        if self._remote_server:
            snapshot_row["remote_server"] = True
        return snapshot_row


class _WaitRuntime:
    """wait_for's view of the bridge: the real _world_read_not_ready on one payload."""

    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.tool_lock = asyncio.Lock()
        self.bridge_calls = 0

    async def call_bridge(self, cmd: str, args: dict, peer: str, timeout_s: float):
        self.bridge_calls += 1
        early = bridge_readiness._world_read_not_ready(
            self, cmd, self.payload, peer=peer
        )
        if early is not None:
            return early
        return {"ok": 1, "players": [{}]}

    async def lifecycle_status(self) -> dict[str, object]:
        return {"runs": []}


class OutOfMemoryMarkerTest(unittest.TestCase):
    """The engine box of this run counts as a terminal engine dialog."""

    def _rows(self, *, owner: str) -> list[dict[str, object]]:
        fake = FakeStuckWin32()
        fake.add_process(
            SERVER_PID, GAME_PATH, CREATE_TIME, ppid=None
        )
        fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        candidate: dict[str, object] = {"pid": SERVER_PID, "owner": owner}
        if owner == "managed":
            candidate["run_id"] = RUN_ID
            candidate["create_time"] = stuck_box.iso_utc(CREATE_TIME)
        return stuck_box.detect_stuck(
            [candidate], fns=fake.as_fns(), now=CREATE_TIME + 120.0
        )["stuck"]

    def test_out_of_memory_box_is_an_engine_dialog_for_a_managed_process(self) -> None:
        (row,) = self._rows(owner="managed")
        self.assertEqual(row["reason"], stuck_box.ENGINE_DIALOG_REASON)
        self.assertEqual(row["text"], OOM_TEXT)
        self.assertEqual(row["owner"], "managed")
        self.assertEqual(row["run_id"], RUN_ID)

    def test_out_of_memory_box_is_an_engine_dialog_for_a_foreign_process(self) -> None:
        (row,) = self._rows(owner="foreign")
        self.assertEqual(row["reason"], stuck_box.ENGINE_DIALOG_REASON)
        self.assertEqual(row["text"], OOM_TEXT)
        self.assertEqual(row["owner"], "foreign")


class ProcessStateFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in (
            "DayZDiag_x64.exe",
            "DayZServer_x64.exe",
            "DayZ_x64.exe",
            "CrashReporter.exe",
        ):
            (self.game / name).write_bytes(b"")
        self.paths = RuntimePaths(
            self.root / "runtime",
            self.root / "runtime" / "audit",
            self.root / "runtime" / "coordination.json",
            self.root / "runtime" / "runs.json",
        )
        self.profiles_server = self.root / "_server" / "profiles"
        self.profiles_client = self.root / "_client" / "profiles"
        self.profiles_server.mkdir(parents=True)
        self.profiles_client.mkdir(parents=True)
        self.audit = AuditSink()
        self.clock = FakeClock()
        self.coordinator = SessionCoordinator(
            time_fn=self.clock.monotonic,
            wall_time_fn=lambda: 1_800_000_000.0 + self.clock.now,
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=self.audit,
        )
        self.store = RunManifestStore(self.paths)
        self.guard = FakeGuard()
        self.launcher = FakeLauncher()
        self.diag: list[dict[str, object]] = []
        self.children: list[dict[str, object]] = []
        self.fake = FakeStuckWin32()
        self.lifecycle = self.make_lifecycle()

    def make_lifecycle(self) -> ProcessLifecycle:
        return ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": list(self.diag)},
            port_probe=lambda: {"known": True, "holders": []},
            child_probe=lambda: {"known": True, "processes": list(self.children)},
            game_path=self.game,
            launcher=self.launcher,
            argv_of=lambda _pid: [],
            stuck_fns=self.fake.as_fns(),
            stuck_wait_s=1.0,
            stuck_poll_s=0.5,
            stuck_sleep=self.clock.sleep,
            stuck_monotonic=self.clock.monotonic,
        )

    # -- run and process helpers -------------------------------------------

    def record(
        self, pid: int, role: str, create_time: float = CREATE_TIME
    ) -> ProcessRecord:
        return process_at(pid, stuck_box.iso_utc(create_time), role)

    def alive_process(
        self, pid: int, create_time: float = CREATE_TIME, *, alive: bool = True
    ) -> None:
        self.fake.add_process(pid, GAME_PATH, create_time, alive=alive)

    def add_run(
        self,
        records: list[ProcessRecord],
        *,
        state: str = "RUNNING_IDLE",
        profiles: Path | None = None,
        run_id: str = RUN_ID,
        owned: bool = False,
    ) -> RunRecord:
        run = RunRecord(
            run_id=run_id,
            owner_session_id="session-A" if owned else None,
            owner_lease_id="lease-A" if owned else None,
            state=state,
            label="mod",
            mod="@Mod",
            profiles=str(profiles or self.profiles_server),
            mission="mission",
            processes=list(records),
        )
        self.store.add(run)
        for record in records:
            self.guard.snapshots[record.pid] = snapshot(record)
        return run

    def mdmp(
        self,
        directory: Path,
        name: str,
        *,
        written: float,
    ) -> Path:
        path = directory / name
        path.write_bytes(b"\x00dump")
        os.utime(path, (written, written))
        return path

    def status_payload(
        self,
        *,
        server_peer: dict[str, object] | None = None,
        client_peer: dict[str, object] | None = None,
        remote_server: bool = False,
    ) -> dict[str, object]:
        state = _DaemonState(
            self.lifecycle,
            server_peer=server_peer,
            client_peer=client_peer,
            remote_server=remote_server,
        )
        config = SimpleNamespace(require_version=False, expected_game_version=None)
        return daemon.make_status_provider(config, state)()

    def stuck_server_setup(self, *, dump: bool = True) -> None:
        """A RUNNING_IDLE run whose server shows the Out of memory box."""
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        if dump:
            self.mdmp(self.profiles_server, DUMP_NAME, written=CREATE_TIME + 12.0)


class StuckServerTest(ProcessStateFixture):
    """A run whose server sits on the engine error box says so."""

    def test_bridge_status_gives_server_process_stuck_with_window_dump_and_hint(
        self,
    ) -> None:
        self.stuck_server_setup()
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)

        process = payload["server_peer"].get("process")
        self.assertEqual(
            process,
            {
                "state": "stuck",
                "reason": "engine_dialog",
                "title": "DayZ",
                "text": OOM_TEXT,
                "error_dump": DUMP_NAME,
                "hint": STOP_HINT,
            },
            payload["server_peer"],
        )
        self.assertNotIn("process", payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )
        ready = bridge_readiness._with_ready(payload)["ready"]
        self.assertIs(ready["ready"], False)
        self.assertEqual(ready["reason"], "server_process_stuck")

    def test_a_server_that_polled_before_and_went_stale_is_stuck_too(self) -> None:
        self.stuck_server_setup(dump=False)
        payload = self.status_payload(server_peer=STALE, client_peer=POLLING)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )
        self.assertNotIn("error_dump", payload["server_peer"]["process"])

    async def test_wait_for_players_at_least_ends_at_its_first_probe(self) -> None:
        self.stuck_server_setup()
        payload = bridge_readiness._with_ready(
            self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        )
        runtime = _WaitRuntime(payload)
        with self.assertRaises(server.ToolError) as caught:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=5.0
            )
        message = str(caught.exception)
        self.assertEqual(runtime.bridge_calls, 1)
        self.assertTrue(
            message.startswith("game_not_ready:reason=server_process_stuck"), message
        )
        self.assertIn(OOM_TEXT, message)
        self.assertIn(STOP_HINT, message)

    def test_a_crash_reporter_child_is_stuck_without_a_window(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID)
        self.fake.add_process(
            6363, r"C:\DayZ\CrashReporter.exe", CREATE_TIME + 5, ppid=SERVER_PID
        )
        self.children.append(
            {"pid": 6363, "ppid": SERVER_PID, "name": "CrashReporter.exe"}
        )
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        process = payload["server_peer"]["process"]
        self.assertEqual(process["state"], "stuck")
        self.assertEqual(process["reason"], "crash_reporter")
        self.assertEqual(process["hint"], STOP_HINT)
        self.assertNotIn("title", process)
        self.assertNotIn("text", process)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload)["reason"],
            "server_process_stuck",
        )


class GoneServerTest(ProcessStateFixture):
    """A run whose server process no longer exists, with the client alive."""

    def test_bridge_status_gives_server_process_gone(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertEqual(
            payload["server_peer"].get("process"),
            {"state": "gone", "reason": "process_not_found", "hint": STOP_HINT},
            payload["server_peer"],
        )
        self.assertNotIn("process", payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_a_stale_server_poll_names_the_gone_process(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID)
        payload = self.status_payload(server_peer=STALE, client_peer=POLLING)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_a_pid_of_another_process_created_later_is_gone_not_stuck(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        # The registered pid now belongs to a process created later, with its
        # own error box open: it is not this run's process.
        self.fake.add_process(SERVER_PID, GAME_PATH, CREATE_TIME + 900.0)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        process = payload["server_peer"]["process"]
        self.assertEqual(process["state"], "gone")
        self.assertEqual(process["reason"], "process_identity_mismatch")
        self.assertEqual(process["hint"], STOP_HINT)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_a_gone_process_names_the_newest_dump_not_older_than_its_start(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID, alive=False)
        self.mdmp(self.profiles_server, "ErrorMessage_old.mdmp", written=CREATE_TIME - 60.0)
        self.mdmp(self.profiles_server, "ErrorMessage_first.mdmp", written=CREATE_TIME)
        self.mdmp(self.profiles_server, DUMP_NAME, written=CREATE_TIME + 3.0)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertEqual(payload["server_peer"]["process"]["error_dump"], DUMP_NAME)

    def test_a_dump_older_than_the_start_is_not_named(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID, alive=False)
        self.mdmp(self.profiles_server, "ErrorMessage_old.mdmp", written=CREATE_TIME - 0.5)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("error_dump", payload["server_peer"]["process"])

    def test_the_client_profile_dump_is_not_named_for_the_server(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID, alive=False)
        self.mdmp(self.profiles_client, DUMP_NAME, written=CREATE_TIME + 5.0)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("error_dump", payload["server_peer"]["process"])


class StaleServerWithUnpolledClientTest(ProcessStateFixture):
    """A server that polled, then got stuck or died, before the client's first poll."""

    def _pair(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(CLIENT_PID)

    def test_a_server_stuck_after_its_poll_is_named_before_the_first_client_poll(
        self,
    ) -> None:
        self._pair()
        self.alive_process(SERVER_PID)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=STALE, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )

    def test_a_server_gone_after_its_poll_is_named_before_the_first_client_poll(
        self,
    ) -> None:
        self._pair()
        self.alive_process(SERVER_PID, alive=False)
        payload = self.status_payload(server_peer=STALE, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_when_both_processes_are_bad_the_server_reason_wins(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(server_peer=STALE, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_a_healthy_server_still_lets_the_client_reason_through(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID)
        payload = self.status_payload(server_peer=STALE, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_stuck_server_goes_before_a_gone_client(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID, alive=False)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=STALE, client_peer=NOT_POLLED)
        self.assertEqual(payload["client_peer"]["process"]["state"], "gone")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )

    def test_a_healthy_server_lets_a_gone_client_be_named(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(server_peer=STALE, client_peer=NOT_POLLED)
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_gone"},
        )


class ClientProcessTest(ProcessStateFixture):
    """The client's own two reasons, and the server on another machine."""

    def test_a_stuck_client_is_client_process_stuck(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")],
            profiles=self.profiles_client,
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertEqual(payload["client_peer"]["process"]["state"], "stuck")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_a_gone_client_is_client_process_gone(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(server_peer=POLLING, client_peer=STALE)
        self.assertEqual(payload["client_peer"]["process"]["state"], "gone")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_gone"},
        )

    def test_the_server_reason_goes_before_the_client_one(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_remote_server_has_no_server_process_field_and_only_the_client_reasons(
        self,
    ) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(
            server_peer=NOT_POLLED, client_peer=NOT_POLLED, remote_server=True
        )
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_gone"},
        )

    def test_the_server_read_uses_only_the_server_reasons(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID, alive=False)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness._server_read_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )

    def test_a_stuck_client_is_named_while_the_server_is_still_booting(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_a_gone_client_is_named_while_the_server_is_still_booting(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=NOT_POLLED)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_gone"},
        )


class StartingPeerProcessTest(ProcessStateFixture):
    """A binding in STARTING does not hide the other peer's process reason."""

    def _pair(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)

    def test_a_gone_client_is_named_while_the_server_binding_is_starting(self) -> None:
        self._pair()
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(
            server_peer={**NOT_POLLED, "binding_state": "STARTING"},
            client_peer=NOT_POLLED,
        )
        self.assertEqual(payload["client_peer"]["process"]["state"], "gone")
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_gone"},
        )

    def test_a_stuck_server_is_named_while_the_client_binding_is_starting(self) -> None:
        self._pair()
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(
            server_peer=NOT_POLLED,
            client_peer={**NOT_POLLED, "binding_state": "STARTING"},
        )
        self.assertEqual(payload["server_peer"]["process"]["state"], "stuck")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )

    def test_a_gone_server_goes_before_a_stuck_client_while_the_client_is_starting(
        self,
    ) -> None:
        self._pair()
        self.alive_process(SERVER_PID, alive=False)
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(
            server_peer=NOT_POLLED,
            client_peer={**NOT_POLLED, "binding_state": "STARTING"},
        )
        self.assertEqual(payload["server_peer"]["process"]["state"], "gone")
        self.assertEqual(payload["client_peer"]["process"]["state"], "stuck")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_another_block_reason_is_not_replaced(self) -> None:
        self._pair()
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(
            server_peer={**NOT_POLLED, "binding_state": "RETIRED"},
            client_peer=NOT_POLLED,
        )
        self.assertEqual(payload["client_peer"]["process"]["state"], "gone")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_retired"},
        )

    @slow_test
    def test_a_clients_own_block_reason_is_not_replaced_by_its_process(self) -> None:
        # The server is STARTING, but the client's binding has a block reason
        # of its own (one other than binding_not_ready): its gone or stuck
        # process names nothing, and the answer stays binding_not_ready.
        for binding_state, block in sorted(bridge_readiness._FENCE_BLOCK_READY.items()):
            if block == "binding_not_ready":
                continue
            for process_state in ("gone", "stuck"):
                with self.subTest(binding_state=binding_state, process=process_state):
                    self.setUp()
                    self._pair()
                    if process_state == "gone":
                        self.alive_process(CLIENT_PID, alive=False)
                    else:
                        self.fake.add_dialog(
                            CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT
                        )
                    payload = self.status_payload(
                        server_peer={**NOT_POLLED, "binding_state": "STARTING"},
                        client_peer={**NOT_POLLED, "binding_state": binding_state},
                    )
                    client_peer = payload["client_peer"]
                    assert isinstance(client_peer, dict)
                    process = client_peer["process"]
                    assert isinstance(process, dict)
                    self.assertEqual(process["state"], process_state)
                    self.assertEqual(
                        bridge_readiness.compute_bridge_ready(payload),
                        {"ready": False, "reason": "binding_not_ready"},
                    )

    def test_a_client_without_a_block_reason_of_its_own_still_names_its_process(
        self,
    ) -> None:
        # Control: a client binding in STARTING, or BOUND with no poll yet,
        # has no block reason of its own, so its gone or stuck process is
        # named as today.
        server = {
            "binding_state": "BOUND",
            "last_poll_age_s": 0.2,
            "bound_last_poll_age_s": 0.2,
            "version_state": "ok",
            "capabilities": {"state": "match"},
        }
        cases = (
            ("STARTING", "gone", "client_process_gone"),
            ("STARTING", "stuck", "client_process_stuck"),
            ("BOUND", "gone", "client_process_gone"),
            ("BOUND", "stuck", "client_process_stuck"),
        )
        for binding_state, process_state, expected in cases:
            with self.subTest(binding_state=binding_state, process=process_state):
                payload = {
                    "server_peer": dict(server),
                    "client_peer": {
                        "binding_state": binding_state,
                        "bound_last_poll_age_s": None,
                        "process": {"state": process_state},
                    },
                }
                self.assertEqual(
                    bridge_readiness.compute_bridge_ready(payload),
                    {"ready": False, "reason": expected},
                )


class NoRunProcessTest(ProcessStateFixture):
    """After a restart nobody has polled: a peer's process is still named."""

    def _pair(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)

    def test_a_gone_server_is_named_instead_of_no_run(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID, alive=False)
        payload = self.status_payload()
        self.assertEqual(payload["server_peer"]["process"]["state"], "gone")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_a_stuck_client_is_named_instead_of_no_run(self) -> None:
        self._pair()
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload()
        self.assertEqual(payload["client_peer"]["process"]["state"], "stuck")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_without_a_process_block_the_answer_stays_no_run(self) -> None:
        self._pair()
        payload = self.status_payload()
        self.assertNotIn("process", payload["server_peer"])
        self.assertNotIn("process", payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "no_run"},
        )

    def test_the_server_process_goes_first(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID, alive=False)
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload()
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    async def test_wait_for_players_at_least_names_a_stuck_server_after_a_restart(
        self,
    ) -> None:
        self._pair()
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = bridge_readiness._with_ready(self.status_payload())
        runtime = _WaitRuntime(payload)
        with self.assertRaises(server.ToolError) as caught:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=5.0
            )
        message = str(caught.exception)
        self.assertEqual(runtime.bridge_calls, 1)
        self.assertTrue(
            message.startswith("game_not_ready:reason=server_process_stuck"), message
        )
        self.assertIn(OOM_TEXT, message)
        self.assertIn(STOP_HINT, message)


class ServerReadNoRunProcessTest(ProcessStateFixture):
    """A server read with nobody polled names the server's own process."""

    def _pair(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")]
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)

    def test_a_stuck_server_is_named_by_a_server_read_instead_of_no_run(self) -> None:
        self._pair()
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload()
        self.assertEqual(payload["server_peer"]["binding_state"], None)
        self.assertEqual(payload["client_peer"]["binding_state"], None)
        self.assertEqual(payload["server_peer"]["last_poll_age_s"], None)
        self.assertEqual(payload["server_peer"]["process"]["state"], "stuck")
        self.assertEqual(
            bridge_readiness._server_read_ready(payload),
            {"ready": False, "reason": "server_process_stuck"},
        )

    def test_a_gone_server_is_named_by_a_server_read_instead_of_no_run(self) -> None:
        self._pair()
        self.alive_process(SERVER_PID, alive=False)
        payload = self.status_payload()
        self.assertEqual(payload["server_peer"]["process"]["state"], "gone")
        self.assertEqual(
            bridge_readiness._server_read_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )

    def test_without_a_process_block_a_server_read_stays_no_run(self) -> None:
        self._pair()
        payload = self.status_payload()
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness._server_read_ready(payload),
            {"ready": False, "reason": "no_run"},
        )

    def test_a_server_read_does_not_name_the_client_process(self) -> None:
        self._pair()
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload()
        self.assertEqual(payload["client_peer"]["process"]["state"], "stuck")
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness._server_read_ready(payload),
            {"ready": False, "reason": "no_run"},
        )

    def test_the_world_read_envelope_carries_text_and_hint_instead_of_no_run(
        self,
    ) -> None:
        self._pair()
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload()
        runtime = SimpleNamespace(_registered_tool_names={"bridge_status"})
        envelope = bridge_readiness._world_read_not_ready(
            runtime, "query_all_players", payload, peer="server"
        )
        self.assertIsNotNone(envelope)
        assert envelope is not None
        self.assertEqual(envelope["reason"], "server_process_stuck")
        self.assertIn("game_not_ready:reason=server_process_stuck", envelope["error"])
        self.assertIn(OOM_TEXT, envelope["error"])
        self.assertIn(STOP_HINT, envelope["error"])
        self.assertEqual(
            bridge_readiness._game_not_ready_reason(payload, "server"),
            "server_process_stuck",
        )


class DuplicateRoleRecordTest(ProcessStateFixture):
    """A replaced role keeps two records; only the live one is the role."""

    OLD_CLIENT_PID = 5353
    NEW_CREATE = CREATE_TIME + 900.0

    def _replaced_client_setup(self) -> None:
        # The old client record is still there after the replacement: its pid
        # was recycled by a newer process (gone, identity mismatch), and the
        # new client record is alive and still booting.
        self.add_run(
            [
                self.record(SERVER_PID, "server"),
                self.record(self.OLD_CLIENT_PID, "client"),
                self.record(CLIENT_PID, "client", self.NEW_CREATE),
            ],
            state="RUNNING",
            owned=True,
        )
        self.alive_process(SERVER_PID)
        self.alive_process(self.OLD_CLIENT_PID, self.NEW_CREATE + 100.0)
        self.alive_process(CLIENT_PID, self.NEW_CREATE)

    def _box(self) -> dict[str, object]:
        state = SimpleNamespace(lifecycle=self.lifecycle, coordination=None)
        return loopback._box_payload(state, "")

    def test_a_live_booting_client_record_wins_over_an_old_gone_one(self) -> None:
        self._replaced_client_setup()
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertNotIn("process", payload["client_peer"], payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_live_client_record_keeps_the_role_out_of_dead_roles(self) -> None:
        self._replaced_client_setup()
        box = self._box()
        row = next(item for item in box["runs"] if item["run_id"] == RUN_ID)
        self.assertNotIn("dead_roles", row)

    def test_a_stuck_live_client_record_is_still_named(self) -> None:
        self._replaced_client_setup()
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertEqual(payload["client_peer"]["process"]["state"], "stuck")
        self.assertEqual(payload["client_peer"]["process"]["reason"], "engine_dialog")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_a_role_is_gone_only_when_every_record_is_gone(self) -> None:
        self.add_run(
            [
                self.record(SERVER_PID, "server"),
                self.record(self.OLD_CLIENT_PID, "client"),
                self.record(CLIENT_PID, "client", self.NEW_CREATE),
            ],
            state="RUNNING",
            owned=True,
        )
        self.alive_process(SERVER_PID)
        # The old pid belongs to a newer process; the new client is gone.
        self.alive_process(self.OLD_CLIENT_PID, self.NEW_CREATE + 100.0)
        self.alive_process(CLIENT_PID, alive=False)
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertEqual(
            payload["client_peer"].get("process"),
            {
                "state": "gone",
                "reason": "process_not_found",
                "hint": STOP_HINT,
            },
            payload["client_peer"],
        )
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_gone"},
        )
        row = next(item for item in self._box()["runs"] if item["run_id"] == RUN_ID)
        self.assertEqual(row.get("dead_roles"), ["client"])

    def test_an_unreadable_record_keeps_the_role_unknown(self) -> None:
        self.add_run(
            [
                self.record(SERVER_PID, "server"),
                self.record(self.OLD_CLIENT_PID, "client"),
                self.record(CLIENT_PID, "client", self.NEW_CREATE),
            ],
            state="RUNNING",
            owned=True,
        )
        self.alive_process(SERVER_PID)
        base = self.fake.as_fns()
        self.lifecycle.stuck_fns = dataclasses.replace(
            base,
            open_process=lambda pid: None if pid == CLIENT_PID else base.open_process(pid),
            process_alive=lambda pid: True if pid == CLIENT_PID else base.process_alive(pid),
        )
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertNotIn("process", payload["client_peer"], payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )
        row = next(item for item in self._box()["runs"] if item["run_id"] == RUN_ID)
        self.assertNotIn("dead_roles", row)


class StartingReplacementTest(ProcessStateFixture):
    """A role being replaced shows STARTING while only its old record is left.

    dayz_test_run(mode="client", run_id=...) retires the client binding and
    mints a STARTING one before the new client registers its process, so the
    only record of the role is still the old client's.
    """

    OLD_CLIENT_PID = 5353
    SERVER_INSTANCE = "33333333-3333-4333-8333-333333333333"
    OLD_CLIENT_INSTANCE = "44444444-4444-4444-8444-444444444444"

    def _snapshot_payload(
        self, role: str, profiles: Path, *, old_alive: bool
    ) -> dict[str, object]:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(self.OLD_CLIENT_PID, "client")],
            state="RUNNING",
            owned=True,
        )
        self.alive_process(SERVER_PID, alive=role != "server")
        self.alive_process(self.OLD_CLIENT_PID, alive=role != "client" or old_alive)
        state = loopback.ServerState(
            "test-key", config_port=12345, time_fn=self.clock.monotonic
        )
        state.lifecycle = self.lifecycle
        state.retail_probe = lambda: {"known": True, "processes": []}
        state.install_bound_peer(
            instance=self.SERVER_INSTANCE, role="server", pid=SERVER_PID, run_id=RUN_ID
        )
        state.install_bound_peer(
            instance=self.OLD_CLIENT_INSTANCE,
            role="client",
            pid=self.OLD_CLIENT_PID,
            run_id=RUN_ID,
        )
        self.lifecycle.bindings = state
        minted, error = self.lifecycle._prepare_instance(
            RUN_ID, role, str(profiles), True
        )
        self.assertIsNone(error)
        self.assertIsInstance(minted, str)
        snapshot = state.status_snapshot()
        payload: dict[str, object] = {
            "server_peer": dict(snapshot["peers"]["server"]),
            "client_peer": dict(snapshot["peers"]["client"]),
        }
        attach_peer_process_fields(payload, self.lifecycle)
        return payload

    def test_a_client_being_replaced_does_not_publish_gone(self) -> None:
        payload = self._snapshot_payload(
            "client", self.profiles_client, old_alive=False
        )
        self.assertEqual(payload["client_peer"]["binding_state"], "STARTING")
        self.assertNotIn("process", payload["client_peer"], payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_stuck_old_client_is_still_published_during_the_replacement(self) -> None:
        self.fake.add_dialog(self.OLD_CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        payload = self._snapshot_payload(
            "client", self.profiles_client, old_alive=True
        )
        self.assertEqual(payload["client_peer"]["process"]["state"], "stuck")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_a_dialog_of_the_old_client_is_still_published_during_the_replacement(
        self,
    ) -> None:
        self.fake.add_dialog(self.OLD_CLIENT_PID, 700, title="Warning", text="No file")
        payload = self._snapshot_payload(
            "client", self.profiles_client, old_alive=True
        )
        self.assertEqual(payload["client_peer"]["process"]["state"], "dialog")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_server_being_replaced_does_not_publish_gone(self) -> None:
        payload = self._snapshot_payload(
            "server", self.profiles_server, old_alive=False
        )
        self.assertEqual(payload["server_peer"]["binding_state"], "STARTING")
        self.assertNotIn("process", payload["server_peer"], payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )


class StuckBeatsDialogTest(ProcessStateFixture):
    """Two live records of one role: a later dialog never hides a stuck one."""

    SECOND_PID = 5363

    def _pair(self) -> None:
        self.add_run(
            [
                self.record(SERVER_PID, "server"),
                self.record(CLIENT_PID, "client"),
                self.record(self.SECOND_PID, "client"),
            ],
            state="RUNNING",
            owned=True,
        )
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        self.alive_process(self.SECOND_PID)

    def test_a_later_dialog_does_not_hide_an_earlier_stuck_record(self) -> None:
        self._pair()
        self.fake.add_dialog(CLIENT_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        self.fake.add_dialog(self.SECOND_PID, 710, title="Warning", text="No file")
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        process = payload["client_peer"]["process"]
        self.assertEqual(process["state"], "stuck")
        self.assertEqual(process["reason"], "engine_dialog")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_a_stuck_record_after_a_dialog_is_kept(self) -> None:
        self._pair()
        self.fake.add_dialog(CLIENT_PID, 700, title="Warning", text="No file")
        self.fake.add_dialog(self.SECOND_PID, 710, title="DayZ", text=OOM_RAW_TEXT)
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        process = payload["client_peer"]["process"]
        self.assertEqual(process["state"], "stuck")
        self.assertEqual(process["reason"], "engine_dialog")
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "client_process_stuck"},
        )

    def test_without_a_stuck_record_the_first_dialog_is_kept(self) -> None:
        self._pair()
        self.fake.add_dialog(CLIENT_PID, 700, title="Warning", text="first")
        self.fake.add_dialog(self.SECOND_PID, 710, title="Other", text="second")
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        process = payload["client_peer"]["process"]
        self.assertEqual(process["state"], "dialog")
        self.assertEqual(process["title"], "Warning")
        self.assertEqual(process["text"], "first")


class MultipleRunsTest(ProcessStateFixture):
    """The peer's own run_id picks the run; another run never names it."""

    RUN_A = "run-a"
    RUN_B = "run-b"
    OTHER_SERVER_PID = 5153
    OTHER_CLIENT_PID = 5254

    def _two_runs(self) -> None:
        # run-a comes first in sorted order and its server is dead.
        self.add_run(
            [
                self.record(SERVER_PID, "server"),
                self.record(CLIENT_PID, "client"),
            ],
            run_id=self.RUN_A,
        )
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID)
        # run-b is the run the peers are bound to, and its server is booting.
        self.add_run(
            [
                self.record(self.OTHER_SERVER_PID, "server", CREATE_TIME + 50.0),
                self.record(self.OTHER_CLIENT_PID, "client", CREATE_TIME + 50.0),
            ],
            state="RUNNING",
            run_id=self.RUN_B,
            owned=True,
        )
        self.alive_process(self.OTHER_SERVER_PID, CREATE_TIME + 50.0)
        self.alive_process(self.OTHER_CLIENT_PID, CREATE_TIME + 50.0)

    def test_records_of_another_run_do_not_name_this_peer(self) -> None:
        self._two_runs()
        payload = self.status_payload(
            server_peer={**NOT_POLLED, "run_id": self.RUN_B},
            client_peer={**POLLING, "run_id": self.RUN_B},
        )
        self.assertNotIn("process", payload["server_peer"], payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_two_bound_server_bindings_through_the_real_snapshot_name_nobody(self) -> None:
        self._two_runs()
        state = loopback.ServerState("test-key", time_fn=self.clock.monotonic)
        state.lifecycle = self.lifecycle
        state.retail_probe = lambda: {"known": True, "processes": []}
        state.install_bound_peer(
            instance="11111111-1111-4111-8111-111111111111",
            role="server",
            pid=SERVER_PID,
            run_id=self.RUN_A,
        )
        state.install_bound_peer(
            instance="22222222-2222-4222-8222-222222222222",
            role="server",
            pid=self.OTHER_SERVER_PID,
            run_id=self.RUN_B,
        )
        snapshot = state.status_snapshot()
        server_row = snapshot["peers"]["server"]
        self.assertEqual(server_row["binding_state"], "BOUND")
        self.assertIsNone(server_row["run_id"])
        payload = {
            "server_peer": dict(server_row),
            "client_peer": dict(snapshot["peers"]["client"]),
        }
        attach_peer_process_fields(payload, self.lifecycle)
        self.assertNotIn("process", payload["server_peer"], payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_without_a_run_id_the_only_run_is_still_named(self) -> None:
        # Bindings are not persisted: after a restart the daemon has the run
        # in its manifest and no run id for the peer.
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")],
            run_id=self.RUN_A,
        )
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID)
        payload = self.status_payload(
            server_peer={**NOT_POLLED, "run_id": None},
            client_peer={**POLLING, "run_id": None},
        )
        self.assertEqual(
            payload["server_peer"].get("process"),
            {
                "state": "gone",
                "reason": "process_not_found",
                "hint": f"call dayz_test_stop(run_id={self.RUN_A})",
            },
            payload["server_peer"],
        )

    def test_the_run_named_by_the_peer_is_the_one_read(self) -> None:
        self._two_runs()
        payload = self.status_payload(
            server_peer={**NOT_POLLED, "run_id": self.RUN_A},
            client_peer={**POLLING, "run_id": self.RUN_A},
        )
        self.assertEqual(
            payload["server_peer"].get("process"),
            {
                "state": "gone",
                "reason": "process_not_found",
                "hint": f"call dayz_test_stop(run_id={self.RUN_A})",
            },
            payload["server_peer"],
        )
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "server_process_gone"},
        )


class UnchangedBehaviourTest(ProcessStateFixture):
    """What must not change: a normal start, a loading client, a plain dialog."""

    def test_a_starting_pair_with_no_window_keeps_binding_not_ready(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=NOT_POLLED)
        self.assertNotIn("process", payload["server_peer"])
        self.assertNotIn("process", payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_splash_a_console_and_a_young_starting_pair_change_nothing(self) -> None:
        start = time.time() - 5.0
        self.add_run([self.record(SERVER_PID, "server", start), self.record(CLIENT_PID, "client", start)])
        self.alive_process(SERVER_PID, start)
        self.alive_process(CLIENT_PID, start)
        self.fake.add_window(
            900,
            SERVER_PID,
            "#32770",
            text="DayZ Console version (64bit) 1.30.164484.93 : port 2302",
            children=[(901, "RichEdit20A", "")],
        )
        self.fake.add_window(910, CLIENT_PID, "#32770", text="DayZ")
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_client_that_does_not_respond_while_it_loads_changes_nothing(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        self.fake.add_window(720, CLIENT_PID, "DayZ")
        self.fake.hung.add(720)
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertNotIn("process", payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_dialog_without_a_marker_is_published_and_changes_no_reason(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID)
        self.fake.add_dialog(SERVER_PID, 700, title="Warning", text="No file")
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        process = payload["server_peer"]["process"]
        self.assertEqual(process["state"], "dialog")
        self.assertEqual(process["reason"], "dialog")
        self.assertEqual(process["title"], "Warning")
        self.assertEqual(process["text"], "No file")
        self.assertNotIn("error_dump", process)
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_role_the_run_never_started_publishes_nothing(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID)
        payload = self.status_payload(server_peer=POLLING, client_peer=NOT_POLLED)
        self.assertNotIn("process", payload["client_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_run_in_starting_or_stopping_publishes_nothing(self) -> None:
        for state in ("STARTING", "STOPPING"):
            with self.subTest(state=state):
                self.fake.windows.clear()
                self.add_run([self.record(SERVER_PID, "server")], state=state, run_id=state)
                self.alive_process(SERVER_PID)
                self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
                payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
                self.assertNotIn("process", payload["server_peer"], state)
                self.assertEqual(
                    bridge_readiness.compute_bridge_ready(payload),
                    {"ready": False, "reason": "binding_not_ready"},
                    state,
                )

    def test_a_polling_peer_is_not_looked_at(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        base = self.fake.as_fns()
        calls = {"open_process": 0, "enum_windows": 0}

        def open_process(pid: int):
            calls["open_process"] += 1
            return base.open_process(pid)

        def enum_windows(callback):
            calls["enum_windows"] += 1
            return base.enum_windows(callback)

        self.lifecycle.stuck_fns = dataclasses.replace(
            base, open_process=open_process, enum_windows=enum_windows
        )
        payload = self.status_payload(server_peer=POLLING, client_peer=POLLING)
        self.assertEqual(calls, {"open_process": 0, "enum_windows": 0})
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": True, "reason": "ready"},
        )

    def test_a_lookup_that_raises_leaves_the_answer_as_today(self) -> None:
        self.stuck_server_setup(dump=False)
        base = self.fake.as_fns()

        def raising(pid: int):
            raise RuntimeError("scan failed")

        self.lifecycle.stuck_fns = dataclasses.replace(base, open_process=raising)
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_process_that_cannot_be_opened_but_is_alive_changes_nothing(self) -> None:
        self.stuck_server_setup(dump=False)
        base = self.fake.as_fns()
        self.lifecycle.stuck_fns = dataclasses.replace(
            base, open_process=lambda _pid: None, process_alive=lambda _pid: True
        )
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_platform_without_the_stuck_scan_publishes_nothing(self) -> None:
        self.stuck_server_setup(dump=False)
        with patch.object(stuck_box, "supported", return_value=False):
            payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("process", payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_a_pid_that_turns_foreign_before_the_scan_is_not_this_role(self) -> None:
        self.add_run([self.record(SERVER_PID, "server")])
        self.alive_process(SERVER_PID)
        self.fake.add_dialog(SERVER_PID, 700, title="DayZ", text=OOM_RAW_TEXT)
        base = self.fake.as_fns()
        reads = {"create_time": 0}

        def create_time(handle: int):
            reads["create_time"] += 1
            if reads["create_time"] == 1:
                return CREATE_TIME
            # The pid now belongs to a process created later, as detect_stuck
            # sees it; its row is tagged foreign and belongs to no run.
            return CREATE_TIME + 900.0

        self.lifecycle.stuck_fns = dataclasses.replace(
            base, process_create_time=create_time
        )
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertNotIn("process", payload["server_peer"], payload["server_peer"])
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(payload),
            {"ready": False, "reason": "binding_not_ready"},
        )

    def test_the_lookup_takes_no_operation_lock(self) -> None:
        self.stuck_server_setup(dump=False)

        class _RaisingLock:
            def __enter__(self):
                raise AssertionError("the process lookup took the operation lock")

            def __exit__(self, *_exc):
                return False

            def acquire(self, *args, **kwargs):
                raise AssertionError("the process lookup took the operation lock")

            def release(self):
                return None

        self.lifecycle._operation_lock = _RaisingLock()
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertEqual(payload["server_peer"]["process"]["state"], "stuck")


@unittest.skipUnless(os.name == "nt", "real Win32 process checks")
class RealProcessAliveTest(unittest.TestCase):
    """bind_real_win32().process_alive reads access denied as alive (orphan_guard)."""

    def test_an_inaccessible_live_process_is_not_reported_gone(self) -> None:
        fns = stuck_box.bind_real_win32()
        self.assertTrue(fns.process_alive(4))
        record = process_at(4, stuck_box.iso_utc(CREATE_TIME), "server")
        self.assertIsNone(_registered_process_state(record, fns))

    def test_a_pid_that_does_not_exist_is_gone(self) -> None:
        fns = stuck_box.bind_real_win32()
        self.assertFalse(fns.process_alive(0))
        record = process_at(0, stuck_box.iso_utc(CREATE_TIME), "server")
        self.assertEqual(
            _registered_process_state(record, fns), ("gone", "process_not_found")
        )


class RegistrationTest(unittest.TestCase):
    def test_the_four_reasons_are_registered(self) -> None:
        for reason in (
            "server_process_stuck",
            "server_process_gone",
            "client_process_stuck",
            "client_process_gone",
        ):
            with self.subTest(reason=reason):
                self.assertIn(reason, bridge_readiness.READY_REASONS)
                self.assertEqual(
                    bridge_readiness._READY_NEXT_TOOLS[reason], "dayz_test_stop"
                )

    def test_the_status_description_names_them(self) -> None:
        description = server._bridge_status_description()
        for reason in (
            "server_process_stuck",
            "server_process_gone",
            "client_process_stuck",
            "client_process_gone",
        ):
            self.assertIn(reason, description)

    def test_the_status_description_names_every_reason_they_replace(self) -> None:
        description = server._bridge_status_description()
        self.assertIn(
            "in place of binding_not_ready, server_poll_stale, "
            "client_not_polling or no_run",
            description,
        )

    def test_the_new_published_codes_reach_the_enqueue_error_text(self) -> None:
        for code in (
            "server_process_stuck",
            "server_process_gone",
            "client_process_stuck",
        ):
            with self.subTest(code=code):
                self.assertIn(code, bridge_errors._PUBLISHED_NOT_READY_CODES)
                self.assertEqual(
                    server._public_enqueue_error({"error": code}),
                    f"game_not_ready:reason={code}",
                )


class ErrorTextTest(ProcessStateFixture):
    """Every game_not_ready:reason= answer carries the window and the hint."""

    def test_the_enqueue_error_carries_text_and_hint(self) -> None:
        self.stuck_server_setup()
        payload = bridge_readiness._with_ready(
            self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        )
        text = server._public_enqueue_error(
            {"error": "server_process_stuck"},
            status_snapshot=payload,
            peer="server",
        )
        self.assertIn("game_not_ready:reason=server_process_stuck", text)
        self.assertIn(OOM_TEXT, text)
        self.assertIn(STOP_HINT, text)

    def test_the_world_read_envelope_carries_text_and_hint(self) -> None:
        self.stuck_server_setup()
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        runtime = SimpleNamespace(_registered_tool_names={"bridge_status"})
        envelope = bridge_readiness._world_read_not_ready(
            runtime, "query_all_players", payload, peer="server"
        )
        self.assertIsNotNone(envelope)
        assert envelope is not None
        self.assertEqual(envelope["reason"], "server_process_stuck")
        self.assertIn(OOM_TEXT, envelope["error"])
        self.assertIn(STOP_HINT, envelope["error"])

    def test_the_peer_game_not_ready_reason_is_the_process_reason(self) -> None:
        self.stuck_server_setup()
        payload = self.status_payload(server_peer=NOT_POLLED, client_peer=POLLING)
        self.assertEqual(
            bridge_readiness._game_not_ready_reason(payload, "server"),
            "server_process_stuck",
        )


class SessionStatusDeadRolesTest(ProcessStateFixture):
    """session_status box rows name the roles that have no process any more."""

    def _box(self) -> dict[str, object]:
        state = SimpleNamespace(lifecycle=self.lifecycle, coordination=None)
        return loopback._box_payload(state, "")

    def test_a_dead_server_is_named_in_dead_roles(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID)
        box = self._box()
        row = next(item for item in box["runs"] if item["run_id"] == RUN_ID)
        self.assertEqual(row.get("dead_roles"), ["server"])

    def test_a_healthy_run_has_no_dead_roles(self) -> None:
        self.add_run([self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")])
        self.alive_process(SERVER_PID)
        self.alive_process(CLIENT_PID)
        box = self._box()
        row = next(item for item in box["runs"] if item["run_id"] == RUN_ID)
        self.assertNotIn("dead_roles", row)

    def test_a_starting_run_is_not_named_dead(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")],
            state="STARTING",
        )
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID)
        box = self._box()
        row = next(item for item in box["runs"] if item["run_id"] == RUN_ID)
        self.assertNotIn("dead_roles", row)

    def test_a_run_that_moved_to_stopping_after_the_row_names_nothing(self) -> None:
        self.add_run(
            [self.record(SERVER_PID, "server"), self.record(CLIENT_PID, "client")],
            state="STOPPING",
        )
        self.alive_process(SERVER_PID, alive=False)
        self.alive_process(CLIENT_PID, alive=False)
        box: dict[str, object] = {
            "runs": [{"run_id": RUN_ID, "state": "RUNNING_IDLE"}]
        }
        self.lifecycle._annotate_dead_roles(box)
        self.assertNotIn("dead_roles", box["runs"][0])

    def test_a_run_that_moved_to_exited_after_the_row_names_nothing(self) -> None:
        self.alive_process(SERVER_PID, alive=False)
        exited = SimpleNamespace(
            state="EXITED", processes=[self.record(SERVER_PID, "server")]
        )
        box: dict[str, object] = {
            "runs": [{"run_id": RUN_ID, "state": "RUNNING_IDLE"}]
        }
        with patch.object(self.store, "get", return_value=exited):
            self.lifecycle._annotate_dead_roles(box)
        self.assertNotIn("dead_roles", box["runs"][0])


if __name__ == "__main__":
    unittest.main()
