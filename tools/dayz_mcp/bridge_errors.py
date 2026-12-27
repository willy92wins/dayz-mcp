"""Caller-facing error text: the enqueue whitelist, bridge error details, wire-safe tokens.

Maps a daemon's enqueue refusal or a bridge error result to the ToolError text
the MCP caller sees, and keeps host paths off the wire. Moved out of server.py
unchanged (backlog 71fc); server.py imports every name back, so
dayz_mcp.server.<name> is the same object.
"""

from __future__ import annotations

import math
import re
import traceback
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from dayz_mcp.agent_loop import with_next_step
from dayz_mcp.bridge_readiness import (
    READY_REASONS,
    _game_not_ready_reason,
    _target_peer_down,
    game_not_ready_error,
)
from dayz_mcp.loopback import is_printable_input_name, is_scene_id
from dayz_mcp.session_coordination import public_audit_stage


LEASE_REQUIRED_RECIPE = with_next_step(
    "lease_required: call session_acquire_wait(purpose=...)",
    "session_acquire_wait",
)
LEASE_EXPIRED_RECIPE = with_next_step(
    "lease_expired: the lease timed out. A run left RUNNING_IDLE can be "
    "re-adopted with session_acquire_wait while its grace lasts",
    "session_acquire_wait",
)
LEASE_INVALID_RECIPE = with_next_step(
    "lease_invalid: token was never valid for this client",
    "session_status",
)


RETAIL_QUARANTINE_RECIPE = (
    "retail_quarantine: a DayZ retail process is running on this machine; "
    "mutations are blocked until no DayZ retail process is running"
)
_RETAIL_QUARANTINE_REASONS = frozenset({
    "no_probe",
    "probe_error",
    "probe_malformed",
    "probe_unknown",
    "retail_present",
})


_REMOTE_ERROR_CODES = frozenset({
    "audit_failed",
    "arg_contract_mismatch",
    "bad_args",
    "bad_binding_fence",
    "bad_release_builder",
    "binding_changed",
    "broker_infrastructure_missing",
    "bridge_capability_missing",
    "bridge_disabled",
    "bad_content_length",
    "bad_id",
    "bad_json",
    "bad_json_type",
    "bad_ms",
    "bad_ms_range",
    "bad_operation_timeout",
    "bad_operation_id",
    "bad_peer",
    "bad_purpose",
    "bad_wait_timeout",
    # d17c-a: client-peer admission refused because the exact destination's
    # registered client process is known dead. Process absence, not a crash.
    "client_process_gone",
    "exec_not_allowed",
    # Broker admission refusal for every adapter verb (plan 2.2). Its detail
    # travels beside it; see _EXPANSION_UNAVAILABLE_DETAILS.
    "expansion_unavailable",
    "identity_mismatch",
    "invalid_identity",
    "lease_expired",
    "lease_invalid",
    "lease_required",
    # ah-starting-cancel-20261109-1444: the named fail-closed answers of a
    # stop that reaches the in-flight launch in STARTING. Without these the
    # daemon's 409 became remote_error and the caller could not tell a
    # pending cancel from a degraded one.
    "launch_cancel_pending",
    "launch_cancel_degraded",
    "not_found",
    "not_whitelisted",
    "queue_full",
    "retail_quarantine",
    "coordination_audit_fault",
    "coordination_repairing",
    "operation_cancelled",
    "operation_conflict",
    "operation_tombstones_saturated",
    "session_releasing",
    "ticket_expired",
    "ticket_invalid",
    "unauthorized",
    "version_blocked",
    "legacy_unbound",
    "instance_malformed",
    "instance_unknown",
    "unbound_after_restart",
    "instance_role_mismatch",
    "instance_ambiguous",
    "instance_unattributed",
    "binding_not_ready",
    "binding_retired",
    "instance_peer_collision",
    "instance_config_missing",
    "instance_config_mismatch",
    "creation_time_unreadable",
    # run-fence refusals emitted by loopback._enqueue_run_rejection and loopback._enqueue_command.
    "run_not_owned",
    "run_state_unavailable",
    "run_protected",
    "enqueue_cancelled",
    # #578: a server verb in a client run whose server is on another machine.
    "server_remote",
    # lease-grant race surfaced by session_coordination._validate_token_locked on /enqueue.
    "session_granting",
    # dayz_test_foreground refusals (process_lifecycle.foreground_run, 8b1c).
    # run_not_found and run_not_adopted also reach the callers of close and
    # reap by name now, where they read remote_error.
    "run_not_found",
    "run_not_adopted",
    "window_not_found",
    "foreground_failed",
    # 5c8e: the launch focus guard's give-back has not settled yet.
    "focus_guard_busy",
    # Loopback HTTP capture sink refusals.
    "http_capture_limit",
    "live_profile_refused",
    "unknown_capture",
})
_STALE_TICKET_ERRORS = frozenset({"ticket_expired", "ticket_invalid"})
_STALE_LEASE_ERRORS = frozenset({"lease_expired", "lease_invalid"})
_ENQUEUE_HINT_MAX_CHARS = 240
# ready.reason tokens that are not /enqueue whitelist codes. Treating them as
# unknown collapses the only identifier a caller can use to tell a loading
# client from a real enqueue failure -- if that token actually travelled on
# the enqueue payload. Global /status readiness is computed separately and
# does not by itself prove a given /enqueue was refused with this code.
_PUBLISHED_NOT_READY_CODES = frozenset(
    reason
    for reason in READY_REASONS
    if reason != "ready" and reason not in _REMOTE_ERROR_CODES
)


def _carriable_hint(payload: object) -> str | None:
    """Accredited-daemon prose travels only beside a whitelist code, bounded; it
    never replaces the code."""
    if not isinstance(payload, dict):
        return None
    hint = payload.get("hint")
    if type(hint) is not str:
        return None
    if not 0 < len(hint) <= _ENQUEUE_HINT_MAX_CHARS:
        return None
    if hint != hint.strip():
        return None
    if not hint.isprintable():
        return None
    return hint


def _log_opaque_failure(runtime: Any, tool: str, exc: BaseException) -> None:
    """Write the dropped cause to the LOCAL log, never to the wire.

    The wire carries the exception type alone because the message can hold host
    paths, and that protection stays. What was missing is the other half: nothing
    printed the cause anywhere, so `dayz_test_failed:ValueError` reached the caller
    with the answer one frame away in ``__cause__``. Two sessions spent an afternoon
    each on that silence on 2026-08-21. The client process's stderr is local, so the
    full chain belongs there.

    Never raises: a diagnostic that masks the failure it describes is worse than none.
    """
    sink = getattr(runtime, "_log", None)
    if not callable(sink):
        return
    try:
        detail = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ).rstrip()
        sink(f"[{tool}] opaque failure; full cause (local only):\n{detail}")
    except Exception:
        try:
            sink(f"[{tool}] opaque failure: {type(exc).__name__}")
        except Exception:
            pass


def _wire_safe_error(runtime: Any, tool: str, detail: object) -> str:
    """Reduce a backend error to the token the wire may carry.

    A capture failure reports what actually broke, and what broke is described
    with a host path: `mcp_capture` names GRAB_SCRIPT when the grab script is
    missing, forwards the grab backend's stderr when it fails, and forwards the
    exception text otherwise. Any of those puts C:\\Users\\<name>\\... in front of
    whoever called the tool, on a wire that reaches other machines.

    The leading token before the first colon is our own constant
    (`capture_backend_failed`, `capture_timeout`), so that part travels and the
    detail goes to the local log -- the same split `_typed_dayz_test_value_errors`
    already applies, for the same reason. A token that is not identifier-shaped is
    replaced rather than trusted: the point is a searchable name, never the text.
    """
    text = str(detail)
    token = text.split(":", 1)[0].strip()
    if text != token:
        sink = getattr(runtime, "_log", None)
        if callable(sink):
            try:
                sink(f"[{tool}] error detail (local only): {text}")
            except Exception:
                pass
    return token if _is_safe_error_token(token) else f"{tool}_failed"


def _is_safe_error_token(value: str) -> bool:
    """True for a bare identifier-shaped token, which cannot hold a host path.

    Deliberately strict: no dot, colon, separator, space or quote survives, so a
    stdlib message (`invalid literal for int() with base 10: 'x'`) is rejected
    and stays mute, while a source constant (`invalid_session_lease`) passes.
    """
    return (
        3 <= len(value) <= 64
        and value[0].isascii()
        and value[0].isalpha()
        and all(char.isascii() and (char.isalnum() or char == "_") for char in value)
    )


# Types whose ``code`` is a source constant and may follow the class name.
# CliContractError is server_cli (relative_shared_root, invalid_build_lock_wait).
_WIRE_CODE_TYPES = frozenset({
    "NativeLauncherBackendError",
    "CliContractError",
})


def _opaque_dayz_test_failure(exc: BaseException) -> str:
    """`dayz_test_failed:<Type>`, plus `:<code>` when the failure named one.

    NativeLauncherBackendError (native_launcher_backend.py) keeps a source
    constant in ``code`` -- invalid_native_launcher_environment,
    native_launcher_create_failed, ... -- and any host detail in ``detail``,
    which never travels. CliContractError carries the same kind of ``code``
    (relative_shared_root, invalid_build_lock_wait). Only an identifier-shaped
    code crosses the wire. An identifier-shaped ``fine_code`` is appended as a
    fourth part.
    Ficha ae65 (2026-09-04): build=true died in that backend and the caller saw
    the class name alone, with the code one frame away in the local log.
    """
    name = type(exc).__name__
    code = getattr(exc, "code", None) if name in _WIRE_CODE_TYPES else None
    if isinstance(code, str) and _is_safe_error_token(code):
        fine_code = getattr(exc, "fine_code", None)
        if isinstance(fine_code, str) and _is_safe_error_token(fine_code):
            return f"dayz_test_failed:{name}:{code}:{fine_code}"
        return f"dayz_test_failed:{name}:{code}"
    return f"dayz_test_failed:{name}"


_CONTROL_CLIENT_ERROR_CODES = frozenset({
    "credential_source_untrusted",
    "client_policy_untrusted_open_new_session",
    "daemon_credential_desynchronized",
    "daemon_reaccreditation_failed_open_new_session",
    "daemon_bad_body",
    "daemon_bad_session_response",
    "daemon_identity_unverified",
    "daemon_response_ambiguous",
    "daemon_unavailable",
    "session_cleanup_failed",
    "session_transition_conflict",
    "session_wait_timeout",
    "stale_client_credential_refresh_failed",
    "stale_client_credential_retry_rejected",
    "stale_client_credential_retry_transport_failed",
})


def _published_not_ready_code(payload: object) -> str | None:
    """Return a published ready.reason carried on an enqueue-shaped payload.

    `_remote_error_code` only accepts `_REMOTE_ERROR_CODES`. These tokens live
    on bridge_status.ready.reason instead, so a payload that names them as
    `error` or `reason` used to become the bare token remote_error.

    Conditional: this recovers the token only when the enqueue body itself
    carries it. A status snapshot with ready.reason=client_not_polling does
    not imply that a given /enqueue was refused with that code.
    """
    if not isinstance(payload, dict):
        return None
    candidates: list[object] = [payload.get("error"), payload.get("reason")]
    ready = payload.get("ready")
    if isinstance(ready, dict):
        candidates.append(ready.get("reason"))
    for value in candidates:
        if isinstance(value, str) and value in _PUBLISHED_NOT_READY_CODES:
            return value
    return None


def _remote_error_code(payload: object) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str) and error in _REMOTE_ERROR_CODES:
            return error
        published = _published_not_ready_code(payload)
        if published is not None:
            return published
    return "remote_error"


# The only details the broker publishes with expansion_unavailable (plan
# 2.2, loopback._expansion_refusal_payload). Anything else is dropped, not
# echoed: detail is a closed token set, not prose.
_EXPANSION_UNAVAILABLE_DETAILS = frozenset({
    "adapter_not_loaded",
    "adapter_contract_mismatch",
    "lease_close_not_supported",
})


def _expansion_unavailable_detail(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    detail = payload.get("detail")
    if isinstance(detail, str) and detail in _EXPANSION_UNAVAILABLE_DETAILS:
        return detail
    return None


_UI_ECHO_VERBS = frozenset({"ui_click", "ui_focus", "ui_set_text", "ui_tree"})
_UI_CLICK_DIAGNOSTIC_KEYS = ("handler", "user_id", "clicked")
_UI_ECHO_KEYS = ("requested_path", "requested_root", "matched_path")
# vehicle_prepare_fixture fills these before fixture_not_ready
# (MCPBridge.c PopulateTelemetryObject + vehicle_fixture_ready). The
# expected WheelCount() is not on the wire; do not invent it (fb-b1ff).
_FIXTURE_NOT_READY_TELEMETRY_KEYS = ("wheel_count", "fuel_fraction", "attachment_count")
_FIXTURE_SCALAR_STR_MAX = 32


def _format_fixture_scalar(value: object) -> str | None:
    """Unquoted [EXACT] form for allowlisted fixture scalars.

    int/float/bool match the published message (``wheel_count=2``). A JSON
    string ``'2'`` must not become Python ``!r`` quotes (``wheel_count='2'``).
    Non-numeric strings are omitted, not leaked.
    """
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return repr(value)
    if isinstance(value, str) and 0 < len(value) <= _FIXTURE_SCALAR_STR_MAX:
        negative = value.startswith("-") and len(value) > 1
        text = value[1:] if negative else value
        if text.isdigit():
            parsed_int = int(text, 10)
            return str(-parsed_int if negative else parsed_int)
        left, sep, right = text.partition(".")
        if sep and left.isdigit() and right.isdigit():
            parsed = float(f"{'-' if negative else ''}{left}.{right}")
            if math.isfinite(parsed):
                return repr(parsed)
    return None


def _fixture_not_ready_detail(result: dict[str, Any]) -> str:
    pairs: list[str] = []
    telemetry = result.get("telemetry")
    if isinstance(telemetry, dict):
        for key in _FIXTURE_NOT_READY_TELEMETRY_KEYS:
            if key not in telemetry:
                continue
            rendered = _format_fixture_scalar(telemetry[key])
            if rendered is None:
                continue
            pairs.append(f"{key}={rendered}")
    if "vehicle_fixture_ready" in result:
        rendered = _format_fixture_scalar(result["vehicle_fixture_ready"])
        if rendered is not None:
            pairs.append(f"vehicle_fixture_ready={rendered}")
    if not pairs:
        return ""
    # P34-P2-1: label the blob so a client does not read wheel_count= as the
    # cause. expected (WheelCount()) is not on the wire; do not invent it.
    return "observed=" + " ".join(pairs)


# vehicle_door fills vehicle_door.slot, state and phase before door_missing
# (MCPBridge.c DispatchVehicleDoor). slot is the car script's slot name for the
# crew door's seat, never caller input; a value that is not a plain slot token
# is omitted, not leaked. source is caller input and stays out.
_VEHICLE_DOOR_SLOT_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


def _vehicle_door_missing_detail(result: dict[str, Any]) -> str:
    report = result.get("vehicle_door")
    if not isinstance(report, dict):
        return ""
    pairs: list[str] = []
    slot = report.get("slot")
    if isinstance(slot, str) and _VEHICLE_DOOR_SLOT_RE.fullmatch(slot):
        pairs.append(f"slot={slot}")
    if report.get("state") == "missing":
        pairs.append("state=missing")
    phase = report.get("phase")
    if (
        isinstance(phase, (int, float))
        and not isinstance(phase, bool)
        and math.isfinite(phase)
    ):
        pairs.append(f"phase={float(phase)!r}")
    return " ".join(pairs)


# input_trigger, input_override and input_override_server fill their reply
# before refusing (MCPClientBridge.c DispatchInputTrigger, DispatchInputOverride;
# MCPBridge.c DispatchInputOverrideServer). Only a
# known released_by and 0/1 facts cross, and each code publishes only its own
# facts: the reply is one flat class, so an unread fact still arrives as 0.
# input_unknown, input_locked and input_override_refused carry the action that
# failed as observed=name=<name>, read from the single inputs[] entry the
# bridge fills with it and kept only when it is a printable input name.
_INPUT_TRIGGER_RELEASED_BY = frozenset(
    {"phase", "ttl", "restore", "player_changed", "shutdown"}
)
# No code of this module reads it since input_not_drivable and its reason
# token went away; dayz_mcp.server still re-exports it and its facade test
# pins every name the server module carried.
_INPUT_TRIGGER_REASON_RE = re.compile(r"[a-z_]{1,64}")
_INPUT_TRIGGER_OBSERVED_KEYS: dict[str, tuple[str, ...]] = {
    "input_unknown": ("name",),
    "input_locked": ("name",),
    "input_override_refused": ("name",),
    "not_held": ("released_by",),
    "aborted": ("released_by",),
}
_INPUT_OVERRIDE_UNAVAILABLE_TEXT = (
    "this build has no UAInterface.SyncedOverride: DayZDiag 1.30 has it and "
    "the retail client does not"
)


def _input_trigger_detail(result: dict[str, Any]) -> str:
    report = result.get("input_trigger")
    if not isinstance(report, dict):
        return ""
    pairs: list[str] = []
    code = str(result.get("error") or "")
    observed: list[str] = []
    for key in _INPUT_TRIGGER_OBSERVED_KEYS.get(code, ()):
        if key == "name":
            entries = report.get("inputs")
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and is_printable_input_name(entry.get("name")):
                        observed.append(f"name={entry['name']}")
                        break
            continue
        value = report.get(key)
        if key == "released_by":
            if isinstance(value, str) and value in _INPUT_TRIGGER_RELEASED_BY:
                observed.append(f"released_by={value}")
        elif isinstance(value, int) and value in (0, 1):
            # Enforce sends a bool as 0 or 1; Python's bool is an int too.
            observed.append(f"{key}={int(value)}")
    if observed:
        pairs.append("observed=" + " ".join(observed))
    return "; ".join(pairs)


# player_move fills its reply before refusing (MCPClientBridge.c
# DispatchPlayerMove). Only a known released_by crosses, and only on the two
# codes that are about a release: not_held (the last release, when there was
# one) and aborted (what ended the hold first).
_PLAYER_MOVE_RELEASED_BY = frozenset(
    {"hold", "phase", "ttl", "arrived", "restore", "player_changed", "shutdown"}
)
_PLAYER_MOVE_RELEASE_CODES = frozenset({"not_held", "aborted"})


def _player_move_detail(result: dict[str, Any]) -> str:
    if str(result.get("error") or "") not in _PLAYER_MOVE_RELEASE_CODES:
        return ""
    report = result.get("player_move")
    if not isinstance(report, dict):
        return ""
    released_by = report.get("released_by")
    if isinstance(released_by, str) and released_by in _PLAYER_MOVE_RELEASED_BY:
        return f"observed=released_by={released_by}"
    return ""


# player_view_set fills person_view and camera_class before view_not_applied
# (MCPClientBridge.c PostPlayerViewSetJob). Only first or third and a plain
# class-name token cross; anything else is omitted, not leaked. A null camera
# reads back as camera_class "", which is omitted too, as the tool says.
_PLAYER_VIEW_CAMERA_CLASS_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


def _object_set_health_detail(result: dict[str, Any]) -> str:
    # health_not_applied keeps the after read. Only those two numbers cross.
    if str(result.get("error") or "") != "health_not_applied":
        return ""
    report = result.get("object_health")
    if not isinstance(report, dict):
        return ""
    health01_after = report.get("health01_after")
    health_level_after = report.get("health_level_after")
    if isinstance(health01_after, bool) or not isinstance(health01_after, (int, float)):
        return ""
    if not math.isfinite(float(health01_after)):
        return ""
    if isinstance(health_level_after, bool) or not isinstance(health_level_after, int):
        return ""
    return f"observed=health01_after={health01_after} health_level_after={health_level_after}"


# ui_menu_set fills ui_menu before ui_menu_busy, ui_menu_not_opened and
# ui_menu_not_closed (MCPClientBridge.c DispatchUiMenuSet/PostUiMenuJob),
# and ui_map_set fills ui_map before ui_map_not_set and ui_map_widget_missing
# (DispatchUiMapSet/PostUiMapJob). Only the values the bridge read cross, each
# dropped when it is not of the shape below; no pair left keeps the bare code.
_UI_MENU_ERROR_CODES = frozenset(
    {"ui_menu_busy", "ui_menu_not_opened", "ui_menu_not_closed"}
)
_UI_MENU_MAP_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


def _ui_menu_set_detail(result: dict[str, Any]) -> str:
    if str(result.get("error") or "") not in _UI_MENU_ERROR_CODES:
        return ""
    report = result.get("ui_menu")
    if not isinstance(report, dict):
        return ""
    pairs: list[str] = []
    for key in ("open_before", "open_after"):
        value = report.get(key)
        if isinstance(value, int) and value in (0, 1):
            pairs.append(f"{key}={int(value)}")
    class_name = report.get("class_name")
    if isinstance(class_name, str) and _UI_MENU_MAP_TOKEN_RE.fullmatch(class_name):
        pairs.append(f"class_name={class_name}")
    for key in ("menu_id_before", "menu_id_after"):
        value = report.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            pairs.append(f"{key}={value}")
    if not pairs:
        return ""
    return "observed=" + " ".join(pairs)


def _ui_map_set_detail(result: dict[str, Any]) -> str:
    code = str(result.get("error") or "")
    if code not in {"ui_map_not_set", "ui_map_widget_missing"}:
        return ""
    report = result.get("ui_map")
    if not isinstance(report, dict):
        return ""
    if code == "ui_map_widget_missing":
        class_name = report.get("class_name")
        if isinstance(class_name, str) and _UI_MENU_MAP_TOKEN_RE.fullmatch(class_name):
            return f"observed=class_name={class_name}"
        return ""
    pairs: list[str] = []
    for key in ("scale_before", "scale_after"):
        value = report.get(key)
        if _is_finite_number(value):
            pairs.append(f"{key}={repr(float(value))}")
    for key in ("center_before", "center_after"):
        value = report.get(key)
        if (
            isinstance(value, list)
            and len(value) == 2
            and all(_is_finite_number(item) for item in value)
        ):
            pairs.append(
                f"{key}=[{repr(float(value[0]))},{repr(float(value[1]))}]"
            )
    class_name = report.get("class_name")
    if isinstance(class_name, str) and _UI_MENU_MAP_TOKEN_RE.fullmatch(class_name):
        pairs.append(f"class_name={class_name}")
    if not pairs:
        return ""
    return "observed=" + " ".join(pairs)


def _player_view_set_detail(result: dict[str, Any]) -> str:
    if str(result.get("error") or "") != "view_not_applied":
        return ""
    pairs: list[str] = []
    person_view = result.get("person_view")
    if person_view in ("first", "third"):
        pairs.append(f"person_view={person_view}")
    camera_class = result.get("camera_class")
    if isinstance(camera_class, str) and _PLAYER_VIEW_CAMERA_CLASS_RE.fullmatch(camera_class):
        pairs.append(f"camera_class={camera_class}")
    if not pairs:
        return ""
    return "observed=" + " ".join(pairs)


# scene_clear fills scene_clear with the pair that blocked it before refusing
# with scene_shared (MCPBridge.c RefuseSceneShared): two registry ids and the
# scene each was registered under. Only positive ints and scene ids cross.
def _scene_shared_detail(result: dict[str, Any]) -> str:
    report = result.get("scene_clear")
    if not isinstance(report, dict):
        return ""
    pairs: list[str] = []
    for id_key, scene_key in (
        ("carrier_id", "carrier_scene_id"),
        ("carried_id", "carried_scene_id"),
    ):
        object_id = report.get(id_key)
        scene_id = report.get(scene_key)
        if (
            isinstance(object_id, int)
            and not isinstance(object_id, bool)
            and object_id > 0
            and is_scene_id(scene_id)
        ):
            pairs.append(f"{id_key}={object_id} {scene_key}={scene_id}")
    return " ".join(pairs)


# actor_emote fills emote_state before its three refusals (MCPClientBridge.c
# DispatchActorEmote, PostActorEmoteJob): rejected for emote_rejected and
# no_emote_playing, timed_out for emote_timed_out. Only those two values
# cross, and only on those codes. An emote_rejected from a new emote's three
# checks also fills reason, the check that refused it, and stance, the local
# player's then (36fa); only these names cross, and only on emote_rejected.
_ACTOR_EMOTE_ERROR_STATES = frozenset({"rejected", "timed_out"})
_ACTOR_EMOTE_STATE_CODES = frozenset(
    {"emote_rejected", "no_emote_playing", "emote_timed_out"}
)
_ACTOR_EMOTE_REASONS = frozenset(
    {"is_emote_playing", "can_play_emote", "can_play_emote_client_check"}
)
_ACTOR_EMOTE_STANCES = frozenset(
    {"erect", "crouch", "prone", "raised_erect", "raised_crouch", "raised_prone"}
)


def _ai_emote_detail(result: dict[str, Any]) -> str:
    # ai_emote (plan 3.5; docs/expansion-ai-adapter.md:164-166): only this text
    # crosses on ok=false, and every server answer carries emote_pending.
    # npc_dormant (round B) reaches this same path: _bridge_error keeps it
    # as the message head (not remote_error/bad_args) and this detail adds
    # observed=emote_pending=false, since the dispatch refused before any
    # SetEmote write and left no request pending.
    pending = "true" if result.get("emote_pending") else "false"
    state = result.get("emote_state")
    if isinstance(state, str) and state in _ACTOR_EMOTE_ERROR_STATES:
        return f"observed=emote_state={state} emote_pending={pending}"
    return f"observed=emote_pending={pending}"


def _actor_emote_detail(result: dict[str, Any]) -> str:
    code = str(result.get("error") or "")
    if code not in _ACTOR_EMOTE_STATE_CODES:
        return ""
    parts: list[str] = []
    reason = result.get("reason")
    if code == "emote_rejected" and isinstance(reason, str) and reason in _ACTOR_EMOTE_REASONS:
        parts.append(f"reason={reason}")
    pairs: list[str] = []
    state = result.get("emote_state")
    if isinstance(state, str) and state in _ACTOR_EMOTE_ERROR_STATES:
        pairs.append(f"emote_state={state}")
    stance = result.get("stance")
    if code == "emote_rejected" and isinstance(stance, str) and stance in _ACTOR_EMOTE_STANCES:
        pairs.append(f"stance={stance}")
    if pairs:
        parts.append("observed=" + " ".join(pairs))
    return "; ".join(parts)


# action_use's and action_hold's deploy (204e): an ActionDeployObject whose Can
# was false answers hologram_colliding with the local hologram the client read
# (MCPClientBridge.c ApplyDeployRefusal): the checks that refuse it, the
# projection's position, and the distances from the player between which the
# camera ray's hit must fall for it not to float. Only the five check names,
# three finite coordinates and finite non-negative distances cross.
_HOLOGRAM_COMMANDS = frozenset(
    {
        "action_use",
        "action_use_door",
        "action_use_target",
        "action_use_component",
        "action_hold",
    }
)
_HOLOGRAM_CHECKS = (
    "is_floating",
    "is_colliding_bbox",
    "is_clipping_roof",
    "is_base_viable",
    "height_placement_check",
)
# action_use's and action_hold's world-target search (b951): hit type pattern
# and nearest-list cap accepted from result.target_search.
_ACTION_SEARCH_TYPE_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_ACTION_SEARCH_NEAREST_MAX = 8


def _is_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _hologram_colliding_detail(result: dict[str, Any]) -> str:
    report = result.get("hologram")
    if not isinstance(report, dict):
        return ""
    pairs: list[str] = []
    checks = report.get("checks")
    if isinstance(checks, list):
        names = [name for name in _HOLOGRAM_CHECKS if name in checks]
        if names:
            pairs.append("hologram_checks=" + ",".join(names))
    pos = report.get("pos")
    if isinstance(pos, list) and len(pos) == 3 and all(_is_finite_number(v) for v in pos):
        pairs.append("hologram_pos=" + ",".join(repr(float(v)) for v in pos))
    for key in ("min_m", "max_m"):
        value = report.get(key)
        if _is_finite_number(value) and float(value) >= 0.0:
            pairs.append(f"hologram_{key}={float(value)!r}")
    if not pairs:
        return ""
    return "observed=" + " ".join(pairs)


def _target_not_found_detail(result: dict[str, Any]) -> str:
    report = result.get("target_search")
    if not isinstance(report, dict):
        return ""
    pairs: list[str] = []
    for key, label in (("center", "search_center"), ("player_pos", "player_pos")):
        pos = report.get(key)
        if isinstance(pos, list) and len(pos) == 3 and all(_is_finite_number(v) for v in pos):
            pairs.append(f"{label}=" + ",".join(repr(float(v)) for v in pos))
    radius = report.get("radius")
    if _is_finite_number(radius) and float(radius) >= 0.0:
        pairs.append(f"search_radius={float(radius)!r}")
    scanned = report.get("scanned")
    if isinstance(scanned, int) and not isinstance(scanned, bool) and scanned >= 0:
        pairs.append(f"scanned={scanned}")
    nearest_overflow = False
    nearest = report.get("nearest")
    if isinstance(nearest, list):
        items: list[str] = []
        for entry in nearest:
            if not isinstance(entry, dict):
                continue
            hit_type = entry.get("type")
            distance = entry.get("distance")
            if (
                isinstance(hit_type, str)
                and _ACTION_SEARCH_TYPE_RE.fullmatch(hit_type) is not None
                and _is_finite_number(distance)
                and float(distance) >= 0.0
            ):
                if len(items) < _ACTION_SEARCH_NEAREST_MAX:
                    items.append(f"{hit_type}@{float(distance)!r}")
                else:
                    nearest_overflow = True
        if items:
            pairs.append("nearest=" + ",".join(items))
    truncated = report.get("truncated")
    # Enforce sends its bool truncated as the int 0 or 1 through JsonSerializer,
    # as for created in _ai_group_spawn_detail; a Python True crosses too.
    truncated_set = truncated is True or (type(truncated) is int and truncated == 1)
    if truncated_set or nearest_overflow:
        pairs.append("nearest_truncated=1")
    if not pairs:
        return ""
    return "observed=" + " ".join(pairs)


# ai_group_spawn refusals fill the ai_group report before refusing
# (MCPExpansionAI.c AISpawnRefuse :688-695, args_read :727 and :735-745).
# Only this verb crosses here; ai_group_order has its own field/allowed
# branch below and ai_emote its emote_pending one (_ai_emote_detail),
# while ai_group_state publishes a different shape and stays bare. The
# field is an allowlist, not an echo: the adapter only ever writes the
# names in _AI_GROUP_SPAWN_FIELDS for a spawn refusal
# (DispatchAIGroupSpawn).
_AI_GROUP_SPAWN_FIELDS = frozenset(
    {
        "behaviour",
        "count",
        "faction",
        "formation",
        "loadout",
        "pos",
        "scene_id",
        "spawn_token",
        "waypoints",
    }
)
_AI_GROUP_SPAWN_CREATED_CODES = frozenset(
    {"ai_limit_reached", "bad_args", "scene_full", "spawn_failed"}
)
_AI_GROUP_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_AI_GROUP_ALLOWED_MAX = 64
_AI_GROUP_WAYPOINT_NUMBERS_MAX = 96


def _ai_group_spawn_detail(result: dict[str, Any]) -> str:
    code = str(result.get("error") or "")
    report = result.get("ai_group")
    if not isinstance(report, dict):
        return ""
    parts: list[str] = []
    if code == "bad_args":
        field = report.get("field")
        if isinstance(field, str) and field in _AI_GROUP_SPAWN_FIELDS:
            parts.append(f"field={field}")
        allowed = report.get("allowed")
        if isinstance(allowed, list):
            names = [
                name
                for name in allowed[:_AI_GROUP_ALLOWED_MAX]
                if isinstance(name, str) and _AI_GROUP_TOKEN_RE.fullmatch(name)
            ]
            if names:
                parts.append("allowed=" + ",".join(names))
        args_read = report.get("args_read")
        if isinstance(args_read, dict):
            read: list[str] = []
            faction = args_read.get("faction")
            if isinstance(faction, str) and _AI_GROUP_TOKEN_RE.fullmatch(faction):
                read.append(f"faction={faction}")
            count = args_read.get("count")
            if isinstance(count, int) and not isinstance(count, bool):
                read.append(f"count={count}")
            waypoints = args_read.get("waypoints")
            if (
                isinstance(waypoints, list)
                and len(waypoints) <= _AI_GROUP_WAYPOINT_NUMBERS_MAX
                and all(_is_finite_number(value) for value in waypoints)
            ):
                read.append(
                    "waypoints=" + ",".join(repr(float(value)) for value in waypoints)
                )
            if read:
                parts.append("args_read=" + " ".join(read))
    if code == "ai_limit_reached":
        for key in ("living", "limit"):
            value = report.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                parts.append(f"{key}={value}")
    created = report.get("created")
    # Enforce sends its bool created (MCPExpansionAI.c:37) as the int 0
    # or 1 through JsonSerializer, as at :459-461 above; a Python bool
    # from a hand-built result crosses too. Anything else is omitted.
    if isinstance(created, bool):
        created_value = created
    elif type(created) is int and created in (0, 1):
        created_value = bool(created)
    else:
        created_value = None
    if code in _AI_GROUP_SPAWN_CREATED_CODES and created_value is not None:
        parts.append(f"created={'true' if created_value else 'false'}")
    return "; ".join(parts)


# ai_group_order refusals fill the same ai_group report before refusing
# (MCPExpansionAI.c DispatchAIGroupOrder). Only field and allowed cross:
# created is a spawn fact (an order's always-false default would read as
# "nothing was created") and args_read is a spawn-only read-back, so
# neither is read here. The field is an allowlist, not an echo.
_AI_GROUP_ORDER_FIELDS = frozenset(
    {"behaviour", "formation", "group_id", "speed", "waypoints"}
)


def _ai_group_order_detail(result: dict[str, Any]) -> str:
    if str(result.get("error") or "") != "bad_args":
        return ""
    report = result.get("ai_group")
    if not isinstance(report, dict):
        return ""
    parts: list[str] = []
    field = report.get("field")
    if isinstance(field, str) and field in _AI_GROUP_ORDER_FIELDS:
        parts.append(f"field={field}")
    allowed = report.get("allowed")
    if isinstance(allowed, list):
        names = [
            name
            for name in allowed[:_AI_GROUP_ALLOWED_MAX]
            if isinstance(name, str) and _AI_GROUP_TOKEN_RE.fullmatch(name)
        ]
        if names:
            parts.append("allowed=" + ",".join(names))
    return "; ".join(parts)


_PLAYER_RESPAWN_COMMANDS = frozenset({"player_respawn", "player_respawn_survivor"})
# The client bridge refuses a respawn of its living, conscious, free local
# player before anything changes (DispatchPlayerRespawn, MCPClientBridge.c):
# vanilla's MissionServer.OnClientRespawnEvent kills only an unconscious or
# restrained player and leaves any other living one alone. player_kill is not
# in PUBLIC_NEXT_TOOLS, so the way out is named in the text, not next_step=.
# vehicle_enter's seat job ends with timeout when the server did not read the
# player in the driver seat with the get-in over within the bridge's 5 s. The
# server command is not cancelled, so the player can still end in the vehicle
# on the server (G1b run 1792c310: boat, server in_vehicle 1, client on foot).
# vehicle_enter never runs the client get-in, so the client is not seated either way.
VEHICLE_ENTER_TIMEOUT_TEXT = (
    "the server get-in was not confirmed in time and is not cancelled: read "
    "query_all_players (in_vehicle) before a retry; vehicle_enter seats the "
    "server's player only, the client stays on foot (vehicle_enter with "
    "authority='client' is the client seat)"
)

PLAYER_ALIVE_CONSCIOUS_TEXT = (
    "the local player is alive, conscious and not restrained; vanilla respawns only a "
    "dead, unconscious or restrained player, so nothing was requested (player_kill "
    "first for a new body)"
)


# A reply the game sent that POST /result could not read as JSON
# (fb-20261226-035635-6ff6): the caller must know the game answered, the reply
# did not read, and a command that changes something may already have run.
REPLY_NOT_JSON_TEXT = (
    "the game answered, but its reply could not be read as JSON; an order that "
    "changes something may already have been done, so check the state before "
    "repeating it"
)
# "position ", a decimal and ": " plus the excerpt's 80 characters at most.
_REPLY_NOT_JSON_DETAIL_MAX_CHARS = 128


def _reply_not_json_detail(result: dict[str, Any]) -> str:
    detail = result.get("detail")
    if (
        isinstance(detail, str)
        and detail
        and detail.isprintable()
        and len(detail) <= _REPLY_NOT_JSON_DETAIL_MAX_CHARS
    ):
        return f"{REPLY_NOT_JSON_TEXT}; {detail}"
    return REPLY_NOT_JSON_TEXT


def _bridge_error_detail(result: dict[str, Any], cmd: str | None) -> str:
    """Diagnostics the bridge filled BEFORE deciding the error, as message text.

    ui_click sets user_id, handler and clicked before it settles on not_handled
    (MCPClientBridge.c:1465-1480), and the four core UI verbs echo their request
    (ui_request, MCPClientBridge.c:2199-2218). Only the message of a ToolError
    crosses the MCP wire, so a bare code threw away the two fields that
    discriminate the cause (fb-20260829-221423-b2c4).

    vehicle_prepare_fixture is the same shape for fixture_not_ready
    (fb-20260911-230927-b1ff): telemetry.wheel_count was already on the
    result and the Python layer raised the bare code. Expected axle count
    is not in the echo, so the allowlist is observed scalars only, published
    under an ``observed=`` label (P34-P2-1). Do not invent ``expected``.

    vehicle_door's door_missing is the third: the bridge already filled the
    empty crew-door slot, and the caller needs it to fill that slot
    (inventory_attach takes slot=). Only slot, state and phase cross.

    input_trigger, input_override and input_override_server are the fourth:
    their refusals carry observed= with the facts of that code only:
    name=<action> for input_unknown, input_locked and input_override_refused
    (the action the bridge refused, kept only when it is a printable input
    name) and released_by for not_held and aborted.
    input_override_unavailable carries the fixed _INPUT_OVERRIDE_UNAVAILABLE_TEXT.

    player_move is the fifth: not_held and aborted carry observed=released_by=
    with a known release cause, and nothing else crosses.

    player_view_set is the sixth: view_not_applied carries observed= with the
    person_view and camera_class it read back, so the caller sees which view
    and camera the engine kept. An empty camera_class (a null camera) is left
    out.

    scene_clear is the seventh: scene_shared carries the pair that blocked it,
    carrier_id and carrier_scene_id, then carried_id and carried_scene_id.

    object_set_health is the eighth: health_not_applied carries
    observed=health01_after=<v> health_level_after=<n>, the same-tick read-back.

    actor_emote is the ninth: emote_rejected, no_emote_playing and
    emote_timed_out carry observed=emote_state= (rejected or timed_out). An
    emote_rejected from a new emote's checks also carries reason= (the check
    that refused it) and stance= in observed= (36fa). ai_emote carries
    observed=emote_pending= on every ok=false bridge answer, keeping
    emote_state= when rejected or timed_out.

    action_use and action_hold are the tenth: a deploy's hologram_colliding
    carries observed= with hologram_checks, hologram_pos, hologram_min_m and
    hologram_max_m (204e), and a world target's target_not_found carries
    observed= with search_center, player_pos, search_radius, scanned, nearest
    and nearest_truncated (b951).

    world_spawn's vehicle_eject_failed carries the retained object_id so an
    MCP caller can retry cleanup after its unsupported-lifetime rollback.

    ai_group_spawn is the eleventh: a refusal before creation carries
    field, allowed, args_read and created from its ai_group report, and
    ai_limit_reached also carries living and limit (plan 3.1). Only the
    allowlisted field names and token-checked values cross, capped.

    ai_group_order is the twelfth: a bad_args refusal carries only field
    and allowed from its ai_group report. No created (a spawn fact whose
    always-false order default would confuse) and no args_read.

    ui_menu_set and ui_map_set are the thirteenth: ui_menu_busy,
    ui_menu_not_opened and ui_menu_not_closed carry observed= with
    open_before, open_after, class_name (when the map is open),
    menu_id_before and menu_id_after from ui_menu; ui_map_not_set carries
    observed= with scale_before, scale_after, center_before, center_after
    and class_name from ui_map, and ui_map_widget_missing carries only
    observed=class_name=. Every other code of either verb carries no
    observed= detail (the global hints of _bridge_error, such as
    run_not_owned's next_step, still apply), even when the payload
    carries a filled ui_menu or ui_map.

    player_respawn and player_respawn_survivor are the fourteenth:
    player_alive_conscious carries the fixed PLAYER_ALIVE_CONSCIOUS_TEXT.
    The code already names every fact the bridge read (alive, conscious,
    not restrained), so no observed= detail is added; their other codes
    stay bare.

    vehicle_enter is the fifteenth: its timeout carries VEHICLE_ENTER_TIMEOUT_TEXT
    (the server get-in is not cancelled and the client is not seated). Every other
    verb keeps a bare timeout, and so do vehicle_enter's refusals.

    The decision is by VERB, never by key presence: MCPResult is one flat class
    (MCPMessages.c:423-479), so every result carries handler="", user_id=0 and
    clicked=false, and a world_spawn timeout has to stay "timeout". The click
    scalars are reported for ui_click only, an empty handler included -- no
    handler ran, which is a different diagnosis from one that ran and declined.
    The echo is whitelisted; requested_root and requested_path are echoed
    whenever the bridge sent the key (empty root included, ficha f4f2).
    matched_path is filled only after a unique match, so an empty value is
    omitted (it is not a request input). requested_text stays out on purpose,
    it would replay caller input (possibly sensitive, unbounded) into an
    error message.
    """
    if str(result.get("error") or "") == "expansion_unavailable":
        # Broker delivery discards store this code with its detail in the
        # result (loopback._mark_discarded); any verb can carry it.
        expansion_detail = _expansion_unavailable_detail(result)
        return f"detail={expansion_detail}" if expansion_detail is not None else ""
    if str(result.get("error") or "") == "reply_not_json":
        # The daemon stored this for any verb whose reply did not read: the
        # game answered and the reply, with the position it broke at, is gone.
        return _reply_not_json_detail(result)
    if cmd == "ai_group_spawn":
        return _ai_group_spawn_detail(result)
    if cmd == "ai_group_order":
        return _ai_group_order_detail(result)
    if cmd == "world_spawn" and str(result.get("error") or "") == "vehicle_eject_failed":
        object_id = result.get("object_id")
        if isinstance(object_id, int) and not isinstance(object_id, bool) and object_id > 0:
            return f"object_id={object_id}"
    if cmd == "vehicle_prepare_fixture" and str(result.get("error") or "") == "fixture_not_ready":
        return _fixture_not_ready_detail(result)
    if cmd == "vehicle_door" and str(result.get("error") or "") == "door_missing":
        return _vehicle_door_missing_detail(result)
    if cmd in ("input_trigger", "input_override", "input_override_server"):
        if str(result.get("error") or "") == "input_override_unavailable":
            return _INPUT_OVERRIDE_UNAVAILABLE_TEXT
        return _input_trigger_detail(result)
    if cmd == "player_move":
        return _player_move_detail(result)
    if cmd == "ui_menu_set":
        return _ui_menu_set_detail(result)
    if cmd == "ui_map_set":
        return _ui_map_set_detail(result)
    if cmd == "player_view_set":
        return _player_view_set_detail(result)
    if cmd == "scene_clear" and str(result.get("error") or "") == "scene_shared":
        return _scene_shared_detail(result)
    if cmd == "object_set_health":
        return _object_set_health_detail(result)
    if cmd in _PLAYER_RESPAWN_COMMANDS and str(result.get("error") or "") == "player_alive_conscious":
        return PLAYER_ALIVE_CONSCIOUS_TEXT
    if cmd == "vehicle_enter" and str(result.get("error") or "") == "timeout":
        return VEHICLE_ENTER_TIMEOUT_TEXT
    if cmd == "actor_emote":
        return _actor_emote_detail(result)
    if cmd == "ai_emote":
        return _ai_emote_detail(result)
    if cmd in _HOLOGRAM_COMMANDS and str(result.get("error") or "") == "hologram_colliding":
        return _hologram_colliding_detail(result)
    if cmd in _HOLOGRAM_COMMANDS and str(result.get("error") or "") == "target_not_found":
        return _target_not_found_detail(result)
    if cmd not in _UI_ECHO_VERBS:
        return ""
    parts: list[str] = []
    if cmd == "ui_click":
        fields = [
            f"{key}={result[key]!r}" for key in _UI_CLICK_DIAGNOSTIC_KEYS if key in result
        ]
        if fields:
            parts.append(" ".join(fields))
    echo = result.get("ui_request")
    if isinstance(echo, dict):
        pairs = []
        for key in _UI_ECHO_KEYS:
            if key not in echo:
                continue
            value = echo[key]
            if value is None:
                continue
            # Empty matched_path is unset resolution, not an echoed input.
            if key == "matched_path" and value == "":
                continue
            pairs.append(f"{key}={value!r}")
        if pairs:
            parts.append(" ".join(pairs))
    return "; ".join(parts)


def _bridge_error(result: dict[str, Any], cmd: str | None = None) -> ToolError:
    # The message head stays the fixed code; the bridge's object_id (sent on a
    # spawn timeout, MCPBridge.c:3272) rides in a structured attribute so the
    # caller can clean up instead of duplicating, without the message carrying
    # host content across the MCP wire. For the core UI verbs the diagnostics
    # the bridge filled before the error follow the code after "; " -- see
    # _bridge_error_detail; other verbs keep the bare code except
    # vehicle_prepare_fixture/fixture_not_ready, which carries the
    # observed= telemetry allowlist the bridge already filled,
    # vehicle_door/door_missing, which carries the empty slot,
    # input_trigger, input_override and input_override_server, whose refusals
    # carry observed= (released_by= and name=),
    # player_move, whose not_held and aborted carry observed=released_by=,
    # player_view_set, whose view_not_applied carries observed= with its read-back,
    # scene_clear/scene_shared, which carries the pair that blocked it,
    # object_set_health/health_not_applied, which carries observed= with its
    # after read-back,
    # actor_emote, whose refusals carry observed=emote_state= (and reason= and
    # stance= on a new emote's emote_rejected),
    # ai_emote, whose ok=false bridge answers carry observed=emote_pending= (plus
    # emote_state= when rejected or timed_out),
    # action_use and action_hold, whose deploy's hologram_colliding carries
    # observed= with the hologram the client read and whose target_not_found
    # carries observed= with what the client's search saw (b951),
    # ai_group_spawn, whose refusals carry field, allowed, args_read and
    # created from the ai_group report (living/limit on ai_limit_reached),
    # ai_group_order, whose bad_args carries only field and allowed,
    # ui_menu_set, whose ui_menu_busy, ui_menu_not_opened and
    # ui_menu_not_closed carry observed= from ui_menu,
    # ui_map_set, whose ui_map_not_set and ui_map_widget_missing carry
    # observed= from ui_map (every other code of either verb carries no
    # observed= detail; the global hints of this function, such as
    # run_not_owned's next_step, still apply),
    # player_respawn and player_respawn_survivor, whose player_alive_conscious
    # carries the fixed PLAYER_ALIVE_CONSCIOUS_TEXT,
    # and world_spawn/vehicle_eject_failed, which carries the retained object_id.
    code = str(result.get("error") or "bridge_error")
    detail = _bridge_error_detail(result, cmd)
    if code in {"binding_retired", "run_not_owned"}:
        # The daemon also retires (binding_retired) or fences (run_not_owned)
        # already queued commands. Carry the same bounded hint and next step
        # through /await as through a refused /enqueue.
        error = ToolError(_public_enqueue_error(result))
    else:
        error = ToolError(f"{code}; {detail}" if detail else code)
    object_id = result.get("object_id")
    if isinstance(object_id, int) and not isinstance(object_id, bool) and object_id > 0:
        error.object_id = object_id
    return error


def _retail_quarantine_recipe(reason: object) -> str:
    if isinstance(reason, str) and reason in _RETAIL_QUARANTINE_REASONS:
        return f"{RETAIL_QUARANTINE_RECIPE}; reason: {reason}"
    return RETAIL_QUARANTINE_RECIPE


def _audit_failed_message(message: str, audit_stage: object) -> str:
    """Name the coordinator step an audit_failed stopped at (00c4).

    The stage travels only when it is one of session_coordination.AUDIT_STAGES,
    together with next_step=session_status: its audit_fault, claimable and
    cleanup_degraded tell whether the failure is still latched. Without a known
    stage (the exec_enforce or lifecycle audit, or an older daemon) the message
    is returned unchanged.
    """
    stage = public_audit_stage(audit_stage)
    if stage is None:
        return message
    return with_next_step(f"{message}; audit_stage={stage}", "session_status")


def _public_enqueue_error(
    payload: dict[str, Any],
    *,
    status_snapshot: dict[str, Any] | None = None,
    peer: str | None = None,
) -> str:
    """Map a remote enqueue payload to the caller-facing ToolError string.

    A known code with a valid hint travels as "<code>: <hint>"; a known code
    without a hint stays bare; an unknown code stays the bare token remote_error
    even when a hint is present. A published ready.reason that is not on the
    enqueue whitelist travels as game_not_ready:reason=<token> so the caller
    still sees client_not_polling (and the other startup reasons) instead of
    a stripped remote_error -- when that token is on the enqueue payload,
    not merely on a sibling /status snapshot. run_not_owned also carries
    next_step=session_acquire_wait: that grant adopts the ownerless run.
    A coordinator audit_failed carries its audit_stage and
    next_step=session_status (_audit_failed_message).
    expansion_unavailable carries its broker detail as
    "expansion_unavailable; detail=<token>" when the detail is one of
    _EXPANSION_UNAVAILABLE_DETAILS; an unknown detail is dropped.
    """
    code = _remote_error_code(payload)
    if code == "retail_quarantine":
        return _retail_quarantine_recipe(payload.get("reason"))
    if code == "lease_required":
        if (
            isinstance(payload, dict)
            and payload.get("version_state") in {"legacy_blocked", "version_mismatch"}
        ):
            if _target_peer_down(status_snapshot, peer):
                reason = _game_not_ready_reason(status_snapshot, peer)
                return game_not_ready_error(status_snapshot, reason)
            expected = payload.get("expected")
            got = payload.get("got")
            return (
                f"{LEASE_REQUIRED_RECIPE}; "
                f"version_blocked:bridge {got!r} != {expected!r}"
            )
        return LEASE_REQUIRED_RECIPE
    if code == "lease_expired":
        return LEASE_EXPIRED_RECIPE
    if code == "lease_invalid":
        return LEASE_INVALID_RECIPE
    if code == "version_blocked":
        if _target_peer_down(status_snapshot, peer):
            reason = _game_not_ready_reason(status_snapshot, peer)
            return game_not_ready_error(status_snapshot, reason)
        expected = payload.get("expected") if isinstance(payload, dict) else None
        got = payload.get("got") if isinstance(payload, dict) else None
        if isinstance(expected, str):
            return f"version_blocked:bridge {got!r} != {expected!r}"
        return "version_blocked"
    if code in _PUBLISHED_NOT_READY_CODES:
        return game_not_ready_error(status_snapshot, code)
    hint = _carriable_hint(payload)
    message = code
    if code == "expansion_unavailable":
        expansion_detail = _expansion_unavailable_detail(payload)
        if expansion_detail is not None:
            message = f"{code}; detail={expansion_detail}"
    if code != "remote_error" and hint is not None:
        message = f"{message}: {hint}"
    if code == "run_not_owned":
        # Named here, not only in the daemon's hint, so an older daemon's
        # prose still reaches the caller with the tool to call next.
        return with_next_step(message, "session_acquire_wait")
    if code == "audit_failed":
        return _audit_failed_message(message, payload.get("audit_stage"))
    return message
