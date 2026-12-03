"""A launch with build=true sets an incompatible storage_1 aside, as one without build does.

With a build the daemon reserves the box first (phase reserve: the run's row is
STARTING/reserved and nothing is spawned) and starts the run after the build
(phase commit). The row exists by then, and the rotation took it for a run that
was already alive: no launch with a build set storage_1 aside, whatever mod set
had written it, and the server started over another mod set's persistence
(fb-20260829-115147-4407, fb-20260904-144835-01ae).

Real ProcessLifecycle, SessionCoordinator, box queue and dayz_test_storage over
temporary folders. No game, daemon or socket.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import dayz_test_storage, shared_box_queue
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

IDENTITY = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "A", "owner")
RUN = "11111111-1111-4111-8111-111111111111"
OPERATION = "22222222-2222-4222-8222-222222222222"
OTHER_OPERATION = "33333333-3333-4333-8333-333333333333"
# The seal of the launch, and the one of the mod set that wrote the storage.
SEAL = "a" * 64
OTHER_SEAL = "b" * 64
WORLD = b"world-and-characters"
_PREPARE = dayz_test_storage.prepare_storage


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(self.root / "shared")})
        environment.start()
        self.addCleanup(environment.stop)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        self.exe = self.game / "DayZDiag_x64.exe"
        self.exe.write_bytes(b"")
        self.mission = self.root / "mpmissions" / "dayzOffline"
        self.audit = AuditSink()
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "token-A", id_fn=lambda: "lease-A", audit=self.audit
        )
        status, acquired = self.coordinator.acquire(IDENTITY, "lifecycle")
        self.assertEqual(status, 200)
        self.token = acquired["lease_token"]
        self.store = RunManifestStore(
            RuntimePaths(
                self.root / "runtime",
                self.root / "runtime" / "audit",
                self.root / "runtime" / "coordination.json",
                self.root / "runtime" / "runs.json",
            )
        )
        self.launcher = FakeLauncher()
        self.guard = FakeGuard()
        self.clock = 1000.0
        self.retail: list[dict[str, object]] = []
        self.foreign: list[dict[str, object]] = []
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": list(self.retail)},
            diag_probe=lambda: {"known": True, "processes": list(self.foreign)},
            game_path=self.game,
            launcher=self.launcher,
            id_fn=lambda: "run-1",
        )
        self.lifecycle.monotonic_fn = lambda: self.clock
        # What the daemon had done when it looked at the storage, call by call.
        self.looks: list[dict[str, object]] = []
        rotation = patch.object(dayz_test_storage, "prepare_storage", self._prepare)
        rotation.start()
        self.addCleanup(rotation.stop)

    def _prepare(self, mission: str, **arguments: object) -> object:
        row = self.store.get(RUN)
        entries = self._queue()
        self.looks.append(
            {
                "seal": arguments["seal"],
                "spawned": len(self.launcher.calls),
                "row": None if row is None else (row.state, row.starting_phase),
                "turn": [(entry.get("state"), entry.get("run_id")) for entry in entries],
            }
        )
        return _PREPARE(mission, **arguments)

    def _queue(self) -> list[dict[str, object]]:
        path = shared_box_queue.document_path(self.root / "shared")
        if not path.is_file():
            return []
        return json.loads(path.read_text(encoding="utf-8"))["entries"]

    def arm(self, role: str, pid: int = 9001) -> None:
        self.launcher.pid = pid
        self.guard.snapshots[pid] = snapshot(process(pid, role))

    def plant(self, seal: str | None) -> None:
        """A storage_1 written by the mod set of that seal."""
        (self.mission / "storage_1" / "players").mkdir(parents=True)
        (self.mission / "storage_1" / "data.bin").write_bytes(WORLD)
        if seal is not None:
            self.marker.write_text(
                json.dumps(
                    {
                        "schema_version": dayz_test_storage.MARKER_SCHEMA_VERSION,
                        "algorithm": dayz_test_storage.MARKER_ALGORITHM,
                        "seal": seal,
                        "project": "SameMod",
                    }
                ),
                encoding="utf-8",
            )

    @property
    def marker(self) -> Path:
        return self.mission / "storage_1.modset.json"

    def tree(self) -> dict[str, bytes | None]:
        """Every file and folder of the mission, with each file's bytes."""
        found: dict[str, bytes | None] = {}
        for path in sorted(self.mission.rglob("*")):
            name = path.relative_to(self.mission).as_posix()
            found[name] = path.read_bytes() if path.is_file() else None
        return found

    def backups(self) -> list[str]:
        return sorted(
            entry.name
            for entry in self.mission.iterdir()
            if entry.is_dir() and entry.name.startswith("storage_1.modset-")
        )

    def spawn_request(self, role: str = "server", operation: str = OPERATION) -> dict[str, object]:
        """The start the sealed worker sends for a run it creates."""
        argv = [str(self.exe), "-port=2302", "-mission=" + str(self.mission)]
        if role == "server":
            argv.insert(1, "-server")
        body: dict[str, object] = {
            "argv": argv,
            "cwd": str(self.game),
            "role": role,
            "window_style": "normal",
            "label": "@SameMod " + role,
            "mod": "@SameMod",
            "profiles": str(self.root / "profiles"),
            "mission": str(self.mission),
            "storage_seal": SEAL,
            "new_run_id": RUN,
            "launch_operation_id": operation,
        }
        body["launch_request_sha256"] = hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return body

    def start(self, request: dict[str, object]) -> dict[str, object]:
        return self.lifecycle.start_run(IDENTITY, self.token, request)

    def phase(self, phase: str, role: str = "server", operation: str = OPERATION) -> dict[str, object]:
        return self.start(
            {
                "start_envelope_version": 1,
                "start_phase": phase,
                "spawn_request": self.spawn_request(role, operation),
                "shared_lock_root": str(self.root / "shared"),
                "build_lock_wait_s": 30.0,
                "server_wait_s": 0.0,
                "launch_mode": role,
            }
        )

    def reserve(self, role: str = "server") -> None:
        reserved = self.phase("reserve", role)
        self.assertEqual(
            (reserved.get("state"), reserved.get("starting_phase")), ("STARTING", "reserved"), reserved
        )

    def rotation_rows(self) -> list[dict[str, object]]:
        return [event for event in self.audit.events if event.get("event") == "lifecycle_storage_rotated"]

    def assert_set_aside(self) -> None:
        backups = self.backups()
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual((self.mission / backups[0] / "data.bin").read_bytes(), WORLD)
        self.assertFalse((self.mission / "storage_1").exists())
        row = self.store.get(RUN)
        self.assertIsNotNone(row)
        self.assertEqual(
            (row.storage_rotated, row.storage_backup, row.storage_reset_notice),
            (True, backups[0], dayz_test_storage.RESET_NOTICE),
        )
        self.assertEqual(
            [(event.get("run_id"), event.get("storage_backup")) for event in self.rotation_rows()],
            [(RUN, backups[0])],
        )


class BuildTest(_Case):
    """Reserve, build, commit: what dayz_test_run does with build=true."""

    def test_a_storage_of_another_mod_set_is_set_aside(self) -> None:
        for role in ("server", "offline"):
            with self.subTest(role=role):
                self.setUp()
                self.arm(role)
                self.plant(OTHER_SEAL)
                self.reserve(role)

                committed = self.phase("commit", role)

                self.assertEqual((committed.get("ok"), committed.get("state")), (True, "RUNNING"), committed)
                self.assertEqual(len(self.launcher.calls), 1)
                self.assert_set_aside()
                # One look, after every admission and before the spawn. The box
                # turn is the one the reservation bound to this run.
                self.assertEqual(
                    self.looks,
                    [
                        {
                            "seal": SEAL,
                            "spawned": 0,
                            "row": ("STARTING", "spawning"),
                            "turn": [("claimed", RUN)],
                        }
                    ],
                )

    def test_a_storage_nobody_sealed_is_set_aside(self) -> None:
        self.arm("server")
        self.plant(None)
        self.reserve()
        self.assertIs(self.phase("commit").get("ok"), True)
        self.assert_set_aside()

    def test_the_storage_of_the_same_mod_set_stays(self) -> None:
        self.arm("server")
        self.plant(SEAL)
        before = self.tree()
        self.reserve()

        committed = self.phase("commit")

        self.assertEqual(committed.get("state"), "RUNNING", committed)
        self.assertEqual(len(self.looks), 1)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.rotation_rows(), [])
        row = self.store.get(RUN)
        # Measured: not the null of a run whose storage nobody looked at.
        self.assertEqual(
            (row.storage_rotated, row.storage_backup, row.storage_reset_notice), (False, None, None)
        )

    def test_the_reservation_alone_looks_at_nothing(self) -> None:
        self.arm("server")
        self.plant(OTHER_SEAL)
        before = self.tree()

        self.reserve()

        self.assertEqual(self.looks, [])
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.launcher.calls, [])
        self.assertIsNone(self.store.get(RUN).storage_rotated)

    def test_a_commit_that_an_admission_refuses_looks_at_nothing(self) -> None:
        def late() -> None:
            self.clock = self.lifecycle._starting_deadlines[RUN] + 1.0

        def retail() -> None:
            self.retail = [{"pid": 4242, "name": "DayZ_x64.exe"}]

        def foreign() -> None:
            self.foreign = [{"pid": 9100, "name": "DayZDiag_x64.exe"}]

        for error, change, operation in (
            ("starting_timeout", late, OPERATION),
            ("retail_quarantine", retail, OPERATION),
            ("active_run_exists", foreign, OPERATION),
            # A commit that does not name the launch that reserved.
            ("launch_identity_conflict", lambda: None, OTHER_OPERATION),
        ):
            with self.subTest(error):
                self.setUp()
                self.arm("server")
                self.plant(OTHER_SEAL)
                before = self.tree()
                self.reserve()
                change()

                refused = self.phase("commit", operation=operation)

                self.assertEqual(refused.get("error"), error, refused)
                self.assertEqual(self.looks, [])
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.launcher.calls, [])

    def test_a_storage_that_does_not_classify_stops_the_launch(self) -> None:
        # Fail-closed, as without a build: an ambiguous journal is never a guess.
        self.arm("server")
        self.plant(OTHER_SEAL)
        for txid in ("a" * 32, "b" * 32):
            (self.mission / f"{dayz_test_storage.JOURNAL_PREFIX}{txid}{dayz_test_storage.JOURNAL_SUFFIX}").write_text(
                "{}", encoding="utf-8"
            )
        before = self.tree()
        self.reserve()

        refused = self.phase("commit")

        self.assertEqual(refused.get("error"), "storage_recovery_required", refused)
        self.assertEqual(self.launcher.calls, [])
        self.assertEqual(self.tree(), before)
        self.assertIsNone(self.store.get(RUN).storage_rotated)

    def test_a_retry_of_the_commit_does_not_set_it_aside_again(self) -> None:
        self.arm("server")
        self.plant(OTHER_SEAL)
        self.reserve()
        self.assertIs(self.phase("commit").get("ok"), True)
        # The engine has made its new world by the time the answer is lost.
        (self.mission / "storage_1").mkdir()
        (self.mission / "storage_1" / "data.bin").write_bytes(b"new world")
        before = self.tree()

        again = self.phase("commit")

        self.assertEqual((again.get("ok"), again.get("state")), (True, "RUNNING"), again)
        self.assertEqual((len(self.looks), len(self.launcher.calls)), (1, 1))
        self.assertEqual(self.tree(), before)
        self.assertEqual(len(self.rotation_rows()), 1)

    def test_a_commit_whose_spawn_fails_keeps_what_it_set_aside(self) -> None:
        self.arm("server")
        self.plant(OTHER_SEAL)
        self.reserve()

        def explode(_argv: list[str], _cwd: str, _style: str) -> object:
            raise OSError("no process")

        self.lifecycle.launcher = explode

        failed = self.phase("commit")

        self.assertIsNot(failed.get("ok"), True, failed)
        self.assert_set_aside()
        self.assertEqual(self.store.get(RUN).state, "EXITED")
        before = self.tree()
        self.assertEqual(self.phase("commit").get("error"), "launch_identity_conflict")
        self.assertEqual((len(self.looks), self.tree()), (1, before))


class OtherStartsTest(_Case):
    """What the fix must leave as it is."""

    def test_a_start_without_a_build_sets_it_aside_as_before(self) -> None:
        for role in ("server", "offline"):
            with self.subTest(role=role):
                self.setUp()
                self.arm(role)
                self.plant(OTHER_SEAL)

                started = self.start(self.spawn_request(role))

                self.assertEqual(started.get("state"), "RUNNING", started)
                self.assert_set_aside()
                self.assertEqual([look["seal"] for look in self.looks], [SEAL])

    def test_a_client_or_an_offline_on_a_live_run_looks_at_nothing(self) -> None:
        for build in (True, False):
            for role in ("client", "offline"):
                with self.subTest(build=build, role=role):
                    self.setUp()
                    self.arm("server")
                    self.plant(SEAL)
                    if build:
                        self.reserve()
                        self.assertIs(self.phase("commit").get("ok"), True)
                    else:
                        self.assertIs(self.start(self.spawn_request()).get("ok"), True)
                    # Another mod set's marker: a look would set it aside.
                    self.marker.unlink()
                    before = self.tree()
                    looks = len(self.looks)
                    self.arm(role, 9002)

                    joined = self.start(
                        {
                            "argv": [str(self.exe), "-connect=127.0.0.1", "-port=2302"],
                            "cwd": str(self.game),
                            "role": role,
                            "window_style": "normal",
                            "label": "@SameMod " + role,
                            "mod": "@SameMod",
                            "profiles": str(self.root / "client"),
                            "mission": str(self.mission),
                            "run_id": RUN,
                        }
                    )

                    self.assertEqual((joined.get("ok"), joined.get("run_id")), (True, RUN), joined)
                    self.assertEqual(len(self.launcher.calls), 2)
                    self.assertEqual(len(self.looks), looks)
                    self.assertEqual(self.tree(), before)


if __name__ == "__main__":
    unittest.main()
