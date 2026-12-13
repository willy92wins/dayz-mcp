"""1213 r3 delta: what the operator sees, and what the wire never carries.

Four decisions from the closing round, each asserted where it is decided:

(a) ``renew(include_policy=...)``: the ``policy`` report names an ABSOLUTE path,
    so it is published only to a caller that asked for it. The default (the one
    the HTTP/MCP bodies get, because loopback.py passes nothing) carries no
    ``policy`` key and no path at all; the local CLI asks for it.
(b) ``renew-native``'s ``next_step`` for ``phase="verify"``: the candidate was
    rejected after the build and never registered, so the answer is "fix it and
    rebuild", never "run replace-dayz-test-v1".
(c) the policy file itself: a symlink, a reparse point or a shared link is
    ``policy_changed`` (blocking), exactly as the builder refuses to load it.
(d) ``_tokens("")``: the empty string is not a pass. Only ``None`` and an empty
    list are.

Round 5 adds two decisions of its own: (c) now reads the bytes from the SAME
handle whose attributes were checked, opened without following a reparse point
(``os.lstat`` resolves some of them on Windows), and the answer is compared with
the builder's case by case; (d) holds with no keyword at all -- ``_tokens("")``
is ``["answer_invalid"]``.

The fixture is the shared one (tests/native_bundle_helpers.py): a tools root,
the bundle under it and the two DayZ externals, all in a temporary directory.
"""

from __future__ import annotations

import io
import json
import os
import re
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from dayz_mcp import launcher_registry_update as updater
from dayz_mcp import native_bundle_renewal as renewal
from tests.native_bundle_helpers import (
    Fixture,
    _environment,
    _materialize_policy,
    _sha,
)

# Any drive-letter path: the shape that must never reach an agent.
_ABSOLUTE_PATH = re.compile(r"[A-Za-z]:[\\/]")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        renewal._reset_cooldown()


def _classify(fixture: Fixture, **overrides: Any) -> dict[str, Any]:
    """classify() with the guard seams quiet and the journals read off disk."""
    kwargs: dict[str, Any] = {
        "journal": None,
        "policy": lambda manifest, tools: None,
        "environment": lambda: None,
        "signer": lambda path: None,
        "sleep_fn": lambda seconds: None,
        "stability_interval_s": 0.0,
        "tools_root": fixture.tools,
    }
    kwargs.update(overrides)
    with _environment(LOCALAPPDATA=str(fixture.local)), ExitStack() as stack:
        for item in fixture.patches():
            stack.enter_context(item)
        return renewal.classify(fixture.root, **kwargs)  # type: ignore[arg-type]


class _RenewBase(_Base):
    """renew() over a fixture bundle: a fake build, a fake replace."""

    def setUp(self) -> None:
        super().setUp()
        self.fixture = Fixture(self.base)
        self.registry = self.base / "approved-launchers.json"
        self.registry.write_bytes(b'{\n  "format_version": 1,\n  "launchers": []\n}\n')
        self.registry_before = self.registry.read_bytes()
        self.lock = self.base / "approved-launchers.lock"
        self.lock.write_bytes(b"lock\n")
        self.receipts = self.base / "receipts"
        self.replaced: list[dict[str, object]] = []
        self.iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)

    def _replace(self, **kwargs: object) -> str:
        self.replaced.append(dict(kwargs))
        return "AA" * 32

    def _build(self, tools: Path, *, manifest: object = None, policy_path: object = None) -> int:
        """A build that publishes what is on disk now, as the real one does."""
        self.fixture.reseal_current()
        return 0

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
            return renewal.renew(**kwargs)  # type: ignore[arg-type]

    def renew_ready(self) -> None:
        """A bundle sealed with the policy that will be compared, and one drift."""
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")


class PolicyPublicationTest(_RenewBase):
    """(a) the report is published only when the caller asked for it."""

    def test_a_renewed_result_without_the_flag_has_no_policy_and_no_path(self) -> None:
        self.renew_ready()
        result = self.renew(policy_path=self.iso_policy)
        self.assertEqual(result["status"], "renewed", result)
        self.assertNotIn("policy", result)
        dumped = json.dumps(result)
        self.assertNotRegex(dumped, _ABSOLUTE_PATH)
        # The drift is still named -- by basename, as the wire expects.
        self.assertEqual(result["drifted"], ["binarize.exe"])

    def test_a_dry_run_without_the_flag_has_no_policy_and_no_path(self) -> None:
        self.renew_ready()
        result = self.renew(policy_path=self.iso_policy, dry_run=True)
        self.assertEqual(result["status"], "renewable", result.get("reasons"))
        self.assertNotIn("policy", result)
        self.assertNotRegex(json.dumps(result), _ABSOLUTE_PATH)

    def test_an_already_fresh_result_without_the_flag_has_no_policy(self) -> None:
        self.fixture.seal(policy=self.iso_policy)
        result = self.renew(policy_path=self.iso_policy)
        self.assertEqual(result["status"], "already_fresh", result)
        self.assertNotIn("policy", result)
        self.assertNotRegex(json.dumps(result), _ABSOLUTE_PATH)

    def test_the_flag_adds_the_report_to_every_result(self) -> None:
        self.renew_ready()
        renewed = self.renew(policy_path=self.iso_policy, include_policy=True)
        self.assertEqual(renewed["policy"]["path"], str(self.iso_policy))
        self.assertEqual(
            renewed["policy"]["sha256"], _sha(self.iso_policy.read_bytes())
        )
        # The other two statuses are produced by the same helper.
        dry = self.renew(policy_path=self.iso_policy, dry_run=True, include_policy=True)
        self.assertEqual(dry["policy"]["path"], str(self.iso_policy))
        self.fixture.seal(policy=self.iso_policy)
        fresh = self.renew(policy_path=self.iso_policy, include_policy=True)
        self.assertEqual(fresh["status"], "already_fresh", fresh)
        self.assertEqual(fresh["policy"]["path"], str(self.iso_policy))

    def test_a_refusal_without_the_flag_carries_no_policy(self) -> None:
        other = _materialize_policy("launcher-policy-host.json", self.base)
        self.renew_ready()
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self.renew(policy_path=other)
        self.assertEqual(caught.exception.reason, "policy_changed")
        self.assertIsNone(caught.exception.policy)

    def test_a_refusal_with_the_flag_carries_the_report(self) -> None:
        other = _materialize_policy("launcher-policy-host.json", self.base)
        self.renew_ready()
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self.renew(policy_path=other, include_policy=True)
        report = caught.exception.policy
        assert isinstance(report, dict)
        self.assertEqual(report["path"], str(other))

    def test_the_default_is_off_because_the_http_body_uses_it(self) -> None:
        import inspect

        parameters = inspect.signature(renewal.renew).parameters
        # loopback.py calls renew() without this keyword, so its 200 body is
        # built from the default shape: False, and therefore no absolute path.
        self.assertIn("include_policy", parameters)
        self.assertIs(parameters["include_policy"].default, False)

    def test_the_kwargs_the_endpoint_passes_yield_the_pathless_shape(self) -> None:
        """What the handler sends: exactly these kwargs, and this body."""
        self.renew_ready()
        result = self.renew(
            policy_path=self.iso_policy,
            dry_run=True,
            session=lambda: None,
            audit=lambda event: None,
        )
        self.assertEqual(result["status"], "renewable", result.get("reasons"))
        self.assertNotIn("policy", result)
        self.assertNotRegex(json.dumps(result), _ABSOLUTE_PATH)


class CliNextStepTest(_Base):
    """(b) the verify phase names the rebuild, never the replace."""

    def _incomplete(self, phase: str) -> renewal.RenewalIncomplete:
        return renewal.RenewalIncomplete(
            "build_sealed_unapproved_policy",
            phase=phase,
            before="DD" * 32,
            after="DD" * 32,
        )

    def _run(self, incomplete: renewal.RenewalIncomplete) -> dict[str, Any]:
        stdout = io.StringIO()
        with patch(
            "dayz_mcp.native_bundle_renewal.renew", side_effect=incomplete
        ), redirect_stdout(stdout):
            code = updater.main(["renew-native", "--json"])
        self.assertEqual(code, 3)
        return json.loads(stdout.getvalue())

    def test_a_verify_rejection_asks_for_a_rebuild_not_a_replace(self) -> None:
        payload = self._run(self._incomplete("verify"))
        self.assertEqual(payload["status"], "incomplete")
        self.assertEqual(payload["phase"], "verify")
        step = payload["next_step"]
        self.assertNotIn("replace-dayz-test-v1", step)
        self.assertIn("rejected", step)
        self.assertIn("rebuild", step)
        self.assertIn("build_native_launcher.py --offline --verify-reproducible", step)
        # The registry was not moved: the previous row is what is installed.
        self.assertIn("registry still holds the previous row", step)

    def test_another_phase_still_recommends_the_replace(self) -> None:
        payload = self._run(self._incomplete("cas"))
        self.assertEqual(payload["phase"], "cas")
        step = payload["next_step"]
        self.assertIn("replace-dayz-test-v1", step)
        self.assertIn("DD" * 32, step)

    def test_the_cli_asks_renew_for_the_policy_report(self) -> None:
        stdout = io.StringIO()
        seen: dict[str, object] = {}

        def fake_renew(**kwargs: object) -> dict[str, object]:
            seen.update(kwargs)
            return {"status": "renewable", "reason": None, "drifted_count": 0}

        with patch(
            "dayz_mcp.native_bundle_renewal.renew", side_effect=fake_renew
        ), redirect_stdout(stdout):
            code = updater.main(["renew-native", "--dry-run", "--json"])
        self.assertEqual(code, 0)
        self.assertIs(seen["include_policy"], True)


class PolicyFileShapeTest(_RenewBase):
    """(c) a policy the builder would refuse to load is never renewable."""

    def _assert_policy_changed(self) -> None:
        verdict = _classify(
            self.fixture,
            policy=None,
            policy_path=self.iso_policy,
            journal=self.fixture.rows(),
        )
        self.assertEqual(verdict["reasons"], ["policy_changed"])
        self.assertFalse(verdict["renewable"])
        # The path is still named; the bytes were never read.
        self.assertEqual(verdict["policy"]["path"], str(self.iso_policy))
        self.assertIsNone(verdict["policy"]["sha256"])

    def test_a_symlinked_policy_is_policy_changed(self) -> None:
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")
        link = self.base / "linked-policy.json"
        try:
            os.symlink(self.iso_policy, link)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"this host refuses to create a symlink: {error}")
        self.iso_policy = link
        self._assert_policy_changed()

    def test_a_reparse_point_policy_is_policy_changed(self) -> None:
        # No privilege needed and the same code path: the lexical entry reports
        # the reparse attribute (what _kernel32 reports for a junction).
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")
        real = renewal._policy_stat

        def reparse(path: Path) -> Any:
            info = real(path)
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_nlink=1,
                st_file_attributes=int(
                    getattr(info, "st_file_attributes", 0) | 0x400
                ),
            )

        with patch.object(renewal, "_policy_stat", side_effect=reparse):
            self._assert_policy_changed()

    def test_a_shared_policy_file_is_policy_changed(self) -> None:
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")
        real = renewal._policy_stat

        def shared(path: Path) -> Any:
            info = real(path)
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_nlink=2,
                st_file_attributes=int(getattr(info, "st_file_attributes", 0)),
            )

        with patch.object(renewal, "_policy_stat", side_effect=shared):
            self._assert_policy_changed()

    def test_a_regular_policy_is_still_compared(self) -> None:
        # The guard above is not a blanket refusal: the same file, unstubbed.
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")
        verdict = _classify(
            self.fixture,
            policy=None,
            policy_path=self.iso_policy,
            journal=self.fixture.rows(),
        )
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"])
        self.assertEqual(verdict["policy"]["sha256"], _sha(self.iso_policy.read_bytes()))


class PolicyEntryParityTest(_Base):
    """(A, r5) the reader and the builder make the same call on the same entry.

    The parent hashes one read of the policy; the builder seals its own. If the
    two disagree on whether the entry is a loadable regular file, the parent
    compares one document and the build seals another, so every case here asks
    both. The reparse case is stubbed on BOTH sides -- the reader's handle
    attributes and the builder's ``_file_details`` -- because it is the same
    question asked of two implementations.
    """

    def setUp(self) -> None:
        super().setUp()
        self.iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        try:
            import build_native_launcher
        except Exception as error:  # the builder binds kernel32 at import
            self.skipTest(f"no builder on this host: {error}")
        self.builder = build_native_launcher

    def _refused(self, action: Any) -> bool:
        try:
            action()
        except (OSError, ValueError):
            return True
        return False

    def _decisions(self, path: Path) -> tuple[bool, bool]:
        """(the renewal's answer, the builder's answer): True means refused."""
        ours = self._refused(lambda: renewal._read_policy_bytes(path))
        theirs = self._refused(
            lambda: self.builder.load_launcher_policy_source(path)
        )
        return ours, theirs

    def _reparse_stat(self, path: Path) -> Any:
        info = os.lstat(path)
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_nlink=1,
            st_file_attributes=int(getattr(info, "st_file_attributes", 0) | 0x400),
        )

    def test_a_regular_policy_is_accepted_by_both(self) -> None:
        self.assertEqual(self._decisions(self.iso_policy), (False, False))
        self.assertEqual(
            renewal._read_policy_bytes(self.iso_policy), self.iso_policy.read_bytes()
        )

    def test_a_missing_policy_is_refused_by_both(self) -> None:
        self.assertEqual(
            self._decisions(self.base / "absent-policy.json"), (True, True)
        )

    def test_a_directory_is_refused_by_both(self) -> None:
        directory = self.base / "policy-directory"
        directory.mkdir()
        self.assertEqual(self._decisions(directory), (True, True))

    def test_a_symlinked_policy_is_refused_by_both(self) -> None:
        link = self.base / "linked-policy.json"
        try:
            os.symlink(self.iso_policy, link)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"this host refuses to create a symlink: {error}")
        self.assertEqual(self._decisions(link), (True, True))

    def test_a_reparse_point_is_refused_by_both(self) -> None:
        reparse = {
            "reparse_tag": 0xA0000003,
            "links": 1,
            "directory": False,
            "delete_pending": False,
        }
        with patch.object(
            renewal, "_policy_handle_attributes", return_value=reparse
        ), patch.object(
            renewal, "_policy_stat", side_effect=self._reparse_stat
        ), patch.object(
            self.builder, "_file_details", return_value={"reparse_tag": 0xA0000003}
        ):
            self.assertEqual(self._decisions(self.iso_policy), (True, True))

    @unittest.skipUnless(os.name == "nt", "the handle is a Windows question")
    def test_the_bytes_come_from_the_handle_that_was_checked(self) -> None:
        # The lexical look is clean here: only the handle can refuse, and it is
        # the same handle the bytes would be read from (one open, not two).
        reparse = {
            "reparse_tag": 0xA0000003,
            "links": 1,
            "directory": False,
            "delete_pending": False,
        }
        self.assertFalse(renewal._policy_source_not_regular(self.iso_policy))
        with patch.object(
            renewal, "_policy_handle_attributes", return_value=reparse
        ), patch.object(
            renewal, "_open_policy_handle", wraps=renewal._open_policy_handle
        ) as opened:
            with self.assertRaises(ValueError) as caught:
                renewal._read_policy_bytes(self.iso_policy)
        self.assertEqual(str(caught.exception), "policy_source_not_regular")
        self.assertEqual(opened.call_count, 1)


class EmptyTokenTest(_Base):
    """(d) "" is a refusal token, not silence."""

    def test_the_bare_call_names_a_refusal_too(self) -> None:
        # No keyword at all: the default must still be a token, never [].
        self.assertEqual(renewal._tokens(""), ["answer_invalid"])
        self.assertEqual(renewal._tokens(42), ["answer_invalid"])
        # The pass cases are still the pass cases.
        self.assertEqual(renewal._tokens(None), [])
        self.assertEqual(renewal._tokens([]), [])

    def test_the_empty_string_names_the_invalid_token(self) -> None:
        self.assertEqual(renewal._tokens("", invalid="build_contract_invalid"), [
            "build_contract_invalid"
        ])
        # Same answer as the list form, which was already a refusal.
        self.assertEqual(renewal._tokens([""], invalid="build_contract_invalid"), [
            "build_contract_invalid"
        ])
        # Only these two mean "nothing to report".
        self.assertEqual(renewal._tokens(None, invalid="x"), [])
        self.assertEqual(renewal._tokens([], invalid="x"), [])
        self.assertEqual(renewal._tokens(()), [])

    def test_a_seam_that_answers_the_empty_string_blocks_the_renewal(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, build_contract=lambda contract, tools: "")
        self.assertEqual(verdict["reasons"], ["build_contract_invalid"])
        self.assertFalse(verdict["renewable"])

    def test_a_policy_seam_that_answers_the_empty_string_blocks_the_renewal(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, policy=lambda manifest, tools: "")
        self.assertEqual(verdict["reasons"], ["policy_changed"])
        self.assertFalse(verdict["renewable"])

    def test_a_session_seam_that_answers_the_empty_string_blocks_the_renewal(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, session=lambda: "")
        self.assertEqual(verdict["reasons"], ["session_active"])
        self.assertFalse(verdict["renewable"])

    def test_a_session_that_answers_none_is_still_a_pass(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, session=lambda: None)
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"])


if __name__ == "__main__":
    unittest.main()
