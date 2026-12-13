"""POST /admin/renew-native-launcher: contract, bodies and the live profile."""

from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from dayz_mcp import loopback
from dayz_mcp import native_bundle_renewal as renewal
from tests.session_http_helpers import _http


class AdminRenewNativeLauncherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.key = "renew-key"
        self.state = loopback.ServerState(self.key)
        self.written: list[dict[str, object]] = []
        self.state.audit_writer = _Writer(self.written)  # type: ignore[assignment]
        self.httpd = loopback.create_http_server(
            0, self.state, log_sink=lambda _message: None, reclaim_orphans=False
        )
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        host, port = self.httpd.server_address
        self.base = f"http://{host}:{port}"
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)

    def _post(self, payload: dict[str, object], *, key: str | None = None):
        return _http(
            self.base,
            "POST",
            "/admin/renew-native-launcher",
            self.key if key is None else key,
            payload,
        )

    def _body(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "reason": "steam update",
            "confirmation": renewal.CONFIRMATION,
            "identity": {"session_id": "session-a", "platform": "codex"},
        }
        payload.update(overrides)
        return payload

    def test_the_key_reason_and_confirmation_are_all_required(self) -> None:
        status, body = self._post(self._body(), key="wrong")
        self.assertEqual(status, 401)
        status, body = self._post({"confirmation": renewal.CONFIRMATION})
        self.assertEqual((status, body["error"]), (400, "invalid_reason"))
        status, body = self._post(self._body(confirmation="RENEW something-else"))
        self.assertEqual((status, body["error"]), (403, "confirmation_required"))
        status, body = self._post(self._body(dry_run="yes"))
        self.assertEqual((status, body["error"]), (400, "invalid_dry_run"))

    def test_a_dry_run_answers_200_and_writes_nothing(self) -> None:
        with patch.object(
            renewal,
            "renew",
            return_value={
                "status": "renewable",
                "reason": None,
                "drifted": ["DayZDiag_x64.exe"],
                "drifted_count": 1,
                "manifest_sha256_before": "AA" * 32,
                "registry_sha256_before": "BB" * 32,
                "dry_run": True,
            },
        ) as renew:
            status, body = self._post(self._body(dry_run=True))
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "renewable")
        kwargs = renew.call_args.kwargs
        self.assertTrue(kwargs["dry_run"])
        self.assertEqual(kwargs["reason"], "steam update")
        # The handler lends the renewal its own session view.
        self.assertIsNone(kwargs["session"]())

    def test_a_refusal_is_409_without_absolute_paths(self) -> None:
        refused = renewal.RenewalRefused(
            "signer_changed",
            drifted=[
                {
                    "path": r"C:\Program Files (x86)\Steam\steamapps\common\DayZ\DayZDiag_x64.exe",
                    "rel": "DayZDiag_x64.exe",
                    "kind": "external",
                    "was_signed": True,
                    "now_signed": True,
                    "sealed_sha256": "CC" * 32,
                }
            ],
        )
        with patch.object(renewal, "renew", side_effect=refused):
            status, body = self._post(self._body())
        self.assertEqual(status, 409)
        self.assertEqual(body["status"], "refused")
        self.assertEqual(body["reason"], "signer_changed")
        self.assertEqual(body["drifted"], ["DayZDiag_x64.exe"])
        self.assertNotIn("Program Files", str(body))
        self.assertIn("next_step", body)
        self.assertIn("third-party", body["next_step"])

    def test_an_incomplete_transition_is_503_with_both_hashes(self) -> None:
        incomplete = renewal.RenewalIncomplete(
            "launcher_registry_cas_mismatch",
            phase="cas",
            before="DD" * 32,
            after="EE" * 32,
        )
        with patch.object(renewal, "renew", side_effect=incomplete):
            status, body = self._post(self._body())
        self.assertEqual(status, 503)
        self.assertEqual(body["phase"], "cas")
        self.assertEqual(body["before"], "DD" * 32)
        self.assertEqual(body["after"], "EE" * 32)
        self.assertIn("replace-dayz-test-v1", body["next_step"])

    def test_the_live_profile_does_not_refuse_a_renewal(self) -> None:
        # The live host is exactly the one that needs the renewal.
        self.state.live_profile = True
        with patch.object(
            renewal,
            "renew",
            return_value={
                "status": "renewed",
                "reason": None,
                "drifted": ["DayZDiag_x64.exe"],
                "drifted_count": 1,
                "manifest_sha256_before": "AA" * 32,
                "manifest_sha256_after": "AB" * 32,
                "registry_sha256_before": "BB" * 32,
                "registry_sha256_after": "BC" * 32,
                "duration_s": 12.5,
                "build": "offline+reproducible",
            },
        ):
            status, body = self._post(self._body())
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "renewed")
        self.assertEqual(body["build"], "offline+reproducible")


class _Writer:
    def __init__(self, sink: list[dict[str, object]]) -> None:
        self._sink = sink

    def write(self, event: dict[str, object]) -> bool:
        self._sink.append(event)
        return True


class RenewalSessionBlockerTest(unittest.TestCase):
    def test_a_live_run_blocks(self) -> None:
        state = loopback.ServerState("key")

        class Lifecycle:
            def public_status(self) -> dict[str, object]:
                return {"runs": [{"run_id": "r", "state": "RUNNING"}]}

        state.lifecycle = Lifecycle()  # type: ignore[assignment]
        self.assertEqual(
            loopback._renewal_session_blocker(state, {"session_id": "s" * 24}),
            "session_active",
        )

    def test_another_sessions_lease_blocks_but_our_own_does_not(self) -> None:
        state = loopback.ServerState("key")

        class Coordination:
            def __init__(self, session: str) -> None:
                self.session = session

            def snapshot_payload(self) -> dict[str, object]:
                return {"active": {"lease_id": "L", "session": self.session}}

        session = "abcdef123456" + "0" * 12
        state.coordination = Coordination(session[:12])  # type: ignore[assignment]
        self.assertIsNone(
            loopback._renewal_session_blocker(state, {"session_id": session})
        )
        self.assertEqual(
            loopback._renewal_session_blocker(state, {"session_id": "other" * 5}),
            "lease_held_by_other_session",
        )


if __name__ == "__main__":
    unittest.main()
