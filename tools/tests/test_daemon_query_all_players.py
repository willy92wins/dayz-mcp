from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Make tools/ importable whether run via discover or by module name.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import loopback, result_prune, server
from tests._addon_paths import addon_root
from tests.fence_helpers import announced_capabilities
from tests._tiers import slow_test


class _ResultState:
    def __init__(self, result: dict) -> None:
        self.result = result
        self.daemon_generation = "generation-test"

    def enqueue_command(
        self,
        cmd: str,
        args: dict,
        peer: str | None = None,
        *,
        operation_timeout_s: float = 0.0,
        **_kwargs,
    ) -> tuple[int, dict]:
        if cmd != "query_all_players" or args != {} or peer != "server":
            return 400, {"error": "unexpected_bridge_call"}
        return 200, {"id": 7}

    def status_snapshot(self) -> dict:
        version = f"{server.EXPECTED_BRIDGE_VERSION}~1.29.0"
        return {
            "peers": {
                peer: {
                    "last_poll_age_s": 0.1,
                    "queue_depth": 0,
                    "version": version,
                    "binding_state": "BOUND",
                    "instance_prefix": peer,
                    "bound_last_poll_age_s": 0.1,
                    "capabilities": announced_capabilities(peer),
                }
                for peer in ("server", "client")
            },
            "results_pending": 0,
        }

    def take_result(self, command_id: int, remove: bool = True) -> dict | None:
        result = self.result
        self.result = None
        return result

    def abandon_command(self, command_id: int, reason: str) -> None:
        raise AssertionError(f"unexpected timeout for {command_id}: {reason}")


class _BridgeRuntime(server.Runtime):
    def __init__(self, config: server.ServerConfig, result: dict) -> None:
        super().__init__(config)
        self.loopback = SimpleNamespace(state=_ResultState(result))

    def ensure_peer_allowed(self, peer: str) -> None:
        return None


def _config() -> server.ServerConfig:
    return server.ServerConfig(
        mode="embedded",
        key="query-all-players-test",
        log_sink=lambda _message: None,
    )


class QueryAllPlayersWhitelistTest(unittest.TestCase):
    def test_query_all_players_is_server_command(self) -> None:
        self.assertIn("query_all_players", loopback.SERVER_COMMANDS)

    def test_non_whitelisted_command_is_still_rejected(self) -> None:
        state = loopback.ServerState("query-all-players-test")
        status, body = state.enqueue_command(
            "definitely_not_whitelisted",
            {},
            peer="server",
            operation_timeout_s=1.0,
        )
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "not_whitelisted"})


class QueryAllPlayersToolTest(unittest.IsolatedAsyncioTestCase):
    async def _call_tool(self, bridge_result: dict):
        config = _config()
        runtime = _BridgeRuntime(config, bridge_result)
        with patch.object(server, "Runtime", return_value=runtime):
            app, built_runtime = server.build_app(config)
        self.assertIs(built_runtime, runtime)
        return await app.call_tool("query_all_players", {})

    async def test_wrapper_preserves_nonempty_players_and_adds_follow_up(self) -> None:
        body = {
            "ok": 1,
            "players": [
                {
                    "uid": "76561198000000001",
                    "pos": [123.0, 4.5, 678.0],
                    "health": 0.75,
                    "in_vehicle": True,
                }
            ],
        }
        _content, structured = await self._call_tool(body)
        self.assertEqual(
            {key: value for key, value in structured.items() if key != "suggested_calls"},
            body,
        )
        self.assertEqual(
            [call["tool"] for call in structured["suggested_calls"]],
            ["query_player_state", "bridge_status"],
        )

    @slow_test
    async def test_wrapper_treats_empty_players_as_success(self) -> None:
        body = {"ok": 1, "players": []}
        _content, structured = await self._call_tool(body)
        self.assertEqual(structured["ok"], 1)
        self.assertEqual(structured["players"], [])
        self.assertEqual(
            structured["suggested_calls"],
            [
                {
                    "tool": "wait_for",
                    "args": {"condition": "players_at_least", "value": 1},
                },
                {"tool": "bridge_status", "args": {}},
            ],
        )

    async def test_wrapper_propagates_bridge_error(self) -> None:
        with self.assertRaisesRegex(server.ToolError, "identity_required"):
            await self._call_tool({"ok": 0, "error": "identity_required"})


class ServerClockToolTest(unittest.IsolatedAsyncioTestCase):
    """#550: server_time_ms, server_id and player presence in ONE result."""

    async def _call(self, bridge_result: dict, args: dict | None = None):
        config = _config()
        runtime = _BridgeRuntime(config, bridge_result)
        with patch.object(server, "Runtime", return_value=runtime):
            app, built_runtime = server.build_app(config)
        self.assertIs(built_runtime, runtime)
        self.app = app
        return await app.call_tool("query_all_players", dict(args or {}))

    @slow_test
    async def test_presence_clock_and_id_arrive_in_the_same_result(self) -> None:
        body = {
            "ok": 1,
            "server_time_ms": 987654,
            "server_id": 123456789,
            "players": [
                {
                    "uid": "76561198000000001",
                    "pos": [123.0, 4.5, 678.0],
                    "health": 0.75,
                    "in_vehicle": False,
                    "godmode": False,
                }
            ],
        }
        _content, structured = await self._call(body)
        self.assertEqual(structured["ok"], 1)
        self.assertEqual(structured["server_time_ms"], 987654)
        self.assertEqual(structured["server_id"], 123456789)
        self.assertEqual(len(structured["players"]), 1)
        self.assertEqual(structured["players"][0]["pos"], [123.0, 4.5, 678.0])

    async def test_empty_presence_still_carries_clock_and_id(self) -> None:
        body = {"ok": 1, "server_time_ms": 42, "server_id": 7, "players": []}
        _content, structured = await self._call(body)
        self.assertEqual(structured["ok"], 1)
        self.assertEqual(structured["players"], [])
        self.assertEqual(structured["server_time_ms"], 42)
        self.assertEqual(structured["server_id"], 7)

    @slow_test
    async def test_a_bridge_without_the_clock_invents_neither_key(self) -> None:
        # A PBO older than this release knows the verb but not the two fields:
        # the tool must answer without them, never with a fabricated 0 or "".
        _content, structured = await self._call({"ok": 1, "players": []})
        self.assertNotIn("server_time_ms", structured)
        self.assertNotIn("server_id", structured)

    async def test_description_names_the_clock_and_the_id(self) -> None:
        await self._call({"ok": 1, "players": []})
        description = self.app._tool_manager.get_tool("query_all_players").description
        self.assertIn("server_time_ms", description)
        self.assertIn("server_id", description)

    async def test_the_name_lookup_keeps_its_reply_without_the_two_keys(self) -> None:
        # The census payload carries both keys; the name lookup stays the
        # identity answer it always was ({ok, name, uid, candidates}).
        body = {
            "ok": 1,
            "server_time_ms": 1234,
            "server_id": 99,
            "players": [
                {
                    "uid": "76561198000000001",
                    "name": "Ana",
                    "pos": [1.0, 2.0, 3.0],
                    "health": 1.0,
                    "in_vehicle": False,
                    "godmode": False,
                },
                {
                    "uid": "76561198000000002",
                    "name": "Bob",
                    "pos": [4.0, 5.0, 6.0],
                    "health": 0.5,
                    "in_vehicle": False,
                    "godmode": False,
                },
            ],
        }
        _content, structured = await self._call(body, {"name": "  ana  "})
        answered = {key: value for key, value in structured.items() if key != "suggested_calls"}
        self.assertEqual(
            answered,
            {
                "ok": True,
                "name": "Ana",
                "uid": "76561198000000001",
                "candidates": [{"name": "Ana", "uid": "76561198000000001"}],
            },
        )


class ServerClockPruneTest(unittest.TestCase):
    """The flat MCPResult sends both scalars on every verb; only its owner keeps them."""

    def test_query_all_players_is_the_only_owner(self) -> None:
        self.assertEqual(
            result_prune.OWNED_SCALAR_FIELDS["server_time_ms"], frozenset({"query_all_players"})
        )
        self.assertEqual(
            result_prune.OWNED_SCALAR_FIELDS["server_id"], frozenset({"query_all_players"})
        )

    def test_the_owner_keeps_them_even_at_their_defaults(self) -> None:
        pruned = result_prune.prune_unfilled_fields(
            "query_all_players",
            {"ok": 1, "players": [], "server_time_ms": 0, "server_id": 0},
        )
        self.assertIn("server_time_ms", pruned)
        self.assertIn("server_id", pruned)
        self.assertIn("players", pruned)

    def test_another_verb_does_not_report_them(self) -> None:
        pruned = result_prune.prune_unfilled_fields(
            "query_player_state",
            {"ok": 1, "state": {"pos": [1.0, 0.0, 2.0]}, "server_time_ms": 5, "server_id": 6},
        )
        self.assertNotIn("server_time_ms", pruned)
        self.assertNotIn("server_id", pruned)
        self.assertEqual(pruned["state"], {"pos": [1.0, 0.0, 2.0]})


_MESSAGES_C = addon_root() / "scripts" / "5_Mission" / "MCPMessages.c"
_BRIDGE_C = addon_root() / "scripts" / "5_Mission" / "MCPBridge.c"
_README_MCP = _TOOLS_DIR / "README-mcp.md"


def _block_after(source: str, marker: str) -> str:
    """Return the text inside the first brace block that follows ``marker``."""
    start = source.index(marker) + len(marker)
    return _braced(source, start)


def _braced(source: str, start: int) -> str:
    open_index = source.index("{", start)
    depth = 0
    for index in range(open_index, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[open_index + 1 : index]
    raise AssertionError("unbalanced braces")


class ServerClockAddonTest(unittest.TestCase):
    """The Enforce side of the contract: one branch fills all three answers."""

    def test_result_declares_both_members(self) -> None:
        result_class = _block_after(
            _MESSAGES_C.read_text(encoding="utf-8", errors="replace"),
            "class MCPResult\n",
        )
        self.assertRegex(result_class, r"(?m)^\s*int server_time_ms;\s*$")
        self.assertRegex(result_class, r"(?m)^\s*int server_id;\s*$")

    def test_the_id_member_and_its_producer_share_one_type(self) -> None:
        # The offline Enforce linter does not compare types across files, and an
        # int assigned to a string member is a compile error at server start.
        result_class = _block_after(
            _MESSAGES_C.read_text(encoding="utf-8", errors="replace"),
            "class MCPResult\n",
        )
        member = re.search(r"(?m)^\s*(int|float|bool|string)\s+server_id;\s*$", result_class)
        if member is None:
            self.fail("MCPResult does not declare server_id")
        producer = re.search(
            r"protected\s+(?:static\s+)?(int|float|bool|string)\s+ServerSessionId\(\)",
            _BRIDGE_C.read_text(encoding="utf-8", errors="replace"),
        )
        if producer is None:
            self.fail("MCPBridge.c does not declare ServerSessionId()")
        self.assertEqual(member.group(1), producer.group(1))
        # A JSON number, not a decimal string: the id is a 1..2^31-2 draw.
        self.assertEqual(member.group(1), "int")

    def test_the_presence_branch_fills_clock_id_and_census_together(self) -> None:
        branch = _block_after(
            _BRIDGE_C.read_text(encoding="utf-8", errors="replace"),
            'if (command.cmd == "query_all_players")',
        )
        self.assertIn("result.players = BuildAllPlayers();", branch)
        self.assertRegex(branch, r"result\.server_time_ms\s*=\s*GetGame\(\)\.GetTime\(\)\s*;")
        self.assertRegex(branch, r"result\.server_id\s*=\s*\w+\(\)\s*;")
        # Nothing of a player's identity may reach the id or the clock.
        for forbidden in ("GetPlainId", "GetIdentity", "GetName", "uid"):
            self.assertNotIn(forbidden, branch)

    def test_the_session_id_is_one_random_draw_per_script_load(self) -> None:
        source = _BRIDGE_C.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"protected int ServerSessionId\(\)\s*\{", source)
        if match is None:
            self.fail("MCPBridge.c has no ServerSessionId()")
        body = _braced(source, match.start())
        self.assertIn("Math.RandomIntInclusive(1, int.MAX - 1)", body)
        self.assertRegex(body, r"if \(s_ServerSessionId == 0\)")
        for forbidden in ("GetPlainId", "GetIdentity", "GetName"):
            self.assertNotIn(forbidden, body)

    def test_the_tool_reference_documents_both_fields(self) -> None:
        readme = _README_MCP.read_text(encoding="utf-8", errors="replace")
        self.assertIn("server_time_ms", readme)
        self.assertIn("server_id", readme)


if __name__ == "__main__":
    unittest.main()
