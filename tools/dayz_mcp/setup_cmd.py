"""Installed-wheel setup: find the local game, check the halves, register."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import install_mcp
from dayz_mcp import dayz_tools_paths, host_config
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
        "the Claude or Codex CLI did not answer `mcp get dayz-mcp`. Run "
        "`claude mcp get dayz-mcp` and `codex mcp get dayz-mcp --json` by hand, "
        "reinstall or update the failing CLI, then run dayz-mcp setup --json again"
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
        "the runs backup gate failed. Close DayZ, check the printed gate output "
        "and that the tools folder is writable, then run dayz-mcp setup --json again"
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


def _phase_two_remedy(code: str) -> str:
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


def _run_setup(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., object] = subprocess.run,
    registry: Callable[[str, str, str], str | None] | None = None,
    token_factory: Callable[[], str] | None = None,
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
    if needs_steam:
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
        payload_text = install_mcp.config_payload(port, key)
        install_mcp._write_config(server_profiles / "dayz_mcp.json", payload_text)
        install_mcp._write_config(client_profiles / "dayz_mcp.json", payload_text)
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
    except (
        install_mcp.InstallerContractError,
        install_mcp.InstallerExecutionError,
        HostConfigError,
        OSError,
        ValueError,
    ) as error:
        problem: dict[str, object] = {
            "code": install_mcp._public_installer_error_code(error)
        }
        remedy = getattr(error, "remedy", None)
        if not (isinstance(remedy, str) and remedy.strip()):
            remedy = _phase_two_remedy(str(problem["code"]))
        problem["remedy"] = remedy
        return _emit({"error": problem, "missing": [], "ok": False})

    return _emit(
        {
            "client_profiles_arg": f"-profiles={client_profiles}",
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
            "version": str(wheel_version.get("version")),
        }
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., object] = subprocess.run,
    registry: Callable[[str, str, str], str | None] | None = None,
    token_factory: Callable[[], str] | None = None,
) -> int:
    """Run setup; every failure is printed as JSON with a remedy, never a traceback."""
    try:
        return _run_setup(
            argv, runner=runner, registry=registry, token_factory=token_factory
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
