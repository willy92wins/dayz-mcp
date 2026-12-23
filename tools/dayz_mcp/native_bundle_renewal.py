"""Renew the sealed dayz-test-v1 bundle after a Steam update.

The only trigger is ``invalid_native_launcher_bundle__external_drift``: by the
time the loader raises it, the source pins are fresh, every ``bundle`` entry
verified and the Tools root is the sealed one, so the only open question is
*which* externals changed and *who* signs them now. This module answers that,
rebuilds offline and reproducibly, and replaces the registry entry under the
same exclusive lock with a CAS read before the build.

Everything else fails closed: a changed source module, builder, dependency lock,
policy or AddLonBuilder directory is a deliberate deploy and still needs a
human. A run in flight or another session's lease also refuses, because the
shared registry lock a live run holds is what the replace would wait for.

This module is deliberately outside the packaged app: no module of
``native_bundle._APP_PACKAGED_MODULES`` may import it, or app.pyz would need a
rebuild (tests/test_native_launcher_bundle.py keeps that closure).

Surfaces, in order of who can use them:
- the daemon endpoint ``POST /admin/renew-native-launcher`` (what an agent uses:
  its own process sees a private %LOCALAPPDATA% the daemon does not);
- ``python -m dayz_mcp.launcher_registry_update renew-native`` for a human
  outside the app;
- ``dayz_test_run`` retries itself once through the endpoint.
"""

from __future__ import annotations

import ctypes
import hashlib
import inspect
import io
import json
import ntpath
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import warnings
import zipfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO, cast

from dayz_mcp import authenticode, native_bundle
from dayz_mcp import launcher_registry_update as _updater
from dayz_mcp.registry_lock import _CANONICAL_LOCK, acquire_registry_lock_with_retry

EXTERNAL_DRIFT = "invalid_native_launcher_bundle__external_drift"
# What the endpoint and the CLI accept as an explicit human confirmation.
CONFIRMATION = "RENEW dayz-test-v1"

# Steam may still be writing when the load fails; two observations this far
# apart must agree before anything is sealed.
STABILITY_INTERVAL_S = 1.5
# A failed attempt for the same manifest costs this much before another one is
# even classified. A success changes the manifest, so it never cools down.
COOLDOWN_S = 120.0
BUILD_TIMEOUT_S = 600.0
LOCK_DEADLINE_S = 120.0

_PE_SUFFIXES = native_bundle._SIGNER_JOURNAL_PE_SUFFIXES
_MAX_BUILD_CONTRACT = 65_536
# The builder refuses a policy document above this size; reading at the same
# bound keeps the single read honest.
_MAX_POLICY_BYTES = 65_536
_MAX_APP_PYZ_BYTES = 192 * 1024 * 1024
_DEFAULT_ADDON_BUILDER_DIR = "Bin/AddonBuilder"
_POLICY_ENV = "DAYZ_MCP_LAUNCHER_POLICY"
# The private directory the verified policy bytes are written to for the child
# build: under the per-user temp root, 0o700, removed before renew() returns.
_POLICY_TEMP_PREFIX = "dayz-mcp-policy-"
# CVE-2024-4030: on Windows before these builds, ``os.mkdir`` and
# ``tempfile.mkdtemp`` ignore the mode argument and the new directory inherits
# the parent's ACL -- so the "private" tree holding the verified policy bytes
# would be readable by every account the temp root grants. A vulnerable
# interpreter is refused before anything is created (r8). The floors are by
# version (see _policy_temp_usable_for): 3.11.10, 3.12.4, 3.13.0b1 (the first
# fixed build of that branch; 3.13.0a6 is refused) and every 3.14+ release.
# 3.10.15 is patched but below the package floor.
_POLICY_TEMP_UNPATCHED = "policy_temp_python_unpatched"
# The policy temp tree could not be proved private (DACL, owner, mode or uid):
# nothing inside it was created or used.
_POLICY_TEMP_NOT_PRIVATE = "policy_temp_not_private"
_POLICY_TEMP_ROOT_PREFIX = "dayz-mcp-policy-root-"
_POLICY_TEMP_ROOT_NAME = "launcher-policy-temp"
_ERROR_ALREADY_EXISTS = 183
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_SDDL_REVISION_1 = 1
# The tree is removed before renew() returns; a removal that fails this many
# times is reported by a bare token and never decides the renewal.
_PRIVATE_DIRECTORY_CLEANUP_ATTEMPTS = 3
_PRIVATE_DIRECTORY_CLEANUP_TOKEN = "policy_temp_cleanup_failed"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# kernel32 for the policy handle below, bound once and only on Windows (the
# import of win32_fileinfo pulls in ctypes.wintypes).
_POLICY_KERNEL32: Any = None

_MISSING = object()
_AUDIT_LOCK = threading.Lock()
_FAILURE_COOLDOWN: dict[str, float] = {}


class RenewalRefused(RuntimeError):
    """The bundle was not renewed, and nothing was built.

    ``reason`` is a bare identifier: it crosses the MCP wire and the HTTP body,
    so it can never carry a host path. ``drifted`` is the local detail the
    audit keeps, and ``policy`` is the report of the document the policy check
    compared (path, sha256, source) for the operator surfaces that stay local.
    """

    def __init__(
        self,
        reason: str,
        *,
        drifted: Iterable[dict[str, object]] = (),
        detail: str | None = None,
        policy: dict[str, object] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.drifted = list(drifted)
        self.detail = detail
        self.policy = policy


class RenewalIncomplete(RuntimeError):
    """The bundle was rebuilt but the registry did not take it.

    The one state that needs intervention: the bundle on disk is the new one and
    the registry still describes the old row. ``before`` is the registry sha the
    CAS expected, ``after`` the sha actually found.

    ``restored`` is True when the failed replace put the previous bundle back:
    the registry still names that previous row too, so the state is coherent and
    no replace command applies. ``registry_applied`` is True when the replace
    failed after the row was applied (e.g. writing ``committed.json``): the
    candidate is kept active because the registry names it, and restoring the
    old tree would only trigger ``launcher_root_identity_drift`` at the next
    start.
    """

    def __init__(
        self,
        reason: str,
        *,
        phase: str,
        before: str | None,
        after: str | None,
        drifted: Iterable[dict[str, object]] = (),
        restored: bool = False,
        registry_applied: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.phase = phase
        self.before = before
        self.after = after
        self.drifted = list(drifted)
        self.restored = restored
        self.registry_applied = registry_applied


# --------------------------------------------------------------------------
# Small helpers


def tools_dir() -> Path:
    """The installed tools tree this process runs from."""
    return Path(native_bundle.__file__).resolve().parents[1]


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest().upper()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _read_manifest(root: Path) -> tuple[dict[str, object], str]:
    path = root / "closure-manifest.json"
    try:
        stream = native_bundle._open_pinned_read(path)
    except OSError as error:
        raise RenewalRefused("manifest_unreadable") from error
    try:
        raw = native_bundle._read_bounded(stream, native_bundle._MAX_MANIFEST_BYTES)
    finally:
        stream.close()
    try:
        parsed = native_bundle._canonical_json(
            raw, maximum=native_bundle._MAX_MANIFEST_BYTES
        )
    except ValueError as error:
        raise RenewalRefused("manifest_invalid") from error
    return parsed, _sha256(raw)


def _read_build_contract(root: Path) -> dict[str, object]:
    path = root / "build-contract.json"
    try:
        stream = native_bundle._open_pinned_read(path)
    except OSError as error:
        raise RenewalRefused("build_contract_invalid") from error
    try:
        raw = native_bundle._read_bounded(stream, _MAX_BUILD_CONTRACT)
    finally:
        stream.close()
    try:
        contract = native_bundle._canonical_json(raw, maximum=_MAX_BUILD_CONTRACT)
    except ValueError as error:
        raise RenewalRefused("build_contract_invalid") from error
    if (
        type(contract.get("builder_sha256")) is not str
        or type(contract.get("dependency_lock_sha256")) is not str
        or type(contract.get("sources")) is not dict
    ):
        raise RenewalRefused("build_contract_invalid")
    return contract


def _manifest_external_paths(manifest: dict[str, object]) -> frozenset[str]:
    entries = manifest.get("entries")
    if type(entries) is not list:
        raise RenewalRefused("manifest_invalid")
    paths: set[str] = set()
    for item in entries:
        if type(item) is not dict:
            raise RenewalRefused("manifest_invalid")
        if item.get("kind") == "external":
            raw = item.get("path")
            if type(raw) is not str:
                raise RenewalRefused("manifest_invalid")
            paths.add(ntpath.normcase(raw))
    return frozenset(paths)


def _rel(path: str, tools_root: Path) -> str:
    try:
        return PureWindowsPath(path).relative_to(PureWindowsPath(str(tools_root))).as_posix()
    except ValueError:
        return PureWindowsPath(path).name


def _stat_key(info: os.stat_result) -> tuple[int, int, int]:
    return (int(info.st_size), int(getattr(info, "st_mtime_ns", 0)), int(info.st_ino))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _drifted_of(verdict: dict[str, object]) -> list[dict[str, object]]:
    value = verdict.get("drifted")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _not_a_sealed_file(path: Path) -> bool:
    """True when the file or any directory above it is a link or a junction.

    Design condition 3 asks for a regular file with ``st_nlink == 1`` and no
    reparse point. The file itself is checked again here because
    ``_open_verified_file`` failed on it for some other reason; the ancestors
    are what turns a directory into a different tree without touching a byte.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        return True
    if int(info.st_nlink) != 1:
        return True
    parent = path.parent
    for _ in range(64):
        try:
            directory = os.lstat(parent)
        except OSError:
            return True
        if _is_reparse(directory) or not stat.S_ISDIR(directory.st_mode):
            return True
        if parent == parent.parent:
            return False
        parent = parent.parent
    return True


def _is_reparse(info: os.stat_result) -> bool:
    return bool(int(getattr(info, "st_file_attributes", 0)) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _reasons_of(verdict: dict[str, object]) -> list[str]:
    value = verdict.get("reasons")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


# --------------------------------------------------------------------------
# The signer baseline: one journal per tools tree


def _manifest_rows(
    journal: dict[str, dict[str, object]], manifest_sha256: str | None
) -> dict[str, dict[str, object]]:
    """The rows bound to THIS seal. A row for another manifest is not a baseline.

    Rows carry the manifest sha they were observed under, so a journal written
    by another instance says nothing about this bundle: counting it turned
    ``no_signer_baseline`` (nothing was ever observed here) into
    ``signer_unknown`` (a baseline exists, this file is missing from it), and
    the two refusals name different remedies (1213).
    """
    if not manifest_sha256:
        return {}
    return {
        key: row
        for key, row in journal.items()
        if isinstance(row, dict) and row.get("sealed_sha256") == manifest_sha256
    }


def _read_signer_baseline(
    tools_root: Path,
    manifest_sha256: str | None,
    external_paths: Iterable[str],
) -> dict[str, dict[str, object]]:
    """This tools tree's journal, plus a read-only fallback to the legacy one.

    The per-tools-root journal is the source of truth. For an external of this
    manifest with no row there, a row of the legacy global journal is used only
    when it is bound to this same manifest and names one of this manifest's
    externals: that is the pre-1213 baseline, and it is exactly as good as a
    per-root row. Nothing is written or deleted on either side.

    The filter comes FIRST, and ``missing`` is computed on it: a stale local row
    for another manifest used to occupy the key, suppress the legacy lookup and
    then be discarded, so a valid legacy row never reached the caller and the
    refusal said ``no_signer_baseline`` (1213 review P1).
    """
    if not manifest_sha256:
        # No seal means no row can be bound to it; nothing here is a baseline.
        return {}
    wanted = {ntpath.normcase(str(item)) for item in external_paths}
    journal = native_bundle.read_signer_journal(
        native_bundle.signer_journal_path(Path(tools_root))
    )
    baseline = {
        key: row
        for key, row in journal.items()
        if key in wanted
        and isinstance(row, dict)
        and row.get("sealed_sha256") == manifest_sha256
    }
    missing = wanted - set(baseline)
    if not missing:
        return baseline
    try:
        legacy_path = native_bundle.legacy_signer_journal_path()
    except OSError:
        # No %LOCALAPPDATA%: no legacy baseline to migrate. Not a refusal by
        # itself; ``has_baseline`` decides with the per-root rows.
        return baseline
    legacy = native_bundle.read_signer_journal(legacy_path)
    for key in missing:
        row = legacy.get(key)
        if isinstance(row, dict) and row.get("sealed_sha256") == manifest_sha256:
            baseline[key] = row
    return baseline


# --------------------------------------------------------------------------
# Guards: what must still be true about everything that is NOT an external


def _default_environment(tools_root: Path) -> None:
    """The offline build's own prerequisites, verified without building.

    Never downloads. A cache whose hash drifted and a toolchain path that moved
    are both refusals: the renewal contract is ``--offline``.
    """
    try:
        import build_native_launcher as builder
    except ImportError as error:
        raise RenewalRefused("toolchain_unavailable") from error
    try:
        lock = cast(dict[str, object], builder._load_verified_lock())
    except (ValueError, OSError) as error:
        raise RenewalRefused("toolchain_unavailable") from error
    try:
        artifacts = cast(dict[str, object], lock["remote_artifacts"])
        expected = cast(dict[str, object], artifacts["cpython_embed"])
        cache = builder._cache_path()
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise RenewalRefused("cpython_cache_missing_or_drifted") from error
    try:
        if (
            not cache.is_file()
            or cache.stat().st_size != expected["size"]
            or _sha256_file(cache) != expected["sha256"]
        ):
            raise RenewalRefused("cpython_cache_missing_or_drifted")
    except OSError as error:
        raise RenewalRefused("cpython_cache_missing_or_drifted") from error


def _file_differs(path: Path, expected: object) -> bool:
    """True when ``path`` is not the sealed file: missing and unreadable count."""
    try:
        return _sha256_file(path) != str(expected).upper()
    except OSError:
        return True


def _default_build_contract(
    contract: dict[str, object], tools_root: Path
) -> list[str]:
    """Every reason a rebuild would not reproduce this artifact, in order.

    All of them, not the first: a bundle sealed before #521 differs in the
    builder AND in ``launcher.cpp``, and a report that names only the builder
    hides the second deploy a human has to make (1213).
    """
    root = Path(tools_root)
    reasons: list[str] = []
    if _file_differs(root / "build_native_launcher.py", contract.get("builder_sha256")):
        reasons.append("builder_changed")
    if _file_differs(
        root / "dependency-lock.json", contract.get("dependency_lock_sha256")
    ):
        reasons.append("dependency_lock_changed")
    sources = contract.get("sources")
    if type(sources) is not dict:
        reasons.append("sources_changed")
    else:
        src = root / "native-launchers" / "dayz-test-v1" / "src"
        for name in ("app_main.py", "launcher.cpp"):
            if _file_differs(src / name, sources.get(name)):
                reasons.append("sources_changed")
                break
    return reasons


def _tokens(value: object, *, invalid: str = "answer_invalid") -> list[str]:
    """A seam may answer one token (bundles written before 1213 do) or all.

    ``isinstance``, not ``type(value) is str``: a ``str`` subclass (a StrEnum
    member, say) is a token and used to be dropped silently. An answer that
    cannot be read as tokens is a refusal too, named by ``invalid`` -- never
    silence. ``invalid`` therefore has a NON-EMPTY default: a bare
    ``_tokens("")``, with no keyword at all, is the refusal ``answer_invalid``
    and not ``[]``.

    The empty string is not a pass either: only ``None`` and an empty list mean
    "nothing to report". A seam that answers the empty string used to slip
    through the gate as if it had said nothing (1213 r3), while the same answer
    inside a list (``[""]``) was already a refusal; both now name ``invalid``.
    """
    if isinstance(value, str):
        return [str(value)] if value else [invalid]
    if isinstance(value, (list, tuple)):
        tokens = [str(item) for item in value if isinstance(item, str) and item]
        if len(tokens) != len(value):
            # Something in the answer was not a token: keep the tokens that
            # were and add the refusal that says so.
            tokens.append(invalid)
        return tokens
    if value is None:
        return []
    return [invalid]


def _policy_resolution(
    policy_path: str | os.PathLike[str] | None = None,
) -> tuple[Path | None, str]:
    """One chain for every reader: argument, then env, then the host default.

    ``build_native_launcher.resolve_launcher_policy_path`` is the single owner
    of "env or %LOCALAPPDATA%"; the explicit argument is checked here so a
    caller can point at the iso policy that sealed a bundle. Every answer is
    made ABSOLUTE here, against this process's working directory: the parent
    compares the document and the build child reopens it with ``cwd=tools``, so
    a relative path would name two different files (1213 review P0).
    """
    if policy_path is not None:
        return _absolute_policy(policy_path), "argument"
    if os.environ.get(_POLICY_ENV):
        return _absolute_policy(str(os.environ[_POLICY_ENV])), "env"
    try:
        import build_native_launcher as builder

        return _absolute_policy(builder.resolve_launcher_policy_path(None)), "host_default"
    except Exception:
        return None, "host_default"


def _absolute_policy(path: str | os.PathLike[str] | Path) -> Path:
    """The one absolute spelling of a policy path, resolved in the parent."""
    try:
        return Path(os.path.abspath(os.fspath(path)))
    except (TypeError, ValueError):
        return Path(str(path))


def _policy_stat(path: Path) -> os.stat_result:
    """``os.lstat`` of the policy path: the one seam a test can stand in for.

    The lexical look: the entry, never what a reparse point resolves to. It is
    the whole check on POSIX and only the cheap refusal before the open on
    Windows, where ``os.lstat`` can resolve some reparse points -- so what
    gates the read there is asked of the handle itself
    (``_policy_handle_attributes``, 1213 r5).
    """
    return os.lstat(path)


def _policy_source_not_regular(path: Path) -> bool:
    """The cheap lexical refusals, before anything is opened (1213 r3).

    The builder refuses a policy that is a symlink, that does not exist, that is
    not a regular file, or whose lexical entry is a reparse point, and every
    input it seals has exactly one link. Refusing those here only ever narrows,
    so it is always safe -- but on Windows it is not the DECISION: ``os.lstat``
    can resolve some reparse points, while the bytes come from a handle opened
    with ``FILE_FLAG_OPEN_REPARSE_POINT`` whose own attributes decide
    (1213 r5). The builder is not edited for this: it already refuses, and this
    is the same refusal on the parent's side, before a build is started.
    """
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    try:
        info = _policy_stat(path)
    except OSError:
        # Missing or unreadable: _read_policy_bytes reports it the same way.
        return True
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        return True
    return int(getattr(info, "st_nlink", 1)) != 1


def _policy_kernel32() -> Any:
    """kernel32, bound once, for the handle checks below (Windows only)."""
    global _POLICY_KERNEL32
    if _POLICY_KERNEL32 is None:
        from dayz_mcp import win32_fileinfo

        _POLICY_KERNEL32 = win32_fileinfo.bind_common_kernel32()
    return _POLICY_KERNEL32


def _open_policy_handle(path: Path) -> Any:
    """The policy opened as the builder opens it: never THROUGH a reparse point.

    ``build_native_launcher._file_details`` uses ``CreateFileW`` with
    ``FILE_FLAG_OPEN_REPARSE_POINT``; the same open here means the handle names
    the lexical entry, so the attributes and the bytes below are about one
    object (1213 r5).
    """
    from dayz_mcp import win32_fileinfo

    handle = _policy_kernel32().CreateFileW(
        str(path),
        win32_fileinfo.GENERIC_READ,
        win32_fileinfo.FILE_SHARE_READ,
        None,
        win32_fileinfo.OPEN_EXISTING,
        win32_fileinfo.FILE_ATTRIBUTE_NORMAL
        | win32_fileinfo.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if win32_fileinfo.invalid_handle(handle):
        raise OSError(
            win32_fileinfo.last_win32_error(), "policy_open_failed", str(path)
        )
    return handle


def _policy_handle_attributes(handle: Any) -> dict[str, object] | None:
    """The reparse tag, directory bit and link count, asked of *this* handle.

    The three questions ``build_native_launcher.load_launcher_policy_source``
    asks (no reparse point, a regular file, exactly one link), answered with
    ``GetFileInformationByHandleEx`` on the handle the bytes will be read from.
    ``None`` when the kernel will not answer, which is a refusal too. This is
    also the seam a test stands in for when it needs a reparse point but has no
    privilege to create one.
    """
    from dayz_mcp import win32_fileinfo

    kernel32 = _policy_kernel32()
    standard = win32_fileinfo.standard_info(kernel32, handle)
    tag = win32_fileinfo.attribute_tag_info(kernel32, handle)
    if standard is None or tag is None:
        return None
    return {
        "reparse_tag": (
            int(tag.ReparseTag)
            if int(tag.FileAttributes) & win32_fileinfo.FILE_ATTRIBUTE_REPARSE_POINT
            else 0
        ),
        "links": int(standard.NumberOfLinks),
        "directory": bool(standard.Directory),
        "delete_pending": bool(standard.DeletePending),
    }


def _policy_stream(descriptor: int) -> BinaryIO:
    """A Python stream over an open descriptor: the stream owns it from here."""
    return os.fdopen(descriptor, "rb")


def _read_policy_bytes_windows(path: Path) -> bytes:
    """The policy's bytes, from the handle whose attributes were just checked."""
    from dayz_mcp import win32_fileinfo

    handle: Any = _open_policy_handle(path)
    descriptor: int | None = None
    stream: BinaryIO | None = None
    try:
        attributes = _policy_handle_attributes(handle)
        if (
            attributes is None
            or int(attributes["reparse_tag"]) != 0
            or bool(attributes["directory"])
            or bool(attributes["delete_pending"])
            or int(attributes["links"]) != 1
            or int(_policy_kernel32().GetFileType(handle))
            != win32_fileinfo.FILE_TYPE_DISK
        ):
            raise ValueError("policy_source_not_regular")
        descriptor = _take_policy_descriptor(handle)
        handle = None
        stream = _policy_stream(descriptor)
        descriptor = None
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        elif handle is not None:
            # Only a HANDLE that never became a CRT descriptor is closed here.
            _policy_kernel32().CloseHandle(handle)
        raise
    try:
        return native_bundle._read_bounded(stream, _MAX_POLICY_BYTES)
    finally:
        stream.close()


def _take_policy_descriptor(handle: Any) -> int:
    """Hand the HANDLE to the CRT; from the return on, the fd is the one owner.

    ``open_osfhandle`` transfers ownership: closing the descriptor (directly or
    through its stream) closes the HANDLE. The caller must not CloseHandle the
    original value afterwards, or a failed ``fdopen`` used to close it twice.
    """
    import msvcrt

    return msvcrt.open_osfhandle(
        int(handle), os.O_RDONLY | os.O_BINARY  # type: ignore[attr-defined]
    )


def _read_policy_bytes(path: Path) -> bytes:
    """The policy document's bytes, read exactly once, from a checked entry.

    ``build_native_launcher.load_launcher_policy_source`` reads the file itself,
    so calling it here would open the document twice: the hash reported to a
    human and the documents the build seals could then come from two different
    reads of a file that changed in between (1213 review P0).

    On Windows the checks and the read share ONE handle, opened without
    following a reparse point, because ``os.lstat`` can resolve some of them
    (1213 r5). On POSIX ``lstat`` + ``S_ISREG`` is the same answer the builder
    gets. Every refusal is ``policy_changed`` at the caller, which blocks.
    """
    if _policy_source_not_regular(path):
        raise ValueError("policy_source_not_regular")
    if os.name == "nt":
        return _read_policy_bytes_windows(path)
    stream = native_bundle._open_pinned_read(path)
    try:
        return native_bundle._read_bounded(stream, _MAX_POLICY_BYTES)
    finally:
        stream.close()


def _policy_document(raw: bytes) -> dict[str, object]:
    """Decode and validate the bytes above: duplicates are refused, as the loader."""

    def closed(pairs: list[tuple[str, object]]) -> dict[str, object]:
        document: dict[str, object] = {}
        for key, value in pairs:
            if key in document:
                raise ValueError("duplicate_json_key")
            document[key] = value
        return document

    document = json.loads(raw.decode("utf-8"), object_pairs_hook=closed)
    if type(document) is not dict:
        raise ValueError("invalid_json_root")
    import build_native_launcher as builder

    builder.validate_launcher_policy_source(document)
    return document


def _policy_report(
    manifest: dict[str, object],
    policy_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """The policy that was compared, and whether it seals this manifest.

    A refusal that names no path costs a human an hour of guessing which
    document the host used (1213: an iso lane compared against the host
    policy reported ``policy_changed`` and nothing else).

    The two ``*_sha256`` keys are what this one read derives for the sealed
    documents; ``renew`` compares them with the published manifest after the
    build, so a policy edited in between aborts instead of being registered.

    The bytes themselves are not in the report: it is published to an operator
    (and copied into a doctor finding), so it holds no document. ``classify``
    keeps them aside with ``_policy_check`` for the build.
    """
    return _policy_check(manifest, policy_path)[0]


def _policy_check(
    manifest: dict[str, object],
    policy_path: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, object], bytes | None]:
    """``(_policy_report(...), the bytes that report was derived from)``.

    ``None`` for the bytes whenever nothing was read (no document, or bytes
    that are not a policy document): there is then nothing to hand a build.
    Exactly one read produces both, so the hashes reported and the bytes a
    build can be given are always about the same document (1213 review P0,
    and 1213 r6 P1: the child used to reopen the path instead).
    """
    path, source = _policy_resolution(policy_path)
    report: dict[str, object] = {
        "path": str(path) if path is not None else None,
        "sha256": None,
        "source": source,
        "request_policy_matches": None,
        "worker_runtime_matches": None,
        "request_policy_sha256": None,
        "worker_runtime_sha256": None,
    }
    if path is None:
        return report, None
    try:
        raw = _read_policy_bytes(path)
    except (OSError, ValueError):
        # Named but unreadable: still policy_changed, and the report says so by
        # leaving both matches None.
        return report, None
    report["sha256"] = _sha256(raw)
    try:
        import build_native_launcher as builder

        policy_bytes, runtime_bytes = builder._emit_policy_documents(
            _policy_document(raw)
        )
    except Exception:
        # Readable bytes that are not a policy document: the hash still names
        # what a human edited, the comparison stays None.
        return report, None
    request_sha, runtime_sha = _sha256(policy_bytes), _sha256(runtime_bytes)
    report["request_policy_sha256"] = request_sha
    report["worker_runtime_sha256"] = runtime_sha
    report["request_policy_matches"] = request_sha == manifest.get(
        "request_policy_sha256"
    )
    report["worker_runtime_matches"] = runtime_sha == manifest.get(
        "worker_runtime_sha256"
    )
    return report, raw


def _default_policy(
    manifest: dict[str, object],
    tools_root: Path,
    policy_path: str | os.PathLike[str] | None = None,
) -> str | None:
    """The resolved policy must still seal exactly this bundle's documents.

    Both documents: ``request-policy.json`` and ``worker-runtime.json``. The
    worker runtime holds ``diag_executable``, ``game_directory``, the mission
    aliases and the extra arguments, which the request policy does not, and
    ``mod``/``mods_root``/``build_temp_root``, which are what ``addon_roots.h``
    embeds in the PE. The manifest seals no hash of that header, so comparing
    the document it derives from is the faithful check.
    """
    report = _policy_report(manifest, policy_path)
    if (
        report["request_policy_matches"] is True
        and report["worker_runtime_matches"] is True
    ):
        return None
    return "policy_changed"


def _packaged_members(tools_root: Path) -> dict[str, Path]:
    """Every member app.pyz packs, mapped to the file a build would read."""
    tools = Path(tools_root)
    members: dict[str, Path] = {}
    for name in native_bundle._APP_MEMBERS:
        if name == "__main__.py":
            members[name] = (
                tools / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py"
            )
        elif name.startswith("dayz_mcp/"):
            relative = name.split("/", 1)[1]
            if not relative or "/" in relative or "\\" in relative or relative.startswith("."):
                raise RenewalRefused("source_changed")
            members[name] = tools / "dayz_mcp" / relative
        else:
            raise RenewalRefused("source_changed")
    return members


def _manifest_bundle_entry(
    manifest: dict[str, object], relative: str
) -> dict[str, object] | None:
    entries = manifest.get("entries")
    if type(entries) is not list:
        return None
    wanted = relative.casefold()
    for item in entries:
        if type(item) is not dict or item.get("kind") != "bundle":
            continue
        path = item.get("path")
        if type(path) is str and PureWindowsPath(path).as_posix().casefold() == wanted:
            return item
    return None


def _default_packaged_modules(
    manifest: dict[str, object], root: Path, tools_root: Path
) -> str | None:
    """The whole set a build today would pack must be the one app.pyz holds.

    ``source_pin_status`` covers four modules. The builder packs eighteen, plus
    ``__init__.py`` and ``__main__.py``; anything else that changed on disk is
    code the approved launcher never sealed, so a renewal would deploy it.
    The installed ``app.pyz`` is the faithful reference: it is what that
    launcher was built from (a regenerated ``packaged-modules.lock.json`` would
    bless the change instead of refusing it).
    """
    try:
        members = _packaged_members(Path(tools_root))
        entry = _manifest_bundle_entry(manifest, "app.pyz")
        if entry is None:
            return "source_changed"
        stream = native_bundle._open_pinned_read(Path(root) / "app.pyz")
    except (OSError, ValueError, RenewalRefused):
        return "source_changed"
    try:
        raw = native_bundle._read_bounded(stream, _MAX_APP_PYZ_BYTES)
    except (OSError, ValueError):
        return "source_changed"
    finally:
        stream.close()
    if int(entry.get("size") or -1) != len(raw):
        return "source_changed"
    if str(entry.get("sha256")).upper() != _sha256(raw):
        return "source_changed"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if set(archive.namelist()) != set(members):
                return "source_changed"
            for name, path in members.items():
                if archive.read(name) != path.read_bytes():
                    return "source_changed"
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return "source_changed"
    return None


# --------------------------------------------------------------------------
# Classification (read-only)


def classify(
    target: object,
    *,
    manifest: dict[str, object] | None = None,
    manifest_sha256: str | None = None,
    journal: dict[str, dict[str, object]] | None = None,
    layout: object = None,
    signer: Callable[[str], str | None] | None = None,
    stat_fn: Callable[[Path], os.stat_result] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    environment: Callable[[], None] | None = None,
    build_contract: Callable[
        [dict[str, object], Path], str | list[str] | None
    ]
    | None = None,
    policy: Callable[[dict[str, object], Path], str | list[str] | None] | None = None,
    session: Callable[[], str | None] | None = None,
    stability_interval_s: float | None = None,
    tools_root: Path | None = None,
    registry_sha256: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Decide whether this bundle may be renewed, and what changed.

    Read-only: it never opens the PE, never builds and never writes. ``target``
    is a bundle directory or anything with a ``.root`` (an opened launcher).

    Seams (all optional, production defaults): ``environment`` raises
    ``RenewalRefused`` when the offline build cannot run; ``build_contract`` and
    ``policy`` return a refusal token (or a list of them) or None; ``session``
    returns a refusal token when a run or another session's lease is live.
    ``policy_path`` is the explicit policy document to compare (argument > env
    > host default), resolved to one absolute path.

    ``reasons`` is every drift found, de-duplicated and in a stable order;
    ``reason`` stays the first of them.

    ``_policy_bytes`` is internal: the exact bytes the policy check read, in
    the same read whose two document hashes it reports, so ``renew`` can hand
    the build those bytes instead of a path the child reopens later. It is
    never serialised -- bytes are not JSON -- and ``renew`` takes it out of the
    verdict before anything else reads it.
    """
    # A pathlib.Path also has a ``.root`` attribute (its anchor), so the
    # "anything with .root" test must come after the path test.
    if isinstance(target, (str, os.PathLike)):
        root = Path(target)
    else:
        root = Path(cast(str, getattr(target, "root")))
    tools = Path(tools_root) if tools_root is not None else tools_dir()
    # The journal belongs to the tree the BUNDLE lives in, which is the tree
    # whose loader wrote it. With no tools_root, this process's own tree is a
    # guess: two copies of the same manifest would read each other's rows and
    # the second could call itself renewable on the first's baseline (1213
    # review P0). The build contract, the policy and the packaged modules keep
    # using ``tools``: those are about the tree a rebuild would run from.
    journal_root = (
        Path(tools_root)
        if tools_root is not None
        else native_bundle.launcher_tools_root(root)
    )
    probe_signer = signer or authenticode.signer_subject
    stat_of = stat_fn or os.stat
    sleep_for = sleep_fn or time.sleep
    interval = (
        STABILITY_INTERVAL_S if stability_interval_s is None else stability_interval_s
    )
    if manifest is None:
        manifest, manifest_sha256 = _read_manifest(root)
    elif manifest_sha256 is None:
        raise RenewalRefused("manifest_invalid")
    assert manifest_sha256 is not None

    reasons: list[str] = []
    try:
        sealed_dir = native_bundle._sealed_addon_builder_dir(manifest)
    except ValueError as error:
        raise RenewalRefused("manifest_invalid") from error
    if layout is None:
        try:
            layout = native_bundle._runtime_layout(sealed_dir)
        except ValueError as error:
            raise RenewalRefused("addon_builder_dir_invalid") from error
    try:
        expected = native_bundle._external_paths(sealed_dir, layout=layout)
    except Exception as error:  # pragma: no cover - resolution already failed
        raise RenewalRefused("addon_builder_dir_invalid") from error
    if _manifest_external_paths(manifest) != expected:
        # The sealed set no longer matches the Tools tree on disk: a different
        # AddonBuilder directory, or an entry that is not a sealed external.
        raise RenewalRefused("external_set_changed")
    try:
        entries, _declared = native_bundle._parse_manifest(manifest, layout=layout)
    except ValueError as error:
        raise RenewalRefused("manifest_invalid") from error

    # Guards: never build to "fix" a deliberate change. Every guard reports all
    # of its tokens: the first is what ``reason`` names, the rest are the other
    # deploys a human still has to make (1213: one hidden ``sources_changed``).
    if native_bundle.source_pin_status(manifest)["status"] != "fresh":
        reasons.append("source_pins_stale")
    for packaged_reason in _tokens(
        _default_packaged_modules(manifest, root, tools), invalid="source_changed"
    ):
        # Every module the builder packs, not just the four source pins.
        reasons.append(packaged_reason)
    contract = _read_build_contract(root)
    contract_check = (build_contract or _default_build_contract)(contract, tools)
    for contract_reason in _tokens(contract_check, invalid="build_contract_invalid"):
        reasons.append(contract_reason)
    policy_verdict: dict[str, object] | None
    policy_raw: bytes | None = None
    if policy is not None:
        # An injected seam answers tokens; the compared policy is then unknown,
        # so the report stays None instead of claiming a source. An answer that
        # is not a token at all is a refusal, never silence.
        policy_reasons = _tokens(policy(manifest, tools), invalid="policy_changed")
        policy_verdict = None
    else:
        policy_verdict, policy_raw = _policy_check(manifest, policy_path)
        policy_reasons = (
            []
            if policy_verdict["request_policy_matches"] is True
            and policy_verdict["worker_runtime_matches"] is True
            else ["policy_changed"]
        )
    reasons.extend(policy_reasons)
    # Guard 8 of the design, always: the offline build's own prerequisites.
    # ``environment`` narrows or widens it for callers that already know (tests,
    # and any admin path that has verified the cache elsewhere).
    check_environment = environment or (lambda: _default_environment(tools))
    try:
        check_environment()
    except RenewalRefused as refused:
        reasons.append(refused.reason)
    if session is not None:
        # Every token, and never silence: "" is a refusal (1213 r3).
        for session_reason in _tokens(session(), invalid="session_active"):
            reasons.append(session_reason)

    if journal is None:
        # One read per run of the journal of the tree this bundle belongs to:
        # rows bound to another manifest never reach the checks below, and the
        # legacy global journal is only a read-only migration source (never
        # written, never trusted for another seal).
        journal = _read_signer_baseline(
            journal_root,
            manifest_sha256,
            [str(item["path"]) for item in entries if item["kind"] == "external"],
        )
    baseline = _manifest_rows(journal, manifest_sha256)
    has_baseline = bool(baseline)

    drifted: list[dict[str, object]] = []
    unstable: list[str] = []
    for item in entries:
        if item["kind"] != "external":
            continue
        path = Path(str(item["path"]))
        try:
            stream = native_bundle._open_verified_file(
                path,
                expected_size=int(cast(int, item["size"])),
                expected_sha256=str(item["sha256"]),
                root=None,
                identity=item["identity"],
            )
        except (ValueError, FileNotFoundError, OSError):
            pass
        else:
            stream.close()
            continue
        if _not_a_sealed_file(path):
            # Design condition 3: a regular file, no reparse point, one link,
            # and no junction anywhere above it. _open_verified_file already
            # enforces the first three on the file itself; a parent converted
            # into a junction would otherwise reach the build and only fail
            # after it had published the new bundle.
            reasons.append("external_not_regular")
            continue
        try:
            first = _stat_key(stat_of(path))
            sleep_for(interval)
            second = _stat_key(stat_of(path))
        except OSError:
            unstable.append(str(path))
            continue
        if first != second:
            unstable.append(str(path))
            continue
        drift_kind, observed_size, observed_sha = _observed(path, item)
        entry: dict[str, object] = {
            "path": str(path),
            "rel": _rel(str(path), tools),
            "kind": "external",
            "drift": drift_kind,
            "sealed_sha256": str(item["sha256"]),
            "observed_sha256": observed_sha,
            "observed_size": observed_size,
            "was_signed": None,
            "now_signed": None,
        }
        suffix = PureWindowsPath(str(path)).suffix.lower()
        row = baseline.get(ntpath.normcase(str(path)))
        if isinstance(row, dict):
            was_subject: object = row.get("subject")
        else:
            was_subject = _MISSING
        now_subject: object = None
        probe_failed = False
        if suffix in _PE_SUFFIXES:
            try:
                now_subject = probe_signer(str(path))
            except Exception:
                # A probe that failed is not "unsigned": treating it as one
                # would let a signed file pass against an unsigned baseline.
                probe_failed = True
        entry["was_signed"] = was_subject is not _MISSING and was_subject is not None
        entry["now_signed"] = now_subject is not None
        drifted.append(entry)
        if probe_failed:
            reasons.append("signer_probe_failed")
        elif was_subject is _MISSING:
            reasons.append("no_signer_baseline" if not has_baseline else "signer_unknown")
        elif suffix in _PE_SUFFIXES:
            if was_subject is None and now_subject is not None:
                reasons.append("signature_appeared")
            elif was_subject is not None and now_subject is None:
                reasons.append("signature_missing")
            elif was_subject is not None and now_subject != was_subject:
                reasons.append("signer_changed")
        elif was_subject is not None:
            # A non-PE entry only ever recorded "no signer"; anything else
            # means the baseline row or the file changed shape.
            reasons.append("signer_changed")

    if unstable:
        reasons.append("file_volatile")

    unique: list[str] = []
    for reason in reasons:
        if reason not in unique:
            unique.append(reason)
    if not drifted and not unstable and not unique:
        verdict = "already_fresh"
    else:
        verdict = unique[0] if unique else None
    return {
        "renewable": not unique and bool(drifted) and not unstable,
        "reason": verdict,
        "reasons": unique,
        "drifted": drifted,
        "drifted_count": len(drifted),
        "unstable": unstable,
        "manifest_sha256": manifest_sha256,
        "registry_sha256": registry_sha256,
        # What the policy check compared: None when a seam answered instead.
        "policy": policy_verdict,
        # The bytes that report was derived from, in the SAME read, so renew()
        # can let the build seal them instead of reopening the path (1213 r6
        # P1). Private and never serialised: bytes are not JSON, and renew()
        # removes the key before anything else looks at the verdict.
        "_policy_bytes": policy_raw,
    }


def _observed(path: Path, item: dict[str, object]) -> tuple[str, int | None, str | None]:
    """``content`` when the bytes moved, ``identity`` when only the file id did.

    Also returns what was observed, so the audit keeps the old and the new hash
    of the file that drifted, not just the sealed one.
    """
    try:
        size = int(path.stat().st_size)
        sha = _sha256_file(path)
    except OSError:
        return "content", None, None
    if size != item["size"] or sha != str(item["sha256"]).upper():
        return "content", size, sha
    return "identity", size, sha


# --------------------------------------------------------------------------
# The build and the replace


def _build_policy_path(
    policy_path: str | os.PathLike[str] | None = None,
) -> str | None:
    """The policy the parent compared the manifest with, made explicit.

    ``--policy`` wins over the environment in the builder, so the child seals
    the same document ``_default_policy`` just verified — the one the caller
    named, the one the environment names, or the host default.

    Only a build that was handed no bytes uses this: with the verified bytes in
    hand, the child gets a private copy of those instead of a path it would
    have to reopen (1213 r6 P1).
    """
    path, _source = _policy_resolution(policy_path)
    return str(path) if path is not None else None


def _policy_temp_platform() -> str:
    """``os.name``, behind a seam so the guard below can be asked on one host."""
    return os.name


def _policy_temp_version() -> tuple[int, int, int, str]:
    """The running interpreter's version and release level, as the guard compares it.

    ``releaselevel`` travels with the micro: an alpha, beta or candidate reports
    the micro of its branch while carrying none of that branch's fixes, so the
    micro alone does not answer the guard's question (r9). A ``version_info``
    that does not say (no attribute) answers with the empty string, which is
    not ``final`` and is therefore refused on Windows.
    """
    info = sys.version_info
    return (
        int(info[0]),
        int(info[1]),
        int(info[2]),
        str(getattr(info, "releaselevel", "")),
    )


def _policy_temp_usable() -> bool:
    """Whether this interpreter honours the mode it is given here (r8)."""
    return _policy_temp_usable_for(_policy_temp_version(), _policy_temp_platform())


def _policy_temp_usable_for(
    version_info: tuple[int, int, int, str], platform: str
) -> bool:
    """Is the private-directory primitive sound on this interpreter?

    CVE-2024-4030: on Windows, ``os.mkdir`` (and therefore ``mkdtemp``) before
    3.11.10 and 3.12.4 ignores the mode argument, so the directory gets the ACL
    it inherits. Where the primitive cannot make the tree private, the tree is
    not made at all: no fallback, and the build is never launched.

    The decision is by version, not by release level alone: the fix for the
    3.13 branch shipped in 3.13.0b1, so 3.13.0b2 and later pre-releases carry
    it, while 3.13.0a6 (micro 0) does not. The branches and their first fixed
    build are the table below. 3.14 forked after the fix, so every 3.14
    release (pre-releases included) is sound. 3.10.15 also received the fix
    but is below the package's 3.11 floor, so it stays refused.

    POSIX honours the mode, so it is always usable there, pre-releases
    included. Pure: both inputs are named, which is what lets the tests ask
    about versions this host is not.
    """
    if platform != "nt":
        return True
    major, minor, micro, releaselevel = version_info
    if major > 3 or (major == 3 and minor > 14):
        return True
    if major != 3 or minor < 11:
        return False
    rank = {"alpha": 0, "beta": 1, "candidate": 2, "final": 3}.get(releaselevel)
    if rank is None:
        return False
    floor_micro, floor_rank = {
        (3, 11): (10, 3),
        (3, 12): (4, 3),
        (3, 13): (0, 1),
        (3, 14): (0, 0),
    }[(major, minor)]
    if micro != floor_micro:
        return micro > floor_micro
    return rank >= floor_rank


_POLICY_WIN32: Any = None


class _PolicyWin32Api:
    """advapi32/kernel32 prototypes used only for the private policy tree."""

    def __init__(self) -> None:
        from ctypes import wintypes

        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        )
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
            wintypes.BOOL
        )
        advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        )
        advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = (
            wintypes.BOOL
        )
        advapi.GetNamedSecurityInfoW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD

        class _SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL),
            ]

        kernel.CreateDirectoryW.argtypes = (
            wintypes.LPCWSTR,
            ctypes.POINTER(_SecurityAttributes),
        )
        kernel.CreateDirectoryW.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
        kernel.LocalFree.restype = wintypes.HLOCAL
        self.advapi = advapi
        self.kernel = kernel
        self.SecurityAttributes = _SecurityAttributes


def _policy_win32() -> _PolicyWin32Api:
    global _POLICY_WIN32
    if _POLICY_WIN32 is None:
        _POLICY_WIN32 = _PolicyWin32Api()
    return _POLICY_WIN32


def _windows_descriptor_text(descriptor: Any) -> str | None:
    api = _policy_win32()
    text = ctypes.c_void_p()
    if not api.advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor,
        _SDDL_REVISION_1,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        ctypes.byref(text),
        None,
    ) or not text.value:
        return None
    try:
        return ctypes.wstring_at(text.value)
    finally:
        api.kernel.LocalFree(text)


def _windows_policy_directory_sddl() -> str | None:
    """Canonical SDDL: current user owner, protected user+SYSTEM DACL.

    The owner is spelled explicitly (``O:<TokenUser SID>``): without it an
    elevated token creates the directory owned by Administrators, which the
    check below refuses. The canonical form is the round trip through the
    security-descriptor APIs, so verification compares like with like.
    """
    from dayz_mcp import host_config

    sid = host_config._windows_current_user_sid()
    if not sid:
        return None
    raw = f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)"
    api = _policy_win32()
    descriptor = ctypes.c_void_p()
    if not api.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        raw, _SDDL_REVISION_1, ctypes.byref(descriptor), None
    ) or not descriptor.value:
        return None
    try:
        return _windows_descriptor_text(descriptor)
    finally:
        api.kernel.LocalFree(descriptor)


def _windows_path_sddl(path: Path) -> str | None:
    api = _policy_win32()
    descriptor = ctypes.c_void_p()
    code = api.advapi.GetNamedSecurityInfoW(
        str(path),
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if code != 0 or not descriptor.value:
        return None
    try:
        return _windows_descriptor_text(descriptor)
    finally:
        api.kernel.LocalFree(descriptor)


def _windows_policy_directory_private(path: Path) -> bool:
    """Independent read: owner, protected DACL and every ACE match exactly."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or _is_reparse(info):
        return False
    expected = _windows_policy_directory_sddl()
    if expected is None:
        return False
    try:
        actual = _windows_path_sddl(path)
    except OSError:
        return False
    return actual is not None and actual == expected


def _windows_create_policy_directory(path: Path, sddl: str) -> str:
    """CreateDirectoryW with the explicit SD; distinguish creation/collision."""
    api = _policy_win32()
    descriptor = ctypes.c_void_p()
    if not api.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, ctypes.byref(descriptor), None
    ) or not descriptor.value:
        raise OSError("policy_directory_acl_unavailable")
    try:
        attributes = api.SecurityAttributes(
            ctypes.sizeof(api.SecurityAttributes), descriptor, False
        )
        if api.kernel.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            return "created"
        error = ctypes.get_last_error()
        if error == _ERROR_ALREADY_EXISTS:
            return "exists"
        raise OSError(error, "policy_directory_create_failed")
    finally:
        api.kernel.LocalFree(descriptor)


def _confirm_removed(path: Path) -> bool:
    """Clean a tree this call created and confirm it is gone before refusing."""
    for _attempt in range(_PRIVATE_DIRECTORY_CLEANUP_ATTEMPTS):
        try:
            shutil.rmtree(path)
        except Exception:
            pass
        try:
            if _private_directory_gone(path):
                return True
        except Exception:
            pass
    return False


def _policy_temp_refusal(created_path: Path | None) -> RenewalRefused:
    if created_path is not None and not _confirm_removed(created_path):
        # The tree was ours and could not be confirmed gone: say that, never
        # the path, and never claim policy_temp_not_private with a leftover.
        return RenewalRefused(_PRIVATE_DIRECTORY_CLEANUP_TOKEN)
    return RenewalRefused(_POLICY_TEMP_NOT_PRIVATE)


def _windows_private_policy_directory() -> Path:
    sddl = _windows_policy_directory_sddl()
    if sddl is None:
        raise RenewalRefused(_POLICY_TEMP_NOT_PRIVATE)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise RenewalRefused(_POLICY_TEMP_NOT_PRIVATE)
    root = Path(local) / "DayZ_MCP" / _POLICY_TEMP_ROOT_NAME
    try:
        root.parent.mkdir(parents=True, exist_ok=True)
        outcome = _windows_create_policy_directory(root, sddl)
    except OSError:
        raise RenewalRefused(_POLICY_TEMP_NOT_PRIVATE) from None
    created_root = outcome == "created"
    # The creation is registered (created_root) before its verification: any
    # failure below cleans what we made and confirms it gone.
    try:
        root_ok = _windows_policy_directory_private(root)
    except OSError:
        root_ok = False
    if not root_ok:
        raise _policy_temp_refusal(root if created_root else None)
    for _attempt in range(8):
        directory = root / f"{_POLICY_TEMP_PREFIX}{uuid.uuid4().hex}"
        try:
            result = _windows_create_policy_directory(directory, sddl)
        except OSError:
            raise _policy_temp_refusal(None) from None
        if result != "created":
            # A name collision is retried with another name; an existing entry
            # is never adopted or chmodded into trust.
            continue
        try:
            private = _windows_policy_directory_private(directory)
        except OSError:
            private = False
        if private:
            return directory
        raise _policy_temp_refusal(directory)
    raise RenewalRefused(_POLICY_TEMP_NOT_PRIVATE)


def _posix_policy_root() -> Path:
    uid = os.getuid()  # type: ignore[attr-defined]
    return Path(tempfile.gettempdir()) / f"{_POLICY_TEMP_ROOT_PREFIX}{uid}"


def _posix_policy_directory_private(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and (int(info.st_mode) & 0o777) == 0o700
        and int(info.st_uid) == os.getuid()  # type: ignore[attr-defined]
    )


def _posix_private_policy_directory() -> Path:
    root = _posix_policy_root()
    created = False
    try:
        os.mkdir(root, 0o700)
        created = True
    except FileExistsError:
        # Another run created it between the kernel's check and ours: accept
        # only after the same lstat validation as a root we made ourselves.
        pass
    except OSError:
        raise _policy_temp_refusal(None) from None
    if created:
        try:
            os.chmod(root, 0o700)
        except OSError:
            raise _policy_temp_refusal(root) from None
    try:
        root_ok = _posix_policy_directory_private(root)
    except OSError:
        root_ok = False
    if not root_ok:
        raise _policy_temp_refusal(root if created else None)
    try:
        directory = Path(
            tempfile.mkdtemp(prefix=_POLICY_TEMP_PREFIX, dir=str(root))
        )
    except OSError:
        raise RenewalRefused(_POLICY_TEMP_NOT_PRIVATE) from None
    try:
        os.chmod(directory, 0o700)
        private = _posix_policy_directory_private(directory)
    except OSError:
        private = False
    if private:
        return directory
    raise _policy_temp_refusal(directory)


def _private_policy_directory() -> Path:
    """A private directory for the bytes the build must seal, proved private.

    Windows: the per-run directory is created with an explicit security
    descriptor under ``%LOCALAPPDATA%\\DayZ_MCP\\launcher-policy-temp`` (never
    the possibly shared %TEMP% base): owner is the current user's SID and the
    DACL is protected, granting full control only to that SID and SYSTEM.
    Creation and verification use different questions -- CreateDirectoryW with
    the SD, then GetNamedSecurityInfoW whose canonical SDDL must match exactly
    (an extra ACE, a different owner or a non-protected DACL is
    ``policy_temp_not_private``). ERROR_ALREADY_EXISTS is a collision, never
    success: a run name is retried, the shared root is accepted only after the
    same verification. Every created tree is cleaned and confirmed absent
    before a refusal token is emitted.

    POSIX: a per-uid 0o700 root under the temp dir; a concurrent first use
    that loses the mkdir race is accepted only after lstat proves directory,
    mode 0o700 and the current uid. The run directory is ``mkdtemp(dir=root)``
    and is re-checked the same way.

    A vulnerable interpreter (CVE-2024-4030) still refuses before anything is
    created. The policy file inside is made with ``mkstemp`` and inherits only
    the private directory's DACL (Windows) or 0o600 on POSIX.
    """
    if not _policy_temp_usable():
        raise RenewalRefused(_POLICY_TEMP_UNPATCHED)
    if os.name == "nt":
        return _windows_private_policy_directory()
    return _posix_private_policy_directory()


def _write_private_policy(directory: Path, raw: bytes) -> Path:
    """The verified bytes as a plain regular file, the shape the builder loads.

    ``load_launcher_policy_source`` wants a file that exists, is not a symlink,
    is a regular file with no reparse tag and exactly one link; a fresh
    ``mkstemp`` entry is all four. Nothing else lives in the directory.
    """
    descriptor, name = tempfile.mkstemp(
        prefix="policy-", suffix=".json", dir=str(directory)
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    return Path(name)


def _private_directory_gone(directory: Path) -> bool:
    """True only when the tree is CONFIRMED absent.

    ``os.lstat`` and not ``exists()``: an exception that is not "no such file or
    directory" (access denied, a volume that stopped answering) is an answer
    nobody got, and a tree nobody could look at is not a tree that is gone.
    """
    try:
        os.lstat(directory)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _discard_private_directory(directory: Path) -> None:
    """Remove the temp policy tree; a failed removal never decides a renewal.

    Up to three attempts -- on Windows a handle the child has just closed is
    usually released by the next pass -- and every exception is caught here,
    because this runs from a ``finally`` and nothing it raises may replace the
    build's own outcome (a successful build still reports 0, r8). A tree that is
    still there after the last attempt is named by a bare token: no path, no
    exception text, and the renewal carries on unchanged.
    """
    for _attempt in range(_PRIVATE_DIRECTORY_CLEANUP_ATTEMPTS):
        try:
            shutil.rmtree(directory)
        except Exception:
            # One pass says nothing about the tree: it is looked at again below,
            # and a child that vanished under the walk is a success, not a
            # failure.
            pass
        # A removal that reported success is not believed either: the question
        # is whether the tree is gone, and only the look answers it.
        try:
            gone = _private_directory_gone(directory)
        except Exception:
            # An answer nobody got is not an answer: keep trying, and let the
            # token below speak for it if it never arrives.
            gone = False
        if gone:
            return
    try:
        warnings.warn(_PRIVATE_DIRECTORY_CLEANUP_TOKEN, stacklevel=2)
    except Exception:
        # A filter that turns the warning into an exception is still not what
        # decides the renewal.
        pass


def _accepts_keyword(function: Callable[..., object], name: str) -> bool:
    """True when ``function`` can be called as ``name=...``.

    The build seam predates the policy argument and is stood in for by fakes
    written against the two-argument shape ``(tools, manifest=...)``; a keyword
    is only sent to a callable that names it (or takes ``**kwargs``).
    """
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(name)
    if parameter is not None:
        return parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    return any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )


def _verified_policy_bytes(verdict: dict[str, object]) -> bytes | None:
    """Take the verified policy bytes out of a classify() verdict.

    Removing them here is what keeps them out of every result, HTTP body and
    audit event: the verdict itself is never serialised (it holds bytes), but
    anything that copies it would be, so the key does not survive the call.
    """
    value = verdict.pop("_policy_bytes", None)
    return value if isinstance(value, bytes) and value else None


def _run_build(
    tools_root: Path,
    *,
    manifest: dict[str, object] | None = None,
    timeout_s: float = BUILD_TIMEOUT_S,
    python: str | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    policy_bytes: bytes | None = None,
    output: Path | None = None,
) -> int:
    """Run the real builder offline and reproducibly, in a subprocess.

    Same order docs/INSTALL.md documents for a human, with isolation and a timeout.
    With no ``output`` the builder publishes the canonical bundle of that tools
    tree and a failed build leaves the previous bundle intact (_publish_bundle).
    With ``output`` (the renewal's staging build, P0-B) the candidate is built
    and verified in that fresh directory and the active bundle is never
    touched: the parent verifies the candidate before publishing it itself.

    ``policy_bytes`` are the bytes ``classify`` read and verified. When they are
    given, they are written to a private temp file and THAT is what ``--policy``
    names: the child seals exactly the document the parent compared and never
    reopens a path the operator could have edited after the comparison (1213 r6
    P1). The temp tree is removed in a ``finally``, whatever the build did, and
    its path is never put in a result or an audit event. Every build runs with
    TEMP, TMP and TMPDIR pointed at that same private directory, so the
    builder's own temp files never land in the shared temp directory.
    """
    tools = Path(tools_root)
    entry = tools / "build_native_launcher.py"
    sealed_dir = (
        manifest.get("addon_builder_dir") if isinstance(manifest, dict) else None
    )
    if not isinstance(sealed_dir, str) or not sealed_dir:
        sealed_dir = _DEFAULT_ADDON_BUILDER_DIR
    environment = dict(os.environ)
    # The builder seals what its environment names: one explicit directory --
    # the default included, or an inherited DAYZ_ADDON_BUILDER_DIR would seal a
    # tree classify() never inspected -- and one explicit policy document.
    environment["DAYZ_ADDON_BUILDER_DIR"] = sealed_dir
    environment.pop(_POLICY_ENV, None)
    command = [
        python or sys.executable,
        str(entry),
        "--offline",
        "--verify-reproducible",
    ]
    if output is not None:
        command.extend(["--output", str(output)])
    private_directory: Path | None = None
    try:
        private_directory = _private_policy_directory()
        # tempfile.gettempdir() looks at TMPDIR first, then TEMP, then TMP.
        private_temp = str(private_directory)
        environment["TEMP"] = private_temp
        environment["TMP"] = private_temp
        environment["TMPDIR"] = private_temp
        if policy_bytes is None:
            policy_argument = _build_policy_path(policy_path)
        else:
            policy_argument = str(
                _write_private_policy(private_directory, policy_bytes)
            )
        if policy_argument is not None:
            command.extend(["--policy", policy_argument])
        completed = subprocess.run(
            command,
            cwd=str(tools),
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        # ``from None``: the TimeoutExpired names the command, and the command
        # names the private policy file. The refusal is a bare token and its
        # formatted traceback carries neither the path nor the child's output.
        raise RenewalRefused("build_timeout") from None
    except OSError as error:
        # The same for the tree and the write: only the error's type survives.
        raise RenewalRefused("build_failed", detail=type(error).__name__) from None
    finally:
        # The child is done (or never started): the copy goes with the run, and
        # a removal that fails is never what decides the renewal.
        if private_directory is not None:
            _discard_private_directory(private_directory)
    if completed.returncode != 0:
        stderr = completed.stderr or ""
        if "BundleInUseError" in stderr:
            if "the new bundle is already published in" in stderr:
                # The swap happened and only the old tree could not be removed
                # (its own note says so). The new bundle is complete and
                # verified; the replace is what decides, so do not report the
                # misleading "bundle in use" refusal.
                return 0
            # The builder names the processes holding the bundle. Nothing is
            # killed: the caller reports and the next attempt can win.
            raise _bundle_in_use(stderr)
        raise RenewalRefused(
            "build_failed", detail=f"exit={completed.returncode}"
        )
    return int(completed.returncode)


class BundleInUseError(PermissionError):
    """The publish could not move the bundle: another process holds it.

    Same name as the builder's error, because that is how a build in a
    subprocess reports it (its traceback reaches stderr, not this process).
    """


def _bundle_in_use(detail: str) -> BaseException:
    return BundleInUseError(detail)


def _is_bundle_in_use(error: BaseException) -> bool:
    return type(error).__name__ == "BundleInUseError"


# --------------------------------------------------------------------------
# Cooldown


def _note_failure(manifest_sha256: str, at: float) -> None:
    with _AUDIT_LOCK:
        _FAILURE_COOLDOWN[manifest_sha256] = at


def _note_success(manifest_sha256: str) -> None:
    with _AUDIT_LOCK:
        _FAILURE_COOLDOWN.pop(manifest_sha256, None)


def _cooling_down(manifest_sha256: str, now: float) -> bool:
    with _AUDIT_LOCK:
        last = _FAILURE_COOLDOWN.get(manifest_sha256)
    return last is not None and now - last < COOLDOWN_S


def _reset_cooldown() -> None:
    """Test hook: the cooldown is process state, not repository state."""
    with _AUDIT_LOCK:
        _FAILURE_COOLDOWN.clear()


# --------------------------------------------------------------------------
# renew()


def _audit_event(
    outcome: str,
    *,
    reason: str | None = None,
    detail: str | None = None,
    verdict: dict[str, object] | None = None,
    manifest_before: str | None = None,
    manifest_after: str | None = None,
    registry_before: str | None = None,
    registry_after: str | None = None,
    duration_s: float | None = None,
    build_exit: int | None = None,
    phase: str | None = None,
) -> dict[str, object]:
    drifted = list(verdict.get("drifted") or ()) if verdict else []
    event: dict[str, object] = {
        "event": "native_launcher_renewal",
        "outcome": outcome,
        "reason": reason,
        "manifest_sha256_before": manifest_before,
        "manifest_sha256_after": manifest_after,
        "registry_sha256_before": registry_before,
        "registry_sha256_after": registry_after,
        "drifted_count": len(drifted),
        "drifted": drifted,
        "duration_s": duration_s,
        "build_exit": build_exit,
        "recorded_at": _now_iso(),
    }
    if detail:
        event["detail"] = detail
    if phase:
        event["phase"] = phase
    return event


def _noop_audit(_event: dict[str, object]) -> None:
    return None


def _external_digests(manifest: dict[str, object]) -> dict[str, tuple[int, str]]:
    """``{normcase path: (size, sha256)}`` of every sealed external."""
    entries = manifest.get("entries")
    if type(entries) is not list:
        raise RenewalRefused("manifest_invalid")
    digests: dict[str, tuple[int, str]] = {}
    for item in entries:
        if type(item) is not dict:
            raise RenewalRefused("manifest_invalid")
        if item.get("kind") != "external":
            continue
        path, size, sha = item.get("path"), item.get("size"), item.get("sha256")
        if type(path) is not str or type(size) is not int or type(sha) is not str:
            raise RenewalRefused("manifest_invalid")
        digests[ntpath.normcase(path)] = (size, sha.upper())
    return digests


def _approved_digests(
    manifest: dict[str, object], drifted: list[dict[str, object]]
) -> dict[str, tuple[int, str]] | None:
    """What classify() approved for every external: sealed or observed bytes."""
    approved = _external_digests(manifest)
    for item in drifted:
        size, sha = item.get("observed_size"), item.get("observed_sha256")
        if type(size) is not int or type(sha) is not str:
            return None
        approved[ntpath.normcase(str(item["path"]))] = (size, sha.upper())
    return approved


def _approved_policy_documents(
    verdict_policy: object,
) -> tuple[str, str] | None:
    """The two document hashes ``classify`` derived from ONE read of the policy.

    ``None`` when a seam answered instead: nothing was read, so there is no
    document to compare and the external closure is the only honest check.
    """
    if not isinstance(verdict_policy, dict):
        return None
    request = verdict_policy.get("request_policy_sha256")
    runtime = verdict_policy.get("worker_runtime_sha256")
    if not isinstance(request, str) or not isinstance(runtime, str):
        return None
    return request, runtime


def _verify_published_closure(
    bundle: Path,
    approved: dict[str, tuple[int, str]] | None,
    *,
    manifest_sha256: str,
    drifted: list[dict[str, object]],
    journal: dict[str, dict[str, object]],
    signer: Callable[[str], str | None],
    policy_documents: tuple[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """What the build sealed must be exactly what classify() approved.

    Returns ``(refusal_token, published_manifest_sha256)``: the token is
    ``None`` only when the verified closure is the approved one, and the sha
    is the hash of the manifest that was verified, which the replace pins
    (P0-A). The build takes 15-60 s and seals whatever is on disk when it
    reads it, so the window between classify() and the build is real. A
    refusal token here aborts before the replace and before the signer journal
    is refreshed: the registry keeps the old row and nothing is installed.

    ``policy_documents`` is what classify derived from a single read of the
    policy; the published manifest must seal exactly those bytes. Without it a
    policy edited between the comparison and the build reached the registry
    (1213 review P0).
    """
    token = "build_sealed_unapproved_externals"
    if approved is None:
        return token, None
    try:
        published, published_sha = _read_manifest(bundle)
        published_digests = _external_digests(published)
    except RenewalRefused:
        return token, None
    if published_digests != approved:
        return token, None
    if policy_documents is not None:
        request_sha, runtime_sha = policy_documents
        if (
            str(published.get("request_policy_sha256")).upper() != request_sha
            or str(published.get("worker_runtime_sha256")).upper() != runtime_sha
        ):
            # The documents the child sealed are not the ones the parent
            # compared: the policy file moved under the build.
            return "build_sealed_unapproved_policy", None
    for item in drifted:
        path = str(item["path"])
        if PureWindowsPath(path).suffix.lower() not in _PE_SUFFIXES:
            continue
        row = journal.get(ntpath.normcase(path))
        if not isinstance(row, dict) or row.get("sealed_sha256") != manifest_sha256:
            return token, None
        try:
            now = signer(path)
        except Exception:
            return token, None
        if now != row.get("subject"):
            return token, None
    return None, published_sha


def _error_token(error: BaseException) -> str:
    """A bare identifier for the wire; the local text stays in the audit."""
    text = str(error)
    return text if text and text.isascii() and text.isidentifier() else "replace_failed"


def _registry_row(registry: Path) -> dict[str, object] | None:
    """The dayz-test-v1 row of the registry, or None when there is none to read."""
    try:
        raw, _identity = _updater._read_pinned(registry)
        entries = _updater.launcher_registry._parse_launcher_registry(
            raw.decode("utf-8")
        )
    except Exception:
        return None
    for item in entries:
        if item.get("id") == "dayz-test-v1":
            return item
    return None


def _row_names_tree(row: dict[str, object], tree: Path, *, with_root: bool) -> bool:
    """Whether ``row`` is the row that installing ``tree`` would register.

    The row stores the root's identity and the launcher's digest, so it names
    the tree that was there, not a path: another directory moved to the root
    path no longer matches. ``with_root`` also compares the root path, which
    only the tree sitting at that path matches.
    """
    try:
        expected = _updater.launcher_registry._create_registry_entry_for_test(
            "dayz-test-v1", tree, str(row.get("relative_path"))
        )
    except Exception:
        return False
    keys = ("id", "root_file_id", "relative_path", "sha256")
    if with_root:
        keys += ("root",)
    return all(row.get(key) == expected.get(key) for key in keys)


def _recover_interrupted_publish(bundle: Path, registry: Path) -> bool:
    """Undo a publish that stopped before the registry row named it (P0-B).

    renew() keeps the old bundle in ``.previous`` until the replace commits,
    but a process killed in between leaves the candidate at the active path
    and the registry naming the tree in ``.previous``: the next start refuses
    the row (``launcher_root_identity_drift``) and classify() of the candidate
    answers already_fresh, so neither the launch nor the renewal recovers on
    its own. Under the registry lock of renew(), before classify(): put the
    tree the registry still names back at the active path. A registry that
    already names the active tree has nothing to undo, and its ``.previous``
    is what a committed renewal left behind: it is removed.
    """
    previous = bundle.with_name(bundle.name + ".previous")
    if not previous.is_dir():
        return False
    row = _registry_row(registry)
    if row is None:
        return False
    import build_native_launcher as builder

    if _row_names_tree(row, bundle, with_root=True):
        try:
            builder.discard_previous_bundle(previous)
        except Exception:
            pass
        return False
    if not _row_names_tree(row, previous, with_root=False):
        return False
    try:
        builder.restore_previous_bundle(previous, bundle)
    except Exception as error:
        # Continuing to classify() would read the unregistered candidate as
        # already_fresh while launches stay broken.
        if _is_bundle_in_use(error):
            raise RenewalRefused(
                "bundle_in_use", detail=str(error)[:512]
            ) from error
        raise RenewalRefused(
            "recovery_failed", detail=type(error).__name__
        ) from error
    return True


def renew(
    *,
    reason: str,
    dry_run: bool = False,
    bundle_root: Path | None = None,
    registry_path: Path | None = None,
    receipts_path: Path | None = None,
    lock_path: Path | None = None,
    tools_root: Path | None = None,
    journal: dict[str, dict[str, object]] | None = None,
    signer: Callable[[str], str | None] | None = None,
    environment: Callable[[], None] | None = None,
    build_contract: Callable[
        [dict[str, object], Path], str | list[str] | None
    ]
    | None = None,
    policy: Callable[[dict[str, object], Path], str | list[str] | None] | None = None,
    session: Callable[[], str | None] | None = None,
    now: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    run_build: Callable[..., int] | None = None,
    replace: Callable[..., str] | None = None,
    audit: Callable[[dict[str, object]], object] | None = None,
    stability_interval_s: float | None = None,
    lock_factory: Callable[..., object] | None = None,
    policy_path: str | os.PathLike[str] | None = None,
    include_policy: bool = False,
) -> dict[str, object]:
    """Classify, build offline, and replace the registry row under one lock.

    Order, and why: the exclusive registry lock is taken BEFORE the build, so no
    run can start on a half-published bundle and no other writer can move the
    registry; the CAS sha is read under that lock, so a mismatch means someone
    ignored it. A build failure leaves the previous bundle in place. A CAS
    mismatch retries the replace once with the sha actually on disk; a second
    failure raises ``RenewalIncomplete`` (bundle new, registry old) with both
    hashes in the exception and in the audit log.

    ``include_policy`` adds the ``policy`` report (the document that was
    compared: an ABSOLUTE path, its sha and its source) to the results and to
    ``RenewalRefused.policy``. It is off by default because the same dicts are
    the HTTP/MCP 200 bodies: an agent reading them must never receive a host
    path, while the local CLI (``renew-native``) passes True and prints it. The
    post-build comparison always uses the report; only its publication is
    gated (1213 r3).

    The build never reopens the policy path: it is handed the bytes classify()
    read and verified, written to a private temp file for the length of the
    build and removed before this returns. So a document edited between the
    comparison and the build cannot be sealed, published and only then
    rejected, with the previous bundle already replaced (1213 r6 P1).
    ``build_sealed_unapproved_policy`` stays as the defence behind that.
    """
    tools = Path(tools_root) if tools_root is not None else tools_dir()
    bundle = Path(bundle_root) if bundle_root is not None else _updater._CANONICAL_BUNDLE
    # The journal is the one of the tree this BUNDLE belongs to (the tree whose
    # loader wrote it). Falling back to this process's install let a second copy
    # of the same manifest classify as renewable on the first copy's rows (1213
    # review P0).
    journal_root = (
        Path(tools_root)
        if tools_root is not None
        else native_bundle.launcher_tools_root(bundle)
    )
    # One absolute policy path for the whole run, resolved here in the parent:
    # the child build reopens it with cwd=tools, so a relative path would name
    # a different file there (1213 review P0).
    explicit_policy: Path | None = None
    if policy_path is not None:
        explicit_policy, _explicit_source = _policy_resolution(policy_path)
    registry = (
        Path(registry_path) if registry_path is not None else _updater._CANONICAL_REGISTRY
    )
    receipts = (
        Path(receipts_path) if receipts_path is not None else _updater._CANONICAL_RECEIPTS
    )
    lock = Path(lock_path) if lock_path is not None else _CANONICAL_LOCK
    clock = now or time.monotonic
    build_fn = run_build or _run_build
    replace_fn = replace or _updater._replace_transition_locked
    audit_fn = audit or _noop_audit
    acquire = lock_factory or acquire_registry_lock_with_retry
    probe_signer = signer or authenticode.signer_subject
    if journal is None:
        # Resolved (and read) on first use, one read for the whole run: the
        # post-build check compares the signers of the changed externals
        # against the same rows classify saw. Both come from the journal of the
        # tree this bundle belongs to; the legacy global one is only a
        # read-only migration source.
        loaded_journal: dict[str, dict[str, object]] | None = None

        def current_journal() -> dict[str, dict[str, object]]:
            nonlocal loaded_journal
            if loaded_journal is None:
                manifest_for_journal, sha_for_journal = _read_manifest(bundle)
                loaded_journal = _read_signer_baseline(
                    journal_root,
                    sha_for_journal,
                    _manifest_external_paths(manifest_for_journal),
                )
            return loaded_journal
    else:
        held = journal

        def current_journal() -> dict[str, dict[str, object]]:
            return held

    def classify_now(registry_sha: str | None) -> dict[str, object]:
        return classify(
            bundle,
            journal=current_journal(),
            signer=signer,
            environment=environment,
            build_contract=build_contract,
            policy=policy,
            session=session,
            sleep_fn=sleep_fn,
            stability_interval_s=stability_interval_s,
            tools_root=tools,
            registry_sha256=registry_sha,
            policy_path=explicit_policy,
        )

    with cast(
        AbstractContextManager[object],
        acquire(exclusive=True, path=lock, deadline_s=LOCK_DEADLINE_S),
    ):
        if not dry_run:
            _recover_interrupted_publish(bundle, registry)
        before_raw, _before_identity = _updater._read_pinned(registry)
        registry_before = _updater._sha256(before_raw)
        verdict = classify_now(registry_before)
        # The bytes the policy check read and verified, in the same read whose
        # hashes it reported. They are handed to the build below so the child
        # seals THEM and not a second read of a path the operator may have
        # edited since (1213 r6 P1). Taken out of the verdict here: bytes are
        # not JSON, and nothing downstream may carry them.
        approved_policy_bytes = _verified_policy_bytes(verdict)
        manifest_before = str(verdict["manifest_sha256"])
        drifted = _drifted_of(verdict)
        # The same report the policy check produced: a local operator (CLI,
        # dry-run, refusal) can diff the document; the wire body never carries
        # it, because it names host paths (1213 review P1).
        raw_policy_report = verdict.get("policy")
        policy_report: dict[str, object] | None = (
            raw_policy_report if isinstance(raw_policy_report, dict) else None
        )
        # ... and "on request" is literal: the HTTP/MCP bodies are built from
        # the very dicts below, so the report is published only when the caller
        # said so (1213 r3).
        published_policy = policy_report if include_policy else None

        def with_policy(result: dict[str, object]) -> dict[str, object]:
            """The result a caller sees: a ``policy`` key only on request."""
            if include_policy:
                result["policy"] = policy_report
            return result

        if not verdict["renewable"]:
            refused_reason = str(verdict["reason"])
            if refused_reason == "already_fresh":
                return with_policy(
                    {
                        "status": "already_fresh",
                        "reason": "already_fresh",
                        "drifted_count": 0,
                        "manifest_sha256_before": manifest_before,
                        "manifest_sha256_after": manifest_before,
                        "registry_sha256_before": registry_before,
                        "registry_sha256_after": registry_before,
                        "duration_s": 0.0,
                        "build": "offline+reproducible",
                    }
                )
            audit_fn(
                _audit_event(
                    "refused",
                    reason=refused_reason,
                    verdict=verdict,
                    manifest_before=manifest_before,
                    registry_before=registry_before,
                )
            )
            raise RenewalRefused(
                refused_reason,
                drifted=drifted,
                detail=";".join(_reasons_of(verdict)),
                policy=published_policy,
            )

        if dry_run:
            return with_policy(
                {
                    "status": "renewable",
                    "reason": None,
                    "reasons": _reasons_of(verdict),
                    "drifted_count": len(drifted),
                    "drifted": [str(item["rel"]) for item in drifted],
                    "manifest_sha256_before": manifest_before,
                    "registry_sha256_before": registry_before,
                    # What the policy check compared, path and sha: the dry-run
                    # is the operator's chance to see it before anything is
                    # built (with include_policy, 1213 r3).
                    "dry_run": True,
                }
            )

        if _cooling_down(manifest_before, clock()):
            audit_fn(
                _audit_event(
                    "refused",
                    reason="cooling_down",
                    verdict=verdict,
                    manifest_before=manifest_before,
                    registry_before=registry_before,
                )
            )
            raise RenewalRefused(
                "cooling_down", drifted=drifted, policy=published_policy  # type: ignore[arg-type]
            )

        manifest = _read_manifest(bundle)[0]
        started = clock()
        build_exit: int | None = None
        builder: Any = None
        staging_root: Path | None = None
        published_previous: Path | None = None
        try:
            staging: Path | None = None
            try:
                # The child seals exactly the policy the parent compared: the bytes
                # of the one read, through a private temp file (1213 r6 P1). A seam
                # written against the older contract still works -- the keyword is
                # only sent to a callable that names it, and one that names only
                # ``policy_path`` keeps receiving the resolved path.
                build_kwargs: dict[str, Any] = {"manifest": manifest}
                if approved_policy_bytes is not None and _accepts_keyword(
                    build_fn, "policy_bytes"
                ):
                    build_kwargs["policy_bytes"] = approved_policy_bytes
                elif explicit_policy is not None and _accepts_keyword(
                    build_fn, "policy_path"
                ):
                    build_kwargs["policy_path"] = str(explicit_policy)
                if _accepts_keyword(build_fn, "output"):
                    # P0-B: build the candidate in a fresh staging directory. The
                    # active bundle is not touched until the candidate passed the
                    # verify below, so a rejection (phase=verify) leaves the last
                    # valid bundle in place.
                    # P1-A (ronda 3): the candidate carries request-policy.json,
                    # worker-runtime.json and the bundle itself; it must never be
                    # built under the shared %TEMP%/tmp. Use the same verified
                    # private directory the policy bytes use: LOCALAPPDATA with a
                    # protected user+SYSTEM DACL on Windows (never inheriting
                    # %TEMP%'s ACL), a 0o700 per-uid root on POSIX.
                    import build_native_launcher as builder

                    staging_root = _private_policy_directory()
                    staging = staging_root / bundle.name
                    build_kwargs["output"] = staging
                build_exit = int(build_fn(tools, **build_kwargs))
                if staging is not None and not staging.is_dir():
                    raise RenewalRefused(
                        "build_failed", detail="build_output_missing"
                    )
            except Exception as error:
                duration = clock() - started
                if _is_bundle_in_use(error):
                    _note_failure(manifest_before, clock())
                    audit_fn(
                        _audit_event(
                            "refused",
                            reason="bundle_in_use",
                            detail=str(error)[:512],
                            verdict=verdict,
                            manifest_before=manifest_before,
                            registry_before=registry_before,
                            duration_s=duration,
                        )
                    )
                    raise RenewalRefused(
                        "bundle_in_use",  # type: ignore[arg-type]
                        drifted=drifted,
                        detail=str(error)[:512],
                        policy=published_policy,
                    ) from error
                if isinstance(error, RenewalRefused):
                    _note_failure(manifest_before, clock())
                    audit_fn(
                        _audit_event(
                            "failed",
                            reason=error.reason,
                            detail=error.detail,
                            verdict=verdict,
                            manifest_before=manifest_before,
                            registry_before=registry_before,
                            duration_s=duration,
                        )
                    )
                    if error.policy is None and include_policy:
                        # The build named a token, not the compared policy: the
                        # operator still gets the document the parent checked -- but
                        # only an operator asked for it (1213 r3).
                        error.policy = policy_report
                    raise
                _note_failure(manifest_before, clock())
                audit_fn(
                    _audit_event(
                        "failed",
                        reason="build_failed",
                        detail=type(error).__name__,
                        verdict=verdict,
                        manifest_before=manifest_before,
                        registry_before=registry_before,
                        duration_s=duration,
                    )
                )
                raise RenewalRefused(
                    "build_failed",  # type: ignore[arg-type]
                    drifted=drifted,
                    detail=type(error).__name__,
                    policy=published_policy,
                ) from error

            candidate = staging if staging is not None else bundle
            verify_reason, approved_manifest_sha = _verify_published_closure(
                candidate,
                _approved_digests(manifest, drifted),
                manifest_sha256=manifest_before,
                drifted=drifted,
                journal=current_journal(),
                signer=probe_signer,
                policy_documents=_approved_policy_documents(policy_report),
            )
            if verify_reason is not None or approved_manifest_sha is None:
                verify_reason = verify_reason or "build_sealed_unapproved_externals"
                # The candidate is not the approved closure: a byte or a signer
                # that moved in between aborts here, before anything is
                # published and before the replace refreshes the journal. The
                # staging tree is discarded; registry and active bundle are
                # untouched.
                audit_fn(
                    _audit_event(
                        "incomplete",
                        reason=verify_reason,
                        phase="verify",
                        detail="the published closure is not the approved one",
                        verdict=verdict,
                        manifest_before=manifest_before,
                        registry_before=registry_before,
                        duration_s=clock() - started,
                        build_exit=build_exit,
                    )
                )
                raise RenewalIncomplete(
                    verify_reason,
                    phase="verify",
                    before=registry_before,
                    after=registry_before,
                    drifted=drifted,  # type: ignore[arg-type]
                )
            approved_sha = str(approved_manifest_sha).upper()

            if staging is not None:
                # The candidate passed verify: publish it into the active path,
                # keeping the previous bundle in .previous until the registry
                # CAS commits (P0-B). The builder already verified the candidate
                # it produced and the fingerprint below proves the copy is the
                # same artifact; verify_copy=False only skips re-running
                # verify_bundle on the copy.
                try:
                    fingerprint = builder._artifact_fingerprint(candidate)
                    if (
                        str(fingerprint.get("manifest_sha256", "")).upper()
                        != approved_sha
                    ):
                        # P1-B (ronda 3): the staged candidate changed between
                        # the verify above and this fingerprint. Publishing it
                        # would displace the good active bundle and leave an
                        # unapproved tree at the active path. Abort before
                        # _publish_bundle: no .previous is created or moved.
                        audit_fn(
                            _audit_event(
                                "incomplete",
                                reason="launcher_manifest_sha_mismatch",
                                phase="verify",
                                detail="the staged candidate changed after verification",
                                verdict=verdict,
                                manifest_before=manifest_before,
                                registry_before=registry_before,
                                duration_s=clock() - started,
                                build_exit=build_exit,
                            )
                        )
                        raise RenewalIncomplete(
                            "launcher_manifest_sha_mismatch",
                            phase="verify",
                            before=registry_before,
                            after=registry_before,
                            drifted=drifted,  # type: ignore[arg-type]
                        )
                    published_previous = builder._publish_bundle(
                        candidate,
                        bundle,
                        fingerprint,
                        keep_previous=True,
                        verify_copy=False,
                    )
                except RenewalIncomplete:
                    raise
                except Exception as error:
                    if _is_bundle_in_use(error):
                        _note_failure(manifest_before, clock())
                        audit_fn(
                            _audit_event(
                                "refused",
                                reason="bundle_in_use",
                                detail=str(error)[:512],
                                verdict=verdict,
                                manifest_before=manifest_before,
                                registry_before=registry_before,
                                duration_s=clock() - started,
                            )
                        )
                        raise RenewalRefused(
                            "bundle_in_use",  # type: ignore[arg-type]
                            drifted=drifted,
                            detail=str(error)[:512],
                            policy=published_policy,
                        ) from error
                    token = type(error).__name__
                    _note_failure(manifest_before, clock())
                    audit_fn(
                        _audit_event(
                            "failed",
                            reason="build_failed",
                            detail=token,
                            verdict=verdict,
                            manifest_before=manifest_before,
                            registry_before=registry_before,
                            duration_s=clock() - started,
                            build_exit=build_exit,
                        )
                    )
                    raise RenewalRefused(
                        "build_failed",  # type: ignore[arg-type]
                        drifted=drifted,
                        detail=token,
                        policy=published_policy,
                    ) from error

            def registry_sha_now() -> str | None:
                try:
                    raw, _identity = _updater._read_pinned(registry)
                except Exception:
                    return None
                return _updater._sha256(raw)

            def registry_names_active() -> bool:
                """Whether the registry row already names the candidate at the active path.

                The whole-file hash cannot answer this: another row of
                approved-launchers.json may have changed while this renewal held
                the lock and before the replace applied the dayz-test-v1 row.
                The row naming the active tree is not enough either (ronda 3):
                another writer can replace the active bundle with tree B and
                write a row naming B; the active manifest sha must still be the
                approved one or the failure token must not be masked as an
                applied row.
                """
                row = _registry_row(registry)
                if row is None or not _row_names_tree(row, bundle, with_root=True):
                    return False
                try:
                    active_sha = _read_manifest(bundle)[1].upper()
                except Exception:
                    return False
                return active_sha == approved_sha

            def restore_previous_if_registry_unchanged() -> bool:
                """Put the old bundle back only while the registry still names it.

                The registry row read under the lock decides, not the active tree
                alone and not the whole-file hash: if the replace applied the new
                row before failing, the registry points at the candidate's root
                and restoring the previous bundle would leave
                launcher_root_identity_drift at the next start; if another row
                changed while dayz-test-v1 still names the previous bundle, that
                bundle is the one the next start expects and must go back.
                """
                nonlocal published_previous
                if published_previous is None or builder is None:
                    return False
                row = _registry_row(registry)
                if row is None or _row_names_tree(row, bundle, with_root=True):
                    return False
                if not _row_names_tree(row, published_previous, with_root=False):
                    return False
                try:
                    observed = _read_manifest(bundle)[1].upper()
                except Exception:
                    return False
                if observed != approved_sha:
                    # Another publish won the active path; do not overwrite it.
                    return False
                previous = published_previous
                try:
                    builder.restore_previous_bundle(previous, bundle)
                except Exception:
                    return False
                published_previous = None
                return True

            def discard_kept_previous() -> None:
                """The registry names the active candidate: the old tree is done."""
                nonlocal published_previous
                if published_previous is None or builder is None:
                    return
                try:
                    builder.discard_previous_bundle(published_previous)
                except Exception:
                    # The commit is done; a previous tree that cannot be
                    # removed yet is cleaned by the next publish.
                    pass
                published_previous = None

            def do_replace(expected_sha: str) -> str:
                kwargs: dict[str, Any] = {
                    "registry_path": registry,
                    "receipts_path": receipts,
                    "bundle": bundle,
                    "expected_sha256": expected_sha,
                }
                if _accepts_keyword(replace_fn, "expected_manifest_sha256"):
                    kwargs["expected_manifest_sha256"] = approved_sha
                return str(replace_fn(**kwargs))

            try:
                registry_after = do_replace(registry_before)
            except Exception as error:
                token = _error_token(error)
                if token != "launcher_registry_cas_mismatch":
                    registry_now = registry_sha_now()
                    registry_applied = registry_names_active()
                    restored = False
                    if registry_applied:
                        # The row already names the candidate: keep it active.
                        discard_kept_previous()
                    else:
                        restored = restore_previous_if_registry_unchanged()
                    audit_fn(
                        _audit_event(
                            "incomplete",
                            reason=token,
                            detail=str(error)[:512],
                            phase="replace",
                            verdict=verdict,
                            manifest_before=manifest_before,
                            registry_before=registry_before,
                            duration_s=clock() - started,
                            build_exit=build_exit,
                        )
                    )
                    raise RenewalIncomplete(
                        token,
                        phase="replace",
                        before=registry_before,
                        after=registry_now,
                        drifted=drifted,  # type: ignore[arg-type]
                        restored=restored,
                        registry_applied=registry_applied,
                    ) from error
                try:
                    retry_raw, _retry_identity = _updater._read_pinned(registry)
                except Exception as read_error:  # pragma: no cover - unreadable
                    # Nothing known about the row: restoring could break a
                    # registry that already moved, so leave the bundle alone.
                    raise RenewalIncomplete(
                        "launcher_registry_cas_mismatch",
                        phase="cas",
                        before=registry_before,
                        after=None,
                        drifted=drifted,  # type: ignore[arg-type]
                    ) from read_error
                retry_sha = _updater._sha256(retry_raw)
                try:
                    registry_after = do_replace(retry_sha)
                except Exception as second:
                    # The audit already records the real token; the raised
                    # reason must match it instead of masking every retry as
                    # launcher_registry_cas_mismatch.
                    second_token = _error_token(second)
                    registry_now = registry_sha_now()
                    registry_applied = registry_names_active()
                    restored = False
                    if registry_applied:
                        discard_kept_previous()
                    else:
                        restored = restore_previous_if_registry_unchanged()
                    registry_after = (
                        registry_now if registry_now is not None else retry_sha
                    )
                    # No cooldown: this state (new bundle, old registry row) is the
                    # one that needs a human *now*, not a two-minute hold-off.
                    audit_fn(
                        _audit_event(
                            "incomplete",
                            reason=second_token,
                            phase="cas",
                            detail="second replace failed",
                            verdict=verdict,
                            manifest_before=manifest_before,
                            registry_before=registry_before,
                            registry_after=registry_after,
                            duration_s=clock() - started,
                            build_exit=build_exit,
                        )
                    )
                    raise RenewalIncomplete(
                        second_token,
                        phase="cas",
                        before=registry_before,
                        after=registry_after,
                        drifted=drifted,  # type: ignore[arg-type]
                        restored=restored,
                        registry_applied=registry_applied,
                    ) from second

            discard_kept_previous()

            manifest_after = _read_manifest(bundle)[1]
            duration = clock() - started
            _note_success(manifest_before)
            audit_fn(
                _audit_event(
                    "renewed",
                    verdict=verdict,
                    manifest_before=manifest_before,
                    manifest_after=manifest_after,
                    registry_before=registry_before,
                    registry_after=registry_after,
                    duration_s=duration,
                    build_exit=build_exit,
                )
            )
            return with_policy(
                {
                    "status": "renewed",
                    "reason": None,
                    "manifest_sha256_before": manifest_before,
                    "manifest_sha256_after": manifest_after,
                    "registry_sha256_before": registry_before,
                    "registry_sha256_after": registry_after,
                    "drifted_count": int(verdict["drifted_count"]),
                    "drifted": [str(item["rel"]) for item in drifted],  # type: ignore[index]
                    "duration_s": duration,
                    "build": "offline+reproducible",
                }
            )
        finally:
            if staging_root is not None:
                _discard_private_directory(staging_root)
