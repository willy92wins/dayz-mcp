"""Installed-wheel setup: find the local game, check the halves, register."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import ntpath
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import install_mcp
from dayz_mcp import (
    app_virtualization,
    dayz_tools_paths,
    host_config,
    launcher_registry,
    starter_project,
    windows_launcher,
)
from dayz_mcp.host_config import HostConfigError
from dayz_mcp.install_layout import installed_venv_root
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.server_cli import (
    InstanceSelectionError,
    bind_instance_context,
    registration_name,
    reject_conflicting_environment,
)

WORKSHOP_APP_ID = "221100"
WORKSHOP_ITEM_ID = "3846741037"

_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[{}]')


def _wheel_version_path() -> Path:
    return Path(__file__).resolve().parent / "VERSION.json"


def workshop_item_root(
    registry: Callable[[str, str, str], str | None] | None = None,
) -> Path | None:
    if WORKSHOP_ITEM_ID == "":
        return None
    reader = dayz_tools_paths.read_registry_string if registry is None else registry
    steam_root: Path | None = None
    for hive, subkey, value in dayz_tools_paths.REGISTRY_STEAM_KEYS:
        raw = reader(hive, subkey, value)
        if not raw:
            continue
        candidate = Path(raw)
        try:
            has_folders = (candidate / "steamapps" / "libraryfolders.vdf").is_file()
        except OSError:
            has_folders = False
        if has_folders:
            steam_root = candidate
            break
    if steam_root is None:
        return None
    library_root = _read_libraryfolders(steam_root / "steamapps" / "libraryfolders.vdf")
    if library_root is None:
        return None
    return (
        library_root
        / "steamapps"
        / "workshop"
        / "content"
        / WORKSHOP_APP_ID
        / WORKSHOP_ITEM_ID
    )


def _emit(payload: dict[str, object]) -> int:
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload.get("ok") is True else 2


def _reject(missing: list[dict[str, object]]) -> int:
    return _emit({"error": missing[0], "missing": missing, "ok": False})


def _unquote(token: str) -> str:
    inner = token[1:-1]
    return inner.replace("\\\\", "\\").replace('\\"', '"')


def _parse_vdf_block(tokens: list[str], index: int) -> tuple[dict[str, object], int]:
    result: dict[str, object] = {}
    while index < len(tokens):
        token = tokens[index]
        if token == "}":
            return result, index + 1
        if token == "{" or not token.startswith('"'):
            raise ValueError("invalid_vdf")
        key = _unquote(token)
        index += 1
        if index >= len(tokens):
            raise ValueError("invalid_vdf")
        if tokens[index] == "{":
            value, index = _parse_vdf_block(tokens, index + 1)
            result[key] = value
        elif tokens[index].startswith('"'):
            result[key] = _unquote(tokens[index])
            index += 1
        else:
            raise ValueError("invalid_vdf")
    raise ValueError("invalid_vdf")


def _read_libraryfolders(path: Path) -> Path | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    tokens = _TOKEN_RE.findall(text)
    # Anything outside quoted strings and braces is another format.
    if _TOKEN_RE.sub("", text).strip():
        return None
    try:
        if not tokens or not tokens[0].startswith('"'):
            return None
        root_key = _unquote(tokens[0])
        if root_key.casefold() != "libraryfolders" or len(tokens) < 2 or tokens[1] != "{":
            return None
        libraries, index = _parse_vdf_block(tokens, 2)
        if index != len(tokens):
            return None
    except (ValueError, IndexError):
        return None
    for library in libraries.values():
        if not isinstance(library, dict):
            continue
        library_path: object = None
        apps: object = None
        for key, value in library.items():
            if key.casefold() == "path":
                library_path = value
            elif key.casefold() == "apps":
                apps = value
        if isinstance(library_path, str) and isinstance(apps, dict) and WORKSHOP_APP_ID in apps:
            return Path(library_path)
    return None


def _version_key(version: str) -> tuple[int, ...] | None:
    parts = version.split(".")
    if not parts or any(not part.isdecimal() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _compare_versions(item_version: str, wheel_version: str) -> str:
    item_key = _version_key(item_version)
    wheel_key = _version_key(wheel_version)
    if item_key is None or wheel_key is None:
        return "differs"
    size = max(len(item_key), len(wheel_key))
    item_padded = item_key + (0,) * (size - len(item_key))
    wheel_padded = wheel_key + (0,) * (size - len(wheel_key))
    if item_padded > wheel_padded:
        return "item_ahead"
    if item_padded < wheel_padded:
        return "item_behind"
    return "differs"


def _read_version_json(path: Path) -> dict[str, object] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get("version"), str) or not isinstance(payload.get("pbo_sha256"), str):
        return None
    return payload


def _first_file_on_path(name: str) -> Path | None:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        candidate = Path(entry) / name
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def find_native_cli(role: str) -> Path | None:
    """First native x64 ``ROLE.exe`` on the PATH or behind its ``ROLE.cmd`` shim; for codex, also under ``node_modules\\@openai\\codex`` beside that shim, where npm leaves it."""
    expected = f"{role}.exe"
    candidates: list[Path] = []
    found_exe = _first_file_on_path(expected)
    if found_exe is not None:
        candidates.append(found_exe)
    found_cmd = _first_file_on_path(f"{role}.cmd")
    if found_cmd is not None:
        shim = found_cmd
        candidates.append(shim.parent / expected)
        try:
            shim_text = shim.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            shim_text = ""
        pattern = re.compile(
            r"[A-Za-z]:\\[^\"\r\n|<>]*\\" + re.escape(role) + r"\.exe",
            re.IGNORECASE,
        )
        for match in pattern.finditer(shim_text):
            candidates.append(Path(match.group(0)))
        if role == "codex":
            npm_root = shim.parent / "node_modules" / "@openai" / "codex"
            try:
                candidates.extend(sorted(npm_root.rglob(expected)))
            except OSError:
                pass
    for candidate in candidates:
        if candidate.name.casefold() != expected.casefold():
            continue
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue
        try:
            install_mcp._validate_x64_pe(candidate)
        except (install_mcp.InstallerContractError, OSError, ValueError):
            continue
        return candidate.resolve()
    return None


def _resolve_cli(role: str, explicit: str | None) -> Path | None:
    if explicit is None:
        return find_native_cli(role)
    candidate = Path(explicit)
    if candidate.name.casefold() != f"{role}.exe":
        return None
    try:
        if not candidate.is_file():
            return None
        install_mcp._validate_x64_pe(candidate)
    except (install_mcp.InstallerContractError, OSError, ValueError):
        return None
    return candidate.resolve()


_CLIENT_ORDER = ("claude", "codex")


def _parse_clients_option(value: str) -> tuple[str, ...] | None:
    """Parse ``--clients`` (claude, codex, claude,codex) into canonical order."""
    requested: list[str] = []
    for raw in value.split(","):
        client = raw.strip().casefold()
        if not client or client not in _CLIENT_ORDER:
            return None
        if client not in requested:
            requested.append(client)
    if not requested:
        return None
    return tuple(client for client in _CLIENT_ORDER if client in requested)


def _claude_entry_present(home_dir: Path | None, server_name: str) -> bool:
    """True when ~/.claude.json already carries a dayz-mcp entry for this server."""
    if home_dir is None:
        return False
    path = home_dir / ".claude.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return False
    servers = payload.get("mcpServers") if isinstance(payload, dict) else None
    return isinstance(servers, dict) and server_name in servers


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dayz-mcp setup", allow_abbrev=False)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--instance", default=None)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--steam", default=None)
    parser.add_argument("--dayz", default=None)
    parser.add_argument("--item", default=None)
    parser.add_argument("--server-profiles", default=None)
    parser.add_argument("--client-profiles", default=None)
    parser.add_argument("--claude-exe", default=None)
    parser.add_argument("--codex-exe", default=None)
    parser.add_argument(
        "--clients",
        default=None,
        help=(
            "Comma-separated MCP clients to register: claude, codex or "
            "claude,codex. Omitted: every client whose CLI or config entry is found."
        ),
    )
    parser.add_argument(
        "--project-mod",
        default=None,
        help=(
            "DayZ project mod name for the launcher policy setup writes when "
            "--project-source is also given."
        ),
    )
    parser.add_argument(
        "--project-source",
        default=None,
        help=(
            "Existing project source folder for the launcher policy setup "
            "writes when --project-mod is also given."
        ),
    )
    parser.add_argument(
        "--project-dev-root",
        default=None,
        help=(
            "Optional dev_root folder for the launcher policy (default: "
            "%%LOCALAPPDATA%%\\DayZ_MCP\\dayz-test-dev\\<project-mod>)."
        ),
    )
    parser.add_argument(
        "--allow-packaged-shell",
        action="store_true",
        help=(
            "Continue even when setup runs inside a packaged app (MSIX) whose "
            "%%LOCALAPPDATA%% and registry are virtualized for that app alone."
        ),
    )
    return parser


_JOURNAL_PATHS = (
    "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction and "
    "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction"
)

# Gate refusals that mean dayz-mcp itself is running on this machine: an MCP
# client has the daemon open, or the daemon has not ended yet.
_RUNS_BACKUP_GATE_RUNNING_REASONS = frozenset(
    {"listener_present", "dayz_mcp_process_present"}
)
_RUNS_BACKUP_GATE_RUNNING_REMEDY = (
    "dayz-mcp is running on this machine: an MCP client has it open, or its "
    "daemon has not ended yet. Close the MCP clients that use it, wait until "
    "the daemon ends (it ends by itself some time after the last client and "
    "the last game), then run dayz-mcp setup --json again"
)
# Gate refusals that mean setup could not read some process on this machine.
_RUNS_BACKUP_GATE_PROCESS_SCAN_REASONS = frozenset(
    {"process_scan_incomplete", "process_scan_failed"}
)
_RUNS_BACKUP_GATE_PROCESS_SCAN_REMEDY = (
    "setup could not read one of the Python or DayZ processes on this "
    "machine, so it cannot tell whether dayz-mcp is open. Close the Python "
    "programs and the DayZ servers that run as administrator or as a "
    "service, or restart the computer, then run dayz-mcp setup --json again"
)

_PHASE_TWO_REMEDIES: dict[str, str] = {
    "registration_transaction_failed": (
        "the client registration or the host config write failed and was rolled "
        "back. Check that %USERPROFILE%\\.claude.json and %USERPROFILE%\\.codex\\"
        "config.toml are writable and not open in another program, read the "
        "journal under " + _JOURNAL_PATHS + " for the failed step, then run "
        "dayz-mcp setup --json again"
    ),
    "registration_config_transaction_failed": (
        "writing the seven-day tool timeout into ~/.claude.json or ~/.codex/"
        "config.toml failed and was rolled back. Close the MCP clients, check "
        "both files are writable, read the journal under "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction, then run "
        "dayz-mcp setup --json again"
    ),
    "registration_rollback_failed": (
        "the installation failed and rolling the client registrations back also "
        "failed. The journal is kept under %LOCALAPPDATA%\\DayZ_MCP\\"
        "registration-transaction: inspect it, put back your backup of "
        "~/.claude.json and ~/.codex/config.toml if an entry was left changed, "
        "then run dayz-mcp setup --json again"
    ),
    "registration_rollback_conflict": (
        "another program changed the dayz-mcp entry while the installation was "
        "rolling back, so nothing was overwritten. Check `claude mcp get "
        "dayz-mcp` and `codex mcp get dayz-mcp --json`, remove the entry with "
        "`claude mcp remove -s user dayz-mcp` / `codex mcp remove dayz-mcp` or "
        "restore your backup, then run dayz-mcp setup --json again; the "
        "journal is under " + _JOURNAL_PATHS
    ),
    "registration_rollback_preserved_foreign_edit": (
        "another program changed the dayz-mcp registration while the install "
        "ran and its entry was kept. Remove it (claude mcp remove -s user "
        "dayz-mcp; codex mcp remove dayz-mcp) or put back the registration you "
        "had; the journal under %LOCALAPPDATA%\\DayZ_MCP\\registration-"
        "transaction is what protects it. See QUICKSTART.md, 'Interrupted "
        "install'."
    ),
    "registration_rollback_verify_failed": (
        "rolling back the Claude or Codex registration did not read back as the "
        "previous entry. Check `claude mcp get dayz-mcp` and `codex mcp get "
        "dayz-mcp --json`, put back your backup if needed, then run "
        "dayz-mcp setup --json again; the journal is under "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction"
    ),
    "registration_rollback_config_conflict": (
        "another program changed the Claude or Codex config while the install "
        "was rolling back, so setup did not overwrite it with the pre-install "
        "snapshot kept in the registration journal under "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction. The rollback had "
        "already re-added the previous dayz-mcp entry through the CLI, which "
        "drops options the CLI does not know (for example tool_timeout_sec or "
        "timeout): check that config, put those options back or restore your "
        "backup, then run dayz-mcp setup --json again. Check no other "
        "dayz-mcp setup is running (no process holds "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock) before "
        "touching the journal: the next run restores the snapshot before "
        "releasing it"
    ),
    "registration_host_config_foreign_edit": (
        "another program changed the client config file while setup wrote the "
        "tool timeouts. Its edit was kept as it is and nothing was "
        "overwritten; the registration was rolled back to the one you had and "
        "the stale journals were released. Run dayz-mcp setup --json again. "
        "See QUICKSTART.md, 'Interrupted install'."
    ),
    "registration_rollback_config_write_failed": (
        "the install could not write back the previous Claude or Codex config "
        "while rolling back (the file may be open in another program). Close "
        "the MCP clients, then run dayz-mcp setup --json again: the "
        "pre-install snapshot stays in the registration journal under "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction and the next run "
        "restores it before releasing the journal"
    ),
    "registration_config_rollback_failed": (
        "restoring the Claude or Codex config during rollback failed (the file "
        "may be locked). Close the MCP clients, check %USERPROFILE%\\.claude.json "
        "and %USERPROFILE%\\.codex\\config.toml, and keep the journal under "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction; then run "
        "dayz-mcp setup --json again"
    ),
    "registration_config_rollback_conflict": (
        "another program changed ~/.claude.json or ~/.codex/config.toml while "
        "setup was rolling back the timeout write, so that file was left as it "
        "is and the journal was kept under "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction. Close the MCP "
        "clients, restore your backup or put the original contents back so the "
        "files match what the journal recorded; the next dayz-mcp setup "
        "releases the journal automatically. If you must remove it by hand, "
        "first check no other dayz-mcp setup is running (no process holds "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock), then delete "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction and run "
        "dayz-mcp setup --json again"
    ),
    "registration_recovery_conflict": (
        "an interrupted setup left a journal under "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction (one server "
        "subfolder) or %LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction that "
        "no longer matches the config files or the registration, so nothing "
        "was overwritten. Put the files back to what the journal records; the "
        "next run releases the journal automatically. If you must clear it by "
        "hand, first check no other dayz-mcp setup is running (no process "
        "holds %LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock), then "
        "delete only the server's folder under "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction and "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction, and run "
        "dayz-mcp setup --json again. See QUICKSTART.md, 'Interrupted install'."
    ),
    "registration_recovery_restore_failed": (
        "writing the recovered original Claude or Codex config failed. Close the "
        "MCP clients, read the journal under %LOCALAPPDATA%\\DayZ_MCP\\"
        "registration-transaction, then run dayz-mcp setup --json again"
    ),
    "registration_preserved_foreign_edit": (
        "another program changed the dayz-mcp registration while the install "
        "ran and its entry was kept. Remove it (claude mcp remove -s user "
        "dayz-mcp; codex mcp remove dayz-mcp) or put back the registration you "
        "had; the journal is under %LOCALAPPDATA%\\DayZ_MCP\\registration-"
        "transaction. See QUICKSTART.md, 'Interrupted install'."
    ),
    "registration_journal_invalid": (
        "the registration journal under %LOCALAPPDATA%\\DayZ_MCP\\registration-"
        "transaction is unreadable or from an unknown format. Do not delete the "
        "config files: move that journal folder aside, check ~/.claude.json and "
        "~/.codex/config.toml, then run dayz-mcp setup --json again"
    ),
    "registration_journal_owner_mismatch": (
        "the registration journal under %LOCALAPPDATA%\\DayZ_MCP\\registration-"
        "transaction belongs to another server name or install. Run that "
        "install again with its own --instance name; if that install is really "
        "gone and the journal must go, first check no other dayz-mcp setup is "
        "running (no process holds "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock), then delete "
        "only the server's folder under "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction and run "
        "dayz-mcp setup --json again"
    ),
    "registration_journal_cleanup_failed": (
        "the timeout write failed before any config file was changed, and "
        "setup could not remove its leftover journal folder under "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction. Close the MCP clients, "
        "check that folder is writable and not open in another program, then "
        "run dayz-mcp setup --json again. If you must remove it by hand, first "
        "check no other dayz-mcp setup is running (no process holds "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock), then delete "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction"
    ),
    "registration_journal_unavailable": (
        "LOCALAPPDATA is missing or not writable, so setup has nowhere to keep "
        "its registration journal. Run setup from a normal Windows session "
        "with LOCALAPPDATA set to %USERPROFILE%\\AppData\\Local, then run "
        "dayz-mcp setup --json again"
    ),
    "registration_journal_write_failed": (
        "setup could not write its journal under %LOCALAPPDATA%\\DayZ_MCP\\"
        "registration-transaction. Check that folder is writable and not open "
        "by another program, then run dayz-mcp setup --json again"
    ),
    "registration_journal_acl_failed": (
        "setup could not restrict permissions on %LOCALAPPDATA%\\DayZ_MCP\\"
        "registration-transaction. Check your user owns %LOCALAPPDATA%\\DayZ_MCP, "
        "then run dayz-mcp setup --json again"
    ),
    "registration_config_busy": (
        "~/.claude.json or ~/.codex/config.toml could not be opened because "
        "another program holds it. Close Claude Code, Codex and any editor with "
        "those files open, then run dayz-mcp setup --json again"
    ),
    "registration_config_concurrent_edit": (
        "another program edited ~/.claude.json or ~/.codex/config.toml during "
        "setup, so nothing was overwritten. Close the MCP clients and retry "
        "dayz-mcp setup --json; check the journal under "
        "%LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction if it persists"
    ),
    "registration_config_drift": (
        "~/.claude.json or ~/.codex/config.toml changed while setup was "
        "starting. Close the MCP clients so they do not rewrite it, then run "
        "dayz-mcp setup --json again"
    ),
    "registration_config_verify_failed": (
        "the timeout write did not read back as written. Check "
        "%USERPROFILE%\\.claude.json and %USERPROFILE%\\.codex\\config.toml, "
        "keep the journal under %LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction "
        "if it exists, then run dayz-mcp setup --json again"
    ),
    "registration_config_read_failed": (
        "setup could not read ~/.claude.json or ~/.codex/config.toml. Check "
        "both files are readable by your user (or delete a broken one after "
        "backing it up), then run dayz-mcp setup --json again"
    ),
    "registration_config_write_failed": (
        "setup could not write ~/.claude.json or ~/.codex/config.toml. Close "
        "the MCP clients, check the files are not read-only, then run "
        "dayz-mcp setup --json again"
    ),
    "registration_config_io_failed": (
        "a read or write of ~/.claude.json or ~/.codex/config.toml failed. "
        "Close programs holding them, check disk permissions, then run "
        "dayz-mcp setup --json again"
    ),
    "registration_config_paths_conflict": (
        "~/.claude.json and ~/.codex/config.toml point at the same file. "
        "Restore the two separate files (or fix the HOME/USERPROFILE override), "
        "then run dayz-mcp setup --json again"
    ),
    "registration_busy": (
        "another dayz-mcp install or setup is running (or left its lock, see "
        "%LOCALAPPDATA%\\DayZ_MCP\\registration-transaction.lock). Wait for it "
        "or close the installer holding it, then run dayz-mcp setup --json again"
    ),
    "registration_probe_failed": (
        "the Claude or Codex CLI did not answer `mcp get dayz-mcp`, or the entry "
        "has something that dayz-mcp did not write. Run `claude mcp get dayz-mcp` "
        "and `codex mcp get dayz-mcp --json` by hand. If the CLI does not answer, "
        "reinstall or update it; if the entry has something that dayz-mcp did "
        "not write, remove it by hand (`claude mcp remove -s user dayz-mcp`, "
        "`codex mcp remove dayz-mcp`) and run dayz-mcp setup --json again"
    ),
    "registration_probe_ambiguous": (
        "the Claude or Codex CLI printed an unexpected answer to `mcp get`. "
        "Run `claude mcp get dayz-mcp` and `codex mcp get dayz-mcp --json` by "
        "hand and remove or fix the entry, then run dayz-mcp setup --json again"
    ),
    "registration_add_failed": (
        "the Claude or Codex CLI refused `mcp add`. Run `claude mcp list` / "
        "`codex mcp list`, close the clients so they are not editing their "
        "config, then run dayz-mcp setup --json again"
    ),
    "registration_remove_failed": (
        "the Claude or Codex CLI refused `mcp remove`. Run `claude mcp list` / "
        "`codex mcp list`, close the clients and retry dayz-mcp setup --json"
    ),
    "registration_verify_mismatch": (
        "the registration read back differently than written. Check `claude mcp "
        "get dayz-mcp` and `codex mcp get dayz-mcp --json`, remove any stale "
        "entry (claude mcp remove -s user dayz-mcp; codex mcp remove dayz-mcp), "
        "then run dayz-mcp setup --json again"
    ),
    "invalid_registration_contract": (
        "setup built an invalid registration; report this with the output of "
        "dayz-mcp setup --json and reinstall the dayz-mcp wheel of this release"
    ),
    "invalid_registration_cli_result": (
        "the Claude or Codex CLI returned an unreadable result. Reinstall or "
        "update that CLI, then run dayz-mcp setup --json again"
    ),
    "invalid_registration_name": (
        "the --instance name cannot be used as a registration name. Use lowercase "
        "letters, digits and dashes (for example --instance work), then run "
        "dayz-mcp setup --json again"
    ),
    "invalid_registration_role": (
        "a client that setup did not pin was needed for registration. Install "
        "both Claude Code and Codex (or pass --claude-exe / --codex-exe), then "
        "run dayz-mcp setup --json again"
    ),
    "invalid_registration_spec": (
        "setup built an invalid MCP registration; reinstall the dayz-mcp wheel "
        "of this release, then run dayz-mcp setup --json again"
    ),
    "invalid_registration_provider_contract": (
        "the installer CLI manifest is inconsistent with its fixtures. Delete "
        "%LOCALAPPDATA%\\DayZ_MCP\\security\\installer-cli-manifest-v1.json and "
        "installer-not-found-fixtures-v1.json, then run dayz-mcp setup --json again"
    ),
    "invalid_host_config_contract": (
        "setup passed an invalid host config list; reinstall the dayz-mcp wheel "
        "of this release and run dayz-mcp setup --json again"
    ),
    "relative_journal_root": (
        "the journal root must be an absolute path; run setup without a relative "
        "override (it uses %LOCALAPPDATA%\\DayZ_MCP\\registration-transaction)"
    ),
    "relative_host_journal_root": (
        "the host journal root must be an absolute path; run setup without a "
        "relative override (it uses %LOCALAPPDATA%\\DayZ_MCP\\host-config-transaction)"
    ),
    "invalid_registration_lock_timeout": (
        "the registration lock timeout is invalid; run setup with the default "
        "and without overriding it"
    ),
    "installer_cli_missing": (
        "a native Claude Code or Codex CLI was not found. Install the missing "
        "CLI, or pass --claude-exe PATH / --codex-exe PATH, then run "
        "dayz-mcp setup --json again"
    ),
    "invalid_clients": (
        "the --clients list is not valid. Pass a comma-separated subset of "
        "claude and codex (for example --clients codex or --clients "
        "claude,codex), then run dayz-mcp setup --json again"
    ),
    "daemon_authority_write_failed": (
        "setup could not write the daemon authority record under "
        "%LOCALAPPDATA%\\DayZ_MCP\\daemon-authority. Check the folder is "
        "writable and not open in another program, then run "
        "dayz-mcp setup --json again"
    ),
    "daemon_authority_acl_failed": (
        "setup could not restrict permissions on the daemon authority folder "
        "(SYSTEM and your user only), so the daemon will not trust a record "
        "written there. Delete the folder "
        "%LOCALAPPDATA%\\DayZ_MCP\\daemon-authority (or, for a named "
        "instance, %LOCALAPPDATA%\\DayZ_MCP_<instance>\\daemon-authority) "
        "and then run dayz-mcp setup --json again"
    ),
    "installer_no_clients": (
        "no MCP client was found. Install Claude Code or Codex (or pass "
        "--claude-exe / --codex-exe PATH), then run dayz-mcp setup --json again"
    ),
    "installer_cli_not_native_exe": (
        "the CLI path is not a native .exe. Pass the native claude.exe or "
        "codex.exe (behind the npm .cmd shim, look under node_modules\\@openai\\"
        "codex), then run dayz-mcp setup --json again"
    ),
    "installer_cli_role_path_mismatch": (
        "the CLI file name does not match its role. Pass ...\\claude.exe with "
        "--claude-exe and ...\\codex.exe with --codex-exe, then run "
        "dayz-mcp setup --json again"
    ),
    "installer_cli_manifest_missing": (
        "the pinned CLI manifest is missing. Run `dayz-mcp setup --json` again "
        "(it re-pins the CLIs) or `python install_mcp.py --pin-clis` from the "
        "wheel, after installing Claude Code and Codex"
    ),
    "installer_cli_hash_drift": (
        "the pinned Claude or Codex CLI changed since it was pinned (an auto-"
        "update). Re-run dayz-mcp setup --json to pin the new binary, or "
        "reinstall the CLI if it was modified unexpectedly"
    ),
    "installer_cli_byte_drift": (
        "the pinned Claude or Codex CLI changed since it was pinned. Re-run "
        "dayz-mcp setup --json to pin it again, or reinstall the CLI"
    ),
    "runs_backup_gate_failed": (
        "the runs backup gate could not verify the runs backup. Check that "
        "%LOCALAPPDATA%\\DayZ_MCP (or, for a named instance, "
        "%LOCALAPPDATA%\\DayZ_MCP_<instance>) is writable and that no other "
        "dayz-mcp setup is running, then run dayz-mcp setup --json again"
    ),
    "runs_backup_gate_invalid": (
        "the runs backup gate script is not a normal file. Reinstall the "
        "dayz-mcp wheel of this release, then run dayz-mcp setup --json again"
    ),
    "runs_backup_gate_missing": (
        "the runs backup gate script is missing from the wheel. Reinstall the "
        "dayz-mcp wheel of this release, then run dayz-mcp setup --json again"
    ),
    "runs_backup_gate_invalid_output": (
        "the runs backup gate returned unexpected output. Run "
        "`python tools\\p0s_gate.py backup-runs-v1 --port 8765` from the wheel's "
        "tools folder to see why, fix what it reports, then run "
        "dayz-mcp setup --json again"
    ),
    "keyfile_unreadable": (
        "the keyfile under %LOCALAPPDATA%\\DayZ_MCP cannot be read. Check its "
        "permissions for your user, or delete it to let setup create a new one, "
        "then run dayz-mcp setup --json again"
    ),
    "keyfile_write_failed": (
        "setup could not write %LOCALAPPDATA%\\DayZ_MCP\\dayz_mcp.key. Check the "
        "folder is writable and not open in another program, then run "
        "dayz-mcp setup --json again"
    ),
    "keyfile_permissions_unsafe": (
        "the keyfile permissions are too open. Delete %LOCALAPPDATA%\\DayZ_MCP\\"
        "dayz_mcp.key so setup recreates it restricted to your user, then run "
        "dayz-mcp setup --json again"
    ),
    "keyfile_path_invalid": (
        "the keyfile path must name a file. Use the default keyfile location "
        "(%LOCALAPPDATA%\\DayZ_MCP\\dayz_mcp.key) and re-run dayz-mcp setup --json"
    ),
    "key_generation_failed": (
        "Python could not generate the key. Check your Python installation and "
        "re-run dayz-mcp setup --json"
    ),
    "empty_keyfile": (
        "the keyfile exists but is empty. Delete %LOCALAPPDATA%\\DayZ_MCP\\"
        "dayz_mcp.key so setup writes a new key, then run dayz-mcp setup --json "
        "again and restart the MCP clients"
    ),
    "config_write_failed": (
        "setup could not write dayz_mcp.json into the profiles folder. Check "
        "%LOCALAPPDATA%\\DayZ_MCP\\profiles is writable, then run "
        "dayz-mcp setup --json again"
    ),
    "local_app_data_missing": (
        "LOCALAPPDATA is not set. Run setup from a normal Windows session "
        "(cmd.exe or PowerShell) where %LOCALAPPDATA% is %USERPROFILE%\\AppData\\Local"
    ),
    "installer_failed": (
        "setup failed with an unclassified installer error. Re-run "
        "dayz-mcp setup --json, and if it persists read the journals under "
        + _JOURNAL_PATHS
    ),
    "missing_claude_dayz_mcp": (
        "after registration ~/.claude.json has no mcpServers.dayz-mcp entry. "
        "Check `claude mcp get dayz-mcp`, restore your backup of ~/.claude.json "
        "if it was edited, then run dayz-mcp setup --json again"
    ),
    "missing_codex_dayz_mcp": (
        "after registration ~/.codex/config.toml has no [mcp_servers.dayz-mcp] "
        "section. Check `codex mcp get dayz-mcp --json`, restore your backup of "
        "~/.codex/config.toml, then run dayz-mcp setup --json again"
    ),
    "invalid_claude_config": (
        "~/.claude.json is not a valid JSON object. Restore it from your backup "
        "(or fix the syntax), then run dayz-mcp setup --json again"
    ),
    "invalid_codex_config": (
        "~/.codex/config.toml is not valid TOML. Restore it from your backup (or "
        "fix the syntax), then run dayz-mcp setup --json again"
    ),
    "ambiguous_claude_registration": (
        "`claude mcp get` printed duplicate fields for dayz-mcp. Remove the "
        "entry (claude mcp remove -s user dayz-mcp) and run "
        "dayz-mcp setup --json again"
    ),
    "ambiguous_codex_dayz_mcp": (
        "~/.codex/config.toml has more than one [mcp_servers.dayz-mcp] section. "
        "Remove the duplicate section (keep your original keys), then run "
        "dayz-mcp setup --json again"
    ),
    "ambiguous_codex_timeout": (
        "the [mcp_servers.dayz-mcp] section in ~/.codex/config.toml has more "
        "than one tool_timeout_sec line. Leave a single one (or remove it), then "
        "run dayz-mcp setup --json again"
    ),
    "unsupported_claude_registration": (
        "the existing Claude dayz-mcp registration uses options setup does not "
        "manage. Check `claude mcp get dayz-mcp`; remove it (claude mcp remove "
        "-s user dayz-mcp) or update Claude Code, then run dayz-mcp setup --json "
        "again"
    ),
    "unsupported_codex_registration": (
        "the existing Codex dayz-mcp registration uses options setup does not "
        "manage. Check `codex mcp get dayz-mcp --json`; remove it (codex mcp "
        "remove dayz-mcp) or update Codex, then run dayz-mcp setup --json again"
    ),
    "daemon_provenance_conflict": (
        "the Claude and Codex dayz-mcp registrations disagree, so the daemon "
        "will refuse to start. Check `claude mcp get dayz-mcp` and `codex mcp "
        "get dayz-mcp --json`, register both in one run with the same paths "
        "(or remove one with claude mcp remove -s user dayz-mcp / codex mcp "
        "remove dayz-mcp), then run dayz-mcp setup --json again"
    ),
    "daemon_provenance_incomplete": (
        "one MCP client is registered and the other is missing, so the daemon "
        "will refuse to start. Install the missing CLI (or remove the extra "
        "config file/entry) and run dayz-mcp setup --json again"
    ),
    "daemon_provenance_unavailable": (
        "neither ~/.claude.json nor ~/.codex/config.toml has a dayz-mcp entry. "
        "Run dayz-mcp setup --json again and check `claude mcp get dayz-mcp`"
    ),
    "required_command_failed": (
        "a required installer command failed. Re-run dayz-mcp setup --json; if "
        "it repeats, check the CLI it names is installed and on PATH"
    ),
    "installer_source_incomplete": (
        "the installer files are incomplete. Reinstall the dayz-mcp wheel of "
        "this release from a complete download, then run dayz-mcp setup --json again"
    ),
    "registration_would_drop_options": (
        "the existing Claude or Codex dayz-mcp registration carries options "
        "setup does not manage (for example --supervised), and re-registering "
        "would drop them. Check `claude mcp get dayz-mcp` and `codex mcp get "
        "dayz-mcp --json`; if you accept losing those options, remove the "
        "entry (claude mcp remove -s user dayz-mcp; codex mcp remove dayz-mcp), "
        "then run dayz-mcp setup --json again"
    ),
}

_DEFAULT_PHASE_TWO_REMEDY = (
    "setup failed before registering the clients. Re-run dayz-mcp setup --json; "
    "if it fails again, check that ~/.claude.json and ~/.codex/config.toml are "
    "readable and writable, read the journals under " + _JOURNAL_PATHS +
    ", fix what they name, then run dayz-mcp setup --json again"
)

_INSTANCE_REMEDIES: dict[str, str] = {
    "invalid_instance_token": (
        "pass --instance with lowercase letters, digits and dashes only (for "
        "example --instance work), then run dayz-mcp setup --json again"
    ),
    "invalid_game_path": (
        "pass an existing DayZ folder with --dayz PATH (or unset the conflicting "
        "DAYZ_MCP_GAME_PATH), then run dayz-mcp setup --json again"
    ),
    "instance_context_conflict": (
        "another dayz-mcp instance is already bound in this process/environment. "
        "Run setup in a fresh terminal without a different --instance or "
        "DAYZ_MCP_INSTANCE, then run dayz-mcp setup --json again"
    ),
    "instance_environment_conflict": (
        "DAYZ_MCP_* environment variables disagree with the setup arguments "
        "(port or instance). Unset DAYZ_MCP_PORT, DAYZ_MCP_INSTANCE and "
        "DAYZ_MCP_GAME_PATH, then run dayz-mcp setup --json again"
    ),
}


def _phase_two_remedy(code: str, gate: object = None) -> str:
    if code == "runs_backup_gate_failed" and isinstance(gate, str):
        if gate in _RUNS_BACKUP_GATE_RUNNING_REASONS:
            return _RUNS_BACKUP_GATE_RUNNING_REMEDY
        if gate in _RUNS_BACKUP_GATE_PROCESS_SCAN_REASONS:
            return _RUNS_BACKUP_GATE_PROCESS_SCAN_REMEDY
    remedy = _PHASE_TWO_REMEDIES.get(code)
    if remedy:
        return remedy
    return _DEFAULT_PHASE_TWO_REMEDY


def _windows_known_profile() -> Path | None:
    """The real user profile directory, as native Windows CLIs resolve it.

    Codex (openai/codex ``codex-rs/utils/home-dir/src/lib.rs``, ``find_codex_home``)
    uses ``CODEX_HOME`` when set and otherwise ``dirs::home_dir()``, which on
    Windows calls ``SHGetKnownFolderPath(FOLDERID_Profile)`` and ignores the
    USERPROFILE/HOME environment variables (openai/codex issue #45871 records
    the same resolution). ``Path.home()`` (what setup and the sealed
    ``host_config.py`` read) follows USERPROFILE. When they differ, the CLI
    writes a different config than the one setup and the daemon read.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        guid = _GUID()
        guid.Data1 = 0x5E6C858F
        guid.Data2 = 0x0E22
        guid.Data3 = 0x4760
        for index, value in enumerate((0x9A, 0xFE, 0xEA, 0x33, 0x17, 0xB6, 0x71, 0x73)):
            guid.Data4[index] = value
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        function = shell32.SHGetKnownFolderPath
        function.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        function.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        raw = ctypes.c_void_p()
        result = function(ctypes.byref(guid), 0, None, ctypes.byref(raw))
        if result != 0 or not raw.value:
            return None
        try:
            value = ctypes.wstring_at(raw.value)
        finally:
            ole32.CoTaskMemFree(raw)
        if not value:
            return None
        return Path(value).resolve()
    except (AttributeError, OSError, ValueError):
        return None


def _in_packaged_process() -> bool | None:
    """True when this process runs inside an MSIX/AppX package.

    A packaged app gets ``%LOCALAPPDATA%`` and parts of ``HKCU`` virtualized
    for that app alone: setup would leave the keyfile, journal and registry
    where the daemon and MCP clients outside the package cannot see them.
    ``GetCurrentPackageFullName`` returns ERROR_SUCCESS (0) with a buffer for a
    packaged process and APPMODEL_ERROR_NO_PACKAGE (15700) otherwise. Any
    other answer, a failed second call or a ``ctypes`` failure returns None
    (unverifiable): setup fails closed instead of assuming an unpackaged shell.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        function = kernel32.GetCurrentPackageFullName
        function.argtypes = [
            ctypes.POINTER(wintypes.UINT),
            wintypes.LPWSTR,
        ]
        function.restype = ctypes.c_long
        length = wintypes.UINT(0)
        result = function(ctypes.byref(length), None)
        if result == 15700:  # APPMODEL_ERROR_NO_PACKAGE
            return False
        if result == 0:
            return True
        if result == 122 and length.value:  # ERROR_INSUFFICIENT_BUFFER
            buffer = ctypes.create_unicode_buffer(length.value)
            if function(ctypes.byref(length), buffer) == 0:
                return True
        return None
    except (AttributeError, OSError, ValueError):
        return None


def _same_path(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    """Compare two paths after canonicalizing both (junction/symlink and 8.3 names)."""

    def canonical(value: str | os.PathLike[str]) -> str:
        text = os.fspath(value)
        try:
            resolved = os.path.realpath(text)
        except (OSError, ValueError):
            resolved = os.path.abspath(text)
        return os.path.normcase(os.path.normpath(resolved))

    return canonical(left) == canonical(right)


_HOME_UNVERIFIABLE_REMEDY = (
    "setup could not determine your user profile folder from USERPROFILE or "
    "HOME, so it cannot check that the Claude and Codex CLIs will write the "
    "config files the daemon reads. Run dayz-mcp setup from a normal Windows "
    "session (cmd.exe or PowerShell) with your own profile, then try again"
)


_LAUNCHER_ID = "dayz-test-v1"
_LAUNCHER_POLICY_ENV = "DAYZ_MCP_LAUNCHER_POLICY"
_LAUNCHER_POLICY_FILE = "launcher-policy.json"
_VANILLA_MISSIONS = (
    "dayzOffline.chernarusplus",
    "dayzOffline.enoch",
    "dayzOffline.sakhal",
)
_PROJECT_MOD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_TOOLCHAIN_VERSION_RE = re.compile(r"\d+(?:\.\d+)+")
_PREREQUISITE_ORDER = (
    "dayz_tools",
    "dayz_diag",
    "steam_client",
    "dayz_server_missions",
    "msvc",
    "windows_sdk",
)
_DAYZ_TEST_RUN_REMEDIES: dict[str, str] = {
    "dayz_tools": (
        "install DayZ Tools from Steam (Library > Tools) so the DayZ Tools "
        "folder has Bin\\AddonBuilder\\AddonBuilder.exe, or set "
        "DAYZ_TOOLS_PATH to its folder"
    ),
    "dayz_diag": (
        "install DayZ from Steam and start it once so "
        "steamapps\\common\\DayZ has DayZDiag_x64.exe"
    ),
    "steam_client": (
        "install Steam on this machine so its folder has steamclient.dll, "
        "or set DAYZ_TOOLS_PATH under steamapps\\common"
    ),
    "dayz_server_missions": (
        "install DayZ Server from Steam (Library > Tools) so "
        "steamapps\\common\\DayZServer\\mpmissions has "
        "dayzOffline.chernarusplus, dayzOffline.enoch and dayzOffline.sakhal"
    ),
    "msvc": (
        "install Visual Studio Build Tools with the Desktop development with "
        "C++ workload so MSVC v143 x64 provides cl.exe"
    ),
    "windows_sdk": (
        "install the Windows 10/11 SDK (Windows Kits 10) with the Desktop "
        "development with C++ workload"
    ),
}
_LAUNCHER_BUILD_STEP = (
    "build and register the native launcher for dayz_test_run: see "
    "tools/README-mcp.md#native-launcher-host-policy"
)
_POLICY_NEEDS_PROJECT_REMEDY = (
    "pass --project-mod <Name> --project-source <dir> (and optionally "
    "--project-dev-root <dir>) to write the launcher policy once; setup "
    "never overwrites an existing policy file"
)
_LAUNCHER_BUILDER_MISSING = "launcher_builder_missing"
_LAUNCHER_BUILDER_MISSING_REMEDY = (
    "this installation is incomplete: the launcher policy validator "
    "(build_native_launcher) cannot be imported; reinstall dayz-mcp, then run "
    "dayz-mcp setup --json again"
)
# Review R2: --project-mod must never name the @DayZ_MCP bridge; its build
# output would be Addons of the sealed Workshop item.
_BRIDGE_PROJECT_MOD_NAMES = frozenset({"dayz_mcp", "@dayz_mcp"})
_BRIDGE_PROJECT_MOD_REMEDY = (
    "pass --project-mod <YourModFolder> for your own project; the DayZ_MCP "
    "bridge is the Workshop item and its Addons directory must never be a "
    "build output"
)
# Global budget for the whole dayz_test_run probe block (review R1 P1-2).
_DAYZ_TEST_RUN_PROBE_TIMEOUT_S = 10.0
_PROBE_TIMEOUT_ERROR = "probe_timeout"
_PROBE_FAILED_ERROR = "probe_failed"
# dev_root resources required before a run (docs/INSTALL.md:228-231,
# tools/README-mcp.md:225, tools/README-mcp.md:257). DayZ closes a server that
# lacks hostName ("hostName parameter is missing", "Server name must not be
# empty") or a valid instanceId ("instanceId parameter is mandatory and must be
# valid 32-bit integer"); instanceId = 1 matches dayz_test_storage.STORAGE_NAME.
_SERVER_CONFIG_NAME = "serverDZ.cfg"
_SERVER_CONFIG_BYTES = (
    'hostname = "DayZ-MCP test server";\n'
    'password = "";\n'
    'passwordAdmin = "";\n'
    "maxPlayers = 10;\n"
    "verifySignatures = 0;\n"
    "forceSameBuild = 0;\n"
    "disableVoN = 1;\n"
    "allowFilePatching = 1;\n"
    "instanceId = 1;\n"
    "vppDisablePassword = 1;\n"
    "class Missions\n"
    "{\n"
    "    class DayZ\n"
    "    {\n"
    '        template = "dayzOffline.chernarusplus";\n'
    "    };\n"
    "};\n"
).encode("ascii")
# Directory layout of the repo-owned mods area (review R1 P1-3): request_path_authority
# only accredits a leaf mount point under a root that is itself a mount point with
# allow_root_junction, so `mods` is a junction to a plain store directory and
# `mods\\@DayZ_MCP` is a junction to the Workshop item.
_MODS_STORE_DIR = "mods-store"
_BRIDGE_MOD_DIR = "@DayZ_MCP"
# The Python launcher (no approved-launchers.json beside the package). The
# worker and AddonBuilder may run inside a packaged app whose %LOCALAPPDATA% is
# a private copy, while the daemon starts DayZ outside it: a new policy keeps
# its folders under %USERPROFILE%\DayZ_MCP instead.
_USER_BASE_DIR = "DayZ_MCP"
_PROJECTS_SUBDIR = "projects"
_STARTER_MOD_NAME = starter_project.STARTER_MOD
_PREVIOUS_POLICY_SUFFIX = ".previous"
# What stops `ready`: dayz_tools only stops building, not a run without build.
_PYTHON_READY_PREREQUISITES = (
    "dayz_diag",
    "steam_client",
    "dayz_server_missions",
)
_PYTHON_POLICY_PREREQUISITES = (
    "steam_client",
    "dayz_diag",
    "dayz_server_missions",
)
_LAUNCHER_NOT_VERIFIED = "launcher_not_verified"
_PYTHON_LAUNCHER_NOT_VERIFIED = "python_launcher_not_verified"
_PYTHON_LAUNCHER_NOT_INSTALLED = "python_launcher_not_installed"
_PYTHON_LAUNCHER_INSTALL_ERROR = "python_launcher_install_failed"
_PYTHON_LAUNCHER_BUNDLE_IN_USE = "python_launcher_bundle_in_use"
_PYTHON_LAUNCHER_GAME_MISSING = "python_launcher_game_missing"
_PYTHON_LAUNCHER_FOLDER_MISSING = "python_launcher_folder_missing"
_MODS_BRIDGE_FOLDER_REMEDY = (
    "the @DayZ_MCP link in the mods folder is a real folder, not the junction "
    "setup creates; move that folder elsewhere, then run dayz-mcp setup --json again"
)
_PYTHON_LAUNCHER_REMEDY = (
    "run dayz-mcp setup --json from a normal Windows terminal (cmd.exe or "
    "PowerShell) to install or repair the Python launcher"
)
_PYTHON_LAUNCHER_INSTALL_REMEDY = (
    "run dayz-mcp setup --json again from a normal Windows terminal "
    "(cmd.exe or PowerShell)"
)
# A launcher failure over a folder or a file that this Windows user cannot open
# carries its path after this prefix (build_native_launcher._file_details).
_LAUNCHER_IDENTITY_OPEN_FAILED = "identity_open_failed:"
_PYTHON_LAUNCHER_DETAIL_MAX = 300


def _python_launcher_install_detail(error: BaseException) -> str:
    """The first line of an installer failure, short enough for the report."""
    lines = str(error).splitlines()
    return lines[0][:_PYTHON_LAUNCHER_DETAIL_MAX] if lines else ""


def _python_launcher_install_remedy(detail: str) -> str:
    if detail.startswith(_LAUNCHER_IDENTITY_OPEN_FAILED):
        path = detail[len(_LAUNCHER_IDENTITY_OPEN_FAILED):].strip()
        if path:
            # Never "remove it": the path can be the person's own mod folder.
            return (
                f"this Windows user cannot open {path}: give that user "
                f'permission on it (from an administrator terminal, icacls "{path}" '
                "/reset /T gives it back the permissions of the folder it is in), "
                "then run dayz-mcp setup --json again"
            )
    return _PYTHON_LAUNCHER_INSTALL_REMEDY


_PYTHON_LAUNCHER_BUNDLE_IN_USE_REMEDY = (
    "a program has a file of the installed launcher bundle open; close the "
    "running games (dayz_test_stop) and the MCP clients that use it, then "
    "run dayz-mcp setup --json again"
)
_DAYZ_TOOLS_BUILD_STEP = (
    _DAYZ_TEST_RUN_REMEDIES["dayz_tools"]
    + "; DayZ Tools is needed to build mods (dayz_test_run with build=true)"
)
_PROJECT_FOLDER_NAME_REMEDY = (
    "AddonBuilder names the built .pbo after the source folder and the "
    "launcher expects {mod}.pbo: the folder {folder} has to be named like "
    "the mod; rename it to {mod}, or pass --project-mod {folder_name} to "
    "build that folder as its own mod"
)
_PROJECT_FOLDER_RENAME_REMEDY = (
    "AddonBuilder names the built .pbo after the source folder and the "
    "launcher expects {mod}.pbo: the folder {folder} has to be named like "
    "the mod; rename it to {mod}"
)
_PROJECT_INPUT_MISSING = frozenset(
    {"project_mod", "project_source", "project_dev_root"}
)
_POLICY_INVALID_REMEDY = (
    "the launcher policy file is not a valid launcher policy; fix it or move "
    "it aside, then run dayz-mcp setup --json again"
)
_POLICY_CHANGED_REMEDY = (
    "the launcher policy changed while setup was running; run dayz-mcp setup "
    "--json again"
)
_USERPROFILE_REMEDY = (
    "setup could not determine your user profile folder from USERPROFILE; run "
    "dayz-mcp setup from a normal Windows session (cmd.exe or PowerShell)"
)


def _user_dayz_base(environ: Mapping[str, str]) -> Path | None:
    """``%USERPROFILE%\\DayZ_MCP``, or None when it cannot be named safely."""
    home = environ.get("USERPROFILE")
    if not isinstance(home, str) or not home.strip():
        return None
    candidate = ntpath.normpath(home.strip())
    if not _valid_policy_path(candidate):
        return None
    base = ntpath.join(candidate, _USER_BASE_DIR)
    return Path(base) if _valid_policy_path(base) else None


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _unique_paths(paths: Sequence[Path]) -> list[Path]:
    seen: set[str] = set()
    ordered: list[Path] = []
    for path in paths:
        folded = os.path.normcase(str(path))
        if folded in seen:
            continue
        seen.add(folded)
        ordered.append(path)
    return ordered


def _dayz_tools_root(
    environ: Mapping[str, str],
    registry_reader: Callable[[str, str, str], str | None] | None,
    steam_root: Path | None,
    dayz_root: Path | None,
) -> Path | None:
    """DayZ Tools root that holds the AddonBuilder marker, or None.

    Same chain as dayz_tools_paths.require_dayz_layout (env, registry, Steam
    library), restricted to the layout this setup run already discovered so
    an unrelated default install on the machine does not mask a missing one.
    """
    candidates: list[Path] = []
    env_tools = environ.get(dayz_tools_paths.TOOLS_ENV)
    if isinstance(env_tools, str) and env_tools.strip():
        candidates.append(Path(env_tools.strip()))
    if registry_reader is not None:
        for hive, subkey, value in dayz_tools_paths.REGISTRY_TOOLS_KEYS:
            raw = registry_reader(hive, subkey, value)
            if isinstance(raw, str) and raw:
                candidates.append(Path(raw))
        for hive, subkey, value in dayz_tools_paths.REGISTRY_STEAM_KEYS:
            raw = registry_reader(hive, subkey, value)
            if isinstance(raw, str) and raw:
                candidates.append(
                    Path(raw) / "steamapps" / "common" / "DayZ Tools"
                )
    if steam_root is not None:
        candidates.append(steam_root / "steamapps" / "common" / "DayZ Tools")
    if dayz_root is not None and dayz_root.parent.name.casefold() == "common":
        candidates.append(dayz_root.parent / "DayZ Tools")
    marker = Path(*dayz_tools_paths.addon_builder_relative())
    for root in _unique_paths(candidates):
        if _is_file(root / marker):
            return root
    return None


def _steam_root_from_tools(tools: Path) -> Path | None:
    if tools.name.casefold() != "dayz tools":
        return None
    common = tools.parent
    steamapps = common.parent
    if common.name.casefold() != "common" or steamapps.name.casefold() != "steamapps":
        return None
    return steamapps.parent


def _steam_client_root(
    steam_root: Path | None, tools: Path | None, dayz_root: Path | None
) -> Path | None:
    candidates: list[Path] = []
    if steam_root is not None:
        candidates.append(steam_root)
    if tools is not None:
        inferred = _steam_root_from_tools(tools)
        if inferred is not None:
            candidates.append(inferred)
    if dayz_root is not None and dayz_root.parent.name.casefold() == "common":
        steamapps = dayz_root.parent.parent
        if steamapps.name.casefold() == "steamapps":
            candidates.append(steamapps.parent)
    for root in _unique_paths(candidates):
        if _is_file(root / dayz_tools_paths.STEAM_CLIENT_DLL):
            return root
    return None


def _dayz_diag_executable(
    dayz_root: Path | None, tools: Path | None, steam_root: Path | None
) -> Path | None:
    candidates: list[Path] = []
    if dayz_root is not None:
        candidates.append(dayz_root)
    if tools is not None and tools.parent.name.casefold() == "common":
        candidates.append(tools.parent / "DayZ")
    if steam_root is not None:
        candidates.append(steam_root / "steamapps" / "common" / "DayZ")
    for root in _unique_paths(candidates):
        executable = root / dayz_tools_paths.DIAG_NAME
        if _is_file(executable):
            return executable
    return None


def _dayz_server_missions_root(
    library_root: Path | None, steam_root: Path | None, dayz_root: Path | None
) -> Path | None:
    candidates: list[Path] = []
    if dayz_root is not None and dayz_root.parent.name.casefold() == "common":
        candidates.append(dayz_root.parent / "DayZServer")
    if library_root is not None:
        candidates.append(library_root / "steamapps" / "common" / "DayZServer")
    if steam_root is not None:
        candidates.append(steam_root / "steamapps" / "common" / "DayZServer")
    for server in _unique_paths(candidates):
        missions = server / "mpmissions"
        if all(_is_dir(missions / name) for name in _VANILLA_MISSIONS):
            return missions
    return None


def _program_files_roots(environ: Mapping[str, str] | None = None) -> list[Path]:
    env = os.environ if environ is None else environ
    roots: list[Path] = []
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        value = env.get(variable)
        if isinstance(value, str) and value:
            roots.append(Path(value))
    return roots


def _discover_msvc(
    program_files_roots: Sequence[Path] | None = None,
    runner: Callable[..., object] = subprocess.run,
) -> Path | None:
    """MSVC tools directory (cl.exe + libcmt.lib) via vswhere, else the glob.

    Mirrors relock_toolchain.discover_msvc_root without raising: a missing
    toolchain is reported as a setup prerequisite, not an installer failure.
    """
    roots = (
        _program_files_roots()
        if program_files_roots is None
        else list(program_files_roots)
    )
    candidates: list[Path] = []
    for root in roots:
        vswhere = root / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
        if not _is_file(vswhere):
            continue
        try:
            completed = runner(
                [
                    str(vswhere),
                    "-products",
                    "*",
                    "-latest",
                    "-requires",
                    "Microsoft.VisualCpp.Tools.Host.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        stdout = getattr(completed, "stdout", "") or ""
        for line in str(stdout).splitlines():
            line = line.strip()
            if line:
                candidates.append(Path(line) / "VC" / "Tools" / "MSVC")
    for root in roots:
        base = root / "Microsoft Visual Studio"
        if _is_dir(base):
            try:
                candidates.extend(base.glob("*/*/VC/Tools/MSVC"))
            except OSError:
                pass
    versions: list[tuple[tuple[int, ...], Path]] = []
    for base in candidates:
        if not _is_dir(base):
            continue
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not _is_dir(entry) or _TOOLCHAIN_VERSION_RE.fullmatch(entry.name) is None:
                continue
            if not (
                _is_file(entry / "bin" / "Hostx64" / "x64" / "cl.exe")
                and _is_file(entry / "lib" / "x64" / "libcmt.lib")
            ):
                continue
            try:
                key = tuple(int(part) for part in entry.name.split("."))
            except ValueError:
                continue
            versions.append((key, entry))
    if not versions:
        return None
    return max(versions, key=lambda item: item[0])[1]


def _discover_windows_sdk(
    program_files_roots: Sequence[Path] | None = None,
) -> tuple[Path, str] | None:
    """(Windows Kits 10 root, version) with the x64 um libs and headers."""
    roots = (
        _program_files_roots()
        if program_files_roots is None
        else list(program_files_roots)
    )
    versions: list[tuple[tuple[int, ...], Path, str]] = []
    for root in roots:
        sdk_root = root / "Windows Kits" / "10"
        lib = sdk_root / "Lib"
        if not _is_dir(lib):
            continue
        try:
            entries = list(lib.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not _is_dir(entry) or _TOOLCHAIN_VERSION_RE.fullmatch(entry.name) is None:
                continue
            if not _is_dir(sdk_root / "Include" / entry.name / "um"):
                continue
            if not all(
                _is_file(entry / "um" / "x64" / name)
                for name in ("kernel32.lib", "bcrypt.lib", "BufferOverflowU.lib")
            ):
                continue
            try:
                key = tuple(int(part) for part in entry.name.split("."))
            except ValueError:
                continue
            versions.append((key, sdk_root, entry.name))
    if not versions:
        return None
    best = max(versions, key=lambda item: item[0])
    return best[1], best[2]


def _probe_toolchains(
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., object] = subprocess.run,
) -> tuple[Path | None, Path | None]:
    roots = _program_files_roots(environ)
    msvc = _discover_msvc(roots, runner=runner)
    sdk = _discover_windows_sdk(roots)
    return msvc, (sdk[0] if sdk is not None else None)


def _launcher_bundle_ready(
    opener: Callable[[str], object] | None = None,
    *,
    project_mod: str | None = None,
) -> bool:
    """True only when the approved launcher's whole closure verifies.

    Uses the same read-only loader as the dayz_test_run tool
    (secure_launcher.load_verified_bundle delegates to
    native_bundle.load_verified_bundle) with the signer-journal write turned
    off, so the probe leaves no trace. When project_mod is given it must also
    select exactly one policy, with the same requirement as the consumer
    (dayz_test_tool._selected_policy: two sealed projects with the same name
    answer bad_project).
    """
    try:
        if opener is None:
            from dayz_mcp.launcher_registry import read_approved_launcher

            opener = read_approved_launcher
        from dayz_mcp import native_bundle

        with opener(_LAUNCHER_ID) as opened:  # type: ignore[attr-defined]
            with native_bundle.load_verified_bundle(
                opened, record_signers=False
            ) as bundle:
                policies = tuple(bundle.sealed_policies)
                if project_mod is not None:
                    from dayz_mcp.dayz_test_tool import (
                        DayzTestToolError,
                        _selected_policy,
                    )

                    try:
                        _selected_policy(policies, project_mod)
                    except DayzTestToolError:
                        return False
    except Exception:  # noqa: BLE001 - an informative check never fails setup
        return False
    return True


def _probe_with_deadline(
    probe: Callable[[], object], deadline: float
) -> tuple[object, str | None]:
    """Run one read-only probe in a daemon thread inside the global budget.

    A probe that outlives the deadline is reported as probe_timeout without
    waiting for its blocked I/O; an exception is probe_failed. Neither ever
    reaches setup's ok/exit contract. Once the budget is spent the remaining
    probes answer probe_timeout at once (no thread is started). Writes
    (junctions, dev_root, policy) never run here: they stay on the main
    thread after the read-only probes and policy planning (review R2/R3).
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, _PROBE_TIMEOUT_ERROR
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["value"] = probe()
        except Exception:  # noqa: BLE001 - a failed probe is a diagnosis
            outcome["failed"] = True

    worker = threading.Thread(target=run, name="dayz-test-run-probe", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        return None, _PROBE_TIMEOUT_ERROR
    if "failed" in outcome or "value" not in outcome:
        return None, _PROBE_FAILED_ERROR
    return outcome["value"], None


class _BoundedReadTimeout(RuntimeError):
    """A read-only check outlived its probe budget (review R4)."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def _bounded_read(
    reader: Callable[[], object], probe_timeout_s: float | None
) -> object:
    """Run one read-only check; bounded like the probes when a budget is given.

    With probe_timeout_s None (direct helper calls without a budget) the read
    runs on this thread as before. With a budget the read runs in a daemon
    thread under a fresh deadline and raises _BoundedReadTimeout with
    probe_timeout/probe_failed, so no caller falls back to an unbounded read
    on the main thread (review R4).
    """
    if probe_timeout_s is None:
        return reader()
    deadline = time.monotonic() + max(0.0, probe_timeout_s)
    value, error = _probe_with_deadline(reader, deadline)
    if error is not None:
        raise _BoundedReadTimeout(error)
    return value


def _resolve_launcher_policy_path(environ: Mapping[str, str] | None = None) -> Path:
    """Same chain as build_native_launcher.resolve_launcher_policy_path.

    DAYZ_MCP_LAUNCHER_POLICY when set, else %LOCALAPPDATA%\\DayZ_MCP. The
    builder has its own resolver with the same answers; setting up a policy
    reads this one so a missing policy path can be reported, not raised.
    """
    env = os.environ if environ is None else environ
    if _LAUNCHER_POLICY_ENV in env:
        value = env[_LAUNCHER_POLICY_ENV]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("policy_source_unselected")
        return Path(value)
    local = env.get("LOCALAPPDATA")
    if not isinstance(local, str) or not local:
        raise ValueError("local_cache_unavailable")
    return Path(local) / "DayZ_MCP" / _LAUNCHER_POLICY_FILE


def _valid_policy_path(value: object) -> bool:
    """Local absolute path accepted by validate_launcher_policy_source.

    Mirrors dayz_test_request._valid_local_absolute_path for the paths setup
    checks before it asks the builder to validate the whole document.
    """
    if not isinstance(value, str) or not 3 <= len(value) <= 520:
        return False
    if (
        not unicodedata.is_normalized("NFC", value)
        or "\0" in value
        or any(0xD800 <= ord(character) <= 0xDFFF for character in value)
    ):
        return False
    drive, tail = ntpath.splitdrive(value)
    return (
        len(drive) == 2
        and drive[0].isascii()
        and drive[0].isalpha()
        and drive[1] == ":"
        and tail.startswith("\\")
        and ":" not in tail
        and ntpath.normpath(value) == value
    )


def _load_policy_document(raw: bytes) -> object | None:
    """Parsed policy JSON, or None when it is not closed UTF-8 JSON."""
    def closed(pairs: list[tuple[str, object]]) -> dict[str, object]:
        document: dict[str, object] = {}
        for key, value in pairs:
            if key in document:
                raise ValueError("duplicate_json_key")
            document[key] = value
        return document

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=closed)
    except (UnicodeDecodeError, ValueError):
        return None


def _policy_document_valid(document: object) -> bool | ValueError | None:
    """True when the builder's own validation accepts this policy document.

    The refusal the builder raised when it does not (its ``where`` names the
    project and key when it is a PolicySourceSchemaError, and is read with
    getattr so an older builder without it still answers policy_invalid), and
    None when build_native_launcher cannot be imported: the installation is
    incomplete and the caller leaves the policy untouched.
    """
    try:
        import build_native_launcher as builder
    except ImportError:
        return None
    try:
        builder.validate_launcher_policy_source(document)
    except ValueError as error:
        return error
    return True


def _policy_invalid_detail(failure: object) -> str | None:
    """The ``where`` a builder refusal carries, or None when it carries none."""
    where = getattr(failure, "where", None)
    return where if isinstance(where, str) and where else None


def _installed_policy_valid(path_text: str) -> bool:
    """True when the policy file exists and the builder accepts it."""
    try:
        raw = Path(path_text).read_bytes()
    except OSError:
        return False
    loaded = _load_policy_document(raw)
    if not isinstance(loaded, dict):
        return False
    return _policy_document_valid(loaded) is True


def _policy_blocked_on_project_input(policy: Mapping[str, object]) -> bool:
    """True for a blocked policy whose only missing inputs are the new project's.

    The policy already installed is then still the one in force: it serves
    the other projects and its launcher is the one the report must describe.
    """
    if policy.get("state") != "blocked":
        return False
    missing = policy.get("missing")
    if not isinstance(missing, list) or not missing:
        return False
    if not set(missing) <= _PROJECT_INPUT_MISSING:
        return False
    path_value = policy.get("path")
    return isinstance(path_value, str) and _installed_policy_valid(path_value)


def _policy_missing_diag(policy: Mapping[str, object]) -> str | None:
    """The policy's DayZDiag_x64.exe that is not on disk, or None."""
    path_value = policy.get("path")
    if not isinstance(path_value, str) or not path_value:
        return None
    try:
        raw = Path(path_value).read_bytes()
    except OSError:
        return None
    document = _load_policy_document(raw)
    if not isinstance(document, dict):
        return None
    projects = document.get("projects")
    if not isinstance(projects, list):
        return None
    for project in projects:
        if not isinstance(project, dict):
            continue
        diag = project.get("diag_executable")
        if isinstance(diag, str) and diag and not _is_file(Path(diag)):
            return diag
    return None


def _policy_game_missing_remedy(policy_path: str) -> str:
    quoted = subprocess.list2cmdline([policy_path])
    return (
        f"the launcher policy names a DayZDiag_x64.exe that is not there; "
        f"rename {quoted} to a free name that does not exist yet, then run "
        f"dayz-mcp setup --json"
    )


def _policy_missing_folder(policy: Mapping[str, object]) -> tuple[str, str] | None:
    """First (project, folder) the policy opens that is not on disk, or None."""
    path_value = policy.get("path")
    if not isinstance(path_value, str) or not path_value:
        return None
    try:
        raw = Path(path_value).read_bytes()
    except OSError:
        return None
    document = _load_policy_document(raw)
    if not isinstance(document, dict):
        return None
    projects = document.get("projects")
    if not isinstance(projects, list):
        return None
    for project in projects:
        if not isinstance(project, dict):
            continue
        mod = project.get("mod")
        project_name = mod if isinstance(mod, str) else ""
        candidates: list[object] = []
        for key in ("default_source", "dev_root"):
            root = project.get(key)
            if isinstance(root, dict):
                candidates.append(root.get("path"))
        for key in ("mod_roots", "mission_roots"):
            roots = project.get(key)
            if isinstance(roots, list):
                for entry in roots:
                    if isinstance(entry, dict):
                        candidates.append(entry.get("path"))
        for candidate in candidates:
            if not isinstance(candidate, str) or not candidate:
                continue
            try:
                present = os.path.exists(candidate)
            except PermissionError:
                continue
            except (OSError, ValueError):
                present = False
            if present:
                continue
            # os.path.exists hides a PermissionError as absent: ask stat.
            try:
                os.stat(candidate)
            except PermissionError:
                continue
            except (OSError, ValueError):
                return project_name, candidate
    return None


def _policy_folder_missing_remedy(
    policy_path: str, project: str, folder: str
) -> str:
    quoted = subprocess.list2cmdline([policy_path])
    return (
        f"the launcher policy project {project} names a folder that is not "
        f"there: {folder}; put the folder back, or take that project out of "
        f"{quoted}, then run dayz-mcp setup --json again"
    )


def _daemon_game_path(
    *,
    environ: Mapping[str, str],
    registry_reader: Callable[[str, str, str], str | None] | None,
    steam_root: Path | None,
    dayz_root: Path | None,
) -> str | None:
    """Game folder for the client entry's --game-path, or None for the daemon default.

    It is the folder of the DayZDiag_x64.exe the policy names (or would name),
    so the daemon accepts the same executable the policy launches. A policy
    that is not valid, or whose DayZDiag_x64.exe is not on disk, names no
    folder for the daemon: a run with it is refused, and discovery below
    answers instead of registering a path that does not exist.
    """
    folder: str | None = None
    try:
        policy_path = _resolve_launcher_policy_path(environ)
    except ValueError:
        policy_path = None
    if policy_path is not None:
        try:
            raw = policy_path.read_bytes()
        except OSError:
            raw = b""
        document = _load_policy_document(raw) if raw else None
        if isinstance(document, dict) and _policy_document_valid(document) is True:
            projects = document.get("projects")
            if isinstance(projects, list):
                for project in projects:
                    if not isinstance(project, dict):
                        continue
                    diag = project.get("diag_executable")
                    if (
                        isinstance(diag, str)
                        and _valid_policy_path(diag)
                        and _is_file(Path(diag))
                    ):
                        folder = ntpath.dirname(ntpath.normpath(diag))
                        break
    if folder is None:
        tools = _dayz_tools_root(environ, registry_reader, steam_root, dayz_root)
        steam = _steam_client_root(steam_root, tools, dayz_root)
        diag_executable = _dayz_diag_executable(dayz_root, tools, steam)
        if diag_executable is not None:
            folder = ntpath.normpath(str(diag_executable.parent))
    if folder is None:
        return None
    if _same_path(folder, dayz_tools_paths.default_game_path()):
        return None
    return folder


def _project_intent(
    *,
    project_mod: str,
    source_text: str,
    dev_text: str,
    mods_text: str,
    temp_text: str,
    missions_text: str,
    diag_text: str,
    item_text: str,
) -> dict[str, object]:
    return {
        "mod": project_mod,
        # The junction mods\@DayZ_MCP that setup creates is the bridge folder
        # the default extra_mods names; a base mod does not count as the
        # bridge (dayz_test_tool._extra_mods_with_bridge_default).
        "default_base_mods": [],
        "default_source": {"path": source_text, "allow_root_junction": False},
        "dev_root": {"path": dev_text, "allow_root_junction": False},
        "mission_roots": [
            {"path": missions_text, "allow_root_junction": False}
        ],
        "mod_roots": [
            # request_path_authority accredits the relative @DayZ_MCP bridge
            # only as a leaf mount point under a root that is itself a mount
            # point with allow_root_junction (setup creates mods as a junction).
            {"path": mods_text, "allow_root_junction": True},
            {"path": item_text, "allow_root_junction": False},
        ],
        "build_temp_root": temp_text,
        "build_source_basename": None,
        "diag_executable": diag_text,
        "game_directory": ntpath.dirname(diag_text),
        "mission_aliases": {
            "chernarus": ntpath.join(missions_text, "dayzOffline.chernarusplus"),
            "livonia": ntpath.join(missions_text, "dayzOffline.enoch"),
            "sakhal": ntpath.join(missions_text, "dayzOffline.sakhal"),
        },
        "mods_root": mods_text,
        "server_extra_args": [],
        "client_extra_args": [],
    }


def _publish_temp_create_only(temp_name: str, path: Path) -> bool:
    """Publish a complete temp file without replacing an existing destination.

    Windows: os.rename fails with FileExistsError when the destination exists
    (atomic create-only). POSIX: os.link fails the same way (rename would
    replace it). If the volume offers neither operation, raise OSError so the
    caller reports blocked instead of writing the destination directly
    (review R2 P1-6).
    """
    operations: tuple[Callable[[str, str], None], ...] = (
        (os.rename, os.link) if os.name == "nt" else (os.link,)
    )
    last_error: OSError | None = None
    for operation in operations:
        try:
            operation(temp_name, str(path))
            return True
        except FileExistsError:
            return False
        except OSError as error:
            last_error = error
    assert last_error is not None
    raise last_error


def _write_policy_create_only(path: Path, payload: bytes) -> tuple[bool, bool]:
    """Publish ``payload`` create-only; returns (written, temp_cleanup_failed).

    The full payload is written and fsynced to a temp file first, then
    published atomically without replacing an existing destination
    (_publish_temp_create_only). The destination itself is never opened for
    direct writing, so a failed write or fsync cannot leave a partial policy
    that a retry would treat as existing; a volume without a create-only
    publish primitive raises OSError and the caller reports blocked.
    """
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".launcher-policy.", suffix=".tmp", dir=str(path.parent)
    )
    written = False
    cleanup_failed = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        written = _publish_temp_create_only(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        except OSError:
            cleanup_failed = True
    return written, cleanup_failed


def _is_directory_link(path: Path) -> bool:
    try:
        if os.path.islink(path):
            return True
        return _is_junction(path)
    except OSError:
        return False


def _create_directory_link(link: Path, target: Path) -> bool:
    """Create a directory junction (Windows) or symlink, create-only."""
    if os.path.lexists(str(link)):
        return _is_directory_link(link)
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(str(target), str(link), target_is_directory=True)
    except OSError:
        return os.path.lexists(str(link)) and _is_directory_link(link)
    return True


def _is_junction(path: Path) -> bool:
    """True only for a directory junction (Windows mount point)."""
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    try:
        return os.lstat(str(path)).st_reparse_tag == 0xA0000003
    except (AttributeError, OSError, ValueError):
        return False


def _is_reparse_point(path: Path) -> bool:
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    return bool(getattr(info, "st_reparse_tag", 0)) or stat.S_ISLNK(info.st_mode)


def _is_junction_link(path: Path) -> bool:
    if os.name == "nt":
        return _is_junction(path)
    return _is_directory_link(path)


def _physical_path(path: Path) -> str | None:
    try:
        return ntpath.normcase(os.path.realpath(str(path)))
    except OSError:
        return None


def _same_physical_path(first: Path, second: Path) -> bool:
    first_real = _physical_path(first)
    second_real = _physical_path(second)
    return first_real is not None and first_real == second_real


def _same_or_nested_path(first: str, second: str) -> bool:
    folded_first = ntpath.normcase(first)
    folded_second = ntpath.normcase(second)
    try:
        common = ntpath.commonpath((folded_first, folded_second))
    except ValueError:
        return False
    return common in (folded_first, folded_second)


def _fold_path(text: str) -> str:
    return ntpath.normcase(ntpath.normpath(text))


def _write_destination_problem(
    destination: Path,
    *,
    protected: Sequence[Path] = (),
    allowed_links: Mapping[Path, Path] | None = None,
    directory: bool = True,
    replaceable_links: Sequence[Path] = (),
) -> str | None:
    """Return the path that breaks setup's single write rule, or None.

    Before creating any directory, junction or file, setup walks the
    destination's existing path components from the existing ancestor down:
    none of them may be a reparse point, with two exceptions verified by
    physical destination (``mods`` -> ``mods-store`` and ``mods\\@DayZ_MCP`` ->
    the Workshop item). The physical path that will result (resolved ancestor
    plus pending components) must not be inside the project source or the
    Workshop item, nor contain them. The offending path is returned so the
    caller can report ``blocked`` naming it before touching anything.
    """
    normalized = ntpath.normpath(str(destination))
    allowed = {
        _fold_path(str(link)): target
        for link, target in (allowed_links or {}).items()
    }
    replaceable = {_fold_path(str(link)) for link in replaceable_links}
    drive, tail = ntpath.splitdrive(normalized)
    root = drive + "\\" if drive else ntpath.sep
    prefixes = [root]
    current = root
    for part in (piece for piece in tail.split("\\") if piece):
        current = ntpath.join(current, part)
        prefixes.append(current)
    existing: list[str] = []
    for prefix in prefixes:
        if os.path.lexists(prefix):
            existing.append(prefix)
        else:
            break
    destination_exists = len(existing) == len(prefixes)
    destination_allowed = _fold_path(normalized) in allowed
    for prefix in existing:
        prefix_path = Path(prefix)
        folded = _fold_path(prefix)
        if folded in allowed:
            if not (
                _is_junction_link(prefix_path)
                and _is_dir(prefix_path)
                and _same_physical_path(prefix_path, allowed[folded])
            ):
                if folded in replaceable and _is_junction_link(prefix_path):
                    if _fold_path(normalized) != folded:
                        return prefix
                    target_physical = _physical_path(prefix_path)
                    if target_physical is None:
                        return prefix
                    for root_path in protected:
                        root_real = _physical_path(root_path)
                        if root_real is None or _same_or_nested_path(
                            target_physical, root_real
                        ):
                            return prefix
                    continue
                return prefix
            continue
        if _is_reparse_point(prefix_path):
            return prefix
        if prefix != existing[-1] and not _is_dir(prefix_path):
            return prefix
    if destination_exists and not destination_allowed:
        if directory != _is_dir(Path(existing[-1])):
            return existing[-1]

    def overlaps(physical: str) -> bool:
        for root_path in protected:
            root_real = _physical_path(root_path)
            if root_real is None or _same_or_nested_path(physical, root_real):
                return True
        return False

    if destination_allowed:
        # The link target is checked where the writes land (the store, the
        # @<mod> folders and the dev root are destinations of their own); the
        # link itself must not be written inside a protected tree. An anchor
        # that merely holds the source and the link side by side is fine.
        if not protected:
            return None
        if destination_exists and len(existing) >= 2:
            anchor = existing[-2]
        elif not destination_exists and existing:
            anchor = existing[-1]
        else:
            anchor = None
        anchor_physical = _physical_path(Path(anchor)) if anchor is not None else None
        if anchor_physical is None:
            return normalized
        for root_path in protected:
            root_real = _physical_path(root_path)
            if root_real is None:
                return normalized
            try:
                inside = ntpath.commonpath(
                    (anchor_physical, root_real)
                ) == root_real
            except ValueError:
                inside = False
            if inside:
                return normalized
        return None
    if destination_exists:
        physical = _physical_path(Path(normalized))
    else:
        if not existing:
            return normalized
        resolved = _physical_path(Path(existing[-1]))
        if resolved is None:
            return normalized
        physical = resolved
        for prefix in prefixes[len(existing):]:
            physical = ntpath.join(physical, ntpath.basename(prefix))
    if physical is None:
        return normalized
    return normalized if overlaps(physical) else None


def _prepare_mod_root(
    mods_dir: Path,
    item_root: Path,
    *,
    protected: Sequence[Path] = (),
    allowed_links: Mapping[Path, Path] | None = None,
    probe_timeout_s: float | None = None,
) -> bool:
    """Create the mods root junction and the @DayZ_MCP bridge junction.

    request_path_authority only accredits a leaf mount point under a root
    that is itself a mount point with allow_root_junction; so mods_dir is a
    junction to a plain store directory beside it and mods_dir\\@DayZ_MCP a
    junction to the Workshop item. Both are create-only: an existing plain
    mods directory (not a junction) is left untouched and the policy is
    blocked instead of replacing it. Every destination passes the single
    write rule before anything is created. With probe_timeout_s every
    read-only check runs under the probe deadline; only the mkdir and the
    junctions run on this thread (review R4).
    """
    store = mods_dir.parent / _MODS_STORE_DIR
    bridge = mods_dir / _BRIDGE_MOD_DIR
    links: dict[Path, Path] = {
        mods_dir: store,
        bridge: item_root,
    }
    if allowed_links is not None:
        links.update(allowed_links)

    def rule_blocks() -> bool:
        for destination in (store, mods_dir, bridge):
            if (
                _write_destination_problem(
                    destination, protected=protected, allowed_links=links
                )
                is not None
            ):
                return True
        return False

    if _bounded_read(rule_blocks, probe_timeout_s):
        return False
    if not _bounded_read(lambda: os.path.lexists(str(store)), probe_timeout_s):
        try:
            store.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
    if _bounded_read(
        lambda: _is_reparse_point(store) or not _is_dir(store), probe_timeout_s
    ):
        return False
    if not _bounded_read(lambda: os.path.lexists(str(mods_dir)), probe_timeout_s):
        if not _create_directory_link(mods_dir, store):
            return False
    if not _bounded_read(
        lambda: (
            _is_junction_link(mods_dir)
            and _is_dir(mods_dir)
            and _same_physical_path(mods_dir, store)
        ),
        probe_timeout_s,
    ):
        return False
    bridge = mods_dir / _BRIDGE_MOD_DIR
    if _bounded_read(lambda: os.path.lexists(str(bridge)), probe_timeout_s):
        return bool(
            _bounded_read(
                lambda: (
                    _is_junction_link(bridge)
                    and _is_dir(bridge)
                    and _same_physical_path(bridge, item_root)
                ),
                probe_timeout_s,
            )
        )
    if not _create_directory_link(bridge, item_root):
        return False
    return bool(
        _bounded_read(
            lambda: (
                _is_junction_link(bridge)
                and _is_dir(bridge)
                and _same_physical_path(bridge, item_root)
            ),
            probe_timeout_s,
        )
    )


def _write_file_create_only(path: Path, payload: bytes) -> bool:
    """Publish payload to a new file atomically, never overwriting.

    Same complete-temp + fsync + create-only publish as the policy (review R2
    P1-6); False means the destination already existed or the write could not
    be published, and no partial destination is ever created.
    """
    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
    except OSError:
        return False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return _publish_temp_create_only(temp_name, path)
    except OSError:
        return False
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def _prepare_dev_root(
    dev_root: Path,
    *,
    protected: Sequence[Path] = (),
    allowed_links: Mapping[Path, Path] | None = None,
    probe_timeout_s: float | None = None,
) -> bool:
    """Create the run workspace resources create-only, never overwriting.

    docs/INSTALL.md:228-231 and tools/README-mcp.md:225 require
    _server/profiles, _client/profiles and _server/serverDZ.cfg before a run;
    the config text is _SERVER_CONFIG_BYTES (the settings DayZ asks for:
    hostname, instanceId = 1 for storage_1, verifySignatures = 0 and
    allowFilePatching = 1). With probe_timeout_s every read-only check runs
    under the probe deadline; only mkdir and the create-only file publish run
    on this thread (review R4).
    """
    server = dev_root / "_server"
    client = dev_root / "_client"
    destinations = (
        (server / "profiles", True),
        (client / "profiles", True),
        (server / _SERVER_CONFIG_NAME, False),
    )

    def destinations_blocked() -> bool:
        for destination, directory in destinations:
            if (
                _write_destination_problem(
                    destination,
                    protected=protected,
                    allowed_links=allowed_links,
                    directory=directory,
                )
                is not None
            ):
                return True
        return False

    if _bounded_read(destinations_blocked, probe_timeout_s):
        return False
    try:
        for directory in (server / "profiles", client / "profiles"):
            directory.mkdir(parents=True, exist_ok=True)
            if not _bounded_read(
                lambda current=directory: current.is_dir(), probe_timeout_s
            ):
                return False
    except OSError:
        return False
    config = server / _SERVER_CONFIG_NAME
    if _bounded_read(lambda: os.path.lexists(str(config)), probe_timeout_s):
        return bool(_bounded_read(lambda: config.is_file(), probe_timeout_s))
    if _write_file_create_only(config, _SERVER_CONFIG_BYTES):
        return True
    # A concurrent writer may have published the file after lexists; accept
    # only a real file, never a partial one of our own.
    return bool(_bounded_read(lambda: _is_file(config), probe_timeout_s))


def _prerequisite_entry(
    ok: bool, path: str | None, remedy_key: str
) -> dict[str, object]:
    return {
        "ok": ok,
        "path": path if ok else None,
        "remedy": None if ok else _DAYZ_TEST_RUN_REMEDIES[remedy_key],
    }


def _probe_entry(
    value: object, error: str | None, remedy_key: str
) -> dict[str, object]:
    ok = error is None and value is not None
    entry = _prerequisite_entry(ok, str(value) if ok else None, remedy_key)
    if error is not None:
        entry["error"] = error
    return entry


def _bridge_path(mods_dir: Path) -> Path:
    """The bridge path setup writes: mods\\@DayZ_MCP, or its store copy when mods is gone."""
    bridge = mods_dir / _BRIDGE_MOD_DIR
    if not os.path.lexists(str(mods_dir)):
        store = mods_dir.parent / _MODS_STORE_DIR
        if _is_dir(store) and not _is_reparse_point(store):
            stored = store / _BRIDGE_MOD_DIR
            if os.path.lexists(str(stored)):
                return stored
    return bridge


def _mods_bridge_folder_remedy(destination: Path, mods_dir: Path | None) -> str:
    if mods_dir is None or _fold_path(str(destination.parent)) == _fold_path(
        str(mods_dir)
    ):
        return _MODS_BRIDGE_FOLDER_REMEDY
    return (
        f'the folder "{destination}" is in the place of the @DayZ_MCP link setup '
        "creates; move that folder elsewhere, then run dayz-mcp setup --json again"
    )


def _policy_write_destinations(
    dev_path: Path,
    mods_dir: Path,
    temp_dir: Path,
    policy_path: Path,
    project_mod: str,
    previous_path: Path | None = None,
) -> tuple[tuple[Path, str, bool], ...]:
    """Every destination setup writes, with its blocked key and kind."""
    store = mods_dir.parent / _MODS_STORE_DIR
    build_output = "@" + project_mod
    destinations: tuple[tuple[Path, str, bool], ...] = (
        (temp_dir, "build_temp_root", True),
        (dev_path, "project_dev_root", True),
        (dev_path / "_server" / "profiles", "project_dev_root", True),
        (dev_path / "_client" / "profiles", "project_dev_root", True),
        (dev_path / "_server" / _SERVER_CONFIG_NAME, "project_dev_root", False),
        (store, "mods_store", True),
        (mods_dir, "mods_root_junction", True),
        (_bridge_path(mods_dir), "mods_bridge_junction", True),
        (policy_path.parent, "policy_write", True),
        (policy_path, "policy_write", False),
        # The build writes through the mods -> mods-store junction setup is
        # about to create, so the same rule also checks where the build will
        # land through that junction: mods-store\\@<mod> and its Addons, plus
        # mods\\@<mod> (same physical place once mods exists). A reparse point
        # there or a physical path inside the Workshop item blocks the policy
        # before the mods junction is created (review R4).
        (store / build_output, "build_output", True),
        (store / build_output / "Addons", "build_output", True),
        (mods_dir / build_output, "build_output", True),
        (mods_dir / build_output / "Addons", "build_output", True),
    )
    if previous_path is not None:
        destinations = destinations + ((previous_path, "policy_write", False),)
    return destinations


def _blocked_destination(
    policy_path: Path, key: str, problem_path: str, destination: Path
) -> dict[str, object]:
    return {
        "state": "blocked",
        "path": str(policy_path),
        "missing": [key],
        "blocked_path": problem_path,
        "blocked_destination": str(destination),
    }


def _blocked_bridge_or_destination(
    policy_path: Path,
    key: str,
    problem_path: str,
    destination: Path,
    *,
    mods_dir: Path | None = None,
) -> dict[str, object]:
    blocked = _blocked_destination(policy_path, key, problem_path, destination)
    if key == "mods_bridge_junction" and not _is_junction_link(destination):
        blocked["remedy"] = _mods_bridge_folder_remedy(destination, mods_dir)
    return blocked


def _read_link_target(link: Path) -> str | None:
    try:
        target = os.readlink(str(link))
    except OSError:
        return None
    for prefix in ("\\\\?\\", "\\??\\"):
        if target.startswith(prefix):
            target = target[len(prefix) :]
            break
    return target


def _path_is_same_text(left: str, right: str) -> bool:
    return _fold_path(left) == _fold_path(right) or _same_path(left, right)


def _bridge_link_state(mods_dir: Path, item_root: Path) -> dict[str, object]:
    """The bridge link under mods, or the one in mods-store when mods is gone."""
    mods_missing = not os.path.lexists(str(mods_dir))
    bridge = _bridge_path(mods_dir)
    state: dict[str, object] = {"path": str(bridge), "mods_missing": mods_missing}
    if not os.path.lexists(str(bridge)):
        state.update(exists=False, link=False, target=None, different=False)
        return state
    if not _is_junction_link(bridge):
        state.update(exists=True, link=False, target=None, different=True)
        return state
    target = _read_link_target(bridge)
    if target is None:
        state.update(exists=True, link=True, target=None, different=True)
        return state
    state.update(
        exists=True,
        link=True,
        target=target,
        different=not _path_is_same_text(target, str(item_root)),
    )
    return state


def _select_old_mod_root(entries: Sequence[str]) -> str | None:
    """Which root entry was the bridge folder when the link does not say.

    The one that holds Addons\\DayZ_MCP.pbo; failing that, the only one that
    is no longer on disk. None when it cannot be told apart.
    """
    with_bridge = [
        entry
        for entry in entries
        if _is_file(Path(entry) / "Addons" / "DayZ_MCP.pbo")
    ]
    if len(with_bridge) == 1:
        return with_bridge[0]
    missing = [entry for entry in entries if not os.path.exists(entry)]
    if len(missing) == 1:
        return missing[0]
    return None


def _update_policy_mod_folders(
    document: dict[str, object],
    *,
    managed_mods: Path,
    item_root: Path,
    link_target: str | None,
) -> tuple[bool, bool]:
    """Move the managed projects' bridge folder entries from the old one.

    Returns (document_changed, had_managed_project). Only entries that name
    the old folder change; every other root, project and order stays.
    """
    item_text = ntpath.normpath(str(item_root))
    managed_fold = _fold_path(str(managed_mods))
    link_old = (
        link_target
        if link_target is not None
        and not _path_is_same_text(link_target, item_text)
        else None
    )
    projects = document.get("projects")
    if not isinstance(projects, list):
        return False, False
    changed = False
    had_managed = False
    for project in projects:
        if not isinstance(project, dict):
            continue
        mods_root_value = project.get("mods_root")
        if (
            not isinstance(mods_root_value, str)
            or _fold_path(mods_root_value) != managed_fold
        ):
            continue
        had_managed = True
        mod_roots = project.get("mod_roots")
        if not isinstance(mod_roots, list):
            continue
        non_mods = [
            entry
            for entry in mod_roots
            if isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and _fold_path(entry["path"]) != managed_fold
        ]
        item_in_roots = any(
            _path_is_same_text(entry["path"], item_text) for entry in non_mods
        )
        old_folder: str | None = link_old
        unknown_old = False
        if old_folder is None and not item_in_roots:
            old_folder = _select_old_mod_root(
                [entry["path"] for entry in non_mods]
            )
            unknown_old = old_folder is None
        if old_folder is not None:
            new_mod_roots: list[object] = []
            changed_roots = False
            new_elsewhere = item_in_roots
            for entry in mod_roots:
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("path"), str)
                    and _path_is_same_text(entry["path"], old_folder)
                ):
                    changed_roots = True
                    if new_elsewhere:
                        continue
                    replacement = dict(entry)
                    replacement["path"] = item_text
                    new_mod_roots.append(replacement)
                else:
                    new_mod_roots.append(entry)
            if not changed_roots and not new_elsewhere:
                new_mod_roots.append(
                    {"path": item_text, "allow_root_junction": False}
                )
                changed_roots = True
            if changed_roots and new_mod_roots != mod_roots:
                project["mod_roots"] = new_mod_roots
                changed = True
        elif unknown_old:
            # default_base_mods stays: the bridge there would stop the default
            # extra_mods from naming it, and every run would miss the bridge.
            project["mod_roots"] = [
                *mod_roots,
                {"path": item_text, "allow_root_junction": False},
            ]
            changed = True
        base_mods = project.get("default_base_mods")
        if old_folder is not None and isinstance(base_mods, list):
            new_base: list[object] = []
            changed_base = False
            new_present = any(
                isinstance(value, str) and _path_is_same_text(value, item_text)
                for value in base_mods
            )
            for value in base_mods:
                if (
                    isinstance(value, str)
                    and ntpath.isabs(value)
                    and _path_is_same_text(value, old_folder)
                ):
                    changed_base = True
                    if new_present:
                        continue
                    new_base.append(item_text)
                else:
                    new_base.append(value)
            if changed_base:
                project["default_base_mods"] = new_base
                changed = True
    return changed, had_managed


def _reconcile_python_mod_folder(
    *,
    policy_path: Path,
    document: dict[str, object],
    user_base: Path,
    item_root: Path,
) -> dict[str, object]:
    """Check the bridge link and the policy's item entries against item_root."""
    mods_dir = user_base / "mods"
    link_state = _bridge_link_state(mods_dir, item_root)
    bridge = Path(str(link_state["path"]))
    changed, had_managed = _update_policy_mod_folders(
        document,
        managed_mods=mods_dir,
        item_root=item_root,
        link_target=(
            str(link_state["target"]) if link_state["link"] else None
        ),
    )
    blocked = None
    if link_state["exists"] and not link_state["link"] and had_managed:
        blocked = _blocked_bridge_or_destination(
            policy_path,
            "mods_bridge_junction",
            str(bridge),
            bridge,
            mods_dir=mods_dir,
        )
    elif (
        had_managed
        and link_state["link"]
        and isinstance(link_state["target"], str)
        and _path_is_same_text(str(link_state["target"]), str(mods_dir))
    ):
        # A bridge looping back to the mods root is not an old mod folder.
        blocked = _blocked_bridge_or_destination(
            policy_path,
            "mods_bridge_junction",
            str(bridge),
            bridge,
            mods_dir=mods_dir,
        )
    return {
        "blocked": blocked,
        "changed": changed,
        "had_managed": had_managed,
        "mods_dir": mods_dir,
        "link_different": bool(link_state["different"]),
        "link_missing": not bool(link_state["exists"])
        or bool(link_state["mods_missing"]),
        "link_target": link_state["target"],
    }


def _python_policy_project_report(
    document: dict[str, object],
    managed_mods: Path,
    project_mod: str | None = None,
) -> tuple[str, str] | None:
    projects = document.get("projects")
    if not isinstance(projects, list):
        return None
    managed_fold = _fold_path(str(managed_mods))
    found: tuple[str, str] | None = None
    for project in projects:
        if not isinstance(project, dict):
            continue
        mods_root_value = project.get("mods_root")
        if (
            not isinstance(mods_root_value, str)
            or _fold_path(mods_root_value) != managed_fold
        ):
            continue
        mod = project.get("mod")
        source = project.get("default_source")
        source_path = (
            source.get("path") if isinstance(source, dict) else None
        )
        if not (isinstance(mod, str) and isinstance(source_path, str)):
            continue
        if project_mod is not None and mod.casefold() == project_mod.casefold():
            return mod, source_path
        if found is None:
            found = (mod, source_path)
    return found


def _plan_compiled_launcher_policy(
    *,
    environ: Mapping[str, str],
    prerequisites: dict[str, dict[str, object]],
    item_root: Path | None,
    project_mod: str | None,
    project_source: str | None,
    project_dev_root: str | None,
    local_appdata: str | None,
) -> dict[str, object]:
    """Read-only planning for the launcher policy.

    Validates the flags and prerequisites, decides existing/needs_project or
    builds a write plan; every read (policy existence, is_dir, the single
    write rule) happens here so the caller can bound it with the probe
    deadline (review R3). Returns either a final policy report (state) or the
    write plan (encoded) for _execute_launcher_policy_write.
    """
    try:
        policy_path = _resolve_launcher_policy_path(environ)
    except ValueError:
        return {"state": "blocked", "path": None, "missing": ["policy_path"]}
    if project_mod is None or project_source is None:
        return {
            "state": "needs_project",
            "path": str(policy_path),
            "remedy": _POLICY_NEEDS_PROJECT_REMEDY,
        }
    blocked: list[str] = []
    for name in (
        "dayz_tools",
        "steam_client",
        "dayz_diag",
        "dayz_server_missions",
    ):
        if not prerequisites[name]["ok"]:
            blocked.append(name)
    bridge_named_mod = (
        isinstance(project_mod, str)
        and project_mod.casefold() in _BRIDGE_PROJECT_MOD_NAMES
    )
    if bridge_named_mod or _PROJECT_MOD_RE.fullmatch(project_mod) is None:
        blocked.append("project_mod")
    source_text: str | None = None
    if isinstance(project_source, str):
        candidate = ntpath.normpath(project_source)
        if _valid_policy_path(candidate) and _is_dir(Path(candidate)):
            source_text = candidate
    if source_text is None:
        blocked.append("project_source")
    dev_path: Path | None = None
    dev_text: str | None = None
    if project_dev_root is not None:
        candidate = ntpath.normpath(project_dev_root)
        if _valid_policy_path(candidate):
            dev_text = candidate
            dev_path = Path(candidate)
        else:
            blocked.append("project_dev_root")
    elif bridge_named_mod:
        dev_path = None
    elif _PROJECT_MOD_RE.fullmatch(project_mod) is not None and isinstance(
        local_appdata, str
    ) and local_appdata:
        dev_path = Path(local_appdata) / "DayZ_MCP" / "dayz-test-dev" / project_mod
        dev_text = ntpath.normpath(str(dev_path))
    else:
        blocked.append("project_dev_root")
    if blocked:
        blocked_result: dict[str, object] = {
            "state": "blocked",
            "path": str(policy_path),
            "missing": blocked,
        }
        if bridge_named_mod:
            blocked_result["remedy"] = _BRIDGE_PROJECT_MOD_REMEDY
        return blocked_result
    if os.path.lexists(str(policy_path)):
        return {"state": "existing", "path": str(policy_path)}
    if item_root is None:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["workshop_item"],
        }
    if not isinstance(local_appdata, str) or not local_appdata:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["local_appdata"],
        }
    assert dev_path is not None and dev_text is not None and source_text is not None
    missions_text = ntpath.normpath(str(prerequisites["dayz_server_missions"]["path"]))
    diag_text = ntpath.normpath(str(prerequisites["dayz_diag"]["path"]))
    item_text = ntpath.normpath(str(item_root))
    local_base = Path(local_appdata) / "DayZ_MCP"
    mods_dir = local_base / "mods"
    temp_dir = local_base / "build-temp"
    mods_text = ntpath.normpath(str(mods_dir))
    temp_text = ntpath.normpath(str(temp_dir))
    project: dict[str, object] = {
        "mod": project_mod,
        # The junction mods\@DayZ_MCP that setup creates is the bridge folder
        # the default extra_mods names; a base mod does not count as the
        # bridge (dayz_test_tool._extra_mods_with_bridge_default).
        "default_base_mods": [],
        "default_source": {"path": source_text, "allow_root_junction": False},
        "dev_root": {"path": dev_text, "allow_root_junction": False},
        "mission_roots": [
            {"path": missions_text, "allow_root_junction": False}
        ],
        "mod_roots": [
            # request_path_authority accredits the relative @DayZ_MCP bridge
            # only as a leaf mount point under a root that is itself a mount
            # point with allow_root_junction (setup creates mods as a junction).
            {"path": mods_text, "allow_root_junction": True},
            {"path": item_text, "allow_root_junction": False},
        ],
        "build_temp_root": temp_text,
        "build_source_basename": None,
        "diag_executable": diag_text,
        "game_directory": ntpath.dirname(diag_text),
        "mission_aliases": {
            "chernarus": ntpath.join(missions_text, "dayzOffline.chernarusplus"),
            "livonia": ntpath.join(missions_text, "dayzOffline.enoch"),
            "sakhal": ntpath.join(missions_text, "dayzOffline.sakhal"),
        },
        "mods_root": mods_text,
        "server_extra_args": [],
        "client_extra_args": [],
    }
    document = {"format_version": 1, "projects": [project]}
    encoded = (
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    # One write rule for every destination: existing components (no reparse
    # except the two junctions verified by physical destination) and the
    # resulting physical path (not inside source/item, nor containing them)
    # are checked before the first mkdir (review R3).
    protected = (Path(source_text), Path(item_text))
    bridge_for_write = _bridge_path(mods_dir)
    allowed = {
        mods_dir: local_base / _MODS_STORE_DIR,
        bridge_for_write: Path(item_text),
    }
    for destination, key, directory in _policy_write_destinations(
        dev_path, mods_dir, temp_dir, policy_path, project_mod
    ):
        problem = _write_destination_problem(
            destination,
            protected=protected,
            allowed_links=allowed,
            directory=directory,
        )
        if problem is not None:
            return _blocked_destination(policy_path, key, problem, destination)
    return {
        "policy_path": policy_path,
        "encoded": encoded,
        "dev_path": dev_path,
        "mods_dir": mods_dir,
        "temp_dir": temp_dir,
        "item_root": Path(item_text),
        "source_path": Path(source_text),
        "project_mod": project_mod,
    }


def _plan_launcher_policy(
    *,
    environ: Mapping[str, str],
    prerequisites: dict[str, dict[str, object]],
    item_root: Path | None,
    project_mod: str | None,
    project_source: str | None,
    project_dev_root: str | None,
    local_appdata: str | None,
    python_launcher: bool = False,
) -> dict[str, object]:
    if python_launcher:
        return _plan_python_launcher_policy(
            environ=environ,
            prerequisites=prerequisites,
            item_root=item_root,
            project_mod=project_mod,
            project_source=project_source,
            project_dev_root=project_dev_root,
        )
    return _plan_compiled_launcher_policy(
        environ=environ,
        prerequisites=prerequisites,
        item_root=item_root,
        project_mod=project_mod,
        project_source=project_source,
        project_dev_root=project_dev_root,
        local_appdata=local_appdata,
    )


def _python_policy_builder_missing(policy_path: Path) -> dict[str, object]:
    return {
        "state": "blocked",
        "path": str(policy_path),
        "missing": [_LAUNCHER_BUILDER_MISSING],
        "remedy": _LAUNCHER_BUILDER_MISSING_REMEDY,
    }


def _python_policy_invalid(policy_path: Path, detail: str | None = None) -> dict[str, object]:
    result: dict[str, object] = {
        "state": "blocked",
        "path": str(policy_path),
        "missing": ["policy_invalid"],
        "remedy": (
            _POLICY_INVALID_REMEDY
            if detail is None
            else f"{_POLICY_INVALID_REMEDY}: {detail}"
        ),
    }
    if detail is not None:
        result["detail"] = detail
    return result


def _reconcile_write_destinations(
    plan: Mapping[str, object],
) -> tuple[tuple[Path, str, bool], ...]:
    """Every path the reconcile path writes, with its blocked key and kind."""
    mods_dir = plan["mods_dir"]
    policy_path = plan["policy_path"]
    assert isinstance(mods_dir, Path) and isinstance(policy_path, Path)
    destinations: tuple[tuple[Path, str, bool], ...] = (
        (mods_dir.parent / _MODS_STORE_DIR, "mods_store", True),
        (mods_dir, "mods_root_junction", True),
        (_bridge_path(mods_dir), "mods_bridge_junction", True),
    )
    if isinstance(plan.get("encoded"), bytes):
        previous_path = plan.get("previous_path")
        destinations += (
            (policy_path.parent, "policy_write", True),
            (policy_path, "policy_write", False),
        )
        if isinstance(previous_path, Path):
            destinations += ((previous_path, "policy_write", False),)
    return destinations


def _reconcile_destination_problem(
    plan: Mapping[str, object],
) -> tuple[str, str, Path] | None:
    mods_dir = plan["mods_dir"]
    item_root = plan["item_root"]
    assert isinstance(mods_dir, Path) and isinstance(item_root, Path)
    stored_sources = plan.get("protected_sources")
    protected = (
        item_root,
        *(
            (Path(text) for text in stored_sources if isinstance(text, str))
            if isinstance(stored_sources, list)
            else ()
        ),
    )
    bridge = _bridge_path(mods_dir)
    allowed = {
        mods_dir: mods_dir.parent / _MODS_STORE_DIR,
        bridge: item_root,
    }
    for destination, key, directory in _reconcile_write_destinations(plan):
        problem = _write_destination_problem(
            destination,
            protected=protected,
            allowed_links=allowed,
            directory=directory,
            replaceable_links=(bridge,),
        )
        if problem is not None:
            return key, problem, destination
    return None


def _plan_python_existing_policy_only(
    *,
    environ: Mapping[str, str],
    policy_path: Path,
    item_root: Path | None,
    project_mod: str | None = None,
) -> dict[str, object]:
    """Existing policy without project flags: keep it or follow the item."""
    try:
        original = policy_path.read_bytes()
    except OSError:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["policy_write"],
        }
    loaded = _load_policy_document(original)
    accepted = None if loaded is None else _policy_document_valid(loaded)
    if loaded is not None and accepted is None:
        return _python_policy_builder_missing(policy_path)
    if accepted is not True:
        return _python_policy_invalid(policy_path, _policy_invalid_detail(accepted))
    assert isinstance(loaded, dict)
    user_base = _user_dayz_base(environ)
    if item_root is None or user_base is None:
        return {"state": "existing", "path": str(policy_path)}
    document = copy.deepcopy(loaded)
    reconcile = _reconcile_python_mod_folder(
        policy_path=policy_path,
        document=document,
        user_base=user_base,
        item_root=item_root,
    )
    if reconcile["blocked"] is not None:
        blocked_result = reconcile["blocked"]
        assert isinstance(blocked_result, dict)
        return blocked_result
    if not reconcile["had_managed"]:
        return {"state": "existing", "path": str(policy_path)}
    if (
        not reconcile["changed"]
        and not reconcile["link_different"]
        and not reconcile["link_missing"]
    ):
        return {"state": "existing", "path": str(policy_path)}
    item_text = ntpath.normpath(str(item_root))
    plan: dict[str, object] = {
        "policy_path": policy_path,
        "mods_dir": reconcile["mods_dir"],
        "item_root": Path(item_text),
        "python": True,
        "reconcile_only": True,
        "mod_folder": item_text,
    }
    protected_sources: list[str] = []
    projects = document.get("projects")
    if isinstance(projects, list):
        for project in projects:
            if not isinstance(project, dict):
                continue
            source = project.get("default_source")
            if isinstance(source, dict) and isinstance(source.get("path"), str):
                protected_sources.append(str(source["path"]))
    plan["protected_sources"] = protected_sources
    if reconcile["changed"]:
        accepted = _policy_document_valid(document)
        if accepted is None:
            return _python_policy_builder_missing(policy_path)
        if accepted is not True:
            return _python_policy_invalid(policy_path, _policy_invalid_detail(accepted))
        plan["encoded"] = (
            json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        plan["previous_path"] = policy_path.with_name(
            policy_path.name + _PREVIOUS_POLICY_SUFFIX
        )
        plan["original_bytes"] = original
        plan["replace"] = True
    problem = _reconcile_destination_problem(plan)
    if problem is not None:
        key, problem_path, destination = problem
        return _blocked_bridge_or_destination(
            policy_path,
            key,
            problem_path,
            destination,
            mods_dir=Path(str(reconcile["mods_dir"])),
        )
    report = _python_policy_project_report(
        document, Path(str(reconcile["mods_dir"])), project_mod
    )
    if report is not None:
        plan["project_mod"] = report[0]
        plan["source_path"] = Path(report[1])
    return plan


def _project_source_conflict_remedy(project_mod: str, old_source: str) -> str:
    quoted = subprocess.list2cmdline([old_source])
    return (
        f"the launcher policy already has a project named {project_mod} with "
        f"the source {quoted}; pass --project-mod <AnotherName> for a new "
        f"project, or move the folder {quoted} aside and run dayz-mcp setup "
        "--json again"
    )


def _project_folder_name_remedy(project_mod: str, source_text: str) -> str:
    folder = subprocess.list2cmdline([source_text])
    folder_name = ntpath.basename(source_text)
    if _PROJECT_MOD_RE.fullmatch(folder_name) is None or (
        folder_name.casefold() in _BRIDGE_PROJECT_MOD_NAMES
    ):
        return _PROJECT_FOLDER_RENAME_REMEDY.format(mod=project_mod, folder=folder)
    quoted_name = subprocess.list2cmdline([folder_name])
    return _PROJECT_FOLDER_NAME_REMEDY.format(
        mod=project_mod, folder=folder, folder_name=quoted_name
    )


def _plan_python_launcher_policy(
    *,
    environ: Mapping[str, str],
    prerequisites: dict[str, dict[str, object]],
    item_root: Path | None,
    project_mod: str | None,
    project_source: str | None,
    project_dev_root: str | None,
) -> dict[str, object]:
    """Read-only planning for the Python launcher.

    Without flags and without a policy the default project is the starter mod
    under %USERPROFILE%\\DayZ_MCP\\projects. With flags and no policy it writes
    a new policy. With flags and a valid policy: the same mod and source is
    ``existing``, the same mod with another source is ``blocked`` unless its
    old source folder is gone: then only the source path of that project
    changes and the file is replaced in one step; an unknown mod is added and
    the file replaced in one step (previous kept beside it). The source folder
    must be named like the mod, ignoring case: AddonBuilder names the .pbo
    after the folder. A policy the builder's validation refuses is ``blocked``
    and not touched.
    """
    try:
        policy_path = _resolve_launcher_policy_path(environ)
    except ValueError:
        return {"state": "blocked", "path": None, "missing": ["policy_path"]}
    policy_exists = os.path.lexists(str(policy_path))
    starter = False
    if project_mod is None and project_source is None:
        if policy_exists:
            return _plan_python_existing_policy_only(
                environ=environ,
                policy_path=policy_path,
                item_root=item_root,
                project_mod=project_mod,
            )
        starter = True
        project_mod = _STARTER_MOD_NAME
    elif project_mod is None or project_source is None:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["project_mod" if project_mod is None else "project_source"],
        }
    blocked: list[str] = []
    for name in _PYTHON_POLICY_PREREQUISITES:
        if not prerequisites[name]["ok"]:
            blocked.append(name)
    bridge_named_mod = (
        isinstance(project_mod, str)
        and project_mod.casefold() in _BRIDGE_PROJECT_MOD_NAMES
    )
    if bridge_named_mod or _PROJECT_MOD_RE.fullmatch(project_mod) is None:
        blocked.append("project_mod")
    source_text: str | None = None
    dev_text_flag: str | None = None
    folder_name_remedy: str | None = None
    if not starter:
        if isinstance(project_source, str):
            candidate = ntpath.normpath(project_source)
            if _valid_policy_path(candidate) and _is_dir(Path(candidate)):
                source_text = candidate
        if source_text is None:
            blocked.append("project_source")
        elif (
            not bridge_named_mod
            and _PROJECT_MOD_RE.fullmatch(project_mod) is not None
            and ntpath.basename(source_text).casefold() != project_mod.casefold()
        ):
            # AddonBuilder names the built .pbo after the source folder; the
            # launcher expects <mod>.pbo.
            blocked.append("project_source")
            folder_name_remedy = _project_folder_name_remedy(project_mod, source_text)
        if project_dev_root is not None:
            candidate = ntpath.normpath(project_dev_root)
            if _valid_policy_path(candidate):
                dev_text_flag = candidate
            else:
                blocked.append("project_dev_root")
    if blocked:
        blocked_result: dict[str, object] = {
            "state": "blocked",
            "path": str(policy_path),
            "missing": blocked,
        }
        if bridge_named_mod:
            blocked_result["remedy"] = _BRIDGE_PROJECT_MOD_REMEDY
        elif folder_name_remedy is not None:
            blocked_result["remedy"] = folder_name_remedy
        return blocked_result
    if item_root is None:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["workshop_item"],
        }
    user_base = _user_dayz_base(environ)
    if user_base is None:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["userprofile"],
            "remedy": _USERPROFILE_REMEDY,
        }
    assert isinstance(project_mod, str)
    if starter:
        source_path = user_base / _PROJECTS_SUBDIR / project_mod
        source_text = ntpath.normpath(str(source_path))
    else:
        assert source_text is not None
        source_path = Path(source_text)
    if dev_text_flag is not None:
        dev_path = Path(dev_text_flag)
        dev_text = dev_text_flag
    else:
        dev_path = user_base / "dayz-test-dev" / project_mod
        dev_text = ntpath.normpath(str(dev_path))
    mods_dir = user_base / "mods"
    temp_dir = user_base / "build-temp"
    item_text = ntpath.normpath(str(item_root))
    new_policy_link_changes = False
    if not policy_exists:
        bridge_state = _bridge_link_state(mods_dir, item_root)
        bridge_for_write = Path(str(bridge_state["path"]))
        new_policy_link_changes = bool(
            bridge_state["link"] and bridge_state["different"]
        )
    else:
        bridge_for_write = _bridge_path(mods_dir)
    replaceable_links = (bridge_for_write,)
    project = _project_intent(
        project_mod=project_mod,
        source_text=source_text,
        dev_text=dev_text,
        mods_text=ntpath.normpath(str(mods_dir)),
        temp_text=ntpath.normpath(str(temp_dir)),
        missions_text=ntpath.normpath(str(prerequisites["dayz_server_missions"]["path"])),
        diag_text=ntpath.normpath(str(prerequisites["dayz_diag"]["path"])),
        item_text=item_text,
    )
    allowed = {
        mods_dir: user_base / _MODS_STORE_DIR,
        bridge_for_write: Path(item_text),
    }
    previous_path = policy_path.with_name(policy_path.name + _PREVIOUS_POLICY_SUFFIX)
    original: bytes | None = None
    existing_document: dict[str, object] | None = None
    existing_projects: list[object] = []
    reconcile: dict[str, object] | None = None
    update_index: int | None = None

    def builder_missing() -> dict[str, object]:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": [_LAUNCHER_BUILDER_MISSING],
            "remedy": _LAUNCHER_BUILDER_MISSING_REMEDY,
        }

    # The policy is read and checked first: an existing, conflicting or
    # invalid file answers before any write destination is judged.
    if policy_exists:
        try:
            original = policy_path.read_bytes()
        except OSError:
            return {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["policy_write"],
            }
        loaded = _load_policy_document(original)
        accepted = None if loaded is None else _policy_document_valid(loaded)
        if loaded is not None and accepted is None:
            return builder_missing()
        if accepted is not True:
            return _python_policy_invalid(policy_path, _policy_invalid_detail(accepted))
        assert isinstance(loaded, dict)
        projects_value = loaded["projects"]
        assert isinstance(projects_value, list)
        for index, existing in enumerate(projects_value):
            if not isinstance(existing, dict):
                continue
            if str(existing.get("mod", "")).casefold() != project_mod.casefold():
                continue
            existing_root_value = existing.get("default_source")
            existing_source = (
                existing_root_value.get("path", "")
                if isinstance(existing_root_value, dict)
                else ""
            )
            if isinstance(existing_source, str) and _same_path(
                existing_source, source_text
            ):
                return _plan_python_existing_policy_only(
                    environ=environ,
                    policy_path=policy_path,
                    item_root=item_root,
                    project_mod=project_mod,
                )
            if not (
                isinstance(existing_source, str)
                and existing_source
                and not os.path.exists(existing_source)
            ):
                return {
                    "state": "blocked",
                    "path": str(policy_path),
                    "missing": ["project_source"],
                    "remedy": _project_source_conflict_remedy(
                        project_mod,
                        existing_source if isinstance(existing_source, str) else "",
                    ),
                }
            # The mod's source folder is gone: only that project's source
            # path changes, everything else in the entry stays.
            update_index = index
            break
        existing_document = loaded
        existing_projects = projects_value
        reconcile = _reconcile_python_mod_folder(
            policy_path=policy_path,
            document=existing_document,
            user_base=user_base,
            item_root=item_root,
        )
        if reconcile["blocked"] is not None:
            blocked_result = reconcile["blocked"]
            assert isinstance(blocked_result, dict)
            return blocked_result
        if update_index is not None:
            update_project = existing_projects[update_index]
            if isinstance(update_project, dict):
                update_dev_root = update_project.get("dev_root")
                if isinstance(update_dev_root, dict) and isinstance(
                    update_dev_root.get("path"), str
                ):
                    dev_path = Path(str(update_dev_root["path"]))
                    dev_text = ntpath.normpath(str(dev_path))
    existing_sources: list[Path] = []
    for existing in existing_projects:
        if not isinstance(existing, dict):
            continue
        existing_root = existing.get("default_source")
        if isinstance(existing_root, dict) and isinstance(existing_root.get("path"), str):
            existing_sources.append(Path(str(existing_root["path"])))
    destinations = _policy_write_destinations(
        dev_path,
        mods_dir,
        temp_dir,
        policy_path,
        project_mod,
        previous_path if policy_exists else None,
    )
    if starter:
        # The project folder is the source itself: it is checked against the
        # Workshop item only, not against the source it becomes.
        starter_protected = (Path(item_text),)
        problem = _write_destination_problem(
            source_path,
            protected=starter_protected,
            allowed_links=allowed,
            directory=True,
        )
        if problem is not None:
            return _blocked_destination(policy_path, "project_folder", problem, source_path)
        if not os.path.lexists(str(source_path)):
            for relative in starter_project.files(project_mod):
                destination = source_path / relative
                problem = _write_destination_problem(
                    destination,
                    protected=starter_protected,
                    allowed_links=allowed,
                    directory=False,
                )
                if problem is not None:
                    return _blocked_destination(
                        policy_path, "project_folder", problem, destination
                    )
    protected = (source_path, Path(item_text), *existing_sources)
    for destination, key, directory in destinations:
        problem = _write_destination_problem(
            destination,
            protected=protected,
            allowed_links=allowed,
            directory=directory,
            replaceable_links=replaceable_links,
        )
        if problem is not None:
            blocked_result = _blocked_destination(policy_path, key, problem, destination)
            if key == "mods_bridge_junction" and not _is_junction_link(destination):
                blocked_result["remedy"] = _mods_bridge_folder_remedy(
                    destination, mods_dir
                )
            return blocked_result
    if existing_document is not None:
        assert original is not None
        updated = dict(existing_document)
        if update_index is not None:
            assert source_text is not None
            updated_projects = list(existing_projects)
            previous_project = updated_projects[update_index]
            assert isinstance(previous_project, dict)
            previous_root = previous_project.get("default_source")
            assert isinstance(previous_root, dict)
            replacement = dict(previous_project)
            replacement["default_source"] = {
                **previous_root,
                "path": source_text,
            }
            updated_projects[update_index] = replacement
            updated["projects"] = updated_projects
        else:
            updated["projects"] = [*existing_projects, project]
        accepted = _policy_document_valid(updated)
        if accepted is None:
            return builder_missing()
        if accepted is not True:
            return _python_policy_invalid(policy_path, _policy_invalid_detail(accepted))
        encoded = (
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        result_plan: dict[str, object] = {
            "policy_path": policy_path,
            "encoded": encoded,
            "previous_path": previous_path,
            "original_bytes": original,
            "dev_path": dev_path,
            "mods_dir": mods_dir,
            "temp_dir": temp_dir,
            "item_root": Path(item_text),
            "source_path": source_path,
            "project_mod": project_mod,
            "protected_sources": [str(path) for path in existing_sources],
            "starter": False,
            "starter_files": {},
            "replace": True,
            "python": True,
        }
        if reconcile is not None and (
            reconcile["changed"]
            or reconcile["link_different"]
            or reconcile["link_missing"]
        ):
            result_plan["mod_folder"] = item_text
        return result_plan
    document = {"format_version": 1, "projects": [project]}
    accepted = _policy_document_valid(document)
    if accepted is None:
        return builder_missing()
    if accepted is not True:
        return _python_policy_invalid(policy_path, _policy_invalid_detail(accepted))
    encoded = (
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    create_starter = starter and not os.path.lexists(str(source_path))
    starter_files = starter_project.files(project_mod) if create_starter else {}
    result_plan = {
        "policy_path": policy_path,
        "encoded": encoded,
        "dev_path": dev_path,
        "mods_dir": mods_dir,
        "temp_dir": temp_dir,
        "item_root": Path(item_text),
        "source_path": source_path,
        "project_mod": project_mod,
        "protected_sources": [],
        "starter": starter,
        "starter_files": starter_files,
        "replace": False,
        "python": True,
    }
    if new_policy_link_changes:
        result_plan["mod_folder"] = item_text
    return result_plan


def _prepare_project_mod_folder(
    store: Path,
    project_mod: str,
    *,
    probe_timeout_s: float | None = None,
) -> bool:
    """Create ``mods-store\\@<mod>\\Addons`` create-only, never replacing a node."""
    mod_dir = store / ("@" + project_mod)
    addons = mod_dir / "Addons"

    def plain_dir(path: Path) -> bool:
        return _is_dir(path) and not _is_reparse_point(path)

    if _bounded_read(lambda: os.path.lexists(str(mod_dir)), probe_timeout_s):
        if not _bounded_read(lambda: plain_dir(mod_dir), probe_timeout_s):
            return False
    else:
        try:
            mod_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        if not _bounded_read(lambda: plain_dir(mod_dir), probe_timeout_s):
            return False
    if not _bounded_read(lambda: os.path.lexists(str(addons)), probe_timeout_s):
        try:
            addons.mkdir(exist_ok=True)
        except OSError:
            return False
    return bool(_bounded_read(lambda: plain_dir(addons), probe_timeout_s))


def _replace_policy_with_previous(
    policy_path: Path,
    previous_path: Path,
    original_bytes: bytes,
    encoded: bytes,
) -> dict[str, object]:
    """Replace the policy in one step, keeping the file setup read beside it.

    The complete new document is written and fsynced to a temporary file
    first, the version setup read goes to ``*.previous`` through its own
    fsynced temporary file and ``os.replace``, and the policy is replaced with
    ``os.replace``. Nothing is written when the policy no longer holds the
    bytes this run read.
    """
    def blocked(missing: str, **extra: object) -> dict[str, object]:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": [missing],
            **extra,
        }

    def current() -> bytes | None:
        try:
            return policy_path.read_bytes()
        except OSError:
            return None

    if current() != original_bytes:
        return blocked("policy_changed", remedy=_POLICY_CHANGED_REMEDY)
    new_name: str | None = None
    previous_name: str | None = None
    try:
        descriptor, new_name = tempfile.mkstemp(
            prefix="." + policy_path.name + ".",
            suffix=".tmp",
            dir=str(policy_path.parent),
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        descriptor, previous_name = tempfile.mkstemp(
            prefix="." + previous_path.name + ".",
            suffix=".tmp",
            dir=str(previous_path.parent),
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(original_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        if current() != original_bytes:
            return blocked("policy_changed", remedy=_POLICY_CHANGED_REMEDY)
        os.replace(previous_name, previous_path)
        previous_name = None
        os.replace(new_name, policy_path)
        new_name = None
    except OSError:
        return blocked("policy_write")
    finally:
        for leftover in (new_name, previous_name):
            if leftover is not None:
                try:
                    os.unlink(leftover)
                except OSError:
                    pass
    return {"state": "updated", "path": str(policy_path)}


def _prepare_starter_project(
    source_path: Path,
    starter_files: Mapping[str, object],
    *,
    protected: Sequence[Path] = (),
    allowed_links: Mapping[Path, Path] | None = None,
    probe_timeout_s: float | None = None,
) -> bool:
    """Create the starter project folder and its files under the write rule.

    Every read-only check runs under the probe deadline; only mkdir and the
    create-only file publishes run on this thread. An existing plain folder
    is used as it is and nothing inside it is written; a file or reparse
    point there fails instead of publishing a policy that points at it.
    """
    destinations = ((source_path, True),) + tuple(
        (source_path / relative, False)
        for relative, payload in starter_files.items()
        if isinstance(relative, str) and isinstance(payload, bytes)
    )

    def destinations_blocked() -> bool:
        for destination, directory in destinations:
            if (
                _write_destination_problem(
                    destination,
                    protected=protected,
                    allowed_links=allowed_links,
                    directory=directory,
                )
                is not None
            ):
                return True
        return False

    if _bounded_read(destinations_blocked, probe_timeout_s):
        return False

    def plain_folder() -> bool:
        return (
            _is_dir(source_path)
            and not _is_reparse_point(source_path)
        )

    if _bounded_read(lambda: os.path.lexists(str(source_path)), probe_timeout_s):
        return bool(_bounded_read(plain_folder, probe_timeout_s))
    # Stage the whole folder in a sibling temporary directory and publish it
    # with one rename, create-only: an interrupted write never leaves a
    # partial MyFirstMod folder that a later run would take as the user's.
    try:
        source_path.parent.mkdir(parents=True, exist_ok=True)
        # mkdtemp on Windows gives the folder a protected DACL of its own
        # (SYSTEM, Administrators and the owner), and the rename keeps it:
        # a starter mod made from an elevated terminal could not be opened by
        # the user afterwards. os.mkdir without a mode lets it inherit.
        staging = source_path.parent / (
            "." + source_path.name + "." + secrets.token_hex(8)
        )
        os.mkdir(staging)
    except OSError:
        return False
    try:
        for relative, payload in starter_files.items():
            if not isinstance(relative, str) or not isinstance(payload, bytes):
                continue
            staged = staging / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            with open(staged, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        os.rename(staging, source_path)
    except FileExistsError:
        shutil.rmtree(staging, ignore_errors=True)
        return bool(_bounded_read(plain_folder, probe_timeout_s))
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        return False
    if not _bounded_read(plain_folder, probe_timeout_s):
        return False
    if not _bounded_read(
        lambda: _write_destination_problem(
            source_path,
            protected=protected,
            allowed_links=allowed_links,
            directory=True,
        )
        is None,
        probe_timeout_s,
    ):
        return False
    return True


def _execute_python_reconcile(
    plan: dict[str, object],
    *,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
) -> dict[str, object]:
    """Bring the link and, when encoded, the policy to the planned item."""
    policy_path = plan["policy_path"]
    mods_dir = plan["mods_dir"]
    item_root = plan["item_root"]
    assert isinstance(policy_path, Path) and isinstance(mods_dir, Path)
    assert isinstance(item_root, Path)
    bridge = mods_dir / _BRIDGE_MOD_DIR
    stored_sources = plan.get("protected_sources")
    protected = (
        item_root,
        *(
            (Path(text) for text in stored_sources if isinstance(text, str))
            if isinstance(stored_sources, list)
            else ()
        ),
    )
    allowed = {
        mods_dir: mods_dir.parent / _MODS_STORE_DIR,
        bridge: item_root,
    }
    try:
        found = _bounded_read(
            lambda: _reconcile_destination_problem(plan), probe_timeout_s
        )
    except _BoundedReadTimeout as error:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "error": error.error,
        }
    if isinstance(found, tuple) and len(found) == 3:
        key, problem_path, destination = found
        return _blocked_bridge_or_destination(
            policy_path,
            key,
            problem_path,
            destination,
            mods_dir=mods_dir,
        )
    old_target: str | None = None
    replaced = False
    created_link = False
    try:
        state = _bounded_read(
            lambda: _bridge_link_state(mods_dir, item_root), probe_timeout_s
        )
        mods_existed = _bounded_read(
            lambda: os.path.lexists(str(mods_dir)), probe_timeout_s
        )
    except _BoundedReadTimeout as error:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "error": error.error,
        }
    assert isinstance(state, dict)
    link_was_missing = not bool(state["exists"]) or bool(state["mods_missing"])
    bridge = Path(str(state["path"]))
    if state["exists"] and not state["link"]:
        return _blocked_bridge_or_destination(
            policy_path,
            "mods_bridge_junction",
            str(bridge),
            bridge,
            mods_dir=mods_dir,
        )

    def restore_bridge() -> None:
        if not (replaced or created_link):
            return
        try:
            os.rmdir(str(bridge))
        except OSError:
            return
        if old_target is not None:
            _create_directory_link(bridge, Path(old_target))

    if state["link"] and state["different"]:
        old_target = str(state["target"]) if state["target"] is not None else None
        try:
            os.rmdir(str(bridge))
        except OSError:
            return {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["mods_bridge_junction"],
            }
        if not _create_directory_link(bridge, item_root):
            if old_target is not None:
                _create_directory_link(bridge, Path(old_target))
            return {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["mods_bridge_junction"],
            }
        replaced = True
    try:
        prepared = _prepare_mod_root(
            mods_dir,
            item_root,
            protected=protected,
            allowed_links=allowed,
            probe_timeout_s=probe_timeout_s,
        )
    except _BoundedReadTimeout as error:
        restore_bridge()
        return {
            "state": "blocked",
            "path": str(policy_path),
            "error": error.error,
        }
    if not prepared:
        restore_bridge()
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["mods_root_junction"],
        }
    if link_was_missing and mods_existed:
        created_link = True
    link_changed = replaced or link_was_missing

    encoded = plan.get("encoded")
    if isinstance(encoded, bytes):
        previous_path = plan.get("previous_path")
        original_bytes = plan.get("original_bytes")
        assert isinstance(previous_path, Path) and isinstance(original_bytes, bytes)
        result = _replace_policy_with_previous(
            policy_path, previous_path, original_bytes, encoded
        )
        if result.get("state") != "updated":
            restore_bridge()
            return result
        project_mod = plan.get("project_mod")
        source_path = plan.get("source_path")
        if isinstance(project_mod, str) and isinstance(source_path, Path):
            result["project"] = {
                "mod": project_mod,
                "source": ntpath.normpath(str(source_path)),
            }
        if link_changed or plan.get("mod_folder") is not None:
            result["mod_folder"] = ntpath.normpath(str(item_root))
        return result
    result = {"state": "existing", "path": str(policy_path)}
    if link_changed:
        result["mod_folder"] = ntpath.normpath(str(item_root))
    return result


def _execute_launcher_policy_write(
    plan: dict[str, object],
    *,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
) -> dict[str, object]:
    """Run the planned writes on the calling (main) thread, after the reads.

    Every repetition of the read-only write rule runs through the probe
    deadline mechanism (a fresh probe_timeout_s budget each time): one before
    the first mkdir and one after the mods/bridge junctions exist, before the
    policy is published. A read that outlives its budget answers blocked with
    error probe_timeout and no further write happens. mkdir, the junctions and
    the policy publication stay on this thread (review R4).
    """
    policy_path = plan["policy_path"]
    if plan.get("reconcile_only") is True:
        return _execute_python_reconcile(plan, probe_timeout_s=probe_timeout_s)
    encoded = plan["encoded"]
    dev_path = plan["dev_path"]
    mods_dir = plan["mods_dir"]
    temp_dir = plan["temp_dir"]
    item_root = plan["item_root"]
    source_path = plan["source_path"]
    project_mod = plan["project_mod"]
    assert isinstance(policy_path, Path) and isinstance(encoded, bytes)
    assert isinstance(dev_path, Path) and isinstance(mods_dir, Path)
    assert isinstance(temp_dir, Path) and isinstance(item_root, Path)
    assert isinstance(source_path, Path) and isinstance(project_mod, str)
    previous_path = plan.get("previous_path")
    previous_destination = previous_path if isinstance(previous_path, Path) else None
    replace = plan.get("replace") is True
    original_bytes = plan.get("original_bytes")
    starter_files = plan.get("starter_files")
    if not isinstance(starter_files, dict):
        starter_files = {}
    stored_sources = plan.get("protected_sources")
    protected_sources = (
        tuple(Path(text) for text in stored_sources if isinstance(text, str))
        if isinstance(stored_sources, list)
        else ()
    )
    starter = plan.get("starter") is True
    destinations = _policy_write_destinations(
        dev_path,
        mods_dir,
        temp_dir,
        policy_path,
        project_mod,
        previous_destination,
    )
    protected = (source_path, item_root, *protected_sources)
    starter_protected = (item_root,)
    bridge_write = _bridge_path(mods_dir)
    allowed = {
        mods_dir: mods_dir.parent / _MODS_STORE_DIR,
        bridge_write: item_root,
    }
    replaceable_links = (bridge_write,) if plan.get("python") is True else ()
    rules: list[tuple[Path, str, bool, tuple[Path, ...]]] = [
        (destination, key, directory, protected)
        for destination, key, directory in destinations
    ]
    if starter:
        rules.append((source_path, "project_folder", True, starter_protected))
        for relative in starter_files:
            if isinstance(relative, str):
                rules.append(
                    (
                        source_path / relative,
                        "project_folder",
                        False,
                        starter_protected,
                    )
                )

    def first_rule_problem() -> tuple[str, str, Path] | None:
        for destination, key, directory, rule_protected in rules:
            problem = _write_destination_problem(
                destination,
                protected=rule_protected,
                allowed_links=allowed,
                directory=directory,
                replaceable_links=replaceable_links,
            )
            if problem is not None:
                return key, problem, destination
        return None

    def blocked_rule() -> dict[str, object] | None:
        try:
            found = _bounded_read(first_rule_problem, probe_timeout_s)
        except _BoundedReadTimeout as error:
            return {
                "state": "blocked",
                "path": str(policy_path),
                "error": error.error,
            }
        if isinstance(found, tuple) and len(found) == 3:
            key, problem, destination = found
            blocked_result = _blocked_destination(
                policy_path, key, problem, destination
            )
            if (
                key == "mods_bridge_junction"
                and plan.get("python") is True
                and not _is_junction_link(destination)
            ):
                blocked_result["remedy"] = _mods_bridge_folder_remedy(
                    destination, mods_dir
                )
            return blocked_result
        return None

    def blocked_read(error: _BoundedReadTimeout) -> dict[str, object]:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "error": error.error,
        }

    bridge_replaced = False
    old_bridge_target: str | None = None
    bridge = bridge_write

    def restore_bridge() -> None:
        if not bridge_replaced:
            return
        try:
            os.rmdir(str(bridge))
        except OSError:
            return
        if old_bridge_target is not None:
            _create_directory_link(bridge, Path(old_bridge_target))

    blocked = blocked_rule()
    if blocked is not None:
        return blocked
    bridge_state: object = None
    if plan.get("python") is True:
        try:
            bridge_state = _bounded_read(
                lambda: _bridge_link_state(mods_dir, item_root), probe_timeout_s
            )
        except _BoundedReadTimeout as error:
            return blocked_read(error)
        assert isinstance(bridge_state, dict)
        bridge = Path(str(bridge_state["path"]))
        if bridge_state["exists"] and not bridge_state["link"]:
            return _blocked_bridge_or_destination(
                policy_path,
                "mods_bridge_junction",
                str(bridge),
                bridge,
                mods_dir=mods_dir,
            )
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        dev_path.mkdir(parents=True, exist_ok=True)
        policy_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["policy_write"],
        }
    if plan.get("python") is True:
        assert isinstance(bridge_state, dict)
        if (
            bridge_state["exists"]
            and bridge_state["link"]
            and bridge_state["different"]
        ):
            old_bridge_target = (
                str(bridge_state["target"])
                if bridge_state["target"] is not None
                else None
            )
            try:
                os.rmdir(str(bridge))
            except OSError:
                return {
                    "state": "blocked",
                    "path": str(policy_path),
                    "missing": ["mods_bridge_junction"],
                }
            if not _create_directory_link(bridge, item_root):
                if old_bridge_target is not None:
                    _create_directory_link(bridge, Path(old_bridge_target))
                return {
                    "state": "blocked",
                    "path": str(policy_path),
                    "missing": ["mods_bridge_junction"],
                }
            bridge_replaced = True
    try:
        prepared_mod_root = _prepare_mod_root(
            mods_dir,
            item_root,
            protected=protected,
            allowed_links=allowed,
            probe_timeout_s=probe_timeout_s,
        )
    except _BoundedReadTimeout as error:
        restore_bridge()
        return blocked_read(error)
    if not prepared_mod_root:
        restore_bridge()
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["mods_root_junction"],
        }
    # The mods/bridge junctions now exist: repeat the rule through them, still
    # under the probe deadline, before writing the dev root or the policy.
    blocked = blocked_rule()
    if blocked is not None:
        restore_bridge()
        return blocked
    if plan.get("python") is True:
        try:
            prepared_mod_folder = _prepare_project_mod_folder(
                mods_dir.parent / _MODS_STORE_DIR,
                project_mod,
                probe_timeout_s=probe_timeout_s,
            )
        except _BoundedReadTimeout as error:
            restore_bridge()
            return blocked_read(error)
        if not prepared_mod_folder:
            restore_bridge()
            return {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["build_output"],
            }
    try:
        prepared_dev_root = _prepare_dev_root(
            dev_path,
            protected=protected,
            allowed_links=allowed,
            probe_timeout_s=probe_timeout_s,
        )
    except _BoundedReadTimeout as error:
        restore_bridge()
        return blocked_read(error)
    if not prepared_dev_root:
        restore_bridge()
        return {
            "state": "blocked",
            "path": str(policy_path),
            "missing": ["dev_root_resources"],
        }
    if starter_files:
        try:
            prepared_starter = _prepare_starter_project(
                source_path,
                starter_files,
                protected=starter_protected,
                allowed_links=allowed,
                probe_timeout_s=probe_timeout_s,
            )
        except _BoundedReadTimeout as error:
            restore_bridge()
            return blocked_read(error)
        if not prepared_starter:
            restore_bridge()
            return {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["project_folder"],
            }
    result: dict[str, object]
    if replace:
        assert isinstance(previous_destination, Path)
        assert isinstance(original_bytes, bytes)
        result = _replace_policy_with_previous(
            policy_path, previous_destination, original_bytes, encoded
        )
    else:
        try:
            written, cleanup_failed = _write_policy_create_only(policy_path, encoded)
        except OSError:
            result = {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["policy_write"],
            }
        else:
            if not written:
                result = {"state": "existing", "path": str(policy_path)}
            else:
                result = {"state": "written", "path": str(policy_path)}
            if cleanup_failed:
                result["temp_cleanup_failed"] = True
    if bridge_replaced and result.get("state") not in {"written", "updated"}:
        restore_bridge()
        if result.get("state") == "existing":
            result = {
                "state": "blocked",
                "path": str(policy_path),
                "missing": ["policy_write"],
            }
        return result
    if plan.get("python") is True and result.get("state") in {"written", "updated"}:
        result["project"] = {
            "mod": project_mod,
            "source": ntpath.normpath(str(source_path)),
        }
        if bridge_replaced or plan.get("mod_folder") is not None:
            result["mod_folder"] = ntpath.normpath(str(item_root))
    return result


def _launcher_policy_report(
    *,
    environ: Mapping[str, str],
    prerequisites: dict[str, dict[str, object]],
    item_root: Path | None,
    project_mod: str | None,
    project_source: str | None,
    project_dev_root: str | None,
    local_appdata: str | None,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
    python_launcher: bool = False,
) -> dict[str, object]:
    """Plan the policy under the probe deadline and write it on this thread.

    The read-only planning (policy existence check and the whole write rule
    included) runs in a bounded daemon thread, like the probes; when the
    budget expires it answers blocked with error probe_timeout without
    writing anything. The planned writes run afterwards on the main thread
    (review R3).
    """
    try:
        policy_path_text: str | None = str(_resolve_launcher_policy_path(environ))
    except ValueError:
        policy_path_text = None
    deadline = time.monotonic() + max(0.0, probe_timeout_s)
    plan, error = _probe_with_deadline(
        lambda: _plan_launcher_policy(
            environ=environ,
            prerequisites=prerequisites,
            item_root=item_root,
            project_mod=project_mod,
            project_source=project_source,
            project_dev_root=project_dev_root,
            local_appdata=local_appdata,
            python_launcher=python_launcher,
        ),
        deadline,
    )
    if error is not None:
        return {"state": "blocked", "path": policy_path_text, "error": error}
    if not isinstance(plan, dict):
        return {
            "state": "blocked",
            "path": policy_path_text,
            "error": _PROBE_FAILED_ERROR,
        }
    if "encoded" not in plan and plan.get("reconcile_only") is not True:
        return plan
    return _execute_launcher_policy_write(plan, probe_timeout_s=probe_timeout_s)




def _compiled_launcher_projects() -> list[str]:
    """Mod names of the verified compiled bundle; [] when it cannot be read."""
    try:
        from dayz_mcp import native_bundle
        from dayz_mcp.launcher_registry import read_approved_launcher

        with read_approved_launcher(_LAUNCHER_ID) as opened:
            with native_bundle.load_verified_bundle(
                opened, record_signers=False
            ) as bundle:
                return [str(item.policy.mod) for item in bundle.sealed_policies]
    except Exception:  # noqa: BLE001 - an informative report never fails setup
        return []


def _compiled_launcher_status(
    launcher_probe: Callable[[], bool],
) -> tuple[bool, list[str]]:
    """The launcher probe and, when it passes, the bundle's project names.

    Both reads run inside the same probe thread and deadline, so a slow or
    wedged bundle read is reported as probe_timeout instead of holding setup.
    """
    ok = bool(launcher_probe())
    return ok, (_compiled_launcher_projects() if ok else [])


def _dayz_test_run_report(
    *,
    environ: Mapping[str, str],
    registry_reader: Callable[[str, str, str], str | None] | None,
    steam_root: Path | None,
    library_root: Path | None,
    dayz_root: Path | None,
    item_root: Path | None,
    launcher_probe: Callable[..., bool],
    toolchain_probe: Callable[[], tuple[object, object]],
    project_mod: str | None,
    project_source: str | None,
    project_dev_root: str | None,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
    python_launcher: bool = False,
) -> dict[str, object]:
    """Informational dayz_test_run report under one global probe deadline.

    Every read-only probe runs in its own daemon thread bounded by the shared
    deadline; a timeout or exception is reported in that prerequisite as
    ``{"ok": false, "error": "probe_timeout"|"probe_failed"}`` and never
    changes setup's ok/exit contract. Policy planning (existence check,
    layout reads and the single write rule) runs the same way under its own
    probe_timeout_s budget; preparation that writes (junctions, dev_root,
    policy) runs on the main thread without a deadline, after the probes and
    planning, so a timed-out read can never abandon a writer still running
    (review R2/R3).
    """
    if python_launcher:
        return _python_launcher_dayz_test_run_report(
            environ=environ,
            registry_reader=registry_reader,
            steam_root=steam_root,
            library_root=library_root,
            dayz_root=dayz_root,
            item_root=item_root,
            launcher_probe=launcher_probe,
            project_mod=project_mod,
            project_source=project_source,
            project_dev_root=project_dev_root,
            probe_timeout_s=probe_timeout_s,
        )
    deadline = time.monotonic() + max(0.0, probe_timeout_s)
    launcher_value, launcher_error = _probe_with_deadline(
        lambda: _compiled_launcher_status(launcher_probe), deadline
    )
    launcher_projects: list[str] = []
    launcher_ok = False
    if (
        launcher_error is None
        and isinstance(launcher_value, tuple)
        and len(launcher_value) == 2
    ):
        launcher_ok = bool(launcher_value[0])
        reported_projects = launcher_value[1]
        if launcher_ok and isinstance(reported_projects, list):
            launcher_projects = [str(item) for item in reported_projects]
    tools, tools_error = _probe_with_deadline(
        lambda: _dayz_tools_root(environ, registry_reader, steam_root, dayz_root),
        deadline,
    )
    tools_value: Path | None = tools if tools_error is None and isinstance(tools, Path) else None
    steam, steam_error = _probe_with_deadline(
        lambda: _steam_client_root(steam_root, tools_value, dayz_root), deadline
    )
    steam_value: Path | None = steam if steam_error is None and isinstance(steam, Path) else None
    diag, diag_error = _probe_with_deadline(
        lambda: _dayz_diag_executable(dayz_root, tools_value, steam_value), deadline
    )
    diag_value: Path | None = diag if diag_error is None and isinstance(diag, Path) else None
    missions, missions_error = _probe_with_deadline(
        lambda: _dayz_server_missions_root(library_root, steam_root, dayz_root),
        deadline,
    )
    missions_value: Path | None = (
        missions if missions_error is None and isinstance(missions, Path) else None
    )
    toolchain, toolchain_error = _probe_with_deadline(toolchain_probe, deadline)
    msvc_path: object = None
    sdk_path: object = None
    if toolchain_error is None:
        if (
            isinstance(toolchain, tuple)
            and len(toolchain) == 2
        ):
            msvc_path, sdk_path = toolchain
        else:
            toolchain_error = _PROBE_FAILED_ERROR
    prerequisites = {
        "dayz_tools": _probe_entry(tools_value, tools_error, "dayz_tools"),
        "dayz_diag": _probe_entry(diag_value, diag_error, "dayz_diag"),
        "steam_client": _probe_entry(steam_value, steam_error, "steam_client"),
        "dayz_server_missions": _probe_entry(
            missions_value, missions_error, "dayz_server_missions"
        ),
        "msvc": _probe_entry(msvc_path, toolchain_error, "msvc"),
        "windows_sdk": _probe_entry(sdk_path, toolchain_error, "windows_sdk"),
    }
    missing = [
        name for name in _PREREQUISITE_ORDER if not prerequisites[name]["ok"]
    ]
    ready = bool(launcher_ok) and not missing
    next_steps = [str(prerequisites[name]["remedy"]) for name in missing]
    if not launcher_ok:
        next_steps.append(_LAUNCHER_BUILD_STEP)
    try:
        policy_path_text: str | None = str(_resolve_launcher_policy_path(environ))
    except ValueError:
        policy_path_text = None
    try:
        policy_value = _launcher_policy_report(
            environ=environ,
            prerequisites=prerequisites,
            item_root=item_root,
            project_mod=project_mod,
            project_source=project_source,
            project_dev_root=project_dev_root,
            local_appdata=environ.get("LOCALAPPDATA"),
            probe_timeout_s=probe_timeout_s,
        )
    except Exception:  # noqa: BLE001 - an informative report never fails setup
        policy = {
            "state": "blocked",
            "path": policy_path_text,
            "missing": [_PROBE_FAILED_ERROR],
        }
    else:
        if isinstance(policy_value, dict):
            policy = policy_value
        else:
            policy = {
                "state": "blocked",
                "path": policy_path_text,
                "missing": [_PROBE_FAILED_ERROR],
            }
    launcher_entry: dict[str, object] = {
        "kind": "compiled",
        "ok": bool(launcher_ok),
        "projects": launcher_projects,
    }
    if not launcher_ok:
        launcher_entry["error"] = (
            launcher_error if launcher_error is not None else _LAUNCHER_NOT_VERIFIED
        )
        launcher_entry["remedy"] = _LAUNCHER_BUILD_STEP
    return {
        "build_ready": ready and bool(prerequisites["dayz_tools"]["ok"]),
        "launcher": launcher_entry,
        "missing": missing,
        "next_steps": next_steps,
        "policy": policy,
        "prerequisites": prerequisites,
        "ready": ready,
    }


def _python_launcher_dayz_test_run_report(
    *,
    environ: Mapping[str, str],
    registry_reader: Callable[[str, str, str], str | None] | None,
    steam_root: Path | None,
    library_root: Path | None,
    dayz_root: Path | None,
    item_root: Path | None,
    launcher_probe: Callable[..., bool],
    project_mod: str | None,
    project_source: str | None,
    project_dev_root: str | None,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
) -> dict[str, object]:
    """Report for the Python launcher: no MSVC, no Windows SDK, no compiled PE.

    ``ready`` is the launcher verification the tool itself uses plus the
    three prerequisites a run needs; ``dayz_tools`` only gates ``build_ready``.
    The installer runs on this (main) thread after the policy report, every
    time the policy is written, updated or existing; its failure is reported
    and changes neither ok nor the exit code. When the policy is not accepted
    the installer is not called and the launcher is not ok. The launcher probe
    runs after the policy report and the installer, with its own
    probe_timeout_s budget.
    """
    deadline = time.monotonic() + max(0.0, probe_timeout_s)
    tools, tools_error = _probe_with_deadline(
        lambda: _dayz_tools_root(environ, registry_reader, steam_root, dayz_root),
        deadline,
    )
    tools_value: Path | None = tools if tools_error is None and isinstance(tools, Path) else None
    steam, steam_error = _probe_with_deadline(
        lambda: _steam_client_root(steam_root, tools_value, dayz_root), deadline
    )
    steam_value: Path | None = steam if steam_error is None and isinstance(steam, Path) else None
    diag, diag_error = _probe_with_deadline(
        lambda: _dayz_diag_executable(dayz_root, tools_value, steam_value), deadline
    )
    diag_value: Path | None = diag if diag_error is None and isinstance(diag, Path) else None
    missions, missions_error = _probe_with_deadline(
        lambda: _dayz_server_missions_root(library_root, steam_root, dayz_root),
        deadline,
    )
    missions_value: Path | None = (
        missions if missions_error is None and isinstance(missions, Path) else None
    )
    prerequisites = {
        "dayz_tools": _probe_entry(tools_value, tools_error, "dayz_tools"),
        "dayz_diag": _probe_entry(diag_value, diag_error, "dayz_diag"),
        "steam_client": _probe_entry(steam_value, steam_error, "steam_client"),
        "dayz_server_missions": _probe_entry(
            missions_value, missions_error, "dayz_server_missions"
        ),
    }
    try:
        policy_path_text: str | None = str(_resolve_launcher_policy_path(environ))
    except ValueError:
        policy_path_text = None
    try:
        policy_value = _launcher_policy_report(
            environ=environ,
            prerequisites=prerequisites,
            item_root=item_root,
            project_mod=project_mod,
            project_source=project_source,
            project_dev_root=project_dev_root,
            local_appdata=environ.get("LOCALAPPDATA"),
            probe_timeout_s=probe_timeout_s,
            python_launcher=True,
        )
    except Exception:  # noqa: BLE001 - an informative report never fails setup
        policy_value = None
    if isinstance(policy_value, dict):
        policy = policy_value
    else:
        policy = {
            "state": "blocked",
            "path": policy_path_text,
            "missing": [_PROBE_FAILED_ERROR],
        }
    policy_installed = policy.get("state") in {"written", "updated", "existing"} and isinstance(
        policy.get("path"), str
    )
    # A new project's bad input leaves the installed policy in force: the
    # launcher that serves the other projects is the one to report.
    policy_missing_game: str | None = None
    policy_missing_folder: tuple[str, str] | None = None
    policy_missing_error: str | None = None
    try:
        blocked_on_project = bool(
            _bounded_read(
                lambda: _policy_blocked_on_project_input(policy), probe_timeout_s
            )
        )
    except _BoundedReadTimeout as error:
        # Unreadable installed policy: it cannot vouch for the new project.
        blocked_on_project = False
        policy_missing_error = error.error
    launcher_served = policy_installed or blocked_on_project
    # Only the new project's input is missing: check the bundle without it.
    launcher_check_mod = None if blocked_on_project else project_mod
    if launcher_served:
        policy_deadline = time.monotonic() + max(0.0, probe_timeout_s)
        game, policy_missing_error = _probe_with_deadline(
            lambda: _policy_missing_diag(policy), policy_deadline
        )
        if policy_missing_error is None and isinstance(game, str):
            policy_missing_game = game
        if policy_missing_error is None and policy_missing_game is None:
            folder, policy_missing_error = _probe_with_deadline(
                lambda: _policy_missing_folder(policy), policy_deadline
            )
            if (
                policy_missing_error is None
                and isinstance(folder, tuple)
                and len(folder) == 2
            ):
                policy_missing_folder = (str(folder[0]), str(folder[1]))
    install_result: object = None
    install_error: str | None = None
    install_detail: str | None = None
    if (
        launcher_served
        and policy_missing_error is None
        and policy_missing_game is None
        and policy_missing_folder is None
    ):
        try:
            install_result = windows_launcher.install(Path(str(policy["path"])))
        except Exception as error:  # noqa: BLE001 - a launcher failure never changes ok
            if isinstance(
                error, windows_launcher.WindowsLauncherError
            ) and str(error).startswith(windows_launcher._BUNDLE_IN_USE):
                install_error = _PYTHON_LAUNCHER_BUNDLE_IN_USE
            else:
                install_error = _PYTHON_LAUNCHER_INSTALL_ERROR
                install_detail = _python_launcher_install_detail(error)
    # The policy report and the install ran since the first deadline: the
    # launcher probe gets a fresh probe_timeout_s budget of its own.
    launcher_value: object = None
    launcher_error: str | None = None
    if (
        launcher_served
        and install_error is None
        and policy_missing_error is None
        and policy_missing_game is None
        and policy_missing_folder is None
    ):
        launcher_value, launcher_error = _probe_with_deadline(
            lambda: launcher_probe(launcher_check_mod),
            time.monotonic() + max(0.0, probe_timeout_s),
        )
    verified = bool(launcher_value) if launcher_error is None else False
    launcher_ok = (
        verified
        and install_error is None
        and launcher_served
        and policy_missing_error is None
        and policy_missing_game is None
        and policy_missing_folder is None
    )
    projects: list[str] = []
    if launcher_ok and isinstance(install_result, dict):
        reported = install_result.get("projects")
        if isinstance(reported, list) and all(isinstance(item, str) for item in reported):
            projects = list(reported)
    launcher_entry: dict[str, object] = {
        "kind": "python",
        "ok": launcher_ok,
        "projects": projects,
    }
    if install_error == _PYTHON_LAUNCHER_INSTALL_ERROR and install_detail is not None:
        launcher_entry["detail"] = install_detail
    if not launcher_ok:
        if policy_missing_game is not None:
            launcher_entry["error"] = _PYTHON_LAUNCHER_GAME_MISSING
            launcher_entry["remedy"] = _policy_game_missing_remedy(
                str(policy["path"])
            )
        elif policy_missing_folder is not None:
            project_name, folder = policy_missing_folder
            launcher_entry["error"] = _PYTHON_LAUNCHER_FOLDER_MISSING
            launcher_entry["remedy"] = _policy_folder_missing_remedy(
                str(policy["path"]), project_name, folder
            )
        elif policy_missing_error is not None:
            launcher_entry["error"] = policy_missing_error
            launcher_entry["remedy"] = _PYTHON_LAUNCHER_REMEDY
        elif not launcher_served:
            launcher_entry["error"] = _PYTHON_LAUNCHER_NOT_INSTALLED
            launcher_entry["remedy"] = _PYTHON_LAUNCHER_REMEDY
        elif install_error is not None:
            launcher_entry["error"] = install_error
            launcher_entry["remedy"] = (
                _PYTHON_LAUNCHER_BUNDLE_IN_USE_REMEDY
                if install_error == _PYTHON_LAUNCHER_BUNDLE_IN_USE
                else _python_launcher_install_remedy(install_detail or "")
            )
        elif launcher_error is not None:
            launcher_entry["error"] = launcher_error
            launcher_entry["remedy"] = _PYTHON_LAUNCHER_REMEDY
        else:
            launcher_entry["error"] = _PYTHON_LAUNCHER_NOT_VERIFIED
            launcher_entry["remedy"] = _PYTHON_LAUNCHER_REMEDY
    missing = [
        name for name in _PYTHON_READY_PREREQUISITES if not prerequisites[name]["ok"]
    ]
    next_steps = [str(prerequisites[name]["remedy"]) for name in missing]
    if not launcher_ok:
        missing.append("launcher")
        next_steps.append(str(launcher_entry["remedy"]))
    if not prerequisites["dayz_tools"]["ok"]:
        next_steps.append(_DAYZ_TOOLS_BUILD_STEP)
    policy_remedy = policy.get("remedy")
    if (
        policy.get("state") == "blocked"
        and isinstance(policy_remedy, str)
        and policy_remedy.strip()
    ):
        next_steps.insert(0, policy_remedy)
    ready = not missing
    return {
        "build_ready": ready and bool(prerequisites["dayz_tools"]["ok"]),
        "launcher": launcher_entry,
        "missing": missing,
        "next_steps": next_steps,
        "policy": policy,
        "prerequisites": prerequisites,
        "ready": ready,
    }


def _stdio_entry(
    *,
    server_name: str,
    venv_python: Path,
    options: install_mcp.InstallerOptions,
    registered_clients: Sequence[str],
) -> dict[str, object]:
    """The stdio process a generic MCP client (Cursor, Cline...) must launch.

    The arguments come from the same ``install_mcp.build_client_args`` call the
    real registration used, for a client platform that was actually registered:
    ``--client-platform`` only accepts ``claude`` or ``codex`` there
    (``install_mcp.py``), the server CLI also accepts ``unknown``/``grok`` but
    the daemon authority record only knows ``claude`` and ``codex``
    (``host_config._DAEMON_AUTHORITY_CLIENTS``) and its registration check
    requires ``--client-platform`` to equal the registered platform
    (``host_config._registration_from_entry``). Reusing a registered client's
    argv keeps the daemon provenance match intact without widening any list.
    """
    platform = "claude" if "claude" in registered_clients else registered_clients[0]
    command = str(venv_python)
    args = list(install_mcp.build_client_args(options, platform))
    return {
        "name": server_name,
        "command": command,
        "args": list(args),
        "mcpServers": {server_name: {"command": command, "args": list(args)}},
    }


def _run_setup(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., object] = subprocess.run,
    registry: Callable[[str, str, str], str | None] | None = None,
    token_factory: Callable[[], str] | None = None,
    launcher_probe: Callable[[], bool] | None = None,
    toolchain_probe: Callable[[], tuple[object, object]] | None = None,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
) -> int:
    args = _build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    registry_reader = dayz_tools_paths.read_registry_string if registry is None else registry
    key_factory: Callable[[], str] = (
        (lambda: secrets.token_urlsafe(32)) if token_factory is None else token_factory
    )
    port = args.port
    token = args.instance

    # Phase 1: check everything, write nothing.
    package_init = Path(__file__).resolve().parent / "__init__.py"
    root = installed_venv_root(package_init)
    if root is None:
        return _reject(
            [
                {
                    "code": "not_installed_from_wheel",
                    "remedy": "run setup from the venv that has the dayz-mcp wheel installed; from a clone, follow QUICKSTART.md",
                }
            ]
        )
    venv_python = root / "Scripts" / "python.exe"

    if os.name == "nt" and not args.allow_packaged_shell:
        packaged = _in_packaged_process()
        if packaged is None:
            return _reject(
                [
                    {
                        "code": "packaged_shell_unverifiable",
                        "remedy": (
                            "Windows did not confirm whether this process runs "
                            "inside a packaged app (GetCurrentPackageFullName "
                            "failed), so setup cannot rule out a virtualized "
                            "%LOCALAPPDATA%. Run dayz-mcp setup from a normal "
                            "Windows terminal (cmd.exe or PowerShell); if you "
                            "know this process is not packaged, pass "
                            "--allow-packaged-shell"
                        ),
                    }
                ]
            )
        if packaged:
            return _reject(
                [
                    {
                        "code": "packaged_shell_unsupported",
                        "remedy": (
                            "run dayz-mcp setup from a normal Windows terminal "
                            "(cmd.exe or PowerShell), outside the packaged app (for "
                            "example the Claude desktop app): a packaged app "
                            "virtualizes %LOCALAPPDATA% and part of HKCU, so the "
                            "daemon and the MCP clients outside cannot see the "
                            "keyfile, journal or registration it writes. If this "
                            "process is not packaged, pass --allow-packaged-shell"
                        ),
                    }
                ]
            )
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            try:
                private_copy = app_virtualization.private_copy_location(
                    Path(local_appdata)
                )
            except app_virtualization.PrivateCopyCheckError:
                return _reject(
                    [
                        {
                            "code": "packaged_shell_unverifiable",
                            "remedy": (
                                "setup could not verify where a new file in "
                                "%LOCALAPPDATA% lands, so it cannot rule out a "
                                "virtualized %LOCALAPPDATA%. Run dayz-mcp setup "
                                "from a normal Windows terminal (cmd.exe or "
                                "PowerShell); if you know this process is not "
                                "packaged, pass --allow-packaged-shell"
                            ),
                        }
                    ]
                )
            if private_copy is not None:
                return _reject(
                    [
                        {
                            "code": "packaged_shell_unsupported",
                            "remedy": (
                                "run dayz-mcp setup from a normal Windows terminal "
                                "(cmd.exe), outside the packaged app: a new file in "
                                "%LOCALAPPDATA% lands in an app's private copy, so "
                                "the daemon and the MCP clients outside cannot see "
                                "the keyfile, journal or registration it writes. If "
                                "this process is not packaged, pass "
                                "--allow-packaged-shell"
                            ),
                        }
                    ]
                )

    if not 1 <= port <= 65535:
        return _reject(
            [
                {
                    "code": "port_out_of_range",
                    "remedy": "pass --port between 1 and 65535",
                }
            ]
        )

    try:
        bind_instance_context(token, None, replace=True)
        reject_conflicting_environment(token, port)
    except InstanceSelectionError as error:
        return _reject(
            [
                {
                    "code": error.code,
                    "remedy": _INSTANCE_REMEDIES.get(
                        error.code, _DEFAULT_PHASE_TWO_REMEDY
                    ),
                }
            ]
        )

    try:
        state_root = RuntimePaths.for_token(token).root
    except RuntimeError as error:
        if str(error) != "localappdata_unavailable":
            raise
        return _reject(
            [
                {
                    "code": "local_app_data_missing",
                    "remedy": _PHASE_TWO_REMEDIES["local_app_data_missing"],
                }
            ]
        )
    missing: list[dict[str, object]] = []

    steam_root: Path | None = None
    library_root: Path | None = None
    needs_steam = args.dayz is None or args.item is None
    if args.steam is not None or needs_steam:
        if args.steam is not None:
            steam_root = Path(args.steam)
        else:
            for hive, subkey, value in dayz_tools_paths.REGISTRY_STEAM_KEYS:
                raw = registry_reader(hive, subkey, value)
                if not raw:
                    continue
                candidate = Path(raw)
                try:
                    has_folders = (candidate / "steamapps" / "libraryfolders.vdf").is_file()
                except OSError:
                    has_folders = False
                if has_folders:
                    steam_root = candidate
                    break
        if steam_root is None:
            missing.append(
                {
                    "code": "steam_missing",
                    "remedy": "install Steam, or pass --steam PATH",
                }
            )
        else:
            library_root = _read_libraryfolders(
                steam_root / "steamapps" / "libraryfolders.vdf"
            )

    dayz_root: Path | None = None
    if args.dayz is not None:
        dayz_root = Path(args.dayz)
    elif library_root is not None:
        dayz_root = library_root / "steamapps" / "common" / "DayZ"
    if args.dayz is not None or library_root is not None:
        try:
            dayz_ok = dayz_root is not None and (dayz_root / "DayZ_x64.exe").is_file()
        except OSError:
            dayz_ok = False
        if not dayz_ok:
            missing.append(
                {
                    "code": "dayz_missing",
                    "remedy": "install DayZ from Steam and start it once, or pass --dayz PATH",
                }
            )
    elif steam_root is not None:
        # Steam was found but no library holds the game: the default DayZ
        # location cannot be derived, so DayZ counts as missing.
        missing.append(
            {
                "code": "dayz_missing",
                "remedy": "install DayZ from Steam and start it once, or pass --dayz PATH",
            }
        )

    item_root: Path | None = None
    item_ok = False
    if args.item is not None:
        item_root = Path(args.item)
    elif library_root is not None and WORKSHOP_ITEM_ID != "":
        item_root = (
            library_root
            / "steamapps"
            / "workshop"
            / "content"
            / WORKSHOP_APP_ID
            / WORKSHOP_ITEM_ID
        )
    if args.item is not None or library_root is not None:
        try:
            item_ok = item_root is not None and (
                item_root / "Addons" / "DayZ_MCP.pbo"
            ).is_file()
        except OSError:
            item_ok = False
        if not item_ok:
            problem: dict[str, object] = {
                "code": "workshop_item_missing",
                "remedy": "subscribe to the DayZ-MCP item in the Steam Workshop, let Steam download it, then run dayz-mcp setup --json again; or pass --item PATH",
            }
            if item_root is not None:
                problem["path"] = str(item_root)
            if WORKSHOP_ITEM_ID != "":
                problem["url"] = (
                    "https://steamcommunity.com/sharedfiles/filedetails/?id="
                    + WORKSHOP_ITEM_ID
                )
            missing.append(problem)
    elif steam_root is not None:
        problem = {
            "code": "workshop_item_missing",
            "remedy": "subscribe to the DayZ-MCP item in the Steam Workshop, let Steam download it, then run dayz-mcp setup --json again; or pass --item PATH",
        }
        if WORKSHOP_ITEM_ID != "":
            problem["url"] = (
                "https://steamcommunity.com/sharedfiles/filedetails/?id="
                + WORKSHOP_ITEM_ID
            )
        missing.append(problem)

    server_profiles = (
        Path(args.server_profiles)
        if args.server_profiles is not None
        else state_root / "profiles" / "server"
    )
    client_profiles = (
        Path(args.client_profiles)
        if args.client_profiles is not None
        else state_root / "profiles" / "client"
    )
    if args.server_profiles is not None:
        try:
            server_ok = server_profiles.is_dir()
        except OSError:
            server_ok = False
        if not server_ok:
            missing.append(
                {
                    "code": "profiles_missing",
                    "path": str(server_profiles),
                    "remedy": "create that folder or leave the option out",
                    "which": "server",
                }
            )
    if args.client_profiles is not None:
        try:
            client_ok = client_profiles.is_dir()
        except OSError:
            client_ok = False
        if not client_ok:
            missing.append(
                {
                    "code": "profiles_missing",
                    "path": str(client_profiles),
                    "remedy": "create that folder or leave the option out",
                    "which": "client",
                }
            )

    wheel_version_path = _wheel_version_path()
    wheel_version: dict[str, object] | None = None
    try:
        wheel_exists = wheel_version_path.is_file()
    except OSError:
        wheel_exists = False
    if not wheel_exists:
        missing.append(
            {
                "code": "version_json_missing",
                "path": str(wheel_version_path),
                "remedy": "reinstall the dayz-mcp wheel of this release, then run dayz-mcp setup --json again",
                "which": "wheel",
            }
        )
    else:
        wheel_version = _read_version_json(wheel_version_path)
        if wheel_version is None:
            missing.append(
                {
                    "code": "version_json_invalid",
                    "path": str(wheel_version_path),
                    "remedy": "reinstall the dayz-mcp wheel of this release, then run dayz-mcp setup --json again",
                    "which": "wheel",
                }
            )

    item_version: dict[str, object] | None = None
    if item_root is not None:
        item_version_path = item_root / "VERSION.json"
        try:
            item_exists = item_version_path.is_file()
        except OSError:
            item_exists = False
        if not item_exists:
            missing.append(
                {
                    "code": "version_json_missing",
                    "path": str(item_version_path),
                    "remedy": "let Steam download the DayZ-MCP Workshop item of this release, then run dayz-mcp setup --json again",
                    "which": "item",
                }
            )
        else:
            item_version = _read_version_json(item_version_path)
            if item_version is None:
                missing.append(
                    {
                        "code": "version_json_invalid",
                        "path": str(item_version_path),
                        "remedy": "let Steam download the DayZ-MCP Workshop item of this release, then run dayz-mcp setup --json again",
                        "which": "item",
                    }
                )

    if wheel_version is not None and item_version is not None and item_root is not None:
        pbo_path = item_root / "Addons" / "DayZ_MCP.pbo"
        try:
            pbo_sha256 = hashlib.sha256(pbo_path.read_bytes()).hexdigest()
            pbo_readable = True
        except OSError:
            pbo_readable = False
            pbo_sha256 = ""
        if not pbo_readable:
            if item_ok:
                missing.append(
                    {
                        "code": "workshop_item_unreadable",
                        "path": str(pbo_path),
                        "remedy": "close whatever holds DayZ_MCP.pbo open (Steam may still be updating the item), then run dayz-mcp setup --json again",
                    }
                )
        elif pbo_sha256 != wheel_version.get("pbo_sha256"):
            item_text = str(item_version.get("version"))
            wheel_text = str(wheel_version.get("version"))
            direction = _compare_versions(item_text, wheel_text)
            if direction == "item_ahead":
                remedy = (
                    f"install the dayz-mcp wheel of release {item_text}, "
                    "then run dayz-mcp setup --json again"
                )
            elif direction == "item_behind":
                remedy = (
                    "let Steam update the DayZ-MCP Workshop item, "
                    "then run dayz-mcp setup --json again"
                )
            else:
                remedy = (
                    "install the dayz-mcp wheel and the Workshop item of the same release, "
                    "then run dayz-mcp setup --json again"
                )
            missing.append(
                {
                    "code": "halves_mismatch",
                    "direction": direction,
                    "item_version": item_text,
                    "remedy": remedy,
                    "wheel_version": wheel_text,
                }
            )

    try:
        home_dir: Path | None = Path.home()
    except RuntimeError:
        home_dir = None

    codex_home = os.environ.get("CODEX_HOME")
    if codex_home and home_dir is not None:
        expected_home = home_dir / ".codex"
        if not _same_path(codex_home, expected_home):
            missing.append(
                {
                    "code": "codex_home_unsupported",
                    "path": codex_home,
                    "remedy": "unset CODEX_HOME or set it to %USERPROFILE%\\.codex: the daemon reads only that Codex config",
                }
            )

    claude_config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude_config_dir and home_dir is not None:
        expected_claude_dir = home_dir / ".claude"
        if not _same_path(claude_config_dir, expected_claude_dir):
            missing.append(
                {
                    "code": "claude_config_dir_unsupported",
                    "path": claude_config_dir,
                    "remedy": "unset CLAUDE_CONFIG_DIR or set it to %USERPROFILE%\\.claude: the daemon reads only ~/.claude.json",
                }
            )

    if os.name == "nt":
        # Codex resolves its home through dirs::home_dir(), which on Windows
        # is SHGetKnownFolderPath(FOLDERID_Profile) and ignores USERPROFILE;
        # setup and host_config.py read Path.home(). If they disagree the CLI
        # writes a config this run and the daemon never read. Both sides are
        # canonicalized so a junction or 8.3 spelling of the same profile is
        # not a false mismatch.
        known_profile = _windows_known_profile()
        if known_profile is None:
            missing.append(
                {
                    "code": "client_home_unverifiable",
                    "remedy": (
                        "Windows did not report the user profile folder "
                        "(SHGetKnownFolderPath failed), so setup cannot prove "
                        "the Claude and Codex CLIs will write the config files "
                        "the daemon reads. Run dayz-mcp setup from a normal "
                        "Windows session (cmd.exe or PowerShell) with your own "
                        "profile, then try again"
                    ),
                }
            )
        elif home_dir is None:
            missing.append(
                {
                    "code": "client_home_unverifiable",
                    "remedy": _HOME_UNVERIFIABLE_REMEDY,
                }
            )
        elif not _same_path(home_dir, known_profile):
            missing.append(
                {
                    "code": "client_home_mismatch",
                    "expected": str(known_profile),
                    "path": str(home_dir),
                    "remedy": (
                        "run dayz-mcp setup from a normal Windows session "
                        "without overriding USERPROFILE or HOME: the Claude and "
                        "Codex CLIs resolve your profile through "
                        "SHGetKnownFolderPath (FOLDERID_Profile) and write to "
                        f"{known_profile}\\.codex\\config.toml and "
                        f"{known_profile}\\.claude.json, while setup and the "
                        "daemon read the paths derived from USERPROFILE/HOME "
                        f"({home_dir}). Remove the override and run it again"
                    ),
                }
            )
    elif home_dir is None:
        missing.append(
            {
                "code": "client_home_unverifiable",
                "remedy": _HOME_UNVERIFIABLE_REMEDY,
            }
        )

    codex_config_path = (
        home_dir / ".codex" / "config.toml" if home_dir is not None else None
    )
    claude_exe = _resolve_cli("claude", args.claude_exe)
    codex_exe = _resolve_cli("codex", args.codex_exe)
    selected_clients: tuple[str, ...]
    if args.clients is not None:
        requested_clients = _parse_clients_option(args.clients)
        if requested_clients is None:
            missing.append(
                {
                    "code": "invalid_clients",
                    "remedy": _PHASE_TWO_REMEDIES["invalid_clients"],
                }
            )
            selected_clients = ()
        else:
            selected_clients = requested_clients
    else:
        claude_wanted = claude_exe is not None or _claude_entry_present(
            home_dir, registration_name(token)
        )
        codex_wanted = codex_exe is not None or (
            codex_config_path is not None and os.path.lexists(codex_config_path)
        )
        selected_clients = tuple(
            client
            for client, wanted in (("claude", claude_wanted), ("codex", codex_wanted))
            if wanted
        )
        if not selected_clients:
            # Keep the historical "install the claude CLI" report when nothing
            # at all is installed.
            selected_clients = ("claude",)
    if "claude" in selected_clients and claude_exe is None:
        missing.append(
            {
                "code": "installer_cli_missing",
                "remedy": "install the native claude CLI, or pass --claude-exe PATH",
                "role": "claude",
            }
        )
    if "codex" in selected_clients and codex_exe is None:
        missing.append(
            {
                "code": "installer_cli_missing",
                "remedy": "install the native codex CLI, or pass --codex-exe PATH",
                "role": "codex",
            }
        )

    if missing:
        return _reject(missing)

    # Phase 2: pin, key, configs, registration.
    assert item_root is not None and wheel_version is not None
    assert selected_clients
    assert claude_exe is not None or "claude" not in selected_clients
    assert codex_exe is not None or "codex" not in selected_clients
    keyfile = state_root / "dayz_mcp.key"
    server_name = registration_name(token)
    try:
        install_mcp.pin_installer_clis(
            claude_exe=claude_exe if "claude" in selected_clients else None,
            codex_exe=codex_exe if "codex" in selected_clients else None,
            clients=selected_clients,
            runner=runner,
        )
        key = install_mcp._load_or_create_key(keyfile, key_factory)
        # When --dayz and --item were both explicit, phase 1 never read the
        # registry; the informative probe must keep that promise too.
        probe_registry = registry_reader if needs_steam else (lambda *_args: None)
        options = install_mcp.InstallerOptions(
            port=port,
            keyfile=keyfile,
            server_profiles=server_profiles,
            client_profiles=client_profiles,
            mission_path=None,
            expected_game_version="",
            idle_timeout_seconds=1800.0,
            allow_legacy=False,
            register=True,
            pin_clis=False,
            claude_exe=None,
            codex_exe=None,
            tools_root=Path(install_mcp.__file__).resolve().parent,
            skip_knowledge_pack=True,
            instance_token=token,
            clients=selected_clients,
            daemon_authority=True,
            game_path=_daemon_game_path(
                environ=os.environ,
                registry_reader=probe_registry,
                steam_root=steam_root,
                dayz_root=dayz_root,
            ),
            # Setup writes --game-path itself, from _daemon_game_path, and drops it when
            # the game returns to the default folder; the doctor's CONFIG_EMBEDDED
            # finding sends people here, and setup replaces both modes with --client.
            # Any other lost option refuses.
            managed_options=frozenset({"--game-path", "--embedded", "--daemon"}),
        )
        report = install_mcp.register_clients(options, venv_python, runner=runner)
        reported = report.get("clients") if isinstance(report, dict) else None
        if isinstance(reported, list) and all(
            isinstance(client, str) for client in reported
        ):
            registered_clients = tuple(
                client for client in _CLIENT_ORDER if client in reported
            )
        else:
            registered_clients = selected_clients
        if not registered_clients:
            raise install_mcp.InstallerContractError("installer_no_clients")
        # A refused or failed registration must leave the profile configs as
        # they were: write them only once the registration has committed.
        payload_text = install_mcp.config_payload(port, key)
        install_mcp._write_config(server_profiles / "dayz_mcp.json", payload_text)
        install_mcp._write_config(client_profiles / "dayz_mcp.json", payload_text)
        # The authority record is the installer's own root of trust for the
        # daemon. It is published only after the client registration committed;
        # a rolled-back registration never reaches this point and leaves the
        # previous record (or none) exactly as it was.
        authority_record = host_config.build_daemon_authority_record(
            server_name=server_name,
            clients=registered_clients,
            launch_executable=venv_python,
            client_args={
                client: tuple(install_mcp.build_client_args(options, client))
                for client in registered_clients
            },
        )
        host_config.write_daemon_authority(
            authority_record,
            server_name=server_name,
            authority_dir=state_root / "daemon-authority",
        )
        stdio_entry = _stdio_entry(
            server_name=server_name,
            venv_python=venv_python,
            options=options,
            registered_clients=registered_clients,
        )
    except (
        install_mcp.InstallerContractError,
        install_mcp.InstallerExecutionError,
        HostConfigError,
        OSError,
        ValueError,
    ) as error:
        code = install_mcp._public_installer_error_code(error)
        problem: dict[str, object] = {"code": code}
        gate = getattr(error, "gate", None)
        if isinstance(gate, str) and install_mcp._GATE_REASON_RE.fullmatch(gate):
            problem["gate"] = gate
        remedy = getattr(error, "remedy", None)
        if not (isinstance(remedy, str) and remedy.strip()):
            remedy = _phase_two_remedy(code, gate)
        problem["remedy"] = remedy
        return _emit({"error": problem, "missing": [], "ok": False})

    if launcher_probe is None:
        def probe_launcher(project_mod: str | None = args.project_mod) -> bool:
            return _launcher_bundle_ready(project_mod=project_mod)
    else:
        def probe_launcher(project_mod: str | None = None) -> bool:
            return bool(launcher_probe())
    probe_toolchain: Callable[[], tuple[object, object]] = (
        _probe_toolchains if toolchain_probe is None else toolchain_probe
    )
    dayz_test_run = _dayz_test_run_report(
        environ=os.environ,
        registry_reader=probe_registry,
        steam_root=steam_root,
        library_root=library_root,
        dayz_root=dayz_root,
        item_root=item_root,
        launcher_probe=probe_launcher,
        toolchain_probe=probe_toolchain,
        project_mod=args.project_mod,
        project_source=args.project_source,
        project_dev_root=args.project_dev_root,
        probe_timeout_s=probe_timeout_s,
        python_launcher=launcher_registry.python_launcher_selected(),
    )

    return _emit(
        {
            "client_profiles_arg": f"-profiles={client_profiles}",
            "dayz_test_run": dayz_test_run,
            "item": str(item_root),
            "keyfile": str(keyfile),
            "missing": [],
            "mod_arg": f"-mod={item_root}",
            "ok": True,
            "port": port,
            "python": str(venv_python),
            "registered": list(registered_clients),
            "server_name": server_name,
            "server_profiles_arg": f"-profiles={server_profiles}",
            "stdio_entry": stdio_entry,
            "version": str(wheel_version.get("version")),
        }
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., object] = subprocess.run,
    registry: Callable[[str, str, str], str | None] | None = None,
    token_factory: Callable[[], str] | None = None,
    launcher_probe: Callable[[], bool] | None = None,
    toolchain_probe: Callable[[], tuple[object, object]] | None = None,
    probe_timeout_s: float = _DAYZ_TEST_RUN_PROBE_TIMEOUT_S,
) -> int:
    """Run setup; every failure is printed as JSON with a remedy, never a traceback."""
    try:
        return _run_setup(
            argv,
            runner=runner,
            registry=registry,
            token_factory=token_factory,
            launcher_probe=launcher_probe,
            toolchain_probe=toolchain_probe,
            probe_timeout_s=probe_timeout_s,
        )
    except Exception as error:  # noqa: BLE001 - the setup --json contract
        code = install_mcp._public_installer_error_code(error)
        if code == "localappdata_unavailable":
            code = "local_app_data_missing"
        remedy = getattr(error, "remedy", None)
        if not (isinstance(remedy, str) and remedy.strip()):
            remedy = _phase_two_remedy(code)
        return _emit(
            {
                "error": {"code": code, "remedy": remedy},
                "missing": [],
                "ok": False,
            }
        )
