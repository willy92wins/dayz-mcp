"""The dayz_test_unstick tool verb: client control call and MCP registration."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from tests._tiers import slow_test  # noqa: E402


class ControlClientUnstickTest(unittest.IsolatedAsyncioTestCase):
    async def test_posts_the_unstick_route_with_an_optional_pid(self) -> None:
        from tests.client_helpers import _fixture_client_runtime
        from dayz_mcp.server import ServerConfig

        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            auto_spawn_daemon=False,
            log_sink=lambda _message: None,
        )
        control = _fixture_client_runtime(config)._control
        seen: list[tuple[str, dict[str, object]]] = []

        async def session_call(path, payload, *, timeout_s=None):
            seen.append((path, dict(payload)))
            return {"status": "not_stuck", "pid": payload.get("pid")}

        with patch.object(control, "_session_call", new=session_call):
            first = await control.lifecycle_unstick(42)
            second = await control.lifecycle_unstick()
        self.assertEqual(first["status"], "not_stuck")
        self.assertEqual(second["status"], "not_stuck")
        self.assertEqual(
            seen,
            [("/lifecycle/unstick", {"pid": 42}), ("/lifecycle/unstick", {})],
        )


class StuckBoxToolTest(unittest.IsolatedAsyncioTestCase):
    @slow_test
    async def test_tool_is_registered_without_a_lease_and_calls_runtime(self) -> None:
        from tests.client_helpers import _fixture_client_runtime
        from tests.mcp_helpers import _content_json
        from dayz_mcp import server as server_module

        config = server_module.ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            auto_spawn_daemon=False,
            log_sink=lambda _message: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server_module, "ClientRuntime", return_value=runtime):
            app, _built = server_module.build_app(config)
        tools = {tool.name: tool for tool in app._tool_manager.list_tools()}
        description = tools["dayz_test_unstick"].description or ""
        self.assertNotIn("Requires a lease", description)
        self.assertIn("not_stuck", description)
        seen: list[tuple[object, bool]] = []

        async def unstick(pid=None):
            seen.append((pid, runtime.tool_lock.locked()))
            return {"status": "not_stuck", "pid": pid, "steps": [], "results": []}

        with patch.object(runtime, "lifecycle_unstick", new=unstick):
            result = _content_json(
                await app.call_tool("dayz_test_unstick", {"pid": 7})
            )
            result_without_pid = _content_json(
                await app.call_tool("dayz_test_unstick", {})
            )
        self.assertEqual(result["status"], "not_stuck")
        self.assertEqual(result_without_pid["status"], "not_stuck")
        self.assertEqual(seen, [(7, True), (None, True)])
        with self.assertRaises(Exception) as raised:
            await app.call_tool("dayz_test_unstick", {"pid": 0})
        self.assertIn("bad_args", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
