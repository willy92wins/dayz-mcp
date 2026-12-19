"""A loadable dayz-test-v1 bundle for tests that need one on disk.

Shared by test_native_bundle, test_launcher_signers_1213 and
test_launcher_signers_1213_delta (1213 review P1: a test module may not import
another test module, so the fake lives here).
"""

from __future__ import annotations

import hashlib
import io
import json
import ntpath
import os
import shutil
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

from dayz_mcp import native_bundle

TOOLS_DIR = Path(__file__).resolve().parents[1]
PACKAGE = Path(native_bundle.__file__).resolve().parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "launcher_signers_1213"
POLICY_ENV = "DAYZ_MCP_LAUNCHER_POLICY"


def _canonical_json(value: dict[str, object]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode("utf-8")


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest().upper()


def _sealed_root(path: str) -> dict[str, object]:
    identity = {"file_id": "AB" * 16, "volume_serial_number": 1}
    return {
        "allow_root_junction": False,
        "handle_path": path,
        "identity": identity,
        "path": path,
        "resolved_identity": identity,
        "resolved_path": path,
        "root_reparse_tag": 0,
    }


def write_loadable_bundle(root: Path, external_dir: Path) -> tuple[Path, ...]:
    """A bundle load_verified_bundle accepts, sealed against this tree's sources.

    External closure entries are fixture files under external_dir, not the
    machine's DayZ Tools. The caller patches native_bundle._external_paths to
    those paths for the duration of the load.
    """
    package = Path(native_bundle.__file__).resolve().parent
    members = {
        "__main__.py": b"\n",
        "dayz_mcp/__init__.py": (package / "__init__.py").read_bytes(),
    }
    for name in native_bundle._APP_PACKAGED_MODULES:
        members[f"dayz_mcp/{name}"] = (package / name).read_bytes()
    if set(members) != set(native_bundle._APP_MEMBERS):
        raise AssertionError("app.pyz members drifted from _APP_MEMBERS")
    root.mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir()
    app_main = b"app-main\n"
    launcher_source = b"launcher\n"
    (root / "src" / "app_main.py").write_bytes(app_main)
    (root / "src" / "launcher.cpp").write_bytes(launcher_source)
    policy = _canonical_json(
        {
            "format_version": 1,
            "projects": [
                {
                    "default_base_mods": [],
                    "default_source": _sealed_root(r"C:\Windows"),
                    "dev_root": _sealed_root(r"C:\Windows"),
                    "mission_roots": [_sealed_root(r"C:\Windows")],
                    "mod": "Example",
                    "mod_roots": [_sealed_root(r"C:\Windows")],
                }
            ],
        }
    )
    worker_runtime = _canonical_json({"format_version": 1})
    (root / "request-policy.json").write_bytes(policy)
    (root / "worker-runtime.json").write_bytes(worker_runtime)
    archive_path = root / "app.pyz"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name in sorted(members):
            info = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, members[name])
    build_contract = _canonical_json(
        {
            "builder_sha256": "11" * 32,
            "dependency_lock_sha256": "22" * 32,
            "format_version": 1,
            "sources": {
                "app_main.py": _sha256(app_main),
                "launcher.cpp": _sha256(launcher_source),
            },
        }
    )
    (root / "build-contract.json").write_bytes(build_contract)
    bundle_files = {
        "app.pyz": archive_path.read_bytes(),
        "build-contract.json": build_contract,
        "request-policy.json": policy,
        "src/app_main.py": app_main,
        "src/launcher.cpp": launcher_source,
        "worker-runtime.json": worker_runtime,
    }
    entries: list[dict[str, object]] = []
    for relative, raw in bundle_files.items():
        entries.append(
            {
                "kind": "bundle",
                "path": relative,
                "sha256": _sha256(raw),
                "size": len(raw),
            }
        )
    external_dir.mkdir(parents=True, exist_ok=True)
    externals: list[Path] = []
    for name in ("fixture.exe", "fixture.dll", "fixture.txt"):
        written = external_dir / name
        written.write_bytes(b"sealed-external:" + name.encode("ascii"))
        externals.append(Path(ntpath.normpath(str(written.resolve(strict=True)))))
    for external in externals:
        info = external.stat()
        entries.append(
            {
                "identity": {
                    "file_id": native_bundle._manifest_file_id(info),
                    "volume_serial_number": int(info.st_dev),
                },
                "kind": "external",
                "path": ntpath.normpath(str(external)),
                "sha256": _sha256(external.read_bytes()),
                "size": int(info.st_size),
            }
        )
    entries.sort(key=lambda item: (str(item["kind"]), str(item["path"]).casefold()))
    source_hashes = {
        key: _sha256((package / module).read_bytes())
        for key, module in native_bundle._HASHED_MODULES.items()
    }
    manifest = _canonical_json(
        {
            "bundle_id": "dayz-test-v1",
            "entries": entries,
            "format_version": 1,
            "request_policy_sha256": _sha256(policy),
            "worker_runtime_sha256": _sha256(worker_runtime),
            **source_hashes,
        }
    )
    (root / "closure-manifest.json").write_bytes(manifest)
    marker = b"DAYZ_MCP_MANIFEST_SHA256=" + _sha256(manifest).encode("ascii")
    executable = b"MZ" + marker
    (root / "dayz-test-launcher.exe").write_bytes(executable)
    fingerprint = {
        "app_pyz_sha256": _sha256(bundle_files["app.pyz"]),
        "manifest_sha256": _sha256(manifest),
        "pe_sha256": _sha256(executable),
        "request_policy_sha256": _sha256(policy),
    }
    receipt = _canonical_json(
        {
            "build_contract_sha256": _sha256(build_contract),
            "builds": [
                {"mode": mode, **fingerprint} for mode in native_bundle._REPRODUCIBILITY_MODES
            ],
            "format_version": 2,
            "reproducible": True,
        }
    )
    (root / "reproducibility.json").write_bytes(receipt)
    return tuple(externals)


# --------------------------------------------------------------------------
# The 1213 fixture: a tools root, the bundle under it, and the two DayZ
# externals. Shared with the delta module, which asserts the operator surfaces
# of the same bundle.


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

    def reseal_at(
        self, root: Path, *, policy: Path | None = None
    ) -> str:
        """Reseal the closure manifest of ``root`` from the externals as they are NOW.

        What a real build publishes: it records the bytes it finds, it does not
        write them. ``policy`` swaps the two document hashes, which is how a
        policy edited while the build ran shows up in the published manifest.
        """
        manifest = json.loads((root / "closure-manifest.json").read_bytes())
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
        (root / "closure-manifest.json").write_bytes(raw)
        self.manifest_sha = _sha(raw)
        return self.manifest_sha

    def reseal_current(self, *, policy: Path | None = None) -> str:
        """Reseal the active fixture bundle (see ``reseal_at``)."""
        return self.reseal_at(self.root, policy=policy)

    def candidate_at(self, destination: Path) -> Path:
        """A copy of the active bundle at ``destination``, as a build would publish."""
        shutil.copytree(self.root, destination)
        # The real bundle carries the PE and the two policy documents; the
        # lightweight renewal fixture only needs the manifest. A staging build
        # copy gets placeholders so the builder's artifact fingerprint can read
        # every member it names.
        for name, placeholder in (
            ("dayz-test-launcher.exe", b"MZ placeholder\n"),
            ("request-policy.json", b"{}\n"),
            ("worker-runtime.json", b"{}\n"),
        ):
            path = destination / name
            if not path.exists():
                path.write_bytes(placeholder)
        return destination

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
