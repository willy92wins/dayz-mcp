"""dayz-test-v1 on Windows without the compiled launcher.

A clone can build ``dayz-test-launcher.exe`` with MSVC and approve it in
``approved-launchers.json``. An installation from the wheel has neither. This module
is the same launcher in Python, as ``linux_launcher`` is outside Windows: ``install``
writes a bundle (the sealed ``app.pyz`` and the two policy documents) to
``%LOCALAPPDATA%\\DayZ_MCP\\windows-launchers\\dayz-test-v1``, ``load_verified_bundle``
checks all of it again on every open, and ``windows_relay`` starts and supervises the
sealed worker.

The compiled launcher always wins: the bundle is used only when no launcher registry
exists beside the package.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dayz_mcp import host_config, linux_launcher

if os.name == "nt":
    import msvcrt

    from dayz_mcp import win32_fileinfo

    _KERNEL32 = win32_fileinfo.bind_common_kernel32()
else:  # pragma: no cover - this launcher is Windows-only
    msvcrt = None
    win32_fileinfo = None
    _KERNEL32 = None

LAUNCHER_ID = "dayz-test-v1"
MANIFEST_NAME = "bundle-manifest.json"
BUNDLE_FILES = ("app.pyz", "request-policy.json", "worker-runtime.json")
_BUNDLE_IN_USE = "windows_launcher_bundle_in_use"
_MANIFEST_KEYS = frozenset(
    {
        "files",
        "format_version",
        "launcher_id",
        "packaged_modules_lock_sha256",
        "windows_worker_host_sha256",
    }
)


class WindowsLauncherError(RuntimeError):
    pass


def _invalid(reason: str = "invalid_windows_launcher_bundle") -> None:
    raise ValueError(reason)


def launchers_root() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        raise ValueError("local_cache_unavailable")
    return Path(local) / "DayZ_MCP" / "windows-launchers"


def _source_paths() -> tuple[Path, Path]:
    """The lock and ``app_main.py`` the bundle is built from.

    The wheel ships both under ``dayz_mcp/launcher_src``; a clone has them at
    their only sources. The wheel's folder wins when it exists.
    """
    package = Path(__file__).resolve().parent
    wheel = package / "launcher_src"
    if wheel.is_dir():
        return wheel / "packaged-modules.lock.json", wheel / "app_main.py"
    tools = package.parent
    return (
        tools / "packaged-modules.lock.json",
        tools / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py",
    )


def _worker_host_bytes() -> bytes:
    return (Path(__file__).resolve().parent / "windows_worker_host.py").read_bytes()


def _bundle_json(raw: bytes) -> dict[str, object]:
    """``linux_launcher._closed_json`` with this launcher's error name."""
    try:
        return linux_launcher._closed_json(raw)
    except ValueError:
        _invalid()


def _policy_source(path: Path) -> dict[str, object]:
    """``linux_launcher._load_policy_source`` with this launcher's error name."""
    try:
        return linux_launcher._load_policy_source(path)
    except ValueError as error:
        if str(error) == "invalid_linux_launcher_bundle":
            _invalid()
        raise


def _verify_app_bytes(raw: bytes, expected: dict[str, bytes]) -> None:
    try:
        linux_launcher._verify_app(raw, expected)
    except ValueError:
        _invalid()


def sealed_sources() -> dict[str, bytes]:
    """The members of the Windows app.pyz, checked against the lock and the package.

    The locked files keep their names under ``dayz_mcp/``; ``app_main.py`` is
    ``__main__.py``; ``launcher.cpp`` belongs to the compiled launcher and is
    left out. The worker host is not locked: it is sealed with the bytes of the
    package that is running.
    """
    lock_path, app_main_path = _source_paths()
    package = Path(__file__).resolve().parent
    members: dict[str, bytes] = {}
    for relative, expected in linux_launcher._lock_files(lock_path).items():
        if not isinstance(relative, str) or not relative.startswith("tools/"):
            raise ValueError("packaged_modules_lock_invalid")
        if relative == "tools/native-launchers/dayz-test-v1/src/launcher.cpp":
            continue
        if relative.startswith("tools/dayz_mcp/"):
            name = relative[len("tools/dayz_mcp/") :]
            if not name.endswith(".py") or "/" in name or "\\" in name:
                raise ValueError("packaged_modules_lock_invalid")
            source = package / name
            target = "dayz_mcp/" + name
        elif relative == "tools/native-launchers/dayz-test-v1/src/app_main.py":
            source = app_main_path
            target = "__main__.py"
        else:
            raise ValueError("packaged_modules_lock_invalid")
        raw = source.read_bytes()
        if linux_launcher._sha256(raw) != str(expected).upper():
            raise ValueError(f"packaged_module_drift:{relative}")
        members[target] = raw
    members["dayz_mcp/windows_worker_host.py"] = _worker_host_bytes()
    return members


# ---------------------------------------------------------------- install


def _file_private_acl(path: Path) -> bool:
    """The owner and protected DACL of one file, read from its own handle."""
    try:
        pinned = host_config._PinnedAuthorityPath(path, directory=False)
    except (host_config._PinnedConfigMissing, host_config.HostConfigError, OSError, ValueError):
        return False
    try:
        return pinned.acl_restricted(require_protected=True)
    finally:
        pinned.close()


def _read_pinned(path: Path, maximum: int | None = None, *, directory: str) -> bytes:
    """One opened handle: regular, one link, no reparse point, bounded size.

    ``directory`` is the final path of the pinned bundle folder: the handle
    must resolve inside it and the file must carry its own private ACL.
    """
    limit = linux_launcher._MAX_FILE_BYTES if maximum is None else maximum
    if _KERNEL32 is None:
        _invalid()
    handle = _KERNEL32.CreateFileW(
        str(path),
        win32_fileinfo.GENERIC_READ,
        win32_fileinfo.FILE_SHARE_READ,
        None,
        win32_fileinfo.OPEN_EXISTING,
        win32_fileinfo.FILE_ATTRIBUTE_NORMAL | win32_fileinfo.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if win32_fileinfo.invalid_handle(handle):
        _invalid()
    try:
        descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        _KERNEL32.CloseHandle(handle)
        _invalid()
    try:
        tag = win32_fileinfo.attribute_tag_info(_KERNEL32, handle)
        standard = win32_fileinfo.standard_info(_KERNEL32, handle)
        info = os.fstat(descriptor)
        if (
            tag is None
            or standard is None
            or standard.Directory
            or standard.DeletePending
            or standard.NumberOfLinks != 1
            or tag.ReparseTag
            or tag.FileAttributes & win32_fileinfo.FILE_ATTRIBUTE_REPARSE_POINT
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            _invalid()
        try:
            final = host_config._final_handle_path(handle)
        except host_config.HostConfigError:
            _invalid()
        if not host_config._same_canonical_long_path(final, os.path.join(directory, path.name)):
            _invalid()
        if not _file_private_acl(path):
            _invalid()
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            raw = stream.read(limit + 1)
    except OSError:
        _invalid()
    finally:
        os.close(descriptor)
    if not isinstance(raw, bytes) or len(raw) > limit:
        _invalid()
    return raw


def _import_builder():
    tools = Path(__file__).resolve().parent.parent
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    import build_native_launcher as builder

    return builder


def _rename(source: Path, destination: Path) -> None:
    """Rename a folder of the bundle, naming the open-file failure of Windows."""
    try:
        os.rename(source, destination)
    except OSError as error:
        winerror = getattr(error, "winerror", None)
        if isinstance(error, PermissionError) or winerror in {5, 32, 33}:
            raise WindowsLauncherError(
                f"{_BUNDLE_IN_USE}: a file of the installed bundle is open in another "
                "process; close it and try again"
            ) from error
        raise


def install(policy_path: Path | str | None = None, launcher_id: str = LAUNCHER_ID) -> dict[str, object]:
    """Build the bundle from the launcher policy and replace the installed one.

    Returns ``launcher_id``, ``root``, ``policy_source``, ``manifest_sha256`` and
    ``projects`` (the ``mod`` names), as ``linux_launcher.install`` does.
    """
    if launcher_id != LAUNCHER_ID:
        raise ValueError("unknown_launcher")
    builder = _import_builder()
    source_path = builder.resolve_launcher_policy_path(policy_path)
    source = _policy_source(source_path)
    builder.validate_launcher_policy_source(source)
    policy_bytes, runtime_bytes = builder._emit_policy_documents(source)
    expected = sealed_sources()
    lock_path, _app_main = _source_paths()

    root = launchers_root()
    host_config._mkdir_restricted(root)
    staging = root / f".{launcher_id}.staging-{secrets.token_hex(6)}"
    host_config._mkdir_restricted(staging)
    final = root / launcher_id
    retired: Path | None = None
    try:
        scratch = staging / f".app.pyz-{secrets.token_hex(6)}"
        linux_launcher._build_linux_app_pyz(scratch, expected, builder)
        host_config._write_private(staging / "app.pyz", scratch.read_bytes())
        scratch.unlink()
        host_config._write_private(staging / "request-policy.json", policy_bytes)
        host_config._write_private(staging / "worker-runtime.json", runtime_bytes)
        files: dict[str, dict[str, object]] = {}
        for name in BUNDLE_FILES:
            raw = (staging / name).read_bytes()
            files[name] = {
                "sha256": linux_launcher._sha256(raw),
                "size": len(raw),
            }
        _verify_app_bytes((staging / "app.pyz").read_bytes(), expected)
        manifest = {
            "files": files,
            "format_version": 1,
            "launcher_id": launcher_id,
            "packaged_modules_lock_sha256": linux_launcher._sha256(lock_path.read_bytes()),
            "windows_worker_host_sha256": linux_launcher._sha256(_worker_host_bytes()),
        }
        host_config._write_private(staging / MANIFEST_NAME, linux_launcher._canonical(manifest))
        try:
            if os.path.lexists(final):
                retired = root / f".{launcher_id}.retired-{secrets.token_hex(6)}"
                _rename(final, retired)
            _rename(staging, final)
        except BaseException:
            if retired is not None and os.path.lexists(retired):
                try:
                    os.rename(retired, final)
                except OSError:
                    pass
            raise
        if retired is not None:
            shutil.rmtree(retired, ignore_errors=True)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {
        "launcher_id": launcher_id,
        "root": str(final),
        "policy_source": str(source_path),
        "manifest_sha256": linux_launcher._sha256(linux_launcher._canonical(manifest)),
        "projects": [project["mod"] for project in source["projects"]],
    }


# ---------------------------------------------------------------- open / verify


@dataclass
class WindowsOpenedLauncher:
    """What ``launcher_registry`` opens for the installed Python bundle."""

    launcher_id: str
    root: Path

    def validate_native_pe(self) -> None:
        """No PE here; the bundle directory must still be private to this user."""
        try:
            info = os.lstat(self.root)
        except OSError:
            _invalid()
        if (
            _KERNEL32 is None
            or not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & win32_fileinfo.FILE_ATTRIBUTE_REPARSE_POINT
            or not host_config._authority_path_acl_restricted(self.root, directory=True)
        ):
            _invalid()

    def revalidate(self) -> None:
        self.validate_native_pe()

    def close(self) -> None:
        pass

    def __enter__(self) -> "WindowsOpenedLauncher":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def open_launcher(launcher_id: str = LAUNCHER_ID) -> WindowsOpenedLauncher:
    if launcher_id != LAUNCHER_ID:
        raise ValueError("unknown_launcher")
    root = launchers_root() / launcher_id
    if not os.path.exists(root / MANIFEST_NAME):
        raise ValueError("windows_launcher_not_installed")
    opened = WindowsOpenedLauncher(launcher_id, root)
    opened.validate_native_pe()
    return opened


@dataclass
class VerifiedWindowsBundle:
    """The bundle after every check, with the bytes the relay may run."""

    sealed_policies: tuple
    manifest_sha256: str
    app_sha256: str
    root: Path
    host_source: bytes = b""
    worker_runtime_document: object = None
    debug_image_authority: object = None
    _closed: bool = field(default=False, repr=False)

    def validated_worker_runtime(self, mod: str, dev_root: str):
        from dayz_mcp.dayz_test_worker import worker_runtime_from_document

        try:
            return worker_runtime_from_document(self.worker_runtime_document, mod, dev_root)
        except ValueError:
            _invalid()

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> "VerifiedWindowsBundle":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def _pin_bundle_root(root: Path) -> tuple[host_config._PinnedAuthorityPath, str]:
    """Hold the private bundle folder open from its check to the last read.

    Windows refuses to rename a folder while a handle without
    FILE_SHARE_DELETE is open on it, so the path reads below stay in the
    folder this handle checked.
    """
    if _KERNEL32 is None:
        _invalid()
    try:
        pinned = host_config._PinnedAuthorityPath(root, directory=True)
    except (host_config._PinnedConfigMissing, host_config.HostConfigError, OSError, ValueError):
        _invalid()
    try:
        if not pinned.acl_restricted(require_protected=True):
            _invalid()
        try:
            final = host_config._final_handle_path(pinned.handle)
        except host_config.HostConfigError:
            _invalid()
        return pinned, final
    except BaseException:
        pinned.close()
        raise


def load_verified_bundle(opened: object) -> VerifiedWindowsBundle:
    if type(opened) is not WindowsOpenedLauncher:
        _invalid()
    opened.revalidate()
    pinned, directory = _pin_bundle_root(opened.root)
    try:
        return _load_verified_bundle(opened.launcher_id, opened.root, directory)
    finally:
        pinned.close()


def _load_verified_bundle(
    launcher_id: str, root: Path, directory: str
) -> VerifiedWindowsBundle:
    manifest_raw = _read_pinned(root / MANIFEST_NAME, 65_536, directory=directory)
    manifest = _bundle_json(manifest_raw)
    if linux_launcher._canonical(manifest) != manifest_raw:
        _invalid()
    files = manifest.get("files")
    if (
        set(manifest) != _MANIFEST_KEYS
        or type(manifest.get("format_version")) is not int
        or manifest.get("format_version") != 1
        or manifest.get("launcher_id") != launcher_id
        or type(files) is not dict
        or set(files) != set(BUNDLE_FILES)
    ):
        _invalid()
    lock_path, _app_main = _source_paths()
    if manifest["packaged_modules_lock_sha256"] != linux_launcher._sha256(
        lock_path.read_bytes()
    ) or manifest["windows_worker_host_sha256"] != linux_launcher._sha256(
        _worker_host_bytes()
    ):
        _invalid("invalid_windows_launcher_bundle__stale")
    try:
        with os.scandir(root) as entries:
            live = {entry.name for entry in entries}
    except OSError:
        _invalid()
    if live != {*BUNDLE_FILES, MANIFEST_NAME}:
        _invalid()
    contents: dict[str, bytes] = {}
    for name in BUNDLE_FILES:
        raw = _read_pinned(root / name, directory=directory)
        entry = files[name]
        if (
            type(entry) is not dict
            or set(entry) != {"sha256", "size"}
            or entry.get("sha256") != linux_launcher._sha256(raw)
            or entry.get("size") != len(raw)
        ):
            _invalid()
        contents[name] = raw
    _verify_app_bytes(contents["app.pyz"], sealed_sources())
    host_source = linux_launcher._read_app_members(contents["app.pyz"])[
        "dayz_mcp/windows_worker_host.py"
    ]

    from dayz_mcp import native_bundle

    policy = _bundle_json(contents["request-policy.json"])
    try:
        sealed_policies = native_bundle._parse_policy(policy)
    except ValueError:
        _invalid()
    runtime = _bundle_json(contents["worker-runtime.json"])
    return VerifiedWindowsBundle(
        sealed_policies=sealed_policies,
        manifest_sha256=linux_launcher._sha256(manifest_raw),
        app_sha256=files["app.pyz"]["sha256"],
        root=root,
        worker_runtime_document=runtime,
        host_source=host_source,
    )


def _host_argv(
    bundle: VerifiedWindowsBundle, site_packages: str, *, lifecycle: bool
) -> list[str]:
    """The command line ``windows_relay`` starts the sealed host with."""
    argv = [
        sys.executable,
        "-I",
        "-S",
        "-c",
        bundle.host_source.decode("utf-8"),
        "--bundle",
        str(bundle.root),
        "--app-sha256",
        bundle.app_sha256,
        "--site-packages",
        site_packages,
    ]
    if lifecycle:
        argv.append("--lifecycle-child")
    return argv


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m dayz_mcp.windows_launcher")
    sub = parser.add_subparsers(dest="command", required=True)
    install_parser = sub.add_parser("install", help="build and install the Windows dayz-test-v1 bundle")
    install_parser.add_argument("--policy", type=Path, default=None)
    sub.add_parser("status", help="verify the installed bundle")
    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            result: dict[str, object] = {"ok": True, **install(args.policy)}
        else:
            with open_launcher() as opened, load_verified_bundle(opened) as bundle:
                result = {
                    "ok": True,
                    "root": str(bundle.root),
                    "manifest_sha256": bundle.manifest_sha256,
                    "projects": [item.policy.mod for item in bundle.sealed_policies],
                }
    except (OSError, ValueError, RuntimeError) as error:
        result = {"ok": False, "error": str(error)}
    print(json.dumps(result, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
