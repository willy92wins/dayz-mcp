"""player_teleport must refuse a client-owned seated occupant.

fb-20260915-014733-81f3: teleporting a vehicle_get_in_client occupant desyncs
client and server. File-only: predicate + Enforce/description contracts; does
not import the Windows-only server stack.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from dayz_mcp.occupant_seat import occupant_client_seated
from tests._addon_paths import addon_root


TOOLS_DIR = Path(__file__).resolve().parents[1]
BRIDGE = addon_root() / "scripts" / "5_Mission" / "MCPBridge.c"
SERVER_PY = TOOLS_DIR / "dayz_mcp" / "server.py"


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


class OccupantClientSeatedPredicateTest(unittest.TestCase):
    def test_on_foot_and_unread_are_not_seated(self) -> None:
        self.assertFalse(
            occupant_client_seated({"ok": 1, "seated": 0, "is_authority_owner": 0})
        )
        self.assertFalse(occupant_client_seated(None))
        self.assertFalse(occupant_client_seated({"ok": 0}))

    def test_client_owned_seat_is_rejected(self) -> None:
        self.assertTrue(
            occupant_client_seated(
                {"seated": 1, "is_owner": 1, "is_authority_owner": 0}
            )
        )
        self.assertTrue(occupant_client_seated({"seated": True}))

    def test_authority_owned_seat_is_not_rejected(self) -> None:
        self.assertFalse(
            occupant_client_seated({"seated": 1, "is_authority_owner": 1})
        )


class OccupantClientSeatedSourceContractTest(unittest.TestCase):
    def test_enforce_rejects_before_set_transform(self) -> None:
        body = _method_body(
            BRIDGE.read_text(encoding="utf-8"),
            "protected bool DispatchPlayerTeleport(",
        )
        self.assertIn('result.error = "occupant_client_seated"', body)
        self.assertIn("IsAuthorityOwner()", body)
        self.assertIn("IsInTransport()", body)
        self.assertIn("GetParent()", body)
        self.assertLess(
            body.index('result.error = "occupant_client_seated"'),
            body.index("veh.SetTransform(mat)"),
        )
        self.assertIn("veh.SetTransform(mat)", body)

    def test_the_three_texts_name_the_refusal_and_the_way_out(self) -> None:
        # Adjacent string literals are one text, as Python reads them.
        text = re.sub(r'"\s*\n\s*f?"', "", SERVER_PY.read_text(encoding="utf-8"))
        refusal = text.index('"error": "occupant_client_seated"')
        texts = {
            "vehicle_enter": text[text.index("Seat the player uid names in the driver seat"): text.index("async def vehicle_enter(")],
            "player_teleport": text[text.index("Teleport a connected player to pos"): text.index("async def player_teleport(")],
            "the hint": text[refusal: text.index("}", refusal)],
        }
        for name, part in texts.items():
            with self.subTest(name):
                self.assertIn("ActionGetOutTransport", part)
                self.assertIn("seated 0 in vehicle_telemetry", part)
                self.assertIn("does not survive the run", part)
                self.assertNotIn("no get-out", part)
                self.assertNotIn("One car per run", part)
        self.assertIn("occupant_client_seated", texts["vehicle_enter"])
        self.assertIn("occupant_client_seated", texts["player_teleport"])
        self.assertIn("from dayz_mcp.occupant_seat import occupant_client_seated", text)


if __name__ == "__main__":
    unittest.main()
