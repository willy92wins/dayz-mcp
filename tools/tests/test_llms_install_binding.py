"""Offline proof of llms-install.md's v1.6 bridge-binding behaviour.

In v1.6 ``dayz-mcp setup --json`` writes ``url``, ``key`` and ``pollHz`` into
each ``dayz_mcp.json``, with no ``instance`` field. Both in-game bridges add
``inst=`` to their polls only when the profile has a non-empty ``instance``, so
a hand-started server and client poll without an instance and stay
``LEGACY_UNBOUND``. The only v1.6 writer of ``instance`` is
``ServerState.prepare`` during a ``dayz_test_run`` lifecycle launch, whose
prepared/confirmed pair reaches ``ready: true``.

These tests are offline. They reproduce the reviewer's repro (one poll per role
at bridge version 13 and DayZ 1.30.164289) against the setup profile and against
the lifecycle-prepared profile.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import install_mcp
from dayz_mcp import loopback
from dayz_mcp.bridge_readiness import compute_bridge_ready
from dayz_mcp.core import EXPECTED_BRIDGE_VERSION, version_state_for
from dayz_mcp.process_lifecycle import ProcessRecord
from tests import fence_helpers

REPO = Path(__file__).resolve().parents[2]
BRIDGE_GAME_VERSION = f"{EXPECTED_BRIDGE_VERSION}~1.30.164289"
HASH_A = "a" * 64
HASH_B = "b" * 64


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _write_setup_profiles(
    root: Path, key: str, port: int = 8765
) -> tuple[Path, Path, dict[str, object]]:
    server = root / "server"
    client = root / "client"
    payload = install_mcp.config_payload(port, key)
    for directory in (server, client):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "dayz_mcp.json").write_text(payload + "\n", encoding="ascii")
    return server, client, json.loads(payload)


def _record(pid: int, creation_time_utc: str, role: str) -> ProcessRecord:
    return ProcessRecord(
        pid,
        creation_time_utc,
        HASH_A,
        HASH_B,
        role,
        identity_scheme="psutil-argv-v2",
    )


def _ready_status(state: loopback.ServerState) -> dict[str, object]:
    snapshot = state.status_snapshot()
    return {
        "server_peer": {**snapshot["peers"]["server"], "version_state": "ok"},
        "client_peer": {**snapshot["peers"]["client"], "version_state": "ok"},
    }


class LlmsInstallBridgeBindingTest(unittest.TestCase):
    def test_setup_profile_has_no_instance_and_hand_start_is_legacy_unbound(self) -> None:
        key = "test-key"
        with TemporaryDirectory() as raw:
            server_dir, client_dir, payload = _write_setup_profiles(Path(raw), key)
            server_doc = json.loads(
                (server_dir / "dayz_mcp.json").read_text(encoding="ascii")
            )
            client_doc = json.loads(
                (client_dir / "dayz_mcp.json").read_text(encoding="ascii")
            )
        self.assertEqual(set(payload), {"url", "key", "pollHz"})
        self.assertNotIn("instance", payload)
        self.assertEqual(server_doc, payload)
        self.assertEqual(client_doc, payload)

        version_state, _detail = version_state_for(
            BRIDGE_GAME_VERSION,
            require_version=True,
            expected_game_version=None,
        )
        self.assertEqual(version_state, "ok")

        state = loopback.ServerState(key, time_fn=FakeClock())
        for peer in ("server", "client"):
            status, poll = state.record_poll(peer, BRIDGE_GAME_VERSION)
            self.assertEqual(status, 200, poll)
            self.assertEqual(poll.get("bind"), "LEGACY_UNBOUND")
        snapshot = state.status_snapshot()
        for peer in ("server", "client"):
            self.assertEqual(
                snapshot["peers"][peer]["binding_state"], "LEGACY_UNBOUND"
            )
        self.assertEqual(
            compute_bridge_ready(_ready_status(state)),
            {"ready": False, "reason": "legacy_unbound"},
        )
        status, payload_body = state.enqueue_command(
            "player_teleport", {"uid": "player-1", "pos": [1.0, 2.0, 3.0]}
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload_body.get("error"), "legacy_unbound")

    def test_lifecycle_prepared_profile_polls_as_bound_and_reaches_ready(self) -> None:
        key = "test-key"
        port = 8765
        state = loopback.ServerState(key, config_port=port, time_fn=FakeClock())
        with TemporaryDirectory() as raw:
            server_dir, client_dir, payload = _write_setup_profiles(
                Path(raw), key, port
            )
            self.assertNotIn("instance", payload)
            server_instance = state.prepare("run-1", "server", str(server_dir))
            client_instance = state.prepare("run-1", "client", str(client_dir))
            for directory, instance in (
                (server_dir, server_instance),
                (client_dir, client_instance),
            ):
                document = json.loads(
                    (directory / "dayz_mcp.json").read_text(encoding="utf-8")
                )
                self.assertEqual(document.get("instance"), instance)
                self.assertEqual(document.get("url"), f"http://127.0.0.1:{port}/")
                self.assertEqual(document.get("key"), key)
                self.assertEqual(document.get("pollHz"), 5)

            server_ctime = "2026-08-18T00:00:01.000000Z"
            client_ctime = "2026-08-18T00:00:02.000000Z"
            server_pid = 41001
            client_pid = 41002
            state.confirm(
                server_instance, _record(server_pid, server_ctime, "server")
            )
            state.confirm(
                client_instance, _record(client_pid, client_ctime, "client")
            )
            server_query = fence_helpers.poll_census_query("server")
            client_query = fence_helpers.poll_census_query("client")
            for peer, instance, pid, ctime, query in (
                ("server", server_instance, server_pid, server_ctime, server_query),
                ("client", client_instance, client_pid, client_ctime, client_query),
            ):
                status, poll = state.record_poll(
                    peer,
                    BRIDGE_GAME_VERSION,
                    instance=instance,
                    source_pid=pid,
                    source_creation_time=ctime,
                    caps=query.get("caps"),
                    ach=query.get("ach"),
                )
                self.assertEqual(status, 200, poll)
                self.assertEqual(poll.get("bind"), "BOUND")

        snapshot = state.status_snapshot()
        for peer in ("server", "client"):
            self.assertEqual(snapshot["peers"][peer]["binding_state"], "BOUND")
            self.assertIsNotNone(
                snapshot["peers"][peer]["bound_last_poll_age_s"]
            )
        self.assertEqual(
            compute_bridge_ready(_ready_status(state)),
            {"ready": True, "reason": "ready"},
        )

    def test_guide_documents_the_v16_limitation(self) -> None:
        guide = (REPO / "llms-install.md").read_text(encoding="utf-8")
        self.assertIn("## Limitation in v1.6", guide)
        self.assertIn("legacy_unbound", guide)
        self.assertIn("instance", guide)
        self.assertIn("dayz_test_run", guide)
        self.assertIn("clone path", guide)


if __name__ == "__main__":
    unittest.main()
