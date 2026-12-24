from __future__ import annotations

import re
import unittest
from unittest.mock import AsyncMock, patch

from tests._addon_paths import addon_root
from dayz_mcp import loopback, server
from dayz_mcp.session_coordination import READ_ONLY_COMMANDS, command_requires_lease
from tests._tiers import slow_test


COMMAND = "object_anim"
VALID_READ = {
    "type": "Land_Garage_Row_Small",
    "pos": [7500.0, 0.0, 7500.0],
    "source": "Doors1",
}
# A write carries its presence flag (fb-20260930-065425-8779).
VALID_WRITE = {**VALID_READ, "phase": 1.0, "phase_set": True}
BRIDGE_PATH = addon_root() / "scripts" / "5_Mission" / "MCPBridge.c"


def _method_body(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1 : index]
    raise AssertionError(f"unterminated method: {signature}")


class ObjectAnimIngressTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state = loopback.ServerState("test-key")
        from tests.fence_helpers import bind_both_peers

        bind_both_peers(self.state)

    def test_happy_read_and_write_server(self) -> None:
        self.assertIn(COMMAND, loopback.SERVER_COMMANDS)
        self.assertEqual(loopback.peer_for_command(COMMAND), "server")
        # Lease is name-only: dual-mode verb stays mutating fail-closed.
        self.assertNotIn(COMMAND, READ_ONLY_COMMANDS)
        self.assertTrue(command_requires_lease(COMMAND))

        by_id_read = {"object_id": 5, "source": "Doors1"}
        by_id_write = {"object_id": 5, "source": "Doors1", "phase": 0.0, "phase_set": True}
        for args in (VALID_READ, VALID_WRITE, by_id_read, by_id_write):
            with self.subTest(args=args):
                status, body = self.state.enqueue_command(COMMAND, dict(args))
                self.assertEqual(status, 200)
                self.assertEqual(body["peer"], "server")

    def test_rejects_bad_args(self) -> None:
        invalid = [
            {},
            {**VALID_READ, "source": ""},
            {**VALID_READ, "type": ""},
            {**VALID_READ, "pos": [1.0, 2.0]},
            {**VALID_READ, "phase": float("nan"), "phase_set": True},
            {**VALID_READ, "extra": 1},
            {"type": "X", "pos": [0.0, 0.0, 0.0], "source": "Doors1", "phase": True, "phase_set": True},
            # A value without its flag, a flag without its value, a false flag.
            {**VALID_READ, "phase": 1.0},
            {**VALID_READ, "phase_set": True},
            {**VALID_READ, "phase": 1.0, "phase_set": False},
            {"object_id": 0, "source": "Doors1"},
            {"object_id": 5},
            {"object_id": 5, "type": "X", "source": "Doors1"},
            {"object_id": 5, "pos": [0.0, 0.0, 0.0], "source": "Doors1"},
        ]
        for args in invalid:
            with self.subTest(args=args):
                status, body = self.state.enqueue_command(COMMAND, args)  # type: ignore[arg-type]
                self.assertEqual(status, 400)
                self.assertEqual(body, {"error": "bad_args"})


class ObjectAnimEnforceContractTest(unittest.TestCase):
    def test_handler_read_write_and_entity_cast(self) -> None:
        source = BRIDGE_PATH.read_text(encoding="utf-8")
        body = _method_body(source, "protected bool DispatchObjectAnim(")
        required = [
            "ResolveCommandObject(command.args, error)",
            "Entity.Cast(match)",
            "SetAnimationPhaseNow(command.args.source, command.args.phase)",
            "GetAnimationPhase(command.args.source)",
            "bool writePhase = command.args.phase_set;",
            "result.error = error",
        ]
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, body)

        # The registry path and the classname path live in the shared resolver.
        resolver = _method_body(source, "protected Object ResolveCommandObject(")
        self.assertIn('error = "object_id_unknown"', resolver)
        self.assertIn("m_RuntimeObjects.Contains(args.object_id)", resolver)
        self.assertIn("FindUniqueObjectNearType(args.type", resolver)

        # object_not_found lives in the shared lookup helper, not the dispatch body.
        helper = _method_body(source, "protected Object FindUniqueObjectNearType(")
        self.assertIn('error = "object_not_found"', helper)


class ObjectAnimAppToolTest(unittest.IsolatedAsyncioTestCase):
    async def test_app_tool_registered_and_forwards_optional_phase(self) -> None:
        app, runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        tools = {tool.name for tool in await app.list_tools()}
        self.assertIn(COMMAND, tools)

        with patch.object(
            runtime,
            "call_bridge",
            new=AsyncMock(return_value={"ok": 1, "phase": 0.0}),
        ) as call:
            await app.call_tool(
                COMMAND,
                {
                    "type": VALID_READ["type"],
                    "pos": VALID_READ["pos"],
                    "source": VALID_READ["source"],
                    "timeout_s": 1.0,
                },
            )
            call.assert_awaited_once_with(COMMAND, VALID_READ, "server", 1.0)

            call.reset_mock()
            await app.call_tool(
                COMMAND,
                {
                    "type": VALID_WRITE["type"],
                    "pos": VALID_WRITE["pos"],
                    "source": VALID_WRITE["source"],
                    "phase": 1.0,
                    "timeout_s": 1.0,
                },
            )
            call.assert_awaited_once_with(COMMAND, VALID_WRITE, "server", 1.0)

            call.reset_mock()
            await app.call_tool(
                COMMAND,
                {"object_id": 7, "source": "Doors1", "timeout_s": 1.0},
            )
            call.assert_awaited_once_with(
                COMMAND, {"source": "Doors1", "object_id": 7}, "server", 1.0
            )

    @slow_test
    async def test_description_states_same_tick_reread_read_hold_and_doors(self) -> None:
        app, _runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        tools = {tool.name: tool for tool in await app.list_tools()}
        description = tools[COMMAND].description or ""
        for sentence in (
            "The returned phase is the same-tick re-read",
            "can still read the old value",
            "confirm a write with a later read",
            "A read writes nothing.",
            "A written phase holds",
            "For a car door, use vehicle_door.",
            "For building doors, read object_doors",
            "an unknown source name also reads 0",
            "Omit phase to read.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, description)
        # The retracted claim is that a write applies instantly. Any order or
        # verb ("instantly applied", "take effect instantly") brings it back, so
        # the description must not use the word at all; "instantaneous" is fine.
        self.assertIsNone(
            re.search(r"\binstantly\b", description, re.IGNORECASE),
            description,
        )
        # fb-20260930-065425-8779 retracted "a written phase does not hold on
        # the vehicle": each object_anim read wrote phase 0. The hold is stated
        # with the instrument that measured it, vehicle_door reads.
        # The d1d9 sentence "object_anim can read 0 for an open building door"
        # was retracted too: re-measured after the fix, source Doors1 of an open
        # Land_Shed_M1 door read 1.0; only an unknown source name reads 0.
        for retracted in (
            "does not hold",
            "cannot keep a door open",
            "instantaneous probe",
            "read 0 for an open building door",
        ):
            with self.subTest(retracted=retracted):
                self.assertNotIn(retracted, description)
        hold = ""
        for part in re.split(r"(?<=\.)\s+", description):
            if "phase holds" in part:
                hold = part
                break
        self.assertIn("vehicle_door", hold)


if __name__ == "__main__":
    unittest.main()
