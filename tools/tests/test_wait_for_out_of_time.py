"""wait_for when its last probe runs out of the wait's time.

The last probe of a wait can start with very little time left. When that
time ends inside the daemon HTTP transport (``/status``, ``/enqueue`` or
``/await``), what the caller must see is the wait's normal timeout, not a
transport error that says something else. These tests drive the real
``ClientRuntime`` over a stateful fake daemon at the transport layer, with
one fake clock shared by both.

A daemon that is dead, that had time to answer and is hung, or that refuses
the request with a real error must still surface that error, even when the
wait's deadline has passed.
"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import server
from dayz_mcp.accredited_daemon_transport import AccreditedTransportError
from dayz_mcp.server import ServerConfig
from tests.client_helpers import _fixture_client_runtime
from tests.wait_for_helpers import _ExactWaitClock

_ENTITY = {
    "type": "CarScript",
    "pos": [1.0, 2.0, 3.0],
    "radius": 5.0,
    "field": "found",
    "equals": True,
}

_CONDITIONS = ("players_at_least", "players_at_most", "entity_state")
_BRIDGE_PATHS = frozenset({"/status", "/enqueue", "/await"})
_UNSET = object()

# The full error texts, pinned so a change cannot quietly reword them.
_AUTOSPAWN_DISABLED = (
    "daemon_autospawn_disabled: start the daemon (--daemon) or omit "
    "--no-daemon-autospawn"
)
_AUTOSPAWN_UNAVAILABLE = (
    "daemon_unavailable: no daemon answered in the time of this call; this "
    "client starts one when it finds none, so call again; if it keeps "
    "failing, start the daemon by hand with --daemon"
)
_DAEMON_RESPONSE_AMBIGUOUS = "daemon_response_ambiguous"
_LEASE_REQUIRED = (
    "lease_required: call session_acquire_wait(purpose=...); "
    "next_step=session_acquire_wait"
)
_VERSION_BLOCKED = "version_blocked"


def _ready_status() -> dict:
    """A /status body that is both a healthy daemon and a live server peer."""
    return {
        "daemon_status": {
            "schema": "dayz-mcp-daemon-status-v1",
            "product": "dayz_mcp",
            "mode": "daemon",
            "daemon_generation": "gen-out-of-time",
            "coordination_revision": 0,
        },
        "daemon_generation": "gen-out-of-time",
        "coordination": {"revision": 0},
        "server_peer": {
            "binding_state": "BOUND",
            "last_poll_age_s": 0.1,
            "bound_last_poll_age_s": 0.1,
            "version_state": "ok",
            "capabilities": {"state": "match", "reason": "ok"},
        },
        "client_peer": {
            "binding_state": "BOUND",
            "last_poll_age_s": 0.1,
            "bound_last_poll_age_s": 0.1,
            "version_state": "ok",
            "capabilities": {"state": "match", "reason": "ok"},
        },
    }


class _FakeDaemon:
    """Stateful daemon answering at the transport layer.

    Every request reads ``left = deadline - clock.now`` and behaves by its
    state, not by a scripted list of responses, so any fix that makes a
    different number of HTTP requests sees the same daemon:

    * ``left <= 0``: the request never went out (pre_request, 0 bytes).
    * dead: consumes min(2.0, left), then a pre_request failure whose cause
      is ConnectionRefusedError when there were 2 s or more, TimeoutError
      otherwise (how Windows reaches a closed port).
    * busy: has no CPU to take connections, so they fail as with a dead one,
      but its port is still open.
    * hung: waits to the request deadline, post_request with TimeoutError.
    * alive: takes the route's cost; if cost >= left it times out like hung.
    * broken connection and late answers are scripted by ``hook``.

    Control endpoints outside the bridge (notably ``/lifecycle/status``,
    which players_at_least consults for script logs) answer fast and do not
    move the clock; their requests are still recorded.
    """

    def __init__(self, clock: _ExactWaitClock, *, player_count: int = 0) -> None:
        self.clock = clock
        self.player_count = player_count
        self.requests: list[dict[str, object]] = []
        self.costs: dict[str, object] = {"/status": 0.0, "/enqueue": 0.0, "/await": 0.0}
        self.state_at = lambda now: "alive"
        self.hook = None
        self.spawned = False
        self._next_id = 1
        self._commands: dict[int, object] = {}

    def listener_pid(self, port: int) -> int | None:
        """Who listens on the daemon's port, as the system would list it."""
        del port
        return None if self.state_at(self.clock.now) == "dead" else 4321

    def _cost(self, path: str, now: float) -> float:
        spec = self.costs.get(path, 0.0)
        return float(spec(now)) if callable(spec) else float(spec)

    def request(
        self,
        *,
        host: str,
        port: int,
        key: str,
        method: str,
        path: str,
        query: object,
        body: object,
        headers: object,
        deadline: float,
        expected_executable: str,
        expected_argv: object,
        expected_cwd: str,
    ) -> tuple[int, bytes]:
        del host, port, key, headers, expected_executable, expected_argv, expected_cwd
        now = self.clock.now
        left = deadline - now
        self.requests.append(
            {
                "method": method,
                "path": path,
                "at": now,
                "left": left,
                "deadline": deadline,
                "query": dict(query or {}),
            }
        )
        if path not in _BRIDGE_PATHS:
            return 200, b'{"runs":[]}'
        if left <= 0.0:
            raise AccreditedTransportError(
                "daemon_request_deadline_exceeded",
                request_stage="pre_request",
                http_bytes_sent=0,
            )
        if self.hook is not None:
            action = self.hook(self, path, now, left)
            if action is not None:
                if action[0] == "raise":
                    _, advance, code, stage, sent, cause = action
                    self.clock.now += advance
                    raise AccreditedTransportError(
                        code, request_stage=stage, http_bytes_sent=sent
                    ) from cause
                _, advance, status, payload = action
                self.clock.now += advance
                return status, json.dumps(payload).encode("utf-8")
        state = self.state_at(self.clock.now)
        if state in ("dead", "busy"):
            cause: BaseException = (
                ConnectionRefusedError("connection refused")
                if left >= 2.0
                else TimeoutError("socket connect timed out")
            )
            self.clock.now += min(2.0, left)
            raise AccreditedTransportError(
                "daemon_transport_failure",
                request_stage="pre_request",
                http_bytes_sent=0,
            ) from cause
        if state == "hung":
            self.clock.now = deadline
            raise AccreditedTransportError(
                "daemon_transport_failure",
                request_stage="post_request",
                http_bytes_sent=1,
            ) from TimeoutError("timed out")
        cost = self._cost(path, self.clock.now)
        if cost >= left:
            self.clock.now = deadline
            raise AccreditedTransportError(
                "daemon_transport_failure",
                request_stage="post_request",
                http_bytes_sent=1,
            ) from TimeoutError("timed out")
        self.clock.now += cost
        if path == "/status":
            return 200, json.dumps(_ready_status()).encode("utf-8")
        if path == "/enqueue":
            command_id = self._next_id
            self._next_id += 1
            if isinstance(body, (bytes, bytearray)):
                try:
                    decoded = json.loads(bytes(body).decode("utf-8"))
                except Exception:
                    decoded = {}
                if isinstance(decoded, dict):
                    self._commands[command_id] = decoded.get("cmd")
            return 200, json.dumps({"id": command_id}).encode("utf-8")
        command_id = int(dict(query or {}).get("id", "0"))
        if self._commands.get(command_id) == "telemetry_read":
            result: dict[str, object] = {"ok": 1, "telemetry": {"found": False}}
        else:
            result = {
                "ok": 1,
                "players": [{} for _ in range(self.player_count)],
            }
        return 200, json.dumps({"status": "done", "result": result}).encode("utf-8")


async def _inline_to_thread(func, *args, **kwargs):
    """asyncio.to_thread without a thread: with a fake clock nothing blocks."""
    return func(*args, **kwargs)


def _expected_observed(condition: str) -> object:
    if condition == "players_at_least":
        return 0
    if condition == "players_at_most":
        return 1
    return {"found": False, "field": "found", "value": False}


class WaitForOutOfTimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # The fake clock moves far in little real time; with the runner's debug
        # mode on, asyncio would report every fake sleep as slow.
        loop = asyncio.get_running_loop()
        loop.set_debug(False)
        loop.slow_callback_duration = 1e9

    def _new_daemon(self, condition: str, *, player_count: int | None = None) -> _FakeDaemon:
        clock = _ExactWaitClock()
        if player_count is None:
            player_count = 1 if condition == "players_at_most" else 0
        return _FakeDaemon(clock, player_count=player_count)

    def _shared_runtime(self, clock: _ExactWaitClock) -> server.ClientRuntime:
        """One real ClientRuntime for the subtests of this method."""
        runtime = getattr(self, "_runtime", None)
        if runtime is not None:
            return runtime
        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            auto_spawn_daemon=False,
            client_platform="codex",
            log_sink=lambda _message: None,
        )
        runtime = _fixture_client_runtime(
            config,
            time_fn=clock,
            sleep_fn=lambda delay: None,
        )
        policy = runtime._credential_provider.policy
        # Keep revalidate() local: the fixture's temporary keyfile is gone and
        # no host registration is involved in this test.
        object.__setattr__(policy, "_revalidation_hook", policy.__post_init__)
        self._runtime = runtime
        return runtime

    async def _execute(
        self,
        daemon: _FakeDaemon,
        *,
        condition: str,
        timeout_s: float,
        poll_interval_s: float,
        on_timeout: str = "error",
        auto_spawn: bool = False,
    ) -> tuple[tuple[str, object], _ExactWaitClock, _FakeDaemon, list[int]]:
        clock = daemon.clock
        spawn_calls: list[int] = []
        runtime = self._shared_runtime(clock)

        def sync_sleep(delay: float) -> None:
            clock.sleeps.append(delay)
            clock.now += delay

        def spawn() -> None:
            spawn_calls.append(1)
            daemon.spawned = True

        runtime._time_fn = clock
        runtime._sleep_fn = sync_sleep
        runtime._auto_spawn_daemon = auto_spawn
        runtime._spawn_attempted_at = None
        runtime._spawn_fn = spawn
        runtime._credential_provider._request_fn = daemon.request
        extra: dict[str, object] = {}
        if condition == "entity_state":
            extra["entity"] = _ENTITY
        elif condition == "players_at_least":
            extra["value"] = 1
        else:
            extra["value"] = 0
        with (
            patch("dayz_mcp.server.time.monotonic", clock),
            patch("dayz_mcp.server.asyncio.sleep", clock.sleep),
            patch("dayz_mcp.server.asyncio.to_thread", _inline_to_thread),
            patch(
                "dayz_mcp.server.orphan_guard._native_listener_pid_for_port",
                daemon.listener_pid,
            ),
        ):
            try:
                result = await server.execute_wait_for(
                    runtime,
                    condition,
                    timeout_s=timeout_s,
                    poll_interval_s=poll_interval_s,
                    on_timeout=on_timeout,
                    **extra,
                )
            except server.ToolError as exc:
                return ("error", str(exc)), clock, daemon, spawn_calls
        return ("return", result), clock, daemon, spawn_calls

    def _assert_normal_timeout(
        self,
        outcome: tuple[str, object],
        *,
        condition: str,
        on_timeout: str,
        probes: int,
        clock: _ExactWaitClock,
        deadline: float,
        observed: object = _UNSET,
        last_error: object = "probe_timeout",
        not_ready_probes: int = 0,
    ) -> None:
        kind, value = outcome
        if on_timeout == "error":
            self.assertEqual(kind, "error", value)
            text = value
            assert isinstance(text, str)
            prefix = "wait_for_timeout: "
            self.assertTrue(text.startswith(prefix), text)
            payload = json.loads(text[len(prefix):])
            self.assertNotIn("ok", payload)
        else:
            if kind != "return":
                self.fail(f"expected an unsatisfied result, got error: {value}")
            payload = value
            assert isinstance(payload, dict)
            self.assertIs(payload.get("ok"), True)
        self.assertIs(payload.get("satisfied"), False)
        self.assertIs(payload.get("timed_out"), True)
        self.assertEqual(payload.get("condition"), condition)
        self.assertEqual(payload.get("probes"), probes)
        self.assertEqual(payload.get("not_ready_probes"), not_ready_probes)
        self.assertEqual(payload.get("last_error"), last_error)
        if observed is not _UNSET:
            self.assertEqual(payload.get("observed"), observed)
        self.assertGreaterEqual(clock.now, deadline)
        self.assertLessEqual(clock.now, deadline + 1.1)

    def _assert_exact_error(self, outcome: tuple[str, object], expected: str) -> None:
        kind, value = outcome
        self.assertEqual(
            kind,
            "error",
            f"expected ToolError({expected!r}), got {kind}: {value!r}",
        )
        self.assertEqual(value, expected)

    async def test_status_of_the_last_probe_spends_the_remaining_time(self) -> None:
        # The /status precheck of the last probe uses the whole probe budget;
        # /enqueue starts with nothing left.
        for condition in _CONDITIONS:
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.costs["/status"] = (
                        lambda now: 60.0 if now >= 1.0 else 0.0
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                        on_timeout=on_timeout,
                    )
                    self._assert_normal_timeout(
                        outcome,
                        condition=condition,
                        on_timeout=on_timeout,
                        probes=3,
                        clock=clock,
                        deadline=1.01,
                        observed=_expected_observed(condition),
                    )

    async def test_enqueue_runs_out_of_time_before_sending(self) -> None:
        # The answer to /status leaves milliseconds for /enqueue, and the busy
        # daemon does not take that connection in time.
        for auto_spawn in (False, True):
            for condition in _CONDITIONS:
                for on_timeout in ("error", "return"):
                    with self.subTest(
                        auto_spawn=auto_spawn,
                        condition=condition,
                        on_timeout=on_timeout,
                    ):
                        daemon = self._new_daemon(condition)
                        daemon.costs["/status"] = (
                            lambda now: 0.001 if now >= 1.0 else 0.0
                        )
                        daemon.state_at = (
                            lambda now: "busy" if now >= 1.0005 else "alive"
                        )
                        outcome, clock, _, spawn_calls = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=1.01,
                            poll_interval_s=0.5,
                            on_timeout=on_timeout,
                            auto_spawn=auto_spawn,
                        )
                        self._assert_normal_timeout(
                            outcome,
                            condition=condition,
                            on_timeout=on_timeout,
                            probes=3,
                            clock=clock,
                            deadline=1.01,
                            observed=_expected_observed(condition),
                        )
                        self.assertEqual(spawn_calls, [])

    async def test_enqueue_is_sent_but_its_answer_never_comes(self) -> None:
        # The last /enqueue is sent with milliseconds left and the daemon takes
        # longer than that to answer (alive, cost >= left).
        for condition in _CONDITIONS:
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.costs["/enqueue"] = (
                        lambda now: 60.0 if now >= 1.0 else 0.0
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                        on_timeout=on_timeout,
                    )
                    self._assert_normal_timeout(
                        outcome,
                        condition=condition,
                        on_timeout=on_timeout,
                        probes=3,
                        clock=clock,
                        deadline=1.01,
                        observed=_expected_observed(condition),
                    )

    async def test_first_enqueue_fails_discovery_answers_second_is_too_late(self) -> None:
        # The first /enqueue of the last probe fails before sending with time
        # still left; discovery /status answers and eats most of what remains;
        # the resend has almost nothing left and times out.
        for condition in _CONDITIONS:
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.state_at = (
                        lambda now: "dead"
                        if 2.5005 <= now < 3.0
                        else "alive"
                    )

                    def status_cost(now: float) -> float:
                        if 2.5 <= now < 3.0:
                            return 0.001
                        if 4.5 <= now < 5.0:
                            return 0.45
                        return 0.0

                    daemon.costs["/status"] = status_cost
                    daemon.costs["/enqueue"] = (
                        lambda now: 60.0 if now >= 4.9 else 0.0
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=5.0,
                        poll_interval_s=2.5,
                        on_timeout=on_timeout,
                    )
                    self._assert_normal_timeout(
                        outcome,
                        condition=condition,
                        on_timeout=on_timeout,
                        probes=2,
                        clock=clock,
                        deadline=5.0,
                        observed=_expected_observed(condition),
                    )

    async def test_time_can_end_in_any_request_of_the_last_probe(self) -> None:
        # The connection of the last /enqueue breaks before anything is sent,
        # so the client looks for the daemon and sends it again.
        def transport(advance: float, stage: str, cause: Exception) -> tuple:
            sent = 0 if stage == "pre_request" else 1
            return ("raise", advance, "daemon_transport_failure", stage, sent, cause)

        def broken(_left: float) -> tuple:
            return transport(0.0, "pre_request", ConnectionResetError("reset"))

        def answers(_left: float) -> None:
            return None

        def not_answered(left: float) -> tuple:
            return transport(left, "post_request", TimeoutError("timed out"))

        def not_taken(left: float) -> tuple:
            return transport(left, "pre_request", TimeoutError("timed out"))

        def refused(_left: float) -> tuple:
            return transport(0.0, "pre_request", ConnectionRefusedError("refused"))

        # The socket used all its time and the clock still shows 10 ms.
        def not_answered_early(left: float) -> tuple:
            return transport(left - 0.01, "post_request", TimeoutError("timed out"))

        def not_taken_early(left: float) -> tuple:
            return transport(left - 0.01, "pre_request", TimeoutError("timed out"))

        cases = {
            "the /status that looks for it": (broken, not_answered),
            "the second /enqueue": (broken, answers, not_taken),
            "clock behind, not answered": (not_answered_early,),
            "clock behind, not taken": (not_taken_early, refused),
            "clock behind, second /enqueue": (broken, answers, not_taken_early),
        }
        for case, steps in cases.items():
            for condition in _CONDITIONS:
                with self.subTest(case=case, condition=condition):
                    daemon = self._new_daemon(condition)
                    pending = list(steps)

                    def hook(daemon, path, now, left):
                        del daemon
                        started = len(pending) < len(steps)
                        if now < 1.0 or not (started or path == "/enqueue"):
                            return None
                        return pending.pop(0)(left)

                    daemon.hook = hook
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.04,
                        poll_interval_s=0.5,
                        on_timeout="return",
                    )
                    self._assert_normal_timeout(
                        outcome,
                        condition=condition,
                        on_timeout="return",
                        probes=3,
                        clock=clock,
                        deadline=1.03,
                        observed=_expected_observed(condition),
                    )
                    self.assertEqual(pending, [])

    async def test_unanswered_enqueue_with_time_and_a_daemon_that_answers_status(self) -> None:
        # /enqueue had 1.5 s and got no answer. A hung daemon does the same, so
        # this one is only slow because it answers the /status that follows. A
        # daemon short of CPU can need 2 s for that.
        for status_takes in (0.0, 2.0):
            for condition in _CONDITIONS:
                with self.subTest(status_takes=status_takes, condition=condition):
                    daemon = self._new_daemon(condition)
                    daemon.costs["/enqueue"] = lambda now: 60.0 if now >= 2.5 else 0.0
                    daemon.costs["/status"] = (
                        lambda now, takes=status_takes: takes if now >= 4.0 else 0.0
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=4.0,
                        poll_interval_s=2.5,
                        on_timeout="return",
                    )
                    self._assert_normal_timeout(
                        outcome,
                        condition=condition,
                        on_timeout="return",
                        probes=2,
                        clock=clock,
                        deadline=4.0 + status_takes,
                        observed=_expected_observed(condition),
                    )

    def test_the_port_is_open_while_a_process_listens_on_it(self) -> None:
        # The real list of sockets, with a listener that never accepts.
        runtime = self._shared_runtime(_ExactWaitClock())
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            runtime.port = listener.getsockname()[1]
            self.assertFalse(runtime.daemon_port_open())
            listener.listen(1)
            self.assertTrue(runtime.daemon_port_open())
        self.assertFalse(runtime.daemon_port_open())

    async def test_not_ready_error_survives_the_timeout(self) -> None:
        # First probe: /enqueue answers client_not_polling (a retryable
        # game_not_ready). The middle probe succeeds unsatisfied and the last
        # one runs out of time: the answer keeps that text and counts one.
        condition = "players_at_least"
        for on_timeout in ("error", "return"):
            with self.subTest(on_timeout=on_timeout):
                daemon = self._new_daemon(condition)

                def hook(daemon, path, now, left):
                    del daemon, left
                    if path == "/enqueue" and now < 0.25:
                        return (
                            "respond",
                            0.0,
                            409,
                            {"error": "client_not_polling"},
                        )
                    return None

                daemon.hook = hook
                daemon.costs["/enqueue"] = (
                    lambda now: 60.0 if now >= 1.0 else 0.0
                )
                outcome, clock, _, _ = await self._execute(
                    daemon,
                    condition=condition,
                    timeout_s=1.01,
                    poll_interval_s=0.5,
                    on_timeout=on_timeout,
                )
                self._assert_normal_timeout(
                    outcome,
                    condition=condition,
                    on_timeout=on_timeout,
                    probes=3,
                    clock=clock,
                    deadline=1.01,
                    observed=0,
                    last_error="game_not_ready:reason=client_not_polling",
                    not_ready_probes=1,
                )

    async def test_without_not_ready_last_error_is_probe_timeout(self) -> None:
        # No previous probe reported the server not ready, so the timeout
        # names the spent probe.
        for condition in ("players_at_least", "entity_state"):
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.costs["/enqueue"] = (
                        lambda now: 60.0 if now >= 1.0 else 0.0
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                        on_timeout=on_timeout,
                    )
                    self._assert_normal_timeout(
                        outcome,
                        condition=condition,
                        on_timeout=on_timeout,
                        probes=3,
                        clock=clock,
                        deadline=1.01,
                        observed=_expected_observed(condition),
                        last_error="probe_timeout",
                        not_ready_probes=0,
                    )

    async def test_dead_daemon_keeps_the_daemon_absent_error(self) -> None:
        # Dead for the whole wait: short and long budgets, autospawn off and
        # on. The exact daemon-absent text must survive, never a timeout.
        for timeout_s in (2.0, 5.0):
            for auto_spawn in (False, True):
                for condition in _CONDITIONS:
                    with self.subTest(
                        timeout_s=timeout_s,
                        auto_spawn=auto_spawn,
                        condition=condition,
                    ):
                        daemon = self._new_daemon(condition)
                        daemon.state_at = lambda now: "dead"
                        outcome, clock, _, spawn_calls = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=timeout_s,
                            poll_interval_s=0.5,
                            auto_spawn=auto_spawn,
                        )
                        self._assert_exact_error(
                            outcome,
                            _AUTOSPAWN_UNAVAILABLE
                            if auto_spawn
                            else _AUTOSPAWN_DISABLED,
                        )
                        self.assertEqual(spawn_calls, [])
                        self.assertEqual(clock.now, timeout_s)

    async def test_daemon_dying_between_probes_keeps_its_error(self) -> None:
        # The first probe answers, the daemon dies before the last one, and
        # the last one starts with little time: still an error, not a timeout.
        for condition in _CONDITIONS:
            with self.subTest(condition=condition):
                daemon = self._new_daemon(condition)
                daemon.state_at = (
                    lambda now: "dead" if now >= 1.0 else "alive"
                )
                outcome, clock, _, spawn_calls = await self._execute(
                    daemon,
                    condition=condition,
                    timeout_s=2.6,
                    poll_interval_s=1.5,
                )
                self._assert_exact_error(outcome, _AUTOSPAWN_DISABLED)
                self.assertEqual(spawn_calls, [])
                self.assertEqual(clock.now, 2.6)

    async def test_daemon_that_dies_in_the_last_moment_keeps_its_error(self) -> None:
        # Milliseconds left, as in the timeouts above, but nobody listens on
        # the port: it died between two checks, or once it had answered the
        # /status of the last one.
        for dies_at, on, off in (
            (0.7, "daemon_unavailable", "daemon_unavailable"),
            (1.0005, _AUTOSPAWN_UNAVAILABLE, _AUTOSPAWN_DISABLED),
        ):
            for auto_spawn in (False, True):
                for condition in _CONDITIONS:
                    with self.subTest(
                        dies_at=dies_at, auto_spawn=auto_spawn, condition=condition
                    ):
                        daemon = self._new_daemon(condition)
                        daemon.costs["/status"] = (
                            lambda now: 0.001 if now >= 1.0 else 0.0
                        )
                        daemon.state_at = (
                            lambda now: "dead" if now >= dies_at else "alive"
                        )
                        outcome, _, _, _ = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=1.01,
                            poll_interval_s=0.5,
                            auto_spawn=auto_spawn,
                        )
                        self._assert_exact_error(outcome, on if auto_spawn else off)

    async def test_hung_daemon_keeps_daemon_response_ambiguous(self) -> None:
        # Hung from the start, and hung only from the last probe. Its port is
        # open and it takes the connections, but /enqueue had more than a
        # second and the /status sent after it gets no answer in 5 s either.
        variants = (
            ("from the first probe", 0.0, 2.5, 0.5),
            ("only from the last probe", 1.0, 4.0, 1.5),
        )
        for label, hung_from, timeout_s, poll_interval_s in variants:
            for condition in _CONDITIONS:
                with self.subTest(hung=label, condition=condition):
                    daemon = self._new_daemon(condition)
                    daemon.state_at = (
                        lambda now, hung_from=hung_from: "hung"
                        if now >= hung_from
                        else "alive"
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=timeout_s,
                        poll_interval_s=poll_interval_s,
                    )
                    self._assert_exact_error(outcome, _DAEMON_RESPONSE_AMBIGUOUS)
                    self.assertLessEqual(clock.now, timeout_s + 5.0)

    async def test_hung_daemon_whose_probe_budget_went_to_its_status(self) -> None:
        # The last probe starts with a full second or more, but its /status
        # precheck spends what is left of the probe with no answer. The daemon
        # had time to answer and does not answer a /status now either, so the
        # wait ends with daemon_response_ambiguous, not a timeout.
        variants = (
            ("one probe, 1.5 s", 0.0, 1.5, 2.0),
            ("last probe, 1.2 s left", 2.0, 3.2, 1.0),
            ("exactly 1.0 s", 0.0, 1.0, 2.0),
        )
        for label, hung_from, timeout_s, poll_interval_s in variants:
            for condition in _CONDITIONS:
                for on_timeout in ("error", "return"):
                    with self.subTest(
                        hung=label,
                        condition=condition,
                        on_timeout=on_timeout,
                    ):
                        daemon = self._new_daemon(condition)
                        daemon.state_at = (
                            lambda now, hung_from=hung_from: "hung"
                            if now >= hung_from
                            else "alive"
                        )
                        outcome, _, _, _ = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=timeout_s,
                            poll_interval_s=poll_interval_s,
                            on_timeout=on_timeout,
                        )
                        self._assert_exact_error(
                            outcome, _DAEMON_RESPONSE_AMBIGUOUS
                        )

    async def test_broken_enqueue_connection_keeps_daemon_response_ambiguous(
        self,
    ) -> None:
        # The last /enqueue connection is reset once the wait's deadline has
        # passed; a daemon that keeps answering /status normally must not turn
        # that into a timeout.
        for condition in _CONDITIONS:
            with self.subTest(condition=condition):
                daemon = self._new_daemon(condition)

                def hook(daemon, path, now, left):
                    del daemon
                    if path == "/enqueue" and now >= 1.0:
                        return (
                            "raise",
                            left + 0.01,
                            "daemon_transport_failure",
                            "post_request",
                            1,
                            ConnectionResetError("connection reset by peer"),
                        )
                    return None

                daemon.hook = hook
                outcome, clock, _, _ = await self._execute(
                    daemon,
                    condition=condition,
                    timeout_s=1.01,
                    poll_interval_s=0.5,
                )
                self._assert_exact_error(outcome, _DAEMON_RESPONSE_AMBIGUOUS)
                self.assertGreater(clock.now, 1.01)

    async def test_process_that_fails_the_identity_check_keeps_its_error(self) -> None:
        # The client checks who is on the port, renews its own registration
        # and has no time to check again.
        for condition in _CONDITIONS:
            with self.subTest(condition=condition):
                daemon = self._new_daemon(condition)
                daemon.hook = lambda _daemon, path, now, _left: (
                    (
                        "raise",
                        0.06,
                        "daemon_identity_unverified",
                        "pre_request",
                        0,
                        ConnectionError("daemon_identity_unverified"),
                    )
                    if path == "/enqueue" and now >= 1.0
                    else None
                )
                outcome, _, _, _ = await self._execute(
                    daemon,
                    condition=condition,
                    timeout_s=1.01,
                    poll_interval_s=0.5,
                )
                kind, text = outcome
                self.assertEqual(kind, "error", text)
                self.assertIn("reaccreditation_stage=replay_deadline", str(text))

    async def test_identity_error_in_the_status_precheck_keeps_its_error(
        self,
    ) -> None:
        # The last probe's /status precheck fails the identity check and spends
        # the rest of the probe's budget. The error must surface, not become a
        # timeout because the /enqueue never got time to start.
        for condition in _CONDITIONS:
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.hook = lambda _daemon, path, now, left: (
                        (
                            "raise",
                            left + 0.01,
                            "daemon_identity_unverified",
                            "pre_request",
                            0,
                            ConnectionError("daemon_identity_unverified"),
                        )
                        if path == "/status" and now >= 1.0
                        else None
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                        on_timeout=on_timeout,
                    )
                    kind, text = outcome
                    self.assertEqual(kind, "error", text)
                    self.assertIn("reaccreditation_stage=replay_deadline", str(text))
                    self.assertGreater(clock.now, 1.01)

    async def test_broken_status_precheck_keeps_daemon_response_ambiguous(
        self,
    ) -> None:
        # The last probe's /status precheck breaks after sending bytes and
        # spends the rest of the budget. A broken connection is ambiguous,
        # never the wait's timeout.
        for condition in _CONDITIONS:
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.hook = lambda _daemon, path, now, left: (
                        (
                            "raise",
                            left + 0.01,
                            "daemon_transport_failure",
                            "post_request",
                            1,
                            ConnectionResetError("connection reset by peer"),
                        )
                        if path == "/status" and now >= 1.0
                        else None
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                        on_timeout=on_timeout,
                    )
                    self._assert_exact_error(
                        outcome, _DAEMON_RESPONSE_AMBIGUOUS
                    )
                    self.assertGreater(clock.now, 1.01)

    async def test_credential_error_in_the_status_precheck_keeps_its_error(
        self,
    ) -> None:
        # The last probe's /status precheck is refused with 401 and spends the
        # rest of the budget. The credential error surfaces as its public text.
        for condition in _CONDITIONS:
            for on_timeout in ("error", "return"):
                with self.subTest(condition=condition, on_timeout=on_timeout):
                    daemon = self._new_daemon(condition)
                    daemon.hook = lambda _daemon, path, now, left: (
                        ("respond", left + 0.01, 401, {"error": "unauthorized"})
                        if path == "/status" and now >= 1.0
                        else None
                    )
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                        on_timeout=on_timeout,
                    )
                    self._assert_exact_error(
                        outcome, "stale_client_credential_refresh_failed"
                    )
                    self.assertGreater(clock.now, 1.01)

    async def test_status_precheck_error_that_leaves_a_few_ms_keeps_its_error(
        self,
    ) -> None:
        # The three failures above, with 5 ms left: /enqueue is sent, and they
        # are too few for its answer.
        failures = (
            (
                "daemon_reaccreditation_failed_open_new_session",
                lambda cost: (
                    "raise",
                    cost,
                    "daemon_identity_unverified",
                    "pre_request",
                    0,
                    ConnectionError("daemon_identity_unverified"),
                ),
            ),
            (
                _DAEMON_RESPONSE_AMBIGUOUS,
                lambda cost: (
                    "raise",
                    cost,
                    "daemon_transport_failure",
                    "post_request",
                    1,
                    ConnectionResetError("connection reset by peer"),
                ),
            ),
            (
                "stale_client_credential_refresh_failed",
                lambda cost: ("respond", cost, 401, {"error": "unauthorized"}),
            ),
        )
        for expected, failure in failures:
            for condition in _CONDITIONS:
                for on_timeout in ("error", "return"):
                    with self.subTest(
                        expected=expected, condition=condition, on_timeout=on_timeout
                    ):
                        daemon = self._new_daemon(condition)
                        daemon.costs["/enqueue"] = (
                            lambda now: 0.02 if now >= 1.0 else 0.0
                        )
                        daemon.hook = (
                            lambda _daemon, path, now, left, failure=failure: failure(
                                left - 0.005
                            )
                            if path == "/status" and now >= 1.0
                            else None
                        )
                        outcome, _, _, _ = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=1.05,
                            poll_interval_s=0.5,
                            on_timeout=on_timeout,
                        )
                        kind, text = outcome
                        self.assertEqual(kind, "error", text)
                        self.assertIn(expected, str(text))
                        enqueued = [
                            request["left"]
                            for request in daemon.requests
                            if request["path"] == "/enqueue"
                        ]
                        self.assertAlmostEqual(enqueued[-1], 0.005)

    async def test_status_precheck_that_fails_once_is_not_the_error(self) -> None:
        # That /status fails and nothing is left for /enqueue. The wait asks the
        # daemon again: when it answers, only the time ran out. When it does
        # not, the first error stays.
        unverified = (
            "raise",
            0.0,
            "daemon_identity_unverified",
            "pre_request",
            0,
            ConnectionError("daemon_identity_unverified"),
        )
        failures = {
            # The daemon passes the check when it is repeated, and then the
            # time of its answer ends. A daemon that took the place of another
            # one during the wait looks like this.
            "reaccreditation_stage=replay_response": (
                unverified,
                (
                    "raise",
                    0.05,
                    "daemon_transport_failure",
                    "post_request",
                    1,
                    TimeoutError("timed out"),
                ),
            ),
            "reaccreditation_stage=replay_deadline": (
                (unverified[0], 0.05, *unverified[2:]),
            ),
            "stale_client_credential_refresh_failed": (
                ("respond", 0.05, 401, {"error": "unauthorized"}),
            ),
        }
        for expected, script in failures.items():
            for answers in (True, False):
                for condition in _CONDITIONS:
                    with self.subTest(
                        failure=expected, answers=answers, condition=condition
                    ):
                        daemon = self._new_daemon(condition)
                        pending = list(script)
                        daemon.hook = lambda _daemon, path, now, _left, pending=pending: (
                            pending.pop(0)
                            if path == "/status" and now >= 1.0 and pending
                            else None
                        )
                        daemon.state_at = lambda now, answers=answers: (
                            "alive" if answers or now < 1.05 else "hung"
                        )
                        outcome, clock, _, _ = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=1.05,
                            poll_interval_s=0.5,
                        )
                        self.assertEqual(pending, [])
                        if answers:
                            self._assert_normal_timeout(
                                outcome,
                                condition=condition,
                                on_timeout="error",
                                probes=3,
                                clock=clock,
                                deadline=1.05,
                                observed=_expected_observed(condition),
                            )
                        else:
                            kind, text = outcome
                            self.assertEqual(kind, "error", text)
                            self.assertIn(expected, str(text))

    async def test_daemon_that_dies_during_the_status_precheck_keeps_its_error(
        self,
    ) -> None:
        # That /status breaks because the daemon died. Nobody listens on the
        # port, so the error is the one of a daemon that is gone.
        for left_s, expected in ((0.005, _AUTOSPAWN_DISABLED), (0.0, "daemon_unavailable")):
            for condition in _CONDITIONS:
                with self.subTest(left_s=left_s, condition=condition):
                    daemon = self._new_daemon(condition)
                    daemon.state_at = lambda now: "dead" if now > 1.0 else "alive"
                    daemon.hook = lambda _daemon, path, now, left, left_s=left_s: (
                        (
                            "raise",
                            left - left_s,
                            "daemon_transport_failure",
                            "post_request",
                            1,
                            ConnectionResetError("connection reset by peer"),
                        )
                        if path == "/status" and now == 1.0
                        else None
                    )
                    outcome, _, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.05,
                        poll_interval_s=0.5,
                    )
                    self._assert_exact_error(outcome, expected)

    async def test_last_status_that_fails_for_another_reason_is_the_error(
        self,
    ) -> None:
        # /enqueue had 2.5 s and no answer, so the wait asks the daemon once
        # more. What fails then is its identity or its key, not the time.
        failures = (
            (
                "daemon_reaccreditation_failed_open_new_session",
                (
                    "raise",
                    0.0,
                    "daemon_identity_unverified",
                    "pre_request",
                    0,
                    ConnectionError("daemon_identity_unverified"),
                ),
            ),
            (
                "stale_client_credential_refresh_failed",
                ("respond", 0.0, 401, {"error": "unauthorized"}),
            ),
        )
        for expected, failure in failures:
            for condition in _CONDITIONS:
                with self.subTest(expected=expected, condition=condition):
                    daemon = self._new_daemon(condition)
                    daemon.costs["/enqueue"] = 60.0
                    daemon.hook = lambda _daemon, path, now, _left, failure=failure: (
                        failure if path == "/status" and now >= 2.5 else None
                    )
                    outcome, _, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=2.5,
                        poll_interval_s=5.0,
                    )
                    kind, text = outcome
                    self.assertEqual(kind, "error", text)
                    self.assertIn(expected, str(text))

    async def test_last_status_never_starts_another_daemon(self) -> None:
        # The daemon dies after the wait has seen its port open and before the
        # /status that asks it again. A daemon started then would answer, and
        # the wait would say that only its time ran out. The first error stays.
        refused = (
            "raise",
            0.0,
            "daemon_transport_failure",
            "pre_request",
            0,
            ConnectionRefusedError("connection refused"),
        )
        unauthorized = ("respond", 1.0, 401, {"error": "unauthorized"})
        first_errors = (
            # /enqueue had 1.5 s and got no answer.
            (_DAEMON_RESPONSE_AMBIGUOUS, None),
            # The check's own /status failed and left /enqueue too little.
            ("stale_client_credential_refresh_failed", unauthorized),
        )
        for expected, precheck in first_errors:
            for auto_spawn in (False, True):
                for condition in _CONDITIONS:
                    with self.subTest(
                        expected=expected, auto_spawn=auto_spawn, condition=condition
                    ):
                        daemon = self._new_daemon(condition)
                        daemon.costs["/enqueue"] = (
                            lambda now: 60.0 if now >= 2.5 else 0.0
                        )
                        port_seen_open = []

                        def listener_pid(port, seen=port_seen_open):
                            seen.append(port)
                            return 4321

                        def hook(
                            daemon, path, now, _left, seen=port_seen_open, first=precheck
                        ):
                            if seen:
                                return None if daemon.spawned else refused
                            return first if path == "/status" and now >= 2.5 else None

                        daemon.listener_pid = listener_pid
                        daemon.hook = hook
                        outcome, _, _, spawn_calls = await self._execute(
                            daemon,
                            condition=condition,
                            timeout_s=4.0,
                            poll_interval_s=2.5,
                            on_timeout="return",
                            auto_spawn=auto_spawn,
                        )
                        self._assert_exact_error(outcome, expected)
                        self.assertEqual(spawn_calls, [])
                        self.assertEqual(len(port_seen_open), 1)

    async def test_late_owner_or_version_refusal_keeps_its_error(self) -> None:
        # The last /enqueue answers lease_required (423) or version_blocked
        # (409) only after the deadline passed. The error does not change.
        cases = (
            (423, {"error": "lease_required"}, _LEASE_REQUIRED),
            (409, {"error": "version_blocked"}, _VERSION_BLOCKED),
        )
        for code_status, payload, expected in cases:
            for condition in ("players_at_least", "entity_state"):
                with self.subTest(code=payload["error"], condition=condition):
                    daemon = self._new_daemon(condition)

                    def hook(
                        daemon,
                        path,
                        now,
                        left,
                        code_status=code_status,
                        payload=payload,
                    ):
                        del daemon
                        if path == "/enqueue" and now >= 1.0:
                            return (
                                "respond",
                                left + 0.01,
                                code_status,
                                payload,
                            )
                        return None

                    daemon.hook = hook
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=1.01,
                        poll_interval_s=0.5,
                    )
                    self._assert_exact_error(outcome, expected)
                    self.assertGreater(clock.now, 1.01)

    async def test_long_wait_first_probe_budget_stays_ambiguous(self) -> None:
        # A 60 s wait whose first probe spends its own 15 s unanswered (hung
        # daemon, or an alive daemon whose /enqueue takes 20 s): 45 s remain,
        # so it is still daemon_response_ambiguous, not a timeout.
        for variant in ("hung", "slow_enqueue"):
            for condition in ("players_at_least", "entity_state"):
                with self.subTest(variant=variant, condition=condition):
                    daemon = self._new_daemon(condition)
                    if variant == "hung":
                        daemon.state_at = lambda now: "hung"
                    else:
                        daemon.costs["/enqueue"] = lambda now: 20.0
                    outcome, clock, _, _ = await self._execute(
                        daemon,
                        condition=condition,
                        timeout_s=60.0,
                        poll_interval_s=0.5,
                    )
                    self._assert_exact_error(
                        outcome, _DAEMON_RESPONSE_AMBIGUOUS
                    )
                    self.assertEqual(clock.now, 15.0)

    async def _direct_bridge_error(
        self, daemon: _FakeDaemon, *, timeout_s: float
    ) -> str:
        clock = daemon.clock
        runtime = self._shared_runtime(clock)

        def sync_sleep(delay: float) -> None:
            clock.sleeps.append(delay)
            clock.now += delay

        runtime._time_fn = clock
        runtime._sleep_fn = sync_sleep
        runtime._auto_spawn_daemon = False
        runtime._spawn_attempted_at = None
        runtime._spawn_fn = lambda: None
        runtime._credential_provider._request_fn = daemon.request
        with (
            patch("dayz_mcp.server.time.monotonic", clock),
            patch("dayz_mcp.server.asyncio.sleep", clock.sleep),
            patch("dayz_mcp.server.asyncio.to_thread", _inline_to_thread),
        ):
            try:
                await runtime.call_bridge(
                    "query_all_players", {}, "server", timeout_s
                )
            except server.ToolError as exc:
                return str(exc)
        self.fail("call_bridge did not raise")

    async def test_direct_call_bridge_keeps_its_error_texts(self) -> None:
        # Outside wait_for, _call's errors are unchanged and exact.
        cases = (
            ("no time left", 1.0, {"status_cost": 60.0}, "alive", "daemon_unavailable"),
            (
                "sent with no answer",
                1.0,
                {"enqueue_cost": 60.0},
                "alive",
                _DAEMON_RESPONSE_AMBIGUOUS,
            ),
            ("dead daemon", 3.0, {}, "dead", _AUTOSPAWN_DISABLED),
        )
        for label, timeout_s, costs, state, expected in cases:
            with self.subTest(case=label):
                clock = _ExactWaitClock()
                daemon = _FakeDaemon(clock)
                if "status_cost" in costs:
                    daemon.costs["/status"] = lambda now: costs["status_cost"]
                if "enqueue_cost" in costs:
                    daemon.costs["/enqueue"] = lambda now: costs["enqueue_cost"]
                daemon.state_at = lambda now, state=state: state
                text = await self._direct_bridge_error(
                    daemon, timeout_s=timeout_s
                )
                self.assertEqual(text, expected)


if __name__ == "__main__":
    unittest.main()
