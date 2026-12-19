"""launcher-signers-1213: the signer journal per tools tree, the policy that was
compared, and every refusal reason (not just the first).

The fixtures under ``fixtures/launcher_signers_1213/`` come from the bundle the
2026-12-13 report measured (the read-only backup of that lane's worktree): its
build contract, the closed key set of its closure manifest, the two externals
that drifted (``binarize.exe`` and ``DayZDiag_x64.exe``) and the iso/host policy
pair. Every path in them is ``C:\\fixture\\...``.

Nothing here reads the live install, a daemon, DayZ or %LOCALAPPDATA%: each test
points ``LOCALAPPDATA`` at a scratch directory and seals its own bundle in a
temporary one.
"""

from __future__ import annotations

import hashlib
import io
import json
import ntpath
import os
import shutil
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from dayz_mcp import doctor
from dayz_mcp import launcher_registry
from dayz_mcp import native_bundle
from dayz_mcp import native_bundle_renewal as renewal
from tests.native_bundle_helpers import (
    FIXTURES,
    PACKAGE,
    POLICY_ENV,
    TOOLS_DIR,
    Fixture,
    _canonical,
    _environment,
    _fixture_document,
    _materialize_policy,
    _policy_documents,
    _sha,
    _source_pins,
    write_loadable_bundle,
)


def _classify(
    fixture: Fixture,
    *,
    env: dict[str, str] | None = None,
    target: Path | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """classify() with the guard seams quiet and the journals read off disk.

    Defaults keep only what the fixture is about: no environment guard, no
    session, an unsigned signer, and a policy seam that answers "fine" (tests
    that are about the policy pass ``policy=None`` to use the real check).
    ``target`` names another bundle (a second tools-root copy) to classify.
    """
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
    with _environment(LOCALAPPDATA=str(fixture.local), **(env or {})), ExitStack() as stack:
        for item in fixture.patches():
            stack.enter_context(item)
        return renewal.classify(
            fixture.root if target is None else target, **kwargs  # type: ignore[arg-type]
        )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        renewal._reset_cooldown()


def _pre_521_contract(fixture: Fixture) -> dict[str, object]:
    """The 1213 backup's builder and C++, on THIS fixture tree's dependency lock.

    The case is about the builder and ``launcher.cpp`` moving. The lock hash is
    taken from the fixture's own file, so a legitimate update of the real
    ``dependency-lock.json`` cannot add a third reason and break an assertion
    (1213 review P2).
    """
    sealed = _fixture_document("build-contract.json")
    live = fixture.live_contract()
    return {
        **live,
        "builder_sha256": sealed["builder_sha256"],
        "sources": sealed["sources"],
    }


class BuildContractReasonsTest(_Base):
    """(a) a bundle sealed before #521 moved the builder AND launcher.cpp."""

    def test_the_builder_and_the_cpp_are_both_named(self) -> None:
        fixture = Fixture(self.base)
        live = fixture.live_contract()
        contract = _pre_521_contract(fixture)
        live_sources = live["sources"]
        sealed_sources = contract["sources"]
        assert isinstance(live_sources, dict) and isinstance(sealed_sources, dict)
        # The fixture really carries the pre-#521 builder and its C++: without
        # that the case would pass for the wrong reason.
        self.assertNotEqual(contract["builder_sha256"], live["builder_sha256"])
        self.assertNotEqual(
            sealed_sources["launcher.cpp"], live_sources["launcher.cpp"]
        )
        fixture.seal(contract=contract)
        verdict = _classify(fixture)
        self.assertEqual(verdict["reasons"], ["builder_changed", "sources_changed"])
        self.assertEqual(verdict["reason"], "builder_changed")
        self.assertFalse(verdict["renewable"])

    def test_the_dependency_lock_that_did_not_move_is_not_named(self) -> None:
        # The contract was sealed from this tree's own files: only a lock that
        # moved may appear, and nothing moved here.
        fixture = Fixture(self.base)
        fixture.seal(contract=fixture.live_contract())
        fixture.observe()
        fixture.drift("binarize.exe")
        reasons = _classify(fixture)["reasons"]
        self.assertEqual(reasons, [])
        self.assertNotIn("dependency_lock_changed", reasons)


class PackagedSourceReasonsTest(_Base):
    """(b) a packaged module deployed on disk that app.pyz never sealed."""

    def test_a_changed_host_config_is_source_changed(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        target = fixture.package / "host_config.py"
        target.write_bytes(target.read_bytes() + b"\n# #540 landed on disk only\n")
        verdict = _classify(fixture)
        self.assertEqual(verdict["reasons"], ["source_changed"])
        self.assertEqual(verdict["reason"], "source_changed")
        self.assertFalse(verdict["renewable"])


class PolicyComparisonTest(_Base):
    """(c) the compared policy is the instance's, and the verdict names it."""

    def setUp(self) -> None:
        super().setUp()
        self.fixture = Fixture(self.base)
        self.iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        host_policy = _materialize_policy("launcher-policy-host.json", self.base)
        # The bundle was sealed with the iso policy; the host default resolver
        # reads %LOCALAPPDATA%\DayZ_MCP\launcher-policy.json, which holds the
        # other one. This is the 1213 drift, reproduced.
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")
        self.fixture.write_journal(self.fixture.per_root_journal(), self.fixture.rows())
        self.host_policy = self.fixture.local / "DayZ_MCP" / "launcher-policy.json"
        self.host_policy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(host_policy, self.host_policy)

    def test_the_host_policy_is_named_when_it_does_not_seal_this_bundle(self) -> None:
        verdict = _classify(self.fixture, policy=None)
        self.assertEqual(verdict["reasons"], ["policy_changed"])
        self.assertFalse(verdict["renewable"])
        host_request, host_runtime = _policy_documents(self.host_policy)
        self.assertEqual(
            verdict["policy"],
            {
                "path": str(self.host_policy),
                "sha256": _sha(self.host_policy.read_bytes()),
                "source": "host_default",
                "request_policy_matches": False,
                "worker_runtime_matches": False,
                "request_policy_sha256": _sha(host_request),
                "worker_runtime_sha256": _sha(host_runtime),
            },
        )

    def test_the_iso_policy_from_the_environment_is_compared(self) -> None:
        verdict = _classify(
            self.fixture, env={POLICY_ENV: str(self.iso_policy)}, policy=None
        )
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"], verdict["reasons"])
        iso_request, iso_runtime = _policy_documents(self.iso_policy)
        self.assertEqual(
            verdict["policy"],
            {
                "path": str(self.iso_policy),
                "sha256": _sha(self.iso_policy.read_bytes()),
                "source": "env",
                "request_policy_matches": True,
                "worker_runtime_matches": True,
                "request_policy_sha256": _sha(iso_request),
                "worker_runtime_sha256": _sha(iso_runtime),
            },
        )

    def test_the_iso_policy_from_the_argument_is_compared(self) -> None:
        verdict = _classify(self.fixture, policy=None, policy_path=self.iso_policy)
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"])
        self.assertEqual(verdict["policy"]["source"], "argument")
        self.assertEqual(verdict["policy"]["path"], str(self.iso_policy))
        self.assertEqual(verdict["policy"]["sha256"], _sha(self.iso_policy.read_bytes()))

    def test_a_policy_seam_leaves_the_report_none(self) -> None:
        verdict = _classify(self.fixture, policy=lambda manifest, tools: None)
        self.assertIsNone(verdict["policy"])


class SignerJournalTest(_Base):
    """(d) the baseline is the one bound to THIS manifest, in THIS tools tree."""

    def setUp(self) -> None:
        super().setUp()
        self.fixture = Fixture(self.base)
        self.fixture.seal()
        self.fixture.drift("binarize.exe")
        self.foreign = "99" * 32

    def test_foreign_rows_are_no_baseline_not_signer_unknown(self) -> None:
        self.fixture.write_journal(
            self.fixture.legacy_journal(),
            self.fixture.rows(manifest_sha=self.foreign),
        )
        verdict = _classify(self.fixture)
        self.assertEqual(verdict["reasons"], ["no_signer_baseline"])
        self.assertNotIn("signer_unknown", verdict["reasons"])
        self.assertFalse(verdict["renewable"])
        # Nothing was written: classify is read-only on both journals.
        self.assertFalse(self.fixture.per_root_journal().exists())

    def test_a_legacy_row_bound_to_this_manifest_is_a_fallback(self) -> None:
        legacy = self.fixture.write_journal(
            self.fixture.legacy_journal(), self.fixture.rows()
        )
        before = legacy.read_bytes()
        verdict = _classify(self.fixture)
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"])
        # The migration read never writes the legacy journal, and it does not
        # have to rewrite the per-root one either.
        self.assertEqual(legacy.read_bytes(), before)
        self.assertFalse(self.fixture.per_root_journal().exists())

    def test_the_per_root_journal_wins_and_the_global_one_is_still_read_only(self) -> None:
        legacy = self.fixture.write_journal(
            self.fixture.legacy_journal(),
            self.fixture.rows(manifest_sha=self.foreign),
        )
        before = legacy.read_bytes()
        per_root = self.fixture.write_journal(
            self.fixture.per_root_journal(), self.fixture.rows()
        )
        verdict = _classify(self.fixture)
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"])
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(
            set(native_bundle.read_signer_journal(per_root)),
            {ntpath.normcase(str(path)) for path in self.fixture.external_paths},
        )

    def test_two_tools_roots_do_not_see_each_other_rows(self) -> None:
        # The same tools tree, copied: every guard sees the same bytes, only the
        # journal differs. Copy first, then observe in the original.
        other = self.base / "tools-other"
        shutil.copytree(self.fixture.tools, other)
        self.fixture.write_journal(self.fixture.per_root_journal(), self.fixture.rows())
        verdict = _classify(self.fixture, tools_root=other)
        self.assertEqual(verdict["reasons"], ["no_signer_baseline"])
        self.assertFalse(verdict["renewable"])
        # ... and the tree that did observe them still classifies as renewable.
        self.assertTrue(_classify(self.fixture)["renewable"])

    def _load(self, root: Path, externals: Any, local: Path) -> str:
        entry = launcher_registry._create_registry_entry_for_test(
            "dayz-test-v1", root, "dayz-test-launcher.exe"
        )
        with _environment(LOCALAPPDATA=str(local)), patch.object(
            native_bundle,
            "_external_paths",
            return_value=frozenset(ntpath.normcase(str(path)) for path in externals),
        ), patch.object(native_bundle, "signer_subject", side_effect=lambda path: None):
            with launcher_registry._open_registry_entry_for_test(entry) as opened:
                with native_bundle.load_verified_bundle(opened) as verified:
                    return verified.manifest_sha256

    def test_a_load_writes_the_tools_root_journal_only(self) -> None:
        tools = self.base / "loaded-tools"
        root = tools / "native-launchers" / "dayz-test-v1"
        externals = write_loadable_bundle(root, self.base / "sealed-externals")
        local = self.base / "la"
        global_journal = local / "DayZ_MCP" / "launcher-signers.json"
        global_journal.parent.mkdir(parents=True, exist_ok=True)
        global_journal.write_bytes(
            _canonical({"format_version": 1, "entries": {}})
        )
        before = global_journal.read_bytes()
        manifest_sha = self._load(root, externals, local)
        journal = tools / "launcher-signers.json"
        self.assertTrue(journal.is_file())
        rows = native_bundle.read_signer_journal(journal)
        self.assertEqual(
            set(rows), {ntpath.normcase(str(path)) for path in externals}
        )
        for row in rows.values():
            self.assertEqual(row["sealed_sha256"], manifest_sha)
        # The global journal is byte-identical: the load never wrote it.
        self.assertEqual(global_journal.read_bytes(), before)

    def test_a_loose_bundle_keeps_its_journal_beside_itself(self) -> None:
        # A bundle outside <tools>/native-launchers/ must never refresh the
        # journal of the tree this process runs from: a test's load once wrote
        # the installed tree's baseline (1213, found while testing this).
        holder = self.base / "elsewhere"
        root = holder / "bundle"
        externals = write_loadable_bundle(root, self.base / "loose-externals")
        self.assertEqual(native_bundle.launcher_tools_root(root), holder)
        self.assertNotEqual(
            native_bundle.launcher_tools_root(root).resolve(), TOOLS_DIR.resolve()
        )
        manifest_sha = self._load(root, externals, self.base / "la")
        journal = holder / "launcher-signers.json"
        self.assertTrue(journal.is_file())
        rows = native_bundle.read_signer_journal(journal)
        self.assertEqual(
            set(rows), {ntpath.normcase(str(path)) for path in externals}
        )
        for row in rows.values():
            self.assertEqual(row["sealed_sha256"], manifest_sha)
        # ... and the legacy global journal was not created either.
        self.assertFalse(
            (self.base / "la" / "DayZ_MCP" / "launcher-signers.json").exists()
        )


class DoctorPolicyReportTest(_Base):
    """The doctor copies the compared policy into its finding."""

    def test_renewal_diagnosis_names_the_policy_path_and_sha(self) -> None:
        fixture = Fixture(self.base)
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        host_policy = _materialize_policy("launcher-policy-host.json", self.base)
        fixture.seal(policy=iso_policy)
        fixture.drift("binarize.exe")
        with _environment(
            LOCALAPPDATA=str(fixture.local), **{POLICY_ENV: str(host_policy)}
        ), ExitStack() as stack:
            for item in fixture.patches():
                stack.enter_context(item)
            # Doctor must not shell out to the toolchain: only the policy path
            # matters here, and classify() is the code under test.
            stack.enter_context(
                patch.object(renewal, "_default_environment", lambda tools: None)
            )
            diagnosis = doctor._renewal_diagnosis(fixture.root)
        self.assertIn("policy_changed", diagnosis["renewal_reasons"])
        host_request, host_runtime = _policy_documents(host_policy)
        self.assertEqual(
            diagnosis["renewal_policy"],
            {
                "path": str(host_policy),
                "sha256": _sha(host_policy.read_bytes()),
                "source": "env",
                "request_policy_matches": False,
                "worker_runtime_matches": False,
                "request_policy_sha256": _sha(host_request),
                "worker_runtime_sha256": _sha(host_runtime),
            },
        )
        # The refusal names the document, so the human can diff the two.
        self.assertIn(str(host_policy), diagnosis["next_step"])
        self.assertIn(_sha(host_policy.read_bytes()), diagnosis["next_step"])


class CombinedDriftTest(_Base):
    """The 1213 bundle, reproduced: all four drifts, none hidden."""

    def test_every_drift_is_listed_in_a_stable_order(self) -> None:
        fixture = Fixture(self.base)
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        host_policy = _materialize_policy("launcher-policy-host.json", self.base)
        fixture.seal(contract=_pre_521_contract(fixture), policy=iso_policy)
        fixture.drift("binarize.exe")
        fixture.drift("DayZDiag_x64.exe")
        target = fixture.package / "host_config.py"
        target.write_bytes(target.read_bytes() + b"\n# #540 landed on disk only\n")
        # The global journal an earlier instance left behind: rows for its
        # manifest, none for this one.
        fixture.write_journal(
            fixture.legacy_journal(), fixture.rows(manifest_sha="99" * 32)
        )
        host = fixture.local / "DayZ_MCP" / "launcher-policy.json"
        host.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(host_policy, host)

        verdict = _classify(fixture, policy=None)

        self.assertEqual(
            verdict["reasons"],
            [
                "source_changed",
                "builder_changed",
                "sources_changed",
                "policy_changed",
                "no_signer_baseline",
            ],
        )
        self.assertEqual(verdict["reason"], "source_changed")
        self.assertFalse(verdict["renewable"])
        self.assertEqual(verdict["drifted_count"], 2)
        self.assertEqual(
            [item["rel"] for item in verdict["drifted"]],
            ["binarize.exe", "DayZDiag_x64.exe"],
        )
        self.assertEqual(verdict["policy"]["path"], str(host))


class JournalRootFollowsBundleTest(_Base):
    """The journal read follows the bundle, not the tree this process runs from."""

    def test_a_second_tools_root_copy_is_not_renewable_on_the_first_rows(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.drift("binarize.exe")
        other = self.base / "tools-other"
        shutil.copytree(fixture.tools, other)
        fixture.write_journal(fixture.per_root_journal(), fixture.rows())
        copied_root = other / "native-launchers" / "dayz-test-v1"
        self.assertEqual(native_bundle.launcher_tools_root(copied_root), other)
        # No tools_root at all: the journal must come from the BUNDLE's tree.
        # tools_dir() is patched to the first copy, so every guard that
        # legitimately uses it sees the same bytes and stays quiet; only the
        # journal changes hands.
        with patch.object(renewal, "tools_dir", return_value=fixture.tools):
            verdict = _classify(fixture, target=copied_root, tools_root=None)
        self.assertEqual(verdict["reasons"], ["no_signer_baseline"])
        self.assertFalse(verdict["renewable"])
        # The copy that does hold the rows is still renewable, so the refusal
        # above is about the journal and nothing else.
        self.assertTrue(_classify(fixture)["renewable"])


class SignerBaselineFilterTest(_Base):
    """A stale local row must not suppress a valid legacy row (1213 review P1)."""

    def test_a_local_row_for_another_manifest_does_not_hide_the_legacy_one(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.drift("binarize.exe")
        stale = fixture.write_journal(
            fixture.per_root_journal(), fixture.rows(manifest_sha="99" * 32)
        )
        stale_before = stale.read_bytes()
        legacy = fixture.write_journal(fixture.legacy_journal(), fixture.rows())
        legacy_before = legacy.read_bytes()
        verdict = _classify(fixture)
        self.assertEqual(verdict["reasons"], [])
        self.assertTrue(verdict["renewable"], verdict["reasons"])
        # Neither journal was written: this was a read.
        self.assertEqual(legacy.read_bytes(), legacy_before)
        self.assertEqual(stale.read_bytes(), stale_before)


class RefreshJournalTargetTest(_Base):
    """refresh_signer_journal(path=None) reads the file it is about to write."""

    def test_the_default_target_is_the_file_that_gets_the_write(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        target = self.base / "tools-journal" / "launcher-signers.json"
        # The legacy global journal already has every row of THIS manifest. The
        # old code answered "already there" from it while the real target, this
        # tools tree's journal, was still absent (1213 review P2).
        legacy = fixture.write_journal(fixture.legacy_journal(), fixture.rows())
        legacy_before = legacy.read_bytes()

        def refresh() -> bool:
            with _environment(LOCALAPPDATA=str(fixture.local)), patch.object(
                native_bundle, "signer_journal_path", return_value=target
            ):
                return native_bundle.refresh_signer_journal(
                    fixture.manifest_sha,
                    [str(path) for path in fixture.external_paths],
                    subject_of=lambda path: None,
                )

        self.assertTrue(refresh())
        self.assertEqual(
            set(native_bundle.read_signer_journal(target)),
            {ntpath.normcase(str(path)) for path in fixture.external_paths},
        )
        self.assertEqual(legacy.read_bytes(), legacy_before)
        # Same manifest, same files: now it really is already there.
        self.assertFalse(refresh())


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
            "replace": self._replace,
        }
        kwargs.update(overrides)
        with ExitStack() as stack:
            for item in self.fixture.patches():
                stack.enter_context(item)
            return renewal.renew(**kwargs)  # type: ignore[arg-type]


class RenewalPolicySealTest(_RenewBase):
    """The policy the build sealed must be the one classify() approved (P0)."""

    def test_a_policy_that_changed_during_the_build_is_not_installed(self) -> None:
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        other_policy = _materialize_policy("launcher-policy-host.json", self.base)
        self.fixture.seal(policy=iso_policy)
        self.fixture.drift("binarize.exe")

        def build(tools: Path, *, manifest: object = None, policy_path: object = None) -> int:
            # The operator edited the policy while the build ran: the child
            # seals the documents of the OTHER document.
            self.fixture.reseal_current(policy=other_policy)
            return 0

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=iso_policy, run_build=build)
        self.assertEqual(caught.exception.reason, "build_sealed_unapproved_policy")
        self.assertEqual(caught.exception.phase, "verify")
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), self.registry_before)

    def test_a_relative_policy_path_is_absolute_for_both_reads(self) -> None:
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        self.fixture.seal(policy=iso_policy)
        self.fixture.drift("binarize.exe")
        seen: dict[str, object] = {}

        def build(tools: Path, *, manifest: object = None, policy_path: object = None) -> int:
            seen["policy_path"] = policy_path
            self.fixture.reseal_current()
            return 0

        previous = os.getcwd()
        os.chdir(self.base)
        try:
            result = self.renew(
                policy_path="launcher-policy-iso.json",
                run_build=build,
                include_policy=True,
            )
        finally:
            os.chdir(previous)
        expected = str(self.base / "launcher-policy-iso.json")
        self.assertEqual(result["status"], "renewed")
        # The child build is handed the absolute path: it runs with cwd=tools.
        self.assertEqual(seen["policy_path"], expected)
        self.assertTrue(os.path.isabs(str(seen["policy_path"])))
        # ... and so is the document classify compared.
        self.assertEqual(result["policy"]["path"], expected)
        self.assertEqual(result["policy"]["sha256"], _sha(iso_policy.read_bytes()))
        self.assertEqual(result["policy"]["source"], "argument")

    def test_a_dry_run_reports_the_compared_policy(self) -> None:
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        self.fixture.seal(policy=iso_policy)
        self.fixture.drift("binarize.exe")
        result = self.renew(policy_path=iso_policy, dry_run=True, include_policy=True)
        self.assertEqual(result["status"], "renewable", result.get("reasons"))
        self.assertEqual(
            result["policy"],
            {
                "path": str(iso_policy),
                "sha256": _sha(iso_policy.read_bytes()),
                "source": "argument",
                "request_policy_matches": True,
                "worker_runtime_matches": True,
                "request_policy_sha256": _sha(_policy_documents(iso_policy)[0]),
                "worker_runtime_sha256": _sha(_policy_documents(iso_policy)[1]),
            },
        )

    def test_a_refusal_carries_the_compared_policy(self) -> None:
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        other_policy = _materialize_policy("launcher-policy-host.json", self.base)
        self.fixture.seal(policy=iso_policy)
        self.fixture.drift("binarize.exe")
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self.renew(policy_path=other_policy, include_policy=True)
        self.assertEqual(caught.exception.reason, "policy_changed")
        report = caught.exception.policy
        assert isinstance(report, dict)
        self.assertEqual(report["path"], str(other_policy))
        self.assertEqual(report["sha256"], _sha(other_policy.read_bytes()))


class SeamTokenTest(_Base):
    """A seam's answer is read, never dropped (1213 review P1)."""

    def test_a_str_subclass_is_a_token(self) -> None:
        from enum import StrEnum

        class Token(StrEnum):
            BUILDER = "builder_changed"

        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, build_contract=lambda contract, tools: Token.BUILDER)
        self.assertEqual(verdict["reasons"], ["builder_changed"])
        self.assertFalse(verdict["renewable"])

    def test_an_answer_that_is_not_a_token_is_a_refusal(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, build_contract=lambda contract, tools: 7)
        self.assertEqual(verdict["reasons"], ["build_contract_invalid"])
        self.assertFalse(verdict["renewable"])

    def test_a_list_answer_keeps_every_token_in_order(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(
            fixture,
            build_contract=lambda contract, tools: ["builder_changed", "sources_changed"],
        )
        self.assertEqual(verdict["reasons"], ["builder_changed", "sources_changed"])
        self.assertEqual(verdict["reason"], "builder_changed")

    def test_a_policy_seam_that_answers_garbage_is_a_refusal(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.observe()
        fixture.drift("binarize.exe")
        verdict = _classify(fixture, policy=lambda manifest, tools: {"no": "token"})
        self.assertEqual(verdict["reasons"], ["policy_changed"])
        self.assertIsNone(verdict["policy"])


class OperatorSurfacesTest(_Base):
    """renew-native --json and doctor's text name the compared policy."""

    def test_the_cli_refusal_json_carries_the_policy_report(self) -> None:
        from contextlib import redirect_stdout

        from dayz_mcp import launcher_registry_update as updater

        report: dict[str, object] = {
            "path": r"C:\fixture\launcher-policy.json",
            "sha256": "AB" * 32,
            "source": "host_default",
            "request_policy_matches": False,
            "worker_runtime_matches": False,
            "request_policy_sha256": None,
            "worker_runtime_sha256": None,
        }
        refused = renewal.RenewalRefused(
            "policy_changed",
            detail="policy_changed",
            policy=report,
        )
        stdout = io.StringIO()
        with patch(
            "dayz_mcp.native_bundle_renewal.renew", side_effect=refused
        ), redirect_stdout(stdout):
            code = updater.main(["renew-native", "--dry-run", "--json"])
        self.assertEqual(code, 3)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["status"], "refused")
        self.assertEqual(payload["policy"], report)

    def test_the_doctor_text_shows_the_compared_policy(self) -> None:
        host_policy = _materialize_policy("launcher-policy-host.json", self.base)
        sha = _sha(host_policy.read_bytes())
        payload: dict[str, object] = {
            "ok": False,
            "summary": {"fail": 0, "warn": 1},
            "findings": [
                {
                    "code": "NATIVE_BUNDLE_EXTERNAL_DRIFT",
                    "severity": "WARN",
                    "renewal_policy": {
                        "path": str(host_policy),
                        "sha256": sha,
                        "source": "env",
                        "request_policy_matches": False,
                        "worker_runtime_matches": False,
                    },
                }
            ],
        }
        rendered = doctor.render_human(payload)
        self.assertIn(str(host_policy), rendered)
        self.assertIn(sha, rendered)
        self.assertIn("source env", rendered)

    def test_the_doctor_cli_hands_the_policy_to_the_diagnosis(self) -> None:
        from contextlib import redirect_stdout

        from dayz_mcp import daemon_policy

        policy = self.base / "explicit-policy.json"
        seen: dict[str, object] = {}

        def fake_execute(
            *,
            require_clean: bool = False,
            policy: object = None,
            item: object = None,
            policy_path: object = None,
        ) -> tuple[dict[str, object], int]:
            seen["policy_path"] = policy_path
            return {"ok": True, "findings": [], "summary": {"fail": 0, "warn": 0}}, 0

        stdout = io.StringIO()
        with patch.object(
            daemon_policy, "load_daemon_policy", return_value=object()
        ), patch.object(doctor, "execute", side_effect=fake_execute), redirect_stdout(
            stdout
        ):
            code = doctor.main(
                ["--daemon-policy", "normal", "--policy", str(policy), "--json"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(seen["policy_path"], str(policy))

    def test_the_doctor_cli_without_policy_keeps_the_plain_call_shape(self) -> None:
        """Without --policy neither layer mentions the document, so the call
        shapes stay byte-identical to the ones that predate the flag."""
        from contextlib import redirect_stdout

        from dayz_mcp import daemon_policy

        sentinel = object()
        seen: dict[str, object] = {}

        def fake_execute(**kwargs: object) -> tuple[dict[str, object], int]:
            seen.update(kwargs)
            return {"ok": True, "findings": [], "summary": {"fail": 0, "warn": 0}}, 0

        with patch.object(
            daemon_policy, "load_daemon_policy", return_value=sentinel
        ), patch.object(doctor, "execute", side_effect=fake_execute), redirect_stdout(
            io.StringIO()
        ):
            code = doctor.main(["--daemon-policy", "normal", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(seen, {"require_clean": False, "policy": sentinel})

        # execute() then hands the default shape to default_sources.
        from dayz_mcp.daemon_policy import AccreditedDaemonPolicy

        authority: dict[str, Any] = {
            "argv": [
                r"P:\Runtime\python.exe",
                "-m",
                "dayz_mcp",
                "--daemon",
                "--port",
                "8765",
            ],
            "cwd": r"P:\DayZ_MCP_dev\tools",
            "host": "127.0.0.1",
            "keyfile": str(self.base / "shared.key"),
            "kind": "normal",
            "native_executable": r"P:\Runtime\python.exe",
            "port": 8765,
            "security_build_id": None,
        }
        policy = AccreditedDaemonPolicy(
            kind="normal",
            host="127.0.0.1",
            port=8765,
            keyfile=str(self.base / "shared.key"),
            native_executable=r"P:\Runtime\python.exe",
            argv=tuple(authority["argv"]),
            cwd=r"P:\DayZ_MCP_dev\tools",
            security_build_id=None,
            authority_sha256=hashlib.sha256(
                json.dumps(
                    authority, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                ).encode("utf-8")
            ).hexdigest(),
        )
        sources_seen: dict[str, object] = {}

        def fake_sources(*args: object, **kwargs: object) -> object:
            sources_seen["args"] = args
            sources_seen["kwargs"] = kwargs
            return object()

        with patch.object(doctor, "default_sources", side_effect=fake_sources), patch.object(
            doctor, "_diagnose", return_value={"ok": True, "findings": [], "summary": {}}
        ):
            doctor.execute(policy=policy, item="asked-item")
        self.assertEqual(sources_seen["args"], (policy,))
        self.assertEqual(sources_seen["kwargs"], {"item": "asked-item"})

    def test_a_diagnosis_compares_the_policy_it_is_given(self) -> None:
        fixture = Fixture(self.base)
        iso_policy = _materialize_policy("launcher-policy-iso.json", self.base)
        host_policy = _materialize_policy("launcher-policy-host.json", self.base)
        fixture.seal(policy=iso_policy)
        fixture.drift("binarize.exe")
        with _environment(LOCALAPPDATA=str(fixture.local)), ExitStack() as stack:
            for item in fixture.patches():
                stack.enter_context(item)
            stack.enter_context(
                patch.object(renewal, "_default_environment", lambda tools: None)
            )
            diagnosis = doctor._renewal_diagnosis(
                fixture.root, policy_path=host_policy
            )
        # The argument wins over the environment and the host default.
        diagnosis_policy = diagnosis["renewal_policy"]
        assert isinstance(diagnosis_policy, dict)
        self.assertEqual(diagnosis_policy["path"], str(host_policy))
        self.assertEqual(diagnosis_policy["source"], "argument")


if __name__ == "__main__":
    unittest.main()
