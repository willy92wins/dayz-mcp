"""LFHeli PR B, how the server bridge reads one adapter field of an object (LB-P2).

Measured in game (GA290, runs 482d7cdc, 3b11480a and 54eb4ed6, DayZDiag
1.30.164423.89): every adapter field declared with `var` answered read_failed.
EnScript.GetClassVar (1_core/proto/enscript.c:188) fills its out variable, for
protected and inherited members too, but returns 0 whether the member exists or
not, and ReadModField took that 0 as a failed read. typename.GetVariableValue
(1_core/proto/enconvert.c:565-568) reads the same values and returns true; with
an out variable of another type (a float member into an int, an int or a bool
member into a float) it returns false and leaves the variable as it was. The
member list of an object's Type() already holds the members of its base classes.

The contract, written as the oracle before the fix. ReadModField's real Enforce
body runs here as a restricted translation (tests/enforce_subset_helpers.py,
while loops only) against fakes that answer as the engine did:

- a spec with `var` looks for the member by its exact name in found.Type(), with
  GetVariableCount and GetVariableName; a name that is not there is null, and the
  engine is never asked for a value without an index;
- the value is read with GetVariableValue into a local of the spec's type, and
  false is null, never the local's default;
- a spec with `getter` still reads with GetGame().GameScript.CallFunction and
  never looks at the type's members;
- GetClassVar is gone from ReadModField.

The index lookup may live in ReadModField or in one helper with this signature,
which is translated too when the bridge has it:

    protected int ModVariableIndex(typename owner, string member)
"""

from __future__ import annotations

import re
import unittest
from types import SimpleNamespace
from typing import Any

from tests._addon_paths import addon_root
from tests.enforce_subset_helpers import (
    EnforceString,
    clean,
    fake_class,
    method_body,
    python_source,
    translate,
)

SCRIPTS = addon_root() / "scripts" / "5_Mission"
BRIDGE = SCRIPTS / "MCPBridge.c"
MESSAGES = SCRIPTS / "MCPMessages.c"

READ = "protected MCPModValue ReadModField(Object found, MCPModFieldSpec spec)"
INDEX = "protected int ModVariableIndex(typename owner, string member)"
LOCAL_TYPES = {"Object", "MCPModFieldSpec", "MCPModValue", "typename"}

# Position of the one out argument of each engine call ReadModField can make.
OUT_ARGUMENT = {"GetVariableValue": 2, "CallFunction": 2, "GetClassVar": 3}
_ENGINE_CALL = re.compile(r"\.(" + "|".join(OUT_ARGUMENT) + r")\(([^()]*)\)")

KINDS = {float: "float", int: "int", bool: "bool", EnforceString: "string"}
SAMPLES = {
    "float": (2.5, "float_value"),
    "int": (7, "int_value"),
    "bool": (True, "bool_value"),
    "string": (EnforceString(b"ready"), "string_value"),
}


class _OutCall:
    """What the fake of an engine call answers: its result and its out value."""

    last: "_OutCall | None" = None

    def __init__(self, result: object, value: object) -> None:
        self.result = result
        self.value = value
        _OutCall.last = self

    def written(self, _value: object) -> object:
        return self.result


def _write_outs(code: str) -> str:
    """The translator passes an engine call's out argument by value. Give each call
    its write-back: the local takes the out value before the result is used."""

    def write_back(match: re.Match[str]) -> str:
        arguments = [part.strip() for part in match.group(2).split(",")]
        local = arguments[OUT_ARGUMENT[match.group(1)]]
        if not re.fullmatch(r"[A-Za-z]\w*", local):
            raise AssertionError(f"{match.group(0)}: the out argument is not a local")
        return f"{match.group(0)}.written(({local} := _OutCall.last.value))"

    rendered, count = _ENGINE_CALL.subn(write_back, code)
    asked = len(re.findall(r"\.(?:" + "|".join(OUT_ARGUMENT) + r")\(", code))
    if count != asked:
        raise AssertionError("an engine read with a call among its arguments; use locals")
    return rendered


class _Type:
    """A typename: every member of the class and of its bases, in one list."""

    def __init__(self, members: list[tuple[str, object]], refusing: set[str]) -> None:
        self.members = members
        self.refusing = refusing
        self.read: list[str] = []

    def _at(self, index: object) -> tuple[str, object]:
        if type(index) is not int or not 0 <= index < len(self.members):
            raise AssertionError(f"member index {index!r} of {len(self.members)}")
        return self.members[index]

    def GetVariableCount(self) -> int:
        return len(self.members)

    def GetVariableName(self, index: int) -> EnforceString:
        return EnforceString.of(self._at(index)[0])

    def GetVariableValue(self, owner: object, index: int, local: object) -> _OutCall:
        name, value = self._at(index)
        if getattr(owner, "type", None) is not self:
            raise AssertionError("GetVariableValue on another object")
        self.read.append(name)
        if name in self.refusing or KINDS[type(local)] != KINDS[type(value)]:
            return _OutCall(False, local)
        return _OutCall(True, value)


class _Found:
    """An object of one type; getters are its zero-argument script functions."""

    def __init__(self, members=(), getters=None, refusing=()) -> None:
        self.type = _Type(list(members), set(refusing))
        self.getters = dict(getters or {})
        self.type_asked = 0

    def Type(self) -> _Type:
        self.type_asked += 1
        return self.type


class _GameScript:
    def __init__(self) -> None:
        self.called: list[str] = []

    def CallFunction(self, owner: _Found, function: EnforceString, local: object, parm: object) -> _OutCall:
        if parm != 0:
            raise AssertionError(f"CallFunction parm {parm!r}")
        self.called.append(function.text)
        if function.text not in owner.getters:
            return _OutCall(0, local)
        return _OutCall(1, owner.getters[function.text])


class _EnScript:
    """GetClassVar as measured: the value is written, the result is always 0."""

    @staticmethod
    def GetClassVar(owner: _Found, name: EnforceString, index: int, local: object) -> _OutCall:
        for member, value in owner.type.members:
            if member == name.text:
                return _OutCall(0, value)
        return _OutCall(0, local)


class ReadModFieldTest(unittest.TestCase):
    """ReadModField's real body, run against fakes."""

    def setUp(self) -> None:
        bridge = BRIDGE.read_text(encoding="utf-8")
        self.script = _GameScript()
        self.namespace: dict[str, Any] = {
            "GetGame": lambda: SimpleNamespace(GameScript=self.script),
            "EnScript": _EnScript,
            "_OutCall": _OutCall,
        }
        messages = MESSAGES.read_text(encoding="utf-8")
        for name in ("MCPModFieldSpec", "MCPModValue"):
            fake_class(messages, name, self.namespace)
        if INDEX in clean(bridge):
            translate(bridge, INDEX, self.namespace, class_types={"typename"})
        # translate() brings the translator's runtime names (bounded loops, string
        # copies); the body that runs is the one with its out values written back.
        translate(bridge, READ, self.namespace, class_types=LOCAL_TYPES)
        name, code = python_source(bridge, READ, class_types=LOCAL_TYPES)
        exec(compile(_write_outs(code), f"<enforce:{name}>", "exec"), self.namespace)

    def read(self, found: _Found, kind: str, *, var: str = "", getter: str = ""):
        spec = self.namespace["MCPModFieldSpec"]()
        spec.name = EnforceString.of("field")
        spec.type = EnforceString.of(kind)
        spec.var = EnforceString.of(var)
        spec.getter = EnforceString.of(getter)
        return self.namespace["ReadModField"](found, spec)

    def assert_value(self, value, kind: str, expected: object) -> None:
        self.assertIsNotNone(value, "read as failed")
        self.assertEqual(value.field.text, "field")
        self.assertEqual(value.type.text, kind)
        untouched = self.namespace["MCPModValue"]()
        for other, (_sample, slot) in SAMPLES.items():
            with self.subTest(slot=slot):
                wanted = expected if other == kind else getattr(untouched, slot)
                self.assertIs(type(getattr(value, slot)), type(wanted))
                self.assertEqual(getattr(value, slot), wanted)

    def test_a_member_of_each_type_is_read_wherever_it_is_in_the_list(self) -> None:
        for kind, (sample, _slot) in SAMPLES.items():
            for position in range(5):
                with self.subTest(kind=kind, position=position):
                    members: list = [(f"m_Other{i}", value) for i, value in enumerate((1.5, 3, False, 4.0))]
                    members.insert(position, ("m_Wanted", sample))
                    found = _Found(members)
                    self.assert_value(self.read(found, kind, var="m_Wanted"), kind, sample)
                    self.assertEqual(found.type.read, ["m_Wanted"])

    def test_the_default_of_a_member_is_a_value_too(self) -> None:
        for kind, zero in (("float", 0.0), ("int", 0), ("bool", False), ("string", EnforceString(b""))):
            with self.subTest(kind=kind):
                self.assert_value(self.read(_Found([("m_Wanted", zero)]), kind, var="m_Wanted"), kind, zero)

    def test_only_the_exact_name_is_the_member(self) -> None:
        near = [("m_State", 1), ("m_StateOld", 2), ("m_state", 3), ("State", 4), ("m_Stat", 5)]
        for wanted, expected in near:
            with self.subTest(wanted=wanted):
                self.assert_value(self.read(_Found(near), "int", var=wanted), "int", expected)

    def test_a_member_that_is_not_there_is_null_and_nothing_is_read(self) -> None:
        for members in ([], [("m_State", 1)], [("m_StateOld", 2), ("m_state", 3)]):
            for kind in SAMPLES:
                with self.subTest(members=len(members), kind=kind):
                    found = _Found(members)
                    self.assertIsNone(self.read(found, kind, var="m_Missing"))
                    self.assertEqual(found.type.read, [])

    def test_a_read_the_engine_refuses_is_null(self) -> None:
        for kind, (sample, _slot) in SAMPLES.items():
            with self.subTest(kind=kind):
                found = _Found([("m_Other", 1), ("m_Wanted", sample)], refusing={"m_Wanted"})
                self.assertIsNone(self.read(found, kind, var="m_Wanted"))
                self.assertEqual(found.type.read, ["m_Wanted"])

    def test_a_member_of_another_type_is_null(self) -> None:
        # The three pairs measured in game.
        for member, kind in ((1.0, "int"), (10, "float"), (True, "float")):
            with self.subTest(member=member, kind=kind):
                self.assertIsNone(self.read(_Found([("m_Wanted", member)]), kind, var="m_Wanted"))

    def test_a_getter_is_called_and_the_members_are_not_looked_at(self) -> None:
        for kind, (sample, _slot) in SAMPLES.items():
            with self.subTest(kind=kind):
                self.script.called.clear()
                found = _Found([("GetWanted", sample)], getters={"GetWanted": sample})
                self.assert_value(self.read(found, kind, getter="GetWanted"), kind, sample)
                self.assertEqual(self.script.called, ["GetWanted"])
                self.assertEqual(found.type_asked, 0)

    def test_a_getter_the_engine_refuses_is_null(self) -> None:
        for kind in SAMPLES:
            with self.subTest(kind=kind):
                self.script.called.clear()
                self.assertIsNone(self.read(_Found(), kind, getter="GetMissing"))
                self.assertEqual(self.script.called, ["GetMissing"])

    def test_a_type_the_wire_does_not_have_is_null(self) -> None:
        self.assertIsNone(self.read(_Found([("m_Wanted", 1)]), "vector", var="m_Wanted"))
        self.assertIsNone(self.read(_Found(getters={"GetWanted": 1}), "vector", getter="GetWanted"))


class ReadModFieldTextTest(unittest.TestCase):
    def test_get_class_var_is_gone(self) -> None:
        bridge = clean(BRIDGE.read_text(encoding="utf-8"))
        self.assertNotIn("GetClassVar", method_body(bridge, READ))
        self.assertNotIn("GetClassVar", bridge)


if __name__ == "__main__":
    unittest.main()
