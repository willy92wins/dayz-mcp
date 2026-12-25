"""ea80 R2: one test per finding of the adversarial review (REVIEW-R1.md).

Each test is the executable form of a repro in ``ea80_repros.py`` /
``ea80_http_and_main.py``: red before the fix, green after it. Faces H1-H12.

The fixture bundle is real in the two places the findings turned on it: its
``app.pyz`` holds the exact bytes of this tree's packaged modules, and its
closure manifest seals the externals under a real directory. Nothing here
builds, touches Steam, the real registry or the daemon.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import ntpath
import os
import shutil
import subprocess
import sys
import threading
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import build_native_launcher as builder
from dayz_mcp import dayz_test_tool
from dayz_mcp import doctor
from dayz_mcp import launcher_registry_update as updater
from dayz_mcp import loopback
from dayz_mcp import native_bundle
from dayz_mcp import native_bundle_renewal as renewal
from dayz_mcp.registry_lock import (
    acquire_registry_lock,
    acquire_registry_lock_with_retry,
)
from tests._tiers import slow_test

TOOLS_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = TOOLS_DIR / "native-launchers" / "dayz-test-v1" / "src"
BASELINE = b'{\n  "format_version": 1,\n  "launchers": []\n}\n'
DRIFT = "invalid_native_launcher_bundle__external_drift"

_APP_PYZ_CACHE: bytes | None = None


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest().upper()


def _canonical(value: dict[str, object]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        + "\n"
    ).encode("utf-8")


def _app_pyz_bytes(package: Path, app_main: Path) -> bytes:
    """The exact zip builder._build_app_pyz writes, from one dayz_mcp tree."""
    buffer = io.BytesIO()
    files = {
        "__main__.py": app_main.read_bytes(),
        "dayz_mcp/__init__.py": (package / "__init__.py").read_bytes(),
    }
    for name in builder.PACKAGED_MODULES:
        files[f"dayz_mcp/{name}"] = (package / name).read_bytes()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    return buffer.getvalue()


def _this_tree_app_pyz() -> bytes:
    global _APP_PYZ_CACHE
    if _APP_PYZ_CACHE is None:
        _APP_PYZ_CACHE = _app_pyz_bytes(
            Path(native_bundle.__file__).resolve().parent, SRC_DIR / "app_main.py"
        )
    return _APP_PYZ_CACHE


def _source_pins(package: Path | None = None) -> dict[str, str]:
    root = package or Path(native_bundle.__file__).resolve().parent
    return {
        key: _sha((root / module).read_bytes())
        for key, module in native_bundle._HASHED_MODULES.items()
    }


class Fixture:
    """A bundle root with a real app.pyz, plus the externals it seals."""

    def __init__(self, base: Path, *, app_pyz: bytes | None = None) -> None:
        self.base = base
        self.root = base / "bundle"
        self.root.mkdir()
        self.externals = base / "externals"
        self.externals.mkdir()
        self.paths: list[Path] = []
        self.app = self.root / "app.pyz"
        self.app.write_bytes(app_pyz if app_pyz is not None else _this_tree_app_pyz())
        self.manifest_sha = ""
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
        return self._write_manifest(self._entries())

    def _write_manifest(self, entries: list[dict[str, object]]) -> str:
        manifest: dict[str, object] = {
            "bundle_id": "dayz-test-v1",
            "entries": entries,
            "format_version": 1,
            "request_policy_sha256": "66" * 32,
            "worker_runtime_sha256": "77" * 32,
            **_source_pins(),
        }
        raw = _canonical(manifest)
        (self.root / "closure-manifest.json").write_bytes(raw)
        self.manifest_sha = _sha(raw)
        return self.manifest_sha

    def seal(self, names: tuple[str, ...] = ("game.exe", "tool.dll", "helper.xml")) -> str:
        self.paths = []
        for name in names:
            path = self.externals / name
            path.write_bytes(b"sealed:" + name.encode("ascii"))
            self.paths.append(path)
        return self._write_manifest(self._entries())

    def drift(self, name: str, raw: bytes = b"new-bytes-from-steam") -> Path:
        path = self.externals / name
        path.write_bytes(raw)
        return path

    def journal(self, subject: object = None) -> dict[str, dict[str, object]]:
        return {
            ntpath.normcase(str(path)): {
                "sealed_sha256": self.manifest_sha,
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

    def layout_patch(self):
        return patch.object(native_bundle, "_runtime_layout", return_value=object())

    def classify(self, **overrides: Any) -> dict[str, object]:
        kwargs: dict[str, object] = {
            "journal": self.journal(),
            "build_contract": lambda contract, tools: None,
            "policy": lambda manifest, tools: None,
            "environment": lambda: None,
            "signer": lambda path: None,
            "sleep_fn": lambda seconds: None,
            "stability_interval_s": 0.0,
            "tools_root": TOOLS_DIR,
        }
        kwargs.update(overrides)
        with self.paths_patch(), self.layout_patch():
            return renewal.classify(self.root, **kwargs)  # type: ignore[arg-type]


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        renewal._reset_cooldown()


# ---------------------------------------------------------------------------
# H2: the whole packaged set, not just the four source pins


class _FakeToolsTree:
    """A tools tree whose packaged modules can be tampered with safely."""

    def __init__(self, base: Path) -> None:
        self.root = base / "tools"
        self.package = self.root / "dayz_mcp"
        self.package.mkdir(parents=True)
        self.src = self.root / "native-launchers" / "dayz-test-v1" / "src"
        self.src.mkdir(parents=True)
        shutil.copy2(
            Path(native_bundle.__file__).resolve().parent / "__init__.py",
            self.package / "__init__.py",
        )
        for name in builder.PACKAGED_MODULES:
            shutil.copy2(
                Path(native_bundle.__file__).resolve().parent / name,
                self.package / name,
            )
        shutil.copy2(SRC_DIR / "app_main.py", self.src / "app_main.py")

    def app_pyz(self) -> bytes:
        return _app_pyz_bytes(self.package, self.src / "app_main.py")


class PackagedModulesTest(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.tools = _FakeToolsTree(self.base)
        self.fixture = Fixture(self.base, app_pyz=self.tools.app_pyz())
        self.fixture.seal()
        self.fixture.drift("tool.dll")

    def _classify(self, **overrides: Any) -> dict[str, object]:
        kwargs: dict[str, Any] = {"tools_root": self.tools.root}
        kwargs.update(overrides)
        return self.fixture.classify(**kwargs)

    def test_a_changed_packaged_module_is_source_changed(self) -> None:
        self.assertTrue(self._classify()["renewable"])
        target = self.tools.package / "server_cli.py"
        target.write_bytes(target.read_bytes() + b"\n# TAMPERED_UNDEPLOYED_CODE\n")
        verdict = self._classify()
        self.assertFalse(verdict["renewable"])
        self.assertIn("source_changed", verdict["reasons"])

    def test_a_changed_init_is_source_changed(self) -> None:
        target = self.tools.package / "__init__.py"
        target.write_bytes(target.read_bytes() + b"\n# extra\n")
        verdict = self._classify()
        self.assertFalse(verdict["renewable"])
        self.assertIn("source_changed", verdict["reasons"])

    def test_an_extra_member_in_app_pyz_is_source_changed(self) -> None:
        with zipfile.ZipFile(self.fixture.app, "a") as archive:
            archive.writestr("dayz_mcp/smuggled.py", b"pass\n")
        verdict = self._classify()
        self.assertFalse(verdict["renewable"])
        self.assertIn("source_changed", verdict["reasons"])

    def test_a_missing_app_pyz_is_source_changed(self) -> None:
        (self.fixture.root / "app.pyz").unlink()
        verdict = self._classify()
        self.assertFalse(verdict["renewable"])
        self.assertIn("source_changed", verdict["reasons"])


# ---------------------------------------------------------------------------
# H3: the policy guard seals the worker runtime too


class WorkerRuntimePolicyTest(_Base):
    def test_a_worker_runtime_only_change_is_policy_changed(self) -> None:
        dev_root = self.base / "dev"
        mod_root = self.base / "mods"
        mission_root = self.base / "missions"
        for directory in (dev_root, mod_root, mission_root):
            directory.mkdir()
        policy_path = self.base / "launcher-policy.json"

        def document(diag: str, extra_args: list[str] | None = None) -> dict:
            project: dict[str, object] = {
                "build_source_basename": "ExampleMod",
                "build_temp_root": str(self.base / "build_tmp"),
                "default_base_mods": [],
                "default_source": {"allow_root_junction": False, "path": str(dev_root)},
                "dev_root": {"allow_root_junction": False, "path": str(dev_root)},
                "diag_executable": diag,
                "game_directory": str(self.base / "game"),
                "mission_aliases": {
                    "chernarus": str(mission_root / "dayzOffline.chernarusplus"),
                    "livonia": str(mission_root / "dayzOffline.enoch"),
                    "sakhal": str(mission_root / "dayzOffline.sakhal"),
                },
                "mission_roots": [
                    {"allow_root_junction": False, "path": str(mission_root)}
                ],
                "mod": "ExampleMod",
                "mod_roots": [{"allow_root_junction": False, "path": str(mod_root)}],
                "mods_root": str(mod_root),
            }
            if extra_args is not None:
                project["server_extra_args"] = extra_args
            return {"format_version": 1, "projects": [project]}

        policy_path.write_text(
            json.dumps(document(str(self.base / "game" / "DayZDiag_x64.exe"))),
            encoding="utf-8",
        )
        request_1, runtime_1 = builder._emit_policy_documents(
            builder.load_launcher_policy_source(policy_path)
        )
        policy_path.write_text(
            json.dumps(
                document(
                    str(self.base / "evil" / "RogueDiag.exe"), ["-freezecheck"]
                )
            ),
            encoding="utf-8",
        )
        request_2, runtime_2 = builder._emit_policy_documents(
            builder.load_launcher_policy_source(policy_path)
        )
        self.assertEqual(_sha(request_1), _sha(request_2))
        self.assertNotEqual(_sha(runtime_1), _sha(runtime_2))

        manifest = {
            "request_policy_sha256": _sha(request_1),
            "worker_runtime_sha256": _sha(runtime_1),
        }
        with patch.dict(os.environ, {"DAYZ_MCP_LAUNCHER_POLICY": str(policy_path)}):
            self.assertEqual(
                renewal._default_policy(manifest, TOOLS_DIR), "policy_changed"
            )
            # And the untouched policy still passes: the guard is not a blanket no.
            manifest_ok = {
                "request_policy_sha256": _sha(request_2),
                "worker_runtime_sha256": _sha(runtime_2),
            }
            self.assertIsNone(renewal._default_policy(manifest_ok, TOOLS_DIR))


# ---------------------------------------------------------------------------
# H4: a signer probe that fails is a refusal, never "unsigned"


class SignerProbeFailureTest(_Base):
    def test_a_failing_probe_is_signer_probe_failed(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.drift("tool.dll")

        def failing(_path: str) -> str | None:
            raise OSError("WinVerifyTrust failed / sharing violation")

        verdict = fixture.classify(
            journal=fixture.journal(subject=None), signer=failing
        )
        self.assertFalse(verdict["renewable"])
        self.assertIn("signer_probe_failed", verdict["reasons"])


# ---------------------------------------------------------------------------
# H7: hardlinks and reparse points in the path are refused


class FileIdentityTest(_Base):
    def test_a_hardlinked_external_is_refused(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        other = self.base / "elsewhere.dll"
        other.write_bytes(b"hardlinked-external-bytes")
        target = fixture.externals / "tool.dll"
        target.unlink()
        os.link(other, target)
        self.assertEqual(os.lstat(target).st_nlink, 2)
        verdict = fixture.classify()
        self.assertFalse(verdict["renewable"])
        self.assertIn("external_not_regular", verdict["reasons"])

    @slow_test
    def test_a_junction_above_an_external_is_refused(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        target_dir = self.base / "rogue_target"
        target_dir.mkdir()
        for path in fixture.paths:
            (target_dir / path.name).write_bytes(b"from-junction:" + path.name.encode())
        shutil.rmtree(fixture.externals)
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(fixture.externals), str(target_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if created.returncode != 0:
            self.skipTest(f"mklink /J unavailable: {created.stderr.strip()}")
        verdict = fixture.classify()
        self.assertFalse(verdict["renewable"])
        self.assertIn("external_not_regular", verdict["reasons"])


# ---------------------------------------------------------------------------
# H5: what the build sealed must be what classify approved


class PostBuildVerificationTest(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.fixture = Fixture(self.base)
        self.fixture.seal()
        self.fixture.drift("game.exe", b"steam-v2-bohemia")
        self.registry = self.base / "approved-launchers.json"
        self.registry.write_bytes(BASELINE)
        self.lock = self.base / "approved-launchers.lock"
        self.lock.write_bytes(b"lock\n")
        self.receipts = self.base / "receipts"
        self.signers = {"game.exe": "CN=BOHEMIA"}
        self.replaced: list[str] = []

    def _renew(self, **overrides: Any) -> dict[str, object]:
        kwargs: dict[str, Any] = {
            "reason": "test",
            "bundle_root": self.fixture.root,
            "registry_path": self.registry,
            "lock_path": self.lock,
            "receipts_path": self.receipts,
            "tools_root": TOOLS_DIR,
            "journal": self.fixture.journal(subject="CN=BOHEMIA"),
            "signer": lambda path: self.signers.get(Path(path).name),
            "build_contract": lambda contract, tools: None,
            "policy": lambda manifest, tools: None,
            "environment": lambda: None,
            "sleep_fn": lambda seconds: None,
            "stability_interval_s": 0.0,
        }
        kwargs.update(overrides)
        with self.fixture.paths_patch(), self.fixture.layout_patch():
            return renewal.renew(**kwargs)  # type: ignore[arg-type]

    def _replace(self, **kwargs: object) -> str:
        self.replaced.append(str(kwargs["expected_sha256"]))
        payload = b'{"format_version":1,"launchers":[]}\n'
        self.registry.write_bytes(payload)
        return _sha(payload)

    def test_a_build_that_resealed_other_external_bytes_is_not_installed(self) -> None:
        attacker = b"ATTACKER_TROJAN_PAYLOAD"

        def build(tools: Path, *, manifest: dict | None = None) -> int:
            self.fixture.drift("game.exe", attacker)
            self.signers["game.exe"] = "CN=EVIL_SIGNER"
            self.fixture.reseal()
            return 0

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self._renew(run_build=build, replace=self._replace)
        self.assertEqual(caught.exception.reason, "build_sealed_unapproved_externals")
        self.assertEqual(caught.exception.phase, "verify")
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), BASELINE)

    def test_a_signer_that_changed_during_the_build_is_not_installed(self) -> None:
        def build(tools: Path, *, manifest: dict | None = None) -> int:
            self.signers["game.exe"] = "CN=EVIL_SIGNER"
            self.fixture.reseal()
            return 0

        with self.assertRaises(renewal.RenewalIncomplete) as caught:
            self._renew(run_build=build, replace=self._replace)
        self.assertEqual(caught.exception.reason, "build_sealed_unapproved_externals")
        self.assertEqual(self.replaced, [])
        self.assertEqual(self.registry.read_bytes(), BASELINE)

    def test_an_untouched_build_still_replaces(self) -> None:
        def build(tools: Path, *, manifest: dict | None = None) -> int:
            self.fixture.reseal()
            return 0

        result = self._renew(run_build=build, replace=self._replace)
        self.assertEqual(result["status"], "renewed")
        self.assertEqual(len(self.replaced), 1)


# ---------------------------------------------------------------------------
# H6: the build gets the sealed directory and no inherited override


class BuildEnvironmentTest(_Base):
    def _capture(self, tools: Path, name: str) -> Path:
        target = tools / name
        (tools / "build_native_launcher.py").write_text(
            "import json, os, sys, pathlib\n"
            f"pathlib.Path(r'{target}').write_text(json.dumps({{"
            "'dir': os.environ.get('DAYZ_ADDON_BUILDER_DIR'), "
            "'policy_env': os.environ.get('DAYZ_MCP_LAUNCHER_POLICY'), "
            "'argv': sys.argv[1:]}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        return target

    @slow_test
    def test_the_sealed_directory_always_wins_and_the_policy_env_is_stripped(self) -> None:
        tools = self.base / "tools"
        tools.mkdir()
        capture = self._capture(tools, "captured.json")
        rogue_policy = str(self.base / "rogue-policy.json")
        environment = {
            "DAYZ_ADDON_BUILDER_DIR": "Bin/RogueAddonBuilder",
            "DAYZ_MCP_LAUNCHER_POLICY": rogue_policy,
        }
        # The builder always gets a private temp directory, which the guard refuses
        # on CI's CPython 3.11.9; this test is about the environment, not the guard.
        with patch.dict(os.environ, environment), patch.object(
            renewal, "_policy_temp_usable", return_value=True
        ):
            renewal._run_build(
                tools,
                manifest={"addon_builder_dir": "Bin/AddonBuilder"},
                python=sys.executable,
            )
        seen = json.loads(capture.read_text(encoding="utf-8"))
        self.assertEqual(seen["dir"], "Bin/AddonBuilder")
        self.assertIsNone(seen["policy_env"])
        self.assertIn("--policy", seen["argv"])
        self.assertEqual(seen["argv"][seen["argv"].index("--policy") + 1], rogue_policy)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# H1/H11 on the wire: the handler answers JSON for every failure


class _Writer:
    def __init__(self, sink: list[dict[str, object]]) -> None:
        self._sink = sink

    def write(self, event: dict[str, object]) -> bool:
        self._sink.append(event)
        return True


class AdminRenewalHandlerTest(_Base):
    def setUp(self) -> None:
        super().setUp()
        from tests.session_http_helpers import _http

        self._http = _http
        self.key = "renew-key"
        self.state = loopback.ServerState(self.key)
        self.written: list[dict[str, object]] = []
        self.state.audit_writer = _Writer(self.written)
        self.httpd = loopback.create_http_server(
            0, self.state, log_sink=lambda _message: None, reclaim_orphans=False
        )
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        host, port = self.httpd.server_address
        self.base = f"http://{host}:{port}"
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)

    def _post(self):
        return self._http(
            self.base,
            "POST",
            "/admin/renew-native-launcher",
            self.key,
            {
                "reason": "steam update",
                "confirmation": renewal.CONFIRMATION,
                "identity": {"session_id": "session-a"},
            },
        )

    def test_an_unexpected_exception_is_json_and_keeps_the_connection(self) -> None:
        with patch.object(
            renewal,
            "renew",
            side_effect=RuntimeError(
                "launcher_registry_busy_timeout: lock still busy after 120s"
            ),
        ):
            status, body = self.assert_connection_survives()
        self.assertEqual(status, 500)
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["reason"], "renewal_failed")
        self.assertNotIn("busy_timeout", str(body))

    def assert_connection_survives(self):
        try:
            return self._post()
        except Exception as error:  # pragma: no cover - the bug under test
            self.fail(f"the handler dropped the connection: {type(error).__name__}")

    def test_an_incomplete_reason_never_carries_a_host_path(self) -> None:
        with patch.object(
            renewal,
            "renew",
            side_effect=renewal.RenewalIncomplete(
                r"[Errno 13] Access is denied: 'C:\Users\secret_host\a.json'",
                phase="replace",
                before="AA" * 32,
                after=None,
            ),
        ):
            status, body = self.assert_connection_survives()
        self.assertEqual(status, 503)
        self.assertEqual(body["reason"], "replace_incomplete")
        self.assertNotIn("secret_host", str(body))

    def test_a_refusal_reason_never_carries_a_host_path(self) -> None:
        with patch.object(
            renewal,
            "renew",
            side_effect=renewal.RenewalRefused(r"C:\Users\secret_host\x"),
        ):
            status, body = self.assert_connection_survives()
        self.assertEqual(status, 409)
        self.assertEqual(body["reason"], "renewal_refused")
        self.assertNotIn("secret_host", str(body))


# ---------------------------------------------------------------------------
# H8: every lease slot blocks, not just the active one


class SessionBlockerTest(unittest.TestCase):
    class _State:
        lifecycle = None

        def __init__(self, snapshot: dict[str, object]) -> None:
            class _Coordination:
                def snapshot_payload(self_inner) -> dict[str, object]:
                    return snapshot

            self.coordination = _Coordination()

    def _blocker(self, snapshot: dict[str, object], session: str) -> str | None:
        return loopback._renewal_session_blocker(
            self._State(snapshot), {"session_id": session}
        )

    def test_granting_releasing_and_handoff_pending_all_block(self) -> None:
        mine = "abcdef123456" + "0" * 12
        theirs = {"lease_id": "L", "session": "someoneelse1"}
        for slot in ("active", "granting", "releasing"):
            with self.subTest(slot=slot):
                self.assertEqual(
                    self._blocker({slot: theirs}, mine), "lease_held_by_other_session"
                )
        self.assertEqual(
            self._blocker({"handoff_pending": True}, mine),
            "lease_held_by_other_session",
        )
        # The caller's own lease in any slot still does not block.
        own = {"lease_id": "L", "session": mine[:12]}
        for slot in ("active", "granting", "releasing"):
            with self.subTest(own=slot):
                self.assertIsNone(self._blocker({slot: own}, mine))


# ---------------------------------------------------------------------------
# H9: the CLI answers JSON and exit 3 on a refusal


class RenewNativeCliTest(_Base):
    def _main(self, argv: list[str]) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = updater.main(argv)
        return code, buffer.getvalue().strip()

    def test_a_refusal_is_json_and_exit_3(self) -> None:
        with patch.object(
            renewal,
            "renew",
            side_effect=renewal.RenewalRefused("no_signer_baseline"),
        ):
            code, out = self._main(["renew-native", "--dry-run", "--json"])
        self.assertEqual(code, 3)
        body = json.loads(out)
        self.assertEqual(body["status"], "refused")
        self.assertEqual(body["reason"], "no_signer_baseline")

    def test_an_incomplete_transition_is_json_and_exit_3(self) -> None:
        with patch.object(
            renewal,
            "renew",
            side_effect=renewal.RenewalIncomplete(
                "launcher_registry_cas_mismatch",
                phase="cas",
                before="AA" * 32,
                after="BB" * 32,
            ),
        ):
            code, out = self._main(["renew-native", "--json"])
        self.assertEqual(code, 3)
        body = json.loads(out)
        self.assertEqual(body["status"], "incomplete")
        self.assertEqual(body["phase"], "cas")

    def test_a_refusal_without_json_still_says_what_happened(self) -> None:
        with patch.object(
            renewal, "renew", side_effect=renewal.RenewalRefused("signer_changed")
        ):
            code, out = self._main(["renew-native"])
        self.assertEqual(code, 3)
        self.assertIn("signer_changed", out)


# ---------------------------------------------------------------------------
# H10: doctor names the reasons once, under the reported key


class DoctorDiagnosisTest(_Base):
    def test_the_diagnosis_fills_renewal_reasons_and_adds_no_duplicate_key(self) -> None:
        fixture = Fixture(self.base)
        fixture.seal()
        fixture.drift("tool.dll")
        verdict = {
            "renewable": False,
            "reasons": ["no_signer_baseline"],
            "drifted": [],
            "drifted_count": 1,
        }
        findings = doctor.check_native_bundle_externals(
            json.loads((fixture.root / "closure-manifest.json").read_bytes())["entries"],
            stat=lambda path: None,
        )
        with patch.object(renewal, "classify", return_value=verdict):
            diagnosis = doctor._renewal_diagnosis(fixture.root)
        findings[0].update(diagnosis)
        self.assertEqual(findings[0]["renewal_reasons"], ["no_signer_baseline"])
        self.assertNotIn("reasons", findings[0])


# ---------------------------------------------------------------------------
# H12: a missing LOCALAPPDATA is "no baseline", not an exception


class MissingLocalAppDataTest(unittest.TestCase):
    def test_read_signer_journal_never_raises_without_localappdata(self) -> None:
        stripped = {k: v for k, v in os.environ.items() if k.upper() != "LOCALAPPDATA"}
        with patch.dict(os.environ, stripped, clear=True):
            self.assertEqual(native_bundle.read_signer_journal(), {})


# ---------------------------------------------------------------------------
# H1/H11/H13: the tool releases the shared lock before asking the daemon,
# catches nothing it should not, and never reports a refusal for "incomplete"


class _Loaded:
    def __enter__(self):
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class LauncherRenewalFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        self.lock_path = self.base / "approved-launchers.lock"
        self.lock_path.write_bytes(b"lock\n")
        dayz_test_tool._LAUNCHER_RENEWAL.set(None)

    def _opened(self) -> "_LockedOpened":
        return _LockedOpened(self.lock_path, self.opens)

    def test_the_shared_lock_and_the_pe_handle_are_closed_before_the_daemon(self) -> None:
        self.opens: list[_LockedOpened] = []
        runtime = _RenewingRuntime(self.lock_path, self.opens)
        outcome: dict[str, object] = {}

        async def run() -> None:
            with (
                patch.object(
                    dayz_test_tool,
                    "open_approved_launcher",
                    side_effect=[self._opened(), self._opened()],
                ),
                patch.object(
                    dayz_test_tool.secure_launcher,
                    "load_verified_bundle",
                    side_effect=[ValueError(DRIFT), _Loaded()],
                ),
            ):
                try:
                    async with dayz_test_tool._verified_bundle(runtime) as (
                        opened,
                        bundle,
                    ):
                        outcome["opened"] = opened
                        outcome["bundle"] = bundle
                except dayz_test_tool.DayzTestToolError as error:
                    outcome["code"] = error.code

        asyncio.run(run())
        self.assertNotIn("code", outcome)
        self.assertIsInstance(outcome["bundle"], _Loaded)
        self.assertTrue(runtime.exclusive_acquired, runtime.exclusive_error)
        self.assertIsNone(runtime.exclusive_error)
        self.assertEqual(runtime.closed_at_renew, [True])
        # One opening alive at a time: the second one took the shared lock only
        # after the first had released it.
        self.assertEqual(self.opens[1].closed_when_opened, [True])
        self.assertEqual([item.closed for item in self.opens], [True, True])

    def test_an_incomplete_answer_is_not_reported_as_a_refusal(self) -> None:
        runtime = _AnswerRuntime(
            {
                "status": "incomplete",
                "reason": "launcher_registry_cas_mismatch",
                "phase": "cas",
                "before": "AA" * 32,
                "after": "BB" * 32,
            }
        )
        with (
            patch.object(
                dayz_test_tool, "open_approved_launcher", return_value=_OpenedDouble()
            ),
            patch.object(
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                side_effect=ValueError(DRIFT),
            ),
        ):

            async def run() -> str:
                async with dayz_test_tool._verified_bundle(runtime):
                    self.fail("an incomplete renewal must not open")
                raise AssertionError("unreachable")

            with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
                asyncio.run(run())
        self.assertEqual(
            caught.exception.code,
            "launcher_renewal_incomplete_launcher_registry_cas_mismatch",
        )

    def test_evidence_is_set_only_after_the_reopened_bundle_verified(self) -> None:
        runtime = _AnswerRuntime({"status": "renewed", "drifted_count": 1})
        with (
            patch.object(
                dayz_test_tool,
                "open_approved_launcher",
                side_effect=[_OpenedDouble(), _OpenedDouble()],
            ),
            patch.object(
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                side_effect=[
                    ValueError(DRIFT),
                    ValueError("invalid_native_launcher_bundle"),
                ],
            ),
        ):

            async def run() -> object:
                try:
                    async with dayz_test_tool._verified_bundle(runtime):
                        self.fail("an unverified bundle must not be yielded")
                except ValueError:
                    pass
                return dayz_test_tool.launcher_renewal_evidence()

            self.assertIsNone(asyncio.run(run()))

    def test_evidence_from_validate_opt_in_is_not_erased_by_the_wrapper(self) -> None:
        # validate_opt_in_request (server.py) and execute_dayz_test_run run in
        # the same request: the wrapper must not clear what the former found.
        from tests.dayz_test_tool_helpers import (
            _Bundle,
            _Opened,
            _policy,
            _Runtime,
            _sealed,
        )

        policy = _policy()
        dayz_test_tool._LAUNCHER_RENEWAL.set({"status": "renewed", "drifted_count": 1})
        with patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            side_effect=[_Bundle(_sealed(policy))],
        ), patch.object(
            # The fixture policy's dev_root is not on disk: the instance folder
            # check has its own tests (test_instance_config_missing_remedy).
            dayz_test_tool,
            "_instance_folder_missing",
            return_value=None,
        ):
            result = asyncio.run(
                dayz_test_tool.execute_dayz_test_run(
                    _Runtime(),
                    project="ExampleMod",
                    mode="server",
                    preflight=True,
                    extra_mods=["@DayZ_MCP"],
                )
            )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["launcher_renewal"]["status"], "renewed")


class _LockedOpened:
    """An opening that holds the real shared registry lock while it is open."""

    def __init__(self, lock_path: Path, record: list["_LockedOpened"]) -> None:
        self._lock_path = lock_path
        self._record = record
        self._lock = None
        self.closed = False
        self.closed_when_opened: list[bool] = []

    def __enter__(self) -> "_LockedOpened":
        self.closed_when_opened = [item.closed for item in self._record]
        self._lock = acquire_registry_lock(exclusive=False, path=self._lock_path)
        self._record.append(self)
        return self

    def __exit__(self, *_args: object) -> None:
        self.closed = True
        if self._lock is not None:
            self._lock.close()

    def validate_native_pe(self) -> None:
        return None


class _RenewingRuntime:
    def __init__(self, lock_path: Path, record: list[_LockedOpened]) -> None:
        self._lock_path = lock_path
        self._record = record
        self.closed_at_renew: list[bool] = []
        self.exclusive_acquired = False
        self.exclusive_error: str | None = None

    async def renew_native_launcher(
        self, *, reason: str, dry_run: bool = False
    ) -> dict[str, object]:
        self.closed_at_renew = [item.closed for item in self._record]
        try:
            with acquire_registry_lock_with_retry(
                exclusive=True, path=self._lock_path, deadline_s=0.25
            ):
                self.exclusive_acquired = True
        except Exception as error:  # the deadlock under test
            self.exclusive_error = f"{type(error).__name__}: {error}"
            return {"status": "refused", "reason": "launcher_registry_busy_timeout"}
        return {"status": "renewed", "drifted_count": 1}


class _AnswerRuntime:
    def __init__(self, answer: dict[str, object]) -> None:
        self.answer = answer

    async def renew_native_launcher(
        self, *, reason: str, dry_run: bool = False
    ) -> dict[str, object]:
        return dict(self.answer)


class _OpenedDouble:
    def __enter__(self):
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def validate_native_pe(self) -> None:
        return None


if __name__ == "__main__":
    unittest.main()
