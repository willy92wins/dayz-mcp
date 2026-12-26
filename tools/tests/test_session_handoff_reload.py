"""Lease handoff carriers and lease recovery across a server reload.

Moved verbatim from test_session_handoff.py, test_reload_lease_recovery.py
(review 2026-09-25, W4d step 3).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import anyio
from mcp.server.stdio import stdio_server

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import (
    control_client,
    dayz_test_tool,
    dual_era,
    mcp_supervisor,
    server,
    session_coordination,
    session_handoff,
    skills_catalog,
)
from dayz_mcp.session_coordination import (
    ClientIdentity,
    SESSION_TTL_S,
    SessionCoordinator,
)
from dayz_mcp.session_handoff import (
    carrier_path,
    clear_handoff,
    consume_handoff,
    HANDOFF_ENV,
    HANDOFF_VERSION,
    MAX_HANDOFF_AGE_S,
    write_handoff,
)
from tests.test_control_client import _clean_session_status, _policy
from tests._tiers import slow_test
from tests.client_helpers import _fixture_client_runtime
from tests.daemon_helpers import _attach_control_transport
from tests.hang_guard_helpers import HANG_GUARD_S
from tests.supervisor_helpers import (
    FakeWorker,
    _HostStream,
    _RefusingThreading,
    _wait_for_the_reload_to_end,
    result_text,
)


# --- helpers from test_session_handoff.py ---
def _identity(pid: int = 1000, session_id: str = "s" * 32) -> ClientIdentity:
    return ClientIdentity(
        platform="claude",
        pid=pid,
        ppid=pid - 100,
        started_at_utc="2026-09-10T12:00:00Z",
        session_id=session_id,
        task_label="handoff test",
    )


# --- from test_session_handoff.py ---


class HandoffRoundTripTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="handoff-test-"))
        self.path = self.dir / "session-handoff.json"
        self.identity = _identity()

    def _write(self, **overrides: object) -> None:
        payload: dict[str, object] = {
            "identity": self.identity,
            "lease_token": "token-abc",
            "lease_id": "lease-1",
            "generation": 3,
        }
        payload.update(overrides)
        write_handoff(self.path, now=lambda: 1000.0, **payload)  # type: ignore[arg-type]

    def test_round_trip_carries_both_secrets_and_the_whole_identity(self) -> None:
        self._write()
        carried = consume_handoff(self.path, now=lambda: 1000.0)
        assert carried is not None
        self.assertEqual(carried.identity, self.identity)
        self.assertEqual(carried.lease_token, "token-abc")
        self.assertEqual(carried.lease_id, "lease-1")
        self.assertEqual(carried.generation, 3)

    def test_the_identity_that_comes_back_is_not_the_object_that_went_in(self) -> None:
        # Guards the tautology the rehearsal caught: equality has to survive the
        # serialisation, not just hold because it is the same Python object.
        self._write()
        carried = consume_handoff(self.path, now=lambda: 1000.0)
        assert carried is not None
        self.assertIsNot(carried.identity, self.identity)
        self.assertEqual(carried.identity, self.identity)

    def test_consuming_removes_the_carrier_so_it_cannot_be_replayed(self) -> None:
        self._write()
        self.assertTrue(self.path.exists())
        self.assertIsNotNone(consume_handoff(self.path, now=lambda: 1000.0))
        self.assertFalse(self.path.exists())
        self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))

    def test_a_malformed_carrier_is_removed_too_not_retried_forever(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(consume_handoff(self.path))
        self.assertFalse(self.path.exists())

    def test_missing_carrier_is_not_an_error(self) -> None:
        self.assertIsNone(consume_handoff(self.dir / "absent.json"))

    def test_clear_removes_it_and_tolerates_absence(self) -> None:
        self._write()
        clear_handoff(self.path)
        self.assertFalse(self.path.exists())
        clear_handoff(self.path)

    def test_supervisor_identity_survives_clearing_the_carrier(self) -> None:
        identity_path = session_handoff.supervisor_identity_path(self.path)
        self.assertTrue(
            session_handoff.store_supervisor_identity_if_absent(
                identity_path, self.identity
            )
        )
        self.assertFalse(
            session_handoff.store_supervisor_identity_if_absent(
                identity_path, self.identity
            )
        )
        loaded = session_handoff.load_supervisor_identity(identity_path)
        self.assertIsNotNone(loaded)
        self.assertIsNot(loaded, self.identity)
        self.assertEqual(loaded, self.identity)
        self._write()
        clear_handoff(self.path)
        self.assertFalse(self.path.exists())
        self.assertEqual(
            session_handoff.load_supervisor_identity(identity_path), self.identity
        )
        session_handoff.clear_supervisor_identity(identity_path)
        self.assertIsNone(session_handoff.load_supervisor_identity(identity_path))
        session_handoff.clear_supervisor_identity(identity_path)

    def test_supervisor_identity_refuses_a_carrier_document(self) -> None:
        identity_path = session_handoff.supervisor_identity_path(self.path)
        self._write()
        identity_path.write_bytes(self.path.read_bytes())
        self.assertIsNone(session_handoff.load_supervisor_identity(identity_path))
        self.assertTrue(identity_path.is_file())

    def test_supervisor_identity_refuses_a_reused_pid(self) -> None:
        identity_path = session_handoff.supervisor_identity_path(self.path)
        self.assertTrue(
            session_handoff.store_supervisor_identity_if_absent(
                identity_path, self.identity
            )
        )
        stamp = session_handoff.supervisor_process_stamp()
        self.assertIsNotNone(stamp)
        document = json.loads(identity_path.read_text(encoding="utf-8"))
        assert stamp is not None
        self.assertEqual(document["supervisor_pid"], stamp[0])
        self.assertEqual(document["supervisor_creation_time_utc"], stamp[1])
        document["supervisor_creation_time_utc"] = "2000-01-01T00:00:00.000000Z"
        identity_path.write_text(json.dumps(document), encoding="utf-8")
        self.assertIsNone(session_handoff.load_supervisor_identity(identity_path))
        self.assertTrue(identity_path.is_file())
        self.assertEqual(
            json.loads(identity_path.read_text(encoding="utf-8"))["supervisor_pid"],
            stamp[0],
        )

    def test_supervisor_identity_refuses_a_copy_into_another_directory(self) -> None:
        identity_path = session_handoff.supervisor_identity_path(self.path)
        self.assertTrue(
            session_handoff.store_supervisor_identity_if_absent(
                identity_path, self.identity
            )
        )
        other = self.dir / "other-supervisor" / "supervisor-identity.json"
        other.parent.mkdir()
        other.write_bytes(identity_path.read_bytes())
        self.assertIsNone(session_handoff.load_supervisor_identity(other))
        self.assertEqual(other.read_bytes(), identity_path.read_bytes())
    def test_a_failed_unlink_is_retried_and_then_the_file_is_gone(self) -> None:
        self._write()
        real_unlink = os.unlink
        calls = {"n": 0}

        def flaky(path: object) -> None:
            if Path(path) == self.path and calls["n"] == 0:
                calls["n"] += 1
                raise PermissionError("busy")
            real_unlink(path)

        with patch.object(session_handoff.os, "unlink", side_effect=flaky):
            with self.assertLogs("dayz_mcp.session_handoff", level="WARNING") as logs:
                clear_handoff(self.path)
        self.assertFalse(self.path.exists())
        self.assertEqual(calls["n"], 1)
        self.assertIn("retrying", logs.output[0])

    def test_a_stuck_unlink_is_replaced_with_a_document_the_reader_rejects(self) -> None:
        self._write()
        real_unlink = os.unlink

        def stuck(path: object) -> None:
            if Path(path) == self.path:
                raise PermissionError("busy")
            real_unlink(path)

        with patch.object(session_handoff.os, "unlink", side_effect=stuck):
            with self.assertLogs("dayz_mcp.session_handoff", level="WARNING") as logs:
                clear_handoff(self.path)
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.assertTrue(any("rejected" in line for line in logs.output))
        self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))

    def test_unlink_and_replace_both_failing_seals_a_tombstone(self) -> None:
        self._write()
        real_unlink, real_replace = os.unlink, os.replace

        def stuck(path: object) -> None:
            if Path(path) == self.path:
                raise PermissionError("busy")
            real_unlink(path)

        def stuck_replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
            if Path(dst) == self.path:
                raise PermissionError("busy")
            real_replace(src, dst, *args, **kwargs)

        with (
            patch.object(session_handoff.os, "unlink", side_effect=stuck),
            patch.object(session_handoff.os, "replace", side_effect=stuck_replace),
        ):
            clear_handoff(self.path)
        self.assertTrue(self.path.exists())
        self.assertIn(b"token-abc", self.path.read_bytes())
        self.assertTrue(session_handoff._tombstone_path(self.path).exists())
        self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))

    def test_a_later_lease_survives_an_undeletable_tombstone_of_the_revoked_token(self) -> None:
        # Review R2-1: the marker names the revoked token only. A new lease is
        # inherited even when `.invalid` cannot be deleted. That same marker
        # still refuses the revoked token, and rewriting it is not success.
        self._write(lease_token="revoked-token", lease_id="lease-old")
        real_unlink, real_replace = os.unlink, os.replace

        def stuck(path: object) -> None:
            if Path(path) == self.path:
                raise PermissionError("busy")
            real_unlink(path)

        def stuck_replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
            if Path(dst) == self.path:
                raise PermissionError("busy")
            real_replace(src, dst, *args, **kwargs)

        with (
            patch.object(session_handoff.os, "unlink", side_effect=stuck),
            patch.object(session_handoff.os, "replace", side_effect=stuck_replace),
        ):
            clear_handoff(self.path)
        marker = session_handoff._tombstone_path(self.path)
        self.assertTrue(marker.exists())
        sealed = marker.read_bytes()
        self.assertNotIn(b"revoked-token", sealed)
        self.assertIn(hashlib.sha256(b"revoked-token").hexdigest().encode("ascii"), sealed)
        revoked = self.path.read_bytes()

        def block_marker(path: object) -> None:
            if Path(path) == marker:
                raise PermissionError("marker locked")
            real_unlink(path)

        with patch.object(session_handoff.os, "unlink", side_effect=block_marker):
            write_handoff(
                self.path,
                identity=self.identity,
                lease_token="new-token",
                lease_id="lease-new",
                generation=4,
                now=lambda: 1000.0,
            )
            self.assertIn(b"new-token", self.path.read_bytes())
            self.assertTrue(marker.exists())
            inherited = consume_handoff(self.path, now=lambda: 1000.0)
            self.assertIsNotNone(inherited)
            assert inherited is not None
            self.assertEqual(inherited.lease_token, "new-token")
            self.assertFalse(self.path.exists())
            self.assertTrue(marker.exists())
            self.path.write_bytes(revoked)
            self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))
            with self.assertRaises(session_handoff.TombstoneStillRejects):
                write_handoff(
                    self.path,
                    identity=self.identity,
                    lease_token="revoked-token",
                    lease_id="lease-old",
                    generation=5,
                    now=lambda: 1000.0,
                )
            self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))

    def test_an_unclassified_tombstone_still_rejects_the_carrier_beside_it(self) -> None:
        # No digest: the marker cannot be told apart from a later lease, so
        # the neighbour stays refused and a rewrite that cannot delete it raises.
        self._write(lease_token="live-token", lease_id="lease-live")
        marker = session_handoff._tombstone_path(self.path)
        marker.write_bytes(b"invalid")
        real_unlink = os.unlink

        def block_marker(path: object) -> None:
            if Path(path) == marker:
                raise PermissionError("marker locked")
            real_unlink(path)

        with patch.object(session_handoff.os, "unlink", side_effect=block_marker):
            with self.assertRaises(session_handoff.TombstoneStillRejects):
                self._write(lease_token="other-token", lease_id="lease-other")
            self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))


class HandoffRefusalTest(unittest.TestCase):
    """Every refusal returns None -- start leaseless -- and never raises."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="handoff-refuse-"))
        self.path = self.dir / "session-handoff.json"
        self.good = {
            "version": HANDOFF_VERSION,
            "identity": _identity().to_payload(),
            "lease_token": "token-abc",
            "lease_id": "lease-1",
            "generation": 3,
            "written_at": 1000.0,
        }

    def _put(self, document: object) -> None:
        self.path.write_text(json.dumps(document), encoding="utf-8")

    def _refused(self, **overrides: object) -> None:
        document = dict(self.good)
        document.update(overrides)
        self._put(document)
        self.assertIsNone(consume_handoff(self.path, now=lambda: 1000.0))

    def test_a_good_document_is_the_control_and_is_accepted(self) -> None:
        self._put(self.good)
        self.assertIsNotNone(consume_handoff(self.path, now=lambda: 1000.0))

    def test_wrong_version(self) -> None:
        self._refused(version=HANDOFF_VERSION + 1)

    def test_pid_that_arrived_as_text(self) -> None:
        # What an env var would hand over. from_payload rejects it; so do we.
        identity = _identity().to_payload()
        identity["pid"] = str(identity["pid"])
        self._refused(identity=identity)

    def test_identity_missing_a_field(self) -> None:
        identity = _identity().to_payload()
        del identity["ppid"]
        self._refused(identity=identity)

    def test_empty_or_absurd_secrets(self) -> None:
        self._refused(lease_token="")
        self._refused(lease_id="")
        self._refused(lease_token="x" * 5000)

    def test_generation_that_is_a_bool_or_negative(self) -> None:
        self._refused(generation=True)
        self._refused(generation=-1)

    def test_a_carrier_older_than_the_lease_it_names(self) -> None:
        self._put(self.good)
        stale = 1000.0 + MAX_HANDOFF_AGE_S + 1.0
        self.assertIsNone(consume_handoff(self.path, now=lambda: stale))

    def test_a_carrier_from_the_future_beyond_skew(self) -> None:
        self._put(self.good)
        self.assertIsNone(consume_handoff(self.path, now=lambda: 900.0))

    def test_a_carrier_right_at_the_edge_still_works(self) -> None:
        # The symmetric check: narrowing the window must not refuse a legitimate one.
        self._put(self.good)
        edge = 1000.0 + MAX_HANDOFF_AGE_S - 0.001
        self.assertIsNotNone(consume_handoff(self.path, now=lambda: edge))

    def test_a_document_that_is_not_an_object(self) -> None:
        self._put(["not", "a", "mapping"])
        self.assertIsNone(consume_handoff(self.path))


class HandoffWriterContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="handoff-write-"))
        self.path = self.dir / "session-handoff.json"

    def test_writer_refuses_a_caller_mistake_instead_of_persisting_it(self) -> None:
        with self.assertRaises(TypeError):
            write_handoff(
                self.path, identity="not-an-identity", lease_token="t",  # type: ignore[arg-type]
                lease_id="l", generation=0,
            )
        with self.assertRaises(ValueError):
            write_handoff(
                self.path, identity=_identity(), lease_token="", lease_id="l", generation=0
            )
        with self.assertRaises(ValueError):
            write_handoff(
                self.path, identity=_identity(), lease_token="t", lease_id="l",
                generation=True,  # type: ignore[arg-type]
            )
        self.assertFalse(self.path.exists())
        self.assertFalse((self.dir / "session-handoff.json.tmp").exists())

    def test_rewriting_replaces_rather_than_appends(self) -> None:
        write_handoff(
            self.path, identity=_identity(), lease_token="first", lease_id="l1", generation=1
        )
        write_handoff(
            self.path, identity=_identity(), lease_token="second", lease_id="l2", generation=2
        )
        carried = consume_handoff(self.path)
        assert carried is not None
        self.assertEqual(carried.lease_token, "second")
        self.assertFalse((self.dir / "session-handoff.json.tmp").exists())

    def test_the_token_is_not_in_the_env_var_name_or_the_path(self) -> None:
        # The rehearsal's rule: only the PATH travels. This box's process list is shared.
        path = carrier_path(self.dir)
        write_handoff(
            path, identity=_identity(), lease_token="s3cret-token", lease_id="l", generation=0
        )
        self.assertNotIn("s3cret-token", str(path))
        self.assertNotIn("s3cret-token", HANDOFF_ENV)

    def test_carrier_path_defaults_to_a_private_directory(self) -> None:
        path = carrier_path()
        self.assertTrue(path.parent.is_dir())
        self.assertEqual(path.name, "session-handoff.json")


class HandoffAgainstTheRealCoordinatorTest(unittest.TestCase):
    """The carrier is only worth anything if the coordinator accepts what comes out.

    This is the rehearsal's group C and F, now against the shipped carrier instead of a
    hand-built dict: acquire as one worker, hand over, and mutate as the next one.
    """

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="handoff-coord-"))
        self.path = self.dir / "session-handoff.json"
        self.clock = 0.0
        self.coordinator = SessionCoordinator(
            time_fn=lambda: self.clock,
            token_fn=lambda: "token-1",
            id_fn=lambda: "lease-1",
            audit=lambda _event: None,
            cleanup=lambda *_args: {},
        )

    def test_the_next_worker_keeps_the_lease_and_the_lease_id(self) -> None:
        old = _identity(pid=1000)
        status, active = self.coordinator.acquire(old, "before recycle")
        self.assertEqual(status, 200)
        self.assertTrue(self.coordinator.authorize(old, active["lease_token"], "world_spawn").allowed)

        write_handoff(
            self.path,
            identity=old,
            lease_token=active["lease_token"],
            lease_id=active["lease_id"],
            generation=1,
            now=lambda: 1000.0,
        )
        # The recycle itself: measured at 2.24 s by the spike, against a 120 s TTL.
        self.clock += 2.24
        carried = consume_handoff(self.path, now=lambda: 1002.24)
        assert carried is not None

        decision = self.coordinator.authorize(
            carried.identity, carried.lease_token, "world_spawn"
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.lease_id, active["lease_id"])
        self.assertEqual(self.coordinator.release(carried.identity, carried.lease_token)[0], 200)

    def test_a_worker_that_starts_without_the_carrier_cannot_touch_the_lease(self) -> None:
        old = _identity(pid=1000)
        _, active = self.coordinator.acquire(old, "before recycle")
        fresh = _identity(pid=2000, session_id="d" * 32)
        decision = self.coordinator.authorize(fresh, active["lease_token"], "world_spawn")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.error, "lease_invalid")

    def test_an_overrun_recycle_does_not_get_the_box_back(self) -> None:
        # The rehearsal's E4, now end to end through the carrier: past the TTL the lease
        # is gone, and the carried token must not smuggle it back.
        old = _identity(pid=1000)
        _, active = self.coordinator.acquire(old, "before recycle")
        write_handoff(
            self.path, identity=old, lease_token=active["lease_token"],
            lease_id=active["lease_id"], generation=1, now=lambda: 1000.0,
        )
        self.clock += SESSION_TTL_S + 1.0
        carried = consume_handoff(self.path, now=lambda: 1000.5)
        assert carried is not None
        self.assertFalse(
            self.coordinator.authorize(carried.identity, carried.lease_token, "world_spawn").allowed
        )


# --- from test_reload_lease_recovery.py ---


class ReloadLeaseRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_text("test-key\n", encoding="utf-8")
        self.carrier = self.root / "handoff.json"
        self.identity = ClientIdentity(
            platform="codex", pid=123, ppid=45,
            started_at_utc="2026-09-25T00:00:00Z",
            session_id="12345678-1234-4234-8234-1234567890ab", task_label="reload",
        )
        self.coordinator = SessionCoordinator(
            audit=lambda _: None, cleanup=lambda *_: {}, daemon_generation="test-generation",
        )
        code, self.lease = self.coordinator.acquire(self.identity, "before reload")
        self.assertEqual(code, 200)

    async def replacement(self):
        session_handoff.write_handoff(
            self.carrier, identity=self.identity, lease_token=self.lease["lease_token"],
            lease_id=self.lease["lease_id"], generation=1,
        )
        policy = _policy(self.keyfile)
        provenance = SimpleNamespace(
            port=policy.port, argv=policy.argv, keyfile=policy.keyfile,
            cwd=policy.cwd, native_executable=policy.native_executable,
            launch_executable=policy.native_executable, auto_spawn_daemon=False,
        )
        with (
            patch.dict(os.environ, {session_handoff.HANDOFF_ENV: str(self.carrier)}),
            patch.object(server, "load_normal_daemon_policy", return_value=policy),
            patch.object(server.host_config, "resolve_daemon_provenance", return_value=provenance),
            patch.object(server.host_config, "_local_launch_executable", return_value=policy.native_executable),
            patch.object(server.host_config, "_local_native_executable", return_value=policy.native_executable),
        ):
            runtime = server.ClientRuntime(server.ServerConfig(
                mode="client", port=policy.port, keyfile=str(self.keyfile),
                auto_spawn_daemon=False, log_sink=lambda _: None,
            ))
        self.assertEqual(runtime.identity, self.identity)
        self.assertEqual(runtime.active_lease_token, self.lease["lease_token"])
        self.assertIsNone(runtime.active_operation_id)
        # A heartbeat may re-mirror the carried token before reconciliation.
        runtime._control._announce_lease()
        await runtime._finish_carrier_io()
        self.assertTrue(self.carrier.exists())
        return runtime

    async def remote(self, path, payload=None, **kwargs):
        payload = payload or {}
        if path == "/session/status":
            return {
                **self.coordinator.status(self.identity), "pending_commands": 0,
                "daemon_generation": "test-generation",
            }
        if path == "/session/acquire":
            code, result = self.coordinator.acquire(self.identity, **payload)
        elif path == "/session/enqueue":
            code, result = self.coordinator.enqueue(self.identity, **payload)
        elif path == "/session/wait":
            code, result = self.coordinator.wait(self.identity, payload["ticket"], payload["timeout_s"])
        else:
            self.fail(f"unexpected mutation during recovery: {path}")
        self.assertEqual(code, 202 if path == "/session/enqueue" else 200, result)
        return result

    def release_old(self):
        code, _ = self.coordinator.release(self.identity, self.lease["lease_token"])
        self.assertEqual(code, 200)

    async def test_replacement_reaches_run_launcher_gate_then_acquires_without_reconnect(self):
        runtime = await self.replacement()
        self.release_old()
        class ReachedLauncher(Exception):
            pass
        remote = AsyncMock(side_effect=self.remote)
        with (
            patch.object(runtime._control, "_session_call", remote),
            patch.object(dayz_test_tool, "open_approved_launcher", side_effect=ReachedLauncher) as launcher,
        ):
            with self.assertRaises(ReachedLauncher):
                await dayz_test_tool.execute_dayz_test_run(runtime, project="Example", mode="all", preflight=False)
            launcher.assert_called_once_with("dayz-test-v1")
            self.assertEqual(runtime._control.state, "CLOSED")
            self.assertIsNone(runtime._control.active_lease_id)
            self.assertFalse(self.carrier.exists())
            self.assertEqual([call.args[0] for call in remote.await_args_list], ["/session/status"] * 2)
            acquired = await runtime.session_acquire_wait("after reload", max_wait_s=1)
        self.assertEqual(acquired["status"], "active")
        self.assertTrue(self.coordinator.authorize(self.identity, acquired["lease_token"], "world_spawn").allowed)
        self.assertNotEqual(acquired["lease_token"], self.lease["lease_token"])
        self.assertTrue(self.carrier.exists())

    async def test_direct_acquire_recovers_both_new_and_active_local_state(self):
        self.release_old()
        for state in ("NEW", "ACTIVE"):
            with self.subTest(state=state):
                runtime = await self.replacement()
                runtime._control.state = state
                with patch.object(runtime._control, "_session_call", side_effect=self.remote):
                    acquired = await runtime.session_acquire("after reload")
                self.assertEqual(acquired["status"], "active")
                self.coordinator.release(self.identity, acquired["lease_token"])

    async def test_live_inherited_lease_is_preserved_and_still_authorized(self):
        runtime = await self.replacement()
        with patch.object(runtime._control, "_session_call", side_effect=self.remote):
            with self.assertRaises(server.ToolError):
                await runtime.reconcile_idle_session()
        self.assertEqual(runtime.active_lease_token, self.lease["lease_token"])
        self.assertTrue(self.carrier.exists())
        self.assertTrue(self.coordinator.authorize(self.identity, runtime.active_lease_token, "world_spawn").allowed)

    async def test_foreign_owner_is_not_released_while_local_ghost_is_cleared(self):
        runtime = await self.replacement()
        self.release_old()
        foreign = ClientIdentity(
            platform="codex", pid=124, ppid=45,
            started_at_utc="2026-09-25T00:00:00Z",
            session_id="22345678-1234-4234-8234-1234567890ab", task_label="other",
        )
        code, lease = self.coordinator.acquire(foreign, "other owner")
        self.assertEqual(code, 200)
        with patch.object(runtime._control, "_session_call", side_effect=self.remote):
            self.assertEqual(await runtime.reconcile_idle_session(), {"reconciled": True})
        self.assertFalse(self.carrier.exists())
        self.assertTrue(self.coordinator.authorize(foreign, lease["lease_token"], "world_spawn").allowed)

    @slow_test
    async def test_unprovable_idle_never_clears_inherited_state_or_carrier(self):
        clean = _clean_session_status()
        bad = [
            {}, {**clean, "self": {"state": "active"}},
            {**clean, "self": {"state": "queued", "ticket": "t"}},
            {**clean, "pending_commands": 1}, {**clean, "pending_commands": False},
            {**clean, "audit_fault": {"fault_id": "x"}},
            {**clean, "lifecycle_recovery_fault": {"fault_id": "x"}},
            {**clean, "cleanup_degraded": ["release_failed"]},
            {**clean, "daemon_generation": ""},
            {**clean, "self": {"state": "none", "lease_id": "old"}},
        ]
        for key in ("audit_fault", "lifecycle_recovery_fault", "cleanup_degraded", "pending_commands"):
            incomplete = copy.deepcopy(clean)
            del incomplete[key]
            bad.append(incomplete)
        for status in bad:
            for final in (False, True):
                with self.subTest(status=status, final=final):
                    runtime = await self.replacement()
                    replies = [clean, status] if final else [status]
                    call = AsyncMock(side_effect=replies)
                    with patch.object(runtime._control, "_session_call", call):
                        with self.assertRaises(control_client.ControlClientError):
                            await runtime._control.reconcile_idle_session()
                    self.assertEqual(runtime.active_lease_token, self.lease["lease_token"])
                    self.assertTrue(self.carrier.exists())
                    self.assertTrue(all(c.args[0] == "/session/status" for c in call.await_args_list))

    async def test_transport_failure_and_concurrent_state_change_preserve_local_authority(self):
        for kind in ("transport", "lease_id", "operation"):
            with self.subTest(kind=kind):
                runtime = await self.replacement()
                listener = Mock()
                runtime._control.on_lease_change = listener
                calls = 0
                async def status(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        if kind == "transport":
                            raise control_client.ControlClientError(
                                "daemon_unavailable", request_stage="pre_request", http_bytes_sent=0,
                            )
                        if kind == "lease_id":
                            runtime._control.active_lease_id = "changed"
                        else:
                            runtime._control.active_operation_id = "changed"
                    return _clean_session_status()
                with patch.object(runtime._control, "_session_call", side_effect=status):
                    with self.assertRaises(control_client.ControlClientError):
                        await runtime._control.reconcile_idle_session()
                self.assertEqual(runtime.active_lease_token, self.lease["lease_token"])
                listener.assert_not_called()


# --- the carrier follows a renewal the daemon names (1e06, 3272) ---


_SPAWN = {"type": "X", "pos": [1, 2, 3], "flags": 0, "rotation": 0}


class CarrierFollowsLeaseRenewalTests(unittest.IsolatedAsyncioTestCase):
    """A renewal the daemon names refreshes the carrier. Anything else does not.

    The carrier used to be written only when the lease changed, so a recycle more
    than MAX_HANDOFF_AGE_S after the acquire lost a lease the session had kept
    alive: 236 s after the acquire on 2026-09-27. A heartbeat is proof because
    the daemon accepted this token. A command is proof only when its response
    names the lease this client holds right now (fb-20260928-021456-3272). One
    clock drives the coordinator and the worker, and another stamps and reads
    the carrier.
    """

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_text("test-key\n", encoding="utf-8")
        self.carrier = self.root / "handoff.json"
        self.identity = ClientIdentity(
            platform="codex", pid=123, ppid=45,
            started_at_utc="2026-09-25T00:00:00Z",
            session_id="12345678-1234-4234-8234-1234567890ab", task_label="renewal",
        )
        self.clock = 0.0
        self.wall = 1000.0
        self.coordinator = SessionCoordinator(
            time_fn=lambda: self.clock,
            audit=lambda _: None, cleanup=lambda *_: {}, daemon_generation="test-generation",
        )
        code, self.lease = self.coordinator.acquire(self.identity, "before renewal")
        self.assertEqual(code, 200)
        self.token = self.lease["lease_token"]
        self.writes = 0
        real_write, real_consume = write_handoff, consume_handoff

        def stamped_write(*args, **kwargs):
            self.writes += 1
            return real_write(*args, **{**kwargs, "now": lambda: self.wall})

        def stamped_consume(path, **kwargs):
            return real_consume(path, **{**kwargs, "now": lambda: self.wall})

        for name, fake in (("write_handoff", stamped_write), ("consume_handoff", stamped_consume)):
            patcher = patch.object(session_handoff, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def worker(self):
        """A worker that inherited the lease through a carrier, as after a recycle."""
        session_handoff.write_handoff(
            self.carrier, identity=self.identity, lease_token=self.token,
            lease_id=self.lease["lease_id"], generation=1,
        )
        policy = _policy(self.keyfile)
        provenance = SimpleNamespace(
            port=policy.port, argv=policy.argv, keyfile=policy.keyfile,
            cwd=policy.cwd, native_executable=policy.native_executable,
            launch_executable=policy.native_executable, auto_spawn_daemon=False,
        )
        with (
            patch.dict(os.environ, {session_handoff.HANDOFF_ENV: str(self.carrier)}),
            patch.object(server, "load_normal_daemon_policy", return_value=policy),
            patch.object(server.host_config, "resolve_daemon_provenance", return_value=provenance),
            patch.object(server.host_config, "_local_launch_executable", return_value=policy.native_executable),
            patch.object(server.host_config, "_local_native_executable", return_value=policy.native_executable),
        ):
            runtime = server.ClientRuntime(
                server.ServerConfig(
                    mode="client", port=policy.port, keyfile=str(self.keyfile),
                    auto_spawn_daemon=False, log_sink=lambda _: None,
                ),
                time_fn=lambda: self.clock,
            )
        self.assertEqual(runtime.active_lease_token, self.token)
        runtime._control._announce_lease()
        await runtime._finish_carrier_io()
        self.assertTrue(self.carrier.exists())
        return runtime

    def written_at(self) -> float:
        return json.loads(self.carrier.read_text(encoding="utf-8"))["written_at"]

    def advance(self, seconds: float) -> None:
        self.clock += seconds
        self.wall += seconds

    async def daemon(self, path, payload=None, **_kwargs):
        payload = payload or {}
        if path == "/session/heartbeat":
            code, result = self.coordinator.heartbeat(self.identity, payload["lease_token"])
        elif path == "/session/release":
            code, result = self.coordinator.release(self.identity, payload["lease_token"])
        else:
            self.fail(f"unexpected control call: {path}")
        if code != 200:
            raise control_client.ControlClientError(
                str(result.get("error")), request_stage="post_request", http_bytes_sent=1,
            )
        return result

    def enqueue_through_the_coordinator(self, method, path, payload, *_args):
        self.assertEqual((method, path), ("POST", "/enqueue"))
        decision = self.coordinator.authorize(
            self.identity, payload.get("lease_token"), payload["cmd"]
        )
        if not decision.allowed:
            return decision.http_status, {"error": decision.error}
        body = {"id": 7}
        if isinstance(decision.lease_id, str) and decision.lease_id:
            body["lease_id"] = decision.lease_id
        return 200, body

    async def send(self, runtime, command, args, peer, caller=None):
        runtime._call = caller or self.enqueue_through_the_coordinator
        with (
            patch.object(runtime, "_await_result", AsyncMock(return_value={"ok": 1})),
            patch.object(runtime, "bridge_status_payload", AsyncMock(side_effect=RuntimeError("no bridge"))),
            patch.object(server, "_with_bridge_success_hints", side_effect=lambda _r, _c, result: result),
        ):
            return await runtime.call_bridge(command, args, peer, 2.0)

    def recycle_keeps_the_lease(self) -> bool:
        carried = session_handoff.consume_handoff(self.carrier)
        if carried is None:
            return False
        return self.coordinator.authorize(
            carried.identity, carried.lease_token, "world_spawn"
        ).allowed

    async def test_a_heartbeat_carries_the_lease_past_the_acquire_ttl(self):
        runtime = await self.worker()
        self.advance(100.0)
        with patch.object(runtime._control, "_session_call", side_effect=self.daemon):
            await runtime.session_heartbeat(self.token)
        self.assertEqual(self.written_at(), 1100.0)
        # 130 s after the acquire, 30 s after the heartbeat: the lease is alive, and
        # the replacement must get it.
        self.advance(30.0)
        self.assertTrue(self.recycle_keeps_the_lease())

    async def test_a_lease_the_daemon_will_not_extend_is_still_handed_on(self):
        runtime = await self.worker()
        self.advance(60.0)
        # As in a worker that inherited the lease: the carrier it came in is gone.
        self.assertIsNotNone(session_handoff.consume_handoff(self.carrier))
        self.coordinator._idle_hold_probe = lambda *_: True
        with (
            patch.object(session_coordination, "LEASE_WORK_IDLE_S", 50.0),
            patch.object(runtime._control, "_session_call", side_effect=self.daemon),
        ):
            outcome = await runtime.renew_held_lease()
        self.assertEqual(outcome, {"renewal": "not_renewed", "reason": "work_idle"})
        self.assertTrue(self.recycle_keeps_the_lease())

    async def test_renewing_the_held_lease_starts_no_daemon(self):
        runtime = await self.worker()
        runtime._auto_spawn_daemon = True
        runtime._spawn_fn = Mock()
        down = control_client.ControlClientError(
            "daemon_unavailable", request_stage="pre_request", http_bytes_sent=0
        )
        with patch.object(runtime._control, "_session_call", side_effect=down):
            outcome = await runtime.renew_held_lease()
        self.assertEqual(outcome, {"renewal": "not_renewed", "reason": "daemon_unavailable"})
        runtime._spawn_fn.assert_not_called()
        self.assertEqual(runtime.active_lease_token, self.token)

    async def test_an_accepted_read_with_a_dead_token_does_not_reseal_the_carrier(self):
        # Review R1 of #119, F1: past the TTL the lease is gone, yet the daemon
        # still accepts a read that carries the dead token. That must not stamp
        # the token into a fresh carrier.
        runtime = await self.worker()
        self.advance(SESSION_TTL_S + 10.0)
        before = self.writes
        await self.send(runtime, "camera_get", {}, "client")
        self.assertEqual(self.writes, before)
        self.assertFalse(self.recycle_keeps_the_lease())

    async def test_commands_alone_keep_the_lease_across_a_recycle(self):
        # No heartbeat. 130 s after the acquire the original stamp is too old,
        # but the command at 100 s named this lease, so the replacement gets it.
        runtime = await self.worker()
        self.advance(100.0)
        await self.send(runtime, "world_spawn", _SPAWN, "server")
        self.assertEqual(self.written_at(), 1100.0)
        self.advance(30.0)
        self.assertTrue(self.recycle_keeps_the_lease())

    async def test_a_read_the_daemon_renewed_refreshes_the_carrier(self):
        runtime = await self.worker()
        self.advance(100.0)
        await self.send(runtime, "camera_get", {}, "client")
        self.assertEqual(self.written_at(), 1100.0)

    async def test_a_command_burst_refreshes_at_most_once_per_interval(self):
        runtime = await self.worker()
        after_announce = self.writes
        self.advance(1.0)
        await self.send(runtime, "world_spawn", _SPAWN, "server")
        self.assertEqual(self.writes, after_announce)
        self.advance(server._CARRIER_REFRESH_S)
        await self.send(runtime, "world_spawn", _SPAWN, "server")
        self.assertEqual(self.writes, after_announce + 1)
        await self.send(runtime, "world_spawn", _SPAWN, "server")
        self.assertEqual(self.writes, after_announce + 1)

    async def test_a_foreign_or_malformed_lease_id_does_not_refresh(self):
        runtime = await self.worker()
        self.advance(100.0)
        before = self.writes
        foreign = "someone-elses-lease"

        def other_lease(method, path, payload, *_args):
            self.assertEqual((method, path), ("POST", "/enqueue"))
            return 200, {"id": 7, "lease_id": foreign}

        await self.send(runtime, "world_spawn", _SPAWN, "server", caller=other_lease)
        for bad in ("", 7, True, [], {}):
            await runtime._accept_command_renewal({"id": 1, "lease_id": bad})
        await runtime._accept_command_renewal({"id": 1})
        await runtime._accept_command_renewal({"id": 1, "lease_id": foreign})
        await runtime._accept_command_renewal(None)
        await runtime._accept_command_renewal("nope")
        await runtime._refresh_lease_carrier("some-other-token")
        self.assertEqual(self.writes, before)

    async def test_an_old_enqueue_body_still_works_and_does_not_refresh(self):
        runtime = await self.worker()
        self.advance(100.0)
        before = self.writes

        def old_shape(method, path, payload, *_args):
            self.assertEqual((method, path), ("POST", "/enqueue"))
            return 200, {"id": 7}

        result = await self.send(runtime, "camera_get", {}, "client", caller=old_shape)
        self.assertEqual(result["ok"], 1)
        self.assertEqual(self.writes, before)

    async def test_a_rejected_command_that_names_this_lease_still_refreshes(self):
        runtime = await self.worker()
        self.advance(100.0)

        def bad_peer(method, path, payload, *_args):
            decision = self.coordinator.authorize(
                self.identity, payload.get("lease_token"), payload["cmd"]
            )
            self.assertTrue(decision.allowed)
            return 400, {"error": "bad_peer", "lease_id": decision.lease_id}

        with self.assertRaises(server.ToolError):
            await self.send(runtime, "world_spawn", _SPAWN, "server", caller=bad_peer)
        self.assertEqual(self.written_at(), 1100.0)
        self.assertEqual(runtime.active_lease_token, self.token)

    async def test_enqueue_bridge_refreshes_when_the_response_names_this_lease(self):
        runtime = await self.worker()
        self.advance(100.0)
        runtime._call = self.enqueue_through_the_coordinator
        command_id = await runtime.enqueue_bridge("world_spawn", _SPAWN, "server", 2.0)
        self.assertEqual(command_id, 7)
        self.assertEqual(self.written_at(), 1100.0)

    async def test_lifecycle_close_and_reap_refresh_and_strip_the_lease_id(self):
        runtime = await self.worker()
        self.advance(100.0)
        held = runtime._control.active_lease_id

        async def close(run_id):
            return {
                "ok": True,
                "run_id": run_id,
                "lease_id": held,
                "client": {"state": "EXITED"},
            }

        runtime._control.lifecycle_close = close
        closed = await runtime.lifecycle_close("run-1")
        self.assertNotIn("lease_id", closed)
        self.assertEqual(closed["client"], {"state": "EXITED"})
        self.assertEqual(self.written_at(), 1100.0)

        self.advance(server._CARRIER_REFRESH_S)
        before = self.writes

        async def reap_foreign(run_id):
            return {"ok": True, "run_id": run_id, "lease_id": "someone-elses-lease"}

        runtime._control.lifecycle_reap = reap_foreign
        reaped = await runtime.lifecycle_reap("run-1")
        self.assertEqual(reaped, {"ok": True, "run_id": "run-1"})
        self.assertEqual(self.writes, before)

    async def test_a_stale_lease_error_does_not_leave_the_carrier(self):
        runtime = await self.worker()
        self.advance(100.0)

        def stale(method, path, payload, *_args):
            return 409, {"error": "lease_invalid", "lease_id": self.lease["lease_id"]}

        with self.assertRaises(server.ToolError):
            await self.send(runtime, "world_spawn", _SPAWN, "server", caller=stale)
        self.assertIsNone(runtime.active_lease_token)
        self.assertFalse(self.carrier.exists())

    async def test_an_older_write_cannot_land_after_a_newer_clear(self):
        runtime = await self.worker()
        self.advance(server._CARRIER_REFRESH_S)
        entered = threading.Event()
        release = threading.Event()

        def hook(generation, refresh):
            if not refresh:
                return
            entered.set()
            if not release.wait(5):
                raise TimeoutError("carrier hook was not released")

        runtime._carrier_io_hook = hook
        with patch.object(runtime._control, "_session_call", side_effect=self.daemon):
            started = asyncio.create_task(runtime.session_heartbeat(self.token))
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            runtime._control._clear_matching_lease(self.token)
            release.set()
            await started
            await runtime._finish_carrier_io()
        self.assertFalse(self.carrier.exists())

    @slow_test
    async def test_carrier_fsync_does_not_block_the_event_loop(self):
        runtime = await self.worker()
        self.advance(server._CARRIER_REFRESH_S)
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        turned: list[bool] = []

        def fsync_until_the_loop_turns(_fd: int) -> None:
            # It ends once the loop has run a callback asked for during it. On the loop's own thread that
            # callback can never run, so there is nothing to wait for.
            ran = threading.Event()
            loop.call_soon_threadsafe(ran.set)
            on_the_loop = threading.get_ident() == loop_thread
            turned.append(ran.wait(0.0 if on_the_loop else HANG_GUARD_S))

        with (
            patch.object(runtime._control, "_session_call", side_effect=self.daemon),
            patch.object(session_handoff.os, "fsync", side_effect=fsync_until_the_loop_turns),
        ):
            await runtime.session_heartbeat(self.token)
        self.assertEqual(turned, [True])

    async def test_a_release_that_cannot_unlink_leaves_a_rejected_carrier(self):
        runtime = await self.worker()
        real_unlink = os.unlink

        def stuck(path: object) -> None:
            if Path(path) == self.carrier:
                raise PermissionError("busy")
            real_unlink(path)

        with self.assertLogs("dayz_mcp.session_handoff", level="WARNING") as logs:
            with (
                patch.object(runtime._control, "_session_call", side_effect=self.daemon),
                patch.object(session_handoff.os, "unlink", side_effect=stuck),
            ):
                released = await runtime.session_release(self.token)
        self.assertTrue(released.get("released"))
        self.assertNotIn("carrier_clear", released)
        self.assertIsNone(runtime.active_lease_token)
        self.assertTrue(any("retrying" in line for line in logs.output))
        self.assertTrue(any("rejected" in line for line in logs.output))
        self.assertEqual(self.carrier.read_bytes(), b"{}")
        self.assertIsNone(session_handoff.consume_handoff(self.carrier))

    async def test_without_a_heartbeat_the_old_carrier_still_expires(self):
        # Control: nothing renews the lease, so neither the carrier nor the lease
        # survives past the TTL.
        await self.worker()
        self.advance(SESSION_TTL_S + 10.0)
        self.assertFalse(self.recycle_keeps_the_lease())

    async def test_heartbeat_refresh_writes_at_most_once_per_interval(self):
        runtime = await self.worker()
        after_announce = self.writes
        with patch.object(runtime._control, "_session_call", side_effect=self.daemon):
            self.advance(1.0)
            await runtime.session_heartbeat(self.token)
            self.assertEqual(self.writes, after_announce)
            self.advance(server._CARRIER_REFRESH_S)
            await runtime.session_heartbeat(self.token)
            self.assertEqual(self.writes, after_announce + 1)

    async def test_a_release_clears_the_carrier(self):
        runtime = await self.worker()
        with patch.object(runtime._control, "_session_call", side_effect=self.daemon):
            await runtime.session_release(self.token)
        self.assertFalse(self.carrier.exists())

    async def test_an_invalidated_lease_clears_the_carrier(self):
        runtime = await self.worker()
        self.advance(SESSION_TTL_S + 10.0)
        with patch.object(runtime._control, "_session_call", side_effect=self.daemon):
            with self.assertRaises(Exception):
                await runtime.session_heartbeat(self.token)
        self.assertIsNone(runtime.active_lease_token)
        self.assertFalse(self.carrier.exists())

    async def test_a_release_racing_a_heartbeat_leaves_no_carrier(self):
        # The heartbeat succeeds in the daemon, then the lease goes away locally
        # before the refresh runs, as a concurrent release or invalidation would
        # do. The refresh re-reads the lease under the carrier lock and writes
        # nothing, so the clear stands.
        runtime = await self.worker()
        self.advance(100.0)

        async def heartbeat_then_lose_the_lease(path, payload=None, **kwargs):
            result = await self.daemon(path, payload, **kwargs)
            runtime._control._clear_matching_lease(self.token)
            return result

        before = self.writes
        with patch.object(runtime._control, "_session_call", side_effect=heartbeat_then_lose_the_lease):
            await runtime.session_heartbeat(self.token)
        self.assertEqual(self.writes, before)
        self.assertFalse(self.carrier.exists())

    async def test_a_lifecycle_404_refreshes_and_a_409_clears(self):
        # Real handler plus the real client. A renewed 404 names this lease.
        # A 409 lease_invalid is what ProcessLifecycle returns when the
        # reservation is already gone: authorize has renewed, so the handler
        # still adds lease_id, and the client must clear rather than keep it.
        from tests.session_http_helpers import SessionLoopback

        runtime = await self.worker()
        self.assertEqual(runtime.identity, self.identity)
        self.advance(100.0)
        http = SessionLoopback()
        http.setUp()
        coordinator = self.coordinator
        http.state.coordination = coordinator

        class RejectingLifecycle:
            def __init__(self) -> None:
                self.invalid = False

            def reap_dead_run(self, client, token, run_id):
                decision = coordinator.authorize(client, token, "lifecycle_reap")
                if not decision.allowed:
                    return {
                        "error": decision.error,
                        "_http_status": decision.http_status,
                    }
                coordinator.reject_reservation(
                    decision.owner_session_id,
                    decision.lease_id,
                    decision.reservation_id,
                    "run_not_found",
                    404,
                )
                if self.invalid:
                    return {"error": "lease_invalid", "_http_status": 409}
                return {"error": "run_not_found", "_http_status": 404}

        lifecycle = RejectingLifecycle()
        http.state.lifecycle = lifecycle
        seen: list[tuple[int, dict]] = []

        def transport(**kwargs):
            payload = json.loads(kwargs.get("body") or b"{}")
            status, response = http.request(kwargs["path"], payload)
            seen.append((status, response))
            return status, json.dumps(response).encode("utf-8")

        try:
            with patch.object(
                runtime._control._credential_provider,
                "request_with_refresh",
                side_effect=transport,
            ):
                with self.assertRaises(control_client.ControlClientError) as direct:
                    runtime._control._request_once(
                        "/lifecycle/reap",
                        {
                            "identity": runtime.identity.to_payload(),
                            "run_id": "missing-run",
                            "lease_token": self.token,
                        },
                        5.0,
                    )
                self.assertEqual(direct.exception.code, "run_not_found")
                self.assertIsInstance(
                    direct.exception.body, control_client.VerifiedErrorBody
                )
                self.assertEqual(direct.exception.body.lease_id, self.lease["lease_id"])
                self.assertEqual(self.written_at(), 1000.0)

                with self.assertRaises(server.ToolError):
                    await runtime.lifecycle_reap("missing-run")
                self.assertEqual(self.written_at(), 1100.0)
                self.assertEqual(runtime.active_lease_token, self.token)
                self.assertEqual(seen[0], seen[1])
                self.assertEqual(seen[0][0], 404)
                self.assertEqual(seen[0][1]["lease_id"], self.lease["lease_id"])

                self.advance(server._CARRIER_REFRESH_S)
                before = self.writes
                await runtime._observe_lifecycle_error(
                    True,
                    control_client.ControlClientError(
                        "run_not_found",
                        request_stage="post_request",
                        http_bytes_sent=1,
                        body=control_client.VerifiedErrorBody(
                            code="run_not_found", lease_id="other-lease"
                        ),
                    ),
                    self.token,
                )
                self.assertEqual(self.writes, before)

                lifecycle.invalid = True
                with self.assertRaises(control_client.ControlClientError) as invalid:
                    runtime._control._request_once(
                        "/lifecycle/reap",
                        {
                            "identity": runtime.identity.to_payload(),
                            "run_id": "missing-run",
                            "lease_token": self.token,
                        },
                        5.0,
                    )
                self.assertEqual(invalid.exception.code, "lease_invalid")
                self.assertIsInstance(
                    invalid.exception.body, control_client.VerifiedErrorBody
                )
                self.assertEqual(invalid.exception.body.lease_id, self.lease["lease_id"])
                self.assertEqual(runtime.active_lease_token, self.token)
                self.assertTrue(self.carrier.exists())

                with self.assertRaises(server.ToolError):
                    await runtime.lifecycle_reap("missing-run")
        finally:
            http.tearDown()
        self.assertIsNone(runtime.active_lease_token)
        self.assertFalse(self.carrier.exists())
        self.assertIsNone(session_handoff.consume_handoff(self.carrier))
        self.assertEqual([status for status, _body in seen], [404, 404, 409, 409])
        self.assertEqual(seen[2][1]["error"], "lease_invalid")
        self.assertEqual(seen[2][1]["lease_id"], self.lease["lease_id"])
        self.assertEqual(seen[3][1]["lease_id"], self.lease["lease_id"])

    async def test_a_clear_neither_unlink_nor_replace_can_do_is_not_inherited(self):
        runtime = await self.worker()
        real_unlink, real_replace = os.unlink, os.replace

        def stuck(path: object) -> None:
            if Path(path) == self.carrier:
                raise PermissionError("busy")
            real_unlink(path)

        def stuck_replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
            if Path(dst) == self.carrier:
                raise PermissionError("busy")
            real_replace(src, dst, *args, **kwargs)

        with (
            patch.object(runtime._control, "_session_call", side_effect=self.daemon),
            patch.object(session_handoff.os, "unlink", side_effect=stuck),
            patch.object(session_handoff.os, "replace", side_effect=stuck_replace),
        ):
            released = await runtime.session_release(self.token)
        self.assertTrue(released.get("released"))
        self.assertNotIn("carrier_clear", released)
        self.assertIsNone(runtime.active_lease_token)
        self.assertTrue(self.carrier.exists())
        self.assertIsNone(session_handoff.consume_handoff(self.carrier))

    async def test_a_clear_that_cannot_seal_a_tombstone_is_degraded(self):
        runtime = await self.worker()
        real_unlink, real_replace = os.unlink, os.replace
        tombstone = session_handoff._tombstone_path(self.carrier)

        def stuck(path: object) -> None:
            if Path(path) == self.carrier:
                raise PermissionError("busy")
            real_unlink(path)

        def stuck_replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
            if Path(dst) in {self.carrier, tombstone}:
                raise PermissionError("busy")
            real_replace(src, dst, *args, **kwargs)

        with (
            patch.object(runtime._control, "_session_call", side_effect=self.daemon),
            patch.object(session_handoff.os, "unlink", side_effect=stuck),
            patch.object(session_handoff.os, "replace", side_effect=stuck_replace),
        ):
            released = await runtime.session_release(self.token)
        self.assertTrue(released.get("released"))
        self.assertEqual(released.get("carrier_clear"), "degraded")
        self.assertIsNone(runtime.active_lease_token)
        carried = session_handoff.consume_handoff(self.carrier)
        self.assertIsNotNone(carried)
        self.assertEqual(carried.lease_token, self.token)

    async def test_a_failed_refresh_does_not_burn_the_next_one(self):
        runtime = await self.worker()
        self.advance(100.0)
        original = session_handoff.write_handoff
        calls = 0

        def one_failure(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise PermissionError("transient write failure")
            return original(*args, **kwargs)

        with patch.object(session_handoff, "write_handoff", side_effect=one_failure):
            await self.send(runtime, "world_spawn", _SPAWN, "server")
            self.advance(1.0)
            await self.send(runtime, "world_spawn", _SPAWN, "server")
        self.assertEqual(calls, 2)
        self.assertEqual(self.written_at(), 1101.0)
        self.advance(29.0)
        self.assertTrue(
            self.coordinator._active is not None
            and self.coordinator._active.expires_at > self.clock
        )
        self.assertTrue(self.recycle_keeps_the_lease())

    async def test_a_discarded_refresh_does_not_clobber_a_later_reservation(self):
        runtime = await self.worker()
        runtime._carrier_written_at = 50.0
        runtime._carrier_reserved_at = 40.0
        runtime._carrier_reserve_gen = 5
        runtime._carrier_gen = 5
        with patch.object(
            session_handoff, "write_handoff", side_effect=PermissionError("no")
        ):
            runtime._apply_carrier_io(
                4,
                self.token,
                runtime._control.active_lease_id,
                refresh=True,
            )
        self.assertEqual(runtime._carrier_written_at, 50.0)
        self.assertEqual(runtime._carrier_reserve_gen, 5)
        self.assertEqual(runtime._carrier_reserved_at, 40.0)

    async def test_an_undeletable_tombstone_hides_only_the_revoked_lease(self):
        runtime = await self.worker()
        real_unlink, real_replace = os.unlink, os.replace

        def stuck_carrier(path: object) -> None:
            if Path(path) == self.carrier:
                raise PermissionError("busy")
            real_unlink(path)

        def stuck_replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
            if Path(dst) == self.carrier:
                raise PermissionError("busy")
            real_replace(src, dst, *args, **kwargs)

        with (
            patch.object(session_handoff.os, "unlink", side_effect=stuck_carrier),
            patch.object(session_handoff.os, "replace", side_effect=stuck_replace),
        ):
            session_handoff.clear_handoff(self.carrier)
        marker = session_handoff._tombstone_path(self.carrier)
        self.assertTrue(marker.exists())
        revoked = self.token
        code, _released = self.coordinator.release(self.identity, revoked)
        self.assertEqual(code, 200)
        self.clock = 50.0
        code, new_lease = self.coordinator.acquire(self.identity, "after sealed clear")
        self.assertEqual(code, 200)
        new_token = new_lease["lease_token"]
        self.assertNotEqual(new_token, revoked)

        def block_marker(path: object) -> None:
            if Path(path) == marker:
                raise PermissionError("marker locked")
            real_unlink(path)

        runtime._carrier_written_at = 10.0
        runtime._carrier_degraded = False
        with patch.object(session_handoff.os, "unlink", side_effect=block_marker):
            runtime._apply_carrier_io(
                runtime._carrier_gen,
                revoked,
                runtime._control.active_lease_id,
                refresh=False,
            )
            self.assertEqual(runtime._carrier_written_at, 10.0)
            self.assertTrue(runtime._carrier_degraded)
            session_handoff.write_handoff(
                self.carrier,
                identity=self.identity,
                lease_token=new_token,
                lease_id=new_lease["lease_id"],
                generation=1,
            )
            self.assertTrue(self.recycle_keeps_the_lease())
            with self.assertRaises(session_handoff.TombstoneStillRejects):
                session_handoff.write_handoff(
                    self.carrier,
                    identity=self.identity,
                    lease_token=revoked,
                    lease_id=self.lease["lease_id"],
                    generation=1,
                )
            self.assertIsNone(session_handoff.consume_handoff(self.carrier))


# --- a reload renews the lease it hands on ---


class _ThreadWorker:
    """A worker on a thread: it serves two pipes as a worker process serves its stdio."""

    def __init__(self, app: object, pid: int) -> None:
        self.pid = pid
        worker_in, host_out = os.pipe()
        host_in, worker_out = os.pipe()
        self.stdin = os.fdopen(host_out, "wb")
        self.stdout = self
        self._answers = os.fdopen(host_in, "rb")
        # Everything that has left this worker, also what the supervisor keeps to itself.
        self.said: list[bytes] = []
        self._thread = threading.Thread(
            target=anyio.run, args=(self._serve, app, worker_in, worker_out), daemon=True
        )
        self._thread.start()

    async def _serve(self, app: object, worker_in: int, worker_out: int) -> None:
        with (
            os.fdopen(worker_in, encoding="utf-8") as lines,
            os.fdopen(worker_out, "w", encoding="utf-8") as answers,
        ):
            async with stdio_server(anyio.wrap_file(lines), anyio.wrap_file(answers)) as wire:
                await dual_era.serve(app, *wire, getattr(app, skills_catalog.APP_CATALOG_ATTR))

    def readline(self) -> bytes:
        self.said.append(self._answers.readline())
        return self.said[-1]

    def poll(self) -> int | None:
        return None if self._thread.is_alive() else 0

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired("worker", timeout or 0.0)
        return 0


_MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


class ReloadRenewsTheLeaseTest(unittest.TestCase):
    """server_reload hands the next worker a lease with its whole TTL ahead of it.

    The beat before the change-over named no token, so it renewed nothing, and the
    answer said "answered": 119.8 s of lease were 115.3 s after it (2026-12-26).

    The supervisor, the workers' stdio loop and tools, the carrier and the coordinator
    are the real ones. A worker is a thread instead of a process, its calls reach the
    coordinator without HTTP, and the lease runs on a clock that only the test moves.
    """

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.carrier = Path(folder.name) / "handoff.json"
        self.clock = 0.0
        self.coordinator = SessionCoordinator(
            time_fn=lambda: self.clock, audit=lambda _: None, cleanup=lambda *_: {}
        )
        self.daemon_calls: list[str] = []
        # Set, a status read lasts until the next beat and 25 s more of the lease's clock.
        self.slow_read = False
        self.beat = threading.Event()
        self.logs: list[str] = []
        self.workers: list[_ThreadWorker] = []
        self.host = _HostStream()
        self.meta: dict | None = None
        self._last_id = 0
        # A thread's pid here can be a real process's: nothing may kill its tree.
        refuse = patch.object(
            mcp_supervisor, "terminate_tree", side_effect=AssertionError("terminate_tree")
        )
        refuse.start()
        self.addCleanup(refuse.stop)
        self.supervisor = mcp_supervisor.Supervisor(
            spawn=self._spawn,
            out_stream=self.host,
            log=self.logs.append,
            stdin_close_grace_s=HANG_GUARD_S,
            heartbeat_timeout_s=HANG_GUARD_S,
            replay_timeout_s=HANG_GUARD_S,
            lease_status_timeout_s=HANG_GUARD_S,
        )
        self.supervisor.start_worker()
        self.addCleanup(lambda: self.supervisor._retire(self.supervisor._current))

    def _spawn(self) -> _ThreadWorker:
        config = server.ServerConfig(
            mode="client", key="k", port=12345, client_platform="claude",
            auto_spawn_daemon=False, log_sink=self.logs.append,
        )
        with patch.dict(os.environ, {HANDOFF_ENV: str(self.carrier)}):
            runtime = _fixture_client_runtime(config, time_fn=lambda: self.clock)
        _attach_control_transport(runtime, self._daemon)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _ = server.build_app(config)
        self.workers.append(_ThreadWorker(app, 1000 + len(self.workers)))
        return self.workers[-1]

    def _daemon(self, _method, path, payload, _query, _timeout_s):
        self.daemon_calls.append(path)
        client = ClientIdentity.from_payload(payload["identity"])
        if path == "/session/enqueue":
            return self.coordinator.enqueue(client, payload["purpose"], payload["operation_id"])
        if path == "/session/wait":
            return self.coordinator.wait(client, payload["ticket"], payload["timeout_s"])
        if path == "/session/heartbeat":
            answer = self.coordinator.heartbeat(client, payload["lease_token"])
            self.beat.set()
            return answer
        if path == "/session/status":
            if self.slow_read:
                self.slow_read = False
                self.beat.wait(HANG_GUARD_S)
                self.clock += 25.0
            return 200, self.coordinator.status(client)
        raise AssertionError(f"unexpected daemon call: {path}")

    def _say(self, message: dict) -> None:
        self.supervisor.handle_host_line((json.dumps(message) + "\n").encode("utf-8"))

    def _send(self, method: str, **params: object) -> int:
        self._last_id += 1
        if self.meta is not None:
            params["_meta"] = self.meta
        self._say({"jsonrpc": "2.0", "id": self._last_id, "method": method, "params": params})
        return self._last_id

    def _ask(self, method: str, **params: object) -> dict:
        ident = self._send(method, **params)
        return self.host.wait_for(lambda m: m.get("id") == ident, timeout=HANG_GUARD_S)

    def _call(self, tool: str, **arguments: object) -> dict:
        return result_text(self._ask("tools/call", name=tool, arguments=arguments))

    def _start(self, *, modern: bool = False) -> None:
        if modern:
            self.meta = _MODERN_META
            self._ask("server/discover")
            return
        self._ask(
            "initialize", protocolVersion="2025-11-25", capabilities={},
            clientInfo={"name": "test", "version": "1"},
        )
        self._say({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _acquire(self) -> str:
        return self._call("session_acquire_wait", purpose="edit, then reload")["lease_token"]

    def _reload(self) -> dict:
        """What the answer says of the lease, once it has said that the reload went well."""
        answer = self._call("server_reload")
        self.assertEqual(answer.get("status"), "recycled", answer)
        self.assertEqual(answer["generation"], len(self.workers))
        return {key: value for key, value in answer.items() if key.startswith("lease_")}

    def _assert_the_token_stayed_in_the_workers(self, token: str) -> None:
        said = [line for worker in self.workers for line in worker.said if token.encode() in line]
        self.assertEqual(len(said), 1, "only the answer to the acquire carries it")
        self.assertIn(b"client_identity_json", said[0])
        self.assertNotIn(token, "\n".join(self.logs))

    def _check_a_half_spent_lease(self) -> None:
        token = self._acquire()
        self.clock += SESSION_TTL_S / 2
        self.assertEqual(
            self._reload(), {"lease_ttl_s": SESSION_TTL_S, "lease_heartbeat": "renewed"}
        )
        self._assert_the_token_stayed_in_the_workers(token)
        # The new worker holds that same lease.
        self.assertEqual(self._call("session_heartbeat", lease_token=token)["status"], "active")

    @slow_test
    def test_a_half_spent_lease_leaves_the_reload_with_its_whole_ttl(self) -> None:
        self._start()
        self._check_a_half_spent_lease()

    @slow_test
    def test_a_2026_07_28_session_gets_it_too(self) -> None:
        self._start(modern=True)
        self._check_a_half_spent_lease()

    @slow_test
    def test_a_session_without_a_lease_is_reloaded_and_told_so(self) -> None:
        self._start()
        self.assertEqual(self._reload(), {"lease_heartbeat": "no_lease"})
        self.assertNotIn("/session/heartbeat", self.daemon_calls)

    @slow_test
    def test_a_lease_that_ran_out_is_not_called_renewed_and_the_reload_goes_on(self) -> None:
        self._start()
        token = self._acquire()
        self.clock += SESSION_TTL_S
        # Also with a call in flight, whose drain is followed by a second beat: by then the
        # worker has forgotten the lease, and "no_lease" would hide that it was lost.
        self.slow_read = True
        self._send("tools/call", name="session_status", arguments={})
        self.assertEqual(
            self._reload(),
            {"lease_heartbeat": "not_renewed", "lease_heartbeat_reason": "lease_expired"},
        )
        self._assert_the_token_stayed_in_the_workers(token)
        self.assertEqual(self._reload(), {"lease_heartbeat": "no_lease"})

    @slow_test
    def test_a_lease_about_to_run_out_survives_the_wait_for_a_call_in_flight(self) -> None:
        self._start()
        self._acquire()
        self.clock += SESSION_TTL_S - 20.0
        self.slow_read = True
        self._send("tools/call", name="session_status", arguments={})
        self.assertEqual(
            self._reload(), {"lease_ttl_s": SESSION_TTL_S, "lease_heartbeat": "renewed"}
        )
        self.assertEqual(self.clock, SESSION_TTL_S + 5.0)

    @slow_test
    def test_the_lease_crosses_two_reloads_in_a_row(self) -> None:
        # The second worker consumed the carrier: unless its beat writes another, the third
        # one starts without the token, and the lease is alive with nobody holding it.
        self._start()
        token = self._acquire()
        for _ in range(2):
            self.clock += SESSION_TTL_S / 2
            self.assertEqual(
                self._reload(), {"lease_ttl_s": SESSION_TTL_S, "lease_heartbeat": "renewed"}
            )
        self._assert_the_token_stayed_in_the_workers(token)

    @slow_test
    def test_a_reload_asked_for_again_renews_the_lease_that_a_failed_one_left(self) -> None:
        # The second call finds no worker, and the one that it wakes takes the lease over.
        self._start()
        token = self._acquire()
        broken = FakeWorker(1000 + len(self.workers), auto_answer=False)
        broken.said = []  # type: ignore[attr-defined]
        broken.stdout.close()  # the edited sources do not import
        with patch.object(self.supervisor, "_spawn", lambda: self.workers.append(broken) or broken):
            self.assertEqual(self._call("server_reload")["error"], "initialize_replay_failed")
        self._check_that_the_next_reload_renews(token)

    @slow_test
    def test_a_reload_refused_a_thread_leaves_the_lease_to_the_next_worker(self) -> None:
        # A worker takes the lease over as it starts. One that nobody could read took it
        # away when it was ended, and the next reload said "no_lease" of a live lease.
        self._start()
        token = self._acquire()
        with patch.object(mcp_supervisor, "threading", _RefusingThreading("dayz-mcp-pump-2")):
            self.assertEqual(self._call("server_reload")["error"], "worker_start_failed")
            _wait_for_the_reload_to_end()
        self._check_that_the_next_reload_renews(token)

    def _check_that_the_next_reload_renews(self, token: str) -> None:
        _wait_for_the_reload_to_end()
        self.clock += SESSION_TTL_S / 2
        self.assertEqual(
            self._reload(), {"lease_ttl_s": SESSION_TTL_S, "lease_heartbeat": "renewed"}
        )
        self._assert_the_token_stayed_in_the_workers(token)


if __name__ == "__main__":
    unittest.main()
