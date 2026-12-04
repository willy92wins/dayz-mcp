"""fb-20260915-143332-00bb + fb-20260915-104637-1004.

Host-safe: peer-gated teleport precheck and object_id teardown copy.
Does not import the Windows-only server stack. No DayZ, Diag,
AddonBuilder, or Steam.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from dayz_mcp.peer_liveness import client_peer_probeable, peer_is_live


TOOLS_DIR = Path(__file__).resolve().parents[1]
SERVER_PY = TOOLS_DIR / "dayz_mcp" / "server.py"
BRIDGE_READINESS_PY = TOOLS_DIR / "dayz_mcp" / "bridge_readiness.py"


def _python_def(source: str, signature: str, stop: str) -> str:
    start = source.index(signature)
    end = source.index(stop, start)
    return source[start:end]


class ClientPeerProbeablePredicateTest(unittest.TestCase):
    def test_missing_and_unread_are_not_probeable(self) -> None:
        self.assertFalse(client_peer_probeable(None))
        self.assertFalse(client_peer_probeable({}))
        self.assertFalse(client_peer_probeable({"client_peer": {}}))
        self.assertFalse(
            client_peer_probeable({"client_peer": {"last_poll_age_s": None}})
        )
        self.assertFalse(peer_is_live(None))
        self.assertFalse(peer_is_live({"last_poll_age_s": None}))

    def test_stale_or_unbound_client_is_not_probeable(self) -> None:
        self.assertFalse(
            client_peer_probeable({"client_peer": {"last_poll_age_s": 20.0}})
        )
        self.assertFalse(
            client_peer_probeable(
                {"client_peer": {"binding_state": "LEGACY_UNBOUND", "last_poll_age_s": 0.1}}
            )
        )
        self.assertFalse(
            client_peer_probeable(
                {
                    "client_peer": {
                        "binding_state": "BOUND",
                        "bound_last_poll_age_s": None,
                        "last_poll_age_s": 0.1,
                    }
                }
            )
        )

    def test_probing_client_is_probeable(self) -> None:
        self.assertTrue(
            client_peer_probeable({"client_peer": {"last_poll_age_s": 0.1}})
        )
        self.assertTrue(
            client_peer_probeable(
                {
                    "client_peer": {
                        "binding_state": "BOUND",
                        "bound_last_poll_age_s": 0.2,
                    }
                }
            )
        )
        self.assertTrue(peer_is_live({"last_poll_age_s": 0.1}))


class Fb00bbSourceContractTest(unittest.TestCase):
    def test_teleport_gates_telemetry_on_probeable_client(self) -> None:
        source = SERVER_PY.read_text(encoding="utf-8")
        body = _python_def(
            source, "async def player_teleport(", "async def object_anim("
        )
        self.assertIn("if await _runtime_client_peer_probeable(runtime):", body)
        self.assertLess(
            body.index("if await _runtime_client_peer_probeable(runtime):"),
            body.index('"vehicle_telemetry"'),
        )
        self.assertLess(
            body.index('"vehicle_telemetry"'),
            body.index("occupant_client_seated(telemetry)"),
        )
        # The helper the teleport calls lives in bridge_readiness.py since the
        # server.py split (71fc), so its predicate import is checked there, and
        # RuntimeClientPeerProbeableTest runs it.
        readiness = BRIDGE_READINESS_PY.read_text(encoding="utf-8")
        self.assertIn("from dayz_mcp.peer_liveness import", readiness)
        self.assertIn("client_peer_probeable as _client_peer_probeable", readiness)

    def test_runtime_helper_fails_open_on_status_error(self) -> None:
        source = BRIDGE_READINESS_PY.read_text(encoding="utf-8")
        body = _python_def(
            source,
            "async def _runtime_client_peer_probeable(",
            "def compute_bridge_ready(",
        )
        self.assertIn("except Exception:", body)
        self.assertIn("return False", body)
        self.assertIn("bridge_status_payload", body)


class RuntimeClientPeerProbeableTest(unittest.TestCase):
    """Runs the helper itself, so a wrong predicate behind it goes red.

    bridge_readiness imports only the standard library and pure dayz_mcp
    modules, so this stays host-safe.
    """

    @staticmethod
    def _probeable(status_or_error: object) -> bool:
        import asyncio

        from dayz_mcp.bridge_readiness import _runtime_client_peer_probeable

        class _Runtime:
            async def bridge_status_payload(self) -> object:
                if isinstance(status_or_error, BaseException):
                    raise status_or_error
                return status_or_error

        return asyncio.run(_runtime_client_peer_probeable(_Runtime()))

    def test_probing_client_is_probeable(self) -> None:
        self.assertTrue(self._probeable({"client_peer": {"last_poll_age_s": 0.1}}))
        self.assertTrue(
            self._probeable(
                {"client_peer": {"binding_state": "BOUND", "bound_last_poll_age_s": 0.2}}
            )
        )

    def test_absent_stale_or_unbound_client_is_not_probeable(self) -> None:
        self.assertFalse(self._probeable({}))
        self.assertFalse(self._probeable({"client_peer": {"last_poll_age_s": 20.0}}))
        self.assertFalse(
            self._probeable(
                {"client_peer": {"binding_state": "LEGACY_UNBOUND", "last_poll_age_s": 0.1}}
            )
        )

    def test_status_error_is_not_probeable(self) -> None:
        self.assertFalse(self._probeable(RuntimeError("bridge_status failed")))


class Fb1004TeardownCopyTest(unittest.TestCase):
    def test_1004_three_tools_warn_object_id_does_not_survive(self) -> None:
        source = SERVER_PY.read_text(encoding="utf-8")
        delete_desc = source[
            source.index("Delete an object ")
            : source.index("async def object_delete(")
        ]
        teleport_desc = source[
            source.rindex("Teleport a ", 0, source.index("async def player_teleport("))
            : source.index("async def player_teleport(")
        ]
        get_in_desc = source[
            source.index("authority='client' seats the connected client")
            : source.index("async def vehicle_enter(")
        ]
        for name, description in (
            ("object_delete", delete_desc),
            ("player_teleport", teleport_desc),
            ("vehicle_enter(authority='client')", get_in_desc),
        ):
            with self.subTest(tool=name):
                self.assertIn("does not survive the", description)
                self.assertIn("needs care", description)
        self.assertIn("no pos+type delete", delete_desc)
        self.assertIn("object_delete", teleport_desc)
        self.assertIn("object_delete", get_in_desc)

    def test_1004_object_delete_keeps_id_only_api_with_302_seat_guard(self) -> None:
        source = SERVER_PY.read_text(encoding="utf-8")
        body = _python_def(
            source, "async def object_delete(", "async def object_resolve("
        )
        self.assertIn("object_id", body)
        self.assertNotIn("expected_type", body)
        self.assertNotIn("pos:", body)
        # #302 supersedes the historical no-seat-precheck contract. The
        # behavioral refusal and normal forwarding are covered by its tests.
        # #312 moved the guard into a helper that the scene path also calls.
        self.assertIn("_client_seat_refusal(", body)
        guard = _python_def(
            source, "async def _client_seat_refusal(", "async def object_delete("
        )
        self.assertIn("vehicle_client_seated", guard)
        self.assertNotIn("async def object_resolve(", body)


if __name__ == "__main__":
    unittest.main()
