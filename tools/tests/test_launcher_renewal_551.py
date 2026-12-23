"""Issue #551: the renewal replace pins the approved manifest, and a rejected
candidate never replaces the active bundle.

P0-A: ``_verify_published_closure`` returned the approved manifest sha only to
drop it; the replace reopened the bundle and registered whatever valid bundle
was there. The replace now takes ``expected_manifest_sha256``, compares it with
the opened bundle, and keeps that bundle open (pinned) through the commit and
the CAS retry.

P0-B: the builder published the candidate into the active path and removed
``.previous`` before the post-build verify. A rejection (phase=verify) left the
rejected candidate active. The renewal now builds with ``--output`` into a
staging directory, verifies that staging tree, publishes it keeping the
previous bundle in ``.previous``, and removes ``.previous`` only after the
registry CAS commits; a failed replace puts the previous bundle back.

Also covers the 3.13.0b2 / 3.14 pre-release floors of the policy temp guard
(P2-D), the single-owner policy handle (P2) and the CreateFileW reparse flag
(item 7): a reparse point is refused because the flag is passed, not only
because a test stubbed the attributes.

The fixture is the shared one (tests/native_bundle_helpers.py).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch

from dayz_mcp import doctor
from dayz_mcp import host_config
from dayz_mcp import launcher_registry
from dayz_mcp import launcher_registry_update as updater
from dayz_mcp import native_bundle_renewal as renewal
from dayz_mcp import win32_fileinfo
from tests import authority_owner_helpers
from tests.native_bundle_helpers import (
    Fixture,
    _canonical,
    _environment,
    _materialize_policy,
    _sha,
)

_SHA_A = "AB" * 32
_SHA_B = "CD" * 32


class _FakeOpened:
    def __init__(self) -> None:
        self.closed = False
        self.validated = 0

    def validate_native_pe(self) -> None:
        self.validated += 1
        if self.closed:
            raise AssertionError("validated after close")

    def close(self) -> None:
        self.closed = True


class _FakeVerified:
    def __init__(self, manifest_sha256: str = _SHA_A) -> None:
        self.manifest_sha256 = manifest_sha256
        self.closed = False
        self.published = 0
        self.publish_order: list[str] = []

    def close(self) -> None:
        self.closed = True

    def publish_signer_baseline(self) -> bool:
        self.published += 1
        self.publish_order.append("publish")
        return True


class PinnedManifestTest(unittest.TestCase):
    """P0-A: the approved sha is compared with the opened bundle and pinned."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="dayz-551-pin-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.bundle = self.base / "dayz-test-v1"
        self.bundle.mkdir()
        self.opened = _FakeOpened()
        self.verified = _FakeVerified()
        self.entry = {
            "id": "dayz-test-v1",
            "root": str(self.base),
            "root_file_id": {"file_id": "AB" * 16, "volume_serial_number": 1},
            "relative_path": "dayz-test-launcher.exe",
            "sha256": "11" * 32,
        }

    def _patches(self) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(
            patch.object(
                launcher_registry,
                "_create_registry_entry_for_test",
                return_value=dict(self.entry),
            )
        )
        stack.enter_context(
            patch.object(
                launcher_registry,
                "_open_registry_entry_for_test",
                return_value=self.opened,
            )
        )
        stack.enter_context(
            patch.object(updater, "load_verified_bundle", return_value=self.verified)
        )
        return stack

    def test_matching_manifest_sha_is_accepted_and_stays_pinned_until_closed(self) -> None:
        with self._patches():
            entry = updater._validated_entry(
                self.bundle, expected_manifest_sha256=_SHA_A
            )
        self.assertEqual(self.opened.validated, 1)
        self.assertFalse(self.opened.closed)
        self.assertFalse(self.verified.closed)
        self.assertEqual(entry["sha256"], "11" * 32)
        updater._close_entry(entry)
        self.assertTrue(self.opened.closed)
        self.assertTrue(self.verified.closed)
        # Close is idempotent: the transition's finally may run after an
        # explicit close.
        updater._close_entry(entry)

    def test_a_different_manifest_sha_is_refused_and_the_handles_are_released(self) -> None:
        with self._patches():
            with self.assertRaisesRegex(ValueError, "launcher_manifest_sha_mismatch"):
                updater._validated_entry(
                    self.bundle, expected_manifest_sha256=_SHA_B
                )
        self.assertTrue(self.opened.closed)
        self.assertTrue(self.verified.closed)

    def test_an_invalid_expected_sha_is_refused_before_opening_anything(self) -> None:
        with self._patches() as stack, patch.object(
            launcher_registry, "_open_registry_entry_for_test"
        ) as opened:
            for value in ("", "A" * 63, "G" * 64, "A" * 65):
                with self.subTest(value=value):
                    with self.assertRaisesRegex(
                        RuntimeError, "invalid_launcher_registry_update"
                    ):
                        updater._validated_entry(
                            self.bundle, expected_manifest_sha256=value
                        )
        opened.assert_not_called()

    def test_the_replace_transition_pins_the_bundle_through_the_commit(self) -> None:
        registry = self.base / "approved-launchers.json"
        receipts = self.base / "receipts"
        old_entry = dict(self.entry)
        old_entry["sha256"] = "22" * 32
        registry.write_bytes(
            updater._canonical({"format_version": 1, "launchers": [old_entry]})
        )
        expected_registry_sha = updater._sha256(registry.read_bytes())
        closed_during_replace: list[bool] = []
        real_replace = updater._replace

        def replace(target: Path, replacement: Path) -> None:
            closed_during_replace.append(
                self.opened.closed or self.verified.closed
            )
            real_replace(target, replacement)

        with self._patches(), patch.object(updater, "_replace", side_effect=replace):
            result = updater._replace_transition_locked(
                registry_path=registry,
                receipts_path=receipts,
                bundle=self.bundle,
                expected_sha256=expected_registry_sha,
                expected_manifest_sha256=_SHA_A,
            )
        self.assertEqual(len(closed_during_replace), 1)
        self.assertEqual(closed_during_replace, [False])
        self.assertTrue(self.opened.closed)
        self.assertTrue(self.verified.closed)
        self.assertNotEqual(result, expected_registry_sha)

    def test_a_manifest_mismatch_in_the_replace_leaves_the_registry_untouched(self) -> None:
        registry = self.base / "approved-launchers.json"
        old_entry = dict(self.entry)
        old_entry["sha256"] = "22" * 32
        registry.write_bytes(
            updater._canonical({"format_version": 1, "launchers": [old_entry]})
        )
        before = registry.read_bytes()
        with self._patches():
            with self.assertRaisesRegex(ValueError, "launcher_manifest_sha_mismatch"):
                updater._replace_transition_locked(
                    registry_path=registry,
                    receipts_path=self.base / "receipts",
                    bundle=self.bundle,
                    expected_sha256=updater._sha256(before),
                    expected_manifest_sha256=_SHA_B,
                )
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse((self.base / "receipts").exists())

    def _registry_with_old_entry(self) -> tuple[Path, Path, bytes, str]:
        registry = self.base / "approved-launchers.json"
        old_entry = dict(self.entry)
        old_entry["sha256"] = "22" * 32
        registry.write_bytes(
            updater._canonical({"format_version": 1, "launchers": [old_entry]})
        )
        return registry, self.base / "receipts", registry.read_bytes(), updater._sha256(
            registry.read_bytes()
        )

    def _entry_patches(self) -> tuple[ExitStack, Any]:
        stack = ExitStack()
        stack.enter_context(
            patch.object(
                launcher_registry,
                "_create_registry_entry_for_test",
                return_value=dict(self.entry),
            )
        )
        stack.enter_context(
            patch.object(
                launcher_registry,
                "_open_registry_entry_for_test",
                return_value=self.opened,
            )
        )
        loader = stack.enter_context(
            patch.object(
                updater, "load_verified_bundle", return_value=self.verified
            )
        )
        return stack, loader

    def test_validation_defers_the_signer_baseline_and_publishes_it_after_apply(
        self,
    ) -> None:
        registry, receipts, before, registry_sha = self._registry_with_old_entry()
        real_replace = updater._replace

        def replace(target: Path, replacement: Path) -> None:
            self.verified.publish_order.append("replace")
            real_replace(target, replacement)

        stack, loader = self._entry_patches()
        with stack, patch.object(updater, "_replace", side_effect=replace):
            updater._replace_transition_locked(
                registry_path=registry,
                receipts_path=receipts,
                bundle=self.bundle,
                expected_sha256=registry_sha,
                expected_manifest_sha256=_SHA_A,
            )
        self.assertEqual(self.verified.published, 1)
        self.assertEqual(self.verified.publish_order, ["replace", "publish"])
        self.assertIs(loader.call_args.kwargs.get("record_signers"), False)
        self.assertNotEqual(registry.read_bytes(), before)

    def test_a_failed_replace_before_apply_never_publishes_the_candidate_baseline(
        self,
    ) -> None:
        registry, receipts, before, registry_sha = self._registry_with_old_entry()
        stack, loader = self._entry_patches()
        with stack:
            with self.assertRaisesRegex(
                RuntimeError, "launcher_registry_injected_failure"
            ):
                updater._replace_transition_locked(
                    registry_path=registry,
                    receipts_path=receipts,
                    bundle=self.bundle,
                    expected_sha256=registry_sha,
                    expected_manifest_sha256=_SHA_A,
                    fail_at="before_apply",
                )
        self.assertEqual(self.verified.published, 0)
        self.assertEqual(registry.read_bytes(), before)
        self.assertIs(loader.call_args.kwargs.get("record_signers"), False)

    def test_a_failure_after_apply_publishes_the_candidate_baseline(self) -> None:
        # The row applied and verified before committed.json failed: the
        # registry names the candidate, so its baseline is the one to record.
        registry, receipts, before, registry_sha = self._registry_with_old_entry()
        stack, _loader = self._entry_patches()
        with stack:
            with self.assertRaisesRegex(
                RuntimeError, "launcher_registry_injected_failure"
            ):
                updater._replace_transition_locked(
                    registry_path=registry,
                    receipts_path=receipts,
                    bundle=self.bundle,
                    expected_sha256=registry_sha,
                    expected_manifest_sha256=_SHA_A,
                    fail_at="after_apply",
                )
        self.assertEqual(self.verified.published, 1)
        self.assertNotEqual(registry.read_bytes(), before)


class _RenewBase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        renewal._reset_cooldown()
        self._localappdata = patch.dict(
            os.environ, {"LOCALAPPDATA": str(self.base / "localappdata")}
        )
        self._localappdata.start()
        self.addCleanup(self._localappdata.stop)
        self.fixture = Fixture(self.base)
        self.registry = self.base / "approved-launchers.json"
        self.registry.write_bytes(b'{\n  "format_version": 1,\n  "launchers": []\n}\n')
        self.registry_before = self.registry.read_bytes()
        self.lock = self.base / "approved-launchers.lock"
        self.lock.write_bytes(b"lock\n")
        self.receipts = self.base / "receipts"
        self.iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        self.other_policy = _materialize_policy("launcher-policy-host.json", self.base)
        self.replaced: list[dict[str, object]] = []
        self.build_outputs: list[Path] = []
        self.candidate_sha: str | None = None
        # The staging build now needs the private policy temp (P1-A ronda 3).
        # CI's Windows runners use CPython 3.11.9, which the CVE-2024-4030
        # guard refuses; these tests exercise the staged renewal, not the
        # guard floor (PrivatePolicyDirectoryDaclTest does the same).
        self._usable = patch.object(
            renewal, "_policy_temp_usable", return_value=True
        )
        self._usable.start()
        self.addCleanup(self._usable.stop)

    def _build(
        self,
        tools: Path,
        *,
        manifest: object = None,
        policy_path: object = None,
        policy_bytes: object = None,
        output: Path | None = None,
        **_: object,
    ) -> int:
        self.build_outputs.append(output)  # type: ignore[arg-type]
        if output is not None:
            self.fixture.candidate_at(output)
            if self.reject_policy:
                self.candidate_sha = self.fixture.reseal_at(
                    output, policy=self.other_policy
                )
            else:
                self.candidate_sha = self.fixture.reseal_at(output)
        else:
            if self.reject_policy:
                self.candidate_sha = self.fixture.reseal_current(
                    policy=self.other_policy
                )
            else:
                self.candidate_sha = self.fixture.reseal_current()
        return 0

    reject_policy = False

    def _replace(self, **kwargs: object) -> str:
        self.replaced.append(dict(kwargs))
        return "AA" * 32

    def renew(self, **overrides: Any) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "reason": "test",
            "bundle_root": self.fixture.root,
            "registry_path": self.registry,
            "lock_path": self.lock,
            "receipts_path": self.receipts,
            "tools_root": self.fixture.tools,
            "journal": self.fixture.rows(),
            "signer": lambda path: None,
            "build_contract": lambda contract, tools: None,
            "environment": lambda: None,
            "sleep_fn": lambda seconds: None,
            "stability_interval_s": 0.0,
            "run_build": self._build,
            "replace": self._replace,
        }
        kwargs.update(overrides)
        with ExitStack() as stack:
            for item in self.fixture.patches():
                stack.enter_context(item)
            stack.enter_context(
                patch.dict(os.environ, {"LOCALAPPDATA": str(self.fixture.local)})
            )
            return renewal.renew(**kwargs)  # type: ignore[arg-type]

    def ready(self) -> None:
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")

    def active_snapshot(self) -> dict[str, bytes]:
        return {
            name: (self.fixture.root / name).read_bytes()
            for name in ("closure-manifest.json", "app.pyz")
        }

    def _entry(self, launcher_id: str, tree: Path) -> dict[str, object]:
        """The registry row that names ``tree``."""
        return launcher_registry._create_registry_entry_for_test(
            launcher_id, tree, "dayz-test-launcher.exe"
        )

    def _write_registry(self, *entries: dict[str, object]) -> bytes:
        raw = _canonical({"format_version": 1, "launchers": list(entries)})
        self.registry.write_bytes(raw)
        return raw

    def _name_active_bundle(self) -> None:
        """The launcher and the registry row an installed bundle has."""
        (self.fixture.root / "dayz-test-launcher.exe").write_bytes(b"MZ old\n")
        self.registry_before = self._write_registry(
            self._entry("dayz-test-v1", self.fixture.root)
        )

    def _previous(self) -> Path:
        return self.fixture.root.with_name(self.fixture.root.name + ".previous")


class StagedBuildTest(_RenewBase):
    """P0-B: build in staging, verify, publish keeping .previous until CAS."""

    def test_the_build_receives_a_staging_output_and_the_approved_sha_is_pinned(self) -> None:
        self.ready()
        original_manifest = self.active_snapshot()["closure-manifest.json"]

        result = self.renew(policy_path=self.iso_policy)

        self.assertEqual(result["status"], "renewed", result)
        self.assertEqual(len(self.build_outputs), 1)
        output = self.build_outputs[0]
        self.assertIsInstance(output, Path)
        self.assertNotEqual(output, self.fixture.root)
        self.assertFalse(output.exists())  # the staging tree is gone
        self.assertEqual(len(self.replaced), 1)
        self.assertEqual(len(self.replaced), 1)  # replace ran once
        self.assertEqual(
            self.replaced[0]["expected_manifest_sha256"],
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
        )
        self.assertNotEqual(
            (self.fixture.root / "closure-manifest.json").read_bytes(),
            original_manifest,
        )
        # The previous bundle was removed only after the commit.
        self.assertFalse(
            self.fixture.root.with_name(self.fixture.root.name + ".previous").exists()
        )

    def test_the_staging_tree_is_built_in_a_private_directory_not_shared_temp(self) -> None:
        """P1-A: the staging root is private, under LOCALAPPDATA (not %TEMP%)."""
        self.ready()
        canary = self.base / "shared-temp"
        canary.mkdir()
        observed: dict[str, object] = {}
        real_build = self._build

        def probing_build(
            tools: Path,
            *,
            manifest: object = None,
            policy_path: object = None,
            policy_bytes: object = None,
            output: Path | None = None,
            **_: object,
        ) -> int:
            assert output is not None
            root = output.parent
            observed["output"] = output
            observed["root"] = root
            code = real_build(
                tools,
                manifest=manifest,
                policy_path=policy_path,
                policy_bytes=policy_bytes,
                output=output,
            )
            if os.name == "nt":
                observed["sddl"] = authority_owner_helpers.security_sddl(root)
                observed["owner"] = authority_owner_helpers.owner_sid(root)
            else:
                info = os.lstat(root)
                observed["mode"] = stat.S_IMODE(info.st_mode)
                observed["uid"] = info.st_uid
            observed["canary_during"] = list(canary.iterdir())
            return code

        with patch.object(tempfile, "gettempdir", return_value=str(canary)):
            result = self.renew(policy_path=self.iso_policy, run_build=probing_build)

        self.assertEqual(result["status"], "renewed", result)
        root = Path(str(observed["root"]))
        output = Path(str(observed["output"]))
        self.assertFalse(output.exists())
        self.assertFalse(root.exists())
        if os.name == "nt":
            self.assertEqual(observed["canary_during"], [])
            self.assertEqual(list(canary.iterdir()), [])
            sid = host_config._windows_current_user_sid()
            self.assertIsNotNone(sid)
            self.assertEqual(observed["owner"], sid)
            sddl = str(observed["sddl"])
            self.assertIn("D:P(", sddl)
            parsed = [
                ace.split(";") for ace in re.findall(r"\(([^()]*)\)", sddl)
            ]
            user_token = host_config._windows_current_user_sddl_owner()
            self.assertEqual({fields[5] for fields in parsed}, {user_token, "SY"})
            self.assertNotIn("WD", [fields[5] for fields in parsed])
            self.assertTrue(
                str(root).lower().startswith(str(self.fixture.local).lower())
            )
            self.assertFalse(str(output).lower().startswith(str(canary).lower()))
            self.assertFalse(str(root).lower().startswith(str(canary).lower()))
        else:
            policy_root = root.parent
            self.assertEqual(
                policy_root.name,
                f"{renewal._POLICY_TEMP_ROOT_PREFIX}{os.getuid()}",
            )
            self.assertEqual(observed["canary_during"], [policy_root])
            self.assertEqual(list(canary.iterdir()), [policy_root])
            self.assertEqual(observed["mode"], 0o700)
            self.assertEqual(observed["uid"], os.getuid())
            self.assertNotEqual(root.parent, canary)

    def test_a_private_staging_directory_refusal_happens_before_the_build(self) -> None:
        """P1-A: no private root, no build: refuse with the policy token."""
        self.ready()
        before = self.active_snapshot()
        canary = self.base / "shared-temp"
        canary.mkdir()

        with patch.object(
            renewal,
            "_private_policy_directory",
            side_effect=renewal.RenewalRefused("policy_temp_not_private"),
        ), patch.object(tempfile, "gettempdir", return_value=str(canary)):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                self.renew(policy_path=self.iso_policy)

        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        self.assertEqual(self.build_outputs, [])
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.active_snapshot(), before)
        self.assertEqual(self.registry.read_bytes(), self.registry_before)
        self.assertEqual(list(canary.iterdir()), [])

    def test_a_staged_candidate_altered_after_verify_is_not_published(self) -> None:
        """P1-B: the fingerprint must match approved_sha before publishing."""
        self.ready()
        self._name_active_bundle()
        before = self.active_snapshot()
        import build_native_launcher as builder

        real_fingerprint = builder._artifact_fingerprint
        observed: dict[str, object] = {}

        def tampered_fingerprint(tree: Path) -> dict[str, str]:
            manifest = json.loads((tree / "closure-manifest.json").read_bytes())
            manifest["request_policy_sha256"] = "00" * 32
            (tree / "closure-manifest.json").write_bytes(_canonical(manifest))
            observed["tampered_sha"] = _sha(
                (tree / "closure-manifest.json").read_bytes()
            )
            return real_fingerprint(tree)

        with patch.object(
            builder, "_artifact_fingerprint", side_effect=tampered_fingerprint
        ), patch.object(
            builder, "_publish_bundle", wraps=builder._publish_bundle
        ) as publish:
            with self.assertRaises(renewal.RenewalIncomplete) as caught:
                self.renew(policy_path=self.iso_policy)

        self.assertEqual(caught.exception.reason, "launcher_manifest_sha_mismatch")
        self.assertEqual(caught.exception.phase, "verify")
        self.assertFalse(caught.exception.registry_applied)
        self.assertFalse(caught.exception.restored)
        publish.assert_not_called()
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.active_snapshot(), before)
        self.assertFalse(self._previous().exists())
        self.assertNotEqual(observed["tampered_sha"], self.candidate_sha)

    def test_a_verify_rejection_leaves_the_active_bundle_and_registry_untouched(self) -> None:
        self.ready()
        before = self.active_snapshot()
        self.reject_policy = True

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy)

        self.assertEqual(caught.exception.phase, "verify")
        self.assertEqual(caught.exception.reason, "build_sealed_unapproved_policy")
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), self.registry_before)
        self.assertFalse(self.receipts.exists())
        self.assertEqual(self.active_snapshot(), before)
        self.assertFalse(
            self.fixture.root.with_name(self.fixture.root.name + ".previous").exists()
        )
        self.assertFalse(self.build_outputs[0].exists())

    def test_a_failed_replace_restores_the_previous_bundle(self) -> None:
        self.ready()
        self._name_active_bundle()
        before = self.active_snapshot()

        def failing_replace(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            raise RuntimeError("launcher_registry_injected_failure")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=failing_replace)

        self.assertEqual(caught.exception.phase, "replace")
        self.assertTrue(caught.exception.restored)
        self.assertFalse(caught.exception.registry_applied)
        self.assertEqual(len(self.replaced), 1)
        self.assertEqual(
            self.replaced[0]["expected_manifest_sha256"], self.candidate_sha
        )
        self.assertNotEqual(self.candidate_sha, _sha(before["closure-manifest.json"]))
        # The old bundle is active again and the registry still names it.
        self.assertEqual(self.active_snapshot(), before)
        self.assertEqual(self.registry.read_bytes(), self.registry_before)
        self.assertFalse(
            self.fixture.root.with_name(self.fixture.root.name + ".previous").exists()
        )
        self.assertFalse(
            self.fixture.root.with_name(self.fixture.root.name + ".rejected").exists()
        )
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertIn("previous bundle was restored", step)
        self.assertNotIn("replace-dayz-test-v1", step)
        self.assertNotIn("The bundle is new", step)

    def test_a_cas_mismatch_twice_also_restores_the_previous_bundle(self) -> None:
        self.ready()
        self._name_active_bundle()
        before = self.active_snapshot()

        def cas_failing(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            raise RuntimeError("launcher_registry_cas_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=cas_failing)

        self.assertEqual(caught.exception.phase, "cas")
        self.assertTrue(caught.exception.restored)
        self.assertEqual(len(self.replaced), 2)
        self.assertEqual(self.active_snapshot(), before)
        self.assertFalse(
            self.fixture.root.with_name(self.fixture.root.name + ".previous").exists()
        )
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertIn("previous bundle was restored", step)
        self.assertNotIn("replace-dayz-test-v1", step)

    def test_a_replace_that_applied_the_row_before_failing_keeps_the_candidate(
        self,
    ) -> None:
        self.ready()
        before = self.active_snapshot()

        def applied_then_failed(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            # The row applied and verified; writing committed.json failed.
            self._write_registry(self._entry("dayz-test-v1", self.fixture.root))
            raise RuntimeError("launcher_registry_injected_failure")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=applied_then_failed)

        self.assertEqual(caught.exception.phase, "replace")
        self.assertFalse(caught.exception.restored)
        self.assertTrue(caught.exception.registry_applied)
        # The registry names the candidate, so the candidate stays active and
        # the kept previous tree is discarded instead of restored.
        self.assertNotEqual(self.registry.read_bytes(), self.registry_before)
        self.assertEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            self.candidate_sha,
        )
        self.assertNotEqual(self.active_snapshot(), before)
        self.assertFalse(
            self.fixture.root.with_name(self.fixture.root.name + ".previous").exists()
        )
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertIn("registry row already names the new bundle", step)
        self.assertNotIn("replace-dayz-test-v1", step)
        self.assertNotIn("was restored", step)

    def test_a_manifest_sha_mismatch_does_not_ask_for_a_replace(self) -> None:
        incomplete = renewal.RenewalIncomplete(
            "launcher_manifest_sha_mismatch",
            phase="replace",
            before="DD" * 32,
            after="EE" * 32,
            restored=False,
            registry_applied=False,
        )
        step = updater._renewal_incomplete_next_step(incomplete)
        self.assertNotIn("replace-dayz-test-v1", step)
        self.assertNotIn("The bundle is new", step)
        self.assertIn("approved", step)
        self.assertIn("doctor", step)
        self.assertIn("build_native_launcher.py --offline --verify-reproducible", step)

    def _change_active_manifest(self) -> None:
        manifest = json.loads(
            (self.fixture.root / "closure-manifest.json").read_bytes()
        )
        manifest["request_policy_sha256"] = "00" * 32
        (self.fixture.root / "closure-manifest.json").write_bytes(
            _canonical(manifest)
        )

    def test_a_changed_active_bundle_is_a_manifest_sha_mismatch_and_is_not_registered(
        self,
    ) -> None:
        """(P1) The pinned replace refuses a tree another publish replaced.

        The active manifest sha is no longer the approved one, so no restore
        happens either: the tree on disk is not the verified candidate, and the
        next step must not tell the operator to register it.
        """
        self.ready()
        self._name_active_bundle()

        def changed_then_mismatch(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            self._change_active_manifest()
            raise ValueError("launcher_manifest_sha_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=changed_then_mismatch)

        self.assertEqual(caught.exception.reason, "launcher_manifest_sha_mismatch")
        self.assertEqual(caught.exception.phase, "replace")
        self.assertFalse(caught.exception.registry_applied)
        self.assertFalse(caught.exception.restored)
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertNotIn("replace-dayz-test-v1", step)
        self.assertNotIn("The bundle is new", step)

    def test_a_swapped_active_bundle_naming_row_is_not_registry_applied(self) -> None:
        """P2: the row naming tree B is not 'applied' when B is not approved."""
        self.ready()
        self._name_active_bundle()
        before = self.active_snapshot()
        old_sha = _sha(before["closure-manifest.json"])
        previous = self._previous()

        def swapped_bundle_then_mismatch(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            # Another writer out of the lock replaced the active tree with B
            # and wrote the row naming B; the replace fails on the manifest
            # sha of the active tree.
            self._change_active_manifest()
            self._write_registry(self._entry("dayz-test-v1", self.fixture.root))
            raise ValueError("launcher_manifest_sha_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(
                policy_path=self.iso_policy, replace=swapped_bundle_then_mismatch
            )

        self.assertEqual(caught.exception.reason, "launcher_manifest_sha_mismatch")
        self.assertEqual(caught.exception.phase, "replace")
        self.assertFalse(caught.exception.registry_applied)
        self.assertFalse(caught.exception.restored)
        self.assertTrue(previous.is_dir())
        self.assertEqual(
            _sha((previous / "closure-manifest.json").read_bytes()), old_sha
        )
        self.assertNotEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            self.candidate_sha,
        )

    def test_a_second_failure_after_a_cas_mismatch_reports_its_own_reason(self) -> None:
        """(P1) The CAS retry used to mask the second failure's token."""
        self.ready()
        self._name_active_bundle()

        def cas_then_mismatch(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            if len(self.replaced) == 1:
                raise RuntimeError("launcher_registry_cas_mismatch")
            self._change_active_manifest()
            raise ValueError("launcher_manifest_sha_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=cas_then_mismatch)

        self.assertEqual(len(self.replaced), 2)
        self.assertEqual(caught.exception.reason, "launcher_manifest_sha_mismatch")
        self.assertEqual(caught.exception.phase, "cas")
        self.assertFalse(caught.exception.restored)
        self.assertFalse(caught.exception.registry_applied)
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertNotIn("replace-dayz-test-v1", step)
        self.assertNotIn("The bundle is new", step)

    def test_a_second_cas_mismatch_keeps_the_cas_reason(self) -> None:
        self.ready()
        self._name_active_bundle()

        def cas_twice(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            raise RuntimeError("launcher_registry_cas_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=cas_twice)

        self.assertEqual(len(self.replaced), 2)
        self.assertEqual(caught.exception.reason, "launcher_registry_cas_mismatch")
        self.assertEqual(caught.exception.phase, "cas")
        self.assertTrue(caught.exception.restored)

    def _other_launcher(self) -> Path:
        path = self.base / "dayz-test-other"
        path.mkdir(exist_ok=True)
        (path / "dayz-test-launcher.exe").write_bytes(b"MZ other\n")
        return path

    def test_a_non_cas_failure_while_another_row_changes_restores_the_previous_bundle(
        self,
    ) -> None:
        # The registry bytes moved (another launcher's row) while the
        # dayz-test-v1 row still named the old bundle. Reading the whole-file
        # hash as "row applied" deleted .previous and left the unregistered
        # candidate active.
        self.ready()
        self._name_active_bundle()
        old_row = self._entry("dayz-test-v1", self.fixture.root)
        other = self._other_launcher()
        self.registry_before = self._write_registry(
            old_row, self._entry("dayz-test-other", other)
        )
        before = self.active_snapshot()

        def failing_replace(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            (other / "dayz-test-launcher.exe").write_bytes(b"MZ other v2\n")
            self._write_registry(old_row, self._entry("dayz-test-other", other))
            raise RuntimeError("launcher_registry_injected_failure")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=failing_replace)

        self.assertEqual(caught.exception.phase, "replace")
        self.assertFalse(caught.exception.registry_applied)
        self.assertTrue(caught.exception.restored)
        self.assertEqual(self.active_snapshot(), before)
        row = renewal._registry_row(self.registry)
        assert row is not None
        self.assertTrue(renewal._row_names_tree(row, self.fixture.root, with_root=True))
        self.assertFalse(self._previous().exists())
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertIn("previous bundle was restored", step)
        self.assertNotIn("already names the new bundle", step)

    def test_a_double_cas_mismatch_while_another_row_changes_restores_the_previous_bundle(
        self,
    ) -> None:
        # Both replaces answer launcher_registry_cas_mismatch after an unlocked
        # writer edited another row. The dayz-test-v1 row never stopped naming
        # the old bundle: it goes back and .previous is not deleted.
        self.ready()
        self._name_active_bundle()
        old_row = self._entry("dayz-test-v1", self.fixture.root)
        other = self._other_launcher()
        self.registry_before = self._write_registry(
            old_row, self._entry("dayz-test-other", other)
        )
        before = self.active_snapshot()

        def cas_with_other_row_edits(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            version = len(self.replaced)
            (other / "dayz-test-launcher.exe").write_bytes(
                f"MZ other {version}\n".encode("ascii")
            )
            self._write_registry(old_row, self._entry("dayz-test-other", other))
            raise RuntimeError("launcher_registry_cas_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=cas_with_other_row_edits)

        self.assertEqual(caught.exception.phase, "cas")
        self.assertEqual(len(self.replaced), 2)
        self.assertFalse(caught.exception.registry_applied)
        self.assertTrue(caught.exception.restored)
        self.assertEqual(self.active_snapshot(), before)
        row = renewal._registry_row(self.registry)
        assert row is not None
        self.assertTrue(renewal._row_names_tree(row, self.fixture.root, with_root=True))
        self.assertFalse(self._previous().exists())
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertIn("previous bundle was restored", step)
        self.assertNotIn("already names the new bundle", step)

    def test_a_cas_retry_that_finds_the_row_already_naming_the_candidate_keeps_it(
        self,
    ) -> None:
        # The writer committed the row naming the candidate between the two
        # replaces; the retry answers launcher_registry_replace_unchanged.
        # Restoring the old bundle would overwrite the tree the row names.
        self.ready()
        self._name_active_bundle()
        before = self.active_snapshot()

        def cas_then_unchanged(**kwargs: object) -> str:
            self.replaced.append(dict(kwargs))
            if len(self.replaced) == 1:
                self._write_registry(self._entry("dayz-test-v1", self.fixture.root))
                raise RuntimeError("launcher_registry_cas_mismatch")
            raise RuntimeError("launcher_registry_replace_unchanged")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, replace=cas_then_unchanged)

        self.assertEqual(caught.exception.phase, "cas")
        self.assertEqual(len(self.replaced), 2)
        self.assertTrue(caught.exception.registry_applied)
        self.assertFalse(caught.exception.restored)
        self.assertEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            self.candidate_sha,
        )
        self.assertNotEqual(self.active_snapshot(), before)
        row = renewal._registry_row(self.registry)
        assert row is not None
        self.assertTrue(renewal._row_names_tree(row, self.fixture.root, with_root=True))
        self.assertFalse(self._previous().exists())
        step = updater._renewal_incomplete_next_step(caught.exception)
        self.assertIn("registry row already names the new bundle", step)
        self.assertNotIn("was restored", step)


class LeftoverRejectedTreeTest(_RenewBase):
    """A `.rejected` tree a failed restore could not remove is cleaned by the next publish."""

    def test_a_publish_removes_a_leftover_rejected_tree(self) -> None:
        import build_native_launcher as builder

        self.ready()
        staging = self.base / "staging" / self.fixture.root.name
        self.fixture.candidate_at(staging)
        self.fixture.reseal_at(staging)
        rejected = self.fixture.root.with_name(self.fixture.root.name + ".rejected")
        rejected.mkdir()
        (rejected / "app.pyz").write_bytes(b"leftover")

        builder._publish_bundle(
            staging,
            self.fixture.root,
            builder._artifact_fingerprint(staging),
            keep_previous=False,
            verify_copy=False,
        )

        self.assertFalse(rejected.exists())


class InterruptedPublishRecoveryTest(_RenewBase):
    """R3: a renewal killed between the publish and the registry replace.

    With P0-B the old bundle stays in ``.previous`` until the replace commits,
    so a process killed there leaves the candidate at the active path and the
    registry row still describing the bundle in ``.previous``. The next start
    refuses that row (the active path is a new directory) and classify() of
    the candidate answers already_fresh: the next renewal has to put the tree
    the registry still names back and renew from there.
    """

    def _registry_naming(self, tree: Path) -> bytes:
        entry = launcher_registry._create_registry_entry_for_test(
            "dayz-test-v1", tree, "dayz-test-launcher.exe"
        )
        return _canonical({"format_version": 1, "launchers": [entry]})

    def _crash_after_publish(self) -> dict[str, dict[str, object]]:
        """Candidate active, old bundle kept in .previous, registry naming it."""
        self.ready()
        (self.fixture.root / "dayz-test-launcher.exe").write_bytes(b"MZ old\n")
        old_rows = self.fixture.rows()
        self.registry.write_bytes(self._registry_naming(self.fixture.root))
        self.registry_before = self.registry.read_bytes()
        staging = self.base / "crashed-staging" / self.fixture.root.name
        self.fixture.candidate_at(staging)
        self.candidate_sha = self.fixture.reseal_at(staging)
        import build_native_launcher as builder

        builder._publish_bundle(
            staging,
            self.fixture.root,
            builder._artifact_fingerprint(staging),
            keep_previous=True,
            verify_copy=False,
        )
        self.assertTrue(self._previous().is_dir())
        return old_rows

    def test_a_renewal_killed_after_the_publish_restores_the_previous_bundle(self) -> None:
        old_rows = self._crash_after_publish()
        old_sha = _sha(
            (self._previous() / "closure-manifest.json").read_bytes()
        )

        result = self.renew(policy_path=self.iso_policy, journal=old_rows)

        # classify() ran on the restored bundle, not on the unregistered
        # candidate: the renewal built and replaced from there.
        self.assertEqual(result["status"], "renewed", result)
        self.assertEqual(result["manifest_sha256_before"], old_sha)
        self.assertEqual(result["manifest_sha256_after"], self.candidate_sha)
        self.assertEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            self.candidate_sha,
        )
        self.assertFalse(self._previous().exists())

    def test_a_renewal_killed_between_the_two_renames_restores_the_previous_bundle(
        self,
    ) -> None:
        old_rows = self._crash_after_publish()
        old_sha = _sha(
            (self._previous() / "closure-manifest.json").read_bytes()
        )
        # Killed after the active path became .previous and before the copy
        # became the active path: nothing at the path the registry names.
        shutil.rmtree(self.fixture.root)

        result = self.renew(policy_path=self.iso_policy, journal=old_rows)

        self.assertEqual(result["status"], "renewed", result)
        self.assertEqual(result["manifest_sha256_before"], old_sha)
        self.assertEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            self.candidate_sha,
        )
        self.assertFalse(self._previous().exists())

    def test_a_renewal_killed_after_the_commit_keeps_the_candidate(self) -> None:
        self._crash_after_publish()
        self.registry.write_bytes(self._registry_naming(self.fixture.root))
        candidate = self.candidate_sha

        result = self.renew(policy_path=self.iso_policy)

        self.assertEqual(result["status"], "already_fresh", result)
        self.assertEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            candidate,
        )
        # The committed candidate stays active; the stale tree is discarded.
        self.assertFalse(self._previous().exists())

    def test_a_dry_run_does_not_touch_the_interrupted_state(self) -> None:
        old_rows = self._crash_after_publish()
        candidate = self.candidate_sha

        result = self.renew(policy_path=self.iso_policy, journal=old_rows, dry_run=True)

        self.assertEqual(result["status"], "already_fresh", result)
        self.assertTrue(self._previous().is_dir())
        self.assertEqual(
            _sha((self.fixture.root / "closure-manifest.json").read_bytes()),
            candidate,
        )
        self.assertEqual(self.registry.read_bytes(), self.registry_before)

    def test_a_refused_restore_is_not_answered_as_already_fresh(self) -> None:
        # A holder of the unregistered candidate keeps the restore from moving
        # it: continuing to classify() would answer already_fresh (exit 0)
        # while launches stay broken.
        old_rows = self._crash_after_publish()
        import build_native_launcher as builder

        held = builder.BundleInUseError(
            "removing",
            self._previous(),
            10.0,
            None,
            "test",
            PermissionError(13, "held"),
        )
        with patch.object(
            builder, "restore_previous_bundle", side_effect=held
        ):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                self.renew(policy_path=self.iso_policy, journal=old_rows)

        self.assertEqual(caught.exception.reason, "bundle_in_use")
        self.assertTrue(self._previous().is_dir())


class DoctorPolicyNextStep551Test(unittest.TestCase):
    """P2: doctor --policy points at the local CLI with the same --policy."""

    def _diagnosis(self, policy: Path | None) -> dict[str, object]:
        verdict = {"renewable": True, "reasons": [], "policy": None}
        with patch.object(renewal, "classify", return_value=verdict):
            if policy is None:
                return doctor._renewal_diagnosis(Path("C:/bundle"))
            return doctor._renewal_diagnosis(Path("C:/bundle"), policy_path=policy)

    def test_an_explicit_policy_names_the_local_cli_with_the_same_document(self) -> None:
        policy = Path("C:/some/launcher-policy.json")
        step = str(self._diagnosis(policy)["next_step"])
        self.assertIn(
            "python -m dayz_mcp.launcher_registry_update renew-native "
            f"--policy {policy}",
            step,
        )
        self.assertIn("daemon", step)
        self.assertNotIn("launcher_renew", step)

    def test_without_an_explicit_policy_the_daemon_advice_stays(self) -> None:
        step = str(self._diagnosis(None)["next_step"])
        self.assertIn("dayz_test_run", step)
        self.assertIn("launcher_renew", step)

    def test_a_policy_path_with_spaces_is_quoted_for_copy_and_paste(self) -> None:
        policy = Path("C:/Program Files/DayZ/launcher policy.json")
        step = str(self._diagnosis(policy)["next_step"])
        self.assertIn(f'--policy "{policy}"', step)
        with patch.object(renewal, "classify", side_effect=RuntimeError("boom")):
            result = doctor._renewal_diagnosis(Path("C:/bundle"), policy_path=policy)
        self.assertIn(f'--policy "{policy}"', str(result["next_step"]))


class PolicyTempGuard551Test(unittest.TestCase):
    """P2-D: the guard decides by version; 3.13.0b2 and 3.14 pre-releases pass."""

    def test_313_beta_and_314_prereleases_carry_the_fix(self) -> None:
        usable = renewal._policy_temp_usable_for
        self.assertTrue(usable((3, 13, 0, "beta"), "nt"))
        self.assertTrue(usable((3, 14, 0, "alpha"), "nt"))
        self.assertFalse(usable((3, 13, 0, "alpha"), "nt"))
        self.assertFalse(usable((3, 11, 9, "final"), "nt"))
        self.assertFalse(usable((3, 12, 3, "final"), "nt"))
        self.assertTrue(usable((3, 11, 10, "final"), "nt"))
        self.assertTrue(usable((3, 12, 4, "final"), "nt"))


@unittest.skipUnless(os.name == "nt", "Windows DACL hardening")
class PrivatePolicyDirectoryDaclTest(unittest.TestCase):
    """DACL hardening: explicit owner, protected DACL, collision, cleanup.

    The DACL is read back with an INDEPENDENT query (always
    ``tests.authority_owner_helpers.security_sddl`` / ``owner_sid``, never the
    production verifier). ``_ACE_RE`` parses the SDDL itself.
    """

    _ACE_RE = re.compile(r"\(([^()]*)\)")

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.local = self.base / "localappdata"
        self.local.mkdir()
        self._env = patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local),
                "TEMP": str(self.base / "shared-temp"),
                "TMP": str(self.base / "shared-temp"),
                "TMPDIR": str(self.base / "shared-temp"),
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        (self.base / "shared-temp").mkdir()
        self.root = self.local / "DayZ_MCP" / renewal._POLICY_TEMP_ROOT_NAME
        # These tests exercise the DACL creation/verification, not the
        # interpreter floor: CI runs the matrix on 3.11.9, which the real
        # guard refuses on Windows (CVE-2024-4030). The refusal itself is
        # covered by PolicyTempGuardTest and test_launcher_signers_1213_delta.
        self._usable = patch.object(renewal, "_policy_temp_usable", return_value=True)
        self._usable.start()
        self.addCleanup(self._usable.stop)

    def _current_sid(self) -> str:
        sid = host_config._windows_current_user_sid()
        assert sid is not None
        return sid

    def _extra_ace_sddl(self) -> str:
        sid = self._current_sid()
        return f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FR;;;WD)"

    def test_the_directory_has_the_explicit_owner_and_the_protected_dacl(self) -> None:
        directory = renewal._private_policy_directory()
        try:
            sid = self._current_sid()
            self.assertEqual(authority_owner_helpers.owner_sid(directory), sid)
            sddl = authority_owner_helpers.security_sddl(directory)
            # Protected header: D:P followed by exactly our two ACEs.
            self.assertIn("D:P(", sddl)
            aces = self._ACE_RE.findall(sddl)
            self.assertEqual(len(aces), 2, sddl)
            parsed = [ace.split(";") for ace in aces]
            self.assertEqual({fields[0] for fields in parsed}, {"A"})
            self.assertEqual({fields[1] for fields in parsed}, {"OICI"})
            self.assertEqual({fields[2] for fields in parsed}, {"FA"})
            # Windows renders some account SIDs as SDDL aliases: the built-in
            # Administrator (RID 500, how CI runners run) is ``LA`` in both
            # the owner and the ACE trustee. Compare against that same
            # round-tripped form, not the S-1-5-... string.
            user_token = host_config._windows_current_user_sddl_owner()
            self.assertIsNotNone(user_token)
            self.assertEqual(
                {fields[5] for fields in parsed}, {user_token, "SY"}
            )
            self.assertNotIn("WD", [fields[5] for fields in parsed])
            # ... and it sits under LOCALAPPDATA, never in the shared temp.
            self.assertTrue(
                str(directory).lower().startswith(str(self.root).lower())
            )
            self.assertEqual(list((self.base / "shared-temp").iterdir()), [])
        finally:
            renewal._discard_private_directory(directory)

    def test_a_protected_dacl_with_an_extra_ace_is_refused_and_root_is_kept(self) -> None:
        authority_owner_helpers.create_directory_with_sddl(
            self.root, self._extra_ace_sddl()
        )
        with self.assertRaises(renewal.RenewalRefused) as caught:
            renewal._private_policy_directory()
        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        # Pre-existing root was not ours: it is kept, and no run dir was made.
        self.assertTrue(self.root.is_dir())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(list((self.base / "shared-temp").iterdir()), [])

    def test_a_missing_localappdata_is_refused_without_using_shared_temp(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOCALAPPDATA", None)
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._private_policy_directory()
        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        self.assertEqual(list((self.base / "shared-temp").iterdir()), [])

    def test_a_newly_created_root_that_fails_verification_is_removed(self) -> None:
        with patch.object(
            renewal, "_windows_policy_directory_private", return_value=False
        ):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._private_policy_directory()
        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        self.assertFalse(self.root.exists())

    def test_a_verification_read_error_cleans_the_created_root_before_refusing(self) -> None:
        with patch.object(
            renewal,
            "_windows_policy_directory_private",
            side_effect=OSError("read failed"),
        ):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._private_policy_directory()
        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        self.assertFalse(self.root.exists())

    def test_a_run_directory_that_fails_verification_is_removed(self) -> None:
        # A valid root already exists; only the per-run directory check fails.
        sddl = renewal._windows_policy_directory_sddl()
        assert sddl is not None
        self.root.parent.mkdir(parents=True, exist_ok=True)
        renewal._windows_create_policy_directory(self.root, sddl)
        real = renewal._windows_policy_directory_private

        def private(path: Path) -> bool:
            if path == self.root:
                return real(path)
            return False

        with patch.object(
            renewal, "_windows_policy_directory_private", side_effect=private
        ):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._private_policy_directory()
        self.assertEqual(caught.exception.reason, "policy_temp_not_private")
        self.assertTrue(self.root.is_dir())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_an_existing_run_name_is_a_collision_and_is_retried(self) -> None:
        sddl = renewal._windows_policy_directory_sddl()
        assert sddl is not None
        self.root.parent.mkdir(parents=True, exist_ok=True)
        renewal._windows_create_policy_directory(self.root, sddl)
        real_create = renewal._windows_create_policy_directory
        attempts = {"run": 0}

        def create(path: Path, value: str) -> str:
            if path.parent == self.root:
                attempts["run"] += 1
                if attempts["run"] == 1:
                    return "exists"
            return real_create(path, value)

        with patch.object(
            renewal, "_windows_create_policy_directory", side_effect=create
        ):
            directory = renewal._private_policy_directory()
        try:
            self.assertEqual(attempts["run"], 2)
            self.assertEqual(directory.parent, self.root)
        finally:
            renewal._discard_private_directory(directory)

    def test_create_directory_reports_a_collision_instead_of_success(self) -> None:
        sddl = renewal._windows_policy_directory_sddl()
        assert sddl is not None
        path = self.base / "collision"
        self.assertEqual(renewal._windows_create_policy_directory(path, sddl), "created")
        self.assertEqual(renewal._windows_create_policy_directory(path, sddl), "exists")


@unittest.skipUnless(os.name == "nt", "Windows handle ownership and CreateFileW flags")
class WindowsPolicyHandleTest(unittest.TestCase):
    """P2: one owner for the policy handle; item 7: the reparse flag is passed."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.policy = _materialize_policy("launcher-policy-iso.json", self.base)

    def test_a_failed_fdopen_closes_the_descriptor_once_and_not_the_handle(self) -> None:
        real_kernel32 = renewal._policy_kernel32()
        closed_handles: list[object] = []

        class _KernelSpy:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_kernel32, name)

            def CloseHandle(self, handle: object) -> Any:
                closed_handles.append(handle)
                return 1

            def GetFileType(self, handle: object) -> int:
                return win32_fileinfo.FILE_TYPE_DISK

        handle = 424242
        closed_descriptors: list[int] = []
        with patch.object(renewal, "_open_policy_handle", return_value=handle), patch.object(
            renewal, "_policy_kernel32", return_value=_KernelSpy()
        ), patch.object(
            renewal,
            "_policy_handle_attributes",
            return_value={
                "reparse_tag": 0,
                "links": 1,
                "directory": False,
                "delete_pending": False,
            },
        ), patch.object(
            renewal, "_take_policy_descriptor", return_value=77
        ), patch.object(
            renewal.os, "close", side_effect=closed_descriptors.append
        ), patch.object(
            renewal.os, "fdopen", side_effect=OSError("fdopen failed")
        ):
            with self.assertRaises(OSError):
                renewal._read_policy_bytes_windows(self.policy)
        self.assertEqual(closed_descriptors, [77])
        self.assertEqual(closed_handles, [])

    def test_a_refusal_before_open_osfhandle_closes_the_handle_once(self) -> None:
        real_kernel32 = renewal._policy_kernel32()
        closed_handles: list[object] = []

        class _KernelSpy:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_kernel32, name)

            def CloseHandle(self, handle: object) -> Any:
                closed_handles.append(handle)
                return 1

        handle = 424243
        with patch.object(renewal, "_open_policy_handle", return_value=handle), patch.object(
            renewal, "_policy_kernel32", return_value=_KernelSpy()
        ), patch.object(renewal, "_policy_handle_attributes", return_value=None):
            with self.assertRaises(ValueError):
                renewal._read_policy_bytes_windows(self.policy)
        self.assertEqual(closed_handles, [handle])

    def test_the_policy_handle_is_opened_without_following_reparse_points(self) -> None:
        real_kernel32 = renewal._policy_kernel32()
        calls: list[tuple[object, ...]] = []

        class _KernelSpy:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_kernel32, name)

            def CreateFileW(self, *args: object) -> Any:
                calls.append(args)
                return real_kernel32.CreateFileW(*args)

        with patch.object(renewal, "_POLICY_KERNEL32", _KernelSpy()):
            raw = renewal._read_policy_bytes(self.policy)
        self.assertEqual(raw, self.policy.read_bytes())
        self.assertEqual(len(calls), 1)
        flags = int(calls[0][5])  # type: ignore[arg-type]
        self.assertTrue(flags & win32_fileinfo.FILE_ATTRIBUTE_NORMAL)
        self.assertTrue(flags & win32_fileinfo.FILE_FLAG_OPEN_REPARSE_POINT)


if __name__ == "__main__":
    unittest.main()
