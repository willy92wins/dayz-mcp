"""1213 r3 delta: what the operator sees, and what the wire never carries.

Four decisions from the closing round, each asserted where it is decided:

(a) ``renew(include_policy=...)``: the ``policy`` report names an ABSOLUTE path,
    so it is published only to a caller that asked for it. The default (the one
    the HTTP/MCP bodies get, because loopback.py passes nothing) carries no
    ``policy`` key and no path at all; the local CLI asks for it.
(b) ``renew-native``'s ``next_step`` for ``phase="verify"``: the candidate was
    rejected after the build and never registered, so the answer is "fix it,
    rebuild, then run replace-dayz-test-v1 with the registry sha" (r10; before
    it said "rerun renew-native", which answers already_fresh).
(c) the policy file itself: a symlink, a reparse point or a shared link is
    ``policy_changed`` (blocking), exactly as the builder refuses to load it.
(d) ``_tokens("")``: the empty string is not a pass. Only ``None`` and an empty
    list are.

Round 5 adds two decisions of its own: (c) now reads the bytes from the SAME
handle whose attributes were checked, opened without following a reparse point
(``os.lstat`` resolves some of them on Windows), and the answer is compared with
the builder's case by case; (d) holds with no keyword at all -- ``_tokens("")``
is ``["answer_invalid"]``.

Round 6 closes the window the audit found between the comparison and the build:
``classify`` keeps the bytes it read, ``renew`` hands THOSE to the build through
a private temp file, and the child never reopens the policy path. The last
class here is the rejection that still follows a finished build: it installs
nothing, and it is asserted honestly -- the candidate the real builder published
is what stays on disk.

Round 8 adds the temp tree itself. CVE-2024-4030 makes ``tempfile.mkdtemp``
inherit the parent ACL on Windows before 3.11.10 / 3.12.4, so the "private"
directory is not private at all: a vulnerable interpreter is refused before
anything is created. The removal of a sound tree is asserted for the other
direction -- it runs from a ``finally``, so no failure of it may change the
build's outcome, and what it cannot confirm gone is named by a bare token.

Round 9 keeps the release level in that comparison: 3.13.0a6 reports micro 0,
so a guard that reads only (major, minor, micro) admits a build that predates
the branch's first fix (3.13.0b1). The guard is by version: 3.13.0a* is
refused, 3.13.0b1+ and every 3.14 release (pre-releases included) are admitted,
and POSIX stays open to pre-releases.

The fixture is the shared one (tests/native_bundle_helpers.py): a tools root,
the bundle under it and the two DayZ externals, all in a temporary directory.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import traceback
import unittest
import warnings
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import patch

from dayz_mcp import host_config
from dayz_mcp import launcher_registry_update as updater
from dayz_mcp import native_bundle_renewal as renewal
from tests import authority_owner_helpers
from tests.native_bundle_helpers import (
    Fixture,
    _environment,
    _materialize_policy,
    _policy_documents,
    _sha,
)
from tests._tiers import slow_test

# Any drive-letter path: the shape that must never reach an agent.
_ABSOLUTE_PATH = re.compile(r"[A-Za-z]:[\\/]")


class _VersionInfo(NamedTuple):
    """``sys.version_info`` the way the guard reads it: micro and release level.

    A plain tuple would lose the release level, which is exactly the field r9
    is about, so the fake carries it (and ``serial``, as the real one does).
    """

    major: int
    minor: int
    micro: int
    releaselevel: str = "final"
    serial: int = 0


# The tests that build through the real _run_build with policy bytes need a
# host whose interpreter can keep the temp private. The CI runners use CPython
# 3.11.9, which the CVE-2024-4030 guard refuses, so there they are skipped
# instead of failing; UnpatchedHostRenewalTest asserts the refusal on every host.
_HOST_ALLOWS_POLICY_TEMP = renewal._policy_temp_usable()


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        renewal._reset_cooldown()
        # The policy temp tree lives under LOCALAPPDATA on Windows: keep it in
        # this test's scratch directory, never the host's real profile.
        self._localappdata = patch.dict(
            os.environ, {"LOCALAPPDATA": str(self.base / "localappdata")}
        )
        self._localappdata.start()
        self.addCleanup(self._localappdata.stop)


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
            stack.enter_context(
                patch.dict(
                    os.environ, {"LOCALAPPDATA": str(self.fixture.local)}
                )
            )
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

    @slow_test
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
        # r10: the rebuild is followed by the replace with the registry sha,
        # never by renew-native (which would answer already_fresh).
        self.assertIn("replace-dayz-test-v1 --expected-sha256 " + "DD" * 32, step)
        self.assertIn("Do not rerun renew-native", step)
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


@unittest.skipUnless(
    _HOST_ALLOWS_POLICY_TEMP,
    "this host refuses the private policy temp (policy_temp_python_unpatched); "
    "the refusal itself is asserted in UnpatchedHostRenewalTest",
)
class VerifiedPolicyBytesTest(_RenewBase):
    """(r6 P1-1) the build seals the bytes classify() read and verified.

    The child is stood in for at the ``subprocess.run`` boundary, so the real
    ``_run_build`` runs: it is the code that makes the temp file and puts its
    path on ``--policy``. The fake then edits the operator's document, which is
    exactly the window the audit found -- a child that reopened the path would
    seal the edit, publish it and only be refused afterwards.
    """

    def setUp(self) -> None:
        super().setUp()
        self.other_policy = _materialize_policy("launcher-policy-host.json", self.base)
        self.approved_policy = self.iso_policy.read_bytes()
        self.captured: dict[str, Any] = {}
        self.events: list[dict[str, object]] = []

    def _child_build(self, command: list[str], **kwargs: object):
        """The builder child: reads the document it was pointed at, then edits."""
        policy_path = Path(command[command.index("--policy") + 1])
        info = policy_path.stat()
        self.captured["policy_path"] = policy_path
        self.captured["policy_bytes"] = policy_path.read_bytes()
        self.captured["regular"] = bool(stat.S_ISREG(info.st_mode))
        self.captured["links"] = int(info.st_nlink)
        self.captured["mode"] = stat.S_IMODE(info.st_mode)
        self.captured["environment"] = kwargs.get("env")
        # The operator edits the document while the build runs.
        self.iso_policy.write_bytes(self.other_policy.read_bytes())
        # What a build publishes: the documents of the file it read. A staging
        # build (``--output``) writes the candidate there and leaves the active
        # bundle untouched.
        if "--output" in command:
            output = Path(command[command.index("--output") + 1])
            self.fixture.candidate_at(output)
            self.fixture.reseal_at(output, policy=policy_path)
        else:
            self.fixture.reseal_current(policy=policy_path)
        return subprocess.CompletedProcess(command, 0, "", "")

    def _renew_through_the_child(self, **overrides: Any) -> dict[str, Any]:
        overrides.setdefault("run_build", renewal._run_build)
        overrides.setdefault("audit", self.events.append)
        with patch.object(subprocess, "run", self._child_build):
            return self.renew(**overrides)

    def test_the_build_seals_the_approved_bytes_and_the_temp_file_is_gone(self) -> None:
        self.renew_ready()
        approved_documents = _policy_documents(self.iso_policy)

        result = self._renew_through_the_child(policy_path=self.iso_policy)

        self.assertEqual(result["status"], "renewed", result)
        policy_path = self.captured["policy_path"]
        self.assertIsInstance(policy_path, Path)
        # The child got a private copy, never the operator's path.
        self.assertNotEqual(policy_path, self.iso_policy)
        self.assertNotEqual(policy_path.parent, self.base)
        self.assertNotIn(str(self.iso_policy), self.captured["environment"] or {})
        # ... of exactly the bytes classify approved, as a plain file.
        self.assertEqual(self.captured["policy_bytes"], self.approved_policy)
        self.assertTrue(self.captured["regular"])
        self.assertEqual(self.captured["links"], 1)
        if os.name != "nt":
            self.assertEqual(self.captured["mode"], 0o600)
        # The temp tree does not outlive the build.
        self.assertFalse(policy_path.exists())
        self.assertFalse(policy_path.parent.exists())
        # What got published is what classify approved, not the edit.
        published = json.loads(
            (self.fixture.root / "closure-manifest.json").read_bytes()
        )
        self.assertEqual(
            published["request_policy_sha256"], _sha(approved_documents[0])
        )
        self.assertEqual(
            published["worker_runtime_sha256"], _sha(approved_documents[1])
        )
        edited_documents = _policy_documents(self.iso_policy)
        self.assertNotEqual(
            published["request_policy_sha256"], _sha(edited_documents[0])
        )
        self.assertEqual(len(self.replaced), 1)

    def test_an_environment_policy_reaches_the_build_as_bytes_too(self) -> None:
        """No explicit document: the bytes still go through the temp file."""
        self.renew_ready()
        with _environment(DAYZ_MCP_LAUNCHER_POLICY=str(self.iso_policy)):
            result = self._renew_through_the_child()
        self.assertEqual(result["status"], "renewed", result)
        self.assertEqual(self.captured["policy_bytes"], self.approved_policy)
        self.assertNotEqual(self.captured["policy_path"], self.iso_policy)
        self.assertFalse(self.captured["policy_path"].parent.exists())

    def test_the_temp_path_never_reaches_a_result_or_an_audit_event(self) -> None:
        self.renew_ready()
        result = self._renew_through_the_child(
            policy_path=self.iso_policy, include_policy=True
        )
        self.assertEqual(result["status"], "renewed", result)
        policy_path = self.captured["policy_path"]
        wire = json.dumps(result)
        self.assertNotIn(str(policy_path), wire)
        self.assertNotIn(policy_path.name, wire)
        self.assertNotIn(policy_path.parent.name, wire)
        self.assertNotIn("_policy_bytes", wire)
        # The report is the operator's view of the ORIGINAL document and holds
        # exactly its seven keys: no bytes, and no temp path either.
        self.assertEqual(
            set(result["policy"]),
            {
                "path",
                "sha256",
                "source",
                "request_policy_matches",
                "worker_runtime_matches",
                "request_policy_sha256",
                "worker_runtime_sha256",
            },
        )
        self.assertEqual(result["policy"]["path"], str(self.iso_policy))
        audited = json.dumps(self.events)
        self.assertNotIn(str(policy_path.parent), audited)
        self.assertNotIn(policy_path.name, audited)
        self.assertNotIn("_policy_bytes", audited)

    def test_the_wire_shape_stays_pathless(self) -> None:
        self.renew_ready()
        result = self._renew_through_the_child(policy_path=self.iso_policy)
        self.assertEqual(result["status"], "renewed", result)
        self.assertNotIn("policy", result)
        self.assertNotRegex(json.dumps(result), _ABSOLUTE_PATH)

    def test_the_child_temp_dirs_are_the_private_build_directory(self) -> None:
        self.renew_ready()
        canary = self.base / "shared-temp"
        canary.mkdir()
        observed: dict[str, Any] = {}
        real_child = self._child_build

        def probing_child(command: list[str], **kwargs: object):
            completed = real_child(command, **kwargs)
            environment = kwargs.get("env")
            assert isinstance(environment, dict)
            self.captured["build_dirs"] = (
                environment.get("TEMP"),
                environment.get("TMP"),
                environment.get("TMPDIR"),
            )
            value = environment.get("TEMP")
            temp = Path(value) if isinstance(value, str) and value else None
            observed["exists_during"] = bool(temp and temp.is_dir())
            observed["policy_parent"] = self.captured["policy_path"].parent
            if temp is not None and temp.is_dir():
                if os.name == "nt":
                    observed["sddl"] = authority_owner_helpers.security_sddl(temp)
                    observed["owner"] = authority_owner_helpers.owner_sid(temp)
                else:
                    info = os.lstat(temp)
                    observed["mode"] = stat.S_IMODE(info.st_mode)
                    observed["uid"] = info.st_uid
            return completed

        with patch.object(
            tempfile, "gettempdir", return_value=str(canary)
        ), patch.object(subprocess, "run", probing_child):
            result = self.renew(
                policy_path=self.iso_policy,
                run_build=renewal._run_build,
                audit=self.events.append,
            )

        self.assertEqual(result["status"], "renewed", result)
        dirs = self.captured["build_dirs"]
        expected = str(observed["policy_parent"])
        self.assertEqual(dirs, (expected, expected, expected))
        temp = Path(expected)
        self.assertEqual(temp, observed["policy_parent"])
        self.assertTrue(observed["exists_during"])
        self.assertNotEqual(temp, canary)
        self.assertFalse(temp.exists())
        if os.name == "nt":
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
                str(temp).lower().startswith(str(self.fixture.local).lower())
            )
            self.assertFalse(str(temp).lower().startswith(str(canary).lower()))
        else:
            self.assertEqual(observed["mode"], 0o700)
            self.assertEqual(observed["uid"], os.getuid())
            self.assertNotEqual(temp, canary)

    @slow_test
    def test_a_real_interpreter_reads_its_temp_dir_from_that_environment(
        self,
    ) -> None:
        self.renew_ready()
        real_run = subprocess.run
        real_child = self._child_build
        probe: dict[str, Any] = {}

        def probing_child(command: list[str], **kwargs: object):
            completed = real_child(command, **kwargs)
            environment = kwargs.get("env")
            assert isinstance(environment, dict)
            if environment.get("TEMP"):
                probe["completed"] = real_run(
                    [
                        sys.executable,
                        "-c",
                        "import tempfile; print(tempfile.gettempdir())",
                    ],
                    env=environment,
                    capture_output=True,
                    text=True,
                )
            return completed

        with patch.object(subprocess, "run", probing_child):
            result = self.renew(
                policy_path=self.iso_policy,
                run_build=renewal._run_build,
                audit=self.events.append,
            )

        self.assertEqual(result["status"], "renewed", result)
        self.assertTrue("completed" in probe, "child TEMP was not set")
        completed = probe["completed"]
        self.assertEqual(completed.returncode, 0, completed.stderr)
        reported = os.path.normcase(os.path.abspath(completed.stdout.strip()))
        policy_directory = os.path.normcase(
            os.path.abspath(str(self.captured["policy_path"].parent))
        )
        self.assertEqual(reported, policy_directory)

    def _run_build_with(self, outcome: str) -> dict[str, Any]:
        observed: dict[str, Any] = {}

        def child(command: list[str], **kwargs: object):
            environment = kwargs.get("env")
            assert isinstance(environment, dict)
            value = environment.get("TEMP")
            temp = Path(value) if isinstance(value, str) and value else None
            observed["temp"] = temp
            observed["exists_during"] = bool(temp and temp.is_dir())
            if "--policy" in command:
                observed["policy_parent"] = Path(
                    command[command.index("--policy") + 1]
                ).parent
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(command, 1)
            code = 0 if outcome == "success" else 3
            return subprocess.CompletedProcess(command, code, "", "build failed")

        with patch.object(subprocess, "run", child):
            try:
                observed["code"] = renewal._run_build(
                    self.base, policy_bytes=b'{"v": 1}'
                )
            except renewal.RenewalRefused as error:
                observed["reason"] = error.reason
        temp = observed["temp"]
        observed["exists_after"] = bool(temp and temp.exists())
        return observed

    def test_the_private_build_directory_is_removed_on_every_outcome(self) -> None:
        for outcome, reason in (
            ("success", None),
            ("failed", "build_failed"),
            ("timeout", "build_timeout"),
        ):
            with self.subTest(outcome=outcome):
                observed = self._run_build_with(outcome)
                self.assertIsNotNone(observed["temp"], "child TEMP was not set")
                self.assertEqual(observed["temp"], observed["policy_parent"])
                self.assertTrue(observed["exists_during"])
                self.assertFalse(observed["exists_after"])
                if reason is None:
                    self.assertEqual(observed.get("code"), 0)
                else:
                    self.assertEqual(observed.get("reason"), reason)

    def test_a_build_without_policy_bytes_also_gets_the_private_temp(self) -> None:
        canary = self.base / "shared-temp"
        canary.mkdir()
        observed: dict[str, Any] = {}

        def child(command: list[str], **kwargs: object):
            environment = kwargs.get("env")
            assert isinstance(environment, dict)
            value = environment.get("TEMP")
            temp = Path(value) if isinstance(value, str) and value else None
            observed["dirs"] = (
                environment.get("TEMP"),
                environment.get("TMP"),
                environment.get("TMPDIR"),
            )
            observed["temp"] = temp
            observed["exists_during"] = bool(temp and temp.is_dir())
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(
            tempfile, "gettempdir", return_value=str(canary)
        ), patch.object(subprocess, "run", child):
            code = renewal._run_build(self.base, policy_bytes=None)

        self.assertEqual(code, 0)
        dirs = observed["dirs"]
        self.assertIsNotNone(dirs[0], "child TEMP was not set")
        self.assertEqual(dirs, (dirs[0], dirs[0], dirs[0]))
        temp = Path(str(dirs[0]))
        self.assertTrue(observed["exists_during"])
        self.assertNotEqual(temp, canary)
        self.assertFalse(temp.exists())

    def test_a_private_directory_refusal_never_launches_the_builder(self) -> None:
        for reason in (
            "policy_temp_not_private",
            "policy_temp_python_unpatched",
        ):
            for policy_bytes in (None, b'{"v": 1}'):
                with self.subTest(reason=reason, policy_bytes=policy_bytes):
                    with patch.object(
                        renewal,
                        "_private_policy_directory",
                        side_effect=renewal.RenewalRefused(reason),
                    ), patch.object(subprocess, "run") as run:
                        with self.assertRaises(renewal.RenewalRefused) as caught:
                            renewal._run_build(
                                self.base, policy_bytes=policy_bytes
                            )
                    self.assertEqual(run.call_count, 0)
                    self.assertEqual(caught.exception.reason, reason)


class VerifyRejectionTest(_RenewBase):
    """(r6 P1-2 / P1-1) what a rejection installs, and what it does not.

    Two shapes. A refusal happens BEFORE the build: renew() itself never touches
    the active bundle, and that is asserted directly. A rejection in ``verify``
    happens after a build that already published: renew() still installs
    nothing and moves no registry byte, but the candidate the builder left on
    disk is what stays there -- renew has no rollback and the builder is not in
    this round's write set. The honest statement is in the class docstring and
    in DS-REPORT.md.
    """

    def setUp(self) -> None:
        super().setUp()
        self.other_policy = _materialize_policy("launcher-policy-host.json", self.base)

    def test_a_refusal_before_the_build_leaves_the_active_bundle_alone(self) -> None:
        self.fixture.seal(policy=self.iso_policy)
        self.fixture.drift("binarize.exe")
        bundle_before = {
            name: (self.fixture.root / name).read_bytes()
            for name in ("closure-manifest.json", "app.pyz")
        }
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self.renew(policy_path=self.other_policy)
        self.assertEqual(caught.exception.reason, "policy_changed")
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), self.registry_before)
        self.assertFalse(self.receipts.exists())
        for name, raw in bundle_before.items():
            self.assertEqual((self.fixture.root / name).read_bytes(), raw, name)

    def test_a_post_build_rejection_installs_nothing_and_names_the_candidate(
        self,
    ) -> None:
        self.renew_ready()
        approved_documents = _policy_documents(self.iso_policy)
        seen: dict[str, object] = {}

        def build(
            tools: Path, *, manifest: object = None, policy_bytes: object = None
        ) -> int:
            # The seam is handed the verified bytes ...
            seen["policy_bytes"] = policy_bytes
            # ... and the build sealed a document the parent never approved.
            self.fixture.reseal_current(policy=self.other_policy)
            return 0

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self.renew(policy_path=self.iso_policy, run_build=build)
        self.assertEqual(caught.exception.phase, "verify")
        self.assertEqual(caught.exception.reason, "build_sealed_unapproved_policy")
        self.assertEqual(caught.exception.before, _sha(self.registry_before))
        self.assertEqual(caught.exception.after, _sha(self.registry_before))
        # The build was offered exactly the bytes classify read.
        self.assertEqual(seen["policy_bytes"], self.approved_policy_bytes())
        # Nothing was installed: no replace, no registry byte, no receipts.
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), self.registry_before)
        self.assertFalse(self.receipts.exists())
        # Honest statement of the post-build case: the candidate the build
        # published is on disk, and renew() did not (and cannot) roll it back.
        # What it did not do is register it.
        published = json.loads(
            (self.fixture.root / "closure-manifest.json").read_bytes()
        )
        self.assertNotEqual(
            published["request_policy_sha256"], _sha(approved_documents[0])
        )

    def approved_policy_bytes(self) -> bytes:
        return self.iso_policy.read_bytes()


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


class PolicyTempGuardTest(_Base):
    """(r8-1) a "private" tree that inherits the ACL is never made.

    CVE-2024-4030: on Windows, ``os.mkdir`` -- and so ``tempfile.mkdtemp`` --
    ignores the mode argument before 3.11.10 / 3.12.4, and the directory gets
    whatever ACL it inherits. Where the primitive cannot make the tree private,
    the tree is not made at all: the refusal is a bare token, ``mkdtemp`` is
    never reached, and the build is never launched.

    Round 9 closes the same hole from the other side: a pre-release reports the
    micro of its branch (3.13.0a6 says micro 0), so the micro table alone would
    admit it although the branch's first fixed build is 3.13.0b1. The decision
    is by version: 3.13.0a* and 3.12.4 candidates are refused, 3.13.0b1+ and
    3.14 pre-releases are admitted; POSIX still takes anything.
    """

    @contextmanager
    def _on_windows_asking_as(
        self, version: tuple[int, int, int], releaselevel: str = "final"
    ) -> Iterator[None]:
        """The guard asked as ``version``/``releaselevel``, whatever the host is."""
        info = _VersionInfo(version[0], version[1], version[2], releaselevel)
        with patch.object(
            renewal, "_policy_temp_platform", return_value="nt"
        ), patch.object(sys, "version_info", info):
            yield

    def test_a_vulnerable_interpreter_is_refused_before_anything_is_created(self) -> None:
        # 3.10 and older never had the fix; 3.11.9 and 3.12.3 are the last
        # micros before it shipped.
        for version in ((3, 10, 14), (3, 11, 9), (3, 12, 3)):
            with self.subTest(version=version), self._on_windows_asking_as(version):
                with patch.object(renewal.tempfile, "mkdtemp") as mkdtemp, patch.object(
                    subprocess, "run"
                ) as run:
                    with self.assertRaises(renewal.RenewalRefused) as caught:
                        renewal._run_build(self.base, policy_bytes=b'{"a": 1}')
                self.assertEqual(
                    caught.exception.reason, "policy_temp_python_unpatched"
                )
                self.assertEqual(str(caught.exception), "policy_temp_python_unpatched")
                mkdtemp.assert_not_called()
                run.assert_not_called()

    def test_a_prerelease_is_refused_whatever_its_micro_says(self) -> None:
        # 3.13.0a6 reports micro 0, which the "fixed from" table (empty for
        # 3.13) would read as fine; the branch's first fix is 3.13.0b1. The
        # candidate on the fixed branch is refused the same way.
        for version, releaselevel in (
            ((3, 13, 0), "alpha"),
            ((3, 12, 4), "candidate"),
        ):
            with self.subTest(
                version=version, releaselevel=releaselevel
            ), self._on_windows_asking_as(version, releaselevel):
                with patch.object(renewal.tempfile, "mkdtemp") as mkdtemp, patch.object(
                    subprocess, "run"
                ) as run:
                    with self.assertRaises(renewal.RenewalRefused) as caught:
                        renewal._run_build(self.base, policy_bytes=b'{"a": 1}')
                self.assertEqual(
                    caught.exception.reason, "policy_temp_python_unpatched"
                )
                self.assertEqual(str(caught.exception), "policy_temp_python_unpatched")
                mkdtemp.assert_not_called()
                run.assert_not_called()

    def test_the_micros_the_fix_names_are_allowed(self) -> None:
        for version in ((3, 11, 10), (3, 12, 4), (3, 13, 0), (3, 14, 3)):
            with self.subTest(version=version), self._on_windows_asking_as(version):
                directory = renewal._private_policy_directory()
                try:
                    self.assertTrue(directory.is_dir())
                    self.assertTrue(
                        directory.name.startswith(renewal._POLICY_TEMP_PREFIX)
                    )
                finally:
                    renewal._discard_private_directory(directory)
                self.assertFalse(directory.exists())

    def test_posix_honours_the_mode_and_is_allowed_at_any_version(self) -> None:
        for version in ((3, 9, 0), (3, 11, 9), (3, 12, 3)):
            with self.subTest(version=version):
                with patch.object(
                    renewal, "_policy_temp_platform", return_value="posix"
                ), patch.object(sys, "version_info", version):
                    directory = renewal._private_policy_directory()
                    try:
                        self.assertTrue(directory.is_dir())
                    finally:
                        renewal._discard_private_directory(directory)
                self.assertFalse(directory.exists())

    def test_the_version_matrix_is_the_fix_that_shipped(self) -> None:
        usable = renewal._policy_temp_usable_for
        # Vulnerable on Windows, one micro below the release that fixed it.
        self.assertFalse(usable((3, 10, 14, "final"), "nt"))
        self.assertFalse(usable((3, 11, 9, "final"), "nt"))
        self.assertFalse(usable((3, 12, 3, "final"), "nt"))
        # Fixed: the named micros and everything after them.
        self.assertTrue(usable((3, 11, 10, "final"), "nt"))
        self.assertTrue(usable((3, 12, 4, "final"), "nt"))
        self.assertTrue(usable((3, 13, 0, "final"), "nt"))
        self.assertTrue(usable((3, 14, 3, "final"), "nt"))
        # The decision is by version, not by release level: the 3.13 fix
        # shipped in 3.13.0b1, so 3.13.0b2 carries it; 3.14 forked after the
        # fix, so its pre-releases do too. An alpha before the fix still does
        # not, and 3.12.4 was final-only.
        self.assertTrue(usable((3, 13, 0, "beta"), "nt"))
        self.assertTrue(usable((3, 14, 3, "beta"), "nt"))
        self.assertTrue(usable((3, 14, 0, "alpha"), "nt"))
        self.assertFalse(usable((3, 13, 0, "alpha"), "nt"))
        self.assertFalse(usable((3, 12, 4, "candidate"), "nt"))
        self.assertFalse(usable((3, 11, 10, "candidate"), "nt"))
        # 3.10.15 received the fix but is below the package floor.
        self.assertFalse(usable((3, 10, 15, "final"), "nt"))
        # POSIX honours the mode, so the version never enters into it --
        # pre-releases included.
        for releaselevel in ("final", "alpha", "candidate"):
            for version in ((3, 8, 0), (3, 11, 9), (3, 12, 3)):
                self.assertTrue(usable((*version, releaselevel), "posix"))

    def test_posix_takes_a_prerelease(self) -> None:
        # 3.13.0a6 is refused on Windows and accepted on POSIX: the mode
        # argument is honoured there, so there is nothing the guard protects.
        with patch.object(
            renewal, "_policy_temp_platform", return_value="posix"
        ), patch.object(sys, "version_info", _VersionInfo(3, 13, 0, "alpha")):
            directory = renewal._private_policy_directory()
            try:
                self.assertTrue(directory.is_dir())
            finally:
                renewal._discard_private_directory(directory)
        self.assertFalse(directory.exists())

    @unittest.skipUnless(
        _HOST_ALLOWS_POLICY_TEMP,
        "this host refuses the private policy temp (policy_temp_python_unpatched); "
        "the refusal itself is asserted in UnpatchedHostRenewalTest",
    )
    def test_this_host_is_allowed(self) -> None:
        """The guard must not refuse the interpreter the suite is running on."""
        self.assertTrue(renewal._policy_temp_usable())


class PrivateDirectoryCleanupTest(_Base):
    """(r8-2) the removal is never what decides a renewal.

    ``_discard_private_directory`` runs from a ``finally``. An exception there
    would replace the build's own outcome -- 97d59d2 with a successful build
    returned 0 -- so every failure is caught, up to three passes are tried, and
    the tree is then *looked at*: only a confirmed absence counts. A tree that
    is still there is named by a bare token and nothing else.
    """

    def _run(self) -> tuple[int, list[Path]]:
        """One real ``_run_build`` whose child is a successful no-op."""
        trees: list[Path] = []

        def child(command: list[str], **kwargs: object) -> object:
            policy = Path(command[command.index("--policy") + 1])
            trees.append(policy.parent)
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(subprocess, "run", child):
            code = renewal._run_build(self.base, policy_bytes=b'{"v": 1}')
        return code, trees

    @unittest.skipUnless(
        _HOST_ALLOWS_POLICY_TEMP,
        "this host refuses the private policy temp (policy_temp_python_unpatched); "
        "the refusal itself is asserted in UnpatchedHostRenewalTest",
    )
    def test_a_successful_build_is_still_zero_when_removal_always_fails(self) -> None:
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("always")
            with patch.object(
                renewal.shutil, "rmtree", side_effect=PermissionError("in use")
            ):
                code, trees = self._run()
        self.assertEqual(code, 0)
        tree = trees[0]
        # The tree is still there, and that is what the token says.
        self.assertTrue(tree.exists())
        self.assertEqual(
            [str(item.message) for item in recorded],
            [renewal._PRIVATE_DIRECTORY_CLEANUP_TOKEN],
        )
        # A bare token: the path is nowhere in it.
        self.assertNotIn(str(tree), str(recorded[0].message))
        self.assertNotIn(tree.name, str(recorded[0].message))
        # Leave nothing behind for the next test's temp root.
        shutil.rmtree(tree, ignore_errors=True)

    @unittest.skipUnless(
        _HOST_ALLOWS_POLICY_TEMP,
        "this host refuses the private policy temp (policy_temp_python_unpatched); "
        "the refusal itself is asserted in UnpatchedHostRenewalTest",
    )
    def test_a_removal_that_succeeds_on_the_third_pass_is_quiet(self) -> None:
        real_rmtree = shutil.rmtree
        calls = {"passes": 0}

        def twice_then_ok(
            target: str | bytes | os.PathLike[str], **kwargs: Any
        ) -> None:
            calls["passes"] += 1
            if calls["passes"] < 3:
                # What Windows says while the child still holds the file.
                raise PermissionError("the process cannot access the file")
            real_rmtree(target, **kwargs)

        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("always")
            with patch.object(renewal.shutil, "rmtree", twice_then_ok):
                code, trees = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(calls["passes"], 3)
        self.assertEqual([str(item.message) for item in recorded], [])
        self.assertFalse(trees[0].exists())

    @unittest.skipUnless(
        _HOST_ALLOWS_POLICY_TEMP,
        "this host refuses the private policy temp (policy_temp_python_unpatched); "
        "the refusal itself is asserted in UnpatchedHostRenewalTest",
    )
    def test_a_removal_that_does_nothing_is_not_believed(self) -> None:
        # No exception, no removal: the question is whether the tree is gone.
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("always")
            with patch.object(renewal.shutil, "rmtree", return_value=None):
                code, trees = self._run()
        self.assertEqual(code, 0)
        self.assertTrue(trees[0].exists())
        self.assertEqual(
            [str(item.message) for item in recorded],
            [renewal._PRIVATE_DIRECTORY_CLEANUP_TOKEN],
        )
        shutil.rmtree(trees[0], ignore_errors=True)

    def test_a_query_error_is_not_an_absence(self) -> None:
        missing = self.base / "not-there"
        self.assertTrue(renewal._private_directory_gone(missing))
        self.assertFalse(renewal._private_directory_gone(self.base))
        # Access denied is an answer nobody got: not "gone".
        with patch.object(renewal.os, "lstat", side_effect=PermissionError("denied")):
            self.assertFalse(renewal._private_directory_gone(self.base))

    def test_a_look_that_raises_something_else_still_does_not_propagate(self) -> None:
        tree = self.base / "dayz-mcp-policy-victim"
        tree.mkdir()
        (tree / "policy-x.json").write_bytes(b"{}")
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("always")
            with patch.object(
                renewal, "_private_directory_gone", side_effect=ValueError("boom")
            ):
                renewal._discard_private_directory(tree)
        # No answer ever came, so nothing was believed: the token is the only
        # thing said, and the removal itself still happened.
        self.assertEqual(
            [str(item.message) for item in recorded],
            [renewal._PRIVATE_DIRECTORY_CLEANUP_TOKEN],
        )
        self.assertFalse(tree.exists())

    @unittest.skipUnless(
        _HOST_ALLOWS_POLICY_TEMP,
        "this host refuses the private policy temp (policy_temp_python_unpatched); "
        "the refusal itself is asserted in UnpatchedHostRenewalTest",
    )
    def test_a_write_failure_cleans_the_tree_it_just_made(self) -> None:
        created: list[Path] = []
        real_directory = renewal._private_policy_directory

        def spy() -> Path:
            directory = real_directory()
            created.append(directory)
            return directory

        def failing_fsync(descriptor: int) -> None:
            raise OSError(13, "Permission denied", str(created[0]))

        with patch.object(renewal, "_private_policy_directory", spy), patch.object(
            renewal.os, "fsync", failing_fsync
        ), patch.object(subprocess, "run") as run:
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._run_build(self.base, policy_bytes=b'{"v": 1}')
        self.assertEqual(caught.exception.reason, "build_failed")
        self.assertEqual(caught.exception.detail, "PermissionError")
        run.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())


@unittest.skipUnless(
    _HOST_ALLOWS_POLICY_TEMP,
    "this host refuses the private policy temp (policy_temp_python_unpatched); "
    "the refusal itself is asserted in UnpatchedHostRenewalTest",
)
class TempPathNeverInAnErrorTest(_Base):
    """(r8-2) a refusal names a token, never the tree it just made.

    ``TimeoutExpired`` carries the command, and the command names the private
    policy file; an ``OSError`` from the write carries whatever the platform
    put in it. Both are raised ``from None``, so neither the formatted
    traceback nor the error's own rendering can hand the path (or the policy
    bytes) to whatever reads the refusal.
    """

    def _assert_pathless(self, error: BaseException, tree: Path) -> None:
        formatted = "".join(traceback.format_exception(error))
        self.assertNotIn(str(tree), formatted)
        self.assertNotIn(tree.name, formatted)
        self.assertNotIn("policy-", formatted)
        self.assertNotIn("During handling", formatted)
        self.assertNotIn("The above exception", formatted)
        for rendering in (str(error), repr(error)):
            self.assertNotIn(str(tree), rendering)
            self.assertNotIn(tree.name, rendering)

    def test_a_timeout_names_the_token_and_not_the_tree(self) -> None:
        trees: list[Path] = []

        def child(command: list[str], **kwargs: object) -> object:
            # The real failure carries the command, so this one does too.
            trees.append(Path(command[command.index("--policy") + 1]).parent)
            raise subprocess.TimeoutExpired(command, 1)

        with patch.object(subprocess, "run", child):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._run_build(self.base, policy_bytes=b'{"v": 1}')
        self.assertEqual(caught.exception.reason, "build_timeout")
        self.assertEqual(str(caught.exception), "build_timeout")
        self.assertIsNone(caught.exception.detail)
        self._assert_pathless(caught.exception, trees[0])
        self.assertFalse(trees[0].exists())

    def test_a_write_failure_names_the_type_and_not_the_tree(self) -> None:
        created: list[Path] = []
        real_directory = renewal._private_policy_directory

        def spy() -> Path:
            directory = real_directory()
            created.append(directory)
            return directory

        def failing_mkstemp(*, prefix: str, suffix: str, dir: str):
            raise FileNotFoundError(2, "No such file or directory", dir)

        with patch.object(renewal, "_private_policy_directory", spy), patch.object(
            renewal.tempfile, "mkstemp", failing_mkstemp
        ):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._run_build(self.base, policy_bytes=b'{"v": 1}')
        self.assertEqual(caught.exception.reason, "build_failed")
        self.assertEqual(caught.exception.detail, "FileNotFoundError")
        self._assert_pathless(caught.exception, created[0])
        self.assertFalse(created[0].exists())


class UnpatchedHostRenewalTest(_RenewBase):
    """A Windows interpreter the CVE-2024-4030 guard refuses gets no renewal.

    The guard is forced by asking it as Windows CPython 3.11.9 (what the CI
    runners use), so this runs on a patched host too, Willy's 3.14 included,
    and does not depend on the interpreter the suite happens to run on. The
    real build path runs: renew hands it the verified policy bytes, and the
    private temp it would need is refused before anything is created or any
    child is launched.
    """

    def test_renew_is_rejected_with_policy_temp_python_unpatched(self) -> None:
        self.renew_ready()
        bundle_before = {
            name: (self.fixture.root / name).read_bytes()
            for name in ("closure-manifest.json", "app.pyz")
        }
        info = _VersionInfo(3, 11, 9, "final")
        with patch.object(
            renewal, "_policy_temp_platform", return_value="nt"
        ), patch.object(sys, "version_info", info), patch.object(
            renewal.tempfile, "mkdtemp"
        ) as mkdtemp, patch.object(subprocess, "run") as run:
            self.assertFalse(renewal._policy_temp_usable())
            with self.assertRaises(renewal.RenewalRefused) as caught:
                self.renew(policy_path=self.iso_policy, run_build=renewal._run_build)
        self.assertEqual(caught.exception.reason, "policy_temp_python_unpatched")
        mkdtemp.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), self.registry_before)
        self.assertFalse(self.receipts.exists())
        for name, before in bundle_before.items():
            self.assertEqual((self.fixture.root / name).read_bytes(), before, name)


if __name__ == "__main__":
    unittest.main()
