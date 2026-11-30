"""Request-bound native launcher transaction without any process creation surface."""

from __future__ import annotations

import asyncio
import contextlib
import json
import ntpath
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from dayz_mcp import (
    dayz_test_modes,
    dayz_test_request,
    dayz_test_worker,
    lease_supervisor,
    request_path_authority,
)

# Policy paths (dev root, mod and mission roots, VPP profile files) are drive
# paths on Windows and POSIX paths elsewhere (linux_launcher); DRIVE_PATH_AWARE
# keeps ntpath for a drive path and uses posixpath for a POSIX one, as in
# dayz_test_tool. Every ntpath call here is on such a path.
if os.name != "nt":
    from dayz_mcp.linux_compat import DRIVE_PATH_AWARE

    ntpath = DRIVE_PATH_AWARE  # noqa: F811


class NativeLauncherTransactionError(RuntimeError):
    # The client's box_protected answer when the grant's adopt came back
    # run_protected and the client released the grant (server.py
    # _release_protected_grant); None for every other failure, a failed
    # release included (fb-20261104-143314-32cf).
    protected_grant: dict[str, object] | None = None


class _ControlClient(Protocol):
    async def session_acquire_wait(
        self,
        purpose: str,
        max_wait_s: float | None = None,
        progress_cb: Callable[[float, float | None, str | None], Awaitable[None]]
        | None = None,
    ) -> dict[str, object]: ...

    async def session_heartbeat(self, lease_token: str) -> dict[str, object]: ...

    async def session_release(self, lease_token: str) -> dict[str, object]: ...

    async def session_status(self) -> dict[str, object]: ...


def _validate_grant(response: object) -> tuple[str, str, str]:
    if not isinstance(response, dict):
        raise NativeLauncherTransactionError("invalid_session_grant")
    if response.get("error") == "box_protected":
        error = NativeLauncherTransactionError("invalid_session_grant")
        if response.get("status") == "released":
            # The refusal travels with the error, so dayz_test_stop can
            # answer run_protected instead of an opaque failure. A failed
            # release keeps its lease token and stays an opaque failure.
            error.protected_grant = dict(response)
        raise error
    lease_token = response.get("lease_token")
    lease_id = response.get("lease_id")
    client_identity_json = response.get("client_identity_json")
    if (
        response.get("status") != "active"
        or not isinstance(lease_token, str)
        or not lease_token
        or not isinstance(lease_id, str)
        or not lease_id
        or not isinstance(client_identity_json, str)
        or not client_identity_json
    ):
        raise NativeLauncherTransactionError("invalid_session_grant")
    return lease_token, lease_id, client_identity_json


async def _finish_task(task: asyncio.Task[object] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    except Exception:
        return


async def _cleanup_transaction(
    *,
    consumer_task: asyncio.Task[int] | None,
    failure_task: asyncio.Task[lease_supervisor.LeaseHeartbeatError] | None,
    cancel_event: asyncio.Event,
    supervisor: lease_supervisor.LeaseHeartbeatSupervisor,
    control_client: _ControlClient,
    lease_token: str,
) -> BaseException | None:
    cancel_event.set()
    await _finish_task(failure_task)
    await _finish_task(consumer_task)
    cleanup_error: BaseException | None = None
    try:
        await supervisor.stop()
    except BaseException as error:
        cleanup_error = error
    try:
        await lease_supervisor.protected_release_and_verify(
            control_client, lease_token
        )
    except BaseException as error:
        if cleanup_error is None:
            cleanup_error = error
    return cleanup_error


# --- VPP admin-tools preflight (ficha df93) ---------------------------------
#
# dayz-test.ps1 carried @VPPAdminTools in its default mod list
# (skills/dayz-test-ingame/templates/dayz-test.ps1:42) and repaired the server
# workspace before every server launch (:454-474: serverDZ.cfg generated or
# self-healed with vppDisablePassword at :466-472, SuperAdmins.txt seeded at
# :386-401 with the ^\d{17}$ token of :398, credentials.txt at :403-421).
# This route replaced that script and inherited none of it, and DayZ_MCP is the
# only project in request-policy.json with default_base_mods: [], so a server
# could start with no admin tools at all and the symptom only showed up inside
# the game.
#
# The replacement verifies what was requested, warns when nothing was asked
# for, and still never writes. It lives HERE, and not in secure_launcher.py,
# because this is the single function both launch routes traverse -- and
# because secure_launcher.py's bytes are pinned by dependency-lock.json,
# which build-contract.json seals in turn
# (build_native_launcher.py:722, verify_bundle "build_contract_drift"), so
# editing it costs a rebuild of the sealed bundle.
VPP_MOD_FOLDER = "@VPPAdminTools"
# Six of the ten sealed policies do not name the folder at all: they carry the
# Workshop install by its absolute path, whose basename is the published id.
# Both forms only SELECT a candidate here. A basename is a name, not an
# identity: a directory an unrelated mod occupies would pass a name check. The
# identity is the published id inside the candidate's own meta.cpp, which every
# live form carries -- measured on this host for P:\Mods\@VPPAdminTools,
# <DayZ>\!Workshop\@VPPAdminTools and <workshop>\content\221100\1828439124:
# all three say publishedid = 1828439124.
VPP_WORKSHOP_ID = "1828439124"
VPP_MOD_IDENTITIES = frozenset(
    {VPP_MOD_FOLDER.casefold(), VPP_WORKSHOP_ID.casefold()}
)
_MOD_META_NAME = "meta.cpp"
# Read with the same scanner as serverDZ.cfg (ronda 4, R3-F-01): a raw regex
# took the first "publishedid = <digits>" it saw, in a comment, inside another
# key or as the prefix of 1828439124evil, and accredited a foreign directory.
_MOD_PUBLISHED_ID_KEY = "publishedid"
VPP_PREFLIGHT_FAILED = "vpp_preflight_failed"
# The absolute Workshop path is the form this gate can always verify. Naming
# @VPPAdminTools first taught callers to retry the relative form that a
# multi-root policy just refused.
VPP_PREFLIGHT_HINT = (
    "the requested admin tools are not usable: put the "
    "installed mod in extra_mods as its absolute Workshop path "
    "(the form this gate can always verify), or as @VPPAdminTools when a "
    "single policy root can resolve that name, and make sure the "
    "server serverDZ.cfg carries a live vppDisablePassword = 1"
)
VPP_CANDIDATE_ROOT_CAP = 8
VPP_CANDIDATES_TRUNCATED = "vpp_mod_root_candidates_truncated"
VPP_CANDIDATES_UNKNOWN = "vpp_mod_root_candidates_unknown"
VPP_ABSENT_HINT = (
    "no admin tools in the effective -mod= list: the server starts without "
    "them. To use VPP, add @VPPAdminTools (or its absolute Workshop path) to "
    "extra_mods or to the project policy default_base_mods; this gate never "
    "requires a particular admin tool"
)
SERVER_CONFIG_NAME = "serverDZ.cfg"
_VPP_PROFILE_DIR = "VPPAdminTools"
_VPP_PERMISSIONS_DIR = "Permissions"
_SUPERADMINS_DIR = "SuperAdmins"
_SUPERADMINS_NAME = "SuperAdmins.txt"
_CREDENTIALS_NAME = "credentials.txt"
_MAX_PREFLIGHT_READ_CHARS = 262_144
# The generated cfg writes "vppDisablePassword = 1;" (dayz-test.ps1:343). The
# ps1's self-heal only checks the key is PRESENT (:468); a key set to 0 leaves
# the superadmin at the password prompt, which is the reported symptom, so the
# VALUE is what is checked -- and only where the engine would read it. A regex
# over the raw text accepted the key inside a string, inside an unterminated
# /* block, and as the tail of another identifier, so the cfg is scanned with a
# state machine instead: // to end of line, /* until */ or end of file, and
# "..." are all dead ground, and the key needs a left boundary. Comments and
# whitespace between the key, `=` and the value are the same dead ground; a
# comment opener also ends the value, so `1/*x*/` is the token `1`.
_VPP_KEY = "vppDisablePassword"
# The config language quotes with ' as well as " (Bohemia's Config Parser reads
# both; ronda 4, R3-F-02): either delimits dead ground.
_STRING_DELIMITERS = (chr(34), chr(39))
# One clean SteamID64 per line, the same token dayz-test.ps1:398 keeps.
_STEAM_ID64 = re.compile(r"\d{17}")
_UNREADABLE = object()


class HostVppFiles:
    """The only host access this preflight has: one read-only probe.

    No write surface exists on purpose. A preflight that repaired the workspace
    would be the ps1 again; the refusal is what the ficha asked for. is_dir went
    with the folder probe: existence is now proven by reading the mod's own
    meta.cpp, and a directory that exists proves nothing about what is in it.
    """

    def read_text(self, path: str) -> str:
        """Up to the cap PLUS ONE character, so the caller can see the overflow.

        Returning exactly the cap made a truncated prefix indistinguishable
        from a whole file, and a cfg whose later assignment contradicted the
        first one passed. The extra character is the overflow sentinel.
        """
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(_MAX_PREFLIGHT_READ_CHARS + 1)


@dataclass(frozen=True, slots=True)
class VppPreflightResult:
    """Closed verdict the MCP tool copies onto the caller dict.

    warnings stay tokens so a consumer can switch on them. missing
    carries tokens and, in the ambiguous-root case, the concrete
    root×name candidate paths. hint is prose. Those two fields are
    what the tool copies onto vpp_missing and remediation. A path
    that lives only on this dataclass never reaches the caller.
    """

    error_code: str | None
    missing: tuple[str, ...]
    warnings: tuple[str, ...]
    hint: str


@dataclass(frozen=True, slots=True)
class VppPreflightPaths:
    """Where a server run keeps its config and its VPP state."""

    server_root: str
    server_config: str
    server_profiles: str
    superadmins: str
    credentials: str


def mode_starts_server(mode: str) -> bool:
    """Whether this mode launches a server, per the M12 mode authority.

    An unknown name fails closed as a server start: the gate examines it,
    and warns or refuses on what it asked for, rather than wave through a
    mode it cannot classify. In production the request
    layer already rejected unknown names (dayz_test_request.py:297), so this
    only covers an authority that moved underneath a parsed request.
    """
    try:
        record = dayz_test_modes.resolve_mode(mode)
    except dayz_test_modes.ModeAuthorityError:
        return True
    return any(
        step.kind == "start" and step.role == "server" for step in record.steps
    )


def effective_mod_entries(payload: dict[str, object]) -> tuple[str, ...]:
    """The -mod= list the sealed worker will build, in the order it builds it.

    Same composition as dayz_test_worker._mod_entries: base_mods, then the
    implicit @<mod> unless project_mod_override or mod_dir is set, then the
    isolated mod_dir when present, then extra_mods. Read off the CANONICAL
    payload, where no_base_mods and the policy defaults are already resolved
    (dayz_test_request.py:364-387). There is exactly one source of the
    effective list: the document the launcher itself receives, which is the
    very payload this function is handed.
    """
    base = payload.get("base_mods") or []
    extra = payload.get("extra_mods") or []
    isolated = payload.get("mod_dir")
    has_isolated = isinstance(isolated, str) and isolated
    project = (
        ()
        if payload.get("project_mod_override") is True or has_isolated
        else ("@" + str(payload["mod"]),)
    )
    isolated_entries = (str(isolated),) if has_isolated else ()
    return (
        *(str(item) for item in base),
        *project,
        *isolated_entries,
        *(str(item) for item in extra),
    )


def vpp_preflight_paths(
    payload: dict[str, object],
    policy: dayz_test_request.RequestProjectPolicy,
) -> VppPreflightPaths:
    """The server config and VPP state paths of this exact run.

    INVARIANT (DZ-R7): these are the paths dayz_test_worker._start_core
    composes for the server role (dayz_test_worker.py:222-232). The root name
    is read from the same M12 record the worker's own mode comes from, not from
    a literal here; the join is duplicated because the worker is sealed inside
    app.pyz and cannot be imported from this route. The two are pinned against
    each other in tests/test_vpp_preflight.py.
    """
    record = dayz_test_modes.resolve_mode(str(payload["mode"]))
    roots = [
        step.root
        for step in record.steps
        if step.kind == "start" and step.role == "server" and step.root
    ]
    if len(roots) != 1:
        raise ValueError(VPP_PREFLIGHT_FAILED)
    server_root = ntpath.join(policy.dev_root, str(roots[0]))
    from dayz_mcp.server_cli import profile_leaf_name

    raw_token = payload.get("instance_token")
    profiles = ntpath.join(server_root, profile_leaf_name(None if raw_token is None else raw_token))
    permissions = ntpath.join(profiles, _VPP_PROFILE_DIR, _VPP_PERMISSIONS_DIR)
    return VppPreflightPaths(
        server_root=server_root,
        server_config=ntpath.join(server_root, SERVER_CONFIG_NAME),
        server_profiles=profiles,
        superadmins=ntpath.join(permissions, _SUPERADMINS_DIR, _SUPERADMINS_NAME),
        credentials=ntpath.join(permissions, _CREDENTIALS_NAME),
    )


def _skip_non_string_dead_ground(config: str, index: int) -> int:
    """Whitespace and comments only. A quote is not skipped: it is not `=`."""
    length = len(config)
    newline = chr(10)
    while index < length:
        if config[index].isspace():
            index += 1
            continue
        if config.startswith("//", index):
            end = config.find(newline, index)
            index = length if end == -1 else end + 1
            continue
        if config.startswith("/*", index):
            end = config.find("*/", index + 2)
            index = length if end == -1 else end + 2
            continue
        break
    return index


def _live_assignments(config: str, key: str) -> list[str]:
    """Values assigned to `key` in the ground the engine actually reads.

    One left-to-right pass over config-language text (serverDZ.cfg and
    meta.cpp share it). // runs to the end of the line, /* runs to */ or,
    unterminated, to the end of the file, and a quoted string -- 'single' or
    "double", the language has both -- is dead ground too: all of them
    swallowed a key that a raw regex then counted as live. The key also needs
    a left boundary, so `notvppDisablePassword` stops matching. After a key,
    only whitespace and comments (not strings) may sit before `=`, and again
    before the value; anything else is not an assignment. The value is the
    longest run that stops at the first semicolon, whitespace, comment opener
    (`/*` or `//`) or end of file; an empty run is not an assignment. Escapes
    are not honoured inside strings: neither file has any, and treating a
    backslash-quote as a closing quote can only end a string early, which puts
    more text under scrutiny, never less. An unterminated string hides
    everything after it; the gate refuses only if no live assignment was
    captured before that point.
    """
    values: list[str] = []
    index = 0
    length = len(config)
    newline = chr(10)
    while index < length:
        quote = config[index]
        if quote in _STRING_DELIMITERS:
            index += 1
            while index < length and config[index] != quote:
                index += 1
            index += 1
            continue
        if config.startswith("//", index):
            end = config.find(newline, index)
            index = length if end == -1 else end + 1
            continue
        if config.startswith("/*", index):
            end = config.find("*/", index + 2)
            index = length if end == -1 else end + 2
            continue
        if config.startswith(key, index) and (
            index == 0
            or not (config[index - 1].isalnum() or config[index - 1] == "_")
        ):
            cursor = _skip_non_string_dead_ground(config, index + len(key))
            if cursor < length and config[cursor] == "=":
                cursor = _skip_non_string_dead_ground(config, cursor + 1)
                start = cursor
                while cursor < length:
                    if config[cursor] == ";" or config[cursor].isspace():
                        break
                    if config.startswith("/*", cursor) or config.startswith(
                        "//", cursor
                    ):
                        break
                    cursor += 1
                value = config[start:cursor]
                if value:
                    values.append(value)
                    index = cursor
                    continue
        index += 1
    return values


def _vpp_password_is_disabled(config: str) -> bool:
    """True only when every LIVE assignment of the key says 1.

    Two live assignments that disagree are refused: this layer cannot rank them
    against the engine's own parser, and guessing is how a gate goes green on a
    cfg that will still ask the superadmin for a password.
    """
    values = _live_assignments(config, _VPP_KEY)
    return bool(values) and all(value.strip() == "1" for value in values)


def _read_or_absent(files: object, path: str) -> object:
    reader = files.read_text
    try:
        return reader(path)
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE


def _is_vpp_candidate(entry: str) -> bool:
    """Whether this -mod= entry is worth checking. A NAME, not an identity.

    A relative entry is the folder name the ps1 used; an absolute entry is the
    Workshop install, whose last segment is the published id. Both forms only
    select a candidate: the identity is proven from the mod's own meta.cpp.
    """
    return ntpath.basename(entry).casefold() in VPP_MOD_IDENTITIES


def _resolved_mod_path(
    entry: str, policy: dayz_test_request.RequestProjectPolicy
) -> str | None:
    """The exact path the worker will hand to the engine, or None if unknowable.

    An absolute entry is exact: the worker only normalises it
    (dayz_test_worker.py:197-202). A relative entry is resolved by the worker
    against worker-runtime.json's single mods_root, which this route cannot
    read; build_native_launcher.py:503 only guarantees mods_root is ONE of the
    policy's mod_roots. With exactly one declared root the two are the same
    path; with several, which one the launch uses is unknown here.
    """
    if ntpath.isabs(entry):
        return ntpath.normpath(entry)
    if len(policy.mod_roots) != 1:
        return None
    return ntpath.join(policy.mod_roots[0], entry)


def _ambiguous_vpp_candidate_census(
    requested: tuple[str, ...] | list[str],
    policy: dayz_test_request.RequestProjectPolicy,
) -> tuple[tuple[str, ...], bool] | None:
    """The root×name paths this gate refuses to pick among, or None.

    None is not an empty tuple: an empty tuple would claim the census ran
    and found nothing. Relative names join to one path per declared root;
    with no roots or no relative names there is nothing to join, and that
    absence must be said rather than serialised as [].
    """
    relative = [entry for entry in requested if not ntpath.isabs(entry)]
    roots = policy.mod_roots
    if not relative or not roots:
        return None
    ordered: list[str] = []
    seen: set[str] = set()
    for entry in relative:
        for root in roots:
            path = ntpath.normpath(ntpath.join(root, entry))
            key = ntpath.normcase(path)
            if key in seen:
                continue
            seen.add(key)
            ordered.append(path)
    if not ordered:
        return None
    truncated = len(ordered) > VPP_CANDIDATE_ROOT_CAP
    return tuple(ordered[:VPP_CANDIDATE_ROOT_CAP]), truncated


def _ambiguous_vpp_hint(census: tuple[tuple[str, ...], bool] | None) -> str:
    """Remediation that names the candidates, or says they could not be named."""
    if census is None:
        detail = "candidate roots could not be enumerated"
    else:
        shown, truncated = census
        listed = "; ".join(shown)
        if truncated:
            detail = (
                f"candidate roots (truncated at {VPP_CANDIDATE_ROOT_CAP}): "
                f"{listed}"
            )
        else:
            detail = f"candidate roots: {listed}"
    return f"{VPP_PREFLIGHT_HINT}. {detail}"


def _record_ambiguous_vpp_roots(
    missing: list[str],
    requested: list[str],
    policy: dayz_test_request.RequestProjectPolicy,
) -> str:
    """Append census tokens and paths to missing; return the hint that names them.

    Paths go into missing because the tool copies that tuple onto
    vpp_missing. They also go into the hint because the same tool copies
    hint onto remediation. Both pipes are how the caller sees them.
    """
    missing.append("vpp_mod_root_ambiguous")
    census = _ambiguous_vpp_candidate_census(requested, policy)
    if census is None:
        missing.append(VPP_CANDIDATES_UNKNOWN)
    else:
        shown, truncated = census
        if truncated:
            missing.append(VPP_CANDIDATES_TRUNCATED)
        missing.extend(shown)
    return _ambiguous_vpp_hint(census)


def _proves_vpp_identity(path: str, files: object) -> bool | None:
    """True/False from the mod's own meta.cpp; None when it cannot be read.

    `publishedid` is the identity Steam assigns; the folder name is not. Every
    live form of this mod carries it. The proof is exactly ONE live assignment
    of that key whose value is the canonical decimal id. A second live
    assignment, a value with a suffix (1828439124evil), the id in a comment or
    inside another key, and a file past the read cap (a prefix proves nothing)
    all read as some other mod, never as this one.
    """
    meta = _read_or_absent(files, ntpath.join(path, _MOD_META_NAME))
    if not isinstance(meta, str):
        return None
    if len(meta) > _MAX_PREFLIGHT_READ_CHARS:
        return False
    values = _live_assignments(meta, _MOD_PUBLISHED_ID_KEY)
    return len(values) == 1 and values[0] == VPP_WORKSHOP_ID


def evaluate_vpp_preflight(
    payload: dict[str, object],
    policy: dayz_test_request.RequestProjectPolicy,
    *,
    files: object | None = None,
) -> VppPreflightResult:
    """Decide, without writing anything, whether this run may start a server.

    A run that names no admin tools may start: it is warned with
    vpp_mod_not_requested and nothing is read. Deterministic and cheap
    findings about the requested tool block (missing); what the ps1 only
    seeded best-effort warns (warnings), because this route cannot seed it
    and a server with no superadmin still boots.
    """
    if not mode_starts_server(str(payload["mode"])):
        return VppPreflightResult(
            error_code=None, missing=(), warnings=(), hint=VPP_PREFLIGHT_HINT
        )
    host = HostVppFiles() if files is None else files
    missing: list[str] = []
    warnings: list[str] = []
    hint = VPP_PREFLIGHT_HINT

    requested = [
        entry
        for entry in (
            *effective_mod_entries(payload),
            *payload.get("server_only_mods", []),
        )
        if _is_vpp_candidate(entry)
    ]
    if not requested:
        return VppPreflightResult(
            error_code=None,
            missing=(),
            warnings=("vpp_mod_not_requested",),
            hint=VPP_ABSENT_HINT,
        )
    resolved = [_resolved_mod_path(entry, policy) for entry in requested]
    paths = [path for path in resolved if path is not None]
    if not paths:
        # Every candidate is a relative name under a multi-root policy.
        # Nothing can be proven about a path the launch may not even use,
        # and "unknown" is not "authorised". The census names the concrete
        # root×name paths so the caller does not have to hunt the disk;
        # the hint leads with the absolute Workshop path, the form that
        # always verifies.
        hint = _record_ambiguous_vpp_roots(missing, requested, policy)
    else:
        proofs = [_proves_vpp_identity(path, host) for path in paths]
        if any(proof is True for proof in proofs):
            pass
        elif any(proof is False for proof in proofs):
            # Read, and it is some other mod. The name was never identity.
            missing.append("vpp_mod_identity")
        else:
            missing.append("vpp_mod_folder")

    paths = vpp_preflight_paths(payload, policy)
    config = _read_or_absent(host, paths.server_config)
    if config is _UNREADABLE:
        missing.append("server_config_unreadable")
    elif config is None:
        missing.append("server_config")
    elif len(str(config)) > _MAX_PREFLIGHT_READ_CHARS:
        # The read is capped, so a bigger file arrives truncated and a later
        # assignment contradicting the first one would be invisible. A prefix
        # is not the file: say so rather than validate the part we saw.
        missing.append("server_config_unverifiable")
    elif not _vpp_password_is_disabled(str(config)):
        missing.append("vpp_disable_password")

    superadmins = _read_or_absent(host, paths.superadmins)
    if not isinstance(superadmins, str) or not any(
        _STEAM_ID64.fullmatch(line.strip()) for line in superadmins.splitlines()
    ):
        warnings.append("vpp_superadmins_absent")
    if not isinstance(_read_or_absent(host, paths.credentials), str):
        warnings.append("vpp_credentials_absent")

    return VppPreflightResult(
        error_code=VPP_PREFLIGHT_FAILED if missing else None,
        missing=tuple(missing),
        warnings=tuple(warnings),
        hint=hint,
    )


def select_request_policy(
    payload: dict[str, object],
    policies: tuple[dayz_test_request.RequestProjectPolicy, ...],
) -> dayz_test_request.RequestProjectPolicy:
    """The one policy this payload was parsed against (mod plus dev_root)."""
    selected = next(
        (
            candidate
            for candidate in policies
            if candidate.mod == payload["mod"]
            and candidate.dev_root == payload["dev_root"]
        ),
        None,
    )
    if selected is None:
        raise ValueError("invalid_dayz_test_policy")
    return selected


def preflight_vpp_payload(
    payload: dict[str, object],
    policies: tuple[dayz_test_request.RequestProjectPolicy, ...],
    *,
    files: object | None = None,
) -> VppPreflightResult:
    return evaluate_vpp_preflight(
        payload, select_request_policy(payload, policies), files=files
    )


def preflight_vpp_request(
    raw_request: bytes,
    *,
    sealed_policies: tuple[object, ...],
    files: object | None = None,
) -> VppPreflightResult:
    """Evaluate the preflight over the request the launcher itself will parse.

    The parse is the same call with the same policies execute_native_launcher_
    transaction runs below, so the payload examined here is the payload the
    sealed worker receives. Callers that already hold the parsed payload use
    preflight_vpp_payload and do not parse twice.
    """
    semantic = tuple(item.policy for item in sealed_policies)
    parsed = dayz_test_request.parse_dayz_test_request(
        raw_request, policies=semantic
    )
    return preflight_vpp_payload(parsed.payload, semantic, files=files)


def enforce_vpp_preflight(
    payload: dict[str, object],
    policies: tuple[dayz_test_request.RequestProjectPolicy, ...],
    *,
    files: object | None = None,
) -> VppPreflightResult:
    """Refuse a server start whose requested admin tools are not usable.

    Fail closed on what was asked. A request that names no admin tool is
    warned and never refused: this launcher does not require a particular
    one. There is no bypass parameter on this route, and none is needed:
    not requesting the tool is the legitimate way to start without it.
    """
    result = preflight_vpp_payload(payload, policies, files=files)
    if result.error_code is not None:
        raise ValueError(result.error_code)
    return result


# --- Bridge arg-contract preflight (fb-20261102-120351-9077) -----------------
#
# The server bridge announces the arg-contract hash compiled into its PBO, and
# the loopback refuses the verbs that need it when that hash is not the one
# the tools send (loopback._capability_refusal_locked). A PBO built from
# another commit showed up only after the launch (9535, 9077, 7e14), so
# dayz_test_run reads the hash out of the PBO it is about to load. Only a hash
# it reads counts: a folder, file or declaration it cannot read adds
# nothing, and the loopback still answers per verb.
_SERVER_ARG_CONTRACT_DECL = re.compile(
    rb'\bconst\s+string\s+SERVER_ARG_CONTRACT_HASH\s*=\s*"([0-9a-f]{16})"\s*;'
)
_MAX_BRIDGE_PBO_BYTES = 8_000_000


def _read_bridge_pbos(mod_path: str) -> list[bytes]:
    """Every *.pbo in mod_path's addons folder, whole. OSError when it cannot."""
    addons = os.path.join(mod_path, "addons")
    blobs: list[bytes] = []
    for name in sorted(os.listdir(addons)):
        if not name.casefold().endswith(".pbo"):
            continue
        with open(os.path.join(addons, name), "rb") as handle:
            blob = handle.read(_MAX_BRIDGE_PBO_BYTES + 1)
        if len(blob) > _MAX_BRIDGE_PBO_BYTES:
            raise OSError(f"{name} is larger than {_MAX_BRIDGE_PBO_BYTES} bytes")
        blobs.append(blob)
    return blobs


# tests/__init__.py replaces this with a reader that reads nothing: the
# fixture policies name P:\Mods, where the deployed PBO lives on the dev PC.
read_bridge_pbos: Callable[[str], list[bytes]] = _read_bridge_pbos


def _bridge_mod_paths(
    entry: str, policy: dayz_test_request.RequestProjectPolicy
) -> tuple[str, ...]:
    """Every path a bridge entry may load from (fb-20261109-130856-f28c).

    An absolute entry is exact. A relative one joins each declared root, in
    order: the worker uses one of them (_resolved_mod_path), and which one is
    not known here, so the gate reads them all.
    """
    if ntpath.isabs(entry):
        return (ntpath.normpath(entry),)
    return tuple(ntpath.join(root, entry) for root in policy.mod_roots)


def bridge_contract_mismatch(
    payload: dict[str, object],
    policy: dayz_test_request.RequestProjectPolicy,
    *,
    expected: str,
) -> tuple[str, ...]:
    """The arg contracts the bridge PBOs announce, when none of them is expected.

    Empty when the run starts no server, builds the bridge itself, or when no
    PBO it can read declares a contract. A relative bridge entry is read under
    every declared root, and one root that announces the expected contract is
    enough. An isolated mod_dir is the project the worker loads, so it is read
    even if its basename is not @DayZ_MCP, and the implicit @<mod> under
    policy.mod_roots is omitted, as in dayz_test_worker._mod_entries.
    """
    if not mode_starts_server(str(payload["mode"])):
        return ()
    if payload.get("build") is True and str(payload["mod"]).casefold() == "dayz_mcp":
        return ()
    announced: set[str] = set()
    isolated = payload.get("mod_dir")
    isolated_key = (
        ntpath.normcase(ntpath.normpath(str(isolated)))
        if isinstance(isolated, str) and isolated
        else None
    )
    for entry in (*effective_mod_entries(payload), *payload.get("server_only_mods", [])):
        entry_s = str(entry)
        is_isolated = (
            isolated_key is not None
            and ntpath.normcase(ntpath.normpath(entry_s)) == isolated_key
        )
        if (
            ntpath.basename(entry_s).casefold() not in dayz_test_request._BRIDGE_BASENAMES
            and not is_isolated
        ):
            continue
        for path in _bridge_mod_paths(entry_s, policy):
            try:
                blobs = read_bridge_pbos(path)
            except OSError:
                continue
            for blob in blobs:
                announced.update(
                    match.decode("ascii")
                    for match in _SERVER_ARG_CONTRACT_DECL.findall(blob)
                )
    if expected in announced:
        return ()
    return tuple(sorted(announced))


def preflight_bridge_contract_request(
    raw_request: bytes,
    *,
    sealed_policies: tuple[object, ...],
    expected: str,
) -> tuple[str, ...]:
    """bridge_contract_mismatch over the request the launcher itself will parse."""
    semantic = tuple(item.policy for item in sealed_policies)
    parsed = dayz_test_request.parse_dayz_test_request(
        raw_request, policies=semantic
    )
    return bridge_contract_mismatch(
        parsed.payload,
        select_request_policy(parsed.payload, semantic),
        expected=expected,
    )


def _accredit_runtime_paths(
    parsed: dayz_test_request.ParsedDayzTestRequest,
    *,
    sealed_policies: tuple[
        request_path_authority.SealedRequestProjectPolicy, ...
    ],
    worker_runtime: Callable[[str, str], object],
) -> contextlib.AbstractContextManager[object]:
    """Accredit what the roles load, not only the declared lists.

    accredit_request_paths covers base_mods, extra_mods, server_mods and
    server_only_mods. The official mod_dir, the implicit project mod and the
    mission alias are only known after the worker runtime resolves them, so
    each resolved directory must also sit under one sealed policy.mod_roots
    entry. This is the same pair of checks the MCP preflight runs
    (dayz_test_tool._execute_preflight); here it runs on the launch, before
    the lease, so a mod_dir outside every mod_root never reaches -mod=.
    A kill request starts no role and loads nothing.
    """
    if parsed.payload.get("kill") is True:
        return contextlib.nullcontext()
    selected = tuple(
        item
        for item in sealed_policies
        if item.policy.mod == parsed.payload.get("mod")
        and item.policy.dev_root == parsed.payload.get("dev_root")
    )
    if len(selected) != 1:
        raise ValueError("invalid_dayz_test_path_authority")
    runtime = worker_runtime(selected[0].policy.mod, selected[0].policy.dev_root)
    from dayz_mcp.native_launcher_backend import publish_supervisor_build_paths

    publish_supervisor_build_paths(
        ntpath.join(runtime.mods_root, "@" + runtime.mod, "Addons"),
        ntpath.join(runtime.build_temp_root, runtime.mod),
    )
    try:
        mission = dayz_test_worker._mission(parsed.payload, runtime)
        directories = dayz_test_worker._effective_directories(
            parsed.payload, runtime
        )
    except dayz_test_worker.DayzTestWorkerError:
        raise ValueError("invalid_dayz_test_path_authority") from None
    return request_path_authority.accredit_runtime_resolved_paths(
        selected[0], directories=directories, mission=mission
    )


async def pin_start_ticket_after_grant(
    control_client: object, ticket: str, lease_id: str
) -> None:
    """Bind T to the lease just granted. Fail closed; do not swallow errors."""

    if not isinstance(ticket, str) or not ticket:
        return
    if not isinstance(lease_id, str) or not lease_id:
        raise NativeLauncherTransactionError("box_ticket_pin_failed")
    binder = getattr(control_client, "bind_next_start_ticket", None)
    if not callable(binder):
        raise NativeLauncherTransactionError("box_ticket_pin_failed")
    try:
        result = binder(ticket, operation_id=lease_id)
        if hasattr(result, "__await__"):
            await result
    except NativeLauncherTransactionError:
        raise
    except TypeError as error:
        raise NativeLauncherTransactionError("box_ticket_pin_failed") from error
    except Exception as error:
        raise NativeLauncherTransactionError("box_ticket_pin_failed") from error


async def execute_native_launcher_transaction(
    raw_request: bytes,
    *,
    sealed_policies: tuple[
        request_path_authority.SealedRequestProjectPolicy, ...
    ],
    worker_runtime: Callable[[str, str], object],
    control_client: _ControlClient,
    consumer: Callable[..., Awaitable[int]],
    max_wait_s: float | None = None,
    queue_progress_cb: Callable[
        [float, float | None, str | None], Awaitable[None]
    ]
    | None = None,
    box_ticket: str | None = None,
) -> int:
    if (
        type(sealed_policies) is not tuple
        or not callable(consumer)
        or not callable(worker_runtime)
    ):
        raise ValueError("invalid_native_launcher_transaction")
    semantic_policies = tuple(item.policy for item in sealed_policies)
    from dayz_mcp import box_reserve
    from dayz_mcp.server_cli import build_lock_wait_s, shared_root

    try:
        incoming = json.loads(raw_request.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        incoming = None
    if isinstance(incoming, dict):
        root_text = os.path.normpath(str(shared_root()))
        if "shared_lock_root" not in incoming:
            incoming["shared_lock_root"] = root_text
        elif not box_reserve.same_directory(str(incoming["shared_lock_root"]), root_text):
            raise ValueError("shared_lock_root_mismatch")
        policy_wait = float(build_lock_wait_s())
        if "build_lock_wait_s" not in incoming:
            incoming["build_lock_wait_s"] = policy_wait
        elif float(incoming["build_lock_wait_s"]) > policy_wait:
            raise ValueError("shared_lock_root_mismatch")
        raw_request = json.dumps(incoming, ensure_ascii=False).encode("utf-8")
    parsed = dayz_test_request.parse_dayz_test_request(
        raw_request, policies=semantic_policies
    )
    # ficha df93. Fail closed HERE: before any path is accredited, before the
    # lease is asked for and before a process exists. Both launch routes reach
    # this function -- the CLI through secure_launcher.run_secure_launcher and
    # the MCP tool through dayz_test_tool._execute_request -- so a server whose
    # requested admin tools are unusable is refused on either; one that
    # requests none is warned.
    enforce_vpp_preflight(parsed.payload, semantic_policies)

    # The runtime-resolved directories (mod_dir included) are accredited next
    # to the declared lists and stay pinned for the whole transaction.
    with request_path_authority.accredit_request_paths(
        parsed, policies=sealed_policies
    ) as accredited_paths, _accredit_runtime_paths(
        parsed, sealed_policies=sealed_policies, worker_runtime=worker_runtime
    ):
        response = await control_client.session_acquire_wait(
            "dayz-test",
            max_wait_s=max_wait_s,
            progress_cb=queue_progress_cb,
        )
        try:
            lease_token, lease_id, client_identity_json = _validate_grant(response)
            ticket = box_ticket if isinstance(box_ticket, str) and box_ticket else None
            if ticket is None:
                pending = getattr(control_client, "pending_start_ticket", None)
                if isinstance(pending, str) and pending:
                    ticket = pending
            if ticket is not None:
                await pin_start_ticket_after_grant(
                    control_client, ticket, lease_id
                )
        except NativeLauncherTransactionError as error:
            recoverable_token = (
                response.get("lease_token")
                if isinstance(response, dict)
                and response.get("status") == "active"
                else None
            )
            if isinstance(recoverable_token, str) and recoverable_token:
                try:
                    await lease_supervisor.protected_release_and_verify(
                        control_client, recoverable_token
                    )
                except BaseException as cleanup_error:
                    error.add_note(
                        "launcher cleanup degraded: "
                        f"{type(cleanup_error).__name__}"
                    )
            raise
        supervisor = lease_supervisor.LeaseHeartbeatSupervisor(
            control_client,
            lease_token=lease_token,
            lease_id=lease_id,
        )
        cancel_event = asyncio.Event()
        consumer_task: asyncio.Task[int] | None = None
        failure_task: asyncio.Task[lease_supervisor.LeaseHeartbeatError] | None = None
        primary: BaseException | None = None
        cleanup_error: BaseException | None = None
        result: int | None = None
        supervisor.start()
        try:
            consumer_task = asyncio.create_task(
                consumer(
                    canonical_request=parsed.canonical_bytes,
                    request_sha256=parsed.sha256,
                    client_identity_json=client_identity_json,
                    lease_token=lease_token,
                    cancel_event=cancel_event,
                    accredited_paths=accredited_paths,
                    heartbeat_supervisor=supervisor,
                )
            )
            failure_task = asyncio.create_task(supervisor.wait_failed())
            done, _pending = await asyncio.wait(
                (consumer_task, failure_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure_task in done:
                cancel_event.set()
                await _finish_task(consumer_task)
                raise failure_task.result()
            result = consumer_task.result()
            if type(result) is not int or not 0 <= result <= 255:
                raise NativeLauncherTransactionError("invalid_consumer_exit")
            supervisor.ensure_healthy()
        except BaseException as error:
            primary = error
        finally:
            cleanup_task = asyncio.create_task(
                _cleanup_transaction(
                    consumer_task=consumer_task,
                    failure_task=failure_task,
                    cancel_event=cancel_event,
                    supervisor=supervisor,
                    control_client=control_client,
                    lease_token=lease_token,
                )
            )
            delayed_cancellation: asyncio.CancelledError | None = None
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError as error:
                    delayed_cancellation = error
            cleanup_error = cleanup_task.result()
            if delayed_cancellation is not None and primary is None:
                primary = delayed_cancellation

        if primary is not None:
            if cleanup_error is not None:
                primary.add_note(
                    f"launcher cleanup degraded: {type(cleanup_error).__name__}"
                )
            raise primary
        if cleanup_error is not None:
            raise cleanup_error
        if result is None:
            raise NativeLauncherTransactionError("invalid_consumer_exit")
        return result
