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
- PopulateRaycastRVProxy takes the nearest non-self hit, and if the engine
  returns only the excluded contact, recasts from just past it;
- the bullet path steps RAYCAST_SELF_STEP_M (1 mm) past each self hit, up to
  RAYCAST_SELF_SKIP_MAX times, and every reported distance is from the
  original from, so a surface 1 cm past gear is not skipped.

Three bridge methods run here, translated line by line from their own text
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

CLASS_TYPES = ("array", "Object", "Man", "EntityAI", "RaycastRVResult", "RaycastRVParams")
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
    }
    return namespace


def _compile(players: list[Thing], rows: list[SimpleNamespace] | None = None, rv_proxy=None) -> dict[str, object]:
    namespace = _namespace(players, rows, rv_proxy=rv_proxy)
    translate(SOURCE, SIG_SELF, namespace, class_types=CLASS_TYPES)
    translate(SOURCE, SIG_RESOLVE, namespace, class_types=CLASS_TYPES)
    # `from` is a Python keyword, which the translation refuses as an attribute: the
    # fake validation calls it `start`. Nothing else in the body changes.
    translate(SOURCE.replace("validation.from", "validation.start"), SIG_RV, namespace, class_types=CLASS_TYPES)
    return namespace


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
        hit = SimpleNamespace(
            hit=None, method="", pos=[], normal=[], distance=0.0, object_type="", object_class="",
            parent_type="", component=0, hier_level=0, surface_name="", surface_type="", entry=0, exit=0,
        )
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

    def test_only_self_hits_is_no_hit(self) -> None:
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(self.rifle, (0.0, 0.0, 0.3))]
        hit, namespace = self._populate(rows, self.player)
        self.assertFalse(hit.hit)
        # Must not spin for SKIP_MAX on contacts already passed.
        self.assertLess(len(namespace["engine_calls"]), 8)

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

    def test_only_the_self_contact_is_recast_from_just_past_it(self) -> None:
        # P2-3: the engine returns only the excluded contact; a later cast sees the crate.
        def rv_proxy(params, results, engine_calls):
            origin = params.args[0]
            if origin[2] <= 0.004:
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
        self.assertGreater(second_origin[2], 0.004)
        self.assertLess(second_origin[2], 0.01)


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

    def test_the_bullet_step_is_small_enough_not_to_skip_a_surface_at_one_centimetre(self) -> None:
        # P2-2: a 2 cm step could jump a surface at 1 cm and yield hit=false.
        constants = _constants()
        self.assertEqual(constants["RAYCAST_SELF_STEP_M"], 0.001)
        self.assertLess(constants["RAYCAST_SELF_STEP_M"], 0.01)
        self.assertGreaterEqual(constants["RAYCAST_SELF_SKIP_MAX"], 256)
        self.assertGreaterEqual(
            constants["RAYCAST_SELF_STEP_M"] * constants["RAYCAST_SELF_SKIP_MAX"],
            0.25,
        )

    def test_the_bullet_path_steps_past_self_hits_and_measures_from_the_original_from(self) -> None:
        body = method_body(SOURCE, SIG_BULLET)
        order = (
            "while (!settled)",
            "ok = DayZPhysics.RayCastBullet(origin, validation.to, collisionLayerMask, ignore, hitObject, hitPosition, hitNormal, hitFraction);",
            "if (ok && IsRaycastSelfHit(hitObject, ignore))",
            "skipped = skipped + 1;",
            "ok = false;",
            "if (skipped <= RAYCAST_SELF_SKIP_MAX && totalLength > 0.0)",
            "origin = hitPosition + ((validation.to - validation.from).Normalized() * RAYCAST_SELF_STEP_M);",
            "if (vector.Distance(validation.from, origin) < totalLength)",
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

    def test_the_rv_proxy_recasts_from_just_past_an_excluded_contact(self) -> None:
        body = method_body(SOURCE, SIG_RV)
        self.assertIn("while (!settled)", body)
        self.assertIn("IsRaycastSelfHit(current.obj, ignore)", body)
        self.assertIn("IsRaycastSelfHit(current.parent, ignore)", body)
        self.assertIn(
            "origin = selfHit.pos + ((validation.to - validation.from).Normalized() * RAYCAST_SELF_STEP_M);",
            body,
        )
        self.assertIn("hit.distance = vector.Distance(validation.from, rayHit.pos);", body)


if __name__ == "__main__":
    unittest.main()
