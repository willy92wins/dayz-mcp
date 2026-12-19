"""Private, non-launching dayz-test worker driven only through the native broker."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import ntpath
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Protocol

from dayz_mcp import (
    dayz_test_attestation,
    dayz_test_modes,
    dayz_test_readiness,
    dayz_test_request,
    dayz_test_storage,
    native_broker_protocol,
    pack_only,
    win32_fileinfo,
)

try:
    import _winapi
except ImportError:  # not Windows: a build stage cannot be made, and the build fails closed
    _winapi = None  # type: ignore[assignment]


_UUID4 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


PRE_ADMISSION_REJECTION_CODES = frozenset({"active_run_exists"})

STEAM_PREPARATION_REJECTION_CODES = frozenset({
    "steam_session_stale", "steam_prepare_busy", "steam_prepare_cancelled",
    "steam_prepare_timeout", "steam_prepare_failed", "steam_cleanup_degraded",
    "steam_client_active", "steam_identity_changed",
    "steam_probe_pending",
})


# fb-20260904-200816-79e2 / A3-F3. A lifecycle refusal used to reach the caller
# as worker_failed, because a code outside WORKER_ERROR_CODES cannot be raised
# here: the operator got "the worker failed" over a DayZ that had been killed,
# or over a replacement the daemon refused for a reason it could name exactly.
# This is a CLOSED list of the lifecycle codes the worker is allowed to carry
# through verbatim; anything else still collapses to worker_failed.
LIFECYCLE_REJECTION_CODES = frozenset(
    {
        "bridge_state_unreadable",
        "client_polling_since_decision",
        "executable_not_allowed",
        # ah-starting-cancel-20261109-1444: a launch cancelled during its
        # STARTING window is a named outcome, not worker_failed. The degraded
        # and pending variants are the fail-closed answers of the same path.
        "launch_cancel_degraded",
        "launch_cancel_pending",
        "launch_cancelled",
        "launch_request_hash_mismatch",
        "port_still_held",
        "sealed_launcher_required",
        "shared_lock_root_mismatch",
        "starting_timeout",
        "replace_witness_missing",
        "replace_witness_stale",
        "storage_recovery_required",
        "storage_rotate_failed",
    }
) | STEAM_PREPARATION_REJECTION_CODES


WORKER_ERROR_CODES = frozenset(
    {
        "build_busy",
        "build_failed",
        "build_namespace_source_mismatch",
        "build_source_link_outside",
        "build_source_unavailable",
        "build_stage_unavailable",
        # PR #537: multi-client launch. Before spawning client K the worker
        # waits for the server to record client K-1's connection; the bounded
        # wait (time left in the run) ran out, or the previous client process
        # died before its connection appeared.
        "client_connect_timeout",
        "internal_failure",
        "operation_cancelled",
        "readiness_failed",
        "request_integrity_failed",
        "run_not_adoptable",
        "run_stop_failed",
        "runtime_policy_invalid",
        "project_attestation_artifact_missing",
        "project_attestation_initialization_missing",
        "project_attestation_unverifiable",
        "starting_timeout",
        "worker_failed",
        "worker_identity_failed",
        "worker_start_timeout",
    }
) | PRE_ADMISSION_REJECTION_CODES | LIFECYCLE_REJECTION_CODES | dayz_test_readiness.READINESS_ERROR_CODES


# fb-20261205-235636-5930. How long the worker waits for the answer to the start of a server, and for its ack: the
# bound that the lifecycle CLI gives a start (native-launchers/dayz-test-v1/src/app_main.py, its deadline for "start"),
# from the first start. The sealed launcher ends each lifecycle child after 20 s and answers broker_child_failed for it,
# while the daemon goes on with the start. Past this bound the worker stops the run and ends with worker_start_timeout.
START_ANSWER_WAIT_S = 235.0
# How often the worker reads the status while the daemon goes on with that start, and while an ack that got no answer
# waits there. A start or an ack asked while the first goes on waits in the daemon for its operation lock, and holds it,
# once its turn comes, ahead of what the worker asks next: the worker asks for a commit again only once the status shows
# the run RUNNING, for a direct start not at all, and for an ack not at all.
START_STATUS_POLL_S = 2.0

# PR #537: multi-client launch (mode=multi/duo) staggers the clients. All of
# them use the same Steam account, and the server refuses a second login of
# that SteamID while the first is still pending (kick 179), so spawning them
# together leaves one connected player. Before spawning client K (K >= 2) the
# worker waits until the server's script log carries K-1 addon connect lines
# (`[DayZ_MCP] godmode on=... uid=... reason=connect`, the reliable signal on
# DayZ 1.30 where the RPT keeps "is connected" in memory).
# Budget rule: each client K >= 2 gets its own deadline, counted from when
# `_start` of client K-1 returned, of min(CLIENT_CONNECT_WAIT_CAP_S,
# server_wait_s); the server readiness probe and the earlier client starts
# never eat into it. The only shared budget is an explicit reserve: when the
# launch came from a build reservation (`starting_remaining_s`), that
# remaining_s caps every per-client deadline from the reservation commit, so
# a reservation never overruns its own window.
# A connection buys a short pause (CLIENT_CONNECT_PAUSE_S) before the next
# spawn; a wait that runs out fails the attempt with client_connect_timeout.
# The lifecycle status is checked about every CLIENT_CONNECT_STATUS_POLL_S
# (not on every log poll) to fail early when the run is gone or the previous
# client is dead.
CLIENT_CONNECT_WAIT_CAP_S = 60.0
CLIENT_CONNECT_POLL_S = 0.5
CLIENT_CONNECT_STATUS_POLL_S = 2.0
CLIENT_CONNECT_PAUSE_S = 1.0
_CLIENT_CONNECT_LINE = re.compile(
    br"\[DayZ_MCP\] godmode on=[01] uid=[0-9]+ reason=connect\b"
)


_BUILD_COMPLETED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "dayz_test_build_completed", default=False
)


class DayzTestWorkerError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        run_id: str | None = None,
        cleanup_degraded: bool = False,
        attempt_run_id: str | None = None,
        launch_operation_id: str | None = None,
        attestation: dict[str, object] | None = None,
        storage_recovery_reason: str | None = None,
        storage_recovery_hint: str | None = None,
        build_completed: bool = False,
    ) -> None:
        if code not in WORKER_ERROR_CODES or type(cleanup_degraded) is not bool:
            raise ValueError("invalid_worker_error")
        if cleanup_degraded and not isinstance(run_id, str):
            raise ValueError("invalid_worker_error")
        if attempt_run_id is not None and _UUID4.fullmatch(attempt_run_id) is None:
            raise ValueError("invalid_worker_error")
        if launch_operation_id is not None and (
            attempt_run_id is None or _UUID4.fullmatch(launch_operation_id) is None
        ):
            raise ValueError("invalid_worker_error")
        if (storage_recovery_reason is None) != (storage_recovery_hint is None):
            raise ValueError("invalid_worker_error")
        if storage_recovery_reason is not None and (
            storage_recovery_reason
            not in dayz_test_storage.STORAGE_RECOVERY_REASONS
            or storage_recovery_hint
            != dayz_test_storage.storage_recovery_hint(storage_recovery_reason)
        ):
            raise ValueError("invalid_worker_error")
        super().__init__(code)
        self.code = code
        self.run_id = run_id
        self.cleanup_degraded = cleanup_degraded
        # Independent of run_id. run_id stays null when cleanup succeeded.
        self.attempt_run_id = attempt_run_id
        self.launch_operation_id = launch_operation_id
        self.attestation = attestation
        # The declared storage refusal behind code, when the daemon named one.
        # Both or neither: a half pair is a malformed diagnostic.
        self.storage_recovery_reason = storage_recovery_reason
        self.storage_recovery_hint = storage_recovery_hint
        self.build_completed = build_completed is True


class Broker(Protocol):
    async def invoke(self, frame: bytes) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class WorkerRuntimePolicy:
    dev_root: str
    mod: str
    diag_executable: str
    game_directory: str
    mission_aliases: tuple[tuple[str, str], ...]
    mods_root: str
    build_temp_root: str
    # Optional per-project build gate: when set, build requests must name a
    # source directory with exactly this basename (case-insensitive).
    build_source_basename: str | None
    server_extra_args: tuple[str, ...] = ()
    client_extra_args: tuple[str, ...] = ()
    # Optional per-project retail server. Only a local absolute path named
    # DayZServer_x64.exe, without case.
    retail_server_executable: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerResult:
    exit_code: int
    run_id: str | None
    attestation: dict[str, object] | None = None
    build_completed: bool = False


def _failed(
    code: str = "worker_failed",
    *,
    run_id: str | None = None,
    cleanup_degraded: bool = False,
    attempt_run_id: str | None = None,
    launch_operation_id: str | None = None,
    attestation: dict[str, object] | None = None,
    storage_recovery_reason: str | None = None,
    storage_recovery_hint: str | None = None,
    build_completed: bool = False,
) -> DayzTestWorkerError:
    return DayzTestWorkerError(
        code,
        run_id=run_id,
        cleanup_degraded=cleanup_degraded,
        attempt_run_id=attempt_run_id,
        launch_operation_id=launch_operation_id,
        attestation=attestation,
        storage_recovery_reason=storage_recovery_reason,
        storage_recovery_hint=storage_recovery_hint,
        build_completed=build_completed or _BUILD_COMPLETED.get(),
    )


def _storage_recovery_pair(result: object) -> tuple[str, str] | None:
    """The daemon's storage refusal diagnostics, when they are consistent.

    A pair that names no declared refusal, or whose guidance is not the
    canonical text for its token, is malformed: the legacy collapse without
    diagnostics is the answer then, never a half-validated pair.
    """
    if not isinstance(result, dict):
        return None
    reason = result.get("storage_recovery_reason")
    hint = result.get("storage_recovery_hint")
    if not isinstance(reason, str) or not isinstance(hint, str):
        return None
    if hint != dayz_test_storage.storage_recovery_hint(reason):
        return None
    return reason, hint


def _failure_after_cleanup(
    error: BaseException,
    *,
    run_id: str | None,
    cleanup_degraded: bool,
    attempt_run_id: str | None = None,
    launch_operation_id: str | None = None,
) -> DayzTestWorkerError:
    attestation = (
        error.attestation if isinstance(error, DayzTestWorkerError) else None
    )
    recovery = (
        (error.storage_recovery_reason, error.storage_recovery_hint)
        if isinstance(error, DayzTestWorkerError)
        and error.storage_recovery_reason is not None
        else None
    )
    completed = (
        error.build_completed if isinstance(error, DayzTestWorkerError) else False
    )
    if isinstance(error, DayzTestWorkerError):
        if error.attempt_run_id is not None:
            attempt_run_id = error.attempt_run_id
        if error.launch_operation_id is not None:
            launch_operation_id = error.launch_operation_id
        if error.cleanup_degraded:
            # A degraded cleanup keeps its own code and run id, and still carries
            # the attempt context so the caller correlates exactly (c8c7).
            return _failed(
                error.code,
                run_id=error.run_id,
                cleanup_degraded=True,
                attempt_run_id=attempt_run_id,
                launch_operation_id=(
                    launch_operation_id if attempt_run_id is not None else None
                ),
                attestation=attestation,
                storage_recovery_reason=None if recovery is None else recovery[0],
                storage_recovery_hint=None if recovery is None else recovery[1],
                build_completed=completed,
            )
        code = error.code
    elif isinstance(error, asyncio.CancelledError):
        code = "operation_cancelled"
    else:
        code = "worker_failed"
    return _failed(
        code,
        run_id=run_id if cleanup_degraded else None,
        cleanup_degraded=cleanup_degraded,
        attempt_run_id=attempt_run_id,
        launch_operation_id=launch_operation_id,
        attestation=attestation,
        storage_recovery_reason=None if recovery is None else recovery[0],
        storage_recovery_hint=None if recovery is None else recovery[1],
        build_completed=completed,
    )


def _local_path(value: object) -> bool:
    if not isinstance(value, str) or not 3 <= len(value) <= 520:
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


_BUILD_SOURCE_BASENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


def valid_retail_server_executable(value: object) -> bool:
    """A local absolute path whose file name is DayZServer_x64.exe, without case."""
    return (
        _local_path(value)
        and ntpath.basename(str(value)).casefold() == "dayzserver_x64.exe"
    )


def _valid_build_source_basename(value: object) -> bool:
    if value is None:
        return True
    return type(value) is str and _BUILD_SOURCE_BASENAME.fullmatch(value) is not None


MAX_EXTRA_ARGS = 32
MAX_EXTRA_ARG_LENGTH = 256
_EXTRA_ARG = re.compile(
    r"-[A-Za-z][A-Za-z0-9_]{0,63}(?:=[!#-~]+)?|[A-Za-z][A-Za-z0-9_]{0,63}=[!#-~]+"
)
# -par=FILE reads more arguments from that file, which this filter does not see.
_MANAGED_ARG_NAMES = frozenset({"par", "x", "y"})
_MANAGED_ARG_PREFIXES = (
    "config",
    "connect",
    "filepatching",
    "mission",
    "mod",
    "name",
    "nopause",
    "port",
    "profiles",
    "server",
    "servermod",
    "startnavmeshdataserver",
    "storage",
    "window",
)


def valid_extra_args(value: object) -> bool:
    """Host-policy arguments: bounded, printable ASCII, never a managed flag."""
    if type(value) not in (list, tuple) or len(value) > MAX_EXTRA_ARGS:
        return False
    names: set[str] = set()
    for item in value:
        if (
            type(item) is not str
            or not 1 <= len(item) <= MAX_EXTRA_ARG_LENGTH
            or _EXTRA_ARG.fullmatch(item) is None
        ):
            return False
        name = item.lstrip("-").split("=", 1)[0].casefold()
        if (
            name in _MANAGED_ARG_NAMES
            or name.startswith(_MANAGED_ARG_PREFIXES)
            or name in names
        ):
            return False
        names.add(name)
    return True


_REQUIRED_MISSION_ALIASES = frozenset({"chernarus", "livonia", "sakhal"})


def runtime_policy_acceptable(runtime: WorkerRuntimePolicy) -> bool:
    """Semantic runtime rules shared with the sealed bundle accessor.

    Required mission aliases, absolute local paths, and the build-source
    basename. A dictionary of aliases is not enough: the worker refuses the
    same document the accessor must refuse.
    """
    aliases = dict(runtime.mission_aliases)
    return (
        type(runtime) is WorkerRuntimePolicy
        and _REQUIRED_MISSION_ALIASES.issubset(aliases)
        and all(type(key) is str and key for key in aliases)
        and len(aliases) == len(runtime.mission_aliases)
        and all(
            _local_path(path)
            for path in (
                runtime.dev_root,
                runtime.diag_executable,
                runtime.game_directory,
                runtime.mods_root,
                runtime.build_temp_root,
                *aliases.values(),
            )
        )
        and _valid_build_source_basename(runtime.build_source_basename)
        and (
            runtime.retail_server_executable is None
            or valid_retail_server_executable(runtime.retail_server_executable)
        )
        and type(runtime.server_extra_args) is tuple
        and type(runtime.client_extra_args) is tuple
        and valid_extra_args(runtime.server_extra_args)
        and valid_extra_args(runtime.client_extra_args)
    )


_WORKER_RUNTIME_PROJECT_KEYS = frozenset(
    {
        "build_source_basename",
        "build_temp_root",
        "dev_root",
        "diag_executable",
        "game_directory",
        "mission_aliases",
        "mod",
        "mods_root",
    }
)

_WORKER_RUNTIME_EXTRA_ARGS_KEYS = frozenset({"client_extra_args", "server_extra_args"})
_WORKER_RUNTIME_OPTIONAL_KEYS = _WORKER_RUNTIME_EXTRA_ARGS_KEYS | {
    "retail_server_executable"
}


def worker_runtime_from_document(
    document: object, mod: str, dev_root: str
) -> WorkerRuntimePolicy:
    """Closed worker-runtime document shared by the bundle and the bootstrap.

    Required keys, unknown keys, and the semantic rules in
    ``runtime_policy_acceptable`` are one decision. A missing
    ``build_source_basename`` is a refusal, not an implicit null. The public
    preflight maps this error to ``runtime_policy_invalid``.
    """
    if (
        type(document) is not dict
        or set(document) != {"format_version", "projects"}
        or type(document.get("format_version")) is not int
        or document["format_version"] != 1
        or type(document.get("projects")) is not list
        or not 1 <= len(document["projects"]) <= 128
    ):
        raise ValueError("worker_runtime_invalid")
    seen: set[tuple[str, str]] = set()
    selected: WorkerRuntimePolicy | None = None
    for item in document["projects"]:
        if type(item) is not dict or not (
            _WORKER_RUNTIME_PROJECT_KEYS
            <= set(item)
            <= _WORKER_RUNTIME_PROJECT_KEYS | _WORKER_RUNTIME_OPTIONAL_KEYS
        ):
            raise ValueError("worker_runtime_invalid")
        # The builder writes an extra-args list only when it is non-empty.
        for key in _WORKER_RUNTIME_EXTRA_ARGS_KEYS & set(item):
            if type(item[key]) is not list or not item[key] or not valid_extra_args(item[key]):
                raise ValueError("worker_runtime_invalid")
        if "retail_server_executable" in item and not valid_retail_server_executable(
            item["retail_server_executable"]
        ):
            raise ValueError("worker_runtime_invalid")
        if type(item["mod"]) is not str or not item["mod"]:
            raise ValueError("worker_runtime_invalid")
        if type(item["dev_root"]) is not str:
            raise ValueError("worker_runtime_invalid")
        identity = (item["mod"].casefold(), item["dev_root"].casefold())
        if identity in seen:
            raise ValueError("worker_runtime_invalid")
        seen.add(identity)
        aliases = item["mission_aliases"]
        if type(aliases) is not dict or any(
            type(key) is not str or not key or type(path) is not str
            for key, path in aliases.items()
        ):
            raise ValueError("worker_runtime_invalid")
        if not _REQUIRED_MISSION_ALIASES.issubset(aliases):
            raise ValueError("worker_runtime_invalid")
        if not _valid_build_source_basename(item["build_source_basename"]):
            raise ValueError("worker_runtime_invalid")
        policy = WorkerRuntimePolicy(
            dev_root=item["dev_root"],
            mod=item["mod"],
            diag_executable=item["diag_executable"],
            game_directory=item["game_directory"],
            mission_aliases=tuple(sorted(aliases.items())),
            mods_root=item["mods_root"],
            build_temp_root=item["build_temp_root"],
            build_source_basename=item["build_source_basename"],
            server_extra_args=tuple(item.get("server_extra_args", ())),
            client_extra_args=tuple(item.get("client_extra_args", ())),
            retail_server_executable=item.get("retail_server_executable"),
        )
        if not runtime_policy_acceptable(policy):
            raise ValueError("worker_runtime_invalid")
        if item["mod"] == mod and item["dev_root"] == dev_root:
            selected = policy
    if selected is None:
        raise ValueError("worker_runtime_invalid")
    return selected


def _validate_runtime(
    runtime: WorkerRuntimePolicy,
    parsed: dayz_test_request.ParsedDayzTestRequest,
) -> WorkerRuntimePolicy:
    if (
        not runtime_policy_acceptable(runtime)
        or runtime.dev_root != parsed.payload.get("dev_root")
        or runtime.mod != parsed.payload.get("mod")
    ):
        raise _failed("runtime_policy_invalid")
    return runtime


def _canonical(value: dict[str, object]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _new_id(id_fn: Callable[[], str]) -> str:
    value = id_fn()
    if not isinstance(value, str) or _UUID4.fullmatch(value) is None:
        raise _failed("worker_identity_failed")
    return value


def _mission(payload: dict[str, object], runtime: WorkerRuntimePolicy) -> str:
    value = payload.get("mission")
    if isinstance(value, str) and value in dict(runtime.mission_aliases):
        return dict(runtime.mission_aliases)[value]
    if not _local_path(value):
        raise _failed("runtime_policy_invalid")
    return str(value)


def _mod_path(value: object, runtime: WorkerRuntimePolicy) -> str:
    # M15: one implementation of the rule, not two. The seal that decides
    # whether storage_1 rotates and the argv the engine receives must never
    # be able to disagree about which folder a mod entry names, so the argv
    # side delegates instead of mirroring (the defect class of ficha 9d46).
    try:
        return dayz_test_storage.normalize_mod_path(value, runtime.mods_root)
    except dayz_test_storage.StorageError:
        raise _failed("runtime_policy_invalid") from None


def _override(payload: dict[str, object]) -> bool:
    return payload.get("project_mod_override") is True or bool(payload.get("mod_dir"))


def _shared_project_mod(
    payload: dict[str, object], runtime: WorkerRuntimePolicy
) -> str | None:
    if _override(payload):
        return None
    project_mod = "@" + runtime.mod
    project_identity = _mod_path(project_mod, runtime).casefold()
    if any(
        _mod_path(value, runtime).casefold() == project_identity
        for value in payload.get("server_only_mods", [])
    ):
        return None
    return project_mod


def _mod_entries(payload: dict[str, object], runtime: WorkerRuntimePolicy) -> list[str]:
    try:
        dayz_test_request.validate_server_only_mods(payload, runtime.mods_root)
    except ValueError:
        raise _failed("request_integrity_failed") from None
    values = [*list(payload.get("base_mods", []))]
    project_mod = _shared_project_mod(payload, runtime)
    if project_mod is not None:
        values.append(project_mod)
    isolated = payload.get("mod_dir")
    if isinstance(isolated, str) and isolated:
        values.append(isolated)
    values.extend(list(payload.get("extra_mods", [])))
    return [_mod_path(value, runtime) for value in values]


def _reject_override_alias(payload: dict[str, object], runtime: WorkerRuntimePolicy) -> None:
    dayz_test_request.reject_original_project_directory(payload, runtime.mods_root)


def _mods(payload: dict[str, object], runtime: WorkerRuntimePolicy) -> str:
    return ";".join(_mod_entries(payload, runtime))


def _accredited_shared_root(payload: dict[str, object]) -> Path | None:
    """The lock directory the daemon hashed into the sealed request.

    Omission keeps the historical lookup. A present value that is not an
    absolute normalized path is rejected before any build lock is taken.
    """
    if "shared_lock_root" not in payload:
        return None
    value = payload.get("shared_lock_root")
    if (
        not isinstance(value, str)
        or not value
        or "\x00" in value
        or not ntpath.isabs(value)
        or ntpath.normpath(value) != value
    ):
        raise _failed("request_integrity_failed")
    from pathlib import Path

    return Path(value)


def _accredited_build_lock_wait_s(payload: dict[str, object]) -> float:
    """The wait the daemon hashed into the sealed request.

    Omission keeps the historical 15 minutes. The worker does not read
    ``DAYZ_MCP_BUILD_LOCK_WAIT_S``: that variable never reaches the private
    worker environment.
    """
    if "build_lock_wait_s" not in payload:
        return 15 * 60
    value = payload.get("build_lock_wait_s")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value < 0
        or value != value
        or value == float("inf")
    ):
        raise _failed("request_integrity_failed")
    return float(value)


@dataclass
class _ConnectLogState:
    offset: int = 0
    pending: bytes = b""
    matches: int = 0


class _ConnectLogCounter:
    """Cumulative count of addon connect lines in the server script logs.

    Every `script*.log` in the server profiles folder counts (crash logs and
    any other log are ignored). State is kept per file identity and byte
    offset: a line split across two writes is counted once when its newline
    arrives, and a rotation that renames the live script log keeps its count
    instead of losing or double-counting it.

    `seed_baseline()` marks every log already present as history without
    reading its bytes: its size becomes the starting offset, and a log that
    could not be stat'ed then is remembered by name (until it gets an offset) so its old lines are
    never rescanned from zero once it becomes readable.
    """

    def __init__(self, server_profiles: str) -> None:
        self._directory = server_profiles
        self._files: dict[tuple[object, ...], _ConnectLogState] = {}
        self._retired = 0
        # Names that could not be stat'ed when the baseline was seeded. A name
        # leaves the set as soon as its file gets an offset, so a later file
        # that reuses the name (rotation) is read from its start.
        self._unreadable_seeded: set[str] = set()

    @staticmethod
    def _is_script_log(name: str) -> bool:
        folded = name.casefold()
        return folded.startswith("script") and folded.endswith(".log")

    @staticmethod
    def _identity(path: str, name: str) -> tuple[object, ...]:
        try:
            info = os.stat(path)
        except OSError:
            return ("name", name)
        inode = int(getattr(info, "st_ino", 0))
        if inode:
            return ("id", int(info.st_dev), inode)
        return ("name", name)

    def _script_log_names(self) -> list[str]:
        try:
            return sorted(
                name
                for name in os.listdir(self._directory)
                if self._is_script_log(name)
            )
        except OSError:
            return []

    def seed_baseline(self) -> None:
        """Record the logs already present as history, sizes only, no reads."""
        names = self._script_log_names()
        for name in names:
            path = ntpath.join(self._directory, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                # Unreadable now: `_unreadable_seeded` keeps its old bytes from
                # counting if it becomes readable on a later poll.
                self._unreadable_seeded.add(name)
                continue
            self._files[self._identity(path, name)] = _ConnectLogState(offset=size)

    def count(self) -> int:
        names = self._script_log_names()
        live: set[tuple[object, ...]] = set()
        for name in names:
            path = ntpath.join(self._directory, name)
            identity = self._identity(path, name)
            live.add(identity)
            state = self._files.get(identity)
            if state is None and name in self._unreadable_seeded:
                # Present when the baseline was seeded but not readable then:
                # jump to its current size instead of replaying its history.
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                self._files[identity] = _ConnectLogState(offset=size)
                self._unreadable_seeded.discard(name)
                continue
            if state is None:
                state = _ConnectLogState()
                self._files[identity] = state
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size < state.offset:
                # The same file was truncated in place: keep what it gave.
                self._retired += state.matches
                state.offset = 0
                state.pending = b""
                state.matches = 0
            if size <= state.offset:
                continue
            try:
                with open(path, "rb") as handle:
                    handle.seek(state.offset)
                    chunk = handle.read(size - state.offset)
            except OSError:
                continue
            if not chunk:
                continue
            state.offset += len(chunk)
            buffer = state.pending + chunk
            lines = buffer.split(b"\n")
            state.pending = lines[-1]
            for line in lines[:-1]:
                if _CLIENT_CONNECT_LINE.search(line) is not None:
                    state.matches += 1
        for identity in list(self._files):
            if identity not in live:
                self._retired += self._files.pop(identity).matches
        return self._retired + sum(state.matches for state in self._files.values())


def _server_profiles_directory(
    payload: dict[str, object], runtime: WorkerRuntimePolicy
) -> str:
    """The server profile folder, where the server's script logs live."""
    from dayz_mcp.server_cli import profile_leaf_name

    server_root = ntpath.join(
        runtime.dev_root,
        dayz_test_modes.role_profile_root("server") or "_server",
    )
    profile_name = profile_leaf_name(_request_instance_token(payload))
    return ntpath.join(server_root, profile_name)


async def _wait_for_client_connection(
    *,
    probe: Callable[[str], int],
    server_profiles: str,
    wanted: int,
    baseline: int,
    timeout_s: float,
    pause_s: float,
    poll_s: float,
    cancelled: Callable[[], bool],
    broker: Broker,
    run_id: str,
    previous_role: str,
    status_poll_s: float = CLIENT_CONNECT_STATUS_POLL_S,
) -> None:
    """Wait until `probe` reports `wanted` new connections from `baseline`.

    Respects cancellation, fails with client_connect_timeout when the bounded
    deadline runs out or when the status proves the previous client can no
    longer connect (its run is gone, or the verified client_diagnostics row
    says it is dead), and sleeps `pause_s` once the connection is recorded.
    The lifecycle status is asked at most once every `status_poll_s` and
    never once the deadline has run out; the cheaper local log probe keeps
    its own `poll_s` cadence.
    """
    clock = asyncio.get_running_loop().time
    deadline = clock() + max(0.0, float(timeout_s))
    step = max(0.01, float(poll_s))
    status_step = max(0.01, float(status_poll_s))
    next_status = clock()
    pause_step = 0.05
    seen_alive = False
    while True:
        if cancelled():
            raise asyncio.CancelledError
        current = probe(server_profiles)
        if type(current) is not int:
            raise _failed("internal_failure")
        if current - baseline >= wanted:
            break
        if cancelled():
            raise asyncio.CancelledError
        now = clock()
        # Cheap early exit: the previous client is gone (dead, or its run is
        # no longer RUNNING), so its connection line is never coming.
        if now >= next_status and now < deadline:
            next_status = now + status_step
            try:
                status = await _lifecycle(broker, "status", run_id=run_id)
            except DayzTestWorkerError:
                status = None
            if status is not None:
                gone, seen_alive = _previous_client_gone(
                    status, run_id, previous_role, seen_alive
                )
                if gone:
                    raise _failed("client_connect_timeout")
            if cancelled():
                raise asyncio.CancelledError
        remaining = deadline - clock()
        if remaining <= 0.0:
            raise _failed("client_connect_timeout")
        if cancelled():
            raise asyncio.CancelledError
        await asyncio.sleep(min(step, remaining))
    if cancelled():
        raise asyncio.CancelledError
    if pause_s > 0.0:
        pause_until = clock() + float(pause_s)
        while True:
            if cancelled():
                raise asyncio.CancelledError
            left = pause_until - clock()
            if left <= 0.0:
                break
            await asyncio.sleep(min(pause_step, left))
        if cancelled():
            raise asyncio.CancelledError


def _previous_client_gone(
    status: dict[str, object],
    run_id: str,
    previous_role: str,
    seen_alive: bool,
) -> tuple[bool, bool]:
    """Whether the lifecycle status proves `previous_role` can no longer connect.

    Reads the run's own row on the status:
    * a missing row or a run that is not RUNNING (reaped EXITED after every
      process died, STOPPING, ...) fails at once;
    * a `client_diagnostics` entry for `previous_role` with `current is True`
      and `state == "dead"` fails at once, even if the client died before the
      first poll (the entry is identity-verified by the lifecycle, so a
      recycled PID cannot look dead);
    * only when the row carries no `client_diagnostics` list (minimal fakes)
      it falls back to the manifest processes via `_running_role_pids`, where
      a process seen alive and then vanished also fails.
    """
    runs = status.get("runs")
    if not isinstance(runs, list):
        # An error answer (broker_child_failed, a lifecycle timeout, ...) says
        # nothing about the client: keep waiting, as the other readers of
        # status["runs"] in this module do.
        return False, seen_alive
    matching = [
        item
        for item in runs
        if isinstance(item, dict) and item.get("run_id") == run_id
    ]
    if len(matching) != 1:
        return True, seen_alive
    row = matching[0]
    if row.get("state") != "RUNNING":
        return True, seen_alive
    diagnostics = row.get("client_diagnostics")
    if isinstance(diagnostics, list):
        for entry in diagnostics:
            if (
                isinstance(entry, dict)
                and entry.get("role") == previous_role
                and entry.get("current") is True
                and entry.get("state") == "dead"
            ):
                return True, seen_alive
        return False, seen_alive
    pids = _running_role_pids(status, run_id, previous_role)
    if pids:
        return False, True
    if pids is not None and seen_alive:
        return True, seen_alive
    return False, seen_alive


def _request_instance_token(payload: dict[str, object]) -> str | None:
    """The accredited request's token, or None when the request omits it.
    """
    from dayz_mcp.server_cli import InstanceSelectionError, profile_leaf_name

    if "instance_token" not in payload or payload.get("instance_token") is None:
        return None
    try:
        profile_leaf_name(payload.get("instance_token"))
    except InstanceSelectionError:
        raise _failed("request_integrity_failed") from None
    token = payload.get("instance_token")
    if not isinstance(token, str):
        raise _failed("request_integrity_failed")
    return token


def _start_core(
    payload: dict[str, object],
    runtime: WorkerRuntimePolicy,
    *,
    role: str,
    run_id: str | None,
) -> dict[str, object]:
    _reject_override_alias(payload, runtime)
    mission = _mission(payload, runtime)
    # 37da: the root follows the role, so each client keeps its own profiles
    # folder (its own RPT and script log) beside the others. From ficha 37da
    # fase 3 the K-th client is `clientK` in `_clientK`, generated by
    # dayz_test_modes.role_profile_root.
    from dayz_mcp.server_cli import profile_leaf_name

    role_root = dayz_test_modes.role_profile_root(role)
    server_root = ntpath.join(runtime.dev_root, dayz_test_modes.role_profile_root("server") or "_server")
    client_root = ntpath.join(runtime.dev_root, dayz_test_modes.role_profile_root("client") or "_client")

    # The sealed request carries the selector. The worker environment does not.
    profile_name = profile_leaf_name(_request_instance_token(payload))
    server_profiles = ntpath.join(server_root, profile_name)
    client_profiles = ntpath.join(client_root, profile_name)
    mod_string = _mods(payload, runtime)
    port = int(payload["port"])
    retail_server = role == "server" and payload.get("server_executable") == "retail"
    if role == "server":
        if retail_server:
            if runtime.retail_server_executable is None:
                raise _failed("runtime_policy_invalid")
            executable = runtime.retail_server_executable
            prefix: list[str] = []
        else:
            executable = runtime.diag_executable
            prefix = ["-server"]
        argv = [
            executable,
            *prefix,
            "-config=" + ntpath.join(server_root, "serverDZ.cfg"),
            "-profiles=" + server_profiles,
            "-mission=" + mission,
            "-mod=" + mod_string,
        ]
        if not payload["no_file_patching"]:
            argv.append("-filePatching")
        if payload.get("navmesh_data_server", False):
            argv.append("-startNavmeshDataServer")
        # Only an explicit true. An older sealed request omits the key.
        if payload.get("server_adminlog") is True:
            argv.append("-adminlog")
        argv.append(f"-port={port}")
        server_mods = [
            *list(payload.get("server_mods", [])),
            *list(payload.get("server_only_mods", [])),
        ]
        if server_mods:
            argv.append(
                "-serverMod="
                + ";".join(_mod_path(value, runtime) for value in server_mods)
            )
        argv.extend(runtime.server_extra_args)
        profiles = server_profiles
    elif dayz_test_modes.is_client_role(role):
        # 37da: every client is the same DayZDiag client on the same server, with
        # its own profiles root and its own -name, so N clients run as N
        # connected players with N identities. Each announces the peer its role
        # names (peer=clientK, read from the dayz_mcp.json the daemon writes into
        # <dev_root>\_clientK\<leaf>), so the harness drives all of them with the
        # same client verbs.
        index = dayz_test_modes.client_role_index(role) or 1
        profiles = ntpath.join(
            runtime.dev_root, role_root or "_client", profile_name
        )
        name = dayz_test_modes.player_name_for(str(payload["player_name"]), index)
        argv = [
            runtime.diag_executable,
            "-mod=" + mod_string,
            "-connect=" + str(payload.get("connect_host") or "127.0.0.1"),
            f"-port={port}",
            "-profiles=" + profiles,
            "-name=" + name,
            "-window",
            f"-x={int(payload['width'])}",
            f"-y={int(payload['height'])}",
            "-noPause",
        ]
        if not payload["no_file_patching"]:
            argv.append("-filePatching")
        argv.extend(runtime.client_extra_args)
    elif role == "offline":
        argv = [
            runtime.diag_executable,
            "-mod=" + mod_string,
            "-mission=" + mission,
            "-profiles=" + client_profiles,
            "-window",
            f"-x={int(payload['width'])}",
            f"-y={int(payload['height'])}",
        ]
        if not payload["no_file_patching"]:
            argv.append("-filePatching")
        profiles = client_profiles
    else:
        raise _failed("runtime_policy_invalid")
    witness = payload.get("replace_if_not_polling_since")
    core: dict[str, object] = {
        "argv": argv,
        "cwd": (
            ntpath.dirname(runtime.retail_server_executable)
            if retail_server
            else runtime.game_directory
        ),
        "label": f"@{runtime.mod} {role}",
        "mission": mission,
        "mod": "@" + runtime.mod,
        "profiles": profiles,
        "role": role,
        "window_style": "normal",
    }
    if dayz_test_modes.is_player_role(role):
        core["auto_remediate_steam"] = payload.get("auto_remediate_steam", False)
    if run_id is not None:
        core["run_id"] = run_id
        # 79e2. Only the client relaunch over a live run can supersede a
        # process, so only it carries the witness of the gate that authorised
        # it. A launch that creates its own run has nothing to supersede, and
        # the key would only widen the bytes the launch hash covers.
        if role == "client" and type(witness) is int:
            core["replace_if_not_polling_since"] = witness
    elif role in {"server", "offline"}:
        # M15. Only a launch that CREATES its run hands the engine a fresh
        # mission storage; a client, or an offline that extends a run, attaches
        # to a tree the engine already chose. The seal is added before _start
        # hashes the core, so launch_request_sha256 covers it.
        core["storage_seal"] = _modset_seal(payload, runtime)
        # Only an opt-in that is not at its default widens these bytes.
        if payload.get("storage_policy") == "keep":
            core["storage_policy"] = "keep"
        if role == "server" and payload.get("no_bridge") is True:
            core["no_bridge"] = True
    return core

def _modset_seal(
    payload: dict[str, object], runtime: WorkerRuntimePolicy
) -> str:
    """The fingerprint of the mod set this launch is about to hand the engine.

    Computed here because this is the only layer that holds both the request
    payload and the runtime policy, and it travels INSIDE the sealed launch
    request. It is not applied here: rotating before the daemon has admitted the
    launch could rename the storage of a run that was alive and that the daemon
    was about to protect with active_run_exists (Codex F-01). The daemon rotates,
    after every admission and before it spawns anything.
    """
    try:
        return dayz_test_storage.modset_seal(
            dayz_test_storage.modset_roles(
                base_mods=list(payload.get("base_mods", [])),
                project_mod=_shared_project_mod(payload, runtime),
                extra_mods=list(payload.get("extra_mods", [])),
                server_mods=list(payload.get("server_mods", [])),
                mods_root=runtime.mods_root,
                server_only_mods=list(payload.get("server_only_mods", [])),
            )
        )
    except dayz_test_storage.StorageError:
        raise _failed("runtime_policy_invalid") from None


def _selected_attestation(
    policies: tuple[dayz_test_request.RequestProjectPolicy, ...],
    payload: dict[str, object],
) -> dayz_test_attestation.ProjectAttestation | None:
    for policy in policies:
        if policy.mod == payload.get("mod") and policy.dev_root == payload.get("dev_root"):
            return policy.attestation
    return None


def _effective_directories(
    payload: dict[str, object], runtime: WorkerRuntimePolicy
) -> tuple[str, ...]:
    """Directories the requested roles actually load, including -serverMod."""
    directories = list(_mod_entries(payload, runtime))
    if payload.get("mode") in dayz_test_modes.SERVER_MODES:
        directories.extend(
            _mod_path(value, runtime)
            for value in (
                *list(payload.get("server_mods", [])),
                *list(payload.get("server_only_mods", [])),
            )
        )
    return tuple(directories)


def _capture_role_boundary(
    attestation: dayz_test_attestation.ProjectAttestation,
    payload: dict[str, object],
    runtime: WorkerRuntimePolicy,
    role: str,
) -> dict[str, tuple[int, bool]]:
    filenames = tuple(
        requirement.filename
        for requirement in attestation.initialization
        if requirement.role == role and requirement.filename is not None
    )
    return dayz_test_attestation.capture_log_boundaries(
        dayz_test_attestation.profile_directory(
            runtime.dev_root, role, _request_instance_token(payload)
        ),
        filenames,
    )


def _remote_client_without_run(payload: dict[str, object]) -> bool:
    """A client-only launch with no local run that connects to a remote host.

    The request parser (#365) admits mode=client without run_id only when
    connect_host is not loopback. That launch creates its own client run.
    """
    if payload.get("mode") != "client" or payload.get("run_id") is not None:
        return False
    host = payload.get("connect_host")
    if not isinstance(host, str) or not host:
        return False
    return not dayz_test_request._is_loopback_connect_host(host)


def _client_needs_local_run(payload: dict[str, object]) -> bool:
    """mode=client with no run_id and a loopback (or default) connect host."""
    return (
        payload.get("mode") == "client"
        and payload.get("run_id") is None
        and not payload.get("kill")
        and not _remote_client_without_run(payload)
    )


def assess_preflight(
    payload: dict[str, object],
    runtime: WorkerRuntimePolicy,
    attestation: dayz_test_attestation.ProjectAttestation | None,
) -> dict[str, object] | None:
    """Checks shared with the host that do not need the box or a child process.

    Mission resolution and the build-source basename gate run here. Asset
    traversal does not. Attestation artifacts are read only when no build was
    requested; a future build stays pending, and initialization is always
    pending because preflight does not start the role.
    """
    _mission(payload, runtime)
    _reject_override_alias(payload, runtime)
    # Same verdict as the launch: a client with no local run may only create a
    # client-only run when it connects to a remote server (#365 remote_connect).
    if _client_needs_local_run(payload):
        raise _failed()
    required = runtime.build_source_basename
    if payload.get("build") and required is not None:
        source = str(payload.get("source"))
        if ntpath.basename(ntpath.normpath(source)).casefold() != required.casefold():
            raise _failed("build_source_unavailable")
    if attestation is None:
        return None
    pending_artifacts = bool(payload.get("build"))
    artifact_status, artifacts = dayz_test_attestation.verify_artifacts(
        attestation,
        _effective_directories(payload, runtime),
        pending=pending_artifacts,
    )
    init_status, initialization = dayz_test_attestation.initialization_rows(
        attestation,
        mode=str(payload.get("mode")),
        dev_root=runtime.dev_root,
        boundaries_by_role={},
        pending=True,
        token=_request_instance_token(payload),
        clients=payload.get("clients"),
    )
    document = dayz_test_attestation.report(
        attestation,
        artifact_status=artifact_status,
        artifacts=artifacts,
        initialization_status=init_status,
        initialization=initialization,
    )
    code = dayz_test_attestation.failure_code(
        document["status"] if isinstance(document.get("status"), str) else "unverifiable",
        initialization_failed=False,
    )
    if code is not None:
        raise _failed(code, attestation=document)
    return document


def _attest_artifacts_or_raise(
    attestation: dayz_test_attestation.ProjectAttestation,
    payload: dict[str, object],
    runtime: WorkerRuntimePolicy,
) -> tuple[str, list[dict[str, object]]]:
    status, rows = dayz_test_attestation.verify_artifacts(
        attestation, _effective_directories(payload, runtime), pending=False
    )
    if status != "passed":
        init_status, initialization = dayz_test_attestation.initialization_rows(
            attestation,
            mode=str(payload.get("mode")),
            dev_root=runtime.dev_root,
            boundaries_by_role={},
            pending=True,
            token=_request_instance_token(payload),
            clients=payload.get("clients"),
        )
        document = dayz_test_attestation.report(
            attestation,
            artifact_status=status,
            artifacts=rows,
            initialization_status=init_status,
            initialization=initialization,
        )
        raise _failed(
            dayz_test_attestation.failure_code(status, initialization_failed=False)
            or "project_attestation_unverifiable",
            attestation=document,
        )
    return status, rows


async def _attest_initialization(
    attestation: dayz_test_attestation.ProjectAttestation,
    *,
    payload: dict[str, object],
    runtime: WorkerRuntimePolicy,
    artifact_status: str,
    artifacts: list[dict[str, object]],
    boundaries: dict[str, dict[str, int]],
    cancel_event: asyncio.Event | None,
) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + attestation.timeout_s
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError
        init_status, initialization = dayz_test_attestation.initialization_rows(
            attestation,
            mode=str(payload.get("mode")),
            dev_root=runtime.dev_root,
            boundaries_by_role=boundaries,
            pending=False,
            token=_request_instance_token(payload),
            clients=payload.get("clients"),
        )
        document = dayz_test_attestation.report(
            attestation,
            artifact_status=artifact_status,
            artifacts=artifacts,
            initialization_status=init_status,
            initialization=initialization,
        )
        if document["status"] == "passed":
            return document
        if document["status"] == "unverifiable" or asyncio.get_running_loop().time() >= deadline:
            code = dayz_test_attestation.failure_code(
                str(document["status"]) if document["status"] != "pending" else "failed",
                initialization_failed=init_status == "failed" or document["status"] != "unverifiable",
            )
            raise _failed(code or "project_attestation_initialization_missing", attestation=document)
        await asyncio.sleep(0.05)


async def _invoke(
    broker: Broker,
    kind: native_broker_protocol.BrokerKind,
    payload: dict[str, object],
    *,
    stdin: bytes = b"",
) -> dict[str, object]:
    try:
        result = await broker.invoke(
            native_broker_protocol.encode_request(kind, payload, stdin=stdin)
        )
    except BaseException as error:
        if isinstance(error, asyncio.CancelledError):
            raise
        raise _failed() from None
    if not isinstance(result, dict):
        raise _failed()
    return result


async def _lifecycle(
    broker: Broker,
    command: str,
    *,
    run_id: str | None,
    operation_id: str | None = None,
    request: bytes = b"",
) -> dict[str, object]:
    return await _invoke(
        broker,
        native_broker_protocol.BrokerKind.LIFECYCLE_CLI,
        {
            "command": command,
            "launch_operation_id": operation_id,
            "run_id": run_id,
        },
        stdin=request,
    )


def _successful_run(result: dict[str, object], run_id: str, state: str) -> bool:
    return (
        result.get("ok") is True
        and result.get("run_id") == run_id
        and result.get("state") == state
    )


# fb-20260918-165857-744a: a stop whose processes are already gone used to
# fail overall (run_stop_failed + cleanup_degraded) even when CIM later
# showed no DayZDiag. Treat that observed-gone outcome as success.
#
# fb-20261212-123521-3b07: these are answers to a *stop*, which is a release.
# An adopt that refuses with run_processes_gone is not one of them: see
# _adopt_processes_gone below, which retires the record instead of reading a
# refusal as a finished stop.
_ALREADY_GONE_ERRORS = frozenset(
    {
        "run_processes_gone",
        "run_not_found",
    }
)


def _run_already_gone(result: dict[str, object] | None, run_id: str) -> bool:
    if result is None:
        return False
    if result.get("state") == "EXITED" and result.get("run_id") in {run_id, None}:
        return True
    error = result.get("error")
    if error in _ALREADY_GONE_ERRORS:
        return True
    return result.get("stop_method") == "no_live_owned"


# fb-20261212-123521-3b07: the adopt of a run whose every process is gone
# answers run_processes_gone and adopts nothing. That refusal is not the stop
# this call has to deliver: the durable record is still RUNNING_IDLE, it still
# occupies the box, every session reads available_for.adopt over it, and its
# next adopt fails the same way. The worker therefore retires it through the
# lifecycle's own all-dead-or-foreign path (reap) and answers success only
# when that path reports the run EXITED (or the record gone).
def _adopt_processes_gone(result: dict[str, object] | None, run_id: str) -> bool:
    return (
        isinstance(result, dict)
        and result.get("error") == "run_processes_gone"
        and result.get("run_id") in {run_id, None}
    )


async def _retire_dead_run(broker: Broker, run_id: str) -> "WorkerResult":
    """Retire a run whose processes are all gone, then report the stop.

    Fail-closed: a reap the lifecycle refuses (a live or unreadable process of
    the run) keeps the record and this call fails, instead of publishing a
    finished stop over a box that is still occupied.
    """

    try:
        reaped = await _lifecycle(broker, "reap", run_id=run_id)
    except DayzTestWorkerError:
        reaped = None
    if isinstance(reaped, dict) and (
        _successful_run(reaped, run_id, "EXITED")
        or reaped.get("error") == "run_not_found"
    ):
        return WorkerResult(0, run_id)
    raise _failed("run_stop_failed", run_id=run_id, cleanup_degraded=True)


def _status_run_already_gone(status: dict[str, object], run_id: str) -> bool:
    runs = status.get("runs")
    if not isinstance(runs, list):
        return False
    matches = [
        item
        for item in runs
        if isinstance(item, dict) and item.get("run_id") == run_id
    ]
    if not matches:
        return True
    if len(matches) != 1:
        return False
    row = matches[0]
    if row.get("state") == "EXITED":
        return True
    processes = row.get("processes")
    if not isinstance(processes, list) or processes:
        return False
    return row.get("state") in {"UNRECONCILED", "STOPPING", "RUNNING_IDLE"}


async def _status_already_gone(broker: Broker, run_id: str) -> bool:
    try:
        status = await _lifecycle(broker, "status", run_id=run_id)
    except DayzTestWorkerError:
        return False
    return _status_run_already_gone(status, run_id)


def _lifecycle_rejection(result: object) -> str | None:
    """The reason the daemon gave, when it is one the worker may republish.

    Not the whole envelope: only a declared code. An undeclared one keeps the
    legacy collapse, so the daemon cannot widen this vocabulary by itself.
    """
    if not isinstance(result, dict):
        return None
    code = result.get("error")
    if not isinstance(code, str) or code not in LIFECYCLE_REJECTION_CODES:
        return None
    return code


def _pre_admission_rejection(result: dict[str, object]) -> str | None:
    # A named preparation refusal has created no run. Retrying it would repeat
    # the wait/repair and reset the absolute Steam budget. Post-commit settlement
    # carries run_id and must retain the normal cleanup path instead.
    code = result.get("error")
    if isinstance(code, str) and code in STEAM_PREPARATION_REJECTION_CODES and "run_id" not in result:
        return code
    if set(result) != {"error"}:
        return None
    code = result.get("error")
    if not isinstance(code, str) or code not in PRE_ADMISSION_REJECTION_CODES:
        return None
    return code


def _running_role_pids(
    result: dict[str, object], run_id: str, role: str
) -> frozenset[int] | None:
    runs = result.get("runs")
    if not isinstance(runs, list):
        return None
    matching = [
        item
        for item in runs
        if isinstance(item, dict) and item.get("run_id") == run_id
    ]
    if len(matching) != 1 or matching[0].get("state") != "RUNNING":
        return None
    processes = matching[0].get("processes")
    if not isinstance(processes, list):
        return None
    pids: list[int] = []
    for process in processes:
        if not isinstance(process, dict):
            return None
        if process.get("role") != role:
            continue
        pid = process.get("pid")
        if type(pid) is not int or pid <= 0 or pid in pids:
            return None
        pids.append(pid)
    return frozenset(pids)


def _unanswered(result: dict[str, object]) -> bool:
    """The launcher's answer for a lifecycle child that gave none (one it ended at its deadline), not the daemon's."""
    return result.get("ok") is False and result.get("error") == "broker_child_failed"


async def _launch_row(broker: Broker, run_id: str, operation_id: str) -> dict[str, object] | None:
    """The row of this launch on the status: the one row of its run, with its operation. None for anything else.

    The status never waits for the operation lock that the daemon holds for the whole start of a server, so it answers
    while that start goes on.
    """
    status = await _lifecycle(broker, "status", run_id=run_id)
    runs = status.get("runs")
    if not isinstance(runs, list):
        return None
    rows = [row for row in runs if isinstance(row, dict) and row.get("run_id") == run_id]
    if len(rows) != 1 or rows[0].get("launch_operation_id") != operation_id:
        return None
    return rows[0]


async def _launch_shown(broker: Broker, run_id: str, operation_id: str) -> str | None:
    """How the daemon shows this launch: "STARTING" past its reservation, "RUNNING", or None for anything else."""
    row = await _launch_row(broker, run_id, operation_id)
    if row is None:
        return None
    state = row.get("state")
    if state == "RUNNING":
        return "RUNNING"
    if state == "STARTING" and row.get("starting_phase") != "reserved":
        return "STARTING"
    return None


async def _stop_best_effort(broker: Broker, run_id: str) -> bool:
    try:
        result = await _lifecycle(broker, "stop", run_id=run_id)
    except BaseException:
        return False
    return _successful_run(result, run_id, "EXITED")


def _phase_envelope(
    phase: str, spawn: dict[str, object], payload: dict[str, object]
) -> bytes:
    body = {
        "start_envelope_version": 1,
        "start_phase": phase,
        "spawn_request": spawn,
        "shared_lock_root": str(payload.get("shared_lock_root") or ""),
        "build_lock_wait_s": payload.get("build_lock_wait_s", 0),
        "server_wait_s": payload.get("server_wait_s", 0),
        "launch_mode": payload.get("mode"),
    }
    return _canonical(body)


def _client_profiles_folder(
    core: dict[str, object], dev_root: str, role: str
) -> str | None:
    """Create `<dev_root>\\_clientK\\<leaf>` before that client starts.

    37da: every client beyond the first runs a bridge instance of its own, and
    the daemon writes its `dayz_mcp.json` (with `peer: "clientK"`) into the
    folder the process will use as `-profiles` -- but only if that folder's role
    root already exists, which is the same precondition the first client meets
    with `_client` (it ships with any installed box; `_clientK` does not).
    DayZDiag creates its profile tree, not the root above it, so this is the one
    thing the launch has to provide.

    Closed on purpose: only `<dev_root>\\_clientK`, where the root is a sibling
    of `_server`/`_client` under the dev root this launch is configured with,
    and only that folder. The root name is the one this role's own root maps to
    (dayz_test_modes.role_profile_root), and the leaf is the request's token
    (`profile_leaf_name`), the same one the daemon validates. Nothing here writes
    the bridge config or a key.

    Returns None when the folder is there, or the launch error code: a client
    whose folder cannot be created cannot be prepared either, and saying so here
    is better than the daemon's instance_config_missing later.
    """

    expected = dayz_test_modes.role_profile_root(role)
    profiles = core.get("profiles")
    if not isinstance(profiles, str) or not profiles or expected is None:
        return "instance_config_missing"
    root = ntpath.dirname(profiles)
    if ntpath.basename(root).casefold() != expected.casefold():
        return "instance_config_missing"
    try:
        if os.path.normcase(os.path.normpath(ntpath.dirname(root))) != os.path.normcase(
            os.path.normpath(dev_root)
        ):
            return "instance_config_missing"
        os.makedirs(profiles, exist_ok=True)
    except OSError:
        return "instance_config_missing"
    return None


async def _start(
    broker: Broker,
    payload: dict[str, object],
    runtime: WorkerRuntimePolicy,
    *,
    role: str,
    existing_run_id: str | None,
    id_fn: Callable[[], str],
    reserved: tuple[str, str, str] | None = None,
    remaining_out: list[object] | None = None,
) -> tuple[str, bool, str | None]:
    core = _start_core(payload, runtime, role=role, run_id=existing_run_id)
    if dayz_test_modes.is_client_role(role) and role != dayz_test_modes.client_role_name(1):
        # 37da: every client beyond the first needs its profiles folder before
        # the daemon prepares its bridge instance in it (see the helper).
        problem = _client_profiles_folder(core, runtime.dev_root, role)
        if problem is not None:
            raise _failed(problem)
    operation_id: str | None = None
    new_run_id: str | None = None
    if reserved is not None:
        new_run_id, operation_id, digest = reserved
        core["new_run_id"] = new_run_id
        core["launch_operation_id"] = operation_id
        core["launch_request_sha256"] = digest
        request = _phase_envelope("commit", core, payload)
    elif existing_run_id is None:
        new_run_id = _new_id(id_fn)
        operation_id = _new_id(id_fn)
        core["new_run_id"] = new_run_id
        core["launch_operation_id"] = operation_id
        core["launch_request_sha256"] = hashlib.sha256(_canonical(core)).hexdigest()
        request = _canonical(core)
    else:
        request = _canonical(core)
    target_run_id = existing_run_id or new_run_id
    if target_run_id is None:
        raise _failed()
    pre_admission_rejection: str | None = None
    try:
        async def invoke_start() -> dict[str, object]:
            return await _lifecycle(
                broker,
                "start",
                run_id=target_run_id,
                operation_id=operation_id,
                request=request,
            )

        clock = asyncio.get_running_loop().time
        answer_by = clock() + START_ANSWER_WAIT_S
        try:
            result = await invoke_start()
        except DayzTestWorkerError:
            # A lost client/offline response may follow a whole Steam wait or
            # mutation. Reissuing start would allocate a fresh preparation budget.
            # Only server creation retains transport replay; exact-run cleanup
            # handles an uncertain new offline launch below.
            if operation_id is None or role != "server":
                raise
            result = await invoke_start()
        pre_admission_rejection = _pre_admission_rejection(result)
        if pre_admission_rejection is not None:
            degraded = bool(result.get("cleanup_degraded")) or pre_admission_rejection == "steam_cleanup_degraded"
            raise _failed(
                pre_admission_rejection,
                run_id=target_run_id if degraded else None,
                cleanup_degraded=degraded,
                attempt_run_id=target_run_id,
                launch_operation_id=operation_id,
            )
        if operation_id is not None and role == "server" and not _successful_run(
            result, target_run_id, "RUNNING"
        ) and _lifecycle_rejection(result) not in (
            STEAM_PREPARATION_REJECTION_CODES | {"storage_recovery_required"}
        ):
            result = await invoke_start()
            # 5930: a start that takes longer than a launcher child gets no answer, while the daemon goes on with it.
            # The worker reads the status until the daemon shows the run RUNNING. A direct start asked again then
            # would wait in the daemon for the operation lock, which the first start still holds when the run turns
            # RUNNING, and hold it ahead of the ack: the worker takes that row for the answer that the daemon gives the
            # retry of a RUNNING launch. A commit it asks for once more: the daemon answers the commit of a RUNNING
            # run without the lock, with what is left of its reservation.
            while _unanswered(result):
                shown = await _launch_shown(broker, target_run_id, operation_id)
                if shown is None:
                    break
                if clock() >= answer_by:
                    raise _failed("worker_start_timeout")
                if shown == "RUNNING":
                    if reserved is None:
                        result = {"ok": True, "run_id": target_run_id, "state": "RUNNING"}
                    else:
                        result = await invoke_start()
                else:
                    await asyncio.sleep(START_STATUS_POLL_S)
        elif (
            operation_id is None
            and result.get("ok") is False
            and result.get("error") == "broker_child_failed"
        ):
            observed_role_pids = _running_role_pids(
                await _lifecycle(broker, "status", run_id=target_run_id),
                target_run_id,
                role,
            )
            if observed_role_pids is not None and len(observed_role_pids) == 1:
                result = {
                    "ok": True,
                    "run_id": target_run_id,
                    "state": "RUNNING",
                }
        if not _successful_run(result, target_run_id, "RUNNING"):
            rejection = _lifecycle_rejection(result)
            recovery = (
                _storage_recovery_pair(result)
                if rejection == "storage_recovery_required"
                else None
            )
            raise _failed(
                rejection or "worker_failed",
                storage_recovery_reason=None if recovery is None else recovery[0],
                storage_recovery_hint=None if recovery is None else recovery[1],
            )
        leftover = result.get("starting_remaining_s")
        if remaining_out is not None:
            remaining_out.append(leftover)
        if (
            isinstance(leftover, (int, float))
            and not isinstance(leftover, bool)
            and float(leftover) <= 0
        ):
            raise _failed("starting_timeout")
        if operation_id is None:
            return target_run_id, True, None
        ack = await _lifecycle(
            broker,
            "ack",
            run_id=target_run_id,
            operation_id=operation_id,
        )
        # 5930: the daemon shows a run RUNNING before the start that made it lets the operation lock go, a lock that is
        # one for all its runs, and the ack waits for that lock with no bound, past the 15 s that the lifecycle CLI
        # gives it. An ack with no answer goes on waiting there, authorized for as long as the lease lives (the 15 s
        # that the daemon asks for each command only keep the lease alive that long), and acks this launch once it
        # gets the lock. An ack asked again would wait there the same way and take the lock after the worker has moved
        # on, ahead of the start of the client or of a stop. So while the status shows this launch RUNNING, the worker
        # reads it until it shows the launch acknowledged, within the time it gives the start, and asks for no other ack.
        while _unanswered(ack):
            row = await _launch_row(broker, target_run_id, operation_id)
            if row is None or row.get("state") != "RUNNING":
                break
            if row.get("launch_acknowledged") is True:
                ack = {"ok": True, "run_id": target_run_id, "state": "RUNNING"}
            elif clock() >= answer_by:
                raise _failed("worker_start_timeout")
            else:
                await asyncio.sleep(START_STATUS_POLL_S)
        if not _successful_run(ack, target_run_id, "RUNNING"):
            # ah-starting-spawn-20261110: a same-session stop cancelled this
            # launch after its process spawned and before this ack.
            if _lifecycle_rejection(ack) == "launch_cancelled":
                raise _failed("launch_cancelled")
            raise _failed()
    except BaseException as error:
        if pre_admission_rejection is not None:
            raise error from None
        cleanup_degraded = False
        if operation_id is not None:
            cleanup_degraded = not await _stop_best_effort(broker, target_run_id)
        raise _failure_after_cleanup(
            error,
            run_id=target_run_id,
            cleanup_degraded=cleanup_degraded,
            attempt_run_id=target_run_id,
            launch_operation_id=operation_id,
        ) from None
    return target_run_id, True, operation_id


def _default_has_assets(source: str) -> bool:
    # Same suffix set as dayz_mcp.pack_only.BINARIZABLE_SUFFIXES / pack-addon.ps1.
    # The shared walk does not follow junctions or symbolic links (dbe0).
    try:
        return pack_only.has_binarizable_assets(source)
    except OSError:
        raise _failed("build_source_unavailable") from None


# bf5c / 8cf9. AddonBuilder hands binarize -addon="<parent of the source>", and
# binarize parses every config.cpp under that folder, through junctions too: a
# broken one anywhere next to the source failed the build, and a source in P:\
# or DayZ Projects made it walk every sibling project. When binarize runs, the
# worker builds from <stage>\<basename> instead, a fresh folder in the
# launcher's private TEMP that holds only junctions: the source, the vanilla
# roots DayZ Tools extracts next to it, and the parent's folders the source's
# files reference. The vanilla roots are not optional: binarize resolves
# \dz\... paths and the vanilla config classes through -addon (2026-10-01,
# SimpleGroup: T1_FlagKit.p3d was 55 221 B built from DayZ Projects, 43 376 B
# alone in a parent, and byte-identical to the former with a DZ junction beside
# the mod). binarize follows links, so the stage refuses anything that would
# lead it out again: a root or the source that resolves to the parent or above,
# and a junction or symbolic link, in the source or in a root it scans, that
# resolves outside the source and the stage's roots (reviews R1 and R2).
#
# Trust boundary: the vanilla roots are DayZ Tools' own extraction, tens of GB.
# Each is checked where it resolves, like any root, but never scanned: neither
# their files nor the links inside them are examined.
_BUILD_STAGE_PREFIX = "dayz-mcp-build-"
_VANILLA_ROOTS = frozenset(
    {"dz", "bin", "scripts", "gui", "graphics", "system", "languagecore"}
)
# The files whose text can name another root, and the suffixes that make a
# path-like string in them an asset path. The config and header suffixes are
# for #include, which binarize's preprocessor resolves through -addon as well.
_REFERENCE_SCAN_SUFFIXES = frozenset(
    {".p3d", ".rvmat", ".bisurf", ".emat", ".ptc", ".cpp", ".hpp", ".h", ".cfg"}
)
_REFERENCE_ASSET_SUFFIXES = (
    b"anm", b"bisurf", b"cfg", b"cpp", b"emat", b"hpp", b"h", b"p3d",
    b"paa", b"png", b"ptc", b"rtm", b"rvmat", b"tga", b"wrp",
)
_PATH_CHARACTERS = rb"A-Za-z0-9_.\-"
# A run of path components separated by \ or /, the last one ending in an asset
# suffix, that does not start or end inside a longer run. Group 1 is the first
# component, the root binarize looks up under -addon. The text is read as
# bytes: .p3d files are binary, with their paths as NUL-terminated strings.
_ASSET_PATH = re.compile(
    rb"(?<![" + _PATH_CHARACTERS + rb"\\/])"
    rb"[\\/]*([" + _PATH_CHARACTERS + rb"]+)"
    rb"(?:[\\/]+[" + _PATH_CHARACTERS + rb"]+)*?"
    rb"[\\/]+[" + _PATH_CHARACTERS + rb"]*?\.(?:"
    + rb"|".join(_REFERENCE_ASSET_SUFFIXES)
    + rb")(?![" + _PATH_CHARACTERS + rb"])",
    re.IGNORECASE,
)


# The reparse points Windows follows as links. A OneDrive placeholder is a
# reparse point too, under a cloud tag: a file or a folder like any other.
_LINK_REPARSE_TAGS: frozenset[int] | None = None


def _link_reparse_tags() -> frozenset[int]:
    global _LINK_REPARSE_TAGS
    if _LINK_REPARSE_TAGS is None:
        _LINK_REPARSE_TAGS = frozenset(
            {
                getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
                getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
            }
        )
    return _LINK_REPARSE_TAGS


def _is_link(info: os.stat_result) -> bool:
    """True for the lstat of a junction or a symbolic link, to a folder or a file."""
    if stat.S_ISLNK(info.st_mode):
        return True
    tag = getattr(info, "st_reparse_tag", 0)
    return bool(tag) and tag in _link_reparse_tags()


def _scan_tree(
    tree: str, skip: tuple[str, ...] = ()
) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    """What one folder tree says about the stage it needs.

    The first components, casefolded, of the asset paths its scanned files
    name; and (path, resolved target) for every junction and symbolic link in
    it. A link is recorded and never followed: whether binarize may follow it
    is decided once the stage's roots are known, in _build_stage_plan. A folder
    in skip (a tree scanned already, or a vanilla root) is not entered, so
    every file is read once at most. OSError when a listing or a read fails.
    """
    skipped = {ntpath.normcase(folder) for folder in skip}
    roots: set[str] = set()
    links: list[tuple[str, str]] = []
    pending = [tree]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if _is_link(entry.stat(follow_symlinks=False)):
                    links.append((entry.path, os.path.realpath(entry.path)))
                elif entry.is_dir(follow_symlinks=False):
                    if ntpath.normcase(entry.path) not in skipped:
                        pending.append(entry.path)
                elif (
                    ntpath.splitext(entry.name)[1].casefold() in _REFERENCE_SCAN_SUFFIXES
                    and entry.is_file(follow_symlinks=False)
                ):
                    with open(entry.path, "rb") as handle:
                        data = handle.read()
                    roots.update(
                        match.group(1).decode("ascii").casefold()
                        for match in _ASSET_PATH.finditer(data)
                    )
    return frozenset(roots), tuple(links)


def _is_within(path: str, folder: str) -> bool:
    path = ntpath.normcase(path)
    folder = ntpath.normcase(folder).rstrip("\\")
    return path == folder or path.startswith(folder + "\\")


def _build_stage_plan(source: str) -> tuple[tuple[str, str], ...]:
    """(junction name, resolved folder) for each junction of the stage, the source first.

    The source keeps its own name, so its \\<name>\\... paths resolve as they
    did, and every root keeps its name on disk, sorted. The roots are the
    vanilla roots present directly in the source's parent, and the closure of
    the references: every folder directly in the parent whose name is the
    first component of an asset path in the source's files, then in that
    folder's own files, and so on until no new one appears. Each tree is
    scanned once, where it resolves, and only the parent entries a vanilla
    name or a reference names are looked at, so a sibling nothing needs plays
    no part, readable or not. The vanilla roots are never scanned (the trust
    boundary above).

    binarize follows links. Before any stage exists, the build is refused with
    build_source_link_outside when the source or a root resolves to the parent
    or above (the parent the source path names, or the one the source resolves
    in), which would put every sibling and its config.cpp back in view, or when
    a junction or symbolic link in the source or in a scanned root resolves
    outside the source and the roots. Each junction of the stage then points at
    the folder that was checked. OSError when the source has no parent or a
    listing or a read fails.
    """
    name = ntpath.basename(source)
    parent = ntpath.dirname(source)
    if not name or ntpath.normcase(parent) == ntpath.normcase(source):
        raise OSError("the build source has no parent folder")
    parent_real = os.path.realpath(parent)
    source_real = os.path.realpath(source)
    # The parent where the source path names it, and the one it resolves in: a
    # folder resolving to either, or above, holds the siblings.
    guarded = (parent_real, ntpath.dirname(source_real))

    def exposes_siblings(folder: str) -> bool:
        return any(_is_within(parent_folder, folder) for parent_folder in guarded)

    if exposes_siblings(source_real):
        raise _failed("build_source_link_outside")
    siblings: dict[str, list[os.DirEntry[str]]] = {}
    with os.scandir(parent) as entries:
        for entry in entries:
            if entry.name.casefold() != name.casefold():
                siblings.setdefault(entry.name.casefold(), []).append(entry)
    roots: dict[str, str] = {}
    trusted: list[str] = []
    pending: list[str] = [source_real]

    def admit(key: str) -> None:
        # Checked before anything inside the root is read.
        for entry in siblings.pop(key, ()):
            if not entry.is_dir():
                continue
            resolved = os.path.realpath(entry.path)
            if exposes_siblings(resolved):
                raise _failed("build_source_link_outside")
            roots[entry.name] = resolved
            (trusted if key in _VANILLA_ROOTS else pending).append(resolved)

    for key in sorted(_VANILLA_ROOTS):
        admit(key)
    scanned: list[str] = []
    links: list[tuple[str, str]] = []
    while pending:
        tree = pending.pop(0)
        known = (*scanned, *trusted)
        if scanned and any(_is_within(tree, folder) for folder in known):
            continue  # read already as part of a scanned tree, or a vanilla root
        referenced, found = _scan_tree(tree, known)
        scanned.append(tree)
        links.extend(found)
        for key in sorted(referenced):
            admit(key)
    reachable = (source_real, *roots.values())
    if any(
        not any(_is_within(target, folder) for folder in reachable)
        for _link, target in links
    ):
        raise _failed("build_source_link_outside")
    ordered = sorted(roots, key=lambda root: (root.casefold(), root))
    return ((name, source_real),) + tuple((root, roots[root]) for root in ordered)


def _is_junction(path: str) -> bool:
    # os.path.isjunction is new in Python 3.12; the bundled runtime is 3.14.
    # The suite also runs on 3.11, where the reparse tag is read directly, the
    # test 3.12's ntpath.isjunction made.
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except (AttributeError, OSError, ValueError):
        return False


def _create_verified_junction(target: str, link: str) -> None:
    """Make link a junction to the folder target, or raise OSError.

    _winapi.CreateJunction stores the full path of target behind the native
    "\\??\\" prefix, which os.readlink returns as "\\\\?\\" + target, and it
    accepts a file as its target. So the link must be a junction, point at
    exactly target and reach a folder.
    """
    if _winapi is None:
        raise OSError("directory junctions need Windows")
    _winapi.CreateJunction(target, link)
    pointed = os.readlink(link) if _is_junction(link) else ""
    if pointed.startswith("\\\\?\\"):
        pointed = pointed[4:]
    if ntpath.normcase(pointed) != ntpath.normcase(target) or not os.path.isdir(link):
        raise OSError("the build stage junction did not verify: " + link)


def _remove_build_stage(stage: str, links: list[str]) -> None:
    # os.rmdir removes a junction itself, never the folder it points at, and
    # refuses a folder that is not empty. Nothing here walks a link or removes
    # recursively; what cannot be removed stays for the private TEMP's owner.
    for link in reversed(links):
        try:
            os.rmdir(link)
        except (OSError, ValueError):
            pass
    try:
        os.rmdir(stage)
    except (OSError, ValueError):
        pass


def _private_temp() -> str:
    """The launcher's private folder, the only place a build stage may be made.

    The launcher starts the worker in its private working folder with TEMP and
    TMP set to that folder, and the MCP side removes it after the launch. So
    TEMP must be a local folder that is the working folder itself. There is no
    other candidate: tempfile.gettempdir() falls back to other folders when TEMP
    is unusable (review R1, F1), and a stage there, with its junctions to real
    folders, could outlive a failed cleanup where nobody removes it.
    """
    temp = os.environ.get("TEMP")
    try:
        if (
            isinstance(temp, str)
            and _local_path(temp)
            and os.path.isdir(temp)
            and os.path.samefile(temp, os.getcwd())
        ):
            return temp
    except (OSError, ValueError):
        pass
    raise _failed("build_stage_unavailable")


@contextlib.contextmanager
def _staged_build_source(source: str) -> Iterator[str]:
    """The path AddonBuilder builds from when binarize runs: <stage>\\<basename>.

    The stage is a fresh folder in the launcher's private TEMP and nowhere
    else, and it holds only the junctions of _build_stage_plan, each verified
    after it is made. Nothing is written into the source or its parent. Before
    AddonBuilder starts, and never falling back to the source itself, the build
    fails with build_stage_unavailable when the private TEMP is unusable or a
    junction cannot be made or verified, with build_source_unavailable when the
    source or a root it needs cannot be listed or read, and with
    build_source_link_outside when the source, a root or a link in them would
    lead binarize out of the stage. On the way out, whatever the
    build did, the junctions and then the emptied stage are removed; a removal
    that fails does not replace the build's own result.
    """
    stage: str | None = None
    junctions: list[str] = []
    try:
        private_temp = _private_temp()
        try:
            plan = _build_stage_plan(source)
        except (OSError, ValueError):
            raise _failed("build_source_unavailable") from None
        try:
            stage = tempfile.mkdtemp(prefix=_BUILD_STAGE_PREFIX, dir=private_temp)
            for name, target in plan:
                junction = ntpath.join(stage, name)
                junctions.append(junction)
                _create_verified_junction(target, junction)
            staged = ntpath.join(stage, plan[0][0])
        except (OSError, ValueError):
            raise _failed("build_stage_unavailable") from None
        if not _local_path(staged):
            raise _failed("build_stage_unavailable")
        yield staged
    finally:
        if stage is not None:
            _remove_build_stage(stage, junctions)


class _LazyKernel32:
    """Resolve kernel32 on first use, after a POSIX import (fails closed)."""

    def __init__(self) -> None:
        self._bound = None

    def __getattr__(self, name: str):
        if self._bound is None:
            self._bound = win32_fileinfo.bind_common_kernel32()
        return getattr(self._bound, name)


_KERNEL32 = win32_fileinfo.bind_common_kernel32() if os.name == "nt" else _LazyKernel32()


class _PrefixPin:
    """The $PBOPREFIX$ handle, held until the broker returns or the build fails."""

    def __init__(self) -> None:
        self.handle: object = None

    def close(self) -> None:
        handle = self.handle
        self.handle = None
        if not win32_fileinfo.invalid_handle(handle):
            _KERNEL32.CloseHandle(handle)


def _source_directory_accessible(source: str) -> bool:
    # Same open as the native reader: a junction is a directory here, and the
    # reparse point itself is what gets checked. The handle is not kept.
    directory = _KERNEL32.CreateFileW(
        source,
        win32_fileinfo.FILE_READ_ATTRIBUTES,
        win32_fileinfo.FILE_SHARE_READ
        | win32_fileinfo.FILE_SHARE_WRITE
        | win32_fileinfo.FILE_SHARE_DELETE,
        None,
        win32_fileinfo.OPEN_EXISTING,
        win32_fileinfo.FILE_FLAG_BACKUP_SEMANTICS | win32_fileinfo.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if win32_fileinfo.invalid_handle(directory):
        return False
    standard = win32_fileinfo.standard_info(_KERNEL32, directory)
    _KERNEL32.CloseHandle(directory)
    return (
        standard is not None
        and bool(standard.Directory)
        and not bool(standard.DeletePending)
    )


def _decode_pbo_namespace(data: bytes) -> str | None:
    # Mirrors DecodePboNamespace: one trailing LF or CRLF, optional UTF-8 BOM,
    # '/' becomes '\', no trim, no second line, no UTF-16.
    if len(data) > win32_fileinfo.PBO_PREFIX_MAX_BYTES:
        return None
    if len(data) >= 2 and data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return None
    start = 3 if len(data) >= 3 and data[:3] == b"\xef\xbb\xbf" else 0
    end = len(data)
    if end >= start + 2 and data[end - 2] == 0x0D and data[end - 1] == 0x0A:
        end -= 2
    elif end > start and data[end - 1] == 0x0A:
        end -= 1
    if end < start:
        return None
    length = end - start
    if length < 1 or length > 255:
        return None
    characters: list[str] = []
    for value in data[start:end]:
        if (
            value < 0x20
            or value > 0x7E
            or value in (0x22, 0x20, 0x3A, 0x3C, 0x3E, 0x7C, 0x2A, 0x3F, 0x27)
        ):
            return None
        characters.append("\\" if value == 0x2F else chr(value))
    if characters[0] == "\\":
        return None
    segment = 0
    for index in range(length + 1):
        if index != length and characters[index] != "\\":
            continue
        count = index - segment
        if count < 1 or count > 64:
            return None
        lead = characters[segment]
        if not (("A" <= lead <= "Z") or ("a" <= lead <= "z") or ("0" <= lead <= "9") or lead == "_"):
            return None
        for cursor in range(1, count):
            character = characters[segment + cursor]
            if not (
                ("A" <= character <= "Z")
                or ("a" <= character <= "z")
                or ("0" <= character <= "9")
                or character in ("_", "-")
            ):
                return None
        segment = index + 1
    return "".join(characters)


def _read_pbo_namespace(source: str, prefix: str, pin: _PrefixPin) -> str:
    """Namespace from the original source. Invalid marker data does not fall back.

    Only a missing marker, after the source directory checked out, copies prefix.
    A marker that opens is left in `pin` until the caller closes it.
    """
    if not _source_directory_accessible(source):
        raise _failed("build_source_unavailable")
    marker = source + "\\$PBOPREFIX$"
    file = _KERNEL32.CreateFileW(
        marker,
        win32_fileinfo.GENERIC_READ,
        win32_fileinfo.FILE_SHARE_READ,
        None,
        win32_fileinfo.OPEN_EXISTING,
        win32_fileinfo.FILE_ATTRIBUTE_NORMAL | win32_fileinfo.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if win32_fileinfo.invalid_handle(file):
        if win32_fileinfo.last_win32_error() == win32_fileinfo.ERROR_FILE_NOT_FOUND:
            return prefix
        raise _failed("build_source_unavailable")
    standard = win32_fileinfo.standard_info(_KERNEL32, file)
    tag = win32_fileinfo.attribute_tag_info(_KERNEL32, file)
    size = 0
    opened = (
        _KERNEL32.GetFileType(file) == win32_fileinfo.FILE_TYPE_DISK
        and tag is not None
        and standard is not None
        and (int(tag.FileAttributes) & win32_fileinfo.FILE_ATTRIBUTE_REPARSE_POINT) == 0
        and not bool(standard.Directory)
        and not bool(standard.DeletePending)
        and int(standard.NumberOfLinks) == 1
        and int(standard.EndOfFile) >= 0
        and int(standard.EndOfFile) <= win32_fileinfo.PBO_PREFIX_MAX_BYTES
    )
    if opened:
        size = int(standard.EndOfFile)
    data = b"" if size == 0 else win32_fileinfo.read_handle(_KERNEL32, file, size)
    namespace = _decode_pbo_namespace(data) if opened and data is not None and len(data) == size else None
    if namespace is None:
        _KERNEL32.CloseHandle(file)
        raise _failed("build_source_unavailable")
    pin.handle = file
    return namespace


def _ascii_fold(value: str) -> str:
    return "".join(chr(ord(character) + 32) if "A" <= character <= "Z" else character for character in value)


def _source_leaf(source: str) -> str | None:
    """Last non-empty lexical component. Trailing '\\' only. No '.'/'..' resolution."""
    text = source
    while text.endswith("\\"):
        text = text[:-1]
    if "\\" not in text:
        return None
    leaf = text[text.rfind("\\") + 1 :]
    if not leaf:
        return None
    return leaf


def _binarize_namespace_matches(namespace: str, source: str) -> bool:
    # A folder name cannot stand in for a multi-segment namespace.
    if "\\" in namespace:
        return False
    leaf = _source_leaf(source)
    if leaf is None:
        return False
    return _ascii_fold(namespace) == _ascii_fold(leaf)


async def execute_dayz_test_worker(
    canonical_request: bytes,
    *,
    request_sha256: str,
    request_policies: tuple[dayz_test_request.RequestProjectPolicy, ...],
    runtime_policy: WorkerRuntimePolicy,
    broker: Broker,
    id_fn: Callable[[], str] = lambda: str(uuid.uuid4()),
    readiness_probe: Callable[
        [str, int, int],
        Awaitable[dayz_test_readiness.ReadinessResult],
    ] | None = None,
    has_binarizable_assets: Callable[[str], bool] = _default_has_assets,
    stage_build_source: Callable[
        [str], contextlib.AbstractContextManager[str]
    ] = _staged_build_source,
    cancel_event: asyncio.Event | None = None,
    client_connect_probe: Callable[[str], int] | None = None,
    client_connect_pause_s: float = CLIENT_CONNECT_PAUSE_S,
    client_connect_poll_s: float = CLIENT_CONNECT_POLL_S,
) -> WorkerResult:
    completed_token = _BUILD_COMPLETED.set(False)
    try:
        return await _execute_dayz_test_worker_body(
            canonical_request,
            request_sha256=request_sha256,
            request_policies=request_policies,
            runtime_policy=runtime_policy,
            broker=broker,
            id_fn=id_fn,
            readiness_probe=readiness_probe,
            has_binarizable_assets=has_binarizable_assets,
            stage_build_source=stage_build_source,
            cancel_event=cancel_event,
            client_connect_probe=client_connect_probe,
            client_connect_pause_s=client_connect_pause_s,
            client_connect_poll_s=client_connect_poll_s,
        )
    finally:
        _BUILD_COMPLETED.reset(completed_token)


async def _execute_dayz_test_worker_body(
    canonical_request: bytes,
    *,
    request_sha256: str,
    request_policies: tuple[dayz_test_request.RequestProjectPolicy, ...],
    runtime_policy: WorkerRuntimePolicy,
    broker: Broker,
    id_fn: Callable[[], str] = lambda: str(uuid.uuid4()),
    readiness_probe: Callable[
        [str, int, int],
        Awaitable[dayz_test_readiness.ReadinessResult],
    ] | None = None,
    has_binarizable_assets: Callable[[str], bool] = _default_has_assets,
    stage_build_source: Callable[
        [str], contextlib.AbstractContextManager[str]
    ] = _staged_build_source,
    cancel_event: asyncio.Event | None = None,
    client_connect_probe: Callable[[str], int] | None = None,
    client_connect_pause_s: float = CLIENT_CONNECT_PAUSE_S,
    client_connect_poll_s: float = CLIENT_CONNECT_POLL_S,
) -> WorkerResult:
    if (
        type(canonical_request) is not bytes
        or not isinstance(request_sha256, str)
        or hashlib.sha256(canonical_request).hexdigest() != request_sha256
    ):
        raise _failed("request_integrity_failed")
    try:
        parsed = dayz_test_request.parse_dayz_test_request(
            canonical_request, policies=request_policies
        )
    except ValueError:
        raise _failed("request_integrity_failed") from None
    if parsed.canonical_bytes != canonical_request or parsed.sha256 != request_sha256:
        raise _failed("request_integrity_failed")
    runtime = _validate_runtime(runtime_policy, parsed)
    payload = parsed.payload
    try:
        dayz_test_request.validate_server_only_mods(payload, runtime.mods_root)
    except ValueError:
        raise _failed("request_integrity_failed") from None

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    if cancelled():
        raise _failed("operation_cancelled")
    supplied_run_id = payload.get("run_id")
    run_id = str(supplied_run_id) if isinstance(supplied_run_id, str) else None
    if payload["kill"]:
        if run_id is None:
            raise _failed()
        try:
            adopted = await _lifecycle(broker, "adopt", run_id=run_id)
        except DayzTestWorkerError:
            adopted = None
        if _adopt_processes_gone(adopted, run_id):
            # 3b07: nothing to adopt and nothing stopped yet. Retire the record
            # so the box frees; success only if the lifecycle says EXITED.
            return await _retire_dead_run(broker, run_id)
        if _run_already_gone(adopted, run_id):
            return WorkerResult(0, run_id)
        if adopted is None or not _successful_run(adopted, run_id, "RUNNING"):
            try:
                reconciled = await _lifecycle(broker, "stop", run_id=run_id)
            except DayzTestWorkerError:
                raise _failed("run_not_adoptable") from None
            if _successful_run(reconciled, run_id, "EXITED") or _run_already_gone(
                reconciled, run_id
            ):
                return WorkerResult(0, run_id)
            raise _failed("run_not_adoptable")
        try:
            result = await _lifecycle(broker, "stop", run_id=run_id)
        except DayzTestWorkerError:
            if await _status_already_gone(broker, run_id):
                return WorkerResult(0, run_id)
            raise _failed(
                "run_stop_failed", run_id=run_id, cleanup_degraded=True
            ) from None
        if _successful_run(result, run_id, "EXITED") or _run_already_gone(
            result, run_id
        ):
            return WorkerResult(0, run_id)
        if await _status_already_gone(broker, run_id):
            return WorkerResult(0, run_id)
        raise _failed(
            "run_stop_failed", run_id=run_id, cleanup_degraded=True
        )
    attestation = _selected_attestation(request_policies, payload)
    if payload["preflight"]:
        # No child, no storage write. The same assess_preflight the host uses.
        document = assess_preflight(payload, runtime, attestation)
        return WorkerResult(0, run_id, document)

    reserved_launch: tuple[str, str, str] | None = None
    remaining_s: object = None
    build_completed = False
    if payload["build"]:
        source = str(payload["source"])
        required = runtime.build_source_basename
        # Policy-declared build gate: when the project pins a basename, only a
        # source directory with exactly that name may be built. Reject before
        # the asset scan and before any broker frame is composed.
        if (
            required is not None
            and ntpath.basename(ntpath.normpath(source)).casefold() != required.casefold()
        ):
            raise _failed("build_source_unavailable")
        pack_only = bool(payload["pack_only"]) or not has_binarizable_assets(source)
        target = ntpath.join(runtime.mods_root, "@" + runtime.mod, "Addons")
        temp = ntpath.join(runtime.build_temp_root, runtime.mod)
        from dayz_mcp.server_cli import (
            BuildLockBusy,
            BuildLockCancelled,
            async_shared_build_lock,
        )

        lock_root = _accredited_shared_root(payload)
        mode_now = str(payload.get("mode"))
        remote_client = mode_now == "client" and run_id is None and _remote_client_without_run(payload)
        if (
            run_id is None
            and (
                mode_now
                in dayz_test_modes.SERVER_MODES | {"offline"}
                or remote_client
            )
        ):
            if mode_now == "offline":
                reserve_role = "offline"
            elif remote_client:
                reserve_role = "client"
            else:
                reserve_role = "server"
            reserve_core = _start_core(payload, runtime, role=reserve_role, run_id=None)
            reserve_run = _new_id(id_fn)
            reserve_op = _new_id(id_fn)
            reserve_core["new_run_id"] = reserve_run
            reserve_core["launch_operation_id"] = reserve_op
            reserve_core["launch_request_sha256"] = hashlib.sha256(
                _canonical(reserve_core)
            ).hexdigest()
            reserved_result = await _lifecycle(
                broker,
                "start",
                run_id=reserve_run,
                operation_id=reserve_op,
                request=_phase_envelope("reserve", reserve_core, payload),
            )
            if (
                reserved_result.get("state") == "STARTING"
                and reserved_result.get("starting_phase") == "reserved"
            ):
                reserved_launch = (
                    reserve_run,
                    reserve_op,
                    str(reserve_core["launch_request_sha256"]),
                )
            else:
                if reserved_result.get("state") == "RUNNING":
                    await _stop_best_effort(broker, reserve_run)
                named = _lifecycle_rejection(reserved_result)
                if named is None and isinstance(reserved_result, dict):
                    named = _pre_admission_rejection(reserved_result)
                raise _failed(named or "worker_failed")
        remaining_s = None
        if reserved_launch is not None:
            remaining_s = reserved_result.get("starting_remaining_s")
        lock_wait = _accredited_build_lock_wait_s(payload)
        if isinstance(remaining_s, (int, float)) and not isinstance(remaining_s, bool):
            if float(remaining_s) <= 0:
                if reserved_launch is not None:
                    await _stop_best_effort(broker, reserved_launch[0])
                raise _failed("starting_timeout")
            lock_wait = min(float(lock_wait), float(remaining_s))
        # bf5c / 8cf9: only a binarizing build is staged; -packonly runs no
        # binarize and keeps building from the source itself. The stage lives
        # inside the shared build lock and is removed before the lock is released.
        # The namespace gate runs on the original source, after the effective
        # mode and before stage_build_source or any ADDON_BUILDER frame.
        try:
            async with async_shared_build_lock(
                target,
                temp,
                root=lock_root,
                wait_s=lock_wait,
                cancel=cancelled,
            ):
                if reserved_launch is not None:
                    status = await _lifecycle(
                        broker, "status", run_id=reserved_launch[0]
                    )
                    runs = status.get("runs") if isinstance(status, dict) else None
                    if isinstance(runs, list):
                        for row in runs:
                            if not isinstance(row, dict) or row.get("run_id") != reserved_launch[0]:
                                continue
                            state = row.get("state")
                            phase = row.get("starting_phase")
                            if state in {"EXITED", "UNRECONCILED"} or (
                                state == "STARTING" and phase not in (None, "reserved")
                            ):
                                raise _failed("starting_timeout")
                if cancelled():
                    raise _failed("operation_cancelled")
                prefix_pin = _PrefixPin()
                try:
                    namespace = _read_pbo_namespace(source, runtime.mod, prefix_pin)
                    if not pack_only and not _binarize_namespace_matches(namespace, source):
                        raise _failed("build_namespace_source_mismatch")
                    staging = (
                        contextlib.nullcontext(source)
                        if pack_only
                        else stage_build_source(source)
                    )
                    with staging as build_source:
                        builder = asyncio.ensure_future(
                            _invoke(
                                broker,
                                native_broker_protocol.BrokerKind.ADDON_BUILDER,
                                {
                                    "clear": bool(payload["clean"]),
                                    "pack_only": pack_only,
                                    "prefix": runtime.mod,
                                    "source": build_source,
                                    "target": target,
                                    "temp": temp,
                                },
                            )
                        )
                        shielded_cancel = False
                        while not builder.done():
                            try:
                                await asyncio.shield(builder)
                            except asyncio.CancelledError:
                                shielded_cancel = True
                                current = asyncio.current_task()
                                uncancel = getattr(current, "uncancel", None)
                                if callable(uncancel):
                                    uncancel()
                        result = builder.result()
                        if shielded_cancel:
                            raise asyncio.CancelledError
                finally:
                    prefix_pin.close()
        except BuildLockBusy:
            if reserved_launch is not None:
                await _stop_best_effort(
                    broker,
                    reserved_launch[0],
                )
            raise _failed("build_busy") from None
        except BuildLockCancelled:
            if reserved_launch is not None:
                await _stop_best_effort(
                    broker,
                    reserved_launch[0],
                )
            raise _failed("operation_cancelled") from None
        except BaseException:
            if reserved_launch is not None:
                await _stop_best_effort(broker, reserved_launch[0])
                reserved_launch = None
            raise
        if (
            result.get("ok") is not True
            or type(result.get("exit_code")) is not int
            or result.get("exit_code") != 0
            or type(result.get("pbo_size")) is not int
            or int(result["pbo_size"]) <= 0
        ):
            if reserved_launch is not None:
                await _stop_best_effort(broker, reserved_launch[0])
            raise _failed("build_failed")
        build_completed = True
        _BUILD_COMPLETED.set(True)
    if cancelled():
        if reserved_launch is not None:
            await _stop_best_effort(broker, reserved_launch[0])
        raise _failed("operation_cancelled")

    artifact_status = "passed"
    artifact_rows: list[dict[str, object]] = []
    boundaries: dict[str, dict[str, tuple[int, bool]]] = {}
    if attestation is not None:
        try:
            artifact_status, artifact_rows = _attest_artifacts_or_raise(
                attestation, payload, runtime
            )
        except BaseException:
            if reserved_launch is not None:
                await _stop_best_effort(broker, reserved_launch[0])
                reserved_launch = None
            raise

    def capture(role: str) -> None:
        if attestation is None:
            return
        try:
            boundaries[role] = _capture_role_boundary(
                attestation, payload, runtime, role
            )
        except ValueError:
            init_status, initialization = dayz_test_attestation.initialization_rows(
                attestation,
                mode=str(payload.get("mode")),
                dev_root=runtime.dev_root,
                boundaries_by_role=boundaries,
                pending=True,
                token=_request_instance_token(payload),
                clients=payload.get("clients"),
            )
            document = dayz_test_attestation.report(
                attestation,
                artifact_status=artifact_status,
                artifacts=artifact_rows,
                initialization_status="unverifiable",
                initialization=initialization,
            )
            raise _failed(
                "project_attestation_unverifiable", attestation=document
            ) from None

    mode = str(payload["mode"])
    created_run_id: str | None = None
    # The run this attempt created or targeted, and the launch operation it
    # allocated: a failure terminal carries both whatever cleanup did, so the
    # caller correlates exactly (c8c7). created_run_id stays the run to stop.
    attempt_run_id: str | None = run_id if mode in {"client", "offline"} else None
    attempt_operation_id: str | None = None
    try:
        if mode in {"client", "offline"} and run_id is not None:
            adopted = await _lifecycle(broker, "adopt", run_id=run_id)
            if _adopt_processes_gone(adopted, run_id):
                # fb-20261212-123521-3b07: there is no live process of this run
                # to adopt, so there is nothing to extend. Name it instead of
                # the opaque worker_failed the caller could not act on. The run
                # keeps its own id: this call created none (cleanup_degraded is
                # false, so a run_id here would make the terminal invalid).
                raise _failed("run_not_adoptable", attempt_run_id=run_id)
            if not _successful_run(adopted, run_id, "RUNNING"):
                raise _failed()
        if mode == "server":
            capture("server")
            run_id, _acknowledged, attempt_operation_id = await _start(
                broker, payload, runtime, role="server", existing_run_id=None, id_fn=id_fn,
                reserved=None if reserved_launch is None else reserved_launch,
            )
            created_run_id = attempt_run_id = run_id
        elif mode == "client":
            if run_id is None:
                if not _remote_client_without_run(payload):
                    raise _failed()
                # Remote client-only launch (laptop -> remote server): no local
                # run to adopt, so create a client run the same way the server
                # branch does (new_run_id + launch_operation_id + ack) and keep
                # it as created_run_id so stop and cleanup target it.
                capture("client")
                run_id, _acknowledged, attempt_operation_id = await _start(
                    broker, payload, runtime, role="client", existing_run_id=None, id_fn=id_fn,
                    reserved=None if reserved_launch is None else reserved_launch,
                )
                created_run_id = attempt_run_id = run_id
            else:
                capture("client")
                run_id, _acknowledged, _operation = await _start(
                    broker, payload, runtime, role="client", existing_run_id=run_id, id_fn=id_fn
                )
        elif mode == "offline":
            capture("offline")
            run_id, _acknowledged, operation = await _start(
                broker,
                payload,
                runtime,
                role="offline",
                existing_run_id=run_id,
                id_fn=id_fn,
                reserved=None if reserved_launch is None else reserved_launch,
            )
            attempt_run_id = run_id
            if supplied_run_id is None:
                created_run_id = run_id
                attempt_operation_id = operation
        elif mode in dayz_test_modes.SERVER_MODES - {"server"}:
            capture("server")
            commit_remaining: list[object] = []
            run_id, _acknowledged, attempt_operation_id = await _start(
                broker, payload, runtime, role="server", existing_run_id=None, id_fn=id_fn,
                reserved=reserved_launch,
                remaining_out=commit_remaining,
            )
            created_run_id = attempt_run_id = run_id
            if commit_remaining:
                remaining_s = commit_remaining[-1]
            if readiness_probe is None:
                raise _failed("readiness_failed")
            server_wait = int(payload["server_wait_s"])
            reserve_deadline: float | None = None
            if isinstance(remaining_s, (int, float)) and not isinstance(remaining_s, bool):
                reserve_wait = max(0, int(remaining_s))
                server_wait = min(server_wait, reserve_wait)
                reserve_deadline = asyncio.get_running_loop().time() + reserve_wait
            readiness = await readiness_probe(
                run_id,
                int(payload["port"]),
                server_wait,
            )
            if type(readiness) is not dayz_test_readiness.ReadinessResult:
                raise _failed("readiness_failed")
            if not readiness.ready:
                if readiness.error_code not in dayz_test_readiness.READINESS_ERROR_CODES:
                    raise _failed("readiness_failed")
                raise _failed(readiness.error_code)
            # 37da fase 3: one client per connected player, in index order. The
            # first one keeps the sequence a single-client launch always had;
            # the rest join the same run, and a failure in any of them is this
            # attempt's (its cleanup already closes the whole run).
            # PR #537: every client uses the same Steam account, so before
            # launching client K (K >= 2) the server must have logged client
            # K-1's connection (kick 179 otherwise). Counts are new addon
            # connect lines since the batch started, not distinct uids: all
            # clients share one uid.
            client_total = dayz_test_modes.clients_for_mode(mode, payload.get("clients"))
            if client_total > 1:
                server_profiles_dir = _server_profiles_directory(payload, runtime)
                if client_connect_probe is None:
                    connect_counter = _ConnectLogCounter(server_profiles_dir)
                    # PR #537 r2: the baseline only records the size of the
                    # logs already there; their old bytes are never read.
                    connect_counter.seed_baseline()
                    connect_probe: Callable[[str], int] = lambda _profiles: connect_counter.count()
                    connect_baseline: object = 0
                else:
                    connect_probe = client_connect_probe
                    connect_baseline = connect_probe(server_profiles_dir)
                if type(connect_baseline) is not int:
                    raise _failed("internal_failure")
            else:
                # Single-client modes keep exactly the sequence they had.
                server_profiles_dir = ""
                connect_probe = lambda _profiles: 0
                connect_baseline = 0
            for index in range(1, client_total + 1):
                if cancelled():
                    raise asyncio.CancelledError
                client_role = dayz_test_modes.client_role_name(index)
                if index > 1:
                    # PR #537 r2: each client K >= 2 gets its own deadline from
                    # here, i.e. from when _start of client K-1 returned:
                    # readiness and the earlier client starts never eat into
                    # it. min(cap, server_wait_s) bounds one step; only an
                    # explicit reserve budget (starting_remaining_s) tightens
                    # it further, from the reservation commit.
                    client_timeout = float(min(CLIENT_CONNECT_WAIT_CAP_S, server_wait))
                    if reserve_deadline is not None:
                        client_timeout = min(
                            client_timeout,
                            max(0.0, reserve_deadline - asyncio.get_running_loop().time()),
                        )
                    await _wait_for_client_connection(
                        probe=connect_probe,
                        server_profiles=server_profiles_dir,
                        wanted=index - 1,
                        baseline=connect_baseline,
                        timeout_s=client_timeout,
                        pause_s=client_connect_pause_s,
                        poll_s=client_connect_poll_s,
                        cancelled=cancelled,
                        broker=broker,
                        run_id=run_id,
                        previous_role=dayz_test_modes.client_role_name(index - 1),
                    )
                capture(client_role)
                run_id, _acknowledged, _operation = await _start(
                    broker, payload, runtime, role=client_role, existing_run_id=run_id, id_fn=id_fn
                )
        else:
            raise _failed("runtime_policy_invalid")
        if attestation is not None:
            attested = await _attest_initialization(
                attestation,
                payload=payload,
                runtime=runtime,
                artifact_status=artifact_status,
                artifacts=artifact_rows,
                boundaries=boundaries,
                cancel_event=cancel_event,
            )
        else:
            attested = None
    except BaseException as error:
        cleanup_degraded = False
        if created_run_id is None and reserved_launch is not None:
            await _stop_best_effort(broker, reserved_launch[0])
        if created_run_id is not None:
            cleanup_degraded = not await _stop_best_effort(broker, created_run_id)
        raise _failure_after_cleanup(
            error,
            run_id=created_run_id,
            cleanup_degraded=cleanup_degraded,
            attempt_run_id=attempt_run_id,
            launch_operation_id=attempt_operation_id if attempt_run_id is not None else None,
        ) from None
    finished = build_completed and (attestation is None or attested is not None)
    # Legacy build brokers have no shared_lock_root. Their WorkerResult
    # equality is WorkerResult(0, run_id), whose build_completed default is
    # False. The bit is published only for the reserve protocol.
    publish_build = finished and "shared_lock_root" in payload
    return WorkerResult(
        0,
        run_id,
        attested if attestation is not None else None,
        build_completed=publish_build,
    )
