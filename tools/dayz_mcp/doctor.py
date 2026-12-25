from __future__ import annotations

import argparse
import hashlib
import json
import locale
import math
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from dayz_mcp import accredited_daemon_transport as transport
from dayz_mcp import daemon_policy, host_config, orphan_guard
from dayz_mcp import pinned_keyfile
from dayz_mcp.daemon_policy import AccreditedDaemonPolicy
from dayz_mcp.instance_context import (
    command_instance_selector,
    current_instance_token,
    host_config_code,
)
from dayz_mcp.knowledge_pack import (
    default_manifest_path,
    install_command,
    resolve_pack_dir,
    target_game_build,
)
from dayz_mcp.install_layout import installed_venv_root
from dayz_mcp.native_process_guard import NativeProcessGuard
from dayz_mcp.process_lifecycle import (
    PREPRUNE_BACKUP_SLOTS,
    ProcessRecord,
    RunManifestStore,
    preprune_backup_paths,
    preprune_compaction_sources,
    read_preprune_backup,
)
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    LifecycleRecoveryFaultStore,
    RuntimePaths,
)
from dayz_mcp.session_coordination import SESSION_TTL_S


_RETAIL_NAMES = list(orphan_guard.RETAIL_PROCESS_NAMES)
_MANAGED_NAMES = ["DayZDiag_x64.exe", "DayZServer_x64.exe"]
_BLIND_KILL = re.compile(r"\bStop-Process\b|\btaskkill(?:\.exe)?\b|\.Kill\s*\(", re.I)
_VALUE_OPTIONS = frozenset(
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
_BOOLEAN_OPTIONS = frozenset(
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
_DAEMON_VALUE_OPTIONS = frozenset(
    {
        "-m",
        "--port",
        "--keyfile",
        "--expected-game-version",
        "--idle-timeout",
        "--exec-allowlist",
        "--exec-audit-path",
        "--instance",
        "--game-path",
    }
)
_DAEMON_BOOLEAN_OPTIONS = frozenset(
    {"--require-version", "--enable-exec-enforce", "--daemon"}
)
_CREDENTIAL_RECOVERY_TTL_S = 300.0
_CREDENTIAL_RECOVERY_COUNT_MAX = 2_147_483_647
_CONFIG_PROBE_FAILED_MESSAGE = (
    "The CLI probe failed; this does not prove the registration is invalid. "
    "Read the platform config file directly before changing anything; "
    "do not re-register."
)
_CONFIG_PROBE_FAILED_REMEDY = (
    "Make the client CLI run again: run its mcp get command by hand to see why "
    "it failed, repair the CLI, then run the doctor again."
)
_DAEMON_STATUS_UNREADABLE_REMEDY = (
    "Start or restart the dayz-mcp daemon (end any old process; the next MCP "
    "client call starts a new one) and run the doctor again."
)
# The step a diagnostic_failure stopped at (fb-20260823-144715-88c2, part 3).
# A bare diagnostic_failure next to fail=0/warn=0 read as healthy and named
# nothing to fix. Each name is one real step of main, execute or _diagnose.
DIAGNOSTIC_CHECKS = frozenset(
    {
        "daemon_policy",
        "sources",
        "registrations",
        "daemon_authority",
        "client_start",
        "listeners",
        "daemon_status",
        "processes",
        "runs",
        "manifest_backup_retention",
        "manifest_backup_quarantine",
        "launchers",
        "native_bundle",
        "python_launcher",
        "knowledge_pack",
        "halves",
        "summary",
    }
)
_SETUP_COMMAND = "dayz-mcp setup --json"


def _setup_remedy() -> str:
    return _SETUP_COMMAND + command_instance_selector(current_instance_token())


def _config_embedded_remedy(platform: str, registration: _Registration) -> str:
    setup = _setup_remedy()
    if not (registration.embedded or registration.daemon):
        return (
            f"The {platform} dayz-mcp registration has no --client "
            f"entry or embeds the server. Run {setup} to rewrite it for {platform}."
        )
    from dayz_mcp.instance_context import registration_name

    server_name = registration_name(current_instance_token())
    remove = (
        f"claude mcp remove -s user {server_name}"
        if platform == "claude"
        else f"codex mcp remove {server_name}"
    )
    return (
        f"The {platform} dayz-mcp registration embeds the server. Remove it "
        f"first with {remove}; setup does not drop those options on its own. "
        f"Then run {setup} to rewrite it for {platform}."
    )


CommandSource = Callable[[], tuple[int, str]]
ListenerSource = Callable[[int], int | None]
ProcessArgvSource = Callable[[int], list[str] | None]
DaemonStatusSource = Callable[[int, str], dict[str, object]]
ProcessSnapshotSource = Callable[[list[str]], dict[str, object]]
ProcessIdentitySource = Callable[[int], dict[str, object]]
ClientProvenanceSource = Callable[[], None]


@dataclass(frozen=True)
class DoctorSources:
    claude_config: CommandSource | None
    codex_config: CommandSource | None
    listener_pid: ListenerSource
    process_argv: ProcessArgvSource
    daemon_status: DaemonStatusSource
    process_snapshot: ProcessSnapshotSource
    process_identity: ProcessIdentitySource
    runtime_paths: RuntimePaths
    scan_roots: tuple[Path, ...]
    expected_command: str
    knowledge_pack_dir: Path | None = None
    knowledge_pack_manifest_path: Path | None = None
    # Approved native launcher whose closure-manifest externals are checked against the
    # disk. None (the default for injected sources) skips the check entirely, so a
    # synthetic diagnosis never opens the host's real registry.
    native_launcher_id: str | None = None
    # Installed copy without a compiled launcher registry: verifies the Python
    # launcher bundle the way the tool does. None (injected sources, or a host
    # with a compiled launcher) skips the check.
    python_launcher_ready: Callable[[], bool] | None = None
    installed: bool = False
    item_root: Path | None = None
    wheel_version_path: Path | None = None
    codex_expected: bool = True
    claude_expected: bool = True
    # The policy document the renewal diagnosis must compare, when the operator
    # names one (doctor's --policy). None keeps the argument > env > host
    # default chain renewal.classify() uses.
    renewal_policy_path: Path | None = None
    # The client's own start rule (host_config.resolve_daemon_provenance). None
    # (the default for injected sources) skips the check, so a synthetic
    # diagnosis never reads the host's real configuration.
    client_provenance: ClientProvenanceSource | None = None


@dataclass(frozen=True)
class _DaemonPolicy:
    expected_game_version: str | None
    require_version: bool
    idle_timeout: float
    enable_exec_enforce: bool
    exec_allowlist: str | None
    exec_audit_path: str | None = None
    auto_spawn_daemon: bool = True
    instance_token: str | None = None
    game_path: str | None = None


@dataclass(frozen=True)
class _Registration:
    client: bool
    daemon: bool
    embedded: bool
    platform: str | None
    port: int
    keyfile: str
    policy: _DaemonPolicy


class _ConfigProbeFailed(ValueError):
    pass


class _DaemonStatusError(RuntimeError):
    _CODES = frozenset(
        {"daemon_credential_desynchronized", "status_unavailable"}
    )

    def __init__(self, code: str) -> None:
        if code not in self._CODES:
            raise ValueError("invalid_daemon_status_error")
        self.code = code
        super().__init__(code)


def _decode_console_bytes(raw: bytes) -> str:
    encoding = locale.getpreferredencoding(False) or "utf-8"
    return raw.decode(encoding, errors="replace")


def _run_command(argv: list[str]) -> tuple[int, str]:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return result.returncode, _decode_console_bytes(result.stdout or b"")


def _listener_pid_from_netstat_bytes(port: int) -> int | None:
    if os.name != "nt":
        return None
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    text = _decode_console_bytes(result.stdout or b"")
    local_endpoint = "127.0.0.1:" + str(int(port))
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[3] != "LISTENING":
            continue
        if parts[1] != local_endpoint:
            continue
        try:
            return int(parts[-1])
        except ValueError:
            continue
    return None


def _listener_pid_resilient(port: int) -> int | None:
    try:
        return orphan_guard.listener_pid_for_port(port)
    except UnicodeError:
        return _listener_pid_from_netstat_bytes(port)


def _read_daemon_status(
    policy: AccreditedDaemonPolicy,
) -> dict[str, object]:
    if type(policy) is not AccreditedDaemonPolicy:
        raise ValueError("invalid_daemon_policy")
    policy.revalidate()
    key = pinned_keyfile.read_pinned_keyfile(policy.keyfile)
    policy.revalidate()
    status, body = transport.verified_daemon_http_request(
        host=policy.host,
        port=policy.port,
        key=key,
        method="GET",
        path="/status",
        query={},
        body=None,
        headers={},
        deadline=time.monotonic() + 3.0,
        expected_executable=policy.native_executable,
        expected_argv=list(policy.argv),
        expected_cwd=policy.cwd,
        max_response_bytes=transport.MAX_AUTHENTICATED_RESPONSE_BYTES,
    )
    if status == 401:
        raise _DaemonStatusError("daemon_credential_desynchronized")
    if status != 200:
        raise _DaemonStatusError("status_unavailable")
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("invalid_status")
    return payload


def default_sources(
    policy: AccreditedDaemonPolicy | None,
    *,
    item: str | Path | None = None,
    renewal_policy_path: str | Path | None = None,
) -> DoctorSources:
    if policy is not None and type(policy) is not AccreditedDaemonPolicy:
        raise ValueError("invalid_daemon_policy")
    guard = NativeProcessGuard()
    from dayz_mcp.instance_context import (
        current_instance_token,
        registration_name,
    )

    selected_name = registration_name(current_instance_token())
    runtime_paths = RuntimePaths.for_token(current_instance_token())
    runtime_root = getattr(runtime_paths, "root", None)
    authority_clients: set[str] | None = None
    if isinstance(runtime_root, Path):
        try:
            authority_record = host_config.read_daemon_authority(
                selected_name,
                authority_dir=runtime_root / "daemon-authority",
            )
        except host_config.HostConfigError:
            authority_record = None
        if authority_record is not None:
            authority_clients = {str(client) for client in authority_record["clients"]}
    knowledge_pack_dir = resolve_pack_dir()
    installed = installed_venv_root(__file__) is not None

    def daemon_status(port: int, keyfile: str) -> dict[str, object]:
        if policy is None:
            raise _DaemonStatusError("status_unavailable")
        policy.revalidate()
        if port != policy.port or not _same_path(keyfile, policy.keyfile):
            raise ValueError("daemon_policy_drift")
        return _read_daemon_status(policy)

    claude_config: CommandSource | None
    codex_config: CommandSource | None
    codex_expected = True
    try:
        codex_file_exists = os.path.lexists(Path.home() / ".codex" / "config.toml")
    except RuntimeError:
        codex_file_exists = False
    item_root: Path | None = None
    wheel_version_path: Path | None = None
    python_launcher_ready: Callable[[], bool] | None = None
    if installed:
        import install_mcp

        from dayz_mcp import setup_cmd

        wheel_version_path = setup_cmd._wheel_version_path()
        item_root = Path(item) if item is not None else setup_cmd.workshop_item_root()
        from dayz_mcp import launcher_registry

        if launcher_registry.python_launcher_selected():
            python_launcher_ready = lambda: bool(setup_cmd._launcher_bundle_ready())
        manifest_payload: object = None
        try:
            manifest_payload = json.loads(
                install_mcp.installer_cli_manifest_path().read_text(encoding="utf-8")
            )
        except (
            install_mcp.InstallerContractError,
            OSError,
            UnicodeError,
            ValueError,
            KeyError,
            TypeError,
        ):
            manifest_payload = None

        def pinned_path(role: str, expected_name: str) -> str | None:
            try:
                entries = manifest_payload["entries"]  # type: ignore[index]
                value = entries[role]["path"]  # type: ignore[index]
            except (KeyError, TypeError):
                return None
            if not isinstance(value, str) or not os.path.isabs(value):
                return None
            candidate = Path(value)
            if candidate.name.casefold() != expected_name:
                return None
            try:
                if not candidate.is_file():
                    return None
            except OSError:
                return None
            return value

        claude_path = pinned_path("CLAUDE", "claude.exe")
        codex_path = pinned_path("CODEX", "codex.exe")
        codex_explicitly_absent = (
            isinstance(manifest_payload, dict)
            and isinstance(manifest_payload.get("entries"), dict)
            and "CODEX" in manifest_payload["entries"]
            and manifest_payload["entries"]["CODEX"] is None
        )
        # A codex CLI on PATH after a Claude-only pin is a discrepancy, the
        # same criterion --register applies (fix-forward #464): Codex stays
        # expected and the missing pin is reported as CLI_NOT_PINNED.
        codex_on_path = (
            shutil.which("codex.cmd") is not None or shutil.which("codex") is not None
        )
        codex_expected = not (
            codex_explicitly_absent and not codex_file_exists and not codex_on_path
        )
        if claude_path is None:
            claude_config = None
        else:
            claude_config = lambda claude_path=claude_path: _run_command(
                [claude_path, "mcp", "get", selected_name]
            )
        if codex_path is None:
            codex_config = None
        else:
            codex_config = lambda codex_path=codex_path: _run_command(
                [codex_path, "mcp", "get", selected_name, "--json"]
            )
    else:
        claude_config = lambda: _run_command(["claude", "mcp", "get", selected_name])
        codex_cli = shutil.which("codex.cmd") or shutil.which("codex")
        if codex_cli is None and not codex_file_exists:
            codex_config = None
            codex_expected = False
        else:
            codex = codex_cli or "codex.cmd"
            codex_config = lambda codex=codex: _run_command(
                [codex, "mcp", "get", selected_name, "--json"]
            )

    claude_expected = True
    if authority_clients is not None:
        claude_expected = "claude" in authority_clients
        codex_expected = "codex" in authority_clients
        if not claude_expected:
            claude_config = None
        if not codex_expected:
            codex_config = None
    if not installed and codex_config is None:
        codex_expected = False

    authority_dir = (
        runtime_root / "daemon-authority" if isinstance(runtime_root, Path) else None
    )

    def client_provenance() -> None:
        host_config.resolve_daemon_provenance(
            server_name=selected_name, authority_dir=authority_dir
        )

    sources = DoctorSources(
        claude_config=claude_config,
        codex_config=codex_config,
        listener_pid=_listener_pid_resilient,
        process_argv=orphan_guard.command_argv_of,
        daemon_status=daemon_status,
        process_snapshot=orphan_guard.snapshot_processes_by_name,
        process_identity=guard.snapshot,
        runtime_paths=runtime_paths,
        scan_roots=() if installed else (Path(__file__).resolve().parents[3],),
        expected_command=sys.executable,
        knowledge_pack_dir=knowledge_pack_dir,
        knowledge_pack_manifest_path=default_manifest_path(knowledge_pack_dir),
        native_launcher_id=None if installed else "dayz-test-v1",
        python_launcher_ready=python_launcher_ready,
        installed=installed,
        item_root=item_root,
        wheel_version_path=wheel_version_path,
        codex_expected=codex_expected,
        claude_expected=claude_expected,
        client_provenance=client_provenance,
    )
    # Not passed as None: the field's default is what "the operator named no
    # document" means, and an explicit None would read as a value (1213 r5).
    if renewal_policy_path is None:
        return sources
    return replace(sources, renewal_policy_path=Path(renewal_policy_path))


def _strip_outer_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _parse_exact_argv_options(
    args: list[str],
    *,
    value_options: frozenset[str] = _VALUE_OPTIONS,
    boolean_options: frozenset[str] = _BOOLEAN_OPTIONS,
) -> dict[str, str | None]:
    parsed: dict[str, str | None] = {}
    index = 0
    while index < len(args):
        option = args[index]
        if (
            not isinstance(option, str)
            or "=" in option
            or option not in value_options | boolean_options
            or option in parsed
        ):
            raise ValueError("config_unreadable")
        if option in boolean_options:
            parsed[option] = None
            index += 1
            continue
        value_index = index + 1
        if value_index >= len(args):
            raise ValueError("config_unreadable")
        value = args[value_index]
        if not isinstance(value, str) or not value or value.startswith("-"):
            raise ValueError("config_unreadable")
        parsed[option] = _strip_outer_quotes(value)
        index += 2
    return parsed


def _parse_exact_text_options(text: str) -> dict[str, str | None]:
    matches = list(re.finditer(r"(?<!\S)(-{1,2}\S+)", text))
    if not matches or text[: matches[0].start()].strip():
        raise ValueError("config_unreadable")
    parsed: dict[str, str | None] = {}
    allowed = _VALUE_OPTIONS | _BOOLEAN_OPTIONS
    for index, match in enumerate(matches):
        option = match.group(1)
        if "=" in option or option not in allowed or option in parsed:
            raise ValueError("config_unreadable")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        trailing = text[match.end() : end].strip()
        if option in _BOOLEAN_OPTIONS:
            if trailing:
                raise ValueError("config_unreadable")
            parsed[option] = None
        else:
            if not trailing:
                raise ValueError("config_unreadable")
            parsed[option] = _strip_outer_quotes(trailing)
    return parsed


def _text_fields(text: str, name: str) -> list[str]:
    pattern = re.compile(
        r"^\s*" + re.escape(name) + r":\s*(.*?)\s*$", re.MULTILINE | re.IGNORECASE
    )
    return [match.group(1).strip() for match in pattern.finditer(text)]


def _same_path(first: str, second: str) -> bool:
    return os.path.normcase(os.path.normpath(first)) == os.path.normcase(
        os.path.normpath(second)
    )


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("config_unreadable")
        result[key] = value
    return result


def _policy_from_options(options: dict[str, str | None]) -> _DaemonPolicy:
    raw_idle_timeout = options.get("--idle-timeout", "1800.0")
    try:
        idle_timeout = float(raw_idle_timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("config_unreadable") from exc
    if not math.isfinite(idle_timeout):
        raise ValueError("config_unreadable")
    allowlist = options.get("--exec-allowlist")
    if allowlist is not None:
        allowlist = os.path.normcase(os.path.normpath(allowlist))
    audit_path = options.get("--exec-audit-path")
    if audit_path is not None:
        audit_path = os.path.normcase(os.path.normpath(audit_path))
    return _DaemonPolicy(
        expected_game_version=options.get("--expected-game-version"),
        require_version="--require-version" in options,
        idle_timeout=idle_timeout,
        enable_exec_enforce="--enable-exec-enforce" in options,
        exec_allowlist=allowlist,
        exec_audit_path=audit_path,
        auto_spawn_daemon="--no-daemon-autospawn" not in options,
        instance_token=options.get("--instance"),
        game_path=options.get("--game-path"),
    )


def _parse_registration(
    platform: str, result: tuple[int, str], expected_command: str
) -> _Registration:
    returncode, output = result
    if returncode != 0:
        raise _ConfigProbeFailed("config_probe_failed")
    if not isinstance(output, str):
        raise ValueError("config_unreadable")
    if platform == "claude":
        types = _text_fields(output, "Type")
        commands = _text_fields(output, "Command")
        arguments = _text_fields(output, "Args")
        if (
            types != ["stdio"]
            or len(commands) != 1
            or not _same_path(commands[0], expected_command)
            or len(arguments) != 1
        ):
            raise ValueError("config_unreadable")
        options = _parse_exact_text_options(arguments[0])
        if options.get("-m") != "dayz_mcp":
            raise ValueError("config_unreadable")
        raw_port = options.get("--port")
        keyfile = options.get("--keyfile")
        platform_arg = options.get("--client-platform")
        client = "--client" in options
        daemon = "--daemon" in options
        embedded = "--embedded" in options
    else:
        payload = json.loads(output, object_pairs_hook=_unique_json_object)
        transport = payload.get("transport") if isinstance(payload, dict) else None
        args = transport.get("args") if isinstance(transport, dict) else None
        if (
            not isinstance(transport, dict)
            or transport.get("type") != "stdio"
            or not isinstance(transport.get("command"), str)
            or not _same_path(str(transport.get("command")), expected_command)
            or not isinstance(args, list)
            or any(not isinstance(item, str) for item in args)
        ):
            raise ValueError("config_unreadable")
        options = _parse_exact_argv_options(args)
        if options.get("-m") != "dayz_mcp":
            raise ValueError("config_unreadable")
        raw_port = options.get("--port")
        keyfile = options.get("--keyfile")
        platform_arg = options.get("--client-platform")
        client = "--client" in options
        daemon = "--daemon" in options
        embedded = "--embedded" in options
    try:
        port = int(raw_port) if raw_port is not None else 0
    except (TypeError, ValueError) as exc:
        raise ValueError("config_unreadable") from exc
    if not (1 <= port <= 65535) or not isinstance(keyfile, str) or not keyfile:
        raise ValueError("config_unreadable")
    return _Registration(
        client,
        daemon,
        embedded,
        platform_arg,
        port,
        keyfile,
        _policy_from_options(options),
    )


def _finding(code: str, *, severity: str = "FAIL", **details: object) -> dict[str, object]:
    return {"code": code, "severity": severity, **details}


def check_native_bundle_externals(
    entries: list[dict],
    *,
    stat: Callable[[str], tuple[int, str] | None],
    approved_sha256: str | None = None,
    renewable: bool | None = None,
    reasons: tuple[str, ...] = (),
    next_step: str | None = None,
) -> list[dict[str, object]]:
    externals = [item for item in entries if item.get("kind") == "external"]
    drifted: list[str] = []
    for entry in externals:
        path = str(entry["path"])
        observed = stat(path)
        if observed is None:
            drifted.append(path)
            continue
        size, sha256_hex = observed
        if size != entry["size"] or sha256_hex.lower() != str(entry["sha256"]).lower():
            drifted.append(path)
    if not drifted:
        return [
            _finding(
                "NATIVE_BUNDLE_EXTERNALS_OK",
                severity="INFO",
                checked=len(externals),
            )
        ]
    # The drift is in a launcher the registry holds, so its entry is replaced in place: after
    # an earlier replace, `rollback-last` restores an older dayz-test-v1 entry and
    # `install-dayz-test-v1` refuses it (inbox c9aa). The CAS of `replace-dayz-test-v1` is the
    # sha256 of tools/approved-launchers.json as it is now; the PE hash is never it. Both
    # commands run from tools/, as the checker's Recovery and README-mcp.md say.
    sha_token = approved_sha256 or "<sha256 of the current tools/approved-launchers.json>"
    remediation = (
        "From tools/, renew the native bundle: "
        "python build_native_launcher.py --offline --verify-reproducible, then "
        "python -m dayz_mcp.launcher_registry_update replace-dayz-test-v1 "
        f"--expected-sha256 {sha_token}."
    )
    return [
        _finding(
            "NATIVE_BUNDLE_EXTERNAL_DRIFT",
            severity="FAIL",
            drifted=drifted,
            renewable=renewable,
            renewal_reasons=list(reasons),
            remediation=remediation,
            **({"next_step": next_step} if next_step else {}),
        )
    ]


def _stat_external_file(path: str) -> tuple[int, str] | None:
    target = Path(path)
    try:
        if not target.is_file():
            return None
        data = target.read_bytes()
    except OSError:
        return None
    return len(data), hashlib.sha256(data).hexdigest()


def _renewal_diagnosis(
    root: Path, *, policy_path: str | Path | None = None
) -> dict[str, object]:
    """Advisory, read-only: could the daemon renew this bundle?

    Not a promise. Doctor runs in whatever process it was started in and does
    not see the daemon's live runs or the caller's lease, so ``renewable`` here
    means "no reason found in the closure itself". It never builds or writes.
    ``policy_path`` is the document to compare, when the operator named one.
    """
    def _cli_argument(value: object) -> str:
        # The command is printed for copy/paste: a path with spaces must
        # arrive as one argument, or the parser refuses it.
        return subprocess.list2cmdline([str(value)])

    def _local_cli(policy: str | Path | None) -> str:
        command = "python -m dayz_mcp.launcher_registry_update renew-native --dry-run"
        if policy is not None:
            command += f" --policy {_cli_argument(policy)}"
        return command

    try:
        from dayz_mcp import native_bundle_renewal

        # The kwarg is passed only when the operator named a document: with no
        # path, classify() must see the argument ABSENT so it can fall through
        # to the environment and the host default (1213 r5).
        if policy_path is None:
            verdict = native_bundle_renewal.classify(root, stability_interval_s=0.0)
        else:
            verdict = native_bundle_renewal.classify(
                root, stability_interval_s=0.0, policy_path=policy_path
            )
    except Exception as error:
        return {
            "renewable": None,
            "renewal_reasons": ["diagnosis_unavailable"],
            "renewal_policy": None,
            "next_step": (
                "Run the renewal by hand: " + _local_cli(policy_path)
            ),
        }
    reasons = verdict.get("reasons")
    reason_list = (
        [item for item in reasons if isinstance(item, str)]
        if isinstance(reasons, list)
        else []
    )
    # Which document, and which bytes of it, the policy check compared: the
    # refusal names it, and a human can diff the two policies (1213).
    policy = verdict.get("policy")
    policy_report = policy if isinstance(policy, dict) else None
    if verdict.get("renewable"):
        if policy_path is not None:
            # The daemon resolves its own policy (argument > env > host
            # default) and never receives this --policy: point the operator at
            # the local CLI with the same document instead.
            next_step = (
                "The daemon renewal resolves its own policy and would not use "
                "--policy. Renew locally with this document: "
                "python -m dayz_mcp.launcher_registry_update renew-native "
                f"--policy {_cli_argument(policy_path)} "
                "(add --dry-run to check first)."
            )
        else:
            next_step = (
                "Call dayz_test_run again (it renews by itself) or launcher_renew."
            )
    elif reason_list:
        next_step = "Renewal refuses: " + ", ".join(reason_list)
        if "policy_changed" in reason_list and policy_report is not None:
            next_step += (
                ". Compared policy: {path} (sha256 {sha256}, source {source})".format(
                    path=policy_report.get("path") or "unresolved",
                    sha256=policy_report.get("sha256") or "unreadable",
                    source=policy_report.get("source"),
                )
            )
    else:
        next_step = "Run it by hand: " + _local_cli(policy_path)
    return {
        "renewable": verdict.get("renewable"),
        "renewal_reasons": reason_list,
        "renewal_policy": policy_report,
        "next_step": next_step,
    }


def _check_native_bundle_closure(
    sources: DoctorSources, findings: list[dict[str, object]]
) -> None:
    launcher_id = getattr(sources, "native_launcher_id", None)
    if launcher_id is None:
        return
    try:
        from dayz_mcp.launcher_registry import open_approved_launcher
        from dayz_mcp.native_bundle import source_pin_status

        with open_approved_launcher(launcher_id) as opened:
            from dayz_mcp.windows_launcher import WindowsOpenedLauncher

            if isinstance(opened, WindowsOpenedLauncher):
                # The Python bundle seals no closure manifest and no source pins.
                return
            manifest_path = opened.root / "closure-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            entries = manifest.get("entries")
            if type(entries) is not list:
                raise ValueError("invalid_closure_manifest_entries")
            pins = source_pin_status(manifest)
            findings.append(
                _finding(
                    "NATIVE_BUNDLE_SOURCE_PINS_OK" if pins["status"] == "fresh"
                    else "NATIVE_BUNDLE_SOURCE_PIN_DRIFT",
                    severity="INFO" if pins["status"] == "fresh" else "FAIL",
                    **pins,
                )
            )
            findings.extend(
                check_native_bundle_externals(
                    entries,
                    stat=_stat_external_file,
                )
            )
            drift_findings = [
                item
                for item in findings
                if item.get("code") == "NATIVE_BUNDLE_EXTERNAL_DRIFT"
            ]
            if drift_findings:
                # Advisory only, and after the plain drift report: doctor must
                # stay read-only, so this classifies and never builds. The
                # policy kwarg is passed only when the operator named one, so
                # the diagnosis keeps the resolver's env/default chain (1213 r5).
                policy_path = sources.renewal_policy_path
                diagnosis = (
                    _renewal_diagnosis(opened.root)
                    if policy_path is None
                    else _renewal_diagnosis(opened.root, policy_path=policy_path)
                )
                for item in drift_findings:
                    item.update(diagnosis)
    except Exception:
        findings.append(
            # A launcher that cannot be opened or a manifest that cannot be read is not
            # "unknown": with a launcher id configured it is a failed check.
            _finding("NATIVE_BUNDLE_MANIFEST_UNREADABLE", severity="FAIL")
        )


_PYTHON_LAUNCHER_REMEDY = "dayz-mcp setup --json"


def _check_python_launcher(
    sources: DoctorSources, findings: list[dict[str, object]]
) -> None:
    """One warning when the installed Python launcher is missing, stale or damaged.

    The probe is the verification the tool itself runs before a launch; a
    launcher that verifies reports nothing.
    """
    probe = sources.python_launcher_ready
    if probe is None:
        return
    try:
        ready = bool(probe())
    except Exception:
        ready = False
    if not ready:
        findings.append(
            _finding(
                "PYTHON_LAUNCHER_NOT_READY",
                severity="WARN",
                remedy=_PYTHON_LAUNCHER_REMEDY,
            )
        )


def _check_knowledge_pack(
    sources: DoctorSources,
    registrations: dict[str, _Registration],
    findings: list[dict[str, object]],
) -> None:
    pack_dir = sources.knowledge_pack_dir
    manifest_path = sources.knowledge_pack_manifest_path
    if pack_dir is None or manifest_path is None:
        return
    pack = Path(pack_dir).resolve()
    manifest = Path(manifest_path).resolve()
    if not pack.is_dir():
        from dayz_mcp.instance_context import current_instance_token

        findings.append(
            _finding(
                "KNOWLEDGE_PACK_MISSING",
                severity="WARN",
                path=str(pack),
                remedy=install_command(current_instance_token()),
            )
        )
        return
    if not manifest.is_file():
        findings.append(
            _finding(
                "PACK_SKILLS_UNREGISTERED",
                severity="INFO",
                manifest_path=str(manifest),
                pack_dir=str(pack),
            )
        )

    known_versions = {
        registration.policy.expected_game_version
        for registration in registrations.values()
        if registration.policy.expected_game_version
    }
    if len(known_versions) != 1:
        return
    pack_build = target_game_build(pack)
    if pack_build is None:
        return
    game_build = next(iter(known_versions))
    if pack_build != game_build:
        findings.append(
            _finding(
                "KNOWLEDGE_PACK_GAME_DRIFT",
                severity="WARN",
                game_build=game_build,
                pack_build=pack_build,
                pack_dir=str(pack),
            )
        )


def _safe_snapshot(
    source: ProcessSnapshotSource,
    names: list[str],
    scope: str,
    findings: list[dict[str, object]],
) -> list[dict[str, object]] | None:
    try:
        payload = source(list(names))
    except UnicodeError as exc:
        findings.append(
            _finding(
                "PROCESS_SCAN_DECODE_FAILED",
                scope=scope,
                detail=type(exc).__name__,
            )
        )
        return None
    except Exception:
        payload = {"known": False, "processes": []}
    if not isinstance(payload, dict) or payload.get("known") is not True:
        findings.append(_finding("PROCESS_SCAN_FAILED", scope=scope))
        return None
    raw = payload.get("processes")
    if not isinstance(raw, list):
        findings.append(_finding("PROCESS_SCAN_FAILED", scope=scope))
        return None
    processes: list[dict[str, object]] = []
    for value in raw:
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("pid"), int)
            or isinstance(value.get("pid"), bool)
            or int(value["pid"]) <= 0
            or not isinstance(value.get("name"), str)
        ):
            findings.append(_finding("PROCESS_SCAN_FAILED", scope=scope))
            return None
        processes.append({"pid": int(value["pid"]), "name": str(value["name"])})
    return sorted(processes, key=lambda item: (int(item["pid"]), str(item["name"])))


def _check_coordination(
    status: dict[str, object], findings: list[dict[str, object]], port: int
) -> None:
    generation = status.get("daemon_generation")
    if not isinstance(generation, str) or not generation.strip():
        findings.append(
            _finding(
                "DAEMON_STATUS_UNREADABLE",
                port=port,
                remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
            )
        )
        return
    coordination = status.get("coordination")
    if not isinstance(coordination, dict):
        findings.append(
            _finding(
                "DAEMON_STATUS_UNREADABLE",
                port=port,
                remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
            )
        )
        return

    def number(value: object) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
            and float(value) >= 0.0
        )

    def nonempty(value: object) -> bool:
        return isinstance(value, str) and bool(value)

    def valid_lease(value: object) -> bool:
        if value is None:
            return True
        if not isinstance(value, dict):
            return False
        granted = value.get("granted_at_monotonic")
        expires = value.get("expires_at_monotonic")
        return (
            nonempty(value.get("lease_id"))
            and nonempty(value.get("session"))
            and number(granted)
            and number(expires)
            and number(captured)
            and float(granted) <= float(captured)
            and float(granted) <= float(expires)
            and (
                "ticket" not in value or nonempty(value.get("ticket"))
            )
        )

    required = {
        "revision",
        "captured_at_monotonic",
        "active",
        "releasing",
        "granting",
        "handoff_pending",
        "claimable",
        "audit_fault",
        "operation_tombstones",
        "queue",
        "cleanup_workers",
    }
    captured = coordination.get("captured_at_monotonic")
    revision = coordination.get("revision")
    queue = coordination.get("queue")
    workers = coordination.get("cleanup_workers")
    tombstones = coordination.get("operation_tombstones")
    valid_tombstones = isinstance(tombstones, dict)
    if valid_tombstones:
        tombstone_count = tombstones.get("count")
        tombstone_capacity = tombstones.get("capacity")
        tombstone_saturated = tombstones.get("saturated")
        valid_tombstones = (
            isinstance(tombstone_count, int)
            and not isinstance(tombstone_count, bool)
            and tombstone_count >= 0
            and isinstance(tombstone_capacity, int)
            and not isinstance(tombstone_capacity, bool)
            and tombstone_capacity > 0
            and tombstone_count <= tombstone_capacity
            and isinstance(tombstone_saturated, bool)
            and tombstone_saturated == (tombstone_count >= tombstone_capacity)
        )
    valid_workers = isinstance(workers, dict)
    if valid_workers:
        capacity = workers.get("capacity")
        active_workers = workers.get("active")
        saturated = workers.get("saturated")
        valid_workers = (
            isinstance(capacity, int)
            and not isinstance(capacity, bool)
            and capacity > 0
            and isinstance(active_workers, int)
            and not isinstance(active_workers, bool)
            and 0 <= active_workers <= capacity
            and isinstance(saturated, int)
            and not isinstance(saturated, bool)
            and saturated >= 0
        )
    valid_tickets = isinstance(queue, list)
    ticket_ids: set[str] = set()
    if valid_tickets:
        for ticket in queue:
            if not isinstance(ticket, dict):
                valid_tickets = False
                break
            created = ticket.get("created_at_monotonic")
            touched = ticket.get("touched_at_monotonic")
            if not (
                nonempty(ticket.get("ticket"))
                and nonempty(ticket.get("session"))
                and number(created)
                and number(touched)
                and number(captured)
                and float(created) <= float(touched) <= float(captured)
            ):
                valid_tickets = False
                break
            ticket_id = str(ticket["ticket"])
            if ticket_id in ticket_ids:
                valid_tickets = False
                break
            ticket_ids.add(ticket_id)
    live_lease_states = sum(
        coordination.get(field) is not None
        for field in ("active", "releasing", "granting")
    )
    if (
        not required.issubset(coordination)
        or not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision < 0
        or not number(captured)
        or not isinstance(coordination.get("handoff_pending"), bool)
        or not isinstance(coordination.get("claimable"), bool)
        or not all(
            valid_lease(coordination.get(field))
            for field in ("active", "releasing", "granting")
        )
        or live_lease_states > 1
        or not valid_tickets
        or not valid_workers
        or not valid_tombstones
    ):
        findings.append(
            _finding(
                "DAEMON_STATUS_UNREADABLE",
                port=port,
                remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
            )
        )
        return
    audit_fault = coordination.get("audit_fault")
    if audit_fault is not None:
        try:
            validated_fault = CoordinationFaultStore.validate(audit_fault)
        except ValueError:
            findings.append(
                _finding(
                    "DAEMON_STATUS_UNREADABLE",
                    port=port,
                    remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                )
            )
            return
        if coordination.get("claimable") is not False:
            findings.append(
                _finding(
                    "DAEMON_STATUS_UNREADABLE",
                    port=port,
                    remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                )
            )
            return
        findings.append(
            _finding(
                "COORDINATION_AUDIT_FAULT",
                port=port,
                fault_id=validated_fault["fault_id"],
                operation=validated_fault["operation"],
                phase=validated_fault["phase"],
            )
        )
    if tombstones["saturated"]:
        findings.append(
            _finding(
                "OPERATION_TOMBSTONES_SATURATED",
                port=port,
                count=tombstones["count"],
                capacity=tombstones["capacity"],
            )
        )
    for field in ("active", "releasing", "granting"):
        lease = coordination.get(field)
        if lease is None:
            continue
        expiry = lease.get("expires_at_monotonic") if isinstance(lease, dict) else None
        if not isinstance(expiry, (int, float)) or isinstance(expiry, bool):
            findings.append(
                _finding(
                    "DAEMON_STATUS_UNREADABLE",
                    port=port,
                    remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                )
            )
        elif float(expiry) <= float(captured):
            findings.append(
                _finding("LEASE_STALE", lease_state=field, port=port)
            )
    for ticket in queue:
        touched = ticket["touched_at_monotonic"]
        if float(touched) + SESSION_TTL_S <= float(captured):
            findings.append(_finding("TICKET_STALE", port=port))


def _check_credential_recovery(
    status: dict[str, object],
    findings: list[dict[str, object]],
    port: int,
) -> None:
    if "credential_recovery" not in status:
        return
    recovery = status.get("credential_recovery")
    required = {
        "recovered_count",
        "recent",
        "last_recovered_age_s",
    }
    if not isinstance(recovery, dict) or set(recovery) != required:
        findings.append(
            _finding(
                "DAEMON_STATUS_UNREADABLE",
                port=port,
                remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
            )
        )
        return
    recovered_count = recovery.get("recovered_count")
    recent = recovery.get("recent")
    age = recovery.get("last_recovered_age_s")
    valid_count = (
        isinstance(recovered_count, int)
        and not isinstance(recovered_count, bool)
        and 0 <= recovered_count <= _CREDENTIAL_RECOVERY_COUNT_MAX
    )
    valid_recent = isinstance(recent, bool)
    valid_age = (
        isinstance(age, (int, float))
        and not isinstance(age, bool)
        and math.isfinite(float(age))
        and 0.0 <= float(age) <= _CREDENTIAL_RECOVERY_TTL_S
    )
    if (
        not valid_count
        or not valid_recent
        or (recent is True and (recovered_count == 0 or not valid_age))
        or (recent is False and age is not None)
    ):
        findings.append(
            _finding(
                "DAEMON_STATUS_UNREADABLE",
                port=port,
                remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
            )
        )
        return
    if recent:
        findings.append(
            _finding(
                "STALE_CLIENT_CREDENTIAL_RECOVERED",
                severity="INFO",
                port=port,
                recovered_count=recovered_count,
                last_recovered_age_s=age,
            )
        )


def _valid_daemon_listener_argv(
    argv: list[str],
    expected_command: str,
    registration: _Registration,
) -> bool:
    try:
        if (
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(value, str) or not value for value in argv)
            or not _same_path(argv[0], expected_command)
        ):
            return False
        options = _parse_exact_argv_options(
            argv[1:],
            value_options=_DAEMON_VALUE_OPTIONS,
            boolean_options=_DAEMON_BOOLEAN_OPTIONS,
        )
        raw_port = options.get("--port")
        if (
            options.get("-m") != "dayz_mcp"
            or "--daemon" not in options
            or options.get("--keyfile") is None
            or options.get("--idle-timeout") is None
            or int(raw_port) != registration.port
            or not _same_path(str(options["--keyfile"]), registration.keyfile)
        ):
            return False
        return _policy_from_options(options) == registration.policy
    except (TypeError, ValueError):
        return False


def _identity_matches(record: ProcessRecord, actual: dict[str, object]) -> bool:
    return (
        actual.get("identity_complete") is True
        and actual.get("identity_scheme") == record.identity_scheme
        and actual.get("pid") == record.pid
        and actual.get("creation_time_utc") == record.creation_time_utc
        and str(actual.get("executable_sha256", "")).casefold()
        == record.executable_sha256.casefold()
        and str(actual.get("command_line_sha256", "")).casefold()
        == record.command_line_sha256.casefold()
    )


def _preprune_backup_blocker(runs_path: Path) -> Path | None:
    """The file that makes every load-time prune give up, or None.

    With all 10 pre-prune slots taken the prune compacts them into the
    .targets file first. A file that read_preprune_backup rejects stops that
    compaction each time (fail-closed, silent), so the prune never runs. The
    first such file, in the order the compaction reads them, is returned.
    """

    if not all(os.path.lexists(slot) for slot in preprune_backup_paths(runs_path)):
        return None
    for source in preprune_compaction_sources(runs_path):
        if read_preprune_backup(source) is None:
            return source
    return None


def _check_runs(
    sources: DoctorSources,
    observed: list[dict[str, object]] | None,
    findings: list[dict[str, object]],
    crash_observed: list[dict[str, object]] | None = None,
) -> None:
    try:
        runs = RunManifestStore(sources.runtime_paths, read_only=True).list_runs()
    except (OSError, TypeError, ValueError):
        try:
            raw = json.loads(sources.runtime_paths.runs_path.read_text(encoding="utf-8"))
            raw_runs = raw.get("runs") if isinstance(raw, dict) else None
            if isinstance(raw_runs, list):
                for item in raw_runs:
                    if (
                        isinstance(item, dict)
                        and item.get("state") == "RUNNING"
                        and item.get("processes") == []
                        and isinstance(item.get("run_id"), str)
                        and item.get("run_id")
                    ):
                        findings.append(
                            _finding("RUN_STALE", run_id=str(item["run_id"]))
                        )
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
        findings.append(_finding("RUN_MANIFEST_UNREADABLE"))
        return
    blocker = _preprune_backup_blocker(sources.runtime_paths.runs_path)
    if blocker is not None:
        findings.append(
            _finding(
                "RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED",
                slots=PREPRUNE_BACKUP_SLOTS,
                path=str(blocker),
            )
        )
    if observed is None:
        return
    observed_pids = {int(item["pid"]) for item in observed}
    crash_pids = (
        None
        if crash_observed is None
        else {int(item["pid"]) for item in crash_observed}
    )
    records: dict[int, tuple[str, ProcessRecord]] = {}
    duplicate_runs: dict[int, set[str]] = {}
    for run in runs:
        if run.state == "EXITED":
            continue
        if run.state in {"STARTING", "STOPPING", "UNRECONCILED"}:
            findings.append(_finding("RUN_STALE", run_id=run.run_id))
        for record in run.processes:
            if record.pid in records:
                duplicate_runs.setdefault(record.pid, {records[record.pid][0]}).add(
                    run.run_id
                )
                continue
            records[record.pid] = (run.run_id, record)

    for pid, run_ids in sorted(duplicate_runs.items()):
        findings.append(
            _finding(
                "RUN_IDENTITY_MISMATCH", pid=pid, run_ids=sorted(run_ids)
            )
        )

    accounted: set[int] = set()
    for pid, (run_id, record) in sorted(records.items()):
        if record.identity_scheme == "legacy-wmi-v1":
            findings.append(
                _finding(
                    "LEGACY_PROCESS_IDENTITY_SCHEME",
                    pid=pid,
                    run_id=run_id,
                )
            )
            if pid not in observed_pids:
                findings.append(_finding("RUN_STALE", pid=pid, run_id=run_id))
            accounted.add(pid)
            continue
        present_pids = (
            crash_pids if record.role == "crash_reporter" else observed_pids
        )
        if record.role == "crash_reporter" and crash_pids is None:
            continue
        if pid not in present_pids:
            findings.append(_finding("RUN_STALE", pid=pid, run_id=run_id))
            accounted.add(pid)
            continue
        try:
            actual = sources.process_identity(pid)
        except Exception:
            actual = {"error": "guard_unavailable", "exit_code": 3}
        if (
            isinstance(actual, dict)
            and actual.get("error") == "process_not_found"
            and actual.get("exit_code") == 4
        ):
            findings.append(_finding("RUN_STALE", pid=pid, run_id=run_id))
        elif not isinstance(actual, dict) or actual.get("identity_complete") is not True:
            findings.append(
                _finding("PROCESS_SCAN_FAILED", pid=pid, run_id=run_id, scope="identity")
            )
        elif not _identity_matches(record, actual):
            findings.append(
                _finding("RUN_IDENTITY_MISMATCH", pid=pid, run_id=run_id)
            )
        accounted.add(pid)

    # Installed mode has no dayz_test_run, so managed DayZ processes outside
    # runs.json belong to the person rather than an unregistered test run.
    if not sources.installed:
        for item in observed:
            pid = int(item["pid"])
            if pid not in records and pid not in accounted:
                findings.append(
                    _finding("PROCESS_UNREGISTERED", pid=pid, name=str(item["name"]))
                )


def _check_manifest_backup_retention(
    sources: DoctorSources, findings: list[dict[str, object]]
) -> None:
    try:
        status = LifecycleRecoveryFaultStore(
            sources.runtime_paths
        ).manifest_backup_retention_status()
        blocker = status.get("blocker")
        count = status["count"]
        retain = status["retain"]
    except Exception:
        findings.append(
            _finding(
                "MANIFEST_BACKUP_RETENTION_STALLED",
                severity="WARN",
                count=None,
                retain=None,
                blocker="status_failed",
            )
        )
        return
    if blocker is not None or count > 2 * retain:
        findings.append(
            _finding(
                "MANIFEST_BACKUP_RETENTION_STALLED",
                severity="WARN",
                count=count,
                retain=retain,
                blocker=blocker,
            )
        )


def _check_manifest_backup_quarantined(
    sources: DoctorSources, findings: list[dict[str, object]]
) -> None:
    try:
        count = LifecycleRecoveryFaultStore(
            sources.runtime_paths
        ).manifest_backup_quarantine_count()
    except Exception:
        return
    if count:
        findings.append(
            _finding(
                "MANIFEST_BACKUP_QUARANTINED",
                severity="WARN",
                count=count,
            )
        )


def _check_launchers(
    roots: tuple[Path, ...], findings: list[dict[str, object]]
) -> None:
    paths: set[Path] = set()
    for root in roots:
        try:
            paths.update(Path(root).rglob("dayz-test.ps1"))
        except OSError:
            findings.append(_finding("LAUNCHER_SCAN_FAILED", path=str(Path(root))))
    for path in sorted(paths, key=lambda item: str(item).casefold()):
        if any(part.casefold() == "_backups" for part in path.parts):
            continue
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            findings.append(_finding("LAUNCHER_SCAN_FAILED", path=str(path.resolve())))
            continue
        for line_number, line in enumerate(lines, start=1):
            if _BLIND_KILL.search(line):
                findings.append(
                    _finding(
                        "LEGACY_BLIND_KILL",
                        path=str(path.resolve()),
                        line=line_number,
                    )
                )


def _summarize(findings: list[dict[str, object]]) -> dict[str, object]:
    findings.sort(
        key=lambda item: (
            str(item.get("code", "")),
            str(item.get("path", "")),
            int(item.get("pid", 0)),
            str(item.get("platform", "")),
        )
    )
    fail = sum(item.get("severity") == "FAIL" for item in findings)
    warn = sum(item.get("severity") == "WARN" for item in findings)
    return {
        "ok": fail == 0,
        "findings": findings,
        "summary": {"fail": fail, "warn": warn},
    }


def _check_halves(
    item_root: Path | None,
    wheel_version_path: Path | None,
    game_reason: str | None,
    findings: list[dict[str, object]],
) -> None:
    from dayz_mcp import setup_cmd

    setup = _setup_remedy()
    item_remedy = f"subscribe to the DayZ-MCP item in the Steam Workshop, let Steam download it, then run {setup} again; or pass --item PATH"
    wheel_remedy = f"reinstall the dayz-mcp wheel of this release, then run {setup} again"
    item_version_remedy = f"let Steam download the DayZ-MCP Workshop item of this release, then run {setup} again"
    pbo_path: Path | None = None
    if item_root is None:
        problem = _finding("WORKSHOP_ITEM_MISSING", remedy=item_remedy)
        if setup_cmd.WORKSHOP_ITEM_ID != "":
            problem["url"] = (
                "https://steamcommunity.com/sharedfiles/filedetails/?id="
                + setup_cmd.WORKSHOP_ITEM_ID
            )
        findings.append(problem)
    else:
        pbo_path = item_root / "Addons" / "DayZ_MCP.pbo"
        try:
            pbo_is_file = pbo_path.is_file()
        except OSError:
            pbo_is_file = False
        if not pbo_is_file:
            problem = _finding(
                "WORKSHOP_ITEM_MISSING", path=str(item_root), remedy=item_remedy
            )
            if setup_cmd.WORKSHOP_ITEM_ID != "":
                problem["url"] = (
                    "https://steamcommunity.com/sharedfiles/filedetails/?id="
                    + setup_cmd.WORKSHOP_ITEM_ID
                )
            findings.append(problem)

    wheel_version: dict[str, object] | None = None
    if wheel_version_path is None:
        findings.append(
            _finding("VERSION_JSON_MISSING", which="wheel", remedy=wheel_remedy)
        )
    else:
        try:
            wheel_exists = wheel_version_path.is_file()
        except OSError:
            wheel_exists = False
        if not wheel_exists:
            findings.append(
                _finding(
                    "VERSION_JSON_MISSING",
                    which="wheel",
                    path=str(wheel_version_path),
                    remedy=wheel_remedy,
                )
            )
        else:
            wheel_version = setup_cmd._read_version_json(wheel_version_path)
            if wheel_version is None:
                findings.append(
                    _finding(
                        "VERSION_JSON_INVALID",
                        which="wheel",
                        path=str(wheel_version_path),
                        remedy=wheel_remedy,
                    )
                )

    item_version: dict[str, object] | None = None
    if item_root is not None:
        item_version_path = item_root / "VERSION.json"
        try:
            item_exists = item_version_path.is_file()
        except OSError:
            item_exists = False
        if not item_exists:
            findings.append(
                _finding(
                    "VERSION_JSON_MISSING",
                    which="item",
                    path=str(item_version_path),
                    remedy=item_version_remedy,
                )
            )
        else:
            item_version = setup_cmd._read_version_json(item_version_path)
            if item_version is None:
                findings.append(
                    _finding(
                        "VERSION_JSON_INVALID",
                        which="item",
                        path=str(item_version_path),
                        remedy=item_version_remedy,
                    )
                )

    mismatch: dict[str, object] | None = None
    if wheel_version is not None and item_version is not None and item_root is not None:
        assert pbo_path is not None
        try:
            pbo_sha256 = hashlib.sha256(pbo_path.read_bytes()).hexdigest()
        except OSError:
            try:
                pbo_is_file = pbo_path.is_file()
            except OSError:
                pbo_is_file = False
            if pbo_is_file:
                findings.append(
                    _finding(
                        "WORKSHOP_ITEM_UNREADABLE",
                        path=str(pbo_path),
                        remedy=f"close whatever holds DayZ_MCP.pbo open (Steam may still be updating the item), then run {setup} again",
                    )
                )
        else:
            if pbo_sha256 != wheel_version.get("pbo_sha256"):
                item_text = str(item_version.get("version"))
                wheel_text = str(wheel_version.get("version"))
                direction = setup_cmd._compare_versions(item_text, wheel_text)
                if direction == "item_ahead":
                    remedy = (
                        f"close the game, install the dayz-mcp wheel of release {item_text} and run {setup}, "
                        "then restart the MCP client and start the game"
                    )
                elif direction == "item_behind":
                    remedy = "close the game, let Steam update the DayZ-MCP Workshop item, then restart the MCP client and start the game"
                else:
                    remedy = f"close the game, install the dayz-mcp wheel and the Workshop item of the same release and run {setup}, then restart the MCP client and start the game"
                mismatch = _finding(
                    "HALVES_MISMATCH",
                    direction=direction,
                    item_version=item_text,
                    wheel_version=wheel_text,
                    remedy=remedy,
                )
                findings.append(mismatch)

    if game_reason is not None:
        if mismatch is not None:
            mismatch["game_reason"] = game_reason
        else:
            findings.append(
                _finding(
                    "HALVES_MISMATCH",
                    direction="game_differs",
                    game_reason=game_reason,
                    remedy=f"close the game and start it again with the -mod= and -profiles= arguments that {setup} prints",
                )
            )


def _read_registration_command(platform: str, server_name: str) -> str | None:
    import tomllib

    try:
        if platform == "claude":
            payload = json.loads(
                (Path.home() / ".claude.json").read_text(encoding="utf-8")
            )
            servers = payload.get("mcpServers") if isinstance(payload, dict) else None
        else:
            with (Path.home() / ".codex" / "config.toml").open("rb") as handle:
                payload = tomllib.load(handle)
            servers = payload.get("mcp_servers") if isinstance(payload, dict) else None
    except (OSError, UnicodeError, ValueError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(servers, dict):
        return None
    entry = servers.get(server_name)
    if not isinstance(entry, dict):
        return None
    command = entry.get("command")
    return command if isinstance(command, str) else None


def _points_elsewhere(command: str) -> bool:
    try:
        resolved_command = os.path.normcase(
            os.path.normpath(str(Path(command).resolve()))
        )
        resolved_executable = os.path.normcase(
            os.path.normpath(str(Path(sys.executable).resolve()))
        )
    except OSError:
        return True
    return resolved_command != resolved_executable


def _registration_elsewhere_payload(
    *, item: str | Path | None
) -> dict[str, object] | None:
    from dayz_mcp import setup_cmd
    from dayz_mcp.instance_context import current_instance_token, registration_name

    server_name = registration_name(current_instance_token())
    findings: list[dict[str, object]] = []
    for platform in ("claude", "codex"):
        command = _read_registration_command(platform, server_name)
        if command is None:
            continue
        if _points_elsewhere(command):
            findings.append(
                _finding(
                    "REGISTRATION_POINTS_ELSEWHERE",
                    platform=platform,
                    command=command,
                    remedy=_setup_remedy(),
                )
            )
    if not findings:
        return None
    wheel_version_path = setup_cmd._wheel_version_path()
    item_root = Path(item) if item is not None else setup_cmd.workshop_item_root()
    _check_halves(item_root, wheel_version_path, None, findings)
    return _summarize(findings)


def _check_daemon_authority(
    sources: DoctorSources,
    registrations: dict[str, _Registration],
    findings: list[dict[str, object]],
) -> dict[str, object]:
    """Report the installer-owned daemon authority record and whether it is met.

    Absence is the historical (legacy) mode and adds no finding; a record that
    exists but is invalid or not met is a FAIL finding with a remedy.
    """
    remedy = _setup_remedy()
    server_name = host_config.registration_name_for_state_root(
        sources.runtime_paths.root.name
    ) or "dayz-mcp"
    authority_dir = sources.runtime_paths.root / "daemon-authority"
    try:
        record = host_config.read_daemon_authority(
            server_name, authority_dir=authority_dir
        )
    except host_config.HostConfigError as error:
        findings.append(
            _finding(
                "DAEMON_AUTHORITY_INVALID",
                detail=str(error),
                remedy=remedy,
            )
        )
        return {
            "present": True,
            "ok": False,
            "clients": [],
            "remedy": remedy,
            "detail": str(error),
        }
    if record is None:
        return {
            "present": False,
            "ok": True,
            "clients": [],
            "remedy": None,
        }
    clients = [str(client) for client in record["clients"]]
    mismatched: list[dict[str, str]] = []
    for client in clients:
        registration = registrations.get(client)
        if registration is None:
            mismatched.append({"client": client, "reason": "registration_missing"})
            continue
        policy = registration.policy
        if not host_config.daemon_authority_matches_record(
            record,
            launch_executable=sources.expected_command,
            port=registration.port,
            keyfile=registration.keyfile,
            expected_game_version=policy.expected_game_version,
            require_version=policy.require_version,
            idle_timeout_s=policy.idle_timeout,
            enable_exec_enforce=policy.enable_exec_enforce,
            exec_allowlist=policy.exec_allowlist,
            exec_audit_path=policy.exec_audit_path,
            auto_spawn_daemon=policy.auto_spawn_daemon,
            instance_token=policy.instance_token,
            game_path=policy.game_path,
        ):
            mismatched.append({"client": client, "reason": "identity_mismatch"})
    for item in mismatched:
        findings.append(
            _finding(
                "DAEMON_AUTHORITY_MISMATCH",
                client=item["client"],
                reason=item["reason"],
                remedy=remedy,
            )
        )
    return {
        "present": True,
        "ok": not mismatched,
        "clients": clients,
        "remedy": remedy if mismatched else None,
    }


def _diagnose(
    sources: DoctorSources,
    *,
    require_clean: bool,
    step: list[str] | None = None,
) -> dict[str, object]:
    # step[0] names the check running now; execute() reports it when an
    # exception escapes (88c2 part 3). Every name is in DIAGNOSTIC_CHECKS.
    step = [""] if step is None else step
    step[0] = "registrations"
    findings: list[dict[str, object]] = []
    registrations: dict[str, _Registration] = {}
    authority_server = (
        host_config.registration_name_for_state_root(sources.runtime_paths.root.name)
        or "dayz-mcp"
    )
    authority_clients: set[str] | None = None
    try:
        current_record = host_config.read_daemon_authority(
            authority_server,
            authority_dir=sources.runtime_paths.root / "daemon-authority",
        )
    except host_config.HostConfigError:
        current_record = None
    if current_record is not None:
        authority_clients = {str(client) for client in current_record["clients"]}
    claude_expected = (
        "claude" in authority_clients
        if authority_clients is not None
        else bool(sources.claude_expected)
    )
    codex_expected = (
        "codex" in authority_clients
        if authority_clients is not None
        else bool(sources.codex_expected)
    )
    for platform, source in (
        ("claude", sources.claude_config),
        ("codex", sources.codex_config),
    ):
        expected = claude_expected if platform == "claude" else codex_expected
        if not expected:
            continue
        if source is None and sources.installed:
            findings.append(
                _finding(
                    "CLI_NOT_PINNED",
                    platform=platform,
                    remedy=_setup_remedy(),
                )
            )
            continue
        if source is None and authority_clients is not None:
            continue
        try:
            registration = _parse_registration(
                platform, source(), sources.expected_command
            )
        except _ConfigProbeFailed:
            findings.append(
                _finding(
                    "CONFIG_PROBE_FAILED",
                    platform=platform,
                    message=_CONFIG_PROBE_FAILED_MESSAGE,
                    remedy=_CONFIG_PROBE_FAILED_REMEDY,
                )
            )
            continue
        except (json.JSONDecodeError, TypeError, ValueError):
            findings.append(
                _finding(
                    "CONFIG_UNREADABLE",
                    platform=platform,
                    remedy=(
                        f"The {platform} dayz-mcp registration could not be read. "
                        f"Run {_setup_remedy()} to rewrite it; fix or restore the "
                        f"{platform} config file first if setup reports it unreadable."
                    ),
                )
            )
            continue
        registrations[platform] = registration
        if not registration.client or registration.daemon or registration.embedded:
            findings.append(
                _finding(
                    "CONFIG_EMBEDDED",
                    platform=platform,
                    remedy=_config_embedded_remedy(platform, registration),
                )
            )
        if registration.platform != platform:
            findings.append(
                _finding(
                    "CONFIG_MISMATCH",
                    platform=platform,
                    remedy=(
                        f"The {platform} registration names another client platform. "
                        f"Run {_setup_remedy()} to rewrite it for {platform}."
                    ),
                )
            )

    if len(registrations) == 2:
        claude = registrations["claude"]
        codex = registrations["codex"]
        same_keyfile = os.path.normcase(os.path.normpath(claude.keyfile)) == os.path.normcase(
            os.path.normpath(codex.keyfile)
        )
        if (
            claude.port != codex.port
            or not same_keyfile
            or claude.policy != codex.policy
        ):
            findings.append(
                _finding(
                    "CONFIG_MISMATCH",
                    platform="shared",
                    remedy=(
                        "The claude and codex registrations disagree. "
                        f"Run {_setup_remedy()} to register both from this install "
                        "with the same port, keyfile and options."
                    ),
                )
            )

    step[0] = "daemon_authority"
    authority_report = _check_daemon_authority(sources, registrations, findings)
    if not findings and sources.client_provenance is not None:
        # The registrations and the authority record look right: ask the rule the
        # client itself applies at start, which also reads what they do not.
        step[0] = "client_start"
        try:
            sources.client_provenance()
        except host_config.HostConfigError as error:
            findings.append(
                _finding(
                    "CLIENT_START_REFUSED",
                    reason=host_config_code(str(error)) or "host_config_error",
                    remedy=_setup_remedy(),
                )
            )
    step[0] = "listeners"
    listeners: dict[int, tuple[int, _Registration]] = {}
    checked_ports: set[int] = set()
    for registration in registrations.values():
        if registration.port in checked_ports:
            continue
        checked_ports.add(registration.port)
        try:
            pid = sources.listener_pid(registration.port)
        except UnicodeError as exc:
            findings.append(
                _finding(
                    "PROCESS_SCAN_DECODE_FAILED",
                    scope="listener",
                    port=registration.port,
                    detail=type(exc).__name__,
                )
            )
            continue
        except Exception:
            findings.append(
                _finding("PROCESS_SCAN_FAILED", scope="listener", port=registration.port)
            )
            continue
        if pid is None:
            if sources.installed:
                findings.append(
                    _finding(
                        "DAEMON_NOT_RUNNING",
                        severity="INFO",
                        port=registration.port,
                    )
                )
            else:
                findings.append(
                    _finding(
                        "DAEMON_STATUS_UNREADABLE",
                        scope="listener",
                        port=registration.port,
                        remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                    )
                )
        else:
            listeners[registration.port] = (int(pid), registration)

    listener_pids = sorted({pid for pid, _ in listeners.values()})
    if len(listener_pids) > 1:
        findings.append(_finding("MULTIPLE_LISTENERS", pids=listener_pids))
    step[0] = "daemon_status"
    game_reason: str | None = None
    bridge_readiness = None
    if sources.installed:
        from dayz_mcp import bridge_readiness as _bridge_readiness

        bridge_readiness = _bridge_readiness
    for port, (pid, registration) in sorted(listeners.items()):
        try:
            argv = sources.process_argv(pid)
        except UnicodeError as exc:
            findings.append(
                _finding(
                    "PROCESS_SCAN_DECODE_FAILED",
                    scope="listener",
                    port=port,
                    pid=pid,
                    detail=type(exc).__name__,
                )
            )
            continue
        except Exception:
            argv = None
        if (
            not isinstance(argv, list)
            or not _valid_daemon_listener_argv(
                argv, sources.expected_command, registration
            )
        ):
            findings.append(
                _finding("PROCESS_SCAN_FAILED", scope="listener", port=port, pid=pid)
            )
            continue
        try:
            status = sources.daemon_status(port, registration.keyfile)
        except _DaemonStatusError as error:
            if error.code == "daemon_credential_desynchronized":
                findings.append(
                    _finding(
                        "DAEMON_CREDENTIAL_DESYNCHRONIZED",
                        port=port,
                        pid=pid,
                    )
                )
            else:
                findings.append(
                    _finding(
                        "DAEMON_STATUS_UNREADABLE",
                        port=port,
                        pid=pid,
                        remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                    )
                )
            continue
        except Exception:
            findings.append(
                _finding(
                    "DAEMON_STATUS_UNREADABLE",
                    port=port,
                    pid=pid,
                    remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                )
            )
            continue
        if not isinstance(status, dict):
            findings.append(
                _finding(
                    "DAEMON_STATUS_UNREADABLE",
                    port=port,
                    pid=pid,
                    remedy=_DAEMON_STATUS_UNREADABLE_REMEDY,
                )
            )
            continue
        if bridge_readiness is not None:
            reason = bridge_readiness.compute_bridge_ready(status)["reason"]
            if reason in ("version_mismatch", "arg_contract_mismatch"):
                game_reason = reason
        status_findings = len(findings)
        _check_coordination(status, findings, port)
        _check_credential_recovery(status, findings, port)
        if len(findings) == status_findings:
            findings.append(
                _finding(
                    "DAEMON_STATUS_OK",
                    severity="INFO",
                    port=port,
                    pid=pid,
                )
            )

    step[0] = "processes"
    retail = _safe_snapshot(
        sources.process_snapshot, _RETAIL_NAMES, "retail", findings
    )
    managed = _safe_snapshot(
        sources.process_snapshot, _MANAGED_NAMES, "managed", findings
    )
    crash_reporters = _safe_snapshot(
        sources.process_snapshot, ["CrashReporter.exe"], "crash_reporter", findings
    )
    # Same retail probe the daemon uses (DayZ_x64 / DayZ_BE). Installed mode
    # still suppresses PROCESS_UNREGISTERED for the person's server and client,
    # but the effective quarantine is visible: WARN normally, FAIL with
    # --require-clean.
    if retail:
        findings.append(
            _finding(
                "RETAIL_MANUAL_CLOSE_REQUIRED",
                severity="FAIL" if require_clean else "WARN",
                processes=retail,
            )
        )
    step[0] = "runs"
    _check_runs(sources, managed, findings, crash_observed=crash_reporters)
    step[0] = "manifest_backup_retention"
    _check_manifest_backup_retention(sources, findings)
    step[0] = "manifest_backup_quarantine"
    _check_manifest_backup_quarantined(sources, findings)
    step[0] = "launchers"
    _check_launchers(sources.scan_roots, findings)
    step[0] = "native_bundle"
    _check_native_bundle_closure(sources, findings)
    step[0] = "python_launcher"
    _check_python_launcher(sources, findings)
    step[0] = "knowledge_pack"
    _check_knowledge_pack(sources, registrations, findings)
    if sources.installed:
        step[0] = "halves"
        _check_halves(
            sources.item_root, sources.wheel_version_path, game_reason, findings
        )

    step[0] = "summary"
    payload = _summarize(findings)
    payload["daemon_authority"] = authority_report
    return payload


def _authority_record_exists_for_current_instance() -> bool:
    from dayz_mcp.instance_context import current_instance_token, registration_name

    try:
        selected = registration_name(current_instance_token())
        directory = host_config.daemon_authority_dir(selected)
    except Exception:
        return False
    if directory is None:
        return False
    return os.path.lexists(directory / "daemon-authority.json")


def _diagnostic_failure(check: str, error: BaseException) -> dict[str, object]:
    """The exit-2 payload: the check that raised and the exception class.

    Like every finding it carries no exception message, which can hold a host
    path or a key. A HostConfigError is the one exception: host_config builds
    each one from a literal code, so that code travels as exception_code when
    it is also identifier-shaped.
    """
    payload: dict[str, object] = {
        "ok": False,
        "error": "diagnostic_failure",
        "failed_check": check,
        "exception_class": type(error).__name__,
        "findings": [],
        "summary": {"fail": 0, "warn": 0},
    }
    if type(error) is host_config.HostConfigError:
        code = host_config_code(str(error))
        if code is not None:
            payload["exception_code"] = code
    return payload


def execute(
    sources: DoctorSources | None = None,
    *,
    require_clean: bool = False,
    policy: AccreditedDaemonPolicy | None = None,
    item: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> tuple[dict[str, object], int]:
    step = ["daemon_policy"]
    try:
        if sources is None:
            if type(policy) is not AccreditedDaemonPolicy:
                raise ValueError("missing_daemon_policy")
            step[0] = "sources"
            # Forward the policy document only when the operator named one, so
            # the default call shape stays exactly default_sources(policy, item=item).
            if policy_path is None:
                sources = default_sources(policy, item=item)
            else:
                sources = default_sources(
                    policy, item=item, renewal_policy_path=policy_path
                )
        payload = _diagnose(sources, require_clean=require_clean, step=step)
    except Exception as error:
        return _diagnostic_failure(step[0], error), 2
    return payload, 0 if payload["ok"] else 1


def render_json(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def render_human(payload: dict[str, object]) -> str:
    lines = ["DayZ-MCP doctor: " + ("OK" if payload.get("ok") else "FINDINGS")]
    for finding in payload.get("findings", []):
        if isinstance(finding, dict):
            line = f"[{finding.get('severity')}] {finding.get('code')}"
            if finding.get("code") == "CONFIG_PROBE_FAILED":
                platform = finding.get("platform")
                if isinstance(platform, str) and platform:
                    line += f" ({platform})"
                message = finding.get("message")
                if isinstance(message, str) and message:
                    line += f": {message}"
            lines.append(line)
            for key in ("reason", "remedy"):
                text = finding.get(key)
                if isinstance(text, str) and text.strip():
                    # One line per field: a line break in the text must not
                    # break the layout of the report. The spaces inside a line
                    # stay: they can belong to a path of a command to paste.
                    parts = (part.strip() for part in text.splitlines())
                    lines.append(f"    {key}: {' '.join(filter(None, parts))}")
            policy = finding.get("renewal_policy")
            if isinstance(policy, dict) and policy.get("path"):
                # Which document, and which bytes of it, the renewal compared:
                # the same report the JSON carries, on one more line, so a
                # human does not have to rerun with --json to see it (1213).
                lines.append(
                    "    renewal policy: {path} (sha256 {sha256}, source {source})".format(
                        path=policy.get("path"),
                        sha256=policy.get("sha256") or "unreadable",
                        source=policy.get("source"),
                    )
                )
    if payload.get("error"):
        line = "[ERROR] diagnostic_failure"
        cause = " ".join(
            f"{key}={payload[key]}"
            for key in ("failed_check", "exception_class", "exception_code")
            if isinstance(payload.get(key), str)
        )
        lines.append(f"{line}: {cause}" if cause else line)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from dayz_mcp.server_cli import (
        InstanceSelectionError,
        bind_instance_context,
        selector_from_parsed,
        validate_entry_selector,
    )

    parser = argparse.ArgumentParser(
        description="Read-only DayZ-MCP session doctor",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--daemon-policy", choices=("normal", "bootstrap"), required=True
    )
    parser.add_argument("--json", action="store_true", help="emit stable JSON")
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="treat externally opened retail DayZ as a failure",
    )
    parser.add_argument("--instance", default="")
    parser.add_argument("--game-path", default="")
    parser.add_argument("--item", default=None)
    parser.add_argument(
        "--policy",
        default=None,
        help=(
            "Launcher policy document the renewal diagnosis compares "
            "(default: DAYZ_MCP_LAUNCHER_POLICY, then the host policy)"
        ),
    )
    raw = list(sys.argv[1:] if argv is None else argv)
    args = None
    selection_error: InstanceSelectionError | None = None
    try:
        token, game_path = validate_entry_selector(raw)
        try:
            args = parser.parse_args(raw)
        except SystemExit as exited:
            if exited.code in (0, None):
                raise
            raise InstanceSelectionError("invalid_instance_token") from exited
        consumed_token, consumed_game = selector_from_parsed(args.instance, args.game_path)
        if (consumed_token, consumed_game) != (token, game_path):
            raise InstanceSelectionError("duplicate_instance_flag")
        bind_instance_context(token, game_path, replace=True)
    except InstanceSelectionError as error:
        selection_error = error
    if selection_error is not None or args is None:
        error = selection_error or InstanceSelectionError("invalid_instance_token")
        payload = _diagnostic_failure("sources", error)
        payload["exception_code"] = error.code
        print(render_json(payload) if "--json" in raw else render_human(payload))
        return 2
    try:
        policy = daemon_policy.load_daemon_policy(args.daemon_policy)
    except Exception as error:
        elsewhere_payload: dict[str, object] | None = None
        # An authority failure is diagnosed from the record first: a record
        # (or an invalid record path, such as a junction where the file
        # cannot even be seen) owns the diagnosis, so an unchosen client's
        # stale entry cannot turn it into REGISTRATION_POINTS_ELSEWHERE.
        authority_failure = isinstance(error, host_config.HostConfigError) and (
            str(error) == "daemon_authority_invalid"
            or _authority_record_exists_for_current_instance()
        )
        if (
            not authority_failure
            and isinstance(error, host_config.HostConfigError)
            and installed_venv_root(__file__) is not None
        ):
            try:
                elsewhere_payload = _registration_elsewhere_payload(item=args.item)
            except Exception:
                elsewhere_payload = None
        if elsewhere_payload is not None:
            payload, exit_code = elsewhere_payload, 1
        elif authority_failure:
            # The authority record is present but the policy could not be
            # loaded from it (corrupt, open ACL, or registrations diverging
            # from the record). Diagnose anyway so the DAEMON_AUTHORITY_*
            # finding and its remedy reach the operator instead of a bare
            # diagnostic_failure.
            try:
                source_kwargs: dict[str, object] = {}
                if args.item is not None:
                    source_kwargs["item"] = args.item
                if args.policy is not None:
                    source_kwargs["renewal_policy_path"] = args.policy
                sources = default_sources(None, **source_kwargs)  # type: ignore[arg-type]
                payload, exit_code = execute(
                    sources=sources, require_clean=args.require_clean
                )
            except Exception:
                payload, exit_code = _diagnostic_failure("daemon_policy", error), 2
        else:
            code = (
                host_config_code(str(error))
                if isinstance(error, host_config.HostConfigError)
                else None
            )
            if code is None:
                payload, exit_code = _diagnostic_failure("daemon_policy", error), 2
            else:
                payload, exit_code = (
                    _summarize(
                        [
                            _finding(
                                "CLIENT_START_REFUSED",
                                reason=code,
                                remedy=_setup_remedy(),
                            )
                        ]
                    ),
                    2,
                )
    else:
        # execute() turns every exception into its own diagnostic_failure.
        # The item and the policy document are forwarded only when given, so
        # the plain --daemon-policy invocations keep their exact call shape.
        if args.item is None and args.policy is None:
            payload, exit_code = execute(
                require_clean=args.require_clean,
                policy=policy,
            )
        elif args.policy is None:
            payload, exit_code = execute(
                require_clean=args.require_clean,
                policy=policy,
                item=args.item,
            )
        elif args.item is None:
            payload, exit_code = execute(
                require_clean=args.require_clean,
                policy=policy,
                policy_path=args.policy,
            )
        else:
            payload, exit_code = execute(
                require_clean=args.require_clean,
                policy=policy,
                item=args.item,
                policy_path=args.policy,
            )
    print(render_json(payload) if args.json else render_human(payload))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
