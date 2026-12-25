"""#578, the bridge tools over a client run whose server is on another machine.

A real daemon over HTTP and the MCP app of a client. /status publishes
remote_server, so the ready verdict judges only the client, a command for the
server is refused at once with server_remote and its hint, and a server read
answers server_remote instead of waiting for a server that is not here.
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest.mock import patch

from dayz_mcp import core, server
from dayz_mcp.action_cursor import SLOT_NAMES, WIDGET_NAMES
from dayz_mcp.bridge_readiness import EXPECTED_SERVER_ARG_CONTRACT_HASH
from dayz_mcp.instance_fence import BINDING_RETIRED
from dayz_mcp.process_lifecycle import RunRecord
from dayz_mcp.server import ServerConfig
from tests._tiers import slow_test
from tests.client_helpers import _fixture_client_runtime
from tests.daemon_helpers import DaemonHttpServer, _attach_fixture_transport, _config
from tests.fence_helpers import INST_CLIENT
from tests.process_lifecycle_helpers import process

RUN = "33333333-3333-4333-8333-333333333333"
REMOTE_HINT = (
    "The server of this run is on another machine: send this to the dayz-mcp of "
    "that machine. This one drives only the client."
)
CLIENT_READS = {
    "camera_get": {},
    "chat_read": {},
    "gameplay_state": {},
    "input_describe": {"name": "Space"},
    "ui_tree": {},
    "vehicle_telemetry": {},
}
SERVER_VERBS = {
    "world_spawn": ("world_spawn", {"type": "Barrel_Green", "pos": [1.0, 2.0, 3.0]}),
    "notify_players": ("notify_players", {"show_time": 5.0, "title": "hi"}),
}
CLIENT_NOT_READY_REASONS = {
    "binding_not_ready",
    "binding_retired",
    "binding_ambiguous",
    "client_not_polling",
    "legacy_unbound",
    "client_legacy_blocked",
    "version_mismatch",
    "arg_contract_mismatch",
    "capabilities_unknown",
    "client_process_stuck",
    "client_process_gone",
}


def _cursor_body() -> dict[str, object]:
    def ref() -> dict[str, object]:
        return {"present": True, "classname": "Car", "pos": [1.0, 2.0, 3.0], "net_low": 1, "net_high": 2}

    def target() -> dict[str, object]:
        return {
            "present": True,
            "object_ref": ref(),
            "parent_ref": {"present": False},
            "component_index": -1,
            "cursor_pos": [0.0, 1.0, 0.0],
        }

    def slots(*, widget: bool) -> list[dict[str, object]]:
        rows = []
        for name in SLOT_NAMES:
            row: dict[str, object] = {"slot": name, "action_class": "ActionOpen", "count": 1}
            if widget:
                row["input_name"] = name
                row["widget"] = name
            rows.append(row)
        return rows

    widgets = [
        {
            "name": name,
            "exists": True,
            "path": f"ActionTargetsCursorWidget/{name}",
            "widget_type": "ImageWidget",
            "visible": True,
            "visible_hierarchy": True,
            "screen_x": 1.0,
            "screen_y": 2.0,
            "screen_w": 3.0,
            "screen_h": 4.0,
        }
        for name in WIDGET_NAMES
    ]
    return {
        "read_tick": 4,
        "cursor_update_tick": 4,
        "item_description_input": "Protected",
        "manager_target": target(),
        "cursor_target": target(),
        "display_object": ref(),
        "manager_slots": slots(widget=False),
        "cursor_slots": slots(widget=True),
        "widgets": widgets,
    }


class RemoteVerbsTest(unittest.IsolatedAsyncioTestCase):
    def serve(self, *, remote: bool) -> None:
        daemon = DaemonHttpServer(_config(key="ckey"))
        self.daemon = daemon
        manifest = daemon.state.lifecycle.manifest
        bound = manifest.get("test-run")
        bound.state, bound.processes = "EXITED", []
        manifest.replace(bound)
        if remote:
            manifest.add(
                RunRecord(
                    RUN, "another-session", "another-lease", "RUNNING", "", "@ExampleMod", "", "",
                    [process(9001, "client")], remote_server=True,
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

    async def call(self, name: str, arguments: dict[str, object] | None = None) -> object:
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
    async def test_a_client_read_judges_only_the_client(self) -> None:
        self.serve(remote=True)
        for name, arguments in CLIENT_READS.items():
            with self.subTest(name):
                answer = await self.call(name, arguments)
                self.assertIs(answer["ok"], False)
                self.assertIn(answer["reason"], CLIENT_NOT_READY_REASONS)
                token = f"game_not_ready:reason={answer['reason']}"
                if answer["reason"] == "client_process_gone":
                    # A process reason names the hint after the token.
                    self.assertEqual(
                        answer["error"], f"{token}: call dayz_test_stop(run_id={RUN})"
                    )
                else:
                    self.assertEqual(answer["error"], token)

    @slow_test
    async def test_a_server_read_answers_server_remote(self) -> None:
        self.serve(remote=True)
        for name in ("query_all_players", "server_perf"):
            with self.subTest(name):
                answer = await self.call(name)
                self.assertEqual(
                    (answer["ok"], answer["error"], answer["reason"]),
                    (False, "game_not_ready:reason=server_remote", "server_remote"),
                )

    @slow_test
    async def test_a_server_verb_is_refused_for_its_lease_and_then_for_the_remote_server(self) -> None:
        self.serve(remote=True)
        for label, (name, arguments) in SERVER_VERBS.items():
            with self.subTest(label):
                self.assertIn("lease_required", await self.refusal(name, arguments))
        await self.call("session_ticket", {"op": "open", "purpose": "verbs"})
        for label, (name, arguments) in SERVER_VERBS.items():
            with self.subTest(label):
                text = await self.refusal(name, arguments)
                self.assertIn("server_remote", text)
                self.assertIn(REMOTE_HINT, text)
                for other in ("not_supported", "timeout", "unknown"):
                    self.assertNotIn(other, text)

    @slow_test
    async def test_waiting_for_players_ends_at_the_first_probe(self) -> None:
        self.serve(remote=True)
        await self.call("session_ticket", {"op": "open", "purpose": "wait"})
        text = await self.refusal("wait_for", {"condition": "players_at_least", "value": 1, "timeout_s": 60.0})
        self.assertIn("server_remote", text)

    @slow_test
    async def test_the_status_returns_the_key_and_names_it(self) -> None:
        self.serve(remote=True)
        status = await self.call("bridge_status")
        self.assertIs(status["remote_server"], True)
        self.assertNotIn("error_code", status)
        self.assertIs(status["ready"]["ready"], False)
        self.assertIn(status["ready"]["reason"], CLIENT_NOT_READY_REASONS)

    @slow_test
    async def test_without_such_a_run_the_status_has_no_such_key(self) -> None:
        self.serve(remote=True)
        remote = await self.call("bridge_status")
        self.assertIs(remote["remote_server"], True)
        self.serve(remote=False)
        local = await self.call("bridge_status")
        self.assertNotIn("remote_server", local)

    @slow_test
    async def test_action_cursor_with_a_remote_server_asks_only_the_client(self) -> None:
        self.serve(remote=True)
        daemon = self.daemon
        state = daemon.state
        state._bindings[INST_CLIENT].state = BINDING_RETIRED
        created = "2026-08-18T00:00:00.000000Z"
        version = f"{core.EXPECTED_BRIDGE_VERSION}~1.29.0"
        instance, pid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbc1", 9001
        state.install_bound_peer(
            instance=instance, role="client", pid=pid, run_id=RUN, creation_time_utc=created
        )
        def poll():
            return state.record_poll(
                "client",
                version=version,
                instance=instance,
                source_pid=pid,
                source_creation_time=created,
                caps="action_cursor",
                ach=EXPECTED_SERVER_ARG_CONTRACT_HASH,
            )

        self.assertEqual(poll()[0], 200)
        task = asyncio.create_task(self.call("action_cursor"))
        command_id = None
        for _ in range(500):
            for candidate, row in list(state._broker_rows.items()):
                if row.get("cmd") == "action_cursor":
                    command_id = candidate
                    break
            if command_id is not None or task.done():
                break
            await asyncio.sleep(0.01)
        if command_id is None:
            await task
        self.assertIsNotNone(command_id)
        status, polled = poll()
        self.assertEqual(status, 200)
        delivered = [item.get("cmd") for item in polled.get("commands", [])]
        self.assertEqual(delivered, ["action_cursor"])
        code, stored = state.store_result(
            {"id": command_id, "ok": True, "action_cursor": _cursor_body()}, instance=instance
        )
        self.assertEqual(code, 200, stored)
        answer = await asyncio.wait_for(task, 5.0)
        if not isinstance(answer, dict):
            self.fail(answer)
        self.assertIs(answer["ok"], True)
        for target in (answer["manager"]["target"], answer["cursor"]["target"]):
            self.assertIsNone(target["object"]["object_id"])
        self.assertIsNone(answer["cursor"]["display_object"]["object_id"])
        sent = [
            item.get("cmd")
            for queue in list(state._bound_queues.values()) + list(state._legacy_queues.values())
            for item in queue
        ]
        self.assertEqual(sent, [])


class DocsTest(unittest.TestCase):
    def test_the_readme_says_it_in_the_connect_host_paragraph(self) -> None:
        from pathlib import Path

        readme = (Path(__file__).resolve().parents[1] / "README-mcp.md").read_text(encoding="utf-8")
        paragraph = next(
            item for item in readme.split("\n\n") if "`connect_host`" in item and "`mod_dir`" in item
        )
        for word in ("server_remote", "mod_fingerprints", "connect_host"):
            with self.subTest(word=word):
                self.assertIn(word, paragraph)

    @slow_test
    def test_the_tool_description_names_mod_fingerprints(self) -> None:
        config = ServerConfig(mode="client", key="k", port=12345, client_platform="codex", log_sink=lambda _m: None)
        with patch.object(server, "ClientRuntime", return_value=_fixture_client_runtime(config)):
            app, _built = server.build_app(config)
        tool = app._tool_manager.get_tool("dayz_test_run")
        self.assertIn("mod_fingerprints", tool.description)


if __name__ == "__main__":
    unittest.main()
