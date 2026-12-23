"""CAS install and one-link rollback for the canonical launcher registry."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence

from dayz_mcp import launcher_registry
from dayz_mcp.native_bundle import load_verified_bundle
from dayz_mcp.registry_lock import (
    _CANONICAL_LOCK,
    acquire_registry_lock_with_retry,
)

if os.name == "nt":
    from ctypes import wintypes


_CANONICAL_REGISTRY = Path(__file__).resolve().parents[1] / "approved-launchers.json"
_CANONICAL_BUNDLE = (
    Path(__file__).resolve().parents[1] / "native-launchers" / "dayz-test-v1"
)
_CANONICAL_RECEIPTS = (
    Path(__file__).resolve().parents[1] / "approved-launchers.receipts"
)
_CANONICAL_BASELINE = (
    Path(__file__).resolve().parents[1] / "approved-launchers.baseline.json"
)
_BASELINE_SHA256 = "330B04E8D7AB06E7EE850326C1CAE180F119ED21486745DC0EC9BAAE203C653B"
_REPLACEFILE_WRITE_THROUGH = 0x00000001
_HEX = frozenset("0123456789ABCDEF")

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.ReplaceFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    )
    _kernel32.ReplaceFileW.restype = wintypes.BOOL


def _invalid(code: str) -> None:
    raise RuntimeError(code)


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest().upper()


def _valid_sha(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in _HEX for character in value)
    )


def _canonical(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _identity(info: os.stat_result) -> dict[str, object]:
    return launcher_registry._identity_from_stat(info).to_payload()


def _read_pinned(path: Path) -> tuple[bytes, dict[str, object]]:
    launcher_registry._reject_path_name_surrogates(
        path, error_code="invalid_launcher_registry"
    )
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        lexical = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or int(before.st_nlink) != 1
            or _identity(before) != _identity(lexical)
        ):
            _invalid("invalid_launcher_registry")
        raw = stream.read(1_048_577)
        after = os.fstat(stream.fileno())
        if len(raw) > 1_048_576 or _identity(before) != _identity(after):
            _invalid("launcher_registry_identity_drift")
    try:
        launcher_registry._parse_launcher_registry(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise RuntimeError("invalid_launcher_registry") from error
    return raw, _identity(before)


def _write_create_only(path: Path, raw: bytes) -> dict[str, object]:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_BINARY, 0o600)
    try:
        offset = 0
        while offset < len(raw):
            written = os.write(descriptor, raw[offset:])
            if written <= 0:
                _invalid("launcher_registry_write_failed")
            offset += written
        os.fsync(descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or int(info.st_nlink) != 1:
            _invalid("launcher_registry_write_failed")
        return _identity(info)
    finally:
        os.close(descriptor)


def _replace(target: Path, replacement: Path) -> None:
    if os.name != "nt" or not _kernel32.ReplaceFileW(
        str(target),
        str(replacement),
        None,
        _REPLACEFILE_WRITE_THROUGH,
        None,
        None,
    ):
        code = ctypes.get_last_error() if os.name == "nt" else 0
        raise OSError(code, "launcher_registry_replace_failed")


def _receipt_bytes(value: dict[str, object]) -> bytes:
    return _canonical(value)


def _read_receipt(path: Path) -> bytes:
    launcher_registry._reject_path_name_surrogates(
        path, error_code="invalid_launcher_registry_receipt"
    )
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            lexical = os.stat(path, follow_symlinks=False)
            raw = stream.read(65_537)
            after = os.fstat(stream.fileno())
    except OSError as error:
        raise RuntimeError("invalid_launcher_registry_receipt") from error
    if (
        len(raw) > 65_536
        or not stat.S_ISREG(before.st_mode)
        or int(before.st_nlink) != 1
        or _identity(before) != _identity(lexical)
        or _identity(before) != _identity(after)
    ):
        _invalid("invalid_launcher_registry_receipt")
    return raw


def _bootstrap_registry(*, registry_path: Path, baseline_path: Path) -> str:
    # Create-only seed of the live registry from the shipped empty baseline.
    # A clone has no approved-launchers.json and every transition needs one to
    # CAS against, so this is the documented first step after building the
    # bundle. It never touches an existing registry: resetting one stays an
    # explicit human decision.
    try:
        raw = baseline_path.read_bytes()
    except OSError as error:
        raise RuntimeError("launcher_registry_baseline_missing") from error
    if _sha256(raw) != _BASELINE_SHA256:
        _invalid("launcher_registry_baseline_drift")
    try:
        launcher_registry._parse_launcher_registry(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise RuntimeError("launcher_registry_baseline_invalid") from error
    if registry_path.exists():
        _invalid("launcher_registry_already_bootstrapped")
    _write_create_only(registry_path, raw)
    installed, _installed_identity = _read_pinned(registry_path)
    if installed != raw:
        _invalid("launcher_registry_bootstrap_verification_failed")
    return _sha256(raw)


def bootstrap_registry() -> str:
    return _bootstrap_registry(
        registry_path=_CANONICAL_REGISTRY,
        baseline_path=_CANONICAL_BASELINE,
    )


class _PinnedEntry(dict):
    """A validated registry entry whose verification stays open until commit.

    ``_validated_entry`` reads the bundle through open handles; holding those
    handles until the registry ReplaceFileW is done is what keeps the verified
    bundle from being swapped under the commit (P0-A). ``close`` is called in a
    ``finally`` by every transition, and a plain dict (a test seam) has no
    handles to release.
    """

    def __init__(
        self,
        value: dict[str, object],
        opened: Any,
        verified: Any,
    ) -> None:
        super().__init__(value)
        self._opened = opened
        self._verified = verified
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._verified.close()
        finally:
            self._opened.close()

    def publish_signer_baseline(self) -> bool:
        """Publish the candidate's signer baseline once its row is applied."""
        method = getattr(self._verified, "publish_signer_baseline", None)
        if not callable(method):
            return False
        try:
            return bool(method())
        except Exception:
            return False


def _validated_entry(
    bundle: Path, *, expected_manifest_sha256: str | None = None
) -> dict[str, object]:
    if expected_manifest_sha256 is not None and not _valid_sha(
        expected_manifest_sha256
    ):
        _invalid("invalid_launcher_registry_update")
    entry = launcher_registry._create_registry_entry_for_test(
        "dayz-test-v1", bundle, "dayz-test-launcher.exe"
    )
    opened = launcher_registry._open_registry_entry_for_test(entry)
    try:
        opened.validate_native_pe()
        # Defer the signer-baseline write until the registry row is committed:
        # a candidate that loses the CAS must not overwrite the baseline of the
        # previous bundle that a failed renewal restores.
        verified = load_verified_bundle(opened, record_signers=False)
    except BaseException:
        opened.close()
        raise
    if expected_manifest_sha256 is not None:
        observed = getattr(verified, "manifest_sha256", None)
        if not isinstance(observed, str) or observed.upper() != (
            expected_manifest_sha256.upper()
        ):
            verified.close()
            opened.close()
            raise ValueError("launcher_manifest_sha_mismatch")
    return _PinnedEntry(entry, opened, verified)


def _close_entry(entry: object) -> None:
    close = getattr(entry, "close", None)
    if callable(close):
        close()


def _publish_entry_baseline(entry: object) -> None:
    """Best effort: record the validated manifest's signer baseline.

    Called only after the registry ReplaceFileW was read back and matched the
    target bytes, so the journal row names the manifest the registry now
    points at. Plain dict test seams have no handles and no baseline to write.
    """
    publish = getattr(entry, "publish_signer_baseline", None)
    if callable(publish):
        try:
            publish()
        except Exception:
            pass


def _install_transition(
    *,
    registry_path: Path,
    lock_path: Path,
    receipts_path: Path,
    bundle: Path,
    expected_sha256: str,
    fail_at: str | None = None,
) -> str:
    if not _valid_sha(expected_sha256) or fail_at not in {
        None,
        "before_replace",
        "after_replace",
    }:
        _invalid("invalid_launcher_registry_update")
    entry = _validated_entry(bundle)
    try:
        with acquire_registry_lock_with_retry(exclusive=True, path=lock_path):
            current_raw, current_identity = _read_pinned(registry_path)
            current_sha = _sha256(current_raw)
            _recover_prepared(receipts_path, current_sha, current_identity)
            if current_sha != expected_sha256:
                _invalid("launcher_registry_cas_mismatch")
            current_entries = launcher_registry._parse_launcher_registry(
                current_raw.decode("utf-8")
            )
            retained = [
                item for item in current_entries if item["id"] != "dayz-test-v1"
            ]
            if len(retained) != len(current_entries):
                _invalid("launcher_registry_version_already_installed")
            target_payload = {"format_version": 1, "launchers": [*retained, entry]}
            launcher_registry._validate_launcher_registry_payload(target_payload)
            target_raw = _canonical(target_payload)
            target_sha = _sha256(target_raw)
            if target_sha == current_sha:
                _invalid("launcher_registry_version_already_installed")

            receipts_path.mkdir(parents=True, exist_ok=True)
            launcher_registry._reject_path_name_surrogates(
                receipts_path, error_code="invalid_launcher_registry_receipts"
            )
            transaction = receipts_path / str(uuid.uuid4())
            transaction.mkdir()
            backup_path = transaction / "from-registry.json"
            _write_create_only(backup_path, current_raw)
            temporary = registry_path.with_name(
                f".{registry_path.name}.tmp.{uuid.uuid4()}"
            )
            try:
                to_identity = _write_create_only(temporary, target_raw)
                prepared: dict[str, object] = {
                    "format_version": 1,
                    "from_identity": current_identity,
                    "from_sha256": current_sha,
                    "outcome": "prepared",
                    "to_identity": to_identity,
                    "to_sha256": target_sha,
                }
                _write_create_only(
                    transaction / "prepared.json", _receipt_bytes(prepared)
                )
                before_replace_raw, before_replace_identity = _read_pinned(registry_path)
                if (
                    before_replace_raw != current_raw
                    or before_replace_identity != current_identity
                ):
                    _invalid("launcher_registry_cas_mismatch")
                if fail_at == "before_replace":
                    _invalid("launcher_registry_injected_failure")
                _replace(registry_path, temporary)
                installed_raw, installed_identity = _read_pinned(registry_path)
                if (
                    installed_raw != target_raw
                    or _sha256(installed_raw) != target_sha
                    or installed_identity != to_identity
                ):
                    _invalid("launcher_registry_install_verification_failed")
                _publish_entry_baseline(entry)
                if fail_at == "after_replace":
                    _invalid("launcher_registry_injected_failure")
                committed = {
                    **prepared,
                    "outcome": "committed",
                    "prepared_sha256": _sha256(_receipt_bytes(prepared)),
                }
                _write_create_only(
                    transaction / "committed.json", _receipt_bytes(committed)
                )
                return target_sha
            finally:
                temporary.unlink(missing_ok=True)
    finally:
        _close_entry(entry)


def install_dayz_test_v1(*, expected_sha256: str) -> str:
    return _install_transition(
        registry_path=_CANONICAL_REGISTRY,
        lock_path=_CANONICAL_LOCK,
        receipts_path=_CANONICAL_RECEIPTS,
        bundle=_CANONICAL_BUNDLE,
        expected_sha256=expected_sha256,
    )


def _replace_transition_locked(
    *,
    registry_path: Path,
    receipts_path: Path,
    bundle: Path,
    expected_sha256: str,
    fail_at: str | None = None,
    expected_manifest_sha256: str | None = None,
) -> str:
    """CAS, receipts and ReplaceFileW for an already-held exclusive lock.

    Renovation builds the new bundle while holding the registry lock, so it
    cannot go through ``_replace_transition`` (which takes that lock itself,
    and the shared lock a producer holds is what a new run would need). This is
    the same body, unchanged: same validation of the bundle, same CAS, same
    receipt chain, same single ReplaceFileW, same recovery of a prepared
    receipt.

    ``expected_manifest_sha256`` pins the candidate the caller approved: the
    bundle is reopened and its manifest sha compared with this value, and the
    verified bundle stays open (so Windows refuses to swap it) until the
    ReplaceFileW and its receipt are done (P0-A). Without it the transition is
    the manual ``replace-dayz-test-v1`` path, which validates whatever valid
    bundle is at the path.
    """
    if not _valid_sha(expected_sha256) or fail_at not in {
        None,
        "before_apply",
        "after_apply",
    }:
        _invalid("invalid_launcher_registry_update")
    entry = _validated_entry(
        bundle, expected_manifest_sha256=expected_manifest_sha256
    )
    try:
        return _replace_transition_locked_body(
            registry_path=registry_path,
            receipts_path=receipts_path,
            entry=entry,
            expected_sha256=expected_sha256,
            fail_at=fail_at,
        )
    finally:
        _close_entry(entry)


def _replace_transition_locked_body(
    *,
    registry_path: Path,
    receipts_path: Path,
    entry: dict[str, object],
    expected_sha256: str,
    fail_at: str | None,
) -> str:
    current_raw, current_identity = _read_pinned(registry_path)
    current_sha = _sha256(current_raw)
    _recover_prepared(receipts_path, current_sha, current_identity)
    if current_sha != expected_sha256:
        _invalid("launcher_registry_cas_mismatch")
    current_entries = launcher_registry._parse_launcher_registry(
        current_raw.decode("utf-8")
    )
    retained = [item for item in current_entries if item["id"] != "dayz-test-v1"]
    if len(retained) == len(current_entries):
        _invalid("launcher_registry_version_not_installed")
    target_payload = {"format_version": 1, "launchers": [*retained, entry]}
    launcher_registry._validate_launcher_registry_payload(target_payload)
    target_raw = _canonical(target_payload)
    target_sha = _sha256(target_raw)
    if target_sha == current_sha:
        _invalid("launcher_registry_replace_unchanged")

    receipts_path.mkdir(parents=True, exist_ok=True)
    launcher_registry._reject_path_name_surrogates(
        receipts_path, error_code="invalid_launcher_registry_receipts"
    )
    transaction = receipts_path / str(uuid.uuid4())
    transaction.mkdir()
    backup_path = transaction / "from-registry.json"
    _write_create_only(backup_path, current_raw)
    temporary = registry_path.with_name(
        f".{registry_path.name}.tmp.{uuid.uuid4()}"
    )
    try:
        to_identity = _write_create_only(temporary, target_raw)
        prepared: dict[str, object] = {
            "format_version": 1,
            "from_identity": current_identity,
            "from_sha256": current_sha,
            "outcome": "prepared",
            "to_identity": to_identity,
            "to_sha256": target_sha,
        }
        _write_create_only(transaction / "prepared.json", _receipt_bytes(prepared))
        before_replace_raw, before_replace_identity = _read_pinned(registry_path)
        if (
            before_replace_raw != current_raw
            or before_replace_identity != current_identity
        ):
            _invalid("launcher_registry_cas_mismatch")
        if fail_at == "before_apply":
            _invalid("launcher_registry_injected_failure")
        _replace(registry_path, temporary)
        installed_raw, installed_identity = _read_pinned(registry_path)
        if (
            installed_raw != target_raw
            or _sha256(installed_raw) != target_sha
            or installed_identity != to_identity
        ):
            _invalid("launcher_registry_install_verification_failed")
        # The row is applied and verified: this manifest is now the one the
        # registry names, so its signer baseline is published here and not at
        # validation time (a failed replace leaves the old baseline intact).
        _publish_entry_baseline(entry)
        if fail_at == "after_apply":
            _invalid("launcher_registry_injected_failure")
        committed: dict[str, object] = {
            **prepared,
            "outcome": "committed",
            "prepared_sha256": _sha256(_receipt_bytes(prepared)),
        }
        _write_create_only(transaction / "committed.json", _receipt_bytes(committed))
        return target_sha
    finally:
        temporary.unlink(missing_ok=True)


def _replace_transition(
    *,
    registry_path: Path,
    lock_path: Path,
    receipts_path: Path,
    bundle: Path,
    expected_sha256: str,
    fail_at: str | None = None,
    expected_manifest_sha256: str | None = None,
) -> str:
    # In-place replacement of an already-installed dayz-test-v1 entry. Same CAS,
    # exclusive lock, receipt, and _recover_prepared contract as install, but the
    # target payload always keeps a launcher: the old row is swapped for the new
    # one in a single ReplaceFileW, so the registry never passes through empty.
    if not _valid_sha(expected_sha256) or fail_at not in {
        None,
        "before_apply",
        "after_apply",
    }:
        _invalid("invalid_launcher_registry_update")
    with acquire_registry_lock_with_retry(exclusive=True, path=lock_path):
        return _replace_transition_locked(
            registry_path=registry_path,
            receipts_path=receipts_path,
            bundle=bundle,
            expected_sha256=expected_sha256,
            fail_at=fail_at,
            expected_manifest_sha256=expected_manifest_sha256,
        )


def replace_dayz_test_v1(*, expected_sha256: str) -> str:
    return _replace_transition(
        registry_path=_CANONICAL_REGISTRY,
        lock_path=_CANONICAL_LOCK,
        receipts_path=_CANONICAL_RECEIPTS,
        bundle=_CANONICAL_BUNDLE,
        expected_sha256=expected_sha256,
    )


def describe_registry_provenance(
    *,
    registry_path: Path | None = None,
    lock_path: Path | None = None,
    receipts_path: Path | None = None,
) -> dict[str, object]:
    """Report whether the live registry bytes came from a RECORDED transition.

    The supported flow only ever moves the registry through
    _install_transition / _replace_transition / _rollback_transition, and each
    leaves a receipt. Anything
    that rewrites the file in place -- an editor, an ad-hoc script, a second session
    -- leaves content that no receipt describes. The damage stays invisible until
    the next rollback-last dies with launcher_registry_rollback_predecessor_unknown,
    far from the cause and with the registry stuck: install then also refuses with
    launcher_registry_version_already_installed. This answers the same question up
    front, cheaply.

    Strictly READ-ONLY, unlike _rollback_transition: it never promotes a prepared
    receipt (_recover_prepared writes committed.json), so a diagnostic can never
    mutate the chain it is inspecting. The shared lock only prevents reading
    mid-transition, which would report a break that is not there.

    The match predicate mirrors _rollback_transition (sha AND NTFS identity, and
    the transaction not already rolled back) so the report cannot drift from the
    operation it predicts.

    States:
    - "anchored"   an install landed exactly this content; rollback-last will work.
    - "rolled_back" this is the predecessor a rollback restored; legitimate. Matched
      by content alone, for the ReplaceFileW reason noted at the predicate.
    - "pristine"   no transition was ever recorded here (e.g. a fresh clone).
    - "unanchored" content nobody recorded -- the bug.
    - "ambiguous"  several receipts claim it; rollback-last refuses this too.
    - "stalled"    leftover orphaned prepared.json whose sha overlaps the live
      file, but the live identity is already explained (a later committed or
      rolled-back receipt, or a prepared that recovery would promote). The next
      install/replace/rollback proceeds. recoverable is True.
    - "blocked"    overlapping orphan AND nothing valid explains the live file.
      The next transition dies with identity_drift. recoverable is False.
    """
    if registry_path is None:
        registry_path = _CANONICAL_REGISTRY
    if lock_path is None:
        lock_path = _CANONICAL_LOCK
    if receipts_path is None:
        receipts_path = _CANONICAL_RECEIPTS
    with acquire_registry_lock_with_retry(exclusive=False, path=lock_path):
        current_raw, current_identity = _read_pinned(registry_path)
        current_sha = _sha256(current_raw)
        anchors = 0
        restored = 0
        transactions = 0
        blocker = None
        repair = None
        recoverable = None
        if receipts_path.is_dir():
            transactions = len(list(receipts_path.glob("*/prepared.json")))
            for committed_path in sorted(receipts_path.glob("*/committed.json")):
                committed = _load_committed(committed_path)
                undone = (committed_path.parent / "rolled-back.json").exists()
                if (
                    not undone
                    and committed["to_sha256"] == current_sha
                    and committed["to_identity"] == current_identity
                ):
                    anchors += 1
                elif undone and committed["from_sha256"] == current_sha:
                    # Content only, deliberately. ReplaceFileW hands the registry a
                    # NEW file id on every transition (measured: install and rollback
                    # each produced a different id), so a restored registry can never
                    # carry the `from_identity` the receipt recorded. Requiring it
                    # would report every correct rollback as a broken chain.
                    restored += 1
            blocker = _orphaned_prepared_identity_conflict(
                receipts_path, current_sha, current_identity
            )
            explained = _receipt_explains_live(
                receipts_path, current_sha, current_identity
            )
            if blocker is None:
                repair = None
                recoverable = None
            else:
                recoverable = explained
                repair = _stalled_repair(blocker, recoverable)
    if blocker is not None:
        status = "stalled" if recoverable else "blocked"
    elif anchors == 1:
        status = "anchored"
    elif anchors > 1:
        status = "ambiguous"
    elif restored:
        status = "rolled_back"
    elif transactions == 0:
        status = "pristine"
    else:
        status = "unanchored"
    return {
        "anchors": anchors,
        "blocking_receipt": None if blocker is None else str(blocker),
        "recoverable": recoverable,
        "repair": repair,
        "restored_anchors": restored,
        "sha256": current_sha,
        "status": status,
        "transactions": transactions,
    }


def _load_committed(path: Path) -> dict[str, object]:
    try:
        raw = _read_receipt(path)
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise RuntimeError("invalid_launcher_registry_receipt") from error
    if (
        type(value) is not dict
        or set(value) != {
            "format_version",
            "from_identity",
            "from_sha256",
            "outcome",
            "prepared_sha256",
            "to_identity",
            "to_sha256",
        }
        or value.get("format_version") != 1
        or value.get("outcome") != "committed"
        or not _valid_sha(value.get("from_sha256"))
        or not _valid_sha(value.get("to_sha256"))
        or not _valid_sha(value.get("prepared_sha256"))
        or raw != _canonical(value)
    ):
        _invalid("invalid_launcher_registry_receipt")
    prepared, prepared_raw = _load_prepared(path.parent / "prepared.json")
    if (
        _sha256(prepared_raw) != value["prepared_sha256"]
        or any(
            prepared[key] != value[key]
            for key in (
                "format_version",
                "from_identity",
                "from_sha256",
                "to_identity",
                "to_sha256",
            )
        )
    ):
        _invalid("invalid_launcher_registry_receipt")
    return value


def _load_rolled_back(path: Path) -> dict[str, object]:
    try:
        raw = _read_receipt(path)
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise RuntimeError("invalid_launcher_registry_receipt") from error
    if (
        type(value) is not dict
        or set(value) != {
            "format_version",
            "from_sha256",
            "outcome",
            "to_identity",
            "to_sha256",
        }
        or value.get("format_version") != 1
        or value.get("outcome") != "rolled_back"
        or not _valid_sha(value.get("from_sha256"))
        or not _valid_sha(value.get("to_sha256"))
        or raw != _canonical(value)
    ):
        _invalid("invalid_launcher_registry_receipt")
    committed = _load_committed(path.parent / "committed.json")
    if (
        value["from_sha256"] != committed["to_sha256"]
        or value["to_sha256"] != committed["from_sha256"]
    ):
        _invalid("invalid_launcher_registry_receipt")
    return value


def _load_prepared(path: Path) -> tuple[dict[str, object], bytes]:
    try:
        raw = _read_receipt(path)
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise RuntimeError("invalid_launcher_registry_receipt") from error
    if (
        type(value) is not dict
        or set(value) != {
            "format_version",
            "from_identity",
            "from_sha256",
            "outcome",
            "to_identity",
            "to_sha256",
        }
        or value.get("format_version") != 1
        or value.get("outcome") != "prepared"
        or not _valid_sha(value.get("from_sha256"))
        or not _valid_sha(value.get("to_sha256"))
        or raw != _canonical(value)
    ):
        _invalid("invalid_launcher_registry_receipt")
    return value, raw


def _receipt_explains_live(
    receipts_path: Path,
    current_sha: str,
    current_identity: dict[str, object],
) -> bool:
    if not receipts_path.is_dir():
        return False
    explained = False
    for prepared_path in receipts_path.glob("*/prepared.json"):
        if (prepared_path.parent / "committed.json").exists():
            continue
        prepared, _prepared_raw = _load_prepared(prepared_path)
        if (
            prepared["to_sha256"] == current_sha
            and prepared["to_identity"] == current_identity
        ):
            explained = True
    for committed_path in receipts_path.glob("*/committed.json"):
        committed = _load_committed(committed_path)
        rolled_back_path = committed_path.parent / "rolled-back.json"
        if rolled_back_path.exists():
            rolled_back = _load_rolled_back(rolled_back_path)
            if (
                rolled_back["to_sha256"] == current_sha
                and rolled_back["to_identity"] == current_identity
            ):
                explained = True
            continue
        if (
            committed["to_sha256"] == current_sha
            and committed["to_identity"] == current_identity
        ):
            explained = True
    return explained


def _orphaned_prepared_identity_conflict(
    receipts_path: Path,
    current_sha: str,
    current_identity: dict[str, object],
) -> Path | None:
    if not receipts_path.is_dir():
        return None
    for prepared_path in sorted(receipts_path.glob("*/prepared.json")):
        if (prepared_path.parent / "committed.json").exists():
            continue
        prepared, _prepared_raw = _load_prepared(prepared_path)
        if (
            prepared["to_sha256"] == current_sha
            and prepared["to_identity"] == current_identity
        ):
            continue
        if (
            prepared["from_sha256"] == current_sha
            and prepared["from_identity"] == current_identity
        ):
            continue
        if current_sha in {prepared["from_sha256"], prepared["to_sha256"]}:
            return prepared_path
    return None


def _stalled_repair(blocker: Path, recoverable: bool) -> str:
    if recoverable:
        return (
            f"{blocker} is an orphaned prepared.json whose to_identity never "
            "landed (aborted before ReplaceFileW). A later committed or "
            "rolled-back receipt, or a prepared that recovery would promote, "
            "already explains the live file; the next install/replace/rollback "
            "skips this receipt."
        )
    return (
        f"{blocker} overlaps the live sha256 but the NTFS identity does not "
        "match, and no committed, rolled-back, or promotable prepared receipt "
        "explains the live file. The registry was rewritten outside a recorded "
        "transition; restore the recorded bytes. Do not delete the receipt to "
        "silence this."
    )


def _recover_prepared(
    receipts_path: Path,
    current_sha: str,
    current_identity: dict[str, object],
) -> None:
    if not receipts_path.is_dir():
        return
    prepared_paths = list(receipts_path.glob("*/prepared.json"))
    for prepared_path in prepared_paths:
        committed_path = prepared_path.parent / "committed.json"
        if committed_path.exists():
            continue
        prepared, prepared_raw = _load_prepared(prepared_path)
        if (
            prepared["to_sha256"] == current_sha
            and prepared["to_identity"] == current_identity
        ):
            committed = {
                **prepared,
                "outcome": "committed",
                "prepared_sha256": _sha256(prepared_raw),
            }
            _write_create_only(committed_path, _receipt_bytes(committed))
    for prepared_path in prepared_paths:
        committed_path = prepared_path.parent / "committed.json"
        if committed_path.exists():
            continue
        prepared, _prepared_raw = _load_prepared(prepared_path)
        if (
            prepared["from_sha256"] == current_sha
            and prepared["from_identity"] == current_identity
        ):
            continue
        if current_sha in {prepared["from_sha256"], prepared["to_sha256"]}:
            # Promote every matching prepared first. Only then is an overlapping
            # orphan drift: skipped when a committed/rolled-back/promotable
            # receipt already explains the live file, rejected otherwise.
            if _receipt_explains_live(
                receipts_path, current_sha, current_identity
            ):
                continue
            _invalid("launcher_registry_receipt_identity_drift")


def _rollback_transition(
    *, registry_path: Path, lock_path: Path, receipts_path: Path
) -> str:
    with acquire_registry_lock_with_retry(exclusive=True, path=lock_path):
        current_raw, current_identity = _read_pinned(registry_path)
        current_sha = _sha256(current_raw)
        _recover_prepared(receipts_path, current_sha, current_identity)
        matches: list[tuple[Path, dict[str, object]]] = []
        if receipts_path.is_dir():
            for committed_path in receipts_path.glob("*/committed.json"):
                committed = _load_committed(committed_path)
                if (
                    committed["to_sha256"] == current_sha
                    and committed["to_identity"] == current_identity
                    and not (committed_path.parent / "rolled-back.json").exists()
                ):
                    matches.append((committed_path.parent, committed))
        if len(matches) != 1:
            _invalid("launcher_registry_rollback_predecessor_unknown")
        transaction, committed = matches[0]
        backup = transaction / "from-registry.json"
        from_raw, _backup_identity = _read_pinned(backup)
        if _sha256(from_raw) != committed["from_sha256"]:
            _invalid("launcher_registry_rollback_backup_drift")
        temporary = registry_path.with_name(
            f".{registry_path.name}.rollback.{uuid.uuid4()}"
        )
        restored_identity = _write_create_only(temporary, from_raw)
        before_replace_raw, before_replace_identity = _read_pinned(registry_path)
        if (
            before_replace_raw != current_raw
            or before_replace_identity != current_identity
        ):
            _invalid("launcher_registry_cas_mismatch")
        _replace(registry_path, temporary)
        restored_raw, observed_identity = _read_pinned(registry_path)
        if restored_raw != from_raw or observed_identity != restored_identity:
            _invalid("launcher_registry_rollback_verification_failed")
        rolled_back = {
            "format_version": 1,
            "from_sha256": current_sha,
            "outcome": "rolled_back",
            "to_identity": observed_identity,
            "to_sha256": _sha256(restored_raw),
        }
        _write_create_only(
            transaction / "rolled-back.json", _receipt_bytes(rolled_back)
        )
        return str(committed["from_sha256"])


def rollback_last_registry_transition() -> str:
    return _rollback_transition(
        registry_path=_CANONICAL_REGISTRY,
        lock_path=_CANONICAL_LOCK,
        receipts_path=_CANONICAL_RECEIPTS,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Update the native launcher registry")
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install-dayz-test-v1")
    install.add_argument("--expected-sha256", required=True)
    replace = commands.add_parser("replace-dayz-test-v1")
    replace.add_argument("--expected-sha256", required=True)
    renew = commands.add_parser(
        "renew-native",
        help=(
            "Rebuild and re-seal the bundle after a Steam update that only "
            "changed the signed externals (human path, outside the app)"
        ),
    )
    renew.add_argument("--dry-run", action="store_true")
    renew.add_argument("--json", action="store_true")
    renew.add_argument(
        "--policy",
        default=None,
        help=(
            "Launcher policy document to compare and to seal (default: "
            "DAYZ_MCP_LAUNCHER_POLICY, then the host policy)"
        ),
    )
    renew.add_argument(
        "--reason",
        default="operator renew-native",
        help="Recorded in the audit event",
    )
    commands.add_parser("rollback-last")
    commands.add_parser("bootstrap")
    return parser


def _cas_hash_argument(value: str) -> str:
    # The CAS compares uppercase hex; a hash typed or pasted in lowercase, or
    # with spaces around it, is the same hash (fb-20261103-120327-1a8f).
    # str.strip() also drops Unicode spaces. Only a stripped value that is all
    # ASCII is uppercased: "\ufb00".upper() is "FF", so a ligature would become
    # hex digits nobody typed. A stripped value that still holds a non-ASCII
    # character goes to _valid_sha as it is and is refused there.
    stripped = value.strip()
    return stripped.upper() if stripped.isascii() else stripped


_REGISTRY_CAS_SHA = re.compile(r"[0-9A-Fa-f]{64}")


def verify_rejection_next_step(registry_sha: object) -> str:
    """The one next step after phase=verify rejected the candidate (1214 r10).

    The candidate was never registered, so the registry still names the row it
    held before: the printed recipe rebuilds the bundle and moves that row to
    the rebuilt one with replace-dayz-test-v1 and the registry's own sha256 as
    the CAS value. The CLI and the daemon print this same text, so the sha is
    interpolated here and nowhere else.
    """
    head = (
        "The candidate bundle was rejected after the build and was not "
        "installed: the registry still holds the previous row"
    )
    build = (
        "python build_native_launcher.py --offline --verify-reproducible "
        "in the tools root"
    )
    if (
        not isinstance(registry_sha, str)
        or _REGISTRY_CAS_SHA.fullmatch(registry_sha.strip()) is None
    ):
        return (
            f"{head}. Fix the cause, then rebuild the bundle with {build}, and "
            "read the registry sha256 before running replace-dayz-test-v1."
        )
    sha = registry_sha.strip().upper()
    return (
        f"{head} (sha256 {sha}). Fix the cause, rebuild the bundle with "
        f"{build}, then run replace-dayz-test-v1 --expected-sha256 {sha} to "
        "register the rebuilt bundle. Do not rerun renew-native instead: it "
        "answers already_fresh and leaves launcher_root_identity_drift."
    )


def _renewal_incomplete_next_step(incomplete: object) -> str:
    """What a human does next, by the phase that stopped the renewal."""
    before = getattr(incomplete, "before", None)
    after = getattr(incomplete, "after", None)
    if getattr(incomplete, "phase", None) == "verify":
        return verify_rejection_next_step(after or before)
    if getattr(incomplete, "restored", False):
        # The failed replace put the previous bundle back and its row is still
        # the registry's: replacing again would only re-validate the restored
        # tree the registry already names.
        return (
            "The renewal did not commit: the previous bundle was restored and "
            "the registry still names it. Fix the cause, then rerun renew-native."
        )
    if getattr(incomplete, "registry_applied", False):
        # The row applied before the failure (for example writing committed.json):
        # bundle and registry already agree, so a replace must not be suggested.
        return (
            "The registry row already names the new bundle; the replace failed "
            "after applying it. Inspect the receipt chain and the audit log, then "
            "retry renew-native or run doctor before replacing anything."
        )
    if getattr(incomplete, "reason", None) == "launcher_manifest_sha_mismatch":
        # P0-A refused the replace because the active tree's manifest sha is
        # no longer the approved one (another publish changed it): the tree on
        # disk is not the verified bundle, so registering it would sign off on
        # an unapproved build.
        return (
            "The active bundle changed after the verification: its manifest "
            "sha256 is no longer the approved one, so it is not an approved "
            "bundle and must not be registered. Inspect the receipt chain, "
            "the audit log and doctor, then rebuild and reinstall a verified "
            "bundle with build_native_launcher.py --offline "
            "--verify-reproducible and the installer before registering "
            "anything."
        )
    return (
        "The bundle is new and the registry still names the old one: rerun "
        "replace-dayz-test-v1 --expected-sha256 "
        f"{after or before}."
    )


def _print_renewal_negative(
    body: dict[str, object], *, json_output: bool, code: int = 3
) -> int:
    """Print a refused/incomplete renewal and return the exit code for it.

    ``--json`` prints the same body the endpoint would answer, so a script can
    branch on ``status``/``reason`` without parsing prose.
    """
    if json_output:
        print(json.dumps(body, separators=(",", ":"), sort_keys=True))
    else:
        line = "status={status} reason={reason} phase={phase} next_step={next_step}".format(
            status=body.get("status"),
            reason=body.get("reason"),
            phase=body.get("phase"),
            next_step=body.get("next_step"),
        )
        policy = body.get("policy")
        if isinstance(policy, dict) and policy.get("path"):
            line += " policy={path} (sha256 {sha256}, source {source})".format(
                path=policy.get("path"),
                sha256=policy.get("sha256") or "unreadable",
                source=policy.get("source"),
            )
        print(line)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "install-dayz-test-v1":
            result = install_dayz_test_v1(
                expected_sha256=_cas_hash_argument(args.expected_sha256)
            )
        elif args.command == "replace-dayz-test-v1":
            result = replace_dayz_test_v1(
                expected_sha256=_cas_hash_argument(args.expected_sha256)
            )
        elif args.command == "renew-native":
            # Lazy import: the renewal module composes this one, so importing it
            # at module scope would close the cycle.
            from dayz_mcp import native_bundle_renewal

            try:
                outcome = native_bundle_renewal.renew(
                    reason=args.reason,
                    dry_run=bool(args.dry_run),
                    policy_path=args.policy,
                    # The compared policy, path and sha: this surface is local,
                    # so a host path is fine here -- and only here (1213 r3).
                    include_policy=True,
                )
            except native_bundle_renewal.RenewalRefused as refused:
                return _print_renewal_negative(
                    {
                        "status": "refused",
                        "reason": refused.reason,
                        "drifted_count": len(refused.drifted),
                        "drifted": [str(item.get("rel")) for item in refused.drifted],
                        # The document the policy check compared, path and sha:
                        # this surface is local, so a host path is fine here.
                        "policy": refused.policy,
                        "next_step": "See tools/README-mcp.md step 9 (manual recipe).",
                    },
                    json_output=bool(args.json),
                )
            except native_bundle_renewal.RenewalIncomplete as incomplete:
                return _print_renewal_negative(
                    {
                        "status": "incomplete",
                        "reason": incomplete.reason,
                        "phase": incomplete.phase,
                        "before": incomplete.before,
                        "after": incomplete.after,
                        "next_step": _renewal_incomplete_next_step(incomplete),
                    },
                    json_output=bool(args.json),
                )
            if args.json:
                print(json.dumps(outcome, separators=(",", ":"), sort_keys=True))
            else:
                line = "status={status} reason={reason} drifted={drifted}".format(
                    status=outcome.get("status"),
                    reason=outcome.get("reason"),
                    drifted=outcome.get("drifted_count", 0),
                )
                policy = outcome.get("policy")
                if isinstance(policy, dict) and policy.get("path"):
                    # The dry-run's real question is often "which document?".
                    line += " policy={path} (sha256 {sha256}, source {source})".format(
                        path=policy.get("path"),
                        sha256=policy.get("sha256") or "unreadable",
                        source=policy.get("source"),
                    )
                print(line)
            # Refused/incomplete is an honest non-zero: a script can branch on
            # it without parsing prose. dry-run never builds, so its verdict is 0.
            return 0 if outcome.get("status") in {"renewed", "already_fresh", "renewable"} else 3
        elif args.command == "bootstrap":
            result = bootstrap_registry()
            print(
                "next: install-dayz-test-v1 --expected-sha256 " + result,
                file=sys.stderr,
            )
        else:
            result = rollback_last_registry_transition()
    except Exception as error:
        if getattr(args, "json", False) and args.command == "renew-native":
            # Same shape as the other negatives: the report said --json always
            # answers JSON.
            return _print_renewal_negative(
                {
                    "status": "failed",
                    "reason": type(error).__name__,
                    "next_step": "launcher registry update failed; see the traceback above.",
                },
                json_output=True,
                code=1,
            )
        print(f"launcher registry update failed: {type(error).__name__}: {error}")
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
