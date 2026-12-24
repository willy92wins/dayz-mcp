"""weapon_load: leave the weapon a player holds loaded and chambered (issue #547).

`loadout_apply` and `inventory_give(dest=...)` create a magazine with
`CreateAttachmentEx` (MCPBridge.c CreateLoadoutItem, DispatchInventoryAttach),
and attaching a magazine never chambers a round, so `weapon_fire` refuses with
`chamber_empty` (MCP_Weapon.c FireRefusal). No tool could hand an agent a
weapon ready to fire. `weapon_load` does it on the server, in one call.

These tests pin the wire contract, the lease partition, the admission of an
older PBO, the prune contract, the descriptions that must say what attaching a
magazine does not do, and the Enforce source the game will compile. They do not
launch DayZ or compile the addon.

Engine calls the handler decides with, checked read-only against the DayZ 1.30
vanilla scripts (P:\\scripts):

- Weapon_Base.SpawnAttachedMagazine: 4_world/entities/firearms/weapon_base.c:791
  Magazine SpawnAttachedMagazine(string magazineType = "", int flags = WeaponWithAmmoFlags.CHAMBER)
  It creates the magazine with GetInventory().CreateAttachment (:809), so a null
  return means nothing was attached (the slot is taken or the type is not one of
  the weapon's `magazines`), and it fills rounds only under QUANTITY_RNG (:824)
  and chambers only under CHAMBER (:838-843).
- Weapon_Base.FillChamber: 4_world/entities/firearms/weapon_base.c:949
  bool FillChamber(string ammoType = "", int flags = WeaponWithAmmoFlags.CHAMBER)
  It converts a magazine classname to its ammo type (:962), fills every muzzle
  (:971-993) and ends with RandomizeFSMState + Synchronize (:1000-1001), which
  is what tells the owner's client copy.
- Weapon_Base.FillInnerMagazine: 4_world/entities/firearms/weapon_base.c:859
  bool FillInnerMagazine(string ammoType = "", int flags = WeaponWithAmmoFlags.CHAMBER)
- Weapon_Base.HasInternalMagazine: 4_world/entities/core/inherited/weapon.c:106
  proto native bool HasInternalMagazine(int muzzleIndex)
- Weapon_Base.IsInternalMagazineFull: 4_world/entities/core/inherited/weapon.c:122
  bool IsInternalMagazineFull(int muzzleIndex)
- Weapon_Base.GetMagazine: 4_world/entities/core/inherited/weapon.c:240
  proto native Magazine GetMagazine(int muzzleIndex)
- Weapon_Base.GetMaxMagazineTypeName: 4_world/entities/core/inherited/weapon.c:274
  proto native owned string GetMaxMagazineTypeName(int muzzleIndex)
- Weapon_Base.GetCurrentMuzzle, GetMuzzleCount, IsChamberEmpty:
  4_world/entities/core/inherited/weapon.c, already read by BuildWeaponState
- Magazine.ServerSetAmmoCount: 4_world/entities/itembase/magazine/magazine.c:70
  proto native void ServerSetAmmoCount(int ammoCount)
- Magazine.GetAmmoMax: 4_world/entities/itembase/magazine/magazine.c:160
  int GetAmmoMax()
- WeaponWithAmmoFlags: 4_world/entities/firearms/weapon_base.c:11-29
  NONE = 0, CHAMBER = 1, QUANTITY_RNG = 8, MAX_CAPACITY_MAG = 64
- GameInventory.CreateAttachment: 3_game/systems/inventory/inventory.c:210
  proto native EntityAI CreateAttachment(string typeName)
- Game.ConfigIsExisting and ConfigGetInt, already used by DispatchInventoryGive
  for the `CfgMagazines <type> count` capacity.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from dayz_mcp import loopback, result_prune
from dayz_mcp.bridge_readiness import (
    SERVER_CAPABILITY_BITS,
    _BRIDGE_COMMAND_TOOLS,
    encode_capability_mask,
)
from dayz_mcp.session_coordination import READ_ONLY_COMMANDS, command_requires_lease
from tests._addon_paths import addon_root
from tests.camera_tool_helpers import _ToolCase
from tests.enforce_subset_helpers import clean, method_body
from tests.poll_harness_helpers import _dispatch_branches
from tests._tiers import slow_test

COMMAND = "weapon_load"
DISPATCHER = "DispatchWeaponLoad"
SCRIPTS = addon_root() / "scripts"
MISSION = SCRIPTS / "5_Mission"
BRIDGE_PATH = MISSION / "MCPBridge.c"
MESSAGES_PATH = MISSION / "MCPMessages.c"
CENSUS_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "bridge_capabilities_v1.json"
)

UID = "76561198000000001"
WEAPON_STATE = {
    "muzzle_index": 0,
    "mode_index": 0,
    "mode_name": "semi",
    "jammed": 0,
    "shots": 0,
    "muzzles": [
        {
            "index": 0,
            "chamber_empty": 0,
            "chamber_fired_out": 0,
            "internal_cartridges": 0,
            "magazine_present": 1,
            "magazine_ammo": 30,
        }
    ],
}
LOAD_REPLY = {
    "ok": 1,
    "error": "",
    "type": "M4A1",
    "classname": "Mag_STANAG_30Rnd",
    "found": 1,
    "magazine_created": 1,
    "chambered": 1,
    "weapon_state": WEAPON_STATE,
}
# The refusals the bridge answers before it changes anything. ok=false there, so
# the runtime turns them into a ToolError whose message names the reason.
REFUSALS = (
    "no_weapon_in_hands",
    "internal_magazine",
    "no_magazine_slot",
    "unknown_magazine",
    "magazine_mismatch",
    "ammo_above_capacity",
    "magazine_attach_failed",
    # An internal magazine that added no rounds: nothing changed, so it is a
    # refusal and not an ok reply with an empty chamber and no reason.
    "magazine_fill_failed",
)
# The one failure that comes after the magazine did change: ok stays true, so
# the caller gets the read-back that shows what changed.
AFTER_CHANGE_REFUSAL = "chamber_failed"
# The same shape for the other direction: ammo=0 emptied the magazine but the
# round stayed in the chamber.
CHAMBER_NOT_EMPTIED = "chamber_not_emptied"

# What an agent reads before calling it: the calls it makes, what it refuses,
# and that the read-back is weapon_state's.
DESCRIPTION_PINS = (
    "Load the weapon in a player's hands on the server and chamber a round",
    "SpawnAttachedMagazine",
    "ServerSetAmmoCount",
    "FillChamber",
    "uid is required and never falls back to the first human",
    "internal_magazine",
    "magazine_mismatch",
    "ammo_above_capacity",
    "magazine_fill_failed",
    "direct-load",
    "spent casing",
    "magazine_created",
    "chamber_failed",
    "chamber_not_emptied",
    "weapon_state",
)


def _const_census(source: str, name: str) -> list[str]:
    declarations = re.findall(rf"\b{name}\s*=\s*([^;]+);", source)
    if len(declarations) != 1:
        raise AssertionError(f"{name} occurs {len(declarations)} times")
    chunks = re.findall(r'"([^"]*)"', declarations[0])
    return "".join(chunks).split(",")


def _mask_constant(source: str, name: str) -> str:
    declarations = re.findall(rf'\b{name}\s*=\s*"([^"]*)"\s*;', source)
    if len(declarations) != 1:
        raise AssertionError(f"{name} occurs {len(declarations)} times")
    return declarations[0]


class WirePayloadTest(_ToolCase):
    """What the tool sends, in the shape the bridge's MCPArgs reads."""

    @slow_test
    async def test_minimal_payload_is_the_uid_on_the_server_peer(self) -> None:
        (cmd, args, peer, _timeout), reply = await self._forwarded(
            COMMAND, {"uid": UID}, LOAD_REPLY
        )
        self.assertEqual(cmd, COMMAND)
        self.assertEqual(peer, "server")
        self.assertEqual(args, {"uid": UID})
        self.assertEqual(reply, LOAD_REPLY)

    async def test_magazine_and_ammo_travel_only_when_given(self) -> None:
        (_cmd, args, _peer, _timeout), _reply = await self._forwarded(
            COMMAND,
            {"uid": UID, "magazine": "Mag_STANAG_30Rnd", "ammo": 12},
            LOAD_REPLY,
        )
        self.assertEqual(
            args,
            {
                "uid": UID,
                "magazine": "Mag_STANAG_30Rnd",
                "ammo": 12,
                "ammo_set": True,
            },
        )
        # An explicit 0 is a request: an empty magazine, nothing chambered.
        (_cmd, zero, _peer, _timeout), _reply = await self._forwarded(
            COMMAND, {"uid": UID, "ammo": 0}, LOAD_REPLY
        )
        self.assertEqual(zero, {"uid": UID, "ammo": 0, "ammo_set": True})

    @slow_test
    async def test_blank_uid_is_refused_before_the_bridge(self) -> None:
        for uid in ("", " ", "\t\n", None):
            with self.subTest(uid=uid):
                error = await self._refused(COMMAND, {"uid": uid})
                self.assertIn("uid", error)

    async def test_magazine_must_be_a_classname(self) -> None:
        for magazine in ("Mag STANAG", " Mag_X", ["Mag_X"]):
            with self.subTest(magazine=magazine):
                error = await self._refused(COMMAND, {"uid": UID, "magazine": magazine})
                self.assertIn("magazine", error)

    @slow_test
    async def test_ammo_bounds_are_refused_before_the_bridge(self) -> None:
        for ammo in (-1, 2147483648):
            with self.subTest(ammo=ammo):
                error = await self._refused(COMMAND, {"uid": UID, "ammo": ammo})
                self.assertIn("ammo", error)

    async def test_reply_passes_through_with_the_read_back(self) -> None:
        # A call that attached but did not chamber is still ok=1: the read-back
        # is the answer, and error names the step that did not finish.
        partial = dict(LOAD_REPLY, error=AFTER_CHANGE_REFUSAL, chambered=0)
        _call, reply = await self._forwarded(COMMAND, {"uid": UID}, partial)
        self.assertEqual(reply, partial)
        self.assertEqual(reply["weapon_state"], WEAPON_STATE)

    async def test_the_description_names_what_it_promises(self) -> None:
        description = self.tools[COMMAND].description
        for pin in DESCRIPTION_PINS:
            with self.subTest(pin=pin):
                self.assertIn(pin, description)

    async def test_the_tool_waits_for_the_tool_lock(self) -> None:
        await self._assert_waits_for_the_tool_lock(COMMAND, {"uid": UID})


class LeaseAndAdmissionTest(unittest.TestCase):
    """A mutation needs the lease, and an older PBO is refused by name."""

    def test_weapon_load_is_a_leased_server_mutation(self) -> None:
        self.assertIn(COMMAND, loopback.SERVER_COMMANDS)
        self.assertNotIn(COMMAND, loopback.CLIENT_COMMANDS)
        self.assertEqual(loopback.peer_for_command(COMMAND), "server")
        self.assertNotIn(COMMAND, READ_ONLY_COMMANDS)
        self.assertTrue(command_requires_lease(COMMAND))

    def test_a_stale_pbo_is_refused_by_the_census_before_an_id(self) -> None:
        # A new verb, not a new argv on an existing one: the census guard has
        # to stop it, or a stale PBO answers unknown_command after the id.
        self.assertIn(COMMAND, loopback._CAPABILITY_ADMISSION_COMMANDS)
        self.assertTrue(
            loopback._requires_capability_admission(COMMAND, {"uid": UID})
        )

    def test_the_bridge_census_announces_it(self) -> None:
        self.assertIn(COMMAND, SERVER_CAPABILITY_BITS)
        self.assertEqual(_BRIDGE_COMMAND_TOOLS["server"][COMMAND], COMMAND)
        fixture = json.loads(CENSUS_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(fixture["peers"]["server"][COMMAND], COMMAND)

    def test_a_live_profile_does_not_allow_it(self) -> None:
        # The live profile allows reads and the short admin list; loading a
        # weapon is neither, so it stays refused there with admin on and off.
        self.assertNotIn(COMMAND, loopback.LIVE_ALLOWED_COMMANDS)
        self.assertNotIn(COMMAND, loopback.LIVE_ADMIN_COMMANDS)
        for admin in (False, True):
            with self.subTest(admin=admin):
                self.assertEqual(
                    loopback.live_profile_refusal(
                        COMMAND, enabled=True, admin_enabled=admin
                    ),
                    loopback.LIVE_PROFILE_REFUSED,
                )


class SchemaTest(unittest.TestCase):
    def test_minimal_payload_passes_validation(self) -> None:
        self.assertEqual(
            loopback.validate_command_args(COMMAND, {"uid": UID}), (True, None)
        )

    def test_magazine_and_ammo_pass_validation(self) -> None:
        accepted = (
            {"uid": UID, "magazine": "Mag_STANAG_30Rnd"},
            {
                "uid": UID,
                "magazine": "Mag_STANAG_30Rnd",
                "ammo": 30,
                "ammo_set": True,
            },
            {"uid": UID, "ammo": 0, "ammo_set": True},
        )
        for args in accepted:
            with self.subTest(args=args):
                self.assertEqual(
                    loopback.validate_command_args(COMMAND, args), (True, None)
                )

    def test_bad_payloads_are_refused(self) -> None:
        rejected = (
            {},
            {"uid": ""},
            {"uid": " "},
            {"uid": 7},
            {"uid": UID, "magazine": ""},
            {"uid": UID, "magazine": 3},
            # ammo never travels without its presence flag (fb-20260930-065425-8779).
            {"uid": UID, "ammo": 30},
            {"uid": UID, "ammo": 30, "ammo_set": False},
            {"uid": UID, "ammo": -1, "ammo_set": True},
            {"uid": UID, "ammo": 2147483648, "ammo_set": True},
            {"uid": UID, "extra": 1},
        )
        for args in rejected:
            with self.subTest(args=args):
                self.assertEqual(
                    loopback.validate_command_args(COMMAND, args), (False, "bad_args")
                )


class PruneTest(unittest.TestCase):
    def test_the_two_owned_scalars_survive_on_weapon_load(self) -> None:
        # false is an answer here: nothing was created and the chamber is empty.
        pruned = result_prune.prune_unfilled_fields(
            COMMAND, {"ok": 1, "magazine_created": 0, "chambered": 0}
        )
        self.assertEqual(pruned, {"ok": 1, "magazine_created": 0, "chambered": 0})

    def test_another_command_does_not_report_them(self) -> None:
        # The flat MCPResult sends every scalar on every verb; a 0 there is the
        # unassigned default, never an answer.
        pruned = result_prune.prune_unfilled_fields(
            "weapon_state", {"ok": 1, "magazine_created": 0, "chambered": 0}
        )
        self.assertEqual(pruned, {"ok": 1})

    def test_the_weapon_state_read_back_is_kept(self) -> None:
        pruned = result_prune.prune_unfilled_fields(
            COMMAND, {"ok": 1, "weapon_state": WEAPON_STATE, "timeline": []}
        )
        self.assertEqual(pruned, {"ok": 1, "weapon_state": WEAPON_STATE})


class AttachIsNotChamberDocumentedTest(unittest.TestCase):
    """Issue #547 option 2: the two tools that attach a magazine say so."""

    def test_loadout_apply_and_inventory_give_say_attaching_does_not_chamber(self) -> None:
        # build_app is the registry the descriptions live in; import here so the
        # module stays importable when no MCP dependencies are installed.
        from dayz_mcp.server import ServerConfig, build_app

        app, _runtime = build_app(
            ServerConfig(key="k", port=0, log_sink=lambda _message: None)
        )
        tools = {tool.name: tool for tool in app._tool_manager.list_tools()}
        for name in ("loadout_apply", "inventory_give"):
            description = tools[name].description
            self.assertIn("chamber_empty", description, name)
            self.assertIn("weapon_fire", description, name)
            self.assertIn("weapon_load", description, name)


class EnforceSourceTest(unittest.TestCase):
    def test_dispatch_has_the_branch_and_the_census_matches_the_mask(self) -> None:
        source = BRIDGE_PATH.read_text(encoding="utf-8")
        self.assertIn(COMMAND, _dispatch_branches(source))
        census = _const_census(source, "SERVER_CAPABILITIES")
        self.assertIn(COMMAND, census)
        # The census names are the mask's bit table; the string itself is not
        # in bit order (late verbs are appended to it), so only the set is
        # compared, and the encoder below ties the bits themselves.
        self.assertEqual(set(census), set(SERVER_CAPABILITY_BITS))
        self.assertEqual(
            _mask_constant(source, "SERVER_CAPABILITIES_MASK"),
            encode_capability_mask("server", census),
        )

    def test_the_handler_loads_and_chambers_with_the_verified_calls(self) -> None:
        body = method_body(
            BRIDGE_PATH.read_text(encoding="utf-8"),
            f"protected bool {DISPATCHER}(MCPCommand command, MCPResult result)",
        )
        # The weapon is the one the server holds, which is the copy
        # weapon_fire checks on its own side.
        self.assertIn("GetEntityInHands()", body)
        self.assertIn("Weapon_Base.Cast(", body)
        # A magazine is created with vanilla's own attach call, under no flag
        # that would chamber by accident or randomize the round count.
        self.assertIn(
            "SpawnAttachedMagazine(magazineType, WeaponWithAmmoFlags.NONE)", body
        )
        # Rounds first, then the chamber.
        self.assertIn("ServerSetAmmoCount(", body)
        self.assertIn("FillChamber(", body)
        self.assertLess(body.index("ServerSetAmmoCount("), body.index("FillChamber("))
        self.assertIn("FillInnerMagazine(", body)
        # A spent casing blocks the fill (FillSpecificChamber returns false on
        # a non-empty chamber) and is not a loaded one: the eject runs before
        # FillChamber and chambered only counts a live round.
        self.assertIn("PopCartridgeFromChamber(", body)
        self.assertLess(
            body.index("IsChamberFiredOut("), body.index("FillChamber(")
        )
        chambered_lines = [
            line for line in body.splitlines() if "bool chambered" in line
        ]
        self.assertEqual(len(chambered_lines), 1)
        self.assertIn("IsChamberEmpty(", chambered_lines[0])
        self.assertIn("IsChamberFiredOut(", chambered_lines[0])
        # ammo=0 promises nothing left to fire, so the chamber is emptied too,
        # and the eject is verified: a round that did not come out keeps ok
        # (the count changed) and is named chamber_not_emptied.
        self.assertIn("wanted == 0", body)
        self.assertIn("chamber_not_emptied", body)
        # The emptying is a change the owner's copy has to see, as
        # FillChamber's own end does (weapon_base.c:999-1001).
        self.assertIn("weapon.RandomizeFSMState()", body)
        self.assertIn("weapon.Synchronize()", body)
        # The internal magazine is read from its cartridge counter: the
        # FillInnerMagazine bool counts a refused push as an attempt.
        self.assertIn("GetInternalMagazineCartridgeCount(", body)
        # A direct-load weapon has no magazine to attach: the chamber is the
        # whole load, and a magazine or a count named on one is the refusal.
        self.assertIn("directLoad", body)
        self.assertIn("GetMagazineTypeCount(0) == 0", body)
        # Every refusal the description names exists in the handler.
        for refusal in REFUSALS + (AFTER_CHANGE_REFUSAL, CHAMBER_NOT_EMPTIED):
            with self.subTest(refusal=refusal):
                self.assertIn(f'"{refusal}"', body)
        # The read-back is the block weapon_state answers with.
        self.assertIn("BuildWeaponState(", body)

    def test_the_messages_declare_the_arg_and_the_two_scalars(self) -> None:
        messages = clean(MESSAGES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(messages.count("string magazine;"), 1)
        self.assertEqual(messages.count("bool magazine_created;"), 1)
        self.assertEqual(messages.count("bool chambered;"), 1)
        # The scalars belong to MCPResult, not to a nested class.
        result_start = messages.index("class MCPResult")
        result_end = messages.index("};", result_start)
        block = messages[result_start:result_end]
        self.assertIn("bool magazine_created;", block)
        self.assertIn("bool chambered;", block)


if __name__ == "__main__":
    unittest.main()
