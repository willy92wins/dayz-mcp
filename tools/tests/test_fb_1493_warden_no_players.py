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

import inspect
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

    def test_human_input_during_the_players_requery_aborts_without_closing(
        self,
    ) -> None:
        # P1-4: la pulsación llega mientras se sirve la segunda consulta,
        # después de la última muestra síncrona y antes de la siguiente
        # muestra periódica. La marca no está registrada todavía.
        self.h.abandon()
        self.zero_players()
        self.h.enable()
        warden = self.h.make_warden()
        original = self.h.bridge.take_result
        queries: list[str] = []

        def take_result(command_id: int, remove: bool = False):
            result = original(command_id, remove)
            if self.h.bridge._cmd.get(command_id) == "query_all_players":
                queries.append("q")
                if len(queries) == 2:
                    warden.sample_input = self.h.human_sample
            return result

        self.h.bridge.take_result = take_result  # type: ignore[method-assign]
        self.assertEqual(len(queries), 0)
        self.assertEqual(warden.run_once(), "countdown_aborted")
        self.assertEqual(len(queries), 2)
        self.assertEqual(
            self.h.commands(), ["query_all_players", "query_all_players"]
        )
        self.assertNotIn("notify_players", self.h.commands())
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")

    def test_a_binding_that_turns_unreadable_after_the_requery_does_not_close(
        self,
    ) -> None:
        # P1-4: un poll real del binding lo deja en creation_time_unreadable
        # (bound_instance_token devuelve None) durante la auditoría de
        # close_run, después de la segunda consulta. La guarda previa al
        # primer WM_CLOSE debe abortar.
        self.h.abandon()
        self.zero_players()
        sink = self.h.audit

        def audit(event: dict[str, object]) -> bool:
            ok = sink(event)
            if event.get("event") == "lifecycle_close":
                self.h.bridge.token = None
            return ok

        self.h.lifecycle.audit = audit  # type: ignore[method-assign]
        self.assertEqual(self.h.drive(), "failed")
        self.assertEqual(
            self.h.commands(), ["query_all_players", "query_all_players"]
        )
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")

    def test_human_input_while_the_guard_reads_the_pin_aborts_before_wm_close(
        self,
    ) -> None:
        # Ronda 2 de revisión: la guarda comprobaba las anclas de entrada y
        # DESPUÉS leía el pin (que puede esperar al lock del bridge). Una
        # pulsación registrada durante esa lectura no paraba el primer
        # WM_CLOSE. Las anclas se vuelven a mirar tras leer el pin.
        self.h.abandon()
        self.zero_players()
        sink = self.h.audit
        closing = {"on": False, "fired": False}

        def audit(event: dict[str, object]) -> bool:
            ok = sink(event)
            if event.get("event") == "lifecycle_close":
                closing["on"] = True
            return ok

        original = self.h.bridge.bound_instance_token

        def bound_instance_token(run_id: str, role: str = "server"):
            token = original(run_id, role)
            in_guard = any(
                frame.function == "_idle_effect_boundary"
                for frame in inspect.stack()
            )
            if closing["on"] and in_guard and not closing["fired"]:
                closing["fired"] = True
                self.h.human_input(self.h.wall_value)
            return token

        self.h.lifecycle.audit = audit  # type: ignore[method-assign]
        self.h.bridge.bound_instance_token = bound_instance_token  # type: ignore[method-assign]
        result = self.h.drive()
        self.assertTrue(closing["fired"], "the pin was never read in the guard")
        self.assertNotEqual(result, "orderly")
        self.assertNotEqual(result, "partial_close")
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

    def test_an_ok_zero_with_empty_players_is_not_zero_players(self) -> None:
        # P2: una respuesta con ok=0 y players=[] no es evidencia de que no
        # haya nadie; no debe contar como «cero jugadores».
        self.h.abandon()
        self.h.bridge.scripts["query_all_players"] = {"ok": 0, "players": []}

        self.assertEqual(self.h.drive(), "warning_failed")

        row = self.h.row(self.h.wall_value)
        self.assertEqual(
            (row["use_state"], row["use_reason"]),
            ("idle_waiting", "warning_failed"),
        )
        self.assertEqual(row.get("use_detail"), "no_players")
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.guard.terminate_calls, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")
        self.assertTrue(self.h.lifecycle._warning_blocked_until)

    def test_an_answer_without_ok_and_empty_players_is_not_zero_players(
        self,
    ) -> None:
        self.h.abandon()
        self.h.bridge.scripts["query_all_players"] = {"players": []}

        self.assertEqual(self.h.drive(), "warning_failed")

        row = self.h.row(self.h.wall_value)
        self.assertEqual(
            (row["use_state"], row["use_reason"]),
            ("idle_waiting", "warning_failed"),
        )
        self.assertEqual(row.get("use_detail"), "no_players")
        self.assertEqual(self.h.windows.posted, [])
        self.assertEqual(self.h.store.get("run-x").state, "RUNNING_IDLE")


if __name__ == "__main__":
    unittest.main()
