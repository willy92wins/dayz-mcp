"""1214 r10: after a verify rejection the next step really repairs the registry.

The Auditor's P1: after phase=verify the old recipe said "rebuild, then rerun
renew-native". Once the rebuilt externals match the rebuilt manifest, classify
answers already_fresh, the registry row is never moved and the next start fails
with launcher_root_identity_drift. RP's decision (a): the CLI and the daemon
print replace-dayz-test-v1 --expected-sha256 <registry sha>, the real sha
interpolated, and classify is not touched.

Asserting the text is not enough, so this walks the sequence on temp fixtures:
the stale row drifts; the daemon refuses the candidate in verify; the command it
prints is taken out of the answer and run through the real CLI against the real
replace transition; the registry then points at the rebuilt bundle and opening
the launcher no longer drifts. Nothing touches the real registry, journal or
live launcher.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dayz_mcp import launcher_registry
from dayz_mcp import launcher_registry_update as updater
from dayz_mcp import loopback
from dayz_mcp import native_bundle_renewal as renewal
from tests.session_http_helpers import _http

_COMMAND = re.compile(r"replace-dayz-test-v1 --expected-sha256 ([0-9A-F]{64})(?![0-9A-Fa-f])")
_SHA = "DD" * 32


class _Writer:
    def write(self, event: dict[str, object]) -> bool:
        return True


class NextStepTextTest(unittest.TestCase):
    def test_the_real_sha_is_interpolated_and_no_placeholder_is_printed(self) -> None:
        step = updater.verify_rejection_next_step(_SHA.lower())
        self.assertIn(f"replace-dayz-test-v1 --expected-sha256 {_SHA}", step)
        self.assertNotRegex(step, r"[<>]")
        self.assertIn("rejected after the build", step)
        self.assertIn("registry still holds the previous row", step)
        self.assertIn("build_native_launcher.py --offline --verify-reproducible", step)
        self.assertIn("launcher_root_identity_drift", step)

    def test_without_a_sha_there_is_no_command_with_a_made_up_value(self) -> None:
        for value in (None, "", "unknown", "<sha>", "AB" * 31):
            with self.subTest(value=value):
                step = updater.verify_rejection_next_step(value)
                self.assertNotIn("--expected-sha256", step)
                self.assertNotRegex(step, r"[<>]")

    def test_the_command_regex_requires_an_argument_boundary(self) -> None:
        # P3: a 65-hex argument is not a valid 64-hex sha with a suffix; the
        # capture must not silently take its first 64 characters.
        self.assertIsNone(_COMMAND.search("replace-dayz-test-v1 --expected-sha256 " + "A" * 65))
        self.assertIsNone(_COMMAND.search("replace-dayz-test-v1 --expected-sha256 " + "G" * 64))
        self.assertIsNotNone(
            _COMMAND.search("replace-dayz-test-v1 --expected-sha256 " + _SHA + ".")
        )
        # A 64-character non-hex value is refused and prints no command.
        step = updater.verify_rejection_next_step("G" * 64)
        self.assertNotIn("--expected-sha256", step)
        self.assertIsNone(_COMMAND.search(step))

    def test_the_real_validator_rejects_a_bundle_that_is_not_verified(self) -> None:
        # P2: the walk below patches _validated_entry to return the rebuilt
        # row. If the real validator accepted any directory, that walk would
        # say nothing about a bundle rejected for policy. Here the real
        # validator must raise on the walk's minimal bundle (no PE, no loadable
        # closure) rather than hand back a row.
        with TemporaryDirectory() as directory:
            bundle = Path(directory) / "not-a-bundle"
            bundle.mkdir()
            (bundle / "dayz-test-launcher.exe").write_bytes(b"MZ not a PE")
            with self.assertRaises((OSError, RuntimeError, ValueError)):
                updater._validated_entry(bundle)

    def test_the_cli_and_the_daemon_helper_are_the_same_text(self) -> None:
        incomplete = renewal.RenewalIncomplete(
            "build_sealed_unapproved_policy", phase="verify", before=_SHA, after=_SHA
        )
        self.assertEqual(
            updater._renewal_incomplete_next_step(incomplete),
            updater.verify_rejection_next_step(_SHA),
        )


@unittest.skipUnless(os.name == "nt", "ReplaceFileW and LockFileEx are Windows-only")
class VerifyRejectionThenReplaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name).resolve()
        # The bundle the rebuild leaves on disk: its root is what the registry
        # row must describe.
        self.bundle_root = self.base / "dayz-test-v1"
        self.bundle_root.mkdir()
        (self.bundle_root / "dayz-test-launcher.exe").write_bytes(b"MZ rebuilt bundle")
        self.registry = self.base / "approved-launchers.json"
        self.lock = self.base / "approved-launchers.lock"
        self.lock.write_bytes(b"lock\n")
        self.receipts = self.base / "receipts"
        self.rebuilt_entry = self._entry_for_disk()
        # The row the registry still holds after the rejection: the root's
        # identity before the rebuild (a different one).
        self.stale_entry = self._entry_for_disk(identity_shift=1)
        self.registry.write_bytes(
            updater._canonical(
                {"format_version": 1, "launchers": [self.stale_entry]}
            )
        )
        self.key = "renew-key"
        self.state = loopback.ServerState(self.key)
        self.state.audit_writer = _Writer()  # type: ignore[assignment]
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

    def _entry_for_disk(self, *, identity_shift: int = 0) -> dict[str, object]:
        identity = launcher_registry._identity_from_stat(
            os.stat(self.bundle_root, follow_symlinks=False)
        ).to_payload()
        file_id = format(int(str(identity["file_id"]), 16) + identity_shift, "032X")
        with (self.bundle_root / "dayz-test-launcher.exe").open("rb") as stream:
            digest = launcher_registry._sha256_stream(stream)
        return {
            "id": "dayz-test-v1",
            "relative_path": "dayz-test-launcher.exe",
            "root": str(self.bundle_root),
            "root_file_id": {
                "file_id": file_id,
                "volume_serial_number": identity["volume_serial_number"],
            },
            "sha256": digest,
        }

    def _open_row(self, entry: dict[str, object]) -> None:
        opened = launcher_registry._open_validated_entry(
            launcher_registry._validate_entry(entry)
        )
        opened._stream.close()

    def _registry_row(self) -> dict[str, object]:
        document = json.loads(self.registry.read_text(encoding="utf-8"))
        rows = [item for item in document["launchers"] if item["id"] == "dayz-test-v1"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _daemon_next_step(self, registry_sha: str) -> str:
        incomplete = renewal.RenewalIncomplete(
            "build_sealed_unapproved_policy",
            phase="verify",
            before=registry_sha,
            after=registry_sha,
        )
        payload = {
            "reason": "steam update",
            "confirmation": renewal.CONFIRMATION,
            "identity": {"session_id": "session-a", "platform": "codex"},
        }
        with patch.object(renewal, "renew", side_effect=incomplete):
            status, body = _http(
                self.base_url, "POST", "/admin/renew-native-launcher", self.key, payload
            )
        self.assertEqual(status, 503)
        self.assertEqual(body["phase"], "verify")
        return str(body["next_step"])

    def test_rebuild_then_the_printed_replace_moves_the_registry_off_the_drift(
        self,
    ) -> None:
        # The state the Auditor described: the rebuilt root no longer matches
        # the row the registry kept.
        with self.assertRaisesRegex(ValueError, "launcher_root_identity_drift"):
            self._open_row(self.stale_entry)
        registry_before = updater._sha256(self.registry.read_bytes())

        # The daemon refuses the candidate in verify and prints the recipe.
        step = self._daemon_next_step(registry_before)
        found = _COMMAND.search(step)
        self.assertIsNotNone(found, step)
        self.assertEqual(found.group(1), registry_before)  # type: ignore[union-attr]
        # The CLI prints the very same step for the same rejection.
        self.assertEqual(
            step,
            updater._renewal_incomplete_next_step(
                renewal.RenewalIncomplete(
                    "build_sealed_unapproved_policy",
                    phase="verify",
                    before=registry_before,
                    after=registry_before,
                )
            ),
        )

        # Run exactly what it printed, through the real CLI and the real
        # replace transition (CAS, receipts, ReplaceFileW) on the temp registry.
        stdout = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(updater, "_CANONICAL_REGISTRY", self.registry))
            stack.enter_context(patch.object(updater, "_CANONICAL_LOCK", self.lock))
            stack.enter_context(patch.object(updater, "_CANONICAL_RECEIPTS", self.receipts))
            stack.enter_context(patch.object(updater, "_CANONICAL_BUNDLE", self.bundle_root))
            stack.enter_context(
                patch.object(updater, "_validated_entry", return_value=self.rebuilt_entry)
            )
            stack.enter_context(contextlib.redirect_stdout(stdout))
            code = updater.main(
                ["replace-dayz-test-v1", "--expected-sha256", found.group(1)]  # type: ignore[union-attr]
            )
        self.assertEqual(code, 0, stdout.getvalue())

        # The registry now describes the rebuilt bundle, and the launcher opens.
        self.assertNotEqual(updater._sha256(self.registry.read_bytes()), registry_before)
        self.assertEqual(self._registry_row(), self.rebuilt_entry)
        self._open_row(self._registry_row())
        committed = sorted(self.receipts.glob("*/committed.json"))
        self.assertEqual(len(committed), 1)
        document = json.loads(committed[0].read_text(encoding="utf-8"))
        self.assertEqual(document["from_sha256"], registry_before)

    def test_a_stale_sha_is_refused_and_the_registry_stays_put(self) -> None:
        before = self.registry.read_bytes()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(updater, "_CANONICAL_REGISTRY", self.registry))
            stack.enter_context(patch.object(updater, "_CANONICAL_LOCK", self.lock))
            stack.enter_context(patch.object(updater, "_CANONICAL_RECEIPTS", self.receipts))
            stack.enter_context(patch.object(updater, "_CANONICAL_BUNDLE", self.bundle_root))
            stack.enter_context(
                patch.object(updater, "_validated_entry", return_value=self.rebuilt_entry)
            )
            with self.assertRaisesRegex(RuntimeError, "cas_mismatch"):
                updater._replace_transition_locked(
                    registry_path=self.registry,
                    receipts_path=self.receipts,
                    bundle=self.bundle_root,
                    expected_sha256="0" * 64,
                )
        self.assertEqual(self.registry.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "launcher_root_identity_drift"):
            self._open_row(self._registry_row())


if __name__ == "__main__":
    unittest.main()
