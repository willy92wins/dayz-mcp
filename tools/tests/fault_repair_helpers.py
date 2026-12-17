"""Shared fakes for the coordination audit-fault repair tests (d364/b01b, d0f4)."""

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
