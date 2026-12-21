"""Non-launching client for the DayZ MCP daemon session-control API."""

from __future__ import annotations

import asyncio
import json
import math
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterator

from dayz_mcp import accredited_daemon_transport as transport
from dayz_mcp import daemon_credential, host_config, stuck_box, window_foreground
from dayz_mcp.daemon_policy_contract import AccreditedDaemonPolicy
from dayz_mcp.session_coordination import public_audit_stage, validate_ticket_priority


_monotonic = time.monotonic

# The confirmation the daemon's /admin/renew-native-launcher demands; the same
# literal is checked in loopback and in native_bundle_renewal.CONFIRMATION.
RENEW_CONFIRMATION = "RENEW dayz-test-v1"


def _revalidation_sleep(seconds: float) -> None:
    time.sleep(seconds)


# A pinned host config is opened with FILE_SHARE_READ only, so a writer that
# holds it for a moment fails the open with ERROR_SHARING_VIOLATION (32). The
# likely holder is a host tool rewriting its own config, but that attribution
# and the collision's duration are not measured, so the revalidation is
# retried only briefly before the request is refused; every other failure
# stays fail-fast. The budget bounds when a new attempt may start, not how
# long an attempt itself takes: an attempt that starts inside the budget
# and passes is accepted whenever it returns, so the worst case is the
# budget plus one attempt's own duration. Every attempt is still a full
# revalidation.
_REVALIDATION_RETRY_BUDGET_S = 0.5
_REVALIDATION_RETRY_INTERVAL_S = 0.05


def _is_sharing_violation(exc: Exception) -> bool:
    return isinstance(exc, host_config.HostConfigError) and exc.winerror == 32


def _is_daemon_provenance_error(exc: Exception) -> bool:
    return isinstance(
        exc, host_config.HostConfigError
    ) and str(exc).startswith("daemon_provenance_")


def _revalidate_with_sharing_retry(revalidate: Callable[[], None]) -> None:
    deadline = _monotonic() + _REVALIDATION_RETRY_BUDGET_S
    while True:
        try:
            revalidate()
            return
        except Exception as exc:
            if not _is_sharing_violation(exc):
                raise
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise
            wait = min(_REVALIDATION_RETRY_INTERVAL_S, remaining)
            _revalidation_sleep(wait)
            # No new attempt starts once the budget is spent: a wait clamped
            # to the remaining budget ends at the deadline, and a wait that
            # overshoots it (a slow attempt or a long sleep) ends past it,
            # however long the failed attempt itself took.
            if wait >= remaining or _monotonic() >= deadline:
                raise


# The untrusted rejection hint crosses the MCP wire, so the registration stamp is
# echoed only in its canonical UTC shape: ASCII digits and ISO separators, nothing
# else. A parser is not a filter: datetime.fromisoformat accepts any separator.
_REGISTERED_AT_UTC = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)

# H14 skips policy.revalidate() by verb, not by wall-clock. The MCP tool
# session_acquire_wait is never on these lists; owned dayz_test_stop may
# lease internally through the kill-path set only.
_H14_STALE_POLICY_PATHS = frozenset({"/lifecycle/status"})
# Close, foreground and reap authorize before they can fail. Their error
# documents are the only ones whose lease_id is proof of a renewal
# (fb-20260928-021456-3272).
_LIFECYCLE_RESULT_PATHS = frozenset(
    {
        "/lifecycle/close",
        "/lifecycle/foreground",
        "/lifecycle/reap",
        # ah-starting-cancel-20261109-1444: the STARTING cancel answers carry
        # the durable row state with the named error. Keeping the verified
        # body lets the caller report UNRECONCILED, not a hard-coded STARTING.
        "/lifecycle/stop",
    }
)
# The daemon waits up to process_lifecycle._STARTING_CANCEL_SETTLE_S for the
# in-flight launch to settle before answering launch_cancel_pending. The
# client deadline must outlast that wait, or the named answer never arrives:
# with the generic 5.0s control timeout the stop expired first.
LIFECYCLE_STOP_TIMEOUT_S = 20.0
_WIRE_RUN_STATES = frozenset(
    {"STARTING", "RUNNING", "RUNNING_IDLE", "STOPPING", "EXITED", "UNRECONCILED"}
)
_H14_OWNED_STOP_LEASE_PATHS = frozenset(
    {
        "/lifecycle/status",
        "/session/enqueue",
        "/session/wait",
        "/session/heartbeat",
        "/session/release",
        # protected_release_and_verify always reads this after release.
        "/session/status",
    }
)


@dataclass(frozen=True)
class VerifiedErrorBody:
    """Fields kept from a decoded lifecycle close/reap/stop error.

    ``code`` is the string ``_remote_error_code`` already accepted. ``lease_id``
    is set only when that field was a non-empty str. ``state`` is set only when
    it is one of the closed run states, so a degraded cancel can be reported as
    UNRECONCILED instead of the pre-stop STARTING. No other keys are kept.
    """

    code: str
    lease_id: str | None = None
    state: str | None = None


class ControlClientError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        request_stage: str,
        http_bytes_sent: int,
        hint: str | None = None,
        policy_cause: str | None = None,
        body: VerifiedErrorBody | None = None,
        audit_stage: object = None,
        reaccreditation_stage: object = None,
    ) -> None:
        self.code = code
        self.request_stage = request_stage
        self.http_bytes_sent = http_bytes_sent
        self.hint = hint if isinstance(hint, str) and hint else None
        # Separate metadata: callers must not parse or compose the stable code.
        self.policy_cause = policy_cause
        self.body = body if isinstance(body, VerifiedErrorBody) else None
        # The coordinator step an audit_failed names (00c4). Only a member of the
        # closed AUDIT_STAGES set is kept; anything else from the wire is dropped.
        self.audit_stage = (
            public_audit_stage(audit_stage) if code == "audit_failed" else None
        )
        # The re-accreditation step that failed (acf3), from the closed
        # daemon_credential.REACCREDITATION_STAGES set and for that code only.
        self.reaccreditation_stage = (
            daemon_credential.public_reaccreditation_stage(reaccreditation_stage)
            if code == daemon_credential.REACCREDITATION_FAILED
            else None
        )
        super().__init__(
            code if self.hint is None else f"{code}: {self.hint}"
        )


def _policy_revalidation_cause(exc: Exception) -> str:
    """Safe discriminator, following dayz_test_tool._bridge_status_cause.

    Never publish exception messages/tracebacks containing host paths. A cause
    describes the rejected observation; it does not authorize a retry or bypass.
    """
    name = type(exc).__name__
    transport_error = getattr(exc, "errno", None)
    if not isinstance(transport_error, int) or isinstance(transport_error, bool):
        transport_error = getattr(exc, "winerror", None)
    if isinstance(transport_error, int) and not isinstance(transport_error, bool):
        return f"{name}:{transport_error}"
    token = str(exc).strip()
    if (
        3 <= len(token) <= 64
        and token[0].isascii()
        and token[0].isalpha()
        and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in token)
    ):
        return f"{name}:{token}"
    return name


@dataclass(frozen=True)
class ControlIdentity:
    platform: str
    pid: int
    ppid: int
    started_at_utc: str
    session_id: str
    task_label: str = ""

    def __post_init__(self) -> None:
        if self.platform not in {"claude", "codex", "unknown"}:
            raise ValueError("invalid_identity")
        if any(
            type(value) is not int or value < 0 for value in (self.pid, self.ppid)
        ):
            raise ValueError("invalid_identity")
        if (
            not isinstance(self.started_at_utc, str)
            or not self.started_at_utc
            or not isinstance(self.session_id, str)
            or not self.session_id
            or not isinstance(self.task_label, str)
            or len(self.task_label) > 120
        ):
            raise ValueError("invalid_identity")

    def to_payload(self) -> dict[str, object]:
        return {
            "platform": self.platform,
            "pid": self.pid,
            "ppid": self.ppid,
            "started_at_utc": self.started_at_utc,
            "session_id": self.session_id,
            "task_label": self.task_label,
        }


def _decode_body(body: bytes) -> dict[str, object]:
    try:
        value = json.loads((body or b"{}").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ControlClientError(
            "daemon_bad_body", request_stage="post_request", http_bytes_sent=1
        ) from None
    if not isinstance(value, dict):
        raise ControlClientError(
            "daemon_bad_body", request_stage="post_request", http_bytes_sent=1
        )
    return value


def _remote_error_code(payload: dict[str, object]) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error and len(error) <= 120:
        return error
    return "daemon_request_failed"


def _verified_error_body(payload: dict[str, object]) -> VerifiedErrorBody:
    lease_id = payload.get("lease_id")
    if not isinstance(lease_id, str) or not lease_id:
        lease_id = None
    state = payload.get("state")
    if not isinstance(state, str) or state not in _WIRE_RUN_STATES:
        state = None
    return VerifiedErrorBody(
        code=_remote_error_code(payload), lease_id=lease_id, state=state
    )


class ControlClient:
    # Declared on the class, not only in __init__: a bare instance built with
    # object.__new__ -- which the authority regression tests do on purpose, wiring
    # nothing but _state_lock -- still has to answer for these.
    active_lease_id: str | None = None
    _allow_stale_policy: bool = False
    _allow_owned_stop_lease: bool = False
    # Set by the owner when this session can outlive its own process. Called outside
    # the state lock with (lease_token, lease_id), both None once the lease is gone.
    # A listener that raises is swallowed: see _announce_lease.
    on_lease_change: Callable[[str | None, str | None], None] | None = None

    def __init__(
        self,
        *,
        policy: AccreditedDaemonPolicy,
        identity: ControlIdentity,
        timeout_s: float = 5.0,
        credential_provider: (
            daemon_credential.RefreshingDaemonCredential | None
        ) = None,
    ) -> None:
        if type(policy) is not AccreditedDaemonPolicy:
            raise ValueError("invalid_daemon_policy")
        if type(identity) is not ControlIdentity:
            raise ValueError("invalid_identity")
        if (
            not isinstance(timeout_s, (int, float))
            or isinstance(timeout_s, bool)
            or not math.isfinite(float(timeout_s))
            or not 0.0 < float(timeout_s) <= 3600.0
        ):
            raise ValueError("invalid_control_timeout")
        policy.revalidate()
        self.policy = policy
        self.identity = identity
        self.timeout_s = float(timeout_s)
        if credential_provider is None:
            credential_provider = (
                daemon_credential.RefreshingDaemonCredential(policy=policy)
            )
        elif (
            type(credential_provider)
            is not daemon_credential.RefreshingDaemonCredential
            or credential_provider.policy is not policy
        ):
            raise ValueError("credential_provider_policy_mismatch")
        self._credential_provider = credential_provider
        self.active_lease_token: str | None = None
        self.active_ticket: str | None = None
        self.active_operation_id: str | None = None
        self.state = "NEW"
        self._state_lock = threading.Lock()
        self._transition_lock = asyncio.Lock()
        self._allow_stale_policy = False
        self._allow_owned_stop_lease = False

    @contextmanager
    def stale_policy_exemption(self) -> Iterator[None]:
        """H14: skip revalidate() only for /lifecycle/status; authority stays closed."""
        previous = self._allow_stale_policy
        self._allow_stale_policy = True
        try:
            yield
        finally:
            self._allow_stale_policy = previous

    @contextmanager
    def owned_stop_kill_exemption(self) -> Iterator[None]:
        """H14: owned dayz_test_stop may lease internally on the kill path.

        Covers acquire/wait/heartbeat/release and the post-kill
        protected_release_and_verify hop (`/session/status`). Does not wrap
        the MCP session_acquire_wait tool. That tool never enters this manager,
        so it stays fail-closed with http_bytes_sent=0.
        """
        previous = self._allow_owned_stop_lease
        self._allow_owned_stop_lease = True
        try:
            yield
        finally:
            self._allow_owned_stop_lease = previous

    def _h14_stale_allowed(self, path: str) -> bool:
        if self._allow_owned_stop_lease and path in _H14_OWNED_STOP_LEASE_PATHS:
            return True
        if self._allow_stale_policy and path in _H14_STALE_POLICY_PATHS:
            return True
        return False

    def _request_once(
        self,
        path: str,
        payload: dict[str, object],
        timeout_s: float,
        *,
        accept_status: frozenset[int] | None = None,
    ) -> dict[str, object]:
        allow_stale_policy = self._h14_stale_allowed(path)
        try:
            _revalidate_with_sharing_retry(self.policy.revalidate)
        except Exception as exc:
            if not allow_stale_policy:
                policy_cause = _policy_revalidation_cause(exc)
                registered = ""
                try:
                    started = getattr(self.identity, "started_at_utc", None)
                    if isinstance(started, str) and _REGISTERED_AT_UTC.fullmatch(started):
                        registered = f"client registered at {started}. "
                except Exception:
                    registered = ""
                if _is_daemon_provenance_error(exc) or policy_cause.startswith(
                    "HostConfigError:daemon_provenance_"
                ):
                    # A server_reload replacement repeats this validation, so it
                    # dies at startup too while the same problem affects it
                    # (fb-20261102-134653-e0ce). _conflict also covers a failed
                    # read (which carries a winerror, so its policy_cause is
                    # HostConfigError:32 and never names the code), and a failed
                    # check of this process's own executable
                    # with both registrations intact, which the replacement
                    # repeats for its own process and may pass: hence "could not
                    # be validated", and a reload only once both registrations
                    # are known to be intact.
                    next_step = (
                        "This server's registration in the host configs could not be "
                        "validated (for example: missing, in one config only, not the "
                        "same in each, malformed or unreadable, or this process's own "
                        "executable could not be checked). A server_reload replacement "
                        "repeats this validation and fails to start too while the same "
                        "problem affects it. "
                        "Report this to the host/operator to check both registrations, "
                        "and restore them if needed, before any server_reload "
                        "(install_mcp.py --register, with --instance for a named "
                        "instance; it refuses an entry it cannot parse, which has to "
                        "be fixed or removed by hand first). If both are intact, the "
                        "failure may be local to this process, and a server_reload may "
                        "then help. "
                    )
                else:
                    next_step = (
                        "If the tool list includes server_reload, call it: it replaces "
                        "the serving process, which re-reads the registration and "
                        "re-accredits. Otherwise report this policy rejection to the "
                        "host/operator for registration verification and MCP-client "
                        "reconnection after repair. "
                    )
                raise ControlClientError(
                    "client_policy_untrusted_open_new_session",
                    request_stage="pre_request",
                    http_bytes_sent=0,
                    policy_cause=policy_cause,
                    hint=(
                        # The MCP adapter publishes code/hint, not exception metadata.
                        f"policy_cause={policy_cause}. "
                        f"{registered}"
                        f"{next_step}"
                        "This client cannot open a new host session by itself."
                    ),
                ) from None
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        deadline = _monotonic() + timeout_s
        refresh_kwargs: dict[str, object] = {}
        if allow_stale_policy:
            refresh_kwargs["allow_stale_policy"] = True
        try:
            status, response_body = self._credential_provider.request_with_refresh(
                method="POST",
                path=path,
                query={},
                body=body,
                headers={"Content-Type": "application/json"},
                deadline=deadline,
                **refresh_kwargs,
            )
        except daemon_credential.CredentialRefreshError as error:
            # A re-accreditation failure carries its stage and remedy as the
            # hint the MCP adapter publishes; every other code stays bare.
            raise ControlClientError(
                error.code,
                request_stage=error.request_stage,
                http_bytes_sent=error.http_bytes_sent,
                hint=daemon_credential.reaccreditation_hint(
                    error.reaccreditation_stage
                ),
                reaccreditation_stage=error.reaccreditation_stage,
            ) from None
        except transport.AccreditedTransportError as error:
            if error.code == "daemon_identity_unverified":
                code = error.code
            else:
                code = (
                    "daemon_unavailable"
                    if error.request_stage == "pre_request"
                    and error.http_bytes_sent == 0
                    else "daemon_response_ambiguous"
                )
            raise ControlClientError(
                code,
                request_stage=error.request_stage,
                http_bytes_sent=error.http_bytes_sent,
            ) from None
        except TimeoutError:
            raise ControlClientError(
                "daemon_unavailable",
                request_stage="pre_request",
                http_bytes_sent=0,
            ) from None
        except OSError:
            raise ControlClientError(
                "daemon_response_ambiguous",
                request_stage="post_request",
                http_bytes_sent=1,
            ) from None
        response = _decode_body(response_body)
        if status not in (200, 202) and not (
            accept_status is not None and status in accept_status
        ):
            hint = response.get("hint")
            verified = (
                _verified_error_body(response)
                if path in _LIFECYCLE_RESULT_PATHS
                else None
            )
            raise ControlClientError(
                verified.code if verified is not None else _remote_error_code(response),
                request_stage="post_request",
                http_bytes_sent=1,
                hint=hint if isinstance(hint, str) else None,
                body=verified,
                audit_stage=response.get("audit_stage"),
            )
        return response

    async def _session_call(
        self,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        request_payload = {"identity": self.identity.to_payload()}
        request_payload.update(payload or {})
        effective_timeout = self.timeout_s if timeout_s is None else timeout_s
        return await asyncio.to_thread(
            self._request_once, path, request_payload, effective_timeout
        )

    async def session_status(self, *, timeout_s: float | None = None) -> dict[str, object]:
        # timeout_s lets a result decorator observe TTL without the client's
        # full control budget and without spawning a daemon.
        return await self._session_call("/session/status", timeout_s=timeout_s)

    async def client_dumps_open(self, baseline: dict[str, object]) -> dict[str, object]:
        return await self._session_call(
            "/client-dumps", {"op": "open", "baseline": baseline}
        )

    async def client_dumps_bind(self, token: str, run_id: str) -> dict[str, object]:
        return await self._session_call(
            "/client-dumps", {"op": "bind", "token": token, "run_id": run_id}
        )

    async def client_dumps_get(self, run_ids: list[str]) -> dict[str, object]:
        return await self._session_call(
            "/client-dumps", {"op": "get", "run_ids": list(run_ids)}
        )

    async def http_capture_start(
        self,
        ttl_s: int = 900,
        responses: list[dict[str, object]] | None = None,
        store_text_bodies: bool = False,
    ) -> dict[str, object]:
        return await self._session_call(
            "/http-capture",
            {
                "op": "start",
                "ttl_s": ttl_s,
                "responses": [] if responses is None else list(responses),
                "store_text_bodies": store_text_bodies,
            },
        )

    async def http_capture_read(
        self,
        capture_id: str,
        since_seq: int = 0,
        max_entries: int = 32,
    ) -> dict[str, object]:
        return await self._session_call(
            "/http-capture",
            {
                "op": "read",
                "capture_id": capture_id,
                "since_seq": since_seq,
                "max_entries": max_entries,
            },
        )

    async def http_capture_stop(self, capture_id: str) -> dict[str, object]:
        return await self._session_call(
            "/http-capture",
            {"op": "stop", "capture_id": capture_id},
        )

    async def lifecycle_status(self) -> dict[str, object]:
        return await self._session_call("/lifecycle/status")

    async def lifecycle_stop(self, run_id: str) -> dict[str, object]:
        """Stop one run with the lease this runtime already holds.

        ah-starting-cancel-20261109-1444: the in-flight launch's transaction
        sets active_lease_token on this same runtime. A same-session stop
        during STARTING sends this command with that exact lease, so the
        daemon's cancel branch can signal the launch without a second
        acquire, reconcile or tool_lock wait.
        """
        payload: dict[str, object] = {"run_id": run_id}
        token = self.active_lease_token
        if isinstance(token, str) and token:
            payload["lease_token"] = token
        # The daemon may wait for the in-flight launch to settle before it
        # answers; the generic control timeout is shorter than that wait.
        return await self._session_call(
            "/lifecycle/stop", payload, timeout_s=LIFECYCLE_STOP_TIMEOUT_S
        )

    async def lifecycle_close(self, run_id: str) -> dict[str, object]:
        payload: dict[str, object] = {"run_id": run_id}
        token = self.active_lease_token
        if isinstance(token, str) and token:
            payload["lease_token"] = token
        return await self._session_call("/lifecycle/close", payload)

    async def lifecycle_close_roles(
        self, run_id: str, roles: list[str]
    ) -> dict[str, object]:
        payload: dict[str, object] = {"run_id": run_id, "roles": list(roles)}
        token = self.active_lease_token
        if isinstance(token, str) and token:
            payload["lease_token"] = token
        return await self._session_call("/lifecycle/close", payload)

    async def lifecycle_foreground(
        self, run_id: str, hold_s: float
    ) -> dict[str, object]:
        payload: dict[str, object] = {"run_id": run_id, "hold_s": hold_s}
        token = self.active_lease_token
        if isinstance(token, str) and token:
            payload["lease_token"] = token
        # The daemon reads the foreground for up to MAX_HOLD_S before it answers.
        return await self._session_call(
            "/lifecycle/foreground",
            payload,
            timeout_s=self.timeout_s
            + window_foreground.MAX_HOLD_S
            + window_foreground.SETTLE_S,
        )

    async def lifecycle_focus(self, mode: str) -> dict[str, object]:
        payload: dict[str, object] = {"mode": mode}
        token = self.active_lease_token
        if isinstance(token, str) and token:
            payload["lease_token"] = token
        return await self._session_call("/lifecycle/focus", payload)

    async def lifecycle_reap(self, run_id: str) -> dict[str, object]:
        payload: dict[str, object] = {"run_id": run_id}
        token = self.active_lease_token
        if isinstance(token, str) and token:
            payload["lease_token"] = token
        return await self._session_call("/lifecycle/reap", payload)

    async def lifecycle_unstick(self, pid: int | None = None) -> dict[str, object]:
        """Close a stuck DayZ process now. No lease: read-only identity check."""
        payload: dict[str, object] = {}
        if pid is not None:
            payload["pid"] = pid
        return await self._session_call(
            "/lifecycle/unstick",
            payload,
            timeout_s=stuck_box.UNSTICK_CLIENT_TIMEOUT_S,
        )

    async def renew_native_launcher(
        self,
        *,
        reason: str,
        dry_run: bool = False,
        timeout_s: float = 900.0,
    ) -> dict[str, object]:
        """Ask the daemon to rebuild and re-seal the launcher bundle.

        The long timeout is deliberate: a reproducible offline build takes tens
        of seconds, far past the normal control budget. A refusal (409) and an
        incomplete transition (503) are answers, not transport errors, so their
        bodies are returned like a 200 -- the caller decides from ``status``.
        """
        payload = {
            "identity": self.identity.to_payload(),
            "reason": reason,
            "confirmation": RENEW_CONFIRMATION,
            "dry_run": bool(dry_run),
        }
        return await asyncio.to_thread(
            self._request_once,
            "/admin/renew-native-launcher",
            payload,
            timeout_s,
            # 500 too: the handler answers every unexpected failure with a JSON
            # token instead of dropping the connection, and that reason is more
            # useful to the caller than a transport error.
            accept_status=frozenset({200, 409, 500, 503}),
        )

    def _bad_session_response(self) -> None:
        raise ControlClientError(
            "daemon_bad_session_response",
            request_stage="post_request",
            http_bytes_sent=1,
        )

    def _remember_acquire_or_wait(
        self, response: dict[str, object], operation_id: str | None
    ) -> None:
        status = response.get("status")
        if status == "active":
            lease_token = response.get("lease_token")
            if not isinstance(lease_token, str) or not lease_token:
                self._bad_session_response()
            lease_id = response.get("lease_id")
            with self._state_lock:
                self.active_lease_token = lease_token
                self.active_lease_id = lease_id if isinstance(lease_id, str) else None
                self.active_ticket = None
                self.active_operation_id = operation_id
                self.state = "ACTIVE"
            self._announce_lease()
            return
        if status == "queued":
            ticket = response.get("ticket")
            if not isinstance(ticket, str) or not ticket:
                self._bad_session_response()
            with self._state_lock:
                self.active_lease_token = None
                self.active_lease_id = None
                self.active_ticket = ticket
                self.active_operation_id = operation_id
                self.state = "QUEUED"
            self._announce_lease()
            return
        self._bad_session_response()

    def _validate_request_bound_wait_response(
        self,
        response: dict[str, object],
        *,
        ticket: str,
        operation_id: str,
    ) -> None:
        if (
            response.get("status") not in {"queued", "active"}
            or response.get("ticket") != ticket
            or response.get("operation_id") != operation_id
        ):
            self._bad_session_response()

    def _with_own_identity(
        self, response: dict[str, object]
    ) -> dict[str, object]:
        result = dict(response)
        result["client_identity_json"] = json.dumps(
            self.identity.to_payload(), separators=(",", ":")
        )
        return result

    def _clear_matching_ticket(self, ticket: str) -> None:
        with self._state_lock:
            if self.active_ticket != ticket:
                return
            self.active_ticket = None
            if self.active_lease_token is None:
                self.active_operation_id = None
                self.state = "CLOSED"

    def _announce_lease(self) -> None:
        """Tell the owner the lease moved. A listener's failure is never the caller's."""
        listener = self.on_lease_change
        if listener is None:
            return
        with self._state_lock:
            token, lease_id = self.active_lease_token, self.active_lease_id
        try:
            listener(token, lease_id)
        except Exception:
            return

    def _clear_matching_lease(self, lease_token: str) -> None:
        with self._state_lock:
            if self.active_lease_token != lease_token:
                return
            self.active_lease_token = None
            self.active_lease_id = None
            if self.active_ticket is None:
                self.active_operation_id = None
                self.state = "CLOSED"
        # The daemon disowned the token: nothing should hand it on (1e06).
        self._announce_lease()

    def _begin_operation(self, operation_id: str) -> None:
        with self._state_lock:
            if (
                self.state not in {"NEW", "CLOSED"}
                or self.active_operation_id is not None
                or self.active_ticket is not None
                or self.active_lease_token is not None
            ):
                raise ControlClientError(
                    "session_transition_conflict",
                    request_stage="pre_request",
                    http_bytes_sent=0,
                )
            self.active_operation_id = operation_id
            self.state = "NEW"

    async def session_acquire(
        self,
        purpose: str,
        priority: str | None = None,
        priority_reason: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(purpose, str) or not purpose:
            raise ValueError("invalid_session_purpose")
        try:
            priority, priority_reason = validate_ticket_priority(
                priority, priority_reason
            )
        except ValueError as error:
            raise ValueError(str(error)) from error
        returned = False
        primary: BaseException | None = None
        async with self._transition_lock:
            with self._state_lock:
                existing_state = self.state
                has_existing_session = (
                    existing_state == "ACTIVE"
                    and self.active_lease_token is not None
                ) or (
                    existing_state == "QUEUED"
                    and self.active_ticket is not None
                )
                existing_operation_id = self.active_operation_id
                existing_ticket = self.active_ticket
            if has_existing_session:
                authoritative = await self._session_call("/session/status")
                own = authoritative.get("self")
                if isinstance(own, dict) and own.get("state") == "none":
                    await self._reconcile_idle_session_locked(
                        before=authoritative
                    )
                    has_existing_session = False
                elif not (
                    isinstance(own, dict)
                    and (
                        (
                            existing_state == "ACTIVE"
                            and own.get("state") == "active"
                        )
                        or (
                            existing_state == "QUEUED"
                            and own.get("state") == "queued"
                            and own.get("ticket") == existing_ticket
                        )
                    )
                ):
                    raise ControlClientError(
                        "session_transition_conflict",
                        request_stage="post_request",
                        http_bytes_sent=1,
                    )
            if has_existing_session:
                if not isinstance(existing_operation_id, str) or not existing_operation_id:
                    raise ControlClientError(
                        "session_transition_conflict",
                        request_stage="post_request",
                        http_bytes_sent=1,
                    )
                operation_id = existing_operation_id
            else:
                await self._reconcile_idle_session_locked()
                operation_id = str(uuid.uuid4())
                self._begin_operation(operation_id)
            try:
                acquire_payload: dict[str, object] = {
                    "purpose": purpose,
                    "operation_id": operation_id,
                    "priority": priority,
                }
                if priority_reason is not None:
                    acquire_payload["priority_reason"] = priority_reason
                response = await self._session_call(
                    "/session/acquire",
                    acquire_payload,
                )
                if has_existing_session:
                    with self._state_lock:
                        if self.state == "ACTIVE":
                            response_matches = (
                                response.get("status") == "active"
                                and response.get("lease_token")
                                == self.active_lease_token
                            )
                        else:
                            response_matches = (
                                self.state == "QUEUED"
                                and response.get("status") == "queued"
                                and response.get("ticket") == self.active_ticket
                            )
                    if not response_matches:
                        self._bad_session_response()
                self._remember_acquire_or_wait(response, operation_id)
                returned = True
                return self._with_own_identity(response)
            except BaseException as error:
                primary = error
                raise
            finally:
                if not returned and not has_existing_session:
                    safe_unsent = (
                        isinstance(primary, ControlClientError)
                        and primary.code == "daemon_unavailable"
                        and primary.request_stage == "pre_request"
                        and primary.http_bytes_sent == 0
                    )
                    if safe_unsent:
                        self._clear_operation(operation_id)
                    else:
                        degradation = await self._cleanup_operation_never_raises(
                            operation_id
                        )
                        if degradation:
                            if primary is not None:
                                primary.add_note(degradation)
                            else:
                                raise ControlClientError(
                                    "session_cleanup_failed",
                                    request_stage="post_request",
                                    http_bytes_sent=1,
                                )

    async def session_wait(
        self, ticket: str, timeout_s: float = 30.0
    ) -> dict[str, object]:
        if (
            not isinstance(ticket, str)
            or not ticket
            or not isinstance(timeout_s, (int, float))
            or isinstance(timeout_s, bool)
            or not math.isfinite(float(timeout_s))
            or timeout_s < 0.0
        ):
            raise ValueError("invalid_session_wait")
        async with self._transition_lock:
            with self._state_lock:
                operation_id = self.active_operation_id
                if (
                    self.state != "QUEUED"
                    or self.active_ticket != ticket
                    or not isinstance(operation_id, str)
                    or not operation_id
                ):
                    raise ControlClientError(
                        "session_transition_conflict",
                        request_stage="pre_request",
                        http_bytes_sent=0,
                    )
            try:
                response = await self._session_call(
                    "/session/wait",
                    {"ticket": ticket, "timeout_s": float(timeout_s)},
                    timeout_s=max(5.0, float(timeout_s) + 1.0),
                )
            except ControlClientError as error:
                if error.code in {"ticket_expired", "ticket_invalid"}:
                    self._clear_matching_ticket(ticket)
                raise
            self._remember_acquire_or_wait(response, operation_id)
            return self._with_own_identity(response)

    async def session_cancel(self, ticket: str) -> dict[str, object]:
        if not isinstance(ticket, str) or not ticket:
            raise ValueError("invalid_session_ticket")
        async with self._transition_lock:
            try:
                response = await self._session_call(
                    "/session/cancel", {"ticket": ticket}
                )
            except ControlClientError as error:
                if error.code in {"ticket_expired", "ticket_invalid"}:
                    self._clear_matching_ticket(ticket)
                raise
            with self._state_lock:
                if self.active_ticket == ticket:
                    self.active_ticket = None
                    self.active_operation_id = None
                    self.state = "CLOSED"
            return response

    async def session_heartbeat(self, lease_token: str) -> dict[str, object]:
        if not isinstance(lease_token, str) or not lease_token:
            raise ValueError("invalid_session_lease")
        async with self._transition_lock:
            try:
                return await self._session_call(
                    "/session/heartbeat", {"lease_token": lease_token}
                )
            except ControlClientError as error:
                if error.code in {"lease_expired", "lease_invalid"}:
                    self._clear_matching_lease(lease_token)
                raise

    async def session_release(self, lease_token: str) -> dict[str, object]:
        if not isinstance(lease_token, str) or not lease_token:
            raise ValueError("invalid_session_lease")
        async with self._transition_lock:
            with self._state_lock:
                held = self.active_lease_token == lease_token
                if held:
                    self.state = "RELEASING"
            try:
                response = await self._session_call(
                    "/session/release", {"lease_token": lease_token}
                )
            except ControlClientError as error:
                if error.code in {"lease_expired", "lease_invalid"}:
                    self._clear_matching_lease(lease_token)
                # Silent TTL: this client still held the token, the daemon
                # forgot it as lease_invalid. That is expiry, not a stolen
                # token (fb-20260917-100554-d0e0).
                if error.code == "lease_invalid" and held:
                    previous = error.body
                    raise ControlClientError(
                        "lease_expired",
                        request_stage=error.request_stage,
                        http_bytes_sent=error.http_bytes_sent,
                        hint=error.hint,
                        policy_cause=error.policy_cause,
                        body=(
                            VerifiedErrorBody(
                                code="lease_expired",
                                lease_id=previous.lease_id,
                            )
                            if previous is not None
                            else None
                        ),
                    ) from error
                raise
            with self._state_lock:
                released = self.active_lease_token == lease_token
                if released:
                    self.active_lease_token = None
                    self.active_ticket = None
                    self.active_operation_id = None
                    self.state = "CLOSED"
            if released:
                # A released lease leaves nothing to inherit (1e06).
                self._announce_lease()
            return response

    def _clear_operation(self, operation_id: str) -> None:
        with self._state_lock:
            if self.active_operation_id != operation_id:
                return
            self.active_lease_token = None
            self.active_ticket = None
            self.active_operation_id = None
            self.state = "CLOSED"

    async def _cancel_operation_remote_until_resolved(
        self, operation_id: str
    ) -> None:
        while True:
            response = await self._session_call(
                "/session/cancel-operation",
                {"operation_id": operation_id},
            )
            if response.get("cancelled") is True:
                if response.get("operation_id") != operation_id:
                    self._bad_session_response()
                return
            if response.get("resolving") is not True:
                self._bad_session_response()
            await asyncio.sleep(0.05)

    async def _cancel_operation_until_resolved(self, operation_id: str) -> None:
        await self._cancel_operation_remote_until_resolved(operation_id)
        self._clear_operation(operation_id)

    def _require_recovery_idle_status(
        self, status: dict[str, object]
    ) -> None:
        own = status.get("self")
        generation = status.get("daemon_generation")
        cleanup_degraded = status.get("cleanup_degraded")
        if (
            not isinstance(own, dict)
            or own.get("state") != "none"
            or own.get("position") is not None
            or "ticket" in own
            or "lease_id" in own
            or type(status.get("pending_commands")) is not int
            or status.get("pending_commands") != 0
            or "audit_fault" not in status
            or status.get("audit_fault") is not None
            or "lifecycle_recovery_fault" not in status
            or status.get("lifecycle_recovery_fault") is not None
            or not isinstance(cleanup_degraded, list)
            or cleanup_degraded
            or not isinstance(generation, str)
            or not generation
        ):
            raise ControlClientError(
                "session_transition_conflict",
                request_stage="post_request",
                http_bytes_sent=1,
            )

    async def _reconcile_idle_session_locked(
        self, *, before: dict[str, object] | None = None
    ) -> dict[str, object]:
        with self._state_lock:
            snapshot = (
                self.state,
                self.active_operation_id,
                self.active_ticket,
                self.active_lease_token,
                self.active_lease_id,
            )
        operation_id = snapshot[1]
        if all(value is None for value in snapshot[1:4]):
            return {"reconciled": False}
        # A replacement worker inherits only the identity and lease, not the
        # operation that acquired it. Such a token may be forgotten locally only
        # after the accredited daemon proves this identity idle. Never invent an
        # operation id or send an unscoped cancellation on that path.
        inherited_lease = (
            operation_id is None
            and snapshot[0] in {"NEW", "ACTIVE"}
            and snapshot[2] is None
            and isinstance(snapshot[3], str)
            and bool(snapshot[3])
        )
        if not inherited_lease and (not isinstance(operation_id, str) or not operation_id):
            raise ControlClientError(
                "session_transition_conflict",
                request_stage="pre_request",
                http_bytes_sent=0,
            )

        if before is None:
            before = await self._session_call("/session/status")
        self._require_recovery_idle_status(before)
        if not inherited_lease:
            await self._cancel_operation_remote_until_resolved(operation_id)
        after = await self._session_call("/session/status")
        # Generation equality is deliberately not required: a restarted accredited
        # daemon invalidates old authority, while this final clean status proves the
        # current generation has no state or pending command for this client.
        self._require_recovery_idle_status(after)

        with self._state_lock:
            current = (
                self.state,
                self.active_operation_id,
                self.active_ticket,
                self.active_lease_token,
                self.active_lease_id,
            )
            if current != snapshot:
                raise ControlClientError(
                    "session_transition_conflict",
                    request_stage="post_request",
                    http_bytes_sent=1,
                )
            self.active_lease_token = None
            self.active_lease_id = None
            self.active_ticket = None
            self.active_operation_id = None
            self.state = "CLOSED"
        self._announce_lease()
        return {"reconciled": True}

    async def reconcile_idle_session(self) -> dict[str, object]:
        async with self._transition_lock:
            return await self._reconcile_idle_session_locked()

    async def _cleanup_operation_never_raises(
        self, operation_id: str
    ) -> str | None:
        cleanup_task = asyncio.create_task(
            self._cancel_operation_until_resolved(operation_id)
        )
        delayed_cancellation: asyncio.CancelledError | None = None
        try:
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError as error:
                    delayed_cancellation = error
            cleanup_task.result()
        except BaseException as error:
            degradation = f"session cleanup degraded: {type(error).__name__}"
        else:
            degradation = None
        if delayed_cancellation is not None:
            raise delayed_cancellation
        return degradation

    async def session_acquire_wait(
        self,
        purpose: str,
        max_wait_s: float | None = None,
        progress_cb: Callable[[float, float | None, str | None], Awaitable[None]]
        | None = None,
        *,
        priority: str | None = None,
        priority_reason: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(purpose, str) or not purpose:
            raise ValueError("invalid_session_purpose")
        try:
            priority, priority_reason = validate_ticket_priority(
                priority, priority_reason
            )
        except ValueError as error:
            raise ValueError(str(error)) from error
        if max_wait_s is not None and (
            not isinstance(max_wait_s, (int, float))
            or isinstance(max_wait_s, bool)
            or not math.isfinite(float(max_wait_s))
            or max_wait_s <= 0.0
        ):
            raise ValueError("invalid_session_wait")

        operation_id = str(uuid.uuid4())
        returned_active = False
        primary: BaseException | None = None
        async with self._transition_lock:
            await self._reconcile_idle_session_locked()
            self._begin_operation(operation_id)
            try:
                enqueue_payload: dict[str, object] = {
                    "purpose": purpose,
                    "operation_id": operation_id,
                    "priority": priority,
                }
                if priority_reason is not None:
                    enqueue_payload["priority_reason"] = priority_reason
                response = await self._session_call(
                    "/session/enqueue",
                    enqueue_payload,
                )
                ticket = response.get("ticket")
                if (
                    response.get("status") != "queued"
                    or not isinstance(ticket, str)
                    or not ticket
                ):
                    self._bad_session_response()
                self._validate_request_bound_wait_response(
                    response,
                    ticket=ticket,
                    operation_id=operation_id,
                )
                self._remember_acquire_or_wait(response, operation_id)

                position = response.get("position")
                if progress_cb is not None and type(position) is int and position > 0:
                    await progress_cb(
                        0.0,
                        None if max_wait_s is None else float(max_wait_s),
                        f"En cola (posición {position}) para {purpose[:48]}",
                    )

                started = _monotonic()
                deadline = (
                    None
                    if max_wait_s is None
                    else started + float(max_wait_s)
                )
                # d364: one, and only one, client-side retry for the 409 a
                # grant compensation answers. The compensation requeued this
                # same ticket at the head of its level, so the retry is another
                # wait on the same ticket; a second conflict raises and the
                # finally path cancels the operation as before.
                retried_coordination_changed = False
                first_error: ControlClientError | None = None
                while True:
                    if deadline is None:
                        wait_slice = 30.0
                    else:
                        remaining = deadline - _monotonic()
                        if remaining <= 0.0:
                            raise ControlClientError(
                                "session_wait_timeout",
                                request_stage="post_request",
                                http_bytes_sent=1,
                            )
                        wait_slice = min(30.0, remaining)
                    try:
                        response = await self._session_call(
                            "/session/wait",
                            {"ticket": ticket, "timeout_s": wait_slice},
                            timeout_s=max(5.0, wait_slice + 1.0),
                        )
                    except ControlClientError as error:
                        # P3-2: the ticket was already consumed (the first 409
                        # came from a wait that had the lease in `active`), so
                        # the retry answers `ticket_invalid`. Do not let that
                        # mask the original conflict: the first error is the
                        # one the caller sees, as before the retry.
                        if (
                            error.code == "ticket_invalid"
                            and retried_coordination_changed
                            and first_error is not None
                        ):
                            raise first_error
                        if error.code != "coordination_changed":
                            raise
                        if retried_coordination_changed:
                            raise
                        first_error = error
                        retried_coordination_changed = True
                        continue
                    self._validate_request_bound_wait_response(
                        response,
                        ticket=ticket,
                        operation_id=operation_id,
                    )
                    self._remember_acquire_or_wait(response, operation_id)
                    if response.get("status") == "active":
                        returned_active = True
                        return self._with_own_identity(response)
                    if response.get("status") != "queued":
                        self._bad_session_response()
                    quota = response.get("session_wait_quota")
                    if isinstance(quota, str) and quota in {"duplicate", "full"}:
                        # The admitted wait still holds the ticket. Sleeping
                        # the whole retry would hide a grant until that
                        # deadline. Cap the pause at 1s, and never past the
                        # caller's own deadline.
                        retry_after = response.get("retry_after_s")
                        pause_s = 0.05
                        retry_value: float | None
                        try:
                            if isinstance(retry_after, bool) or not isinstance(
                                retry_after, (int, float)
                            ):
                                retry_value = None
                            else:
                                retry_value = float(retry_after)
                        except (TypeError, ValueError, OverflowError):
                            retry_value = None
                        if (
                            retry_value is not None
                            and math.isfinite(retry_value)
                            and retry_value > 0.0
                        ):
                            pause_s = min(1.0, retry_value)
                        if deadline is not None:
                            pause_s = min(
                                pause_s, max(0.0, deadline - _monotonic())
                            )
                        await asyncio.sleep(pause_s)
                    if progress_cb is not None:
                        elapsed = max(0.0, _monotonic() - started)
                        await progress_cb(
                            elapsed,
                            None if max_wait_s is None else float(max_wait_s),
                            f"En cola (posición {response.get('position')}) para {purpose[:48]}",
                        )
            except BaseException as error:
                primary = error
                raise
            finally:
                if not returned_active:
                    safe_unsent = (
                        isinstance(primary, ControlClientError)
                        and primary.code == "daemon_unavailable"
                        and primary.request_stage == "pre_request"
                        and primary.http_bytes_sent == 0
                    )
                    if safe_unsent:
                        self._clear_operation(operation_id)
                    else:
                        degradation = await self._cleanup_operation_never_raises(
                            operation_id
                        )
                        if degradation:
                            if primary is not None:
                                primary.add_note(degradation)
                            else:
                                raise ControlClientError(
                                    "session_cleanup_failed",
                                    request_stage="post_request",
                                    http_bytes_sent=1,
                                )
