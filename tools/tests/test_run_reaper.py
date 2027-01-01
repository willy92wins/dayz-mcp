from __future__ import annotations

from tests.steam_helpers import FakeSteamGate

import contextlib
import json
import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch


_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import (
    box_holder,
    daemon,
    dayz_test_tool,
    loopback,
    orphan_guard,
    shared_box_queue,
)
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
    _utc_epoch,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _policy,
    _sealed,
    _terminal,
)
from tests.lifecycle_helpers import stamp_launcher
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
    IDENTITY_B,
    process,
    skip_start_pauses,
    snapshot,
)


class InstallRunReaperTest(unittest.TestCase):
    """The daemon-side periodic reaper thread (daemon.install_run_reaper): reaps
    first then waits (immediate first pass), stops promptly on the shared event, and
    survives a failing pass. It never terminates a process itself: it calls
    ProcessLifecycle.reap_dead_runs and, after a pass that took runs away, the
    expire_due of the coordinator, which ends a lease whose time is up as the note
    of those runs did before, with the lock of the lifecycle taken."""

    def test_reaps_immediately_and_stops_on_event(self) -> None:
        stop = threading.Event()
        calls: list[int] = []
        logs: list[str] = []

        class FakeLifecycle:
            def reap_dead_runs(self_inner) -> list[str]:
                calls.append(1)
                stop.set()
                return ["run-x"]

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, log=logs.append, stop=stop
        )
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(any("run-x" in message for message in logs))
        # A lifecycle without a coordinator has no lease to end.
        self.assertFalse(any("failed" in message for message in logs), logs)

    def test_a_pass_that_takes_runs_away_then_ends_the_lease_whose_time_is_up(self) -> None:
        """fb-20261204-222403-1b09: the reaper notes each run that it takes away with the
        lock of the lifecycle taken, and there the coordinator only reads the clock: the
        release that the note began there waited for itself. The pass ends that lease
        after the reap, once the reap has let go of its lock."""
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls: list[str] = []

        class FakeCoordinator:
            def expire_due(self_inner) -> tuple[str, ...]:
                calls.append("expire_due")
                return ()

        class FakeLifecycle:
            coordinator = FakeCoordinator()

            def reap_dead_runs(self_inner) -> list[str]:
                calls.append("reap")
                stop.set()
                return ["run-x"]

        thread = daemon.install_run_reaper(FakeLifecycle(), interval_s=0.01, stop=stop)
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["reap", "expire_due"])

    def test_a_pass_that_takes_nothing_away_leaves_the_lease_alone(self) -> None:
        """Found in review: ending the lease in every pass raced with the requests and
        the idle warden that end it too, and with the exit of an idle daemon. A pass
        that took no run away leaves the lease to them, as before 1b09."""
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls: list[str] = []

        class FakeCoordinator:
            def expire_due(self_inner) -> tuple[str, ...]:
                calls.append("expire_due")
                return ()

        class FakeLifecycle:
            coordinator = FakeCoordinator()

            def reap_dead_runs(self_inner) -> list[str]:
                calls.append("reap")
                if calls.count("reap") == 2:
                    stop.set()
                return []

        thread = daemon.install_run_reaper(FakeLifecycle(), interval_s=0.01, stop=stop)
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["reap", "reap"])

    def test_a_failing_pass_or_end_of_a_lease_does_not_stop_the_reaper(self) -> None:
        """A reap that fails ends no lease. A pass whose reap took runs away ends the
        lease even when what comes after the reap fails. An end of a lease that fails,
        or that says it degraded, is logged, and the next pass goes on."""
        stop = threading.Event()
        self.addCleanup(stop.set)
        calls: list[str] = []
        logs: list[str] = []

        class FakeCoordinator:
            def expire_due(self_inner) -> tuple[str, ...]:
                calls.append("expire_due")
                if calls.count("expire_due") == 1:
                    raise RuntimeError("audit")
                stop.set()
                return ("cleanup_timeout",)

        class FakeLifecycle:
            coordinator = FakeCoordinator()

            def reap_dead_runs(self_inner) -> list[str]:
                calls.append("reap")
                if calls.count("reap") == 1:
                    raise RuntimeError("boom")
                return ["run-x"]

            def expire_due_starting(self_inner) -> None:
                if calls.count("reap") == 2:
                    raise RuntimeError("starting")

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, log=logs.append, stop=stop
        )
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["reap", "reap", "expire_due", "reap", "expire_due"])
        self.assertTrue(any("pass failed: boom" in message for message in logs), logs)
        self.assertTrue(any("pass failed: starting" in message for message in logs), logs)
        self.assertTrue(any("expire_due failed" in message for message in logs), logs)
        self.assertTrue(any("cleanup_timeout" in message for message in logs), logs)

    def test_a_failing_pass_does_not_kill_the_thread(self) -> None:
        stop = threading.Event()
        state = {"passes": 0}
        logs: list[str] = []

        class FakeLifecycle:
            def reap_dead_runs(self_inner) -> list[str]:
                state["passes"] += 1
                if state["passes"] == 1:
                    raise RuntimeError("boom")
                stop.set()
                return []

        thread = daemon.install_run_reaper(
            FakeLifecycle(), interval_s=0.01, log=logs.append, stop=stop
        )
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(state["passes"], 2)
        self.assertTrue(any("pass failed" in message for message in logs))


class RunReaperCoordinatorWakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in ("DayZDiag_x64.exe", "DayZ_BE.exe", "DayZ_x64.exe", "DayZServer_x64.exe"):
            (self.game / name).write_bytes(b"")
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
        self.launcher = FakeLauncher()
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=self.game,
            launcher=self.launcher,
            id_fn=lambda: "run-1",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def add_run(self, record, *, owner: str | None = "A", state: str = "RUNNING"):
        run = RunRecord(
            "run-existing",
            owner,
            "lease-A" if owner else None,
            state,
            "same",
            "@SameMod",
            "profiles",
            "mission",
            [record],
        )
        self.store.add(run)
        return run

    def _dead(self, pid: int) -> None:
        self.guard.snapshots[pid] = {"error": "process_not_found", "exit_code": 4}

    def test_note_run_reaped_wakes_condition_waiters(self) -> None:
        coordinator = SessionCoordinator()
        woke = threading.Event()
        entered = threading.Event()

        def waiter() -> None:
            with coordinator._condition:
                entered.set()
                coordinator._condition.wait(30.0)
            woke.set()

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(timeout=1.0))
        deadline = time.monotonic() + 1.0
        while thread.is_alive() and time.monotonic() < deadline:
            coordinator.note_run_reaped("sess-a")
            thread.join(timeout=0.05)
        self.assertFalse(thread.is_alive())
        self.assertTrue(woke.is_set())

    def test_reap_drops_box_claim_of_owner_session(self) -> None:
        claimed = self.coordinator.box_wait_touch(IDENTITY_A, claim=True)
        self.assertTrue(claimed.get("box_claimed"))
        self.assertTrue(self.coordinator.box_is_claimed())
        self.assertTrue(self.coordinator.box_blocks_start(IDENTITY_B))
        self.add_run(process(48976), owner="A", state="RUNNING")
        self._dead(48976)
        self.assertEqual(self.lifecycle.reap_dead_runs(), ["run-existing"])
        self.assertFalse(self.coordinator.box_is_claimed())
        self.assertFalse(self.coordinator.box_blocks_start(IDENTITY_B))

    def test_reap_does_not_drop_active_lease(self) -> None:
        self.assertIsNotNone(self.coordinator.snapshot_payload()["active"])
        self.coordinator.note_run_reaped(IDENTITY_A.session_id)
        active = self.coordinator.snapshot_payload()["active"]
        self.assertIsNotNone(active)
        self.assertEqual(active["lease_id"], "lease-A")
        self.assertTrue(
            self.coordinator.authorize(IDENTITY_A, self.token_a, "world_spawn").allowed
        )

    def test_reap_wake_is_audited(self) -> None:
        before = len(self.audit.events)
        self.coordinator.note_run_reaped(IDENTITY_A.session_id)
        events = [event for event in self.audit.events[before:] if event.get("event") == "run_reaped_wake"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].get("decision"), "woke")
        self.assertEqual(events[0].get("owner_session"), IDENTITY_A.session_id)

    def test_reap_invalidates_box_occupancy_cache(self) -> None:
        self.add_run(process(48976), owner="A", state="RUNNING")
        before = self.lifecycle.box_occupancy()
        self.assertTrue(before["occupied"])
        self.assertEqual([run["run_id"] for run in before["runs"]], ["run-existing"])
        self.assertIsNotNone(self.lifecycle._box_cache)
        self._dead(48976)
        self.assertEqual(self.lifecycle.reap_dead_runs(), ["run-existing"])
        self.assertIsNone(self.lifecycle._box_cache)
        after = self.lifecycle.box_occupancy()
        self.assertFalse(after["occupied"])
        self.assertEqual(after["runs"], [])


class ReapPastAnotherInstallTest(unittest.TestCase):
    """fb-20261103-194855-5394: the 1.30 daemon kept a run whose processes had
    exited until a DayZ of LIVE, launched by the other daemon from another
    install, exited too. start_run launches only game_path's DayZDiag_x64.exe,
    so a DayZ whose image is another file cannot be a survivor of a run here."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ Exp"
        self.other = self.root / "DayZ"
        for folder in (self.game, self.other):
            folder.mkdir()
            for name in ("DayZDiag_x64.exe", "DayZServer_x64.exe"):
                # Distinct bytes, so no two of them are one file.
                (folder / name).write_bytes(f"{folder.name}/{name}".encode())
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
        self.diag: list[dict[str, object]] = []
        self.images: dict[int, object] = {}
        self.store.add(
            RunRecord(
                "run-dead",
                None,
                None,
                "RUNNING_IDLE",
                "same",
                "@SameMod",
                "profiles",
                "mission",
                [process(152944, "server"), process(153208)],
            )
        )
        for pid in (152944, 153208):
            self.guard.snapshots[pid] = {"error": "process_not_found", "exit_code": 4}

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _lifecycle(self, **probes: object) -> ProcessLifecycle:
        return ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": list(self.diag)},
            game_path=self.game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
            **probes,
        )

    def _image_of(self, pid: int) -> object:
        image = self.images[pid]
        if isinstance(image, BaseException):
            raise image
        return image

    def _dayz(self, pid: int, image: object, name: str = "DayZDiag_x64.exe") -> None:
        self.diag.append({"pid": pid, "name": name})
        self.images[pid] = str(image) if isinstance(image, Path) else image

    def _assert_held(self, lifecycle: ProcessLifecycle) -> None:
        self.assertEqual(lifecycle.reap_dead_runs(), [])
        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")

    def test_a_dayz_of_another_install_does_not_hold_the_reap(self) -> None:
        self._dayz(151392, self.other / "DayZDiag_x64.exe")
        self._dayz(146292, self.other / "DayZDiag_x64.exe")
        self._dayz(70001, self.game / "DayZServer_x64.exe", "DayZServer_x64.exe")
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])

        self.assertEqual(self.store.get("run-dead").state, "EXITED")
        reaped = [event for event in self.audit.events if event.get("event") == "run_reaped"]
        self.assertEqual(len(reaped), 1)
        self.assertEqual(reaped[0]["reason"], "all_processes_gone_or_foreign")
        self.assertEqual(reaped[0]["gone_pids"], [152944, 153208])

    def test_the_agent_reap_retires_past_another_install(self) -> None:
        self._dayz(151392, self.other / "DayZDiag_x64.exe")
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result, {"ok": True, "run_id": "run-dead", "state": "EXITED"})

    def test_a_dayz_of_this_install_still_holds_the_reap(self) -> None:
        self._dayz(151392, self.other / "DayZDiag_x64.exe")
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self._assert_held(self._lifecycle(image_path_of=self._image_of))

    def test_this_install_under_another_name_still_holds_the_reap(self) -> None:
        # One file under two spellings, as a subst drive and its target are.
        alias = self.root / "alias.exe"
        os.link(self.game / "DayZDiag_x64.exe", alias)
        self._dayz(160000, alias)
        self._assert_held(self._lifecycle(image_path_of=self._image_of))

    def test_an_image_that_cannot_be_compared_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.root / "removed" / "DayZDiag_x64.exe")
        self._assert_held(self._lifecycle(image_path_of=self._image_of))

    def test_an_unread_image_still_holds_the_reap(self) -> None:
        self._dayz(160000, None)
        self._assert_held(self._lifecycle(image_path_of=self._image_of))

    def test_an_image_probe_that_fails_still_holds_the_reap(self) -> None:
        self._dayz(160000, PermissionError(5, "Access is denied"))
        self._assert_held(self._lifecycle(image_path_of=self._image_of))

    def test_an_unknown_snapshot_still_holds_the_reap(self) -> None:
        lifecycle = self._lifecycle(image_path_of=self._image_of)
        lifecycle.diag_probe = lambda: {"known": False, "processes": []}
        self._assert_held(lifecycle)

    def test_without_an_image_probe_every_dayz_holds_the_reap(self) -> None:
        self._dayz(151392, self.other / "DayZDiag_x64.exe")
        self._assert_held(self._lifecycle())

    def test_the_reap_witness_names_only_a_dayz_of_this_install(self) -> None:
        self._dayz(151392, self.other / "DayZDiag_x64.exe")
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        self.assertEqual(
            lifecycle.launched_processes_still_alive("run-dead"), ("160000:diag",)
        )
        self.assertEqual(
            lifecycle.reap_rejection_witness("run-dead"), ("alive", ("160000:diag",))
        )

    def test_the_reap_witness_reads_another_install_as_clean(self) -> None:
        self._dayz(151392, self.other / "DayZDiag_x64.exe")
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        self.assertEqual(lifecycle.launched_processes_still_alive("run-dead"), ())
        self.assertEqual(lifecycle.reap_rejection_witness("run-dead"), ("clean", ()))

    def test_a_diag_pid_that_identity_reports_gone_does_not_hold_the_reap(self) -> None:
        """issue #660: a diag row for a pid gone by identity holds nothing.

        The diag scan is a name census: it can still list the pid of a process
        that exited while a handle keeps it, or a pid now reused. The identity
        guard answers process_not_found for it, so it is not a survivor of the
        run: the witness does not name it and the reap is not refused.
        """

        # The registered server gone by identity, plus a pid nobody registered.
        self._dayz(152944, self.game / "DayZDiag_x64.exe")
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.guard.snapshots[160000] = {"error": "process_not_found", "exit_code": 4}
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        self.assertEqual(lifecycle.launched_processes_still_alive("run-dead"), ())
        self.assertEqual(lifecycle.reap_rejection_witness("run-dead"), ("clean", ()))
        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])
        self.assertEqual(self.store.get("run-dead").state, "EXITED")

    def test_the_agent_reap_retires_past_a_diag_pid_gone_by_identity(self) -> None:
        self._dayz(152944, self.game / "DayZDiag_x64.exe")
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result, {"ok": True, "run_id": "run-dead", "state": "EXITED"})

    def test_a_diag_pid_the_guard_reads_live_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.guard.snapshots[160000] = {
            "pid": 160000,
            "creation_time_utc": "2026-07-15T00:00:00.000000Z",
            "executable_sha256": "a" * 64,
            "command_line_sha256": "b" * 64,
            "identity_scheme": "psutil-argv-v2",
            "identity_complete": True,
            "exit_code": 0,
        }
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        self.assertEqual(
            lifecycle.launched_processes_still_alive("run-dead"), ("160000:diag",)
        )
        self.assertEqual(
            lifecycle.reap_rejection_witness("run-dead"), ("alive", ("160000:diag",))
        )
        self._assert_held(lifecycle)

    def test_an_unavailable_guard_on_a_diag_pid_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.guard.snapshots[160000] = {"error": "guard_unavailable", "exit_code": 3}
        lifecycle = self._lifecycle(image_path_of=self._image_of)

        self.assertEqual(
            lifecycle.launched_processes_still_alive("run-dead"), ("160000:diag",)
        )
        self._assert_held(lifecycle)

    def test_the_daemon_lifecycle_reads_process_images(self) -> None:
        state = loopback.ServerState("key")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "appdata")}):
            daemon._activate_server_coordination(state, "new-generation")

        self.assertIs(state.lifecycle.image_path_of, orphan_guard.full_image_path_of)


class ReapPastAnotherHolderTest(ReapPastAnotherInstallTest):
    """fb-20261222-172046-9956: a run closed by hand stayed RUNNING_IDLE for 50
    minutes because external turns on the same install kept a DayZ alive, each one
    seconds after the last. A DayZ of this install that is accounted for by another
    holder cannot be a survivor of the run; one that nobody accounts for still can."""

    OLD = "2026-12-22T16:34:00.000000Z"
    CLAIMED = "2026-12-22T16:53:50.000000Z"
    LATER = "2026-12-22T16:54:10.000000Z"

    def setUp(self) -> None:
        super().setUp()
        shared = self.root / "shared"
        shared.mkdir()
        patcher = patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(shared)})
        patcher.start()
        self.addCleanup(patcher.stop)
        run = self.store.get("run-dead")
        run.processes = [
            replace(record, creation_time_utc=self.OLD) for record in run.processes
        ]
        self.store.replace(run)

    def _ours(self, pid: int, created: str | None) -> None:
        self._dayz(pid, self.game / "DayZDiag_x64.exe")
        self.guard.snapshots[pid] = {"pid": pid, "creation_time_utc": created}

    def _turn(self, *, kind: str = "external", claim: bool = True) -> None:
        at = _utc_epoch(self.CLAIMED)
        me = shared_box_queue.default_snapshot(os.getpid())["creation_time_utc"]
        entry = {
            "ticket": "t-1",
            "kind": kind,
            "instance": "external",
            "holder": "lfv-remoto",
            "purpose": "LFV",
            "session_id": "external:1",
            "owner_pid": os.getpid(),
            "owner_created": me,
            "state": "claimed" if claim else "waiting",
            "run_id": None,
            "created_at": at,
            "touched_at": time.time(),
            "claimed_at": at if claim else None,
            "ttl_s": (
                shared_box_queue.CLAIM_TTL_S if claim else shared_box_queue.WAITING_TTL_S
            ),
        }
        document = {"version": shared_box_queue.VERSION, "entries": [entry]}
        text = json.dumps(document)
        self.assertIsNotNone(shared_box_queue.parse_document(text))
        shared_box_queue.document_path().write_text(text, encoding="utf-8")

    def _holder(self, pid: int, run_id: str) -> None:
        with patch.object(box_holder, "_process_id", return_value=os.getpid() + 1):
            box_holder.publish(
                holder="s-2",
                purpose="their run",
                run_id=run_id,
                processes={pid: _utc_epoch(self.LATER)},
            )

    def _held(self) -> None:
        lifecycle = self._lifecycle(image_path_of=self._image_of)
        self._assert_held(lifecycle)
        self.assertEqual(lifecycle.reap_rejection_witness("run-dead")[0], "alive")

    def test_the_dayz_of_an_external_turn_does_not_hold_the_reap(self) -> None:
        self._ours(160000, self.LATER)
        self._turn()
        lifecycle = self._lifecycle(image_path_of=self._image_of)
        self.assertEqual(lifecycle.reap_rejection_witness("run-dead"), ("clean", ()))
        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])
        self.assertEqual(self.store.get("run-dead").state, "EXITED")
        self.assertEqual(self.guard.terminate_calls, [])

    def test_the_agent_reap_retires_past_an_external_turn(self) -> None:
        self._ours(160000, self.LATER)
        self._turn()
        lifecycle = self._lifecycle(image_path_of=self._image_of)
        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")
        self.assertEqual(result, {"ok": True, "run_id": "run-dead", "state": "EXITED"})

    def test_a_dayz_older_than_the_turn_still_holds_the_reap(self) -> None:
        self._ours(160000, "2026-12-22T16:53:49.000000Z")
        self._turn()
        self._held()

    def test_one_dayz_nobody_accounts_for_still_holds_the_reap(self) -> None:
        self._ours(160000, self.LATER)
        self._ours(160001, self.OLD)
        self._turn()
        self._held()

    def test_a_dayz_with_no_turn_still_holds_the_reap(self) -> None:
        self._ours(160000, self.LATER)
        self._held()

    def test_a_turn_still_waiting_accounts_for_nothing(self) -> None:
        self._ours(160000, self.LATER)
        self._turn(claim=False)
        self._held()

    def test_a_turn_of_an_mcp_launch_accounts_for_nothing(self) -> None:
        self._ours(160000, self.LATER)
        self._turn(kind="mcp")
        self._held()

    def test_a_run_with_a_process_newer_than_the_turn_is_held(self) -> None:
        run = self.store.get("run-dead")
        run.processes[1] = replace(run.processes[1], creation_time_utc=self.LATER)
        self.store.replace(run)
        self._ours(160000, self.LATER)
        self._turn()
        self._held()

    def test_an_unread_creation_time_still_holds_the_reap(self) -> None:
        self._ours(160000, None)
        self._turn()
        self._held()

    def test_an_unreadable_queue_still_holds_the_reap(self) -> None:
        self._ours(160000, self.LATER)
        shared_box_queue.document_path().write_text("{", encoding="utf-8")
        self._held()

    def test_the_dayz_of_another_daemon_does_not_hold_the_reap(self) -> None:
        self._ours(160000, self.LATER)
        self._holder(160000, "their-run")
        lifecycle = self._lifecycle(image_path_of=self._image_of)
        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])

    def test_a_record_an_older_daemon_left_for_this_run_still_holds_it(self) -> None:
        self._ours(160000, self.LATER)
        self._holder(160000, "run-dead")
        self._held()

    def test_a_record_that_names_this_run_beats_the_turn(self) -> None:
        self._ours(160000, self.LATER)
        self._turn()
        self._holder(160000, "run-dead")
        self._held()

    def test_an_unreadable_holder_record_beats_the_turn(self) -> None:
        self._ours(160000, self.LATER)
        self._turn()
        self._holder(160000, "their-run")
        for path in (self.root / "shared").glob("box-holder.*.json"):
            path.write_text("{", encoding="utf-8")
        self._held()

    def test_the_turn_accounts_for_nothing_when_the_run_is_unreconciled(self) -> None:
        run = self.store.get("run-dead")
        run.state = "UNRECONCILED"
        self.store.replace(run)
        self._ours(160000, self.LATER)
        self._turn()
        lifecycle = self._lifecycle(image_path_of=self._image_of)
        self.assertEqual(lifecycle.reap_dead_runs(), [])
        self.assertEqual(self.store.get("run-dead").state, "UNRECONCILED")
        self.assertEqual(lifecycle.reap_rejection_witness("run-dead")[0], "alive")

    def test_a_dayz_as_old_as_the_claim_still_holds_the_reap(self) -> None:
        self._ours(160000, self.CLAIMED)
        self._turn()
        self._held()

    def test_an_unreadable_holder_record_still_holds_the_reap(self) -> None:
        self._ours(160000, self.LATER)
        self._holder(160000, "their-run")
        for path in (self.root / "shared").glob("box-holder.*.json"):
            path.write_text("{", encoding="utf-8")
        self._held()


def _alias_folder(target: Path, alias: Path) -> bool:
    """Another spelling of a folder: a symbolic link, or a junction when the
    account may not create one."""
    try:
        os.symlink(target, alias, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(alias))
        return True
    except Exception:
        return False


class ReapPastAnotherFolderTest(ReapPastAnotherInstallTest):
    """fb-20261223-191218-3477: a dead run stayed in the manifest while a DayZ
    started by hand from the same install was open. Every DayZ of a run names
    its folder with -profiles=: <dev_root>\\_server\\<leaf> for a server and
    <dev_root>\\_client\\<leaf> for a client or an offline run. A DayZ whose
    folder is neither the run's nor the same leaf under the other parent is
    not a survivor of the run and no longer holds the reap."""

    CREATED = "2026-12-22T16:54:10.000000Z"

    def setUp(self) -> None:
        super().setUp()
        self.dev = self.root / "dev"
        self.leaf = "run-a"
        self.server_folder = self.dev / "_server" / self.leaf
        self.client_folder = self.dev / "_client" / self.leaf
        self.elsewhere = self.root / "otherdev" / "_server" / "run-b"
        for folder in (self.server_folder, self.client_folder, self.elsewhere):
            folder.mkdir(parents=True)
        run = self.store.get("run-dead")
        run.profiles = str(self.server_folder)
        self.store.replace(run)
        self.argvs: dict[int, object] = {}
        shared = self.root / "shared"
        shared.mkdir()
        patcher = patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(shared)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _argv_of(self, pid: int) -> object:
        argv = self.argvs.get(pid)
        if isinstance(argv, BaseException):
            raise argv
        return argv

    def _lifecycle(self, **probes: object) -> ProcessLifecycle:
        probes.setdefault("argv_of", self._argv_of)
        return super()._lifecycle(**probes)

    def _probed(self) -> ProcessLifecycle:
        return self._lifecycle(image_path_of=self._image_of)

    def _dayz_in(self, pid: int, folder: object) -> None:
        self._dayz(pid, self.game / "DayZDiag_x64.exe")
        self.argvs[pid] = ["DayZDiag_x64.exe", f"-profiles={folder}"]

    def _held(self) -> None:
        lifecycle = self._probed()
        self.assertEqual(lifecycle.reap_dead_runs(), [])
        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")
        self.assertEqual(
            lifecycle.reap_rejection_witness("run-dead"), ("alive", ("160000:diag",))
        )

    def _row(self, lifecycle: ProcessLifecycle) -> dict[str, object]:
        payload = lifecycle.status(IDENTITY_A)
        rows = [
            row for row in payload["runs"] if row.get("run_id") == "run-dead"
        ]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _holder(self, pid: int, run_id: str) -> None:
        with patch.object(box_holder, "_process_id", return_value=os.getpid() + 1):
            box_holder.publish(
                holder="s-2",
                purpose="their run",
                run_id=run_id,
                processes={pid: _utc_epoch(self.CREATED)},
            )

    def test_a_dayz_of_another_profiles_folder_does_not_hold_the_reap(self) -> None:
        self._dayz_in(160000, self.elsewhere)
        lifecycle = self._probed()

        self.assertEqual(lifecycle.reap_rejection_witness("run-dead"), ("clean", ()))
        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])

        self.assertEqual(self.store.get("run-dead").state, "EXITED")
        self.assertEqual(self.guard.terminate_calls, [])

    def test_the_agent_reap_retires_past_another_profiles_folder(self) -> None:
        self._dayz_in(160000, self.elsewhere)
        lifecycle = self._probed()

        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result, {"ok": True, "run_id": "run-dead", "state": "EXITED"})
        self.assertEqual(self.guard.terminate_calls, [])

    def test_a_dayz_of_the_runs_own_profiles_folder_still_holds_the_reap(self) -> None:
        self._dayz_in(160000, self.server_folder)
        self._held()

    def test_a_dayz_of_the_sibling_profiles_folder_still_holds_the_reap(self) -> None:
        self._dayz_in(160000, self.client_folder)
        self._held()

    def test_a_client_run_is_held_by_its_sibling_server_folder(self) -> None:
        run = self.store.get("run-dead")
        run.profiles = str(self.client_folder)
        self.store.replace(run)
        self._dayz_in(160000, self.server_folder)
        self._held()

    def test_another_spelling_of_the_runs_folder_still_holds_the_reap(self) -> None:
        alias = self.root / "alias"
        if not _alias_folder(self.server_folder, alias):
            self.skipTest("this machine allows no junction or symbolic link")
        self._dayz_in(160000, alias)
        self._held()

    def test_an_argv_that_cannot_be_read_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.argvs[160000] = PermissionError(5, "Access is denied")
        self._held()

    def test_an_unread_argv_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.argvs[160000] = None
        self._held()

    def test_an_argv_without_profiles_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.argvs[160000] = ["DayZDiag_x64.exe", "-server", "-port=2302"]
        self._held()

    def test_a_relative_profiles_folder_still_holds_the_reap(self) -> None:
        self._dayz(160000, self.game / "DayZDiag_x64.exe")
        self.argvs[160000] = ["DayZDiag_x64.exe", r"-profiles=_server\run-a"]
        self._held()

    def test_a_profiles_folder_that_does_not_exist_still_holds_the_reap(self) -> None:
        self._dayz_in(160000, self.root / "gone" / "_server" / "run-a")
        self._held()

    def test_a_run_whose_profiles_is_no_role_folder_still_holds_the_reap(self) -> None:
        run = self.store.get("run-dead")
        run.profiles = str(self.root / "elsewhere" / self.leaf)
        self.store.replace(run)
        (self.root / "elsewhere" / self.leaf).mkdir(parents=True)
        self._dayz_in(160000, self.elsewhere)

        self.assertEqual(self._probed().reap_dead_runs(), [])
        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")

    def test_a_relative_run_profiles_still_holds_the_reap(self) -> None:
        run = self.store.get("run-dead")
        run.profiles = r"_server\run-a"
        self.store.replace(run)
        self._dayz_in(160000, self.elsewhere)

        self.assertEqual(self._probed().reap_dead_runs(), [])

    def test_a_run_profiles_that_cannot_be_compared_still_holds_the_reap(self) -> None:
        run = self.store.get("run-dead")
        run.profiles = str(self.server_folder) + "\x00tail"
        self.store.replace(run)
        self._dayz_in(160000, self.elsewhere)

        self.assertEqual(self._probed().reap_dead_runs(), [])
        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")

    def test_an_unreconciled_run_is_retired_past_another_profiles_folder(self) -> None:
        run = self.store.get("run-dead")
        run.state = "UNRECONCILED"
        self.store.replace(run)
        self._dayz_in(160000, self.elsewhere)

        self.assertEqual(self._probed().reap_dead_runs(), ["run-dead"])
        self.assertEqual(self.store.get("run-dead").state, "EXITED")

    def test_a_holder_record_of_this_run_beats_the_profiles_folder(self) -> None:
        self._dayz_in(160000, self.elsewhere)
        self.guard.snapshots[160000] = {
            "pid": 160000,
            "creation_time_utc": self.CREATED,
        }
        self._holder(160000, "run-dead")

        self._held()

    def test_a_holder_record_of_this_run_beats_the_folder_without_a_creation_time(
        self,
    ) -> None:
        self._dayz_in(160000, self.elsewhere)
        self.guard.snapshots[160000] = {"error": "guard_unavailable", "exit_code": 3}
        self._holder(160000, "run-dead")

        self._held()

    def test_an_unreadable_holder_record_beats_the_folder_without_a_creation_time(
        self,
    ) -> None:
        self._dayz_in(160000, self.elsewhere)
        self.guard.snapshots[160000] = {"error": "guard_unavailable", "exit_code": 3}
        self._holder(160000, "their-run")
        for path in (self.root / "shared").glob("box-holder.*.json"):
            path.write_text("{", encoding="utf-8")

        self._held()

    def test_a_dayz_of_another_profiles_folder_is_accounted_for_despite_another_runs_record_without_a_creation_time(
        self,
    ) -> None:
        self._dayz_in(160000, self.elsewhere)
        self.guard.snapshots[160000] = {"error": "guard_unavailable", "exit_code": 3}
        self._holder(160000, "their-run")

        lifecycle = self._probed()

        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])
        self.assertEqual(self.store.get("run-dead").state, "EXITED")

    def test_a_dayz_in_the_runs_own_folder_holds_the_reap_despite_another_runs_record_without_a_creation_time(
        self,
    ) -> None:
        self._dayz_in(160000, self.server_folder)
        self.guard.snapshots[160000] = {"error": "guard_unavailable", "exit_code": 3}
        self._holder(160000, "their-run")

        self._held()
        lifecycle = self._probed()
        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result.get("error"), "run_not_reapable")
        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")

    def test_the_refusal_names_the_dayz_that_holds_the_reap(self) -> None:
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()

        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result.get("error"), "run_not_reapable")
        self.assertEqual(result.get("reason"), "manual_cleanup_required")
        self.assertEqual(
            result.get("processes"), [{"pid": 160000, "profiles": "run-a"}]
        )
        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")

    def test_the_refusal_names_every_dayz_that_holds_the_reap(self) -> None:
        self._dayz_in(160001, self.client_folder)
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()

        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result.get("error"), "run_not_reapable")
        self.assertEqual(
            result.get("processes"),
            [
                {"pid": 160000, "profiles": "run-a"},
                {"pid": 160001, "profiles": "run-a"},
            ],
        )

    def test_a_dayz_listed_twice_holds_the_reap_once(self) -> None:
        self._dayz_in(160000, self.server_folder)
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()

        result = lifecycle.reap_dead_run(IDENTITY_A, self.token_a, "run-dead")

        self.assertEqual(result.get("error"), "run_not_reapable")
        self.assertEqual(
            result.get("processes"), [{"pid": 160000, "profiles": "run-a"}]
        )

    def test_the_status_row_remembers_what_holds_the_retirement(self) -> None:
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()

        self.assertEqual(lifecycle.reap_dead_runs(), [])

        self.assertEqual(
            self._row(lifecycle).get("retire_blocked"),
            {
                "reason": "manual_cleanup_required",
                "processes": [{"pid": 160000, "profiles": "run-a"}],
            },
        )

    def test_status_reads_the_memory_without_a_scan_or_a_manifest_write(self) -> None:
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()
        self.assertEqual(lifecycle.reap_dead_runs(), [])
        runs_path = self.store.paths.runs_path
        before = runs_path.read_bytes()
        scans: list[int] = []
        probe = lifecycle.diag_probe

        def counted() -> dict[str, object]:
            scans.append(1)
            return probe()

        lifecycle.diag_probe = counted
        row = self._row(lifecycle)

        self.assertEqual(scans, [])
        self.assertEqual(runs_path.read_bytes(), before)
        self.assertIn("retire_blocked", row)

    def test_the_row_forgets_the_blocker_when_the_dayz_ends(self) -> None:
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()
        self.assertEqual(lifecycle.reap_dead_runs(), [])
        self.assertIn("retire_blocked", self._row(lifecycle))

        self.diag.clear()
        self.assertEqual(lifecycle.reap_dead_runs(), ["run-dead"])

        row = self._row(lifecycle)
        self.assertEqual(row.get("state"), "EXITED")
        self.assertNotIn("retire_blocked", row)

    def test_the_row_forgets_the_blocker_when_a_later_pass_finds_another_answer(
        self,
    ) -> None:
        self._dayz_in(160000, self.server_folder)
        lifecycle = self._probed()
        self.assertEqual(lifecycle.reap_dead_runs(), [])
        self.assertIn("retire_blocked", self._row(lifecycle))

        self.guard.snapshots[152944] = snapshot(process(152944, "server"))
        self.assertEqual(lifecycle.reap_dead_runs(), [])

        self.assertEqual(self.store.get("run-dead").state, "RUNNING_IDLE")
        self.assertNotIn("retire_blocked", self._row(lifecycle))


class StopAnswerRetireBlockedTest(unittest.IsolatedAsyncioTestCase):
    """fb-20261223-191218-3477 R3: after run_stop_failed over an already-dead
    run, the answer names the DayZ whose -profiles folder keeps its record."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.dev = self.root / "dev"
        self.client_folder = self.dev / "_client" / "profiles"
        self.server_folder = self.dev / "_server" / "profiles"
        self.game = self.root / "DayZ"
        for folder in (self.client_folder, self.server_folder, self.game):
            folder.mkdir(parents=True)
        for name in ("DayZDiag_x64.exe", "DayZServer_x64.exe"):
            (self.game / name).write_bytes(name.encode())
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
        self.diag: list[dict[str, object]] = []
        self.argvs: dict[int, list[str]] = {}
        self.store.add(
            RunRecord(
                RUN_ID,
                None,
                None,
                "UNRECONCILED",
                "same",
                "@StorageMod",
                str(self.client_folder),
                "mission",
                [process(152944, "server")],
            )
        )
        self.guard.snapshots[152944] = {"error": "process_not_found", "exit_code": 4}
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": list(self.diag)},
            game_path=self.game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
            image_path_of=lambda _pid: str(self.game / "DayZDiag_x64.exe"),
            argv_of=lambda pid: self.argvs.get(pid),
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _status_row(self) -> dict[str, object]:
        payload = self.lifecycle.status(IDENTITY_A)
        rows = [row for row in payload["runs"] if row.get("run_id") == RUN_ID]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _refused_row(self, more: tuple[int, ...] = ()) -> dict[str, object]:
        pids = (160000, *more)
        for pid in pids:
            self.diag.append({"pid": pid, "name": "DayZDiag_x64.exe"})
            self.argvs[pid] = ["DayZDiag_x64.exe", f"-profiles={self.server_folder}"]
        refused = self.lifecycle.reap_dead_run(IDENTITY_A, self.token_a, RUN_ID)
        self.assertEqual(refused.get("error"), "run_not_reapable")
        row = self._status_row()
        self.assertEqual(
            row.get("retire_blocked"),
            {
                "reason": "manual_cleanup_required",
                "processes": [
                    {"pid": pid, "profiles": "_server"} for pid in sorted(pids)
                ],
            },
        )
        return row

    async def _stop(self, row: dict[str, object]) -> dict[str, object]:
        policy = _policy(
            mod="StorageMod",
            dev_root=str(self.dev),
            default_source=str(self.dev / "staged-source" / "StorageMod"),
            default_base_mods=("@CF",),
        )
        runtime = _Runtime()
        # The row answers every read: the settle wait reads it again.
        runtime.lifecycle_status = AsyncMock(return_value={"runs": [row]})

        async def launch(_raw_request: bytes, **kwargs: object) -> int:
            kwargs["output_sink"](
                "stdout",
                _terminal(
                    {
                        "cleanup_degraded": True,
                        "error_code": "run_stop_failed",
                        "exit_code": 2,
                        "ok": False,
                        "run_id": RUN_ID,
                    }
                ),
            )
            return 2

        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=launch,
        ), self._instant_settle_wait():
            return await dayz_test_tool.execute_dayz_test_stop(runtime, RUN_ID)

    @staticmethod
    def _instant_settle_wait():
        """The stop's settle wait on a clock that does not spend real seconds.

        This test is about the retire_blocked naming, not about the wait
        (test_dayz_test_tool.StopSettleWaitTest drives that one).
        """
        now_s = [0.0]

        def now() -> float:
            return now_s[0]

        async def sleep(seconds: float) -> None:
            now_s[0] += seconds

        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(dayz_test_tool, "_stop_settle_clock", now))
        stack.enter_context(patch.object(dayz_test_tool, "_stop_settle_sleep", sleep))
        return stack

    async def test_the_failed_stop_names_the_dayz_and_what_happens_next(self) -> None:
        result = await self._stop(self._refused_row())

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "run_stop_failed")
        self.assertEqual(result["reason"], "manual_cleanup_required")
        remediation = str(result["remediation"])
        self.assertIn("already dead", remediation)
        self.assertIn("nothing has to be stopped", remediation)
        self.assertIn("PID 160000", remediation)
        self.assertIn("cannot be told apart from it", remediation)
        self.assertIn("retires the record by itself", remediation)
        self.assertIn("Do not close that DayZ", remediation)
        self.assertNotIn(str(self.root), remediation)

    async def test_two_dayz_that_hold_the_reap_are_both_named(self) -> None:
        result = await self._stop(self._refused_row(more=(160001,)))

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "manual_cleanup_required")
        remediation = str(result["remediation"])
        self.assertIn("PID 160000, PID 160001", remediation)
        self.assertIn("those processes end", remediation)

    async def test_without_a_blocker_the_answer_keeps_the_settle_remediation(
        self,
    ) -> None:
        row = self._status_row()
        self.assertNotIn("retire_blocked", row)

        result = await self._stop(row)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "run_stop_failed")
        self.assertIsNone(result["reason"])
        # The row still names processes and never settles: the timeout
        # answer carries the settle remediation, not a blocked one.
        self.assertEqual(
            result["remediation"], dayz_test_tool._STOP_SETTLE_REMEDIATION
        )

    async def test_an_unreconciled_row_without_processes_and_a_blocker_keeps_failing(
        self,
    ) -> None:
        row = self._refused_row()
        row["processes"] = []
        self.assertEqual(row["state"], "UNRECONCILED")

        result = await self._stop(row)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "run_stop_failed")
        self.assertEqual(result["reason"], "manual_cleanup_required")
        self.assertIn("PID 160000", str(result["remediation"]))


class StaleRetireBlockedTest(unittest.IsolatedAsyncioTestCase):
    """fb-20261223-191218-3477: a retire_blocked remembered for a dead run no
    longer describes it once the run gains a live process again, or when a
    reap finds it all dead. The stop answer must not repeat the old blocker."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        shared = self.root / "shared"
        shared.mkdir()
        patcher = patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(shared)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in ("DayZDiag_x64.exe", "DayZServer_x64.exe"):
            (self.game / name).write_bytes(name.encode())
        self.dev = self.root / "dev"
        self.server_folder = self.dev / "_server" / "profiles"
        self.client_folder = self.dev / "_client" / "profiles"
        self.elsewhere = self.root / "otherdev" / "_server" / "run-b"
        for folder in (self.server_folder, self.client_folder, self.elsewhere):
            folder.mkdir(parents=True)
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
        self.launcher = FakeLauncher()
        self.diag: list[dict[str, object]] = []
        self.argvs: dict[int, object] = {}
        self.store.add(
            RunRecord(
                RUN_ID,
                "A",
                "lease-A",
                "RUNNING",
                "same",
                "@SameMod",
                str(self.server_folder),
                "mission",
                [process(152944, "server")],
            )
        )
        self.guard.snapshots[152944] = {"error": "process_not_found", "exit_code": 4}
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": list(self.diag)},
            game_path=self.game,
            launcher=self.launcher,
            id_fn=lambda: "run-1",
            image_path_of=lambda _pid: str(self.game / "DayZDiag_x64.exe"),
            argv_of=self.argvs.get,
        )
        self.lifecycle.bridge_probe = lambda now=None: {
            "peers": {
                "client": {
                    "last_poll_age_s": 999.0,
                    "bound_last_poll_age_s": None,
                    "binding_state": None,
                }
            }
        }
        skip_start_pauses(self.lifecycle)
        stamp_launcher(self.lifecycle, RUN_ID, IDENTITY_A)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _row(self) -> dict[str, object]:
        payload = self.lifecycle.status(IDENTITY_A)
        rows = [row for row in payload["runs"] if row.get("run_id") == RUN_ID]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _noted(self) -> None:
        self.diag.append({"pid": 160000, "name": "DayZDiag_x64.exe"})
        self.argvs[160000] = [
            "DayZDiag_x64.exe",
            f"-profiles={self.server_folder}",
        ]
        self.assertEqual(self.lifecycle.reap_dead_runs(), [])
        self.assertIn("retire_blocked", self._row())

    def _extended(self) -> None:
        self.diag.clear()
        self.argvs.clear()
        launched = process(self.launcher.pid)
        self.guard.snapshots[launched.pid] = snapshot(launched)
        result = self.lifecycle.start_run(
            IDENTITY_A,
            self.token_a,
            {
                "argv": [str(self.game / "DayZDiag_x64.exe"), "-mission=test"],
                "cwd": str(self.game),
                "role": "client",
                "window_style": "normal",
                "label": "gate",
                "mod": "@SameMod",
                "profiles": "profiles",
                "mission": "test",
                "run_id": RUN_ID,
            },
        )
        self.assertEqual(
            result, {"ok": True, "run_id": RUN_ID, "state": "RUNNING"}
        )
        self.assertEqual(
            [record.pid for record in self.store.get(RUN_ID).processes],
            [152944, launched.pid],
        )

    def test_an_extension_into_a_live_process_forgets_the_old_blocker(self) -> None:
        self._noted()

        self._extended()

        self.assertNotIn("retire_blocked", self._row())

    def test_a_partial_stop_that_keeps_a_live_process_forgets_the_old_blocker(
        self,
    ) -> None:
        live = process(self.launcher.pid)
        self.guard.snapshots[live.pid] = snapshot(live)
        run = self.store.get(RUN_ID)
        run.processes = [live]
        self.store.replace(run)
        # What an earlier pass left while the run was all dead.
        self.lifecycle._note_retire_blocked(
            RUN_ID,
            "manual_cleanup_required",
            [{"pid": 160000, "profiles": "run-a"}],
        )
        self.guard.terminate_results = [
            {"terminated": False, "error": "termination_unconfirmed"}
        ]

        result = self.lifecycle.stop_run(IDENTITY_A, self.token_a, RUN_ID)

        self.assertEqual(result.get("error"), "partial_cleanup")
        stored = self.store.get(RUN_ID)
        self.assertEqual(stored.state, "UNRECONCILED")
        self.assertEqual([record.pid for record in stored.processes], [live.pid])
        self.assertNotIn("retire_blocked", self._row())

    def test_a_reconcile_that_keeps_a_survivor_forgets_the_old_blocker(self) -> None:
        live = process(170000)
        self.guard.snapshots[live.pid] = snapshot(live)
        self.diag.append({"pid": live.pid, "name": "DayZDiag_x64.exe"})
        run = self.store.get(RUN_ID)
        run.state = "UNRECONCILED"
        run.owner_session_id = None
        run.owner_lease_id = None
        run.processes = [live]
        self.store.replace(run)
        # What an earlier pass left while the run was all dead.
        self.lifecycle._note_retire_blocked(
            RUN_ID,
            "manual_cleanup_required",
            [{"pid": 160000, "profiles": "run-a"}],
        )

        result = self.lifecycle.admin_reconcile(RUN_ID, live.pid, "checked")

        self.assertEqual(result.get("state"), "RUNNING_IDLE")
        self.assertNotIn("retire_blocked", self._row())

    def test_a_reap_that_cannot_retire_forgets_the_old_blocker(self) -> None:
        self._noted()

        self.diag.clear()
        self.argvs.clear()
        self.audit.fail_events.add("run_reaped")
        self.assertEqual(self.lifecycle.reap_dead_runs(), [])

        self.assertEqual(self.store.get(RUN_ID).state, "RUNNING")
        self.assertNotIn("retire_blocked", self._row())

    def test_a_stop_that_leaves_an_unknown_process_forgets_the_old_blocker(
        self,
    ) -> None:
        self.lifecycle._note_retire_blocked(
            RUN_ID,
            "manual_cleanup_required",
            [{"pid": 160000, "profiles": "run-a"}],
        )
        self.guard.snapshots[152944] = {
            "error": "guard_unavailable",
            "exit_code": 3,
        }

        result = self.lifecycle.stop_run(IDENTITY_A, self.token_a, RUN_ID)

        self.assertEqual(result.get("error"), "guard_unavailable")
        stored = self.store.get(RUN_ID)
        self.assertEqual(stored.state, "UNRECONCILED")
        self.assertEqual([record.pid for record in stored.processes], [152944])
        self.assertNotIn("retire_blocked", self._row())

    def test_a_failed_launch_that_cannot_close_its_process_forgets_the_old_blocker(
        self,
    ) -> None:
        class _Unconfirmed:
            def terminate(self) -> None:
                raise PermissionError(5, "Access is denied")

            def poll(self) -> None:
                return None

        self.lifecycle._note_retire_blocked(
            RUN_ID,
            "manual_cleanup_required",
            [{"pid": 160000, "profiles": "run-a"}],
        )
        provisional = replace(self.store.get(RUN_ID))

        result = self.lifecycle._settle_failed_launch(
            client=IDENTITY_A,
            previous=None,
            provisional=provisional,
            launched=_Unconfirmed(),
            record=None,
            confirmed_error="lifecycle_start_failed",
        )

        self.assertEqual(result.get("error"), "manual_cleanup_required")
        self.assertEqual(self.store.get(RUN_ID).state, "UNRECONCILED")
        self.assertNotIn("retire_blocked", self._row())

    async def test_the_stop_answer_after_an_extension_does_not_repeat_the_old_blocker(
        self,
    ) -> None:
        self._noted()
        self._extended()
        self.guard.terminate_results = [
            {"terminated": False, "error": "termination_unconfirmed"}
        ]
        stopped = self.lifecycle.stop_run(IDENTITY_A, self.token_a, RUN_ID)
        self.assertEqual(stopped.get("error"), "partial_cleanup")
        row = self._row()
        self.assertEqual(row.get("state"), "UNRECONCILED")

        policy = _policy(
            mod="SameMod",
            dev_root=str(self.dev),
            default_source=str(self.dev / "staged-source" / "SameMod"),
            default_base_mods=("@CF",),
        )
        runtime = _Runtime()
        # The row answers every read: the settle wait reads it again.
        runtime.lifecycle_status = AsyncMock(return_value={"runs": [row]})

        async def launch(_raw_request: bytes, **kwargs: object) -> int:
            kwargs["output_sink"](
                "stdout",
                _terminal(
                    {
                        "cleanup_degraded": True,
                        "error_code": "run_stop_failed",
                        "exit_code": 2,
                        "ok": False,
                        "run_id": RUN_ID,
                    }
                ),
            )
            return 2

        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=_Bundle(_sealed(policy)),
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=launch,
        ), StopAnswerRetireBlockedTest._instant_settle_wait():
            result = await dayz_test_tool.execute_dayz_test_stop(
                runtime, RUN_ID
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "run_stop_failed")
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["remediation"], dayz_test_tool._STOP_SETTLE_REMEDIATION
        )


if __name__ == "__main__":
    unittest.main()
