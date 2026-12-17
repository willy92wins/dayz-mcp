"""1493: the idle warden does not loop on warning_failed with zero players.

When the bound server answers ``query_all_players`` successfully with an empty
list there is nobody inside to warn: the warden keeps the normal countdown,
re-queries once before closing, and only closes if the box is still empty and
the binding has not drifted. Every other query failure keeps the
``warning_failed`` retry, now publishing the concrete detail and retry time.

All cases reuse the fakes of ``tests/test_idle_warden.py``: no DayZ, daemon or
real process is started.
"""

from __future__ import annotations

import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp.idle_warden import WARNING_RETRY_S
from tests import test_idle_warden as _idle_warden


class _NoPlayersBase(unittest.TestCase):
    def setUp(self) -> None:
        self.h = _idle_warden.IdleWardenTest("test_identity_is_the_internal_client")
        self.h.setUp()
        self.addCleanup(self.h.tearDown)

    def zero_players(self) -> None:
        self.h.bridge.scripts["query_all_players"] = {"ok": True, "players": []}

    def _retry_at(self, row: dict[str, object]) -> float:
        value = row.get("retry_at_utc")
        self.assertIsInstance(value, str, row)
        self.assertTrue(value.endswith("Z"), value)
        return (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            .timestamp()
        )


class ZeroPlayersCountdownTests(_NoPlayersBase):
    def test_zero_players_counts_down_and_closes_orderly_without_warning_block(
        self,
    ) -> None:
        self.h.abandon()
        self.zero_players()
        self.h.phases.append(self.h.on_exit)

        self.assertEqual(self.h.drive(), "orderly")

        self.assertEqual(
            self.h.commands(), ["query_all_players", "query_all_players"]
        )
        self.assertNotIn("notify_players", self.h.commands())
        self.assertEqual(self.h.lifecycle._warning_blocked_until, {})
        self.assertEqual(
            getattr(self.h.lifecycle, "_warning_detail", {}), {}
        )
        self.assertTrue(self.h.windows.posted)
        self.h.assert_retired("orderly")
        skipped = [
            event
            for event in self.h.audit.events
            if event.get("event") == "idle_timeout"
            and event.get("decision") == "warning_skipped"
        ]
        self.assertTrue(skipped, self.h.audit.events)
        self.assertEqual(skipped[0].get("detail"), "no_players_to_warn")

    def test_human_input_during_zero_players_countdown_aborts(self) -> None:
        self.h.abandon()
        self.zero_players()

        def hook(name: str, _warden: object) -> None:
            if name == "countdown":
                self.h.human_input(self.h.wall_value)

        self.h.phases.append(hook)
        self.assertEqual(self.h.drive(), "countdown_aborted")
        self.assertEqual(self.h.commands(), ["query_all_players"])
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")

    def test_players_appearing_before_close_abort_without_closing(self) -> None:
        self.h.abandon()
        self.zero_players()

        def hook(name: str, _warden: object) -> None:
            if name == "revalidate_close":
                self.h.bridge.scripts["query_all_players"] = {
                    "ok": True,
                    "players": [{"uid": "76561198000000001"}],
                }

        self.h.phases.append(hook)
        self.assertEqual(self.h.drive(), "countdown_aborted")
        self.assertEqual(
            self.h.commands(), ["query_all_players", "query_all_players"]
        )
        self.assertNotIn("notify_players", self.h.commands())
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")

    def test_binding_drift_during_zero_players_countdown_does_not_close(self) -> None:
        self.h.abandon()
        self.zero_players()
        seen: list[str] = []

        def hook(name: str, _warden: object) -> None:
            seen.append(name)
            if name == "countdown":
                self.h.bridge.token = "other-binding"

        self.h.phases.append(hook)
        self.assertEqual(self.h.drive(), "warning_failed")
        self.assertIn("countdown", seen)
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")
        row = self.h.row(self.h.wall_value)
        self.assertEqual(row["use_state"], "idle_waiting")
        self.assertEqual(row["use_reason"], "warning_failed")
        self.assertEqual(row.get("use_detail"), "binding_changed")

    def test_warden_generation_drift_during_countdown_does_not_close(self) -> None:
        self.h.abandon()
        self.zero_players()
        seen: list[str] = []

        def hook(name: str, _warden: object) -> None:
            seen.append(name)
            if name == "countdown":
                self.h.lifecycle.daemon_generation = "gen-other"

        self.h.phases.append(hook)
        self.assertEqual(self.h.drive(), "countdown_aborted")
        self.assertIn("countdown", seen)
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")

    def test_run_generation_drift_during_countdown_does_not_close(self) -> None:
        self.h.abandon()
        self.zero_players()
        seen: list[str] = []

        def hook(name: str, _warden: object) -> None:
            seen.append(name)
            if name == "countdown":
                run = self.h.store.get("run-x")
                run.daemon_generation_at_launch = "gen-other"
                self.h.store.replace(run)

        self.h.phases.append(hook)
        self.assertEqual(self.h.drive(), "failed")
        self.assertIn("countdown", seen)
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")


class WarningFailureProjectionTests(_NoPlayersBase):
    def test_query_timeout_stays_warning_failed_with_detail_and_retry(self) -> None:
        self.h.abandon()
        self.h.bridge.scripts["query_all_players"] = None

        self.assertEqual(
            self.h.drive(bridge_timeout_s=0.0), "warning_failed"
        )

        row = self.h.row(self.h.wall_value)
        self.assertEqual(
            (row["use_state"], row["use_reason"]),
            ("idle_waiting", "warning_failed"),
        )
        self.assertEqual(row.get("use_detail"), "query_timeout")
        expected_until = max(self.h.wall_value, time.time()) + WARNING_RETRY_S
        self.assertAlmostEqual(
            self._retry_at(row), expected_until, delta=3.0
        )
        self.assertEqual(self.h.windows.posted, [])
        self.assertTrue(self.h.lifecycle._warning_blocked_until)

    def test_query_error_stays_warning_failed_with_detail_and_retry(self) -> None:
        self.h.abandon()
        self.h.bridge.scripts["query_all_players"] = {"error": "bridge_down"}

        self.assertEqual(self.h.drive(), "warning_failed")

        row = self.h.row(self.h.wall_value)
        self.assertEqual(
            (row["use_state"], row["use_reason"]),
            ("idle_waiting", "warning_failed"),
        )
        self.assertEqual(row.get("use_detail"), "query_error")
        expected_until = max(self.h.wall_value, time.time()) + WARNING_RETRY_S
        self.assertAlmostEqual(
            self._retry_at(row), expected_until, delta=3.0
        )
        self.assertEqual(self.h.windows.posted, [])
        self.assertTrue(self.h.lifecycle._warning_blocked_until)


if __name__ == "__main__":
    unittest.main()
