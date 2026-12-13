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
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from unittest.mock import patch

from dayz_mcp import doctor
from dayz_mcp import launcher_registry
from dayz_mcp import native_bundle
from dayz_mcp import native_bundle_renewal as renewal
from tests.native_bundle_helpers import write_loadable_bundle

TOOLS_DIR = Path(__file__).resolve().parents[1]
PACKAGE = Path(native_bundle.__file__).resolve().parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "launcher_signers_1213"
POLICY_ENV = "DAYZ_MCP_LAUNCHER_POLICY"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest().upper()


def _canonical(value: dict[str, object]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        + "\n"
    ).encode("utf-8")


def _source_pins() -> dict[str, str]:
    return {
        key: _sha((PACKAGE / module).read_bytes())
        for key, module in native_bundle._HASHED_MODULES.items()
    }


def _fixture_document(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_bytes())


@contextmanager
def _environment(**values: str | None) -> Iterator[None]:
    """A scratch environment: no inherited policy, LOCALAPPDATA where we say."""
    saved = dict(os.environ)
    for key in (POLICY_ENV, "LOCALAPPDATA"):
        os.environ.pop(key, None)
    os.environ.update({key: value for key, value in values.items() if value is not None})
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _rebased(value: object, base: Path) -> object:
    """``C:\\fixture\\...`` -> ``<temp base>\\...``, so identities can be sealed."""
    if isinstance(value, dict):
        return {key: _rebased(item, base) for key, item in value.items()}
    if isinstance(value, list):
        return [_rebased(item, base) for item in value]
    if isinstance(value, str) and value.startswith("C:\\fixture"):
        return str(base) + value[len("C:\\fixture") :]
    return value


def _materialize_policy(name: str, base: Path) -> Path:
    """A fixture policy with every root pointing at a real temporary directory.

    The builder seals the directory identities the document names, so the
    policies cannot be used where they are written.
    """
    document = _rebased(_fixture_document(name), base)
    assert isinstance(document, dict)
    target = base / name
    target.write_bytes(_canonical(document))
    for project in document["projects"]:
        directories = [
            project["default_source"]["path"],
            project["dev_root"]["path"],
            project["build_temp_root"],
            project["game_directory"],
            project["mods_root"],
            *[item["path"] for item in project["mission_roots"]],
            *[item["path"] for item in project["mod_roots"]],
            *project["mission_aliases"].values(),
        ]
        for directory in directories:
            Path(directory).mkdir(parents=True, exist_ok=True)
        diag = Path(project["diag_executable"])
        diag.parent.mkdir(parents=True, exist_ok=True)
        diag.write_bytes(b"MZ fixture diag " + name.encode("ascii"))
    return target


def _policy_documents(path: Path) -> tuple[bytes, bytes]:
    import build_native_launcher as builder

    return builder._emit_policy_documents(builder.load_launcher_policy_source(path))


class Fixture:
    """A tools root, the bundle under it, and the two DayZ externals.

    The layout is the installed one: the bundle is
    ``<tools>/native-launchers/dayz-test-v1`` and the journal belongs to
    ``<tools>``, so the tests never have to tell the code where to look.
    """

    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        self.tools = self.base / "tools"
        self.root = self.tools / "native-launchers" / "dayz-test-v1"
        self.src = self.root / "src"
        self.package = self.tools / "dayz_mcp"
        self.externals = self.base / "externals"
        self.local = self.base / "la"
        for directory in (self.src, self.package, self.externals, self.local):
            directory.mkdir(parents=True, exist_ok=True)
        # The tree a build would run from: today's builder (post-#521), the
        # locked dependencies and the packaged modules as they are on disk.
        shutil.copy2(
            TOOLS_DIR / "build_native_launcher.py",
            self.tools / "build_native_launcher.py",
        )
        shutil.copy2(TOOLS_DIR / "dependency-lock.json", self.tools / "dependency-lock.json")
        shutil.copy2(
            TOOLS_DIR / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py",
            self.src / "app_main.py",
        )
        shutil.copy2(
            TOOLS_DIR / "native-launchers" / "dayz-test-v1" / "src" / "launcher.cpp",
            self.src / "launcher.cpp",
        )
        for member in native_bundle._APP_MEMBERS:
            if member == "__main__.py":
                continue
            shutil.copy2(PACKAGE / member.split("/", 1)[1], self.tools / member)
        self.external_paths: list[Path] = []
        self.manifest_sha = ""

    # -- sealing ----------------------------------------------------------

    def external_names(self) -> list[str]:
        entries = _fixture_document("closure-manifest.json")["entries"]
        return [
            Path(str(item["path"])).name
            for item in entries
            if item["kind"] == "external"
        ]

    def app_pyz(self) -> bytes:
        files = {"__main__.py": (self.src / "app_main.py").read_bytes()}
        for member in native_bundle._APP_MEMBERS:
            if member == "__main__.py":
                continue
            files[member] = (self.tools / member).read_bytes()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in sorted(files):
                archive.writestr(name, files[name])
        return buffer.getvalue()

    def live_contract(self) -> dict[str, object]:
        """What a build of this tools tree right now would seal."""
        return {
            "builder_sha256": _sha(
                (self.tools / "build_native_launcher.py").read_bytes()
            ),
            "dependency_lock_sha256": _sha(
                (self.tools / "dependency-lock.json").read_bytes()
            ),
            "format_version": 1,
            "sources": {
                "app_main.py": _sha((self.src / "app_main.py").read_bytes()),
                "launcher.cpp": _sha((self.src / "launcher.cpp").read_bytes()),
            },
        }

    def seal(
        self,
        *,
        contract: dict[str, object] | None = None,
        policy: Path | None = None,
        names: list[str] | None = None,
    ) -> str:
        raw_app = self.app_pyz()
        (self.root / "app.pyz").write_bytes(raw_app)
        (self.root / "build-contract.json").write_bytes(
            _canonical(contract if contract is not None else self.live_contract())
        )
        request_policy, worker_runtime = (
            (None, None) if policy is None else _policy_documents(policy)
        )
        self.external_paths = []
        entries: list[dict[str, object]] = [
            {
                "kind": "bundle",
                "path": "app.pyz",
                "sha256": _sha(raw_app),
                "size": len(raw_app),
            }
        ]
        for name in names if names is not None else self.external_names():
            path = self.externals / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"sealed-external:" + name.encode("ascii"))
            info = path.stat()
            self.external_paths.append(path)
            entries.append(
                {
                    "identity": {
                        "file_id": native_bundle._manifest_file_id(info),
                        "volume_serial_number": int(info.st_dev),
                    },
                    "kind": "external",
                    "path": ntpath.normpath(str(path)),
                    "sha256": _sha(path.read_bytes()),
                    "size": int(info.st_size),
                }
            )
        entries.sort(key=lambda item: (str(item["kind"]), str(item["path"]).casefold()))
        # The key set is the real bundle's (fixtures/closure-manifest.json):
        # the manifest is closed, so a fixture that invents a key never loads.
        manifest: dict[str, object] = dict(_fixture_document("closure-manifest.json"))
        manifest["entries"] = entries
        manifest["request_policy_sha256"] = (
            _sha(request_policy) if request_policy is not None else "66" * 32
        )
        manifest["worker_runtime_sha256"] = (
            _sha(worker_runtime) if worker_runtime is not None else "77" * 32
        )
        manifest.update(_source_pins())
        raw = _canonical(manifest)
        (self.root / "closure-manifest.json").write_bytes(raw)
        self.manifest_sha = _sha(raw)
        return self.manifest_sha

    def drift(self, name: str, raw: bytes = b"steam-update-2026-12-13") -> Path:
        path = self.externals / name
        path.write_bytes(raw)
        return path

    def reseal_current(self, *, policy: Path | None = None) -> str:
        """Reseal the manifest from the externals as they are NOW.

        What a real build publishes: it records the bytes it finds, it does not
        write them. ``policy`` swaps the two document hashes, which is how a
        policy edited while the build ran shows up in the published manifest.
        """
        manifest = json.loads((self.root / "closure-manifest.json").read_bytes())
        entries = manifest["entries"]
        assert isinstance(entries, list)
        for item in entries:
            if not isinstance(item, dict) or item.get("kind") != "external":
                continue
            path = Path(str(item["path"]))
            info = path.stat()
            item["sha256"] = _sha(path.read_bytes())
            item["size"] = int(info.st_size)
            item["identity"] = {
                "file_id": native_bundle._manifest_file_id(info),
                "volume_serial_number": int(info.st_dev),
            }
        if policy is not None:
            request_policy, worker_runtime = _policy_documents(policy)
            manifest["request_policy_sha256"] = _sha(request_policy)
            manifest["worker_runtime_sha256"] = _sha(worker_runtime)
        raw = _canonical(manifest)
        (self.root / "closure-manifest.json").write_bytes(raw)
        self.manifest_sha = _sha(raw)
        return self.manifest_sha

    # -- journals ---------------------------------------------------------

    def per_root_journal(self) -> Path:
        return self.tools / "launcher-signers.json"

    def legacy_journal(self) -> Path:
        return self.local / "DayZ_MCP" / "launcher-signers.json"

    def rows(
        self,
        *,
        manifest_sha: str | None = None,
        subject: str | None = None,
        paths: list[Path] | None = None,
    ) -> dict[str, dict[str, object]]:
        return {
            ntpath.normcase(str(path)): {
                "sealed_sha256": manifest_sha or self.manifest_sha,
                "subject": subject,
                "observed_at": "2026-12-13T00:00:00Z",
            }
            for path in (paths if paths is not None else self.external_paths)
        }

    def write_journal(self, path: Path, rows: dict[str, dict[str, object]]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_canonical({"format_version": 1, "entries": rows}))
        return path

    def observe(self) -> Path:
        """The baseline a bundle needs before it can be about anything else.

        Rows bound to THIS manifest for every external, in this tools tree's
        journal: without it every drifted external is ``no_signer_baseline``,
        which would drown the reason the test is actually asserting.
        """
        return self.write_journal(self.per_root_journal(), self.rows())

    def patches(self) -> list[Any]:
        return [
            patch.object(
                native_bundle,
                "_external_paths",
                return_value=frozenset(
                    ntpath.normcase(str(path)) for path in self.external_paths
                ),
            ),
            patch.object(native_bundle, "_runtime_layout", return_value=object()),
        ]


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
            result = self.renew(policy_path="launcher-policy-iso.json", run_build=build)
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
        result = self.renew(policy_path=iso_policy, dry_run=True)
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
            self.renew(policy_path=other_policy)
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
