"""LFHeli PR B, addon side: the MCPTelemetry wire members, the generic Transport
fields of PopulateTelemetryTransport, the adapter-driven PopulateTelemetryMod and
ReadModField, and the telemetry_read argument checks of the server bridge.

Written as the oracle before the implementation. PopulateTelemetryMod runs as a
restricted translation of its real Enforce body (tests/enforce_subset_helpers.py)
against fakes, so its class check and its failure path are exercised, not only
read. The methods that call engine functions with `out` parameters
(CallFunction, GetPersistentID) cannot run in that translation and are checked on
their text here; ReadModField runs, with its out values written back, in
tests/test_lfheli_b_mod_read.py.

API lines, P:\\scripts (DayZ 1.30): typename.GetVariableCount, GetVariableName
and GetVariableValue 1_core/proto/enconvert.c:565-568 (EnScript.GetClassVar,
enscript.c:188, returns 0 in game even when it read the member, LB-P2);
ScriptModule.CallFunction enscript.c:146 (true
on success, :140-145), called as GetGame().GameScript (3_game/global/game.c:12;
zero-argument call with parm 0 as in 3_game/entities/dayzanimal.c:443);
dBodyGetAngularVelocity 1_core/proto/enphysics.c:158; CGame.SurfaceY
3_game/global/game.c:1176; EntityAI.GetPersistentID 3_game/entities/entityai.c:3374;
Object.GetDamageZones 3_game/entities/object.c:1153 and GetHealth01(zone, type)
object.c:1001; Transport.CrewSize 3_game/vehicles/transport.c:178 and CrewMember :190.

The class check: Object.IsKindOf (object.c:510-514) compares CONFIG class names
(CGame.ObjectIsKindOf walks ConfigGetObjectFullPath, game.c:1490-1509), and an
adapter class can be a script class with no config entry (LFHeli_Base is the
script base of the LFHeli config classes). ModClassMatches therefore also checks
script inheritance: string.ToType (1_core/proto/enstring.c:95) and
Class.IsInherited (1_core/proto/enscript.c:23), as entityai.c:2093 does.
"""

from __future__ import annotations

import re
import unittest
from types import SimpleNamespace

from tests._addon_paths import addon_root
from tests.enforce_subset_helpers import (
    EnforceArray,
    EnforceString,
    class_members,
    fake_class,
    method_body,
    translate,
)

SCRIPTS = addon_root() / "scripts" / "5_Mission"
BRIDGE = SCRIPTS / "MCPBridge.c"
MESSAGES = SCRIPTS / "MCPMessages.c"

POPULATE = "protected void PopulateTelemetryObject(Object found, MCPTelemetry telemetry)"
TRANSPORT = "protected void PopulateTelemetryTransport(Object found, MCPTelemetry telemetry)"
MOD = "protected void PopulateTelemetryMod(Object found, MCPTelemetryValidation validation, MCPTelemetry telemetry)"
READ = "protected MCPModValue ReadModField(Object found, MCPModFieldSpec spec)"
MATCHES = "protected bool ModClassMatches(Object found, string className)"
OBJECT_AT = "protected bool DispatchTelemetryObjectAt(MCPTelemetryValidation validation, MCPTelemetry telemetry, MCPResult result)"
VALIDATE = "protected MCPTelemetryValidation ValidateTelemetryArgs(MCPArgs args)"
MOD_REQUEST = "protected bool CopyTelemetryModRequest(MCPArgs args, MCPTelemetryValidation validation)"


def _squash(text: str) -> str:
    return " ".join(text.split())


def _class_body(source: str, name: str) -> str:
    match = re.search(r"\nclass " + re.escape(name) + r"\b[^\n]*\n", source)
    if match is None:
        raise AssertionError(f"class {name} not found")
    end = source.find("\nclass ", match.end())
    return source[match.start() : end if end != -1 else len(source)]


class WireDeclarationsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = MESSAGES.read_text(encoding="utf-8")

    def test_mcptelemetry_declares_the_new_members(self) -> None:
        members = set(class_members(self.source, "MCPTelemetry"))
        for pair in (
            ("bool", "transport"),
            ("float", "agl"),
            ("ref array<float>", "angular_velocity"),
            ("ref array<int>", "persistent_id"),
            ("ref array<ref MCPZoneHealth>", "zones"),
            ("int", "crew_size"),
            ("ref array<int>", "crew"),
            ("ref array<ref MCPModValue>", "mod"),
            ("ref array<ref MCPModError>", "mod_errors"),
        ):
            with self.subTest(member=pair):
                self.assertIn(pair, members)

    def test_mcptelemetry_allocates_every_new_array(self) -> None:
        body = _squash(_class_body(self.source, "MCPTelemetry"))
        for name, element in (
            ("angular_velocity", "float"),
            ("persistent_id", "int"),
            ("zones", "ref MCPZoneHealth"),
            ("crew", "int"),
            ("mod", "ref MCPModValue"),
            ("mod_errors", "ref MCPModError"),
        ):
            with self.subTest(member=name):
                self.assertRegex(body, re.escape(f"{name} = new array<{element}>();"))

    def test_the_new_wire_classes(self) -> None:
        self.assertEqual(class_members(self.source, "MCPZoneHealth"), [("string", "zone"), ("float", "health01")])
        self.assertEqual(
            class_members(self.source, "MCPModValue"),
            [
                ("string", "field"),
                ("string", "type"),
                ("float", "float_value"),
                ("int", "int_value"),
                ("bool", "bool_value"),
                ("string", "string_value"),
            ],
        )
        self.assertEqual(class_members(self.source, "MCPModError"), [("string", "field"), ("string", "reason")])
        self.assertEqual(
            class_members(self.source, "MCPModFieldSpec"),
            [("string", "name"), ("string", "var"), ("string", "getter"), ("string", "type")],
        )

    def test_args_and_validation_carry_the_mod_request(self) -> None:
        for class_name in ("MCPArgs", "MCPTelemetryValidation"):
            members = set(class_members(self.source, class_name))
            with self.subTest(class_name=class_name):
                self.assertIn(("ref array<string>", "mod_classes"), members)
                self.assertIn(("ref array<ref MCPModFieldSpec>", "mod_fields"), members)


class BridgeTextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = BRIDGE.read_text(encoding="utf-8")

    def body(self, signature: str) -> str:
        return _squash(method_body(self.source, signature))

    def test_populate_telemetry_object_fills_the_transport_fields(self) -> None:
        self.assertIn("PopulateTelemetryTransport(found, telemetry);", self.body(POPULATE))

    def test_the_transport_fields_come_after_the_transport_guard(self) -> None:
        body = self.body(TRANSPORT)
        self.assertIn("Transport transport = Transport.Cast(found);", body)
        guard = re.search(r"if \(!transport\) \{ return; \}", body)
        self.assertIsNotNone(guard, "PopulateTelemetryTransport must return early for a non-Transport")
        marker = body.find("telemetry.transport = true;")
        self.assertGreater(marker, guard.end())
        for call in (
            "GetGame().SurfaceY(",
            "dBodyGetAngularVelocity(",
            "GetPersistentID(",
            "GetDamageZones(",
            "CrewSize()",
            "CrewMember(",
            "telemetry.agl",
            "telemetry.crew_size",
        ):
            with self.subTest(call=call):
                position = body.find(call)
                self.assertGreater(position, guard.end(), f"{call} missing or before the guard")
        self.assertRegex(body, r"telemetry\.agl = [^;]*SurfaceY\(")
        self.assertRegex(body, r"dBodyGetAngularVelocity\((transport|found)\)")
        self.assertRegex(body, r"telemetry\.crew_size = transport\.CrewSize\(\);")
        self.assertRegex(body, r"if \(HealthReadable\(found\)\) \{[^}]*GetDamageZones\(")
        self.assertGreater(body.find("GetHealth01("), body.find("GetDamageZones("))

    def test_read_mod_field_returns_null_on_every_failed_read(self) -> None:
        body = self.body(READ)
        self.assertNotIn("GetClassVar", body)
        self.assertIn(".GetVariableValue(found, ", body)
        self.assertIn("GetGame().GameScript.CallFunction(found, spec.getter, ", body)
        calls = len(re.findall(r"GetVariableValue\(|CallFunction\(", body))
        guarded = len(
            re.findall(r"if \([^{};]*(?:GetVariableValue|CallFunction)\([^{};]*\) \{ return null; \}", body)
        )
        self.assertGreaterEqual(calls, 2)
        self.assertEqual(guarded, calls, "every engine read must sit in an if whose block is only return null")
        for kind in ("float", "int", "bool", "string"):
            with self.subTest(kind=kind):
                self.assertIn(f'spec.type == "{kind}"', body)
        self.assertIn("new MCPModValue()", body)
        self.assertRegex(body, r"\.field = spec\.name;")
        self.assertRegex(body, r"\.type = spec\.type;")

    def test_the_class_check_covers_config_and_script_classes(self) -> None:
        body = self.body(MATCHES)
        self.assertIn("found.IsKindOf(className)", body)
        self.assertIn("className.ToType()", body)
        self.assertIn("found.IsInherited(", body)
        self.assertIn("return true;", body)
        self.assertIn("return false;", body)
        self.assertIn("ModClassMatches(found, ", self.body(MOD))
        self.assertNotIn("IsKindOf(", self.body(MOD))

    def test_the_mod_block_is_read_after_the_object(self) -> None:
        body = self.body(OBJECT_AT)
        populate = body.find("PopulateTelemetryObject(match, telemetry);")
        mod = body.find("PopulateTelemetryMod(match, validation, telemetry);")
        self.assertGreaterEqual(populate, 0)
        self.assertGreater(mod, populate)

    def test_the_bridge_copies_and_caps_the_mod_request(self) -> None:
        # LB-P1: the copy and the caps live in CopyTelemetryModRequest, which
        # ValidateTelemetryArgs calls (tests/test_lfheli_b_mod_request.py).
        body = self.body(MOD_REQUEST)
        for needle in (
            "args.mod_classes",
            "args.mod_fields",
            "validation.mod_classes =",
            "validation.mod_fields =",
            "TELEMETRY_MOD_MAX_CLASSES",
            "TELEMETRY_MOD_MAX_FIELDS",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        self.assertRegex(self.source, r"protected const int TELEMETRY_MOD_MAX_CLASSES = 8;")
        self.assertRegex(self.source, r"protected const int TELEMETRY_MOD_MAX_FIELDS = 32;")


class _Found:
    """An object whose config or script ancestry holds `kinds`."""

    def __init__(self, kinds: set[str]) -> None:
        self.kinds = kinds
        self.asked: list[str] = []


def _matches(found: _Found, name) -> bool:
    text = name.data.decode("utf-8") if isinstance(name, EnforceString) else str(name)
    found.asked.append(text)
    return text in found.kinds


class PopulateTelemetryModTest(unittest.TestCase):
    """PopulateTelemetryMod's real body, run against fakes."""

    def setUp(self) -> None:
        messages = MESSAGES.read_text(encoding="utf-8")
        self.reads: list = []
        self.failing: set[str] = set()
        self.namespace: dict = {
            "array": EnforceArray,
            "TELEMETRY_MOD_MAX_CLASSES": 8,
            "TELEMETRY_MOD_MAX_FIELDS": 32,
            "ReadModField": self.fake_read,
            "ModClassMatches": _matches,
        }
        for class_name in ("MCPModError", "MCPModValue", "MCPModFieldSpec", "MCPTelemetryValidation"):
            fake_class(messages, class_name, self.namespace)
        self.populate = translate(
            BRIDGE.read_text(encoding="utf-8"),
            MOD,
            self.namespace,
            class_types={
                "Object", "MCPTelemetryValidation", "MCPTelemetry", "MCPModFieldSpec",
                "MCPModValue", "MCPModError", "string", "array",
            },
        )

    def fake_read(self, found, spec):
        name = spec.name.data.decode("utf-8")
        self.reads.append(name)
        if name in self.failing:
            return None
        value = self.namespace["MCPModValue"]()
        value.field = EnforceString.of(name)
        value.type = spec.type
        return value

    def spec(self, name: str, kind: str, *, var: str = "", getter: str = ""):
        spec = self.namespace["MCPModFieldSpec"]()
        spec.name = EnforceString.of(name)
        spec.type = EnforceString.of(kind)
        spec.var = EnforceString.of(var)
        spec.getter = EnforceString.of(getter)
        return spec

    def run_mod(self, found: _Found, classes, specs) -> SimpleNamespace:
        validation = self.namespace["MCPTelemetryValidation"]()
        validation.mod_classes = None if classes is None else EnforceArray([EnforceString.of(c) for c in classes])
        validation.mod_fields = None if specs is None else EnforceArray(list(specs))
        telemetry = SimpleNamespace(mod=EnforceArray(), mod_errors=EnforceArray())
        self.populate(found, validation, telemetry)
        return telemetry

    def fields(self):
        return [
            self.spec("state", "int", var="m_State"),
            self.spec("rotor", "float", var="m_RotorSpin"),
            self.spec("agl", "float", getter="LFHeliHudAGL"),
        ]

    @staticmethod
    def names(array) -> list[str]:
        return [entry.field.data.decode("utf-8") for entry in array]

    def test_a_matching_class_reads_every_field_and_a_failed_read_is_an_error(self) -> None:
        self.failing = {"rotor"}
        telemetry = self.run_mod(_Found({"LFHeli_Base"}), ["LFHeli_Base"], self.fields())
        self.assertEqual(self.reads, ["state", "rotor", "agl"])
        self.assertEqual(self.names(telemetry.mod), ["state", "agl"])
        self.assertEqual(self.names(telemetry.mod_errors), ["rotor"])
        self.assertEqual(telemetry.mod_errors.Get(0).reason.data, b"read_failed")

    def test_a_class_mismatch_reads_nothing(self) -> None:
        found = _Found(set())
        telemetry = self.run_mod(found, ["LFHeli_Base"], self.fields())
        self.assertEqual(self.reads, [])
        self.assertEqual(found.asked, ["LFHeli_Base"])
        self.assertEqual(self.names(telemetry.mod), [])
        self.assertEqual(self.names(telemetry.mod_errors), ["state", "rotor", "agl"])
        for index in range(telemetry.mod_errors.Count()):
            self.assertEqual(telemetry.mod_errors.Get(index).reason.data, b"class_mismatch")

    def test_any_listed_class_matches(self) -> None:
        telemetry = self.run_mod(_Found({"LFHeli_Base"}), ["Other_Base", "LFHeli_Base"], self.fields())
        self.assertEqual(self.names(telemetry.mod), ["state", "rotor", "agl"])
        self.assertEqual(self.names(telemetry.mod_errors), [])

    def test_no_request_reads_nothing_and_reports_nothing(self) -> None:
        found = _Found({"LFHeli_Base"})
        telemetry = self.run_mod(found, None, None)
        self.assertEqual(self.reads, [])
        self.assertEqual(found.asked, [])
        self.assertEqual(telemetry.mod.Count(), 0)
        self.assertEqual(telemetry.mod_errors.Count(), 0)


if __name__ == "__main__":
    unittest.main()
