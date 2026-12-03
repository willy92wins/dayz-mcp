"""fb-20261202-151343-64b9: the bridge tools over a run that loads no bridge.

A real daemon over HTTP and the MCP app of a client. No peer of that run will
ever poll, so every tool that needs the bridge answers at once and by name. A
tool that asks what the client's addon announces does not mistake the silence
for an old addon.
"""

from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from dayz_mcp import server
from dayz_mcp.process_lifecycle import RunRecord
from dayz_mcp.server import ServerConfig
from tests._tiers import slow_test
from tests.client_helpers import _fixture_client_runtime
from tests.daemon_helpers import DaemonHttpServer, _attach_fixture_transport, _config
from tests.process_lifecycle_helpers import process

RUN = "33333333-3333-4333-8333-333333333333"
CLIENT_VERBS = {
    "action_use on the hands": ("action_use", {"action": "ActionDrink", "target": "hands"}),
    "action_use on a door": (
        "action_use", {"action": "ActionOpenDoors", "classname": "Land_House", "door_index": 1}
    ),
    "action_use on a component": (
        "action_use",
        {"action": "ActionOpenDoors", "classname": "Land_House", "component_index": 1, "cursor_pos": [1.0, 2.0, 3.0]},
    ),
    "action_use with hold": ("action_use", {"action": "ActionDrink", "target": "hands", "hold": True}),
}
VERBS = {
    **CLIENT_VERBS,
    "action_use on the world": ("action_use", {"action": "ActionOpenDoors", "classname": "Land_House"}),
    "world_spawn": ("world_spawn", {"type": "Barrel_Green", "pos": [1.0, 2.0, 3.0]}),
}


class VerbsTest(unittest.IsolatedAsyncioTestCase):
    def serve(self, *, no_bridge: bool) -> None:
        daemon = DaemonHttpServer(_config(key="ckey"))
        manifest = daemon.state.lifecycle.manifest
        bound = manifest.get("test-run")
        bound.state, bound.processes = "EXITED", []
        manifest.replace(bound)
        if no_bridge:
            manifest.add(
                RunRecord(
                    RUN, "another-session", "another-lease", "RUNNING", "", "@ExampleMod", "", "",
                    [process(9001, "server")], no_bridge=True,
                )
            )
        daemon.start()
        self.addCleanup(daemon.stop)
        config = ServerConfig(
            mode="client", key=daemon.key, port=daemon.port, client_platform="codex", log_sink=lambda _m: None
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            self.app, _built = server.build_app(config)
        _attach_fixture_transport(runtime, daemon)

    async def call(self, name: str, arguments: dict[str, object] | None = None) -> dict[str, object]:
        content = await self.app.call_tool(name, arguments or {})
        structured = content[1] if isinstance(content, tuple) else None
        return structured if isinstance(structured, dict) else json.loads(content[0].text)

    async def refusal(self, name: str, arguments: dict[str, object]) -> str:
        started = time.monotonic()
        with self.assertRaises(Exception) as refused:
            await self.call(name, arguments)
        # No peer is waited for: each of these tools gives the game 8 s or more.
        self.assertLess(time.monotonic() - started, 5.0)
        return str(refused.exception)

    @slow_test
    async def test_a_verb_is_refused_for_its_lease_and_then_for_the_bridge(self) -> None:
        self.serve(no_bridge=True)
        for label, (name, arguments) in VERBS.items():
            with self.subTest(label):
                self.assertIn("lease_required", await self.refusal(name, arguments))
        await self.call("session_ticket", {"op": "open", "purpose": "verbs"})
        for label, (name, arguments) in VERBS.items():
            with self.subTest(label):
                text = await self.refusal(name, arguments)
                self.assertIn("bridge_disabled", text)
                for other in ("not_supported", "timeout", "unknown"):
                    self.assertNotIn(other, text)

    @slow_test
    async def test_with_the_bridge_an_addon_that_does_not_announce_it_is_still_named(self) -> None:
        self.serve(no_bridge=False)
        for label, (name, arguments) in CLIENT_VERBS.items():
            with self.subTest(label):
                self.assertIn("_not_supported", await self.refusal(name, arguments))

    @slow_test
    async def test_a_read_says_it_without_a_lease(self) -> None:
        self.serve(no_bridge=True)
        for name in ("query_all_players", "server_perf"):
            with self.subTest(name):
                answer = await self.call(name)
                self.assertEqual(
                    (answer["ok"], answer["error"], answer["reason"]),
                    (False, "game_not_ready:reason=bridge_disabled", "bridge_disabled"),
                )

    @slow_test
    async def test_waiting_for_players_ends_at_the_first_probe(self) -> None:
        self.serve(no_bridge=True)
        await self.call("session_ticket", {"op": "open", "purpose": "wait"})
        text = await self.refusal("wait_for", {"condition": "players_at_least", "value": 1, "timeout_s": 60.0})
        self.assertIn("game_not_ready:reason=bridge_disabled", text)

    @slow_test
    async def test_the_status_names_it(self) -> None:
        self.serve(no_bridge=True)
        status = await self.call("bridge_status")
        self.assertEqual((status["ready"]["ready"], status["ready"]["reason"]), (False, "bridge_disabled"))
        self.assertEqual(status["error_code"], "bridge_disabled")

    @slow_test
    async def test_without_such_a_run_the_status_has_no_such_key(self) -> None:
        self.serve(no_bridge=False)
        status = await self.call("bridge_status")
        self.assertNotIn("error_code", status)
        self.assertNotIn("no_bridge", status)


if __name__ == "__main__":
    unittest.main()
