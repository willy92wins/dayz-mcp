from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Collection, Protocol, Sequence

# Floor matches pyproject.toml requires-python; host_config imports tomllib, and so does
# this file, so tomllib is imported only after the guard: on a below-floor Python the
# import would die with ModuleNotFoundError (exit 1) before the guard can explain (exit 2).
MIN_PYTHON = (3, 11)
if sys.version_info < MIN_PYTHON:
    sys.stderr.write(
        f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer is required; "
        f"this interpreter is {sys.version_info[0]}.{sys.version_info[1]}\n"
    )
    raise SystemExit(2)

import tomllib

from dayz_mcp.host_config import (
    CLAUDE_TIMEOUT_MS,
    CODEX_TIMEOUT_SECONDS,
    HostConfigError,
    apply_host_timeouts,
    build_codex_target,
)
from dayz_mcp.knowledge_pack import KnowledgePackError, install_knowledge_pack


TOOLS_ROOT = Path(__file__).resolve().parent
_EXPECTED_ROLES = {"CLAUDE": "claude.exe", "CODEX": "codex.exe"}
_HEX_UPPER = frozenset("0123456789ABCDEF")
_PE_X64_MACHINE = 0x8664
_PE32_PLUS_MAGIC = 0x20B
_ELF_MAGIC = b"\x7fELF"
_POSIX_PYTHON_NAME_RE = re.compile(r"python(?:3(?:\.[0-9]+)?)?")
_PSUTIL_WHEEL_BYTES = 137_737
_PSUTIL_WHEEL_SHA256 = "eb7e81434c8d223ec4a219b5fc1c47d0417b12be7ea866e24fb5ad6e84b3d988"
_ABSENT_PROBE_NAME = "p0s-absent-fixture-do-not-create"
# When the server does not exist, `mcp get` exits 1 with empty stdout and one
# line on stderr (fb-20261102-122105-e9c6). The pinned claude.exe (Claude Code
# 2.1.310) has one sentence and four endings:
#   No MCP server named "<name>". Did you mean "<other>"? Run `claude mcp list` to see all.
#   No MCP server named "<name>". Configured servers: <up to eight> (and N more ...)
#   No MCP server named "<name>". Run `claude mcp add` to add one.
#   No MCP server named "<name>". <_CLAUDE_PENDING_NOTE>
# When a .mcp.json in the working directory has servers awaiting approval,
# the first two end in " (<_CLAUDE_PENDING_NOTE>)" and the last one replaces
# the third. Which line appears depends on the servers configured at that
# moment, so a pin records only one of them.
# The pinned codex.exe has one: Error: No MCP server named '<name>' found.
_CLAUDE_PENDING_NOTE = (
    ".mcp.json servers are awaiting approval \u2014 run `claude` in this "
    "directory to review them."
)
_SECURITY_DIR_ENV = "DAYZ_MCP_SECURITY_DIR"
_PIN_RECIPE = "run: python install_mcp.py --pin-clis"
_CLI_MANIFEST_NAME = "installer-cli-manifest-v1.json"
_NOT_FOUND_FIXTURE_NAME = "installer-not-found-fixtures-v1.json"


class InstallerContractError(RuntimeError):
    def __init__(self, code: str, detail: str = "", remedy: str = "") -> None:
        self.code = code
        # A refusal the user resolves by hand: main() prints it next to the
        # code, like the execution errors that carry one.
        self.remedy = remedy
        super().__init__(f"{code}: {detail}" if detail else code)


class InstallerExecutionError(RuntimeError):
    pass


class RegistrationTransactionError(InstallerExecutionError):
    pass


class RegistrationRollbackError(InstallerExecutionError):
    pass


# What to do about a registration the installer kept on purpose (fix-forward
# #465 round 4, Sol r3 P2). main() prints it as "remedy" next to the code.
_PRESERVED_REMEDY = (
    "another writer changed the dayz-mcp registration while the last install "
    "ran, and it was kept as it is. Decide explicitly: remove that entry "
    "(claude mcp remove -s user dayz-mcp; codex mcp remove dayz-mcp; a named "
    "instance uses its own name), or put back the registration you had "
    "before; then run the install again. See QUICKSTART.md, 'Interrupted install'."
)
_RECOVERY_CONFLICT_REMEDY = (
    "an interrupted install left a journal that no longer matches the config "
    "files or the registration, so nothing was overwritten and the journal "
    "was kept. Put them back to what that install recorded: the previous "
    "registration in each client, and the config files as they were; then run "
    "the install again. See QUICKSTART.md, 'Interrupted install'."
)
# Same attempt, but a client is not what that attempt left (fix-forward #465
# follow-up, Sol r5 P2): name both explicit actions.
_RELEASE_REFUSED_REMEDY = (
    "another program changed a dayz-mcp registration during the last install. "
    "Remove the entry it changed (claude mcp remove -s user dayz-mcp; codex mcp "
    "remove dayz-mcp; a named instance uses its own name) and put back the "
    "previous registration in the other client; then run the install again. "
    "See QUICKSTART.md, 'Interrupted install'."
)
# A timeouts journal of an older installer (no attempt id) or of another
# attempt: removing an entry does not release it, so do not promise that.
_OTHER_JOURNAL_REMEDY = (
    "the config-file journal was written by an older installer or by another "
    "install or server name on this host, and removing an entry does not "
    "release it. Run that install again with its own server name and resolve "
    "it, or put the config files back to what it recorded. See QUICKSTART.md, "
    "'Interrupted install'."
)
# A registration that cannot be read while a journal is being recovered.
_RETRY_PROBE_REMEDY = (
    "an interrupted install left a journal, and a registration it has to read "
    "cannot be read or is not one this installer understands. Put back the "
    "previous registration in that client (or remove it: claude mcp remove -s "
    "user dayz-mcp; codex mcp remove dayz-mcp); then run the install again. "
    "See QUICKSTART.md, 'Interrupted install'."
)


# #543 F2: another program edited a key of the client config that is not the
# dayz-mcp entry while the tool timeouts were written. Nothing of that edit was
# overwritten and no journal that would wedge later runs was left.
_HOST_CONFIG_EDIT_REMEDY = (
    "another program changed the client config file while --register wrote the "
    "tool timeouts. Its edit was kept as it is and nothing was overwritten: the "
    "registration was rolled back to the one you had, and the journal that "
    "recorded the timeouts write was released. Run the install again. "
    "See QUICKSTART.md, 'Interrupted install'."
)

_RETRY_PROBE_CODES = frozenset({"registration_probe_failed", "unsupported_codex_registration"})


def _add_retry_probe_remedy(error: BaseException) -> None:
    """Name the way out when a probe fails while a journal is recovered."""
    code = getattr(error, "code", None) or str(error)
    if code in _RETRY_PROBE_CODES and not getattr(error, "remedy", None):
        error.remedy = _RETRY_PROBE_REMEDY  # type: ignore[attr-defined]


def _with_remedy(error: InstallerExecutionError, remedy: str) -> InstallerExecutionError:
    error.remedy = remedy  # type: ignore[attr-defined]
    return error


class RegistrationCrash(BaseException):
    """Test-only abrupt stop. It skips the in-process rollback on purpose."""


@dataclass(frozen=True, slots=True)
class InstallerOptions:
    port: int
    keyfile: Path
    server_profiles: Path | None
    client_profiles: Path | None
    mission_path: Path | None
    expected_game_version: str
    idle_timeout_seconds: float
    allow_legacy: bool
    register: bool
    pin_clis: bool
    claude_exe: Path | None
    codex_exe: Path | None
    tools_root: Path
    skip_knowledge_pack: bool = False
    claude_no_progressive_disclosure: bool = False
    # Register under the MCP supervisor (server_reload, lease handoff across a
    # worker recycle). The box runs this way; --no-supervised opts out.
    supervised: bool = True
    # --register refuses to drop a flag the current registration has unless
    # this is set (fb-20260927-210146-0f68).
    allow_option_removal: bool = False
    # Option names the caller computes itself (setup writes --game-path): a
    # registration that drops one of them is not a lost option.
    managed_options: frozenset[str] = frozenset()
    instance_token: str | None = None
    game_path: str | None = None
    # Which clients to register, lowercase and in ("claude", "codex") order.
    # None means "whichever are found": every client this installer can resolve
    # as a native executable.
    clients: tuple[str, ...] | None = None
    # True when the caller (setup) publishes the daemon authority record right
    # after this registration commits. The authority record supersedes the old
    # "every client must match" rule, so a client left out of this run is left
    # untouched and does not block the registration.
    daemon_authority: bool = False


@dataclass(frozen=True, slots=True)
class InstallerCliEntry:
    role: str
    path: Path
    bytes: int
    sha256: str

    def revalidate(self) -> None:
        _validate_cli_entry(
            self.role,
            {
                "path": str(self.path),
                "bytes": self.bytes,
                "sha256": self.sha256,
            },
        )


@dataclass(frozen=True, slots=True)
class InstallerCliManifest:
    entries: dict[str, InstallerCliEntry]


@dataclass(frozen=True, slots=True)
class InstallerNotFoundEntry:
    cli_sha256: str
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, slots=True)
class InstallerNotFoundFixtures:
    entries: dict[str, InstallerNotFoundEntry]


@dataclass(frozen=True, slots=True)
class RegistrationSpec:
    command: Path
    arguments: tuple[str, ...]


class RegistrationProvider(Protocol):
    def get(self, role: str) -> RegistrationSpec | None: ...

    def remove(self, role: str) -> None: ...

    def add(self, role: str, spec: RegistrationSpec) -> None: ...


CommandRunner = Callable[..., object]


def installer_security_dir() -> Path:
    override = os.environ.get(_SECURITY_DIR_ENV)
    if override is not None:
        text = override.strip()
        if not text:
            raise InstallerContractError("installer_cli_manifest_missing", _PIN_RECIPE)
        return Path(text)
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_appdata:
        raise InstallerContractError("installer_cli_manifest_missing", _PIN_RECIPE)
    return Path(local_appdata) / "DayZ_MCP" / "security"


def installer_cli_manifest_path() -> Path:
    return installer_security_dir() / _CLI_MANIFEST_NAME


def installer_not_found_fixtures_path() -> Path:
    return installer_security_dir() / _NOT_FOUND_FIXTURE_NAME


def _codex_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


def _codex_config_exists() -> bool:
    try:
        return os.path.lexists(_codex_config_path())
    except RuntimeError:
        return False


def _codex_present() -> bool:
    """Codex counts as present when its CLI is on PATH or its config exists.

    --pin-clis and --register share this criterion (fix-forward #464): a
    Claude-only manifest pinned before a codex CLI appeared must not register
    Claude alone.
    """
    return shutil.which("codex") is not None or _codex_config_exists()


def _claude_config_path() -> Path:
    return Path.home() / ".claude.json"


def _claude_config_exists() -> bool:
    try:
        return os.path.lexists(_claude_config_path())
    except RuntimeError:
        return False


def _claude_present() -> bool:
    """Claude Code counts as present when its CLI is on PATH or it ran here.

    The mirror of ``_codex_present``: a host may carry Codex only, and then
    --pin-clis and --register must not demand Claude.
    """
    return shutil.which("claude") is not None or _claude_config_exists()


_CLIENT_ROLES = {"claude": "CLAUDE", "codex": "CODEX"}
_ROLE_CLIENTS = {role: client for client, role in _CLIENT_ROLES.items()}
_CLIENT_ORDER = ("claude", "codex")


def _normalize_clients(value: str) -> tuple[str, ...] | None:
    """Parse ``--clients``. Empty or ``auto`` means "whichever are found"."""
    text = (value or "").strip()
    if not text or text.casefold() == "auto":
        return None
    requested: list[str] = []
    for raw in text.split(","):
        client = raw.strip().casefold()
        if not client or client not in _CLIENT_ROLES:
            raise ValueError("invalid_clients")
        if client not in requested:
            requested.append(client)
    return tuple(client for client in _CLIENT_ORDER if client in requested)


def _valid_role_set(roles: object) -> bool:
    """A non-empty subset of the two registration roles."""
    return (
        isinstance(roles, (set, frozenset))
        and bool(roles)
        and roles <= set(_CLIENT_ROLES.values())
    )


def _native_regular_file(path: Path) -> os.stat_result:
    try:
        metadata = path.lstat()
    except OSError as error:
        raise InstallerContractError("installer_cli_missing") from error
    is_reparse = False
    if _is_windows_host():
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        file_attributes = getattr(metadata, "st_file_attributes", 0) or 0
        is_reparse = bool(file_attributes & reparse_flag)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or path.is_symlink()
        or is_reparse
    ):
        raise InstallerContractError("installer_cli_not_native_regular_file")
    return metadata


def _validate_x64_pe(path: Path) -> None:
    try:
        with path.open("rb") as handle:
            dos_header = handle.read(64)
            if len(dos_header) != 64 or dos_header[:2] != b"MZ":
                raise InstallerContractError("installer_cli_not_pe")
            pe_offset = struct.unpack_from("<I", dos_header, 0x3C)[0]
            if pe_offset < 64:
                raise InstallerContractError("installer_cli_not_pe")
            handle.seek(pe_offset)
            pe_header = handle.read(26)
    except OSError as error:
        raise InstallerContractError("installer_cli_unreadable") from error

    if (
        len(pe_header) != 26
        or pe_header[:4] != b"PE\0\0"
        or struct.unpack_from("<H", pe_header, 4)[0] != _PE_X64_MACHINE
        or struct.unpack_from("<H", pe_header, 24)[0] != _PE32_PLUS_MAGIC
    ):
        raise InstallerContractError("installer_cli_not_native_x64_pe")


_ELF64_HEADER_BYTES = 64


def _validate_elf(path: Path) -> None:
    # A whole ELF64 header, little-endian, version 1 (P2 of #465): the four
    # magic bytes alone also admitted a 4-byte file and 32-bit or big-endian
    # images. The architecture is left to the probe that runs the file.
    try:
        with path.open("rb") as handle:
            header = handle.read(_ELF64_HEADER_BYTES)
    except OSError as error:
        raise InstallerContractError("installer_cli_unreadable") from error
    if (
        len(header) < _ELF64_HEADER_BYTES
        or header[:4] != _ELF_MAGIC
        or header[4] != 2  # ELFCLASS64
        or header[5] != 1  # ELFDATA2LSB
        or header[6] != 1  # EV_CURRENT
    ):
        raise InstallerContractError("installer_cli_not_elf")


def _validate_cli_entry(role: str, value: object) -> InstallerCliEntry:
    if role not in _EXPECTED_ROLES or not isinstance(value, dict):
        raise InstallerContractError("invalid_installer_cli_manifest")
    if set(value) != {"path", "bytes", "sha256"}:
        raise InstallerContractError("invalid_installer_cli_manifest")

    raw_path = value.get("path")
    expected_bytes = value.get("bytes")
    expected_sha256 = value.get("sha256")
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or not isinstance(expected_bytes, int)
        or isinstance(expected_bytes, bool)
        or expected_bytes <= 0
        or not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(character not in _HEX_UPPER for character in expected_sha256)
    ):
        raise InstallerContractError("invalid_installer_cli_manifest")

    is_windows = _is_windows_host()
    path = Path(raw_path)
    if is_windows:
        if not path.is_absolute() or path.suffix.casefold() != ".exe":
            raise InstallerContractError("installer_cli_path_not_absolute_exe")
        if path.name.casefold() != _EXPECTED_ROLES[role]:
            raise InstallerContractError("installer_cli_role_path_mismatch")
    else:
        if not path.is_absolute():
            raise InstallerContractError("installer_cli_path_not_absolute")
        if path.suffix or path.name != role.lower():
            raise InstallerContractError("installer_cli_role_path_mismatch")
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise InstallerContractError("installer_cli_missing") from error
    if os.name == "nt":
        from dayz_mcp.pinned_keyfile import same_requested_path

        # collapse=False: main does not normpath, and GetLongPathNameW keeps
        # ".." and junctions. Collapsing either would accept what resolve()
        # rewrites. The raw compare still runs first.
        paths_match = same_requested_path(
            str(path), str(resolved), collapse=False
        )
    else:
        paths_match = os.path.normcase(str(path)) == os.path.normcase(str(resolved))
    if not paths_match:
        raise InstallerContractError("installer_cli_path_not_canonical")

    metadata = _native_regular_file(path)
    if metadata.st_size != expected_bytes:
        raise InstallerContractError("installer_cli_byte_drift", _PIN_RECIPE)
    if is_windows:
        _validate_x64_pe(path)
    else:
        if not _has_posix_executable_bit(metadata):
            raise InstallerContractError("installer_cli_not_executable")
        _validate_elf(path)
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest().upper()
    except OSError as error:
        raise InstallerContractError("installer_cli_unreadable") from error
    if digest != expected_sha256:
        raise InstallerContractError("installer_cli_hash_drift", _PIN_RECIPE)

    return InstallerCliEntry(role, path, expected_bytes, expected_sha256)


def load_installer_cli_manifest(path: Path) -> InstallerCliManifest:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise InstallerContractError(
            "installer_cli_manifest_missing", _PIN_RECIPE
        ) from error
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise InstallerContractError("invalid_installer_cli_manifest") from error
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "kind", "entries"}
        or payload.get("schema_version") != 1
        or payload.get("kind") != "dayz-mcp-installer-clis-v1"
    ):
        raise InstallerContractError("invalid_installer_cli_manifest")
    entries = payload.get("entries")
    if not isinstance(entries, dict) or set(entries) != set(_EXPECTED_ROLES):
        raise InstallerContractError("invalid_installer_cli_manifest")
    if entries["CLAUDE"] is None and entries["CODEX"] is None:
        raise InstallerContractError("invalid_installer_cli_manifest")
    validated: dict[str, InstallerCliEntry] = {}
    for role, value in entries.items():
        if value is not None:
            validated[role] = _validate_cli_entry(role, value)
    return InstallerCliManifest(validated)


def build_installer_cli_entry_payload(role: str, path: Path) -> dict[str, object]:
    candidate = Path(path)
    try:
        payload = candidate.read_bytes()
    except OSError as error:
        raise InstallerContractError("installer_cli_unreadable") from error
    entry: dict[str, object] = {
        "path": str(candidate),
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest().upper(),
    }
    _validate_cli_entry(role, entry)
    return entry


def load_installer_not_found_fixtures(
    fixture_path: Path,
    manifest_path: Path,
) -> InstallerNotFoundFixtures:
    manifest_file = Path(manifest_path)
    try:
        manifest_bytes = manifest_file.read_bytes()
        payload = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise InstallerContractError(
            "installer_cli_manifest_missing", _PIN_RECIPE
        ) from error
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise InstallerContractError("invalid_installer_not_found_fixture") from error
    manifest = load_installer_cli_manifest(manifest_file)
    if (
        not isinstance(payload, dict)
        or set(payload)
        != {"schema_version", "kind", "probe_name", "cli_manifest", "entries"}
        or payload.get("schema_version") != 1
        or payload.get("kind") != "dayz-mcp-installer-not-found-fixtures-v1"
        or payload.get("probe_name") != "p0s-absent-fixture-do-not-create"
    ):
        raise InstallerContractError("invalid_installer_not_found_fixture")
    binding = payload.get("cli_manifest")
    if (
        not isinstance(binding, dict)
        or set(binding) != {"bytes", "sha256"}
        or binding.get("bytes") != len(manifest_bytes)
        or binding.get("sha256")
        != hashlib.sha256(manifest_bytes).hexdigest().upper()
    ):
        raise InstallerContractError(
            "installer_not_found_manifest_binding_drift", _PIN_RECIPE
        )
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, dict) or set(raw_entries) != {"CLAUDE", "CODEX"}:
        raise InstallerContractError("invalid_installer_not_found_fixture")

    entries: dict[str, InstallerNotFoundEntry] = {}
    for role in ("CLAUDE", "CODEX"):
        value = raw_entries[role]
        if role not in manifest.entries:
            if value is not None:
                raise InstallerContractError("invalid_installer_not_found_fixture")
            continue
        if (
            not isinstance(value, dict)
            or set(value) != {"cli_sha256", "returncode", "stdout", "stderr"}
        ):
            raise InstallerContractError("invalid_installer_not_found_fixture")
        cli_hash = value.get("cli_sha256")
        returncode = value.get("returncode")
        stdout = value.get("stdout")
        stderr = value.get("stderr")
        if (
            cli_hash != manifest.entries[role].sha256
            or not isinstance(returncode, int)
            or isinstance(returncode, bool)
            or returncode == 0
            or not isinstance(stdout, str)
            or not isinstance(stderr, str)
            or len(stdout) > 4096
            or len(stderr) > 4096
            or "\0" in stdout
            or "\0" in stderr
        ):
            raise InstallerContractError("invalid_installer_not_found_fixture")
        entries[role] = InstallerNotFoundEntry(
            cli_sha256=cli_hash,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )
    return InstallerNotFoundFixtures(entries)


def _atomic_write_json(path: Path, payload: object) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    text = json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _retire_installer_not_found_fixture(path: Path) -> None:
    fixture = Path(path)
    if not fixture.is_file():
        return
    stale = fixture.with_name(fixture.name + ".stale")
    os.replace(fixture, stale)


def _has_posix_executable_bit(metadata: os.stat_result) -> bool:
    return bool(metadata.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))


def _resolve_pin_cli_posix(role: str, candidate: Path, flag: str) -> Path:
    expected_name = role.lower()
    if not candidate.is_absolute():
        raise InstallerContractError(
            "installer_cli_path_not_absolute",
            f"pass {flag} PATH; {_PIN_RECIPE}",
        )
    try:
        resolved = Path(os.path.realpath(candidate, strict=True))
    except OSError as error:
        raise InstallerContractError(
            "installer_cli_missing",
            f"pass {flag} PATH; {_PIN_RECIPE}",
        ) from error
    try:
        metadata = resolved.lstat()
    except OSError as error:
        raise InstallerContractError(
            "installer_cli_missing",
            f"pass {flag} PATH; {_PIN_RECIPE}",
        ) from error
    if stat.S_ISDIR(metadata.st_mode):
        raise InstallerContractError(
            "installer_cli_is_directory",
            f"pass {flag} PATH to an executable {expected_name}; {_PIN_RECIPE}",
        )
    if not stat.S_ISREG(metadata.st_mode) or resolved.is_symlink():
        raise InstallerContractError(
            "installer_cli_not_native_regular_file",
            f"pass {flag} PATH to an executable {expected_name}; {_PIN_RECIPE}",
        )
    if not _has_posix_executable_bit(metadata):
        raise InstallerContractError(
            "installer_cli_not_executable",
            f"pass {flag} PATH to an executable {expected_name}; {_PIN_RECIPE}",
        )
    if resolved.name.casefold() != expected_name:
        raise InstallerContractError("installer_cli_role_path_mismatch")
    return resolved


def _resolve_pin_cli(role: str, explicit: Path | None) -> Path:
    expected_name = _EXPECTED_ROLES[role]
    flag = f"--{role.lower()}-exe"
    if explicit is not None:
        candidate = Path(explicit)
    else:
        found = shutil.which(role.lower())
        if not found:
            raise InstallerContractError(
                "installer_cli_missing",
                f"pass {flag} PATH; {_PIN_RECIPE}",
            )
        candidate = Path(found)
    if not _is_windows_host():
        return _resolve_pin_cli_posix(role, candidate, flag)
    if candidate.suffix.casefold() != ".exe":
        raise InstallerContractError(
            "installer_cli_not_native_exe",
            f"pass {flag} PATH to a native {expected_name}; {_PIN_RECIPE}",
        )
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise InstallerContractError(
            "installer_cli_missing",
            f"pass {flag} PATH; {_PIN_RECIPE}",
        ) from error
    _native_regular_file(resolved)
    _validate_x64_pe(resolved)
    if resolved.name.casefold() != expected_name:
        raise InstallerContractError("installer_cli_role_path_mismatch")
    return resolved


def pin_installer_clis(
    *,
    claude_exe: Path | None = None,
    codex_exe: Path | None = None,
    clients: tuple[str, ...] | None = None,
    runner: CommandRunner = subprocess.run,
) -> list[InstallerCliEntry]:
    if clients is None:
        selected = {
            role
            for role, explicit, present in (
                ("CLAUDE", claude_exe, _claude_present()),
                ("CODEX", codex_exe, _codex_present()),
            )
            if explicit is not None or present
        }
    else:
        selected = {_CLIENT_ROLES[client] for client in clients}
    if not selected:
        raise InstallerContractError(
            "installer_no_clients",
            "install Claude Code or Codex, or pass --claude-exe / --codex-exe",
        )
    resolved: dict[str, Path] = {}
    if "CLAUDE" in selected:
        resolved["CLAUDE"] = _resolve_pin_cli("CLAUDE", claude_exe)
    if "CODEX" in selected:
        resolved["CODEX"] = _resolve_pin_cli("CODEX", codex_exe)
    entries: dict[str, object] = {
        role: (
            build_installer_cli_entry_payload(role, resolved[role])
            if role in resolved
            else None
        )
        for role in ("CLAUDE", "CODEX")
    }
    # Pinning one client must not delete the other client's pin: the manifest
    # is also what doctor and the auto mode of a later --register read. Carry
    # the other entry over when its executable is still there and unchanged.
    # Read the raw JSON: load_installer_cli_manifest validates every role, and
    # the role being re-pinned is exactly the one whose hash just drifted.
    manifest_path = installer_cli_manifest_path()
    if manifest_path.exists():
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            payload = None
        raw_entries = payload.get("entries") if isinstance(payload, dict) else None
        if isinstance(raw_entries, dict):
            for role in ("CLAUDE", "CODEX"):
                if role in selected:
                    continue
                raw_entry = raw_entries.get(role)
                if not isinstance(raw_entry, dict):
                    continue
                try:
                    entry = _validate_cli_entry(role, raw_entry)
                    entry.revalidate()
                except InstallerContractError:
                    continue
                entries[role] = build_installer_cli_entry_payload(role, entry.path)
    manifest_payload = {
        "schema_version": 1,
        "kind": "dayz-mcp-installer-clis-v1",
        "entries": entries,
    }
    fixture_path = installer_not_found_fixtures_path()
    _retire_installer_not_found_fixture(fixture_path)
    _atomic_write_json(manifest_path, manifest_payload)
    manifest = load_installer_cli_manifest(manifest_path)
    active_roles = tuple(role for role in ("CLAUDE", "CODEX") if role in manifest.entries)
    fixture_entries: dict[str, dict[str, object] | None] = {}
    for role in active_roles:
        arguments = ["mcp", "get", _ABSENT_PROBE_NAME]
        if role == "CODEX":
            arguments.append("--json")
        try:
            completed = invoke_manifest_cli(
                manifest.entries[role], arguments, runner
            )
        except subprocess.TimeoutExpired as error:
            raise InstallerContractError(
                "installer_cli_probe_timeout",
                f"{role}; {_PIN_RECIPE}",
            ) from error
        except OSError as error:
            raise InstallerContractError(
                f"installer_cli_launch_failed:{role}:{getattr(error, 'winerror', None)}"
            ) from error
        returncode = getattr(completed, "returncode", None)
        stdout = getattr(completed, "stdout", None)
        stderr = getattr(completed, "stderr", None)
        if (
            not isinstance(returncode, int)
            or isinstance(returncode, bool)
            or returncode == 0
            or not isinstance(stdout, str)
            or not isinstance(stderr, str)
            or len(stdout) > 4096
            or len(stderr) > 4096
            or "\0" in stdout
            or "\0" in stderr
        ):
            raise InstallerContractError(
                "invalid_installer_not_found_probe", _PIN_RECIPE
            )
        fixture_entries[role] = {
            "cli_sha256": manifest.entries[role].sha256,
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
    for role in ("CLAUDE", "CODEX"):
        if role not in manifest.entries:
            fixture_entries[role] = None
    manifest_bytes = manifest_path.read_bytes()
    fixture_payload = {
        "schema_version": 1,
        "kind": "dayz-mcp-installer-not-found-fixtures-v1",
        "probe_name": _ABSENT_PROBE_NAME,
        "cli_manifest": {
            "bytes": len(manifest_bytes),
            "sha256": hashlib.sha256(manifest_bytes).hexdigest().upper(),
        },
        "entries": fixture_entries,
    }
    _atomic_write_json(fixture_path, fixture_payload)
    load_installer_not_found_fixtures(fixture_path, manifest_path)
    return [manifest.entries[role] for role in active_roles]


_VALUE_FLAGS = frozenset(
    {
        "-m",
        "--port",
        "--keyfile",
        "--expected-game-version",
        "--idle-timeout",
        "--exec-allowlist",
        "--exec-audit-path",
        "--client-platform",
        "--task-label",
        "--tool-pack",
        "--instance",
        "--game-path",
    }
)
_BOOLEAN_FLAGS = frozenset(
    {
        "--require-version",
        "--enable-exec-enforce",
        "--no-daemon-autospawn",
        "--no-progressive-disclosure",
        "--client",
        "--supervised",
        "--daemon",
        "--embedded",
    }
)


def _parse_claude_arguments(value: str) -> tuple[str, ...]:
    matches = list(re.finditer(r"(?<!\S)(-{1,2}\S+)", value))
    if not matches or value[: matches[0].start()].strip():
        raise InstallerContractError("invalid_claude_registration_args")
    seen: set[str] = set()
    arguments: list[str] = []
    for index, match in enumerate(matches):
        option = match.group(1)
        if (
            "=" in option
            or option not in _VALUE_FLAGS | _BOOLEAN_FLAGS
            or option in seen
        ):
            raise InstallerContractError("invalid_claude_registration_args")
        seen.add(option)
        value_start = match.end()
        value_end = matches[index + 1].start() if index + 1 < len(matches) else len(value)
        trailing = value[value_start:value_end].strip()
        arguments.append(option)
        if option in _BOOLEAN_FLAGS:
            if trailing:
                raise InstallerContractError("invalid_claude_registration_args")
            continue
        if not trailing:
            raise InstallerContractError("invalid_claude_registration_args")
        if len(trailing) >= 2 and trailing[0] == trailing[-1] == '"':
            trailing = trailing[1:-1]
        if not trailing:
            raise InstallerContractError("invalid_claude_registration_args")
        arguments.append(trailing)
    return tuple(arguments)


def parse_claude_registration(text: str) -> RegistrationSpec:
    if not isinstance(text, str) or not text:
        raise InstallerContractError("invalid_claude_registration")
    required = {"Scope", "Type", "Command", "Args", "Environment"}
    relevant = required | {"Timeout"}
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        name = name.strip()
        if name not in relevant:
            continue
        if name in fields:
            raise InstallerContractError("ambiguous_claude_registration")
        fields[name] = value.strip()
    if not required.issubset(fields) or not set(fields).issubset(relevant):
        raise InstallerContractError("invalid_claude_registration")
    if (
        fields["Scope"]
        not in {"User config", "User config (available in all your projects)"}
        or fields["Type"] != "stdio"
        or fields["Environment"]
        or fields.get("Timeout", f"{CLAUDE_TIMEOUT_MS}ms")
        != f"{CLAUDE_TIMEOUT_MS}ms"
    ):
        raise InstallerContractError("unsupported_claude_registration")
    command = Path(fields["Command"])
    if not command.is_absolute():
        raise InstallerContractError("invalid_claude_registration_command")
    return RegistrationSpec(command, _parse_claude_arguments(fields["Args"]))


def parse_codex_registration(
    text: str, *, server_name: str = "dayz-mcp"
) -> RegistrationSpec:
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError) as error:
        raise InstallerContractError("invalid_codex_registration") from error
    root_keys = {
        "name",
        "enabled",
        "disabled_reason",
        "startup_timeout_sec",
        "tool_timeout_sec",
        "enabled_tools",
        "disabled_tools",
        "transport",
    }
    if not isinstance(payload, dict) or set(payload) != root_keys:
        raise InstallerContractError("invalid_codex_registration")
    if (
        payload.get("name") != server_name
        or payload.get("enabled") is not True
        or payload.get("disabled_reason") is not None
        or payload.get("startup_timeout_sec") is not None
        or payload.get("tool_timeout_sec")
        not in (None, CODEX_TIMEOUT_SECONDS, float(CODEX_TIMEOUT_SECONDS))
        or payload.get("enabled_tools") not in (None, [])
        or payload.get("disabled_tools") not in (None, [])
    ):
        raise InstallerContractError("unsupported_codex_registration")
    transport = payload.get("transport")
    if (
        not isinstance(transport, dict)
        or set(transport) != {"type", "command", "args", "cwd", "env", "env_vars"}
        or transport.get("type") != "stdio"
        or transport.get("cwd") is not None
        or transport.get("env") not in (None, {})
        or transport.get("env_vars") not in (None, [])
    ):
        raise InstallerContractError("unsupported_codex_registration")
    command = transport.get("command")
    arguments = transport.get("args")
    if (
        not isinstance(command, str)
        or not Path(command).is_absolute()
        or not isinstance(arguments, list)
        or not arguments
        or any(not isinstance(argument, str) or not argument for argument in arguments)
    ):
        raise InstallerContractError("invalid_codex_registration")
    return RegistrationSpec(Path(command), tuple(arguments))


def invoke_manifest_cli(
    entry: InstallerCliEntry,
    arguments: Sequence[str],
    runner: CommandRunner = subprocess.run,
) -> object:
    if not arguments or any(not isinstance(argument, str) or not argument for argument in arguments):
        raise InstallerContractError("invalid_installer_cli_arguments")
    entry.revalidate()
    return runner(
        [str(entry.path), *arguments],
        shell=False,
        text=True,
        # Both CLIs write UTF-8. The locale code page (cp1252) would turn
        # non-ASCII into other characters, and some bytes into a decode error.
        encoding="utf-8",
        capture_output=True,
        timeout=30.0,
        check=False,
    )


def _not_found_line(role: str, name: str) -> re.Pattern[str]:
    """What ``mcp get`` prints on stderr when ``name`` does not exist."""
    named = re.escape(name)
    if role == "CODEX":
        return re.compile(r"Error: No MCP server named '" + named + r"' found\.\n")
    note = re.escape(_CLAUDE_PENDING_NOTE)
    # Claude passes names through a filter that turns control and format
    # characters and line separators into spaces; refuse those that would
    # break the line (C0, DEL, C1, U+2028, U+2029). The list can be empty: a
    # lone server with an empty name prints nothing after the colon.
    char = r"[^\x00-\x1f\x7f-\x9f\u2028\u2029]"
    return re.compile(
        r'No MCP server named "' + named + r'"\. (?:(?:'
        r'Did you mean "(?P<other>' + char + r'+)"\? Run `claude mcp list` to see all\.'
        r"|Configured servers: " + char + r"*?"
        r")(?: \(" + note + r"\))?"
        r"|Run `claude mcp add` to add one\."
        r"|" + note + r")\n"
    )


def _is_pinned_not_found(
    role: str,
    pinned: InstallerNotFoundEntry,
    server_name: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> bool:
    """True only when ``mcp get`` says that ``server_name`` does not exist.

    stderr must be a not-found line for exactly ``server_name``, with the
    pinned exit code and nothing on stdout. The pinned output must itself be a
    not-found line for ``_ABSENT_PROBE_NAME``: --pin-clis records whatever the
    CLI printed, and anything else is no template for an absence. Any other
    output is not an absence.
    """
    if returncode != pinned.returncode or stdout or pinned.stdout:
        return False
    if _not_found_line(role, _ABSENT_PROBE_NAME).fullmatch(pinned.stderr) is None:
        return False
    match = _not_found_line(role, server_name).fullmatch(stderr)
    # Claude suggests only a server it has, so suggesting this one would
    # contradict the sentence before it. The list is not read: a listed name
    # may hold a comma (a claude.ai connector keeps its display name).
    return match is not None and match.groupdict().get("other") != server_name


class CliRegistrationProvider:
    def __init__(
        self,
        manifest: InstallerCliManifest,
        not_found: InstallerNotFoundFixtures,
        *,
        runner: CommandRunner = subprocess.run,
        server_name: str = "dayz-mcp",
    ) -> None:
        if (
            not _valid_role_set(set(manifest.entries))
            or set(not_found.entries) != set(manifest.entries)
        ):
            raise InstallerContractError("invalid_registration_provider_contract")
        if server_name != "dayz-mcp" and (
            not server_name.startswith("dayz-mcp-") or server_name == "dayz-mcp"
        ):
            raise InstallerContractError("invalid_registration_name")
        self.manifest = manifest
        self.not_found = not_found
        self.runner = runner
        self.server_name = server_name

    def _invoke(self, role: str, arguments: Sequence[str]) -> object:
        if role not in self.manifest.entries:
            raise InstallerContractError("invalid_registration_role")
        return invoke_manifest_cli(self.manifest.entries[role], arguments, self.runner)

    @staticmethod
    def _result_fields(completed: object) -> tuple[int, str, str]:
        returncode = getattr(completed, "returncode", None)
        stdout = getattr(completed, "stdout", None)
        stderr = getattr(completed, "stderr", None)
        if (
            not isinstance(returncode, int)
            or isinstance(returncode, bool)
            or not isinstance(stdout, str)
            or not isinstance(stderr, str)
        ):
            raise InstallerExecutionError("invalid_registration_cli_result")
        return returncode, stdout, stderr

    def get(self, role: str) -> RegistrationSpec | None:
        arguments = ["mcp", "get", self.server_name]
        if role == "CODEX":
            arguments.append("--json")
        completed = self._invoke(role, arguments)
        returncode, stdout, stderr = self._result_fields(completed)
        if returncode != 0:
            if _is_pinned_not_found(
                role,
                self.not_found.entries[role],
                self.server_name,
                returncode,
                stdout,
                stderr,
            ):
                return None
            raise InstallerExecutionError("registration_probe_failed")
        if stderr:
            raise InstallerExecutionError("registration_probe_ambiguous")
        if role == "CLAUDE":
            return parse_claude_registration(stdout)
        return parse_codex_registration(stdout, server_name=self.server_name)

    def remove(self, role: str) -> None:
        arguments = ["mcp", "remove", self.server_name]
        if role == "CLAUDE":
            arguments.extend(("-s", "user"))
        completed = self._invoke(role, arguments)
        returncode, _stdout, _stderr = self._result_fields(completed)
        if returncode != 0:
            raise InstallerExecutionError("registration_remove_failed")

    def add(self, role: str, spec: RegistrationSpec) -> None:
        if (
            not isinstance(spec, RegistrationSpec)
            or not spec.command.is_absolute()
            or not spec.arguments
            or any(not isinstance(argument, str) or not argument for argument in spec.arguments)
        ):
            raise InstallerContractError("invalid_registration_spec")
        arguments = ["mcp", "add", self.server_name]
        if role == "CLAUDE":
            arguments.extend(("-s", "user"))
        arguments.extend(("--", str(spec.command), *spec.arguments))
        completed = self._invoke(role, arguments)
        returncode, _stdout, _stderr = self._result_fields(completed)
        if returncode != 0:
            raise InstallerExecutionError("registration_add_failed")


def _absolute_optional(value: str) -> Path | None:
    return Path(value).resolve() if value else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install and register DayZ MCP natively.",
        allow_abbrev=False,
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--keyfile", default="")
    parser.add_argument("--server-profiles", default="")
    parser.add_argument("--client-profiles", default="")
    parser.add_argument("--mission-path", default="")
    parser.add_argument("--expected-game-version", default="")
    parser.add_argument("--idle-timeout-seconds", type=float, default=1800.0)
    parser.add_argument("--allow-legacy", action="store_true")
    parser.add_argument("--skip-knowledge-pack", action="store_true")
    parser.add_argument(
        "--claude-no-progressive-disclosure",
        action="store_true",
        help="Also register Claude Code with --no-progressive-disclosure. Claude already lists every tool from the start; the switch is still accepted.",
    )
    parser.add_argument(
        "--no-supervised",
        dest="supervised",
        action="store_false",
        help="Register without the MCP supervisor: no server_reload, and no lease handoff across a worker recycle.",
    )
    parser.add_argument(
        "--allow-option-removal",
        action="store_true",
        help="Let --register drop flags the current registrations have (for example --supervised).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--register", action="store_true")
    mode.add_argument("--pin-clis", action="store_true")
    parser.add_argument("--claude-exe", default="")
    parser.add_argument("--codex-exe", default="")
    parser.add_argument(
        "--clients",
        default="",
        help=(
            "Comma list of clients to register (claude, codex), or 'auto' "
            "(the default) for whichever are found."
        ),
    )
    parser.add_argument("--instance", default="")
    parser.add_argument("--game-path", default="")
    return parser


def _keyfile_path(value: str | None, canonical_tools: Path) -> Path:
    """The keyfile path, absolute, without following a link at the leaf.

    On POSIX the directories are resolved but the last component is kept as
    given (fix-forward #464 round 2): Path.resolve() on the leaf would turn a
    symbolic link into its target and defeat the O_NOFOLLOW refusal when the
    key is read or created. Windows keeps the full resolve() it always had.
    """
    raw = Path(value) if value else canonical_tools / ".dayz_mcp.key"
    if os.name != "posix":
        return raw.resolve()
    if raw.name in ("", ".", ".."):
        # A keyfile path must name a file. Resolving "x/.." would silently turn
        # it into a directory's parent (Auditor hardening after #474).
        raise InstallerContractError("keyfile_path_invalid", "--keyfile must name a file")
    # Resolve the parent as written: a ".." after a linked directory is taken
    # relative to the link's target, as Path.resolve() always did (no lexical
    # abspath collapse, fix-forward #464 round 3). Only the leaf is kept.
    return raw.parent.resolve() / raw.name


def parse_args(
    argv: Sequence[str] | None = None,
    *,
    tools_root: Path = TOOLS_ROOT,
) -> InstallerOptions:
    parser = _build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    from dayz_mcp.server_cli import (
        InstanceSelectionError,
        reject_conflicting_environment,
        selector_from_parsed,
        validate_entry_selector,
    )

    try:
        instance_token, game_path = validate_entry_selector(raw)
    except InstanceSelectionError as error:
        parser.error(error.code)
    args = parser.parse_args(raw)
    try:
        consumed_token, consumed_game = selector_from_parsed(args.instance, args.game_path)
    except InstanceSelectionError as error:
        parser.error(error.code)
    if (consumed_token, consumed_game) != (instance_token, game_path):
        parser.error("duplicate_instance_flag")
    instance_token, game_path = consumed_token, consumed_game
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not math.isfinite(args.idle_timeout_seconds) or args.idle_timeout_seconds < 0:
        parser.error("--idle-timeout-seconds must be finite and non-negative")
    if (args.claude_exe or args.codex_exe) and not (args.pin_clis or args.register):
        parser.error("--claude-exe and --codex-exe require --pin-clis or --register")
    try:
        clients = _normalize_clients(args.clients)
    except ValueError:
        parser.error("invalid_clients")
    if clients is not None:
        if args.claude_exe and "claude" not in clients:
            parser.error("clients_exe_mismatch")
        if args.codex_exe and "codex" not in clients:
            parser.error("clients_exe_mismatch")
    try:
        reject_conflicting_environment(instance_token, args.port, game_path)
    except InstanceSelectionError as error:
        parser.error(error.code)

    canonical_tools = Path(tools_root).resolve()
    keyfile = _keyfile_path(args.keyfile, canonical_tools)
    return InstallerOptions(
        port=args.port,
        keyfile=keyfile,
        server_profiles=_absolute_optional(args.server_profiles),
        client_profiles=_absolute_optional(args.client_profiles),
        mission_path=_absolute_optional(args.mission_path),
        expected_game_version=args.expected_game_version,
        idle_timeout_seconds=args.idle_timeout_seconds,
        allow_legacy=args.allow_legacy,
        register=args.register,
        pin_clis=args.pin_clis,
        claude_exe=Path(args.claude_exe) if args.claude_exe else None,
        codex_exe=Path(args.codex_exe) if args.codex_exe else None,
        tools_root=canonical_tools,
        skip_knowledge_pack=args.skip_knowledge_pack,
        claude_no_progressive_disclosure=args.claude_no_progressive_disclosure,
        supervised=args.supervised,
        allow_option_removal=args.allow_option_removal,
        instance_token=instance_token,
        game_path=game_path,
        clients=clients,
    )


def _format_number(value: float) -> str:
    return str(int(value)) if value.is_integer() else format(value, ".15g")


def build_client_args(options: InstallerOptions, platform: str) -> list[str]:
    if platform not in {"claude", "codex"}:
        raise InstallerContractError("invalid_client_platform")
    arguments = ["-m", "dayz_mcp", "--client"]
    if options.supervised:
        arguments.append("--supervised")
    arguments.extend(("--keyfile", str(options.keyfile), "--port", str(options.port)))
    if options.expected_game_version:
        arguments.extend(("--expected-game-version", options.expected_game_version))
    if not options.allow_legacy:
        arguments.append("--require-version")
    arguments.extend(
        (
            "--idle-timeout",
            _format_number(options.idle_timeout_seconds),
            "--client-platform",
            platform,
        )
    )
    if platform == "claude" and options.claude_no_progressive_disclosure:
        arguments.append("--no-progressive-disclosure")
    if options.instance_token:
        arguments.extend(("--instance", options.instance_token))
    if options.game_path:
        arguments.extend(("--game-path", options.game_path))
    return arguments


def _is_windows_host() -> bool:
    return os.name == "nt"


def _is_posix_python_name(name: str) -> bool:
    return bool(_POSIX_PYTHON_NAME_RE.fullmatch(name))


def _validate_python_executable(
    path: Path, *, allow_symlink: bool = False
) -> Path:
    candidate = Path(path)
    is_windows = _is_windows_host()
    if is_windows:
        if not candidate.is_absolute() or candidate.name.casefold() != "python.exe":
            raise InstallerContractError("python_path_not_exact")
    else:
        if (
            not candidate.is_absolute()
            or candidate.parent.name != "bin"
            or not _is_posix_python_name(candidate.name)
        ):
            raise InstallerContractError("python_path_not_exact")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise InstallerContractError("python_executable_missing") from error
    if is_windows or not allow_symlink:
        if os.path.normcase(str(candidate)) != os.path.normcase(str(resolved)):
            raise InstallerContractError("python_path_not_canonical")
        _native_regular_file(candidate)
        if is_windows:
            _validate_x64_pe(candidate)
        return candidate
    if os.path.normpath(str(candidate)) != str(candidate):
        raise InstallerContractError("python_path_not_canonical")
    if resolved.parent.name != "bin" or not _is_posix_python_name(resolved.name):
        raise InstallerContractError("python_path_not_exact")
    metadata = _native_regular_file(resolved)
    if not _has_posix_executable_bit(metadata):
        raise InstallerContractError("python_executable_not_executable")
    _validate_elf(resolved)
    return resolved


def _verified_psutil_wheel(tools_root: Path) -> Path:
    vendor_root = tools_root / "vendor" / "psutil"
    manifest_path = vendor_root / "SHA256SUMS.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise InstallerContractError("invalid_psutil_vendor_manifest") from error
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema_version", "files"}
        or manifest.get("schema_version") != 1
        or not isinstance(manifest.get("files"), list)
    ):
        raise InstallerContractError("invalid_psutil_vendor_manifest")

    filename = "psutil-7.2.2-cp37-abi3-win_amd64.whl"
    entries = [
        entry
        for entry in manifest["files"]
        if isinstance(entry, dict) and entry.get("filename") == filename
    ]
    if len(entries) != 1 or set(entries[0]) != {"filename", "bytes", "sha256"}:
        raise InstallerContractError("invalid_psutil_vendor_manifest")
    entry = entries[0]
    expected_bytes = entry.get("bytes")
    expected_hash = entry.get("sha256")
    if (
        not isinstance(expected_bytes, int)
        or isinstance(expected_bytes, bool)
        or expected_bytes <= 0
        or not isinstance(expected_hash, str)
        or len(expected_hash) != 64
        or any(character not in "0123456789abcdef" for character in expected_hash)
    ):
        raise InstallerContractError("invalid_psutil_vendor_manifest")
    if (
        expected_bytes != _PSUTIL_WHEEL_BYTES
        or expected_hash != _PSUTIL_WHEEL_SHA256
    ):
        raise InstallerContractError("psutil_vendor_contract_drift")

    wheel = vendor_root / filename
    try:
        payload = wheel.read_bytes()
    except OSError as error:
        raise InstallerContractError("psutil_vendor_wheel_missing") from error
    if len(payload) != expected_bytes:
        raise InstallerContractError("psutil_vendor_wheel_byte_drift")
    if hashlib.sha256(payload).hexdigest() != expected_hash:
        raise InstallerContractError("psutil_vendor_wheel_hash_drift")
    return wheel


def _run_required(
    executable: Path,
    arguments: Sequence[str],
    runner: CommandRunner,
) -> None:
    canonical = _validate_python_executable(executable)
    completed = runner(
        [str(canonical), *arguments],
        shell=False,
        text=True,
        capture_output=True,
        timeout=300.0,
        check=False,
    )
    if getattr(completed, "returncode", None) != 0:
        raise InstallerExecutionError("required_command_failed")


_PRIVATE_FILE_MODE = 0o600


_NOFOLLOW_FLAGS = (
    getattr(os, "O_BINARY", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NOCTTY", 0)
)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        view = view[written:]


def _fsync_parent_posix(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _check_owned_regular(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
    ):
        raise PermissionError("private_file_not_owned_regular")


def _fchmod_private(descriptor: int) -> None:
    """fchmod 0600 and check it took: VFAT and similar accept it and keep their own bits."""
    os.fchmod(descriptor, _PRIVATE_FILE_MODE)
    if stat.S_IMODE(os.fstat(descriptor).st_mode) != _PRIVATE_FILE_MODE:
        raise PermissionError("private_file_mode_not_applied")


def _unlink_if_same_file(path: Path, created: os.stat_result) -> None:
    try:
        current = os.lstat(path)
        if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
            os.unlink(path)
    except OSError:
        pass


def _write_private_file(path: Path, data: bytes, *, exclusive: bool) -> None:
    """Write a secret-bearing file that is 0600 from the open on POSIX.

    The mode is passed to os.open with O_EXCL, so the umask can only narrow it
    and no other inode ever holds the new bytes. A new key (exclusive) is
    created in place; O_EXCL refuses any existing name, a dangling symbolic
    link included. A rewrite (not exclusive) never reuses the existing inode
    (fix-forward #464 round 2): a descriptor opened while the old file was
    0644 would read the new secret through it. The bytes go to a fresh 0600
    temporary file in the same directory, are fsynced, and os.replace
    publishes it, followed by an fsync of the directory. An existing leaf that
    is a symbolic link, not a regular file, hard-linked or not ours is refused
    and left as it is. On Windows the mode bits carry no access control and
    the file is rewritten in place as before.
    """
    if exclusive:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW_FLAGS,
            _PRIVATE_FILE_MODE,
        )
        created = os.fstat(descriptor)
        try:
            try:
                if os.name == "posix":
                    _check_owned_regular(created)
                    # The umask can only narrow the open mode; a umask such as
                    # 0400 would leave 0200. Set exactly 0600 on the new file.
                    _fchmod_private(descriptor)
                _write_all(descriptor, data)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            _fsync_parent_posix(path)
        except BaseException:
            # O_EXCL made this file ours. A partial or wrongly-moded key must
            # not be left for the next run to read (Auditor hardening after
            # #474); a file someone put at the path since is left alone.
            _unlink_if_same_file(path, created)
            raise
        return
    if os.name != "posix":
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | _NOFOLLOW_FLAGS, _PRIVATE_FILE_MODE
        )
        try:
            os.ftruncate(descriptor, 0)
            _write_all(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        _check_owned_regular(existing)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW_FLAGS,
        _PRIVATE_FILE_MODE,
    )
    try:
        try:
            _check_owned_regular(os.fstat(descriptor))
            _fchmod_private(descriptor)
            _write_all(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    _fsync_parent_posix(path)


def _read_private_key_posix(path: Path) -> str:
    """Read the key from the one descriptor that was validated.

    O_NOFOLLOW refuses a symbolic link at the leaf (a dangling one included),
    and fstat on that same descriptor checks it is a regular file with one
    link, owned by us and not readable by group or others before any byte is
    read, so the file cannot be swapped between the check and the read.
    """
    try:
        # O_NONBLOCK: a FIFO at the path must not hang the open; it is then
        # refused by the fstat check below like any other non-regular file.
        descriptor = os.open(
            path, os.O_RDONLY | _NOFOLLOW_FLAGS | getattr(os, "O_NONBLOCK", 0)
        )
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise InstallerExecutionError("keyfile_permissions_unsafe") from None
        raise
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise InstallerExecutionError("keyfile_permissions_unsafe")
        chunks = []
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            if sum(map(len, chunks)) > 65536:
                raise InstallerExecutionError("keyfile_unreadable")
    finally:
        os.close(descriptor)
    return b"".join(chunks).decode("ascii").strip()


def _load_or_create_key(
    path: Path,
    token_factory: Callable[[], str],
) -> str:
    # A key readable by group or others is already exposed: refuse it rather
    # than re-copy it into the configs (fix-forward #464). The POSIX daemon
    # reader refuses the same modes.
    value: str | None = None
    if os.name == "posix":
        try:
            value = _read_private_key_posix(path)
        except FileNotFoundError:
            value = None
        except (OSError, UnicodeError) as error:
            raise InstallerExecutionError("keyfile_unreadable") from error
    elif path.exists():
        try:
            value = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as error:
            raise InstallerExecutionError("keyfile_unreadable") from error
    if value is None:
        value = token_factory()
        if not isinstance(value, str) or not value:
            raise InstallerExecutionError("key_generation_failed")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _write_private_file(
                path, (value + "\n").encode("ascii"), exclusive=True
            )
        except (OSError, UnicodeError) as error:
            raise InstallerExecutionError("keyfile_write_failed") from error
    if not value:
        raise InstallerExecutionError("empty_keyfile")
    return value


def config_payload(port: int, key: str) -> str:
    return json.dumps(
        {
            "url": f"http://127.0.0.1:{port}/",
            "key": key,
            "pollHz": 5,
        },
        ensure_ascii=True,
        separators=(",", ":"),
    )


def _plain_file_holds(path: Path, data: bytes) -> bool:
    """Whether ``path`` is a regular file, not a link, that already holds ``data``."""
    try:
        metadata = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(metadata.st_mode):
        return False
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(metadata, "st_file_attributes", 0) & reparse:
        return False
    try:
        return path.read_bytes() == data
    except OSError:
        return False


def _write_config(path: Path, payload: str) -> None:
    # The payload carries the key: 0600 from the open, like the key itself.
    data = (payload + "\n").encode("ascii")
    if os.name != "posix" and _plain_file_holds(path, data):
        # Windows rewrites in place (truncate, then write): a second setup
        # with the same bytes must not show a live daemon an empty file.
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_private_file(path, data, exclusive=False)
    except (OSError, UnicodeError) as error:
        raise InstallerExecutionError("config_write_failed") from error


def install_runtime(
    options: InstallerOptions,
    *,
    base_python: Path,
    runner: CommandRunner = subprocess.run,
    token_factory: Callable[[], str] = lambda: secrets.token_urlsafe(32),
) -> dict[str, object]:
    is_windows = _is_windows_host()
    base = _validate_python_executable(
        Path(base_python), allow_symlink=not is_windows
    )
    if is_windows and base != Path(base_python):
        raise InstallerContractError("python_path_not_exact")
    tools_root = options.tools_root
    requirements = tools_root / "requirements-mcp.txt"
    pyproject = tools_root / "pyproject.toml"
    if not requirements.is_file() or not pyproject.is_file():
        raise InstallerContractError("installer_source_incomplete")
    wheel = _verified_psutil_wheel(tools_root) if is_windows else None

    venv_root = tools_root / ".venv-mcp"
    venv_python = (
        venv_root / "Scripts" / "python.exe"
        if is_windows
        else venv_root / "bin" / "python"
    )
    if not venv_root.exists():
        venv_args = (
            ("-m", "venv", str(venv_root))
            if is_windows
            else ("-m", "venv", "--copies", str(venv_root))
        )
        _run_required(base, venv_args, runner)
    _validate_python_executable(venv_python)

    if wheel is not None:
        _run_required(
            venv_python,
            ("-m", "pip", "install", "--no-index", "--no-deps", str(wheel)),
            runner,
        )
    _run_required(
        venv_python,
        ("-m", "pip", "install", "-r", str(requirements)),
        runner,
    )
    _run_required(
        venv_python,
        ("-m", "pip", "install", "-e", str(tools_root)),
        runner,
    )

    key = _load_or_create_key(options.keyfile, token_factory)
    # Real install: no "profile" on purpose (B1). Only the test harness
    # writes profile=test; without it the bridge leaves godmode off.
    payload_text = config_payload(options.port, key)
    config_paths = [
        tools_root / "_mcp_config" / "server_profiles" / "dayz_mcp.json",
        tools_root / "_mcp_config" / "client_profiles" / "dayz_mcp.json",
        tools_root
        / "_mcp_config"
        / "mpmissions"
        / "dayzOffline.chernarusplus"
        / "dayz_mcp.json",
    ]
    for optional_root in (
        options.server_profiles,
        options.client_profiles,
        options.mission_path,
    ):
        if optional_root is not None:
            config_paths.append(optional_root / "dayz_mcp.json")
    for config_path in config_paths:
        _write_config(config_path, payload_text)

    return {
        "status": "installed",
        "venv_python": str(venv_python),
        "keyfile": str(options.keyfile),
        "configs": [str(path) for path in config_paths],
    }


def _foreign_registration_roles(
    provider: RegistrationProvider,
    roles: Sequence[str],
    previous: dict[str, RegistrationSpec | None],
    ours: dict[str, set[RegistrationSpec | None]],
    *,
    added: Collection[str] = frozenset(),
    remove_intent: frozenset[str] | None = None,
) -> set[str]:
    """Roles whose live entry is neither the previous one nor one we wrote.

    Fix-forward #465 round 2 (Sol P1-3): an entry another writer changed while
    the transaction ran (apply_host_timeouts keeps such an edit) is preserved,
    never replaced by the previous registration.

    A missing entry is ours only while this transaction can still be the one
    that removed it: before this transaction's own add of that role returns,
    the entry is gone because the transaction removed the previous one. Once
    that add has returned (``added``) the transaction saw its own spec in
    place, so an entry that is gone afterwards was removed by another writer:
    putting the previous registration back would undo that removal (#543 P1).

    #570 P1: a role whose deletion this transaction recorded in the journal
    before invoking the client CLI (``remove_intent``) is ours while its add
    has not returned, even if the CLI failed or timed out after deleting the
    entry. Only a missing role without our recorded intention is a foreign
    removal.
    """
    foreign: set[str] = set()
    for role in roles:
        current = provider.get(role)
        if current is None:
            if previous[role] is not None and (
                role in added
                or (remove_intent is not None and role not in remove_intent)
            ):
                foreign.add(role)
            continue
        if current == previous[role] or current in ours.get(role, set()):
            continue
        foreign.add(role)
    return foreign


def _rollback_registrations(
    provider: RegistrationProvider,
    previous: dict[str, RegistrationSpec | None],
    touched: set[str],
    *,
    ours: dict[str, set[RegistrationSpec | None]] | None = None,
    preserved: set[str] | frozenset[str] = frozenset(),
    added: Collection[str] = frozenset(),
    remove_intent: frozenset[str] | None = None,
) -> set[str]:
    roles = tuple(role for role in ("CLAUDE", "CODEX") if role in previous)
    newly_preserved: set[str] = set()
    for role in roles:
        if role not in touched or role in preserved:
            continue
        current = provider.get(role)
        if current == previous[role]:
            continue
        if current is None and previous[role] is not None and (
            role in added
            or (remove_intent is not None and role not in remove_intent)
        ):
            # #543 P1: our own add returned for this role, so a missing entry
            # was removed by another writer after that: preserve the removal.
            # #570 P1: a role with no recorded deletion intention is the same.
            newly_preserved.add(role)
            continue
        if ours is not None and not (current is None or current in ours.get(role, set())):
            raise RegistrationRollbackError("registration_rollback_conflict")
        if current is not None:
            provider.remove(role)
        original = previous[role]
        if original is not None:
            provider.add(role, original)
    for role in roles:
        if role in preserved or role in newly_preserved:
            continue
        if provider.get(role) != previous[role]:
            # #543 P1: another writer removed or changed the entry after the
            # rollback restored it. Preserve that state instead of failing the
            # verification, because the next run's recovery would otherwise
            # treat the missing entry as a cut into the rollback and put the
            # previous registration back.
            newly_preserved.add(role)
    return newly_preserved


def _option_names(spec: RegistrationSpec) -> set[str]:
    # Every option token, known or not: a Codex registration is not checked
    # against the flag grammar, and an unknown flag there was added on purpose too.
    names: set[str] = set()
    skip_value = False
    for argument in spec.arguments:
        if skip_value:
            skip_value = False
        elif argument.startswith("-"):
            names.add(argument.split("=", 1)[0])
            skip_value = argument in _VALUE_FLAGS
    return names


_REGISTRATION_JOURNAL_SCHEMA = 1


def _default_registration_journal_root() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        raise InstallerContractError("registration_journal_unavailable")
    return Path(local) / "DayZ_MCP" / "registration-transaction"


def _validate_registration_server_name(server_name: str) -> str:
    # Same predicate as CliRegistrationProvider. The name is also a single
    # path segment: a slash or ".." would leave the journal root.
    if not isinstance(server_name, str) or server_name != "dayz-mcp" and (
        not server_name.startswith("dayz-mcp-") or server_name == "dayz-mcp"
    ):
        raise InstallerContractError("invalid_registration_name")
    if (
        server_name != Path(server_name).name
        or any(part in {"", ".", ".."} for part in server_name.split("-"))
    ):
        raise InstallerContractError("invalid_registration_name")
    return server_name


class _RegistrationLockToken:
    """Explicit owner of one held registration lock. Never an id()."""


class _HeldRegistrationLock:
    def __init__(self, descriptor: int, owner: _RegistrationLockToken) -> None:
        self._descriptor = descriptor
        self.owner = owner

    def release(self) -> None:
        descriptor = self._descriptor
        if descriptor < 0:
            return
        self._descriptor = -1
        from dayz_mcp import byte_lock

        try:
            byte_lock.unlock(descriptor, 0)
        except OSError:
            pass
        finally:
            os.close(descriptor)


def _registration_lock_path(journal_root: Path) -> Path:
    # Sibling of the journal directory, under that directory's parent:
    # <LOCALAPPDATA>\DayZ_MCP\registration-transaction.lock
    return journal_root.parent / f"{journal_root.name}.lock"


def _open_registration_lock(path: Path) -> int:
    """Open the lock without FILE_SHARE_DELETE on Windows, or via byte_lock off Windows.

    Sharing delete lets another process remove the held file and lock a new
    file of the same name. Read and write are shared so a waiter can open the
    same file and fail LK_NBLCK instead of failing the open.
    """
    if not _is_windows_host():
        from dayz_mcp import byte_lock

        try:
            return byte_lock.open_lock_file(path)
        except AttributeError:
            if os.name != "nt":
                raise
        except OSError as error:
            raise OSError(error.errno, "registration_lock_open_failed") from error

    import ctypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    handle = kernel.CreateFileW(
        str(path),
        0x80000000 | 0x40000000,
        0x1 | 0x2,
        None,
        4,
        0x80,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        raise OSError(ctypes.get_last_error(), "registration_lock_open_failed")
    return msvcrt.open_osfhandle(handle, os.O_BINARY if hasattr(os, "O_BINARY") else 0)


def _acquire_registration_lock(journal_root: Path, timeout_s: float) -> _HeldRegistrationLock:
    # NaN and the infinities compare in a way that never reaches the deadline.
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s < 0
    ):
        raise InstallerContractError("invalid_registration_lock_timeout")
    path = _registration_lock_path(journal_root)
    from dayz_mcp.host_config import _makedirs_durable

    _makedirs_durable(path.parent)
    from dayz_mcp import byte_lock

    owner = _RegistrationLockToken()
    deadline = time.monotonic() + float(timeout_s)
    while True:
        descriptor = _open_registration_lock(path)
        try:
            byte_lock.try_lock(descriptor, 0)
        except OSError:
            os.close(descriptor)
            if time.monotonic() >= deadline:
                raise RegistrationTransactionError("registration_busy")
            remaining = deadline - time.monotonic()
            time.sleep(min(0.02, max(0.0, remaining)))
            continue
        return _HeldRegistrationLock(descriptor, owner)


def _registration_spec_payload(spec: RegistrationSpec | None) -> object:
    if spec is None:
        return None
    return {"arguments": list(spec.arguments), "command": str(spec.command)}


def _registration_spec_from_payload(value: object) -> RegistrationSpec | None:
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"arguments", "command"}
        or not isinstance(value.get("command"), str)
        or not value["command"]
        or not isinstance(value.get("arguments"), list)
        or any(not isinstance(item, str) for item in value["arguments"])
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    return RegistrationSpec(Path(value["command"]), tuple(value["arguments"]))


def _registration_publication_paths(journal: Path) -> tuple[Path, Path, Path]:
    return (
        journal / "manifest.json",
        journal / "manifest.next",
        journal / "manifest.staging",
    )


def _write_registration_manifest(journal: Path, manifest: dict[str, object]) -> None:
    from dayz_mcp.host_config import _fsync_dir_posix, _mkdir_restricted, _write_private

    # The active names appear only after the bytes are complete. A kill during
    # the first write leaves manifest.staging, which is not a journal.
    # Same durable publication as host_config._persist_manifest: a directory
    # fsync after each rename, so the journal that holds the previous
    # registration is on disk before the caller's first provider.remove()
    # (fix-forward #465).
    _mkdir_restricted(journal)
    payload = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    published, pending, staging = _registration_publication_paths(journal)
    _write_private(staging, payload)
    os.replace(staging, pending)
    _fsync_dir_posix(journal)
    os.replace(pending, published)
    _fsync_dir_posix(journal)


def _cleanup_registration_journal(journal: Path) -> None:
    if journal.exists():
        shutil.rmtree(journal)


def _read_rollback_manifest(journal: Path) -> dict[str, object] | None:
    manifest_path = _registration_publication_paths(journal)[0]
    try:
        manifest = json.loads(manifest_path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    return manifest


def _record_rollback_manifest(
    journal: Path,
    roles: Sequence[str],
    touched: set[str],
    preserved: Collection[str],
) -> None:
    """Publish the rollback decision before acting on it (Sol P1-3)."""
    manifest = _read_rollback_manifest(journal)
    if manifest is None:
        return
    # #543 P1: publish the complete decision. A preserved role that went back
    # to the previous entry between the two reads must clear the preserved key
    # written by the first publication, or the manifest would list the same
    # role as both preserved and rollback_removed and every retry would reject
    # it as registration_journal_invalid.
    manifest["preserved"] = sorted(preserved)
    manifest["rollback_removed"] = sorted(
        role for role in roles if role in touched and role not in preserved
    )
    _write_registration_manifest(journal, manifest)


def _finish_rollback_manifest(journal: Path, preserved: Collection[str]) -> None:
    """The rollback already restored every non-preserved role (#543 P1).

    An absent entry after this point is another writer's removal, not a cut
    between the rollback's own remove and add, so recovery must not accept it
    as ours nor put the previous registration back (#543 P1).
    """
    manifest = _read_rollback_manifest(journal)
    if manifest is None:
        return
    manifest["preserved"] = sorted(preserved)
    manifest["rollback_removed"] = []
    _write_registration_manifest(journal, manifest)


def _registration_publication_exists(path: Path) -> bool:
    """Distinguish a missing slot from an uncertain or non-regular one."""
    try:
        file_status = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise RegistrationTransactionError("registration_journal_invalid") from error
    if not stat.S_ISREG(file_status.st_mode) or (
        getattr(file_status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    return True


def _load_registration_manifest(
    journal: Path,
) -> tuple[
    dict[str, RegistrationSpec | None],
    bool,
    str,
    tuple[Path, ...] | None,
    Path | None,
    dict[str, RegistrationSpec | None] | None,
    frozenset[str],
    str | None,
    frozenset[str],
    tuple[str, ...],
    bool,
    frozenset[str] | None,
] | None:
    published, pending, staging = _registration_publication_paths(journal)
    # Check all slots without following symlinks. Regular staging is never
    # authoritative and remains in place for normal publication or recovery.
    has_published = _registration_publication_exists(published)
    has_pending = _registration_publication_exists(pending)
    _registration_publication_exists(staging)
    # Read the selected publication once under the registration lock.
    # An unreadable record gives no authority to clean up or retry.
    if has_published:
        source = published
    elif has_pending:
        source = pending
    else:
        return None
    only_next = source == pending
    try:
        raw = source.read_bytes()
    except OSError as error:
        raise RegistrationTransactionError("registration_journal_invalid") from error
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        fragment = error.doc.lstrip()
        if (
            only_next
            and error.pos == len(error.doc)
            and (not fragment or fragment.startswith("{"))
        ):
            # Ignore a first-publication prefix only when parsing reached
            # EOF. Keep its bytes until normal fresh publication replaces it.
            return None
        raise RegistrationTransactionError("registration_journal_invalid") from error
    except UnicodeError as error:
        raise RegistrationTransactionError("registration_journal_invalid") from error
    if (
        not isinstance(value, dict)
        or value.get("schema") != _REGISTRATION_JOURNAL_SCHEMA
        or value.get("status") != "prepared"
        or value.get("server_name") in (None, "")
        or not isinstance(value.get("server_name"), str)
        or not {
            "host_configs",
            "host_journal",
            "previous",
            "schema",
            "server_name",
            "status",
        } <= set(value) <= {
            "attempt",
            "config_snapshots",
            "desired",
            "host_configs",
            "host_journal",
            "preserved",
            "previous",
            "remove_intent",
            "rollback_removed",
            "schema",
            "server_name",
            "status",
        }
        or not isinstance(value.get("previous"), dict)
        or not _valid_role_set(set(value["previous"]))
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    roles = tuple(role for role in ("CLAUDE", "CODEX") if role in value["previous"])
    raw_hosts = value.get("host_configs")
    raw_host_journal = value.get("host_journal")
    if raw_hosts is None:
        host_configs = None
    elif (
        isinstance(raw_hosts, list)
        and len(raw_hosts) == len(roles)
        and all(isinstance(item, str) and item for item in raw_hosts)
    ):
        host_configs = tuple(Path(item) for item in raw_hosts)
    else:
        raise RegistrationTransactionError("registration_journal_invalid")
    if raw_host_journal is None:
        host_journal = None
    elif isinstance(raw_host_journal, str) and raw_host_journal:
        host_journal = Path(raw_host_journal)
    else:
        raise RegistrationTransactionError("registration_journal_invalid")
    raw_preserved = value.get("preserved", [])
    if (
        not isinstance(raw_preserved, list)
        or any(role not in roles for role in raw_preserved)
        or len(set(raw_preserved)) != len(raw_preserved)
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    raw_removed = value.get("rollback_removed", [])
    if (
        not isinstance(raw_removed, list)
        or any(role not in roles for role in raw_removed)
        or len(set(raw_removed)) != len(raw_removed)
        or set(raw_removed) & set(raw_preserved)
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    # #570 P1: optional and only written by this installer version. A journal
    # of the previous version has no key and stays readable; None keeps the
    # old semantics (a missing entry is ours until our add returns).
    raw_intent = value.get("remove_intent")
    if raw_intent is not None and (
        not isinstance(raw_intent, list)
        or any(role not in roles for role in raw_intent)
        or len(set(raw_intent)) != len(raw_intent)
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    remove_intent = frozenset(raw_intent) if raw_intent is not None else None
    raw_attempt = value.get("attempt")
    if raw_attempt is not None and (
        not isinstance(raw_attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", raw_attempt)
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    raw_snapshots = value.get("config_snapshots", [])
    if (
        not isinstance(raw_snapshots, list)
        or any(
            not isinstance(host_role, str) or host_role not in _HOST_ROLE_NAMES
            for host_role in raw_snapshots
        )
        or len(set(raw_snapshots)) != len(raw_snapshots)
        or any(_ROLE_BY_HOST[host_role] not in roles for host_role in raw_snapshots)
        or (raw_snapshots and host_configs is None)
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    raw_desired = value.get("desired")
    if raw_desired is not None and (
        not isinstance(raw_desired, dict) or set(raw_desired) != set(roles)
    ):
        raise RegistrationTransactionError("registration_journal_invalid")
    previous = {
        role: _registration_spec_from_payload(value["previous"][role])
        for role in roles
    }
    desired: dict[str, RegistrationSpec | None] | None = None
    if raw_desired is not None:
        desired = {
            role: _registration_spec_from_payload(raw_desired[role]) for role in roles
        }
    # #543 P1: rollback_removed is published before the rollback acts and
    # rewritten empty once the rollback restored every non-preserved role. An
    # older installer wrote no key at all, so only an explicit empty list
    # means the rollback already finished.
    rollback_completed = "rollback_removed" in value and not raw_removed
    return (
        previous,
        only_next,
        value["server_name"],
        host_configs,
        host_journal,
        desired,
        frozenset(raw_preserved),
        raw_attempt,
        frozenset(raw_removed),
        tuple(raw_snapshots),
        rollback_completed,
        remove_intent,
    )


def _restore_registered_roles(
    provider: RegistrationProvider,
    previous: dict[str, RegistrationSpec | None],
) -> None:
    roles = tuple(role for role in ("CLAUDE", "CODEX") if role in previous)
    for role in roles:
        current = provider.get(role)
        target = previous[role]
        if current == target:
            continue
        if current is not None:
            provider.remove(role)
        if target is not None:
            provider.add(role, target)
        if provider.get(role) != target:
            raise RegistrationRollbackError("registration_rollback_verify_failed")


_HOST_ROLE = {"CLAUDE": "claude", "CODEX": "codex"}
_HOST_ROLE_NAMES = frozenset(_HOST_ROLE.values())
_ROLE_BY_HOST = {host: role for role, host in _HOST_ROLE.items()}
_ROLLBACK_CONFIG_CONFLICT_REMEDY = (
    "another program changed the Claude or Codex config while the install was "
    "rolling back, so setup did not overwrite it with the pre-install snapshot. "
    "The rollback had already re-added the previous dayz-mcp entry through the "
    "CLI, which drops options the CLI does not know (for example "
    "tool_timeout_sec or timeout); check that file, put those options back or "
    "restore your backup, then run the install again. The registration journal "
    "under %LOCALAPPDATA%\\DayZ_MCP\\registration-transaction keeps the "
    "pre-install snapshot until recovery completes; check no other dayz-mcp "
    "setup is running (no process holds "
    "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock) before touching "
    "it. See QUICKSTART.md, 'Interrupted install'."
)
_ROLLBACK_CONFIG_WRITE_REMEDY = (
    "the install could not write back the previous Claude or Codex config "
    "while rolling back (it may be open in another program). Close the MCP "
    "clients, then run the install again: the pre-install snapshot stays in "
    "the registration journal under %LOCALAPPDATA%\\DayZ_MCP\\registration-"
    "transaction and the next run restores it before releasing the journal. "
    "See QUICKSTART.md, 'Interrupted install'."
)
_SNAPSHOT_MISSING_REMEDY = (
    "the registration journal under %LOCALAPPDATA%\\DayZ_MCP\\registration-"
    "transaction records a pre-install config snapshot that is missing or "
    "unreadable, so setup did not release the journal. Close the MCP clients, "
    "restore your backup of ~/.claude.json and ~/.codex/config.toml, then run "
    "the install again; if you must clear the journal, first check no other "
    "dayz-mcp setup is running (no process holds "
    "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock), then delete "
    "only the server's folder under "
    "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction. See QUICKSTART.md, "
    "'Interrupted install'."
)
_CONFIG_SNAPSHOT_PREFIX = "config-snapshot-"


def _parsed_config(platform: str, raw: bytes) -> dict[str, object]:
    if platform == "claude":
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("config_not_object")
        return value
    parsed = tomllib.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("config_not_object")
    return parsed


def _servers_key(platform: str) -> str:
    return "mcpServers" if platform == "claude" else "mcp_servers"


def _without_server_entry(
    platform: str, value: dict[str, object], server_name: str
) -> dict[str, object]:
    key = _servers_key(platform)
    servers = value.get(key)
    if isinstance(servers, dict):
        servers.pop(server_name, None)
        if not servers:
            value.pop(key, None)
    return value


def _config_without_server_entry(platform: str, raw: bytes, server_name: str) -> object:
    """The parsed config with only ``mcp_servers[server_name]`` removed."""
    return _without_server_entry(platform, _parsed_config(platform, raw), server_name)


def _server_entry(platform: str, value: dict[str, object], server_name: str) -> object:
    servers = value.get(_servers_key(platform))
    if not isinstance(servers, dict):
        return None
    return servers.get(server_name)


def _entry_is_rollback_result(
    platform: str, entry: object, previous: RegistrationSpec
) -> bool:
    """True when ``entry`` is what re-adding ``previous`` through the CLI wrote.

    Besides ``command``/``args`` it accepts only what this installer or the
    client CLI itself writes into the entry: Claude's ``type: stdio`` and empty
    ``env`` (the same default ``host_config`` accepts), and the pinned budget
    ``apply_host_timeouts`` writes (``timeout`` on Claude, ``tool_timeout_sec``
    on Codex). Any other key or value is someone else's edit.
    """
    if not isinstance(entry, dict):
        return False
    allowed = {"command", "args"}
    if platform == "claude":
        allowed |= {"type", "env", "timeout"}
    else:
        allowed.add("tool_timeout_sec")
    if not set(entry) <= allowed:
        return False
    if platform == "claude" and entry.get("type", "stdio") != "stdio":
        return False
    if "env" in entry and entry["env"] != {}:
        return False
    budget_key, budget = (
        ("timeout", CLAUDE_TIMEOUT_MS)
        if platform == "claude"
        else ("tool_timeout_sec", CODEX_TIMEOUT_SECONDS)
    )
    if budget_key in entry:
        value = entry[budget_key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if value != budget:
            return False
    command = entry.get("command")
    arguments = entry.get("args")
    if not isinstance(command, str) or not isinstance(arguments, list):
        return False
    if any(not isinstance(item, str) for item in arguments):
        return False
    return RegistrationSpec(Path(command), tuple(arguments)) == previous


def _config_snapshot_path(journal: Path, host_role: str) -> Path:
    return journal / f"{_CONFIG_SNAPSHOT_PREFIX}{host_role}.bin"


def _persist_config_snapshots(journal: Path, snapshots: dict[str, bytes]) -> None:
    """Write pre-install config snapshots inside the registration journal.

    They must survive a failed rollback write or a crash: the next run's
    journal recovery reads them back and restores the keys the CLI dropped
    before it releases the journal.
    """
    if not snapshots:
        return
    from dayz_mcp.host_config import _mkdir_restricted, _write_private

    try:
        _mkdir_restricted(journal)
        for host_role, data in snapshots.items():
            _write_private(_config_snapshot_path(journal, host_role), data)
    except HostConfigError:
        raise
    except OSError as error:
        raise HostConfigError("registration_journal_write_failed") from error


def _read_config_snapshot(journal: Path, host_role: str) -> bytes:
    path = _config_snapshot_path(journal, host_role)
    try:
        status = path.lstat()
    except OSError:
        raise _with_remedy(
            RegistrationRollbackError("registration_recovery_conflict"),
            _SNAPSHOT_MISSING_REMEDY,
        ) from None
    if not stat.S_ISREG(status.st_mode) or (
        getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise _with_remedy(
            RegistrationRollbackError("registration_recovery_conflict"),
            _SNAPSHOT_MISSING_REMEDY,
        )
    try:
        return path.read_bytes()
    except OSError:
        raise _with_remedy(
            RegistrationRollbackError("registration_recovery_conflict"),
            _SNAPSHOT_MISSING_REMEDY,
        ) from None


def _parse_toml_header_line(line: str) -> tuple[bool, tuple[str, ...] | None]:
    """Decode one table header line into (is_array, key path).

    Quoted key tokens (with escapes) are decoded through ``tomllib`` itself,
    so ``[mcp_servers."dayz-\\u006dcp"]`` names the same table as
    ``[mcp_servers.dayz-mcp]``. ``None`` marks a line that is not a well
    formed header; callers keep it as an opaque table boundary.
    """
    is_array = line.startswith("[[")
    closing = "]]" if is_array else "]"
    body = line[2:] if is_array else line[1:]
    parts: list[str] = []
    index = 0
    length = len(body)
    while index < length and body[index] in " \t":
        index += 1
    expect_key = True
    while True:
        if index >= length:
            return is_array, None
        if expect_key:
            char = body[index]
            token: str | None = None
            if char == '"':
                end = index + 1
                while end < length:
                    if body[end] == "\\":
                        end += 2
                        continue
                    if body[end] == '"':
                        break
                    end += 1
                if end >= length:
                    return is_array, None
                token = body[index:end + 1]
                index = end + 1
            elif char == "'":
                end = body.find("'", index + 1)
                if end == -1:
                    return is_array, None
                token = body[index:end + 1]
                index = end + 1
            else:
                end = index
                while (
                    end < length
                    and body[end].isascii()
                    and (body[end].isalnum() or body[end] in "_-")
                ):
                    end += 1
                if end == index:
                    return is_array, None
                parts.append(body[index:end])
                index = end
            if token is not None:
                try:
                    decoded = tomllib.loads("k = " + token)["k"]
                except tomllib.TOMLDecodeError:
                    return is_array, None
                if not isinstance(decoded, str):
                    return is_array, None
                parts.append(decoded)
            expect_key = False
        while index < length and body[index] in " \t":
            index += 1
        if index >= length:
            return is_array, None
        if body[index] == ".":
            if expect_key:
                return is_array, None
            index += 1
            expect_key = True
            while index < length and body[index] in " \t":
                index += 1
            continue
        if body.startswith(closing, index):
            rest = body[index + len(closing):].strip()
            if not parts or (rest and not rest.startswith("#")):
                return is_array, None
            return is_array, tuple(parts)
        return is_array, None


def _toml_table_headers(
    text: str,
) -> list[tuple[int, int, bool, tuple[str, ...] | None]]:
    """Every top-level table header outside strings and arrays.

    Returns (line start, line end including its newline, is_array, key path).
    Tracking multiline strings, comments and bracket depth keeps a line that
    only looks like a header inside a multiline string from being one (#570
    P1: the TOML locator works at the parser level, not line by line).
    """
    headers: list[tuple[int, int, bool, tuple[str, ...] | None]] = []
    length = len(text)
    index = 0
    line_start = 0
    state: str | None = None
    depth = 0
    while index < length:
        if index == line_start and state is None and depth == 0:
            probe = index
            while probe < length and text[probe] in " \t":
                probe += 1
            if probe < length and text[probe] == "[":
                newline = text.find("\n", probe)
                stop = length if newline == -1 else newline
                raw_line = text[probe:stop].rstrip("\r")
                is_array, path = _parse_toml_header_line(raw_line)
                line_end = length if newline == -1 else newline + 1
                headers.append((index, line_end, is_array, path))
                index = line_end
                line_start = index
                continue
        char = text[index]
        if char == "\n":
            if state in ('"', "'"):
                state = None
            index += 1
            line_start = index
            continue
        if state is None:
            if char == "#":
                newline = text.find("\n", index)
                if newline == -1:
                    break
                index = newline
                continue
            if char == '"':
                if text.startswith('"""', index):
                    state = '"""'
                    index += 3
                else:
                    state = '"'
                    index += 1
                continue
            if char == "'":
                if text.startswith("'''", index):
                    state = "'''"
                    index += 3
                else:
                    state = "'"
                    index += 1
                continue
            if char == "[":
                depth += 1
            elif char == "]" and depth > 0:
                depth -= 1
            index += 1
            continue
        if state == '"':
            if char == "\\":
                index += 2
            else:
                if char == '"':
                    state = None
                index += 1
        elif state == "'":
            if char == "'":
                state = None
            index += 1
        elif state == '"""':
            if char == "\\":
                index += 2
            elif char == '"':
                run = 0
                while index + run < length and text[index + run] == '"':
                    run += 1
                if run >= 3:
                    index += 5 if run >= 5 else run
                    state = None
                else:
                    index += run
            else:
                index += 1
        else:
            if char == "'":
                run = 0
                while index + run < length and text[index + run] == "'":
                    run += 1
                if run >= 3:
                    index += 5 if run >= 5 else run
                    state = None
                else:
                    index += run
            else:
                index += 1
    return headers


def _toml_server_section(text: str, server_name: str) -> tuple[int, int]:
    headers = _toml_table_headers(text)
    target = ("mcp_servers", server_name)
    matches = [
        position
        for position, header in enumerate(headers)
        if not header[2] and header[3] == target
    ]
    if len(matches) != 1:
        raise ValueError("ambiguous_codex_entry")
    index = matches[0]
    start = headers[index][0]
    end = len(text)
    # #543 P1: the server's section includes every subtable of that same
    # server table (``[mcp_servers.dayz-mcp.env]``, quoted variants, deeper
    # nesting). Only a header for another table closes the section.
    for header in headers[index + 1:]:
        path = header[3]
        if path is None or len(path) < 3 or path[:2] != target:
            end = header[0]
            break
    return start, end


def _merge_snapshot_entry(
    platform: str, current: bytes, snapshot: bytes, server_name: str
) -> bytes:
    """Current file with only ``server_name``'s entry taken from the snapshot.

    Used when another writer changed a key outside the dayz-mcp entry (#543
    P1): the CLI dropped the keys it does not know when the rollback re-added
    the entry, so the snapshot entry is put back without touching that edit.
    """
    current_value = _parsed_config(platform, current)
    snapshot_value = _parsed_config(platform, snapshot)
    snapshot_entry = _server_entry(platform, snapshot_value, server_name)
    if not isinstance(snapshot_entry, dict):
        raise ValueError("snapshot_missing_entry")
    # #570 P1: an entry that already equals the snapshot needs no write at
    # all; keep the file bytes (and another server's multiline strings) as is.
    if _server_entry(platform, current_value, server_name) == snapshot_entry:
        return current
    if platform == "claude":
        servers = current_value.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
            current_value["mcpServers"] = servers
        servers[server_name] = snapshot_entry
        return (
            json.dumps(current_value, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
    current_text = current.decode("utf-8")
    snapshot_text = snapshot.decode("utf-8")
    current_start, current_end = _toml_server_section(current_text, server_name)
    snapshot_start, snapshot_end = _toml_server_section(snapshot_text, server_name)
    section = snapshot_text[snapshot_start:snapshot_end]
    if not section.endswith("\n") and current_text[current_end:]:
        section += "\n"
    merged_text = current_text[:current_start] + section + current_text[current_end:]
    try:
        parsed = tomllib.loads(merged_text)
    except tomllib.TOMLDecodeError:
        raise ValueError("merged_codex_entry_mismatch") from None
    if _server_entry(platform, parsed, server_name) != snapshot_entry:
        raise ValueError("merged_codex_entry_mismatch")
    # #570 P1: before anything is written, verify with the parser that the
    # merge changed only the server entry: every other value is identical to
    # the original text and the entry equals the snapshot's.
    if _without_server_entry(
        platform, parsed, server_name
    ) != _without_server_entry(platform, current_value, server_name):
        raise ValueError("merged_codex_entry_mismatch")
    return merged_text.encode("utf-8")


def _restore_host_config_snapshot(
    path: Path,
    role: str,
    snapshot: bytes,
    server_name: str,
    previous: RegistrationSpec,
    *,
    tolerate_outside_entry: bool = False,
) -> None:
    """Put a user's pre-existing config file back byte for byte after rollback.

    The client CLIs drop every key of an entry they do not know (Codex's
    ``tool_timeout_sec``, for one) when ``mcp add`` rewrites it, so re-adding
    the previous registration leaves a smaller entry than the user had. The
    snapshot taken before the transaction is written back only when the rest
    of the file is unchanged and the entry still holds exactly what the
    rollback re-added through the CLI (``previous``); a foreign edit anywhere,
    inside or outside the entry, refuses with its own code instead of
    overwriting another writer's bytes.
    """
    platform = role.lower()
    try:
        current = path.read_bytes()
    except OSError:
        raise _with_remedy(
            RegistrationRollbackError("registration_rollback_config_conflict"),
            _ROLLBACK_CONFIG_CONFLICT_REMEDY,
        ) from None
    if current == snapshot:
        return
    reason = "invalid"
    entry_is_rollback = False
    target = snapshot
    try:
        current_value = _parsed_config(platform, current)
        snapshot_value = _parsed_config(platform, snapshot)
        current_entry = _server_entry(platform, current_value, server_name)
        snapshot_entry = _server_entry(platform, snapshot_value, server_name)
        # #543 P1: a previous rollback may already have merged the snapshot
        # entry into the file while keeping a foreign outside-entry edit. That
        # entry is the snapshot entry, not the reduced CLI form, and accepting
        # it keeps the next run from refusing a state the rollback created.
        entry_matches_snapshot = (
            isinstance(snapshot_entry, dict) and current_entry == snapshot_entry
        )
        entry_is_rollback = _entry_is_rollback_result(
            platform, current_entry, previous
        ) or entry_matches_snapshot
        outside_changed = _without_server_entry(
            platform, current_value, server_name
        ) != _without_server_entry(platform, snapshot_value, server_name)
        if outside_changed and not tolerate_outside_entry:
            reason = "outside_entry"
            raise ValueError(reason)
        if not entry_is_rollback:
            reason = "inside_entry"
            raise ValueError(reason)
        if outside_changed:
            # #543 P1: keep the other writer's outside-entry edit, but give the
            # entry back the keys the CLI dropped when the rollback re-added it.
            target = _merge_snapshot_entry(platform, current, snapshot, server_name)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError):
        error = _with_remedy(
            RegistrationRollbackError("registration_rollback_config_conflict"),
            _ROLLBACK_CONFIG_CONFLICT_REMEDY,
        )
        # #543 F2: callers that are releasing a timeouts journal tied to this
        # attempt keep another writer's outside-entry edit instead of refusing;
        # they need to know why this snapshot could not be restored.
        setattr(error, "rollback_conflict_reason", reason)
        setattr(error, "rollback_conflict_entry_is_rollback", entry_is_rollback)
        raise error from None
    if target == current:
        # #570 P1: nothing changed (the entry already equals the snapshot), so
        # do not rewrite the file.
        return
    temporary = path.with_name(path.name + ".dayz-mcp.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(target)
            handle.flush()
            os.fsync(handle.fileno())
        if path.read_bytes() != current:
            raise _with_remedy(
                RegistrationRollbackError("registration_rollback_config_conflict"),
                _ROLLBACK_CONFIG_CONFLICT_REMEDY,
            )
        os.replace(temporary, path)
        if path.read_bytes() != target:
            raise _with_remedy(
                RegistrationRollbackError("registration_rollback_config_write_failed"),
                _ROLLBACK_CONFIG_WRITE_REMEDY,
            )
    except RegistrationRollbackError:
        raise
    except OSError:
        raise _with_remedy(
            RegistrationRollbackError("registration_rollback_config_write_failed"),
            _ROLLBACK_CONFIG_WRITE_REMEDY,
        ) from None
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _restore_config_snapshots(
    journal: Path,
    paths_by_host: dict[str, Path],
    snapshot_roles: Sequence[str],
    previous: dict[str, RegistrationSpec | None],
    preserved: frozenset[str] | set[str] | None,
    server_name: str,
    eligible_roles: set[str],
    *,
    tolerate_outside_roles: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Restore every snapshot that can be restored, then report the first conflict.

    A conflict in one client's file must not skip restoring the other one:
    that would leave the other file stripped of the keys the CLI dropped.

    ``tolerate_outside_roles`` (fix-forward #543 F2) names roles whose file was
    changed by another writer outside the dayz-mcp entry while the install
    rolled back a timeouts journal tied to this attempt. Their snapshot cannot
    be restored without overwriting that edit, so it is skipped; the caller
    releases the journals instead of refusing forever. The entry itself must
    still be exactly what the rollback wrote, so an inside-entry edit is never
    tolerated.
    """
    first_error: RegistrationRollbackError | None = None
    for host_role in snapshot_roles:
        role = host_role.upper()
        if role not in eligible_roles or (preserved and role in preserved):
            continue
        path = paths_by_host.get(host_role)
        previous_spec = previous.get(role)
        error: RegistrationRollbackError | None = None
        if path is None or previous_spec is None:
            error = _with_remedy(
                RegistrationRollbackError("registration_rollback_config_conflict"),
                _ROLLBACK_CONFIG_CONFLICT_REMEDY,
            )
        else:
            snapshot: bytes | None = None
            try:
                snapshot = _read_config_snapshot(journal, host_role)
                _restore_host_config_snapshot(
                    path, role, snapshot, server_name, previous_spec
                )
                continue
            except RegistrationRollbackError as caught:
                if (
                    role in tolerate_outside_roles
                    and snapshot is not None
                    and getattr(caught, "rollback_conflict_reason", None)
                    == "outside_entry"
                    and getattr(
                        caught, "rollback_conflict_entry_is_rollback", False
                    )
                ):
                    try:
                        _restore_host_config_snapshot(
                            path,
                            role,
                            snapshot,
                            server_name,
                            previous_spec,
                            tolerate_outside_entry=True,
                        )
                        continue
                    except RegistrationRollbackError as kept_conflict:
                        error = kept_conflict
                else:
                    error = caught
        if first_error is None:
            first_error = error
    if first_error is not None:
        raise first_error


def _restore_recovered_config_snapshots(
    journal: Path,
    host_configs: tuple[Path, ...] | None,
    full_previous: dict[str, RegistrationSpec | None],
    snapshot_roles: Sequence[str],
    preserved: frozenset[str] | set[str],
    server_name: str,
    *,
    tolerate_outside_roles: set[str] | frozenset[str] = frozenset(),
) -> None:
    if not snapshot_roles:
        return
    roles = tuple(role for role in ("CLAUDE", "CODEX") if role in full_previous)
    if host_configs is None or len(host_configs) != len(roles):
        raise _with_remedy(
            RegistrationRollbackError("registration_recovery_conflict"),
            _SNAPSHOT_MISSING_REMEDY,
        )
    paths_by_host = {_HOST_ROLE[role]: path for role, path in zip(roles, host_configs)}
    _restore_config_snapshots(
        journal,
        paths_by_host,
        snapshot_roles,
        full_previous,
        preserved,
        server_name,
        set(full_previous),
        tolerate_outside_roles=tolerate_outside_roles,
    )


def _apply_codex_timeout(path: Path, *, server_name: str = "dayz-mcp") -> None:
    """Write the Codex tool timeout when no Claude client is registered.

    ``host_config.apply_host_timeouts`` is Claude-first by contract: it always
    writes ``~/.claude.json`` and only then the Codex file, and it is one of the
    modules sealed into the native launcher, so a Codex-only install (a
    selection the per-client registration added) cannot go through it.

    The edit is the same one that sealed function makes: the sealed builder
    computes the target from the bytes on disk. It is published with an atomic
    replace, so a crash leaves the old file or the new one, never a torn one;
    an edit another writer made between the read and the replace is refused
    instead of overwritten, and the registration transaction rolls back. Runs
    inside the registration lock.
    """
    target_path = Path(path)
    try:
        original = target_path.read_bytes()
    except OSError:
        raise HostConfigError("registration_config_busy") from None
    target = build_codex_target(original, server_name)
    if target == original:
        return
    temporary = target_path.with_name(target_path.name + ".dayz-mcp.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(target)
            handle.flush()
            os.fsync(handle.fileno())
        if target_path.read_bytes() != original:
            raise HostConfigError("registration_config_concurrent_edit")
        os.replace(temporary, target_path)
    except HostConfigError:
        raise
    except OSError:
        raise HostConfigError("registration_config_write_failed") from None
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


class _RecoveryProvider:
    """A provider view that turns an unreadable journal role into a conflict.

    ``CliRegistrationProvider.get`` raises a bare ``invalid_registration_role``
    for a role the manifest does not carry; during recovery that must be the
    named, recoverable conflict, not a contract crash.
    """

    def __init__(self, provider: RegistrationProvider) -> None:
        self._provider = provider
        self.manifest = getattr(provider, "manifest", None)

    def get(self, role: str) -> RegistrationSpec | None:
        try:
            return self._provider.get(role)
        except InstallerContractError as error:
            if str(error) == "invalid_registration_role":
                raise _with_remedy(
                    RegistrationTransactionError("registration_recovery_conflict"),
                    _OTHER_JOURNAL_REMEDY,
                ) from error
            raise

    def remove(self, role: str) -> None:
        self._provider.remove(role)

    def add(self, role: str, spec: RegistrationSpec) -> None:
        self._provider.add(role, spec)


def _recovery_provider(provider: RegistrationProvider) -> RegistrationProvider:
    return _RecoveryProvider(provider)


def _recover_pending_host_configs(
    host_configs: tuple[Path, ...] | None,
    host_journal_root: Path | None,
    roles: tuple[str, ...],
    provider: RegistrationProvider | None = None,
    loaded: tuple[object, ...] | None = None,
) -> None:
    if host_configs is None:
        return
    from dayz_mcp.host_config import (
        _default_journal_root,
        _recover_if_needed,
        _release_unrecorded_journal,
        restore_conflict_state,
    )

    host_journal = (
        Path(host_journal_root) if host_journal_root is not None else _default_journal_root()
    )
    paths = {str(role).lower(): path for role, path in zip(roles, host_configs)}
    if "claude" not in paths:
        # A Codex-only install never writes the Claude-first host journal that
        # _recover_if_needed reads. A journal left here belongs to an install
        # that did involve Claude Code: refuse instead of registering over a
        # file that install may have left torn, and name the way out. An empty
        # or unpublished fragment is released first, as the sealed recovery does.
        try:
            released = _release_unrecorded_journal(host_journal)
        except HostConfigError:
            released = False
        if not released and host_journal.exists():
            raise _with_remedy(
                RegistrationTransactionError("registration_recovery_conflict"),
                _RECOVERY_CONFLICT_REMEDY,
            )
        return
    claude, codex = paths.get("claude"), paths.get("codex")
    assert claude is not None
    try:
        _recover_if_needed(claude, codex, host_journal)
        return
    except HostConfigError as error:
        if str(error) != "registration_recovery_conflict":
            raise
        conflict = error
    # Fix-forward #465 rounds 4-5 (Sol r3 P1-2, r4 P1-1/P1-2): a foreign edit
    # after our timeouts write leaves this journal in restore_conflict and the
    # registration journal with that role preserved, both from one attempt.
    # The timeouts journal is released, without writes, only when:
    # - both journals carry the same attempt id (a journal of another server
    #   name or install, or one without an id, is never released here);
    # - every kept file belongs to a preserved registration role, and the
    #   user resolved each preserved entry (removed, or previous/desired back);
    # - every other client holds what that attempt's own outer rollback left
    #   there: its previous registration, or the desired one if the rollback
    #   was cut before reaching it.
    # Anything else keeps refusing, with the journals kept.
    def refuse(cause: BaseException, remedy: str) -> RegistrationTransactionError:
        error = _with_remedy(
            RegistrationTransactionError("registration_recovery_conflict"), remedy
        )
        error.__cause__ = cause
        return error

    state = restore_conflict_state(host_journal)
    if provider is None or loaded is None or state is None:
        raise refuse(conflict, _RECOVERY_CONFLICT_REMEDY)
    host_attempt, restored, kept = state
    full_previous, desired, preserved, attempt = loaded[0], loaded[5], loaded[6], loaded[7]
    rollback_removed = loaded[8]
    rollback_completed = bool(loaded[10]) if len(loaded) > 10 else False
    available = getattr(getattr(provider, "manifest", None), "entries", None)
    if isinstance(available, dict) and any(
        role not in available
        for role in (full_previous if isinstance(full_previous, dict) else {})
    ):
        # A journal role this run did not pin: never read or mutate the provider.
        raise refuse(conflict, _OTHER_JOURNAL_REMEDY)
    provider = _recovery_provider(provider)
    by_host_role = {host: role for role, host in _HOST_ROLE.items()}
    if attempt is None or host_attempt != attempt:
        raise refuse(conflict, _OTHER_JOURNAL_REMEDY)
    if not kept:
        raise refuse(conflict, _RECOVERY_CONFLICT_REMEDY)
    # Fix-forward #543 P1: the direct release inside the outer rollback can
    # fail transiently (another program holds the config file:
    # registration_config_busy) or be cut by a crash, and that rollback keeps
    # this registration journal with ``preserved`` empty. A kept file whose
    # role is not preserved holds another program's edit of another key, and
    # its dayz-mcp entry is what that attempt's own rollback left there.
    # Refusing that state here wedged every later --register on a lock that
    # was already gone. Each kept role is checked below exactly like a
    # restored one, so a foreign dayz-mcp entry still refuses.
    _release_preserved_or_refuse(provider, full_previous, desired, preserved)
    for host in dict.fromkeys(restored + kept):
        role = by_host_role[host]
        if role in preserved:
            continue
        if rollback_completed:
            # #543 P1: the outer rollback already restored every non-preserved
            # role, so only the previous entry may be live now; any other
            # registration is another writer's and keeps both journals.
            accepted = {full_previous.get(role)}
        else:
            accepted = {full_previous.get(role)}
            if desired is not None:
                accepted.add(desired.get(role))
            if role in rollback_removed:
                # The outer rollback recorded that it removes this entry before
                # adding the previous one back: a cut in between leaves it empty
                # (fix-forward #465 follow-up, Sol r5).
                accepted.add(None)
        if provider.get(role) not in accepted:
            raise refuse(conflict, _RELEASE_REFUSED_REMEDY)
    try:
        _recover_if_needed(claude, codex, host_journal, release_attempt=attempt)
    except HostConfigError as error:
        if str(error) != "registration_recovery_conflict":
            raise
        raise _with_remedy(
            RegistrationTransactionError("registration_recovery_conflict"),
            _RECOVERY_CONFLICT_REMEDY,
        ) from error


# Outcomes of _release_host_journal_after_rollback: no timeouts journal to
# consider, ours released without writes, ours left for recovery (so the
# registration journal must be kept with it).
_HOST_JOURNAL_NONE = "none"
_HOST_JOURNAL_RELEASED = "released"
_HOST_JOURNAL_KEPT = "kept"


def _host_journal_conflict(
    host_configs: tuple[Path, ...] | None,
    host_journal_root: Path | None,
    roles: Sequence[str],
) -> tuple[Path, str | None, tuple[str, ...], tuple[str, ...]] | None:
    """The terminal restore_conflict host journal of this install, and its roles.

    Returns (journal path, attempt, restored host roles, kept host roles) or
    None when no terminal restore_conflict journal exists. A Codex-only
    install never writes the Claude-first journal checked here.
    """
    if host_configs is None:
        return None
    paths = {str(role).lower(): path for role, path in zip(roles, host_configs)}
    if "claude" not in paths:
        return None
    from dayz_mcp.host_config import _default_journal_root, restore_conflict_state

    host_journal = (
        Path(host_journal_root) if host_journal_root is not None else _default_journal_root()
    )
    if not host_journal.exists():
        return None
    state = restore_conflict_state(host_journal)
    if state is None:
        return None
    host_attempt, restored, kept = state
    return host_journal, host_attempt, restored, kept


def _release_host_journal_after_rollback(
    host_configs: tuple[Path, ...] | None,
    host_journal_root: Path | None,
    roles: Sequence[str],
    attempt: str,
    provider: RegistrationProvider,
    previous: dict[str, RegistrationSpec | None],
) -> str:
    """Release the timeouts journal this attempt left in restore_conflict.

    Fix-forward #543 F2. Another program that edits a key of the client config
    while the timeouts are written leaves that journal in restore_conflict: the
    file holds its edit, so nothing of ours may be written back over it. The
    registration journal is what ties the timeouts journal to this attempt, and
    a rollback with no preserved registration used to delete it, orphaning the
    timeouts journal: every later --register refused with
    registration_recovery_conflict, and the way out the remedy names (put the
    file back as that install recorded it) needs the intermediate bytes only
    that install knew.

    The caller reaches this with an empty preserved set and after its own
    rollback restored every registration to its previous spec. Releasing writes
    nothing: it stops the file from being restored, which would overwrite that
    edit, and drops the record of our own timeout write. A journal of another
    attempt, one that is not a terminal restore_conflict, a registration that
    no longer holds what the rollback left, or a busy file is left for recovery
    and the registration journal is kept with it, so the tie survives:
    fail-closed, with the documented way out.
    """
    if host_configs is None:
        return _HOST_JOURNAL_NONE
    paths = {str(role).lower(): path for role, path in zip(roles, host_configs)}
    claude = paths.get("claude")
    if claude is None:
        # A Codex-only install writes no timeouts journal (_apply_codex_timeout).
        return _HOST_JOURNAL_NONE
    from dayz_mcp.host_config import (
        _default_journal_root,
        _recover_if_needed,
        restore_conflict_state,
    )

    host_journal = (
        Path(host_journal_root) if host_journal_root is not None else _default_journal_root()
    )
    if not host_journal.exists():
        return _HOST_JOURNAL_NONE
    state = restore_conflict_state(host_journal)
    if state is None or state[0] != attempt:
        return _HOST_JOURNAL_KEPT
    try:
        if any(provider.get(role) != previous.get(role) for role in roles):
            return _HOST_JOURNAL_KEPT
    except Exception:
        return _HOST_JOURNAL_KEPT
    try:
        _recover_if_needed(
            Path(claude), paths.get("codex"), host_journal, release_attempt=attempt
        )
    except HostConfigError:
        return _HOST_JOURNAL_KEPT
    return _HOST_JOURNAL_RELEASED


def _recover_registration_journal(
    provider: RegistrationProvider,
    journal: Path,
    loaded: tuple[object, ...],
) -> None:
    (
        full_previous,
        only_next,
        owner,
        host_configs,
        _host_journal,
        desired,
        preserved,
        _attempt,
        _rollback_removed,
        *loaded_rest,
    ) = loaded
    snapshot_roles: tuple[str, ...] = tuple(loaded_rest[0]) if loaded_rest else ()
    rollback_completed = bool(loaded_rest[1]) if len(loaded_rest) > 1 else False
    # #570 P1: None for a journal of the previous version (no key).
    raw_remove_intent = loaded_rest[2] if len(loaded_rest) > 2 else None
    remove_intent = (
        raw_remove_intent if isinstance(raw_remove_intent, frozenset) else None
    )
    # A role recorded as preserved holds another writer's entry that the
    # rollback decided to keep: recovery never restores over it.
    previous = {
        role: spec for role, spec in full_previous.items() if role not in preserved
    }
    # A journal can carry a role this run did not pin (a both-client attempt cut
    # before the retry that only pinned one). The provider cannot read it, and
    # provider.get would raise a bare invalid_registration_role after mutating
    # the roles it can read: refuse before any write, with the remedy, keeping
    # the journal. full_previous includes the preserved roles.
    available = getattr(getattr(provider, "manifest", None), "entries", None)
    if isinstance(available, dict):
        if any(role not in available for role in full_previous):
            raise _with_remedy(
                RegistrationTransactionError("registration_recovery_conflict"),
                _OTHER_JOURNAL_REMEDY,
            )
    provider = _recovery_provider(provider)
    if rollback_completed and any(
        provider.get(role) != previous[role] for role in previous
    ):
        # #543 P1: the rollback already restored every non-preserved role (the
        # manifest records rollback_removed empty), so any other live entry is
        # another writer's registration or removal. Never overwrite it by
        # putting the previous registration back.
        raise _with_remedy(
            RegistrationTransactionError("registration_recovery_conflict"),
            _RECOVERY_CONFLICT_REMEDY,
        )
    if (
        only_next
        and not preserved
        and all(provider.get(role) == previous[role] for role in previous)
    ):
        _restore_recovered_config_snapshots(
            journal,
            host_configs,
            full_previous,
            snapshot_roles,
            preserved,
            owner,
        )
        _cleanup_registration_journal(journal)
        return
    if only_next:
        # A first publication cut before its rename: make it the durable
        # manifest before any provider mutation (fix-forward #465 round 2).
        from dayz_mcp.host_config import _fsync_dir_posix

        published, pending, _staging = _registration_publication_paths(journal)
        os.replace(pending, published)
        _fsync_dir_posix(journal)
    if desired is not None:
        ours = {role: {desired[role]} for role in previous if role in desired}
        if _foreign_registration_roles(
            provider,
            tuple(previous),
            previous,
            ours,
            remove_intent=remove_intent,
        ):
            # Another writer's entry: keep it and keep the journal, so nothing
            # restores the previous spec over it (fix-forward #465 round 2).
            raise _with_remedy(
                RegistrationTransactionError("registration_recovery_conflict"),
                _RECOVERY_CONFLICT_REMEDY,
            )
    _restore_registered_roles(provider, previous)
    # #570 P1: publish the completion before clearing the journal, as the
    # normal rollback does. A retry cut after restoring the roles then never
    # re-adds a previous entry that another program removed in between.
    _finish_rollback_manifest(journal, preserved)
    _release_preserved_or_refuse(provider, full_previous, desired, preserved)
    _restore_recovered_config_snapshots(
        journal,
        host_configs,
        full_previous,
        snapshot_roles,
        preserved,
        owner,
        # Fix-forward #543 F2: when another writer changed a key outside the
        # dayz-mcp entry during a timeouts write, its edit is kept; the
        # snapshot is skipped instead of refusing recovery forever. Only safe
        # when the entry is exactly what the rollback left (checked inside).
        tolerate_outside_roles=set(previous),
    )
    _cleanup_registration_journal(journal)


def _release_preserved_or_refuse(
    provider: RegistrationProvider,
    previous: dict[str, RegistrationSpec | None],
    desired: dict[str, RegistrationSpec | None] | None,
    preserved: frozenset[str] | set[str],
) -> None:
    """Keep refusing while a preserved foreign entry is still live.

    Fix-forward #465 round 3 (Sol P1-6): a preserved entry stays protected
    until an explicit action resolves it: the user removes it, or puts back
    the previous or the desired registration. Until then every
    register_transaction refuses with registration_preserved_foreign_edit and
    keeps the journal, instead of registering over the other writer's entry.
    """
    for role in sorted(preserved):
        live = provider.get(role)
        accepted = {None, previous.get(role)}
        if desired is not None:
            accepted.add(desired.get(role))
        if live not in accepted:
            raise _with_remedy(
                RegistrationTransactionError("registration_preserved_foreign_edit"),
                _PRESERVED_REMEDY,
            )


def register_transaction(
    provider: RegistrationProvider,
    desired: dict[str, RegistrationSpec],
    *,
    host_configs: tuple[Path, ...] | None = None,
    allow_option_removal: bool = False,
    managed_options: frozenset[str] = frozenset(),
    server_name: str = "dayz-mcp",
    journal_root: Path | None = None,
    host_journal_root: Path | None = None,
    fault_injector: Callable[[str], None] | None = None,
    lock_timeout_s: float = 120.0,
) -> None:
    if not _valid_role_set(set(desired)):
        raise InstallerContractError("invalid_registration_contract")
    roles = tuple(role for role in ("CLAUDE", "CODEX") if role in desired)
    if any(not isinstance(desired[role], RegistrationSpec) for role in roles):
        raise InstallerContractError("invalid_registration_contract")
    if host_configs is not None and (
        not isinstance(host_configs, tuple)
        or len(host_configs) != len(roles)
        or any(not isinstance(path, Path) for path in host_configs)
    ):
        raise InstallerContractError("invalid_host_config_contract")
    selected_name = _validate_registration_server_name(server_name)
    # A relative root would lock and journal against the process cwd. Refuse
    # before any lock, journal or provider call.
    if journal_root is not None and not Path(journal_root).is_absolute():
        raise InstallerContractError("relative_journal_root")
    if host_journal_root is not None and not Path(host_journal_root).is_absolute():
        raise InstallerContractError("relative_host_journal_root")
    root = Path(journal_root) if journal_root is not None else _default_registration_journal_root()
    # One installer at a time, before discovery. The lock covers recovery,
    # publication, provider mutations, host timeouts and journal cleanup.
    held = _acquire_registration_lock(root, lock_timeout_s)
    try:
        _register_transaction_locked(
            provider,
            desired,
            host_configs=host_configs,
            allow_option_removal=allow_option_removal,
            managed_options=managed_options,
            server_name=selected_name,
            journal_root=root,
            host_journal_root=host_journal_root,
            fault_injector=fault_injector,
        )
    finally:
        held.release()


def _register_transaction_locked(
    provider: RegistrationProvider,
    desired: dict[str, RegistrationSpec],
    *,
    host_configs: tuple[Path, ...] | None,
    allow_option_removal: bool,
    managed_options: frozenset[str],
    server_name: str,
    journal_root: Path,
    host_journal_root: Path | None,
    fault_injector: Callable[[str], None] | None,
) -> None:
    roles = tuple(role for role in ("CLAUDE", "CODEX") if role in desired)
    journal = journal_root / server_name
    loaded = _load_registration_manifest(journal)
    recorded_hosts: tuple[Path, ...] | None = None
    recorded_host_journal: Path | None = None
    if loaded is not None:
        (
            _previous,
            _only_next,
            owner,
            recorded_hosts,
            recorded_host_journal,
            _desired,
            _preserved,
            _attempt,
            _rollback_removed,
            *_loaded_rest,
        ) = loaded
        if owner != server_name:
            # Another instance owns this journal. Do not restore its specs here
            # and do not delete it.
            raise RegistrationTransactionError("registration_journal_owner_mismatch")
        if (
            recorded_hosts is not None
            and recorded_host_journal is not None
            and host_journal_root is not None
            and Path(host_journal_root) != recorded_host_journal
        ):
            raise _with_remedy(
                RegistrationTransactionError("registration_recovery_conflict"),
                "Retry with the host journal root recorded by the interrupted install, "
                "or omit the override. Keep both journals until recovery completes.",
            )
    # A torn timeout write is repaired before any provider read. The provider
    # parses those same host files. When a journal was left by an interrupted
    # attempt, its recorded hosts (and roles) describe that attempt; the
    # subset of this run must not truncate them (a retry with --clients claude
    # after a both-client cut still has to repair the Codex file).
    if loaded is not None and recorded_hosts is not None:
        recover_hosts = recorded_hosts
        recover_roles = tuple(loaded[0])
    elif host_configs is not None:
        recover_hosts = host_configs
        recover_roles = roles
    else:
        recover_hosts = recorded_hosts
        recover_roles = tuple(loaded[0]) if loaded is not None else roles
    try:
        _recover_pending_host_configs(
            recover_hosts,
            host_journal_root if host_journal_root is not None else recorded_host_journal,
            recover_roles,
            provider,
            loaded,
        )
        if loaded is not None:
            _recover_registration_journal(provider, journal, loaded)
    except (InstallerContractError, InstallerExecutionError) as error:
        _add_retry_probe_remedy(error)
        raise
    previous: dict[str, RegistrationSpec | None] = {}
    touched: set[str] = set()
    # The transaction only wrote the desired spec. A different readback
    # is not evidence that we own it and must not authorize its rollback.
    ours: dict[str, set[RegistrationSpec | None]] = {role: {desired[role]} for role in roles}
    # Roles whose own add has returned. Until it does, a missing entry can still
    # be the one this transaction removed; afterwards it cannot (#543 P1).
    added: set[str] = set()
    try:
        for role in roles:
            previous[role] = provider.get(role)
    except Exception as error:
        probe_error = RegistrationTransactionError("registration_probe_failed")
        if loaded is not None:
            # A retry after an interrupted install (fix-forward #465 follow-up).
            _with_remedy(probe_error, _RETRY_PROBE_REMEDY)
        raise probe_error from error
    # Re-registering must not silently strip what someone added on purpose:
    # the live registrations carried --supervised that no installer emitted
    # (fb-20260927-210146-0f68). Nothing has been touched yet.
    dropped = {
        role: sorted(
            _option_names(previous[role]) - _option_names(desired[role]) - managed_options
        )
        for role in roles
        if previous[role] is not None
    }
    dropped = {role: flags for role, flags in dropped.items() if flags}
    if dropped and not allow_option_removal:
        detail = ";".join(f"{role}:{','.join(flags)}" for role, flags in sorted(dropped.items()))
        raise InstallerContractError(
            "registration_would_drop_options",
            f"{detail} (re-run with --allow-option-removal to drop them)",
        )
    # Ties this registration journal to the timeouts journal it may leave
    # (fix-forward #465 round 5, Sol r4 P1-2).
    attempt = secrets.token_hex(16)
    host_path_by_role: dict[str, Path] = (
        {
            str(role).lower(): Path(path)
            for role, path in zip(roles, host_configs)
        }
        if host_configs is not None
        else {}
    )
    # The CLIs rewrite an entry from the spec alone and drop keys they do not
    # know (`tool_timeout_sec`, `startup_timeout_sec`, ...). Keep the bytes of
    # each config that already held an entry so a rollback can give the user
    # back exactly what they had (688d).
    host_snapshots: dict[str, bytes] = {}
    for role, path in host_path_by_role.items():
        if previous.get(role.upper()) is None:
            continue
        try:
            host_snapshots[role] = path.read_bytes()
        except OSError:
            # Nothing to preserve from a file we cannot read here; the existing
            # host-config transaction reports the actual read failure later.
            continue
    snapshot_roles = tuple(sorted(host_snapshots))
    # #570 P1: record the intention to delete each existing registration
    # before invoking any client CLI. A CLI timeout that deleted the entry,
    # or a crash cut inside the removal, is then known to be ours (rollback
    # and recovery restore the previous entry and the snapshot) instead of a
    # foreign removal to preserve.
    remove_intent = frozenset(
        role for role in roles if previous.get(role) is not None
    )
    try:
        # The snapshots go into the journal before the manifest that names
        # them, so a failed rollback write or a crash still lets the next run
        # restore the dropped keys during journal recovery (688d round 2).
        _persist_config_snapshots(journal, host_snapshots)
        _write_registration_manifest(
            journal,
            {
                "config_snapshots": list(snapshot_roles),
                "host_configs": (
                    None
                    if host_configs is None
                    else [str(path) for path in host_configs]
                ),
                "host_journal": (
                    None if host_journal_root is None else str(host_journal_root)
                ),
                "desired": {
                    role: _registration_spec_payload(desired[role]) for role in roles
                },
                "previous": {
                    role: _registration_spec_payload(previous[role]) for role in roles
                },
                "remove_intent": sorted(remove_intent),
                "attempt": attempt,
                "schema": _REGISTRATION_JOURNAL_SCHEMA,
                "server_name": server_name,
                "status": "prepared",
            },
        )
        for role in roles:
            if previous[role] is not None:
                # Owned before the CLI runs: touched so the rollback restores
                # it even when remove() raises after deleting the entry.
                touched.add(role)
                provider.remove(role)
        for role in roles:
            touched.add(role)
            provider.add(role, desired[role])
            added.add(role)
            if fault_injector is not None:
                fault_injector(f"after_add_{role}")
        for role in roles:
            observed = provider.get(role)
            if observed != desired[role]:
                # #543 F1: the observed value is never recorded as ours unless
                # it is the one we wrote, so a foreign edit is kept by the
                # rollback below and named instead of restored over.
                raise RegistrationTransactionError("registration_verify_mismatch")
        if host_configs is not None:
            timeout_kwargs: dict[str, Any] = {}
            if server_name != "dayz-mcp":
                timeout_kwargs["server_name"] = server_name
            if host_journal_root is not None:
                timeout_kwargs["journal_root"] = Path(host_journal_root)
            if fault_injector is not None:
                timeout_kwargs["fault_injector"] = fault_injector
            timeout_kwargs["attempt"] = attempt
            host_paths = {
                str(role).lower(): path for role, path in zip(roles, host_configs)
            }
            if roles == ("CODEX",):
                _apply_codex_timeout(host_paths["codex"], server_name=server_name)
            else:
                claude_path = host_paths.get("claude")
                assert claude_path is not None
                apply_host_timeouts(
                    claude_path,
                    host_paths.get("codex"),
                    **timeout_kwargs,
                )
            for role in roles:
                if provider.get(role) != desired[role]:
                    raise RegistrationTransactionError("registration_verify_mismatch")
        _cleanup_registration_journal(journal)
    except RegistrationCrash:
        raise
    except Exception as error:
        preserved: set[str] = set()
        host_outcome = _HOST_JOURNAL_NONE
        try:
            touched_roles = tuple(role for role in roles if role in touched)
            preserved = _foreign_registration_roles(
                provider,
                touched_roles,
                previous,
                ours,
                added=added,
                remove_intent=remove_intent,
            )
            # Record the decision before acting on it, so a crash during
            # this rollback is recovered the same way (Sol P1-3).
            # Roles the rollback below may remove and add back are recorded
            # even when nothing is preserved (#543), so a cut between remove
            # and add is recognised by the next run.
            _record_rollback_manifest(journal, roles, touched, preserved)
            # A removal made while the manifest above was written is another
            # writer's edit too: preserve it instead of undoing it (#543 P1).
            current_preserved = _foreign_registration_roles(
                provider,
                touched_roles,
                previous,
                ours,
                added=added,
                remove_intent=remove_intent,
            )
            if current_preserved != preserved:
                preserved = current_preserved
                _record_rollback_manifest(journal, roles, touched, preserved)
            newly_preserved = _rollback_registrations(
                provider,
                previous,
                touched,
                ours=ours,
                preserved=preserved,
                added=added,
                remove_intent=remove_intent,
            )
            if newly_preserved:
                preserved |= newly_preserved
            _finish_rollback_manifest(journal, preserved)
            host_conflict = _host_journal_conflict(host_configs, host_journal_root, roles)
            tolerate: frozenset[str] = frozenset()
            if host_conflict is not None:
                _journal_path, _host_attempt, _restored, kept = host_conflict
                tolerate = frozenset(
                    _ROLE_BY_HOST[host]
                    for host in kept
                    if _ROLE_BY_HOST[host] not in preserved
                )
            _restore_config_snapshots(
                journal,
                host_path_by_role,
                snapshot_roles,
                previous,
                preserved,
                server_name,
                {role for role in roles if role in touched},
                tolerate_outside_roles=tolerate,
            )
            if not preserved:
                # A timeouts journal this attempt left in restore_conflict is
                # released first (#543 F2): it holds another program's edit of
                # another key, and deleting the registration journal under it
                # would orphan it and wedge every later --register.
                host_outcome = _release_host_journal_after_rollback(
                    host_configs, host_journal_root, roles, attempt, provider, previous
                )
                if host_outcome != _HOST_JOURNAL_KEPT:
                    # With a preserved role the journal stays: it is what keeps
                    # the next run from registering over that entry (Sol P1-6).
                    _cleanup_registration_journal(journal)
        except RegistrationRollbackError:
            raise
        except Exception as rollback_error:
            raise RegistrationRollbackError("registration_rollback_failed") from rollback_error
        if preserved:
            raise _with_remedy(
                RegistrationRollbackError("registration_rollback_preserved_foreign_edit"),
                _PRESERVED_REMEDY,
            ) from error
        if host_outcome == _HOST_JOURNAL_RELEASED:
            raise _with_remedy(
                RegistrationTransactionError("registration_host_config_foreign_edit"),
                _HOST_CONFIG_EDIT_REMEDY,
            ) from error
        raise RegistrationTransactionError("registration_transaction_failed") from error


_GATE_REASON_RE = re.compile(r"[a-z0-9_]{1,64}")


def _gate_refusal_reason(stdout: object) -> str | None:
    """The refusal code the gate printed, when it printed one that looks like a code."""
    if not isinstance(stdout, str) or len(stdout) > 1024 or "\0" in stdout:
        return None
    try:
        payload = json.loads(stdout)
    except (TypeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"status", "error"}
        or payload.get("status") != "rejected"
    ):
        return None
    reason = payload.get("error")
    if not isinstance(reason, str) or not _GATE_REASON_RE.fullmatch(reason):
        return None
    return reason


def run_runs_backup_gate(
    venv_python: Path,
    tools_root: Path,
    port: int,
    *,
    runner: CommandRunner = subprocess.run,
    instance_token: str | None = None,
    game_path: str | None = None,
) -> dict[str, object]:
    python = _validate_python_executable(Path(venv_python))
    script = Path(tools_root) / "p0s_gate.py"
    try:
        metadata = script.lstat()
    except OSError as error:
        raise InstallerContractError("runs_backup_gate_missing") from error
    is_reparse = False
    if _is_windows_host():
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        file_attributes = getattr(metadata, "st_file_attributes", 0) or 0
        is_reparse = bool(file_attributes & reparse_flag)
    if not stat.S_ISREG(metadata.st_mode) or is_reparse:
        raise InstallerContractError("runs_backup_gate_invalid")
    command = [
        str(python),
        "-I",
        "-B",
        str(script),
        "backup-runs-v1",
        "--port",
        str(port),
    ]
    if instance_token:
        command.extend(("--instance", instance_token))
    if game_path:
        command.extend(("--game-path", game_path))
    completed = runner(
        command,
        shell=False,
        text=True,
        capture_output=True,
        timeout=300.0,
        check=False,
    )
    returncode = getattr(completed, "returncode", None)
    stdout = getattr(completed, "stdout", None)
    stderr = getattr(completed, "stderr", None)
    if (
        returncode != 0
        or not isinstance(stdout, str)
        or not isinstance(stderr, str)
        or stderr
        or len(stdout) > 1024
        or "\0" in stdout
    ):
        error = InstallerExecutionError("runs_backup_gate_failed")
        reason = _gate_refusal_reason(stdout)
        if reason is not None:
            setattr(error, "gate", reason)
        raise error
    try:
        payload = json.loads(stdout)
    except (TypeError, json.JSONDecodeError) as error:
        raise InstallerExecutionError("runs_backup_gate_invalid_output") from error
    if (
        not isinstance(payload, dict)
        or set(payload) != {"status", "source_absent"}
        or payload.get("status") != "verified"
        or not isinstance(payload.get("source_absent"), bool)
    ):
        raise InstallerExecutionError("runs_backup_gate_invalid_output")
    return payload


def _manifest_roles(manifest: object) -> set[str]:
    """Roles the pinned manifest can register. Unknown shape means both.

    A test double or a manifest from before the per-client pinning carries no
    ``entries`` mapping; both clients are assumed there, as they were.
    """
    entries = getattr(manifest, "entries", None)
    if not isinstance(entries, dict):
        return set(_CLIENT_ROLES.values())
    return set(entries)


def _select_clients(
    options: InstallerOptions,
    manifest: object,
) -> tuple[list[str], list[dict[str, str]]]:
    """Which clients to register, and why the others are left out."""
    available = {_ROLE_CLIENTS[role] for role in _manifest_roles(manifest)}
    present = {"claude": _claude_present(), "codex": _codex_present()}
    if options.clients is None:
        selected = [client for client in _CLIENT_ORDER if client in available]
        # Fix-forward #464: a client that is installed but was never pinned must
        # not be dropped silently; its native path is not known.
        unpinned = [
            client
            for client in _CLIENT_ORDER
            if present[client] and client not in available
        ]
        if unpinned:
            raise InstallerContractError(
                "installer_cli_missing",
                f"pass --{unpinned[0]}-exe PATH; {_PIN_RECIPE}",
            )
        skipped = [
            {"client": client, "reason": "not_found"}
            for client in _CLIENT_ORDER
            if client not in selected
        ]
    else:
        missing = [client for client in options.clients if client not in available]
        if missing:
            raise InstallerContractError(
                "installer_cli_missing",
                f"pass --{missing[0]}-exe PATH; {_PIN_RECIPE}",
            )
        selected = list(options.clients)
        skipped = [
            {"client": client, "reason": "not_requested"}
            for client in _CLIENT_ORDER
            if client not in selected
        ]
    if not selected:
        raise InstallerContractError(
            "installer_no_clients",
            "install Claude Code or Codex, or pass --claude-exe / --codex-exe",
        )
    return selected, skipped


def _claude_registration_present(server_name: str) -> bool:
    """Whether ~/.claude.json carries an mcpServers entry for this server."""
    path = Path.home() / ".claude.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    servers = payload.get("mcpServers") if isinstance(payload, dict) else None
    return isinstance(servers, dict) and server_name in servers


def _codex_registration_present(server_name: str) -> bool:
    """Whether ~/.codex/config.toml carries an entry the daemon can read."""
    try:
        raw = _codex_config_path().read_bytes()
    except OSError:
        return False
    try:
        build_codex_target(raw, server_name)
    except HostConfigError:
        return False
    return True


# The fields of dayz_mcp/host_config.py's _ClientRegistration, which is what
# the daemon compares across the two registrations, labelled with the flag that
# carries each one. ``--supervised``, ``--no-progressive-disclosure`` and
# ``--client-platform`` are not here: the daemon validates them but does not
# compare them across clients (client_platform is not a field).
_COMPARED_CLIENT_FIELDS = (
    ("command", "the launch command"),
    ("port", "--port"),
    ("keyfile", "--keyfile"),
    ("expected_game_version", "--expected-game-version"),
    ("require_version", "--require-version"),
    ("idle_timeout", "--idle-timeout"),
    ("enable_exec_enforce", "--enable-exec-enforce"),
    ("exec_allowlist", "--exec-allowlist"),
    ("exec_audit_path", "--exec-audit-path"),
    ("auto_spawn_daemon", "--no-daemon-autospawn"),
    ("instance", "--instance"),
    ("game_path", "--game-path"),
)


def _comparable_path(value: object) -> str:
    """One path as both sides of the comparison read it.

    The daemon canonicalizes every path it reads out of a registration
    (host_config._canonical_existing_file resolves it and expands an 8.3
    name), so two spellings of the same file must not read as two specs.
    """
    try:
        resolved = Path(str(value)).resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(str(value)))
    return os.path.normcase(str(resolved))


def _comparable_optional_path(value: object) -> str | None:
    return None if value is None else _comparable_path(value)


def _comparable_client_spec(spec: RegistrationSpec) -> dict[str, object] | None:
    """One registration as the daemon sees it, for comparing two of them.

    ``_ClientRegistration`` in dayz_mcp/host_config.py is the daemon's view,
    and ``claude != codex`` over it is what raises daemon_provenance_conflict
    (host_config.py:446). These are those fields, read with the daemon's own
    server parser so the two sides are judged by the same rules. ``None`` when
    the arguments are not a client registration at all.
    """
    from dayz_mcp.server_cli import parse_server_tail_silent

    arguments = list(spec.arguments)
    if arguments[:2] != ["-m", "dayz_mcp"]:
        return None
    parsed = parse_server_tail_silent(arguments[2:])
    namespace = parsed.namespace
    if (
        parsed.status != "parsed"
        or namespace is None
        or namespace.mode != "client"
        or not isinstance(namespace.port, int)
        or isinstance(namespace.port, bool)
        or not isinstance(namespace.keyfile, str)
        or not isinstance(namespace.idle_timeout, (int, float))
        or isinstance(namespace.idle_timeout, bool)
    ):
        return None
    return {
        "command": _comparable_path(spec.command),
        "port": namespace.port,
        "keyfile": _comparable_path(namespace.keyfile),
        "expected_game_version": namespace.expected_game_version,
        "require_version": bool(namespace.require_version),
        "idle_timeout": float(namespace.idle_timeout),
        "enable_exec_enforce": bool(namespace.enable_exec_enforce),
        "exec_allowlist": _comparable_optional_path(namespace.exec_allowlist),
        "exec_audit_path": _comparable_optional_path(namespace.exec_audit_path),
        "auto_spawn_daemon": bool(namespace.auto_spawn_daemon),
        "instance": namespace.instance,
        "game_path": _comparable_optional_path(namespace.game_path),
    }


def _registered_client_spec(
    host_path: Path, client: str, server_name: str
) -> RegistrationSpec | None:
    """The command and arguments a host config file holds for ``server_name``.

    Read from the file, not through the client CLI: a client this run leaves
    out may not even be pinned, and its file is exactly what the daemon
    resolves provenance from. ``None`` when the file is absent, holds no entry
    for this server, or holds an entry whose command and args are not both
    there.
    """
    try:
        text = host_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    # Imported here, not at module scope: install_mcp.py checks its Python
    # floor after its imports, and tomllib is what a below-floor host lacks.
    import tomllib

    try:
        if client == "claude":
            payload = json.loads(text)
            key = "mcpServers"
        else:
            payload = tomllib.loads(text)
            key = "mcp_servers"
    except (json.JSONDecodeError, tomllib.TOMLDecodeError):
        return None
    servers = payload.get(key) if isinstance(payload, dict) else None
    entry = servers.get(server_name) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return None
    command = entry.get("command")
    arguments = entry.get("args")
    if (
        not isinstance(command, str)
        or not command
        or not isinstance(arguments, list)
        or any(not isinstance(argument, str) or not argument for argument in arguments)
    ):
        return None
    return RegistrationSpec(Path(command), tuple(arguments))


def _client_entry_needs_no_change(
    host_path: Path, client: str, server_name: str, requested: RegistrationSpec
) -> bool:
    """Whether this client's file holds the requested entry and the client accepts it.

    Besides equal command and arguments, the entry must be one the daemon's own
    provenance check (``host_config._registration_from_entry``) accepts at
    startup. A file the client refuses -- an env variable, another timeout or
    type, a disabled Codex entry, an unknown key, duplicate JSON keys -- still
    has something to repair, so only this exact shape may skip the gate.
    """
    from dayz_mcp.host_config import (
        _registration_from_entry,
        _reject_duplicate_json_pairs,
        _reject_json_constant,
    )

    try:
        raw = host_path.read_bytes()
        if client == "claude":
            parsed = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_json_pairs,
                parse_constant=_reject_json_constant,
            )
            servers = parsed.get("mcpServers") if isinstance(parsed, dict) else None
        else:
            parsed = tomllib.loads(raw.decode("utf-8"))
            servers = parsed.get("mcp_servers") if isinstance(parsed, dict) else None
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        tomllib.TOMLDecodeError,
        HostConfigError,
    ):
        return False
    entry = servers.get(server_name) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    arguments = entry.get("args")
    if (
        not isinstance(command, str)
        or not command
        or not isinstance(arguments, list)
        or any(not isinstance(argument, str) or not argument for argument in arguments)
        or RegistrationSpec(Path(command), tuple(arguments)) != requested
    ):
        return False
    try:
        _registration_from_entry(
            entry,
            platform=client,
            server_name=server_name,
            expected_command=str(requested.command),
        )
    except HostConfigError:
        return False
    return True


def _divergent_client_registration(
    host_path: Path,
    client: str,
    server_name: str,
    requested: RegistrationSpec,
) -> str | None:
    """Where that client's registration and the requested one disagree.

    ``None`` when the client is not registered for this server, when it holds
    the same spec, or when its entry is not one this installer can read: an
    entry that is no client registration is nothing to compare, and the
    daemon's own refusal at startup still covers it.
    """
    registered = _registered_client_spec(host_path, client, server_name)
    if registered is None:
        return None
    registered_fields = _comparable_client_spec(registered)
    requested_fields = _comparable_client_spec(requested)
    if registered_fields is None or requested_fields is None:
        return None
    differences = [
        f"{label}: registered {registered_fields[field]!r}, "
        f"requested {requested_fields[field]!r}"
        for field, label in _COMPARED_CLIENT_FIELDS
        if registered_fields[field] != requested_fields[field]
    ]
    if not differences:
        return None
    return "; ".join(differences)


def _remove_registration_command(client: str, server_name: str) -> str:
    if client == "claude":
        return f"claude mcp remove -s user {server_name}"
    return f"codex mcp remove {server_name}"


def _refuse_divergent_client_registrations(
    options: InstallerOptions,
    venv_python: Path,
    selected: Sequence[str],
    server_name: str,
    host_paths: dict[str, Path],
) -> None:
    """Stop before the registration transaction if a client left out would differ.

    The daemon resolves its provenance from both host registrations and
    refuses to start with daemon_provenance_conflict when they differ
    (host_config.py:446). Registering only the selected client would leave
    exactly that state, and the warnings in ``register_clients`` only cover a
    *missing* registration, so compare the host files first and stop here: no
    host config and no registration journal entry is touched when this raises.
    """
    for client in _CLIENT_ORDER:
        if client in selected:
            continue
        requested = RegistrationSpec(
            venv_python, tuple(build_client_args(options, client))
        )
        differences = _divergent_client_registration(
            host_paths[client], client, server_name, requested
        )
        if differences is None:
            continue
        together = ",".join(sorted({*selected, client}, key=_CLIENT_ORDER.index))
        raise InstallerContractError(
            "installer_client_registration_conflict",
            f"{client} is already registered for {server_name} with a different "
            f"spec ({differences}), so registering only "
            f"{', '.join(selected)} would leave the daemon refusing both at "
            "startup with daemon_provenance_conflict",
            remedy=(
                f"register every client you want in one run, so all of them get "
                f"the same --port, --keyfile and paths (--clients {together}), or "
                f"remove the {client} entry "
                f"({_remove_registration_command(client, server_name)}) if this "
                f"host should register only {', '.join(selected)}"
            ),
        )


def _pending_registration_recovery(server_name: str) -> bool:
    """Whether an interrupted registration or timeout write still waits.

    The next transaction recovers both journals, so while one of them is there
    the registration has work to do even if every entry already matches.
    """
    from dayz_mcp.host_config import _default_journal_root

    try:
        registration_journal = _default_registration_journal_root() / server_name
        host_journal = _default_journal_root()
    except (InstallerContractError, HostConfigError):
        return True

    def present(path: Path) -> bool:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            # Unreadable journal path: let the transaction surface the error.
            return True
        return True

    return present(registration_journal) or present(host_journal)


def register_clients(
    options: InstallerOptions,
    venv_python: Path,
    *,
    runner: CommandRunner = subprocess.run,
) -> dict[str, object]:
    # install-mcp.ps1 passes the client executables it already resolved.
    # Pin them in this same process so --register still has one transactional
    # registration (lock, journal, recovery) and does not trust a .cmd shim.
    if options.claude_exe is not None or options.codex_exe is not None:
        pin_installer_clis(
            claude_exe=options.claude_exe,
            codex_exe=options.codex_exe,
            clients=options.clients,
            runner=runner,
        )
    manifest_path = installer_cli_manifest_path()
    fixture_path = installer_not_found_fixtures_path()
    manifest = load_installer_cli_manifest(manifest_path)
    not_found = load_installer_not_found_fixtures(fixture_path, manifest_path)
    selected, skipped = _select_clients(options, manifest)
    from dayz_mcp.server_cli import registration_name

    server_name = registration_name(options.instance_token)
    host_paths = {"claude": _claude_config_path(), "codex": _codex_config_path()}
    # A client left out of this run whose registration already differs is the
    # one case the warnings below do not cover: the daemon would refuse both
    # at startup. Refuse here, before the registration transaction runs.
    # With the installer-owned authority record (setup), the unchosen client
    # is ignored by the daemon and its entry is left untouched, so the legacy
    # rule does not apply.
    if not options.daemon_authority:
        _refuse_divergent_client_registrations(
            options, venv_python, selected, server_name, host_paths
        )
    warnings: list[dict[str, str]] = []
    # The daemon resolves its provenance from the two host registrations and
    # refuses without the Claude one (sealed host_config); with a Codex
    # config.toml present it also refuses without the Codex registration. Say
    # so at install time instead of letting the client fail at startup.
    if "codex" in selected and "claude" not in selected:
        if not _claude_registration_present(server_name):
            warnings.append(
                {
                    "code": "daemon_provenance_incomplete",
                    "detail": (
                        "the daemon requires a Claude Code registration on this "
                        "host today; a Codex-only install registers but the MCP "
                        "client stops at startup until Claude Code is registered too"
                    ),
                }
            )
    if "claude" in selected and "codex" not in selected:
        if _codex_config_path().exists() and not _codex_registration_present(
            server_name
        ):
            warnings.append(
                {
                    "code": "daemon_provenance_incomplete",
                    "detail": (
                        f"~/.codex/config.toml exists without a {server_name} entry, "
                        "so the daemon requires the Codex registration; register "
                        "Codex too (or remove that file) or the MCP client stops "
                        "at startup"
                    ),
                }
            )
    provider = CliRegistrationProvider(
        manifest,
        not_found,
        runner=runner,
        server_name=server_name,
    )
    desired: dict[str, RegistrationSpec] = {}
    host_configs: list[Path] = []
    for client in selected:
        desired[_CLIENT_ROLES[client]] = RegistrationSpec(
            venv_python, tuple(build_client_args(options, client))
        )
        host_configs.append(host_paths[client])
    # Nothing to change (every selected client holds this run's entry, and one
    # the client accepts at startup) and no interrupted registration to
    # recover: the gate and the transaction have no work, and the gate would
    # refuse while an MCP client has the daemon open.
    if all(
        _client_entry_needs_no_change(
            host_paths[client], client, server_name, desired[_CLIENT_ROLES[client]]
        )
        for client in selected
    ) and not _pending_registration_recovery(server_name):
        return {"clients": selected, "skipped": skipped, "warnings": warnings}
    run_runs_backup_gate(
        venv_python,
        options.tools_root,
        options.port,
        runner=runner,
        instance_token=options.instance_token,
        game_path=options.game_path,
    )
    selected_name = registration_name(options.instance_token)
    if selected_name != "dayz-mcp":
        register_transaction(
            provider,
            desired,
            host_configs=tuple(host_configs),
            allow_option_removal=options.allow_option_removal,
            managed_options=options.managed_options,
            server_name=selected_name,
        )
    else:
        register_transaction(
            provider,
            desired,
            host_configs=tuple(host_configs),
            allow_option_removal=options.allow_option_removal,
            managed_options=options.managed_options,
        )
    return {"clients": selected, "skipped": skipped, "warnings": warnings}


def run_installer(
    options: InstallerOptions,
    *,
    base_python: Path,
    runner: CommandRunner = subprocess.run,
    token_factory: Callable[[], str] = lambda: secrets.token_urlsafe(32),
) -> dict[str, object]:
    from dayz_mcp.server_cli import (
        InstanceSelectionError,
        bind_instance_context,
        reject_conflicting_environment,
    )

    try:
        bind_instance_context(
            options.instance_token, options.game_path, replace=True
        )
        reject_conflicting_environment(options.instance_token, options.port)
    except InstanceSelectionError as error:
        raise InstallerContractError(error.code) from error
    runtime = install_runtime(
        options,
        base_python=base_python,
        runner=runner,
        token_factory=token_factory,
    )
    venv_value = runtime.get("venv_python")
    if not isinstance(venv_value, str) or not venv_value:
        raise InstallerExecutionError("runtime_install_result_invalid")
    venv_python = Path(venv_value)
    if not options.register:
        return {
            "status": "installed",
            "registered": False,
            "venv_python": str(venv_python),
        }

    report = register_clients(options, venv_python, runner=runner)
    return {
        "status": "installed_and_registered",
        "registered": True,
        "clients": report["clients"],
        "skipped": report["skipped"],
        "warnings": report["warnings"],
        "venv_python": str(venv_python),
    }


def _public_installer_error_code(error: BaseException) -> str:
    """Identifier the installer prints. A path falls back to ``installer_failed``.

    ``OSError(errno, "registration_lock_open_failed")`` keeps the name in
    ``strerror``; ``str(error)`` wraps it with the errno and would otherwise
    collapse to ``installer_failed``.
    """
    code = getattr(error, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_:-]+", code):
        return code
    strerror = getattr(error, "strerror", None)
    if isinstance(strerror, str) and re.fullmatch(r"[A-Za-z0-9_:-]+", strerror):
        return strerror
    text = str(error)
    if re.fullmatch(r"[A-Za-z0-9_:-]+", text):
        return text
    return "installer_failed"


def _ensure_posix_localappdata() -> None:
    if _is_windows_host():
        return
    from dayz_mcp.linux_compat import ensure_localappdata

    ensure_localappdata()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        _ensure_posix_localappdata()
        options = parse_args(argv)
        if options.pin_clis:
            entries = pin_installer_clis(
                claude_exe=options.claude_exe,
                codex_exe=options.codex_exe,
                clients=options.clients,
            )
            for entry in entries:
                print(f"{entry.role} {entry.path} {entry.bytes} {entry.sha256}")
            return 0
        result = run_installer(
            options,
            base_python=Path(sys.executable),
        )
        named = options.instance_token is not None
        pack_kwargs: dict[str, object] = {
            "sync": bool(options.register) and not named,
            "python_executable": Path(str(result["venv_python"])),
        }
        if named:
            pack_kwargs["owner"] = options.instance_token
        result["knowledge_pack"] = (
            {"status": "skipped"}
            if options.skip_knowledge_pack
            else install_knowledge_pack(**pack_kwargs)
        )
    except (
        InstallerContractError,
        InstallerExecutionError,
        KnowledgePackError,
        OSError,
        ValueError,
    ) as error:
        code = _public_installer_error_code(error)
        payload: dict[str, str] = {"status": "error", "error": code}
        remedy = getattr(error, "remedy", None)
        if isinstance(remedy, str) and remedy:
            payload["remedy"] = remedy
        detail = str(error)
        if detail and detail != code:
            payload["detail"] = detail
        print(
            json.dumps(payload, sort_keys=True),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
