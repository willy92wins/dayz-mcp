"""A loadable dayz-test-v1 bundle for tests that need one on disk.

Shared by test_native_bundle and test_launcher_signers_1213 (1213 review P1:
a test module may not import another test module, so the fake lives here).
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import zipfile
from pathlib import Path

from dayz_mcp import native_bundle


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
