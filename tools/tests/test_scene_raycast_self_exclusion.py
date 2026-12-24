"""scene_raycast excludes a player only by identity, and only when asked.

A ray from the head used to hit the caller's own body at 0.004 m (A1 8bad8055).
The first fix then skipped any player whose chest was within 1.5 m of `from`
(and the nearest player at any distance when ignore="player"), so a ray from
1 m toward a Survivor returned the wall behind them, with no opt-out (Sol 6.2).

The contract, in the Enforce source:
- ResolveRaycastIgnore returns a player only when ignore="player" and uid is
  that player's PlayerIdentity.GetPlainId(); the default empty ignore returns
  none, so a nearby player stays a hit;
- IsRaycastSelfHit is true for that player and for anything whose hierarchy
  root player it is (worn, in the inventory, in the hands);
- PopulateRaycastRVProxy and PopulateRaycastBullet never skip and never move
  the origin (Sol 6.2 03:51, round 7). Invariant: every cast is the whole
  [from, to]; only the requested player's objects are ever excluded (rvproxy:
  the excluded list, all met so far; bullet: the ignore slot, the last one), so
  a cast with no contact proves [from, to] free of everything else, and any
  other contact is the answer (the nearest by distance from from). A cast that
  returns only objects already excluded (bullet: met before) proves nothing:
  gap_unverified + budget_exhausted. So is a ray that uses
  RAYCAST_SELF_SKIP_MAX recasts; scene_raycast answers raycast_budget_exhausted
  and the LOS reads treat it as not clear;
- every reported distance is from the original from.

Seven bridge methods run here, translated line by line from their own text
(tests/enforce_subset_helpers.py). Nothing here measures the engine: the engine
side is the in-game check named in the report of the PR.
"""
from __future__ import annotations

import os
import random
import re
import struct
import unittest
from types import SimpleNamespace

from tests._addon_paths import addon_root
from tests.enforce_subset_helpers import EnforceArray, EnforceString, EnforceVector, method_body, translate
from tests._tiers import slow_test


def _normalized(self: object) -> object:
    values = list(self)  # type: ignore[arg-type]
    length = sum(a * a for a in values) ** 0.5
    if length <= 0.0:
        return type(self)((0.0, 0.0, 0.0))  # type: ignore[call-arg]
    return type(self)(tuple(a / length for a in values))  # type: ignore[call-arg]


if not hasattr(EnforceVector, "Normalized"):
    EnforceVector.Normalized = _normalized  # type: ignore[attr-defined]

SOURCE = (addon_root() / "scripts" / "5_Mission" / "MCPBridge.c").read_text(encoding="utf-8")

SIG_DISPATCH = "protected bool DispatchSceneRaycast(MCPCommand command, MCPResult result)"
SIG_VALIDATE = "protected MCPRaycastValidation ValidateRaycastArgs(MCPArgs args)"
SIG_FIND = "protected Human FindHumanByUid(string uid)"
SIG_RESOLVE = "protected Object ResolveRaycastIgnore(MCPArgs args)"
SIG_SELF = "protected bool IsRaycastSelfHit(Object obj, Object owner)"
SIG_RV = "protected void PopulateRaycastRVProxy(MCPRaycastValidation validation, Object ignore, MCPRaycastHit hit)"
SIG_BULLET = "protected void PopulateRaycastBullet(MCPRaycastValidation validation, Object ignore, MCPRaycastHit hit)"
SIG_FILL = "protected void FillRaycastRVHit(MCPRaycastValidation validation, RaycastRVResult rayHit, MCPRaycastHit hit)"
SIG_LOS = "protected bool HasLineOfSight(PlayerBase player, vector head, vector target, float radius)"
BULLET_CALL = (
    "ok = DayZPhysics.RayCastBullet(origin, validation.to, collisionLayerMask, ignore, "
    "hitObject, hitPosition, hitNormal, hitFraction);"
)
# The translator has no mixed value/out calls: every bullet cast becomes a value call
# with the same from, to and ignore, plus reads of what it wrote. Nothing else changes.
_BULLET_RE = re.compile(
    r"DayZPhysics\.RayCastBullet\(([\w.]+), ([\w.]+), collisionLayerMask, (\w+), (\w+), (\w+), (\w+), (\w+)\);"
)


def _fake_bullet_calls(source: str) -> str:
    return _BULLET_RE.sub(
        lambda m: "BulletCast(%s, %s, %s); %s = BulletObject(); %s = BulletPosition(); %s = BulletNormal(); %s = 0.5;"
        % m.groups(),
        source,
    )


CLASS_TYPES = (
    "array", "Object", "Man", "EntityAI", "RaycastRVResult", "RaycastRVParams",
    "PhxInteractionLayers", "MCPRaycastValidation", "MCPRaycastHit",
)
_FLOAT_CONST = re.compile(r"protected const float (\w+) = ([-0-9.]+);")
_INT_CONST = re.compile(r"protected const int (\w+) = (-?\d+);")


class V(list):
    """A world position: what `+` of two positions gives, componentwise."""

    def __add__(self, other: object) -> "V":
        return V(a + b for a, b in zip(self, other))  # type: ignore[arg-type]

    def __sub__(self, other: object) -> "V":
        return V(a - b for a, b in zip(self, other))  # type: ignore[arg-type]

    def __mul__(self, other: object) -> "V":
        scale = float(other)  # type: ignore[arg-type]
        return V(a * scale for a in self)

    def Normalized(self) -> "V":
        length = sum(a * a for a in self) ** 0.5
        if length <= 0.0:
            return V((0.0, 0.0, 0.0))
        return V(a / length for a in self)


class LocalVector(V):
    """A declared vector local (`vector v = ...;`): copied, three floats, same arithmetic."""

    def __init__(self, value=(0.0, 0.0, 0.0)) -> None:
        components = [float(component) for component in value]
        if len(components) != 3:
            raise AssertionError(f"a vector has 3 components, not {len(components)}")
        super().__init__(components)


def _constants() -> dict[str, float]:
    found: dict[str, float] = {name: float(value) for name, value in _FLOAT_CONST.findall(SOURCE)}
    found.update({name: int(value) for name, value in _INT_CONST.findall(SOURCE)})
    return found


class Thing:
    """An Object. entity=True makes it an EntityAI, whose root player is `root`."""

    def __init__(self, type_name: str, entity: bool = True, root: object = None, uid: str = "") -> None:
        self.type_name = type_name
        self.entity = entity
        self.root = root
        self.uid = uid
        self.pos = V((0.0, 0.0, 0.0))

    def GetType(self) -> EnforceString:
        return EnforceString.of(self.type_name)

    def ClassName(self) -> EnforceString:
        return EnforceString.of("Class_" + self.type_name)

    def GetHierarchyRootPlayer(self) -> object:
        return self.root

    def GetPosition(self) -> V:
        return self.pos

    def GetIdentity(self) -> object:
        if not self.uid:
            return None
        uid = self.uid
        return SimpleNamespace(GetPlainId=lambda: EnforceString.of(uid))

    def __repr__(self) -> str:
        return f"<{self.type_name} {self.uid}>"


def _hit_row(obj: object, pos: tuple[float, float, float], level: int = 0, parent: object = None) -> SimpleNamespace:
    return SimpleNamespace(
        obj=obj,
        pos=V(pos),
        dir=V((0.0, 1.0, 0.0)),
        component=0,
        hierLevel=level,
        parent=parent,
        entry=1,
        exit=1,
        surface=None,
    )


def _distance_sq(a: object, b: object) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b))  # type: ignore[arg-type]


def _namespace(
    players: list[Thing],
    rows: list[SimpleNamespace] | None = None,
    rv_proxy=None,
) -> dict[str, object]:
    constants = _constants()
    game = SimpleNamespace(GetPlayers=lambda out: out.extend(players))
    engine_calls: list[object] = []

    def raycast_rv_proxy(params: object, results: list, excluded: object = None) -> bool:
        # The excluded list as it was at this cast (the bridge keeps adding to it).
        params.excluded = list(excluded) if excluded is not None else []
        engine_calls.append(params)
        if rv_proxy is not None:
            return rv_proxy(params, results, engine_calls)
        results.extend(rows or [])
        return bool(rows)

    def cast_entity(obj: Thing | None) -> Thing | None:
        return obj if obj is not None and obj.entity else None

    def vector_to_array(source: V, target: list) -> None:
        target[:] = list(source)

    def find_human_by_uid(uid: object) -> Thing | None:
        # Mirrors FindHumanByUid (GetPlainId); the translator cannot declare PlayerIdentity.
        key = uid.text if hasattr(uid, "text") else str(uid)
        if key == "":
            return None
        for player in players:
            ident = player.GetIdentity()
            if not ident:
                continue
            plain = ident.GetPlainId()
            if plain == uid or getattr(plain, "text", None) == key:
                return player
        return None

    namespace: dict[str, object] = {
        **constants,
        "float": SimpleNamespace(MAX=3.4028234663852886e38),
        "vector": SimpleNamespace(
            DistanceSq=_distance_sq,
            Distance=lambda a, b: _distance_sq(a, b) ** 0.5,
        ),
        "Vector": lambda x, y, z: V((x, y, z)),
        "GetGame": lambda: game,
        "EntityAI": SimpleNamespace(Cast=cast_entity),
        "Human": SimpleNamespace(Cast=lambda player: player),
        "array": EnforceArray,
        "RaycastRVParams": lambda *args: SimpleNamespace(args=args, type=None),
        "DayZPhysics": SimpleNamespace(RaycastRVProxy=raycast_rv_proxy),
        "VectorToArray": vector_to_array,
        "FindHumanByUid": find_human_by_uid,
        "m_Players": EnforceArray(),
        "engine_calls": engine_calls,
        # Declared vector locals keep vector arithmetic (EnforceVector is a bare list).
        "_vector": LocalVector,
    }
    return namespace


def _compile(players: list[Thing], rows: list[SimpleNamespace] | None = None, rv_proxy=None) -> dict[str, object]:
    namespace = _namespace(players, rows, rv_proxy=rv_proxy)
    translate(SOURCE, SIG_SELF, namespace, class_types=CLASS_TYPES)
    translate(SOURCE, SIG_RESOLVE, namespace, class_types=CLASS_TYPES)
    # `from` is a Python keyword, which the translation refuses as an attribute: the
    # fake validation calls it `start`. Nothing else in the body changes.
    renamed = SOURCE.replace("validation.from", "validation.start")
    translate(renamed, SIG_FILL, namespace, class_types=CLASS_TYPES)
    translate(renamed, SIG_RV, namespace, class_types=CLASS_TYPES)
    return namespace


def _new_hit() -> SimpleNamespace:
    return SimpleNamespace(
        hit=None, method="", pos=[], normal=[], distance=0.0, object_type="", object_class="",
        parent_type="", component=0, hier_level=0, surface_name="", surface_type="", entry=0, exit=0,
        budget_exhausted=None, recasts=None, gap_unverified=None,
    )


def _compile_bullet(players: list[Thing], bullet) -> dict[str, object]:
    """PopulateRaycastBullet with bullet(origin, to, ignore) -> (ok, obj, pos) as the engine."""
    namespace = _namespace(players)
    calls: list[object] = []
    last: dict[str, object] = {"obj": None, "pos": V((0.0, 0.0, 0.0))}

    ignores: list[object] = []

    def bullet_cast(origin, to, ignore):
        calls.append(V(origin))
        ignores.append(ignore)
        ok, obj, pos = bullet(V(origin), V(to), ignore, len(calls))
        last["obj"] = obj
        last["pos"] = V(pos)
        return ok

    layers = SimpleNamespace(
        BUILDING=1, DOOR=2, VEHICLE=4, ROADWAY=8, TERRAIN=16, ITEM_SMALL=32, ITEM_LARGE=64, FENCE=128,
    )
    namespace.update(
        {
            "PhxInteractionLayers": layers,
            "BulletCast": bullet_cast,
            "BulletObject": lambda: last["obj"],
            "BulletPosition": lambda: last["pos"],
            "BulletNormal": lambda: V((0.0, 1.0, 0.0)),
            "bullet_calls": calls,
            "bullet_ignores": ignores,
        }
    )
    translate(SOURCE, SIG_SELF, namespace, class_types=CLASS_TYPES)
    body_source = (
        _fake_bullet_calls(SOURCE).replace("validation.from", "validation.start")
    )
    translate(body_source, SIG_BULLET, namespace, class_types=CLASS_TYPES)
    return namespace


def _forward_calls(namespace: dict[str, object]) -> list[object]:
    """Every rvproxy cast goes toward to (there is no reverse cast any more)."""
    return [p for p in namespace["engine_calls"] if list(p.args[1]) != [0.0, 0.0, 0.0]]


def _ray(frm: tuple[float, float, float], to: tuple[float, float, float]) -> SimpleNamespace:
    validation = SimpleNamespace(radius=0.05, intersect_type=0, ok=True)
    validation.start = V(frm)
    validation.to = V(to)
    return validation


def _args(ignore: str, uid: str = "") -> SimpleNamespace:
    return SimpleNamespace(ignore=EnforceString.of(ignore), uid=EnforceString.of(uid))


class SelfHitTest(unittest.TestCase):
    """IsRaycastSelfHit: the player and everything on it."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="aaaa")
        self.other = Thing("SurvivorF_Linda", uid="bbbb")
        self.namespace = _compile([self.player, self.other])
        self.is_self = self.namespace["IsRaycastSelfHit"]

    def test_the_player_itself_is_self(self) -> None:
        self.assertTrue(self.is_self(self.player, self.player))

    def test_what_the_player_wears_carries_or_holds_is_self(self) -> None:
        for name in ("M4A1", "PlateCarrierVest", "Jeans_Blue"):
            with self.subTest(item=name):
                self.assertTrue(self.is_self(Thing(name, root=self.player), self.player))

    def test_another_player_and_what_it_holds_are_not_self(self) -> None:
        self.assertFalse(self.is_self(self.other, self.player))
        self.assertFalse(self.is_self(Thing("M4A1", root=self.other), self.player))

    def test_a_loose_item_and_a_building_are_not_self(self) -> None:
        self.assertFalse(self.is_self(Thing("M4A1"), self.player))
        self.assertFalse(self.is_self(Thing("Land_Airfield_Small_Hangar", entity=False), self.player))

    def test_nothing_is_self_without_a_self(self) -> None:
        self.assertFalse(self.is_self(self.player, None))
        self.assertFalse(self.is_self(None, self.player))


class ResolveIgnoreTest(unittest.TestCase):
    """ResolveRaycastIgnore: identity, and only when asked. P1."""

    def setUp(self) -> None:
        self.a = Thing("SurvivorM_Hassan", uid="player-a")
        self.a.pos = V((4949.0, 9.5, 2450.0))
        self.b = Thing("SurvivorF_Linda", uid="player-b")
        self.b.pos = V((4950.0, 9.5, 2450.0))  # 1 m from A, nearer to a ray from 1 m toward A
        self.namespace = _compile([self.b, self.a])
        self.resolve = self.namespace["ResolveRaycastIgnore"]

    def _resolve(self, ignore: str, uid: str = "") -> object:
        self.namespace["m_Players"].clear()
        return self.resolve(_args(ignore, uid))

    def test_empty_ignore_is_the_opt_out_even_at_one_metre(self) -> None:
        # Sol 6.2: a ray from 1 m toward a Survivor must not skip them by default.
        self.assertIsNone(self._resolve(""))
        self.assertIsNone(self._resolve("", "player-a"))

    def test_ignore_player_names_only_the_requested_uid(self) -> None:
        self.assertIs(self._resolve("player", "player-a"), self.a)
        self.assertIs(self._resolve("player", "player-b"), self.b)

    def test_nearest_chest_is_not_used_when_another_uid_is_named(self) -> None:
        # B is listed first and is nearer to (4949, 11, 2450); A is the request.
        self.assertIs(self._resolve("player", "player-a"), self.a)

    def test_ignore_player_without_uid_excludes_no_one(self) -> None:
        # ValidateRaycastArgs refuses this with bad_args; the resolver stays empty.
        self.assertIsNone(self._resolve("player", ""))

    def test_unknown_uid_excludes_no_one(self) -> None:
        self.assertIsNone(self._resolve("player", "missing"))

    def test_no_player_no_ignore(self) -> None:
        namespace = _compile([])
        self.assertIsNone(namespace["ResolveRaycastIgnore"](_args("player", "player-a")))


class RVProxyFirstNonSelfHitTest(unittest.TestCase):
    """PopulateRaycastRVProxy: the first hit that is not the requested player."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.rifle = Thing("M4A1", root=self.player)
        self.vest = Thing("PlateCarrierVest", root=self.player)
        self.hangar = Thing("Land_Airfield_Small_Hangar", entity=False)
        self.crate = Thing("Land_Container_1Bo", entity=False)

    def _populate(
        self,
        rows: list[SimpleNamespace] | None,
        ignore: object,
        frm=(0.0, 0.0, 0.0),
        to=(0.0, 0.0, 10.0),
        rv_proxy=None,
    ) -> tuple[SimpleNamespace, dict[str, object]]:
        namespace = _compile([self.player], rows, rv_proxy=rv_proxy)
        hit = _new_hit()
        namespace["PopulateRaycastRVProxy"](_ray(frm, to), ignore, hit)
        return hit, namespace

    def test_the_players_body_at_0_004_m_is_skipped_for_the_first_hit_behind_it(self) -> None:
        rows = [
            _hit_row(self.player, (0.0, 0.0, 0.004)),
            _hit_row(self.hangar, (0.0, 0.0, 14.8)),
        ]
        hit, _ = self._populate(rows, self.player)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Airfield_Small_Hangar")
        self.assertAlmostEqual(hit.distance, 14.8)

    def test_what_the_player_holds_or_wears_is_skipped_whatever_the_hit_order(self) -> None:
        rows = [
            _hit_row(self.hangar, (0.0, 0.0, 14.8)),
            _hit_row(self.rifle, (0.0, 0.0, 0.3)),
            _hit_row(self.vest, (0.0, 0.0, 0.2)),
            _hit_row(self.player, (0.0, 0.0, 0.004)),
            _hit_row(self.crate, (0.0, 0.0, 6.0)),
        ]
        hit, _ = self._populate(rows, self.player)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertAlmostEqual(hit.distance, 6.0)

    def test_a_child_hit_through_its_player_parent_is_skipped(self) -> None:
        proxy = Thing("Magazine_Proxy", entity=False)
        rows = [_hit_row(proxy, (0.0, 0.0, 0.2), level=1, parent=self.player), _hit_row(self.crate, (0.0, 0.0, 2.5))]
        hit, _ = self._populate(rows, self.player)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")

    def test_only_self_hits_is_no_hit_and_not_a_clear_line(self) -> None:
        # An engine that answers the same self contacts from every origin never
        # says the line past them is clear: the ray ends budget_exhausted (P1).
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(self.rifle, (0.0, 0.0, 0.3))]
        hit, namespace = self._populate(rows, self.player)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        self.assertLessEqual(len(namespace["engine_calls"]), _constants()["RAYCAST_SELF_SKIP_MAX"] + 1)

    def test_without_a_self_every_hit_counts(self) -> None:
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(self.hangar, (0.0, 0.0, 14.8))]
        hit, _ = self._populate(rows, None)
        self.assertEqual(hit.object_type.text, "SurvivorM_Hassan")

    def test_another_player_in_the_way_is_still_a_hit(self) -> None:
        other = Thing("SurvivorF_Linda", uid="player-b")
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(other, (0.0, 0.0, 6.0))]
        hit, _ = self._populate(rows, self.player)
        self.assertEqual(hit.object_type.text, "SurvivorF_Linda")

    def test_a_nearby_player_is_a_hit_when_exclusion_is_not_asked(self) -> None:
        # P1: ignore="" leaves a Survivor at 1 m as the hit, not the wall behind.
        other = Thing("SurvivorF_Linda", uid="player-b")
        rows = [_hit_row(other, (0.0, 0.0, 1.0)), _hit_row(self.hangar, (0.0, 0.0, 8.0))]
        hit, _ = self._populate(rows, None)
        self.assertEqual(hit.object_type.text, "SurvivorF_Linda")
        self.assertAlmostEqual(hit.distance, 1.0)

    def test_a_self_contact_alone_then_the_crate_behind_the_excluded_object(self) -> None:
        # The engine returns only the rifle; the recast excludes it and sees the crate.
        def rv_proxy(params, results, engine_calls):
            if self.rifle in params.excluded:
                results.append(_hit_row(self.crate, (0.0, 0.0, 6.0)))
            else:
                results.append(_hit_row(self.rifle, (0.0, 0.0, 0.3)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertAlmostEqual(hit.distance, 6.0)
        # The recast past the rifle, then the radius-0 control before the crate
        # is accepted (Sol 6.2 06:10).
        self.assertEqual(hit.recasts, 2)
        self.assertEqual(namespace["engine_calls"][2].args[3], 0.0)
        self.assertEqual(namespace["engine_calls"][2].excluded, [self.rifle])
        # The recast is the same [from, to] with the rifle excluded.
        second = namespace["engine_calls"][1]
        self.assertEqual(list(second.args[0]), [0.0, 0.0, 0.0])
        self.assertEqual(list(second.args[1]), [0.0, 0.0, 10.0])
        self.assertEqual(second.excluded, [self.rifle])
        self.assertEqual(namespace["engine_calls"][0].excluded, [])

    def test_a_contact_known_only_by_its_player_parent_excludes_the_parent(self) -> None:
        def rv_proxy(params, results, engine_calls):
            if self.player in params.excluded:
                results.append(_hit_row(self.crate, (0.0, 0.0, 4.0)))
            else:
                results.append(_hit_row(None, (0.0, 0.0, 0.2), level=1, parent=self.player))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertEqual(namespace["engine_calls"][1].excluded, [self.player])

    def test_an_engine_that_ignores_the_excluded_list_is_unverified_not_clear(self) -> None:
        def rv_proxy(params, results, engine_calls):
            results.append(_hit_row(self.rifle, (0.0, 0.0, 0.3)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        self.assertIs(hit.gap_unverified, True)
        self.assertEqual(len(namespace["engine_calls"]), 2)
        self.assertEqual(hit.pos, [])

    def test_a_ray_that_uses_every_recast_is_budget_exhausted_not_clear(self) -> None:
        gear = [Thing("Item%d" % n, root=self.player) for n in range(64)]

        def rv_proxy(params, results, engine_calls):
            n = len(engine_calls)
            results.append(_hit_row(gear[n], (0.0, 0.0, 0.1 * n)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        self.assertEqual(len(namespace["engine_calls"]), _constants()["RAYCAST_SELF_SKIP_MAX"] + 1)

    def test_every_cast_is_the_whole_ray_and_excludes_every_self_contact_so_far(self) -> None:
        bag = Thing("AliceBag_Green", root=self.player)

        def rv_proxy(params, results, engine_calls):
            n = len(engine_calls)
            if n == 1:
                results.extend([_hit_row(self.rifle, (0.0, 0.0, 0.5)), _hit_row(self.vest, (0.0, 0.0, 0.2))])
            elif n == 2:
                results.append(_hit_row(bag, (0.0, 0.0, 0.1)))
            else:
                return False
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        calls = namespace["engine_calls"]
        # Three sweeps, then the radius-0 control of the axis with the same exclusions.
        self.assertEqual([list(p.args[0]) for p in calls], [[0.0, 0.0, 0.0]] * 4)
        self.assertEqual([p.args[3] for p in calls], [0.05, 0.05, 0.05, 0.0])
        self.assertEqual(calls[1].excluded, [self.rifle, self.vest])
        self.assertEqual(calls[2].excluded, [self.rifle, self.vest, bag])
        self.assertEqual(calls[3].excluded, [self.rifle, self.vest, bag])
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, False)


def _f32(value: float) -> float:
    return struct.unpack("f", struct.pack("f", value))[0]


ENGINES = ("crawl1", "crawl4", "exit", "origin", "invisible")


class SweepWorld:
    """A geometric engine for the round 7 invariant (Sol 6.2 03:51).

    The ray runs on +z from (M, 1.6, M) for M in {0, 100, 7500}. Slabs [s, e]
    are infinite across the axis; points stand `lateral` metres off it. A sweep
    of radius r whose centre moves from o to L touches a slab when the centre
    reaches s - r (contact point on the axis at s) and a point at A - sqrt(r^2 -
    lateral^2) (contact point the point itself). Something the sphere already
    overlaps at the cast's start is, for a foreign object, never reported (the
    harshest reading, which hides a foreign face that starts exactly at a recast
    origin: P1-2); for the player's own, per engine: "crawl1"/"crawl4" a contact
    1/4 mm ahead, "exit" the exit face, "origin" a contact at the origin,
    "invisible" nothing. Ties go to the player's own object first. nearest-only
    answers one contact; all-contacts every one, nearest first. The engine
    honours `ignore`, and the excluded list only when `honours_excluded`. With
    `f32`, every coordinate the engine reads or writes is float32.
    """

    def __init__(self, objects, engine="exit", all_contacts=False, honours_excluded=True, magnitude=0.0, f32=False):
        self.objects = list(objects)  # (thing, is_self, kind, a, b) kind slab:(s,e) point:(A,lateral)
        self.engine, self.all_contacts, self.honours_excluded = engine, all_contacts, honours_excluded
        self.magnitude, self.f32 = magnitude, f32
        self.casts = 0

    def q(self, value: float) -> float:
        return _f32(value) if self.f32 else value

    def along(self, z: float) -> float:
        return self.q(self.magnitude + z) - self.magnitude if self.f32 else z

    def pos(self, lateral: float, along: float):
        return (self.q(self.magnitude + lateral), self.q(1.6), self.q(self.magnitude + along))

    def contacts(self, o: float, length: float, radius: float, skip):
        self.casts += 1
        o = self.along(o)
        found = []
        for thing, is_self, kind, a, b in self.objects:
            if thing in skip:
                continue
            if kind == "slab":
                s, e = self.along(a), self.along(b)
                key, lo, hi, hit_along, lateral = s - radius, s - radius, e + radius, s, 0.0
            else:
                lateral = b
                if lateral > radius or (radius == 0.0 and lateral > 0.0):
                    continue
                A = self.along(a)
                reach = (radius * radius - lateral * lateral) ** 0.5
                key, lo, hi, hit_along = A - reach, A - reach, A + reach, A
                e = A
            if key > length:
                continue
            if o < key:
                found.append((key, 0 if is_self else 1, thing, self.pos(lateral, hit_along)))
            elif o <= hi:
                if not is_self or self.engine == "invisible":
                    continue
                if self.engine == "origin":
                    z = o
                elif self.engine == "exit":
                    z = max(e, o)
                else:
                    z = min(o + (0.001 if self.engine == "crawl1" else 0.004), max(e, o))
                if z <= length + radius:
                    found.append((o, 0, thing, self.pos(lateral if kind == "point" else 0.0, z)))
        found.sort(key=lambda c: (c[0], c[1]))
        rows = found if self.all_contacts else found[:1]
        return [(thing, pos) for _, _, thing, pos in rows]


class SweepHarness:
    def __init__(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.gear = [Thing(t, root=self.player) for t in (
            "PlateCarrierVest", "AliceBag_Green", "M4A1", "Mag_STANAG_30Rnd", "BallisticHelmet_Green")]
        self.foreign = [Thing(t, entity=False) for t in ("Land_Plate", "Land_Pole", "Land_Wall", "Land_Post")]
        self.world: SweepWorld | None = None
        self.rv = _compile([self.player], rv_proxy=self._rv_engine)
        self.bullet = _compile_bullet([self.player], self._bullet_engine)

    def _rv_engine(self, params, results, engine_calls):
        world = self.world
        skip = {params.args[2]}
        if getattr(world, "pick_then_filter", False):
            # Sol 6.2 05:01 P1-2: the engine picks its contacts first, then drops
            # the excluded ones (an excluded own object can hide what is behind).
            found = world.contacts(params.args[0][2] - world.magnitude, world.length, params.args[3], skip)
            found = [c for c in found if c[0] not in params.excluded]
            results.extend(_hit_row(thing, pos) for thing, pos in found)
            return bool(found)
        if world.honours_excluded:
            skip.update(params.excluded)
        found = world.contacts(params.args[0][2] - world.magnitude, world.length, params.args[3], skip)
        results.extend(_hit_row(thing, pos) for thing, pos in found)
        return bool(found)

    def _bullet_engine(self, origin, to, ignore, n):
        world = self.world
        found = world.contacts(origin[2] - world.magnitude, world.length, 0.0, {ignore})
        if not found:
            return False, None, (0.0, 0.0, 0.0)
        return True, found[0][0], found[0][1]

    def run(self, world: SweepWorld, length: float, method: str, radius: float = 0.05):
        self.world = world
        world.casts = 0
        m = world.magnitude
        world.length = world.along(length)
        hit = _new_hit()
        ray = _ray(world.pos(0.0, 0.0), world.pos(0.0, length))
        ray.radius = radius if method == "rvproxy" else 0.0
        if method == "bullet":
            self.bullet["PopulateRaycastBullet"](ray, self.player, hit)
        else:
            self.rv["PopulateRaycastRVProxy"](ray, self.player, hit)
        return hit, world.casts

    @staticmethod
    def nearest_guaranteed_foreign(world: SweepWorld, length: float, radius: float, own_met: bool) -> float:
        """Sol 6.2 06:10: the distance from from of the nearest foreign contact the
        answer must not pass. Everything the sweep can report (0 < key <= length),
        and, once the ray met the player's objects (where main stopped on them), a
        foreign face on the axis inside the starting sphere (0 < s <= radius).
        Off the axis inside the starting sphere, and what contains from, are not
        guaranteed (documented). inf when there is none."""
        best = float("inf")
        for thing, is_self, kind, a, b in world.objects:
            if is_self:
                continue
            if kind == "slab":
                s_ = world.along(a)
                if 0.0 < s_ - radius <= world.along(length) or (own_met and radius > 0.0 and 0.0 < s_ <= radius):
                    best = min(best, s_)
            else:
                if b > radius or (radius == 0.0 and b > 0.0):
                    continue
                A = world.along(a)
                key = A - (radius * radius - b * b) ** 0.5
                if 0.0 < key <= world.along(length):
                    best = min(best, (A * A + b * b) ** 0.5)
        return best

    def wrong_hit(self, world: SweepWorld, length: float, radius: float, hit) -> bool:
        """A hit farther than the nearest guaranteed foreign contact, or farther
        than main's foreign first contact. Slack: the radius (a sweep answers what
        it touches first, and a point off the axis touched later can be up to r
        nearer to from) plus 2 mm for float32 at 7500 m. Sol's case is 9.96 m."""
        if not hit.hit:
            return False
        own_met = hit.recasts > 0
        limit = self.nearest_guaranteed_foreign(world, length, radius, own_met)
        main = world.contacts(0.0, world.length, radius, {self.player})
        world.casts -= 1
        if main and main[0][0] not in self.gear:
            p_ = main[0][1]
            o_ = world.pos(0.0, 0.0)
            limit = min(limit, sum((p_[i] - o_[i]) ** 2 for i in range(3)) ** 0.5)
        return hit.distance > limit + radius + 0.002

    @staticmethod
    def foreign_on_ray(world: SweepWorld, length: float, radius: float) -> bool:
        for thing, is_self, kind, a, b in world.objects:
            if is_self:
                continue
            if kind == "slab":
                key = world.along(a) - radius
            else:
                if b > radius or (radius == 0.0 and b > 0.0):
                    continue
                key = world.along(a) - (radius * radius - b * b) ** 0.5
            if 0.0 < key <= world.along(length):
                return True
        return False

    @staticmethod
    def foreign_in_start_sphere(world: SweepWorld, radius: float) -> str:
        """Sol 6.2 05:01 P1-1: what foreign_on_ray (0 < key) does not see.

        "axis": a foreign slab whose face lies inside the starting sphere ahead of
        from (0 < s <= radius); the radius-0 control must find it. "off_axis": a
        foreign point inside the starting sphere off the axis; blind, as on main
        (only counted). "" otherwise. Something containing from is neither.
        """
        if radius <= 0.0:
            return ""
        kind_found = ""
        for thing, is_self, kind, a, b in world.objects:
            if is_self:
                continue
            if kind == "slab":
                s = world.along(a)
                if 0.0 < s and s - radius <= 0.0:
                    return "axis"
            elif b <= radius:
                A = world.along(a)
                key = A - (radius * radius - b * b) ** 0.5
                if key <= 0.0 and (A > 0.0 or b > 0.0) and A * A + b * b > 0.0:
                    if b == 0.0 and A > 0.0:
                        return "axis"
                    kind_found = "off_axis"
        return kind_found

    def random_world(self, rng, engine, all_contacts, honours, magnitude, tie_rate=0.4, f32=None, start_rate=0.0):
        objects, z = [], rng.choice((0.0, rng.uniform(-0.05, 0.0), rng.uniform(0.0, 0.05)))
        selfs = []
        for thing in rng.sample(self.gear, rng.randint(1, 4)):
            length = rng.uniform(0.002, 1.2)
            objects.append((thing, True, "slab", z, z + length))
            selfs.append(z)
            z = z + length + rng.choice((0.0, 0.0, rng.uniform(0.0, 0.3)))
        span = z + 1.0
        for thing in rng.sample(self.foreign, rng.randint(0, 3)):
            if start_rate and rng.random() < start_rate:
                # Inside the starting sphere (r up to 0.2): on the axis or off it.
                if rng.random() < 0.5:
                    at = rng.uniform(0.0005, 0.2)
                    objects.append((thing, False, "slab", at, at + rng.uniform(0.0005, 0.010)))
                else:
                    objects.append((thing, False, "point", rng.uniform(-0.1, 0.2), rng.uniform(0.0, 0.2)))
            elif rng.random() < 0.6:
                if rng.random() < tie_rate and selfs:
                    at = rng.choice(selfs)  # exactly at a self entry face: a tie
                    if at <= 0.0:
                        at = rng.uniform(0.001, span)
                else:
                    at = rng.uniform(0.001, span)
                objects.append((thing, False, "slab", at, at + rng.uniform(0.0005, 0.010)))
            else:
                objects.append((thing, False, "point", rng.uniform(0.001, span), rng.uniform(0.0, 0.2)))
        if f32 is None:
            f32 = magnitude > 0.0
        world = SweepWorld(objects, engine=engine, all_contacts=all_contacts, honours_excluded=honours,
                           magnitude=magnitude, f32=f32)
        return world, span + rng.choice((0.0, 0.5, 5.0))


WORLDS = int(os.environ.get("RAYCAST_R7_WORLDS", "400"))


class NoGapPropertyTest(unittest.TestCase):
    """Never ok=true with hit=false when a foreign obstacle is on the ray (Sol 6.2 03:51).

    Random gear (1-4 objects, 2 mm-1.2 m, starting before, at or after from),
    foreign plates 0.5-10 mm (40 % exactly at a self entry face: ties) and
    points off the axis, five engines, nearest-only and all-contacts, an engine
    that ignores the excluded list, radius 0 / 0.05 / 0.2, float32 at 0, 100 and
    7500 m. RAYCAST_R7_WORLDS sets the worlds per engine (12000 for the report).
    """

    def setUp(self) -> None:
        self.h = SweepHarness()

    def _sweep(self, method, radius, seed):
        failures = []
        for engine in ENGINES:
            rng = random.Random(seed + ENGINES.index(engine))
            for n in range(WORLDS):
                magnitude = (0.0, 100.0, 7500.0)[n % 3]
                world, length = self.h.random_world(rng, engine, rng.random() < 0.5, rng.random() < 0.8, magnitude)
                hit, casts = self.h.run(world, length, method, radius)
                r_ = radius if method == "rvproxy" else 0.0
                if hit.hit:
                    self.assertFalse(hit.object_type.text in {g.type_name for g in self.h.gear}, (engine, n))
                    if self.h.wrong_hit(world, length, r_, hit):
                        failures.append(("wrong_hit", engine, n, magnitude))
                elif not hit.budget_exhausted and self.h.foreign_on_ray(world, length, r_):
                    failures.append((engine, n, magnitude))
                self.assertLessEqual(casts, _constants()["RAYCAST_SELF_SKIP_MAX"] + 1)
        return failures

    @slow_test
    def test_rvproxy_radius_0_05_never_a_false_clear(self) -> None:
        self.assertEqual(self._sweep("rvproxy", 0.05, 1000), [])

    @slow_test
    def test_rvproxy_radius_0_2_never_a_false_clear(self) -> None:
        self.assertEqual(self._sweep("rvproxy", 0.2, 2000), [])

    @slow_test
    def test_rvproxy_radius_0_never_a_false_clear(self) -> None:
        self.assertEqual(self._sweep("rvproxy", 0.0, 3000), [])

    @slow_test
    def test_bullet_never_a_false_clear(self) -> None:
        self.assertEqual(self._sweep("bullet", 0.0, 4000), [])


class StartSphereTest(unittest.TestCase):
    """Sol 6.2 05:01 P1-1: a foreign object already inside the starting sphere.

    A sweep never reports what overlaps its starting sphere, and the oracle above
    (0 < key) is blind there too. Here: on the axis, the radius-0 control cast
    finds it; off the axis it stays unseen, as on main for an unarmed observer
    (and for an armed one the PR then clears where main stopped on the gear).
    """

    def setUp(self) -> None:
        self.h = SweepHarness()
        self.vest, self.plate, self.post = self.h.gear[0], self.h.foreign[0], self.h.foreign[1]

    def test_an_on_axis_plate_inside_the_start_sphere_is_the_hit(self) -> None:
        # Plate face 0.02 m ahead of from, r=0.05, the vest at 0.3: the radius
        # sweep starts already overlapping the plate, meets the vest, excludes it
        # and comes out clear; the axis control meets the plate.
        for engine in ENGINES:
            for all_contacts in (False, True):
                for radius, at in ((0.05, 0.005), (0.05, 0.02), (0.05, 0.049), (0.2, 0.1), (0.2, 0.19)):
                    world = SweepWorld([(self.plate, False, "slab", at, at + 0.002),
                                        (self.vest, True, "slab", 0.3, 0.35)],
                                       engine=engine, all_contacts=all_contacts)
                    hit, casts = self.h.run(world, 10.0, "rvproxy", radius)
                    with self.subTest(engine=engine, all_contacts=all_contacts, radius=radius, at=at):
                        self.assertTrue(hit.hit)
                        self.assertEqual(hit.object_type.text, "Land_Plate")
                        self.assertAlmostEqual(hit.distance, at, places=6)
                        self.assertEqual(casts, 3)

    def test_an_unarmed_observer_keeps_mains_blind_zone_and_no_extra_cast(self) -> None:
        # Nothing of the player's met: one cast, exactly main's answer.
        for radius, at in ((0.05, 0.02), (0.2, 0.1)):
            world = SweepWorld([(self.plate, False, "slab", at, at + 0.002)])
            hit, casts = self.h.run(world, 10.0, "rvproxy", radius)
            main = SweepWorld([(self.plate, False, "slab", at, at + 0.002)]).contacts(0.0, 10.0, radius, set())
            with self.subTest(radius=radius, at=at):
                self.assertEqual(casts, 1)
                self.assertEqual(main, [])
                self.assertFalse(hit.hit)

    def test_off_the_axis_inside_the_start_sphere_is_documented_blind(self) -> None:
        # A point 0.01 m ahead and 0.03 m off the axis, r=0.05: neither the
        # sweep nor the axis control sees it. Stated limit, not a guarantee.
        world = SweepWorld([(self.post, False, "point", 0.01, 0.03), (self.vest, True, "slab", 0.3, 0.35)])
        hit, casts = self.h.run(world, 10.0, "rvproxy", 0.05)
        self.assertFalse(hit.hit)
        self.assertEqual(casts, 3)
        self.assertEqual(self.h.foreign_in_start_sphere(world, 0.05), "off_axis")

    def test_the_header_and_changelog_state_the_start_sphere_limit(self) -> None:
        header = " ".join(SOURCE[: SOURCE.index("RAYCAST_SELF_SKIP_MAX = 32")].replace("//", " ").split())
        self.assertIn("Off the axis inside the starting sphere stays unseen: the guarantee excludes it", header)
        changelog = (addon_root().parents[0] / "CHANGELOG.md")
        if not changelog.exists():
            changelog = addon_root().parents[1] / "CHANGELOG.md"
        text = changelog.read_text(encoding="utf-8")
        self.assertIn("the guarantee excludes it", text)
        self.assertIn("one excluded object is not enough for a bullet clear past two", text)
        self.assertIn("a contact past those objects is answered only after that control too", text)
        self.assertIn("An object that contains `from` is not reported by any cast either", text)
        self.assertIn("Nor is an object that contains from reported", header.replace("  ", " "))


class PickThenFilterHazardTest(unittest.TestCase):
    """Sol 6.2 05:01 P1-2, conditional on RAW: what the code cannot defend.

    An engine that picks the nearest contact and only then drops the excluded
    one answers an empty cast past the vest, which is exactly what an honoured
    exclusion answers. The code cannot tell them apart, so this model clears a
    ray with a wall behind the vest: a false clear. The RAW runner's
    FAIL_FALSE_CLEAR_AFTER_FILTER class is the check; this test pins the hazard.
    """

    def test_a_nearest_only_pick_then_filter_engine_would_clear_through_a_wall(self) -> None:
        h = SweepHarness()
        vest, wall = h.gear[0], h.foreign[2]
        world = SweepWorld([(vest, True, "slab", 0.3, 0.35), (wall, False, "slab", 3.0, 3.2)])
        world.pick_then_filter = True
        hit, casts = h.run(world, 10.0, "rvproxy", 0.05)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, False)
        self.assertEqual(casts, 3)  # the vest, the empty cast, the radius-0 control
        honoured = SweepWorld([(vest, True, "slab", 0.3, 0.35), (wall, False, "slab", 3.0, 3.2)])
        hit, _ = h.run(honoured, 10.0, "rvproxy", 0.05)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Wall")


START_WORLDS = int(os.environ.get("RAYCAST_R8_START_WORLDS", "400"))


class StartSpherePropertyTest(unittest.TestCase):
    """The oracle's starting-sphere zone (Sol 6.2 05:01): half the foreign objects
    inside the starting sphere, on or off the axis, five engines.

    On the axis: a clear answer only where main is clear too (nothing of the
    player's met, main's blind zone). Off the axis: counted, not asserted (blind
    on main as well); STATS holds the counts for the report.
    """

    STATS: dict[str, int] = {}

    def setUp(self) -> None:
        self.h = SweepHarness()

    def _run(self, radius: float, seed: int) -> dict[str, int]:
        stats = {"worlds": 0, "axis": 0, "axis_clear": 0, "axis_clear_main_blocked": 0,
                 "off_axis": 0, "off_axis_clear": 0, "off_axis_clear_main_blocked": 0, "wrong_hit": 0}
        for engine in ENGINES:
            rng = random.Random(seed + ENGINES.index(engine))
            for n in range(START_WORLDS):
                magnitude = (0.0, 100.0, 7500.0)[n % 3]
                world, length = self.h.random_world(rng, engine, rng.random() < 0.5, True, magnitude, start_rate=0.5)
                category = self.h.foreign_in_start_sphere(world, radius)
                hit, _ = self.h.run(world, length, "rvproxy", radius)
                stats["worlds"] += 1
                if self.h.wrong_hit(world, length, radius, hit):
                    stats["wrong_hit"] += 1
                if not category:
                    continue
                stats[category] += 1
                if hit.hit or hit.budget_exhausted:
                    continue
                stats[category + "_clear"] += 1
                main = world.contacts(0.0, world.length, radius, {self.h.player})
                if main:
                    stats[category + "_clear_main_blocked"] += 1
        return stats

    def test_radius_0_05_on_the_axis_never_clears_where_main_blocks(self) -> None:
        stats = self._run(0.05, 5000)
        StartSpherePropertyTest.STATS["r0.05"] = stats
        self.assertGreater(stats["axis"], 0)
        self.assertEqual(stats["axis_clear_main_blocked"], 0, stats)
        self.assertEqual(stats["wrong_hit"], 0, stats)

    def test_radius_0_2_on_the_axis_never_clears_where_main_blocks(self) -> None:
        stats = self._run(0.2, 6000)
        StartSpherePropertyTest.STATS["r0.2"] = stats
        self.assertGreater(stats["axis"], 0)
        self.assertEqual(stats["axis_clear_main_blocked"], 0, stats)
        self.assertEqual(stats["wrong_hit"], 0, stats)


SOL_WORLDS = int(os.environ.get("RAYCAST_R9_SOL_WORLDS", "300"))


class SolWrongHitTest(unittest.TestCase):
    """Sol 6.2 06:10: a foreign plate on the axis inside the starting sphere, the
    vest at 0.30 m, the target's surface at 9.98 m on a 10 m ray. Before r9 the
    sweep past the vest met the target and answered it, with no control: a hit
    9.96 m too far (HasLineOfSight true, the cones a hit on the target), where
    main stopped on the vest. The answer must be the plate."""

    STATS: dict[str, dict[str, int]] = {}

    def setUp(self) -> None:
        self.h = SweepHarness()
        self.vest, self.plate, self.wall = self.h.gear[0], self.h.foreign[0], self.h.foreign[2]

    def _world(self, at, engine, all_contacts=False, magnitude=0.0):
        return SweepWorld([(self.plate, False, "slab", at, at + 0.002),
                           (self.vest, True, "slab", 0.30, 0.35),
                           (self.wall, False, "slab", 9.98, 10.3)],
                          engine=engine, all_contacts=all_contacts, magnitude=magnitude, f32=magnitude > 0.0)

    def test_sols_case_answers_the_plate_not_the_target(self) -> None:
        for engine in ENGINES:
            for all_contacts in (False, True):
                for radius in (0.05, 0.2):
                    for at in (0.005, 0.02, 0.049, 0.1, 0.19):
                        if at > radius:
                            continue
                        hit, casts = self.h.run(self._world(at, engine, all_contacts), 10.0, "rvproxy", radius)
                        with self.subTest(engine=engine, all_contacts=all_contacts, radius=radius, at=at):
                            self.assertTrue(hit.hit)
                            self.assertEqual(hit.object_type.text, "Land_Plate")
                            self.assertAlmostEqual(hit.distance, at, places=5)
                            self.assertLessEqual(casts, _constants()["RAYCAST_SELF_SKIP_MAX"] + 1)

    def test_without_the_plate_the_target_is_the_answer_after_the_control(self) -> None:
        for engine in ENGINES:
            world = SweepWorld([(self.vest, True, "slab", 0.30, 0.35), (self.wall, False, "slab", 9.98, 10.3)], engine=engine)
            hit, casts = self.h.run(world, 10.0, "rvproxy", 0.05)
            with self.subTest(engine=engine):
                self.assertTrue(hit.hit)
                self.assertEqual(hit.object_type.text, "Land_Wall")
                self.assertAlmostEqual(hit.distance, 9.98, places=5)
                # The vest, the sweep past it to the wall, the radius-0 control.
                self.assertEqual(casts, 3)

    def test_an_unarmed_ray_to_a_wall_is_one_cast_as_on_main(self) -> None:
        for engine in ENGINES:
            for radius in (0.05, 0.2):
                world = SweepWorld([(self.wall, False, "slab", 9.98, 10.3)], engine=engine)
                hit, casts = self.h.run(world, 10.0, "rvproxy", radius)
                with self.subTest(engine=engine, radius=radius):
                    self.assertTrue(hit.hit)
                    self.assertEqual(hit.object_type.text, "Land_Wall")
                    self.assertEqual(casts, 1)

    def test_a_kept_contact_never_outlives_an_exhausted_or_unverified_ray(self) -> None:
        # The control returns only the vest again (an engine that drops the
        # excluded list on the radius-0 cast): gap_unverified, no hit fields.
        h = self.h
        world = SweepWorld([(self.vest, True, "slab", 0.30, 0.35), (self.wall, False, "slab", 9.98, 10.3)])
        original = h._rv_engine

        def engine(params, results, engine_calls):
            if params.args[3] == 0.0:
                results.append(_hit_row(self.vest, (0.0, 0.0, 0.3)))
                return True
            return original(params, results, engine_calls)

        h.rv = _compile([h.player], rv_proxy=engine)
        hit, _ = h.run(world, 10.0, "rvproxy", 0.05)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        self.assertIs(hit.gap_unverified, True)
        self.assertEqual(list(hit.pos), [])

    @slow_test
    def test_sols_distribution_0_5_to_19_cm(self) -> None:
        # Random plate 0.5-19 cm on the axis, 1-3 own objects after it, the target
        # face 2-10 m, five engines, nearest-only and all-contacts, 0/100/7500 m.
        for radius, seed in ((0.05, 9050), (0.2, 9200)):
            stats = {"worlds": 0, "in_sphere": 0, "wrong_hit": 0, "clear": 0}
            for engine in ENGINES:
                rng = random.Random(seed + ENGINES.index(engine))
                for n in range(SOL_WORLDS):
                    magnitude = (0.0, 100.0, 7500.0)[n % 3]
                    at = rng.uniform(0.005, 0.19)
                    objects = [(self.plate, False, "slab", at, at + rng.uniform(0.0005, 0.01))]
                    z = rng.uniform(at + 0.012, 0.4)
                    for thing in rng.sample(self.h.gear, rng.randint(1, 3)):
                        ln = rng.uniform(0.01, 0.8)
                        objects.append((thing, True, "slab", z, z + ln))
                        z += ln + rng.uniform(0.0, 0.2)
                    far = rng.uniform(max(z + 0.5, 2.0), 10.0)
                    objects.append((self.wall, False, "slab", far, far + 0.3))
                    world = SweepWorld(objects, engine=engine, all_contacts=rng.random() < 0.5,
                                       magnitude=magnitude, f32=magnitude > 0.0)
                    hit, _ = self.h.run(world, far + 0.02, "rvproxy", radius)
                    stats["worlds"] += 1
                    stats["in_sphere"] += at <= radius
                    if not hit.hit and not hit.budget_exhausted:
                        stats["clear"] += 1
                    if self.h.wrong_hit(world, far + 0.02, radius, hit):
                        stats["wrong_hit"] += 1
            SolWrongHitTest.STATS["r%s" % radius] = stats
        for key, stats in SolWrongHitTest.STATS.items():
            self.assertEqual(stats["wrong_hit"], 0, (key, stats))
            self.assertEqual(stats["clear"], 0, (key, stats))


class AuditorReprosR7Test(unittest.TestCase):
    """The 03:51 repros, each on the geometric engine."""

    def setUp(self) -> None:
        self.h = SweepHarness()
        self.vest, self.post, self.plate = self.h.gear[0], self.h.foreign[1], self.h.foreign[0]

    def test_p1_1_a_point_beside_the_axis_before_a_frontal_own_face_is_the_hit(self) -> None:
        # r=0.05, own face at 0.100, a foreign point at 0.080 along, 0.048 off.
        for engine in ENGINES:
            for all_contacts in (False, True):
                for length in (0.095, 10.0):
                    world = SweepWorld([(self.vest, True, "slab", 0.100, 0.5),
                                        (self.post, False, "point", 0.080, 0.048)],
                                       engine=engine, all_contacts=all_contacts)
                    hit, _ = self.h.run(world, length, "rvproxy", 0.05)
                    with self.subTest(engine=engine, all_contacts=all_contacts, to=length):
                        self.assertTrue(hit.hit or hit.budget_exhausted)
                        if hit.hit:
                            self.assertEqual(hit.object_type.text, "Land_Pole")

    def test_p1_1_with_radius_0_2_too(self) -> None:
        for lateral in (0.05, 0.1, 0.19):
            world = SweepWorld([(self.vest, True, "slab", 0.300, 0.5),
                                (self.post, False, "point", 0.25, lateral)])
            hit, _ = self.h.run(world, 10.0, "rvproxy", 0.2)
            with self.subTest(lateral=lateral):
                self.assertTrue(hit.hit)
                self.assertEqual(hit.object_type.text, "Land_Pole")

    def test_p1_2_a_foreign_plate_exactly_at_the_own_contact_is_the_hit(self) -> None:
        for method, radius in (("rvproxy", 0.0), ("rvproxy", 0.05), ("bullet", 0.0)):
            for engine in ENGINES:
                for magnitude in (0.0, 100.0, 7500.0):
                    world = SweepWorld([(self.vest, True, "slab", 0.3, 0.35),
                                        (self.plate, False, "slab", 0.3, 0.3005)],
                                       engine=engine, magnitude=magnitude, f32=magnitude > 0.0)
                    hit, _ = self.h.run(world, 10.0, method, radius)
                    with self.subTest(method=method, radius=radius, engine=engine, magnitude=magnitude):
                        self.assertTrue(hit.hit)
                        self.assertEqual(hit.object_type.text, "Land_Plate")

    def test_p2_1_no_coordinate_arithmetic_is_left_to_round(self) -> None:
        # No origin moves and nothing is projected on the axis, so float32 has
        # nothing to round: every cast gets the caller's from and to unchanged.
        for sig in (SIG_RV, SIG_BULLET):
            body = method_body(SOURCE, sig)
            for gone in ("RaycastAlong", "originAlong", "axisDir", "ADVANCE_M", "backoff"):
                self.assertNotIn(gone, body)

    @slow_test
    def test_p2_1_quantized_geometry_at_7500_m_has_no_false_clear(self) -> None:
        failures = 0
        rng = random.Random(7500)
        for n in range(300):
            for engine in ENGINES:
                world, length = self.h.random_world(rng, engine, False, True, 7500.0, tie_rate=0.0, f32=True)
                for method, radius in (("rvproxy", 0.05), ("bullet", 0.0)):
                    hit, _ = self.h.run(world, length, method, radius)
                    if not hit.hit and not hit.budget_exhausted and self.h.foreign_on_ray(world, length, radius):
                        failures += 1
        self.assertEqual(failures, 0)

    def test_a_self_contact_right_at_the_origin_is_excluded_and_the_wall_found(self) -> None:
        wall = self.h.foreign[2]
        for engine in ENGINES:
            for method in ("rvproxy", "bullet"):
                world = SweepWorld([(self.vest, True, "slab", -0.02, 0.05),
                                    (wall, False, "slab", 3.0, 3.2)], engine=engine)
                hit, _ = self.h.run(world, 10.0, method, 0.05)
                with self.subTest(engine=engine, method=method):
                    self.assertTrue(hit.hit or hit.budget_exhausted)
                    if hit.hit:
                        self.assertEqual(hit.object_type.text, "Land_Wall")

    def test_lateral_r_0_05_beside_a_wall_is_never_clear(self) -> None:
        # A wall face 0.04 m off the axis, ray parallel to it, own gear on the axis.
        for engine in ENGINES:
            world = SweepWorld([(self.vest, True, "slab", 0.0, 0.3),
                                (self.post, False, "point", 0.2, 0.04),
                                (self.post, False, "point", 1.0, 0.04)], engine=engine, all_contacts=True)
            hit, _ = self.h.run(world, 3.0, "rvproxy", 0.05)
            with self.subTest(engine=engine):
                self.assertTrue(hit.hit or hit.budget_exhausted)


# Exact engine casts for the armed observer below (helmet around from, vest,
# 1 m rifle, magazine): own objects met + clear sweep + radius-0 control.
COST_CASTS = {(e, False): 6 for e in ENGINES}
COST_CASTS.update({(e, True): 3 for e in ENGINES})
COST_CASTS[("invisible", False)] = 5


class CostTest(unittest.TestCase):
    """False blocks: an armed observer (vest, backpack, 1 m rifle) on a clean line."""

    def setUp(self) -> None:
        self.h = SweepHarness()
        g = self.h.gear
        # Helmet around from, vest 0.3-0.35, rifle 0.4-1.4 (a 1 m weapon), magazine in it.
        self.objects = [(g[4], True, "slab", -0.1, 0.05), (g[0], True, "slab", 0.3, 0.35),
                        (g[2], True, "slab", 0.4, 1.4), (g[3], True, "slab", 0.6, 0.7)]

    def test_rvproxy_a_clean_line_past_a_1_m_weapon_is_clear_in_a_few_casts(self) -> None:
        for engine in ENGINES:
            for all_contacts in (False, True):
                world = SweepWorld(self.objects, engine=engine, all_contacts=all_contacts)
                hit, casts = self.h.run(world, 20.0, "rvproxy", 0.05)
                with self.subTest(engine=engine, all_contacts=all_contacts):
                    self.assertFalse(hit.hit)
                    self.assertIs(hit.budget_exhausted, False)
                    # One sweep per object of the player's met (nearest-only), or one
                    # for all of them, then the clear sweep and the radius-0 control.
                    self.assertEqual(casts, COST_CASTS[(engine, all_contacts)])

    def test_bullet_passes_one_object_of_the_player_and_blocks_on_two(self) -> None:
        # Stated trade-off: one ignore slot. A second object of the player's on
        # the ray is gap_unverified, a block and never a clear line.
        rifle = [o for o in self.objects if o[0].type_name == "M4A1"]
        for engine in ENGINES:
            one, casts = self.h.run(SweepWorld(rifle, engine=engine), 20.0, "bullet")
            two, _ = self.h.run(SweepWorld(self.objects, engine=engine), 20.0, "bullet")
            with self.subTest(engine=engine):
                self.assertFalse(one.hit)
                self.assertIs(one.budget_exhausted, False)
                self.assertEqual(casts, 2)
                self.assertFalse(two.hit)
                self.assertIs(two.budget_exhausted, True)
                self.assertIs(two.gap_unverified, True)

    def test_an_engine_that_ignores_the_excluded_list_blocks_not_clears(self) -> None:
        for engine in ENGINES:
            world = SweepWorld(self.objects, engine=engine, honours_excluded=False)
            hit, casts = self.h.run(world, 20.0, "rvproxy", 0.05)
            with self.subTest(engine=engine):
                self.assertFalse(hit.hit)
                if engine != "invisible":
                    self.assertIs(hit.budget_exhausted, True)


class LineOfSightFailClosedTest(unittest.TestCase):
    """HasLineOfSight: a ray out of recasts is not a clear line (P2-1)."""

    def _los(self, outcome: dict) -> bool:
        namespace = _namespace([])

        def populate(ray, player, hit):
            for key, value in outcome.items():
                setattr(hit, key, value)

        namespace.update(
            {
                "MCPRaycastValidation": lambda: SimpleNamespace(),
                "MCPRaycastHit": lambda: SimpleNamespace(
                    hit=False, pos=EnforceArray(), budget_exhausted=False,
                ),
                "PopulateRaycastRVProxy": populate,
                "VISIBILITY_RAY_RADIUS": 0.05,
                "ObjIntersectView": 0,
            }
        )
        # `from` is a Python keyword: the fake validation calls it `start`.
        translate(SOURCE.replace("ray.from = head;", "ray.start = head;"), SIG_LOS, namespace,
                  class_types=CLASS_TYPES + ("PlayerBase",))
        return namespace["HasLineOfSight"](None, V((0.0, 1.6, 0.0)), V((0.0, 1.6, 20.0)), 0.5)

    def test_an_exhausted_ray_is_no_line_of_sight(self) -> None:
        self.assertFalse(self._los({"hit": False, "budget_exhausted": True}))

    def test_a_ray_with_no_hit_is_a_line_of_sight(self) -> None:
        self.assertTrue(self._los({"hit": False, "budget_exhausted": False}))


class SourceShapeTest(unittest.TestCase):
    """What the translation does not run: dispatch, validation and the bullet path."""

    def test_dispatch_resolves_ignore_by_args_only_and_refuses_a_missing_player(self) -> None:
        body = method_body(SOURCE, SIG_DISPATCH)
        self.assertIn("Object ignore = ResolveRaycastIgnore(command.args);", body)
        self.assertNotIn("validation.from", body)
        self.assertIn('if (command.args.ignore == "player" && !ignore)', body)
        self.assertIn('result.error = "player_not_found";', body)

    def test_validate_requires_uid_when_ignore_is_player(self) -> None:
        body = method_body(SOURCE, SIG_VALIDATE)
        self.assertIn('if (args.uid != "" && uidTrimmed == "")', body)
        self.assertIn('if (args.ignore == "player" && args.uid == "")', body)
        self.assertIn('validation.error = "bad_args";', body)

    def test_find_human_by_uid_matches_plain_id(self) -> None:
        body = method_body(SOURCE, SIG_FIND)
        self.assertIn("ident.GetPlainId() == uid", body)
        self.assertIn("return FindHumanByUid(args.uid);", method_body(SOURCE, SIG_RESOLVE))

    def test_the_proximity_heuristic_is_gone(self) -> None:
        constants = _constants()
        self.assertNotIn("RAYCAST_SELF_ORIGIN_MAX_M", constants)
        self.assertNotIn("RAYCAST_SELF_CHEST_M", constants)
        self.assertNotIn("RAYCAST_SELF_ORIGIN_MAX_M", SOURCE)
        self.assertNotIn("RAYCAST_SELF_CHEST_M", SOURCE)
        self.assertNotIn("GetPosition() + Vector(0.0, RAYCAST_SELF_CHEST_M, 0.0)", SOURCE)

    def test_the_recast_budget_is_bounded_and_nothing_is_skipped(self) -> None:
        # players_los_cone casts at most 32 rays (4 observers x 8), each at most
        # SKIP_MAX + 1 engine casts: 1056, against 2080 with 64 and 16,416 with 512.
        # No step, hole, walk or advance is left: every cast is the whole ray.
        constants = _constants()
        self.assertEqual(constants["RAYCAST_SELF_SKIP_MAX"], 32)
        self.assertEqual(32 * (constants["RAYCAST_SELF_SKIP_MAX"] + 1), 1056)
        for gone in ("RAYCAST_SELF_ADVANCE_M", "RaycastAlong", "RAYCAST_SELF_STEP_M", "RAYCAST_SELF_STEP_MAX_M", "RAYCAST_SELF_HOLE_OK_M", "RAYCAST_SELF_WALK_MAX", "gap_hit"):
            self.assertNotIn(gone, SOURCE)

    def test_dispatch_answers_an_exhausted_ray_as_an_error_not_a_miss(self) -> None:
        body = method_body(SOURCE, SIG_DISPATCH)
        order = (
            "result.raycast = hit;",
            "if (hit.budget_exhausted)",
            "result.ok = false;",
            'result.error = "raycast_budget_exhausted";',
            "result.ok = true;",
        )
        position = 0
        for needle in order:
            found = body.find(needle, position)
            self.assertNotEqual(found, -1, needle)
            position = found

    def test_the_cones_publish_an_exhausted_ray_as_a_gap_row_not_a_bare_hit(self) -> None:
        # Sol 6.2 05:01 P2: ray_hit=true with no hit fields is a malformed row for the
        # antihack cone reader, which then refuses the whole reading. An exhausted ray
        # is a gap row (ray_budget_exceeded: no ray_hit, no hit fields, not a ray).
        self.assertNotIn("hit.hit || hit.budget_exhausted", SOURCE)
        block = (
            "if (hit.budget_exhausted)",
            'row.gap_kind = "ray_budget_exceeded";',
            "else",
            "obsSummary.rays = obsSummary.rays + 1;",
            "row.ray_hit = hit.hit;",
        )
        self.assertEqual(SOURCE.count("row.ray_hit = hit.hit;"), 2)
        start = 0
        for _ in range(2):
            cast = SOURCE.index("LosConeCastRay(obsHead, row", start)
            position = cast
            for needle in block:
                found = SOURCE.find(needle, position)
                self.assertNotEqual(found, -1, needle)
                self.assertLess(found - cast, 600, needle)
                position = found
            start = position
        messages = (addon_root() / "scripts" / "5_Mission" / "MCPMessages.c").read_text(encoding="utf-8")
        self.assertIn("bool budget_exhausted;", messages[messages.index("class MCPRaycastHit"):])

    def test_the_bullet_path_ignores_the_last_self_object_and_measures_from_the_original_from(self) -> None:
        body = method_body(SOURCE, SIG_BULLET)
        order = (
            "while (!settled)",
            "ok = DayZPhysics.RayCastBullet(validation.from, validation.to, collisionLayerMask, castIgnore, hitObject, hitPosition, hitNormal, hitFraction);",
            "if (ok && IsRaycastSelfHit(hitObject, ignore))",
            "ok = false;",
            "if (seen.Find(hitObject) < 0)",
            "castIgnore = hitObject;",
            "settled = false;",
            "hit.gap_unverified = true;",
            "hit.hit = ok;",
            "hit.distance = vector.Distance(validation.from, hitPosition);",
        )
        position = 0
        for needle in order:
            found = body.find(needle, position)
            self.assertNotEqual(found, -1, needle)
            position = found
        self.assertNotIn("hitFraction * vector.Distance", body)
        self.assertNotIn("origin = hitPosition +", body)

    def test_the_rv_proxy_recasts_from_before_the_contact_and_excludes_it(self) -> None:
        body = method_body(SOURCE, SIG_RV)
        self.assertIn("while (!settled)", body)
        self.assertIn("IsRaycastSelfHit(current.obj, ignore)", body)
        self.assertIn("IsRaycastSelfHit(current.parent, ignore)", body)
        self.assertIn("DayZPhysics.RaycastRVProxy(rvParams, results, excluded);", body)
        self.assertIn("float castRadius = validation.radius;", body)
        self.assertIn("new RaycastRVParams(validation.from, validation.to, ignore, castRadius);", body)
        # Sol 6.2 05:01 P1-1: a clear sweep past the player's own objects is
        # checked once more on the axis with radius 0, same exclusions.
        self.assertIn("else if (castRadius > 0.0 && excluded.Count() > 0)", body)
        self.assertIn("castRadius = 0.0;", body)
        # Sol 6.2 06:10: a contact past the player's objects waits for the control.
        self.assertIn("if (ok && bestIndex >= 0 && castRadius > 0.0 && excluded.Count() > 0)", body)
        self.assertIn("candidate = results.Get(bestIndex);", body)
        self.assertIn("if (candidate && candidateDistanceSq <= bestDistanceSq)", body)
        self.assertIn("answer = candidate;", body)
        self.assertIn("if (excluded.Find(selfObject) < 0)", body)
        self.assertNotIn("origin", body)
        self.assertNotIn("origin = selfHit.pos", body)
        self.assertNotIn("step", body)
        self.assertIn("FillRaycastRVHit(validation, answer, hit);", body)
        self.assertIn("hit.distance = vector.Distance(validation.from, rayHit.pos);", method_body(SOURCE, SIG_FILL))
