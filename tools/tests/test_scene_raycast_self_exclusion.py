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
- PopulateRaycastRVProxy and PopulateRaycastBullet never skip (Sol 6.2 02:22,
  round 6): each recast starts exactly at the nearest self contact ahead of the
  last origin, on the original from->to axis. Invariant: every point of
  [from, to] up to the answer lies between some cast's origin and the first
  contact that cast returned. Any other contact a cast returns is the answer
  (the nearest by distance from the original from, the published distance),
  wherever it projects (P1-4). A cast whose only contacts are self contacts at
  or behind its origin covered nothing: gap_unverified + budget_exhausted. So
  is a ray that uses RAYCAST_SELF_SKIP_MAX recasts without reaching to;
  scene_raycast answers raycast_budget_exhausted and the LOS reads treat it as
  not clear;
- every reported distance is from the original from.

Seven bridge methods run here, translated line by line from their own text
(tests/enforce_subset_helpers.py). Nothing here measures the engine: the engine
side is the in-game check named in the report of the PR.
"""
from __future__ import annotations

import re
import unittest
from types import SimpleNamespace

from tests._addon_paths import addon_root
from tests.enforce_subset_helpers import EnforceArray, EnforceString, EnforceVector, method_body, translate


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
SIG_ALONG = "protected float RaycastAlong(MCPRaycastValidation validation, vector axisDir, vector pos)"
SIG_FILL = "protected void FillRaycastRVHit(MCPRaycastValidation validation, RaycastRVResult rayHit, MCPRaycastHit hit)"
SIG_LOS = "protected bool HasLineOfSight(PlayerBase player, vector head, vector target, float radius)"
BULLET_CALL = (
    "ok = DayZPhysics.RayCastBullet(origin, validation.to, collisionLayerMask, ignore, "
    "hitObject, hitPosition, hitNormal, hitFraction);"
)
# The translator has no mixed value/out calls: every bullet cast becomes a value call
# with the same from, to and ignore, plus reads of what it wrote. Nothing else changes.
_BULLET_RE = re.compile(
    r"DayZPhysics\.RayCastBullet\((\w+), ([\w.]+), collisionLayerMask, (\w+), (\w+), (\w+), (\w+), (\w+)\);"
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

    def raycast_rv_proxy(params: object, results: list) -> bool:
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
    translate(renamed, SIG_ALONG, namespace, class_types=CLASS_TYPES)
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
    translate(body_source, SIG_ALONG, namespace, class_types=CLASS_TYPES)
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

    def test_only_the_self_contact_is_recast_from_exactly_it(self) -> None:
        # P2-3: the engine returns only the excluded contact; a later cast sees the crate.
        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            if origin[2] < 0.004:
                results.append(_hit_row(self.player, (0.0, 0.0, 0.004)))
                return True
            results.append(_hit_row(self.crate, (0.0, 0.0, 6.0)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertAlmostEqual(hit.distance, 6.0)
        self.assertGreaterEqual(len(namespace["engine_calls"]), 2)
        second_origin = namespace["engine_calls"][1].args[0]
        self.assertAlmostEqual(second_origin[2], 0.004)
        self.assertFalse(hit.budget_exhausted)

    def test_a_ray_that_uses_every_recast_is_budget_exhausted_not_clear(self) -> None:
        # P2-1: each cast returns only a self contact just ahead of its origin.
        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            results.append(_hit_row(self.vest, (0.0, 0.0, origin[2] + 0.0005)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        constants = _constants()
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        self.assertEqual(len(namespace["engine_calls"]), constants["RAYCAST_SELF_SKIP_MAX"] + 1)
        self.assertEqual(hit.recasts, constants["RAYCAST_SELF_SKIP_MAX"])

    def test_a_ray_that_reaches_to_past_self_hits_is_clear_not_exhausted(self) -> None:
        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            if origin[2] < 0.3:
                results.append(_hit_row(self.vest, (0.0, 0.0, 0.3)))
                return True
            return False

        hit, _ = self._populate(None, self.player, frm=(0.0, 0.0, 0.0), to=(0.0, 0.0, 2.0), rv_proxy=rv_proxy)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, False)

    def test_the_recast_starts_at_the_nearest_self_contact_ahead_never_the_farthest(self) -> None:
        # Round 6: the list may be incomplete past its nearest contact, so a recast
        # from the farthest one could jump an obstacle between them.
        seen: list[float] = []

        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            seen.append(origin[2])
            if origin[2] < 0.4:
                results.extend([
                    _hit_row(self.player, (0.0, 0.0, 0.004)),
                    _hit_row(self.vest, (0.0, 0.0, 0.2)),
                    _hit_row(self.rifle, (0.0, 0.0, 0.4)),
                ])
                return True
            results.append(_hit_row(self.crate, (0.0, 0.0, 6.0)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertEqual([round(z, 6) for z in seen], [0.0, 0.004, 0.2, 0.4])
        self.assertEqual(hit.recasts, 3)
        self.assertEqual(len(namespace["engine_calls"]), hit.recasts + 1)

    def test_the_recast_stays_on_the_original_axis(self) -> None:
        # P2-2: a self contact off the axis (radius sweep, a shoulder) must not
        # move the next origin off the from->to line.
        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            if len(engine_calls) == 1:
                results.append(_hit_row(self.vest, (0.3, -0.1, 0.2)))
                return True
            results.append(_hit_row(self.crate, (origin[0], origin[1], 6.0)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        second_origin = namespace["engine_calls"][1].args[0]
        self.assertAlmostEqual(second_origin[0], 0.0)
        self.assertAlmostEqual(second_origin[1], 0.0)
        self.assertAlmostEqual(second_origin[2], 0.2)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertAlmostEqual(hit.distance, 6.0)

    def test_a_recast_never_moves_back_along_the_axis(self) -> None:
        # No progress: the engine reports the same self contact again; the next
        # origin still advances one step.
        origins: list[float] = []

        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            origins.append(origin[2])
            if len(engine_calls) == 1:
                results.append(_hit_row(self.vest, (0.0, 0.0, 0.5)))
            elif len(engine_calls) == 2:
                results.append(_hit_row(self.rifle, (0.0, 0.0, 0.501)))
            else:
                results.append(_hit_row(self.crate, (0.0, 0.0, 3.0)))
            return True

        hit, namespace = self._populate(None, self.player, rv_proxy=rv_proxy)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        forward = [p.args[0][2] for p in _forward_calls(namespace)]
        self.assertTrue(all(b > a for a, b in zip(forward, forward[1:])), forward)

    def test_the_first_cast_keeps_a_contact_slightly_behind_from(self) -> None:
        # P2-2: the behind-origin filter is for recasts only; a ground contact the
        # radius sweep puts 1 cm behind from is the hit of the first cast.
        ground = Thing("Terrain", entity=False)
        rows = [_hit_row(ground, (0.0, 0.0, -0.01))]
        hit, _ = self._populate(rows, None)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Terrain")
        hit, _ = self._populate(rows, self.player)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Terrain")


class BulletPathTest(unittest.TestCase):
    """PopulateRaycastBullet, run from its own text (P2-4)."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.vest = Thing("PlateCarrierVest", root=self.player)
        self.rifle = Thing("M4A1", root=self.player)
        self.pack = Thing("AliceBag_Green", root=self.player)
        self.wall = Thing("Land_Wall_Concrete", entity=False)

    def _run(self, bullet, frm=(0.0, 0.0, 0.0), to=(0.0, 0.0, 10.0), ignore="player"):
        namespace = _compile_bullet([self.player], bullet)
        hit = _new_hit()
        namespace["PopulateRaycastBullet"](_ray(frm, to), self.player if ignore == "player" else None, hit)
        return hit, namespace["bullet_calls"]

    def test_several_self_hits_then_an_obstacle_measured_from_the_original_from(self) -> None:
        layers = [(self.player, 0.004), (self.vest, 0.15), (self.pack, 0.35), (self.rifle, 0.6), (self.wall, 2.5)]

        def bullet(origin, to, ignore, n):
            for obj, z in layers:
                if z > origin[2]:
                    return True, obj, (0.0, 0.0, z)
            return False, None, (0.0, 0.0, 0.0)

        hit, calls = self._run(bullet)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
        self.assertAlmostEqual(hit.distance, 2.5)
        # Five casts, each from exactly the last contact.
        self.assertEqual([round(c[2], 6) for c in calls], [0.0, 0.004, 0.15, 0.35, 0.6])
        self.assertEqual(hit.recasts, 4)
        self.assertIs(hit.gap_unverified, False)
        self.assertIs(hit.budget_exhausted, False)

    def test_a_surface_one_centimetre_past_gear_is_not_skipped(self) -> None:
        def bullet(origin, to, ignore, n):
            if origin[2] < 0.3:
                return True, self.vest, (0.0, 0.0, 0.3)
            return True, self.wall, (0.0, 0.0, 0.31)

        hit, _ = self._run(bullet)
        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
        self.assertAlmostEqual(hit.distance, 0.31)

    def test_budget_exhaustion_is_not_a_clear_line(self) -> None:
        def bullet(origin, to, ignore, n):
            return True, self.vest, (0.0, 0.0, origin[2] + 0.0005)

        hit, calls = self._run(bullet)
        constants = _constants()
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        self.assertEqual(len(calls), constants["RAYCAST_SELF_SKIP_MAX"] + 1)

    def test_no_progress_advances_and_ends_exhausted_not_clear(self) -> None:
        # The engine keeps answering the same self contact behind the origin.
        def bullet(origin, to, ignore, n):
            return True, self.vest, (0.0, 0.0, 0.2)

        hit, calls = self._run(bullet)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, True)
        zs = [c[2] for c in calls]
        self.assertTrue(all(b > a for a, b in zip(zs, zs[1:])), zs[:5])

    def test_a_side_contact_recasts_on_the_original_axis(self) -> None:
        def bullet(origin, to, ignore, n):
            if n == 1:
                return True, self.rifle, (0.25, 0.05, 0.4)
            return True, self.wall, (origin[0], origin[1], 4.0)

        hit, calls = self._run(bullet)
        self.assertAlmostEqual(calls[1][0], 0.0)
        self.assertAlmostEqual(calls[1][1], 0.0)
        self.assertAlmostEqual(calls[1][2], 0.4)
        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
        self.assertAlmostEqual(hit.distance, 4.0)

    def test_without_a_self_the_first_hit_counts(self) -> None:
        def bullet(origin, to, ignore, n):
            return True, self.vest, (0.0, 0.0, 0.2)

        hit, calls = self._run(bullet, ignore="")
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "PlateCarrierVest")
        self.assertEqual(len(calls), 1)

    def test_a_clear_line_past_gear_is_clear_not_exhausted(self) -> None:
        def bullet(origin, to, ignore, n):
            if origin[2] < 0.3:
                return True, self.vest, (0.0, 0.0, 0.3)
            return False, None, (0.0, 0.0, 0.0)

        hit, _ = self._run(bullet)
        self.assertFalse(hit.hit)
        self.assertIs(hit.budget_exhausted, False)


class AxisWorld:
    """Objects on the +z axis as [start, end] segments, and a nearest-only engine.

    A forward cast from an origin outside every segment returns the nearest
    entry face ahead. From inside a segment, inside="crawl" returns a contact
    `crawl` metres ahead while that is still inside (the 1 mm per recast worst
    case: the engine says nothing about what lies further in), and
    inside="exit" returns its exit face (the next face of the mesh). A cast
    toward z=0 returns the nearest face behind its origin.
    `stuck` maps an object to a z it is reported at by every forward cast from
    an origin below `stuck_until` (a sweep that still overlaps it, or a polluted
    result list), for the first `stuck_casts` casts when that is set. Nothing
    else is returned, as with rvproxy's nearest contact.
    """

    def __init__(self, segments, crawl=0.001, stuck=None, stuck_until=0.0, inside="crawl", stuck_casts=None):
        self.segments = list(segments)
        self.crawl = crawl
        self.stuck = stuck
        self.stuck_until = stuck_until
        self.inside = inside
        self.stuck_casts = stuck_casts
        self.casts = 0

    def cast(self, origin_z: float, to_z: float):
        self.casts += 1
        if to_z >= origin_z:
            stuck_now = self.stuck_casts is None or self.casts <= self.stuck_casts
            if self.stuck is not None and origin_z < self.stuck_until and stuck_now:
                return self.stuck
            best = None
            for obj, start, end in self.segments:
                if start <= origin_z < end:
                    z = end if self.inside == "exit" else min(origin_z + self.crawl, end)
                elif start >= origin_z:
                    z = start
                else:
                    continue
                if z <= to_z and (best is None or z < best[1]):
                    best = (obj, z)
            return best
        best = None
        for obj, start, end in self.segments:
            if start < origin_z <= end:
                z = origin_z - self.crawl
            elif end <= origin_z:
                z = end
            else:
                continue
            if z >= to_z and (best is None or z > best[1]):
                best = (obj, z)
        return best

    def rv_proxy(self):
        self.casts = 0

        def engine(params, results, engine_calls):
            found = self.cast(params.args[0][2], params.args[1][2])
            if found is None:
                return False
            results.append(_hit_row(found[0], (0.0, 0.0, found[1])))
            return True
        return engine

    def bullet(self):
        self.casts = 0

        def engine(origin, to, ignore, n):
            found = self.cast(origin[2], to[2])
            if found is None:
                return False, None, (0.0, 0.0, 0.0)
            return True, found[0], (0.0, 0.0, found[1])
        return engine


class SelfContactBehindOriginTest(unittest.TestCase):
    """P1 (Sol 6.2, 23:14): a self contact behind the recast origin is not dropped."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.vest = Thing("PlateCarrierVest", root=self.player)
        self.rifle = Thing("M4A1", root=self.player)
        self.wall = Thing("Land_Wall_Concrete", entity=False)

    def _rv(self, engine, to=(0.0, 0.0, 10.0)):
        namespace = _compile([self.player], rv_proxy=engine)
        hit = _new_hit()
        namespace["PopulateRaycastRVProxy"](_ray((0.0, 0.0, 0.0), to), self.player, hit)
        return hit, namespace

    def _bullet(self, engine, to=(0.0, 0.0, 10.0)):
        namespace = _compile_bullet([self.player], engine)
        hit = _new_hit()
        namespace["PopulateRaycastBullet"](_ray((0.0, 0.0, 0.0), to), self.player, hit)
        return hit, namespace["bullet_calls"]

    def test_the_auditor_repro_vest_always_at_0_020_is_not_a_clear_line(self) -> None:
        # Every cast answers the vest at z=0.020. It used to end hit=False,
        # budget_exhausted=False, recasts=1: ok=true, a clear line nobody checked.
        world = AxisWorld([(self.wall, 3.0, 3.2)], stuck=(self.vest, 0.020), stuck_until=99.0)
        for to in ((0.0, 0.0, 10.0), (0.0, 0.0, 2.0)):
            with self.subTest(to=to):
                hit, _ = self._rv(world.rv_proxy(), to=to)
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)
                hit, _ = self._bullet(world.bullet(), to=to)
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)

    def test_a_repeated_self_contact_behind_the_origin_is_unverified(self) -> None:
        # The sweep keeps reporting the vest at 0.020 for the first 5 cm. From 0.020
        # the cast's only contact is at its origin: it covered nothing, so the ray
        # is unverified (round 6), not clear and not the wall past an unseen stretch.
        world = AxisWorld([(self.wall, 3.0, 3.2)], stuck=(self.vest, 0.020), stuck_until=0.05)
        for name, (hit, calls) in (("rvproxy", self._rv(world.rv_proxy())), ("bullet", self._bullet(world.bullet()))):
            with self.subTest(method=name):
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)
                self.assertIs(hit.gap_unverified, True)
                self.assertEqual(hit.recasts, 1)

    def test_a_self_contact_far_behind_the_origin_never_moves_it_back(self) -> None:
        # P13: the clamp. The second cast reports the rifle 30 cm behind its origin.
        def rv(params, results, engine_calls):
            z = params.args[0][2]
            if params.args[1][2] < z:
                return False
            if len(engine_calls) == 1:
                results.append(_hit_row(self.vest, (0.0, 0.0, 0.5)))
            elif len(engine_calls) == 2:
                results.append(_hit_row(self.rifle, (0.0, 0.0, 0.2)))
            else:
                results.append(_hit_row(self.wall, (0.0, 0.0, 3.0)))
            return True

        # A self contact behind the origin covers nothing: unverified, and the
        # origin never moves back.
        hit, namespace = self._rv(rv)
        forward = [p.args[0][2] for p in _forward_calls(namespace)]
        self.assertEqual(forward, [0.0, 0.5])
        self.assertIs(hit.budget_exhausted, True)
        self.assertIs(hit.gap_unverified, True)

        def bullet(origin, to, ignore, n):
            if to[2] < origin[2]:
                return False, None, (0.0, 0.0, 0.0)
            if n == 1:
                return True, self.vest, (0.0, 0.0, 0.5)
            if n == 2:
                return True, self.rifle, (0.0, 0.0, 0.2)
            return True, self.wall, (0.0, 0.0, 3.0)

        hit, calls = self._bullet(bullet)
        self.assertEqual([c[2] for c in calls], [0.0, 0.5])
        self.assertIs(hit.budget_exhausted, True)
        self.assertIs(hit.gap_unverified, True)

    def test_a_known_wall_is_never_ok_with_no_hit(self) -> None:
        # Whatever the engine does with the player's gear, a wall on the line is
        # either the hit or the ray is budget_exhausted: never hit=false, clear.
        import random

        rng = random.Random(519)
        for case in range(300):
            gear = []
            z = rng.uniform(0.0, 0.05)
            for obj in (self.player, self.vest, self.rifle):
                length = rng.uniform(0.005, 1.2)
                gear.append((obj, z, z + length))
                z = z + length + rng.choice((0.0, 0.0, rng.uniform(0.0, 0.2)))
            wall_at = z + rng.uniform(0.002, 3.0)
            segments = gear + [(self.wall, wall_at, wall_at + rng.uniform(0.01, 0.3))]
            stuck = None
            stuck_until = 0.0
            if rng.random() < 0.3:
                stuck = (rng.choice((self.vest, self.player)), rng.uniform(0.0, 0.1))
                stuck_until = rng.choice((0.05, 0.3, 99.0))
            world = AxisWorld(segments, crawl=rng.choice((0.001, 0.01, 0.1)), stuck=stuck, stuck_until=stuck_until)
            to = (0.0, 0.0, wall_at + rng.uniform(0.1, 5.0))
            for name, run in (("rvproxy", lambda: self._rv(world.rv_proxy(), to=to)[0]),
                              ("bullet", lambda: self._bullet(world.bullet(), to=to)[0])):
                hit = run()
                with self.subTest(case=case, method=name):
                    self.assertTrue(hit.hit or hit.budget_exhausted, (segments, stuck, stuck_until))
                    if hit.hit:
                        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
                        self.assertGreaterEqual(hit.distance, wall_at - 1e-9)


class JumpToTheEndTest(unittest.TestCase):
    """Sol 6.2 00:43 P1-2: the jump to `to` does not dodge the budget or the no-advance rule."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.vest = Thing("PlateCarrierVest", root=self.player)

    def _both(self, rv, bullet, to):
        ns = _compile([self.player], rv_proxy=rv)
        rv_hit = _new_hit()
        ns["PopulateRaycastRVProxy"](_ray((0.0, 0.0, 0.0), to), self.player, rv_hit)
        bns = _compile_bullet([self.player], bullet)
        b_hit = _new_hit()
        bns["PopulateRaycastBullet"](_ray((0.0, 0.0, 0.0), to), self.player, b_hit)
        return (("rvproxy", rv_hit, ns["engine_calls"]), ("bullet", b_hit, bns["bullet_calls"]))

    def test_a_self_contact_at_the_origin_then_a_jump_to_to_is_not_clear(self) -> None:
        # to=0.022: the first cast sees the vest at 0.020, the recast from 0.021 sees
        # it at 0.021, its own origin. The next step reaches to: no advance, not clear.
        def at(origin_z):
            return 0.020 if origin_z < 0.0205 else origin_z

        def rv(params, results, engine_calls):
            if params.args[1][2] < params.args[0][2]:
                return False
            results.append(_hit_row(self.vest, (0.0, 0.0, at(params.args[0][2]))))
            return True

        def bullet(origin, to, ignore, n):
            if to[2] < origin[2]:
                return False, None, (0.0, 0.0, 0.0)
            return True, self.vest, (0.0, 0.0, at(origin[2]))

        for name, hit, _calls in self._both(rv, bullet, (0.0, 0.0, 0.022)):
            with self.subTest(method=name):
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)

    def test_the_jump_to_to_after_the_last_allowed_recast_is_budget_exhausted(self) -> None:
        # Every cast sees the vest 0.5 mm past its origin; to=6.4 is reached by the
        # 33rd step. The limit applies before it: exhausted, 33 casts.
        def rv(params, results, engine_calls):
            if params.args[1][2] < params.args[0][2]:
                return False
            results.append(_hit_row(self.vest, (0.0, 0.0, params.args[0][2] + 0.0005)))
            return True

        def bullet(origin, to, ignore, n):
            if to[2] < origin[2]:
                return False, None, (0.0, 0.0, 0.0)
            return True, self.vest, (0.0, 0.0, origin[2] + 0.0005)

        limit = _constants()["RAYCAST_SELF_SKIP_MAX"]
        for name, hit, calls in self._both(rv, bullet, (0.0, 0.0, 6.4)):
            with self.subTest(method=name):
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)
                self.assertEqual(len(calls), limit + 1)
                self.assertIs(hit.gap_unverified, False)


class NearestByPublishedDistanceTest(unittest.TestCase):
    """P2-A: after a recast the nearest contact is by distance from the original from."""

    def test_a_side_contact_beats_a_farther_one_on_the_axis(self) -> None:
        player = Thing("SurvivorM_Hassan", uid="player-a")
        vest = Thing("PlateCarrierVest", root=player)
        post = Thing("Land_Pole", entity=False)
        wall = Thing("Land_Wall_Concrete", entity=False)

        def rv(params, results, engine_calls):
            if params.args[1][2] < params.args[0][2]:
                return False
            if len(engine_calls) == 1:
                results.append(_hit_row(vest, (0.0, 0.0, 0.9)))
                return True
            # From 0.901: the post is 0.608 m from this origin and 1.166 m from
            # from; the wall is 0.599 m from this origin and 1.5 m from from.
            results.extend([_hit_row(post, (0.6, 0.0, 1.0)), _hit_row(wall, (0.0, 0.0, 1.5))])
            return True

        namespace = _compile([player], rv_proxy=rv)
        hit = _new_hit()
        ray = _ray((0.0, 0.0, 0.0), (0.0, 0.0, 10.0))
        ray.radius = 0.7
        namespace["PopulateRaycastRVProxy"](ray, player, hit)
        self.assertEqual(hit.object_type.text, "Land_Pole")
        self.assertAlmostEqual(hit.distance, (0.36 + 1.0) ** 0.5)


    def test_projection_and_distance_disagree_the_published_distance_wins(self) -> None:
        # P2 (02:22): the choice and the published distance use one metric. The post
        # projects nearer on the axis (1.0 against 1.1) but is farther from from
        # (1.166 against 1.1): the wall is the hit, at 1.1.
        player = Thing("SurvivorM_Hassan", uid="player-a")
        post = Thing("Land_Pole", entity=False)
        wall = Thing("Land_Wall_Concrete", entity=False)
        for first_cast in (True, False):
            def rv(params, results, engine_calls, first_cast=first_cast):
                if not first_cast and len(engine_calls) == 1:
                    results.append(_hit_row(Thing("PlateCarrierVest", root=player), (0.0, 0.0, 0.5)))
                    return True
                results.extend([_hit_row(post, (0.6, 0.0, 1.0)), _hit_row(wall, (0.0, 0.0, 1.1))])
                return True

            namespace = _compile([player], rv_proxy=rv)
            hit = _new_hit()
            ray = _ray((0.0, 0.0, 0.0), (0.0, 0.0, 10.0))
            ray.radius = 0.7
            namespace["PopulateRaycastRVProxy"](ray, player, hit)
            with self.subTest(first_cast=first_cast):
                self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
                self.assertAlmostEqual(hit.distance, 1.1)


class AdaptiveStepTest(unittest.TestCase):
    """A 1 m weapon, an obstacle inside or past it, two engine models."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.rifle = Thing("M4A1", root=self.player)
        self.wall = Thing("Land_Wall_Concrete", entity=False)
        self.hangar = Thing("Land_Airfield_Small_Hangar", entity=False)

    def _both(self, world, to=(0.0, 0.0, 10.0)):
        rv = _compile([self.player], rv_proxy=world.rv_proxy())
        rv_hit = _new_hit()
        rv["PopulateRaycastRVProxy"](_ray((0.0, 0.0, 0.0), to), self.player, rv_hit)
        bullet = _compile_bullet([self.player], world.bullet())
        bullet_hit = _new_hit()
        bullet["PopulateRaycastBullet"](_ray((0.0, 0.0, 0.0), to), self.player, bullet_hit)
        return (("rvproxy", rv_hit), ("bullet", bullet_hit))

    OBSTACLES = (
        ("plate", 0.90, 0.905),
        ("wall_0.30", 0.30, 0.32),
        ("wall_0.60", 0.60, 0.62),
        ("wall_0.95", 0.95, 0.97),
        ("wall_1.04", 1.04, 1.06),
    )

    def test_exit_face_engine_rifle_and_a_foreign_plate_or_wall_is_the_hit(self) -> None:
        # The Sol 6.2 00:43 repro: own rifle 0.05-1.05 m, a foreign plate at
        # 0.90-0.905 or a wall at 0.30/0.60/0.95/1.04, and an engine that answers
        # the next face from inside the rifle.
        for label, start, end in self.OBSTACLES:
            world = AxisWorld([(self.rifle, 0.05, 1.05), (self.wall, start, end), (self.hangar, 6.0, 6.5)], inside="exit")
            for name, hit in self._both(world):
                with self.subTest(obstacle=label, method=name):
                    self.assertTrue(hit.hit)
                    self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
                    self.assertGreaterEqual(hit.distance, start - 1e-9)
                    self.assertLessEqual(hit.distance, end + 1e-9)
                    self.assertIs(hit.budget_exhausted, False)

    def test_exit_face_engine_a_clear_line_past_a_one_metre_weapon_is_clear(self) -> None:
        # The antihack inverse control: an armed observer with a clean line.
        world = AxisWorld([(self.rifle, 0.05, 1.05)], inside="exit")
        for name, hit in self._both(world, to=(0.0, 0.0, 20.0)):
            with self.subTest(method=name):
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, False)
                self.assertIs(hit.gap_unverified, False)
                self.assertLessEqual(hit.recasts, 2)

    def test_crawl_engine_never_answers_clear_or_the_object_behind_the_plate(self) -> None:
        # The worst case: from inside the rifle the engine only says "rifle, 1 mm
        # ahead", nothing about what lies further in. 32 recasts cannot cast every
        # millimetre of a metre: whatever is unverified ends budget_exhausted. The
        # answer is the obstacle or not a clear line, never the hangar at 6 m and
        # never ok with no hit (the r4 code answered the hangar: P1-1).
        for label, start, end in self.OBSTACLES:
            world = AxisWorld([(self.rifle, 0.05, 1.05), (self.wall, start, end), (self.hangar, 6.0, 6.5)], crawl=0.001)
            for name, hit in self._both(world):
                with self.subTest(obstacle=label, method=name):
                    self.assertTrue(hit.hit or hit.budget_exhausted)
                    if not hit.hit:
                        # No hit fields on an unverified ray (not the hangar's).
                        self.assertEqual(getattr(hit.object_type, "text", hit.object_type), "")
                    if hit.hit:
                        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
                        self.assertLessEqual(hit.distance, end + 1e-9)
                    self.assertLessEqual(hit.recasts, _constants()["RAYCAST_SELF_SKIP_MAX"])

    def test_crawl_engine_clear_line_past_a_one_metre_weapon_is_unverified(self) -> None:
        # The trade-off, explicit: with an engine that crawls 1 mm per cast, a clean
        # line past a 1 m weapon cannot be covered in 32 recasts, so it is not
        # reported clear (budget_exhausted: a block, not a false clear). The in-game
        # RAW case says whether the engine crawls.
        world = AxisWorld([(self.rifle, 0.05, 1.05)], crawl=0.001)
        for name, hit in self._both(world, to=(0.0, 0.0, 20.0)):
            with self.subTest(method=name):
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)
                self.assertLessEqual(hit.recasts, _constants()["RAYCAST_SELF_SKIP_MAX"])

class ModelWorld:
    """A random engine for the round 6 invariant (Sol 6.2 02:22).

    Axial objects are [start, end] segments on the +z axis; side objects stand
    `lateral` metres off it and are touched only by a rvproxy sweep whose radius
    reaches them (reported at their own position, which projects behind the
    origin when the sweep starts beside them: P1-4). From inside a self segment
    the engine answers `crawl` metres ahead (mode "crawl"), the exit face
    (mode "exit") or a contact at the origin itself (mode "origin"); from inside a foreign one, a contact at the origin. With
    `surface_at_origin`, a cast that starts exactly on a self entry face answers
    that face, at the origin. `stuck` (z) is reported alone, behind the origin,
    by the first `stuck_casts` recasts (a lying sweep). nearest-only answers
    the one nearest contact; all-contacts answers every one, nearest first.
    """

    def __init__(self, selfs, foreign, side=(), mode="exit", crawl=0.001, surface_at_origin=False,
                 stuck=None, stuck_casts=0, all_contacts=False, radius=0.05):
        self.selfs, self.foreign, self.side = list(selfs), list(foreign), list(side)
        self.mode, self.crawl, self.surface_at_origin = mode, crawl, surface_at_origin
        self.stuck, self.stuck_casts, self.all_contacts, self.radius = stuck, stuck_casts, all_contacts, radius
        self.casts = 0

    def contacts(self, o: float, to: float, sweep: bool):
        self.casts += 1
        if self.stuck is not None and self.casts > 1 and self.casts <= 1 + self.stuck_casts:
            return [(self.stuck[0], (0.0, 0.0, min(self.stuck[1], o)))]
        found = []
        for obj, s, e in self.selfs:
            if s <= o < e:
                if self.mode == "origin" or (self.surface_at_origin and abs(o - s) < 1e-12):
                    z = o
                else:
                    z = min(o + self.crawl, e) if self.mode == "crawl" else e
            elif s > o:
                z = s
            else:
                continue
            if z <= to:
                found.append((z, obj, (0.0, 0.0, z)))
        for obj, s, e in self.foreign:
            if s <= o < e:
                z = o
            elif s > o:
                z = s
            else:
                continue
            if z <= to:
                found.append((z, obj, (0.0, 0.0, z)))
        if sweep:
            for obj, s, e, lateral in self.side:
                if lateral >= self.radius or e < o:
                    continue
                reach = (self.radius * self.radius - lateral * lateral) ** 0.5
                key = max(s - reach, o)
                if key <= to:
                    found.append((key, obj, (lateral, 0.0, s if s >= o else max(s, o - 0.01))))
        found.sort(key=lambda c: c[0])
        if not found:
            return []
        rows = found if self.all_contacts else found[:1]
        return [(obj, pos) for _, obj, pos in rows]


class NoGapInvariantTest(unittest.TestCase):
    """Every point of [from, to] up to the answer is covered by a cast's first contact.

    The property: whatever the gear, the engine model, a self contact right at
    the origin, a lying sweep or a side contact with radius 0.05, a ray with a
    foreign obstacle in [from, to] is never ok=true with hit=false, and a hit is
    never the player's own.
    """

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan", uid="player-a")
        self.gear = [self.player] + [Thing(t, root=self.player) for t in ("PlateCarrierVest", "AliceBag_Green", "M4A1")]
        self.plate = Thing("Land_Plate", entity=False)
        self.post = Thing("Land_Pole", entity=False)
        self.world = None
        self.rv = _compile([self.player], rv_proxy=self._rv_engine)
        self.bullet = _compile_bullet([self.player], self._bullet_engine)

    def _rv_engine(self, params, results, engine_calls):
        found = self.world.contacts(params.args[0][2], params.args[1][2], params.args[3] > 0.0)
        results.extend(_hit_row(obj, pos) for obj, pos in found)
        return bool(found)

    def _bullet_engine(self, origin, to, ignore, n):
        found = self.world.contacts(origin[2], to[2], False)
        if not found:
            return False, None, (0.0, 0.0, 0.0)
        return True, found[0][0], found[0][1]

    def _run(self, world, to_z, method, radius=0.05):
        self.world = world
        world.casts = 0
        hit = _new_hit()
        ray = _ray((0.0, 0.0, 0.0), (0.0, 0.0, to_z))
        ray.radius = radius
        if method == "bullet":
            self.bullet["PopulateRaycastBullet"](ray, self.player, hit)
        else:
            self.rv["PopulateRaycastRVProxy"](ray, self.player, hit)
        return hit, world.casts

    def _random_world(self, rng):
        selfs, z = [], rng.choice((0.0, 0.0, rng.uniform(0.0, 0.05)))
        for obj in rng.sample(self.gear, rng.randint(1, 4)):
            length = rng.uniform(0.002, 1.2)
            selfs.append((obj, z, z + length))
            z = z + length + rng.choice((0.0, 0.0, rng.uniform(0.0, 0.3)))
        span = z + 1.0
        foreign = []
        for _ in range(rng.randint(0, 2)):
            thick = rng.uniform(0.0005, 0.010)
            at = rng.uniform(0.0, span)
            foreign.append((self.plate, at, at + thick))
        side = []
        if rng.random() < 0.3:
            at = rng.uniform(0.0, span)
            side.append((self.post, at, at + rng.uniform(0.01, 0.5), rng.uniform(0.0, 0.049)))
        world = ModelWorld(
            selfs, foreign, side,
            mode=rng.choice(("exit", "exit", "crawl", "origin")), crawl=rng.choice((0.001, 0.003, 0.02)),
            surface_at_origin=rng.random() < 0.2,
            stuck=(rng.choice(self.gear[1:]), rng.uniform(-0.01, 0.0)) if rng.random() < 0.15 else None,
            stuck_casts=rng.randint(1, 3), all_contacts=rng.random() < 0.3,
        )
        to_z = rng.choice((span, rng.uniform(0.005, span)))
        return world, to_z

    def test_never_ok_with_no_hit_when_a_foreign_obstacle_is_on_the_ray(self) -> None:
        import random

        rng = random.Random(6202)
        checked = 0
        for case in range(600):
            world, to_z = self._random_world(rng)
            blocked = any(s <= to_z for _, s, _e in world.foreign) or any(
                s - 0.05 <= to_z and lat < 0.05 for _, s, _e, lat in world.side)
            for method, radius in (("rvproxy", 0.05), ("rvproxy", 0.0), ("bullet", 0.0)):
                axial_blocked = any(s <= to_z for _, s, _e in world.foreign)
                must_block = axial_blocked or (blocked and method == "rvproxy" and radius > 0.0)
                hit, casts = self._run(world, to_z, method, radius)
                with self.subTest(case=case, method=method, radius=radius):
                    self.assertLessEqual(casts, _constants()["RAYCAST_SELF_SKIP_MAX"] + 1)
                    if hit.hit:
                        self.assertNotIn(hit.object_type.text, [g.type_name for g in self.gear])
                    if must_block:
                        checked += 1
                        self.assertTrue(hit.hit or hit.budget_exhausted,
                                        (world.selfs, world.foreign, world.side, world.mode, world.surface_at_origin, world.stuck, to_z))
                    if hit.budget_exhausted:
                        self.assertEqual(getattr(hit.object_type, "text", hit.object_type), "")
        self.assertGreater(checked, 300)

    def test_an_exact_engine_answers_the_nearest_foreign_obstacle(self) -> None:
        # No lying sweep, no side object: the hit, when there is one, is the
        # nearest foreign segment, and its distance lies within it.
        import random

        rng = random.Random(6203)
        for case in range(300):
            world, to_z = self._random_world(rng)
            world.stuck, world.side = None, []
            near = min((s for _, s, _e in world.foreign if s <= to_z), default=None)
            for method in ("rvproxy", "bullet"):
                hit, _ = self._run(world, to_z, method, 0.0)
                with self.subTest(case=case, method=method):
                    if near is None:
                        self.assertFalse(hit.hit)
                    elif hit.hit:
                        seg = min((f for f in world.foreign if f[1] <= to_z), key=lambda f: f[1])
                        self.assertGreaterEqual(hit.distance, seg[1] - 1e-9)
                        self.assertLessEqual(hit.distance, seg[2] + 1e-9)
                    else:
                        self.assertIs(hit.budget_exhausted, True)

    def test_auditor_p1_1_a_plate_between_millimetre_casts_is_the_hit(self) -> None:
        # 02:22 P1-1: casts at 0, 1, 3, 7, 15 mm hid a 7.5-7.9 mm plate. Now every
        # cast starts at the last contact: the plate is the hit, never the wall.
        for mode in ("crawl", "origin"):
            world = ModelWorld([(self.gear[1], 0.0, 0.05)], [(self.plate, 0.0075, 0.0079), (self.post, 6.0, 6.2)], mode=mode)
            for method in ("rvproxy", "bullet"):
                hit, _ = self._run(world, 10.0, method)
                with self.subTest(mode=mode, method=method):
                    self.assertTrue(hit.hit or hit.budget_exhausted)
                    if mode == "crawl":
                        self.assertEqual(hit.object_type.text, "Land_Plate")
                        self.assertAlmostEqual(hit.distance, 0.0075)
                    else:
                        # Every cast answers at its own origin: nothing is covered.
                        self.assertIs(hit.gap_unverified, True)

    def test_auditor_p1_2_a_10_mm_plate_anywhere_in_7_cm_of_gear_is_never_clear(self) -> None:
        # 02:22 P1-2: 200 of 280 positions of a 10 mm plate inside 7 cm of gear hid it.
        for k in range(280):
            at = 0.03 + k * 0.0003
            for mode in ("crawl", "exit", "origin"):
                world = ModelWorld([(self.gear[1], 0.05, 0.12)], [(self.plate, at, at + 0.010)], mode=mode, surface_at_origin=(k % 2 == 0))
                for method in ("rvproxy", "bullet"):
                    hit, _ = self._run(world, 6.0, method)
                    with self.subTest(at=at, mode=mode, method=method):
                        self.assertTrue(hit.hit or hit.budget_exhausted)
                        if hit.hit:
                            self.assertEqual(hit.object_type.text, "Land_Plate")

    def test_auditor_p1_3_the_tail_before_to_is_covered(self) -> None:
        # 02:22 P1-3: to=9 mm, self at 8.5 mm, plate at 8.7 mm; to=22 mm, self at
        # 21 mm, plate at 21.5 mm. Both ended clear with 1 cast.
        for to_z, self_at, plate_at in ((0.009, 0.0085, 0.0087), (0.022, 0.021, 0.0215)):
            for mode in ("crawl", "exit"):
                world = ModelWorld([(self.gear[1], self_at, 0.05)], [(self.plate, plate_at, plate_at + 0.0002)], mode=mode)
                for method in ("rvproxy", "bullet"):
                    hit, _ = self._run(world, to_z, method)
                    with self.subTest(to=to_z, mode=mode, method=method):
                        self.assertTrue(hit.hit)
                        self.assertEqual(hit.object_type.text, "Land_Plate")

    def test_auditor_p1_4_a_side_contact_behind_the_recast_origin_is_the_hit(self) -> None:
        # 02:22 P1-4: radius 0.05 beside a wall. The recast from the vest at 0.3 m
        # gets the wall at (0.04, 0, 0.28), behind its origin: it is the hit, by its
        # distance from from.
        wall = Thing("Land_Wall_Concrete", entity=False)

        def rv(params, results, engine_calls):
            if len(engine_calls) == 1:
                results.append(_hit_row(self.gear[1], (0.0, 0.0, 0.3)))
            else:
                results.append(_hit_row(wall, (0.04, 0.0, 0.28)))
            return True

        ns = _compile([self.player], rv_proxy=rv)
        hit = _new_hit()
        ns["PopulateRaycastRVProxy"](_ray((0.0, 0.0, 0.0), (0.0, 0.0, 10.0)), self.player, hit)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
        self.assertAlmostEqual(hit.distance, (0.04 ** 2 + 0.28 ** 2) ** 0.5)

        def bullet(origin, to, ignore, n):
            if n == 1:
                return True, self.gear[1], (0.0, 0.0, 0.3)
            return True, wall, (0.04, 0.0, 0.28)

        bns = _compile_bullet([self.player], bullet)
        hit = _new_hit()
        bns["PopulateRaycastBullet"](_ray((0.0, 0.0, 0.0), (0.0, 0.0, 10.0)), self.player, hit)
        self.assertEqual(hit.object_type.text, "Land_Wall_Concrete")
        self.assertAlmostEqual(hit.distance, (0.04 ** 2 + 0.28 ** 2) ** 0.5)

    def test_a_self_contact_right_at_the_origin_covers_nothing(self) -> None:
        # The class the Auditor named: the first cast from inside the head returns the
        # body at from itself, or a recast that starts on the rifle's face returns
        # that face again. Neither advances: unverified, no hit fields, never clear.
        for first_at in (0.0, 0.3):
            world = ModelWorld([(self.gear[3], first_at, 1.0)], [], surface_at_origin=True)
            for method in ("rvproxy", "bullet"):
                hit, casts = self._run(world, 10.0, method)
                with self.subTest(first_at=first_at, method=method):
                    self.assertFalse(hit.hit)
                    self.assertIs(hit.budget_exhausted, True)
                    self.assertIs(hit.gap_unverified, True)
                    self.assertEqual(casts, 1 if first_at == 0.0 else 2)


class CostTest(unittest.TestCase):
    """An armed observer on a clean line: what it costs, and when it is a block."""

    def setUp(self) -> None:
        self.inv = NoGapInvariantTest("test_a_self_contact_right_at_the_origin_covers_nothing")
        self.inv.setUp()
        g = self.inv.gear
        # Body 0-0.3, vest 0.3-0.35, rifle 0.4-1.4: the standard gear, a 1 m weapon.
        self.selfs = [(g[0], 0.0, 0.3), (g[1], 0.3, 0.35), (g[3], 0.4, 1.4)]

    def test_exit_face_clean_line_past_a_1_m_weapon_is_clear_in_a_few_casts(self) -> None:
        for all_contacts in (False, True):
            world = ModelWorld(self.selfs, [], mode="exit", all_contacts=all_contacts)
            for method in ("rvproxy", "bullet"):
                hit, casts = self.inv._run(world, 20.0, method)
                with self.subTest(all_contacts=all_contacts, method=method):
                    self.assertFalse(hit.hit)
                    self.assertIs(hit.budget_exhausted, False)
                    # Entry faces 0.3, 0.35, 0.4 and the exit 1.4: at most 5 casts.
                    self.assertLessEqual(casts, 5)

    def test_crawl_clean_line_is_a_block_not_a_false_clear(self) -> None:
        # Stated trade-off: an engine that crawls 1 mm per cast cannot cover a 1 m
        # weapon in 33 casts. RAW decides; until then this is a known false block.
        world = ModelWorld(self.selfs, [], mode="crawl", crawl=0.001)
        for method in ("rvproxy", "bullet"):
            hit, casts = self.inv._run(world, 20.0, method)
            with self.subTest(method=method):
                self.assertFalse(hit.hit)
                self.assertIs(hit.budget_exhausted, True)
                self.assertEqual(casts, _constants()["RAYCAST_SELF_SKIP_MAX"] + 1)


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
        # No step, hole or walk constant is left: a recast starts at a contact.
        constants = _constants()
        self.assertLessEqual(constants["RAYCAST_SELF_SKIP_MAX"], 32)
        self.assertGreaterEqual(constants["RAYCAST_SELF_SKIP_MAX"], 16)
        self.assertLessEqual(32 * (constants["RAYCAST_SELF_SKIP_MAX"] + 1), 1056)
        self.assertLessEqual(constants["RAYCAST_SELF_ADVANCE_M"], 0.0001)
        for gone in ("RAYCAST_SELF_STEP_M", "RAYCAST_SELF_STEP_MAX_M", "RAYCAST_SELF_HOLE_OK_M", "RAYCAST_SELF_WALK_MAX", "gap_hit"):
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

    def test_the_cones_read_an_exhausted_ray_as_blocked(self) -> None:
        self.assertEqual(SOURCE.count("row.ray_hit = hit.hit || hit.budget_exhausted;"), 2)
        self.assertNotIn("row.ray_hit = hit.hit;", SOURCE)
        messages = (addon_root() / "scripts" / "5_Mission" / "MCPMessages.c").read_text(encoding="utf-8")
        self.assertIn("bool budget_exhausted;", messages[messages.index("class MCPRaycastHit"):])

    def test_the_bullet_path_steps_past_self_hits_and_measures_from_the_original_from(self) -> None:
        body = method_body(SOURCE, SIG_BULLET)
        order = (
            "while (!settled)",
            "ok = DayZPhysics.RayCastBullet(origin, validation.to, collisionLayerMask, ignore, hitObject, hitPosition, hitNormal, hitFraction);",
            "if (ok && IsRaycastSelfHit(hitObject, ignore))",
            "ok = false;",
            "hit.budget_exhausted = true;",
            "originAlong = selfAlong;",
            "origin = validation.from + (axisDir * originAlong);",
            "settled = false;",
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

    def test_the_rv_proxy_recasts_from_just_past_an_excluded_contact(self) -> None:
        body = method_body(SOURCE, SIG_RV)
        self.assertIn("while (!settled)", body)
        self.assertIn("IsRaycastSelfHit(current.obj, ignore)", body)
        self.assertIn("IsRaycastSelfHit(current.parent, ignore)", body)
        self.assertIn("origin = validation.from + (axisDir * originAlong);", body)
        self.assertNotIn("origin = selfHit.pos", body)
        self.assertNotIn("along >= originAlong", body)
        self.assertNotIn("step", body)
        self.assertIn("FillRaycastRVHit(validation, answer, hit);", body)
        self.assertIn("hit.distance = vector.Distance(validation.from, rayHit.pos);", method_body(SOURCE, SIG_FILL))


if __name__ == "__main__":
    unittest.main()
