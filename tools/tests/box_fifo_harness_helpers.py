"""The box FIFO harness of the dayz_test_run queue tests (not a collected module).

Moved out of test_fb_2223_box_queue_offer so test_fb_a6d8_queue_keeps_place
shares it without importing a test module.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from unittest.mock import patch

from dayz_mcp import server
from dayz_mcp.server import ServerConfig
from dayz_mcp.session_coordination import SessionCoordinator

_REAL_EXECUTE_WAIT_FOR_BOX = server.execute_wait_for_box

_LAUNCH_OK = {
    "status": "succeeded",
    "project": "ExampleMod",
    "mode": "server",
    "run_id": "12345678-1234-4234-8234-1234567890ab",
    "phase": "completed",
    "elapsed_s": 0.1,
    "artifacts_paths": [],
    "error_code": None,
    "cleanup_degraded": False,
}

def _run_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "run_id": "runOther01",
        "mod": "@CF",
        "label": "lab",
        "age_s": 12.0,
        "owner_session": "otherSess012",
        "state": "RUNNING",
        "activity_state": "active",
        "last_activity_age_s": 0.0,
    }
    row.update(overrides)
    return row


def _config() -> ServerConfig:
    return ServerConfig(
        mode="client",
        key="k",
        port=12345,
        client_platform="codex",
        log_sink=lambda _message: None,
    )


@contextmanager
def _fast_box_wait():
    async def wrapped(client, wait_s, **kwargs):
        kwargs.setdefault("poll_interval_s", 0.05)
        return await _REAL_EXECUTE_WAIT_FOR_BOX(client, wait_s, **kwargs)

    with patch.object(server, "execute_wait_for_box", wrapped):
        yield


async def _until(predicate, *, timeout_s: float = 2.0, message: str = "condition") -> None:
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


class _BoxHarness:
    """Shared occupancy plus the real request-bound box FIFO."""

    def __init__(
        self, *, occupied: bool = True, runs=None, foreign=None, foreign_ports=None
    ) -> None:
        self.now = 0.0
        self.seq = 0
        self.occupied = occupied
        self.runs = list(runs or [])
        self.foreign = list(foreign or [])
        self.foreign_ports = list(foreign_ports or [])
        self.box_calls: list[dict[str, object]] = []
        self.done: list[object] = []
        self.coordinator = SessionCoordinator(
            time_fn=lambda: self.now,
            id_fn=self._next_id,
            token_fn=lambda: "unused",
        )

    def _next_id(self) -> str:
        self.seq += 1
        return f"ticket-{self.seq}"

    def snapshot(self) -> dict[str, object]:
        claimed = self.coordinator.box_is_claimed()
        occupancy: dict[str, object] = {
            "occupied": bool(self.occupied or claimed),
            "runs": list(self.runs) if self.occupied else [],
            "foreign": list(self.foreign) if self.occupied else [],
            "ports_in_use": [2302] if self.occupied else [],
            "queue": self.coordinator.box_queue_public(),
            "scan_known": True,
            "port_scan_known": True,
            "foreign_ports": list(self.foreign_ports),
        }
        claim = self.coordinator.box_claim_public()
        if claim.get("claimed_s") is not None:
            occupancy["claimed_s"] = claim["claimed_s"]
        return {"box": occupancy}

    def handle_box(self, identity, **kwargs: object) -> dict[str, object]:
        self.box_calls.append(dict(kwargs))
        if kwargs.get("done"):
            self.done.append(kwargs.get("ticket"))
        if not (
            kwargs.get("wait")
            or kwargs.get("done")
            or kwargs.get("claim")
            or kwargs.get("ticket")
        ):
            # Like the daemon's /session/status: without a box flag or a ticket
            # the read reports the box and does not join the FIFO.
            return self.snapshot()
        result = self.coordinator.box_wait_touch(
            identity,
            kwargs.get("ticket"),
            done=bool(kwargs.get("done")),
            claim=bool(kwargs.get("claim")),
        )
        snap = self.snapshot()
        snap["box_ticket"] = result.get("box_ticket")
        if "box_claimed" in result:
            snap["box_claimed"] = result["box_claimed"]
        if result.get("box_wait_error"):
            snap["box_wait_error"] = result["box_wait_error"]
        return snap

    def bind(self, runtime) -> None:
        identity = runtime.identity

        async def session_status() -> dict[str, object]:
            await asyncio.sleep(0)
            return self.snapshot()

        async def session_box_status(**kwargs: object) -> dict[str, object]:
            # The real client suspends in asyncio.to_thread; without a
            # checkpoint here a cancelled CancelScope never re-cancels.
            await asyncio.sleep(0)
            return self.handle_box(identity, **kwargs)

        runtime.session_status = session_status
        runtime.session_box_status = session_box_status

    def public_in_queue(self, session_id: str) -> bool:
        token = session_id[:12]
        return any(
            item.get("session") == token
            for item in self.coordinator.box_queue_public()
        )
