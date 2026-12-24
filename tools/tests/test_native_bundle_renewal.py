"""native_bundle_renewal: classification, guards and the build/replace order.

Every test is fake-based: no MSVC, no Steam, no network, no real DayZ Tools.
The fixture bundle is a directory with a real closure manifest (sealed against
this tree's pinned sources) and a build-contract.json; ``native_bundle
._external_paths`` is patched to the fixture externals for the duration.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from dayz_mcp import launcher_registry_update as updater
from dayz_mcp import native_bundle
from dayz_mcp import native_bundle_renewal as renewal
from tests._tiers import slow_test

TOOLS_DIR = Path(__file__).resolve().parents[1]
BASELINE = b'{\n  "format_version": 1,\n  "launchers": []\n}\n'


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest().upper()


def _raising(error: BaseException):
    def raiser(*_args: object, **_kwargs: object):
        raise error

    return raiser


def _canonical(value: dict[str, object]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        + "\n"
    ).encode("utf-8")


def _source_pins() -> dict[str, str]:
    package = Path(native_bundle.__file__).resolve().parent
    return {
        key: _sha((package / module).read_bytes())
        for key, module in native_bundle._HASHED_MODULES.items()
    }


_APP_PYZ_CACHE: bytes | None = None


def _this_tree_app_pyz() -> bytes:
    """The zip builder._build_app_pyz writes, from this tree's packaged modules.

    ``classify`` compares its members with the modules on disk, so the fixture
    needs the real container rather than a placeholder entry.
    """
    global _APP_PYZ_CACHE
    if _APP_PYZ_CACHE is not None:
        return _APP_PYZ_CACHE
    import io
    import zipfile

    import build_native_launcher as builder

    package = Path(native_bundle.__file__).resolve().parent
    source = TOOLS_DIR / "native-launchers" / "dayz-test-v1" / "src"
    files = {
        "__main__.py": (source / "app_main.py").read_bytes(),
        "dayz_mcp/__init__.py": (package / "__init__.py").read_bytes(),
    }
    for name in builder.PACKAGED_MODULES:
        files[f"dayz_mcp/{name}"] = (package / name).read_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    _APP_PYZ_CACHE = buffer.getvalue()
    return _APP_PYZ_CACHE


class Fixture:
    """A bundle root plus the externals it seals, all under one temp dir."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "bundle"
        self.root.mkdir()
        self.externals = base / "externals"
        self.externals.mkdir()
        self.paths: list[Path] = []
        self.manifest_sha = ""
        self.contract_path = self.root / "build-contract.json"
        # A real app.pyz: classify() compares its members with this tree's
        # packaged modules, so the fixture cannot seal a placeholder.
        self.app = self.root / "app.pyz"
        self.app.write_bytes(_this_tree_app_pyz())
        (self.root / "build-contract.json").write_bytes(
            _canonical(
                {
                    "builder_sha256": "11" * 32,
                    "dependency_lock_sha256": "22" * 32,
                    "format_version": 1,
                    "sources": {"app_main.py": "33" * 32, "launcher.cpp": "44" * 32},
                }
            )
        )

    def _write_manifest(
        self,
        entries: list[dict[str, object]],
        addon_builder_dir: str | None = None,
    ) -> str:
        manifest: dict[str, object] = {
            "bundle_id": "dayz-test-v1",
            "entries": entries,
            "format_version": 1,
            "request_policy_sha256": "66" * 32,
            "worker_runtime_sha256": "77" * 32,
            **_source_pins(),
        }
        if addon_builder_dir is not None:
            manifest["addon_builder_dir"] = addon_builder_dir
        raw = _canonical(manifest)
        (self.root / "closure-manifest.json").write_bytes(raw)
        self.manifest_sha = _sha(raw)
        return self.manifest_sha

    def _entries(self) -> list[dict[str, object]]:
        raw = self.app.read_bytes()
        entries: list[dict[str, object]] = [
            {"kind": "bundle", "path": "app.pyz", "sha256": _sha(raw), "size": len(raw)}
        ]
        for path in self.paths:
            info = path.stat()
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
        return entries

    def reseal(self) -> str:
        """Recompute the manifest from the externals as they are now (no writes)."""
        return self._write_manifest(self._entries())

    def seal(
        self,
        names: tuple[str, ...] = ("game.exe", "tool.dll", "helper.xml"),
        *,
        extra_entries: tuple[dict[str, object], ...] = (),
        addon_builder_dir: str | None = None,
    ) -> str:
        self.paths = []
        for name in names:
            path = self.externals / name
            path.write_bytes(b"sealed:" + name.encode("ascii"))
            self.paths.append(path)
        entries = self._entries()
        entries.extend(extra_entries)
        entries.sort(key=lambda item: (str(item["kind"]), str(item["path"]).casefold()))
        return self._write_manifest(entries, addon_builder_dir)

    def drift(self, name: str, raw: bytes = b"new-bytes-from-steam") -> Path:
        path = self.externals / name
        path.write_bytes(raw)
        return path

    def journal(self, subject: object = None, *, manifest: str | None = None) -> dict:
        return {
            ntpath.normcase(str(path)): {
                "sealed_sha256": manifest or self.manifest_sha,
                "subject": subject,
                "observed_at": "2026-12-09T00:00:00Z",
            }
            for path in self.paths
        }

    def paths_patch(self):
        return patch.object(
            native_bundle,
            "_external_paths",
            return_value=frozenset(ntpath.normcase(str(p)) for p in self.paths),
        )

    def root_patch(self):
        return patch.object(native_bundle, "_runtime_layout", return_value=object())


def _classify(fixture: Fixture, **overrides: Any) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "journal": fixture.journal(),
        "build_contract": lambda contract, tools: None,
        "policy": lambda manifest, tools: None,
        "environment": lambda: None,
        "signer": lambda path: None,
        "sleep_fn": lambda seconds: None,
        "stability_interval_s": 0.0,
        "tools_root": TOOLS_DIR,
    }
    kwargs.update(overrides)
    with fixture.paths_patch(), fixture.root_patch():
        return renewal.classify(fixture.root, **kwargs)  # type: ignore[arg-type]


class ClassifyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.fixture = Fixture(self.base)
        self.fixture.seal()
        self.addCleanup(self._temp.cleanup)
        renewal._reset_cooldown()

    def test_a_same_signer_drift_of_one_external_is_renewable(self) -> None:
        self.fixture.drift("game.exe")
        verdict = _classify(self.fixture)
        self.assertTrue(verdict["renewable"])
        self.assertIsNone(verdict["reason"])
        self.assertEqual(verdict["drifted_count"], 1)
        drifted = verdict["drifted"][0]
        self.assertEqual(drifted["rel"], "game.exe")
        self.assertEqual(drifted["kind"], "external")
        self.assertEqual(drifted["drift"], "content")
        self.assertEqual(drifted["sealed_sha256"], _sha(b"sealed:game.exe"))
        self.assertEqual(verdict["manifest_sha256"], self.fixture.manifest_sha)

    def test_no_drift_is_already_fresh_and_not_renewable(self) -> None:
        verdict = _classify(self.fixture)
        self.assertFalse(verdict["renewable"])
        self.assertEqual(verdict["reason"], "already_fresh")
        self.assertEqual(verdict["drifted"], [])

    def test_identity_only_drift_counts_as_drift(self) -> None:
        # Same size and sha, different file id: the loader fails on identity.
        drifted_path = self.fixture.paths[0]
        real = native_bundle._open_verified_file

        def open_verified(path, **kwargs):
            if path == drifted_path:
                raise ValueError("invalid_native_launcher_bundle")
            return real(path, **kwargs)

        with patch.object(native_bundle, "_open_verified_file", side_effect=open_verified):
            verdict = _classify(
                self.fixture,
                journal=self.fixture.journal(subject="CN=Bohemia"),
                signer=lambda path: "CN=Bohemia",
            )
        self.assertEqual(verdict["drifted_count"], 1)
        self.assertEqual(verdict["drifted"][0]["drift"], "identity")
        self.assertTrue(verdict["renewable"])

    def test_a_non_pe_drift_does_not_consult_the_signer(self) -> None:
        self.fixture.drift("helper.xml")
        probed: list[str] = []

        def signer(path: str) -> None:
            probed.append(path)
            raise AssertionError("a .xml has no signer to compare")

        verdict = _classify(self.fixture, signer=signer)
        self.assertTrue(verdict["renewable"], verdict["reasons"])
        self.assertEqual(probed, [])

    def test_signer_matrix(self) -> None:
        self.fixture.drift("game.exe")
        cases = (
            (None, "CN=Bohemia", "signature_appeared"),
            ("CN=Bohemia", None, "signature_missing"),
            ("CN=Bohemia", "CN=Someone Else", "signer_changed"),
        )
        for before, now, expected in cases:
            with self.subTest(expected=expected):
                verdict = _classify(
                    self.fixture,
                    journal=self.fixture.journal(subject=before),
                    signer=lambda path, now=now: now,
                )
                self.assertEqual(verdict["reason"], expected)
                self.assertFalse(verdict["renewable"])
                self.assertEqual(
                    verdict["drifted"][0]["was_signed"], before is not None
                )
                self.assertEqual(verdict["drifted"][0]["now_signed"], now is not None)

    def test_same_subject_is_accepted_even_if_unsigned_before(self) -> None:
        self.fixture.drift("game.exe")
        verdict = _classify(self.fixture, journal=self.fixture.journal(subject=None))
        self.assertTrue(verdict["renewable"])

    def test_a_file_without_a_journal_row_is_signer_unknown(self) -> None:
        self.fixture.drift("game.exe")
        journal = self.fixture.journal()
        journal.pop(ntpath.normcase(str(self.fixture.paths[0])))
        verdict = _classify(self.fixture, journal=journal)
        self.assertEqual(verdict["reason"], "signer_unknown")

    def test_no_journal_at_all_is_no_signer_baseline(self) -> None:
        self.fixture.drift("game.exe")
        verdict = _classify(self.fixture, journal={})
        self.assertEqual(verdict["reason"], "no_signer_baseline")
        self.assertFalse(verdict["renewable"])

    def test_a_journal_row_from_another_manifest_does_not_count(self) -> None:
        # Rows bound to another seal are not a baseline for this one: the
        # refusal is "nothing was observed here", not "this file is missing
        # from a baseline that exists" (1213).
        self.fixture.drift("game.exe")
        verdict = _classify(
            self.fixture, journal=self.fixture.journal(manifest="99" * 32)
        )
        self.assertEqual(verdict["reason"], "no_signer_baseline")
        self.assertFalse(verdict["renewable"])

    def test_a_file_that_moves_between_two_reads_is_volatile(self) -> None:
        self.fixture.drift("game.exe")
        path = self.fixture.paths[0]
        calls = {"n": 0}

        class _Info:
            def __init__(self, size: int) -> None:
                self.st_size = size
                self.st_mtime_ns = size
                self.st_ino = 7

        def flaky_stat(target: Path):
            if target == path:
                calls["n"] += 1
                return _Info(1 if calls["n"] % 2 else 2)
            return os.stat(target)

        verdict = _classify(
            self.fixture, stat_fn=flaky_stat, journal=self.fixture.journal(subject=None)
        )
        self.assertEqual(verdict["reason"], "file_volatile")
        self.assertEqual(verdict["unstable"], [str(path)])
        self.assertFalse(verdict["renewable"])

    def test_drift_outside_the_sealed_externals_is_refused(self) -> None:
        # A manifest that names an external the current Tools tree does not seal
        # (an AddonBuilder directory moved, or a hand-edited entry).
        outside = self.base / "outside.exe"
        outside.write_bytes(b"not-in-the-sealed-set")
        info = outside.stat()
        (self.fixture.root / "closure-manifest.json").unlink()
        manifest = {
            "bundle_id": "dayz-test-v1",
            "entries": [
                {"kind": "bundle", "path": "app.pyz", "sha256": "55" * 32, "size": 1},
                {
                    "identity": {
                        "file_id": native_bundle._manifest_file_id(info),
                        "volume_serial_number": int(info.st_dev),
                    },
                    "kind": "external",
                    "path": ntpath.normpath(str(outside)),
                    "sha256": _sha(outside.read_bytes()),
                    "size": int(info.st_size),
                },
            ],
            "format_version": 1,
            "request_policy_sha256": "66" * 32,
            "worker_runtime_sha256": "77" * 32,
            **_source_pins(),
        }
        (self.fixture.root / "closure-manifest.json").write_bytes(_canonical(manifest))
        with self.assertRaises(renewal.RenewalRefused) as caught:
            _classify(self.fixture)
        self.assertEqual(caught.exception.reason, "external_set_changed")

    @slow_test
    def test_guards_refuse_a_deliberate_change(self) -> None:
        self.fixture.drift("game.exe")
        cases = (
            (
                "source_pins_stale",
                {"manifest": None},
            ),
            ("builder_changed", {"build_contract": lambda c, t: "builder_changed"}),
            (
                "dependency_lock_changed",
                {"build_contract": lambda c, t: "dependency_lock_changed"},
            ),
            ("sources_changed", {"build_contract": lambda c, t: "sources_changed"}),
            ("policy_changed", {"policy": lambda m, t: "policy_changed"}),
            (
                "cpython_cache_missing_or_drifted",
                {
                    "environment": _raising(
                        renewal.RenewalRefused("cpython_cache_missing_or_drifted")
                    )
                },
            ),
            (
                "toolchain_unavailable",
                {
                    "environment": _raising(
                        renewal.RenewalRefused("toolchain_unavailable")
                    )
                },
            ),
            ("session_active", {"session": lambda: "session_active"}),
            (
                "lease_held_by_other_session",
                {"session": lambda: "lease_held_by_other_session"},
            ),
        )
        for expected, overrides in cases:
            with self.subTest(expected=expected):
                if expected == "source_pins_stale":
                    manifest = json.loads(
                        (self.fixture.root / "closure-manifest.json").read_bytes()
                    )
                    manifest["dayz_test_worker_sha256"] = "00" * 32
                    (self.fixture.root / "closure-manifest.json").write_bytes(
                        _canonical(manifest)
                    )
                    try:
                        verdict = _classify(self.fixture)
                    finally:
                        self.fixture.seal()
                        self.fixture.drift("game.exe")
                else:
                    verdict = _classify(self.fixture, **overrides)
                self.assertEqual(verdict["reason"], expected)
                self.assertFalse(verdict["renewable"])

    def test_a_malformed_build_contract_is_refused(self) -> None:
        self.fixture.drift("game.exe")
        (self.fixture.root / "build-contract.json").write_bytes(b"{not canonical}\n")
        with self.assertRaises(renewal.RenewalRefused) as caught:
            _classify(self.fixture)
        self.assertEqual(caught.exception.reason, "build_contract_invalid")

    def test_the_environment_guard_checks_the_locked_cache_and_toolchain(self) -> None:
        import build_native_launcher as builder

        with patch.object(
            builder, "_load_verified_lock", side_effect=ValueError("locked_file_missing:x")
        ):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._default_environment(TOOLS_DIR)
        self.assertEqual(caught.exception.reason, "toolchain_unavailable")

        cache = self.base / "missing-embed.zip"
        with patch.object(
            builder,
            "_load_verified_lock",
            return_value={
                "remote_artifacts": {
                    "cpython_embed": {"size": 1, "sha256": "0" * 64}
                }
            },
        ), patch.object(builder, "_cache_path", return_value=cache):
            with self.assertRaises(renewal.RenewalRefused) as caught:
                renewal._default_environment(TOOLS_DIR)
        self.assertEqual(caught.exception.reason, "cpython_cache_missing_or_drifted")

    def test_the_build_contract_guard_compares_the_live_bytes(self) -> None:
        tools = self.base / "tools"
        src = tools / "native-launchers" / "dayz-test-v1" / "src"
        src.mkdir(parents=True)
        (tools / "build_native_launcher.py").write_bytes(b"builder")
        (tools / "dependency-lock.json").write_bytes(b"lock")
        (src / "app_main.py").write_bytes(b"app-main")
        (src / "launcher.cpp").write_bytes(b"launcher")
        contract: dict[str, object] = {
            "builder_sha256": _sha(b"builder"),
            "dependency_lock_sha256": _sha(b"lock"),
            "sources": {
                "app_main.py": _sha(b"app-main"),
                "launcher.cpp": _sha(b"launcher"),
            },
        }
        self.assertEqual(renewal._default_build_contract(contract, tools), [])
        (tools / "build_native_launcher.py").write_bytes(b"builder-2")
        self.assertEqual(
            renewal._default_build_contract(contract, tools), ["builder_changed"]
        )
        (tools / "build_native_launcher.py").write_bytes(b"builder")
        (tools / "dependency-lock.json").write_bytes(b"lock-2")
        self.assertEqual(
            renewal._default_build_contract(contract, tools),
            ["dependency_lock_changed"],
        )
        (tools / "dependency-lock.json").write_bytes(b"lock")
        (src / "launcher.cpp").write_bytes(b"launcher-2")
        self.assertEqual(
            renewal._default_build_contract(contract, tools), ["sources_changed"]
        )
        # Both at once: the builder rebuilt AND the C++ moved. Reporting only
        # the first hid the second deploy (1213).
        (tools / "build_native_launcher.py").write_bytes(b"builder-2")
        (src / "app_main.py").write_bytes(b"app-main-2")
        self.assertEqual(
            renewal._default_build_contract(contract, tools),
            ["builder_changed", "sources_changed"],
        )


class RenewTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.fixture = Fixture(self.base)
        self.fixture.seal()
        self.addCleanup(self._temp.cleanup)
        renewal._reset_cooldown()
        self.registry = self.base / "approved-launchers.json"
        self.registry.write_bytes(BASELINE)
        self.lock = self.base / "approved-launchers.lock"
        self.lock.write_bytes(b"lock\n")
        self.receipts = self.base / "receipts"
        self.order: list[str] = []
        self.audit: list[dict[str, object]] = []

    # -- helpers ----------------------------------------------------------

    def _renew(self, **overrides: Any) -> dict[str, object]:
        kwargs: dict[str, object] = {
            "reason": "test",
            "bundle_root": self.fixture.root,
            "registry_path": self.registry,
            "lock_path": self.lock,
            "receipts_path": self.receipts,
            "tools_root": TOOLS_DIR,
            "journal": self.fixture.journal(subject=None),
            "signer": lambda path: None,
            "build_contract": lambda contract, tools: None,
            "policy": lambda manifest, tools: None,
            "environment": lambda: None,
            "sleep_fn": lambda seconds: None,
            "stability_interval_s": 0.0,
            "audit": self.audit.append,
        }
        kwargs.update(overrides)
        with self.fixture.paths_patch(), self.fixture.root_patch():
            return renewal.renew(**kwargs)  # type: ignore[arg-type]

    def _fake_build(self, tools, *, manifest=None, explode: Exception | None = None) -> int:
        self.order.append("build")
        if explode is not None:
            raise explode
        # The build publishes a new manifest: the externals as they are now,
        # resealed (the real builder records them, it does not rewrite them).
        self.fixture.reseal()
        return 0

    def _write_registry(self, sha: str = "A" * 64) -> str:
        entry = {
            "id": "dayz-test-v1",
            "relative_path": "dayz-test-launcher.exe",
            "root": r"C:\fixture\dayz-test-v1",
            "root_file_id": {"file_id": "0" * 32, "volume_serial_number": 1},
            "sha256": sha,
        }
        payload = {"format_version": 1, "launchers": [entry]}
        self.registry.write_bytes(
            json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        )
        return updater._sha256(self.registry.read_bytes())

    def _fake_replace(self, **kwargs: object) -> str:
        self.order.append("replace")
        self.replace_expected = kwargs["expected_sha256"]
        # A real replace changes the registry; model that so a retry rereads it.
        return self._write_registry()

    def test_renew_takes_the_lock_before_the_build_and_replaces_after(self) -> None:
        self.fixture.drift("game.exe")
        seen: dict[str, object] = {}

        def build(tools, manifest=None):
            # The registry lock is held here: a second exclusive acquire fails.
            self.order.append("build")
            from dayz_mcp.registry_lock import acquire_registry_lock

            try:
                acquire_registry_lock(exclusive=True, path=self.lock)
            except RuntimeError as error:
                seen["locked"] = str(error)
            else:
                seen["locked"] = "acquired-twice"
            self.fixture.reseal()
            return 0

        def replace(**kwargs):
            self.order.append("replace")
            seen["expected"] = kwargs["expected_sha256"]
            return "BB" * 32

        result = self._renew(run_build=build, replace=replace)
        self.assertEqual(seen["locked"], "launcher_registry_busy")
        self.assertEqual(self.order, ["build", "replace"])
        self.assertEqual(seen["expected"], updater._sha256(BASELINE))
        self.assertEqual(result["status"], "renewed")
        self.assertEqual(result["registry_sha256_before"], updater._sha256(BASELINE))
        self.assertEqual(result["registry_sha256_after"], "BB" * 32)
        self.assertEqual(result["drifted_count"], 1)
        self.assertEqual(result["build"], "offline+reproducible")
        self.assertIsInstance(result["duration_s"], float)

    def test_a_refusal_never_builds(self) -> None:
        self.fixture.drift("game.exe")
        calls: list[str] = []
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self._renew(
                journal=self.fixture.journal(subject="CN=Other"),
                signer=lambda path: "CN=Different",
                run_build=lambda tools, manifest=None: calls.append("build"),
            )
        self.assertEqual(caught.exception.reason, "signer_changed")
        self.assertEqual(calls, [])
        self.assertEqual(self.registry.read_bytes(), BASELINE)
        self.assertEqual(self.audit[-1]["outcome"], "refused")

    def test_a_failed_build_leaves_bundle_and_registry_intact(self) -> None:
        self.fixture.drift("game.exe")
        before = (self.fixture.root / "closure-manifest.json").read_bytes()
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self._renew(
                run_build=lambda tools, manifest=None: (_ for _ in ()).throw(
                    RuntimeError("cl.exe died")
                ),
                replace=self._fake_replace,
            )
        self.assertEqual(caught.exception.reason, "build_failed")
        self.assertEqual(self.registry.read_bytes(), BASELINE)
        self.assertEqual(
            (self.fixture.root / "closure-manifest.json").read_bytes(), before
        )
        self.assertEqual(self.audit[-1]["outcome"], "failed")
        self.assertEqual(self.order, [])

    def test_a_bundle_in_use_build_refuses_without_touching_the_registry(self) -> None:
        self.fixture.drift("game.exe")
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self._renew(
                run_build=lambda tools, manifest=None: (_ for _ in ()).throw(
                    renewal.BundleInUseError("AddonBuilder.exe holds the bundle")
                ),
                replace=self._fake_replace,
            )
        self.assertEqual(caught.exception.reason, "bundle_in_use")
        self.assertEqual(self.registry.read_bytes(), BASELINE)
        self.assertEqual(self.audit[-1]["outcome"], "refused")

    def test_one_cas_mismatch_is_retried_with_the_sha_actually_on_disk(self) -> None:
        self.fixture.drift("game.exe")
        attempts: list[str] = []

        def replace(**kwargs):
            attempts.append(str(kwargs["expected_sha256"]))
            if len(attempts) == 1:
                # Someone ignored the lock and moved the registry.
                self._write_registry("D" * 64)
                raise RuntimeError("launcher_registry_cas_mismatch")
            return "CC" * 32

        result = self._renew(run_build=self._fake_build, replace=replace)
        self.assertEqual(
            attempts,
            [
                updater._sha256(BASELINE),
                updater._sha256(self.registry.read_bytes()),
            ],
        )
        self.assertEqual(result["status"], "renewed")
        self.assertEqual(result["registry_sha256_after"], "CC" * 32)

    def test_two_cas_mismatches_are_incomplete_with_both_hashes(self) -> None:
        self.fixture.drift("game.exe")

        def replace(**kwargs):
            self._write_registry("D" * 64)
            raise RuntimeError("launcher_registry_cas_mismatch")

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self._renew(run_build=self._fake_build, replace=replace)
        error = caught.exception
        self.assertEqual(error.phase, "cas")
        self.assertEqual(error.before, updater._sha256(BASELINE))
        self.assertEqual(error.after, updater._sha256(self.registry.read_bytes()))
        self.assertEqual(self.audit[-1]["outcome"], "incomplete")
        self.assertEqual(self.audit[-1]["phase"], "cas")

    def test_a_dry_run_classifies_and_writes_nothing(self) -> None:
        self.fixture.drift("game.exe")
        calls: list[str] = []
        result = self._renew(
            dry_run=True, run_build=lambda tools, manifest=None: calls.append("build")
        )
        self.assertEqual(result["status"], "renewable")
        self.assertEqual(result["drifted"], ["game.exe"])
        self.assertEqual(calls, [])
        self.assertEqual(self.registry.read_bytes(), BASELINE)

    def test_cooldown_after_a_failed_attempt_then_retry_after_120s(self) -> None:
        self.fixture.drift("game.exe")
        clock = {"now": 1000.0}
        builds: list[str] = []

        def failing_build(tools, manifest=None):
            builds.append("build")
            raise RuntimeError("boom")

        for _ in range(1):
            with self.assertRaises(renewal.RenewalRefused):
                self._renew(
                    run_build=failing_build,
                    replace=self._fake_replace,
                    now=lambda: clock["now"],
                )
        with self.assertRaises(renewal.RenewalRefused) as caught:
            self._renew(
                run_build=failing_build, replace=self._fake_replace, now=lambda: clock["now"]
            )
        self.assertEqual(caught.exception.reason, "cooling_down")
        self.assertEqual(len(builds), 1)
        clock["now"] += 121.0
        with self.assertRaises(renewal.RenewalRefused) as again:
            self._renew(
                run_build=failing_build, replace=self._fake_replace, now=lambda: clock["now"]
            )
        self.assertEqual(again.exception.reason, "build_failed")
        self.assertEqual(len(builds), 2)

    @slow_test
    def test_two_concurrent_renewals_build_once(self) -> None:
        self.fixture.drift("game.exe")
        builds: list[str] = []
        verdicts: list[dict[str, object]] = []
        barrier = threading.Barrier(2)
        refreshed = threading.Event()
        classify_real = renewal.classify

        def build(tools, manifest=None):
            builds.append("build")
            self.fixture.reseal()
            refreshed.set()
            return 0

        def guarded_classify(*args, **kwargs):
            if refreshed.is_set():
                return {
                    "renewable": False,
                    "reason": "already_fresh",
                    "reasons": [],
                    "drifted": [],
                    "drifted_count": 0,
                    "unstable": [],
                    "manifest_sha256": self.fixture.manifest_sha,
                    "registry_sha256": kwargs.get("registry_sha256"),
                }
            return classify_real(*args, **kwargs)

        def run() -> None:
            barrier.wait()
            try:
                verdicts.append(
                    renewal.renew(
                        reason="concurrent",
                        bundle_root=self.fixture.root,
                        registry_path=self.registry,
                        lock_path=self.lock,
                        receipts_path=self.receipts,
                        tools_root=TOOLS_DIR,
                        journal=self.fixture.journal(subject=None),
                        signer=lambda path: None,
                        build_contract=lambda contract, tools: None,
                        policy=lambda manifest, tools: None,
                        environment=lambda: None,
                        sleep_fn=lambda seconds: None,
                        stability_interval_s=0.0,
                        audit=self.audit.append,
                        run_build=build,
                        replace=self._fake_replace,
                    )
                )
            except BaseException as error:  # pragma: no cover - reported below
                verdicts.append(
                    {"status": f"raised:{type(error).__name__}:{error}"}
                )

        with self.fixture.paths_patch(), self.fixture.root_patch(), patch.object(
            renewal, "classify", side_effect=guarded_classify
        ):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)
        self.assertEqual(len(builds), 1)
        statuses = sorted(str(item.get("status")) for item in verdicts)
        self.assertEqual(statuses, ["already_fresh", "renewed"])

    def test_the_audit_names_paths_hashes_signers_and_duration(self) -> None:
        self.fixture.drift("game.exe")
        self._renew(
            journal=self.fixture.journal(subject="CN=Bohemia"),
            signer=lambda path: "CN=Bohemia",
            run_build=self._fake_build,
            replace=self._fake_replace,
        )
        event = self.audit[-1]
        self.assertEqual(event["event"], "native_launcher_renewal")
        self.assertEqual(event["outcome"], "renewed")
        drifted = event["drifted"][0]
        self.assertEqual(drifted["rel"], "game.exe")
        self.assertEqual(drifted["sealed_sha256"], _sha(b"sealed:game.exe"))
        self.assertEqual(drifted["observed_sha256"], _sha(b"new-bytes-from-steam"))
        self.assertEqual(drifted["observed_size"], len(b"new-bytes-from-steam"))
        self.assertTrue(drifted["was_signed"])
        self.assertTrue(drifted["now_signed"])
        self.assertEqual(event["registry_sha256_before"], updater._sha256(BASELINE))
        self.assertEqual(
            event["registry_sha256_after"], updater._sha256(self.registry.read_bytes())
        )
        self.assertIsInstance(event["duration_s"], float)
        self.assertIsNotNone(event["manifest_sha256_before"])
        self.assertIsNotNone(event["manifest_sha256_after"])
        self.assertNotEqual(
            event["manifest_sha256_before"], event["manifest_sha256_after"]
        )


class CooldownStateTest(unittest.TestCase):
    def test_reset_clears_the_process_state(self) -> None:
        renewal._note_failure("AA" * 32, 10.0)
        self.assertTrue(renewal._cooling_down("AA" * 32, 20.0))
        renewal._reset_cooldown()
        self.assertFalse(renewal._cooling_down("AA" * 32, 20.0))


if __name__ == "__main__":
    unittest.main()
