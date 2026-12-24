"""profile_file write content reaches the handler exactly as the caller wrote it.

FastMCP pre-parses a JSON-looking string argument whose field annotation is
not exactly ``str`` (``mcp.server.fastmcp.utilities.func_metadata.pre_parse_json``).
With ``content: StrictStr | None`` the text '{"Crashed":1}' became a dict and was
refused as "Input should be a valid string", and 'null' arrived as None, so a
JSON sidecar could not be written. ``content`` is annotated exactly ``str`` with
default None, like ``wait_for``'s ``pattern``; a comment next to it names
``pre_parse_json``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import server
from dayz_mcp.server import ServerConfig, build_app
from tests.client_helpers import _fixture_client_runtime
from tests._tiers import slow_test

PATH = "LFHeli/crash/1_2_3_4.json"


class ProfileFileContentTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        config = ServerConfig(
            mode="client", key="k", port=12345, client_platform="claude", log_sink=lambda _m: None
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            self.app, _built = build_app(config)
        self.seen: list[tuple[str, str, object]] = []

        async def fake_execute(_runtime, *, mode, path, content, config, project=None):
            self.seen.append((mode, path, content))
            return {"ok": 1}

        patcher = patch.object(server, "execute_profile_file", side_effect=fake_execute)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _write(self, **arguments) -> object:
        await self.app.call_tool("profile_file", {"mode": "write", "path": PATH, **arguments})
        return self.seen[-1][2]

    async def test_json_looking_text_arrives_as_that_exact_string(self) -> None:
        for content in ('{"Crashed":1}', '{"StoreVersion":1,"Crashed":true}', '["a"]', "null",
                        "[]", "{}", "123", "true", '"quoted"', "plain text", ""):
            with self.subTest(content=content):
                received = await self._write(content=content)
                self.assertIsInstance(received, str)
                self.assertEqual(received, content)

    async def test_no_content_arrives_as_none(self) -> None:
        self.assertIsNone(await self._write())

    @slow_test
    async def test_a_non_string_content_is_still_refused(self) -> None:
        for content in (5, 1.5, True, {"Crashed": 1}, ["a"]):
            with self.subTest(content=content):
                before = len(self.seen)
                with self.assertRaises(Exception) as raised:
                    await self.app.call_tool(
                        "profile_file", {"mode": "write", "path": PATH, "content": content}
                    )
                self.assertIn("valid string", str(raised.exception))
                self.assertEqual(len(self.seen), before)

    @slow_test
    async def test_the_schema_keeps_content_optional_among_its_parameters(self) -> None:
        tools = {tool.name: tool for tool in await self.app.list_tools()}
        schema = tools["profile_file"].inputSchema
        self.assertEqual(set(schema["properties"]), {"mode", "path", "content", "project"})
        self.assertNotIn("content", schema.get("required", []))

    @slow_test
    def test_the_annotation_names_the_pre_parse(self) -> None:
        source = Path(server.__file__).read_text(encoding="utf-8")
        start = source.index("    async def profile_file(")
        end = source.index("    ) -> dict[str, Any]:", start)
        signature = source[start:end]
        self.assertRegex(signature, r"content: str = None")
        decorator = source.rindex("    @app.tool(", 0, start)
        block = source[decorator:end]
        self.assertIsNotNone(
            re.search(r"#.*pre_parse_json", block), "no comment in the tool names pre_parse_json"
        )


if __name__ == "__main__":
    unittest.main()
