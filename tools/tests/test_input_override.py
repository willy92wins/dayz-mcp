"""input_override: input_trigger(kind="input") drives a mod's UAInput actions.

fb-20261225-120009-4a2a and fb-20261130-144941-5f39: a mod reads its own
inputs.xml actions through player.GetInputInterface().SyncedValue("UAMyAction").
The tool now sends the new client command input_override (never kind=input on
the input_trigger wire command) and the bridge holds the named actions through
UAInterface.SyncedOverride (DayZDiag 1.30 only, under INPUT_OVERRIDE).

These tests pin the wire shapes, the ingress refusals, what each phase sends,
the answer that reaches the caller, and the source contracts of the addon.
They do not launch DayZ: the verb is exercised in game after the change.
"""
from __future__ import annotations

import json
import re
import typing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dayz_mcp import bridge_readiness, loopback, result_prune, server
from dayz_mcp.bridge_readiness import (
    CLIENT_CAPABILITY_BITS,
    EXPECTED_SERVER_ARG_CONTRACT_HASH,
    SERVER_CAPABILITY_BITS,
    _BRIDGE_COMMAND_TOOLS,
    encode_capability_mask,
    parse_capability_mask,
)
from dayz_mcp.core import EXPECTED_BRIDGE_VERSION
from dayz_mcp.server import ServerConfig, ToolError, build_app
from tests._addon_paths import addon_root
from tests.bridge_client_capabilities_helpers import announced_caps, dispatch_census
from tests.enforce_subset_helpers import EnforceArray, EnforceString, translate
from tests.fence_helpers import (
    INST_CLIENT,
    INST_SERVER,
    PID_CLIENT,
    PID_SERVER,
    bind_both_peers,
)

COMMAND = "input_override"
SERVER_COMMAND = "input_override_server"
TOOL = "input_trigger"
SCRIPTS = addon_root() / "scripts"
CLIENT_PATH = SCRIPTS / "5_Mission" / "MCPClientBridge.c"
BRIDGE_PATH = SCRIPTS / "5_Mission" / "MCPBridge.c"
OVERRIDE_PATH = SCRIPTS / "5_Mission" / "MCP_InputOverride.c"
HELD_PATH = SCRIPTS / "4_World" / "MCP_HeldInput.c"
WEAPON_PATH = SCRIPTS / "4_World" / "MCP_Weapon.c"
MESSAGES_PATH = SCRIPTS / "5_Mission" / "MCPMessages.c"
CENSUS_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "bridge_capabilities_v1.json"
)
VERSION = f"{EXPECTED_BRIDGE_VERSION}~1.30"

DISPATCH = "protected bool DispatchInputOverride(MCPCommand command, MCPResult result)"
SERVER_DISPATCH = "protected bool DispatchInputOverrideServer(MCPCommand command, MCPResult result)"
SERVER_RELEASE = "protected bool ReleaseInputOverrideServer(MCPResult result, MCPInputTrigger reply)"
SERVER_ADD = "protected void AddServerInputOverrideInput(MCPInputTrigger reply, string name, int inputId, float value)"
RELEASE = "protected bool ReleaseInputOverride(MCPResult result, MCPInputTrigger reply)"
REFUSAL = "protected void FillInputOverrideRefusal(MCPInputTrigger reply, string name, int inputId, float value)"
FILL = "protected void FillInputOverrideRelease(MCPInputTrigger reply)"
COPY = "protected void CopyInputOverrideReadings(MCPInputTrigger reply)"
PROCESS = "protected bool ProcessInputOverrideJob(MCPJob job)"
POST = "protected void PostInputOverrideJob(MCPJob job)"
TIMEOUT = "protected void PostInputOverrideTimeout(MCPJob job)"
AVAILABLE = "static bool Available()"
HELD_INDEX = "static int HeldIndex(string name)"
HELD_PLAYER = "static PlayerBase HeldPlayer()"
APPLY_ONE = "static bool ApplyOne(PlayerBase player, string name, float value)"
REMOVE_ONE = "static void RemoveOne(PlayerBase player, string name)"
REMOVE_ALL = "static void RemoveAll(PlayerBase player)"
APPLY = "static string Apply(PlayerBase player, string edge, float dueS, array<string> names, array<float> values, array<int> ids, bool engine)"
RELEASE_ALL = "static void ReleaseAll(string why)"
TAKE_READINGS = "static void TakeReadings()"
MAINTAIN = "static void MaintainFromTick(PlayerBase live)"
GET_HELD = "static bool Get(Man player, string action, out float value)"
HOLD_HELD = "static void Hold(Man player, array<string> names, array<float> values)"
CLEAR_HELD = "static void Clear()"
WEAPON_COMMAND = "override void CommandHandler(float pDt, int pCurrentCommandID, bool pCurrentCommandFinished)"
COUNT_HANDLER = "static void CountHandlerTick()"
HANDLER_TICK = "static int HandlerTick()"
NEW_METHODS = (
    DISPATCH,
    RELEASE,
    REFUSAL,
    FILL,
    COPY,
    PROCESS,
    POST,
    TIMEOUT,
    AVAILABLE,
    APPLY_ONE,
    REMOVE_ONE,
    APPLY,
    RELEASE_ALL,
    TAKE_READINGS,
    MAINTAIN,
)

ENGINE_SYMBOLS = (
    "SyncedOverride(",
    "SyncedRemoveOverride(",
    "OverrideInputType",
)
# Readers of an override that read 0 even when the action works: gone from the
# answer (fb-20261225-120009-4a2a) and from the control.
DROPPED_READERS = (
    "SyncedValue",
    "LocalValue",
    "LocalPress",
    "LocalHold",
    "LocalClick",
    "LocalRelease",
    "SyncedPress",
    "SyncedHold",
    "SyncedClick",
    "SyncedRelease",
    "SyncedDbl",
)

_COMMENT_OR_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*[\s\S]*?\*/')
_MEMBER_RE = re.compile(
    r"(?m)(?<![A-Za-z0-9_>])(?P<type>(?:ref\s+)?[A-Za-z_][A-Za-z0-9_]*(?:\s*<[^;{}]+>)?)"
    r"\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*;"
)


def _block_after(source: str, start: int) -> str:
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1 : index]
    raise AssertionError(f"unterminated block at offset {start}")


def _method_body(source: str, signature: str) -> str:
    if source.count(signature) != 1:
        raise AssertionError(f"{signature!r} occurs {source.count(signature)} times")
    return _block_after(source, source.index(signature))


def _if_body(source: str, condition: str) -> str:
    needle = f"if ({condition})"
    if source.count(needle) != 1:
        raise AssertionError(f"{needle!r} occurs {source.count(needle)} times")
    return _block_after(source, source.index(needle))


def _without_comments(source: str) -> str:
    def replace(match: re.Match[str]) -> str:
        text = match.group(0)
        return text if text.startswith('"') else re.sub(r"[^\n]", " ", text)

    return _COMMENT_OR_STRING.sub(replace, source)


def _class_members(source: str, class_name: str) -> list[tuple[str, str]]:
    clean = _without_comments(source)
    match = re.search(rf"\bclass\s+{re.escape(class_name)}\b", clean)
    if match is None:
        raise AssertionError(f"class {class_name} is absent")
    body = _block_after(clean, match.end())
    return [(m.group("type"), m.group("name")) for m in _MEMBER_RE.finditer(body)]


def _in_order(test: unittest.TestCase, body: str, *tokens: str) -> None:
    positions = []
    for token in tokens:
        test.assertIn(token, body)
        positions.append(body.index(token))
    test.assertEqual(positions, sorted(positions), tokens)


def _ifdef_map(source: str) -> list[bool]:
    """One bool per character: True while an #ifdef INPUT_OVERRIDE is open."""
    flags: list[bool] = []
    stack: list[bool] = []
    for line in source.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("#ifdef ") or stripped.startswith("#ifndef "):
            stack.append(stripped[1:].strip() == "ifdef INPUT_OVERRIDE")
        elif stripped.startswith("#endif"):
            if stack:
                stack.pop()
        guarded = any(stack)
        flags.extend([guarded] * len(line))
    return flags


def _all_occurrences(source: str, token: str) -> list[int]:
    found: list[int] = []
    start = 0
    while True:
        index = source.find(token, start)
        if index < 0:
            return found
        found.append(index)
        start = index + 1


def _tool_error_text(exc: BaseException) -> str:
    message = str(exc)
    wrapper = f"Error executing tool {TOOL}: "
    return message[len(wrapper) :] if message.startswith(wrapper) else message


def _input_wire(edge: str = "click", **overrides: object) -> dict[str, object]:
    args: dict[str, object] = {
        "trigger_edge": edge,
        "input_names": ["UAMyAction"],
        "input_values": [1.0],
    }
    if edge == "hold":
        args["hold_s"] = 1.0
    if edge == "press":
        args["hold_ttl_s"] = 2.0
    if edge == "release":
        del args["input_names"]
        del args["input_values"]
    args.update(overrides)
    return args


def _answer(**overrides: object) -> dict[str, object]:
    report: dict[str, object] = {
        "kind": "input",
        "entry": "",
        "phase": "click",
        "dik": -1,
        "delivered_press": 0,
        "delivered_release": 0,
        "press_tick": 7,
        "release_tick": 9,
        "release_due_s": -1.0,
        "tick_time_s": 912.25,
        "released_by": "phase",
        "menu_open": 0,
        "window_active": 1,
        "inputs": [
            {
                "name": "UAMyAction",
                "input_id": 187,
                "value": 1.0,
            }
        ],
    }
    report.update(overrides)
    return report


class IngressTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state = loopback.ServerState("test-key")
        bind_both_peers(self.state)

    def _poll_full(self) -> None:
        status, body = self.state.record_poll(
            "client",
            VERSION,
            instance=INST_CLIENT,
            source_pid=PID_CLIENT,
            cm="1.3ffffffffffff",
        )
        self.assertEqual(status, 200, body)

    def test_new_client_command_with_its_four_exact_variants(self) -> None:
        self.assertIn(COMMAND, loopback.CLIENT_COMMANDS)
        self.assertNotIn(COMMAND, loopback.SERVER_COMMANDS)
        self.assertEqual(loopback.peer_for_command(COMMAND), "client")
        variants, delegated = loopback._COMMAND_ARG_SCHEMAS[COMMAND]
        self.assertIsNone(delegated)
        self.assertEqual(len(variants), 4)
        shapes = {frozenset(required) for required, _o, _v in variants}
        self.assertEqual(
            shapes,
            {
                frozenset({"trigger_edge", "input_names", "input_values"}),
                frozenset({"trigger_edge", "input_names", "input_values", "hold_s"}),
                frozenset({"trigger_edge", "input_names", "input_values", "hold_ttl_s"}),
                frozenset({"trigger_edge"}),
            },
        )
        for _required, optional, _validators in variants:
            self.assertEqual(optional, frozenset())

    def test_each_phase_enqueues_and_the_refusals(self) -> None:
        self._poll_full()
        for edge in ("click", "hold", "press", "release"):
            with self.subTest(edge=edge):
                status, body = self.state.enqueue_command(COMMAND, _input_wire(edge))
                self.assertEqual((status, body["peer"], body["cmd"]), (200, "client", COMMAND))
        refused = [
            _input_wire(input_names=[], input_values=[]),
            _input_wire(input_names=["UAMyAction", "UAMyOther"], input_values=[1.0]),
            _input_wire(input_names=[], input_values=[1.0]),
            _input_wire(input_names=["UAMyAction"], input_values=[True]),
            _input_wire(input_names=["UAMyAction"], input_values=[float("nan")]),
            _input_wire(input_names=["UAMyAction"], input_values=[float("inf")]),
            _input_wire(input_names=["UAMyAction"], input_values=["1.0"]),
            _input_wire(input_names=["UA\n"], input_values=[1.0]),
            _input_wire(input_names=["a" * 129], input_values=[1.0]),
            _input_wire(input_names="UAMyAction", input_values=[1.0]),
            _input_wire(trigger_edge="tap"),
            _input_wire(hold_s=1.0),
            _input_wire(hold_ttl_s=1.0),
            {key: value for key, value in _input_wire("hold").items() if key != "hold_s"},
            {key: value for key, value in _input_wire("press").items() if key != "hold_ttl_s"},
            _input_wire("hold", hold_ttl_s=1.0),
            _input_wire("press", hold_s=1.0),
            _input_wire("hold", hold_s=0.0),
            _input_wire("hold", hold_s=10.001),
            _input_wire("press", hold_ttl_s=30.001),
            _input_wire("release", input_names=["UAMyAction"], input_values=[1.0]),
            _input_wire("release", hold_s=1.0),
            _input_wire("release", name="UAMyAction"),
            _input_wire(name="UAMyAction"),
            _input_wire(trigger_kind="input"),
            _input_wire(dik=1),
        ]
        for args in refused:
            with self.subTest(args=args):
                self.assertEqual(
                    self.state.enqueue_command(COMMAND, args), (400, {"error": "bad_args"})
                )

    def test_an_addon_that_does_not_announce_it_gets_the_old_addon_answer(self) -> None:
        # 2.0 addon: the census without the input_override bit (bit 49).
        status, body = self.state.record_poll(
            "client",
            VERSION,
            instance=INST_CLIENT,
            source_pid=PID_CLIENT,
            cm="1.1ffffffffffff",
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self.state.enqueue_command(COMMAND, _input_wire()),
            (409, {"error": "bridge_capability_missing"}),
        )
        # kind=key keeps working: input_trigger is not gated on the new command.
        key = {"trigger_kind": "key", "trigger_edge": "click", "trigger_entry": "game", "dik": 1}
        self.assertEqual(self.state.enqueue_command(TOOL, key)[0], 200)

    def test_the_server_command_takes_its_two_exact_variants(self) -> None:
        self.assertIn(SERVER_COMMAND, loopback.SERVER_COMMANDS)
        self.assertNotIn(SERVER_COMMAND, loopback.CLIENT_COMMANDS)
        self.assertEqual(loopback.peer_for_command(SERVER_COMMAND), "server")
        variants, delegated = loopback._COMMAND_ARG_SCHEMAS[SERVER_COMMAND]
        self.assertIsNone(delegated)
        self.assertEqual(len(variants), 2)
        shapes = {frozenset(required) for required, _o, _v in variants}
        self.assertEqual(
            shapes,
            {
                frozenset({"trigger_edge", "input_names", "input_values", "hold_ttl_s", "uid"}),
                frozenset({"trigger_edge", "uid"}),
            },
        )
        for _required, optional, _validators in variants:
            self.assertEqual(optional, frozenset())
        press = {
            "trigger_edge": "press",
            "input_names": ["UAMyAction"],
            "input_values": [1.0],
            "hold_ttl_s": 2.0,
            "uid": "",
        }
        release = {"trigger_edge": "release", "uid": "76561198000000000"}
        self.assertEqual(loopback.validate_command_args(SERVER_COMMAND, press), (True, None))
        self.assertEqual(loopback.validate_command_args(SERVER_COMMAND, release), (True, None))
        refused = [
            {"trigger_edge": "click", "input_names": ["UAMyAction"], "input_values": [1.0], "uid": ""},
            {"trigger_edge": "hold", "input_names": ["UAMyAction"], "input_values": [1.0], "hold_s": 1.0, "uid": ""},
            {key: value for key, value in press.items() if key != "hold_ttl_s"},
            dict(press, hold_ttl_s=30.1),
            dict(press, hold_ttl_s=0.0),
            dict(press, hold_ttl_s=True),
            dict(press, input_names=["UAMyAction", "UAMyOther"]),
            dict(press, input_names=[], input_values=[]),
            dict(press, input_values=[True]),
            dict(press, input_values=[float("nan")]),
            dict(press, input_values=[float("inf")]),
            dict(press, input_values=["1.0"]),
            dict(press, input_names=["UA\n"]),
            dict(press, input_names=["a" * 129]),
            dict(press, input_names="UAMyAction"),
            dict(press, uid=1),
            dict(press, hold_s=1.0),
            dict(press, name="UAMyAction"),
            dict(press, trigger_kind="input"),
            {key: value for key, value in press.items() if key != "uid"},
            {"trigger_edge": "release"},
            dict(release, input_names=["UAMyAction"], input_values=[1.0]),
            dict(release, input_values=[1.0]),
            dict(release, hold_ttl_s=1.0),
            dict(release, input_names=["UAMyAction"], input_values=[1.0], hold_ttl_s=1.0),
            dict(release, name="UAMyAction"),
            dict(release, extra=None),
        ]
        for args in refused:
            with self.subTest(args=args):
                self.assertEqual(
                    loopback.validate_command_args(SERVER_COMMAND, args), (False, "bad_args")
                )

    def test_each_server_phase_enqueues_and_a_stale_server_census_is_refused(self) -> None:
        full = list(SERVER_CAPABILITY_BITS)
        older = [name for name in full if name != SERVER_COMMAND]
        status, body = self.state.record_poll(
            "server",
            VERSION,
            instance=INST_SERVER,
            source_pid=PID_SERVER,
            cm=encode_capability_mask("server", older),
            ach=EXPECTED_SERVER_ARG_CONTRACT_HASH,
        )
        self.assertEqual(status, 200, body)
        press = {
            "trigger_edge": "press",
            "input_names": ["UAMyAction"],
            "input_values": [1.0],
            "hold_ttl_s": 2.0,
            "uid": "",
        }
        self.assertEqual(
            self.state.enqueue_command(SERVER_COMMAND, press),
            (409, {"error": "bridge_capability_missing"}),
        )
        status, body = self.state.record_poll(
            "server",
            VERSION,
            instance=INST_SERVER,
            source_pid=PID_SERVER,
            cm=encode_capability_mask("server", full),
            ach=EXPECTED_SERVER_ARG_CONTRACT_HASH,
        )
        self.assertEqual(status, 200, body)
        for args in (press, {"trigger_edge": "release", "uid": ""}):
            with self.subTest(args=args):
                status, body = self.state.enqueue_command(SERVER_COMMAND, args)
                self.assertEqual((status, body["peer"], body["cmd"]), (200, "server", SERVER_COMMAND))

    def test_the_input_trigger_wire_command_takes_key_only(self) -> None:
        variants, delegated = loopback._COMMAND_ARG_SCHEMAS[TOOL]
        self.assertIsNone(delegated)
        self.assertEqual(len(variants), 4)
        for required, optional, _validators in variants:
            self.assertEqual(optional, frozenset())
            self.assertIn("trigger_kind", required)
            self.assertIn("trigger_entry", required)
            self.assertIn("dik", required)
        for edge in ("click", "hold", "press", "release"):
            wire = {
                "trigger_kind": "key",
                "trigger_edge": edge,
                "trigger_entry": "game",
                "dik": 1,
            }
            if edge == "hold":
                wire["hold_s"] = 1.0
            if edge == "press":
                wire["hold_ttl_s"] = 1.0
            self.assertEqual(loopback.validate_command_args(TOOL, wire), (True, None))
        for wire in (
            {"trigger_kind": "input", "trigger_edge": "click", "name": "UAGear"},
            {"trigger_kind": "input", "trigger_edge": "release"},
        ):
            with self.subTest(wire=wire):
                self.assertEqual(
                    loopback.validate_command_args(TOOL, wire), (False, "bad_args")
                )


class CapabilityCensusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = CLIENT_PATH.read_text(encoding="utf-8")

    def test_appended_bit_mask_and_fixture(self) -> None:
        self.assertEqual(CLIENT_CAPABILITY_BITS[-1], COMMAND)
        self.assertEqual(len(CLIENT_CAPABILITY_BITS), 50)
        self.assertIsNone(_BRIDGE_COMMAND_TOOLS["client"][COMMAND])
        names, reason = parse_capability_mask("client", "1.3ffffffffffff")
        self.assertEqual(reason, "ok")
        self.assertIn(COMMAND, names or ())
        self.assertEqual(
            encode_capability_mask("client", CLIENT_CAPABILITY_BITS), "1.3ffffffffffff"
        )
        fixture = json.loads(CENSUS_FIXTURE.read_text(encoding="utf-8"))
        self.assertIn(COMMAND, fixture["peers"]["client"])
        self.assertIsNone(fixture["peers"]["client"][COMMAND])
        self.assertIn('CLIENT_POLL_CAPS_MASK = "1.3ffffffffffff";', self.client)
        self.assertIn(COMMAND, announced_caps(self.client))
        self.assertEqual(set(announced_caps(self.client)), set(dispatch_census(self.client)))

    def test_never_gated_as_a_tool_and_mapped_to_none(self) -> None:
        self.assertEqual(loopback._CLIENT_ANNOUNCED_COMMANDS[COMMAND], "bridge_capability_missing")
        # Not in _TOOL_NEEDS_COMMAND: kind=key must work on a 2.0 addon.
        self.assertNotIn(
            "input_trigger", bridge_readiness._TOOL_NEEDS_COMMAND.get("client", {})
        )


class OverrideSourceContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = OVERRIDE_PATH.read_text(encoding="utf-8")
        self.client = CLIENT_PATH.read_text(encoding="utf-8")
        self.code = _without_comments(self.source)

    def test_every_engine_symbol_is_inside_the_input_override_ifdef(self) -> None:
        self.assertIn("#ifdef INPUT_OVERRIDE", self.source)
        flags = _ifdef_map(self.source)
        for symbol in ENGINE_SYMBOLS:
            with self.subTest(symbol=symbol):
                positions = _all_occurrences(self.code, symbol)
                self.assertTrue(positions, f"{symbol} never used")
                for position in positions:
                    self.assertTrue(flags[position], f"{symbol} outside #ifdef INPUT_OVERRIDE")
        for symbol in ("ForceEnable", "ForceDisable", "SyncedRemoveAllOverrides", ".Lock(", ".Unlock(", "Supress"):
            with self.subTest(forbidden=symbol):
                self.assertNotIn(symbol, self.code)
        # The readers that stay 0 are not called and not answered any more.
        for symbol in DROPPED_READERS:
            with self.subTest(reader=symbol):
                self.assertNotIn(symbol, self.code)

    def test_apply_and_remove_are_the_only_callers(self) -> None:
        self.assertEqual(self.code.count("SyncedOverride("), 1)
        self.assertEqual(self.code.count("SyncedRemoveOverride("), 1)
        apply_one = _method_body(self.source, APPLY_ONE)
        remove_one = _method_body(self.source, REMOVE_ONE)
        self.assertIn("SyncedOverride(", apply_one)
        self.assertIn("SyncedRemoveOverride(", remove_one)
        # One apply per action and one remove per action; the whole file.
        self.assertEqual(self.code.count("ApplyOne("), 3)
        self.assertEqual(self.code.count("RemoveOne("), 4)

    def test_a_build_without_input_override_answers_unavailable(self) -> None:
        available = _method_body(self.source, AVAILABLE)
        self.assertIn("#ifdef INPUT_OVERRIDE", available)
        dispatch = _method_body(self.client, DISPATCH)
        self.assertIn('result.error = "input_override_unavailable";',
                      _if_body(dispatch, "!MCPInputOverrideControl.Available()"))

    def test_every_name_is_resolved_before_anything_is_applied(self) -> None:
        dispatch = _method_body(self.client, DISPATCH)
        _in_order(
            self,
            dispatch,
            "api.GetInputByName(name)",
            "if (resolvedId < 0)",
            'result.error = "input_locked";',
            "MCPInputOverrideControl.Apply(player, edge, dueS, names, values, ids, true);",
        )
        self.assertEqual(dispatch.count("MCPInputOverrideControl.Apply("), 1)
        self.assertEqual(self.client.count('"input_denied"'), 0)
        self.assertEqual(self.client.count("input_not_drivable"), 0)
        self.assertEqual(self.client.count("no_local_setter"), 0)
        self.assertNotIn("IsVanillaForcedInput", self.client)
        self.assertNotIn("DispatchInputTriggerInput", self.client)

    def test_a_refusal_rolls_back_what_this_call_applied(self) -> None:
        dispatch = _method_body(self.client, DISPATCH)
        refused = _if_body(dispatch, 'refused != ""')
        self.assertIn('result.error = "input_override_refused";', refused)
        apply = _method_body(self.source, APPLY)
        _in_order(
            self,
            apply,
            "if (!ApplyOne(player, name, values.Get(i)))",
            "refused = name;",
            "break;",
            "while (i < appliedNames.Count())",
            "RemoveOne(player, name);",
            "ApplyOne(player, name, s_Values.Get(j));",
            "return refused;",
        )
        # Only after the whole new map applied: the dropped actions go, the
        # new map becomes the held state and a new generation starts.
        _in_order(
            self,
            apply,
            "while (i < appliedNames.Count())",
            "s_Gen = s_Gen + 1;",
            "s_Held = true;",
            "return \"\";",
        )

    def test_nothing_is_held_without_a_release_on_every_path(self) -> None:
        maintain = _method_body(self.source, MAINTAIN)
        for guard in ("!live", "live != s_Player", "!live.IsAlive()"):
            with self.subTest(guard=guard):
                self.assertIn('ReleaseAll("player_changed");', _if_body(maintain, guard))
        click = _if_body(maintain, 's_Edge == "click"')
        _in_order(self, click, "if (MCPWeaponControl.HandlerTick() <= s_PressHandlerTick)", "TakeReadings();", 'ReleaseAll("phase");')
        hold = _if_body(maintain, 's_Edge == "hold"')
        _in_order(self, hold, "TakeReadings();", 'ReleaseAll("phase");')
        _in_order(
            self,
            maintain,
            'if (s_Edge == "click")',
            "if (GetGame().GetTickTime() < s_DueS)",
            'if (s_Edge == "hold")',
            'ReleaseAll("ttl");',
        )
        release = _method_body(self.source, RELEASE_ALL)
        _in_order(
            self,
            release,
            "if (!s_Held)",
            "s_Held = false;",
            "s_Player = null;",
            "s_ReleasedBy = why;",
            "RemoveAll(owner);",
        )
        restore = _method_body(self.client, "protected void RestoreGameplay()")
        _in_order(self, restore, 'MCPInputOverrideControl.ReleaseAll("restore");', "if (!GetGame())")
        shutdown = _method_body(self.client, "void Shutdown()")
        _in_order(
            self,
            shutdown,
            'MCPInputOverrideControl.ReleaseAll("shutdown");',
            "RestoreGameplay();",
        )
        close = _method_body(self.client, "protected bool DispatchLeaseCloseClient(MCPCommand command, MCPResult result)")
        _in_order(
            self,
            close,
            'MCPInputTriggerControl.ReleaseAll("shutdown");',
            'MCPInputOverrideControl.ReleaseAll("shutdown");',
            "StopCameraPath();",
        )
        census = _method_body(self.client, "protected MCPLeaseCloseCensus BuildLeaseCloseCensus(MCPArgs closeArgs)")
        self.assertIn(
            'AddCloseEntry(census, "input_override", MCPInputOverrideControl.IsHeld(), "input_override");',
            census,
        )
        causes = set(re.findall(r'ReleaseAll\("(\w+)"\)', _without_comments(self.source)))
        causes |= set(
            re.findall(r'MCPInputOverrideControl\.ReleaseAll\("(\w+)"\)', self.client)
        )
        self.assertEqual(
            causes, {"phase", "ttl", "restore", "player_changed", "shutdown"}
        )

    def test_readings_are_taken_while_the_override_is_held(self) -> None:
        take = _method_body(self.source, TAKE_READINGS)
        self.assertIn("if (!s_Held)", take)
        self.assertIn("GetGame().IsAppActive()", take)
        self.assertIn("s_ReadingsGen = s_Gen;", take)
        # The readers read 0 even when the action works: their calls and the
        # locals only they used are gone.
        self.assertIsNone(
            re.search(
                r"\b(iface|api|input|UAInputAPI|UAInput|SyncedValue|LocalValue)\b",
                _without_comments(take),
            )
        )
        self.assertNotIn("#ifdef INPUT_OVERRIDE", take)
        maintain = _method_body(self.source, MAINTAIN)
        # A press takes its readings while held; hold and click before the release.
        self.assertIn(
            "TakeReadings();",
            _if_body(maintain, 's_Edge == "press" && s_ReadingsGen != s_Gen'),
        )
        _in_order(
            self,
            maintain,
            "if (GetGame().GetTickTime() < s_DueS)",
            'if (s_Edge == "hold")',
            'ReleaseAll("ttl");',
        )
        process = _method_body(self.client, PROCESS)
        self.assertIn("MCPInputOverrideControl.ReadingsFor(job.generation)", process)
        self.assertIn("CopyInputOverrideReadings(job.input_trigger);", process)
        self.assertNotIn("ReleaseAll(", take)
        # The reading is built from the held map, and the reply copies it.
        self.assertIn("s_Values.Get(i)", take)
        self.assertIn("s_Ids.Get(i)", take)

    def test_release_is_busy_while_an_override_job_is_pending(self) -> None:
        release = _method_body(self.client, RELEASE)
        busy = _if_body(
            release,
            'heldEdge == "click" || heldEdge == "hold" || m_JobRunner.CountOfKind("input_override") > 0',
        )
        self.assertIn('result.error = "input_trigger_busy";', busy)
        self.assertIn("if (heldEdge == \"press\")", release)

    def test_on_tick_and_the_job_hooks(self) -> None:
        on_tick = _method_body(self.client, "void OnTick(float timeslice)")
        _in_order(
            self,
            on_tick,
            "MCPInputTriggerControl.MaintainFromTick();",
            "MCPInputOverrideControl.MaintainFromTick(overrideLive);",
            "m_JobRunner.Tick(timeslice, this);",
        )
        process_job = _method_body(self.client, "override bool MCP_ProcessJob(MCPJob job)")
        self.assertEqual(
            _if_body(process_job, 'job.kind == "input_override"').strip(),
            "return ProcessInputOverrideJob(job);",
        )
        success = _method_body(self.client, "override void MCP_PostJobSuccess(MCPJob job)")
        self.assertIn(
            "PostInputOverrideJob(job);", _if_body(success, 'job.kind == "input_override"')
        )
        failure = _method_body(self.client, "override void MCP_PostJobFailure(MCPJob job)")
        self.assertIn(
            "PostInputOverrideJob(job);",
            _if_body(failure, 'job && job.kind == "input_override"'),
        )
        timeout = _method_body(self.client, "override void MCP_PostJobTimeout(MCPJob job)")
        self.assertIn(
            "PostInputOverrideTimeout(job);",
            _if_body(timeout, 'job.kind == "input_override"'),
        )
        late = _method_body(self.client, TIMEOUT)
        self.assertEqual(
            _if_body(
                late,
                "MCPInputOverrideControl.IsHeld() && MCPInputOverrideControl.Generation() == job.generation",
            ).strip(),
            'MCPInputOverrideControl.ReleaseAll("ttl");',
        )
        self.assertIn('job.error = "aborted";', late)

    def test_the_click_waits_for_a_command_handler_tick_with_a_fail_closed_deadline(self) -> None:
        # A modded class compiles only in the module that declares its class:
        # PlayerBase lives in 4_World, so the click's CommandHandler counter
        # belongs to MCPWeaponControl there. MCPWeaponControl.SimTick only
        # advances while that control is busy (MCP_Weapon.c:1741-1755), so
        # the counter is its own and counts every local CommandHandler tick.
        self.assertNotIn("modded class", self.code)
        self.assertNotIn("CommandHandler(", self.code)
        self.assertNotIn("s_HandlerTick", self.source)
        weapon = WEAPON_PATH.read_text(encoding="utf-8")
        hook = _method_body(weapon, WEAPON_COMMAND)
        local_tick = _if_body(hook, "this == live")
        _in_order(
            self,
            hook,
            "super.CommandHandler(pDt, pCurrentCommandID, pCurrentCommandFinished);",
            "MCPWeaponControl.CountHandlerTick();",
            "if (!MCPWeaponControl.IsBusy())",
        )
        self.assertIn("MCPWeaponControl.CountHandlerTick();", local_tick)
        self.assertIn("MCPLookAtControl.OnCommandHandler(live, pDt);", local_tick)
        counter = _method_body(weapon, COUNT_HANDLER)
        self.assertEqual(counter.strip(), "s_HandlerTick = s_HandlerTick + 1;")
        self.assertEqual(_method_body(weapon, HANDLER_TICK).strip(), "return s_HandlerTick;")
        sim = _method_body(weapon, "static void OnCommandHandler(PlayerBase player)")
        self.assertIn("s_SimTick = s_SimTick + 1;", sim)
        apply = _method_body(self.source, APPLY)
        self.assertIn("s_PressHandlerTick = MCPWeaponControl.HandlerTick();", apply)
        maintain = _method_body(self.source, MAINTAIN)
        click = _if_body(maintain, 's_Edge == "click"')
        _in_order(self, click, "if (MCPWeaponControl.HandlerTick() <= s_PressHandlerTick)", "TakeReadings();", 'ReleaseAll("phase");')
        dispatch = _method_body(self.client, DISPATCH)
        click_deadline = _if_body(dispatch, 'edge == "click"')
        self.assertIn("job.deadline_s = m_JobRunner.GetElapsedS() + WEAPON_READ_TIMEOUT_S;", click_deadline)

    def test_locals_are_declared_at_the_top_and_no_ternary(self) -> None:
        local = re.compile(
            r"^\s*(?:string|int|float|bool|PlayerBase|MCPArgs|MCPJob|MCPResult|MCPInputTrigger|"
            r"MCPInputOverrideReading|UAInputAPI|UAInput|UAInterface)\s+(\w+)\s*(?:=[^;]*)?;\s*$"
        )
        for signature in (
            DISPATCH,
            RELEASE,
            REFUSAL,
            FILL,
            COPY,
            PROCESS,
            POST,
            TIMEOUT,
            APPLY_ONE,
            REMOVE_ONE,
            APPLY,
            RELEASE_ALL,
            TAKE_READINGS,
            MAINTAIN,
        ):
            client_methods = (DISPATCH, RELEASE, REFUSAL, FILL, COPY, PROCESS, POST, TIMEOUT)
            body = self.client if signature in client_methods else self.source
            with self.subTest(method=signature):
                text = _method_body(body, signature)
                self.assertIsNone(re.search(r"(?<![.\w])local\b", _without_comments(text)))
                if "#ifdef" in text:
                    # The INPUT_OVERRIDE-only declarations must stay inside
                    # the guard (UAInterface does not exist on a retail build).
                    continue
                statement_seen = False
                names: list[str] = []
                for raw in _without_comments(text).splitlines():
                    line = raw.strip()
                    if not line or line in ("{", "}"):
                        continue
                    match = local.match(raw)
                    if match is None:
                        statement_seen = True
                        continue
                    if statement_seen:
                        raise AssertionError(f"declaration after a statement: {line}")
                    self.assertNotIn(match.group(1), names)
                    names.append(match.group(1))

    def test_dispatch_and_census_name_the_command(self) -> None:
        names = dispatch_census(self.client)
        self.assertIn(COMMAND, names)
        self.assertEqual(names[-1], "ui_dialog")
        dispatch = _method_body(self.client, "protected void Dispatch(MCPCommand command)")
        branch = _if_body(dispatch, f'command.cmd == "{COMMAND}"')
        self.assertEqual(branch.strip(), "postNow = DispatchInputOverride(command, result);")
        self.assertEqual(_method_body(self.client, DISPATCH).count('"input_override_unavailable"'), 1)

    def test_the_server_dispatch_validates_everything_before_it_holds_anything(self) -> None:
        bridge = BRIDGE_PATH.read_text(encoding="utf-8")
        code = _without_comments(bridge)
        # No engine call on the server, no engine-only refusal either.
        for symbol in (
            "SyncedOverride",
            "SyncedRemoveOverride",
            "GetInputInterface",
            "OverrideInputType",
            "input_override_refused",
            "input_override_unavailable",
        ):
            with self.subTest(symbol=symbol):
                self.assertNotIn(symbol, code)
        dispatch = _method_body(bridge, SERVER_DISPATCH)
        _in_order(
            self,
            dispatch,
            'if (edge != "press" && edge != "release")',
            "if (!IsPrintableInputName(name) || !IsFiniteFloat(values.Get(i)))",
            "api = GetUApi();",
            'result.error = "input_api_unavailable";',
            "api.GetInputByName(name)",
            'result.error = "input_unknown";',
            "if (resolvedId < 0)",
        )
        press = dispatch[dispatch.index("api = GetUApi();") :]
        _in_order(
            self,
            press,
            "api = GetUApi();",
            "api.GetInputByName(name)",
            "if (resolvedId < 0)",
            "ResolvePlayer(args, playerError)",
            'if (playerError != "")',
            "MCPInputOverrideControl.Apply(player, edge, dueS, names, values, ids, false);",
            "reply.press_tick = MCPInputOverrideControl.PressTick();",
            "reply.release_due_s = dueS;",
            "result.ok = true;",
        )
        self.assertTrue(press.rstrip().endswith("return true;"), press[-120:])
        # The release resolves its player before it lets go too.
        self.assertIn(
            "ResolvePlayer(args, playerError)",
            _if_body(dispatch, 'edge == "release"'),
        )
        # IsLocked is the client UI lock and is not read on the server.
        self.assertNotIn("IsLocked", dispatch)
        self.assertEqual(dispatch.count("MCPInputOverrideControl.Apply("), 1)
        self.assertEqual(dispatch.count('"input_unknown"'), 2)
        # Answered in the tick of the command: no job waits for it.
        self.assertNotIn("m_JobRunner", dispatch)
        self.assertNotIn("MCPJob", dispatch)
        self.assertNotIn("deadline_s", dispatch)
        # The other two phases were refused before anything ran.
        self.assertIn('reply.window_active = false;', dispatch)

    def test_the_server_dispatch_is_a_branch_of_dispatch_and_its_release_lets_go(self) -> None:
        bridge = BRIDGE_PATH.read_text(encoding="utf-8")
        dispatch = _method_body(bridge, "protected void Dispatch(MCPCommand command)")
        branch = _if_body(dispatch, f'command.cmd == "{SERVER_COMMAND}"')
        self.assertEqual(branch.strip(), "postNow = DispatchInputOverrideServer(command, result);")
        release = _method_body(bridge, SERVER_RELEASE)
        busy = _if_body(release, 'heldEdge == "click" || heldEdge == "hold"')
        self.assertIn('result.error = "input_trigger_busy";', busy)
        press = _if_body(release, 'heldEdge == "press"')
        _in_order(
            self,
            press,
            'MCPInputOverrideControl.ReleaseAll("phase");',
            "reply.released_by = MCPInputOverrideControl.ReleasedBy();",
            "reply.release_tick = MCPInputOverrideControl.ReleaseTick();",
            "result.ok = true;",
        )
        self.assertIn("if (MCPInputOverrideControl.HasLastRelease())", release)
        self.assertIn('result.error = "not_held";', release)
        add = _method_body(bridge, SERVER_ADD)
        self.assertIn("reply.inputs.Insert(reading);", add)

    def test_the_server_keeps_its_held_player_alive_from_its_own_tick(self) -> None:
        bridge = BRIDGE_PATH.read_text(encoding="utf-8")
        on_tick = _method_body(bridge, "void OnTick(float timeslice)")
        _in_order(
            self,
            on_tick,
            "overrideLive = MCPInputOverrideControl.HeldPlayer();",
            "if (overrideLive && (!overrideLive.GetIdentity() || overrideLive.IsPlayerDisconnected()))",
            "overrideLive = null;",
            "MCPInputOverrideControl.MaintainFromTick(overrideLive);",
            "if (!m_Configured)",
        )
        # The client hands the local player to the same maintain, and asks the
        # engine for it only while something is held.
        client_tick = _method_body(self.client, "void OnTick(float timeslice)")
        _in_order(
            self,
            client_tick,
            "if (MCPInputOverrideControl.IsHeld() && GetGame())",
            "overrideLive = PlayerBase.Cast(GetGame().GetPlayer());",
            "MCPInputOverrideControl.MaintainFromTick(overrideLive);",
        )
        maintain = _method_body(self.source, MAINTAIN)
        self.assertNotIn("GetGame().GetPlayer()", maintain)
        held_player = _method_body(self.source, HELD_PLAYER)
        self.assertIn("if (!s_Held)", held_player)
        self.assertIn("return s_Player;", held_player)

    def test_the_server_releases_on_lease_close_and_shutdown(self) -> None:
        bridge = BRIDGE_PATH.read_text(encoding="utf-8")
        close = _method_body(bridge, "protected bool DispatchLeaseClose(MCPCommand command, MCPResult result)")
        _in_order(
            self,
            close,
            'MCPPlayersKinematics.Abort("lease_close");',
            'MCPInputOverrideControl.ReleaseAll("restore");',
        )
        census = _method_body(bridge, "protected MCPLeaseCloseCensus BuildLeaseCloseCensus(MCPArgs closeArgs)")
        self.assertIn(
            'AddCloseEntry(census, "input_override", MCPInputOverrideControl.IsHeld(), "input_override");',
            census,
        )
        shutdown = _method_body(bridge, "void Shutdown()")
        _in_order(
            self,
            shutdown,
            'MCPPlayersKinematics.Abort("shutdown");',
            'MCPInputOverrideControl.ReleaseAll("shutdown");',
        )

    def test_reply_class_drops_the_old_refusal_and_carries_the_readings(self) -> None:
        messages = MESSAGES_PATH.read_text(encoding="utf-8")
        members = _class_members(messages, "MCPInputTrigger")
        names = [name for _type, name in members]
        for dropped in ("name", "input_id", "exists", "locked", "in_active_inputs", "reason"):
            with self.subTest(dropped=dropped):
                self.assertNotIn(dropped, names)
        self.assertIn("inputs", names)
        self.assertIn("window_active", names)
        readings = _class_members(messages, "MCPInputOverrideReading")
        self.assertEqual(
            readings,
            [
                ("string", "name"),
                ("int", "input_id"),
                ("float", "value"),
            ],
        )
        for dropped in ("synced", "synced_any_focus", "local_value"):
            with self.subTest(dropped=dropped):
                self.assertNotIn(dropped, [name for _type, name in readings])
                self.assertNotIn(dropped, MESSAGES_PATH.read_text(encoding="utf-8"))
        for member_type, _name in readings:
            self.assertIn(member_type, ("string", "int", "float", "bool"))
        args = _class_members(messages, "MCPArgs")
        self.assertEqual(args.count(("ref array<string>", "input_names")), 1)
        self.assertEqual(args.count(("ref array<float>", "input_values")), 1)
        self.assertIn("input_trigger", result_prune.PRUNABLE_FIELDS)


class HeldInputSourceContractTest(unittest.TestCase):
    """MCPHeldInput: the table a mod asks, since an override is invisible to it."""

    def setUp(self) -> None:
        self.source = HELD_PATH.read_text(encoding="utf-8")
        self.code = _without_comments(self.source)
        self.override = _without_comments(OVERRIDE_PATH.read_text(encoding="utf-8"))

    def test_the_mod_facing_class_has_the_exact_signatures(self) -> None:
        self.assertEqual(HELD_PATH.parent.name, "4_World")
        body = _block_after(
            _without_comments(self.source), self.source.index("class MCPHeldInput")
        )
        fields = [
            line.strip()
            for line in body.splitlines()
            if line.startswith("\t") and not line.startswith("\t\t") and line.strip().endswith(";")
        ]
        self.assertEqual(
            fields,
            ["protected static Man s_Player;", "protected static ref map<string, float> s_Values;"],
        )
        self.assertEqual(self.source.count(GET_HELD), 1)
        self.assertIn(
            "//! True while dayz-mcp holds this action for this player on this side; "
            "value is then the held value.",
            self.source,
        )
        self.assertEqual(self.source.count(HOLD_HELD), 1)
        self.assertEqual(self.source.count(CLEAR_HELD), 1)
        # The header says what the class is for and that Get is all a mod needs.
        header = self.source[: self.source.index("class MCPHeldInput")]
        self.assertIn("MCPHeldInput.Get", header)

    def test_get_only_reads_the_table_and_never_touches_the_engine(self) -> None:
        body = _method_body(self.source, GET_HELD)
        self.assertIn("s_Values.Contains(action)", body)
        self.assertIn("s_Values.Get(action)", body)
        for symbol in (
            "Synced",
            "LocalValue",
            "GetInputInterface",
            "UAInput",
            "GetUApi",
            "GetGame",
            "IsAppActive",
            "ForceEnable",
        ):
            with self.subTest(symbol=symbol):
                self.assertNotIn(symbol, self.code)

    def test_hold_and_clear_are_called_only_by_the_override_control(self) -> None:
        callers = []
        for path in sorted(SCRIPTS.rglob("*.c")):
            text = _without_comments(path.read_text(encoding="utf-8"))
            if "MCPHeldInput." in text:
                callers.append(path.name)
        self.assertEqual(callers, ["MCP_InputOverride.c"])
        self.assertEqual(self.override.count("MCPHeldInput.Hold("), 1)
        self.assertEqual(self.override.count("MCPHeldInput.Clear("), 1)

    def test_apply_holds_the_table_once_the_whole_map_is_applied(self) -> None:
        apply = _method_body(self.override, APPLY)
        self.assertEqual(apply.count("MCPHeldInput.Hold("), 1)
        _in_order(
            self,
            apply,
            "s_Held = true;",
            "MCPHeldInput.Hold(player, s_Names, s_Values);",
            'return "";',
        )
        self.assertNotIn("MCPHeldInput.", _if_body(apply, 'refused != ""'))
        release = _method_body(self.override, RELEASE_ALL)
        self.assertEqual(release.count("MCPHeldInput.Clear();"), 1)
        _in_order(self, release, "s_Held = false;", "MCPHeldInput.Clear();")

    def test_config_declares_the_define_a_mod_guards_its_call_with(self) -> None:
        config = (addon_root() / "config.cpp").read_text(encoding="utf-8")
        clean = _without_comments(config)
        mods = _block_after(clean, clean.index("class CfgMods"))
        dayz = mods[mods.index("class DayZ_MCP") :]
        body = _block_after(dayz, 0)
        self.assertIn('defines[] = {"DAYZ_MCP_HELD_INPUT"};', body)


class _HeldTable:
    """map<string, float> with the methods MCPHeldInput calls."""

    def __init__(self) -> None:
        self.entries: dict[str, float] = {}

    def Set(self, key: EnforceString, value: float) -> None:
        self.entries[key.text] = float(value)

    def Contains(self, key: EnforceString) -> bool:
        return key.text in self.entries

    def Get(self, key: EnforceString) -> float:
        return self.entries.get(key.text, 0.0)


class _HeldRuntime:
    """The real Get, Hold and Clear of MCP_HeldInput.c as Python."""

    def __init__(self) -> None:
        self.namespace: dict[str, typing.Any] = {
            "array": EnforceArray,
            "map": _HeldTable,
            "s_Player": None,
            "s_Values": None,
        }
        source = HELD_PATH.read_text(encoding="utf-8")
        for signature in (GET_HELD, HOLD_HELD, CLEAR_HELD):
            translate(source, signature, self.namespace, members=("s_Player", "s_Values"))

    def Get(self, player: object, action: str) -> tuple[bool, float]:
        found, value = self.namespace["Get"](player, _s(action))
        return bool(found), float(value)

    def Hold(self, player: object, names: list[str], values: list[float]) -> None:
        self.namespace["Hold"](
            player,
            _arr(_s(name) for name in names),
            _arr(float(value) for value in values),
        )

    def Clear(self) -> None:
        self.namespace["Clear"]()


class HeldInputRuntimeTest(unittest.TestCase):
    """A mod asks Get; only that player and only the held actions answer."""

    def setUp(self) -> None:
        self.runtime = _HeldRuntime()
        self.player = object()
        self.other = object()

    def test_get_is_false_with_player_null_and_with_nothing_held(self) -> None:
        self.assertEqual(self.runtime.Get(None, "UAA"), (False, 0.0))
        self.assertEqual(self.runtime.Get(self.player, "UAA"), (False, 0.0))

    def test_get_answers_the_held_value_for_that_player_and_that_action(self) -> None:
        self.runtime.Hold(self.player, ["UAA", "UAB"], [1.0, 0.5])
        self.assertEqual(self.runtime.Get(self.player, "UAA"), (True, 1.0))
        self.assertEqual(self.runtime.Get(self.player, "UAB"), (True, 0.5))
        self.assertEqual(self.runtime.Get(self.player, "UAC"), (False, 0.0))
        self.assertEqual(self.runtime.Get(self.other, "UAA"), (False, 0.0))
        self.assertEqual(self.runtime.Get(None, "UAA"), (False, 0.0))

    def test_hold_replaces_the_whole_table_and_clear_empties_it(self) -> None:
        self.runtime.Hold(self.player, ["UAA", "UAB"], [1.0, 0.5])
        self.runtime.Hold(self.player, ["UAB"], [2.0])
        self.assertEqual(self.runtime.Get(self.player, "UAA"), (False, 0.0))
        self.assertEqual(self.runtime.Get(self.player, "UAB"), (True, 2.0))
        self.runtime.Clear()
        self.assertEqual(self.runtime.Get(self.player, "UAB"), (False, 0.0))


_OVERRIDE_MEMBERS = (
    "s_Tick",
    "s_Held",
    "s_Engine",
    "s_Edge",
    "s_PressTick",
    "s_DueS",
    "s_Player",
    "s_Gen",
    "s_Names",
    "s_Values",
    "s_Ids",
    "s_PressHandlerTick",
    "s_ReleasedGen",
    "s_ReleasedBy",
    "s_ReleaseTick",
    "s_ReadingsGen",
    "s_ReadingsWindow",
    "s_Readings",
)


def _s(value: str) -> EnforceString:
    return EnforceString.of(value)


def _arr(values: typing.Iterable[object]) -> EnforceArray:
    return EnforceArray(list(values))


def _unconditional_source(source: str) -> str:
    """The file with the INPUT_OVERRIDE guards removed, for the DayZDiag build."""
    return "\n".join(
        line
        for line in source.splitlines()
        if not line.strip().startswith(("#ifdef INPUT_OVERRIDE", "#endif"))
    )


class _FakeInterface:
    def __init__(self, refuses: tuple[str, ...] = ()) -> None:
        self.values: dict[str, float] = {}
        self.refuses = set(refuses)
        self.removes: list[str] = []

    def SyncedOverride(self, name: EnforceString, value: float, kind: object, one_time: bool) -> bool:
        if name.text in self.refuses:
            return False
        self.values[name.text] = float(value)
        return True

    def SyncedRemoveOverride(self, name: EnforceString) -> None:
        self.removes.append(name.text)
        self.values.pop(name.text, None)


class _FakePlayer:
    def __init__(self, refuses: tuple[str, ...] = (), alive: bool = True) -> None:
        self.iface = _FakeInterface(refuses)
        self.alive = alive

    def GetInputInterface(self) -> _FakeInterface:
        return self.iface

    def IsAlive(self) -> bool:
        return self.alive


class _FakeHeldInput:
    """Stands for MCPHeldInput: Hold replaces the whole table, Clear empties it."""

    def __init__(self) -> None:
        self.holds: list[tuple[object, list[str], list[float]]] = []
        self.clears = 0
        self.player: object = None
        self.values: dict[str, float] = {}

    def Hold(self, player: object, names: EnforceArray, values: EnforceArray) -> None:
        self.holds.append((player, [name.text for name in names], list(values)))
        self.player = player
        self.values = {name.text: float(value) for name, value in zip(names, values)}

    def Clear(self) -> None:
        self.clears += 1
        self.player = None
        self.values = {}


class _OverrideRuntime:
    """The real Apply, ApplyOne, RemoveOne, HeldIndex and ReleaseAll as Python."""

    def __init__(self) -> None:
        self.held_input = _FakeHeldInput()
        namespace: dict[str, object] = {
            "array": EnforceArray,
            "OverrideInputType": SimpleNamespace(HOLD="HOLD"),
            "MCPWeaponControl": SimpleNamespace(HandlerTick=lambda: 0),
            "MCPInputOverrideReading": type("MCPInputOverrideReading", (), {}),
            "MCPHeldInput": self.held_input,
            "s_Tick": 0,
            "s_Held": False,
            "s_Engine": False,
            "s_Edge": _s(""),
            "s_PressTick": 0,
            "s_DueS": -1.0,
            "s_Player": None,
            "s_Gen": 0,
            "s_Names": None,
            "s_Values": None,
            "s_Ids": None,
            "s_PressHandlerTick": 0,
            "s_ReleasedGen": 0,
            "s_ReleasedBy": _s(""),
            "s_ReleaseTick": 0,
            "s_ReadingsGen": 0,
            "s_ReadingsWindow": False,
            "s_Readings": None,
        }
        source = _unconditional_source(OVERRIDE_PATH.read_text(encoding="utf-8"))
        for signature, class_types in (
            (HELD_INDEX, ()),
            (APPLY_ONE, ("UAInterface",)),
            (REMOVE_ONE, ("UAInterface",)),
            (REMOVE_ALL, ("PlayerBase",)),
            (APPLY, ("array",)),
            (RELEASE_ALL, ("PlayerBase",)),
        ):
            translate(
                source,
                signature,
                namespace,
                class_types=class_types,
                members=_OVERRIDE_MEMBERS,
            )
        self.namespace = namespace
        self.now = 0.0
        namespace["GetGame"] = lambda: SimpleNamespace(
            IsAppActive=lambda: True,
            GetTickTime=lambda: self.now,
            GetPlayer=lambda: None,
        )
        for signature, class_types in (
            (TAKE_READINGS, ("MCPInputOverrideReading",)),
            (MAINTAIN, ("PlayerBase",)),
        ):
            translate(
                source,
                signature,
                namespace,
                class_types=class_types,
                members=_OVERRIDE_MEMBERS,
            )

    def Maintain(self, live: object) -> None:
        self.namespace["MaintainFromTick"](live)

    def Apply(
        self,
        player: object,
        edge: str,
        due_s: float,
        names: list[str],
        values: list[float],
        ids: list[int],
        engine: bool = True,
    ) -> str:
        applied = self.namespace["Apply"](
            player,
            _s(edge),
            due_s,
            _arr(_s(name) for name in names),
            _arr(float(value) for value in values),
            _arr(int(item) for item in ids),
            bool(engine),
        )
        return applied.text

    def ReleaseAll(self, why: str) -> None:
        self.namespace["ReleaseAll"](_s(why))

    def held(self) -> bool:
        return bool(self.namespace["s_Held"])


class OverrideRuntimeTest(unittest.TestCase):
    """The rollback and release paths run, not just their source contracts."""

    def test_a_refused_map_after_a_release_removes_the_action_instead_of_restoring_it(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer(refuses=("UABad",))
        self.assertEqual(runtime.Apply(player, "click", -1.0, ["UAA"], [1.0], [10]), "")
        self.assertEqual(player.iface.values, {"UAA": 1.0})
        self.assertEqual(runtime.held_input.values, {"UAA": 1.0})
        runtime.ReleaseAll("restore")
        self.assertEqual(player.iface.values, {})
        self.assertFalse(runtime.held())
        self.assertEqual(runtime.held_input.values, {})
        refused = runtime.Apply(player, "click", -1.0, ["UAA", "UABad"], [0.5, 1.0], [10, 11])
        self.assertEqual(refused, "UABad")
        self.assertEqual(player.iface.values, {})
        self.assertFalse(runtime.held())
        # A refusal holds nothing in MCPHeldInput: the table stays empty.
        self.assertEqual(runtime.held_input.values, {})
        self.assertEqual(len(runtime.held_input.holds), 1)
        runtime.ReleaseAll("shutdown")
        self.assertEqual(player.iface.values, {})
        self.assertEqual(runtime.held_input.values, {})

    def test_a_refusal_on_a_new_player_rolls_back_that_player_and_releases_the_old_one(self) -> None:
        runtime = _OverrideRuntime()
        old_player = _FakePlayer()
        new_player = _FakePlayer(refuses=("UABad",))
        self.assertEqual(
            runtime.Apply(old_player, "press", 10.0, ["UAA", "UAB"], [1.0, 0.5], [1, 2]),
            "",
        )
        self.assertEqual(old_player.iface.values, {"UAA": 1.0, "UAB": 0.5})
        self.assertEqual(runtime.held_input.values, {"UAA": 1.0, "UAB": 0.5})
        refused = runtime.Apply(new_player, "press", 20.0, ["UAA", "UABad"], [0.5, 1.0], [1, 3])
        self.assertEqual(refused, "UABad")
        self.assertEqual(new_player.iface.values, {})
        self.assertEqual(old_player.iface.values, {})
        self.assertFalse(runtime.held())
        self.assertEqual(runtime.held_input.values, {})
        self.assertEqual(runtime.held_input.player, None)

    def test_a_new_map_on_a_new_player_releases_the_old_player_first(self) -> None:
        runtime = _OverrideRuntime()
        old_player = _FakePlayer()
        new_player = _FakePlayer()
        self.assertEqual(
            runtime.Apply(old_player, "press", 10.0, ["UAA", "UAB"], [1.0, 0.5], [1, 2]),
            "",
        )
        old_gen = runtime.namespace["s_Gen"]
        self.assertEqual(
            runtime.Apply(new_player, "press", 20.0, ["UAA", "UAC"], [0.2, 0.8], [1, 3]),
            "",
        )
        self.assertEqual(old_player.iface.values, {})
        self.assertEqual(new_player.iface.values, {"UAA": 0.2, "UAC": 0.8})
        self.assertTrue(runtime.held())
        self.assertIs(runtime.namespace["s_Player"], new_player)
        self.assertEqual(runtime.held_input.player, new_player)
        self.assertEqual(runtime.held_input.values, {"UAA": 0.2, "UAC": 0.8})
        self.assertEqual(runtime.namespace["s_Gen"], old_gen + 1)
        self.assertEqual(runtime.namespace["s_ReleasedGen"], old_gen)
        self.assertEqual(runtime.namespace["s_ReleasedBy"].text, "player_changed")

    def test_a_server_only_apply_holds_the_table_and_leaves_the_engine_alone(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer()
        self.assertEqual(runtime.Apply(player, "press", 10.0, ["UAA"], [1.0], [10], False), "")
        self.assertEqual(player.iface.values, {})
        self.assertEqual(player.iface.removes, [])
        self.assertEqual(runtime.held_input.values, {"UAA": 1.0})
        self.assertTrue(runtime.held())
        self.assertFalse(runtime.namespace["s_Engine"])
        runtime.ReleaseAll("phase")
        self.assertEqual(runtime.held_input.values, {})
        self.assertEqual(player.iface.removes, [])
        self.assertFalse(runtime.held())
        self.assertFalse(runtime.namespace["s_Engine"])

    def test_a_server_press_replaces_a_client_press_in_the_same_process(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer()
        self.assertEqual(
            runtime.Apply(player, "press", 10.0, ["UAA", "UAB"], [1.0, 0.5], [1, 2], True), ""
        )
        self.assertEqual(player.iface.values, {"UAA": 1.0, "UAB": 0.5})
        self.assertTrue(runtime.namespace["s_Engine"])
        self.assertEqual(
            runtime.Apply(player, "press", 20.0, ["UAB", "UAC"], [0.2, 0.8], [2, 3], False), ""
        )
        self.assertEqual(player.iface.values, {})
        self.assertEqual(runtime.held_input.values, {"UAB": 0.2, "UAC": 0.8})
        self.assertFalse(runtime.namespace["s_Engine"])
        runtime.ReleaseAll("ttl")
        self.assertEqual(player.iface.values, {})
        self.assertEqual(runtime.held_input.values, {})
        # The engine was let go when the server press replaced the client one.
        self.assertEqual(player.iface.removes, ["UAA", "UAB"])

    def test_a_client_press_after_a_server_press_puts_the_engine_back(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer()
        self.assertEqual(runtime.Apply(player, "press", 10.0, ["UAA"], [1.0], [1], False), "")
        self.assertEqual(player.iface.values, {})
        self.assertEqual(
            runtime.Apply(player, "press", 20.0, ["UAA", "UAB"], [0.5, 0.25], [1, 2], True), ""
        )
        self.assertEqual(player.iface.values, {"UAA": 0.5, "UAB": 0.25})
        self.assertEqual(runtime.held_input.values, {"UAA": 0.5, "UAB": 0.25})
        self.assertTrue(runtime.namespace["s_Engine"])
        runtime.ReleaseAll("phase")
        self.assertEqual(player.iface.values, {})
        self.assertEqual(player.iface.removes, ["UAA", "UAB"])
        self.assertEqual(runtime.held_input.values, {})

    def test_a_refused_client_press_after_a_server_press_removes_what_it_put_in_the_engine(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer(refuses=("UABad",))
        self.assertEqual(runtime.Apply(player, "press", 10.0, ["UAA"], [1.0], [1], False), "")
        refused = runtime.Apply(player, "press", 20.0, ["UAA", "UABad"], [0.5, 1.0], [1, 2], True)
        self.assertEqual(refused, "UABad")
        self.assertEqual(player.iface.values, {})
        self.assertEqual(player.iface.removes, ["UAA"])
        self.assertEqual(runtime.held_input.values, {"UAA": 1.0})
        self.assertTrue(runtime.held())
        self.assertFalse(runtime.namespace["s_Engine"])

    def test_a_refused_client_press_restores_the_value_the_engine_already_had(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer(refuses=("UABad",))
        self.assertEqual(runtime.Apply(player, "press", 10.0, ["UAA"], [1.0], [1], True), "")
        refused = runtime.Apply(player, "press", 20.0, ["UAA", "UABad"], [0.5, 1.0], [1, 2], True)
        self.assertEqual(refused, "UABad")
        self.assertEqual(player.iface.values, {"UAA": 1.0})
        self.assertEqual(runtime.held_input.values, {"UAA": 1.0})
        self.assertTrue(runtime.namespace["s_Engine"])

    def test_the_server_press_goes_when_its_player_leaves_dies_or_the_ttl_expires(self) -> None:
        for cause in ("gone", "other", "dead", "ttl"):
            with self.subTest(cause=cause):
                runtime = _OverrideRuntime()
                player = _FakePlayer()
                self.assertEqual(
                    runtime.Apply(player, "press", 5.0, ["UAA", "UAB"], [1.0, 0.5], [1, 2], False),
                    "",
                )
                runtime.now = 1.0
                if cause == "gone":
                    runtime.Maintain(None)
                elif cause == "other":
                    runtime.Maintain(_FakePlayer())
                elif cause == "dead":
                    player.alive = False
                    runtime.Maintain(player)
                else:
                    runtime.now = 6.0
                    runtime.Maintain(player)
                self.assertFalse(runtime.held())
                self.assertEqual(runtime.held_input.values, {})
                self.assertEqual(runtime.held_input.player, None)
                if cause == "ttl":
                    self.assertEqual(runtime.namespace["s_ReleasedBy"].text, "ttl")
                else:
                    self.assertEqual(runtime.namespace["s_ReleasedBy"].text, "player_changed")

    def test_the_client_press_still_waits_for_its_ttl_and_lets_the_engine_go(self) -> None:
        runtime = _OverrideRuntime()
        player = _FakePlayer()
        self.assertEqual(runtime.Apply(player, "press", 5.0, ["UAA"], [1.0], [1], True), "")
        runtime.now = 1.0
        runtime.Maintain(player)
        self.assertTrue(runtime.held())
        self.assertEqual(player.iface.values, {"UAA": 1.0})
        runtime.now = 6.0
        runtime.Maintain(player)
        self.assertFalse(runtime.held())
        self.assertEqual(player.iface.values, {})
        self.assertEqual(player.iface.removes, ["UAA"])
        self.assertEqual(runtime.held_input.values, {})
        self.assertEqual(runtime.namespace["s_ReleasedBy"].text, "ttl")
        # A press still held by the server is not released by a client tick
        # that asks for the same player: both bridges pass the same player.
        runtime2 = _OverrideRuntime()
        other = _FakePlayer()
        self.assertEqual(runtime2.Apply(other, "press", 5.0, ["UAA"], [1.0], [1], False), "")
        runtime2.Maintain(other)
        self.assertTrue(runtime2.held())
        self.assertEqual(runtime2.held_input.values, {"UAA": 1.0})


class OverrideToolTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.app, self.runtime = build_app(
            ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )

    async def _description(self) -> str:
        tools = {tool.name: tool for tool in await self.app.list_tools()}
        return tools[TOOL].description or ""

    async def test_each_phase_sends_its_exact_wire_shape(self) -> None:
        cases = (
            (
                {"kind": "input", "inputs": {"UAMyAction": 2}},
                {"trigger_edge": "click", "input_names": ["UAMyAction"], "input_values": [2.0]},
                1.0,
            ),
            (
                {"kind": "input", "name": "UAMyAction"},
                {"trigger_edge": "click", "input_names": ["UAMyAction"], "input_values": [1.0]},
                1.0,
            ),
            (
                {"kind": "input", "inputs": {"UAMyCollectiveUp": 1.0, "UAMyCyclicForward": 0.3}},
                {
                    "trigger_edge": "click",
                    "input_names": ["UAMyCollectiveUp", "UAMyCyclicForward"],
                    "input_values": [1.0, 0.3],
                },
                1.0,
            ),
            (
                {"kind": "input", "inputs": {"UAMyAction": -0.5}, "phase": "hold", "hold_s": 2.5},
                {
                    "trigger_edge": "hold",
                    "input_names": ["UAMyAction"],
                    "input_values": [-0.5],
                    "hold_s": 2.5,
                },
                7.5,
            ),
            (
                {"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "press", "ttl_s": 30},
                {
                    "trigger_edge": "press",
                    "input_names": ["UAMyAction"],
                    "input_values": [1.0],
                    "hold_ttl_s": 30.0,
                },
                1.0,
            ),
            (
                {"kind": "input", "phase": "release"},
                {"trigger_edge": "release"},
                1.0,
            ),
        )
        for arguments, wire, timeout in cases:
            with self.subTest(arguments=arguments):
                call = AsyncMock(return_value={"ok": 1, TOOL: {"kind": "input"}})
                with patch.object(self.runtime, "call_bridge", new=call):
                    await self.app.call_tool(TOOL, {**arguments, "timeout_s": 1.0})
                call.assert_awaited_once_with(COMMAND, wire, "client", timeout)
                self.assertEqual(loopback.validate_command_args(COMMAND, wire), (True, None))
        # kind=key is untouched: same command, same wire shape.
        call = AsyncMock(return_value={"ok": 1, TOOL: {"kind": "key"}})
        with patch.object(self.runtime, "call_bridge", new=call):
            await self.app.call_tool(TOOL, {"kind": "key", "dik": 1, "timeout_s": 1.0})
        call.assert_awaited_once_with(
            TOOL,
            {"trigger_kind": "key", "trigger_edge": "click", "trigger_entry": "game", "dik": 1},
            "client",
            1.0,
        )

    async def test_bad_inputs_raise_before_the_bridge(self) -> None:
        cases = (
            ({"kind": "input"}, "bad_args: name"),
            ({"kind": "input", "inputs": {}}, "bad_args: inputs"),
            ({"kind": "input", "inputs": {"UA\n": 1.0}}, "bad_args: inputs"),
            ({"kind": "input", "inputs": {"a" * 129: 1.0}}, "bad_args: inputs"),
            ({"kind": "input", "inputs": {"UAMyAction": float("nan")}}, "bad_args: inputs"),
            ({"kind": "input", "inputs": {"UAMyAction": float("inf")}}, "bad_args: inputs"),
            ({"kind": "input", "name": "UAMyAction", "inputs": {"UAMyAction": 1.0}}, "bad_args: inputs"),
            ({"kind": "input", "name": "UA\n"}, "bad_args: name"),
            ({"kind": "input", "name": "a" * 129}, "bad_args: name"),
            ({"kind": "input", "name": "UAMyAction", "phase": "release"}, "bad_args: name"),
            (
                {"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "release"},
                "bad_args: inputs",
            ),
            ({"kind": "input", "name": "UAMyAction", "dik": 1}, "bad_args: dik"),
            ({"kind": "key", "dik": 1, "inputs": {"UAMyAction": 1.0}}, "bad_args: inputs"),
            ({"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "hold"}, "bad_args: hold_s"),
            ({"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "press"}, "bad_args: ttl_s"),
        )
        for arguments, prefix in cases:
            with self.subTest(arguments=arguments):
                call = AsyncMock(return_value={"ok": 1})
                with patch.object(self.runtime, "call_bridge", new=call):
                    with self.assertRaises(ToolError) as raised:
                        await self.app.call_tool(TOOL, {**arguments, "timeout_s": 1.0})
                self.assertTrue(
                    _tool_error_text(raised.exception).startswith(prefix),
                    _tool_error_text(raised.exception),
                )
                call.assert_not_awaited()
        # Pydantic refuses these before the handler.
        for arguments in (
            {"kind": "input", "inputs": {"UAMyAction": True}},
            {"kind": "input", "inputs": {"UAMyAction": "1.0"}},
            {"kind": "input", "inputs": ["UAMyAction"]},
            {"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "tap"},
        ):
            with self.subTest(arguments=arguments):
                call = AsyncMock(return_value={"ok": 1})
                with patch.object(self.runtime, "call_bridge", new=call):
                    with self.assertRaises(ToolError):
                        await self.app.call_tool(TOOL, {**arguments, "timeout_s": 1.0})
                call.assert_not_awaited()

    async def test_each_authority_goes_to_its_side_with_its_args(self) -> None:
        cases = (
            (
                {"kind": "input", "inputs": {"UAMyAction": 1.0}},
                "input_override",
                {"trigger_edge": "click", "input_names": ["UAMyAction"], "input_values": [1.0]},
                "client",
            ),
            (
                {"kind": "input", "name": "UAMyAction", "authority": "client", "uid": ""},
                "input_override",
                {"trigger_edge": "click", "input_names": ["UAMyAction"], "input_values": [1.0]},
                "client",
            ),
            (
                {
                    "kind": "input",
                    "inputs": {"UAMyCollectiveUp": 1.0, "UAMyCyclicForward": 0.3},
                    "phase": "press",
                    "ttl_s": 5.0,
                    "authority": "server",
                },
                SERVER_COMMAND,
                {
                    "trigger_edge": "press",
                    "input_names": ["UAMyCollectiveUp", "UAMyCyclicForward"],
                    "input_values": [1.0, 0.3],
                    "hold_ttl_s": 5.0,
                    "uid": "",
                },
                "server",
            ),
            (
                {
                    "kind": "input",
                    "name": "UAMyFire",
                    "phase": "press",
                    "ttl_s": 2.0,
                    "authority": "server",
                    "uid": "76561198000000000",
                },
                SERVER_COMMAND,
                {
                    "trigger_edge": "press",
                    "input_names": ["UAMyFire"],
                    "input_values": [1.0],
                    "hold_ttl_s": 2.0,
                    "uid": "76561198000000000",
                },
                "server",
            ),
            (
                {"kind": "input", "phase": "release", "authority": "server"},
                SERVER_COMMAND,
                {"trigger_edge": "release", "uid": ""},
                "server",
            ),
            (
                {
                    "kind": "input",
                    "phase": "release",
                    "authority": "server",
                    "uid": "76561198000000000",
                },
                SERVER_COMMAND,
                {"trigger_edge": "release", "uid": "76561198000000000"},
                "server",
            ),
        )
        for arguments, command, wire, peer in cases:
            with self.subTest(arguments=arguments):
                call = AsyncMock(return_value={"ok": 1, TOOL: {"kind": "input"}})
                with patch.object(self.runtime, "call_bridge", new=call):
                    await self.app.call_tool(TOOL, {**arguments, "timeout_s": 1.0})
                call.assert_awaited_once_with(command, wire, peer, 1.0)
                self.assertEqual(loopback.validate_command_args(command, wire), (True, None))
        # kind=key is still the client's alone.
        call = AsyncMock(return_value={"ok": 1, TOOL: {"kind": "key"}})
        with patch.object(self.runtime, "call_bridge", new=call):
            await self.app.call_tool(
                TOOL, {"kind": "key", "dik": 1, "authority": "client", "uid": "", "timeout_s": 1.0}
            )
        call.assert_awaited_once_with(
            TOOL,
            {"trigger_kind": "key", "trigger_edge": "click", "trigger_entry": "game", "dik": 1},
            "client",
            1.0,
        )

    async def test_authority_uid_and_server_phases_refuse_what_the_contract_refuses(self) -> None:
        cases = (
            (
                {"kind": "input", "inputs": {"UAMyAction": 1.0}, "authority": "both"},
                "bad_args: authority",
            ),
            ({"kind": "key", "dik": 1, "authority": "server"}, "bad_args: authority"),
            (
                {"kind": "key", "dik": 1, "authority": "server", "uid": "76561198000000000"},
                "bad_args: authority",
            ),
            ({"kind": "input", "inputs": {"UAMyAction": 1.0}, "uid": "76561198000000000"}, "bad_args: uid"),
            ({"kind": "key", "dik": 1, "uid": "76561198000000000"}, "bad_args: uid"),
            (
                {"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "click", "authority": "server"},
                "bad_args: phase",
            ),
            (
                {
                    "kind": "input",
                    "inputs": {"UAMyAction": 1.0},
                    "phase": "hold",
                    "hold_s": 1.0,
                    "authority": "server",
                },
                "bad_args: phase",
            ),
            (
                {"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "press", "authority": "server"},
                "bad_args: ttl_s",
            ),
            (
                {
                    "kind": "input",
                    "inputs": {"UAMyAction": 1.0},
                    "phase": "press",
                    "ttl_s": 30.5,
                    "authority": "server",
                },
                "bad_args: ttl_s",
            ),
            (
                {
                    "kind": "input",
                    "name": "UAMyAction",
                    "phase": "release",
                    "authority": "server",
                },
                "bad_args: name",
            ),
            (
                {
                    "kind": "input",
                    "inputs": {"UAMyAction": 1.0},
                    "phase": "release",
                    "authority": "server",
                },
                "bad_args: inputs",
            ),
            (
                {
                    "kind": "input",
                    "inputs": {"UAMyAction": 1.0},
                    "phase": "press",
                    "ttl_s": 5.0,
                    "hold_s": 1.0,
                    "authority": "server",
                },
                "bad_args: hold_s",
            ),
            (
                {"kind": "input", "name": "UAMyAction", "dik": 1, "authority": "server", "phase": "press", "ttl_s": 1.0},
                "bad_args: dik",
            ),
            (
                {
                    "kind": "input",
                    "name": "UAMyAction",
                    "entry": "game",
                    "authority": "server",
                    "phase": "release",
                },
                "bad_args: entry",
            ),
            ({"kind": "input", "authority": "server", "phase": "press", "ttl_s": 1.0}, "bad_args: name"),
            (
                {"kind": "input", "inputs": {}, "authority": "server", "phase": "press", "ttl_s": 1.0},
                "bad_args: inputs",
            ),
        )
        for arguments, prefix in cases:
            with self.subTest(arguments=arguments):
                call = AsyncMock(return_value={"ok": 1})
                with patch.object(self.runtime, "call_bridge", new=call):
                    with self.assertRaises(ToolError) as raised:
                        await self.app.call_tool(TOOL, {**arguments, "timeout_s": 1.0})
                text = _tool_error_text(raised.exception)
                self.assertTrue(text.startswith(prefix), text)
                call.assert_not_awaited()
                if prefix == "bad_args: phase":
                    for word in ("press", "release"):
                        self.assertIn(word, text)
        for arguments in (
            {"kind": "input", "inputs": {"UAMyAction": 1.0}, "phase": "tap", "authority": "server"},
            {"kind": "input", "inputs": {"UAMyAction": True}, "authority": "server", "phase": "press", "ttl_s": 1.0},
        ):
            with self.subTest(arguments=arguments):
                call = AsyncMock(return_value={"ok": 1})
                with patch.object(self.runtime, "call_bridge", new=call):
                    with self.assertRaises(ToolError):
                        await self.app.call_tool(TOOL, {**arguments, "timeout_s": 1.0})
                call.assert_not_awaited()

    async def test_the_answer_reaches_the_caller_with_its_readings(self) -> None:
        wire = {"ok": 1, TOOL: _answer()}
        state = SimpleNamespace(take_result=lambda *_a, **_k: json.loads(json.dumps(wire)))
        with patch.object(self.runtime, "loopback", SimpleNamespace(state=state)):
            result = await self.runtime.wait_for_result(COMMAND, 1, "client", 1.0)
        report = result[TOOL]
        self.assertEqual(report["window_active"], 1)
        self.assertEqual(report["inputs"][0]["name"], "UAMyAction")
        self.assertEqual(set(report["inputs"][0]), {"name", "input_id", "value"})

    async def test_the_refusal_names_the_action_that_failed(self) -> None:
        for code in ("input_unknown", "input_locked", "input_override_refused"):
            with self.subTest(code=code):
                wire = {
                    "ok": 0,
                    "error": code,
                    TOOL: _answer(
                        phase="click",
                        release_tick=-1,
                        released_by="",
                        window_active=0,
                        inputs=[{"name": "UAMissing", "input_id": -1, "value": 1.0}],
                    ),
                }
                self.assertEqual(
                    str(server._bridge_error(wire, COMMAND)),
                    f"{code}; observed=name=UAMissing",
                )
        # A name that is not a printable input name never crosses.
        leaky = {
            "ok": 0,
            "error": "input_unknown",
            TOOL: _answer(
                inputs=[{"name": "caller-text-7f3a\n", "input_id": -1, "value": 1.0}]
            ),
        }
        self.assertEqual(str(server._bridge_error(leaky, COMMAND)), "input_unknown")
        unavailable = {"ok": 0, "error": "input_override_unavailable", TOOL: _answer()}
        message = str(server._bridge_error(unavailable, COMMAND))
        self.assertTrue(message.startswith("input_override_unavailable; "), message)
        self.assertIn("DayZDiag 1.30", message)
        self.assertIn("retail client", message)
        # The same detail crosses the result wait.
        _app, runtime = build_app(
            ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        state = SimpleNamespace(
            take_result=lambda *_a, **_k: {
                "ok": 0,
                "error": "input_unknown",
                TOOL: _answer(inputs=[{"name": "UAMissing", "input_id": -1, "value": 1.0}]),
            }
        )
        with patch.object(runtime, "loopback", SimpleNamespace(state=state)):
            with self.assertRaises(ToolError) as raised:
                await runtime.wait_for_result(COMMAND, 1, "client", 1.0)
        self.assertEqual(str(raised.exception), "input_unknown; observed=name=UAMissing")
        # The server command publishes the same detail for its own refusals.
        server_wire = {
            "ok": 0,
            "error": "input_unknown",
            TOOL: _answer(
                phase="press",
                window_active=0,
                inputs=[{"name": "UAMissing", "input_id": -1, "value": 1.0}],
            ),
        }
        self.assertEqual(
            str(server._bridge_error(server_wire, SERVER_COMMAND)),
            "input_unknown; observed=name=UAMissing",
        )
        self.assertEqual(
            str(
                server._bridge_error(
                    {**server_wire, "error": "not_held", TOOL: _answer(released_by="", window_active=0)},
                    SERVER_COMMAND,
                )
            ),
            "not_held",
        )
        self.assertEqual(
            str(server._bridge_error({**server_wire, "error": "not_held"}, SERVER_COMMAND)),
            "not_held; observed=released_by=phase",
        )

    async def test_the_description_names_the_new_part_and_the_errors(self) -> None:
        description = await self._description()
        for fragment in (
            "kind=input drives a mod's UAInput actions",
            "the view obeys it",
            "Client: UAInterface.SyncedOverride",
            "DayZDiag 1.30",
            "retail client",
            "input_override_unavailable",
            "A mod reads only via MCPHeldInput.Get",
            "DAYZ_MCP_HELD_INPUT",
            "VEHICLE_TESTING.md",
            "input_override_refused",
            "observed=name=",
            "inputs",
            "window_active",
            "authority=client (default)",
            "authority=server (uid: '' first player)",
            "only press with ttl_s and release",
            "click and hold are bad_args",
            "no engine call",
            "answers in the same tick",
            "window_active false",
            "no_players",
            "player_not_found",
            "lease close",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, description)
        for gone in (
            "input_not_drivable",
            "input_denied",
            "no_local_setter",
            "synced_any_focus",
            "local_value",
            "LocalValue",
            "unmeasured",
            "not measured",
        ):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, description)

    async def test_the_seat_refusals_of_weapon_aim_and_player_look_at_name_this_route(self) -> None:
        tools = {tool.name: tool for tool in await self.app.list_tools()}
        for name in ("weapon_aim", "player_look_at"):
            with self.subTest(tool=name):
                description = tools[name].description or ""
                self.assertIn(
                    "from a seat the view turns with input_trigger(kind=\"input\") and "
                    "UAAimLeft, UAAimRight, UAAimUp or UAAimDown.",
                    description,
                )
                self.assertNotIn("drives a mod's own action", description)


if __name__ == "__main__":
    unittest.main()
