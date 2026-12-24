"""LFHeli PR B, Python side: generic Transport telemetry, the adapter's mod block,
wait_for(entity_state) on agl and mod.<field>, and the daemon ingress of the new
telemetry_read arguments.

Written as the oracle before the implementation. The bridge is simulated: a
runtime double returns a raw MCPTelemetry payload (every member present, as the
Enforce serializer emits it) after result_prune.prune_unfilled_fields, which both
real runtimes apply to every bridge result.

Wire contract fixed here (MCPMessages.c):
- MCPTelemetry gains `transport` (bool marker, 0/1 or false/true), `agl`,
  `angular_velocity` (3 floats), `persistent_id` (4 ints), `zones`
  ([{zone, health01}]), `crew_size`, `crew` (occupied seat indices), `mod`
  ([{field, type, float_value, int_value, bool_value, string_value}]) and
  `mod_errors` ([{field, reason}]).
- telemetry_read object_at may carry `mod_classes` (list of class names) and
  `mod_fields` ([{name, type, var | getter}]), both exactly the adapter's for the
  requested type.

Published contract:
- result_prune drops the marker always; it drops agl, angular_velocity,
  persistent_id, zones, crew_size and crew unless the marker is true, maps a
  persistent_id of four zeros to None, and drops mod and mod_errors when both are
  empty. This holds for every command that returns MCPTelemetry.
- telemetry_read sends the adapter's arguments for an adapter type and publishes
  mod {field: value}, mod_errors {field: reason} and mod_enum {field: label};
  nothing mod-related for any other type; bridge_without_mod_fields when it asked
  and the bridge answered without either list; bad_bridge_mod_result for a reply
  that does not match what was asked.
"""

from __future__ import annotations

import asyncio
import copy
import math
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from dayz_mcp import loopback, mod_adapters, result_prune, server  # noqa: E402
from dayz_mcp.server import ServerConfig, ToolError, build_app, execute_wait_for  # noqa: E402
from tests.lfheli_a_helpers import LFHELI, _doc  # noqa: E402
from tests._tiers import slow_test

POS = [7500.0, 10.0, 7500.0]
TELEMETRY_COMMANDS = ("telemetry_read", "vehicle_prepare_fixture", "inventory_attach", "object_inspect")
GENERIC = ("agl", "angular_velocity", "persistent_id", "zones", "crew_size", "crew")


def _wire_fields(adapter: dict) -> list[dict]:
    fields = []
    for name, body in adapter["fields"].items():
        spec = {"name": name, "type": body["type"]}
        if "var" in body:
            spec["var"] = body["var"]
        else:
            spec["getter"] = body["getter"]
        fields.append(spec)
    return fields


LFHELI_ARGS = {"mod_classes": list(LFHELI["classes"]), "mod_fields": _wire_fields(LFHELI)}


def _value(field: str, kind: str, value: object) -> dict:
    entry = {"field": field, "type": kind, "float_value": 0.0, "int_value": 0, "bool_value": 0, "string_value": ""}
    entry[{"float": "float_value", "int": "int_value", "bool": "bool_value", "string": "string_value"}[kind]] = value
    return entry


def _error(field: str, reason: str) -> dict:
    return {"field": field, "reason": reason}


def _telemetry(**overrides: object) -> dict:
    """A raw MCPTelemetry: every member present, Enforce defaults where not set."""
    telemetry = {
        "mode": "object_at",
        "found": 1,
        "type": "CivilianSedan",
        "class_name": "CivilianSedan",
        "pos": list(POS),
        "orientation": [0.0, 0.0, 0.0],
        "direction": [0.0, 0.0, 1.0],
        "velocity": [0.0, 0.0, 0.0],
        "health01": 1.0,
        "attachment_count": 0,
        "cargo_count": 0,
        "items": [],
        "attachment_items": [],
        "cargo_items": [],
        "items_total": 0,
        "items_truncated": 0,
        "declared_slots": [],
        "engine_on_server": 0,
        "speedo": 0.0,
        "wheel_count": 4,
        "fuel_fraction": 0.5,
        "lights_on_server": 0,
        "path": "",
        "line_count_read": 0,
        "last_valid": {"fixture_id": "", "value": 0.0, "seq": 0},
        "parse_error": "",
        "transport": 1,
        "agl": 0.42,
        "angular_velocity": [0.0, 0.25, 0.0],
        "persistent_id": [11, 22, 33, 44],
        "zones": [{"zone": "Engine", "health01": 0.75}, {"zone": "FuelTank", "health01": 1.0}],
        "crew_size": 4,
        "crew": [0, 2],
        "mod": [],
        "mod_errors": [],
    }
    telemetry.update(overrides)
    return telemetry


def _not_transport(**overrides: object) -> dict:
    fields: dict[str, object] = {
        "type": "WoodenCrate",
        "class_name": "WoodenCrate",
        "wheel_count": 0,
        "fuel_fraction": 0.0,
        "transport": 0,
        "agl": 0.0,
        "angular_velocity": [],
        "persistent_id": [],
        "zones": [],
        "crew_size": 0,
        "crew": [],
    }
    fields.update(overrides)
    return _telemetry(**fields)


LFHELI_VALUES = {
    "state": ("int", 5),
    "rotor": ("float", 0.95),
    "collective": ("float", -0.25),
    "collective_level": ("int", 7),
    "recover_active": ("bool", 1),
    "engine_on_synced": ("bool", True),
    "store_crashed": ("bool", 0),
    "agl": ("float", 12.5),
    "vertical_speed": ("float", -1.5),
    "heading_deg": ("float", 270.0),
    "ground_speed_kmh": ("float", 85.0),
    "fuel_fraction": ("float", 0.4),
}


def _lfheli(failed: tuple[str, ...] = (), **overrides: object) -> dict:
    mod = [_value(name, kind, value) for name, (kind, value) in LFHELI_VALUES.items() if name not in failed]
    errors = [_error(name, "read_failed") for name in failed]
    return _telemetry(type="LFHeli_OH1", class_name="LFHeli_OH1", mod=mod, mod_errors=errors, **overrides)


def _reply(telemetry: dict, ok: int = 1) -> dict:
    return {"ok": ok, "telemetry": telemetry}


class _Runtime:
    """Bridge double. Returns each reply after the prune both real runtimes apply."""

    def __init__(self, replies: list) -> None:
        self.tool_lock = asyncio.Lock()
        self.replies = list(replies)
        self.calls: list = []
        self.state = SimpleNamespace(live_profile=False)

    async def call_bridge(self, cmd, args, peer, timeout_s):
        self.calls.append((cmd, copy.deepcopy(args), peer))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return result_prune.prune_unfilled_fields(cmd, copy.deepcopy(reply))


def _app(runtime: _Runtime):
    config = ServerConfig(mode="client", key="offline-test", client_platform="codex", log_sink=lambda _m: None)
    with patch.object(server, "ClientRuntime", return_value=runtime), patch.object(
        server, "_frozen_tool_registry_overlay", return_value={}
    ):
        app, _ = build_app(config)
    return app


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


# ------------------------------------------------------------------ prune


class PruneTelemetryTest(unittest.TestCase):
    def test_a_non_transport_publishes_no_generic_field_and_no_marker(self) -> None:
        for command in TELEMETRY_COMMANDS:
            with self.subTest(command=command):
                out = result_prune.prune_unfilled_fields(command, _reply(_not_transport()))
                telemetry = out["telemetry"]
                for key in GENERIC + ("transport", "mod", "mod_errors"):
                    self.assertNotIn(key, telemetry)
                self.assertEqual(telemetry["type"], "WoodenCrate")
                self.assertEqual(telemetry["health01"], 1.0)

    def test_a_transport_keeps_its_generic_fields(self) -> None:
        for command in TELEMETRY_COMMANDS:
            for marker in (1, True):
                with self.subTest(command=command, marker=marker):
                    out = result_prune.prune_unfilled_fields(command, _reply(_telemetry(transport=marker)))
                    telemetry = out["telemetry"]
                    self.assertNotIn("transport", telemetry)
                    self.assertEqual(telemetry["agl"], 0.42)
                    self.assertEqual(telemetry["angular_velocity"], [0.0, 0.25, 0.0])
                    self.assertEqual(telemetry["persistent_id"], [11, 22, 33, 44])
                    self.assertEqual(
                        telemetry["zones"],
                        [{"zone": "Engine", "health01": 0.75}, {"zone": "FuelTank", "health01": 1.0}],
                    )
                    self.assertEqual(telemetry["crew_size"], 4)
                    self.assertEqual(telemetry["crew"], [0, 2])
                    self.assertNotIn("mod", telemetry)
                    self.assertNotIn("mod_errors", telemetry)

    def test_a_zero_persistent_id_is_null(self) -> None:
        out = result_prune.prune_unfilled_fields("telemetry_read", _reply(_telemetry(persistent_id=[0, 0, 0, 0])))
        self.assertIn("persistent_id", out["telemetry"])
        self.assertIsNone(out["telemetry"]["persistent_id"])
        partial = result_prune.prune_unfilled_fields("telemetry_read", _reply(_telemetry(persistent_id=[0, 0, 0, 9])))
        self.assertEqual(partial["telemetry"]["persistent_id"], [0, 0, 0, 9])

    def test_a_requested_mod_block_survives_the_prune(self) -> None:
        out = result_prune.prune_unfilled_fields("telemetry_read", _reply(_lfheli(failed=("store_crashed",))))
        self.assertEqual(len(out["telemetry"]["mod"]), 11)
        self.assertEqual(out["telemetry"]["mod_errors"], [_error("store_crashed", "read_failed")])

    def test_the_input_is_not_mutated(self) -> None:
        for reply in (_reply(_not_transport()), _reply(_telemetry(persistent_id=[0, 0, 0, 0])), _reply(_lfheli())):
            before = copy.deepcopy(reply)
            result_prune.prune_unfilled_fields("telemetry_read", reply)
            self.assertEqual(reply, before)


# ---------------------------------------------------------- telemetry_read


class TelemetryReadModTest(unittest.IsolatedAsyncioTestCase):
    async def read(self, runtime: _Runtime, type_name: str) -> dict:
        tool = _app(runtime)._tool_manager.get_tool("telemetry_read")
        return await tool.run({"mode": "object_at", "type": type_name, "pos": list(POS), "radius": 3.0})

    async def test_a_sedan_sends_no_mod_arguments_and_gets_no_mod_block(self) -> None:
        runtime = _Runtime([_reply(_telemetry())])
        result = await self.read(runtime, "CivilianSedan")
        cmd, args, peer = runtime.calls[0]
        self.assertEqual((cmd, peer), ("telemetry_read", "server"))
        self.assertEqual(args, {"mode": "object_at", "type": "CivilianSedan", "pos": list(POS), "radius": 3.0})
        telemetry = result["telemetry"]
        for key in ("mod", "mod_errors", "mod_enum", "transport"):
            self.assertNotIn(key, telemetry)
        self.assertEqual(telemetry["crew"], [0, 2])

    async def test_an_adapter_type_sends_the_adapter_arguments_and_publishes_typed_values(self) -> None:
        runtime = _Runtime([_reply(_lfheli(failed=("store_crashed",)))])
        result = await self.read(runtime, "LFHeli_OH1")
        _cmd, args, _peer = runtime.calls[0]
        self.assertEqual(args, {"mode": "object_at", "type": "LFHeli_OH1", "pos": list(POS), "radius": 3.0, **LFHELI_ARGS})
        telemetry = result["telemetry"]
        expected = {
            "state": 5,
            "rotor": 0.95,
            "collective": -0.25,
            "collective_level": 7,
            "recover_active": True,
            "engine_on_synced": True,
            "agl": 12.5,
            "vertical_speed": -1.5,
            "heading_deg": 270.0,
            "ground_speed_kmh": 85.0,
            "fuel_fraction": 0.4,
        }
        self.assertEqual(telemetry["mod"], expected)
        for name, value in expected.items():
            with self.subTest(field=name):
                kind = LFHELI["fields"][name]["type"]
                self.assertIs(type(value), {"int": int, "float": float, "bool": bool}[kind])
                self.assertIs(type(telemetry["mod"][name]), type(value))
        self.assertEqual(telemetry["mod_errors"], {"store_crashed": "read_failed"})
        self.assertNotIn("store_crashed", telemetry["mod"])
        self.assertEqual(telemetry["mod_enum"], {"state": "CRASHED"})
        # The generic transport fields stay beside the mod block.
        self.assertEqual(telemetry["agl"], 0.42)

    async def test_a_class_mismatch_reports_every_field_and_no_value(self) -> None:
        errors = [_error(name, "class_mismatch") for name in LFHELI["fields"]]
        runtime = _Runtime([_reply(_telemetry(type="LFHeli_OH1", mod=[], mod_errors=errors))])
        telemetry = (await self.read(runtime, "LFHeli_OH1"))["telemetry"]
        self.assertEqual(telemetry["mod"], {})
        self.assertEqual(telemetry["mod_errors"], {name: "class_mismatch" for name in LFHELI["fields"]})
        self.assertEqual(telemetry["mod_enum"], {})

    async def test_an_unknown_enum_value_has_no_label(self) -> None:
        runtime = _Runtime([_reply(_lfheli())])
        runtime.replies[0]["telemetry"]["mod"][0] = _value("state", "int", 9)
        telemetry = (await self.read(runtime, "LFHeli_OH1"))["telemetry"]
        self.assertEqual(telemetry["mod"]["state"], 9)
        self.assertEqual(telemetry["mod_enum"], {})

    @slow_test
    async def test_not_found_publishes_no_mod_block_and_no_error(self) -> None:
        runtime = _Runtime([_reply(_not_transport(found=0, type="", class_name=""))])
        telemetry = (await self.read(runtime, "LFHeli_OH1"))["telemetry"]
        self.assertFalse(telemetry["found"])
        for key in ("mod", "mod_errors", "mod_enum") + GENERIC:
            self.assertNotIn(key, telemetry)

    @slow_test
    async def test_an_old_bridge_without_the_mod_lists_is_an_error(self) -> None:
        old = _lfheli()
        del old["mod"], old["mod_errors"]
        runtime = _Runtime([_reply(old)])
        with self.assertRaises(ToolError) as raised:
            await self.read(runtime, "LFHeli_OH1")
        self.assertIn("bridge_without_mod_fields", str(raised.exception))

    @slow_test
    async def test_a_reply_that_does_not_match_the_request_is_refused(self) -> None:
        cases = {
            "unrequested field": _lfheli() | {"mod": _lfheli()["mod"] + [_value("m_Secret", "int", 1)]},
            "field missing from both lists": _lfheli() | {"mod": _lfheli()["mod"][1:]},
            "field in both lists": _lfheli() | {"mod_errors": [_error("state", "read_failed")]},
            "wrong declared type": _lfheli() | {"mod": [_value("state", "float", 5.0)] + _lfheli()["mod"][1:]},
            "unknown reason": _lfheli(failed=("rotor",)) | {"mod_errors": [_error("rotor", "maybe")]},
        }
        for name, telemetry in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ToolError) as raised:
                    await self.read(_Runtime([_reply(telemetry)]), "LFHeli_OH1")
                self.assertIn("bad_bridge_mod_result", str(raised.exception))

    async def test_a_non_transport_reply_has_no_generic_field(self) -> None:
        telemetry = (await self.read(_Runtime([_reply(_not_transport())]), "WoodenCrate"))["telemetry"]
        for key in GENERIC + ("transport", "mod", "mod_errors", "mod_enum"):
            self.assertNotIn(key, telemetry)

    def test_the_public_schema_takes_no_field_names(self) -> None:
        tool = _app(_Runtime([_reply(_telemetry())]))._tool_manager.get_tool("telemetry_read")
        self.assertEqual(
            set(tool.parameters["properties"]),
            {"mode", "type", "pos", "radius", "path", "max_lines", "timeout_s"},
        )
        description = tool.description
        for word in ("agl", "angular_velocity", "persistent_id", "zones", "crew", "mod_errors", "mod_enum",
                     "class_mismatch", "read_failed", "bridge_without_mod_fields"):
            with self.subTest(word=word):
                self.assertIn(word, description)
        self.assertRegex(description, r"(?i)terrain")


# ------------------------------------------------------------- wait_for


def _entity(field: str, type_name: str = "LFHeli_OH1", **comparison: object) -> dict:
    return {"type": type_name, "pos": list(POS), "radius": 3.0, "field": field, **comparison}


def _with_mod(name: str, kind: str, value: object) -> dict:
    telemetry = _lfheli()
    telemetry["mod"] = [entry if entry["field"] != name else _value(name, kind, value) for entry in telemetry["mod"]]
    return _reply(telemetry)


class EntityStateModTest(unittest.IsolatedAsyncioTestCase):
    async def wait(self, runtime: _Runtime, entity: dict, timeout_s: float = 2.0) -> dict:
        # The miss cases here assert the unsatisfied answer itself, so they ask
        # for it on purpose: the default is a wait_for_timeout error (3eef).
        clock = _Clock()
        with patch.object(server, "time", types.SimpleNamespace(monotonic=lambda: clock.now)), patch.object(
            server, "asyncio", types.SimpleNamespace(sleep=clock.sleep, timeout=asyncio.timeout)
        ):
            return await execute_wait_for(
                runtime,
                "entity_state",
                entity=entity,
                timeout_s=timeout_s,
                poll_interval_s=0.5,
                on_timeout="return",
            )

    async def test_agl_thresholds(self) -> None:
        runtime = _Runtime([_reply(_telemetry(agl=1.0)), _reply(_telemetry(agl=5.0))])
        result = await self.wait(runtime, _entity("agl", "CivilianSedan", at_least=3.0))
        self.assertIs(result["satisfied"], True)
        self.assertEqual(result["probes"], 2)
        self.assertEqual(result["observed"], {"found": True, "field": "agl", "value": 5.0})
        self.assertNotIn("mod_fields", runtime.calls[0][1])
        miss = await self.wait(_Runtime([_reply(_telemetry(agl=1.0))]), _entity("agl", "CivilianSedan", at_most=0.5), 1.0)
        self.assertIs(miss["satisfied"], False)

    async def test_mod_float_threshold_sends_the_adapter_arguments(self) -> None:
        runtime = _Runtime([_with_mod("rotor", "float", 0.5), _with_mod("rotor", "float", 0.92)])
        result = await self.wait(runtime, _entity("mod.rotor", at_least=0.9))
        self.assertIs(result["satisfied"], True)
        self.assertEqual(result["probes"], 2)
        self.assertEqual(result["observed"], {"found": True, "field": "mod.rotor", "value": 0.92})
        cmd, args, _peer = runtime.calls[0]
        self.assertEqual(cmd, "telemetry_read")
        self.assertEqual(args, {"mode": "object_at", "type": "LFHeli_OH1", "pos": list(POS), "radius": 3.0, **LFHELI_ARGS})
        miss = await self.wait(_Runtime([_with_mod("rotor", "float", 0.5)]), _entity("mod.rotor", at_least=0.9), 1.0)
        self.assertIs(miss["satisfied"], False)

    async def test_mod_int_and_bool_equals(self) -> None:
        state = await self.wait(_Runtime([_with_mod("state", "int", 5)]), _entity("mod.state", equals=5))
        self.assertIs(state["satisfied"], True)
        flag = await self.wait(_Runtime([_with_mod("recover_active", "bool", 1)]), _entity("mod.recover_active", equals=True))
        self.assertIs(flag["satisfied"], True)
        self.assertIs(flag["observed"]["value"], True)
        level = await self.wait(_Runtime([_with_mod("collective_level", "int", 3)]), _entity("mod.collective_level", at_most=3))
        self.assertIs(level["satisfied"], True)

    async def test_a_field_in_mod_errors_is_unavailable(self) -> None:
        runtime = _Runtime([_reply(_lfheli(failed=("rotor",)))])
        with self.assertRaises(ToolError) as raised:
            await self.wait(runtime, _entity("mod.rotor", at_least=0.1))
        self.assertIn("entity_state_unavailable", str(raised.exception))

    async def test_agl_on_a_non_transport_is_unavailable(self) -> None:
        with self.assertRaises(ToolError) as raised:
            await self.wait(_Runtime([_reply(_not_transport())]), _entity("agl", "WoodenCrate", at_least=0.0))
        self.assertIn("entity_state_unavailable", str(raised.exception))

    async def test_an_old_bridge_aborts_a_mod_wait(self) -> None:
        old = _lfheli()
        del old["mod"], old["mod_errors"]
        with self.assertRaises(ToolError) as raised:
            await self.wait(_Runtime([_reply(old)]), _entity("mod.rotor", at_least=0.1))
        self.assertIn("bridge_without_mod_fields", str(raised.exception))

    async def test_bad_mod_predicates_are_refused_before_any_probe(self) -> None:
        string_adapter = _doc(types=["Text_Vehicle"], fields={"label": {"getter": "GetLabel", "type": "string"}})
        invalid = [
            _entity("mod.rotor", equals=0.5, at_least=0.1),
            _entity("mod.x", "WoodenCrate", equals=1),
            _entity("mod.undeclared", equals=1),
            _entity("mod.", equals=1),
            _entity("mod.recover_active", at_least=1),
            _entity("mod.recover_active", equals=1),
            _entity("mod.state", equals="CRASHED"),
            _entity("mod.state", at_least=1.5),
            _entity("mod.rotor", at_least=True),
            _entity("mod.rotor", at_least=math.nan),
            _entity("agl", "CivilianSedan", at_least="1"),
            _entity("agl", "CivilianSedan", at_least=math.inf),
            _entity("angular_velocity", "CivilianSedan", equals=0.0),
            _entity("persistent_id", "CivilianSedan", equals=0),
            _entity("zones", "CivilianSedan", equals=0),
            _entity("crew", "CivilianSedan", equals=0),
            _entity("crew_size", "CivilianSedan", equals=1),
        ]
        for entity in invalid:
            runtime = _Runtime([_reply(_lfheli())])
            with self.subTest(entity=entity):
                with self.assertRaises(ToolError) as raised:
                    await execute_wait_for(runtime, "entity_state", entity=entity, timeout_s=1.0)
                self.assertIn("bad_args", str(raised.exception))
            self.assertEqual(runtime.calls, [])
        with patch.object(mod_adapters, "load_adapters", return_value={"text": string_adapter}):
            runtime = _Runtime([_reply(_telemetry())])
            with self.assertRaises(ToolError) as raised:
                await execute_wait_for(runtime, "entity_state", entity=_entity("mod.label", "Text_Vehicle", at_most="b"), timeout_s=1.0)
            self.assertIn("bad_args", str(raised.exception))
            self.assertEqual(runtime.calls, [])

    def test_wait_for_describes_agl_and_mod_fields(self) -> None:
        description = _app(_Runtime([_reply(_telemetry())]))._tool_manager.get_tool("wait_for").description
        self.assertIn("agl", description)
        self.assertRegex(description, r"mod\.<?\w")


# --------------------------------------------------------- daemon ingress


def _object_at(**extra: object) -> dict:
    return {"mode": "object_at", "type": "LFHeli_OH1", "pos": list(POS), "radius": 3.0, **extra}


class TelemetryIngressTest(unittest.TestCase):
    def assert_ok(self, args: dict) -> None:
        self.assertEqual(loopback.validate_command_args("telemetry_read", args), (True, None))

    def assert_refused(self, args: dict) -> None:
        self.assertEqual(loopback.validate_command_args("telemetry_read", args), (False, "bad_args"))

    def test_the_adapter_arguments_pass_and_the_plain_request_still_does(self) -> None:
        self.assert_ok(_object_at())
        self.assert_ok(_object_at(**LFHELI_ARGS))
        self.assert_ok({"mode": "fixture_jsonl", "path": "$mission:dayz_mcp/a.jsonl", "max_lines": 0})

    def test_malformed_mod_arguments_are_refused(self) -> None:
        fields = LFHELI_ARGS["mod_fields"]
        rotor = next(spec for spec in fields if spec["name"] == "rotor")
        others = [spec for spec in fields if spec["name"] != "rotor"]
        cases = {
            "name not an identifier": [dict(rotor, name="rotor-1")] + others,
            "var not an identifier": [dict(rotor, var="m_Inputs.m_Rotor")] + others,
            "var and getter": [dict(rotor, getter="GetRotor")] + others,
            "neither var nor getter": [{"name": "rotor", "type": "float"}] + others,
            "unknown type": [dict(rotor, type="vector")] + others,
            "unknown key": [dict(rotor, enum={"A": 1})] + others,
            "field not in the adapter": fields + [{"name": "secret", "var": "m_Secret", "type": "int"}],
            "getter not in the adapter": fields + [{"name": "gone", "getter": "Delete", "type": "bool"}],
            "not a list": {"rotor": rotor},
        }
        for name, mod_fields in cases.items():
            with self.subTest(case=name):
                self.assert_refused(_object_at(mod_classes=list(LFHELI["classes"]), mod_fields=mod_fields))
        self.assert_refused(_object_at(mod_classes=["LFHeli Base"], mod_fields=fields))
        self.assert_refused(_object_at(mod_classes=["Building"], mod_fields=fields))
        self.assert_refused(_object_at(mod_fields=fields))
        self.assert_refused(_object_at(mod_classes=list(LFHELI["classes"])))
        self.assert_refused(dict(_object_at(**LFHELI_ARGS), type="CivilianSedan"))

    def test_the_caps(self) -> None:
        self.assertEqual(loopback.TELEMETRY_MOD_MAX_FIELDS, 32)
        self.assertEqual(loopback.TELEMETRY_MOD_MAX_CLASSES, 8)

        def big(field_count: int, class_count: int) -> dict:
            return _doc(
                types=["Big_Vehicle"],
                classes=[f"Base_{index}" for index in range(class_count)],
                fields={f"f_{index}": {"var": f"m_F{index}", "type": "int"} for index in range(field_count)},
            )

        for field_count, class_count, accepted in ((32, 8, True), (33, 8, False), (32, 9, False)):
            adapter = big(field_count, class_count)
            args = _object_at(type="Big_Vehicle", mod_classes=list(adapter["classes"]), mod_fields=_wire_fields(adapter))
            with self.subTest(fields=field_count, classes=class_count), patch.object(
                mod_adapters, "load_adapters", return_value={"big": adapter}
            ):
                if accepted:
                    self.assert_ok(args)
                else:
                    self.assert_refused(args)


if __name__ == "__main__":
    unittest.main()
