from __future__ import annotations

import base64
import ctypes
import errno
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterator

from dayz_mcp.server_cli import parse_server_tail_silent, registration_name


CLAUDE_TIMEOUT_MS = 604_800_000
CODEX_TIMEOUT_SECONDS = 604_800
_JOURNAL_SCHEMA = 1
_HEADER_RE = re.compile(r"(?m)^\s*\[mcp_servers\.dayz-mcp\]\s*(?:#.*)?$")
_ANY_HEADER_RE = re.compile(r"(?m)^\s*\[")
_TIMEOUT_RE = re.compile(r"(?m)^\s*tool_timeout_sec\s*=.*(?:\r?\n|$)")
_FaultInjector = Callable[[str], None]


class HostConfigError(RuntimeError):
    def __init__(self, code: str, *, winerror: int | None = None) -> None:
        super().__init__(code)
        # Preserve numeric I/O diagnostics without exposing paths or messages.
        self.winerror = winerror


class HostConfigCrash(BaseException):
    """Test-only abrupt-stop surrogate; deliberately bypasses normal rollback."""


@dataclass(frozen=True)
class DaemonProvenance:
    launch_executable: str
    native_executable: str
    argv: tuple[str, ...]
    cwd: str
    port: int
    keyfile: str
    auto_spawn_daemon: bool
    instance_token: str | None = None
    game_path: str | None = None


@dataclass(frozen=True)
class _ClientRegistration:
    launch_executable: str
    port: int
    keyfile: str
    expected_game_version: str | None
    require_version: bool
    idle_timeout_s: float
    enable_exec_enforce: bool
    exec_allowlist: str | None
    exec_audit_path: str | None
    auto_spawn_daemon: bool
    instance_token: str | None = None
    game_path: str | None = None


_ENTRY_KEYS = {
    "claude": frozenset({"type", "command", "args", "timeout"}),
    "codex": frozenset({"command", "args", "tool_timeout_sec"}),
}
_VALUE_OPTIONS = frozenset(
    {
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
_BOOLEAN_OPTIONS = frozenset(
    {
        "--client",
        "--supervised",
        "--require-version",
        "--enable-exec-enforce",
        "--no-daemon-autospawn",
        "--no-progressive-disclosure",
    }
)
_REQUIRED_OPTIONS = frozenset(
    {"--client", "--port", "--keyfile", "--idle-timeout", "--client-platform"}
)


def _reject_duplicate_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise HostConfigError("invalid_claude_config")
        result[key] = value
    return result


def _same_canonical_long_path(left: str, right: str) -> bool:
    """Main's normpath compare, then an 8.3 expansion if that missed.

    A path main accepts does not call GetLongPathNameW, so missing list
    access on a parent is not a new refusal. Expansion failure refuses.
    """
    if os.name != "nt":
        return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
            os.path.normpath(right)
        )
    from dayz_mcp.pinned_keyfile import same_requested_path

    return same_requested_path(left, right, collapse=True)


def _canonical_existing_file(value: object) -> str:
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        raise HostConfigError("daemon_provenance_conflict")
    candidate = Path(value)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        raise HostConfigError("daemon_provenance_conflict") from None
    if not _same_canonical_long_path(
        os.path.normpath(str(candidate)), os.path.normpath(str(resolved))
    ):
        raise HostConfigError("daemon_provenance_conflict")
    if not resolved.is_file():
        raise HostConfigError("daemon_provenance_conflict")
    return str(resolved)


def require_matching_keyfile(value: object, expected: str) -> str:
    actual = _canonical_existing_file(value)
    if not _same_canonical_long_path(
        os.path.normpath(actual), os.path.normpath(expected)
    ):
        raise HostConfigError("daemon_provenance_conflict")
    return actual


def _local_launch_executable() -> str:
    try:
        resolved = Path(sys.executable).resolve(strict=True)
    except OSError:
        raise HostConfigError("daemon_provenance_conflict") from None
    if not resolved.is_file():
        raise HostConfigError("daemon_provenance_conflict")
    return str(resolved)


def _local_native_executable() -> str:
    from dayz_mcp import native_process_snapshot

    image = native_process_snapshot.full_image_path_of(os.getpid())
    if not isinstance(image, str) or not image or not os.path.isabs(image):
        raise HostConfigError("daemon_provenance_conflict")
    native = Path(os.path.abspath(image))
    if not native.is_file():
        raise HostConfigError("daemon_provenance_conflict")
    return str(native)


def _scan_raw_options(args: list[str]) -> dict[str, int]:
    counts = {option: 0 for option in _VALUE_OPTIONS | _BOOLEAN_OPTIONS}
    index = 2
    while index < len(args):
        token = args[index]
        if not token.startswith("--") or token == "--":
            raise HostConfigError("daemon_provenance_conflict")
        name, separator, inline_value = token.partition("=")
        if name in _BOOLEAN_OPTIONS:
            if separator:
                raise HostConfigError("daemon_provenance_conflict")
            counts[name] += 1
            index += 1
            continue
        if name not in _VALUE_OPTIONS:
            raise HostConfigError("daemon_provenance_conflict")
        counts[name] += 1
        if separator:
            if not inline_value:
                raise HostConfigError("daemon_provenance_conflict")
            index += 1
            continue
        if index + 1 >= len(args):
            raise HostConfigError("daemon_provenance_conflict")
        index += 2
    if any(counts[option] != 1 for option in _REQUIRED_OPTIONS):
        raise HostConfigError("daemon_provenance_conflict")
    if any(count > 1 for count in counts.values()):
        raise HostConfigError("daemon_provenance_conflict")
    return counts


def _is_pinned_budget(value: object, expected: int) -> bool:
    """True when ``value`` is ``expected``, written as an int or as an integral float.

    The host CLIs own these files and rewrite them. Codex's TOML round-trip turns
    ``tool_timeout_sec = 604800`` into ``604800.0``: the same seven-day budget, spelled
    differently. Refusing the float cost two measured outages in which every client died at
    startup on ``daemon_provenance_conflict`` -- 2026-08-24 (fb-20260824-000930-7af8, patched
    by hand in the TOML, which the next round-trip undid) and 2026-09-07. The durable fix was
    named in the first one and is this: compare the budget by VALUE, not by the literal's
    spelling.

    Strictness is otherwise unchanged, and both halves are load-bearing. ``bool`` is refused
    because it is an ``int`` subclass and ``True == 1`` would let a flag through as a budget.
    A fractional float is refused because it is not the pinned budget however close it looks;
    that also rejects NaN and the infinities, which are not integral.

    This aligns the provenance gate with the two checks that already accepted the float --
    install_mcp.py:608 and the post-write verifiers below. Three checks on one field, and only
    the fail-closed one was strict: that asymmetry is why the doctor reported healthy while
    the gate killed the client.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value == expected
    if isinstance(value, float):
        return value.is_integer() and value == expected
    return False


def _registration_from_entry(
    entry: object,
    *,
    platform: str,
    server_name: str = "dayz-mcp",
    expected_command: str | None = None,
) -> _ClientRegistration:
    if not isinstance(entry, dict):
        raise HostConfigError("daemon_provenance_conflict")
    entry_keys = set(entry)
    # The Codex app writes `enabled = true` into its MCP entries on its own
    # (fb-20261009-215009-ace5). True is Codex's default, so it changes nothing
    # the daemon runs; any other value is still a conflict.
    if platform == "codex" and "enabled" in entry:
        if entry["enabled"] is not True:
            raise HostConfigError("daemon_provenance_conflict")
        entry_keys.discard("enabled")
    # Choosing "always approve" for a tool in the Codex app writes
    # [mcp_servers.<name>.tools.<tool>] approval_mode = "..." into this entry
    # (fb-20261211-213409-60e0). It is a client-side approval that never reaches the
    # daemon, so only that exact shape is tolerated; anything else under `tools`
    # is still a conflict.
    if platform == "codex" and "tools" in entry:
        tools = entry["tools"]
        if not isinstance(tools, dict) or not all(
            isinstance(name, str)
            and isinstance(rule, dict)
            and set(rule) == {"approval_mode"}
            and isinstance(rule["approval_mode"], str)
            for name, rule in tools.items()
        ):
            raise HostConfigError("daemon_provenance_conflict")
        entry_keys.discard("tools")
    expected_keys = _ENTRY_KEYS[platform]
    claude_default_env = (
        platform == "claude"
        and entry_keys == expected_keys | {"env"}
        and entry.get("env") == {}
    )
    if entry_keys != expected_keys and not claude_default_env:
        raise HostConfigError("daemon_provenance_conflict")
    if platform == "claude":
        timeout = entry.get("timeout")
        if (
            entry.get("type") != "stdio"
            or not _is_pinned_budget(timeout, CLAUDE_TIMEOUT_MS)
        ):
            raise HostConfigError("daemon_provenance_conflict")
    else:
        timeout = entry.get("tool_timeout_sec")
        if not _is_pinned_budget(timeout, CODEX_TIMEOUT_SECONDS):
            raise HostConfigError("daemon_provenance_conflict")
    command = _canonical_existing_file(entry.get("command"))
    expected_launcher = (
        _local_launch_executable()
        if expected_command is None
        else expected_command
    )
    if os.path.normcase(os.path.normpath(command)) != os.path.normcase(
        os.path.normpath(expected_launcher)
    ):
        raise HostConfigError("daemon_provenance_conflict")
    args = entry.get("args")
    if (
        not isinstance(args, list)
        or any(not isinstance(value, str) for value in args)
        or args[:2] != ["-m", "dayz_mcp"]
    ):
        raise HostConfigError("daemon_provenance_conflict")
    option_counts = _scan_raw_options(args)
    parsed = parse_server_tail_silent(list(args[2:]))
    namespace = parsed.namespace
    if (
        parsed.status != "parsed"
        or namespace is None
        or namespace.mode != "client"
        or namespace.client_platform != platform
        or not isinstance(namespace.port, int)
        or isinstance(namespace.port, bool)
        or not 1 <= namespace.port <= 65535
        or not isinstance(namespace.keyfile, str)
        or not math.isfinite(float(namespace.idle_timeout))
        or float(namespace.idle_timeout) < 0.0
    ):
        raise HostConfigError("daemon_provenance_conflict")
    if (
        (option_counts["--expected-game-version"] == 0 and namespace.expected_game_version is not None)
        or (option_counts["--require-version"] == 0 and namespace.require_version is not False)
        or (option_counts["--enable-exec-enforce"] == 0 and namespace.enable_exec_enforce is not False)
        or (option_counts["--exec-allowlist"] == 0 and namespace.exec_allowlist is not None)
        or (option_counts["--exec-audit-path"] == 0 and namespace.exec_audit_path is not None)
        or (option_counts["--task-label"] == 0 and namespace.task_label != "")
        or (option_counts["--tool-pack"] == 0 and namespace.tool_pack != "full")
        or (option_counts["--supervised"] == 0 and namespace.supervised is not False)
        or (option_counts["--no-daemon-autospawn"] == 0 and namespace.auto_spawn_daemon is not True)
        or (
            option_counts["--no-progressive-disclosure"] == 0
            and namespace.progressive_disclosure is not True
        )
    ):
        raise HostConfigError("daemon_provenance_conflict")
    keyfile = _canonical_existing_file(namespace.keyfile)
    exec_allowlist = namespace.exec_allowlist
    if exec_allowlist is not None:
        exec_allowlist = _canonical_existing_file(exec_allowlist)
    if registration_name(namespace.instance) != server_name:
        raise HostConfigError("daemon_provenance_conflict")
    if namespace.game_path is not None and not os.path.isabs(namespace.game_path):
        raise HostConfigError("daemon_provenance_conflict")
    return _ClientRegistration(
        launch_executable=command,
        port=namespace.port,
        keyfile=keyfile,
        expected_game_version=namespace.expected_game_version,
        require_version=bool(namespace.require_version),
        idle_timeout_s=float(namespace.idle_timeout),
        enable_exec_enforce=bool(namespace.enable_exec_enforce),
        exec_allowlist=exec_allowlist,
        exec_audit_path=namespace.exec_audit_path,
        auto_spawn_daemon=bool(namespace.auto_spawn_daemon),
        instance_token=namespace.instance,
        game_path=namespace.game_path,
    )


def _reject_json_constant(_value: str) -> object:
    raise HostConfigError("daemon_provenance_conflict")


def _selector_call_kwargs(server_name: str) -> dict[str, str]:
    """Pass the registration name only when it is not the historical default.

    Default-path tests replace these parsers with callables that predate the
    selector argument. A named registration still threads the name through.
    """
    if server_name == "dayz-mcp":
        return {}
    return {"server_name": server_name}


def _registration_from_raw(
    raw: bytes,
    *,
    platform: str,
    server_name: str = "dayz-mcp",
) -> _ClientRegistration | None:
    try:
        if platform == "claude":
            parsed = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_json_pairs,
                parse_constant=_reject_json_constant,
            )
            if not isinstance(parsed, dict):
                raise HostConfigError("daemon_provenance_conflict")
            servers = parsed.get("mcpServers")
        else:
            parsed = tomllib.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise HostConfigError("daemon_provenance_conflict")
            servers = parsed.get("mcp_servers")
    except (UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError, HostConfigError):
        raise HostConfigError("daemon_provenance_conflict") from None
    if servers is None:
        return None
    if not isinstance(servers, dict):
        raise HostConfigError("daemon_provenance_conflict")
    if server_name not in servers:
        return None
    entry = servers[server_name]
    return _registration_from_entry(
        entry, platform=platform, **_selector_call_kwargs(server_name)
    )


_DAEMON_AUTHORITY_SCHEMA = 1
_DAEMON_AUTHORITY_DIR_NAME = "daemon-authority"
_DAEMON_AUTHORITY_FILE_NAME = "daemon-authority.json"
_DAEMON_AUTHORITY_CLIENTS = ("claude", "codex")
_DAEMON_AUTHORITY_KEYS = frozenset({"schema", "server_name", "clients", "daemon"})
_DAEMON_AUTHORITY_IDENTITY_KEYS = frozenset(
    {
        "launch_executable",
        "argv",
        "cwd",
        "port",
        "keyfile",
        "auto_spawn_daemon",
    }
)
_SDDL_ACE_RE = re.compile(r"\(([^()]*)\)")


def state_root_name_for_registration(server_name: str) -> str | None:
    """The per-instance %LOCALAPPDATA% folder name for a registration name."""
    if server_name == "dayz-mcp":
        return "DayZ_MCP"
    prefix = "dayz-mcp-"
    if server_name.startswith(prefix) and len(server_name) > len(prefix):
        return "DayZ_MCP_" + server_name[len(prefix):]
    return None


def registration_name_for_state_root(state_root_name: str) -> str | None:
    """Inverse of state_root_name_for_registration for an existing folder name."""
    if state_root_name == "DayZ_MCP":
        return "dayz-mcp"
    prefix = "DayZ_MCP_"
    if state_root_name.startswith(prefix) and len(state_root_name) > len(prefix):
        return "dayz-mcp-" + state_root_name[len(prefix):]
    return None


def daemon_authority_dir(server_name: str = "dayz-mcp") -> Path | None:
    """Default authority-record directory for a registration name, or None."""
    state_root = state_root_name_for_registration(server_name)
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if state_root is None or not local:
        return None
    return Path(local) / state_root / _DAEMON_AUTHORITY_DIR_NAME


def _sddl_dacl_restricted(
    sddl: str, *, require_protected: bool, expected_owner: str | None = None
) -> bool:
    if expected_owner is None:
        # An unverifiable current-user SID must fail closed, never accept any owner.
        return False
    if not sddl.startswith("O:"):
        return False
    owner_end = min(
        (index for index in (
            sddl.find("G:", 2), sddl.find("D:", 2), sddl.find("S:", 2)
        ) if index != -1),
        default=len(sddl),
    )
    owner = sddl[2:owner_end]
    if owner != expected_owner:
        return False
    dacl_index = sddl.find("D:", owner_end - 1 if owner_end > 0 else 0)
    if dacl_index == -1:
        return False
    dacl = sddl[dacl_index + 2:]
    first_ace = dacl.find("(")
    if first_ace == -1:
        return False
    flags = dacl[:first_ace]
    if require_protected and "P" not in flags:
        return False
    allowed_sids = {"SY", "OW"}
    if owner:
        allowed_sids.add(owner)
    aces = _SDDL_ACE_RE.findall(dacl)
    if not aces:
        return False
    for ace in aces:
        fields = ace.split(";")
        if len(fields) != 6:
            return False
        ace_type, _ace_flags, _rights, _object_guid, _inherit_guid, sid = fields
        if ace_type != "A" or sid not in allowed_sids:
            return False
    return True


if os.name == "nt":
    from ctypes import wintypes as _authority_wintypes

    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _authority_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _authority_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _authority_advapi32.GetNamedSecurityInfoW.argtypes = (
        _authority_wintypes.LPCWSTR,
        _authority_wintypes.DWORD,
        _authority_wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    _authority_advapi32.GetNamedSecurityInfoW.restype = _authority_wintypes.DWORD
    _authority_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p,
        _authority_wintypes.DWORD,
        _authority_wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_authority_wintypes.ULONG),
    )
    _authority_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = (
        _authority_wintypes.BOOL
    )
    _authority_kernel32.LocalFree.argtypes = (_authority_wintypes.LPVOID,)
    _authority_kernel32.LocalFree.restype = _authority_wintypes.LPVOID
    _authority_kernel32.GetCurrentProcess.argtypes = ()
    _authority_kernel32.GetCurrentProcess.restype = _authority_wintypes.HANDLE
    _authority_kernel32.CloseHandle.argtypes = (_authority_wintypes.HANDLE,)
    _authority_kernel32.CloseHandle.restype = _authority_wintypes.BOOL
    _authority_advapi32.OpenProcessToken.argtypes = (
        _authority_wintypes.HANDLE,
        _authority_wintypes.DWORD,
        ctypes.POINTER(_authority_wintypes.HANDLE),
    )
    _authority_advapi32.OpenProcessToken.restype = _authority_wintypes.BOOL
    _authority_advapi32.GetTokenInformation.argtypes = (
        _authority_wintypes.HANDLE,
        ctypes.c_int,
        _authority_wintypes.LPVOID,
        _authority_wintypes.DWORD,
        ctypes.POINTER(_authority_wintypes.DWORD),
    )
    _authority_advapi32.GetTokenInformation.restype = _authority_wintypes.BOOL
    _authority_advapi32.ConvertSidToStringSidW.argtypes = (
        _authority_wintypes.LPVOID,
        ctypes.POINTER(_authority_wintypes.LPWSTR),
    )
    _authority_advapi32.ConvertSidToStringSidW.restype = _authority_wintypes.BOOL
    _authority_advapi32.GetSecurityInfo.argtypes = (
        _authority_wintypes.HANDLE,
        ctypes.c_int,
        _authority_wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    _authority_advapi32.GetSecurityInfo.restype = _authority_wintypes.DWORD
    _authority_advapi32.SetSecurityInfo.argtypes = (
        _authority_wintypes.HANDLE,
        ctypes.c_int,
        _authority_wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    _authority_advapi32.SetSecurityInfo.restype = _authority_wintypes.DWORD
    _authority_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        _authority_wintypes.LPCWSTR,
        _authority_wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_authority_wintypes.ULONG),
    )
    _authority_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
        _authority_wintypes.BOOL
    )
    _authority_advapi32.GetSecurityDescriptorDacl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(_authority_wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_authority_wintypes.BOOL),
    )
    _authority_advapi32.GetSecurityDescriptorDacl.restype = _authority_wintypes.BOOL
    _authority_advapi32.GetSecurityDescriptorOwner.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_authority_wintypes.BOOL),
    )
    _authority_advapi32.GetSecurityDescriptorOwner.restype = _authority_wintypes.BOOL

    class _AuthoritySidAndAttributes(ctypes.Structure):
        _fields_ = [
            ("Sid", _authority_wintypes.LPVOID),
            ("Attributes", _authority_wintypes.DWORD),
        ]

    class _AuthorityTokenUser(ctypes.Structure):
        _fields_ = [("User", _AuthoritySidAndAttributes)]


_AUTHORITY_USER_SID: str | None = None
_AUTHORITY_USER_SID_READ = False


def _windows_current_user_sid() -> str | None:
    """The current process user's SID string, or None when unverifiable.

    A failed lookup is never cached: the next call retries instead of pinning
    None process-wide (which used to turn the owner check fail-open).
    """
    global _AUTHORITY_USER_SID, _AUTHORITY_USER_SID_READ
    if _AUTHORITY_USER_SID_READ:
        return _AUTHORITY_USER_SID
    token = _authority_wintypes.HANDLE()
    try:
        if not _authority_advapi32.OpenProcessToken(
            _authority_kernel32.GetCurrentProcess(),
            0x0008,  # TOKEN_QUERY
            ctypes.byref(token),
        ):
            return None
        size = _authority_wintypes.DWORD(0)
        _authority_advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if size.value == 0:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not _authority_advapi32.GetTokenInformation(
            token, 1, buffer, size.value, ctypes.byref(size)
        ):
            return None
        token_user = _AuthorityTokenUser.from_buffer(buffer)
        text = _authority_wintypes.LPWSTR()
        if not _authority_advapi32.ConvertSidToStringSidW(
            token_user.User.Sid, ctypes.byref(text)
        ):
            return None
        try:
            sid = ctypes.wstring_at(text.value)
        finally:
            _authority_kernel32.LocalFree(text)
        _AUTHORITY_USER_SID = sid
        _AUTHORITY_USER_SID_READ = True
        return sid
    finally:
        if token.value:
            _authority_kernel32.CloseHandle(token)


def _windows_current_user_sddl_owner() -> str | None:
    """The current user SID as SDDL renders it in an owner field.

    SDDL prints some account SIDs as aliases: the built-in Administrator
    (RID 500, the renamed account on many cloud and CI images) comes back
    as ``O:LA`` and Guest (RID 501) as ``O:LG``, never as the
    ``S-1-5-21-...`` string ``ConvertSidToStringSidW`` returns.  Owner
    comparisons against SDDL text must use this round-tripped form or
    such an account never matches its own objects.  None when the SID or
    the round trip is unverifiable, so the owner check stays fail-closed.
    """
    sid = _windows_current_user_sid()
    if sid is None:
        return None
    descriptor = ctypes.c_void_p()
    if not _authority_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{sid}", 1, ctypes.byref(descriptor), None
    ) or not descriptor.value:
        return None
    try:
        text = ctypes.c_void_p()
        if not _authority_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            1,
            _OWNER_SECURITY_INFORMATION,
            ctypes.byref(text),
            None,
        ) or not text.value:
            return None
        try:
            sddl = ctypes.wstring_at(text.value)
        finally:
            _authority_kernel32.LocalFree(text)
    finally:
        _authority_kernel32.LocalFree(descriptor)
    if not sddl.startswith("O:") or len(sddl) <= 2:
        return None
    return sddl[2:]


def _windows_restricted_sddl(dacl_sddl: str) -> str | None:
    """Restricted DACL SDDL with the current user as explicit owner.

    An elevated token makes Windows give new objects (and leaves repaired
    ones) owned by BUILTIN\\Administrators, which the fail-closed owner check
    rejects.  Prefixing ``O:<sid>`` makes creation and repair independent of
    elevation: a user may always set itself as owner.  Without a verifiable
    SID no SDDL is produced at all: creation fails closed before touching the
    disk and repair refuses before changing any security descriptor.
    """
    sid = _windows_current_user_sid()
    return f"O:{sid}{dacl_sddl}" if sid else None


def _handle_owner_sid(handle: object) -> str | None:
    """Owner SID formatted from an open handle, or None when unverifiable."""
    descriptor = ctypes.c_void_p()
    result = _authority_advapi32.GetSecurityInfo(
        handle,
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result != 0 or not descriptor.value:
        return None
    try:
        text = ctypes.c_void_p()
        if not _authority_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            1,
            _OWNER_SECURITY_INFORMATION,
            ctypes.byref(text),
            None,
        ) or not text.value:
            return None
        try:
            sddl = ctypes.wstring_at(text.value)
        finally:
            _authority_kernel32.LocalFree(text)
    finally:
        _authority_kernel32.LocalFree(descriptor)
    if not sddl.startswith("O:"):
        return None
    owner = sddl[2:]
    for delimiter in ("G:", "D:", "S:"):
        index = owner.find(delimiter)
        if index != -1:
            owner = owner[:index]
    return owner


def _windows_dacl_is_restricted(path: Path, *, require_protected: bool) -> bool:
    """Owner + DACL check over a single pinned handle (no by-path lookup)."""
    try:
        pinned = _PinnedAuthorityPath(path, directory=require_protected)
    except (_PinnedConfigMissing, HostConfigError, OSError, ValueError):
        return False
    try:
        return pinned.acl_restricted(require_protected=require_protected)
    finally:
        pinned.close()


def _authority_path_acl_restricted(path: Path, *, directory: bool) -> bool:
    """True when ``path`` exists with only SYSTEM + owner (or 0700/0600 POSIX)."""
    try:
        pinned = _PinnedAuthorityPath(path, directory=directory)
    except (_PinnedConfigMissing, HostConfigError, OSError, ValueError):
        return False
    try:
        return pinned.acl_restricted(require_protected=directory)
    finally:
        pinned.close()


def _reject_authority_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise HostConfigError("daemon_authority_invalid")
        result[key] = value
    return result


def _reject_authority_constant(_value: str) -> object:
    raise HostConfigError("daemon_authority_invalid")


def _validate_daemon_authority(
    value: object, *, server_name: str
) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != _DAEMON_AUTHORITY_KEYS:
        raise HostConfigError("daemon_authority_invalid")
    schema = value["schema"]
    if type(schema) is not int or schema != _DAEMON_AUTHORITY_SCHEMA:
        raise HostConfigError("daemon_authority_invalid")
    if value["server_name"] != server_name:
        raise HostConfigError("daemon_authority_invalid")
    clients = value["clients"]
    if (
        not isinstance(clients, list)
        or not clients
        or any(
            not isinstance(client, str) or client not in _DAEMON_AUTHORITY_CLIENTS
            for client in clients
        )
        or len(set(clients)) != len(clients)
    ):
        raise HostConfigError("daemon_authority_invalid")
    ordered_clients = [c for c in _DAEMON_AUTHORITY_CLIENTS if c in clients]
    daemon = value["daemon"]
    if not isinstance(daemon, dict) or set(daemon) != _DAEMON_AUTHORITY_IDENTITY_KEYS:
        raise HostConfigError("daemon_authority_invalid")
    launch = daemon["launch_executable"]
    cwd = daemon["cwd"]
    keyfile = daemon["keyfile"]
    argv = daemon["argv"]
    port = daemon["port"]
    auto_spawn = daemon["auto_spawn_daemon"]
    if type(auto_spawn) is not bool:
        raise HostConfigError("daemon_authority_invalid")
    if not isinstance(launch, str) or not launch or not os.path.isabs(launch):
        raise HostConfigError("daemon_authority_invalid")
    if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
        raise HostConfigError("daemon_authority_invalid")
    if not isinstance(keyfile, str) or not keyfile or not os.path.isabs(keyfile):
        raise HostConfigError("daemon_authority_invalid")
    if (
        not isinstance(argv, list)
        or not argv
        or any(not isinstance(argument, str) or not argument for argument in argv)
    ):
        raise HostConfigError("daemon_authority_invalid")
    if type(port) is not int or not 1 <= port <= 65535:
        raise HostConfigError("daemon_authority_invalid")
    return {
        "schema": _DAEMON_AUTHORITY_SCHEMA,
        "server_name": server_name,
        "clients": ordered_clients,
        "daemon": {
            "launch_executable": launch,
            "argv": list(argv),
            "cwd": cwd,
            "port": port,
            "keyfile": keyfile,
            "auto_spawn_daemon": auto_spawn,
        },
    }


def _daemon_identity_from_registration(
    registration: _ClientRegistration,
) -> dict[str, object]:
    from dayz_mcp import daemon_contract

    config = SimpleNamespace(
        port=registration.port,
        keyfile=registration.keyfile,
        expected_game_version=registration.expected_game_version,
        require_version=registration.require_version,
        idle_timeout_s=registration.idle_timeout_s,
        enable_exec_enforce=registration.enable_exec_enforce,
        exec_allowlist=registration.exec_allowlist,
        exec_audit_path=registration.exec_audit_path,
        instance_token=registration.instance_token,
        game_path=registration.game_path,
    )
    argv = daemon_contract.build_daemon_argv(
        config, python=registration.launch_executable
    )
    return {
        "launch_executable": registration.launch_executable,
        "argv": list(argv),
        "cwd": daemon_contract.daemon_runtime_cwd(),
        "port": registration.port,
        "keyfile": registration.keyfile,
        "auto_spawn_daemon": bool(registration.auto_spawn_daemon),
    }


def build_daemon_authority_record(
    *,
    server_name: str,
    clients: tuple[str, ...],
    launch_executable: Path,
    client_args: dict[str, tuple[str, ...]],
) -> dict[str, object]:
    """Build the v1 record from the registration args setup is about to write."""
    requested = list(clients)
    if (
        not requested
        or any(client not in _DAEMON_AUTHORITY_CLIENTS for client in requested)
        or len(set(requested)) != len(requested)
    ):
        raise HostConfigError("daemon_authority_invalid")
    ordered = [client for client in _DAEMON_AUTHORITY_CLIENTS if client in requested]
    launch = _canonical_existing_file(str(launch_executable))
    identity: dict[str, object] | None = None
    for client in ordered:
        args = list(client_args[client])
        if client == "claude":
            entry: dict[str, object] = {
                "type": "stdio",
                "command": launch,
                "args": args,
                "timeout": CLAUDE_TIMEOUT_MS,
            }
        else:
            entry = {
                "command": launch,
                "args": args,
                "tool_timeout_sec": CODEX_TIMEOUT_SECONDS,
            }
        registration = _registration_from_entry(
            entry,
            platform=client,
            server_name=server_name,
            expected_command=launch,
        )
        current = _daemon_identity_from_registration(registration)
        if identity is None:
            identity = current
        elif current != identity:
            raise HostConfigError("daemon_provenance_conflict")
    assert identity is not None
    return {
        "schema": _DAEMON_AUTHORITY_SCHEMA,
        "server_name": server_name,
        "clients": ordered,
        "daemon": identity,
    }


def read_daemon_authority(
    server_name: str = "dayz-mcp",
    *,
    authority_dir: Path | None = None,
) -> dict[str, object] | None:
    """Return the validated record, or None when no record exists yet.

    A record that exists but is unreadable, malformed, of an unknown schema or
    world-readable raises daemon_authority_invalid (fail-closed).
    """
    directory = (
        Path(authority_dir) if authority_dir is not None else daemon_authority_dir(server_name)
    )
    if directory is None:
        return None
    path = directory / _DAEMON_AUTHORITY_FILE_NAME
    try:
        pinned = _PinnedAuthorityPath(path, directory=False)
    except _PinnedConfigMissing:
        return None
    except HostConfigError as error:
        raise HostConfigError(
            "daemon_authority_invalid", winerror=error.winerror
        ) from None
    except (OSError, ValueError):
        raise HostConfigError("daemon_authority_invalid") from None
    directory_handle: _PinnedAuthorityPath | None = None
    try:
        if not pinned.acl_restricted(require_protected=False):
            raise HostConfigError("daemon_authority_invalid")
        try:
            directory_handle = _PinnedAuthorityPath(directory, directory=True)
        except (HostConfigError, OSError, ValueError):
            raise HostConfigError("daemon_authority_invalid") from None
        if not directory_handle.acl_restricted(require_protected=True):
            raise HostConfigError("daemon_authority_invalid")
        raw = pinned.read()
    except HostConfigError as error:
        raise HostConfigError(
            "daemon_authority_invalid", winerror=error.winerror
        ) from None
    except (OSError, ValueError):
        raise HostConfigError("daemon_authority_invalid") from None
    finally:
        pinned.close()
        if directory_handle is not None:
            directory_handle.close()
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_authority_duplicate_pairs,
            parse_constant=_reject_authority_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, HostConfigError):
        raise HostConfigError("daemon_authority_invalid") from None
    return _validate_daemon_authority(value, server_name=server_name)


def _repair_authority_directory_acl(directory: Path) -> bool:
    """Put the current user as owner and the protected SYSTEM + owner DACL on an
    existing authority dir.

    A directory already owned by the user whose DACL grants neither WRITE_DAC
    nor WRITE_OWNER rejects the first open: in that case the open is retried
    with READ_CONTROL + WRITE_DAC and the protected DACL is applied without
    the owner flag, only when the handle's owner is already the current user.
    """
    share = _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
    try:
        pinned = _PinnedAuthorityPath(
            directory,
            directory=True,
            access=_READ_CONTROL | _WRITE_DAC | _WRITE_OWNER,
            share=share,
        )
        set_owner = True
    except (HostConfigError, OSError) as error:
        if os.name != "nt" or getattr(error, "winerror", None) != _WIN_ACCESS_DENIED:
            return False
        try:
            pinned = _PinnedAuthorityPath(
                directory,
                directory=True,
                access=_READ_CONTROL | _WRITE_DAC,
                share=share,
            )
        except (_PinnedConfigMissing, HostConfigError, OSError, ValueError):
            return False
        set_owner = False
    except (_PinnedConfigMissing, ValueError):
        return False
    try:
        return pinned.apply_restricted_directory_dacl(set_owner=set_owner)
    finally:
        pinned.close()


def write_daemon_authority(
    record: dict[str, object],
    *,
    server_name: str | None = None,
    authority_dir: Path | None = None,
) -> None:
    """Publish the record atomically in a DACL-restricted directory.

    Identical existing bytes with a still-restricted file ACL are left
    untouched (an idempotent rerun rewrites nothing). An open ACL on an
    existing directory or file is repaired. Uses a staging file, os.replace
    and a directory fsync.
    """
    if authority_dir is None:
        selected = server_name
        if selected is None and isinstance(record, dict):
            candidate = record.get("server_name")
            selected = candidate if isinstance(candidate, str) else None
        authority_dir = daemon_authority_dir(selected or "dayz-mcp")
    if authority_dir is None:
        raise HostConfigError("daemon_authority_write_failed")
    directory = Path(authority_dir)
    try:
        _mkdir_restricted(directory)
    except HostConfigError:
        raise HostConfigError("daemon_authority_acl_failed") from None
    except OSError:
        raise HostConfigError("daemon_authority_write_failed") from None
    if not _authority_path_acl_restricted(directory, directory=True):
        if not _repair_authority_directory_acl(directory):
            raise HostConfigError("daemon_authority_acl_failed")
        if not _authority_path_acl_restricted(directory, directory=True):
            raise HostConfigError("daemon_authority_acl_failed")
    target_server = (
        server_name
        if server_name is not None
        else (record.get("server_name") if isinstance(record, dict) else None)
    )
    if not isinstance(target_server, str):
        raise HostConfigError("daemon_authority_write_failed")
    try:
        validated = _validate_daemon_authority(record, server_name=target_server)
    except HostConfigError:
        raise HostConfigError("daemon_authority_write_failed") from None
    payload = (
        json.dumps(validated, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    path = directory / _DAEMON_AUTHORITY_FILE_NAME
    try:
        existing: _PinnedAuthorityPath | None = _PinnedAuthorityPath(
            path, directory=False
        )
    except _PinnedConfigMissing:
        existing = None
    except (HostConfigError, OSError, ValueError) as error:
        if (
            getattr(error, "winerror", None) == _WIN_ACCESS_DENIED
            and _is_regular_plain_file(path)
        ):
            # A record left by an elevated run can deny read access while the
            # repaired directory still allows replacing it through staging.
            existing = None
        else:
            raise HostConfigError("daemon_authority_write_failed") from None
    if existing is not None:
        try:
            same = existing.read() == payload
            restricted = existing.acl_restricted(require_protected=False)
        except (HostConfigError, OSError, ValueError):
            raise HostConfigError("daemon_authority_write_failed") from None
        finally:
            existing.close()
        if same and restricted:
            return
    staging = directory / (_DAEMON_AUTHORITY_FILE_NAME + ".staging")
    try:
        try:
            staging.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            raise HostConfigError("daemon_authority_write_failed") from None
        _write_private(staging, payload)
        os.replace(staging, path)
        _fsync_dir_posix(directory)
    except HostConfigError:
        raise HostConfigError("daemon_authority_write_failed") from None
    except OSError:
        raise HostConfigError("daemon_authority_write_failed") from None
    if not _authority_path_acl_restricted(path, directory=False):
        raise HostConfigError("daemon_authority_acl_failed")


def daemon_authority_matches_record(
    record: dict[str, object],
    *,
    launch_executable: str,
    port: int,
    keyfile: str,
    expected_game_version: str | None = None,
    require_version: bool = False,
    idle_timeout_s: float = 1800.0,
    enable_exec_enforce: bool = False,
    exec_allowlist: str | None = None,
    exec_audit_path: str | None = None,
    auto_spawn_daemon: bool = True,
    instance_token: str | None = None,
    game_path: str | None = None,
) -> bool:
    """True when this client registration has exactly the record's daemon identity."""
    try:
        record_server = record.get("server_name") if isinstance(record, dict) else None
        if not isinstance(record_server, str):
            return False
        validated = _validate_daemon_authority(record, server_name=record_server)
        canonical_keyfile = _canonical_existing_file(keyfile)
        try:
            launch_text = str(Path(launch_executable).resolve(strict=True))
        except OSError:
            launch_text = os.path.abspath(str(launch_executable))
        allowlist = (
            _canonical_existing_file(exec_allowlist)
            if exec_allowlist is not None
            else None
        )
        if exec_audit_path is not None:
            # An audit path does not have to exist yet (build and resolve both
            # record it verbatim); canonicalize it only when it is present.
            if not isinstance(exec_audit_path, str) or not exec_audit_path:
                return False
            try:
                audit_path = _canonical_existing_file(exec_audit_path)
            except HostConfigError:
                audit_path = exec_audit_path
        else:
            audit_path = None
    except (HostConfigError, OSError, ValueError):
        return False
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return False
    registration = _ClientRegistration(
        launch_executable=launch_text,
        port=port,
        keyfile=canonical_keyfile,
        expected_game_version=expected_game_version,
        require_version=bool(require_version),
        idle_timeout_s=float(idle_timeout_s),
        enable_exec_enforce=bool(enable_exec_enforce),
        exec_allowlist=allowlist,
        exec_audit_path=audit_path,
        auto_spawn_daemon=bool(auto_spawn_daemon),
        instance_token=instance_token,
        game_path=game_path,
    )
    return _daemon_identity_from_registration(registration) == validated["daemon"]


def resolve_daemon_provenance(
    *,
    claude_path: Path | None = None,
    codex_path: Path | None = None,
    server_name: str = "dayz-mcp",
    authority_dir: Path | None = None,
) -> DaemonProvenance:
    """Resolve the daemon policy from canonical local registrations."""
    paths = {
        "claude": claude_path or (Path.home() / ".claude.json"),
        "codex": codex_path or (Path.home() / ".codex" / "config.toml"),
    }
    # The installer-owned authority record is read first: a corrupt record
    # fails closed with daemon_authority_invalid even when some host file is
    # malformed, and its chosen clients alone decide which configs are opened
    # and parsed. Unchosen clients are ignored.
    authority = read_daemon_authority(server_name, authority_dir=authority_dir)
    if authority is not None:
        chosen = list(authority["clients"])
        chosen_paths = {platform: paths[platform] for platform in chosen}
        with _open_pinned_configs(chosen_paths) as handles:
            identities: dict[str, tuple[object, ...]] = {}
            registrations: dict[str, _ClientRegistration | None] = {}
            for platform in chosen:
                handle = handles[platform]
                if handle is None:
                    registrations[platform] = None
                    continue
                raw = handle.read()
                identities[platform] = handle.identity()
                registrations[platform] = _registration_from_raw(
                    raw, platform=platform, **_selector_call_kwargs(server_name)
                )
            record_identity = authority["daemon"]
            matched: dict[str, _ClientRegistration] = {}
            for platform in chosen:
                registration = registrations[platform]
                if handles[platform] is None or registration is None:
                    raise HostConfigError("daemon_provenance_incomplete")
                if _daemon_identity_from_registration(registration) != record_identity:
                    raise HostConfigError("daemon_provenance_conflict")
                matched[platform] = registration
            primary = matched[chosen[0]]
            provenance = DaemonProvenance(
                launch_executable=str(record_identity["launch_executable"]),
                native_executable=_local_native_executable(),
                argv=tuple(str(argument) for argument in record_identity["argv"]),
                cwd=str(record_identity["cwd"]),
                port=int(record_identity["port"]),
                keyfile=str(record_identity["keyfile"]),
                auto_spawn_daemon=bool(record_identity["auto_spawn_daemon"]),
                instance_token=primary.instance_token,
                game_path=primary.game_path,
            )
            object.__setattr__(provenance, "_codex_present", "codex" in chosen)
            for platform in chosen:
                handle = handles[platform]
                if handle is None:
                    if _pinned_path_exists(paths[platform]):
                        raise HostConfigError("daemon_provenance_conflict")
                    continue
                identity = identities[platform]
                if (
                    handle.identity() != identity
                    or _registration_from_raw(
                        handle.read(),
                        platform=platform,
                        **_selector_call_kwargs(server_name),
                    )
                    != registrations[platform]
                ):
                    raise HostConfigError("daemon_provenance_conflict")
                try:
                    reopened = _PinnedConfigFile(handle.path)
                except _PinnedConfigMissing:
                    raise HostConfigError("daemon_provenance_conflict") from None
                try:
                    if (
                        reopened.identity() != identity
                        or _registration_from_raw(
                            reopened.read(),
                            platform=platform,
                            **_selector_call_kwargs(server_name),
                        )
                        != registrations[platform]
                    ):
                        raise HostConfigError("daemon_provenance_conflict")
                finally:
                    reopened.close()
            return provenance
    with _open_pinned_configs(paths) as handles:
        identities: dict[str, tuple[object, ...]] = {}
        registrations: dict[str, _ClientRegistration | None] = {}
        for platform in ("claude", "codex"):
            handle = handles[platform]
            if handle is None:
                registrations[platform] = None
                continue
            raw = handle.read()
            identities[platform] = handle.identity()
            registrations[platform] = _registration_from_raw(
                raw, platform=platform, **_selector_call_kwargs(server_name)
            )

        claude = registrations["claude"]
        codex = registrations["codex"]
        if claude is None and codex is None:
            raise HostConfigError("daemon_provenance_unavailable")
        if claude is None:
            raise HostConfigError("daemon_provenance_incomplete")
        if codex is None:
            if handles["codex"] is not None:
                raise HostConfigError("daemon_provenance_incomplete")
            if _pinned_path_exists(paths["codex"]):
                raise HostConfigError("daemon_provenance_conflict")
        elif claude != codex:
            raise HostConfigError("daemon_provenance_conflict")

        # Local import keeps the timeout/config transaction module independently
        # importable while reusing the one canonical daemon argv/cwd builders.
        from dayz_mcp import daemon_contract

        config = SimpleNamespace(
            port=claude.port,
            keyfile=claude.keyfile,
            expected_game_version=claude.expected_game_version,
            require_version=claude.require_version,
            idle_timeout_s=claude.idle_timeout_s,
            enable_exec_enforce=claude.enable_exec_enforce,
            exec_allowlist=claude.exec_allowlist,
            exec_audit_path=claude.exec_audit_path,
            instance_token=claude.instance_token,
            game_path=claude.game_path,
        )
        argv = daemon_contract.build_daemon_argv(
            config, python=claude.launch_executable
        )
        provenance = DaemonProvenance(
            launch_executable=claude.launch_executable,
            native_executable=_local_native_executable(),
            argv=tuple(argv),
            cwd=daemon_contract.daemon_runtime_cwd(),
            port=claude.port,
            keyfile=claude.keyfile,
            auto_spawn_daemon=claude.auto_spawn_daemon,
            instance_token=claude.instance_token,
            game_path=claude.game_path,
        )
        object.__setattr__(provenance, "_codex_present", codex is not None)
        for platform in ("claude", "codex"):
            handle = handles[platform]
            if handle is None:
                if _pinned_path_exists(paths[platform]):
                    raise HostConfigError("daemon_provenance_conflict")
                continue
            # Compare content through the same strict registration parser.
            # Within this resolution, the path must still name the pinned file;
            # replacement between resolutions is allowed with the same registration.
            identity = identities[platform]
            if (
                handle.identity() != identity
                or _registration_from_raw(
                    handle.read(), platform=platform, **_selector_call_kwargs(server_name)
                )
                != registrations[platform]
            ):
                raise HostConfigError("daemon_provenance_conflict")
            try:
                reopened = _PinnedConfigFile(handle.path)
            except _PinnedConfigMissing:
                raise HostConfigError("daemon_provenance_conflict") from None
            try:
                if (
                    reopened.identity() != identity
                    or _registration_from_raw(
                        reopened.read(),
                        platform=platform,
                        **_selector_call_kwargs(server_name),
                    )
                    != registrations[platform]
                ):
                    raise HostConfigError("daemon_provenance_conflict")
            finally:
                reopened.close()
        return provenance


def build_claude_target(raw: bytes, server_name: str = "dayz-mcp") -> bytes:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_json_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, HostConfigError):
        raise HostConfigError("invalid_claude_config") from None
    if not isinstance(value, dict):
        raise HostConfigError("invalid_claude_config")
    servers = value.get("mcpServers")
    entry = servers.get(server_name) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        raise HostConfigError("missing_claude_dayz_mcp")
    entry["timeout"] = CLAUDE_TIMEOUT_MS
    target = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        verified = json.loads(target)
    except json.JSONDecodeError:
        raise HostConfigError("invalid_claude_target") from None
    timeout = verified.get("mcpServers", {}).get(server_name, {}).get("timeout")
    if isinstance(timeout, bool) or timeout != CLAUDE_TIMEOUT_MS:
        raise HostConfigError("invalid_claude_target")
    return target


def _codex_header_re(server_name: str) -> re.Pattern[str]:
    return re.compile(
        r"(?m)^\s*\[mcp_servers\." + re.escape(server_name) + r"\]\s*(?:#.*)?$"
    )


def build_codex_target(raw: bytes, server_name: str = "dayz-mcp") -> bytes:
    try:
        text = raw.decode("utf-8")
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise HostConfigError("invalid_codex_config") from None
    entry = parsed.get("mcp_servers", {}).get(server_name)
    if not isinstance(entry, dict):
        raise HostConfigError("missing_codex_dayz_mcp")
    matches = list(_codex_header_re(server_name).finditer(text))
    if len(matches) != 1:
        raise HostConfigError("ambiguous_codex_dayz_mcp")
    start = matches[0].end()
    next_header = _ANY_HEADER_RE.search(text, start)
    end = next_header.start() if next_header is not None else len(text)
    body = text[start:end]
    timeout_matches = list(_TIMEOUT_RE.finditer(body))
    if "tool_timeout_sec" in entry and len(timeout_matches) != 1:
        raise HostConfigError("ambiguous_codex_timeout")
    if len(timeout_matches) > 1:
        raise HostConfigError("ambiguous_codex_timeout")
    newline = "\r\n" if "\r\n" in text else "\n"
    body_without_timeout = _TIMEOUT_RE.sub("", body)
    if body_without_timeout.startswith("\r\n"):
        body_without_timeout = body_without_timeout[2:]
    elif body_without_timeout.startswith("\n"):
        body_without_timeout = body_without_timeout[1:]
    insertion = f"{newline}tool_timeout_sec = {CODEX_TIMEOUT_SECONDS}{newline}"
    target_text = text[:start] + insertion + body_without_timeout + text[end:]
    try:
        verified = tomllib.loads(target_text)
    except tomllib.TOMLDecodeError:
        raise HostConfigError("invalid_codex_target") from None
    timeout = verified.get("mcp_servers", {}).get(server_name, {}).get("tool_timeout_sec")
    if isinstance(timeout, bool) or timeout != CODEX_TIMEOUT_SECONDS:
        raise HostConfigError("invalid_codex_target")
    return target_text.encode("utf-8")


if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _CREATE_NEW = 1
    _CREATE_ALWAYS = 2
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_BEGIN = 0
    _FILE_ID_INFO_CLASS = 18
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _FILE_ID_INFO(ctypes.Structure):
        _fields_ = [
            ("VolumeSerialNumber", ctypes.c_ulonglong),
            ("FileId", ctypes.c_ubyte * 16),
        ]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.ReadFile.argtypes = (
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    )
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = _kernel32.ReadFile.argtypes
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.SetFilePointerEx.argtypes = (
        wintypes.HANDLE,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        wintypes.DWORD,
    )
    _kernel32.SetFilePointerEx.restype = wintypes.BOOL
    _kernel32.SetEndOfFile.argtypes = (wintypes.HANDLE,)
    _kernel32.SetEndOfFile.restype = wintypes.BOOL
    _kernel32.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
    _kernel32.FlushFileBuffers.restype = wintypes.BOOL
    _kernel32.GetFileInformationByHandleEx.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _kernel32.CreateDirectoryW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(_SECURITY_ATTRIBUTES))
    _kernel32.CreateDirectoryW.restype = wintypes.BOOL
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.DWORD),
    )
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
    _kernel32.LocalFree.restype = wintypes.HLOCAL


class _WinFile:
    def __init__(self, path: Path) -> None:
        if os.name != "nt":
            raise HostConfigError("windows_required")
        self.path = Path(path).resolve(strict=True)
        handle = _kernel32.CreateFileW(
            str(self.path),
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise HostConfigError("registration_config_busy")
        self.handle = handle

    def close(self) -> None:
        handle = getattr(self, "handle", None)
        if handle is not None:
            self.handle = None
            _kernel32.CloseHandle(handle)

    def __enter__(self) -> "_WinFile":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _seek_start(self) -> None:
        if not _kernel32.SetFilePointerEx(self.handle, 0, None, _FILE_BEGIN):
            raise HostConfigError("registration_config_io_failed")

    def read(self) -> bytes:
        self._seek_start()
        chunks: list[bytes] = []
        while True:
            buffer = ctypes.create_string_buffer(64 * 1024)
            received = wintypes.DWORD()
            if not _kernel32.ReadFile(
                self.handle, buffer, len(buffer), ctypes.byref(received), None
            ):
                raise HostConfigError("registration_config_io_failed")
            if received.value == 0:
                return b"".join(chunks)
            chunks.append(buffer.raw[: received.value])

    def write(self, value: bytes) -> None:
        self._seek_start()
        offset = 0
        while offset < len(value):
            chunk = value[offset : offset + 64 * 1024]
            written = wintypes.DWORD()
            buffer = ctypes.create_string_buffer(chunk)
            if not _kernel32.WriteFile(
                self.handle, buffer, len(chunk), ctypes.byref(written), None
            ):
                raise HostConfigError("registration_config_io_failed")
            if written.value <= 0 or written.value > len(chunk):
                raise HostConfigError("registration_config_io_failed")
            offset += written.value
        if not _kernel32.SetEndOfFile(self.handle):
            raise HostConfigError("registration_config_io_failed")
        if not _kernel32.FlushFileBuffers(self.handle):
            raise HostConfigError("registration_config_io_failed")

    def identity(self) -> dict[str, object]:
        info = _FILE_ID_INFO()
        if not _kernel32.GetFileInformationByHandleEx(
            self.handle,
            _FILE_ID_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise HostConfigError("registration_config_io_failed")
        return {
            "volume_serial": int(info.VolumeSerialNumber),
            "file_id": bytes(info.FileId).hex().upper(),
        }


class _PosixFile:
    """POSIX counterpart of ``_WinFile``: exclusive lock and in-place I/O on one regular file."""

    def __init__(self, path: Path) -> None:
        if os.name == "nt":
            raise HostConfigError("posix_required")
        import fcntl

        self.path = Path(path).resolve(strict=True)
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError:
            raise HostConfigError("registration_config_busy") from None
        try:
            fd_info = os.fstat(fd)
            if not stat.S_ISREG(fd_info.st_mode):
                raise HostConfigError("registration_config_busy")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path_info = os.lstat(self.path)
            if (
                not stat.S_ISREG(path_info.st_mode)
                or path_info.st_dev != fd_info.st_dev
                or path_info.st_ino != fd_info.st_ino
            ):
                raise HostConfigError("registration_config_busy")
        except HostConfigError:
            os.close(fd)
            raise
        except OSError:
            os.close(fd)
            raise HostConfigError("registration_config_busy") from None
        self.fd: int | None = fd

    def close(self) -> None:
        fd = getattr(self, "fd", None)
        if fd is not None:
            self.fd = None
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def __enter__(self) -> "_PosixFile":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def read(self) -> bytes:
        assert self.fd is not None
        try:
            os.lseek(self.fd, 0, os.SEEK_SET)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(self.fd, 64 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        except OSError:
            raise HostConfigError("registration_config_io_failed") from None

    def write(self, value: bytes) -> None:
        assert self.fd is not None
        try:
            os.lseek(self.fd, 0, os.SEEK_SET)
            offset = 0
            while offset < len(value):
                chunk = value[offset : offset + 64 * 1024]
                written = os.write(self.fd, chunk)
                if written <= 0 or written > len(chunk):
                    raise HostConfigError("registration_config_io_failed")
                offset += written
            os.ftruncate(self.fd, len(value))
            os.fsync(self.fd)
        except HostConfigError:
            raise
        except OSError:
            raise HostConfigError("registration_config_io_failed") from None

    def identity(self) -> dict[str, object]:
        assert self.fd is not None
        try:
            info = os.fstat(self.fd)
        except OSError:
            raise HostConfigError("registration_config_io_failed") from None
        return {
            "volume_serial": int(info.st_dev),
            "file_id": f"{info.st_ino:032X}",
        }

    def verify_path_identity(self) -> None:
        assert self.fd is not None
        try:
            fd_info = os.fstat(self.fd)
            path_info = os.lstat(self.path)
        except OSError:
            raise HostConfigError("registration_config_drift") from None
        if (
            not stat.S_ISREG(path_info.st_mode)
            or path_info.st_dev != fd_info.st_dev
            or path_info.st_ino != fd_info.st_ino
        ):
            raise HostConfigError("registration_config_drift")


class _PinnedConfigMissing(Exception):
    pass


_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_READ_CONTROL = 0x00020000
_WRITE_DAC = 0x00040000
_WRITE_OWNER = 0x00080000
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_RESTRICTED_DIRECTORY_SDDL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)"
_RESTRICTED_FILE_SDDL = "D:P(A;;FA;;;SY)(A;;FA;;;OW)"
_WIN_ABSENT_ERRORS = frozenset({2, 3})
_WIN_ACCESS_DENIED = 5
_WIN_FILE_EXISTS = 80
_POSIX_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR})

if os.name == "nt":
    _FILE_SHARE_READ = 0x00000001
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_ATTRIBUTE_TAG_INFO_CLASS = 9

    class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
        _fields_ = [
            ("FileAttributes", wintypes.DWORD),
            ("ReparseTag", wintypes.DWORD),
        ]

    _kernel32.GetFileAttributesW.argtypes = (wintypes.LPCWSTR,)
    _kernel32.GetFileAttributesW.restype = wintypes.DWORD
    _kernel32.GetFinalPathNameByHandleW.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    _kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD


def _is_absent_os_error(error: OSError) -> bool:
    if os.name == "nt":
        winerror = getattr(error, "winerror", None)
        if winerror is not None:
            return winerror in _WIN_ABSENT_ERRORS
        return isinstance(error, (FileNotFoundError, NotADirectoryError))
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError))
        or error.errno in _POSIX_ABSENT_ERRNOS
    )


def _pinned_path_exists(path: Path) -> bool:
    try:
        os.lstat(path)
    except OSError as error:
        if _is_absent_os_error(error):
            return False
        raise HostConfigError("daemon_provenance_conflict") from None
    return True


def _win_file_attributes(path: Path) -> tuple[int, int]:
    attributes = int(_kernel32.GetFileAttributesW(str(path)))
    if attributes == _INVALID_FILE_ATTRIBUTES:
        return attributes, int(ctypes.get_last_error())
    return attributes, 0


def _is_regular_plain_file(path: Path) -> bool:
    """True when ``path`` is an existing regular file and not a reparse point."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if os.name == "nt":
        attributes, _error = _win_file_attributes(path)
        if attributes == _INVALID_FILE_ATTRIBUTES:
            return False
        if attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            return False
    return True


def _assert_no_reparse_parents_win(absolute: Path) -> None:
    for parent in reversed(absolute.parents):
        attributes, winerror = _win_file_attributes(parent)
        if attributes == _INVALID_FILE_ATTRIBUTES:
            if winerror in _WIN_ABSENT_ERRORS:
                raise _PinnedConfigMissing()
            raise HostConfigError("daemon_provenance_conflict", winerror=winerror)
        if attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise HostConfigError("daemon_provenance_conflict")


def _assert_no_reparse_parents(path: Path) -> None:
    absolute = Path(os.path.abspath(path))
    if os.name != "nt":
        for parent in reversed(absolute.parents):
            try:
                metadata = os.lstat(parent)
            except OSError as error:
                if _is_absent_os_error(error):
                    raise _PinnedConfigMissing() from None
                raise HostConfigError("daemon_provenance_conflict") from None
            if stat.S_ISLNK(metadata.st_mode):
                raise HostConfigError("daemon_provenance_conflict")
        return
    _assert_no_reparse_parents_win(absolute)


def _final_handle_path(handle: object) -> str:
    if os.name != "nt":
        raise HostConfigError("daemon_provenance_conflict")
    buffer = ctypes.create_unicode_buffer(32768)
    length = int(
        _kernel32.GetFinalPathNameByHandleW(
            handle, buffer, len(buffer), 0
        )
    )
    if length <= 0 or length >= len(buffer):
        raise HostConfigError("daemon_provenance_conflict")
    value = buffer.value
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


class _PinnedConfigFile:
    def __init__(self, path: Path) -> None:
        self.path = Path(os.path.abspath(path))
        _assert_no_reparse_parents(self.path)
        if os.name == "nt":
            handle = _kernel32.CreateFileW(
                str(self.path),
                _GENERIC_READ,
                _FILE_SHARE_READ,
                None,
                _OPEN_EXISTING,
                _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                error = ctypes.get_last_error()
                if error in _WIN_ABSENT_ERRORS:
                    raise _PinnedConfigMissing()
                raise HostConfigError("daemon_provenance_conflict", winerror=error)
            self.handle = handle
            try:
                attributes = _FILE_ATTRIBUTE_TAG_INFO()
                if not _kernel32.GetFileInformationByHandleEx(
                    self.handle,
                    _FILE_ATTRIBUTE_TAG_INFO_CLASS,
                    ctypes.byref(attributes),
                    ctypes.sizeof(attributes),
                ):
                    raise HostConfigError("daemon_provenance_conflict")
                if attributes.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                    raise HostConfigError("daemon_provenance_conflict")
                final_path = _final_handle_path(self.handle)
                if not _same_canonical_long_path(str(self.path), final_path):
                    raise HostConfigError("daemon_provenance_conflict")
            except BaseException:
                self.close()
                raise
        else:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                self.handle = os.open(self.path, flags)
            except OSError as error:
                if _is_absent_os_error(error):
                    raise _PinnedConfigMissing() from None
                raise HostConfigError("daemon_provenance_conflict") from None
            if not os.path.isfile(self.path):
                self.close()
                raise HostConfigError("daemon_provenance_conflict")

    def close(self) -> None:
        handle = getattr(self, "handle", None)
        if handle is None:
            return
        self.handle = None
        if os.name == "nt":
            _kernel32.CloseHandle(handle)
        else:
            os.close(handle)

    def read(self) -> bytes:
        if os.name != "nt":
            os.lseek(self.handle, 0, os.SEEK_SET)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(self.handle, 64 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        if not _kernel32.SetFilePointerEx(self.handle, 0, None, _FILE_BEGIN):
            raise HostConfigError(
                "daemon_provenance_conflict", winerror=ctypes.get_last_error()
            )
        chunks = []
        while True:
            buffer = ctypes.create_string_buffer(64 * 1024)
            received = wintypes.DWORD()
            if not _kernel32.ReadFile(
                self.handle, buffer, len(buffer), ctypes.byref(received), None
            ):
                raise HostConfigError(
                    "daemon_provenance_conflict", winerror=ctypes.get_last_error()
                )
            if received.value == 0:
                return b"".join(chunks)
            chunks.append(buffer.raw[: received.value])

    def identity(self) -> tuple[object, ...]:
        if os.name != "nt":
            stat = os.fstat(self.handle)
            return (stat.st_dev, stat.st_ino, stat.st_mode)
        info = _FILE_ID_INFO()
        if not _kernel32.GetFileInformationByHandleEx(
            self.handle,
            _FILE_ID_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise HostConfigError("daemon_provenance_conflict")
        return (int(info.VolumeSerialNumber), bytes(info.FileId))


class _PinnedAuthorityPath:
    """One pinned handle for the authority record or its directory.

    Opened with FILE_FLAG_OPEN_REPARSE_POINT (plus BACKUP_SEMANTICS for a
    directory), verified not to be a reparse point and to resolve to the same
    long path, checked with GetSecurityInfo on that handle, and read from that
    same handle. The DACL is repaired on that handle by
    apply_restricted_directory_dacl.
    """

    def __init__(
        self,
        path: Path,
        *,
        directory: bool = False,
        access: int | None = None,
        share: int | None = None,
    ) -> None:
        self.path = Path(os.path.abspath(path))
        self.directory = directory
        try:
            _assert_no_reparse_parents(self.path)
        except _PinnedConfigMissing:
            raise
        except HostConfigError as error:
            raise HostConfigError(
                "daemon_authority_invalid", winerror=error.winerror
            ) from None
        if os.name == "nt":
            open_access = _GENERIC_READ if access is None else access
            open_share = _FILE_SHARE_READ if share is None else share
            flags = _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT
            if directory:
                flags |= _FILE_FLAG_BACKUP_SEMANTICS
            handle = _kernel32.CreateFileW(
                str(self.path),
                open_access,
                open_share,
                None,
                _OPEN_EXISTING,
                flags,
                None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                error = ctypes.get_last_error()
                if error in _WIN_ABSENT_ERRORS:
                    raise _PinnedConfigMissing()
                raise HostConfigError("daemon_authority_invalid", winerror=error)
            self.handle = handle
            try:
                attributes = _FILE_ATTRIBUTE_TAG_INFO()
                if not _kernel32.GetFileInformationByHandleEx(
                    self.handle,
                    _FILE_ATTRIBUTE_TAG_INFO_CLASS,
                    ctypes.byref(attributes),
                    ctypes.sizeof(attributes),
                ):
                    raise HostConfigError("daemon_authority_invalid")
                if attributes.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                    raise HostConfigError("daemon_authority_invalid")
                final_path = _final_handle_path(self.handle)
                if not _same_canonical_long_path(str(self.path), final_path):
                    raise HostConfigError("daemon_authority_invalid")
            except BaseException:
                self.close()
                raise
        else:
            open_flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            if directory:
                open_flags |= getattr(os, "O_DIRECTORY", 0)
            try:
                self.handle = os.open(self.path, open_flags)
            except OSError as error:
                if _is_absent_os_error(error):
                    raise _PinnedConfigMissing() from None
                raise HostConfigError("daemon_authority_invalid") from None
            try:
                info = os.fstat(self.handle)
                if directory:
                    if not stat.S_ISDIR(info.st_mode):
                        raise HostConfigError("daemon_authority_invalid")
                elif not stat.S_ISREG(info.st_mode):
                    raise HostConfigError("daemon_authority_invalid")
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        handle = getattr(self, "handle", None)
        if handle is None:
            return
        self.handle = None
        if os.name == "nt":
            _kernel32.CloseHandle(handle)
        else:
            os.close(handle)

    def read(self) -> bytes:
        if os.name != "nt":
            os.lseek(self.handle, 0, os.SEEK_SET)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(self.handle, 64 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        if not _kernel32.SetFilePointerEx(self.handle, 0, None, _FILE_BEGIN):
            raise HostConfigError(
                "daemon_authority_invalid", winerror=ctypes.get_last_error()
            )
        chunks = []
        while True:
            buffer = ctypes.create_string_buffer(64 * 1024)
            received = wintypes.DWORD()
            if not _kernel32.ReadFile(
                self.handle, buffer, len(buffer), ctypes.byref(received), None
            ):
                raise HostConfigError(
                    "daemon_authority_invalid", winerror=ctypes.get_last_error()
                )
            if received.value == 0:
                return b"".join(chunks)
            chunks.append(buffer.raw[: received.value])

    def acl_restricted(self, *, require_protected: bool) -> bool:
        if os.name != "nt":
            info = os.fstat(self.handle)
            correct_type = (
                stat.S_ISDIR(info.st_mode)
                if self.directory
                else stat.S_ISREG(info.st_mode)
            )
            return bool(
                correct_type
                and info.st_uid == os.getuid()
                and (info.st_mode & 0o077) == 0
            )
        security_descriptor = ctypes.c_void_p()
        result = _authority_advapi32.GetSecurityInfo(
            self.handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            None,
            None,
            None,
            None,
            ctypes.byref(security_descriptor),
        )
        if result != 0 or not security_descriptor.value:
            return False
        try:
            text = ctypes.c_void_p()
            if not _authority_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                security_descriptor,
                1,
                _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                ctypes.byref(text),
                None,
            ) or not text.value:
                return False
            try:
                sddl = ctypes.wstring_at(text.value)
            finally:
                _authority_kernel32.LocalFree(text)
        finally:
            _authority_kernel32.LocalFree(security_descriptor)
        return _sddl_dacl_restricted(
            sddl,
            require_protected=require_protected,
            expected_owner=_windows_current_user_sddl_owner(),
        )

    def apply_restricted_directory_dacl(self, *, set_owner: bool = True) -> bool:
        """Set the current user as owner and the protected SYSTEM + owner DACL.

        With ``set_owner=False`` only the DACL is replaced, and only when the
        handle's owner is already exactly the current user.
        """
        if not self.directory:
            return False
        if os.name != "nt":
            try:
                os.fchmod(self.handle, 0o700)
            except OSError:
                return False
            return True
        sddl = _windows_restricted_sddl(_RESTRICTED_DIRECTORY_SDDL)
        if sddl is None:
            return False
        if not set_owner:
            current_sid = _windows_current_user_sddl_owner()
            if current_sid is None or _handle_owner_sid(self.handle) != current_sid:
                return False
        descriptor = ctypes.c_void_p()
        if not _authority_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl,
            1,
            ctypes.byref(descriptor),
            None,
        ):
            return False
        try:
            present = wintypes.BOOL()
            dacl = ctypes.c_void_p()
            defaulted = wintypes.BOOL()
            if not _authority_advapi32.GetSecurityDescriptorDacl(
                descriptor,
                ctypes.byref(present),
                ctypes.byref(dacl),
                ctypes.byref(defaulted),
            ) or not present.value:
                return False
            owner_defaulted = wintypes.BOOL()
            owner = ctypes.c_void_p()
            if not _authority_advapi32.GetSecurityDescriptorOwner(
                descriptor,
                ctypes.byref(owner),
                ctypes.byref(owner_defaulted),
            ):
                return False
            security_info = (
                _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION
            )
            owner_sid: object = None
            if set_owner:
                if not owner.value:
                    return False
                security_info |= _OWNER_SECURITY_INFORMATION
                owner_sid = owner.value
            result = _authority_advapi32.SetSecurityInfo(
                self.handle,
                _SE_FILE_OBJECT,
                security_info,
                owner_sid,
                None,
                dacl.value,
                None,
            )
            return result == 0
        finally:
            _authority_kernel32.LocalFree(descriptor)


@contextmanager
def _open_pinned_configs(
    paths: dict[str, Path],
) -> Iterator[dict[str, _PinnedConfigFile | None]]:
    handles: dict[str, _PinnedConfigFile | None] = {}
    try:
        for platform, path in paths.items():
            try:
                handles[platform] = _PinnedConfigFile(path)
            except _PinnedConfigMissing:
                handles[platform] = None
        yield handles
    finally:
        for handle in handles.values():
            if handle is not None:
                handle.close()


@contextmanager
def open_exclusive_for_test(path: Path) -> Iterator[None]:
    opener = _WinFile if os.name == "nt" else _PosixFile
    handle = opener(path)
    try:
        yield
    finally:
        handle.close()


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest().upper()


def _default_journal_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise HostConfigError("local_app_data_missing")
    return Path(local) / "DayZ_MCP" / "host-config-transaction"


def _fsync_dir_posix(path: Path) -> None:
    if os.name == "nt":
        return
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _makedirs_durable(path: Path) -> None:
    """mkdir -p where each new directory's entry is fsynced in its parent.

    A crash right after creating a journal under a new ancestor must not lose
    that ancestor's entry (fix-forward #465 round 2 residual). On Windows the
    directory fsync is a no-op, as for every other publication here.
    """
    missing: list[Path] = []
    current = Path(path)
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        _fsync_dir_posix(directory.parent)


def _windows_create_restricted_directory(path: Path, sddl: str | None) -> None:
    """CreateDirectoryW with an explicit security descriptor (owner and DACL)."""
    if sddl is None:
        raise HostConfigError("registration_journal_acl_failed")
    descriptor = wintypes.LPVOID()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ):
        raise HostConfigError("registration_journal_acl_failed")
    try:
        attributes = _SECURITY_ATTRIBUTES(
            ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False
        )
        if not _kernel32.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            raise HostConfigError("registration_journal_acl_failed")
    finally:
        _kernel32.LocalFree(descriptor)


def _windows_create_private_file(path: Path, sddl: str | None) -> int:
    """Create ``path`` exclusively (CREATE_NEW) with an explicit SD.

    CREATE_ALWAYS ignores lpSecurityAttributes when the file already exists
    and keeps the stale owner and DACL.  A regular non-reparse leftover (a
    staging file after a crash) is removed and creation retried once; any
    other existing entry fails closed.  Returns a CRT file descriptor.
    """
    import msvcrt

    if sddl is None:
        raise HostConfigError("registration_journal_write_failed")
    descriptor = wintypes.LPVOID()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ):
        raise HostConfigError("registration_journal_write_failed")
    try:
        attributes = _SECURITY_ATTRIBUTES(
            ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False
        )
        for attempt in range(2):
            handle = _kernel32.CreateFileW(
                str(path),
                _GENERIC_WRITE,
                0,
                ctypes.byref(attributes),
                _CREATE_NEW,
                _FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if handle != _INVALID_HANDLE_VALUE:
                break
            error = ctypes.get_last_error()
            if (
                error != _WIN_FILE_EXISTS
                or attempt
                or not _is_regular_plain_file(path)
            ):
                raise HostConfigError("registration_journal_write_failed")
            try:
                os.unlink(path)
            except OSError:
                raise HostConfigError(
                    "registration_journal_write_failed"
                ) from None
    finally:
        _kernel32.LocalFree(descriptor)
    try:
        return msvcrt.open_osfhandle(
            handle, os.O_WRONLY | getattr(os, "O_BINARY", 0)
        )
    except OSError:
        _kernel32.CloseHandle(handle)
        raise HostConfigError("registration_journal_write_failed") from None
    except BaseException:
        _kernel32.CloseHandle(handle)
        raise


def _mkdir_restricted(path: Path) -> None:
    _makedirs_durable(path.parent)
    if path.exists():
        if not path.is_dir() or path.is_symlink():
            raise HostConfigError("registration_journal_invalid")
        if os.name == "nt" and not _authority_path_acl_restricted(
            path, directory=True
        ):
            # A folder left by an elevated run (owner Administrators, or an
            # open DACL) is repaired in place with the user as owner, or
            # refused fail-closed.
            if not _repair_authority_directory_acl(path) or not (
                _authority_path_acl_restricted(path, directory=True)
            ):
                raise HostConfigError("registration_journal_acl_failed")
        return
    if os.name != "nt":
        path.mkdir(mode=0o700)
        _fsync_dir_posix(path.parent)
        _fsync_dir_posix(path)
        return
    # Protected DACL: local SYSTEM and the current user only, with the user's
    # SID as explicit owner.
    _windows_create_restricted_directory(
        path, _windows_restricted_sddl(_RESTRICTED_DIRECTORY_SDDL)
    )


def _write_private(path: Path, value: bytes) -> None:
    if os.name == "nt":
        descriptor = _windows_create_private_file(
            path, _windows_restricted_sddl(_RESTRICTED_FILE_SDDL)
        )
    else:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        descriptor = os.open(path, flags, 0o600)
    try:
        offset = 0
        while offset < len(value):
            count = os.write(descriptor, value[offset:])
            if count <= 0:
                raise HostConfigError("registration_journal_write_failed")
            offset += count
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _manifest_path(journal: Path) -> Path:
    return journal / "manifest.json"


def _persist_manifest(journal: Path, manifest: dict[str, object]) -> None:
    # Bytes land under a staging name first. A kill during that write leaves
    # manifest.staging, which is not a manifest and is discarded next time.
    payload = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    published = _manifest_path(journal)
    pending = journal / "manifest.next"
    staging = journal / "manifest.staging"
    _write_private(staging, payload)
    os.replace(staging, pending)
    _fsync_dir_posix(journal)
    os.replace(pending, published)
    _fsync_dir_posix(journal)


def _journal_payload(
    paths: dict[str, Path],
    identities: dict[str, dict[str, object]],
    originals: dict[str, bytes],
    targets: dict[str, bytes],
) -> dict[str, object]:
    roles = tuple(role for role in ("claude", "codex") if role in paths)
    return {
        "schema": _JOURNAL_SCHEMA,
        "status": "prepared",
        "files": {
            role: {
                "path": str(paths[role]),
                "identity": identities[role],
                "original_sha256": _sha256(originals[role]),
                "target_sha256": _sha256(targets[role]),
                "original": base64.b64encode(originals[role]).decode("ascii"),
                "target": base64.b64encode(targets[role]).decode("ascii"),
            }
            for role in roles
        },
    }


def _load_manifest(journal: Path) -> dict[str, object]:
    manifest, _only_next = _load_manifest_publication(journal)
    return manifest


def _is_torn_manifest_fragment(path: Path) -> bool:
    """True when the file is not a finished JSON document."""
    try:
        json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return True
    return False


def _release_unrecorded_journal(journal: Path) -> bool:
    """Drop a journal that never recorded a manifest and report that it is gone.

    A staging file, or a 0-byte or partial manifest.next with no manifest.json,
    is a first-publication fragment: nothing was written to a host file. An
    empty directory is the same (killed after mkdir, or during cleanup after
    the manifest was unlinked). Any other unexpected entry still refuses.
    A complete manifest.next is left for the caller.
    """
    if not journal.exists():
        return False
    if journal.is_symlink() or not journal.is_dir():
        raise HostConfigError("registration_journal_invalid")
    staging = journal / "manifest.staging"
    if staging.is_file() and not staging.is_symlink():
        staging.unlink()
    published = journal / "manifest.json"
    pending = journal / "manifest.next"
    if (
        not published.exists()
        and pending.is_file()
        and not pending.is_symlink()
        and _is_torn_manifest_fragment(pending)
    ):
        pending.unlink()
    entries = list(journal.iterdir())
    allowed = {"manifest.json", "manifest.next"}
    if any(entry.name not in allowed or entry.is_symlink() for entry in entries):
        raise HostConfigError("registration_journal_invalid")
    if not any(entry.name in allowed for entry in entries):
        shutil.rmtree(journal)
        return True
    return False


def _load_manifest_publication(journal: Path) -> tuple[dict[str, object], bool]:
    """Return the manifest and whether only manifest.next was published.

    Publication writes manifest.staging, replaces it onto manifest.next, then
    replaces that onto manifest.json. A crash in the last replace leaves a
    prepared manifest and no host-file writes.
    """
    published = _manifest_path(journal)
    pending = journal / "manifest.next"
    only_next = False
    try:
        if published.exists():
            raw = published.read_bytes()
        elif pending.is_file():
            raw = pending.read_bytes()
            only_next = True
        else:
            raise OSError
        value = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        raise HostConfigError("registration_journal_invalid") from None
    if (
        not isinstance(value, dict)
        or value.get("schema") != _JOURNAL_SCHEMA
        or value.get("status") not in _JOURNAL_STATUSES
        or not isinstance(value.get("files"), dict)
        or set(value["files"]) not in ({"claude", "codex"}, {"claude"})
    ):
        raise HostConfigError("registration_journal_invalid")
    expected_keys = {"schema", "status", "files"}
    if "attempt" in value:
        # The registration attempt that wrote this journal (fix-forward #465
        # round 5, Sol r4 P1-2). Older journals have none.
        if not isinstance(value["attempt"], str) or not _ATTEMPT_RE.fullmatch(value["attempt"]):
            raise HostConfigError("registration_journal_invalid")
        expected_keys.add("attempt")
    if value["status"] in _RESTORE_STATUSES:
        expected_keys.add("recovery_source")
        if "restore_roles" in value or "conflict_roles" in value:
            expected_keys.update({"restore_roles", "conflict_roles"})
        restore_roles, _conflict_roles = _restore_selection(value)
        _decode_recovery_sources(
            value.get("recovery_source"),
            expected_roles=set(restore_roles),
        )
    if set(value) != expected_keys:
        raise HostConfigError("registration_journal_invalid")
    if only_next and value["status"] != "prepared":
        raise HostConfigError("registration_journal_invalid")
    return value, only_next


_ATTEMPT_RE = re.compile(r"[0-9a-f]{32}")
_RESTORE_STATUSES = frozenset({"restoring_original", "restored", "restore_conflict"})
_JOURNAL_STATUSES = frozenset({"prepared", "writing", "committed"}) | _RESTORE_STATUSES


def _restore_selection(manifest: dict[str, object]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Roles a rollback is authorised to restore, and roles it must keep.

    Fix-forward #465 round 2 (Sol P1-2): the decision is persisted with
    restoring_original and replayed as is on recovery, so a file another
    writer changed is never overwritten by a resumed restore. A journal
    without the two lists (written before this change) restores every role,
    as before.
    """
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise HostConfigError("registration_journal_invalid")
    all_roles = tuple(role for role in ("claude", "codex") if role in files)
    if "restore_roles" not in manifest and "conflict_roles" not in manifest:
        return all_roles, ()
    restore = manifest.get("restore_roles")
    conflict = manifest.get("conflict_roles")
    if (
        not isinstance(restore, list)
        or not isinstance(conflict, list)
        or any(role not in all_roles for role in [*restore, *conflict])
        or len(set(restore)) != len(restore)
        or len(set(conflict)) != len(conflict)
        or set(restore) & set(conflict)
    ):
        raise HostConfigError("registration_journal_invalid")
    order = {role: index for index, role in enumerate(all_roles)}
    return (
        tuple(sorted(restore, key=order.__getitem__)),
        tuple(sorted(conflict, key=order.__getitem__)),
    )


def _decode_manifest_file(value: object) -> tuple[Path, dict[str, object], bytes, bytes]:
    if not isinstance(value, dict) or set(value) != {
        "path",
        "identity",
        "original_sha256",
        "target_sha256",
        "original",
        "target",
    }:
        raise HostConfigError("registration_journal_invalid")
    try:
        path = Path(value["path"]).resolve(strict=True)
        original = base64.b64decode(value["original"], validate=True)
        target = base64.b64decode(value["target"], validate=True)
    except (TypeError, ValueError, OSError):
        raise HostConfigError("registration_journal_invalid") from None
    identity = value.get("identity")
    if (
        not isinstance(identity, dict)
        or set(identity) != {"volume_serial", "file_id"}
        or not isinstance(identity.get("volume_serial"), int)
        or not isinstance(identity.get("file_id"), str)
        or value.get("original_sha256") != _sha256(original)
        or value.get("target_sha256") != _sha256(target)
    ):
        raise HostConfigError("registration_journal_invalid")
    return path, identity, original, target


def _encode_recovery_sources(values: dict[str, bytes]) -> dict[str, dict[str, str]]:
    return {
        role: {
            "bytes": base64.b64encode(values[role]).decode("ascii"),
            "sha256": _sha256(values[role]),
        }
        for role in ("claude", "codex")
        if role in values
    }


def _decode_recovery_sources(
    value: object,
    *,
    expected_roles: set[str] | None = None,
) -> dict[str, bytes]:
    if not isinstance(value, dict):
        raise HostConfigError("registration_journal_invalid")
    if expected_roles is None:
        if set(value) not in ({"claude", "codex"}, {"claude"}):
            raise HostConfigError("registration_journal_invalid")
    elif set(value) != expected_roles:
        raise HostConfigError("registration_journal_invalid")
    decoded: dict[str, bytes] = {}
    for role in ("claude", "codex"):
        if role not in value:
            continue
        item = value[role]
        if (
            not isinstance(item, dict)
            or set(item) != {"bytes", "sha256"}
            or not isinstance(item.get("bytes"), str)
            or not isinstance(item.get("sha256"), str)
        ):
            raise HostConfigError("registration_journal_invalid")
        try:
            payload = base64.b64decode(item["bytes"], validate=True)
        except (ValueError, TypeError):
            raise HostConfigError("registration_journal_invalid") from None
        if item["sha256"] != _sha256(payload):
            raise HostConfigError("registration_journal_invalid")
        decoded[role] = payload
    return decoded


def _open_both(paths: dict[str, Path]) -> dict[str, _WinFile | _PosixFile]:
    opened: dict[str, _WinFile | _PosixFile] = {}
    roles = sorted(paths, key=lambda role: os.path.normcase(str(paths[role].resolve())))
    opener = _WinFile if os.name == "nt" else _PosixFile
    try:
        for role in roles:
            opened[role] = opener(paths[role])
        return opened
    except Exception:
        for handle in opened.values():
            handle.close()
        raise HostConfigError("registration_config_busy") from None


def _close_all(handles: dict[str, _WinFile | _PosixFile]) -> None:
    for handle in handles.values():
        handle.close()


def _cleanup_journal(journal: Path) -> None:
    if journal.exists():
        shutil.rmtree(journal)


def _matches_in_place_overwrite(
    current: bytes,
    desired: bytes,
    source: bytes,
) -> bool:
    shared = min(len(desired), len(source))
    if len(current) == len(source):
        prefix = 0
        while prefix < shared and current[prefix] == desired[prefix]:
            prefix += 1
        suffix_start = len(source)
        while suffix_start > 0 and current[suffix_start - 1] == source[suffix_start - 1]:
            suffix_start -= 1
        return suffix_start <= prefix
    return (
        len(desired) > len(source)
        and len(source) < len(current) <= len(desired)
        and current == desired[: len(current)]
    )


def _is_own_write(current: bytes, original: bytes, target: bytes) -> bool:
    return _matches_in_place_overwrite(current, target, original)


def _is_restore_progress(current: bytes, original: bytes, source: bytes) -> bool:
    # write() copies the original and only then truncates. A finished restore
    # whose original is shorter than the torn source is not an in-place overlay
    # of that longer file, but recovery did write those exact bytes.
    if current == original:
        return True
    return _matches_in_place_overwrite(current, original, source)


def _classify(current: bytes, original: bytes, target: bytes) -> str:
    if current == original:
        return "original"
    if current == target:
        return "target"
    if _is_own_write(current, original, target):
        return "own_torn"
    return "external"


def _recover_if_needed(
    claude_path: Path,
    codex_path: Path | None,
    journal: Path,
    *,
    fault_injector: _FaultInjector | None = None,
    release_attempt: str | None = None,
) -> None:
    """Recover or release a host-config journal left by an earlier run.

    ``release_attempt`` (fix-forward #465 rounds 4-5, Sol r3 P1-2 and r4
    P1-1/P1-2): a terminal restore_conflict journal written by exactly this
    registration attempt is released without writes. The installer passes it
    only after the explicit action on that attempt's preserved registration
    (entry removed, or the previous or desired spec put back) and after
    checking that every other client holds what that attempt's own rollback
    left there. A journal of another attempt, or with none, is never released
    this way.
    """
    if _release_unrecorded_journal(journal):
        return
    if not journal.exists():
        return
    manifest, only_next = _load_manifest_publication(journal)
    files = manifest["files"]
    roles = tuple(role for role in ("claude", "codex") if role in files)
    if "codex" in roles and codex_path is None:
        raise HostConfigError("registration_recovery_conflict")
    decoded = {
        role: _decode_manifest_file(files[role]) for role in roles
    }
    if manifest["status"] in {"restored", "restore_conflict"} and os.name != "nt":
        # A terminal journal releases by bytes, without the recorded inode
        # (round 3). A recorded path now swapped for a symlink would release
        # it through the link's target: refuse (fix-forward #465 round 4, P3).
        for role in roles:
            if Path(files[role]["path"]).is_symlink():
                raise HostConfigError("registration_recovery_conflict")
    expected_paths = {
        "claude": claude_path.resolve(strict=True),
    }
    if "codex" in roles:
        assert codex_path is not None
        expected_paths["codex"] = codex_path.resolve(strict=True)
    if any(decoded[role][0] != expected_paths[role] for role in decoded):
        raise HostConfigError("registration_recovery_conflict")
    handles = _open_both(expected_paths)
    try:
        # The recorded inode is required only for files recovery may still
        # write (fix-forward #465 round 3, Sol P1-2). In a terminal restore
        # state nothing is written: a file the user put back as the original
        # through an atomic replace (a new inode) releases the journal.
        if manifest["status"] in {"restored", "restore_conflict"}:
            must_match: tuple[str, ...] = ()
        elif manifest["status"] == "restoring_original":
            must_match = _restore_selection(manifest)[0]
        else:
            must_match = tuple(decoded)
        if any(handles[role].identity() != decoded[role][1] for role in must_match):
            raise HostConfigError("registration_recovery_conflict")
        currents = {role: handles[role].read() for role in decoded}
        if only_next:
            # First publication never reaches a host write. Discard only when
            # all recorded files are still the recorded originals; anything else is replayed.
            if all(currents[role] == decoded[role][2] for role in decoded):
                _cleanup_journal(journal)
                return
            _persist_manifest(journal, manifest)
        status = manifest["status"]
        if status == "committed":
            if any(currents[role] != decoded[role][3] for role in decoded):
                raise HostConfigError("registration_recovery_conflict")
            _cleanup_journal(journal)
            return
        if status in _RESTORE_STATUSES:
            restore_roles, conflict_roles = _restore_selection(manifest)
            sources = _decode_recovery_sources(
                manifest["recovery_source"],
                expected_roles=set(restore_roles),
            )
            # A kept role is never written. It may be released only once it
            # is exactly the original again; anything else stays a conflict
            # with the journal kept (Sol P1-1/P1-2).
            if (
                status == "restore_conflict"
                and release_attempt is not None
                and manifest.get("attempt") == release_attempt
            ):
                # Terminal: nothing of ours is pending, nothing is written.
                _cleanup_journal(journal)
                return
            if any(currents[role] != decoded[role][2] for role in conflict_roles):
                raise HostConfigError("registration_recovery_conflict")
            if status in {"restored", "restore_conflict"}:
                if any(currents[role] != decoded[role][2] for role in restore_roles):
                    raise HostConfigError("registration_recovery_conflict")
                _cleanup_journal(journal)
                return
            if any(
                not _is_restore_progress(
                    currents[role], decoded[role][2], sources[role]
                )
                for role in restore_roles
            ):
                raise HostConfigError("registration_recovery_conflict")
        else:
            classes = {
                role: _classify(currents[role], decoded[role][2], decoded[role][3])
                for role in decoded
            }
            if "external" in classes.values():
                raise HostConfigError("registration_recovery_conflict")
            if all(value == "target" for value in classes.values()):
                _cleanup_journal(journal)
                return
            # No file is external here (refused above): every role is the
            # original, our target or a torn prefix of it, all ours to restore.
            restore_roles = roles
            manifest["status"] = "restoring_original"
            manifest["restore_roles"] = list(restore_roles)
            manifest["conflict_roles"] = []
            manifest["recovery_source"] = _encode_recovery_sources(
                {role: currents[role] for role in restore_roles}
            )
            _persist_manifest(journal, manifest)
            if fault_injector is not None:
                fault_injector("after_recovery_prepare")
        for role in restore_roles:
            handles[role].write(decoded[role][2])
            if fault_injector is not None:
                fault_injector(f"after_recovery_write_{role}")
        if any(handles[role].read() != decoded[role][2] for role in restore_roles):
            raise HostConfigError("registration_recovery_restore_failed")
        manifest["status"] = "restored"
        _persist_manifest(journal, manifest)
        _cleanup_journal(journal)
    finally:
        _close_all(handles)


def restore_conflict_state(
    journal: Path,
) -> tuple[str | None, tuple[str, ...], tuple[str, ...]] | None:
    """(attempt, restored roles, kept roles) of a terminal restore_conflict journal.

    None for any other state. Such a journal writes nothing on recovery, so its
    host files hold no torn write of ours and a provider may parse them
    (fix-forward #465 rounds 4-5).
    """
    if not journal.exists():
        return None
    try:
        manifest, only_next = _load_manifest_publication(journal)
        if only_next or manifest["status"] != "restore_conflict":
            return None
        restored, kept = _restore_selection(manifest)
    except HostConfigError:
        return None
    attempt = manifest.get("attempt")
    return (attempt if isinstance(attempt, str) else None), restored, kept


def apply_host_timeouts(
    claude_path: Path,
    codex_path: Path | None = None,
    *,
    journal_root: Path | None = None,
    fault_injector: _FaultInjector | None = None,
    server_name: str = "dayz-mcp",
    attempt: str | None = None,
) -> dict[str, str]:
    if attempt is not None and (not isinstance(attempt, str) or not _ATTEMPT_RE.fullmatch(attempt)):
        raise HostConfigError("registration_journal_invalid")
    claude_path = Path(claude_path).resolve(strict=True)
    resolved_codex: Path | None = None
    if codex_path is not None:
        resolved_codex = Path(codex_path).resolve(strict=True)
        if claude_path == resolved_codex:
            raise HostConfigError("registration_config_paths_conflict")
    journal = Path(journal_root) if journal_root is not None else _default_journal_root()
    _recover_if_needed(
        claude_path,
        resolved_codex,
        journal,
        fault_injector=fault_injector,
    )

    roles = ("claude", "codex") if resolved_codex is not None else ("claude",)
    paths: dict[str, Path] = {"claude": claude_path}
    if resolved_codex is not None:
        paths["codex"] = resolved_codex

    try:
        originals = {role: paths[role].read_bytes() for role in roles}
    except OSError:
        raise HostConfigError("registration_config_busy") from None
    try:
        targets = {
            "claude": build_claude_target(originals["claude"], server_name),
        }
        if "codex" in originals:
            targets["codex"] = build_codex_target(originals["codex"], server_name)
    except HostConfigError:
        raise
    except OSError:
        raise HostConfigError("registration_config_read_failed") from None

    handles = _open_both(paths)
    journal_started = False
    journal_prepared = False
    # Roles this transaction has written. On POSIX flock is advisory, so a
    # writer that ignores it can edit the same inode at any point: before each
    # write and again before committed, every file must still be the inode we
    # opened and hold the bytes we expect (fix-forward #465).
    touched: set[str] = set()
    # The role whose write() raised, if any: only that attempt can have left a
    # torn prefix of our target (fix-forward #465 round 3, Sol P1-1).
    failed_write: str | None = None

    def expected(role: str) -> bytes:
        return targets[role] if role in touched else originals[role]

    def verify_owned() -> None:
        if os.name != "nt":
            for role in roles:
                handle = handles[role]
                assert isinstance(handle, _PosixFile)
                handle.verify_path_identity()
        if any(handles[role].read() != expected(role) for role in roles):
            raise HostConfigError("registration_config_concurrent_edit")

    try:
        if any(handles[role].read() != originals[role] for role in paths):
            raise HostConfigError("registration_config_drift")
        identities = {role: handles[role].identity() for role in paths}
        _mkdir_restricted(journal)
        journal_started = True
        manifest = _journal_payload(paths, identities, originals, targets)
        if attempt is not None:
            manifest["attempt"] = attempt
        _persist_manifest(journal, manifest)
        journal_prepared = True
        if fault_injector is not None:
            fault_injector("after_prepare")
        manifest["status"] = "writing"
        _persist_manifest(journal, manifest)
        for role in roles:
            verify_owned()
            touched.add(role)
            failed_write = role
            handles[role].write(targets[role])
            failed_write = None
            if fault_injector is not None:
                fault_injector(f"after_write_{role}")
        if any(handles[role].read() != targets[role] for role in paths):
            raise HostConfigError("registration_config_verify_failed")
        build_claude_target(handles["claude"].read(), server_name)
        if "codex" in handles:
            build_codex_target(handles["codex"].read(), server_name)
        verify_owned()
        manifest["status"] = "committed"
        _persist_manifest(journal, manifest)
        if fault_injector is not None:
            fault_injector("after_commit")
        _cleanup_journal(journal)
        return {"status": "committed"}
    except HostConfigCrash:
        raise
    except Exception:
        if journal_prepared:
            conflict_roles: list[str] = []
            try:
                # Decide per file before any write, and persist the decision
                # (fix-forward #465 round 2):
                # - not written by us: not ours, left as it is;
                # - written, still the original: nothing to undo;
                # - written, holding our target or a torn prefix of it (a
                #   short write followed by EIO): ours, restored;
                # - written, path unlinked or now another inode: none of our
                #   bytes are reachable at the path, nothing to restore;
                # - written, same inode, anything else (another writer's
                #   edit): kept as it is, and the journal stays as
                #   restore_conflict instead of claiming restored.
                currents = {role: handles[role].read() for role in paths}
                restore_roles: list[str] = []
                for role in roles:
                    if role not in touched or currents[role] == originals[role]:
                        continue
                    if os.name != "nt":
                        handle = handles[role]
                        assert isinstance(handle, _PosixFile)
                        try:
                            handle.verify_path_identity()
                        except HostConfigError:
                            # The path was unlinked or now names another
                            # inode: none of our bytes are reachable there,
                            # and what is there is another writer's.
                            continue
                    if currents[role] == targets[role] or (
                        role == failed_write
                        and _is_own_write(currents[role], originals[role], targets[role])
                    ):
                        restore_roles.append(role)
                    else:
                        conflict_roles.append(role)
                manifest["status"] = "restoring_original"
                manifest["restore_roles"] = restore_roles
                manifest["conflict_roles"] = conflict_roles
                manifest["recovery_source"] = _encode_recovery_sources(
                    {role: currents[role] for role in restore_roles}
                )
                _persist_manifest(journal, manifest)
                for role in restore_roles:
                    handles[role].write(originals[role])
                    if handles[role].read() != originals[role]:
                        raise HostConfigError("registration_config_rollback_failed")
                if conflict_roles:
                    manifest["status"] = "restore_conflict"
                    _persist_manifest(journal, manifest)
                else:
                    manifest["status"] = "restored"
                    _persist_manifest(journal, manifest)
                    _cleanup_journal(journal)
            except HostConfigCrash:
                raise
            except Exception:
                raise HostConfigError("registration_config_rollback_failed") from None
            if conflict_roles:
                raise HostConfigError("registration_config_rollback_conflict") from None
        elif journal_started:
            try:
                _cleanup_journal(journal)
            except Exception:
                raise HostConfigError("registration_journal_cleanup_failed") from None
        raise HostConfigError("registration_config_transaction_failed") from None
    finally:
        _close_all(handles)
