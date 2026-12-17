"""fb-20261209-002622-d364 y b01b: un audit_fault de grant no espera a un humano.

d364: el finish de una compensación de grant no debe exigir que la revisión no
cambie: ya persiste el estado revocado. Un segundo `_bump_revision_locked`
(otro `note_run_reaped`) dentro sus tres escrituras dejaba un fault y la caja
sin reclamar hasta un `admin_cli audit-repair`. Aquí se replica el caso
`double_bump` de `crash_matrix.py` con los stores reales.

b01b: el daemon repara solo el subconjunto seguro de faults de grant (lease
muerto, sin comandos en vuelo, sin run de esa sesión, caja vacía, TTL+margen,
snapshot en la revisión esperada y marcador coherente) reutilizando el mismo
camino que `audit-repair`, y `session_status` dice qué hacer.

Todo con fakes y stores en un directorio temporal: ni DayZ, ni daemon, ni red.
"""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Callable
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
for _path in (_TOOLS_DIR, _TOOLS_DIR.parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from dayz_mcp import control_client, coordination_auto_repair, daemon, loopback, server
from dayz_mcp import shared_box_queue
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    CoordinationSnapshotStore,
    RuntimePaths,
)
from dayz_mcp.server import ServerConfig
from dayz_mcp.session_coordination import (
    SESSION_TTL_S,
    ClientIdentity,
    SessionCoordinator,
)
from tests.client_helpers import _fixture_client_runtime
from tests.mcp_helpers import _content_json

ARMED_AT = "2026-07-22T00:00:00Z"
MARGIN_S = coordination_auto_repair.AUTO_REPAIR_MARGIN_S
# TTL + margen: a partir de aquí el veredicto automático es eligible.
ELIGIBLE_AT = "2026-07-22T00:02:30Z"
FAULT_ID = "fault-grant-1"


def _identity(name: str, session: str | None = None) -> ClientIdentity:
    return ClientIdentity.from_payload(
        {
            "platform": "codex",
            "pid": 100 + len(name),
            "ppid": 10,
            "started_at_utc": "2026-07-14T20:00:00Z",
            "session_id": session or f"session-{name}",
            "task_label": name,
        }
    )


def _paths(root: Path) -> RuntimePaths:
    return RuntimePaths(
        root=root,
        audit_dir=root / "audit",
        coordination_path=root / "coordination.json",
        runs_path=root / "runs.json",
    )


class Harness:
    """Stores reales, auditoría/cleanup/probe falsos, como crash_matrix.py.

    El callback de transición hace de reaper: un bump dentro del publish del
    grant y, con ``double_bump``, un segundo bump dentro del finish de la
    compensación.
    """

    def __init__(self, root: Path, *, double_bump: bool = False) -> None:
        self.paths = _paths(root)
        self.paths.audit_dir.mkdir(exist_ok=True)
        self.store = CoordinationFaultStore(self.paths)
        self.snapshots = CoordinationSnapshotStore(self.paths, "gen-a")
        self.events: list[dict[str, object]] = []
        self.double_bump = double_bump
        self.armed = False
        self.reaped = False
        self.second = False
        self.coordinator: SessionCoordinator | None = None

    def audit(self, event: dict[str, object]) -> bool:
        self.events.append(dict(event))
        return True

    def transition(self, fault_id: str, sha256: str, **changes: object) -> str:
        if self.armed and not self.reaped and changes.get("state") == "completed":
            self.reaped = True
            assert self.coordinator is not None
            self.coordinator.note_run_reaped("session-owner", expire=False)
        elif (
            self.double_bump
            and self.reaped
            and not self.second
            and changes.get("expected_snapshot_revision") is not None
        ):
            # Segundo bump ajeno, dentro del finish de la compensación.
            self.second = True
            assert self.coordinator is not None
            self.coordinator.note_run_reaped("session-other", expire=False)
        return self.store.transition(fault_id, sha256, **changes)

    def build(self) -> SessionCoordinator:
        ids = itertools.count(1)
        fault_ids = itertools.count(1)
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "secret-token",
            id_fn=lambda: f"lease-{next(ids)}",
            fault_id_fn=lambda: f"fault-{next(fault_ids)}",
            daemon_generation="gen-a",
            utc_now_fn=lambda: ARMED_AT,
            audit=self.audit,
            cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
            attached_run_probe=lambda _s, _l: False,
            fault_arm=self.store.arm,
            fault_transition=self.transition,
            fault_clear=self.store.clear,
            persist_snapshot=self.snapshots.write_coordination,
        )
        return self.coordinator

    def marker(self) -> dict[str, object] | None:
        return self.store.load_with_sha()[0]

    def durable(self) -> dict[str, object]:
        return json.loads(self.paths.coordination_path.read_text(encoding="utf-8"))


def _queued_waiter(harness: Harness) -> tuple[SessionCoordinator, dict]:
    """Un dueño con el lease y un waiter en la cabeza de la cola."""

    coordinator = harness.build()
    owner, waiter = _identity("owner"), _identity("waiter")
    active = coordinator.acquire(owner, "drive", "op-owner")[1]
    queued = coordinator.acquire(waiter, "camera", "op-waiter")[1]
    assert coordinator.release(owner, active["lease_token"])[0] == 200
    with coordinator._condition:
        assert coordinator._condition.wait_for(
            lambda: coordinator._wal_marker is None, timeout=5.0
        )
    return coordinator, queued


class DoubleBumpCompensationTests(unittest.TestCase):
    """d364: el segundo bump cae en el finish de la compensación."""

    def test_second_bump_is_a_retryable_conflict_and_the_box_stays_claimable(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as root:
            harness = Harness(Path(root), double_bump=True)
            coordinator, queued = _queued_waiter(harness)
            harness.armed = True
            waiter = _identity("waiter")

            claimed = coordinator.wait(waiter, queued["ticket"], 0.0)

            # Reintentable, nunca un fault: lo que se persiste ya era el estado
            # revocado, así que el bump ajeno no cambia nada publicable.
            self.assertEqual(
                (claimed[0], claimed[1].get("error")),
                (409, "coordination_changed"),
            )
            self.assertIsNone(harness.marker())
            status = coordinator.status(waiter)
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertIsNone(harness.durable()["active"])
            self.assertNotIn("secret-token", repr(claimed))

            # El ticket sigue en la cabeza: el reintento concede.
            retried = coordinator.wait(waiter, queued["ticket"], 0.0)
            self.assertEqual((retried[0], retried[1].get("status")), (200, "active"))

    def test_a_single_reap_in_the_publish_window_keeps_the_8081_contract(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as root:
            harness = Harness(Path(root))
            coordinator, queued = _queued_waiter(harness)
            harness.armed = True
            waiter = _identity("waiter")

            claimed = coordinator.wait(waiter, queued["ticket"], 0.0)

            self.assertEqual(
                (claimed[0], claimed[1].get("error")),
                (409, "coordination_changed"),
            )
            self.assertIsNone(harness.marker())
            self.assertTrue(coordinator.status(waiter)["claimable"])

    def test_a_second_bump_during_the_request_grant_is_also_retryable(self) -> None:
        """`acquire()` publica el mismo WAL y su compensación cierra igual."""

        with tempfile.TemporaryDirectory() as root:
            harness = Harness(Path(root), double_bump=True)
            coordinator = harness.build()
            harness.armed = True

            status, payload = coordinator.acquire(_identity("owner"), "drive", "op")

            self.assertEqual(
                (status, payload.get("error")), (409, "coordination_changed")
            )
            self.assertIsNone(harness.marker())
            self.assertTrue(coordinator.status(_identity("owner"))["claimable"])


# ---------------------------------------------------------------- b01b: fixtures


class _Run:
    def __init__(self, run_id: str, owner_session_id: str | None, state: str) -> None:
        self.run_id = run_id
        self.owner_session_id = owner_session_id
        self.state = state


class FakeManifest:
    def __init__(self, runs: list[_Run] | None = None) -> None:
        self.runs = list(runs or [])
        self.fail = False

    def list_runs(self) -> list[_Run]:
        if self.fail:
            raise OSError("manifest unreadable")
        return list(self.runs)


class FakeLifecycle:
    """Lo único que mira el veredicto: runs y ocupación de la caja."""

    def __init__(self, box: dict[str, object] | None = None) -> None:
        self.manifest: FakeManifest | None = FakeManifest()
        self.box = box if box is not None else _empty_box()
        self.occupancy_calls = 0
        self.on_occupancy: Callable[["FakeLifecycle"], None] | None = None

    def box_occupancy(self, *, now: float | None = None) -> dict[str, object]:
        self.occupancy_calls += 1
        if self.on_occupancy is not None:
            self.on_occupancy(self)
        return dict(self.box)


def _empty_box() -> dict[str, object]:
    return {
        "occupied": False,
        "runs": [],
        "foreign": [],
        "ports_in_use": [],
        "queue": [],
        "scan_known": True,
        "port_scan_known": True,
    }


class FakeAuditWriter:
    """JsonlAuditWriter.write_once: ids deterministas, mismo core => no duplica."""

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []
        self.fail_on: set[str] = set()
        self.on_write: Callable[[str, dict[str, object]], None] | None = None

    def write_once(self, event_id: str, event: dict[str, object]) -> bool:
        if event_id in self.fail_on:
            self.fail_on.discard(event_id)
            raise OSError("disk unavailable")
        stored = dict(event)
        stored["event_id"] = event_id
        existing = next(
            (item for item in self.events if item["event_id"] == event_id), None
        )
        if existing is not None:
            if existing != stored:
                raise ValueError("audit_event_id_conflict")
        else:
            self.events.append(stored)
            if self.on_write is not None:
                self.on_write(event_id, stored)
        return True

    def names(self) -> list[str]:
        return [str(item.get("event")) for item in self.events]

    def by_name(self, name: str) -> list[dict[str, object]]:
        return [item for item in self.events if item.get("event") == name]


def _grant_fault_marker(
    *,
    fault_id: str = FAULT_ID,
    operation: str = "grant",
    state: str = "fault",
    armed_at: str = ARMED_AT,
    lease_id: str = "lease-1",
    session: str = "session-faulted",
    failure: str = "audit_failed",
    reason: str = "request",
) -> dict[str, object]:
    """El fault de grant que deja un daemon al morir con el WAL latcheado."""

    return {
        "format_version": 1,
        "fault_id": fault_id,
        "daemon_generation": "gen-a",
        "state": state,
        "operation": operation,
        "phase": "repairing" if state == "repairing" else failure,
        "lease_id": lease_id,
        "ticket_id": None,
        "client": {
            "platform": "codex",
            "session": session,
            "started_at_utc": "2026-07-14T20:00:00Z",
            "task_label": "faulted",
        },
        "reason": reason,
        "armed_at_utc": armed_at,
        "failure": failure,
        "expected_snapshot_revision": 1,
        "repair_phase": "none",
    }


class DaemonFixture:
    """Un ServerState real con stores reales y probes falsos.

    Por defecto arranca como un daemon que reinició con un fault recuperado:
    snapshot en revisión 0, marcador `fault` en el store y el coordinador
    sembrado con ese fault. ``coordinator=`` permite partir de uno vivo.
    """

    def __init__(
        self,
        root: Path,
        *,
        marker: dict[str, object] | None = None,
        box: dict[str, object] | None = None,
        runs: list[_Run] | None = None,
        generation: str = "gen-a",
        coordinator: SessionCoordinator | None = None,
    ) -> None:
        self.paths = _paths(root)
        self.paths.audit_dir.mkdir(parents=True, exist_ok=True)
        self.store = CoordinationFaultStore(self.paths)
        self.snapshots = CoordinationSnapshotStore(self.paths, generation)
        if coordinator is None:
            # Un snapshot en revisión 0: el finalize lo convertirá en 1.
            self.snapshots.write_coordination(
                {"revision": 0, "active": None, "releasing": None, "queue": []}
            )
            self.marker = dict(marker or _grant_fault_marker())
            self.store.materialize_fault(self.marker)
            self.coordinator = SessionCoordinator(
                token_fn=lambda: "secret-token",
                id_fn=lambda: "lease-1",
                fault_id_fn=lambda: "fault-live",
                daemon_generation=generation,
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=self.store.arm,
                fault_transition=self.store.transition,
                fault_clear=self.store.clear,
                persist_snapshot=self.snapshots.write_coordination,
                recovered_audit_fault=self.marker,
            )
        else:
            self.marker = self.store.load()
            self.coordinator = coordinator
        self.coordinator._box_root = self.paths.root / "box"  # type: ignore[attr-defined]
        self.lifecycle = FakeLifecycle(box)
        if self.lifecycle.manifest is not None:
            self.lifecycle.manifest.runs = list(runs or [])
        self.writer = FakeAuditWriter()
        self.state = loopback.ServerState("key")
        self.state.coordination = self.coordinator
        self.state.coordination_store = self.snapshots
        self.state.coordination_fault_store = self.store
        self.state.audit_writer = self.writer
        self.state.lifecycle = self.lifecycle
        self.state.daemon_generation = generation

    def verdict(self, now_utc: str | None = ELIGIBLE_AT) -> dict[str, object]:
        return coordination_auto_repair.auto_repair_verdict(
            self.state, now_utc=now_utc
        )

    def repair(self, now_utc: str | None = ELIGIBLE_AT) -> dict[str, object]:
        return coordination_auto_repair.maybe_repair(self.state, now_utc=now_utc)

    def claim_box(self, session: str = "session-other") -> None:
        shared_box_queue.touch(
            # The wall clock the coordinator reads: a `now` of 1000 would
            # leave the entry already expired and purged on the next read.
            now=time.time(),
            session_id=session,
            holder="codex/ffffffffffff",
            purpose="box",
            instance="inst",
            ticket=None,
            new_ticket="ticket-claimed",
            done=False,
            claim=True,
            root=self.paths.root / "box",
        )

    def durable(self) -> dict[str, object]:
        return json.loads(self.paths.coordination_path.read_text(encoding="utf-8"))


class AutoRepairConditionTests(unittest.TestCase):
    """Cada condición sola impide la reparación automática."""

    def test_the_happy_verdict_is_eligible_and_lists_the_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            verdict = fixture.verdict()
            self.assertTrue(verdict["eligible"], verdict)
            self.assertEqual(verdict["reason"], "eligible")
            self.assertEqual(verdict["fault_id"], FAULT_ID)
            self.assertEqual(verdict["in_s"], 0)
            for condition in (
                "operation_grant",
                "lease_not_active",
                "pending_commands_zero",
                "no_live_session_run",
                "box_empty",
                "ttl_and_margin_elapsed",
                "snapshot_revision_expected",
                "wal_marker_coherent",
            ):
                self.assertIn(condition, verdict["conditions"])

    def test_condition_1_operation_not_grant_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(
                Path(root),
                marker=_grant_fault_marker(
                    operation="release", failure="snapshot_failed"
                ),
            )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "release_failure_not_auto")

    def test_condition_2_a_live_lease_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            coordinator = SessionCoordinator(
                token_fn=lambda: "live-token",
                id_fn=lambda: "lease-live",
                fault_id_fn=lambda: "fault-live",
                daemon_generation="gen-a",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=snapshots.write_coordination,
            )
            coordinator.acquire(_identity("owner"), "drive", "op-owner")
            with coordinator._condition:
                # Un grant publicado cuyo finish falla: el lease sigue activo
                # y el WAL se latchea en fault, como en producción.
                assert coordinator._arm_wal_locked(
                    operation="grant",
                    lease=coordinator._active,
                    ticket=None,
                    reason="test",
                )
                coordinator._latch_wal_fault_locked("audit_failed", "audit_failed")

            fixture = DaemonFixture(Path(root), coordinator=coordinator)
            verdict = fixture.verdict()

            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "lease_active")
            self.assertIsNotNone(coordinator._active)
            self.assertIsNotNone(fixture.store.load_with_sha()[0])

    def test_condition_2_pending_commands_block(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.state.pending_for_owner = (  # type: ignore[method-assign]
                lambda session_id: 1
            )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "pending_commands")

    def test_condition_3_a_live_run_of_the_faulted_session_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            assert fixture.lifecycle.manifest is not None
            fixture.lifecycle.manifest.runs = [
                _Run("run-live", "session-faulted", "RUNNING")
            ]
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "session_run_alive")

    def test_condition_3_an_unreadable_manifest_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            assert fixture.lifecycle.manifest is not None
            fixture.lifecycle.manifest.fail = True
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "runs_unknown")

    def test_condition_4_a_managed_run_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [{"run_id": "run-managed"}],
                "foreign": [],
                "scan_known": True,
                "port_scan_known": True,
            }
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_occupied")

    def test_condition_4_a_foreign_dayz_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [],
                "foreign": [{"pid": 777}],
                "scan_known": True,
                "port_scan_known": True,
            }
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_occupied")

    def test_condition_4_an_unreliable_scan_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [],
                "foreign": [],
                "scan_known": False,
                "port_scan_known": True,
            }
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_occupied")

    def test_condition_4_a_box_claim_in_flight_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.claim_box()
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "box_claimed")

    def test_condition_5_ttl_plus_margin_blocks_until_it_elapses(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            early = fixture.verdict(now_utc="2026-07-22T00:01:00Z")
            self.assertFalse(early["eligible"])
            self.assertEqual(early["reason"], "ttl_not_elapsed")
            self.assertEqual(early["in_s"], int(SESSION_TTL_S + MARGIN_S - 60))
            self.assertTrue(
                fixture.verdict(now_utc="2026-07-22T00:02:30Z")["eligible"]
            )
            self.assertTrue(
                fixture.verdict(now_utc="2026-07-22T00:05:00Z")["eligible"]
            )

    def test_condition_6_a_diverged_snapshot_revision_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.coordinator._revision = 5  # type: ignore[attr-defined]
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "snapshot_revision_mismatch")

    def test_condition_7_a_missing_wal_marker_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.paths.coordination_fault_path.unlink()
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "wal_marker_incoherent")

    def test_condition_7_a_foreign_fault_id_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.paths.coordination_fault_path.unlink()
            fixture.store.materialize_fault(
                _grant_fault_marker(fault_id="fault-other")
            )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "wal_marker_incoherent")

    def test_condition_7_a_completed_marker_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.paths.coordination_fault_path.unlink()
            armed = dict(
                _grant_fault_marker(),
                state="armed",
                phase="armed",
                failure=None,
                expected_snapshot_revision=0,
            )
            sha = fixture.store.arm(armed)
            fixture.store.transition(
                FAULT_ID,
                sha,
                state="completed",
                phase="snapshot_persisted",
            )
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "wal_marker_incoherent")

    def test_no_fault_is_not_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.coordinator._audit_fault = None  # type: ignore[attr-defined]
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"])
            self.assertEqual(verdict["reason"], "no_fault")


class AutoRepairTests(unittest.TestCase):
    """El subconjunto seguro se repara solo; el resto no se toca."""

    def test_a_safe_grant_fault_is_repaired_without_a_human_and_audited(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            before = fixture.marker

            result = fixture.repair()

            self.assertTrue(result["eligible"], result)
            self.assertTrue(result["repaired"], result)
            self.assertEqual(fixture.store.load_with_sha(), (None, None))
            status = fixture.coordinator.status(_identity("anyone"))
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertIsNone(fixture.coordinator._active)
            persisted = fixture.durable()
            self.assertEqual(persisted["revision"], 1)
            self.assertIsNone(persisted["audit_fault"])
            self.assertIsNone(persisted["active"])

            # Auditoría: la compensación y el repaired del camino manual, más
            # la evidencia auto con quién, por qué y el fault previo.
            names = fixture.writer.names()
            self.assertIn("session_grant_revoked", names)
            self.assertIn("coordination_audit_repaired", names)
            self.assertIn("coordination_audit_auto_repair", names)
            auto = fixture.writer.by_name("coordination_audit_auto_repair")[0]
            self.assertEqual(auto["actor"], "auto")
            self.assertEqual(auto["fault_id"], FAULT_ID)
            self.assertEqual(auto["previous_fault"]["fault_id"], FAULT_ID)
            # P1-4: `failure` is mutable by the startup recovery and no longer
            # belongs to the `:auto` core; the invariants do.
            self.assertNotIn("failure", auto["previous_fault"])
            self.assertEqual(auto["previous_fault"]["lease_id"], before["lease_id"])
            self.assertIn("operation_grant", auto["conditions"])
            self.assertIn("ttl_and_margin_elapsed", auto["conditions"])
            revoked = fixture.writer.by_name("session_grant_revoked")[0]
            # The compensation row is the manual path's, byte for byte: an
            # interrupted repair must be resumable by either path, and
            # write_once fails closed on a different core under the same id.
            # Who did it (actor=auto) and why live in the auto evidence row.
            self.assertEqual(revoked["reason"], "admin_audit_repair")

            # Y la caja se puede volver a reclamar.
            granted = fixture.coordinator.acquire(
                _identity("next"), "drive", "op-next"
            )
            self.assertEqual((granted[0], granted[1].get("status")), (200, "active"))

    def test_a_lagging_snapshot_is_caught_up_before_it_repairs(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            # Un bump ajeno que nadie persistió: la revisión durable va por
            # detrás y la condición 6 sola bloquearía para siempre.
            fixture.coordinator.note_run_reaped("session-other", expire=False)
            self.assertEqual(
                fixture.verdict()["reason"], "snapshot_revision_mismatch"
            )

            self.assertTrue(fixture.repair()["repaired"])
            self.assertEqual(fixture.store.load_with_sha(), (None, None))
            self.assertTrue(fixture.coordinator.status(_identity("anyone"))["claimable"])

    def test_a_snapshot_ahead_of_the_coordinator_is_not_touched(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            # Otro escritor dejó el snapshot en una revisión que este
            # coordinador no conoce: no se repara ni se pisa.
            fixture.snapshots.write_coordination(
                {
                    "revision": 9,
                    "active": None,
                    "releasing": None,
                    "queue": [],
                }
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"])
            self.assertEqual(result["reason"], "snapshot_revision_mismatch")
            self.assertIsNotNone(fixture.store.load_with_sha()[0])

    def test_no_repair_when_not_eligible_and_the_profile_stays_faulted(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [{"run_id": "run-managed"}],
                "foreign": [],
                "scan_known": True,
                "port_scan_known": True,
            }

            result = fixture.repair()

            self.assertFalse(result["eligible"])
            self.assertEqual(result["reason"], "box_occupied")
            self.assertIsNotNone(fixture.store.load_with_sha()[0])
            self.assertEqual(fixture.writer.names(), [])
            status = fixture.coordinator.status(_identity("anyone"))
            self.assertIsNotNone(status["audit_fault"])
            self.assertFalse(status["claimable"])


class AutoRepairGhostTests(unittest.TestCase):
    """Intentos de dejar un fantasma: o no se repara, o no queda lease."""

    def test_after_the_auto_repair_the_old_grant_lease_still_owns_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            old_client = _identity("faulted", "session-faulted")

            self.assertTrue(fixture.repair()["repaired"])

            self.assertIsNone(fixture.coordinator._active)
            self.assertIsNone(fixture.coordinator._grant_inflight)
            self.assertIsNone(fixture.coordinator._releasing)
            self.assertEqual(
                fixture.coordinator.status(old_client)["self"]["state"], "none"
            )
            decision = fixture.coordinator.authorize(
                old_client, "lease-1-token", "dayz_test_run"
            )
            self.assertFalse(decision.allowed)
            self.assertIn(decision.error, {"lease_invalid", "lease_required"})
            released = fixture.coordinator.release(old_client, "lease-1-token")
            self.assertIn(released[0], {403, 409})
            self.assertEqual(released[1].get("error"), "lease_invalid")
            self.assertNotIn("secret-token", repr(fixture.durable()))

    def test_a_run_that_appears_before_the_repair_aborts_it(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            calls = {"n": 0}

            def appear(lifecycle: FakeLifecycle) -> None:
                calls["n"] += 1
                if calls["n"] >= 3:  # después del veredicto y del primer check
                    assert fixture.lifecycle.manifest is not None
                    fixture.lifecycle.manifest.runs = [
                        _Run("run-late", "session-faulted", "RUNNING")
                    ]
                    lifecycle.box = {
                        "occupied": True,
                        "runs": [{"run_id": "run-late"}],
                        "foreign": [],
                        "scan_known": True,
                        "port_scan_known": True,
                    }

            fixture.lifecycle.on_occupancy = appear
            result = fixture.repair()

            self.assertFalse(result["repaired"])
            marker = fixture.store.load_with_sha()[0]
            self.assertIsNotNone(marker)
            self.assertEqual(marker["state"], "repairing")
            status = fixture.coordinator.status(_identity("anyone"))
            self.assertIsNotNone(status["audit_fault"])
            self.assertFalse(status["claimable"])
            self.assertNotIn("coordination_audit_repaired", fixture.writer.names())

            # Sin run y con la caja vacía, el siguiente tick reanuda y repara.
            assert fixture.lifecycle.manifest is not None
            fixture.lifecycle.manifest.runs = []
            fixture.lifecycle.box = _empty_box()
            fixture.lifecycle.on_occupancy = None
            self.assertTrue(fixture.repair()["repaired"])
            self.assertTrue(fixture.coordinator.status(_identity("anyone"))["claimable"])

    def test_a_revision_that_moves_before_the_finalize_aborts_without_a_ghost(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))

            def bump(event_id: str, _event: dict[str, object]) -> None:
                # Cambia entre la comprobación y el finalize: ya escribió la
                # evidencia, pero todavía no el snapshot.
                if event_id == f"{FAULT_ID}:auto":
                    fixture.coordinator._revision += 1  # type: ignore[attr-defined]

            fixture.writer.on_write = bump
            result = fixture.repair()

            self.assertFalse(result["repaired"])
            self.assertEqual(result["reason"], "snapshot_revision_mismatch")
            status = fixture.coordinator.status(_identity("anyone"))
            self.assertIsNotNone(status["audit_fault"])
            self.assertFalse(status["claimable"])
            self.assertIsNone(fixture.coordinator._active)

            # Reencuadrado en `fault` y con el snapshot al día, el tick
            # siguiente sí repara: nada queda esperando a un humano.
            self.assertEqual(fixture.store.load_with_sha()[0]["state"], "fault")
            self.assertTrue(fixture.repair()["repaired"])
            self.assertTrue(fixture.coordinator.status(_identity("anyone"))["claimable"])

    def test_a_daemon_that_dies_mid_repair_resumes_from_repairing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.writer.fail_on = {f"{FAULT_ID}:repaired"}

            crashed = fixture.repair()

            self.assertFalse(crashed.get("repaired", False))
            marker = fixture.store.load_with_sha()[0]
            self.assertIsNotNone(marker)
            self.assertEqual(marker["state"], "repairing")
            self.assertIn(marker["repair_phase"], {"compensation", "repair_event"})
            status = fixture.coordinator.status(_identity("anyone"))
            self.assertFalse(status["claimable"])

            # El siguiente tick reanuda el mismo camino: sin duplicar eventos
            # y sin dejar lease ni fault.
            resumed = fixture.repair()
            self.assertTrue(resumed["repaired"], resumed)
            self.assertEqual(fixture.store.load_with_sha(), (None, None))
            self.assertEqual(len(fixture.writer.by_name("session_grant_revoked")), 1)
            self.assertEqual(
                len(fixture.writer.by_name("coordination_audit_auto_repair")), 1
            )
            self.assertEqual(
                len(fixture.writer.by_name("coordination_audit_repaired")), 1
            )
            self.assertTrue(fixture.coordinator.status(_identity("anyone"))["claimable"])


class SessionStatusNextStepTests(unittest.IsolatedAsyncioTestCase):
    """Parte c: `session_status` dice qué hacer con un audit_fault."""

    def _payload(
        self,
        *,
        verdict: dict[str, object] | None,
        fault: bool = True,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "owner": None,
            "queue": [],
            "self": {"state": "none", "position": None},
            "claimable": False,
            "audit_fault": (
                {
                    "fault_id": FAULT_ID,
                    "operation": "grant",
                    "state": "fault",
                    "phase": "audit_failed",
                }
                if fault
                else None
            ),
            "lifecycle_recovery_fault": None,
            "operation_tombstones": {
                "count": 0,
                "capacity": 4096,
                "saturated": False,
            },
            "cleanup_degraded": [],
            "daemon_generation": "gen-a",
            "pending_commands": 0,
            "box": _empty_box(),
        }
        if verdict is not None:
            payload["audit_fault_auto_repair"] = verdict
        return payload

    async def _status(self, payload: dict[str, object]) -> dict:
        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            auto_spawn_daemon=False,
            log_sink=lambda _message: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _built = server.build_app(config)
        with patch.object(
            runtime, "session_status", new=AsyncMock(return_value=payload)
        ):
            return _content_json(await app.call_tool("session_status", {}))

    async def test_next_step_says_it_repairs_itself_soon(self) -> None:
        payload = self._payload(
            verdict={
                "eligible": False,
                "reason": "ttl_not_elapsed",
                "in_s": 30,
                "fault_id": FAULT_ID,
                "conditions": [],
            }
        )
        result = await self._status(payload)
        self.assertIn("repaired by itself in 30 s", result["next_step"])
        self.assertNotIn("python -m dayz_mcp.admin_cli", result["next_step"])

    async def test_next_step_says_it_is_repaired_on_the_next_tick(self) -> None:
        payload = self._payload(
            verdict={
                "eligible": True,
                "reason": "eligible",
                "in_s": 0,
                "fault_id": FAULT_ID,
                "conditions": ["operation_grant"],
            }
        )
        result = await self._status(payload)
        self.assertIn("next daemon tick", result["next_step"])
        self.assertNotIn("python -m dayz_mcp.admin_cli", result["next_step"])

    async def test_next_step_names_the_exact_admin_cli_command(self) -> None:
        payload = self._payload(
            verdict={
                "eligible": False,
                "reason": "box_occupied",
                "in_s": None,
                "fault_id": FAULT_ID,
                "conditions": [],
            }
        )
        result = await self._status(payload)
        self.assertIn(
            "python -m dayz_mcp.admin_cli --daemon-policy normal audit-repair",
            result["next_step"],
        )
        self.assertIn(f"REPAIR {FAULT_ID}", result["next_step"])
        self.assertIn("interactive", result["next_step"])

    async def test_without_a_verdict_it_names_the_manual_command(self) -> None:
        result = await self._status(self._payload(verdict=None))
        self.assertIn("admin_cli", result["next_step"])

    async def test_no_fault_keeps_the_plain_next_step(self) -> None:
        result = await self._status(self._payload(verdict=None, fault=False))
        self.assertNotIn("admin_cli", result.get("next_step") or "")


class ClientCoordinationChangedRetryTests(unittest.IsolatedAsyncioTestCase):
    """d364 cliente: un único reintento, y solo para coordination_changed."""

    def runtime(self) -> server.ClientRuntime:
        return _fixture_client_runtime(
            ServerConfig(
                mode="client",
                key="k",
                port=12345,
                client_platform="codex",
                auto_spawn_daemon=False,
                log_sink=lambda _message: None,
            )
        )

    def _request(self, waits: list[object], seen: dict[str, object]):
        def request(path, payload, _timeout_s):
            if path == "/session/enqueue":
                seen["enqueue"] = payload["operation_id"]
                return {
                    "status": "queued",
                    "ticket": "ticket-a",
                    "position": 1,
                    "operation_id": payload["operation_id"],
                }
            if path == "/session/wait":
                seen["waits"] = int(seen.get("waits", 0)) + 1
                next_item = waits.pop(0)
                if isinstance(next_item, Exception):
                    raise next_item
                response = dict(next_item)  # type: ignore[arg-type]
                response.setdefault("ticket", "ticket-a")
                response.setdefault("operation_id", seen["enqueue"])
                return response
            if path == "/session/cancel-operation":
                seen["cancel"] = payload["operation_id"]
                return {
                    "cancelled": True,
                    "operation_id": payload["operation_id"],
                }
            raise AssertionError(path)

        return request

    @staticmethod
    def _conflict() -> control_client.ControlClientError:
        return control_client.ControlClientError(
            "coordination_changed", request_stage="post_request", http_bytes_sent=1
        )

    async def test_one_409_then_a_grant_is_a_success(self) -> None:
        runtime = self.runtime()
        seen: dict[str, object] = {}
        waits: list[object] = [
            self._conflict(),
            {"status": "active", "lease_token": "token-a", "lease_id": "lease-a"},
        ]
        runtime._control._request_once = self._request(waits, seen)  # type: ignore[method-assign]

        result = await runtime._control.session_acquire_wait("build", 2.0)

        self.assertEqual(result["status"], "active")
        self.assertEqual(seen["waits"], 2)
        self.assertNotIn("cancel", seen)

    async def test_two_409s_fail_without_a_third_attempt_and_cancel(self) -> None:
        runtime = self.runtime()
        seen: dict[str, object] = {}
        waits: list[object] = [self._conflict(), self._conflict()]
        runtime._control._request_once = self._request(waits, seen)  # type: ignore[method-assign]

        with self.assertRaises(control_client.ControlClientError) as caught:
            await runtime._control.session_acquire_wait("build", 2.0)

        self.assertEqual(caught.exception.code, "coordination_changed")
        self.assertEqual(seen["waits"], 2)
        self.assertEqual(seen["cancel"], seen["enqueue"])
        self.assertIsNone(runtime.active_ticket)
        self.assertIsNone(runtime.active_operation_id)

    async def test_other_codes_are_not_retried(self) -> None:
        runtime = self.runtime()
        seen: dict[str, object] = {}
        waits: list[object] = [
            control_client.ControlClientError(
                "session_wait_timeout",
                request_stage="post_request",
                http_bytes_sent=1,
            )
        ]
        runtime._control._request_once = self._request(waits, seen)  # type: ignore[method-assign]

        with self.assertRaises(control_client.ControlClientError):
            await runtime._control.session_acquire_wait("build", 2.0)

        self.assertEqual(seen["waits"], 1)


class ClientReattachToDeadRunTests(unittest.TestCase):
    """Parte a: un `mode=client` sobre un run muerto rechaza limpio, sin fault.

    `dayz_test_readiness` resuelve el run contra el estado del broker y, si no
    está `RUNNING`, contesta `readiness_run_not_running`; no toca la
    coordinación. Y el note del reaper por la sesión de ese run no deja un
    `audit_fault`: la caja sigue reclamable.
    """

    def test_the_readiness_check_refuses_a_dead_run_by_name(self) -> None:
        from dayz_mcp import dayz_test_readiness

        dead = {
            "runs": [
                {
                    "run_id": "run-dead",
                    "state": "EXITED",
                    "processes": [{"role": "server", "pid": 4242}],
                }
            ]
        }
        pid, error = dayz_test_readiness._server_pid(dead, "run-dead")
        self.assertIsNone(pid)
        self.assertEqual(error, "readiness_run_not_running")
        # An absent row is the same clean refusal, not an exception.
        self.assertEqual(
            dayz_test_readiness._server_pid({"runs": []}, "run-dead"),
            (None, "readiness_run_not_running"),
        )

    def test_the_reap_of_a_dead_run_leaves_no_audit_fault(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            # Una caja sana, sin ningún fault de por medio.
            clean = SessionCoordinator(
                token_fn=lambda: "secret-token",
                id_fn=lambda: "lease-1",
                daemon_generation="gen-a",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=snapshots.write_coordination,
            )
            granted = clean.acquire(_identity("client"), "drive", "op")
            self.assertEqual((granted[0], granted[1].get("status")), (200, "active"))
            self.assertEqual(
                clean.release(_identity("client"), granted[1]["lease_token"])[0], 200
            )
            with clean._condition:
                self.assertTrue(
                    clean._condition.wait_for(
                        lambda: clean._wal_marker is None, timeout=5.0
                    )
                )

            # El run de esa sesión murió: el reaper lo anota.
            clean.note_run_reaped("session-client", expire=False)

            status = clean.status(_identity("client"))
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertIsNone(clean._active)
            self.assertIsNone(store.load_with_sha()[0])


class SessionStatusHttpTests(unittest.TestCase):
    """El handler de /session/status publica el veredicto (partes b y c)."""

    def test_the_faulted_status_carries_the_auto_repair_verdict(self) -> None:
        from tests.session_http_helpers import _http

        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            snapshots.write_coordination(
                {"revision": 0, "active": None, "releasing": None, "queue": []}
            )
            marker = _grant_fault_marker()
            store.materialize_fault(marker)
            coordinator = SessionCoordinator(
                token_fn=lambda: "secret-token",
                id_fn=lambda: "lease-1",
                daemon_generation="gen-a",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _event: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=snapshots.write_coordination,
                recovered_audit_fault=marker,
            )
            coordinator._box_root = paths.root / "box"  # type: ignore[attr-defined]
            state = loopback.ServerState("key")
            state.coordination = coordinator
            state.coordination_store = snapshots
            state.coordination_fault_store = store
            state.audit_writer = FakeAuditWriter()
            state.lifecycle = FakeLifecycle()
            state.daemon_generation = "gen-a"
            httpd = loopback.create_http_server(
                0, state, log_sink=lambda _message: None, reclaim_orphans=False
            )
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.01},
                daemon=True,
            )
            thread.start()
            try:
                host, port = httpd.server_address
                status, body = _http(
                    f"http://{host}:{port}",
                    "POST",
                    "/session/status",
                    "key",
                    {
                        "identity": {
                            "platform": "codex",
                            "pid": 11,
                            "ppid": 1,
                            "started_at_utc": "2026-07-14T10:00:00Z",
                            "session_id": "A",
                            "task_label": "test",
                        }
                    },
                )
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(2.0)

            self.assertEqual(status, 200)
            self.assertEqual(body["audit_fault"]["fault_id"], FAULT_ID)
            verdict = body["audit_fault_auto_repair"]
            self.assertEqual(verdict["fault_id"], FAULT_ID)
            self.assertTrue(verdict["eligible"], verdict)
            self.assertEqual(verdict["in_s"], 0)
            self.assertFalse(body["claimable"])


class ReaperTickTests(unittest.TestCase):
    """El disparador es el tick que ya existe: no se añade ningún hilo."""

    def test_the_reaper_calls_the_auto_repair_tick_and_survives_its_failure(
        self,
    ) -> None:
        calls: list[int] = []

        class Lifecycle:
            def __init__(self) -> None:
                self.reaps = 0

            def reap_dead_runs(self) -> list[str]:
                self.reaps += 1
                return []

        lifecycle = Lifecycle()
        stop = threading.Event()

        def tick() -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("repair tick failed")
            stop.set()

        thread = daemon.install_run_reaper(
            lifecycle,  # type: ignore[arg-type]
            interval_s=0.001,
            stop=stop,
            on_tick=tick,
        )
        thread.join(5.0)

        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(calls), 2)
        self.assertGreaterEqual(lifecycle.reaps, 2)


class RoundTwoToctouTests(unittest.TestCase):
    """P1-1: nada cambia entre el último veredicto y la mutación.

    Cuatro vectores del repro_2 (claim externo, DayZ ajeno, run vivo, comando
    pendiente) inyectados justo después del evento `:repaired`, que es donde el
    camino automático dejaba de mirar. Y el caché de 1,5 s del repro_5.
    """

    def test_p1_1_a_shared_box_claim_that_appears_late_aborts_the_repair(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.writer.on_write = lambda event_id, _stored: (
                fixture.claim_box() if event_id == f"{FAULT_ID}:repaired" else None
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "box_claimed")
            self.assertIsNotNone(fixture.coordinator.snapshot_payload()["audit_fault"])
            # La caja sigue cerrada: un segundo cliente no puede llevarse nada.
            acquired = fixture.coordinator.acquire(
                _identity("second", "session-second"), "steal box", "op-2"
            )
            self.assertNotEqual(
                (acquired[0], acquired[1].get("status")), (200, "active")
            )

    def test_p1_1_a_foreign_dayz_that_appears_late_aborts_the_repair(self) -> None:
        def inject() -> None:
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [],
                "foreign": [{"pid": 9999}],
                "ports_in_use": [2302],
                "queue": [],
                "scan_known": True,
                "port_scan_known": True,
            }

        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.writer.on_write = lambda event_id, _stored: (
                inject() if event_id == f"{FAULT_ID}:repaired" else None
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "box_occupied")
            self.assertIsNotNone(fixture.coordinator.snapshot_payload()["audit_fault"])

    def test_p1_1_a_live_run_that_appears_late_aborts_the_repair(self) -> None:
        def inject() -> None:
            assert fixture.lifecycle.manifest is not None
            fixture.lifecycle.manifest.runs.append(
                _Run("run-late", "session-faulted", "RUNNING")
            )
            fixture.lifecycle.box = {
                "occupied": True,
                "runs": [{"run_id": "run-late"}],
                "foreign": [],
                "ports_in_use": [],
                "queue": [],
                "scan_known": True,
                "port_scan_known": True,
            }

        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.writer.on_write = lambda event_id, _stored: (
                inject() if event_id == f"{FAULT_ID}:repaired" else None
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "session_run_alive")
            self.assertIsNotNone(fixture.coordinator.snapshot_payload()["audit_fault"])

    def test_p1_1_a_pending_command_that_appears_late_aborts_the_repair(self) -> None:
        pending = {"n": 0}

        def inject() -> None:
            pending["n"] = 1

        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.state.pending_for_owner = (  # type: ignore[method-assign]
                lambda session_id: pending["n"] if session_id == "session-faulted" else 0
            )
            fixture.writer.on_write = lambda event_id, _stored: (
                inject() if event_id == f"{FAULT_ID}:repaired" else None
            )
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "pending_commands")
            self.assertIsNotNone(fixture.coordinator.snapshot_payload()["audit_fault"])

    def test_p1_1_the_box_cache_cannot_hide_a_foreign_dayz(self) -> None:
        """repro_5: `now is None` devuelve caché; la reparación debe leer fresco."""

        caching = FakeLifecycle()
        caching.cached = _empty_box()  # type: ignore[attr-defined]
        caching.box = {
            "occupied": True,
            "runs": [],
            "foreign": [{"pid": 4242, "name": "DayZDiag_x64.exe"}],
            "ports_in_use": [],
            "queue": [],
            "scan_known": True,
            "port_scan_known": True,
        }
        fresh_calls: list[float] = []

        def occupancy(*, now: float | None = None) -> dict[str, object]:
            if now is not None:
                fresh_calls.append(float(now))
                return dict(caching.box)
            # El caché de 1,5 s: una lectura sin `now` sirve el resultado viejo.
            return dict(caching.cached)

        caching.box_occupancy = occupancy  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.state.lifecycle = caching
            fixture.lifecycle = caching
            early = fixture.verdict(now_utc="2026-07-22T00:01:00Z")
            self.assertEqual(early["reason"], "ttl_not_elapsed")
            result = fixture.repair()

            self.assertFalse(result["repaired"], result)
            self.assertEqual(result["reason"], "box_occupied")
            self.assertTrue(fresh_calls, "la reparación no leyó la caja sin caché")
            self.assertIsNotNone(fixture.coordinator.snapshot_payload()["audit_fault"])


class RoundTwoSyntheticFaultTests(unittest.TestCase):
    """P1-2: solo se repara sola una lista blanca de un grant real."""

    def test_p1_2_a_synthetic_snapshot_fault_is_never_repaired(self) -> None:
        marker = _grant_fault_marker(
            fault_id="synthetic-snapshot_failed-gen-a",
            failure="snapshot_failed",
            lease_id="unknown",
            session="daemon",
            reason="startup_recovery",
        )
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root), marker=marker)
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"], verdict)
            self.assertEqual(verdict["reason"], "synthetic_fault")
            result = fixture.repair()
            self.assertFalse(result["repaired"], result)
            self.assertIsNotNone(fixture.coordinator.snapshot_payload()["audit_fault"])

    def test_p1_2_a_recovered_missing_marker_fault_is_not_repaired(self) -> None:
        marker = dict(
            _grant_fault_marker(),
            failure="fault_marker_missing",
            phase="audit_failed",
        )
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root), marker=marker)
            verdict = fixture.verdict()
            self.assertFalse(verdict["eligible"], verdict)
            self.assertEqual(verdict["reason"], "failure_not_allowlisted")
            self.assertFalse(fixture.repair()["repaired"])

    def test_p1_2_an_unknown_lease_or_daemon_session_is_not_repaired(self) -> None:
        for marker in (
            _grant_fault_marker(lease_id="unknown"),
            _grant_fault_marker(session="daemon"),
        ):
            with self.subTest(marker=marker["lease_id"], session=marker["client"]["session"]):
                with tempfile.TemporaryDirectory() as root:
                    fixture = DaemonFixture(Path(root), marker=marker)
                    verdict = fixture.verdict()
                    self.assertFalse(verdict["eligible"], verdict)
                    self.assertEqual(verdict["reason"], "identity_not_real")
                    self.assertFalse(fixture.repair()["repaired"])


class RoundTwoHotFaultTests(unittest.TestCase):
    """P1-3: el fault latcheado en caliente se pone al día y se repara."""

    def _hot_fault(
        self, root: Path, *, through: str
    ) -> tuple[SessionCoordinator, loopback.ServerState, CoordinationFaultStore]:
        paths = _paths(root)
        paths.audit_dir.mkdir(parents=True, exist_ok=True)
        store = CoordinationFaultStore(paths)
        snapshots = CoordinationSnapshotStore(paths, "gen-live")
        writer = __import__(
            "dayz_mcp.runtime_state", fromlist=["JsonlAuditWriter"]
        ).JsonlAuditWriter(paths, "gen-live", utc_now_fn=lambda: ELIGIBLE_AT)
        fail = {"armed": False}

        def audit(event: dict[str, object]) -> bool:
            if fail["armed"] and event.get("event") == "session_granted":
                fail["armed"] = False
                return False
            return writer.write(event)

        coordinator = SessionCoordinator(
            token_fn=lambda: "secret-token",
            id_fn=lambda: "lease-1",
            fault_id_fn=lambda: "fault-hot-1",
            daemon_generation="gen-live",
            utc_now_fn=lambda: ARMED_AT,
            audit=audit,
            cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
            attached_run_probe=lambda _s, _l: False,
            fault_arm=store.arm,
            fault_transition=store.transition,
            fault_clear=store.clear,
            persist_snapshot=snapshots.ensure_coordination,
        )
        coordinator._box_root = root / "box"  # type: ignore[attr-defined]

        if through == "acquire":
            fail["armed"] = True
            status, payload = coordinator.acquire(_identity("a"), "run", "op-1")
            self.assertEqual((status, payload.get("error")), (503, "audit_failed"))
        else:
            assert through == "wait"
            owner, waiter = _identity("owner"), _identity("waiter")
            status, granted = coordinator.acquire(owner, "drive", "op-owner")
            self.assertEqual((status, granted.get("status")), (200, "active"))
            status, queued = coordinator.enqueue(waiter, "camera", "op-waiter")
            self.assertEqual(status, 202)
            self.assertEqual(
                coordinator.release(owner, granted["lease_token"])[0], 200
            )
            with coordinator._condition:
                self.assertTrue(
                    coordinator._condition.wait_for(
                        lambda: coordinator._wal_marker is None, timeout=5.0
                    )
                )
            fail["armed"] = True
            status, payload = coordinator.wait(waiter, queued["ticket"], 0.0)
            self.assertEqual(status, 503, payload)

        self.assertIsNotNone(coordinator.snapshot_payload()["audit_fault"])
        self.assertIsNotNone(coordinator._wal_marker)
        # El reaper retira un run muerto durante los 150 s: un bump ajeno.
        coordinator.note_run_reaped("session-prev", expire=False)

        state = loopback.ServerState("key")
        state.coordination = coordinator
        state.coordination_store = snapshots
        state.coordination_fault_store = store
        state.audit_writer = writer
        state.lifecycle = FakeLifecycle()
        state.daemon_generation = "gen-live"
        return coordinator, state, store

    def test_p1_3_a_hot_acquire_fault_is_caught_up_and_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            coordinator, state, store = self._hot_fault(
                Path(root), through="acquire"
            )
            result = coordination_auto_repair.maybe_repair(
                state, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(result["repaired"], result)
            status = coordinator.snapshot_payload()
            self.assertIsNone(status["audit_fault"])
            self.assertTrue(status["claimable"])
            self.assertIsNone(store.load_with_sha()[0])

    def test_p1_3_a_hot_wait_fault_with_a_reap_is_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            coordinator, state, _store = self._hot_fault(Path(root), through="wait")
            result = coordination_auto_repair.maybe_repair(
                state, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(result["repaired"], result)
            self.assertIsNone(coordinator.snapshot_payload()["audit_fault"])
            self.assertTrue(coordinator.snapshot_payload()["claimable"])

    def test_p1_3_a_transient_persist_failure_does_not_stick_forever(self) -> None:
        after_ttl = ELIGIBLE_AT
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            snapshots.write_coordination(
                {"revision": 0, "active": None, "releasing": None, "queue": []}
            )
            marker = _grant_fault_marker()
            store.materialize_fault(marker)
            writer = __import__(
                "dayz_mcp.runtime_state", fromlist=["JsonlAuditWriter"]
            ).JsonlAuditWriter(paths, "gen-a", utc_now_fn=lambda: after_ttl)
            fail_once = {"armed": True}

            def flaky(payload: dict[str, object]) -> bool:
                if fail_once["armed"]:
                    fail_once["armed"] = False
                    return False
                return snapshots.ensure_coordination(payload)

            coordinator = SessionCoordinator(
                token_fn=lambda: "tok",
                id_fn=lambda: "lease-1",
                daemon_generation="gen-a",
                utc_now_fn=lambda: after_ttl,
                audit=writer.write,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=flaky,
                recovered_audit_fault=marker,
            )
            coordinator._box_root = Path(root) / "box"  # type: ignore[attr-defined]
            state = loopback.ServerState("key")
            state.coordination = coordinator
            state.coordination_store = snapshots
            state.coordination_fault_store = store
            state.audit_writer = writer
            state.lifecycle = FakeLifecycle()
            state.daemon_generation = "gen-a"

            first = coordination_auto_repair.maybe_repair(state, now_utc=after_ttl)
            self.assertFalse(first["repaired"], first)
            second = coordination_auto_repair.maybe_repair(state, now_utc=after_ttl)
            self.assertTrue(second["repaired"], second)
            self.assertIsNone(store.load_with_sha()[0])


class RoundTwoCrashRepairedTests(unittest.TestCase):
    """P1-4: el core de `:auto` no depende de un campo que la recuperación muta."""

    def test_p1_4_the_auto_evidence_has_no_mutable_failure_field(self) -> None:
        marker = _grant_fault_marker(failure="repair_failed")
        evidence = loopback._previous_fault_evidence(marker)
        self.assertNotIn("failure", evidence)
        self.assertEqual(evidence["fault_id"], FAULT_ID)
        self.assertEqual(evidence["lease_id"], "lease-1")

    def test_p1_4_a_crash_in_repaired_does_not_conflict_forever(self) -> None:
        from dayz_mcp.runtime_state import JsonlAuditWriter, recover_coordination_startup

        fault_id = "fault-crash-repaired-1"
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-1")
            snapshots.write_coordination(
                {"revision": 0, "active": None, "releasing": None, "queue": []}
            )
            marker = _grant_fault_marker(fault_id=fault_id)
            store.materialize_fault(marker)
            writer = JsonlAuditWriter(paths, "gen-1", utc_now_fn=lambda: ELIGIBLE_AT)

            class Crash(BaseException):
                pass

            def crash_on_persist(_payload: dict[str, object]) -> bool:
                raise Crash("killed right after state=repaired")

            coordinator = SessionCoordinator(
                token_fn=lambda: "tok-1",
                id_fn=lambda: "lease-1",
                daemon_generation="gen-1",
                utc_now_fn=lambda: ELIGIBLE_AT,
                audit=writer.write,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=store.transition,
                fault_clear=store.clear,
                persist_snapshot=crash_on_persist,
                recovered_audit_fault=marker,
            )
            coordinator._box_root = paths.root / "box"  # type: ignore[attr-defined]
            state = loopback.ServerState("key")
            state.coordination = coordinator
            state.coordination_store = snapshots
            state.coordination_fault_store = store
            state.audit_writer = writer
            state.lifecycle = FakeLifecycle()
            state.daemon_generation = "gen-1"
            with self.assertRaises(Crash):
                coordination_auto_repair.maybe_repair(state, now_utc=ELIGIBLE_AT)

            store2 = CoordinationFaultStore(paths)
            snapshots2 = CoordinationSnapshotStore(paths, "gen-2")
            writer2 = JsonlAuditWriter(paths, "gen-2", utc_now_fn=lambda: ELIGIBLE_AT)
            recovery = recover_coordination_startup(
                paths, store2, "gen-2", utc_now_fn=lambda: ELIGIBLE_AT
            )
            snapshots2.consume_previous_generation(
                "gen-2", previous_snapshot=recovery.snapshot
            )
            coordinator2 = SessionCoordinator(
                token_fn=lambda: "tok-2",
                id_fn=lambda: "lease-2",
                daemon_generation="gen-2",
                utc_now_fn=lambda: ELIGIBLE_AT,
                audit=writer2.write,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store2.arm,
                fault_transition=store2.transition,
                fault_clear=store2.clear,
                persist_snapshot=snapshots2.ensure_coordination,
                recovered_audit_fault=recovery.audit_fault,
            )
            coordinator2._box_root = paths.root / "box"  # type: ignore[attr-defined]
            state2 = loopback.ServerState("key")
            state2.coordination = coordinator2
            state2.coordination_store = snapshots2
            state2.coordination_fault_store = store2
            state2.audit_writer = writer2
            state2.lifecycle = FakeLifecycle()
            state2.daemon_generation = "gen-2"

            # P1-2: el arranque deja el marcador en una fase reanudable, con
            # su failure original (`audit_failed`), no en el callejón sin
            # salida `repair_failed`.
            recovered_marker = store2.load_with_sha()[0]
            self.assertIsNotNone(recovered_marker)
            assert recovered_marker is not None
            self.assertEqual(recovered_marker["state"], "fault")
            self.assertEqual(recovered_marker["phase"], "repaired_unpersisted")
            self.assertEqual(recovered_marker["failure"], "audit_failed")
            # El core del evento `:auto` no incluye `failure` (ni `operation`
            # en un grant): escribir la evidencia del marcador recuperado no
            # puede colisionar.
            writer2.write_once(
                f"{fault_id}:auto",
                {
                    "event": "coordination_audit_auto_repair",
                    "reason": "auto_audit_repair",
                    "duration_s": 0.0,
                    "decision": "eligible",
                    "fault_id": fault_id,
                    "actor": "auto",
                    "conditions": list(coordination_auto_repair.CONDITIONS),
                    "previous_fault": loopback._previous_fault_evidence(
                        recovered_marker
                    ),
                },
            )

            # Y el tick reanuda la reparación: vuelve a comprobar las
            # precondiciones, reescribe las filas idempotentes y finaliza.
            result = coordination_auto_repair.maybe_repair(
                state2, now_utc=ELIGIBLE_AT
            )
            self.assertTrue(result["repaired"], result)
            self.assertEqual(store2.load_with_sha(), (None, None))


class RoundTwoRaceAndOrderTests(unittest.TestCase):
    """P2-1 (lock + CAS propio) y P2-2 (bloqueos permanentes antes del TTL)."""

    def test_p2_1_rearm_only_cas_against_its_own_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            marker, sha = fixture.store.load_with_sha()
            assert isinstance(sha, str)
            repairing_sha = fixture.store.transition(
                FAULT_ID,
                sha,
                state="repairing",
                phase="repairing",
                repair_phase="compensation",
                expected_snapshot_revision=1,
            )
            repaired_sha = fixture.store.transition(
                FAULT_ID,
                repairing_sha,
                state="repaired",
                phase="repaired",
                repair_phase="repair_event",
                expected_snapshot_revision=1,
            )

            # Sin su propio SHA no toca nada (fail-closed).
            coordination_auto_repair._rearm_marker(fixture.store, FAULT_ID)
            self.assertEqual(fixture.store.load_with_sha()[0]["state"], "repaired")
            coordination_auto_repair._rearm_marker(
                fixture.store, FAULT_ID, "0" * 64
            )
            self.assertEqual(fixture.store.load_with_sha()[0]["state"], "repaired")

            coordination_auto_repair._rearm_marker(
                fixture.store, FAULT_ID, repaired_sha
            )
            self.assertEqual(fixture.store.load_with_sha()[0]["state"], "fault")

    def test_p2_1_the_repair_path_is_serialized_by_a_dedicated_lock(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            state = fixture.state
            lock = getattr(state, "_repair_lock", None)
            self.assertIsNotNone(lock, "ServerState necesita un lock de reparación")
            results: list[object] = []

            def run() -> None:
                results.append(
                    loopback._repair_coordination_audit_fault(state, FAULT_ID)
                )

            with lock:
                thread = threading.Thread(target=run)
                thread.start()
                time.sleep(0.15)
                self.assertEqual(results, [], "la reparación no esperó al lock")
            thread.join(5.0)
            self.assertTrue(results)
            self.assertEqual(results[0][0], 200, results)

    def test_p2_2_a_permanent_blocker_is_reported_before_the_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.coordinator._handoff_pending = True  # type: ignore[attr-defined]
            early = fixture.verdict(now_utc="2026-07-22T00:00:10Z")
            self.assertFalse(early["eligible"], early)
            self.assertEqual(early["reason"], "handoff_pending")
            step = server._audit_fault_next_step(
                {
                    "audit_fault": {"fault_id": FAULT_ID, "operation": "grant"},
                    "audit_fault_auto_repair": early,
                }
            )
            self.assertIn("admin_cli", step or "")
            self.assertNotIn("by itself", step or "")

    def test_p2_2_a_snapshot_ahead_is_reported_before_the_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fixture = DaemonFixture(Path(root))
            fixture.coordinator._revision = 5  # type: ignore[attr-defined]
            early = fixture.verdict(now_utc="2026-07-22T00:00:10Z")
            self.assertFalse(early["eligible"], early)
            self.assertEqual(early["reason"], "snapshot_revision_mismatch")


class RoundTwoCompensationFenceTests(unittest.TestCase):
    """P3-1: el finish de una compensación detecta un cambio real de estado."""

    @staticmethod
    def _ident(name: str) -> ClientIdentity:
        return ClientIdentity.from_payload(
            {
                "platform": "codex",
                "pid": 100 + len(name),
                "ppid": 10,
                "started_at_utc": "2026-07-14T20:00:00Z",
                "session_id": f"session-{name}",
                "task_label": name,
            }
        )

    def _run_case(self, case: str) -> dict[str, object]:
        with tempfile.TemporaryDirectory() as root:
            paths = _paths(Path(root))
            paths.audit_dir.mkdir(parents=True)
            store = CoordinationFaultStore(paths)
            snapshots = CoordinationSnapshotStore(paths, "gen-a")
            ids = itertools.count(1)
            fids = itertools.count(1)
            state = {"armed": False, "first_bump": False, "injected": False, "coord": None}
            waiter = self._ident("waiter")
            bg_threads: list[threading.Thread] = []

            def spawn(fn, mutated) -> None:
                thread = threading.Thread(target=fn, daemon=True)
                bg_threads.append(thread)
                thread.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if mutated():
                        break
                    time.sleep(0.005)

            def transition(fid: str, sha: str, **changes: object) -> str:
                coord: SessionCoordinator = state["coord"]  # type: ignore[assignment]
                if (
                    state["armed"]
                    and not state["first_bump"]
                    and changes.get("state") == "completed"
                ):
                    state["first_bump"] = True
                    coord.note_run_reaped("session-owner", expire=False)
                elif (
                    state["first_bump"]
                    and not state["injected"]
                    and changes.get("state") == "completed"
                    and changes.get("phase") == "snapshot_persisted"
                    and changes.get("expected_snapshot_revision") is None
                ):
                    state["injected"] = True
                    result = store.transition(fid, sha, **changes)
                    if case == "cancel":
                        spawn(
                            lambda: coord.cancel_operation(waiter, "op-waiter"),
                            lambda: len(coord._queue) == 0,
                        )
                    else:
                        coord.arm_lifecycle_recovery_fault(
                            {
                                "fault": {"fault_id": "lf-1"},
                                "event": {"state": "armed"},
                            }
                        )
                    return result
                return store.transition(fid, sha, **changes)

            coordinator = SessionCoordinator(
                token_fn=lambda: "secret",
                id_fn=lambda: f"id-{next(ids)}",
                fault_id_fn=lambda: f"fault-{next(fids)}",
                daemon_generation="gen-a",
                utc_now_fn=lambda: ARMED_AT,
                audit=lambda _e: True,
                cleanup=lambda _s, _l, _r, _v: {"cancelled": 0},
                attached_run_probe=lambda _s, _l: False,
                fault_arm=store.arm,
                fault_transition=transition,
                fault_clear=store.clear,
                persist_snapshot=snapshots.ensure_coordination,
            )
            state["coord"] = coordinator

            owner = self._ident("owner")
            granted = coordinator.acquire(owner, "drive", "op-owner")[1]
            queued = coordinator.acquire(waiter, "camera", "op-waiter")[1]
            self.assertEqual(
                coordinator.release(owner, granted["lease_token"])[0], 200
            )
            with coordinator._condition:
                self.assertTrue(
                    coordinator._condition.wait_for(
                        lambda: coordinator._wal_marker is None, timeout=5.0
                    )
                )

            state["armed"] = True
            wait_result = coordinator.wait(waiter, queued["ticket"], 0.0)
            for thread in bg_threads:
                thread.join(timeout=2.0)
            mem = coordinator.snapshot_payload()
            return {
                "injected": state["injected"],
                "wait_status": wait_result[0],
                "marker_on_disk": store.load_with_sha()[0] is not None,
                "mem_claimable": mem["claimable"],
                "mem_fault": (mem["audit_fault"] or {}).get("failure")
                if isinstance(mem["audit_fault"], dict)
                else None,
            }

    def test_p3_1_a_cancel_between_persist_and_clear_is_detected(self) -> None:
        outcome = self._run_case("cancel")
        self.assertTrue(outcome["injected"])
        self.assertEqual(outcome["wait_status"], 503)
        self.assertTrue(outcome["marker_on_disk"])
        self.assertFalse(outcome["mem_claimable"])
        self.assertEqual(outcome["mem_fault"], "coordination_changed")

    def test_p3_1_a_lifecycle_fault_between_persist_and_clear_is_detected(self) -> None:
        outcome = self._run_case("lifecycle")
        self.assertTrue(outcome["injected"])
        self.assertEqual(outcome["wait_status"], 503)
        self.assertTrue(outcome["marker_on_disk"])
        self.assertFalse(outcome["mem_claimable"])
        self.assertEqual(outcome["mem_fault"], "coordination_changed")


class RoundTwoClientRetryTests(unittest.IsolatedAsyncioTestCase):
    """P3-2: un ticket ya consumido no se enmascara con `ticket_invalid`."""

    async def test_p3_2_a_consumed_ticket_raises_the_original_error(self) -> None:
        from tests.client_helpers import _fixture_client_runtime

        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client",
                key="k",
                port=12345,
                client_platform="codex",
                auto_spawn_daemon=False,
                log_sink=lambda _m: None,
            )
        )
        calls: list[str] = []

        def request(path, payload, _timeout_s):
            calls.append(path)
            if path == "/session/enqueue":
                return {
                    "status": "queued",
                    "ticket": "t-1",
                    "position": 1,
                    "operation_id": payload["operation_id"],
                }
            if path == "/session/wait":
                if calls.count("/session/wait") == 1:
                    raise control_client.ControlClientError(
                        "coordination_changed",
                        request_stage="post_request",
                        http_bytes_sent=1,
                    )
                raise control_client.ControlClientError(
                    "ticket_invalid", request_stage="post_request", http_bytes_sent=1
                )
            if path == "/session/cancel-operation":
                return {"cancelled": True, "operation_id": payload["operation_id"]}
            raise AssertionError(path)

        runtime._control._request_once = request  # type: ignore[method-assign]
        with self.assertRaises(control_client.ControlClientError) as raised:
            await runtime._control.session_acquire_wait("work", 2.0)
        self.assertEqual(raised.exception.code, "coordination_changed")
        self.assertEqual(calls.count("/session/wait"), 2)
        self.assertEqual(calls[-1], "/session/cancel-operation")


if __name__ == "__main__":
    unittest.main()
