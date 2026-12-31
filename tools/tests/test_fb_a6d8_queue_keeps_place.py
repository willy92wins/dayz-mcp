"""a6d8: a queued dayz_test_run that only ran out of time keeps its FIFO place.

fb-20261230-104149-a6d8. Before, every exit of dayz_test_run left the FIFO, so
an agent that repeated the call (wait_for_box_s is capped at 600 s, and some
clients cut a tool call sooner) went to the end of the queue each time.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from dayz_mcp import server, shared_box_queue
from dayz_mcp.server import ServerConfig
from tests.client_helpers import _fixture_client_runtime
from tests.mcp_helpers import _content_json
from tests.test_fb_2223_box_queue_offer import (
    _LAUNCH_OK,
    _BoxHarness,
    _config,
    _fast_box_wait,
    _run_row,
    _until,
)

_QUEUED = {
    "project": "ExampleMod",
    "mode": "server",
    "on_busy": "queue",
    "wait_for_box_s": 0.2,
}


def _app(config: ServerConfig, runtime):
    with patch.object(server, "ClientRuntime", return_value=runtime):
        app, _built = server.build_app(config)
    return app


def _tickets(harness: _BoxHarness) -> list[object]:
    """The tickets of the FIFO, head first."""
    document = shared_box_queue._read(
        shared_box_queue.document_path(harness.coordinator._box_io_root())
    )
    assert document is not None, "box queue unreadable"
    return [item.get("ticket") for item in document["entries"]]


class A6d8QueueKeepsPlaceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.config = _config()
        self.runtime_a = _fixture_client_runtime(self.config)
        self.runtime_b = _fixture_client_runtime(self.config)
        self.harness = _BoxHarness(runs=[_run_row()])
        self.harness.bind(self.runtime_a)
        self.harness.bind(self.runtime_b)
        self.app_a = _app(self.config, self.runtime_a)
        self.app_b = _app(self.config, self.runtime_b)
        self.launches: list[str] = []

        async def execute_run(client, **_kwargs: object) -> dict[str, object]:
            self.launches.append(client.identity.session_id)
            return dict(_LAUNCH_OK)

        self.execute_run = execute_run

    async def _time_out_a(self) -> dict[str, object]:
        """A waits behind a busy box until its budget ends."""
        with _fast_box_wait():
            payload = _content_json(
                await self.app_a.call_tool("dayz_test_run", dict(_QUEUED))
            )
        self.assertEqual(payload.get("error_code"), "takeover_required")
        return payload

    async def test_repeated_call_resumes_ahead_of_a_later_waiter(self) -> None:
        payload = await self._time_out_a()
        self.assertEqual(payload.get("box_place_kept_s"), shared_box_queue.WAITING_TTL_S)
        self.assertEqual(self.harness.done, [], "a timed-out queued wait left the FIFO")
        self.assertEqual(len(_tickets(self.harness)), 1)
        kept = _tickets(self.harness)[0]
        with (
            patch.object(
                server.dayz_test_tool,
                "execute_dayz_test_run",
                side_effect=self.execute_run,
            ),
            _fast_box_wait(),
        ):
            # B joins while A is away: behind A's kept place.
            task_b = asyncio.create_task(
                self.app_b.call_tool(
                    "dayz_test_run", dict(_QUEUED, wait_for_box_s=5.0)
                )
            )
            await _until(
                lambda: len(_tickets(self.harness)) == 2,
                message="session B never joined",
            )
            calls_before = len(self.harness.box_calls)
            task_a = asyncio.create_task(
                self.app_a.call_tool(
                    "dayz_test_run", dict(_QUEUED, wait_for_box_s=5.0)
                )
            )
            await _until(
                lambda: any(
                    call.get("wait") and call.get("ticket") == kept
                    for call in self.harness.box_calls[calls_before:]
                ),
                message="the repeated call did not resume its ticket",
            )
            self.assertEqual(_tickets(self.harness)[0], kept)
            self.harness.occupied = False
            self.harness.runs = []
            await asyncio.gather(task_a, task_b)
        self.assertEqual(
            self.launches,
            [self.runtime_a.identity.session_id, self.runtime_b.identity.session_id],
        )
        self.assertEqual(_tickets(self.harness), [])

    async def test_a_call_that_does_not_queue_leaves_the_kept_place(self) -> None:
        await self._time_out_a()
        kept = _tickets(self.harness)[0]
        execute = AsyncMock(side_effect=AssertionError("must not launch"))
        with patch.object(server.dayz_test_tool, "execute_dayz_test_run", execute):
            payload = _content_json(
                await self.app_a.call_tool(
                    "dayz_test_run", {"project": "ExampleMod", "mode": "server"}
                )
            )
        self.assertEqual(payload.get("error_code"), "takeover_required")
        self.assertNotIn("box_place_kept_s", payload)
        self.assertIn(kept, self.harness.done)
        self.assertEqual(_tickets(self.harness), [])

    async def test_another_priority_leaves_the_kept_place_and_joins_anew(self) -> None:
        await self._time_out_a()
        kept = _tickets(self.harness)[0]
        with _fast_box_wait():
            payload = _content_json(
                await self.app_a.call_tool(
                    "dayz_test_run",
                    dict(_QUEUED, priority="high", priority_reason="a6d8 test"),
                )
            )
        self.assertIn(kept, self.harness.done)
        self.assertEqual(payload.get("box_place_kept_s"), shared_box_queue.WAITING_TTL_S)
        tickets = _tickets(self.harness)
        self.assertEqual(len(tickets), 1)
        self.assertNotEqual(tickets[0], kept)

    async def test_a_ticket_the_queue_dropped_joins_at_the_end(self) -> None:
        await self._time_out_a()
        kept = _tickets(self.harness)[0]
        # The queue lost it meanwhile (expired, or swept by leave-session).
        self.harness.coordinator.box_wait_touch(
            self.runtime_a.identity, kept, done=True
        )
        self.assertEqual(_tickets(self.harness), [])
        with _fast_box_wait():
            payload = _content_json(
                await self.app_a.call_tool("dayz_test_run", dict(_QUEUED))
            )
        self.assertEqual(payload.get("error_code"), "takeover_required")
        tickets = _tickets(self.harness)
        self.assertEqual(len(tickets), 1)
        self.assertNotEqual(tickets[0], kept)

    async def test_a_wait_that_sent_a_claim_is_never_kept(self) -> None:
        waited = {"ok": False, "ticket": "ticket-9", "box": {}, "claim_sent": True}

        async def ends_after_claim(*_args, **_kwargs):
            return dict(waited)

        with patch.object(server, "execute_wait_for_box", ends_after_claim):
            payload = _content_json(
                await self.app_a.call_tool("dayz_test_run", dict(_QUEUED))
            )
        self.assertNotIn("box_place_kept_s", payload)
        self.assertIn("ticket-9", self.harness.done)


if __name__ == "__main__":
    unittest.main()
