"""player_teleport releases the vehicle deck a player was standing on.

Ticket fb-20261227-154228-0e14. DispatchPlayerTeleport (MCPBridge.c) tells the
owner of an on-foot body where it was put (MCP_RPC_TELEPORTED, one vector); the
owner's client watches its own character for a moment (MCPTeleportReleaseControl,
MCP_TeleportRelease.c) and lets go of the vehicle that still holds it with
LinkToLocalSpaceOf in one tick and UnlinkFromLocalSpace in the next, the pair
measured in game. Bodies are the addon's own bodies run against a fake
character (enforce_subset_helpers; not an Enforce VM).
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from tests._addon_paths import addon_root
from tests.enforce_subset_helpers import (
    EnforceString,
    EnforceVector,
    _bounded,
    clean,
    method_body,
    python_source,
)

REPO = _TOOLS_DIR.parent
ADDON = addon_root() / "scripts"
RELEASE = ADDON / "4_World" / "MCP_TeleportRelease.c"
BRIDGE = ADDON / "5_Mission" / "MCPBridge.c"
CLIENT_BRIDGE = ADDON / "5_Mission" / "MCPClientBridge.c"
RPC_ID = 78541075
TARGET_SIG = "protected bool DispatchPlayerTeleport(MCPCommand command, MCPResult result)"
ONRPC_SIG = "override void OnRPC(PlayerIdentity sender, int rpc_type, ParamsReadContext ctx)"
SEND_SIG = "void MCPSendTeleported(PlayerIdentity identity, vector position)"
WATCH_MEMBERS = (
    "s_Armed",
    "s_PendingUnlink",
    "s_Body",
    "s_Attempt",
    "s_ElapsedS",
    "s_SinceReleaseS",
    "s_SettledS",
    "s_Target",
    "TICK_MAX_S",
    "ARRIVE_RADIUS_M",
    "RETRY_S",
    "SETTLED_S",
    "WATCH_S",
)

_STR_LIT = re.compile(r'"(?:\\.|[^"\\])*"')
_ZERO = EnforceVector((0.0, 0.0, 0.0))
_TO_STRING = re.compile(r"\b([A-Za-z_][\w.]*)\.ToString\(\)")


class _LogString(EnforceString):
    """Enforce string with the concatenation the log lines use."""

    __slots__ = ()

    def __add__(self, other: object) -> "_LogString":
        if not isinstance(other, EnforceString):
            raise TypeError(f"string + {type(other).__name__}")
        return _LogString(self.data + other.data)

    __radd__ = __add__


def _copy(value: object) -> object:
    if isinstance(value, EnforceString):
        return _LogString(value.data)
    return value


def _translate(source: str, signature: str, ns: dict, members=(), class_types=()):
    """Translate one method body; ToString() is ToStr(...) outside literals."""
    body = method_body(source, signature)
    pieces: list[str] = []
    last = 0
    for match in _STR_LIT.finditer(body):
        pieces.append(_TO_STRING.sub(r"ToStr(\1)", body[last : match.start()]))
        pieces.append(match.group(0))
        last = match.end()
    pieces.append(_TO_STRING.sub(r"ToStr(\1)", body[last:]))
    wrapped = signature + "\n{" + "".join(pieces) + "}\n"
    name, code = python_source(
        wrapped, signature, class_types=class_types, members=members
    )
    ns.setdefault("_S", _LogString)
    ns.setdefault("_string_copy", _copy)
    ns.setdefault("_vector", EnforceVector)
    ns.setdefault("_bounded", _bounded)
    exec(compile(code, f"<enforce:{name}>", "exec"), ns)
    return ns[name]


class _Entity:
    """A physics entity: the vehicle deck, the terrain Object or another."""

    def __init__(self, name: str) -> None:
        self._name = name

    def ClassName(self) -> _LogString:
        return _LogString.of(self._name)


class _Char:
    """Fake PlayerBase: the physics the watch reads and the calls it makes."""

    def __init__(self, events: list, pos=(0.0, 0.0, 0.0)) -> None:
        self.events = events
        self.pos = EnforceVector(pos)
        self.alive = True
        self.parent = None
        self.vehicle_cmd = None
        self.linked = None
        self.floor = None
        # A release that worked lets go of linked; a held one leaves it linked.
        self.unlink_works = True
        self.reads = 0
        self.link_calls: list = []
        self.unlink_calls = 0

    def GetPosition(self) -> EnforceVector:
        self.reads += 1
        return self.pos

    def IsAlive(self) -> bool:
        self.reads += 1
        return self.alive

    def GetParent(self):
        self.reads += 1
        return self.parent

    def GetCommand_Vehicle(self):
        self.reads += 1
        return self.vehicle_cmd

    def PhysicsGetLinkedEntity(self):
        self.reads += 1
        return self.linked

    def PhysicsGetFloorEntity(self):
        self.reads += 1
        return self.floor

    def UnlinkFromLocalSpace(self) -> None:
        self.reads += 1
        self.unlink_calls += 1
        self.events.append(("unlink", self, self.linked))
        if self.unlink_works:
            self.linked = None


class _World:
    """The client side: the real watch methods over one fake local player."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.events: list = []
        self.logs: list = []
        self.game_reads = 0
        self.local = None
        self.vehicle = _Entity("Test_Aircraft")
        self.terrain = _Entity("Object")
        self.game = SimpleNamespace(
            IsMultiplayer=True,
            IsClient=True,
            IsServer=False,
            IsDedicatedServer=False,
            GetPlayer=lambda: self.local,
        )
        self.constants = {
            match.group(1): float(match.group(2))
            for match in re.finditer(
                r"static const float (\w+) = ([0-9.]+);", source
            )
        }
        self.ns: dict = {
            "_S": _LogString,
            "_string_copy": _copy,
            "Print": lambda line: self.logs.append(line.text),
            "ToStr": lambda value: _LogString.of(str(value)),
            "GetGame": self._get_game,
            "PlayerBase": SimpleNamespace(Cast=lambda value: value),
            "LinkTo": self._link_to,
            "SetVelocity": self._set_velocity,
            "vector": SimpleNamespace(Zero=EnforceVector((0.0, 0.0, 0.0))),
            "s_Armed": False,
            "s_PendingUnlink": False,
            "s_Body": None,
            "s_Attempt": 0,
            "s_ElapsedS": 0.0,
            "s_SinceReleaseS": 0.0,
            "s_SettledS": 0.0,
            "s_Target": EnforceVector((0.0, 0.0, 0.0)),
            **self.constants,
        }
        for signature in (
            "static void Begin(vector destination)",
            "static bool Arrived(PlayerBase body)",
            "static bool Held(PlayerBase body, bool arrived, IEntity linked, IEntity floorEntity)",
            "static void MaintainFromTick(float timeslice)",
            "static void Shutdown()",
        ):
            _translate(
                source,
                signature,
                self.ns,
                members=WATCH_MEMBERS,
                class_types=("PlayerBase", "IEntity"),
            )

    def _get_game(self):
        self.game_reads += 1
        return self.game

    def _link_to(self, body, vehicle) -> None:
        self.events.append(("link", body, vehicle))
        body.link_calls.append(vehicle)

    def _set_velocity(self, body, velocity) -> None:
        self.events.append(("velocity", body, EnforceVector(velocity)))

    def char(self, *, pos=(0.0, 0.0, 0.0), linked=None, floor=None) -> _Char:
        char = _Char(self.events, pos=pos)
        char.linked = linked
        char.floor = floor
        return char

    def arm(self, destination) -> None:
        self.ns["Begin"](EnforceVector(destination))

    def tick(self, timeslice: float = 0.0625) -> None:
        self.ns["MaintainFromTick"](timeslice)

    def shutdown(self) -> None:
        if "Shutdown" not in self.ns:
            raise AssertionError("MCPTeleportReleaseControl has no Shutdown")
        self.ns["Shutdown"]()


class TeleportReleaseWatchTest(unittest.TestCase):
    """The watch: armed by the message, releases a held character, ends."""

    def setUp(self) -> None:
        self.source = RELEASE.read_text(encoding="utf-8")
        self.world = _World(self.source)
        self.vehicle = self.world.vehicle
        self.terrain = self.world.terrain

    def _linked_once(self, dest) -> _Char:
        char = self.world.char(pos=dest, linked=self.vehicle, floor=None)
        self.world.local = char
        self.world.arm(dest)
        self.world.tick()
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])
        return char

    def test_held_on_arrival_links_in_one_tick_and_unlinks_in_the_next(self) -> None:
        dest = (100.0, 20.0, 100.0)
        self.world.local = self.world.char(pos=dest, linked=self.vehicle, floor=None)
        char = self.world.local
        self.world.arm(dest)
        self.world.tick()
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])
        self.assertEqual(
            self.world.logs,
            ["[DayZ_MCP] player_teleport release attempt=1 vehicle=Test_Aircraft"],
        )
        self.assertTrue(self.world.ns["s_PendingUnlink"])
        self.world.tick()
        self.assertEqual(
            self.world.events,
            [
                ("link", char, self.vehicle),
                ("unlink", char, self.vehicle),
                ("velocity", char, _ZERO),
            ],
        )
        self.assertEqual(char.unlink_calls, 1)
        self.assertIsNone(char.linked)
        # The server's correction leaves it standing: nothing more is called
        # and the watch ends after 1 s in a row.
        char.floor = self.terrain
        char.pos = EnforceVector(dest)
        for _ in range(15):
            self.world.tick()
        self.assertTrue(self.world.ns["s_Armed"])
        self.assertEqual(len(self.world.events), 3)
        self.world.tick()
        self.assertFalse(self.world.ns["s_Armed"])
        self.assertEqual(len(self.world.events), 3)
        self.assertEqual(len(self.world.logs), 1)

    def test_message_before_the_jump_on_the_deck_calls_nothing_until_it_arrives(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self.world.char(pos=(0.0, 0.0, 0.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        self.world.arm(dest)
        for _ in range(4):
            self.world.tick()
        self.assertEqual(self.world.events, [])
        self.assertEqual(self.world.logs, [])
        self.assertTrue(self.world.ns["s_Armed"])
        # the jump: at the destination, nothing under it, still linked
        char.pos = EnforceVector(dest)
        char.floor = None
        self.world.tick()
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])
        self.world.tick()
        self.assertEqual(
            [event[0] for event in self.world.events],
            ["link", "unlink", "velocity"],
        )

    def test_destination_three_metres_from_the_deck_releases_after_the_jump(self) -> None:
        char = self.world.char(pos=(0.0, 0.0, 0.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        self.world.arm((3.0, 0.0, 0.0))
        # 0.5 s on the deck: inside the 5 m, floor and linked the same entity
        for _ in range(4):
            self.world.tick()
        self.assertEqual(self.world.events, [])
        self.assertTrue(self.world.ns["s_Armed"])
        char.pos = EnforceVector((3.0, 0.0, 0.0))
        char.floor = None
        self.world.tick()
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])
        self.world.tick()
        self.assertEqual(
            [event[0] for event in self.world.events],
            ["link", "unlink", "velocity"],
        )

    def test_inside_five_metres_on_the_deck_without_a_jump_ends_after_one_second(self) -> None:
        char = self.world.char(pos=(0.0, 0.0, 0.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        self.world.arm((3.0, 0.0, 0.0))
        for _ in range(15):
            self.world.tick()
        self.assertTrue(self.world.ns["s_Armed"])
        self.world.tick()
        self.assertFalse(self.world.ns["s_Armed"])
        self.assertEqual(self.world.events, [])
        self.assertEqual(self.world.logs, [])

    def test_one_eight_second_tick_does_not_end_the_watch(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self.world.char(pos=(0.0, 0.0, 0.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        self.world.arm(dest)
        self.world.tick(8.0)
        self.assertTrue(self.world.ns["s_Armed"])
        self.assertAlmostEqual(self.world.ns["s_ElapsedS"], 0.1)
        self.assertEqual(self.world.events, [])
        char.pos = EnforceVector(dest)
        char.floor = None
        self.world.tick()
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])

    def test_not_held_on_arrival_calls_nothing_and_ends_after_one_second(self) -> None:
        dest = (10.0, 5.0, 10.0)
        char = self.world.char(pos=dest, linked=None, floor=self.terrain)
        self.world.local = char
        self.world.arm(dest)
        for _ in range(15):
            self.world.tick()
        self.assertTrue(self.world.ns["s_Armed"])
        self.assertEqual(self.world.events, [])
        self.world.tick()
        self.assertFalse(self.world.ns["s_Armed"])
        self.assertEqual(self.world.events, [])
        self.assertEqual(self.world.logs, [])

    def test_another_place_of_the_same_deck_releases_nothing(self) -> None:
        char = self.world.char(pos=(0.0, 0.0, 0.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        self.world.arm((3.0, 0.0, 0.0))
        self.world.tick()
        # it lands on the same deck: floor and linked are that one entity
        char.pos = EnforceVector((3.0, 0.0, 0.0))
        for _ in range(14):
            self.world.tick()
        self.assertTrue(self.world.ns["s_Armed"])
        self.world.tick()
        self.assertFalse(self.world.ns["s_Armed"])
        self.assertEqual(self.world.events, [])
        self.assertEqual(char.unlink_calls, 0)
        self.assertEqual(self.world.logs, [])

    def test_still_held_after_a_release_retries_after_a_quarter_second(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self.world.char(pos=dest, linked=self.vehicle, floor=None)
        char.unlink_works = False
        self.world.local = char
        self.world.arm(dest)
        self.world.tick()  # link, attempt 1
        self.assertEqual(len(char.link_calls), 1)
        self.world.tick()  # unlink: the release; the character stays held
        self.assertEqual(char.unlink_calls, 1)
        self.assertEqual(len(char.link_calls), 1)
        for _ in range(3):
            self.world.tick()  # up to 0.1875 s after the release: not yet
        self.assertEqual(len(char.link_calls), 1)
        self.world.tick()  # 0.25 s after the release: again
        self.assertEqual(len(char.link_calls), 2)
        self.assertEqual(
            self.world.logs[:2],
            [
                "[DayZ_MCP] player_teleport release attempt=1 vehicle=Test_Aircraft",
                "[DayZ_MCP] player_teleport release attempt=2 vehicle=Test_Aircraft",
            ],
        )
        # 5 s after the message with the character still held: the watch ends
        # and leaves its last line.
        for _ in range(74):
            self.world.tick()
        self.assertFalse(self.world.ns["s_Armed"])
        attempts = [line for line in self.world.logs if "release attempt=" in line]
        self.assertEqual(len(attempts), 16)
        self.assertEqual(len({line for line in attempts}), 16)
        self.assertEqual(
            self.world.logs[-1],
            "[DayZ_MCP] player_teleport release watch ended held vehicle=Test_Aircraft attempts=16",
        )
        self.assertEqual(len(char.link_calls), 16)
        self.assertEqual(char.unlink_calls, 16)
        # nothing left attached: a later tick calls nothing more
        self.world.tick()
        self.assertEqual(len(char.link_calls), 16)
        self.assertEqual(char.unlink_calls, 16)

    def test_unlink_runs_on_the_linked_body_when_the_local_player_changes(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self._linked_once(dest)
        other = self.world.char(pos=dest, linked=None, floor=self.terrain)
        self.world.local = other
        self.world.tick()
        self.assertEqual(char.unlink_calls, 1)
        self.assertEqual(other.unlink_calls, 0)
        self.assertEqual(other.link_calls, [])
        self.assertEqual(
            self.world.events,
            [
                ("link", char, self.vehicle),
                ("unlink", char, self.vehicle),
                ("velocity", char, _ZERO),
            ],
        )
        self.assertFalse(self.world.ns["s_PendingUnlink"])

    def test_unlink_runs_on_the_linked_body_when_it_dies(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self._linked_once(dest)
        char.alive = False
        self.world.tick()
        self.assertEqual(char.unlink_calls, 1)
        self.assertEqual(
            self.world.events,
            [
                ("link", char, self.vehicle),
                ("unlink", char, self.vehicle),
                ("velocity", char, _ZERO),
            ],
        )
        self.assertFalse(self.world.ns["s_PendingUnlink"])

    def test_unlink_runs_on_the_linked_body_when_the_watch_has_ended(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self._linked_once(dest)
        self.world.ns["s_Armed"] = False
        self.world.tick()
        self.assertEqual(char.unlink_calls, 1)
        self.assertEqual(self.world.events[1], ("unlink", char, self.vehicle))
        self.assertEqual(self.world.events[2], ("velocity", char, _ZERO))
        self.assertFalse(self.world.ns["s_PendingUnlink"])
        self.assertFalse(self.world.ns["s_Armed"])
        self.world.tick()
        self.assertEqual(len(self.world.events), 3)

    def test_unlink_runs_on_the_linked_body_when_a_new_message_arrives(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self._linked_once(dest)
        self.world.arm((200.0, 20.0, 200.0))
        self.world.tick()
        self.assertEqual(char.unlink_calls, 1)
        self.assertEqual(
            self.world.events,
            [
                ("link", char, self.vehicle),
                ("unlink", char, self.vehicle),
                ("velocity", char, _ZERO),
            ],
        )
        self.assertTrue(self.world.ns["s_Armed"])
        target = self.world.ns["s_Target"]
        self.assertEqual([target[0], target[1], target[2]], [200.0, 20.0, 200.0])

    def test_an_armed_tick_reads_each_physics_value_once(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self.world.char(pos=dest, linked=self.vehicle, floor=None)
        self.world.local = char
        self.world.arm(dest)
        self.world.tick()  # link, attempt 1: position, linked, floor, alive, parent, vehicle command
        self.assertEqual(char.reads, 6)

    def test_idle_client_makes_no_engine_call(self) -> None:
        char = self.world.char(pos=(1.0, 2.0, 3.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        for _ in range(5):
            self.world.tick()
        self.assertEqual(self.world.game_reads, 0)
        self.assertEqual(char.reads, 0)
        self.assertEqual(self.world.events, [])
        self.assertEqual(self.world.logs, [])

    def test_arrived_is_under_five_metres_horizontally(self) -> None:
        dest = (5.0, 0.0, 0.0)
        char = self.world.char(pos=(0.0, 50.0, 0.0), linked=self.vehicle, floor=None)
        self.world.local = char
        self.world.arm(dest)
        self.world.tick()  # exactly 5 m in x, 50 m above: not arrived
        self.assertEqual(self.world.events, [])
        char.pos = EnforceVector((0.01, 50.0, 0.0))
        self.world.tick()  # 4.99 m in x: arrived, the height does not count
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])

    def test_the_watch_times_are_the_values_of_the_ticket(self) -> None:
        constants = self.world.constants
        self.assertEqual(constants["TICK_MAX_S"], 0.1)
        self.assertEqual(constants["ARRIVE_RADIUS_M"], 5.0)
        self.assertEqual(constants["RETRY_S"], 0.25)
        self.assertEqual(constants["SETTLED_S"], 1.0)
        self.assertEqual(constants["WATCH_S"], 5.0)


class TeleportReleaseMissionEndTest(unittest.TestCase):
    """Mission end between the link tick and the unlink tick (review P1)."""

    def setUp(self) -> None:
        self.source = RELEASE.read_text(encoding="utf-8")
        self.world = _World(self.source)
        self.vehicle = self.world.vehicle

    def _linked_once(self, dest) -> _Char:
        char = self.world.char(pos=dest, linked=self.vehicle, floor=None)
        self.world.local = char
        self.world.arm(dest)
        self.world.tick()
        self.assertEqual(self.world.events, [("link", char, self.vehicle)])
        return char

    def test_shutdown_unlinks_the_body_owed_an_unlink_and_clears_the_watch(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self._linked_once(dest)
        self.assertTrue(self.world.ns["s_PendingUnlink"])
        self.assertIs(self.world.ns["s_Body"], char)
        self.world.shutdown()
        self.assertEqual(char.unlink_calls, 1)
        self.assertEqual(
            self.world.events,
            [("link", char, self.vehicle), ("unlink", char, self.vehicle)],
        )
        # Mission teardown only lets go; it does not brake.
        self.assertEqual([event[0] for event in self.world.events], ["link", "unlink"])
        self.assertFalse(self.world.ns["s_PendingUnlink"])
        self.assertIsNone(self.world.ns["s_Body"])
        self.assertFalse(self.world.ns["s_Armed"])

    def test_the_next_mission_is_idle_after_shutdown(self) -> None:
        dest = (100.0, 20.0, 100.0)
        char = self._linked_once(dest)
        self.world.shutdown()
        next_char = self.world.char(pos=dest, linked=self.vehicle, floor=None)
        self.world.local = next_char
        game_reads = self.world.game_reads
        char_reads = char.reads
        self.world.tick(0.0)  # MissionGameplay.OnMissionStart calls OnTick(0.0)
        self.world.tick()
        self.assertEqual(self.world.game_reads, game_reads)
        self.assertEqual(char.reads, char_reads)
        self.assertEqual(next_char.reads, 0)
        self.assertEqual(next_char.link_calls, [])
        self.assertEqual(next_char.unlink_calls, 0)

    def test_shutdown_with_nothing_armed_calls_no_engine_method(self) -> None:
        char = self.world.char(pos=(1.0, 2.0, 3.0), linked=self.vehicle, floor=self.vehicle)
        self.world.local = char
        self.world.shutdown()
        self.assertEqual(self.world.game_reads, 0)
        self.assertEqual(char.reads, 0)
        self.assertEqual(self.world.events, [])

    def test_the_client_bridge_shutdown_shuts_the_watch_down(self) -> None:
        client = CLIENT_BRIDGE.read_text(encoding="utf-8")
        shutdown = method_body(client, "void Shutdown()")
        self.assertEqual(shutdown.count("MCPTeleportReleaseControl.Shutdown();"), 1)


class _ReadCtx:
    def __init__(self, payload=None) -> None:
        self.payload = payload

    def Read(self, target) -> bool:
        if self.payload is None:
            return False
        for index in range(3):
            target[index] = self.payload[index]
        return True


class _RpcPeer:
    """A PlayerBase on one side: the real OnRPC and send method over doubles."""

    def __init__(self, source: str, *, client=True, server=False, dedicated=False) -> None:
        self.begun: list = []
        self.sent: list = []
        self.this = object()
        self.local = self.this
        self.is_client = client
        self.is_server = server
        self.is_dedicated = dedicated
        self.multiplayer = True
        peer = self
        self.rpc_id = int(
            re.search(r"^const int MCP_RPC_TELEPORTED = (\d+);$", source, re.M).group(1)
        )
        self.game = SimpleNamespace(
            IsClient=lambda: peer.is_client,
            IsServer=lambda: peer.is_server,
            IsDedicatedServer=lambda: peer.is_dedicated,
            IsMultiplayer=lambda: peer.multiplayer,
            GetPlayer=lambda: peer.local,
        )

        class _Rpc:
            def __init__(self) -> None:
                self.values: list = []

            def Write(self, value) -> bool:
                self.values.append(value)
                return True

            def Send(self, target, rpc_type, reliable, identity) -> None:
                peer.sent.append((target, rpc_type, reliable, identity, list(self.values)))

        self.ns: dict = {
            "_S": _LogString,
            "_string_copy": _copy,
            "this": self.this,
            "super": SimpleNamespace(OnRPC=lambda *_a: None),
            "GetGame": lambda: peer.game,
            "PlayerBase": SimpleNamespace(Cast=lambda value: value),
            "ScriptRPC": _Rpc,
            "Print": lambda line: None,
            "MCP_RPC_TELEPORTED": self.rpc_id,
            "MCPTeleportReleaseControl": SimpleNamespace(
                Begin=lambda destination: peer.begun.append(
                    [destination[0], destination[1], destination[2]]
                )
            ),
        }
        _translate(
            source,
            ONRPC_SIG,
            self.ns,
            class_types=("PlayerIdentity", "ParamsReadContext", "PlayerBase"),
        )
        _translate(
            source,
            SEND_SIG,
            self.ns,
            class_types=("PlayerIdentity", "ScriptRPC"),
        )

    def deliver(self, payload, rpc_type=None) -> None:
        self.ns["OnRPC"](None, self.rpc_id if rpc_type is None else rpc_type, _ReadCtx(payload))

    def send(self, identity, position) -> None:
        self.ns["MCPSendTeleported"](identity, EnforceVector(position))


class TeleportReleaseMessageTest(unittest.TestCase):
    """The message: armed on the owner client, ignored on a server or elsewhere."""

    def setUp(self) -> None:
        self.source = RELEASE.read_text(encoding="utf-8")

    def test_the_message_carries_the_destination_of_the_ticket(self) -> None:
        peer = _RpcPeer(self.source)
        self.assertEqual(peer.rpc_id, RPC_ID)

    def test_the_owner_client_arms_the_watch_with_the_destination(self) -> None:
        peer = _RpcPeer(self.source)
        peer.deliver((10.0, 2.0, 30.0))
        self.assertEqual(peer.begun, [[10.0, 2.0, 30.0]])
        # another rpc type is none of this handler's business
        peer.deliver((1.0, 1.0, 1.0), rpc_type=78541074)
        self.assertEqual(len(peer.begun), 1)

    def test_a_server_ignores_the_message(self) -> None:
        dedicated = _RpcPeer(self.source, client=False, server=True, dedicated=True)
        dedicated.deliver((10.0, 2.0, 30.0))
        self.assertEqual(dedicated.begun, [])
        host = _RpcPeer(self.source, client=True, server=True, dedicated=False)
        host.deliver((10.0, 2.0, 30.0))
        self.assertEqual(host.begun, [])

    def test_a_body_that_is_not_the_local_player_ignores_the_message(self) -> None:
        peer = _RpcPeer(self.source)
        peer.local = object()
        peer.deliver((10.0, 2.0, 30.0))
        self.assertEqual(peer.begun, [])

    def test_a_message_without_its_vector_arms_nothing(self) -> None:
        peer = _RpcPeer(self.source)
        peer.deliver(None)
        self.assertEqual(peer.begun, [])

    def test_the_send_writes_the_position_to_the_owner_of_the_body(self) -> None:
        peer = _RpcPeer(self.source, client=False, server=True, dedicated=True)
        identity = object()
        peer.send(identity, (4.0, 5.0, 6.0))
        self.assertEqual(len(peer.sent), 1)
        target, rpc_type, reliable, sent_to, values = peer.sent[0]
        self.assertIs(target, peer.this)
        self.assertEqual(rpc_type, RPC_ID)
        self.assertTrue(reliable)
        self.assertIs(sent_to, identity)
        self.assertEqual(len(values), 1)
        self.assertEqual([values[0][0], values[0][1], values[0][2]], [4.0, 5.0, 6.0])

    def test_the_send_does_nothing_without_an_identity_or_multiplayer(self) -> None:
        peer = _RpcPeer(self.source, client=False, server=True, dedicated=True)
        peer.send(None, (4.0, 5.0, 6.0))
        self.assertEqual(peer.sent, [])
        peer.multiplayer = False
        peer.send(object(), (4.0, 5.0, 6.0))
        self.assertEqual(peer.sent, [])


def _enclosing_block(text: str, marker: str) -> str:
    at = text.index(marker)
    depth = 0
    start = -1
    for index in range(at, -1, -1):
        char = text[index]
        if char == "}":
            depth += 1
        elif char == "{":
            if depth == 0:
                start = index
                break
            depth -= 1
    if start < 0:
        raise AssertionError(f"{marker} is not inside a block")
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unbalanced block around {marker}")


class TeleportReleaseSourceTest(unittest.TestCase):
    """Source pins: the measured pair, the bridge send and its one id."""

    def setUp(self) -> None:
        self.source = RELEASE.read_text(encoding="utf-8")

    def test_link_to_is_the_measured_pair_in_the_order_measured(self) -> None:
        signature = "static void LinkTo(PlayerBase body, IEntity vehicle)"
        body = method_body(self.source, signature)
        for line in (
            "vector hull[4];",
            "vector bodyMat[4];",
            "vector place[4];",
        ):
            self.assertIn(line, body)
        steps = (
            "vehicle.GetTransform(hull);",
            "body.GetTransform(bodyMat);",
            "Math3D.MatrixInvMultiply4(hull, bodyMat, place);",
            "body.LinkToLocalSpaceOf(vehicle, place);",
        )
        position = -1
        for step in steps:
            next_at = body.find(step, position + 1)
            self.assertGreater(next_at, position, step)
            position = next_at
        self.assertEqual(body.count("LinkToLocalSpaceOf"), 1)

    def test_the_unlink_runs_unqualified_on_the_linked_body(self) -> None:
        tick = method_body(self.source, "static void MaintainFromTick(float timeslice)")
        self.assertEqual(tick.count("UnlinkFromLocalSpace()"), 1)
        self.assertIn("body.UnlinkFromLocalSpace();", tick)
        shutdown = method_body(self.source, "static void Shutdown()")
        self.assertEqual(shutdown.count("UnlinkFromLocalSpace()"), 1)
        self.assertIn("body.UnlinkFromLocalSpace();", shutdown)
        self.assertEqual(self.source.count("UnlinkFromLocalSpace()"), 2)
        self.assertEqual(clean(self.source).count("SetVelocity("), 1)
        brake = "SetVelocity(body, vector.Zero);"
        self.assertEqual(tick.count("SetVelocity("), 1)
        self.assertIn(brake, tick)
        block = _enclosing_block(tick, brake)
        self.assertIn("body.UnlinkFromLocalSpace();", block)
        self.assertLess(block.index("body.UnlinkFromLocalSpace();"), block.index(brake))
        self.assertNotIn("SetVelocity", shutdown)

    def test_the_release_file_keeps_no_ref_and_names_whose_teleport_it_is(self) -> None:
        code = clean(self.source)
        self.assertIsNone(re.search(r"\bref\s+\w", code))
        self.assertIsNone(re.search(r"\blocal\b", code))
        self.assertIn("keeps the behaviour of the game, fall included", self.source)
        self.assertIn("must not hide that fall from the person testing one", self.source)

    def test_the_watch_is_maintained_from_on_tick_before_the_job_runner(self) -> None:
        client = CLIENT_BRIDGE.read_text(encoding="utf-8")
        tick = method_body(client, "void OnTick(float timeslice)")
        call = "MCPTeleportReleaseControl.MaintainFromTick(timeslice);"
        self.assertEqual(tick.count(call), 1)
        at = tick.index(call)
        self.assertGreater(at, tick.index("MCPPlayerMoveControl.MaintainFromTick(m_Tick);"))
        self.assertLess(at, tick.index("m_JobRunner.Tick"))

    def test_on_foot_branch_sends_after_set_position_with_the_applied_position(self) -> None:
        bridge = BRIDGE.read_text(encoding="utf-8")
        body = method_body(bridge, TARGET_SIG)
        send = "player.MCPSendTeleported(player.GetIdentity(), applied);"
        self.assertEqual(body.count(send), 1)
        self.assertEqual(bridge.count("MCPSendTeleported"), 1)
        on_foot = _enclosing_block(body, "player.SetPosition(position);")
        self.assertIn("player_climbing", on_foot)
        self.assertNotIn("SetTransform", on_foot)
        set_at = on_foot.index("player.SetPosition(position);")
        applied_at = on_foot.index("applied = player.GetPosition();")
        send_at = on_foot.index(send)
        self.assertLess(set_at, applied_at)
        self.assertLess(applied_at, send_at)
        # the seated branch and the refusals sit before this block, so the
        # one send of the body is on the on-foot branch only
        before = body[: body.index(on_foot)]
        self.assertIn("veh.SetTransform(mat);", before)
        self.assertIn('result.error = "occupant_client_seated";', before)

    def test_the_rpc_number_appears_once_in_the_tree_as_a_constant(self) -> None:
        roots = [ADDON, REPO / "docs", REPO / "tools" / "dayz_mcp"]
        files = [REPO / "CHANGELOG.md"]
        for root in roots:
            files += [
                path
                for path in sorted(root.rglob("*"))
                if path.is_file() and path.suffix in {".c", ".py", ".md"}
            ]
        hits = []
        for path in files:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if str(RPC_ID) in text:
                hits.append((path, text.count(str(RPC_ID))))
        self.assertEqual(hits, [(RELEASE, 1)])
        self.assertIn(f"const int MCP_RPC_TELEPORTED = {RPC_ID};", self.source)


if __name__ == "__main__":
    unittest.main()
