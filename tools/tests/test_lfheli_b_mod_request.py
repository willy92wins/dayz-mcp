"""LFHeli PR B, the object_at mod request of the server bridge (LB-P1).

Measured in game (GA290, run d062dcd6, DayZDiag 1.30.164423.89): a telemetry_read
or vehicle_prepare_fixture object_at for a type without a mod adapter answered
bad_args from the bridge, because an array member absent from the command JSON
does not reach MCPArgs as null, and ValidateTelemetryArgs took a non-null
mod_fields as an adapter's request with zero classes.

The contract, written as the oracle before the fix. The mod request is decided
by one helper of the server bridge,

    protected bool CopyTelemetryModRequest(MCPArgs args, MCPTelemetryValidation validation)

run here as a restricted translation of its real Enforce body
(tests/enforce_subset_helpers.py, while loops only) against fakes:

- a list counts as sent only when it is not null and holds at least one element;
- neither sent: validation.mod_classes and validation.mod_fields stay null and
  the helper returns true, so PopulateTelemetryMod leaves at its first check and
  the answer carries neither mod nor mod_errors, as on main;
- exactly one sent: false;
- both sent: false above TELEMETRY_MOD_MAX_CLASSES classes or
  TELEMETRY_MOD_MAX_FIELDS fields, or for a spec with an empty name or type, or
  without exactly one of var and getter; otherwise both lists are copied into
  validation and the helper returns true.

ValidateTelemetryArgs, object_at branch, calls it and answers bad_args when it
returns false, before validation.ok is set. The MCPMessages.c comments no longer
say that an absent array arrives as null.
"""

from __future__ import annotations

import re
import unittest

from tests._addon_paths import addon_root
from tests.enforce_subset_helpers import EnforceArray, EnforceString, fake_class, method_body, translate

SCRIPTS = addon_root() / "scripts" / "5_Mission"
BRIDGE = SCRIPTS / "MCPBridge.c"
MESSAGES = SCRIPTS / "MCPMessages.c"

HELPER = "protected bool CopyTelemetryModRequest(MCPArgs args, MCPTelemetryValidation validation)"
VALIDATE = "protected MCPTelemetryValidation ValidateTelemetryArgs(MCPArgs args)"
FLOAT_UNSET = 3.4028234663852886e38


def _squash(text: str) -> str:
    return " ".join(text.split())


class ModRequestTest(unittest.TestCase):
    """CopyTelemetryModRequest's real body, run against fakes."""

    def setUp(self) -> None:
        messages = MESSAGES.read_text(encoding="utf-8")
        self.namespace: dict = {
            "array": EnforceArray,
            "TELEMETRY_MOD_MAX_CLASSES": 8,
            "TELEMETRY_MOD_MAX_FIELDS": 32,
        }
        for name in ("MCPArgs", "MCPTelemetryValidation", "MCPModFieldSpec"):
            fake_class(messages, name, self.namespace, constants={"MCP_ARG_FLOAT_UNSET": FLOAT_UNSET})
        self.copy = translate(
            BRIDGE.read_text(encoding="utf-8"),
            HELPER,
            self.namespace,
            class_types={"MCPArgs", "MCPTelemetryValidation", "MCPModFieldSpec", "string", "array"},
        )

    def spec(self, name="state", kind="int", *, var="m_State", getter=""):
        spec = self.namespace["MCPModFieldSpec"]()
        spec.name = EnforceString.of(name)
        spec.type = EnforceString.of(kind)
        spec.var = EnforceString.of(var)
        spec.getter = EnforceString.of(getter)
        return spec

    def request(self, classes, specs):
        args = self.namespace["MCPArgs"]()
        args.mod_classes = None if classes is None else EnforceArray([EnforceString.of(c) for c in classes])
        args.mod_fields = None if specs is None else EnforceArray(list(specs))
        validation = self.namespace["MCPTelemetryValidation"]()
        return args, validation, self.copy(args, validation)

    def test_both_empty_is_no_request(self) -> None:
        _args, validation, ok = self.request([], [])
        self.assertTrue(ok)
        self.assertIsNone(validation.mod_classes)
        self.assertIsNone(validation.mod_fields)

    def test_both_null_is_no_request(self) -> None:
        _args, validation, ok = self.request(None, None)
        self.assertTrue(ok)
        self.assertIsNone(validation.mod_classes)
        self.assertIsNone(validation.mod_fields)

    def test_classes_without_fields_is_refused(self) -> None:
        for fields in ([], None):
            with self.subTest(fields=fields):
                _args, _validation, ok = self.request(["LFHeli_Base"], fields)
                self.assertFalse(ok)

    def test_fields_without_classes_is_refused(self) -> None:
        for classes in ([], None):
            with self.subTest(classes=classes):
                _args, _validation, ok = self.request(classes, [self.spec()])
                self.assertFalse(ok)

    def test_an_adapter_request_is_copied(self) -> None:
        specs = [self.spec(), self.spec("agl", "float", var="", getter="LFHeliHudAGL")]
        args, validation, ok = self.request(["LFHeli_Base"], specs)
        self.assertTrue(ok)
        self.assertEqual([c.data for c in validation.mod_classes], [b"LFHeli_Base"])
        self.assertEqual(validation.mod_fields.Count(), 2)
        self.assertIs(validation.mod_fields.Get(0), args.mod_fields.Get(0))

    def test_the_caps(self) -> None:
        cases = (
            (["C%d" % i for i in range(8)], 32, True),
            (["C%d" % i for i in range(9)], 1, False),
            (["LFHeli_Base"], 33, False),
        )
        for classes, count, expected in cases:
            with self.subTest(classes=len(classes), fields=count):
                specs = [self.spec("f%d" % i) for i in range(count)]
                _args, _validation, ok = self.request(classes, specs)
                self.assertIs(ok, expected)

    def test_each_spec_is_checked(self) -> None:
        bad = (
            self.spec(name=""),
            self.spec(kind=""),
            self.spec(var="", getter=""),
            self.spec(var="m_State", getter="GetState"),
        )
        for index, spec in enumerate(bad):
            with self.subTest(case=index):
                _args, _validation, ok = self.request(["LFHeli_Base"], [self.spec("good"), spec])
                self.assertFalse(ok)


class ValidatorTextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bridge = BRIDGE.read_text(encoding="utf-8")
        self.body = _squash(method_body(self.bridge, VALIDATE))

    def test_the_object_at_branch_uses_the_helper_before_ok(self) -> None:
        call = re.search(
            r"if \( ?!CopyTelemetryModRequest\(args, validation\) ?\) \{ validation\.error = \"bad_args\"; return validation; \}",
            self.body,
        )
        self.assertIsNotNone(call, "object_at must answer bad_args when CopyTelemetryModRequest refuses")
        self.assertLess(call.start(), self.body.find("validation.ok = true;"))

    def test_the_validator_no_longer_copies_the_lists_itself(self) -> None:
        for needle in (
            "validation.mod_fields = args.mod_fields;",
            "validation.mod_classes = args.mod_classes;",
            "if (args.mod_fields)",
        ):
            with self.subTest(needle=needle):
                self.assertFalse(needle in self.body, f"ValidateTelemetryArgs still holds {needle!r}")


class CommentsTest(unittest.TestCase):
    def test_no_comment_claims_an_absent_array_is_null(self) -> None:
        messages = MESSAGES.read_text(encoding="utf-8")
        for claim in (
            "An absent ref (mod_classes, mod_fields) arrives as null, not as an empty array.",
            "telemetry_read object_at, only when a mod adapter asked. Absent is null.",
        ):
            with self.subTest(claim=claim):
                self.assertFalse(claim in messages, f"MCPMessages.c still says: {claim}")


if __name__ == "__main__":
    unittest.main()
