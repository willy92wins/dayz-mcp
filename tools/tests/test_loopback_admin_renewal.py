"""POST /admin/renew-native-launcher: contract, bodies and the live profile."""

from __future__ import annotations

import json
import re
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from dayz_mcp import authenticode
from dayz_mcp import loopback
from dayz_mcp import native_bundle_renewal as renewal
from tests.native_bundle_helpers import Fixture, _environment, _materialize_policy
from tests.session_http_helpers import _http
from tests._tiers import slow_test

# Any drive-letter path: the shape that must never reach an agent.
_ABSOLUTE_PATH = re.compile(r"[A-Za-z]:[\\/]")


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

    def test_a_verify_rejection_asks_for_a_rebuild_not_a_replace(self) -> None:
        """(r6 P1-2) ``phase="verify"`` rejected the candidate after the build.

        The candidate was never registered, so the daemon must not hand an agent
        the replace it applied to every other phase: the body says the build's
        output was refused and asks for a fix and a rebuild.
        """
        incomplete = renewal.RenewalIncomplete(
            "build_sealed_unapproved_policy",
            phase="verify",
            before="DD" * 32,
            after="DD" * 32,
        )
        with patch.object(renewal, "renew", side_effect=incomplete):
            status, body = self._post(self._body())
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "incomplete")
        self.assertEqual(body["reason"], "build_sealed_unapproved_policy")
        self.assertEqual(body["phase"], "verify")
        step = body["next_step"]
        # r10: rebuild, then the replace with the registry sha; renew-native
        # after a rebuild answers already_fresh and leaves the drift.
        self.assertIn(
            "replace-dayz-test-v1 --expected-sha256 " + "DD" * 32, step
        )
        self.assertIn("Do not rerun renew-native", step)
        self.assertIn("rejected after the build", step)
        self.assertIn("was not installed", step)
        self.assertIn("registry still holds the previous row", step)
        self.assertIn("DD" * 32, step)
        self.assertIn("rebuild", step)
        self.assertIn(
            "build_native_launcher.py --offline --verify-reproducible", step
        )
        self.assertIn("renew-native", step)
        # The body crosses the wire: no host path, not even in prose.
        self.assertNotRegex(json.dumps(body), _ABSOLUTE_PATH)

    def test_every_other_phase_keeps_the_replace_wording_byte_for_byte(self) -> None:
        for phase in ("cas", "replace"):
            with self.subTest(phase=phase):
                incomplete = renewal.RenewalIncomplete(
                    "launcher_registry_cas_mismatch",
                    phase=phase,
                    before="DD" * 32,
                    after="EE" * 32,
                )
                with patch.object(renewal, "renew", side_effect=incomplete):
                    status, body = self._post(self._body())
                self.assertEqual(status, 503)
                self.assertEqual(
                    body["next_step"],
                    "The bundle is new and the registry still names the old one. "
                    "Rerun replace-dayz-test-v1 --expected-sha256 "
                    + "EE" * 32
                    + " with the exclusive lock free (no live run).",
                )

    def test_a_manifest_sha_mismatch_does_not_ask_for_a_replace(self) -> None:
        """(P1) P0-A refused the replace because the active bundle is not the
        approved one: registering that tree would sign off on an unapproved
        build, so neither phase may recommend replace-dayz-test-v1."""
        for phase in ("replace", "cas"):
            with self.subTest(phase=phase):
                incomplete = renewal.RenewalIncomplete(
                    "launcher_manifest_sha_mismatch",
                    phase=phase,
                    before="DD" * 32,
                    after="EE" * 32,
                    restored=False,
                    registry_applied=False,
                )
                with patch.object(renewal, "renew", side_effect=incomplete):
                    status, body = self._post(self._body())
                self.assertEqual(status, 503)
                self.assertEqual(body["reason"], "launcher_manifest_sha_mismatch")
                step = body["next_step"]
                self.assertNotIn("replace-dayz-test-v1", step)
                self.assertNotIn("The bundle is new", step)
                self.assertIn("approved", step)
                self.assertIn("doctor", step)
                self.assertIn(
                    "build_native_launcher.py --offline --verify-reproducible", step
                )
                self.assertNotRegex(json.dumps(body), _ABSOLUTE_PATH)

    def test_a_restored_previous_bundle_does_not_ask_for_a_replace(self) -> None:
        incomplete = renewal.RenewalIncomplete(
            "launcher_registry_injected_failure",
            phase="replace",
            before="DD" * 32,
            after=None,
            restored=True,
        )
        with patch.object(renewal, "renew", side_effect=incomplete):
            status, body = self._post(self._body())
        self.assertEqual(status, 503)
        self.assertIn("previous bundle was restored", body["next_step"])
        self.assertIn("rerun renew-native", body["next_step"])
        self.assertNotIn("replace-dayz-test-v1", body["next_step"])
        self.assertNotIn("The bundle is new", body["next_step"])

    def test_a_row_applied_before_the_failure_does_not_ask_for_a_replace(self) -> None:
        incomplete = renewal.RenewalIncomplete(
            "launcher_registry_injected_failure",
            phase="replace",
            before="DD" * 32,
            after="EE" * 32,
            registry_applied=True,
        )
        with patch.object(renewal, "renew", side_effect=incomplete):
            status, body = self._post(self._body())
        self.assertEqual(status, 503)
        self.assertIn("registry row already names the new bundle", body["next_step"])
        self.assertNotIn("replace-dayz-test-v1", body["next_step"])
        self.assertNotIn("was restored", body["next_step"])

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


class AdminRenewalRealRenewTest(unittest.TestCase):
    """(D, r5) the 200 body of a REAL renew(), through the handler.

    The handler passes four kwargs and resolves everything else itself, so the
    only way to see the body an agent actually receives is to let the real
    renew() run: the tree, the registry, the lock and the build/replace steps
    are the seams here (the loopback module is untouched). The policy reaches
    classify through DAYZ_MCP_LAUNCHER_POLICY, because the handler names none.
    """

    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        self.fixture = Fixture(self.base)
        self.iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        self.registry = self.base / "approved-launchers.json"
        self.registry.write_bytes(b'{\n  "format_version": 1,\n  "launchers": []\n}\n')
        self.lock = self.base / "approved-launchers.lock"
        self.lock.write_bytes(b"lock\n")
        self.receipts = self.base / "receipts"
        self.replaced: list[dict[str, object]] = []
        renewal._reset_cooldown()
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
        self.base_url = f"http://{host}:{port}"
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)

    # -- the seams the handler cannot pass ---------------------------------

    def _build(
        self, tools: Path, *, manifest: object = None, policy_path: object = None
    ) -> int:
        # A build publishes what is on disk, as the real one does.
        self.fixture.reseal_current()
        return 0

    def _replace(self, **kwargs: object) -> str:
        self.replaced.append(dict(kwargs))
        return "AA" * 32

    def _seams(self) -> list[Any]:
        return [
            patch.object(renewal._updater, "_CANONICAL_BUNDLE", self.fixture.root),
            patch.object(renewal._updater, "_CANONICAL_REGISTRY", self.registry),
            patch.object(renewal._updater, "_CANONICAL_RECEIPTS", self.receipts),
            patch.object(renewal, "_CANONICAL_LOCK", self.lock),
            patch.object(renewal, "tools_dir", return_value=self.fixture.tools),
            patch.object(renewal, "_default_environment", lambda tools: None),
            patch.object(renewal, "_run_build", self._build),
            patch.object(
                renewal._updater, "_replace_transition_locked", self._replace
            ),
            patch.object(authenticode, "signer_subject", lambda path: None),
        ]

    def _post(self, **overrides: object) -> tuple[int, dict[str, object]]:
        payload: dict[str, object] = {
            "reason": "steam update",
            "confirmation": renewal.CONFIRMATION,
            "identity": {"session_id": "session-a", "platform": "codex"},
        }
        payload.update(overrides)
        with ExitStack() as stack:
            for item in self._seams():
                stack.enter_context(item)  # type: ignore[arg-type]
            for item in self.fixture.patches():
                stack.enter_context(item)
            with _environment(
                LOCALAPPDATA=str(self.fixture.local),
                DAYZ_MCP_LAUNCHER_POLICY=str(self.iso_policy),
            ):
                return _http(
                    self.base_url,
                    "POST",
                    "/admin/renew-native-launcher",
                    self.key,
                    payload,
                )

    def _assert_pathless(self, body: dict[str, object]) -> None:
        self.assertNotIn("policy", body)
        wire = json.dumps(body)
        self.assertNotRegex(wire, _ABSOLUTE_PATH)
        # Not only at the top level: the report names host paths, so the key
        # itself must not survive anywhere in a body that crosses the wire.
        # `"policy_changed"` (a reason token) is not the key.
        self.assertNotRegex(wire, r'"policy"\s*:')

    @slow_test
    def test_the_three_200_bodies_carry_no_policy_and_no_path(self) -> None:
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.observe()

        status, fresh = self._post()
        self.assertEqual(status, 200, fresh)
        self.assertEqual(fresh["status"], "already_fresh")
        self._assert_pathless(fresh)

        self.fixture.drift("binarize.exe")
        status, dry = self._post(dry_run=True)
        self.assertEqual(status, 200, dry)
        self.assertEqual(dry["status"], "renewable")
        self.assertEqual(dry["drifted"], ["binarize.exe"])
        self._assert_pathless(dry)

        status, renewed = self._post()
        self.assertEqual(status, 200, renewed)
        self.assertEqual(renewed["status"], "renewed", renewed)
        self._assert_pathless(renewed)
        self.assertEqual(len(self.replaced), 1)
        # The audit is local: it may name the drift, the body may not.
        self.assertTrue(self.written)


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
