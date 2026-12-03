"""Which projects may start the retail dedicated server (fb-20261202-151504-2acc).

The host policy says it, with the program: allow_retail_server and
retail_server_executable. The builder seals the permission in request-policy.json
and the program in worker-runtime.json, and only for those projects. The host
accessor and the sealed bootstrap read the same document the same way.
"""

from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dayz_mcp import native_bundle

TOOLS_DIR = Path(__file__).resolve().parents[1]
RETAIL_EXE = r"C:\Program Files (x86)\Steam\steamapps\common\DayZServer\DayZServer_x64.exe"
ALLOWED = {"allow_retail_server": True, "retail_server_executable": RETAIL_EXE}


def _bootstrap():
    path = TOOLS_DIR / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py"
    spec = importlib.util.spec_from_file_location("dayz_test_v1_app_retail_policy", path)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


class _Policies(unittest.TestCase):
    """A host policy of two projects over real folders."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.builder = importlib.import_module("build_native_launcher")

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def source(self, **first: object) -> dict[str, object]:
        """Two projects: ``first`` goes to FirstMod, and SecondMod has nothing of it."""
        document = json.loads((TOOLS_DIR / "launcher-policy.example.json").read_text(encoding="utf-8"))
        template = document["projects"][0]
        projects = []
        for name in ("FirstMod", "SecondMod"):
            root = self.root / name
            missions = root / "dev" / "_server" / "mpmissions"
            for folder in ("source", "mods", "temp", *(f"dev/_server/mpmissions/{alias}" for alias in ("chernarus", "livonia", "sakhal"))):
                (root / folder).mkdir(parents=True, exist_ok=True)
            project = copy.deepcopy(template)
            project.update(
                mod=name,
                default_source={"path": str(root / "source"), "allow_root_junction": False},
                dev_root={"path": str(root / "dev"), "allow_root_junction": False},
                mission_roots=[{"path": str(missions), "allow_root_junction": False}],
                mod_roots=[{"path": str(root / "mods"), "allow_root_junction": False}],
                mods_root=str(root / "mods"),
                build_temp_root=str(root / "temp"),
                mission_aliases={alias: str(missions / alias) for alias in ("chernarus", "livonia", "sakhal")},
                default_base_mods=[],
            )
            projects.append(project)
        projects[0].update(first)
        return {"format_version": 1, "projects": projects}

    def sealed(self, **first: object) -> tuple[dict[str, object], dict[str, object]]:
        policy, runtime = self.builder._emit_policy_documents(self.source(**first))
        return json.loads(policy), json.loads(runtime)

    def both_readers(self, document: dict[str, object]) -> dict[str, dict[str, bool]]:
        """Who may start it, for the host accessor and for the sealed bootstrap."""
        host = {item.policy.mod: item.policy.allow_retail_server for item in native_bundle._parse_policy(document)}
        app = _bootstrap()
        (self.root / "request-policy.json").write_text(json.dumps(document), encoding="utf-8")
        with patch.object(app, "_bundle_root", return_value=self.root):
            bootstrap = {item.mod: item.allow_retail_server for item in app._semantic_policies()}
        return {"host": host, "bootstrap": bootstrap}


class SealedDocumentsTest(_Policies):
    def test_a_project_without_it_is_sealed_as_it_was(self) -> None:
        absent = self.builder._emit_policy_documents(self.source())
        self.assertEqual(self.builder._emit_policy_documents(self.source(allow_retail_server=False)), absent)
        for document in absent:
            self.assertNotIn(b"retail", document)
        self.assertEqual(
            self.both_readers(json.loads(absent[0])),
            {reader: {"FirstMod": False, "SecondMod": False} for reader in ("host", "bootstrap")},
        )

    def test_the_permission_and_the_program_are_of_that_project_alone(self) -> None:
        policy, runtime = self.sealed(**ALLOWED)
        self.assertEqual([project.get("allow_retail_server") for project in policy["projects"]], [True, None])
        self.assertNotIn("retail_server_executable", json.dumps(policy))
        self.assertEqual(
            [project.get("retail_server_executable") for project in runtime["projects"]], [RETAIL_EXE, None]
        )
        self.assertNotIn("allow_retail_server", json.dumps(runtime))
        self.assertEqual(
            self.both_readers(policy),
            {reader: {"FirstMod": True, "SecondMod": False} for reader in ("host", "bootstrap")},
        )

    def test_a_document_that_says_it_otherwise_is_no_policy(self) -> None:
        for value in (False, 1, "true", None, []):
            with self.subTest(value=value):
                policy, _runtime = self.sealed()
                policy["projects"][0]["allow_retail_server"] = value
                with self.assertRaisesRegex(ValueError, "^invalid_native_launcher_bundle$"):
                    native_bundle._parse_policy(policy)
                app = _bootstrap()
                (self.root / "request-policy.json").write_text(json.dumps(policy), encoding="utf-8")
                with patch.object(app, "_bundle_root", return_value=self.root), self.assertRaisesRegex(
                    RuntimeError, "^request_policy_invalid$"
                ):
                    app._semantic_policies()
                with self.assertRaisesRegex(ValueError, "^request_policy_"):
                    self.builder.validate_request_policy_document(policy)

    def test_the_runtime_document_admits_only_that_program(self) -> None:
        _policy, runtime = self.sealed(**ALLOWED)
        self.builder.validate_worker_runtime_document(runtime)
        for value in (None, "", 1, "DayZServer_x64.exe", r"C:\DayZ\DayZ_x64.exe", r"C:\DayZ\DayZDiag_x64.exe"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^worker_runtime_schema$"):
                runtime["projects"][0]["retail_server_executable"] = value
                self.builder.validate_worker_runtime_document(runtime)


class HostPolicyTest(_Policies):
    def test_the_permission_and_the_program_come_together(self) -> None:
        self.builder.validate_launcher_policy_source(self.source(**ALLOWED))
        self.builder.validate_launcher_policy_source(
            self.source(allow_retail_server=True, retail_server_executable=RETAIL_EXE.lower())
        )
        for fields in (
            {"allow_retail_server": True},
            {"retail_server_executable": RETAIL_EXE},
            {"allow_retail_server": False, "retail_server_executable": RETAIL_EXE},
            {"allow_retail_server": 1, "retail_server_executable": RETAIL_EXE},
            {"allow_retail_server": "true", "retail_server_executable": RETAIL_EXE},
            {"allow_retail_server": None},
            {"allow_retail_server": True, "retail_server_executable": None},
            {"allow_retail_server": True, "retail_server_executable": "DayZServer_x64.exe"},
            {"allow_retail_server": True, "retail_server_executable": RETAIL_EXE.replace("\\", "/")},
            {"allow_retail_server": True, "retail_server_executable": r"C:\DayZ\DayZ_x64.exe"},
            {"allow_retail_server": True, "retail_server_executable": r"C:\DayZ\DayZ_BE.exe"},
            {"allow_retail_server": True, "retail_server_executable": r"C:\DayZ\DayZDiag_x64.exe"},
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "^policy_source_schema$"):
                self.builder.validate_launcher_policy_source(self.source(**fields))


if __name__ == "__main__":
    unittest.main()
