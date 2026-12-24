"""#519 P1-B: a scene_raycast that excludes a player by uid is admitted like a new verb.

An older PBO (main's, and the first #519 builds, which announce ach
49cc1290c4293fcb) reads ignore="player" without uid: it excludes the first
player it finds, or answers ok for a uid that is not connected, also in the
player_teleport clearance probe. Only the arg-contract hash tells it from this
bridge, so scene_raycast joins SERVER_ARG_CONTRACT with uid and the daemon
demands the current ach for ignore="player", when the command is queued and
when it is delivered. ignore="" excludes no one on either bridge and stays
compatible.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import loopback, server
from dayz_mcp.bridge_readiness import EXPECTED_SERVER_ARG_CONTRACT_HASH, SERVER_ARG_CONTRACT
from dayz_mcp.core import EXPECTED_BRIDGE_VERSION
from tests._addon_paths import addon_root
from tests.fence_helpers import INST_SERVER, PID_SERVER, bound_queue
from tests._tiers import slow_test

# What the PBOs before this fix announce (main 70672814, #519 E5118502).
OLDER_PBO_ARG_CONTRACT_HASH = "49cc1290c4293fcb"
RAY = {
    "from": [10.0, 40.0, 20.0],
    "to": [10.0, 5.0, 20.0],
    "method": "rvproxy",
    "radius": 0.05,
    "intersect": "geom",
}
EXCLUDE = {**RAY, "ignore": "player", "uid": "76561198000000001"}
NO_ONE = {**RAY, "ignore": ""}
NO_ONE_WITH_UID = {**RAY, "ignore": "", "uid": "76561198000000001"}


def _bound_state() -> loopback.ServerState:
    state = loopback.ServerState(key="k")  # type: ignore[arg-type]
    state.daemon_generation = "gen-519"
    state.install_bound_peer(
        instance=INST_SERVER, role="server", pid=PID_SERVER, run_id="519-run"
    )
    return state


def _commands() -> list[str]:
    return sorted(server._BRIDGE_COMMAND_TOOLS["server"])


def _announce(state: loopback.ServerState, ach: str | None) -> None:
    state._peer_caps["server"] = {
        "generation": state.daemon_generation,
        "commands": _commands(),
        "reason": "ok",
        "arg_contract_hash": ach,
        "announced_at": state._now(),
        "instance": INST_SERVER,
    }


def _poll(state: loopback.ServerState, ach: str):
    return state.record_poll(
        "server",
        f"{EXPECTED_BRIDGE_VERSION}~1.30.0",
        instance=INST_SERVER,
        source_pid=PID_SERVER,
        caps=",".join(_commands()),
        ach=ach,
    )


class SceneRaycastUidAdmissionTest(unittest.TestCase):
    def test_the_contract_names_scene_raycast_with_uid_and_moves_the_hash(self) -> None:
        self.assertEqual(
            SERVER_ARG_CONTRACT["scene_raycast"],
            ("from", "ignore", "intersect", "method", "radius", "to", "uid"),
        )
        self.assertNotEqual(EXPECTED_SERVER_ARG_CONTRACT_HASH, OLDER_PBO_ARG_CONTRACT_HASH)
        bridge = (addon_root() / "scripts" / "5_Mission" / "MCPBridge.c").read_text(encoding="utf-8")
        self.assertIn(f'SERVER_ARG_CONTRACT_HASH = "{EXPECTED_SERVER_ARG_CONTRACT_HASH}"', bridge)
        self.assertNotIn(f'SERVER_ARG_CONTRACT_HASH = "{OLDER_PBO_ARG_CONTRACT_HASH}"', bridge)

    def test_the_predicate_names_ignore_player_only(self) -> None:
        self.assertTrue(loopback._requires_capability_admission("scene_raycast", EXCLUDE))
        self.assertFalse(loopback._requires_capability_admission("scene_raycast", NO_ONE))
        self.assertFalse(loopback._requires_capability_admission("scene_raycast", NO_ONE_WITH_UID))
        self.assertFalse(loopback._requires_capability_admission("scene_raycast", None))

    def test_new_python_old_pbo_uid_is_refused_at_enqueue(self) -> None:
        for ach in (OLDER_PBO_ARG_CONTRACT_HASH, None):
            with self.subTest(ach=ach):
                state = _bound_state()
                _announce(state, ach)
                status, body = state.enqueue_command("scene_raycast", dict(EXCLUDE), peer="server")
                self.assertEqual(status, 409, body)
                self.assertEqual(body["error"], "arg_contract_mismatch")
                self.assertEqual(bound_queue(state, "server"), [])

    def test_no_census_is_refused_too(self) -> None:
        state = _bound_state()
        status, body = state.enqueue_command("scene_raycast", dict(EXCLUDE), peer="server")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "bridge_capability_missing")

    def test_the_current_hash_admits_the_exclusion(self) -> None:
        state = _bound_state()
        _announce(state, EXPECTED_SERVER_ARG_CONTRACT_HASH)
        status, body = state.enqueue_command("scene_raycast", dict(EXCLUDE), peer="server")
        self.assertEqual(status, 200, body)
        status, polled = _poll(state, EXPECTED_SERVER_ARG_CONTRACT_HASH)
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in polled["commands"]], [body["id"]])

    def test_an_empty_ignore_stays_compatible_with_an_older_pbo(self) -> None:
        state = _bound_state()
        _announce(state, OLDER_PBO_ARG_CONTRACT_HASH)
        status, body = state.enqueue_command("scene_raycast", dict(NO_ONE), peer="server")
        self.assertEqual(status, 200, body)
        status, polled = _poll(state, OLDER_PBO_ARG_CONTRACT_HASH)
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in polled["commands"]], [body["id"]])

    def test_delivery_to_an_older_pbo_drops_the_exclusion(self) -> None:
        state = _bound_state()
        _announce(state, EXPECTED_SERVER_ARG_CONTRACT_HASH)
        status, excl = state.enqueue_command("scene_raycast", dict(EXCLUDE), peer="server")
        self.assertEqual(status, 200, excl)
        status, plain = state.enqueue_command("scene_raycast", dict(NO_ONE), peer="server")
        self.assertEqual(status, 200, plain)
        status, polled = _poll(state, OLDER_PBO_ARG_CONTRACT_HASH)
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in polled["commands"]], [plain["id"]])
        self.assertEqual(state.take_result(excl["id"])["error"], "arg_contract_mismatch")


class BlankUidTest(unittest.TestCase):
    """P2-3: a whitespace-only uid is bad_args in the daemon schema too."""

    def test_the_schema_refuses_a_blank_uid_with_either_ignore(self) -> None:
        for ignore in ("", "player"):
            for uid in (" ", "\t", "   "):
                with self.subTest(ignore=ignore, uid=uid):
                    ok, error = loopback.validate_command_args(
                        "scene_raycast", {**RAY, "ignore": ignore, "uid": uid}
                    )
                    self.assertFalse(ok)
                    self.assertEqual(error, "bad_args")

    def test_the_bridge_refuses_a_blank_uid(self) -> None:
        from tests.enforce_subset_helpers import method_body

        bridge = (addon_root() / "scripts" / "5_Mission" / "MCPBridge.c").read_text(encoding="utf-8")
        body = method_body(bridge, "protected MCPRaycastValidation ValidateRaycastArgs(MCPArgs args)")
        self.assertIn("string uidTrimmed = args.uid.Trim();", body)
        self.assertIn('if (args.uid != "" && uidTrimmed == "")', body)


class SceneRaycastToolBlankUidTest(unittest.IsolatedAsyncioTestCase):
    async def _call(self, arguments: dict):
        from unittest.mock import AsyncMock, patch

        app, runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        with patch.object(runtime, "call_bridge", new=AsyncMock(return_value={"ok": True})) as call:
            try:
                await app.call_tool("scene_raycast", arguments)
            except Exception as exc:  # noqa: BLE001 - the ToolError text is the contract
                return call, str(exc)
        return call, None

    @slow_test
    async def test_a_blank_uid_is_refused_before_the_bridge_whatever_ignore_says(self) -> None:
        for ignore in ("", "player"):
            with self.subTest(ignore=ignore):
                call, error = await self._call(
                    {"from_pos": [0.0, 1.0, 0.0], "to": [0.0, 0.0, 0.0], "ignore": ignore, "uid": "  "}
                )
                call.assert_not_awaited()
                self.assertIsNotNone(error)
                self.assertIn("uid", error)

    @slow_test
    async def test_ignore_player_without_uid_says_how_to_migrate(self) -> None:
        call, error = await self._call(
            {"from_pos": [0.0, 1.0, 0.0], "to": [0.0, 0.0, 0.0], "ignore": "player"}
        )
        call.assert_not_awaited()
        self.assertIsNotNone(error)
        self.assertIn("migration", error)
        self.assertIn("query_all_players", error)
        self.assertIn("ignore=''", error)



class SceneRaycastSurfaceTextTest(unittest.IsolatedAsyncioTestCase):
    """Sol 6.2 P3: the argument order and what the descriptions promise."""

    async def asyncSetUp(self) -> None:
        app, _runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        self.tools = {tool.name: tool for tool in await app.list_tools()}

    async def test_uid_comes_last_so_the_positional_order_is_unchanged(self) -> None:
        # The schema publishes from_pos as `from` (moved to the end by the alias);
        # every other argument keeps the order it had before uid existed.
        names = [n for n in self.tools["scene_raycast"].inputSchema["properties"] if n not in ("from", "from_pos")]
        self.assertEqual(names, ["to", "method", "ignore", "radius", "intersect", "timeout_s", "uid"])

    @slow_test
    async def test_players_visibility_says_the_ray_excludes_the_players_gear(self) -> None:
        text = self.tools["players_visibility"].description
        self.assertNotIn("not checked", text)
        self.assertIn("wears, carries or holds", text)
        self.assertIn("raycast_budget_exhausted", text)

    @slow_test
    async def test_the_cones_say_an_exhausted_ray_is_ray_hit_without_hit_fields(self) -> None:
        for name in ("players_los_cone", "loot_los_cone"):
            with self.subTest(tool=name):
                text = self.tools[name].description
                self.assertIn("is a gap row too: gap_kind=ray_budget_exceeded, no", text.replace("\n", " "))
                self.assertIn("never a clear line", text)
                self.assertNotIn("ray_hit is also true", text)

    @slow_test
    async def test_scene_raycast_tells_the_two_budgets_apart(self) -> None:
        text = self.tools["scene_raycast"].description
        self.assertIn("it is not the cones' gap_kind=ray_budget_exceeded", text)
        self.assertNotIn("raycast.gap_hit", text)
        self.assertIn("never skipping a stretch", text)
        self.assertIn("never moving the origin", text)
        self.assertIn("raycast.gap_unverified", text)
        self.assertIn("at most 32 recasts", text)
        self.assertIn("one more cast of the axis with radius 0", text)
        self.assertIn("or answers a contact past them", text)
        self.assertIn("nor an object that contains from", text)
        self.assertIn("nor a foreign object just off the axis (within the radius)", text)
        self.assertIn("pos is the centre of the swept sphere at first contact", text)
        self.assertIn(
            "If recasts is 0 there was a single cast, the sweep, so the "
            "sweep-centre offset applies",
            text,
        )
        self.assertIn("off the axis inside the starting sphere is not covered", text)
        self.assertIn("a second one on the ray is gap_unverified", text)

if __name__ == "__main__":
    unittest.main()
