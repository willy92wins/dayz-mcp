from __future__ import annotations

from tests.steam_helpers import FakeSteamGate

import json
import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import box_holder, daemon, loopback, orphan_guard, shared_box_queue
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
    _utc_epoch,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import SessionCoordinator
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    IDENTITY_A,
    IDENTITY_B,
    process,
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


if __name__ == "__main__":
    unittest.main()
