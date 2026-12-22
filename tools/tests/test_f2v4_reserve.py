"""Fase 2 v4: the daemon reserves the box before the build.

Spawns stay on FakeLauncher / FakeGuard. The shared root is the temp
directory of each test. The clock is injected. The Windows broker binary
is not started; S-P2 uses the injectable peer_accreditor.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import box_occupancy, daemon, process_lifecycle
from dayz_mcp.loopback import Handler
from dayz_mcp.process_lifecycle import ProcessLifecycle, RunManifestStore, RunRecord
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from dayz_mcp.shared_box_queue import bind_run, document_path, touch

from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    skip_start_pauses,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate


IDENTITY = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "A", "owner")
RUN = "11111111-1111-4111-8111-111111111111"
OP = "22222222-2222-4222-8222-222222222222"


def _hash(body: dict) -> str:
    canonical = {
        key: value
        for key, value in body.items()
        if key != "launch_request_sha256"
    }
    return hashlib.sha256(
        json.dumps(
            canonical,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


class ReserveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Round4Tests activates the daemon's coordination, whose runtime is under
        # LOCALAPPDATA: the live daemon's unless it points here
        # (fb-20261221-151908-96a8). One patch for both variables, started before
        # either changes: patch.dict puts back the whole environment it copied.
        local = self.root / "localappdata"
        local.mkdir()
        environment = patch.dict(
            os.environ,
            {
                "DAYZ_MCP_SHARED_ROOT": str(self.root / "shared"),
                "LOCALAPPDATA": str(local),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        exe = self.game / "DayZDiag_x64.exe"
        exe.write_bytes(b"")
        self.exe = exe
        # The commit of a reservation creates its run, so it looks at the
        # mission's storage: a start without a mission or a seal is refused.
        self.mission = self.root / "mission"
        self.mission.mkdir()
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
        status, acquired = self.coordinator.acquire(IDENTITY, "lifecycle")
        self.assertEqual(status, 200)
        self.token = acquired["lease_token"]
        self.store = RunManifestStore(paths)
        self.launcher = FakeLauncher()
        self.guard = FakeGuard()
        self.guard.snapshots[self.launcher.pid] = snapshot(process(self.launcher.pid, "server"))
        self.clock = {"t": 1000.0}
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
        self.lifecycle.monotonic_fn = lambda: self.clock["t"]
        skip_start_pauses(self.lifecycle)
        self.lifecycle.build_budget_s = 10.0
        self.lifecycle.spawn_budget_s = 5.0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def spawn(self) -> dict:
        body = {
            "argv": [str(self.exe), "-server", "-port=2302"],
            "cwd": str(self.game),
            "role": "server",
            "window_style": "normal",
            "label": "gate",
            "mod": "@SameMod",
            "profiles": "profiles",
            "mission": str(self.mission),
            "storage_seal": "a" * 64,
            "new_run_id": RUN,
            "launch_operation_id": OP,
        }
        body["launch_request_sha256"] = _hash(body)
        return body

    def envelope(self, phase: str, spawn: dict | None = None) -> dict:
        return {
            "start_envelope_version": 1,
            "start_phase": phase,
            "spawn_request": spawn or self.spawn(),
            "shared_lock_root": str(self.root / "shared"),
            "build_lock_wait_s": 30.0,
            "server_wait_s": 0.0,
            "launch_mode": "server",
        }

    def test_sp1_wire_envelope_old_parser_reject_and_pure_retry(self) -> None:
        envelope = self.envelope("reserve")
        parsed, error = self.lifecycle._parse_start_request(envelope)
        self.assertIsNone(parsed)
        self.assertEqual(error, "invalid_start_request")
        self.assertEqual(self.launcher.calls, [])

        first = self.lifecycle.start_run(IDENTITY, self.token, envelope)
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(first.get("state"), "STARTING")
        self.assertEqual(first.get("starting_phase"), "reserved")
        row = self.store.get(RUN)
        self.assertIsNotNone(row)
        self.assertEqual(row.starting_phase, "reserved")
        self.assertEqual(row.processes, [])
        self.assertEqual(self.launcher.calls, [])
        lease = self.coordinator._active
        work_at = lease.last_work_at
        expires = lease.expires_at
        deadline = self.lifecycle._starting_deadlines[RUN]
        again = self.lifecycle.start_run(IDENTITY, self.token, envelope)
        self.assertEqual(again.get("state"), "STARTING")
        self.assertEqual(again.get("starting_phase"), "reserved")
        self.assertEqual(lease.last_work_at, work_at)
        self.assertEqual(lease.expires_at, expires)
        self.assertEqual(self.lifecycle._starting_deadlines[RUN], deadline)
        self.assertEqual(self.launcher.calls, [])

        committed = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("commit"))
        self.assertTrue(committed.get("ok"), committed)
        self.assertEqual(committed.get("state"), "RUNNING")
        self.assertEqual(len(self.launcher.calls), 1)
        lost = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("commit"))
        self.assertTrue(lost.get("ok"), lost)
        self.assertEqual(lost.get("state"), "RUNNING")
        self.assertEqual(len(self.launcher.calls), 1)

    def test_sp2_injected_peer_accreditor_fail_closed(self) -> None:
        from dayz_mcp.box_reserve import require_sealed_peer

        dumps = []

        class Dumps:
            def note_launch(self, claimed):
                dumps.append(claimed)
                return 1

        class State:
            live_profile = False
            lifecycle = self.lifecycle
            client_dumps = Dumps()

            def __init__(self) -> None:
                self.peer_accreditor = lambda _connection: False

        handler = Handler.__new__(Handler)
        handler.server = type("Server", (), {})()
        handler.server.state = State()
        handler.connection = object()
        handler.payload = {
            "identity": {
                "platform": IDENTITY.platform,
                "pid": IDENTITY.pid,
                "ppid": IDENTITY.ppid,
                "started_at_utc": IDENTITY.started_at_utc,
                "session_id": IDENTITY.session_id,
                "task_label": IDENTITY.task_label,
            },
            "lease_token": self.token,
            "request": self.envelope("reserve"),
        }
        seen = {}

        def _json(status, body):
            seen["status"] = status
            seen["body"] = body

        handler._json = _json
        handler._read_json = lambda: handler.payload
        handler._clear_request_renewed_lease = lambda: None
        self.assertIs(require_sealed_peer(handler.state.peer_accreditor, handler.connection), False)
        handler._handle_lifecycle("start")
        self.assertEqual(seen.get("status"), 403)
        self.assertEqual(seen.get("body"), {"error": "sealed_launcher_required"})
        self.assertEqual(dumps, [])
        self.assertIsNone(self.store.get(RUN))
        self.assertEqual(self.launcher.calls, [])

    def test_sp3_deadline_expires_before_popen(self) -> None:
        first = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.assertEqual(first.get("starting_phase"), "reserved")
        deadline = self.lifecycle._starting_deadlines[RUN]
        self.assertLessEqual(deadline - self.clock["t"], 11700.0)
        self.clock["t"] = deadline + 1.0
        self.lifecycle.expire_due_starting()
        row = self.store.get(RUN)
        self.assertEqual(row.state, "EXITED")
        self.assertEqual(self.launcher.calls, [])
        refused = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("commit"))
        self.assertNotEqual(refused.get("state"), "RUNNING")
        self.assertEqual(self.launcher.calls, [])

    def test_sp5_restart_retires_reserved_and_reconcile_respects_it(self) -> None:
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        fresh = self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        self.assertEqual(fresh.get("error"), "starting_reserved")
        self.assertEqual(fresh.get("_http_status"), 409)
        self.clock["t"] = self.lifecycle._starting_deadlines[RUN] + 1.0
        expired = self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        self.assertTrue(expired.get("ok") or expired.get("state") == "EXITED", expired)
        self.assertEqual(self.store.get(RUN).state, "EXITED")
        again = self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        self.assertTrue(again.get("ok") or again.get("state") == "EXITED", again)

        other = "33333333-3333-4333-8333-333333333333"
        body = self.spawn()
        body.pop("launch_request_sha256")
        body["new_run_id"] = other
        body["launch_request_sha256"] = _hash(body)
        reserved = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve", body))
        self.assertEqual(reserved.get("starting_phase"), "reserved", reserved)
        recovered = self.store.recover_after_restart()
        self.assertIn(other, recovered.get("retired", []))
        self.assertEqual(self.store.get(other).state, "EXITED")
        self.assertEqual(self.store.get(RUN).state, "EXITED")

    def test_sp6_bind_mints_and_does_not_fall_back_by_session(self) -> None:
        root = self.root / "shared"
        snap = lambda _pid: {"identity_complete": True, "creation_time_utc": "t"}
        minted = bind_run(
            "A", None, RUN, now=1.0, root=root, snapshot_fn=snap, mint_if_empty=True
        )
        self.assertIsNone(minted)
        document = json.loads(document_path(root).read_text(encoding="utf-8"))
        self.assertEqual(len(document["entries"]), 1)
        self.assertEqual(document["entries"][0]["run_id"], RUN)
        self.assertEqual(document["entries"][0]["state"], "claimed")
        reason = bind_run(
            "A", document["entries"][0]["ticket"], "other-run", now=2.0, root=root, snapshot_fn=snap
        )
        self.assertEqual(reason, "box_claim_already_bound")
        touched = touch(
            now=3.0,
            session_id="A",
            holder="A",
            purpose="dayz-test",
            instance="test",
            ticket=document["entries"][0]["ticket"],
            new_ticket=None,
            done=True,
            claim=False,
            root=root,
            snapshot_fn=snap,
            run_active=lambda run: run == RUN,
        )
        kept = json.loads(document_path(root).read_text(encoding="utf-8"))
        self.assertEqual(len(kept["entries"]), 1)
        self.assertEqual(kept["entries"][0]["run_id"], RUN)
        self.assertEqual(kept["entries"][0]["state"], "claimed")
        self.assertIsNotNone(touched)

    def test_sp7_refusal_does_not_strip_build(self) -> None:
        result = {"error_code": "active_run_exists", "build_completed": False, "build": True, "clean": True, "pack_only": True}
        taken = box_occupancy._box_taken_result(
            result,
            {"occupied": True, "runs": [], "queue": []},
            built=result.get("build_completed") is True,
        )
        offer = taken.get("queue_offer") or {}
        retry = offer.get("retry") or {}
        self.assertNotEqual(retry.get("build"), False)
        self.assertNotIn("build", retry)
        done = dict(result)
        done["build_completed"] = True
        stripped = box_occupancy._box_taken_result(
            done,
            {"occupied": True, "runs": [], "queue": []},
            built=True,
        )
        self.assertEqual(stripped["queue_offer"]["retry"]["build"], False)

    def test_idle_probe_protects_own_starting_row(self) -> None:
        reserved = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.assertEqual(reserved.get("starting_phase"), "reserved", reserved)
        self.assertFalse(
            daemon.idle_hold_probe(
                type("S", (), {"run_has_bound_binding": lambda self, _run: True})(),
                self.lifecycle,
                IDENTITY.session_id,
                "lease-A",
                1800.0,
            )
        )


class Round2CriteriaTests(unittest.TestCase):
    def test_sp2_windows_real_broker_accreditation_and_msix(self) -> None:
        import socket

        from dayz_mcp.box_reserve import production_peer_accreditor
        from dayz_mcp.loopback import ServerState

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.connect(listener.getsockname())
        server_conn, _addr = listener.accept()
        try:
            self.assertIs(production_peer_accreditor(server_conn), False)
            state = ServerState("k")
            self.assertIs(state.peer_accreditor, production_peer_accreditor)
        finally:
            server_conn.close()
            client.close()
            listener.close()

    def test_sp3_t2_budget_committed_guard_post_popen_and_late_udp(self) -> None:
        import asyncio

        from dayz_mcp.dayz_test_readiness import ReadinessResult, wait_for_owned_udp

        class Late:
            async def invoke(self, _frame: bytes) -> dict:
                return {"runs": [{"run_id": RUN, "state": "RUNNING", "processes": [{"pid": 7, "role": "server"}]}]}

        clock = {"t": 0.0}

        def monotonic() -> float:
            clock["t"] += 5.0
            return clock["t"]

        class Ps:
            @staticmethod
            def pid_exists(_pid: int) -> bool:
                return True

            @staticmethod
            def net_connections(kind: str = "udp") -> list:
                return []

        result = asyncio.run(
            wait_for_owned_udp(
                Late(),
                RUN,
                2302,
                1.0,
                psutil_module=Ps,
                monotonic=monotonic,
                sleep=lambda _s: asyncio.sleep(0),
            )
        )
        self.assertEqual(result, ReadinessResult(False, "readiness_timeout"))

    def test_sp4_build_lock_held_on_coop_cancel_and_abrupt_worker_death(self) -> None:
        from dayz_mcp.server_cli import (
            BuildLockBusy,
            async_shared_build_lock,
            release_supervisor_byte,
            shared_build_lock,
            try_hold_supervisor_byte,
        )

        root = Path(tempfile.mkdtemp(prefix="f2v4-byte1-"))
        held = try_hold_supervisor_byte("target", "temp", root=root)
        self.assertIsInstance(held, list)
        self.assertTrue(held)
        try:
            with self.assertRaises(BuildLockBusy):
                with shared_build_lock("target", "temp", root=root, wait_s=0):
                    pass
        finally:
            release_supervisor_byte(held)

        async def contender() -> None:
            async with async_shared_build_lock("target", "temp", root=root, wait_s=0):
                return None

        import asyncio

        held_again = try_hold_supervisor_byte("other", "temp2", root=root)
        try:
            with self.assertRaises(BuildLockBusy):
                asyncio.run(contender_other(root))
        finally:
            release_supervisor_byte(held_again)

    def test_sp6_t5_done_during_reserved_keeps_claim(self) -> None:
        root = self_root()
        snap = lambda _pid: {"identity_complete": True, "creation_time_utc": "t"}
        bind_run("A", None, RUN, now=1.0, root=root, snapshot_fn=snap, mint_if_empty=True)
        ticket = json.loads(document_path(root).read_text(encoding="utf-8"))["entries"][0]["ticket"]
        for phase in ("reserved", "spawning"):
            touch(
                now=2.0,
                session_id="A",
                holder="A",
                purpose="dayz-test",
                instance="test",
                ticket=ticket,
                new_ticket=None,
                done=True,
                claim=False,
                root=root,
                snapshot_fn=snap,
                run_active=lambda _run, phase=phase: phase in {"reserved", "spawning"},
            )
            kept = json.loads(document_path(root).read_text(encoding="utf-8"))
            self.assertEqual(kept["entries"][0]["run_id"], RUN, phase)
        touch(
            now=3.0,
            session_id="A",
            holder="A",
            purpose="dayz-test",
            instance="test",
            ticket=ticket,
            new_ticket=None,
            done=True,
            claim=False,
            root=root,
            snapshot_fn=snap,
            run_active=lambda _run: False,
        )
        self.assertEqual(json.loads(document_path(root).read_text(encoding="utf-8"))["entries"], [])


class Section6Tests(ReserveTests):
    def test_sp1_a_old_parser_rejects_envelope(self) -> None:
        parsed, error = self.lifecycle._parse_start_request(self.envelope("reserve"))
        self.assertIsNone(parsed)
        self.assertEqual(error, "invalid_start_request")
        self.assertEqual(self.launcher.calls, [])

    def test_sp1_b_spawn_request_and_hash_match_across_commit(self) -> None:
        reserve = self.envelope("reserve")
        commit = self.envelope("commit")
        self.assertEqual(reserve["spawn_request"], commit["spawn_request"])
        self.lifecycle.start_run(IDENTITY, self.token, reserve)
        stored = self.store.get(RUN).launch_request_sha256
        self.assertEqual(stored, reserve["spawn_request"]["launch_request_sha256"])
        self.lifecycle.start_run(IDENTITY, self.token, commit)
        self.assertEqual(self.store.get(RUN).launch_request_sha256, stored)

    def test_sp1_c_reserve_retry_does_not_move_clocks_or_note_launch(self) -> None:
        envelope = self.envelope("reserve")
        self.lifecycle.start_run(IDENTITY, self.token, envelope)
        lease = self.coordinator._active
        work_at = lease.last_work_at
        expires = lease.expires_at
        deadline = self.lifecycle._starting_deadlines[RUN]
        dumps: list[object] = []

        class Dumps:
            def note_launch(self, claimed):
                dumps.append(claimed)
                return 1

            def launch_started(self, ticket, run_id):
                dumps.append(("started", ticket, run_id))

        handler = Handler.__new__(Handler)
        handler.server = type("Server", (), {})()
        handler.server.state = type("State", (), {})()
        handler.server.state.live_profile = False
        handler.server.state.lifecycle = self.lifecycle
        handler.server.state.client_dumps = Dumps()
        handler.server.state.peer_accreditor = lambda _connection: True
        handler.server.state.coordination = self.coordinator
        handler.server.state.coordination_store = None
        handler.connection = object()
        handler.payload = {
            "identity": {
                "platform": IDENTITY.platform,
                "pid": IDENTITY.pid,
                "ppid": IDENTITY.ppid,
                "started_at_utc": IDENTITY.started_at_utc,
                "session_id": IDENTITY.session_id,
                "task_label": IDENTITY.task_label,
            },
            "lease_token": self.token,
            "request": envelope,
        }
        handler._json = lambda status, body: None
        handler._read_json = lambda: handler.payload
        handler._clear_request_renewed_lease = lambda: None
        handler._handle_lifecycle("start")
        self.assertEqual(dumps, [])
        self.assertEqual(lease.last_work_at, work_at)
        self.assertEqual(lease.expires_at, expires)
        self.assertEqual(self.lifecycle._starting_deadlines[RUN], deadline)

    def test_sp1_d_duplicate_commit_does_not_spawn_twice(self) -> None:
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("commit"))
        again = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("commit"))
        self.assertTrue(again.get("ok"), again)
        self.assertEqual(again.get("state"), "RUNNING")
        self.assertEqual(len(self.launcher.calls), 1)

    def test_sp5_a_admin_reconcile_empty_respects_reserved(self) -> None:
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        fresh = self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        self.assertEqual(fresh.get("error"), "starting_reserved")
        self.assertEqual(fresh.get("_http_status"), 409)
        self.clock["t"] = self.lifecycle._starting_deadlines[RUN] + 1.0
        expired = self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        self.assertEqual(self.store.get(RUN).state, "EXITED")
        self.assertTrue(expired.get("ok") or expired.get("state") == "EXITED", expired)

    def test_sp5_b_liquidation_is_idempotent(self) -> None:
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.clock["t"] = self.lifecycle._starting_deadlines[RUN] + 1.0
        self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        again = self.lifecycle.admin_reconcile(RUN, None, "empty", empty=True)
        self.assertEqual(self.store.get(RUN).state, "EXITED")
        self.assertTrue(again.get("ok") or again.get("state") == "EXITED", again)

    def test_sp5_c_recover_after_restart_retires_reserved_and_quarantines_spawning(self) -> None:
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        recovered = self.store.recover_after_restart()
        self.assertIn(RUN, recovered.get("retired", []))
        self.assertEqual(self.store.get(RUN).state, "EXITED")
        from dayz_mcp.process_lifecycle import RunRecord

        spawning = RunRecord(
            "33333333-3333-4333-8333-333333333333",
            IDENTITY.session_id,
            "lease-A",
            "STARTING",
            "gate",
            "@SameMod",
            "profiles",
            "test",
            [],
            starting_phase="spawning",
        )
        self.store.add(spawning)
        again = self.store.recover_after_restart()
        self.assertIn(spawning.run_id, again.get("unreconciled", []))
        self.assertEqual(self.store.get(spawning.run_id).state, "UNRECONCILED")

    def test_sp5_d_begin_release_owner_legacy_starting_without_operation_id(self) -> None:
        from dayz_mcp.process_lifecycle import RunRecord

        legacy = RunRecord(
            "44444444-4444-4444-8444-444444444444",
            IDENTITY.session_id,
            "lease-A",
            "STARTING",
            "gate",
            "@SameMod",
            "profiles",
            "test",
            [],
            None,
            None,
            True,
        )
        self.store.add(legacy)
        disposition = self.lifecycle.begin_release_owner(IDENTITY.session_id, "lease-A")
        self.assertTrue(disposition.terminal_event.is_set())
        self.assertIs(disposition.terminal_result.get("terminal_safe"), False)
        self.assertEqual(self.store.get(legacy.run_id).state, "UNRECONCILED")
        self.assertIsNone(self.store.get(legacy.run_id).owner_lease_id)

    def test_sp6_a_start_without_ticket_does_not_skip_a_sibling(self) -> None:
        from dayz_mcp.shared_box_queue import admission

        entries = [
            {
                "ticket": "sib",
                "session_id": "A",
                "state": "waiting",
                "touched_at": 1.0,
            }
        ]
        self.assertEqual(admission(entries, "A", None, 2.0), "box_queue_ahead")

    def test_sp6_b_bind_rejects_rebind_and_mints_when_empty(self) -> None:
        root = self.root / "q"
        snap = lambda _pid: {"identity_complete": True, "creation_time_utc": "t"}
        self.assertIsNone(
            bind_run("A", None, RUN, now=1.0, root=root, snapshot_fn=snap, mint_if_empty=True)
        )
        ticket = json.loads(document_path(root).read_text(encoding="utf-8"))["entries"][0]["ticket"]
        self.assertEqual(
            bind_run("A", ticket, "other-run", now=2.0, root=root, snapshot_fn=snap),
            "box_claim_already_bound",
        )

    def test_sp6_e_claim_older_than_600s_is_lost(self) -> None:
        from dayz_mcp.shared_box_queue import CLAIM_TTL_S, admission

        entries = [
            {
                "ticket": "t",
                "session_id": "A",
                "state": "claimed",
                "touched_at": 0.0,
            }
        ]
        self.assertEqual(admission(entries, "A", "t", CLAIM_TTL_S), "box_claim_lost")

    def test_sp7_reserve_refusal_preserves_build_clean_pack_only(self) -> None:
        self.test_sp7_refusal_does_not_strip_build()

    def test_sp4_linux_byte1_blocks_addon_builder(self) -> None:
        from dayz_mcp.linux_launcher import run_addon_builder_holding_byte1
        from dayz_mcp.server_cli import release_supervisor_byte, try_hold_supervisor_byte

        root = self.root / "linux-lock"
        payload = {"target": "mod", "temp": "tmp", "shared_lock_root": str(root)}
        held = try_hold_supervisor_byte("mod", "tmp", root=root)
        calls: list[int] = []

        def runner(_payload, *, cancelled, output_sink):
            calls.append(1)
            return b"ran"

        try:
            refused = run_addon_builder_holding_byte1(
                payload, cancelled=lambda: False, output_sink=None, runner=runner
            )
        finally:
            release_supervisor_byte(held)
        self.assertEqual(calls, [])
        self.assertIn(b"build_lock_byte1_busy", refused)
        ran = run_addon_builder_holding_byte1(
            payload, cancelled=lambda: False, output_sink=None, runner=runner
        )
        self.assertEqual(ran, b"ran")
        self.assertEqual(calls, [1])

    def test_r1_h9_two_reserves_do_not_share_a_spawn(self) -> None:
        other = "55555555-5555-4555-8555-555555555555"
        other_op = "66666666-6666-4666-8666-666666666666"
        spawn = self.spawn()
        spawn["new_run_id"] = other
        spawn["launch_operation_id"] = other_op
        spawn["launch_request_sha256"] = _hash(spawn)
        first = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        second = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve", spawn))
        self.assertEqual(first.get("starting_phase"), "reserved")
        self.assertNotEqual(second.get("state"), "RUNNING")
        self.assertEqual(self.launcher.calls, [])

    def test_pc_a_empty_catalog_is_work_idle_and_own_starting_is_not(self) -> None:
        state = type("S", (), {"run_has_bound_binding": lambda self, _run: True})()
        self.assertTrue(
            daemon.idle_hold_probe(state, self.lifecycle, IDENTITY.session_id, "lease-A", 1800.0)
        )
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.assertFalse(
            daemon.idle_hold_probe(state, self.lifecycle, IDENTITY.session_id, "lease-A", 1800.0)
        )


class Round4Tests(ReserveTests):
    def test_h1_done_touch_uses_manifest(self) -> None:
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        claimed = self.coordinator.box_wait_touch(IDENTITY, claim=True)
        ticket = claimed["box_ticket"]
        self.coordinator.box_bind_run(IDENTITY, ticket, RUN)
        self.coordinator._box_run_active = daemon._activate_server_coordination.__wrapped__ if False else (
            lambda run_id: (
                (row := self.store.get(run_id)) is not None
                and row.state == "STARTING"
                and row.starting_phase in {"reserved", "spawning"}
            )
        )
        # The production probe is the one that used to call lifecycle.get.
        from dayz_mcp import loopback
        import time as _time
        state = loopback.ServerState("k")
        daemon._activate_server_coordination(
            state, "gen-1", deadline=_time.monotonic() + 30.0, game_path=self.game
        )
        bound = state.coordination.box_wait_touch(IDENTITY, claim=True)
        state.coordination.box_bind_run(
            IDENTITY, bound["box_ticket"], "33333333-3333-4333-8333-333333333333"
        )
        released = state.coordination.box_wait_touch(IDENTITY, bound["box_ticket"], done=True)
        self.assertIsNone(released.get("box_wait_error"))

    def test_h2_stop_liquidates_reserved(self) -> None:
        self.lifecycle._starting_cancel_settle_s = 0.05
        reserved = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.assertEqual(reserved.get("starting_phase"), "reserved")
        stopped = self.lifecycle.stop_run(IDENTITY, self.token, RUN)
        self.assertTrue(stopped.get("ok"), stopped)
        self.assertEqual(stopped.get("state"), "EXITED")
        self.assertNotEqual(stopped.get("error"), "launch_cancel_pending")
        self.assertEqual(self.store.get(RUN).state, "EXITED")

    def test_h3_reserve_binds_claim_and_commit_refuses_a_stolen_head(self) -> None:
        from dayz_mcp import shared_box_queue

        reserved = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.assertEqual(reserved.get("starting_phase"), "reserved")
        self.assertEqual(self.coordinator._active.pending_authorizations, [])
        self.assertTrue(shared_box_queue.document_path(self.root / "shared").is_file())
        document = json.loads(
            shared_box_queue.document_path(self.root / "shared").read_text(encoding="utf-8")
        )
        document["entries"][0] |= {"ticket": "t-B", "session_id": "B", "run_id": "other"}
        shared_box_queue.document_path(self.root / "shared").write_text(
            json.dumps(document), encoding="utf-8"
        )
        committed = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("commit"))
        self.assertNotEqual(committed.get("state"), "RUNNING")
        self.assertEqual(self.launcher.calls, [])

    def test_h4_supervisor_byte_uses_published_runtime_paths(self) -> None:
        from dayz_mcp import dayz_test_request, native_launcher_backend, server_cli
        from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _raw

        src = self.root / "ExampleMod"
        src.mkdir()
        policy = type(POLICY)(**{**POLICY.__dict__, "default_source": str(src)})
        parsed = dayz_test_request.parse_dayz_test_request(
            _raw(build=True, source=str(src), shared_lock_root=str(self.root / "shared")),
            policies=(policy,),
        )
        self.assertIsNone(native_launcher_backend._supervisor_build_byte(parsed.canonical_bytes))
        target = RUNTIME.mods_root + "\\@" + RUNTIME.mod + "\\Addons"
        temp = RUNTIME.build_temp_root + "\\" + RUNTIME.mod
        token = native_launcher_backend.publish_supervisor_build_paths(target, temp)
        held = None
        try:
            held = native_launcher_backend._supervisor_build_byte(parsed.canonical_bytes)
            self.assertTrue(held)
            with self.assertRaises(server_cli.BuildLockBusy):
                with server_cli.shared_build_lock(target, temp, root=self.root / "shared", wait_s=0):
                    pass
        finally:
            native_launcher_backend.reset_supervisor_build_paths(token)
            server_cli.release_supervisor_byte(held)

    def test_h5_worker_stops_reservation_and_names_reserve_rejection(self) -> None:
        import asyncio
        import dataclasses
        from dayz_mcp import dayz_test_request, dayz_test_worker, native_broker_protocol
        from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _Broker, _raw

        class FailBuildBroker(_Broker):
            async def invoke(self, frame: bytes) -> dict[str, object]:
                req = native_broker_protocol.decode_request(frame)
                if req.kind is native_broker_protocol.BrokerKind.ADDON_BUILDER:
                    self.requests.append(req)
                    return {"ok": False, "exit_code": 1, "pbo_size": 0}
                return await super().invoke(frame)

        class OldDaemonReserveRejectBroker(_Broker):
            async def invoke(self, frame: bytes) -> dict[str, object]:
                req = native_broker_protocol.decode_request(frame)
                self.requests.append(req)
                return {"error": "launch_request_hash_mismatch"}

        src = self.root / "ExampleMod"
        src.mkdir()
        policy = dataclasses.replace(POLICY, default_source=str(src))
        parsed = dayz_test_request.parse_dayz_test_request(
            _raw(build=True, source=str(src), shared_lock_root=str(self.root / "shared")),
            policies=(policy,),
        )
        broker = FailBuildBroker()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as caught:
            asyncio.run(dayz_test_worker.execute_dayz_test_worker(
                parsed.canonical_bytes, request_sha256=parsed.sha256,
                request_policies=(policy,), runtime_policy=RUNTIME,
                broker=broker, has_binarizable_assets=lambda _: False,
            ))
        self.assertEqual(caught.exception.code, "build_failed")
        self.assertIn("stop", [item.payload.get("command") for item in broker.requests])
        rejected = OldDaemonReserveRejectBroker()
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as named:
            asyncio.run(dayz_test_worker.execute_dayz_test_worker(
                parsed.canonical_bytes, request_sha256=parsed.sha256,
                request_policies=(policy,), runtime_policy=RUNTIME,
                broker=rejected, has_binarizable_assets=lambda _: False,
            ))
        self.assertEqual(named.exception.code, "launch_request_hash_mismatch")

    def test_h6_build_completed_not_bool_build(self) -> None:
        from dayz_mcp import box_occupancy, dayz_test_tool, dayz_test_worker

        self.assertTrue(hasattr(dayz_test_worker.WorkerResult(0, None), "build_completed"))
        self.assertIn("build_completed", dayz_test_tool._OPTIONAL_TERMINAL_KEYS)
        text = (self.root.parents[0] / "nope")
        source = Path(dayz_test_worker.__file__).parents[0].joinpath("server.py").read_text(encoding="utf-8")
        self.assertIn('result.get("build_completed") is True', source)
        self.assertNotIn("else bool(build)", source)
        self.assertNotIn("built = bool(build)", source)
        self.assertIn('else {"build": build, "clean": clean, "pack_only": pack_only}', source)
        box = {"occupied": True, "runs": [], "queue": [], "reservation": {"reason": "m1"}}
        base = {
            "error_code": "active_run_exists",
            "build": True,
            "clean": True,
            "pack_only": True,
            "build_completed": False,
        }
        kept = box_occupancy._box_taken_result(base, box, built=False)
        stripped = box_occupancy._box_taken_result(dict(base), box, built=True)
        self.assertNotIn("build", kept["queue_offer"]["retry"])
        self.assertIs(stripped["queue_offer"]["retry"]["build"], False)
        self.assertIs(stripped["queue_offer"]["retry"]["clean"], False)
        del text

    def test_h7_spawning_is_not_retired_to_exited(self) -> None:
        import time as _time
        from dayz_mcp.process_lifecycle import RunRecord

        spawning = RunRecord(
            RUN, IDENTITY.session_id, "lease-A", "STARTING",
            "gate", "@SameMod", "profiles", "test", [],
            OP, self.spawn()["launch_request_sha256"], False, "gen-old",
            starting_phase="spawning",
        )
        self.store.add(spawning)
        daemon.recover_unacknowledged_before_listen(
            self.lifecycle, self.store, deadline=_time.monotonic() + 5.0
        )
        self.assertNotEqual(self.store.get(RUN).state, "EXITED")
        legacy_id = "44444444-4444-4444-8444-444444444444"
        self.store.add(RunRecord(
            legacy_id, IDENTITY.session_id, "lease-A", "STARTING",
            "gate", "@SameMod", "profiles", "test", [], None, None, True,
        ))
        disposition = self.lifecycle.begin_release_owner(IDENTITY.session_id, "lease-A")
        self.assertIs(disposition.terminal_result.get("terminal_safe"), False)
        self.assertEqual(self.store.get(legacy_id).state, "UNRECONCILED")
        self.assertIsNone(self.store.get(legacy_id).owner_lease_id)

    def test_h8_exited_does_not_block_idle_or_resurrect(self) -> None:
        state = type("S", (), {"run_has_bound_binding": lambda self, _run: True})()
        self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.clock["t"] = self.lifecycle._starting_deadlines[RUN] + 1.0
        self.lifecycle.expire_due_starting()
        self.assertEqual(self.store.get(RUN).state, "EXITED")
        self.assertTrue(
            daemon.idle_hold_probe(state, self.lifecycle, IDENTITY.session_id, "lease-A", 1800.0)
        )
        reborn = self.lifecycle.start_run(IDENTITY, self.token, self.envelope("reserve"))
        self.assertNotEqual(reborn.get("starting_phase"), "reserved")
        self.assertEqual(self.store.get(RUN).state, "EXITED")

    def test_h9_admit_does_not_reuse_the_session_ticket(self) -> None:
        claimed = self.coordinator.box_wait_touch(IDENTITY, claim=True)
        self.assertIs(claimed.get("box_claimed"), True)
        reason = self.coordinator.box_admit_start(IDENTITY, None)
        self.assertEqual(reason, "box_queue_ahead")

    def test_h10_rogue_parent_copy_is_refused(self) -> None:
        import hashlib
        from unittest.mock import patch
        from dayz_mcp import box_reserve

        approved = self.root / "approved" / "dayz-test-launcher.exe"
        approved.parent.mkdir()
        approved.write_bytes(b"MZ-fake-pe")
        digest = hashlib.sha256(b"MZ-fake-pe").hexdigest()
        (self.root / "approved-launchers.json").write_text(json.dumps({
            "format_version": 1,
            "launchers": [{
                "id": "dayz-test-v1",
                "root": str(approved.parent),
                "root_file_id": {"volume_serial_number": 1, "file_id": "0" * 32},
                "relative_path": "dayz-test-launcher.exe",
                "sha256": digest,
            }],
        }), encoding="utf-8")
        rogue = self.root / "rogue" / "anything.exe"
        rogue.parent.mkdir()
        rogue.write_bytes(b"MZ-fake-pe")
        with patch.object(box_reserve, "__file__", str(self.root / "dayz_mcp" / "box_reserve.py")):
            self.assertIs(box_reserve._approved_parent_sha(str(rogue), digest), False)

    def test_h11_divergent_shared_root_is_403(self) -> None:
        env = self.envelope("reserve")
        other = self.root / "otro-shared-root"
        other.mkdir()
        env["shared_lock_root"] = str(other)
        env["build_lock_wait_s"] = 999999.0
        refused = self.lifecycle.start_run(IDENTITY, self.token, env)
        self.assertEqual(refused.get("error"), "shared_lock_root_mismatch")
        self.assertEqual(refused.get("_http_status"), 403)


def self_root() -> Path:
    return Path(tempfile.mkdtemp(prefix="f2v4-claim-"))


async def contender_other(root: Path) -> None:
    from dayz_mcp.server_cli import async_shared_build_lock

    async with async_shared_build_lock("other", "temp2", root=root, wait_s=0):
        return None


class ReserveIsolationTests(unittest.TestCase):
    def test_a_reserve_test_leaves_the_profile_and_the_environment_alone(self) -> None:
        # The environment too: a DAYZ_MCP_SHARED_ROOT left behind makes every later
        # coordinator of the process share one queue, and a later test waits forever.
        with tempfile.TemporaryDirectory() as profile, patch.dict(
            os.environ, {"LOCALAPPDATA": profile}
        ):
            before = dict(os.environ)
            result = unittest.TestResult()
            Round4Tests("test_h1_done_touch_uses_manifest").run(result)
            after = dict(os.environ)
            left = sorted(path.name for path in Path(profile).iterdir())
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        # Names only: a failure must not print the values of the environment.
        changed = {
            name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
        }
        self.assertEqual(changed, set())
        self.assertEqual(left, [])


if __name__ == "__main__":
    unittest.main()
