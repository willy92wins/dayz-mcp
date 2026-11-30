"""Unit tests for instance fencing.

Each test is written so it is RED against the pre-fence tree: either an
assertion on new behavior, or a reference to a symbol the old code lacks.
"""
from __future__ import annotations

from tests.steam_helpers import FakeSteamGate

import ast
import dataclasses
import functools
import hashlib
import json
import os
import re
import time
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from tests._addon_paths import addon_root

from dayz_mcp import instance_fence as instance_fence_mod
from dayz_mcp import loopback
from dayz_mcp import process_lifecycle as process_lifecycle_mod
from dayz_mcp import server as server_mod
from dayz_mcp.core import EXPECTED_BRIDGE_VERSION, version_state_for
from dayz_mcp.native_process_guard import NativeProcessGuard
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    ProcessRecord,
    RunManifestStore,
    RunRecord,
)
from dayz_mcp.runtime_state import JsonlAuditWriter, RuntimePaths
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from tests.lifecycle_helpers import stamp_launcher
from tests._source_snapshot import source_of
from tests._tiers import slow_test


INST_C1 ="11111111-1111-4111-8111-111111111111"
INST_C2 = "22222222-2222-4222-8222-222222222222"
INST_S1 = "33333333-3333-4333-8333-333333333333"
INST_OFF = "44444444-4444-4444-8444-444444444444"
HASH_A = "a" * 64
HASH_B = "b" * 64
TELEPORT = {"uid": "player-1", "pos": [1.0, 2.0, 3.0]}
LEGACY_UNBOUND_HINT = (
    "Peer poll lacks a valid inst=. Relaunch via dayz_test_run so start_run "
    "writes instance into $profile:dayz_mcp.json. Do not mutate a hand-launched game."
)
IDENTITY_A = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "A", "owner")
MOD_SCRIPTS = addon_root() / "scripts" / "5_Mission"
BRIDGES = (
    MOD_SCRIPTS / "MCPBridge.c",
    MOD_SCRIPTS / "MCPClientBridge.c",
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _method_body(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1 : index]
    raise AssertionError(f"unterminated method: {signature}")


def _record(pid: int, role: str) -> ProcessRecord:
    return ProcessRecord(
        pid,
        f"2026-08-18T00:00:{pid % 60:02d}.000000Z",
        HASH_A,
        HASH_B,
        role,
        identity_scheme="psutil-argv-v2",
    )


def _snapshot(record: ProcessRecord) -> dict[str, object]:
    return {
        "pid": record.pid,
        "creation_time_utc": record.creation_time_utc,
        "executable_sha256": record.executable_sha256,
        "command_line_sha256": record.command_line_sha256,
        "identity_scheme": record.identity_scheme,
        "identity_complete": True,
    }


def _bind(
    state: loopback.ServerState,
    instance: str,
    role: str,
    pid: int,
    run_id: str = "run-fence",
) -> None:
    state.install_bound_peer(
        instance=instance,
        role=role,
        pid=pid,
        run_id=run_id,
        creation_time_utc=f"2026-08-18T00:00:{pid % 60:02d}.000000Z",
    )


def _ensure_dispatchable_lifecycle(
    state: loopback.ServerState, run_id: str
) -> None:
    """C1 fixture: BOUND enqueue needs manifest.get → RUNNING, not a real run."""
    current = state.lifecycle
    fake = loopback._BoundPeerDispatchable(run_id)
    if current is None:
        state.lifecycle = fake
        return
    getter = getattr(getattr(current, "manifest", None), "get", None)
    if callable(getter):
        remember = getattr(current, "remember", None)
        if callable(remember):
            remember(run_id)
        return
    state.lifecycle = SimpleNamespace(
        guard=getattr(current, "guard", None),
        manifest=fake,
    )


class RecordPollFenceTest(unittest.TestCase):
    def test_record_poll_without_instance_does_not_deliver_mutation(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_S1, "server", 1001)
        status, payload = state.enqueue_command("player_teleport", dict(TELEPORT))
        self.assertEqual(status, 200, payload)
        _status, poll = state.record_poll("server")
        self.assertEqual(_status, 200)
        self.assertNotIn(
            "player_teleport",
            [command.get("cmd") for command in poll["commands"]],
        )

    def test_record_poll_without_instance_still_delivers_read(self) -> None:
        state = loopback.ServerState("k")
        status, payload = state.enqueue_command("query_player_state", {})
        self.assertEqual(status, 200, payload)
        self.assertTrue(hasattr(state, "_legacy_queues"))
        queued = [command.get("cmd") for command in state._legacy_queues["server"]]
        self.assertIn("query_player_state", queued)
        _status, poll = state.record_poll("server")
        self.assertEqual([command["id"] for command in poll["commands"]], [payload["id"]])

    def test_bound_poll_receives_only_its_instance_queue(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_C2, "client", 2002, run_id="run-c2")
        status, sealed = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, sealed)
        _bind(state, INST_C1, "client", 2001, run_id="run-c1")
        _status, poll_c1 = state.record_poll(
            "client", instance=INST_C1, source_pid=2001
        )
        self.assertNotIn(sealed["id"], [command["id"] for command in poll_c1["commands"]])
        _status, poll_c2 = state.record_poll(
            "client", instance=INST_C2, source_pid=2002
        )
        self.assertEqual([command["id"] for command in poll_c2["commands"]], [sealed["id"]])

    def test_role_mismatch_does_not_drain_server_queue(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_S1, "server", 1001)
        status, payload = state.enqueue_command("query_player_state", {})
        self.assertEqual(status, 200, payload)
        _status, poll = state.record_poll(
            "client", instance=INST_S1, source_pid=1001
        )
        self.assertEqual(poll["commands"], [])
        remaining = [command.get("id") for command in state._bound_queues[INST_S1]]
        self.assertIn(payload["id"], remaining)
        _status, server_poll = state.record_poll(
            "server", instance=INST_S1, source_pid=1001
        )
        self.assertEqual(
            [command["id"] for command in server_poll["commands"]], [payload["id"]]
        )

    def test_offline_instance_may_poll_both_peers(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_OFF, "offline", 3003)
        server_status, server_cmd = state.enqueue_command("query_player_state", {})
        client_status, client_cmd = state.enqueue_command("camera_get", {}, peer="client")
        self.assertEqual((server_status, client_status), (200, 200), (server_cmd, client_cmd))
        _status, server_poll = state.record_poll(
            "server", instance=INST_OFF, source_pid=3003
        )
        self.assertEqual(
            [command["id"] for command in server_poll["commands"]], [server_cmd["id"]]
        )
        _status, client_poll = state.record_poll(
            "client", instance=INST_OFF, source_pid=3003
        )
        self.assertEqual(
            [command["id"] for command in client_poll["commands"]], [client_cmd["id"]]
        )

    def test_reconnect_gap_does_not_flush_bound_queue(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        _bind(state, INST_C1, "client", 2001)
        state.record_poll("client", instance=INST_C1, source_pid=2001)
        status, payload = state.enqueue_command("camera_get", {}, peer="client")
        self.assertEqual(status, 200, payload)
        clock.advance(loopback.PEER_RECONNECT_GAP_S + 1.0)
        _status, poll = state.record_poll(
            "client", instance=INST_C1, source_pid=2001
        )
        self.assertEqual([command["id"] for command in poll["commands"]], [payload["id"]])

    def test_reconnect_gap_still_flushes_legacy_queue(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        self.assertTrue(hasattr(state, "_legacy_queues"))
        state.record_poll("client")
        _status, payload = state.enqueue_command("camera_get", {}, peer="client")
        clock.advance(loopback.PEER_RECONNECT_GAP_S + 1.0)
        _status, poll = state.record_poll("client")
        self.assertEqual(poll["commands"], [])
        result = state.take_result(payload["id"])
        self.assertIsNotNone(result)
        self.assertEqual(result["error"], "peer_reconnect_flush")
        self.assertEqual(state._legacy_queues["client"], [])

    def test_command_ttl_still_expires_bound_command(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        _bind(state, INST_C1, "client", 2001)
        status, payload = state.enqueue_command("camera_get", {}, peer="client")
        self.assertEqual(status, 200, payload)
        clock.advance(loopback.COMMAND_TTL_S + 1.0)
        _status, poll = state.record_poll(
            "client", instance=INST_C1, source_pid=2001
        )
        self.assertEqual(poll["commands"], [])
        result = state.take_result(payload["id"])
        self.assertIsNotNone(result)
        self.assertEqual(result["error"], "stale_discarded")

    def test_second_pid_same_instance_marks_ambiguous(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_C1, "client", 2001)
        status, payload = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)
        _status, first = state.record_poll(
            "client", instance=INST_C1, source_pid=9999
        )
        self.assertEqual(first["commands"], [])
        _status, second = state.record_poll(
            "client", instance=INST_C1, source_pid=2001
        )
        self.assertEqual(second["commands"], [])
        blocked, body = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(blocked, 409)
        self.assertEqual(body["error"], "instance_ambiguous")

    def test_unattributed_poll_gets_zero_commands(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_C1, "client", 2001)
        status, payload = state.enqueue_command("camera_get", {}, peer="client")
        self.assertEqual(status, 200, payload)
        _status, poll = state.record_poll(
            "client", instance=INST_C1, source_pid=None
        )
        self.assertEqual(poll["commands"], [])
        remaining = [command.get("id") for command in state._bound_queues[INST_C1]]
        self.assertIn(payload["id"], remaining)


class EnqueueFenceTest(unittest.TestCase):
    def test_enqueue_mutation_without_binding_is_legacy_unbound(self) -> None:
        state = loopback.ServerState("k")
        status, payload = state.enqueue_command("player_teleport", dict(TELEPORT))
        self.assertEqual(status, 409)
        self.assertEqual(payload.get("error"), "legacy_unbound")
        self.assertEqual(payload.get("hint"), LEGACY_UNBOUND_HINT)
        self.assertEqual(state.status_snapshot()["peers"]["server"]["queue_depth"], 0)


class ResultFenceTest(unittest.TestCase):
    def test_store_result_wrong_instance_is_discarded_200(self) -> None:
        state = loopback.ServerState("k")
        events: list[dict] = []

        class _Writer:
            def write(self, event: dict) -> bool:
                events.append(event)
                return True

        state.audit_writer = _Writer()
        _bind(state, INST_C1, "client", 2001)
        status, payload = state.enqueue_command("camera_get", {}, peer="client")
        self.assertEqual(status, 200, payload)
        result_status, result = state.store_result(
            {"id": payload["id"], "ok": 1, "value": 9},
            instance=INST_C2,
        )
        self.assertEqual(result_status, 200)
        self.assertTrue(result.get("discarded"))
        stored = state.take_result(payload["id"])
        self.assertTrue(stored is None or stored.get("ok") is not True)
        if stored is not None:
            self.assertNotEqual(stored.get("value"), 9)
        blob = json.dumps(events) + json.dumps(result)
        self.assertNotIn(INST_C1, blob)
        self.assertNotIn(INST_C2, blob)
        names = [event.get("event") for event in events]
        self.assertIn("late_result_fenced", names)


class _LockCheckedWriter:
    """The daemon's JsonlAuditWriter, noting each write made under the broker lock.

    attempted keeps the name of every event handed to the writer, also the ones
    the writer refuses (on main, late_result_same_instance had no reason and no
    duration_s, so it was raised and refused and never reached the file).
    """

    def __init__(self, state: loopback.ServerState, inner: JsonlAuditWriter) -> None:
        self._state = state
        self._inner = inner
        self.under_lock: list[object] = []
        self.attempted: list[object] = []

    def write(self, event: dict) -> bool:
        self.attempted.append(event.get("event"))
        if self._state._lock._is_owned():  # type: ignore[attr-defined]
            self.under_lock.append(event.get("event"))
        return self._inner.write(event)


def _audit_lines(audit_file: Path) -> list[dict]:
    text = audit_file.read_text(encoding="utf-8") if audit_file.exists() else ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _late_same_instance_command(
    test: unittest.TestCase, state: loopback.ServerState
) -> tuple[int, int]:
    """A command of INST_C1 delivered under one epoch of its binding, then the binding moves on.

    A second process presents the same instance, so the binding goes AMBIGUOUS
    and takes the next station epoch (plan 2026-08-18, sections 5 and 7.5;
    _note_poll_pid_locked). The server binding after it moves the station epoch
    only. Returns the command id and the epoch it was sealed with; the sealed
    epoch, the binding's epoch and the station epoch are then three values.
    """
    _bind(state, INST_C1, "client", 2001)
    status, payload = state.enqueue_command("camera_get", {}, peer="client")
    test.assertEqual(status, 200, payload)
    _status, poll = state.record_poll("client", instance=INST_C1, source_pid=2001)
    test.assertEqual([command.get("id") for command in poll["commands"]], [payload["id"]])
    sealed_epoch = state._bindings[INST_C1].epoch
    test.assertEqual(state._command_fence[payload["id"]][1], sealed_epoch)
    state.record_poll("client", instance=INST_C1, source_pid=9999)
    test.assertEqual(state._bindings[INST_C1].state, instance_fence_mod.BINDING_AMBIGUOUS)
    _bind(state, INST_S1, "server", 2002)
    test.assertEqual(
        len({sealed_epoch, state._bindings[INST_C1].epoch, state._station_epoch}), 3
    )
    return payload["id"], sealed_epoch


class ResultFenceAuditFileTest(unittest.TestCase):
    """late_result_fenced reaches the daemon's real audit file.

    JsonlAuditWriter refuses an event without reason and duration_s, and
    _audit_fence swallowed that refusal, so on main the event never reached
    events.jsonl (ResultFenceTest's fake writer keeps any dict). The line is
    written after the broker lock is released: the writer rewrites a file of
    up to 5 MB.
    """

    def test_late_result_fenced_reaches_the_real_audit_file(self) -> None:
        # Mutant killed: the payload without reason and duration_s (main);
        # the write made while the broker lock is held.
        for presented in (INST_C2, None):
            with self.subTest(instance=presented), TemporaryDirectory() as tmp:
                state = loopback.ServerState("k")
                root = Path(tmp)
                paths = RuntimePaths(
                    root, root / "audit", root / "coordination.json", root / "runs.json"
                )
                writer = _LockCheckedWriter(state, JsonlAuditWriter(paths, "gen-fence-audit"))
                state.audit_writer = writer
                _bind(state, INST_C1, "client", 2001)
                status, payload = state.enqueue_command("camera_get", {}, peer="client")
                self.assertEqual(status, 200, payload)
                # A later binding moves the station epoch past the one the
                # command was sealed with, so the two epochs differ.
                _bind(state, INST_S1, "server", 2002)
                sealed_epoch = state._bindings[INST_C1].epoch
                station_epoch = state._station_epoch
                self.assertNotEqual(sealed_epoch, station_epoch)
                result_status, result = state.store_result(
                    {"id": payload["id"], "ok": 1, "value": 9}, instance=presented
                )
                self.assertEqual((result_status, result.get("discarded")), (200, True), result)
                audit_file = root / "audit" / "events.jsonl"
                text = audit_file.read_text(encoding="utf-8") if audit_file.exists() else ""
                lines = [json.loads(line) for line in text.splitlines() if line.strip()]
                fenced = [e for e in lines if e.get("event") == "late_result_fenced"]
                self.assertEqual(len(fenced), 1, lines)
                line = fenced[0]
                self.assertEqual(line.get("command_id"), payload["id"], line)
                self.assertEqual(
                    (line.get("reason"), line.get("decision"), line.get("duration_s")),
                    ("instance_mismatch", "discarded", 0.0),
                    line,
                )
                self.assertEqual(
                    line.get("expected_instance_prefix"),
                    instance_fence_mod.instance_prefix(INST_C1),
                    line,
                )
                self.assertEqual(
                    line.get("origin_instance_prefix"),
                    instance_fence_mod.instance_prefix(presented),
                    line,
                )
                # Sol r1 finding 3: the values, not only the keys. Mutant
                # killed: a wrong expected_epoch or origin_epoch.
                self.assertEqual(
                    (line.get("expected_epoch"), line.get("origin_epoch")),
                    (sealed_epoch, station_epoch),
                    line,
                )
                self.assertEqual(line.get("daemon_generation"), "gen-fence-audit", line)
                self.assertNotIn(INST_C1, text)
                if presented is not None:
                    self.assertNotIn(presented, text)
                self.assertEqual(writer.under_lock, [], "audit written under the broker lock")

    def test_a_caller_holding_the_broker_lock_gets_no_fence_audit_under_it(self) -> None:
        # Sol r1 finding 1: the broker lock is an RLock; a caller that already
        # holds it still holds it after store_result's own section. The line
        # is written at the next lock-free point (status_snapshot). Mutant
        # killed: writing right after store_result's own lock section.
        with TemporaryDirectory() as tmp:
            state = loopback.ServerState("k")
            root = Path(tmp)
            paths = RuntimePaths(
                root, root / "audit", root / "coordination.json", root / "runs.json"
            )
            writer = _LockCheckedWriter(state, JsonlAuditWriter(paths, "gen-fence-audit"))
            state.audit_writer = writer
            _bind(state, INST_C1, "client", 2001)
            status, payload = state.enqueue_command("camera_get", {}, peer="client")
            self.assertEqual(status, 200, payload)
            with state._lock:  # type: ignore[attr-defined]
                result_status, result = state.store_result(
                    {"id": payload["id"], "ok": 1, "value": 9}, instance=INST_C2
                )
            self.assertEqual((result_status, result.get("discarded")), (200, True), result)
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")
            state.status_snapshot()
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")
            audit_file = root / "audit" / "events.jsonl"
            text = audit_file.read_text(encoding="utf-8") if audit_file.exists() else ""
            lines = [json.loads(line) for line in text.splitlines() if line.strip()]
            fenced = [e for e in lines if e.get("event") == "late_result_fenced"]
            self.assertEqual(len(fenced), 1, lines)
            self.assertEqual(fenced[0].get("command_id"), payload["id"], fenced[0])

    def test_without_an_audit_writer_nothing_is_kept_for_later(self) -> None:
        # The embedded server never sets an audit writer. A line raised while
        # the broker lock is held must not be kept for a later write that can
        # never happen. Re-targeted with the trigger fix: the plain server
        # results this test used no longer raise late_result_same_instance, so
        # it stores late results of the same instance (a moved binding epoch)
        # and a fenced result while a caller holds the lock. Mutant killed:
        # deferring payloads with no writer.
        state = loopback.ServerState("k", time_fn=FakeClock())
        self.assertIsNone(state.audit_writer)
        command_id, _sealed = _late_same_instance_command(self, state)
        status, fenced = state.enqueue_command("world_time_get", {}, peer="server")
        self.assertEqual(status, 200, fenced)
        with state._lock:  # type: ignore[attr-defined]
            for retry in (False, True):
                result_status, result = state.store_result(
                    {"id": command_id, "ok": 1}, instance=INST_C1, retry=retry
                )
                self.assertEqual(result_status, 200, result)
                self.assertEqual(state._pending_audits, [])
            result_status, result = state.store_result(
                {"id": fenced["id"], "ok": 1}, instance=INST_C2
            )
            self.assertEqual((result_status, result.get("discarded")), (200, True), result)
            self.assertEqual(state._pending_audits, [])
        state.status_snapshot()
        self.assertEqual(state._pending_audits, [])

    def test_a_result_leaves_nothing_pending_once_it_returns(self) -> None:
        # Sol r2 finding 2 (PR 418): with a writer, a line store_result raised
        # under its own lock section was kept until the next poll, status read
        # or audit write, so results with none of those in between (the
        # bridge's retries, for example) grew the pending list. Re-targeted
        # with the trigger fix: late results of the same instance, since plain
        # results raise nothing now. A late result stored by a caller holding
        # the lock waits in the pending list; the next result handled without
        # the lock (here its retried copy, which raises no line of its own)
        # writes it before returning, with no poll or status read in between
        # (review r2 of PR 419). Mutant killed: store_result leaving the
        # pending list for a later poll or status read.
        with TemporaryDirectory() as tmp:
            state = loopback.ServerState("k", time_fn=FakeClock())
            root = Path(tmp)
            paths = RuntimePaths(
                root, root / "audit", root / "coordination.json", root / "runs.json"
            )
            writer = _LockCheckedWriter(state, JsonlAuditWriter(paths, "gen-fence-audit"))
            state.audit_writer = writer
            audit_file = root / "audit" / "events.jsonl"
            command_id, _sealed = _late_same_instance_command(self, state)

            def same_instance_lines() -> list[tuple[object, object]]:
                return [
                    (e.get("command_id"), e.get("decision"))
                    for e in _audit_lines(audit_file)
                    if e.get("event") == "late_result_same_instance"
                ]

            with state._lock:  # type: ignore[attr-defined]
                result_status, result = state.store_result(
                    {"id": command_id, "ok": 1}, instance=INST_C1
                )
                self.assertEqual(result_status, 200, result)
            self.assertEqual(same_instance_lines(), [])
            for _ in range(3):
                result_status, result = state.store_result(
                    {"id": command_id, "ok": 1}, instance=INST_C1, retry=True
                )
                self.assertEqual((result_status, result.get("duplicate")), (200, True), result)
                self.assertEqual(state._pending_audits, [])
                self.assertEqual(same_instance_lines(), [(command_id, "accepted")])
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")


class ResultSameInstanceAuditTest(unittest.TestCase):
    """late_result_same_instance: a result of the same instance whose binding moved on.

    The fence seals each command with the epoch of its instance's binding
    (_seal_command). On main the trigger compared that epoch with the station
    epoch, which every binding, retirement and AMBIGUOUS transition of any peer
    moves, so once both peers were bound every plain result of the peer bound
    first raised the event. Plan 2026-08-18 (section 4, store_result; section
    7.4) asks for it on a result of the same instance with an old epoch, taken
    as the late completion of its command, and the daemon already reads "old"
    that way for a lease close (_close_outcome_from_result_locked: no binding,
    or a binding whose epoch is not the sealed one). On main the payload also
    lacked reason and duration_s, so the real writer refused it.

    The line: command_id, expected_instance_prefix, origin_instance_prefix,
    expected_epoch (sealed), origin_epoch (the station epoch, as in
    late_result_fenced), binding_epoch (the binding's epoch now, null when no
    binding is left), reason binding_epoch_changed, decision accepted or
    discarded (as store_result's HTTP answer says), duration_s 0.0.
    """

    EVENT = "late_result_same_instance"

    def _state(self, tmp: str, clock: FakeClock | None = None):
        state = loopback.ServerState("k", time_fn=clock or FakeClock())
        root = Path(tmp)
        paths = RuntimePaths(
            root, root / "audit", root / "coordination.json", root / "runs.json"
        )
        writer = _LockCheckedWriter(state, JsonlAuditWriter(paths, "gen-same-instance"))
        state.audit_writer = writer
        return state, writer, root / "audit" / "events.jsonl"

    def _lines(self, audit_file: Path) -> list[dict]:
        return [e for e in _audit_lines(audit_file) if e.get("event") == self.EVENT]

    def _assert_line(
        self,
        line: dict,
        command_id: int,
        epochs: tuple[object, object, object],
        decision: str,
        instance: str = INST_C1,
    ) -> None:
        prefix = instance_fence_mod.instance_prefix(instance)
        self.assertEqual(line.get("command_id"), command_id, line)
        self.assertEqual(
            (line.get("expected_instance_prefix"), line.get("origin_instance_prefix")),
            (prefix, prefix),
            line,
        )
        self.assertEqual(
            (line.get("expected_epoch"), line.get("origin_epoch"), line.get("binding_epoch")),
            epochs,
            line,
        )
        self.assertIn("binding_epoch", line)
        self.assertEqual(
            (line.get("reason"), line.get("decision"), line.get("duration_s")),
            ("binding_epoch_changed", decision, 0.0),
            line,
        )
        self.assertEqual(line.get("daemon_generation"), "gen-same-instance", line)

    def test_a_result_whose_own_binding_kept_its_epoch_raises_no_event(self) -> None:
        # The flood (PR 418 follow-up, probe on main): another binding, another
        # peer's AMBIGUOUS transition or its relaunch moves the station epoch,
        # not the epoch of this result's own binding. Mutant killed: the
        # comparison with the station epoch (main), which raised the event for
        # every plain result of the peer bound first.
        for scenario in ("server_first", "client_first", "client_ambiguous", "client_relaunched"):
            with self.subTest(scenario=scenario), TemporaryDirectory() as tmp:
                state, writer, audit_file = self._state(tmp)
                if scenario == "client_first":
                    _bind(state, INST_C1, "client", 2001)
                    _bind(state, INST_S1, "server", 2002)
                    first = INST_C1
                else:
                    _bind(state, INST_S1, "server", 2002)
                    _bind(state, INST_C1, "client", 2001)
                    first = INST_S1
                client: str | None = INST_C1
                if scenario == "client_ambiguous":
                    state.record_poll("client", instance=INST_C1, source_pid=9999)
                    self.assertEqual(
                        state._bindings[INST_C1].state, instance_fence_mod.BINDING_AMBIGUOUS
                    )
                    client = None
                elif scenario == "client_relaunched":
                    state.retire_role("run-fence", "client", "replace-role")
                    _bind(state, INST_C2, "client", 2003)
                    client = INST_C2
                self.assertNotEqual(state._bindings[first].epoch, state._station_epoch)
                results = [("server", INST_S1, "world_time_get")] * 2
                if client is not None:
                    results += [("client", client, "camera_get")] * 2
                for peer, instance, cmd in results:
                    status, payload = state.enqueue_command(cmd, {}, peer=peer)
                    self.assertEqual(status, 200, payload)
                    result_status, result = state.store_result(
                        {"id": payload["id"], "ok": 1, "value": 5}, instance=instance
                    )
                    self.assertEqual(
                        (result_status, result.get("discarded")), (200, None), result
                    )
                    stored = state.take_result(payload["id"])
                    self.assertEqual((stored or {}).get("value"), 5, stored)
                state.status_snapshot()
                self.assertNotIn(self.EVENT, writer.attempted, writer.attempted)
                self.assertEqual(self._lines(audit_file), [])

    def test_a_late_result_of_the_same_instance_reaches_the_real_audit_file(self) -> None:
        # The binding went AMBIGUOUS after the command was delivered; the
        # answer comes while it is AMBIGUOUS, or after it is BOUND again (the
        # epoch stays the new one). A command sealed after the move writes
        # nothing. The answer is kept for /await, as before. Mutants killed:
        # the payload without reason, decision or duration_s (main: refused);
        # a wrong epoch in the line; the write made under the broker lock.
        for answered_while in ("ambiguous", "bound_again"):
            with self.subTest(answered_while=answered_while), TemporaryDirectory() as tmp:
                clock = FakeClock()
                state, writer, audit_file = self._state(tmp, clock)
                command_id, sealed_epoch = _late_same_instance_command(self, state)
                if answered_while == "bound_again":
                    clock.advance(loopback.PEER_RECONNECT_GAP_S + 1.0)
                    state.record_poll("client", instance=INST_C1, source_pid=2001)
                    self.assertEqual(
                        state._bindings[INST_C1].state, instance_fence_mod.BINDING_BOUND
                    )
                    status, fresh = state.enqueue_command("camera_get", {}, peer="client")
                    self.assertEqual(status, 200, fresh)
                    _status, poll = state.record_poll(
                        "client", instance=INST_C1, source_pid=2001
                    )
                    self.assertEqual([c.get("id") for c in poll["commands"]], [fresh["id"]])
                    result_status, result = state.store_result(
                        {"id": fresh["id"], "ok": 1, "value": 6}, instance=INST_C1
                    )
                    self.assertEqual((result_status, result.get("discarded")), (200, None), result)
                binding_epoch = state._bindings[INST_C1].epoch
                station_epoch = state._station_epoch
                result_status, result = state.store_result(
                    {"id": command_id, "ok": 1, "value": 9}, instance=INST_C1
                )
                self.assertEqual(
                    (result_status, result),
                    (200, {"ok": True, "id": command_id, "ok_value": 1}),
                )
                stored = state.take_result(command_id)
                self.assertEqual((stored or {}).get("value"), 9, stored)
                lines = self._lines(audit_file)
                self.assertEqual(len(lines), 1, _audit_lines(audit_file))
                self._assert_line(
                    lines[0], command_id, (sealed_epoch, station_epoch, binding_epoch), "accepted"
                )
                self.assertNotIn(INST_C1, audit_file.read_text(encoding="utf-8"))
                self.assertEqual(writer.under_lock, [], "audit written under the broker lock")

    def _move_the_station_epoch(self, state: loopback.ServerState) -> None:
        """A binding of another run is installed, then retired: the station
        epoch moves, and no binding of the run under test changes."""
        before = state._station_epoch
        other_run = f"run-other-{before}"
        other = str(uuid.UUID(int=(0x6 << 124) | (before + 1), version=4))
        bindings = {i: (b.epoch, b.state) for i, b in state._bindings.items()}
        _bind(state, other, "client", 4000 + before, run_id=other_run)
        state.retire_role(other_run, "client", "stopped")
        self.assertEqual(state._station_epoch, before + 2)
        self.assertEqual(
            {i: (b.epoch, b.state) for i, b in state._bindings.items() if i != other},
            bindings,
        )

    def _readings(self, state: loopback.ServerState, instance: str) -> tuple:
        """What the server poll and the client poll last read (None: not
        polled yet), and the state of the instance's binding."""
        return (
            state._peer_last_class.get("server"),
            state._peer_last_class.get("client"),
            state._bindings[instance].state,
        )

    def _poll_reads(
        self,
        state: loopback.ServerState,
        peer: str,
        instance: str,
        pid: int | None,
        reading: str,
    ) -> None:
        """One poll of peer presenting instance from pid (None: no pid); it
        reads reading and delivers nothing."""
        _status, poll = state.record_poll(peer, instance=instance, source_pid=pid)
        self.assertEqual((poll["bind"], poll["commands"]), (reading, []))

    def _without_a_pid(
        self,
        state: loopback.ServerState,
        instance: str,
        peers: tuple[str, ...],
        clock: FakeClock | None = None,
    ) -> None:
        """Each poll in peers comes once without a pid (its socket was not
        attributed this tick), in that order and at one instant: it reads
        instance_unattributed and leaves the binding as it is
        (loopback.py:7635-7639): same object, state and epoch. With clock,
        the clock first moves 0.01 s, so these polls are newer than every
        poll before them; each poll is stamped with that instant."""
        if clock is not None and peers:
            clock.advance(0.01)
        for peer in peers:
            binding = state._bindings[instance]
            before = (binding.state, binding.epoch)
            self._poll_reads(state, peer, instance, None, "instance_unattributed")
            self.assertIs(state._bindings[instance], binding)
            self.assertEqual((binding.state, binding.epoch), before)
            if clock is not None:
                self.assertEqual(state._last_poll_at[peer], clock())

    def _keep_polling(
        self,
        state: loopback.ServerState,
        instance: str,
        pid: int,
        other: str | None,
        lose_pid: tuple[tuple[str, ...], ...],
        clock: FakeClock,
    ) -> None:
        """Just before an answer: the poll of other (when given) reads BOUND
        again; then the polls in lose_pid come without a pid, group by
        group: the polls of one group at one instant, each group 0.01 s
        after the polls before it."""
        if other is not None:
            self._poll_reads(state, other, instance, pid, instance_fence_mod.BINDING_BOUND)
        for group in lose_pid:
            self._without_a_pid(state, instance, group, clock)

    def _bound_again_with_a_fresh_command(
        self,
        state: loopback.ServerState,
        clock: FakeClock,
        instance: str,
        pid: int,
        peer: str,
        cmd: str,
        before_answer: Callable[[], None] | None = None,
        wait: float = 0.0,
    ) -> tuple:
        """Past the reconnect gap, a poll from the bound pid makes the binding
        BOUND again (its epoch stays the new one). A command sealed after the
        move is delivered; the station epoch moves before it is answered, its
        own binding's epoch does not. before_answer runs, then the answer
        comes wait seconds later, with no poll between them; it is kept for
        /await. Returns the readings (_readings) when the answer came, and
        how long after the last poll it came (_age_band)."""
        clock.advance(loopback.PEER_RECONNECT_GAP_S + 1.0)
        state.record_poll(peer, instance=instance, source_pid=pid)
        self.assertEqual(state._bindings[instance].state, instance_fence_mod.BINDING_BOUND)
        status, fresh = state.enqueue_command(cmd, {}, peer=peer)
        self.assertEqual(status, 200, fresh)
        _status, poll = state.record_poll(peer, instance=instance, source_pid=pid)
        self.assertEqual([c.get("id") for c in poll["commands"]], [fresh["id"]])
        sealed = state._command_fence[fresh["id"]][1]
        self.assertEqual(sealed, state._bindings[instance].epoch)
        self._move_the_station_epoch(state)
        self.assertNotEqual(state._station_epoch, sealed)
        if before_answer is not None:
            before_answer()
        clock.advance(wait)
        self.assertEqual(state._bindings[instance].epoch, sealed)
        readings = self._readings(state, instance)
        band = self._age_band(state, clock)
        result_status, result = state.store_result(
            {"id": fresh["id"], "ok": 1, "value": 6}, instance=instance
        )
        self.assertEqual((result_status, result.get("discarded")), (200, None), result)
        self.assertEqual((state.take_result(fresh["id"]) or {}).get("value"), 6)
        return readings, band

    # The daemon's time limits an answer can come past, in seconds after the
    # last poll: the reconnect gap, the liveness window (PEER_STALE_S), and
    # the TTL of a queued command. WAITS puts one answer in each band.
    AGE_LIMITS = (
        loopback.PEER_RECONNECT_GAP_S,
        loopback.PEER_STALE_S,
        loopback.COMMAND_TTL_S,
    )
    WAITS = (0.0,) + tuple(limit + 1.0 for limit in AGE_LIMITS)

    def _band(self, since: float) -> int:
        """How many AGE_LIMITS since is past: 0 within the reconnect gap, 3
        past the command TTL."""
        return sum(since > limit for limit in self.AGE_LIMITS)

    def _age_band(self, state: loopback.ServerState, clock: FakeClock) -> int:
        """_band of the time since the newer of the two polls (_last_poll_at;
        a peer that never polled does not count)."""
        return self._band(clock() - max(t for t in state._last_poll_at.values() if t is not None))

    def test_a_late_result_of_a_server_or_offline_binding_is_audited(self) -> None:
        # The other positive tests here use a client binding (last review of
        # PR 419, P3). The trigger does not look at the role: a server
        # binding, and an offline instance (one process that polls for both
        # peers), write the same line when their own binding moved on,
        # whether the old answer comes while the binding is AMBIGUOUS or once
        # it is BOUND again. A command sealed after the move writes nothing,
        # also when the station epoch moved before its answer. In every setup
        # the sealed, binding and station epochs are three values. The second
        # pid presents the offline instance through the poll that delivered
        # the command, or through its other poll (last review of PR 421, P3).
        # A poll that presents the offline instance with a pid reads BOUND or
        # AMBIGUOUS. One that comes without a pid reads instance_unattributed
        # and leaves the binding as it is; it can come on either poll, or on
        # both, in any state (lose_pid: just before each answer, newer than
        # the polls before it; with bound_again the old answer follows the
        # fresh one with no poll between them). When both polls lose the
        # pid, they do so at one instant or 0.01 s apart, either one first
        # (review r3 of PR 424). Each answer comes right after the polls
        # before it, or wait seconds later, past the reconnect gap, the
        # liveness window or the command TTL (WAITS), with no poll between
        # them (reviews r1 and r2 of PR 426). Over those
        # three readings and "not polled yet", the old answer comes in every
        # combination an offline binding that moved on can be in, and the
        # fresh answer in every one with the binding BOUND again, each at
        # every wait; the test checks it visited each one, with the time
        # since the last poll read from the poll stamps (reviews of PR 423).
        # Mutants killed: the
        # trigger limited to client bindings; offline bindings left out;
        # server bindings left out; the other roles audited only while
        # AMBIGUOUS (PR 421 review r1); for offline, the station epoch
        # deciding, or the station and binding epochs swapped in the line
        # (PR 421 review r2); for offline, no line for the old answer, or a
        # line for the fresh one, in any one combination, and with both polls
        # read without a pid, in any one of those four orders; for either
        # role, the same only when the answer comes past one of those limits.
        # (role, instance, pid, peer of the command, command, peer of pid
        # 9999, follow: the process keeps polling, so within the gap its next
        # poll of the delivering peer reads AMBIGUOUS too, and once the
        # binding is BOUND again its next poll of the other peer reads BOUND
        # before the fresh answer)
        cases = (
            ("server", INST_S1, 1001, "server", "world_time_get", "server", False),
            ("offline", INST_OFF, 3003, "server", "world_time_get", "server", False),
            ("offline", INST_OFF, 3003, "client", "camera_get", "client", False),
            ("offline", INST_OFF, 3003, "server", "world_time_get", "client", False),
            ("offline", INST_OFF, 3003, "client", "camera_get", "server", False),
            ("offline", INST_OFF, 3003, "server", "world_time_get", "client", True),
            ("offline", INST_OFF, 3003, "client", "camera_get", "server", True),
        )
        bound = instance_fence_mod.BINDING_BOUND
        ambiguous = instance_fence_mod.BINDING_AMBIGUOUS
        unattributed = "instance_unattributed"
        # (server poll reads, client poll reads, binding state); None: not
        # polled yet. Only a poll with a pid moves a binding between
        # AMBIGUOUS and BOUND (_note_poll_pid_locked; confirm only moves
        # STARTING to BOUND), so while it is AMBIGUOUS a poll with a pid last
        # read AMBIGUOUS, and once it is BOUND again one last read BOUND; a
        # poll without a pid may then overwrite either reading, or both.
        with_a_pid = {
            (ambiguous, None, ambiguous),
            (None, ambiguous, ambiguous),
            (bound, ambiguous, ambiguous),
            (ambiguous, bound, ambiguous),
            (ambiguous, ambiguous, ambiguous),
            (bound, None, bound),
            (None, bound, bound),
            (bound, ambiguous, bound),
            (ambiguous, bound, bound),
            (bound, bound, bound),
        }
        # The polls that come without a pid just before each answer, in
        # groups (_keep_polling): the polls of one group at one instant, in
        # that order, each group 0.01 s after the polls before it.
        losses = (
            (),
            (("server",),),
            (("client",),),
            (("server", "client"),),
            (("client", "server"),),
            (("server",), ("client",)),
            (("client",), ("server",)),
        )

        def lost(readings: tuple, groups: tuple[tuple[str, ...], ...]) -> tuple:
            server, client, binding_state = readings
            peers = {peer for group in groups for peer in group}
            return (
                unattributed if "server" in peers else server,
                unattributed if "client" in peers else client,
                binding_state,
            )

        reachable = {lost(readings, groups) for readings in with_a_pid for groups in losses}
        self.assertEqual(len(reachable), 24)
        # Each wait lands in its own band: 0, 1, 2 and 3.
        bands = range(len(self.AGE_LIMITS) + 1)
        self.assertEqual([self._band(wait) for wait in self.WAITS], list(bands))
        visited = set()
        fresh_visited = set()
        setups = [
            case + (lose_pid, when, wait)
            for case in cases
            for lose_pid in (losses if case[0] == "offline" else ((),))
            for when in ("ambiguous", "bound_again")
            for wait in self.WAITS
        ]
        for (
            role,
            instance,
            pid,
            peer,
            cmd,
            conflict_peer,
            follow,
            lose_pid,
            answered_while,
            wait,
        ) in setups:
            with self.subTest(
                role=role,
                peer=peer,
                conflict_peer=conflict_peer,
                follow=follow,
                lose_pid=lose_pid,
                answered_while=answered_while,
                wait=wait,
            ), TemporaryDirectory() as tmp:
                clock = FakeClock()
                state, writer, audit_file = self._state(tmp, clock)
                _bind(state, instance, role, pid)
                status, payload = state.enqueue_command(cmd, {}, peer=peer)
                self.assertEqual(status, 200, payload)
                command_id = payload["id"]
                _status, poll = state.record_poll(peer, instance=instance, source_pid=pid)
                self.assertEqual([c.get("id") for c in poll["commands"]], [command_id])
                sealed_epoch = state._bindings[instance].epoch
                self.assertEqual(state._command_fence[command_id][1], sealed_epoch)
                if conflict_peer != peer:
                    # The offline process polls for its other peer too;
                    # nothing is queued there.
                    self._poll_reads(state, conflict_peer, instance, pid, bound)
                self._poll_reads(state, conflict_peer, instance, 9999, ambiguous)
                self.assertEqual(state._bindings[instance].state, ambiguous)
                if conflict_peer != peer:
                    # The poll that delivered the command still reads BOUND.
                    self.assertEqual(state._peer_last_class[peer], bound)
                    if follow:
                        self._poll_reads(state, peer, instance, pid, ambiguous)
                if role == "server":
                    # The client bound after it moves the station epoch only.
                    _bind(state, INST_C1, "client", 2001)
                else:
                    # An offline run has no other peer: another run's binding,
                    # installed and retired, moves the station epoch only.
                    self._move_the_station_epoch(state)
                before_fresh = functools.partial(
                    self._keep_polling,
                    state,
                    instance,
                    pid,
                    conflict_peer if follow else None,
                    lose_pid,
                    clock,
                )
                if answered_while == "bound_again":
                    # The old answer comes right after the fresh one, with no
                    # poll between them: both come wait seconds after the
                    # last poll.
                    fresh = self._bound_again_with_a_fresh_command(
                        state, clock, instance, pid, peer, cmd, before_fresh, wait
                    )
                    self.assertEqual(self._lines(audit_file), [])
                else:
                    self._keep_polling(state, instance, pid, None, lose_pid, clock)
                    clock.advance(wait)
                if role == "offline":
                    visited.add((self._readings(state, instance), self._age_band(state, clock)))
                binding_epoch = state._bindings[instance].epoch
                station_epoch = state._station_epoch
                self.assertEqual(len({sealed_epoch, binding_epoch, station_epoch}), 3)
                result_status, result = state.store_result(
                    {"id": command_id, "ok": 1, "value": 9}, instance=instance
                )
                self.assertEqual(
                    (result_status, result),
                    (200, {"ok": True, "id": command_id, "ok_value": 1}),
                )
                lines = self._lines(audit_file)
                self.assertEqual(len(lines), 1, _audit_lines(audit_file))
                self._assert_line(
                    lines[0],
                    command_id,
                    (sealed_epoch, station_epoch, binding_epoch),
                    "accepted",
                    instance=instance,
                )
                self.assertEqual((state.take_result(command_id) or {}).get("value"), 9)
                if answered_while == "ambiguous":
                    fresh = self._bound_again_with_a_fresh_command(
                        state, clock, instance, pid, peer, cmd, before_fresh, wait
                    )
                    self.assertEqual(len(self._lines(audit_file)), 1, _audit_lines(audit_file))
                if role == "offline":
                    fresh_visited.add(fresh)
                self.assertEqual(writer.attempted.count(self.EVENT), 1, writer.attempted)
                self.assertNotIn(instance, audit_file.read_text(encoding="utf-8"))
                self.assertEqual(writer.under_lock, [], "audit written under the broker lock")
        # Each combination, with the answer in each band of time since the
        # last poll.
        self.assertEqual(visited, {(r, b) for r in reachable for b in bands})
        self.assertEqual(fresh_visited, {(r, b) for r in reachable if r[2] == bound for b in bands})

    def test_an_offline_late_answer_when_a_poll_lost_its_pid_before_the_other_polled(
        self,
    ) -> None:
        # The readings do not say in which order the polls came (review r1 of
        # PR 424, P3). In the test above a poll without a pid comes last,
        # just before the answer. Here the poll that delivered the command
        # comes without a pid first; then the other poll comes with the pid:
        # within the gap it reads AMBIGUOUS, past the gap it makes the
        # binding BOUND again and delivers a fresh command. The clock moves
        # between the polls, so the reading without a pid is the older one.
        # The old answer still writes its one line, and the fresh one none.
        # Each answer comes right after the last poll, or wait seconds later,
        # past the reconnect gap, the liveness window or the command TTL
        # (WAITS; reviews r1 and r2 of PR 426). Mutants killed: for offline,
        # no line for the old answer, or a line for the fresh one, when the
        # poll that read no pid is the older.
        ambiguous = instance_fence_mod.BINDING_AMBIGUOUS
        bound = instance_fence_mod.BINDING_BOUND
        directions = (
            ("server", "world_time_get", "client", "camera_get"),
            ("client", "camera_get", "server", "world_time_get"),
        )
        answers = [(a, w) for a in ("ambiguous", "bound_again") for w in self.WAITS]
        for peer, cmd, other, other_cmd in directions:
            for answered_while, wait in answers:
                with self.subTest(
                    peer=peer, other=other, answered_while=answered_while, wait=wait
                ), TemporaryDirectory() as tmp:
                    clock = FakeClock()
                    state, writer, audit_file = self._state(tmp, clock)
                    _bind(state, INST_OFF, "offline", 3003)
                    status, payload = state.enqueue_command(cmd, {}, peer=peer)
                    self.assertEqual(status, 200, payload)
                    command_id = payload["id"]
                    _status, poll = state.record_poll(peer, instance=INST_OFF, source_pid=3003)
                    self.assertEqual([c.get("id") for c in poll["commands"]], [command_id])
                    sealed_epoch = state._bindings[INST_OFF].epoch
                    self._poll_reads(state, other, INST_OFF, 9999, ambiguous)
                    clock.advance(0.01)
                    self._without_a_pid(state, INST_OFF, (peer,))
                    self._move_the_station_epoch(state)
                    clock.advance(0.01)
                    if answered_while == "ambiguous":
                        self._poll_reads(state, other, INST_OFF, 3003, ambiguous)
                    else:
                        fresh = self._bound_again_with_a_fresh_command(
                            state, clock, INST_OFF, 3003, other, other_cmd, wait=wait
                        )
                        self.assertEqual(self._lines(audit_file), [])
                    binding_state = ambiguous if answered_while == "ambiguous" else bound
                    readings = {peer: "instance_unattributed", other: binding_state}
                    self.assertEqual(
                        self._readings(state, INST_OFF),
                        (readings["server"], readings["client"], binding_state),
                    )
                    if answered_while == "bound_again":
                        # The old answer comes right after the fresh one.
                        self.assertEqual(
                            fresh, (self._readings(state, INST_OFF), self._band(wait))
                        )
                    else:
                        clock.advance(wait)
                    self.assertLess(state._last_poll_at[peer], state._last_poll_at[other])
                    self.assertEqual(self._age_band(state, clock), self._band(wait))
                    binding_epoch = state._bindings[INST_OFF].epoch
                    station_epoch = state._station_epoch
                    self.assertEqual(len({sealed_epoch, binding_epoch, station_epoch}), 3)
                    result_status, result = state.store_result(
                        {"id": command_id, "ok": 1, "value": 9}, instance=INST_OFF
                    )
                    self.assertEqual(
                        (result_status, result),
                        (200, {"ok": True, "id": command_id, "ok_value": 1}),
                    )
                    lines = self._lines(audit_file)
                    self.assertEqual(len(lines), 1, _audit_lines(audit_file))
                    self._assert_line(
                        lines[0],
                        command_id,
                        (sealed_epoch, station_epoch, binding_epoch),
                        "accepted",
                        instance=INST_OFF,
                    )
                    self.assertEqual((state.take_result(command_id) or {}).get("value"), 9)
                    self.assertEqual(writer.attempted.count(self.EVENT), 1, writer.attempted)
                    self.assertNotIn(INST_OFF, audit_file.read_text(encoding="utf-8"))
                    self.assertEqual(
                        writer.under_lock, [], "audit written under the broker lock"
                    )

    def test_a_late_result_after_the_binding_is_gone_has_no_binding_epoch(self) -> None:
        # The binding was retired, then RETIRED_INSTANCE_LIMIT later
        # retirements dropped the instance from the retired list: the fence
        # still names it, no binding is left, and the answer is still kept (as
        # on main). No binding is not the sealed epoch, the same reading as
        # _close_outcome_from_result_locked. Mutants killed: reading the
        # binding with no None check (the result raises); no line without a
        # binding; binding_epoch other than null.
        with TemporaryDirectory() as tmp:
            state, writer, audit_file = self._state(tmp)
            _bind(state, INST_C1, "client", 2001, run_id="run-gone")
            status, payload = state.enqueue_command("camera_get", {}, peer="client")
            self.assertEqual(status, 200, payload)
            _status, poll = state.record_poll("client", instance=INST_C1, source_pid=2001)
            self.assertEqual([c.get("id") for c in poll["commands"]], [payload["id"]])
            sealed_epoch = state._bindings[INST_C1].epoch
            state.retire_role("run-gone", "client", "stopped")
            # Guard, unchanged: while the instance is listed as retired, its
            # result is refused before the epoch check.
            result_status, result = state.store_result(
                {"id": payload["id"], "ok": 1, "value": 9}, instance=INST_C1
            )
            self.assertEqual((result_status, result.get("error")), (409, "binding_retired"))
            for index in range(loopback.RETIRED_INSTANCE_LIMIT):
                other = str(uuid.UUID(int=(0x5 << 124) | (index + 1), version=4))
                _bind(state, other, "client", 3000 + index, run_id=f"run-x{index}")
                state.retire_role(f"run-x{index}", "client", "stopped")
            self.assertNotIn(INST_C1, state._retired_instances)
            self.assertNotIn(INST_C1, state._bindings)
            self.assertIn(payload["id"], state._command_fence)
            station_epoch = state._station_epoch
            result_status, result = state.store_result(
                {"id": payload["id"], "ok": 1, "value": 9}, instance=INST_C1
            )
            self.assertEqual(
                (result_status, result), (200, {"ok": True, "id": payload["id"], "ok_value": 1})
            )
            self.assertEqual((state.take_result(payload["id"]) or {}).get("value"), 9)
            lines = self._lines(audit_file)
            self.assertEqual(len(lines), 1, _audit_lines(audit_file))
            self._assert_line(
                lines[0], payload["id"], (sealed_epoch, station_epoch, None), "accepted"
            )
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")

    def test_a_retried_copy_writes_nothing_and_a_discarded_copy_says_so(self) -> None:
        # The bridge resends a failed result POST once with retry (d67f): a
        # copy of a result already stored changes nothing, so it writes no
        # second line. A plain copy (no retry) is a result the daemon handles:
        # before the answer is read it is stored again and accepted, as on
        # main, and writes its own line; after the answer was read it is
        # discarded (its HTTP answer says so), and its line says discarded.
        # Mutants killed: the line raised before the retry check; a decision
        # that ignores the discard; no line for a result already stored
        # (review r1).
        with TemporaryDirectory() as tmp:
            state, writer, audit_file = self._state(tmp)
            command_id, sealed_epoch = _late_same_instance_command(self, state)
            body = {"id": command_id, "ok": 1, "value": 9}
            self.assertEqual(
                state.store_result(dict(body), instance=INST_C1),
                (200, {"ok": True, "id": command_id, "ok_value": 1}),
            )
            result_status, copy = state.store_result(dict(body), instance=INST_C1, retry=True)
            self.assertEqual((result_status, copy.get("duplicate")), (200, True), copy)
            self.assertEqual(
                state.store_result(dict(body), instance=INST_C1),
                (200, {"ok": True, "id": command_id, "ok_value": 1}),
            )
            self.assertEqual((state.take_result(command_id, remove=True) or {}).get("value"), 9)
            result_status, late_copy = state.store_result(dict(body), instance=INST_C1)
            self.assertEqual((result_status, late_copy.get("discarded")), (200, True), late_copy)
            lines = self._lines(audit_file)
            self.assertEqual(
                [(e.get("command_id"), e.get("decision")) for e in lines],
                [(command_id, "accepted"), (command_id, "accepted"), (command_id, "discarded")],
                _audit_lines(audit_file),
            )
            epochs = (sealed_epoch, state._station_epoch, state._bindings[INST_C1].epoch)
            for line, decision in zip(lines, ("accepted", "accepted", "discarded")):
                self._assert_line(line, command_id, epochs, decision)
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")

    def test_a_first_result_sent_as_a_retry_is_audited(self) -> None:
        # The bridge marks a resend with retry even when the first POST never
        # reached the daemon: then that copy is the first result the daemon
        # handles. It is stored and accepted, as on main, and writes the line.
        # Mutant killed: skipping every result sent with retry (review r2).
        with TemporaryDirectory() as tmp:
            state, writer, audit_file = self._state(tmp)
            command_id, sealed_epoch = _late_same_instance_command(self, state)
            self.assertEqual(
                state.store_result(
                    {"id": command_id, "ok": 1, "value": 9}, instance=INST_C1, retry=True
                ),
                (200, {"ok": True, "id": command_id, "ok_value": 1}),
            )
            self.assertEqual((state.take_result(command_id) or {}).get("value"), 9)
            lines = self._lines(audit_file)
            self.assertEqual(len(lines), 1, _audit_lines(audit_file))
            epochs = (sealed_epoch, state._station_epoch, state._bindings[INST_C1].epoch)
            self._assert_line(lines[0], command_id, epochs, "accepted")
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")

    def test_an_unreadable_binding_is_judged_by_its_epoch(self) -> None:
        # A poll from the bound pid whose creation time cannot be read leaves
        # the binding UNREADABLE without moving its epoch
        # (_note_poll_pid_locked). After an AMBIGUOUS transition the epoch has
        # moved, and the old command's answer writes its line; with no
        # AMBIGUOUS before, the epoch is still the sealed one and nothing is
        # raised. Mutant killed: no event while the binding is UNREADABLE
        # (review r2).
        for moved in (True, False):
            with self.subTest(moved=moved), TemporaryDirectory() as tmp:
                state, writer, audit_file = self._state(tmp)
                if moved:
                    command_id, sealed_epoch = _late_same_instance_command(self, state)
                else:
                    _bind(state, INST_C1, "client", 2001)
                    status, payload = state.enqueue_command("camera_get", {}, peer="client")
                    self.assertEqual(status, 200, payload)
                    _status, poll = state.record_poll(
                        "client", instance=INST_C1, source_pid=2001
                    )
                    self.assertEqual([c.get("id") for c in poll["commands"]], [payload["id"]])
                    command_id = payload["id"]
                    sealed_epoch = state._bindings[INST_C1].epoch
                epoch_before = state._bindings[INST_C1].epoch
                with patch.object(state, "_lookup_creation_time", return_value=None):
                    state.record_poll("client", instance=INST_C1, source_pid=2001)
                binding = state._bindings[INST_C1]
                self.assertEqual(binding.state, instance_fence_mod.BINDING_UNREADABLE)
                self.assertEqual(binding.epoch, epoch_before)
                self.assertEqual(binding.epoch != sealed_epoch, moved)
                self.assertEqual(
                    state.store_result(
                        {"id": command_id, "ok": 1, "value": 9}, instance=INST_C1
                    ),
                    (200, {"ok": True, "id": command_id, "ok_value": 1}),
                )
                self.assertEqual((state.take_result(command_id) or {}).get("value"), 9)
                lines = self._lines(audit_file)
                if moved:
                    self.assertEqual(len(lines), 1, _audit_lines(audit_file))
                    epochs = (sealed_epoch, state._station_epoch, binding.epoch)
                    self._assert_line(lines[0], command_id, epochs, "accepted")
                else:
                    self.assertEqual(lines, [])
                    self.assertNotIn(self.EVENT, writer.attempted, writer.attempted)
                self.assertEqual(writer.under_lock, [], "audit written under the broker lock")

    def test_a_caller_holding_the_broker_lock_gets_no_audit_write_under_it(self) -> None:
        # The broker lock is an RLock: a caller that already holds it still
        # holds it after store_result's own section. The line is written at
        # the next lock-free point (status_snapshot). Mutant killed: writing
        # right after store_result's own lock section.
        with TemporaryDirectory() as tmp:
            state, writer, audit_file = self._state(tmp)
            command_id, _sealed = _late_same_instance_command(self, state)
            with state._lock:  # type: ignore[attr-defined]
                result_status, result = state.store_result(
                    {"id": command_id, "ok": 1, "value": 9}, instance=INST_C1
                )
                self.assertEqual(result_status, 200, result)
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")
            state.status_snapshot()
            self.assertEqual(writer.under_lock, [], "audit written under the broker lock")
            lines = self._lines(audit_file)
            self.assertEqual(
                [(e.get("command_id"), e.get("decision")) for e in lines],
                [(command_id, "accepted")],
                _audit_lines(audit_file),
            )

    def test_the_line_is_written_when_a_later_step_of_the_result_fails(self) -> None:
        # A step after the answer is kept raises, inside store_result's lock
        # section or after it: the line is still written, and the error still
        # reaches the caller. Mutant killed: the line queued only once the
        # whole lock section, or the flush after it, has returned.
        for step in (
            "_note_hold_result_locked",
            "_drain_close_outcomes_locked",
            "_flush_close_outcomes",
        ):
            with self.subTest(step=step), TemporaryDirectory() as tmp:
                state, writer, audit_file = self._state(tmp)
                command_id, _sealed = _late_same_instance_command(self, state)
                with patch.object(state, step, side_effect=RuntimeError("injected")):
                    with self.assertRaises(RuntimeError):
                        state.store_result(
                            {"id": command_id, "ok": 1, "value": 9}, instance=INST_C1
                        )
                lines = self._lines(audit_file)
                self.assertEqual(
                    [(e.get("command_id"), e.get("decision")) for e in lines],
                    [(command_id, "accepted")],
                    _audit_lines(audit_file),
                )
                self.assertEqual(writer.under_lock, [], "audit written under the broker lock")


class EnforceBridgeFenceTest(unittest.TestCase):
    def test_reload_key_after_failure_does_not_assign_peer_instance(self) -> None:
        for bridge in BRIDGES:
            with self.subTest(bridge=bridge.name):
                source = bridge.read_text(encoding="utf-8")
                self.assertIn("protected string m_PeerInstance;", source)
                reload_body = _method_body(
                    source, "protected void ReloadKeyAfterFailure()"
                )
                self.assertNotIn("m_PeerInstance", reload_body)

    def test_try_init_copies_instance_once_in_both_bridges(self) -> None:
        for bridge in BRIDGES:
            with self.subTest(bridge=bridge.name):
                source = bridge.read_text(encoding="utf-8")
                try_init = _method_body(source, "protected void TryInit()")
                self.assertIn("m_PeerInstance", try_init)
                self.assertIn("cfg.instance", try_init)
                start = _method_body(source, "protected void StartPoll()")
                self.assertIn("&inst=", start)
                self.assertIn("EncodeQueryValue(m_PeerInstance)", start)
                post = _method_body(source, "protected void PostResult(MCPResult result)")
                self.assertIn("&inst=", post)

    def test_start_poll_omits_inst_when_peer_instance_empty(self) -> None:
        for bridge in BRIDGES:
            with self.subTest(bridge=bridge.name):
                start = _method_body(
                    bridge.read_text(encoding="utf-8"), "protected void StartPoll()"
                )
                self.assertIn('m_PeerInstance != ""', start)
                self.assertNotIn("&inst=\"\"", start)
                self.assertIn("m_PeerInstance", start)


class LifecycleFenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        (self.game / "DayZDiag_x64.exe").write_bytes(b"")
        (self.game / "DayZ_BE.exe").write_bytes(b"")
        (self.game / "DayZ_x64.exe").write_bytes(b"")
        paths = RuntimePaths(
            self.root / "runtime",
            self.root / "runtime" / "audit",
            self.root / "runtime" / "coordination.json",
            self.root / "runtime" / "runs.json",
        )
        self.events: list[dict[str, object]] = []
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=lambda event: self.events.append(event) or True,
        )
        status, acquired = self.coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(status, 200)
        self.token = acquired["lease_token"]
        self.store = RunManifestStore(paths)
        self.state = loopback.ServerState("k")
        self.snapshots: dict[int, dict[str, object]] = {}
        self.launcher = _IncrementingLauncher()

        class _Guard:
            def __init__(self, snapshots: dict[int, dict[str, object]]) -> None:
                self.snapshots = snapshots

            def snapshot(self, pid: int) -> dict[str, object]:
                return dict(self.snapshots.get(pid, {"error": "identity_unavailable"}))

            def terminate(self, record: ProcessRecord) -> dict[str, object]:
                return {"terminated": True}

        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=lambda event: self.events.append(event) or True,
            guard=_Guard(self.snapshots),
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=self.game,
            launcher=self.launcher,
            id_fn=lambda: "run-fence-1",
            bindings=self.state,
            # 79e2: the same ServerState, read-only, so a client replacement is
            # revalidated against the bridge at the instant of the kill.
            bridge_probe=self.state.status_snapshot,
        )
        self.state.lifecycle = self.lifecycle

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _profile(self, name: str) -> Path:
        directory = self.root / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "dayz_mcp.json").write_text(
            json.dumps(
                {"url": "http://127.0.0.1:8765/", "key": "k", "pollHz": 5},
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        return directory

    def _request(self, role: str, profiles: Path, run_id: str | None = None) -> dict[str, object]:
        payload: dict[str, object] = {
            "argv": [str(self.game / "DayZDiag_x64.exe"), "-mission=test"],
            "cwd": str(self.game),
            "role": role,
            "window_style": "normal",
            "label": "fence",
            "mod": "@Mod",
            "profiles": str(profiles),
            "mission": str(self._mission_dir()),
        }
        if run_id is None and role in {"server", "offline"}:
            # M15: a launch that creates its run carries the seal of its mod
            # set, and start_run rotates the mission storage before spawning.
            payload["storage_seal"] = "a" * 64
        if run_id is not None:
            payload["run_id"] = run_id
            # 79e2: the witness of the gate that authorised superseding a live
            # client. This fixture never polls, so the peer row carries null
            # ages: never polled, which is evidence and not silence.
            payload["replace_if_not_polling_since"] = int(time.time() * 1000)
        return payload

    def _mission_dir(self) -> Path:
        mission = self.root / "mission"
        mission.mkdir(parents=True, exist_ok=True)
        return mission

    def _seed_next_pid(self, role: str) -> ProcessRecord:
        record = _record(self.launcher.next_pid, role)
        self.snapshots[record.pid] = _snapshot(record)
        return record

    def test_adopt_run_does_not_confirm_binding(self) -> None:
        record = _record(107, "client")
        self.store.add(
            RunRecord(
                "run-existing",
                None,
                None,
                "RUNNING_IDLE",
                "same",
                "@Mod",
                "profiles",
                "mission",
                [record],
            )
        )
        self.snapshots[record.pid] = _snapshot(record)
        stamp_launcher(self.lifecycle, "run-existing", IDENTITY_A)
        result = self.lifecycle.adopt_run(IDENTITY_A, self.token, "run-existing")
        self.assertEqual(result.get("ok"), True, result)
        bound = [
            binding
            for binding in self.state._bindings.values()
            if binding.state == "BOUND"
        ]
        self.assertEqual(bound, [])

    def test_start_run_writes_instance_before_popen(self) -> None:
        profiles = self._profile("client_profiles")
        config_path = profiles / "dayz_mcp.json"
        self.launcher.config_path = config_path
        self._seed_next_pid("client")
        result = self.lifecycle.start_run(
            IDENTITY_A, self.token, self._request("client", profiles)
        )
        self.assertTrue(result.get("ok"), result)
        minted = self.launcher.instance_at_launch
        self.assertIsNotNone(minted)
        self.assertEqual(uuid.UUID(str(minted)).version, 4)
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["instance"], minted)
        self.assertGreaterEqual(len(self.launcher.calls), 1)

    def test_start_run_does_not_write_mission_config(self) -> None:
        profiles = self._profile("client_profiles")
        mission = self.root / "mpmissions" / "dayzOffline.chernarusplus"
        mission.mkdir(parents=True)
        mission_cfg = mission / "dayz_mcp.json"
        mission_cfg.write_text(
            json.dumps({"url": "http://127.0.0.1:1/", "key": "mission", "pollHz": 5}),
            encoding="utf-8",
        )
        before = mission_cfg.read_bytes()
        self._seed_next_pid("client")
        result = self.lifecycle.start_run(
            IDENTITY_A, self.token, self._request("client", profiles)
        )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(mission_cfg.read_bytes(), before)
        client_cfg = json.loads((profiles / "dayz_mcp.json").read_text(encoding="utf-8"))
        self.assertIn("instance", client_cfg)

    def test_client_relaunch_retires_old_instance_keeps_server(self) -> None:
        server_profiles = self._profile("server_profiles")
        client_profiles = self._profile("client_profiles")
        self._seed_next_pid("server")
        started = self.lifecycle.start_run(
            IDENTITY_A, self.token, self._request("server", server_profiles)
        )
        self.assertTrue(started.get("ok"), started)
        run_id = started["run_id"]
        server_instance = json.loads(
            (server_profiles / "dayz_mcp.json").read_text(encoding="utf-8")
        )["instance"]
        self._seed_next_pid("client")
        first_client = self.lifecycle.start_run(
            IDENTITY_A,
            self.token,
            self._request("client", client_profiles, run_id=run_id),
        )
        self.assertTrue(first_client.get("ok"), first_client)
        client_v1 = json.loads(
            (client_profiles / "dayz_mcp.json").read_text(encoding="utf-8")
        )["instance"]
        old_pid = self.launcher.calls[-1][3]
        self._seed_next_pid("client")
        second_client = self.lifecycle.start_run(
            IDENTITY_A,
            self.token,
            self._request("client", client_profiles, run_id=run_id),
        )
        self.assertTrue(second_client.get("ok"), second_client)
        client_v2 = json.loads(
            (client_profiles / "dayz_mcp.json").read_text(encoding="utf-8")
        )["instance"]
        self.assertNotEqual(client_v1, client_v2)
        status, queued = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, queued)
        _status, stale = self.state.record_poll(
            "client", instance=client_v1, source_pid=old_pid
        )
        self.assertEqual(stale["commands"], [])
        server_binding = self.state._bindings[server_instance]
        self.assertEqual(server_binding.state, "BOUND")

    def _start_bound_client(self) -> tuple[str, str, ProcessRecord]:
        profiles = self._profile("client_profiles")
        record = self._seed_next_pid("client")
        result = self.lifecycle.start_run(
            IDENTITY_A, self.token, self._request("client", profiles)
        )
        self.assertTrue(result.get("ok"), result)
        run_id = str(result["run_id"])
        instance = json.loads(
            (profiles / "dayz_mcp.json").read_text(encoding="utf-8")
        )["instance"]
        self.assertEqual(self.state._bindings[instance].state, "BOUND")
        status, payload = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)
        self.assertGreater(len(self.state._bound_queues.get(instance, [])), 0)
        return run_id, instance, record

    def _assert_binding_retired(self, instance: str) -> None:
        self.assertNotIn(instance, self.state._bindings)
        self.assertIn(instance, self.state._retired_instances)
        self.assertEqual(self.state._bound_queues.get(instance, []), [])

    def _mark_unacknowledged(self, run_id: str) -> RunRecord:
        run = self.store.get(run_id)
        self.assertIsNotNone(run)
        assert run is not None
        run.launch_operation_id = (
            run.launch_operation_id or "22222222-2222-4222-8222-222222222222"
        )
        run.launch_request_sha256 = run.launch_request_sha256 or ("a" * 64)
        run.launch_acknowledged = False
        self.store.replace(run)
        return run

    def test_release_owner_fences_bound_binding_until_adopt(self) -> None:
        run_id, instance, record = self._start_bound_client()
        run = self.store.get(run_id)
        self.assertIsNotNone(run)
        assert run is not None
        disposition = self.lifecycle.begin_release_owner(
            str(run.owner_session_id), str(run.owner_lease_id)
        )
        self.assertTrue(disposition.terminal_event.wait(2.0))
        self.assertTrue(
            disposition.terminal_result.get("terminal_safe"),
            disposition.terminal_result,
        )
        self.assertIn(instance, self.state._bindings)
        self.assertEqual(self.state._bindings[instance].state, "BOUND")
        blocked, body = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(blocked, 409, body)
        self.assertEqual(body.get("error"), "run_not_owned")
        _status, poll = self.state.record_poll(
            "client",
            instance=instance,
            source_pid=record.pid,
            source_creation_time=record.creation_time_utc,
        )
        self.assertEqual(_status, 200)
        self.assertEqual(poll.get("commands"), [])
        adopted = self.lifecycle.adopt_run(IDENTITY_A, self.token, run_id)
        self.assertEqual(
            adopted.get("ok"),
            True,
            adopted,
        )
        self.assertEqual(adopted.get("run_id"), run_id)
        self.assertEqual(adopted.get("state"), "RUNNING")
        self.assertIs(adopted.get("dispatchable"), True, adopted)
        status, payload = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)

    def test_repair_recovery_fault_retires_bindings(self) -> None:
        run_id, instance, _record = self._start_bound_client()
        run = self._mark_unacknowledged(run_id)
        run_hash = hashlib.sha256(
            json.dumps(
                dataclasses.asdict(run),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        result = self.lifecycle.repair_recovery_fault(
            {
                "scope": "run",
                "run_id": run.run_id,
                "launch_operation_id": run.launch_operation_id,
                "run_record_sha256": run_hash,
            }
        )
        self.assertTrue(result.get("terminal_safe"), result)
        self._assert_binding_retired(instance)

    def test_repair_manifest_recovery_retires_bindings(self) -> None:
        run_id, instance, _record = self._start_bound_client()
        run = self._mark_unacknowledged(run_id)
        raw = (
            json.dumps(
                {"version": 1, "runs": [dataclasses.asdict(run)]},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        result = self.lifecycle.repair_manifest_recovery(raw)
        self.assertTrue(result.get("terminal_safe"), result)
        self._assert_binding_retired(instance)

    def test_admin_reconcile_retires_bindings(self) -> None:
        run_id, instance, record = self._start_bound_client()
        run = self.store.get(run_id)
        self.assertIsNotNone(run)
        assert run is not None
        run.state = "RUNNING_IDLE"
        run.owner_session_id = None
        run.owner_lease_id = None
        self.store.replace(run)
        self.snapshots[record.pid] = {
            "error": "process_not_found",
            "exit_code": 4,
        }
        result = self.lifecycle.admin_reconcile(run_id, record.pid, "incident")
        self.assertEqual(result.get("state"), "EXITED", result)
        self.assertTrue(result.get("reconciled"), result)
        self._assert_binding_retired(instance)


class ExitedBindingInvariantTest(unittest.TestCase):
    """Enumerate EXITED sites and name the runtime order test for each.

    Does not prove that every path retires. Runtime tests named in
    RETIREMENT_TESTED_EXITED_SITES observe retire-before-persist on each
    real EXITED site. A CFG is not attempted.
    """

    RETIREMENT_TESTED_EXITED_SITES = {
        "_reap_run_locked": "test_persist_failure_on_reap_retires_binding_and_rejects_late_result",
        "begin_release_owner.cleanup": "test_persist_failure_on_begin_release_retires_binding_and_rejects_late_result",
        "repair_recovery_fault": "test_persist_failure_on_repair_recovery_retires_binding_and_rejects_late_result",
        "repair_manifest_recovery": "test_persist_failure_on_manifest_recovery_retires_binding_and_rejects_late_result",
        # stop_run is a thin wrapper (#368): the literal EXITED assignment of
        # a stop lives in _stop_run, reached only through stop_run.
        "_stop_run": "test_persist_failure_on_stop_retires_binding_and_rejects_late_result",
        "admin_reconcile": "test_persist_failure_on_admin_reconcile_retires_binding_and_rejects_late_result",
        "_settle_failed_launch": None,
        # A reserved row has no child. Liquidation and restart retirement
        # assign EXITED after _commit_retirement, or on the manifest store
        # before persist. None: no separate persist-failure oracle yet.
        "_liquidate_reserved_locked.body": None,
        "recover_after_restart": None,
    }

    def test_every_literal_exited_site_has_a_runtime_retirement_order_test(self) -> None:
        """Does not prove that every path retires; a CFG is not attempted.

        What this does prove, and only this: every LITERAL EXITED site --
        an assignment ``x.state = "EXITED"`` or ``x.state = ... if ... else
        ...`` whose literal arm is "EXITED" -- is declared in
        RETIREMENT_TESTED_EXITED_SITES, and each non-null value names a
        runtime test that exists in test_process_lifecycle.py. A site written
        through a variable, an annotated or tuple assignment, ``setattr`` or an
        object replacement is NOT detected (Codex, lote I delta 3): this is a
        known-spellings heuristic, not an exhaustive inventory. The exhaustive
        form needs a single terminal-transition operation in the product
        (backlog). The textual order of ``_commit_retirement`` is a heuristic
        too.
        """
        source_path = Path(process_lifecycle_mod.__file__).resolve()
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        sites = _exited_assignment_sites(tree)
        declared = self.RETIREMENT_TESTED_EXITED_SITES
        self.assertEqual(
            sites,
            set(declared),
            f"literal EXITED sites {sorted(sites)} != declared {sorted(declared)}",
        )
        lifecycle_tests = (
            Path(__file__).resolve().parent / "test_process_lifecycle.py"
        ).read_text(encoding="utf-8")
        missing = [
            name
            for name, test_name in declared.items()
            if test_name is not None and f"def {test_name}(" not in lifecycle_tests
        ]
        self.assertEqual(missing, [], f"named runtime tests missing: {missing}")
        order_error = _commit_retirement_order_error(tree)
        self.assertIsNone(order_error, order_error)

    def test_every_exited_path_retires_bindings(self) -> None:
        """Oracle T2b still addresses this unittest id (order heuristic)."""
        self.test_every_literal_exited_site_has_a_runtime_retirement_order_test()


def _exited_assignment_sites(tree: ast.AST) -> set[str]:
    stack: list[str] = []
    sites: set[str] = set()

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Assign(self, node: ast.Assign) -> None:
            # An EXITED site is any `.state = ...` whose value CAN be "EXITED",
            # including a conditional expression: admin_reconcile assigns
            # `"RUNNING_IDLE" if survivors else "EXITED"`. Constant-only
            # enumeration missed that site (orchestrator fix after round 4).
            if stack and any(
                isinstance(target, ast.Attribute) and target.attr == "state"
                for target in node.targets
            ):
                if _value_can_be_exited(node.value):
                    sites.add(".".join(stack))
            self.generic_visit(node)

    Visitor().visit(tree)
    return sites


_RETIRE_DIRECT = "_retire_run_bindings"


def _call_func_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _call_is_manifest_replace(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "replace":
        return False
    value = func.value
    return isinstance(value, ast.Attribute) and value.attr == "manifest"


def _call_first_lines(node: ast.AST, predicate) -> int | None:
    found: int | None = None
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and predicate(child):
            if found is None or child.lineno < found:
                found = child.lineno
    return found


def _commit_retirement_order_error(tree: ast.AST) -> str | None:
    commit: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_commit_retirement":
            commit = node
            break
    if commit is None:
        return "_commit_retirement not found"
    retire_line = _call_first_lines(
        commit, lambda call: _call_func_name(call) == _RETIRE_DIRECT
    )
    replace_line = _call_first_lines(commit, _call_is_manifest_replace)
    if retire_line is None:
        return "_commit_retirement does not call _retire_run_bindings"
    if replace_line is None:
        return "_commit_retirement does not call manifest.replace"
    if retire_line >= replace_line:
        return "_commit_retirement must retire bindings before manifest.replace"
    return None


class _IncrementingLauncher:
    def __init__(self) -> None:
        self.next_pid = 9001
        self.calls: list[tuple[list[str], str, str, int]] = []
        self.config_path: Path | None = None
        self.instance_at_launch: str | None = None

    def __call__(self, argv: list[str], cwd: str, window_style: str):
        if self.config_path is not None and self.config_path.is_file():
            payload = json.loads(self.config_path.read_text(encoding="utf-8"))
            self.instance_at_launch = payload.get("instance")
        pid = self.next_pid
        self.next_pid += 1
        self.calls.append((list(argv), cwd, window_style, pid))
        return type("Launched", (), {"pid": pid})()


class StatusAndVersionFenceTest(unittest.TestCase):
    def test_status_hides_full_instance(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_C1, "client", 2001)
        snapshot = state.status_snapshot()
        token = snapshot["peers"]["client"].get("binding_token")
        self.assertEqual(token, state.bound_instance_token("run-fence", "client"))
        self.assertTrue(str(token).startswith(INST_C1 + "|"))
        redacted = json.loads(json.dumps(snapshot))
        redacted["peers"]["client"]["binding_token"] = None
        redacted["peers"]["server"]["binding_token"] = None
        blob = json.dumps(redacted)
        self.assertNotIn(INST_C1, blob)
        prefix = snapshot["peers"]["client"].get("instance_prefix")
        self.assertEqual(prefix, uuid.UUID(INST_C1).hex[:8])
        self.assertEqual(len(str(prefix)), 8)
        self.assertNotRegex(blob, r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

    def test_ready_uses_bound_last_poll_not_legacy(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        _bind(state, INST_S1, "server", 1001)
        _bind(state, INST_C1, "client", 2001)
        state.record_poll("server", "8~1.29.0", instance=INST_S1, source_pid=1001)
        state.record_poll("client", "8~1.29.0", instance=INST_C1, source_pid=2001)
        clock.advance(20.0)
        state.record_poll("server", "8~1.29.0")
        state.record_poll("client", "8~1.29.0")
        snapshot = state.status_snapshot()
        server_peer = snapshot["peers"]["server"]
        client_peer = snapshot["peers"]["client"]
        self.assertLess(server_peer["last_poll_age_s"], 1.0)
        self.assertGreaterEqual(server_peer["bound_last_poll_age_s"], 19.0)
        ready = server_mod.compute_bridge_ready(
            {
                "server_peer": {**server_peer, "version_state": "ok"},
                "client_peer": {**client_peer, "version_state": "ok"},
            }
        )
        self.assertFalse(ready["ready"])
        self.assertNotEqual(ready["reason"], "ready")

    def test_version_gate_unchanged_for_v10_without_inst(self) -> None:
        current = f"{EXPECTED_BRIDGE_VERSION}~1.29.0"
        state, detail = version_state_for(
            current,
            require_version=False,
            expected_game_version=None,
        )
        self.assertEqual(state, "ok")
        self.assertNotEqual(state, "version_mismatch")
        runtime = loopback.ServerState(
            "k",
            version_validator=lambda version: version_state_for(
                version,
                require_version=False,
                expected_game_version=None,
            )[0],
        )
        runtime.record_poll("server", current)
        status, payload = runtime.enqueue_command("player_teleport", dict(TELEPORT))
        self.assertNotEqual(payload.get("error"), "version_blocked")
        self.assertEqual(status, 409)
        self.assertEqual(payload.get("error"), "legacy_unbound")

    def test_expected_bridge_version_stays_10(self) -> None:
        self.assertEqual(EXPECTED_BRIDGE_VERSION, "13")
        messages = (MOD_SCRIPTS / "MCPMessages.c").read_text(encoding="utf-8")
        self.assertIn('const string MCP_BRIDGE_VERSION = "13";', messages)
        self.assertNotIn('const string MCP_BRIDGE_VERSION = "9";', messages)
        match = re.search(r"class MCPConfig\s*\{([^}]*)\}", messages)
        self.assertIsNotNone(match)
        self.assertIn("string instance;", match.group(1))


class _FakeSock:
    def __init__(self, local: tuple[str, int], peer: tuple[str, int]) -> None:
        self._local = local
        self._peer = peer

    def getsockname(self) -> tuple[str, int]:
        return self._local

    def getpeername(self) -> tuple[str, int]:
        return self._peer


class _FakeConn:
    def __init__(
        self,
        laddr: tuple[str, int],
        raddr: tuple[str, int],
        pid: int,
        status: str,
    ) -> None:
        self.laddr = laddr
        self.raddr = raddr
        self.pid = pid
        self.status = status


def _established_status() -> str:
    try:
        import psutil
    except ImportError:
        return "ESTABLISHED"
    return getattr(psutil, "CONN_ESTABLISHED", "ESTABLISHED")


def _profile_dir(root: Path, name: str) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "dayz_mcp.json").write_text(
        json.dumps(
            {"url": "http://127.0.0.1:8765/", "key": "k", "pollHz": 5},
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return directory


class ProductionAttributionFenceTest(unittest.TestCase):
    """prepare+confirm + resolve_poll_pid path.

    Does not use install_bound_peer or _test_identity_override. The PID comes from
    connections_fn against THIS socket.
    """

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.state = loopback.ServerState("k")
        self.profiles = _profile_dir(self.root, "client_profiles")
        self.daemon_ep = ("127.0.0.1", 8765)
        self.sock_registered = _FakeSock(self.daemon_ep, ("127.0.0.1", 51001))
        self.sock_intruder = _FakeSock(self.daemon_ep, ("127.0.0.1", 51002))
        self.pid_registered = 61001
        self.pid_intruder = 61002
        self.record = _record(self.pid_registered, "client")
        status = _established_status()
        self.table = [
            _FakeConn(
                self.sock_registered.getpeername(),
                self.sock_registered.getsockname(),
                self.pid_registered,
                status,
            ),
            _FakeConn(
                self.sock_intruder.getpeername(),
                self.sock_intruder.getsockname(),
                self.pid_intruder,
                status,
            ),
        ]
        self.state._connections_fn = lambda: list(self.table)
        minted = self.state.prepare("run-attr", "client", str(self.profiles))
        self.instance = minted
        self.state.confirm(minted, self.record)
        _ensure_dispatchable_lifecycle(self.state, "run-attr")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_resolve_poll_pid_does_not_reuse_cached_pid_across_sockets(self) -> None:
        first = self.state.resolve_poll_pid(self.instance, self.sock_registered)
        second = self.state.resolve_poll_pid(self.instance, self.sock_intruder)
        self.assertEqual(first, self.pid_registered)
        self.assertEqual(second, self.pid_intruder)
        self.assertNotEqual(first, second)

    def test_second_socket_same_instance_does_not_receive_mutation(self) -> None:
        status, payload = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)
        registered_pid = self.state.resolve_poll_pid(
            self.instance, self.sock_registered
        )
        _status, first = self.state.record_poll(
            "client",
            instance=self.instance,
            source_pid=registered_pid,
            source_creation_time=self.record.creation_time_utc,
        )
        self.assertEqual(
            [command["id"] for command in first["commands"]], [payload["id"]]
        )

        status, second_cmd = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, second_cmd)
        intruder_pid = self.state.resolve_poll_pid(
            self.instance, self.sock_intruder
        )
        _status, second = self.state.record_poll(
            "client",
            instance=self.instance,
            source_pid=intruder_pid,
            source_creation_time=self.record.creation_time_utc,
        )
        self.assertEqual(intruder_pid, self.pid_intruder)
        self.assertEqual(second["commands"], [])
        self.assertEqual(self.state._bindings[self.instance].state, "AMBIGUOUS")
        blocked, body = self.state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(blocked, 409)
        self.assertEqual(body["error"], "instance_ambiguous")


class Round3FenceRegressionTest(unittest.TestCase):
    def test_creation_time_mismatch_marks_ambiguous(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_C1, "client", 2001)
        status, payload = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)
        _status, poll = state.record_poll(
            "client",
            instance=INST_C1,
            source_pid=2001,
            source_creation_time="1999-01-01T00:00:00.000000Z",
        )
        self.assertEqual(poll["commands"], [])
        self.assertEqual(state._bindings[INST_C1].state, "AMBIGUOUS")

    def test_ready_false_when_binding_retired(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        _bind(state, INST_S1, "server", 1001)
        _bind(state, INST_C1, "client", 2001)
        state.record_poll("server", "8~1.29.0", instance=INST_S1, source_pid=1001)
        state.record_poll("client", "8~1.29.0", instance=INST_C1, source_pid=2001)
        state.retire_run("run-fence", "stopped")
        state.record_poll("server", "8~1.29.0", instance=INST_S1, source_pid=1001)
        state.record_poll("client", "8~1.29.0", instance=INST_C1, source_pid=2001)
        snapshot = state.status_snapshot()
        ready = server_mod.compute_bridge_ready(
            {
                "server_peer": {**snapshot["peers"]["server"], "version_state": "ok"},
                "client_peer": {**snapshot["peers"]["client"], "version_state": "ok"},
            }
        )
        self.assertFalse(ready["ready"])
        self.assertNotEqual(ready["reason"], "ready")
        status, payload = state.enqueue_command("player_teleport", dict(TELEPORT))
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "binding_retired")
        self.assertNotIn("it will target the new instance", payload.get("hint", ""))

    def test_starting_does_not_enqueue_reads(self) -> None:
        state = loopback.ServerState("k")
        with TemporaryDirectory() as raw:
            profiles = _profile_dir(Path(raw), "p")
            minted = state.prepare("run-start", "server", str(profiles))
        self.assertEqual(state._bindings[minted].state, "STARTING")
        status, payload = state.enqueue_command("query_player_state", {})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "binding_not_ready")

    def test_confirm_without_pid_stays_starting(self) -> None:
        state = loopback.ServerState("k")
        with TemporaryDirectory() as raw:
            profiles = _profile_dir(Path(raw), "p")
            minted = state.prepare("run-start", "client", str(profiles))
        state.confirm(minted, object())
        self.assertEqual(state._bindings[minted].state, "STARTING")
        status, payload = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "binding_not_ready")

    def test_two_bound_peers_is_instance_peer_collision(self) -> None:
        state = loopback.ServerState("k")
        _bind(state, INST_C1, "client", 2001, run_id="run-a")
        _bind(state, INST_C2, "client", 2002, run_id="run-b")
        status, payload = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "instance_peer_collision")
        self.assertIn("hint", payload)
        self.assertNotEqual(payload["error"], "legacy_unbound")

    @slow_test
    def test_retire_does_not_accumulate_bindings(self) -> None:
        state = loopback.ServerState("k")
        with TemporaryDirectory() as raw:
            profiles = _profile_dir(Path(raw), "p")
            for index in range(200):
                minted = state.prepare(f"run-{index}", "client", str(profiles))
                state.confirm(minted, _record(7000 + index, "client"))
                state.retire_role(f"run-{index}", "client", "stopped")
        active = [
            binding
            for binding in state._bindings.values()
            if binding.state != "RETIRED"
        ]
        self.assertEqual(active, [])
        self.assertLessEqual(len(state._bindings), 1)
        self.assertLessEqual(len(state._bound_queues), 1)
        limit = getattr(loopback, "RETIRED_INSTANCE_LIMIT", 0)
        self.assertGreater(limit, 0)
        self.assertLess(len(state._retired_instances), 200)
        self.assertLessEqual(len(state._retired_instances), limit)


class Round4FenceRegressionTest(unittest.TestCase):
    """Re-revision holes: supply, ready, retire cap, table cache, counters."""

    def _prepare_confirmed(
        self, pid: int = 77001, role: str = "client"
    ) -> tuple[loopback.ServerState, str, ProcessRecord]:
        state = loopback.ServerState("k")
        with TemporaryDirectory() as raw:
            profiles = _profile_dir(Path(raw), "p")
            minted = state.prepare("run-r4", role, str(profiles))
        record = _record(pid, role)
        state.confirm(minted, record)
        self.assertEqual(state._bindings[minted].state, "BOUND")
        self.assertEqual(state._bindings[minted].creation_time_utc, record.creation_time_utc)
        return state, minted, record

    def _enqueue_client_mutation(self, state: loopback.ServerState) -> dict:
        run_id = next(iter(state._bindings.values())).run_id
        _ensure_dispatchable_lifecycle(state, run_id)
        status, payload = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)
        return payload

    def test_lookup_creation_time_via_lifecycle_like_daemon(self) -> None:
        """(b) Walk state.lifecycle.guard.snapshot as daemon.py:578 wires it."""
        state = loopback.ServerState("k")
        guard = NativeProcessGuard()
        state.lifecycle = SimpleNamespace(
            guard=guard, manifest=loopback._BoundPeerDispatchable("run-r4")
        )
        pid = os.getpid()
        got = state._lookup_creation_time(pid)
        snap = guard.snapshot(pid)
        self.assertIs(snap.get("identity_complete"), True, snap)
        self.assertIsInstance(got, str)
        self.assertTrue(got)
        self.assertEqual(got, snap["creation_time_utc"])
        self.assertRegex(got, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")

    def test_missing_creation_time_without_lifecycle_does_not_deliver(self) -> None:
        state, minted, record = self._prepare_confirmed()
        self.assertIsNone(state.lifecycle)
        self.assertIsNone(state._creation_time_fn)
        payload = self._enqueue_client_mutation(state)
        state.lifecycle = None
        _status, poll = state.record_poll(
            "client", instance=minted, source_pid=record.pid
        )
        self.assertEqual(poll["commands"], [])
        self.assertNotIn(payload["id"], [command.get("id") for command in poll["commands"]])
        self.assertEqual(state._bindings[minted].state, "creation_time_unreadable")

    def test_missing_creation_time_when_reader_raises_does_not_deliver(self) -> None:
        state, minted, record = self._prepare_confirmed()

        def boom(_pid: int) -> str | None:
            raise RuntimeError("creation_time_unavailable")

        state._creation_time_fn = boom
        payload = self._enqueue_client_mutation(state)
        _status, poll = state.record_poll(
            "client", instance=minted, source_pid=record.pid
        )
        self.assertEqual(poll["commands"], [])
        self.assertNotIn(payload["id"], [command.get("id") for command in poll["commands"]])
        self.assertEqual(state._bindings[minted].state, "creation_time_unreadable")

    def test_missing_creation_time_when_reader_returns_none_does_not_deliver(
        self,
    ) -> None:
        state, minted, record = self._prepare_confirmed()
        state._creation_time_fn = lambda _pid: None
        payload = self._enqueue_client_mutation(state)
        _status, poll = state.record_poll(
            "client", instance=minted, source_pid=record.pid
        )
        self.assertEqual(poll["commands"], [])
        self.assertNotIn(payload["id"], [command.get("id") for command in poll["commands"]])
        self.assertEqual(state._bindings[minted].state, "creation_time_unreadable")

    def test_creation_time_format_helper_locks_isoformat_microseconds_z(self) -> None:
        self.assertTrue(hasattr(instance_fence_mod, "format_creation_time_utc"))
        formatted = instance_fence_mod.format_creation_time_utc(1_700_000_000.125)
        self.assertEqual(formatted, "2023-11-14T22:13:20.125000Z")
        self.assertTrue(formatted.endswith("Z"))
        self.assertNotIn("+00:00", formatted)
        self.assertRegex(formatted, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
        snapshot_src = source_of(NativeProcessGuard._snapshot_process)
        self.assertIn('isoformat(timespec="microseconds")', snapshot_src)
        self.assertIn('"+00:00"', snapshot_src)
        self.assertIn('"Z"', snapshot_src)

    def test_confirm_and_lookup_share_creation_time_format(self) -> None:
        state = loopback.ServerState("k")
        guard = NativeProcessGuard()
        state.lifecycle = SimpleNamespace(
            guard=guard, manifest=loopback._BoundPeerDispatchable("run-r4-fmt")
        )
        pid = os.getpid()
        snap = guard.snapshot(pid)
        self.assertIs(snap.get("identity_complete"), True, snap)
        with TemporaryDirectory() as raw:
            minted = state.prepare(
                "run-r4-fmt", "client", str(_profile_dir(Path(raw), "p"))
            )
        state.confirm(
            minted,
            ProcessRecord(
                int(snap["pid"]),
                str(snap["creation_time_utc"]),
                str(snap["executable_sha256"]),
                str(snap["command_line_sha256"]),
                "client",
                identity_scheme=str(snap["identity_scheme"]),
            ),
        )
        stored = state._bindings[minted].creation_time_utc
        looked = state._lookup_creation_time(pid)
        self.assertEqual(stored, looked)
        self.assertEqual(stored, snap["creation_time_utc"])
        self.assertRegex(str(stored), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")

    def test_legacy_unbound_is_not_ready_with_own_reason(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        state.record_poll("server", "8~1.29.0")
        snapshot = state.status_snapshot()
        self.assertEqual(snapshot["peers"]["server"]["binding_state"], "LEGACY_UNBOUND")
        ready = server_mod.compute_bridge_ready(
            {
                "server_peer": {**snapshot["peers"]["server"], "version_state": "ok"},
                "client_peer": {**snapshot["peers"]["client"], "version_state": "ok"},
            }
        )
        self.assertFalse(ready["ready"])
        self.assertEqual(ready["reason"], "legacy_unbound")
        self.assertIn("legacy_unbound", server_mod.READY_REASONS)
        self.assertNotEqual(ready["reason"], "no_run")
        self.assertNotEqual(ready["reason"], "server_poll_stale")
        status, payload = state.enqueue_command("player_teleport", dict(TELEPORT))
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "legacy_unbound")

    def test_never_polled_stays_no_run_not_legacy_unbound(self) -> None:
        state = loopback.ServerState("k")
        snapshot = state.status_snapshot()
        ready = server_mod.compute_bridge_ready(
            {
                "server_peer": {
                    **snapshot["peers"]["server"],
                    "version_state": "legacy",
                },
                "client_peer": {
                    **snapshot["peers"]["client"],
                    "version_state": "legacy",
                },
            }
        )
        self.assertFalse(ready["ready"])
        self.assertEqual(ready["reason"], "no_run")

    def test_tcp_table_snapshot_resolves_two_sockets_to_distinct_pids(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        with TemporaryDirectory() as raw:
            minted = state.prepare(
                "run-r4-tcp", "client", str(_profile_dir(Path(raw), "p"))
            )
        state.confirm(minted, _record(61001, "client"))
        status = _established_status()
        sock_a = _FakeSock(("127.0.0.1", 8765), ("127.0.0.1", 52001))
        sock_b = _FakeSock(("127.0.0.1", 8765), ("127.0.0.1", 52002))
        table = [
            _FakeConn(sock_a.getpeername(), sock_a.getsockname(), 61001, status),
            _FakeConn(sock_b.getpeername(), sock_b.getsockname(), 61002, status),
        ]
        fetches = {"n": 0}

        def connections_fn() -> list:
            fetches["n"] += 1
            return list(table)

        state._connections_fn = connections_fn
        first = state.resolve_poll_pid(minted, sock_a)
        second = state.resolve_poll_pid(minted, sock_b)
        self.assertEqual(first, 61001)
        self.assertEqual(second, 61002)
        self.assertNotEqual(first, second)
        self.assertEqual(fetches["n"], 2)

    def test_stale_tcp_snapshot_missing_socket_is_unattributed(self) -> None:
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        with TemporaryDirectory() as raw:
            minted = state.prepare(
                "run-r4-stale", "client", str(_profile_dir(Path(raw), "p"))
            )
        record = _record(61001, "client")
        state.confirm(minted, record)
        status = _established_status()
        sock_reg = _FakeSock(("127.0.0.1", 8765), ("127.0.0.1", 53001))
        sock_new = _FakeSock(("127.0.0.1", 8765), ("127.0.0.1", 53002))
        live_table = [
            _FakeConn(sock_reg.getpeername(), sock_reg.getsockname(), 61001, status)
        ]

        def connections_fn() -> list:
            return list(live_table)

        state._connections_fn = connections_fn
        self.assertEqual(state.resolve_poll_pid(minted, sock_reg), 61001)
        live_table.append(
            _FakeConn(sock_new.getpeername(), sock_new.getsockname(), 61099, status)
        )
        self.assertEqual(state.resolve_poll_pid(minted, sock_new), 61099)

    def test_handle_poll_does_not_lookup_creation_time(self) -> None:
        source = source_of(loopback.Handler._handle_poll)
        self.assertNotIn("_lookup_creation_time", source)

    def test_record_poll_looks_up_creation_time_once(self) -> None:
        state, minted, record = self._prepare_confirmed()
        calls: list[int] = []

        def reader(pid: int) -> str:
            calls.append(pid)
            return record.creation_time_utc

        state._creation_time_fn = reader
        state.record_poll("client", instance=minted, source_pid=record.pid)
        self.assertEqual(calls, [record.pid])

    def test_status_snapshot_exposes_fence_counters(self) -> None:
        state = loopback.ServerState("k")
        status, payload = state.enqueue_command("player_teleport", dict(TELEPORT))
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "legacy_unbound")
        state.record_poll("server")
        snapshot = state.status_snapshot()
        fence = snapshot["fence"]
        rejects = fence["mutation_rejects_by_code"]
        self.assertEqual(rejects["legacy_unbound"], 1)
        for code in (
            "legacy_unbound",
            "instance_unknown",
            "instance_ambiguous",
            "instance_unattributed",
            "binding_retired",
            "instance_role_mismatch",
            "instance_peer_collision",
            "binding_not_ready",
        ):
            self.assertIn(code, rejects)
            self.assertIsInstance(rejects[code], int)
        self.assertEqual(fence["unaccredited_mutation_enqueues"], 0)
        polls = fence["unaccredited_polls_by_class"]
        self.assertGreaterEqual(polls.get("LEGACY_UNBOUND", 0), 1)
        blob = json.dumps(snapshot)
        self.assertNotRegex(
            blob,
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        )

    def test_accredited_mutation_does_not_increment_unaccredited_delivery(
        self,
    ) -> None:
        state, minted, record = self._prepare_confirmed()
        _ensure_dispatchable_lifecycle(state, "run-r4")
        state._creation_time_fn = lambda _pid: record.creation_time_utc
        status, payload = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, payload)
        snapshot = state.status_snapshot()
        self.assertEqual(snapshot["fence"]["unaccredited_mutation_enqueues"], 0)


class Round5FenceRegressionTest(unittest.TestCase):
    """NUEVO-A/B cache phase bugs, MAYOR-1 residues, shortcut enclosure."""

    def _phased_state(self, role: str = "client"):
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        temporary = TemporaryDirectory()
        root = Path(temporary.name)
        profiles = _profile_dir(root, role)
        minted = state.prepare("run-r5", role, str(profiles))
        record = _record(61001, role)
        state.confirm(minted, record)
        status = _established_status()
        live: list[_FakeConn] = []

        def connections_fn() -> list:
            return list(live)

        state._connections_fn = connections_fn
        return clock, state, minted, record, live, status, temporary

    def _new_sock_conn(
        self,
        live: list[_FakeConn],
        status: str,
        pid: int,
        port: int,
    ) -> tuple[_FakeSock, _FakeConn]:
        sock = _FakeSock(("127.0.0.1", 8765), ("127.0.0.1", port))
        conn = _FakeConn(sock.getpeername(), sock.getsockname(), pid, status)
        live.append(conn)
        return sock, conn

    def test_phased_same_run_client_never_unattributed(self) -> None:
        """(f) server+client, client 20 ms behind, 40 ticks, 0 unattributed."""
        clock = FakeClock()
        state = loopback.ServerState("k", time_fn=clock)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        inst_s = state.prepare("run-r5", "server", str(_profile_dir(root, "s")))
        inst_c = state.prepare("run-r5", "client", str(_profile_dir(root, "c")))
        rec_s = _record(61001, "server")
        rec_c = _record(61002, "client")
        state.confirm(inst_s, rec_s)
        state.confirm(inst_c, rec_c)
        status = _established_status()
        live: list[_FakeConn] = []
        state._connections_fn = lambda: list(live)
        client_binds: list[str] = []
        port = 54000
        for tick in range(40):
            port += 1
            sock_s, conn_s = self._new_sock_conn(live, status, 61001, port)
            pid_s = state.resolve_poll_pid(inst_s, sock_s)
            state.record_poll(
                "server",
                instance=inst_s,
                source_pid=pid_s,
                source_creation_time=rec_s.creation_time_utc,
            )
            live.remove(conn_s)
            clock.advance(0.020)
            port += 1
            sock_c, conn_c = self._new_sock_conn(live, status, 61002, port)
            pid_c = state.resolve_poll_pid(inst_c, sock_c)
            _status, poll = state.record_poll(
                "client",
                instance=inst_c,
                source_pid=pid_c,
                source_creation_time=rec_c.creation_time_utc,
            )
            live.remove(conn_c)
            client_binds.append(str(poll.get("bind")))
            clock.advance(0.180)
        unattributed = sum(1 for label in client_binds if label == "instance_unattributed")
        self.assertEqual(unattributed, 0, client_binds[:8])
        self.assertEqual(state._bindings[inst_c].state, "BOUND")

    def test_phased_intruder_marks_ambiguous(self) -> None:
        """(d) registered + intruder 20 ms behind → AMBIGUOUS."""
        clock, state, minted, record, live, status, temporary = self._phased_state()
        self.addCleanup(temporary.cleanup)
        port = 55000
        for tick in range(40):
            port += 1
            sock_r, conn_r = self._new_sock_conn(live, status, 61001, port)
            pid_r = state.resolve_poll_pid(minted, sock_r)
            state.record_poll(
                "client",
                instance=minted,
                source_pid=pid_r,
                source_creation_time=record.creation_time_utc,
            )
            live.remove(conn_r)
            clock.advance(0.020)
            port += 1
            sock_i, conn_i = self._new_sock_conn(live, status, 61999, port)
            pid_i = state.resolve_poll_pid(minted, sock_i)
            state.record_poll(
                "client",
                instance=minted,
                source_pid=pid_i,
                source_creation_time=record.creation_time_utc,
            )
            live.remove(conn_i)
            clock.advance(0.180)
        self.assertEqual(state._bindings[minted].state, "AMBIGUOUS")

    def test_unread_creation_time_has_own_class_not_ambiguous(self) -> None:
        state = loopback.ServerState("k")
        with TemporaryDirectory() as raw:
            minted = state.prepare(
                "run-r5-unread", "client", str(_profile_dir(Path(raw), "p"))
            )
        record = _record(77001, "client")
        state.confirm(minted, record)
        _ensure_dispatchable_lifecycle(state, "run-r5-unread")
        status, queued = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(status, 200, queued)
        _status, poll = state.record_poll(
            "client", instance=minted, source_pid=record.pid
        )
        self.assertEqual(poll["commands"], [])
        self.assertEqual(poll.get("bind"), "creation_time_unreadable")
        self.assertNotEqual(state._bindings[minted].state, "AMBIGUOUS")
        self.assertEqual(state._bindings[minted].state, "creation_time_unreadable")
        blocked, body = state.enqueue_command(
            "camera_set", {"cam_mode": "orient", "cam_pos": [0, 0, 0], "cam_orientation": [0, 0, 0], "fov": 0, "settle_ticks": 0}, peer="client"
        )
        self.assertEqual(blocked, 409)
        self.assertEqual(body["error"], "creation_time_unreadable")
        hint = str(body.get("hint", ""))
        self.assertIn("creation time", hint.lower())
        self.assertNotIn("Two processes presented the same instance", hint)
        self.assertIn("creation_time_unreadable", server_mod.READY_REASONS)

    def test_normalize_creation_time_utc_rejects_extremes_without_raising(
        self,
    ) -> None:
        extremes = (
            "9999-12-31T23:59:59.999999Z",
            "1601-01-01T00:00:00.000000Z",
        )
        for stamp in extremes:
            with self.subTest(stamp=stamp):
                try:
                    got = instance_fence_mod.normalize_creation_time_utc(stamp)
                except Exception as exc:  # noqa: BLE001 — the bug is the raise
                    self.fail(f"normalize raised {type(exc).__name__}: {exc}")
                self.assertIsNone(got)

    def test_status_snapshot_names_unaccredited_enqueues_not_deliveries(
        self,
    ) -> None:
        state = loopback.ServerState("k")
        snapshot = state.status_snapshot()
        fence = snapshot["fence"]
        self.assertIn("unaccredited_mutation_enqueues", fence)
        self.assertNotIn("unaccredited_mutation_deliveries", fence)
        self.assertEqual(fence["unaccredited_mutation_enqueues"], 0)

    def test_test_identity_override_is_the_only_shortcut(self) -> None:
        state = loopback.ServerState("k")
        self.assertTrue(hasattr(state, "_test_identity_override"))
        self.assertIsNone(state._test_identity_override)
        self.assertFalse(hasattr(state, "_forced_poll_pids"))
        self.assertFalse(hasattr(state, "_forced_creation_times"))
        _bind(state, INST_C1, "client", 2001)
        self.assertIsNotNone(state._test_identity_override)
        self.assertEqual(state.resolve_poll_pid(INST_C1, object()), 2001)
        looked = state._lookup_creation_time(2001)
        self.assertEqual(looked, "2026-08-18T00:00:21.000000Z")


class MissingBridgeConfigRegressionTest(unittest.TestCase):
    """The fence turned `<profiles>\\dayz_mcp.json` into a launch
    precondition that nothing in the deploy path establishes.

    Every other test in this module builds the config through `_profile_dir`, so
    the absent branch shipped unexercised. From 2026-08-19T16:50Z every run of
    two projects died on it: prepare -> instance_config_missing ->
    `_settle_failed_launch` -> the worker's bare `_failed()` -> `worker_failed`.
    """

    def _empty_profiles(self) -> Path:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / "profiles"
        directory.mkdir(parents=True)
        return directory

    def test_absent_config_is_seeded_instead_of_refusing_the_launch(self) -> None:
        profiles = self._empty_profiles()
        state = loopback.ServerState("live-key", config_port=8765)
        minted = state.prepare("run-seed", "server", str(profiles))
        self.assertEqual(uuid.UUID(minted).version, 4)
        written = json.loads(
            (profiles / "dayz_mcp.json").read_text(encoding="utf-8")
        )
        self.assertEqual(written["key"], "live-key")
        self.assertEqual(written["url"], "http://127.0.0.1:8765/")
        self.assertEqual(written["pollHz"], 5)
        self.assertEqual(written["instance"], minted)
        # Exactly the installer's shape plus the mint and the harness profile;
        # the bridge reads no more.
        self.assertEqual(written["profile"], "test")
        self.assertEqual(set(written), {"url", "key", "pollHz", "instance", "profile"})

    def test_seeding_never_creates_the_profiles_directory(self) -> None:
        """A wrong dev_root still fails closed instead of receiving the key."""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        absent = Path(temporary.name) / "not-a-profiles-dir"
        state = loopback.ServerState("live-key", config_port=8765)
        with self.assertRaises(instance_fence_mod.BindingPrepareError) as raised:
            state.prepare("run-seed", "server", str(absent))
        self.assertEqual(raised.exception.code, "instance_config_missing")
        self.assertFalse(absent.exists())

    def test_without_a_known_port_the_daemon_does_not_invent_a_url(self) -> None:
        profiles = self._empty_profiles()
        state = loopback.ServerState("live-key")
        with self.assertRaises(instance_fence_mod.BindingPrepareError) as raised:
            state.prepare("run-seed", "server", str(profiles))
        self.assertEqual(raised.exception.code, "instance_config_missing")
        self.assertFalse((profiles / "dayz_mcp.json").exists())

    def test_a_boolean_is_not_a_port(self) -> None:
        """True passes isinstance(int) and would seed http://127.0.0.1:True/."""
        profiles = self._empty_profiles()
        state = loopback.ServerState("live-key", config_port=True)
        with self.assertRaises(instance_fence_mod.BindingPrepareError) as raised:
            state.prepare("run-seed", "server", str(profiles))
        self.assertEqual(raised.exception.code, "instance_config_missing")
        self.assertFalse((profiles / "dayz_mcp.json").exists())

    def test_a_deployed_config_keeps_its_own_url_and_key(self) -> None:
        """Seeding fills a gap; it never restamps a config the installer wrote."""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        profiles = _profile_dir(Path(temporary.name), "client")
        state = loopback.ServerState("a-different-key", config_port=9999)
        minted = state.prepare("run-keep", "client", str(profiles))
        written = json.loads(
            (profiles / "dayz_mcp.json").read_text(encoding="utf-8")
        )
        self.assertEqual(written["key"], "k")
        self.assertEqual(written["url"], "http://127.0.0.1:8765/")
        self.assertEqual(written["instance"], minted)

    def test_the_launch_path_no_longer_reports_a_prepare_error(self) -> None:
        """`_prepare_instance` is what turns a refusal into a failed launch."""
        profiles = self._empty_profiles()
        state = loopback.ServerState("live-key", config_port=8765)
        minted, error = ProcessLifecycle._prepare_instance(
            SimpleNamespace(bindings=state), "run-x", "server", str(profiles), False
        )
        self.assertIsNone(error)
        self.assertEqual(uuid.UUID(minted).version, 4)

    def test_both_builders_hand_the_port_to_the_state(self) -> None:
        """DZ-R7: prepare() can only seed if its builders pass the port down."""
        from dayz_mcp import daemon as daemon_mod

        server = loopback.LoopbackServer(8899, "live-key")
        self.assertEqual(server.state.config_port, 8899)
        built = daemon_mod.build_server_state(
            SimpleNamespace(), "live-key", port=8899
        )
        self.assertEqual(built.config_port, 8899)
        # The production path passes no port kwarg at all, so the builder
        # must derive it from the config the daemon already binds with.
        derived = daemon_mod.build_server_state(
            SimpleNamespace(port=7777), "live-key"
        )
        self.assertEqual(derived.config_port, 7777)


def _value_can_be_exited(value: ast.AST) -> bool:
    """Literal spellings only: a constant "EXITED" or a conditional expression
    with a literal "EXITED" arm. A value reached through a variable, attribute or
    call is NOT recognised (declared limit of the literal-site detector)."""
    if isinstance(value, ast.Constant):
        return value.value == "EXITED"
    if isinstance(value, ast.IfExp):
        return _value_can_be_exited(value.body) or _value_can_be_exited(value.orelse)
    return False


if __name__ == "__main__":
    unittest.main()
