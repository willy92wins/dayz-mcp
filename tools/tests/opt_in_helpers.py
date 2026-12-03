"""The daemon over temporary folders, for the opt-ins of dayz_test_run.

Real ServerState, SessionCoordinator, ProcessLifecycle, run manifest, box queue
and routes. The process, Steam, the process guard and the check of who connects
are fakes. No game, socket or sealed launcher.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import core, loopback
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator

from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate

IDENTITY = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "session-a", "owner")
RUN = "11111111-1111-4111-8111-111111111111"
OPERATION = "22222222-2222-4222-8222-222222222222"
MODS = r"P:\Mods\@CF;P:\Mods\@ExampleMod"


class OptInDaemon:
    """``game`` and ``server`` are the folders of the two Steam apps, side by side."""

    def __init__(
        self,
        case: unittest.TestCase,
        *,
        game: str = "DayZ",
        server: str | None = "DayZServer",
        require_version: bool = False,
    ) -> None:
        self.case = case
        temporary = tempfile.TemporaryDirectory()
        case.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        environment = patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(self.root / "shared")})
        environment.start()
        case.addCleanup(environment.stop)
        self.game = self.root / "common" / game
        self.game.mkdir(parents=True)
        for name in ("DayZDiag_x64.exe", "DayZ_BE.exe", "DayZ_x64.exe"):
            (self.game / name).write_bytes(b"")
        self.diag = self.game / "DayZDiag_x64.exe"
        self.retail_server = self.game.parent / (server or "DayZServer") / "DayZServer_x64.exe"
        if server is not None:
            self.retail_server.parent.mkdir()
            self.retail_server.write_bytes(b"")
        self.profiles = self.root / "ExampleMod_dev" / "_server" / "profiles"
        self.profiles.mkdir(parents=True)
        self.mission = self.root / "ExampleMod_dev" / "_server" / "mpmissions" / "dayzOffline.enoch"
        self.mission.mkdir(parents=True)
        self.audit = AuditSink()
        self.coordinator = SessionCoordinator(audit=self.audit)
        self.token = self.acquire()
        self.paths = RuntimePaths.from_env({"LOCALAPPDATA": str(self.root)})
        self.store = RunManifestStore(self.paths)
        self.launcher = FakeLauncher()
        self.guard = FakeGuard()
        self.steam = FakeSteamGate()
        self.retail: list[dict[str, object]] = []
        self.diags: list[dict[str, object]] = []
        # What the check of the connecting process answers: True for the sealed
        # launcher, anything else for the rest.
        self.peer: object = True
        self.peer_checks = 0
        self.exec_audited: list[tuple[object, ...]] = []
        # Wired as daemon.build_server_state does: the version gate is always there.
        self.state = loopback.ServerState(
            "k",
            enable_exec_enforce=True,
            version_validator=lambda version: core.version_state_for(
                version, require_version=require_version, expected_game_version=None
            )[0],
            exec_allowlist=frozenset({"Print(1)"}),
            exec_audit=lambda *row: self.exec_audited.append(row),
            coordination=self.coordinator,
            config_port=8765,
        )
        self.state.peer_accreditor = self._accredit
        self.state.retail_probe = lambda: {"known": True, "processes": list(self.retail)}
        self.lifecycle = self.make_lifecycle(self.store)
        self.state.lifecycle = self.lifecycle

    def make_lifecycle(self, store: RunManifestStore) -> ProcessLifecycle:
        return ProcessLifecycle(
            steam_gate=self.steam,
            coordinator=self.coordinator,
            manifest=store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": list(self.retail)},
            diag_probe=lambda: {"known": True, "processes": list(self.diags)},
            game_path=self.game,
            launcher=self.launcher,
            id_fn=lambda: "run-of-the-daemon",
            bindings=self.state,
            bridge_probe=self.state.status_snapshot,
        )

    def _accredit(self, _connection: object) -> object:
        self.peer_checks += 1
        if isinstance(self.peer, Exception):
            raise self.peer
        return self.peer

    def acquire(self) -> str:
        status, granted = self.coordinator.acquire(IDENTITY, "opt-ins")
        self.case.assertEqual(status, 200, granted)
        return granted["lease_token"]

    def arm(self, role: str = "server", pid: int = 9001) -> None:
        """The next spawned process has a complete identity."""
        self.launcher.pid = pid
        self.guard.snapshots[pid] = snapshot(process(pid, role))

    # --- requests, as the sealed worker writes them -------------------------

    def argv(
        self,
        *,
        exe: Path | None = None,
        mods: str = MODS,
        server_mods: str | None = None,
        server_flag: bool = True,
    ) -> list[str]:
        argv = [str(exe or self.diag)]
        if server_flag:
            argv.append("-server")
        argv += [
            "-config=" + str(self.profiles.parent / "serverDZ.cfg"),
            "-profiles=" + str(self.profiles),
            "-mission=" + str(self.mission),
            "-mod=" + mods,
            "-port=2302",
        ]
        if server_mods is not None:
            argv.append("-serverMod=" + server_mods)
        return argv

    def request(self, **changes: object) -> dict[str, object]:
        """A server start that creates its run. A change to None drops the key."""
        body: dict[str, object] = {
            "argv": self.argv(),
            "cwd": str(self.game),
            "role": "server",
            "window_style": "normal",
            "label": "@ExampleMod server",
            "mod": "@ExampleMod",
            "profiles": str(self.profiles),
            "mission": str(self.mission),
            "storage_seal": "a" * 64,
            "new_run_id": RUN,
            "launch_operation_id": OPERATION,
        }
        body.update(changes)
        body = {key: value for key, value in body.items() if value is not None}
        if "new_run_id" in body:
            body["launch_request_sha256"] = hashlib.sha256(
                json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        return body

    def envelope(self, phase: str, body: dict[str, object]) -> dict[str, object]:
        return {
            "start_envelope_version": 1,
            "start_phase": phase,
            "spawn_request": body,
            "shared_lock_root": str(self.root / "shared"),
            "build_lock_wait_s": 30.0,
            "server_wait_s": 0.0,
            "launch_mode": "server",
        }

    # --- the routes ---------------------------------------------------------

    def route(self, action: str, **body: object) -> tuple[int, dict[str, object]]:
        """POST /lifecycle/<action> through the daemon's handler; both ways cross JSON."""
        handler = loopback.Handler.__new__(loopback.Handler)
        handler.server = types.SimpleNamespace(state=self.state, log_sink=lambda _message: None)
        handler.connection = object()
        replies: list[tuple[int, dict[str, object]]] = []
        payload = json.loads(json.dumps({"identity": IDENTITY.to_payload(), **body}))
        handler._read_json = lambda: payload
        handler._json = lambda code, answer: replies.append((code, json.loads(json.dumps(answer))))
        handler._handle_lifecycle(action)
        self.case.assertEqual(len(replies), 1)
        return replies[0]

    def start(self, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        return self.route("start", lease_token=self.token, request=body)

    def start_both_ways(self, build: bool, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        """With a build the daemon gets the reservation first and the start after it."""
        if not build:
            return self.start(body)
        code, reserved = self.start(self.envelope("reserve", body))
        if code != 200:
            return code, reserved
        return self.start(self.envelope("commit", body))

    def command(self, cmd: str, args: dict[str, object] | None = None, *, lease: bool = True) -> tuple[int, dict[str, object]]:
        """A bridge command, as POST /enqueue hands it to the state."""
        return self.state.enqueue_command(
            cmd,
            args or {},
            identity_payload=IDENTITY.to_payload(),
            lease_token=self.token if lease else None,
        )

    def row(self) -> dict[str, object]:
        """The run as /lifecycle/status lists it."""
        rows = [item for item in self.route("status")[1]["runs"] if item["run_id"] == RUN]
        self.case.assertEqual(len(rows), 1)
        return rows[0]

    def stored(self) -> dict[str, object]:
        """The run as runs.json keeps it."""
        runs = json.loads(self.paths.runs_path.read_text(encoding="utf-8"))["runs"]
        rows = [item for item in runs if item["run_id"] == RUN]
        self.case.assertEqual(len(rows), 1)
        return rows[0]

    def assert_nothing_started(self) -> None:
        self.case.assertEqual(self.launcher.calls, [])
        self.case.assertEqual(self.store.list_runs(), [])
        self.case.assertFalse((self.profiles / "dayz_mcp.json").exists())
