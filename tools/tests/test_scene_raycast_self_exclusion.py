"""scene_raycast leaves the player it starts in (RP's A1 8bad8055 finding).

A ray from the head used to hit the caller's own body at 0.004 m: the default
ignore was empty, and even ignore="player" skipped one object (the first player
the server listed) and still hit what that player wears, carries or holds.

The fix, in the Enforce source:
- ResolveRaycastIgnore names the player whose chest is nearest to the ray's
  origin: always for ignore="player", and for an empty ignore only when the
  origin is inside that body (RAYCAST_SELF_ORIGIN_MAX_M);
- IsRaycastSelfHit is true for that player and for anything whose hierarchy
  root player it is (worn, in the inventory, in the hands);
- PopulateRaycastRVProxy picks the nearest hit that is not self; the bullet
  path steps past each self hit and goes on.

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

SOURCE = (addon_root() / "scripts" / "5_Mission" / "MCPBridge.c").read_text(encoding="utf-8")

SIG_DISPATCH = "protected bool DispatchSceneRaycast(MCPCommand command, MCPResult result)"
SIG_RESOLVE = "protected Object ResolveRaycastIgnore(MCPArgs args, vector origin)"
SIG_SELF = "protected bool IsRaycastSelfHit(Object obj, Object owner)"
SIG_RV = "protected void PopulateRaycastRVProxy(MCPRaycastValidation validation, Object ignore, MCPRaycastHit hit)"
SIG_BULLET = "protected void PopulateRaycastBullet(MCPRaycastValidation validation, Object ignore, MCPRaycastHit hit)"

CLASS_TYPES = ("array", "Object", "Man", "EntityAI", "RaycastRVResult", "RaycastRVParams")
_FLOAT_CONST = re.compile(r"protected const float (\w+) = ([-0-9.]+);")
_INT_CONST = re.compile(r"protected const int (\w+) = (-?\d+);")


class V(tuple):
    """A world position: what `+` of two positions gives, componentwise."""

    def __add__(self, other: object) -> "V":
        return V(a + b for a, b in zip(self, other))  # type: ignore[arg-type]


def _constants() -> dict[str, float]:
    found: dict[str, float] = {name: float(value) for name, value in _FLOAT_CONST.findall(SOURCE)}
    found.update({name: int(value) for name, value in _INT_CONST.findall(SOURCE)})
    return found


class Thing:
    """An Object. entity=True makes it an EntityAI, whose root player is `root`."""

    def __init__(self, type_name: str, entity: bool = True, root: object = None) -> None:
        self.type_name = type_name
        self.entity = entity
        self.root = root
        self.pos = V((0.0, 0.0, 0.0))

    def GetType(self) -> EnforceString:
        return EnforceString.of(self.type_name)

    def ClassName(self) -> EnforceString:
        return EnforceString.of("Class_" + self.type_name)

    def GetHierarchyRootPlayer(self) -> object:
        return self.root

    def GetPosition(self) -> V:
        return self.pos

    def __repr__(self) -> str:
        return f"<{self.type_name}>"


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


def _namespace(players: list[Thing], rows: list[SimpleNamespace] | None = None) -> dict[str, object]:
    constants = _constants()
    game = SimpleNamespace(GetPlayers=lambda out: out.extend(players))
    engine_calls: list[object] = []

    def raycast_rv_proxy(params: object, results: list) -> bool:
        engine_calls.append(params)
        results.extend(rows or [])
        return bool(rows)

    def cast_entity(obj: Thing | None) -> Thing | None:
        return obj if obj is not None and obj.entity else None

    def vector_to_array(source: V, target: list) -> None:
        target[:] = list(source)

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
        "array": EnforceArray,
        "RaycastRVParams": lambda *args: SimpleNamespace(args=args, type=None),
        "DayZPhysics": SimpleNamespace(RaycastRVProxy=raycast_rv_proxy),
        "VectorToArray": vector_to_array,
        "m_Players": EnforceArray(),
        "engine_calls": engine_calls,
    }
    return namespace


def _compile(players: list[Thing], rows: list[SimpleNamespace] | None = None) -> dict[str, object]:
    namespace = _namespace(players, rows)
    translate(SOURCE, SIG_SELF, namespace, class_types=CLASS_TYPES)
    translate(SOURCE, SIG_RESOLVE, namespace, class_types=CLASS_TYPES, members=("m_Players",))
    # `from` is a Python keyword, which the translation refuses as an attribute: the
    # fake validation calls it `start`. Nothing else in the body changes.
    translate(SOURCE.replace("validation.from", "validation.start"), SIG_RV, namespace, class_types=CLASS_TYPES)
    return namespace


def _ray(frm: tuple[float, float, float], to: tuple[float, float, float]) -> SimpleNamespace:
    validation = SimpleNamespace(radius=0.05, intersect_type=0, ok=True)
    validation.start = V(frm)
    validation.to = V(to)
    return validation


def _args(ignore: str) -> SimpleNamespace:
    return SimpleNamespace(ignore=EnforceString.of(ignore))


class SelfHitTest(unittest.TestCase):
    """IsRaycastSelfHit: the player and everything on it."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan")
        self.other = Thing("SurvivorF_Linda")
        self.namespace = _compile([self.player, self.other])
        self.is_self = self.namespace["IsRaycastSelfHit"]

    def test_the_player_itself_is_self(self) -> None:
        self.assertTrue(self.is_self(self.player, self.player))

    def test_what_the_player_wears_carries_or_holds_is_self(self) -> None:
        for name in ("M4A1", "Mag_STANAG_30Rnd", "Jeans_Blue"):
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
    """ResolveRaycastIgnore: which player a ray belongs to."""

    def setUp(self) -> None:
        self.a = Thing("SurvivorM_Hassan")
        self.a.pos = V((4949.0, 9.5, 2450.0))
        self.b = Thing("SurvivorF_Linda")
        self.b.pos = V((4960.0, 9.5, 2450.0))
        self.namespace = _compile([self.b, self.a])  # the first listed player is not the caller
        self.resolve = self.namespace["ResolveRaycastIgnore"]

    def _resolve(self, ignore: str, frm: tuple[float, float, float]) -> object:
        self.namespace["m_Players"].clear()
        return self.resolve(_args(ignore), EnforceVector(frm))

    def test_a_ray_from_the_head_ignores_the_caller_by_default(self) -> None:
        # A1 8bad8055: from the head (1.65 m above the feet), nothing in ignore.
        self.assertIs(self._resolve("", (4949.08, 11.15, 2450.18)), self.a)

    def test_the_caller_is_the_nearest_player_not_the_first_listed(self) -> None:
        self.assertIs(self._resolve("player", (4949.08, 11.15, 2450.18)), self.a)
        self.assertIs(self._resolve("player", (4960.0, 11.0, 2450.0)), self.b)

    def test_a_ray_that_starts_away_from_every_player_ignores_none_by_default(self) -> None:
        self.assertIsNone(self._resolve("", (4955.0, 9.5, 2455.0)))

    def test_ignore_player_names_the_nearest_player_at_any_distance(self) -> None:
        self.assertIs(self._resolve("player", (4000.0, 20.0, 2000.0)), self.a)

    def test_no_player_no_ignore(self) -> None:
        self.namespace["m_Players"].clear()
        namespace = _compile([])
        self.assertIsNone(namespace["ResolveRaycastIgnore"](_args("player"), EnforceVector((1.0, 2.0, 3.0))))


class RVProxyFirstNonSelfHitTest(unittest.TestCase):
    """PopulateRaycastRVProxy: the first hit that is not the player."""

    def setUp(self) -> None:
        self.player = Thing("SurvivorM_Hassan")
        self.rifle = Thing("M4A1", root=self.player)
        self.hangar = Thing("Land_Airfield_Small_Hangar", entity=False)
        self.crate = Thing("Land_Container_1Bo", entity=False)

    def _populate(self, rows: list[SimpleNamespace], ignore: object, frm=(0.0, 0.0, 0.0), to=(0.0, 0.0, 10.0)) -> SimpleNamespace:
        namespace = _compile([self.player], rows)
        hit = SimpleNamespace(
            hit=None, method="", pos=[], normal=[], distance=0.0, object_type="", object_class="",
            parent_type="", component=0, hier_level=0, surface_name="", surface_type="", entry=0, exit=0,
        )
        namespace["PopulateRaycastRVProxy"](_ray(frm, to), ignore, hit)
        return hit

    def test_the_players_body_at_0_004_m_is_skipped_for_the_first_hit_behind_it(self) -> None:
        rows = [
            _hit_row(self.player, (0.0, 0.0, 0.004)),
            _hit_row(self.hangar, (0.0, 0.0, 14.8)),
        ]
        hit = self._populate(rows, self.player)
        self.assertTrue(hit.hit)
        self.assertEqual(hit.object_type.text, "Land_Airfield_Small_Hangar")
        self.assertAlmostEqual(hit.distance, 14.8)

    def test_what_the_player_holds_is_skipped_too_whatever_the_hit_order(self) -> None:
        rows = [
            _hit_row(self.hangar, (0.0, 0.0, 14.8)),
            _hit_row(self.rifle, (0.0, 0.0, 0.3)),
            _hit_row(self.player, (0.0, 0.0, 0.004)),
            _hit_row(self.crate, (0.0, 0.0, 2.5)),
        ]
        hit = self._populate(rows, self.player)
        self.assertEqual(hit.object_type.text, "Land_Container_1Bo")
        self.assertAlmostEqual(hit.distance, 2.5)

    def test_a_child_hit_through_its_player_parent_is_skipped(self) -> None:
        proxy = Thing("Magazine_Proxy", entity=False)
        rows = [_hit_row(proxy, (0.0, 0.0, 0.2), level=1, parent=self.player), _hit_row(self.crate, (0.0, 0.0, 2.5))]
        self.assertEqual(self._populate(rows, self.player).object_type.text, "Land_Container_1Bo")

    def test_only_self_hits_is_no_hit(self) -> None:
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(self.rifle, (0.0, 0.0, 0.3))]
        self.assertFalse(self._populate(rows, self.player).hit)

    def test_without_a_self_every_hit_counts(self) -> None:
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(self.hangar, (0.0, 0.0, 14.8))]
        hit = self._populate(rows, None)
        self.assertEqual(hit.object_type.text, "SurvivorM_Hassan")

    def test_another_player_in_the_way_is_still_a_hit(self) -> None:
        other = Thing("SurvivorF_Linda")
        rows = [_hit_row(self.player, (0.0, 0.0, 0.004)), _hit_row(other, (0.0, 0.0, 6.0))]
        self.assertEqual(self._populate(rows, self.player).object_type.text, "SurvivorF_Linda")


class SourceShapeTest(unittest.TestCase):
    """What the translation does not run: dispatch and the bullet path."""

    def test_dispatch_resolves_the_ignore_from_the_ray_origin(self) -> None:
        body = method_body(SOURCE, SIG_DISPATCH)
        self.assertIn("Object ignore = ResolveRaycastIgnore(command.args, validation.from);", body)
        self.assertEqual(SOURCE.count("ResolveRaycastIgnore("), 2)  # the call and the definition

    def test_the_default_ray_ignores_only_a_player_it_starts_in(self) -> None:
        constants = _constants()
        self.assertEqual(constants["RAYCAST_SELF_ORIGIN_MAX_M"], 1.5)
        # The head of a standing player is 1.6-1.8 m above its feet: its chest must be nearer.
        self.assertLess(1.8 - constants["RAYCAST_SELF_CHEST_M"], constants["RAYCAST_SELF_ORIGIN_MAX_M"])

    def test_the_bullet_path_steps_past_self_hits_and_gives_up(self) -> None:
        body = method_body(SOURCE, SIG_BULLET)
        order = (
            "while (!settled)",
            "ok = DayZPhysics.RayCastBullet(origin, validation.to, collisionLayerMask, ignore, hitObject, hitPosition, hitNormal, hitFraction);",
            "if (ok && IsRaycastSelfHit(hitObject, ignore))",
            "skipped = skipped + 1;",
            "ok = false;",
            "if (skipped <= RAYCAST_SELF_SKIP_MAX && totalLength > 0.0)",
            "origin = hitPosition + ((validation.to - validation.from) * (RAYCAST_SELF_STEP_M / totalLength));",
            "if (vector.Distance(validation.from, origin) < totalLength)",
            "settled = false;",
            "hit.hit = ok;",
        )
        position = 0
        for needle in order:
            found = body.find(needle, position)
            self.assertNotEqual(found, -1, needle)
            position = found
        # The first hit keeps its engine fraction; a stepped one is measured from the original start.
        self.assertIn("hit.distance = hitFraction * vector.Distance(validation.from, validation.to);", body)
        self.assertIn("hit.distance = vector.Distance(validation.from, hitPosition);", body)

    def test_the_rv_proxy_filter_checks_the_object_and_its_player_parent(self) -> None:
        body = method_body(SOURCE, SIG_RV)
        self.assertIn(
            "if (current && !IsRaycastSelfHit(current.obj, ignore) && !(current.hierLevel > 0 && IsRaycastSelfHit(current.parent, ignore)))",
            body,
        )


if __name__ == "__main__":
    unittest.main()
