from __future__ import annotations

import asyncio
import io
import json
import sys
import threading
import time
import unittest
import urllib.error
import tempfile
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

# Make tools/ importable whether run via discover or by module name.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import control_client, core, dayz_test_tool, host_config, server
from dayz_mcp.accredited_daemon_transport import AccreditedTransportError
from dayz_mcp.instance_context import python_command
from dayz_mcp.server import ServerConfig
from tests.daemon_helpers import (
    DaemonHttpServer,
    _attach_control_transport as _shared_attach_control_transport,
    _attach_fixture_transport as _shared_attach_fixture_transport,
    _config,
    _http,
)
from tests.test_daemon import _free_port
from tests.client_helpers import _VALID_PEER_VERSION, _fixture_client_runtime
from tests.lifecycle_helpers import stamp_launcher
from tests.mcp_helpers import _content_json
from tests.wait_for_helpers import _FakeRuntime
from tests.fence_helpers import INST_CLIENT, INST_SERVER, poll_census_query
from tests._tiers import slow_test


class GamePeer:
    """A fake DayZ poller: GET /poll on the daemon, respond via POST /result.
    Mirrors the real bridge's int-ok wire type so the ok-handling path is real."""

    def __init__(self, base: str, key: str, peer: str, version: str | None = None, responder=None) -> None:
        self.base = base
        self.key = key
        self.peer = peer
        self.version = version
        self.responder = responder or self._default
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _default(self, command: dict) -> dict:
        result = {"id": command["id"], "ok": 1, "cmd": command["cmd"], "args": command.get("args", {})}
        if command["cmd"] == "query_player_state":
            result["state"] = {"pos": [1.0, 2.0, 3.0]}
        return result

    def _run(self) -> None:
        while not self._stop.is_set():
            query = {"peer": self.peer}
            query["inst"] = INST_SERVER if self.peer == "server" else INST_CLIENT
            query.update(poll_census_query(self.peer))
            if self.version is not None:
                query["ver"] = self.version
            try:
                _status, body = _http(self.base, "GET", "/poll", self.key, query=query)
                for command in body.get("commands", []):
                    _http(
                        self.base,
                        "POST",
                        "/result",
                        self.key,
                        payload=self.responder(command),
                        query={"inst": query["inst"]},
                    )
            except Exception:
                pass
            time.sleep(0.02)


class ClientModeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.servers: list[DaemonHttpServer] = []
        self.peers: list[GamePeer] = []

    def tearDown(self) -> None:
        for peer in self.peers:
            peer.shutdown()
        for srv in self.servers:
            srv.stop()

    def _daemon(self, port: int = 0, *, adopt_fixture: bool = True, **kw) -> DaemonHttpServer:
        srv = DaemonHttpServer(
            _config(key="ckey", **kw), port=port, adopt_fixture=adopt_fixture
        )
        srv.start()
        self.servers.append(srv)
        return srv

    def _adopt_run(
        self,
        srv: DaemonHttpServer,
        runtime: server.ClientRuntime,
        lease_token: str,
        run_id: str = "test-run",
    ) -> dict:
        stamp_launcher(srv.state.lifecycle, run_id, runtime.identity)
        result = srv.state.lifecycle.adopt_run(
            runtime.identity, lease_token, run_id
        )
        self.assertEqual(result.get("ok"), True, result)
        self.assertIs(result.get("dispatchable"), True, result)
        return result

    def _peer(self, srv: DaemonHttpServer, peer: str, version: str | None = None) -> GamePeer:
        game = GamePeer(srv.base, srv.key, peer, version=version)
        game.start()
        self.peers.append(game)
        return game

    def _client(self, srv: DaemonHttpServer, **kw) -> server.ClientRuntime:
        config = ServerConfig(mode="client", key=srv.key, port=srv.port, log_sink=lambda _m: None, **kw)
        runtime = _fixture_client_runtime(config)
        self._attach_fixture_transport(runtime, srv)
        return runtime

    async def _wait_bridge_ready(
        self, runtime: server.ClientRuntime, timeout_s: float = 1.0
    ) -> None:
        deadline = time.monotonic() + timeout_s
        last: dict = {}
        while time.monotonic() < deadline:
            last = await runtime.bridge_status_payload()
            if server.compute_bridge_ready(last)["ready"]:
                return
            await asyncio.sleep(0.02)
        self.fail(f"bridge did not become ready: {last.get('ready')}")

    async def _wait_ready_reason(
        self, runtime: server.ClientRuntime, reason: str, timeout_s: float = 5.0
    ) -> None:
        # Both peers have to be bound and polling before the verdict settles:
        # until then it reads binding_not_ready, whatever the versions say
        # (fb-20260927-154818-fd01, seen on a loaded CI runner).
        deadline = time.monotonic() + timeout_s
        verdict: dict = {}
        while time.monotonic() < deadline:
            verdict = server.compute_bridge_ready(await runtime.bridge_status_payload())
            if verdict["reason"] == reason:
                return
            await asyncio.sleep(0.02)
        self.fail(f"bridge ready.reason never became {reason!r}: last {verdict}")

    @staticmethod
    def _attach_fixture_transport(
        runtime: server.ClientRuntime, srv: DaemonHttpServer
    ) -> None:
        _shared_attach_fixture_transport(runtime, srv)

    @staticmethod
    def _attach_control_transport(runtime: server.ClientRuntime, request) -> None:
        _shared_attach_control_transport(runtime, request)

    @staticmethod
    def _attach_scripted_transports(runtime: server.ClientRuntime, request) -> None:
        runtime._request_once = request
        _shared_attach_control_transport(runtime, request)

    def _standalone_client(self) -> server.ClientRuntime:
        return _fixture_client_runtime(
            ServerConfig(
                mode="client", key="k", port=12345, client_platform="codex",
                log_sink=lambda _m: None,
            )
        )

    @slow_test
    async def test_client_call_bridge_round_trip(self) -> None:
        srv = self._daemon()
        self._peer(srv, "server", _VALID_PEER_VERSION)
        self._peer(srv, "client", _VALID_PEER_VERSION)
        runtime = self._client(srv)
        await self._wait_bridge_ready(runtime)
        result = await runtime.call_bridge("query_player_state", {}, "server", 2.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"]["pos"], [1.0, 2.0, 3.0])

    @slow_test
    async def test_client_acquire_stores_token_and_mutation_transports_it(self) -> None:
        srv = self._daemon(adopt_fixture=False)
        self._peer(srv, "server")
        runtime = self._client(srv, client_platform="codex")

        acquired = await runtime.session_acquire("spawn fixture")

        self.assertEqual(acquired["status"], "active")
        self.assertEqual(runtime.active_lease_token, acquired["lease_token"])
        own_identity = json.loads(acquired["client_identity_json"])
        self.assertEqual(own_identity["session_id"], runtime.identity.session_id)
        self.assertEqual(own_identity["pid"], runtime.identity.pid)
        self._adopt_run(srv, runtime, acquired["lease_token"])
        result = await runtime.call_bridge(
            "world_spawn",
            {"type": "X", "pos": [1, 2, 3], "flags": 0, "rotation": 0},
            "server",
            2.0,
        )
        self.assertTrue(result["ok"])

    @slow_test
    async def test_wait_stores_granted_token_and_release_clears_local_state(self) -> None:
        srv = self._daemon(adopt_fixture=False)
        owner = self._client(srv, client_platform="codex")
        waiter = self._client(srv, client_platform="claude")
        owner_acquired = await owner.session_acquire("owner")
        queued = await waiter.session_acquire("waiter")
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(waiter.active_ticket, queued["ticket"])

        await owner.session_release(owner_acquired["lease_token"])
        # HTTP 200 can return while handoff_pending is still set. session_wait
        # with timeout 0 polls once.
        coordinator = srv.state.coordination
        with coordinator._condition:
            self.assertTrue(
                coordinator._condition.wait_for(
                    lambda: not coordinator._handoff_pending, timeout=1.0
                )
            )
        granted = await waiter.session_wait(queued["ticket"], 0.0)

        self.assertEqual(granted["status"], "active")
        self.assertEqual(waiter.active_lease_token, granted["lease_token"])
        self.assertIsNone(waiter.active_ticket)
        await waiter.session_release(granted["lease_token"])
        await asyncio.sleep(0.1)
        self.assertIsNone(waiter.active_lease_token)
        self.assertIsNone(waiter.active_ticket)

    def test_two_client_runtimes_have_distinct_stable_session_ids(self) -> None:
        srv = self._daemon()
        first = self._client(srv, client_platform="codex")
        second = self._client(srv, client_platform="codex")

        self.assertNotEqual(first.identity.session_id, second.identity.session_id)

    def test_task_label_uses_environment_fallback_and_is_capped_at_120(self) -> None:
        srv = self._daemon()
        with patch.dict("os.environ", {"DAYZ_MCP_TASK_LABEL": "e" * 140}):
            from_environment = self._client(srv, client_platform="codex")
        explicit = self._client(
            srv, client_platform="claude", task_label="x" * 140
        )

        self.assertEqual(from_environment.identity.task_label, "e" * 120)
        self.assertEqual(explicit.identity.task_label, "x" * 120)

    async def test_call_bridge_always_transports_identity_and_operation_timeout(self) -> None:
        config = ServerConfig(
            mode="client", key="k", port=12345, client_platform="codex",
            log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        calls: list[dict] = []

        def request_once(method, path, payload=None, query=None, timeout=5.0):
            calls.append({"method": method, "path": path, "payload": payload})
            if path == "/enqueue":
                return 200, {"id": 7}
            return 200, {"status": "done", "result": {"id": 7, "ok": 1}}

        runtime._request_once = request_once
        await runtime.call_bridge("query_player_state", {}, "server", 1.25)

        enqueue = next(call["payload"] for call in calls if call["path"] == "/enqueue")
        self.assertEqual(enqueue["identity"], runtime.identity.to_payload())
        self.assertEqual(enqueue["operation_timeout_s"], 1.25)
        self.assertNotIn("lease_token", enqueue)

    async def test_daemon_unreachable_never_switches_to_embedded(self) -> None:
        config = ServerConfig(
            mode="client", key="k", port=12345, client_platform="codex",
            log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        runtime._request_once = lambda *_a, **_k: (_ for _ in ()).throw(
            urllib.error.URLError("offline")
        )
        runtime._ensure_daemon = lambda *args: False

        with self.assertRaises(Exception) as err:
            await runtime.call_bridge("query_player_state", {}, "server", 0.1)

        self.assertIn("daemon_unavailable", str(err.exception))
        self.assertEqual(runtime.config.mode, "client")
        self.assertFalse(hasattr(runtime, "loopback"))

    async def test_no_daemon_autospawn_fails_without_calling_spawn(self) -> None:
        spawn_calls: list[bool] = []
        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client",
                key="k",
                port=12345,
                auto_spawn_daemon=False,
                log_sink=lambda _m: None,
            ),
            spawn_fn=lambda: spawn_calls.append(True),
            probe_fn=lambda *_a, **_k: False,
        )
        runtime._request_once = lambda *_a, **_k: (_ for _ in ()).throw(
            urllib.error.URLError("offline")
        )

        started = time.monotonic()
        with self.assertRaises(Exception) as err:
            await runtime.call_bridge("query_player_state", {}, "server", 0.1)

        self.assertIn("daemon_unavailable", str(err.exception))
        self.assertEqual(spawn_calls, [])
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_session_http_error_never_echoes_unredacted_payload(self) -> None:
        runtime = self._standalone_client()
        runtime.active_lease_token = "active-token-shaped-test-value"
        unsafe_payloads = (
            {"error": {"lease_token": "sensitive-test-value"}},
            {"error": ["sensitive-test-value"]},
            {"error": "active-token-shaped-test-value"},
            {"error": "arbitrary_remote_text"},
        )

        for payload in unsafe_payloads:
            with self.subTest(payload=payload):
                self._attach_control_transport(
                    runtime,
                    lambda *_a, _payload=payload, **_k: (
                        500, _payload
                    ),
                )
                with self.assertRaises(Exception) as err:
                    await runtime.session_status()
                self.assertIn("remote_error", str(err.exception))
                self.assertNotIn("sensitive-test-value", str(err.exception))
                self.assertNotIn("active-token-shaped-test-value", str(err.exception))

                enqueue_error = runtime._enqueue_error(payload)
                self.assertEqual(enqueue_error, "remote_error")
                self.assertNotIn("sensitive-test-value", enqueue_error)
                self.assertNotIn("active-token-shaped-test-value", enqueue_error)

        self.assertEqual(
            runtime._enqueue_error({"error": "lease_required"}),
            server.LEASE_REQUIRED_RECIPE,
        )
        self.assertIn("session_acquire_wait", runtime._enqueue_error({"error": "lease_required"}))
        self.assertEqual(
            runtime._enqueue_error(
                {"error": "version_blocked", "state": "active-token-shaped-test-value"}
            ),
            "version_blocked",
        )

    async def test_ticket_errors_clear_only_the_matching_local_ticket(self) -> None:
        for error in ("ticket_expired", "ticket_invalid"):
            with self.subTest(error=error, matching=True):
                runtime = self._standalone_client()
                runtime.active_ticket = "old-ticket"
                runtime.active_operation_id = "operation-old"
                runtime._control.state = "QUEUED"
                self._attach_control_transport(
                    runtime,
                    lambda *_a, _error=error, **_k: (
                        410 if _error == "ticket_expired" else 403,
                        {"error": _error},
                    ),
                )
                with self.assertRaises(Exception) as err:
                    await runtime.session_wait("old-ticket", 0.0)
                self.assertIn(error, str(err.exception))
                self.assertIsNone(runtime.active_ticket)
                self.assertIsNone(runtime.active_operation_id)
                self.assertEqual(runtime._control.state, "CLOSED")

            with self.subTest(error=error, matching=False):
                runtime = self._standalone_client()
                runtime.active_ticket = "new-ticket"
                runtime.active_operation_id = "operation-new"
                runtime._control.state = "QUEUED"
                self._attach_control_transport(
                    runtime,
                    lambda *_a, _error=error, **_k: (
                        410 if _error == "ticket_expired" else 403,
                        {"error": _error},
                    ),
                )
                with self.assertRaises(Exception):
                    await runtime.session_wait("old-ticket", 0.0)
                self.assertEqual(runtime.active_ticket, "new-ticket")

    async def test_lease_errors_clear_only_matching_token_for_session_and_enqueue(self) -> None:
        for method_name in ("session_heartbeat", "session_release"):
            for error in ("lease_expired", "lease_invalid"):
                with self.subTest(method=method_name, error=error, matching=True):
                    runtime = self._standalone_client()
                    runtime.active_lease_token = "old-token"
                    runtime.active_ticket = "ticket-stays"
                    self._attach_control_transport(
                        runtime,
                        lambda *_a, _error=error, **_k: (
                            410 if _error == "lease_expired" else 403,
                            {"error": _error},
                        ),
                    )
                    with self.assertRaises(Exception) as err:
                        await getattr(runtime, method_name)("old-token")
                    # Silent TTL: session_release of a token this client still
                    # held, answered lease_invalid, is expiry (fb-20260917-100554-d0e0).
                    expected = (
                        "lease_expired"
                        if method_name == "session_release" and error == "lease_invalid"
                        else error
                    )
                    self.assertIn(expected, str(err.exception))
                    self.assertIsNone(runtime.active_lease_token)
                    self.assertEqual(runtime.active_ticket, "ticket-stays")

                with self.subTest(method=method_name, error=error, matching=False):
                    runtime = self._standalone_client()
                    runtime.active_lease_token = "new-token"
                    self._attach_control_transport(
                        runtime,
                        lambda *_a, _error=error, **_k: (
                            410 if _error == "lease_expired" else 403,
                            {"error": _error},
                        ),
                    )
                    with self.assertRaises(Exception):
                        await getattr(runtime, method_name)("old-token")
                    self.assertEqual(runtime.active_lease_token, "new-token")

        for error in ("lease_expired", "lease_invalid"):
            with self.subTest(endpoint="enqueue", error=error):
                runtime = self._standalone_client()
                runtime.active_lease_token = "old-token"
                runtime.active_ticket = "ticket-stays"
                runtime._request_once = lambda *_a, _error=error, **_k: (
                    410 if _error == "lease_expired" else 403,
                    {"error": _error},
                )
                with self.assertRaises(Exception) as err:
                    await runtime.call_bridge("world_spawn", {}, "server", 1.0)
                self.assertIn(error, str(err.exception))
                self.assertIsNone(runtime.active_lease_token)
                self.assertEqual(runtime.active_ticket, "ticket-stays")

    @slow_test
    async def test_release_serializes_acquire_and_new_token_reaches_bridge(self) -> None:
        runtime = self._standalone_client()
        release_started = threading.Event()
        release_can_finish = threading.Event()
        acquire_started = threading.Event()
        acquire_tokens = iter(("old-token", "new-token"))
        sent_tokens: list[str] = []

        def request_once(_method, path, payload=None, *_args, **_kwargs):
            if path == "/session/acquire":
                token = next(acquire_tokens)
                if token == "new-token":
                    acquire_started.set()
                return 200, {"status": "active", "lease_token": token}
            if path == "/session/release":
                release_started.set()
                release_can_finish.wait(2.0)
                return 200, {"released": True}
            if path == "/enqueue":
                sent_tokens.append(payload["lease_token"])
                return 200, {"id": 17}
            if path == "/await":
                return 200, {"status": "done", "result": {"ok": 1}}
            raise AssertionError(path)

        self._attach_scripted_transports(runtime, request_once)
        await runtime.session_acquire("old")
        old_release = asyncio.create_task(runtime.session_release("old-token"))
        self.assertTrue(await asyncio.to_thread(release_started.wait, 1.0))
        new_acquire = asyncio.create_task(runtime.session_acquire("new"))
        acquire_started_while_release_blocked = await asyncio.to_thread(
            acquire_started.wait, 0.2
        )
        release_can_finish.set()
        _release_result, acquire_result = await asyncio.gather(
            old_release, new_acquire
        )

        self.assertFalse(acquire_started_while_release_blocked)
        self.assertEqual(acquire_result["lease_token"], runtime.active_lease_token)
        self.assertEqual(runtime.active_lease_token, "new-token")
        self.assertIsNone(runtime.active_ticket)
        await runtime.call_bridge("query_player_state", {}, "server", 1.0)
        self.assertEqual(sent_tokens, ["new-token"])

    @slow_test
    async def test_acquire_serializes_release_and_success_matches_local_state(self) -> None:
        runtime = self._standalone_client()
        acquire_started = threading.Event()
        acquire_can_finish = threading.Event()
        release_started = threading.Event()
        release_can_finish = threading.Event()

        def acquire_request(_method, path, *_args, **_kwargs):
            if path == "/session/acquire":
                acquire_started.set()
                acquire_can_finish.wait(2.0)
                return 200, {"status": "active", "lease_token": "new-token"}
            if path == "/session/release":
                release_started.set()
                release_can_finish.wait(2.0)
                return 200, {"released": True}
            raise AssertionError(path)

        self._attach_control_transport(runtime, acquire_request)
        acquire = asyncio.create_task(runtime.session_acquire("new"))
        self.assertTrue(await asyncio.to_thread(acquire_started.wait, 1.0))
        release = asyncio.create_task(runtime.session_release("new-token"))
        release_started_while_acquire_blocked = await asyncio.to_thread(
            release_started.wait, 0.2
        )
        acquire_can_finish.set()
        acquire_result = await acquire
        self.assertTrue(await asyncio.to_thread(release_started.wait, 1.0))
        success_matches_local_state = (
            acquire_result["lease_token"] == runtime.active_lease_token
        )
        release_can_finish.set()
        await release

        self.assertFalse(release_started_while_acquire_blocked)
        self.assertTrue(success_matches_local_state)
        self.assertIsNone(runtime.active_lease_token)
        self.assertIsNone(runtime.active_ticket)

    @slow_test
    async def test_wait_serializes_release_and_success_matches_local_state(self) -> None:
        runtime = self._standalone_client()
        wait_started = threading.Event()
        wait_can_finish = threading.Event()
        release_started = threading.Event()
        release_can_finish = threading.Event()

        def wait_request(_method, path, *_args, **_kwargs):
            if path == "/session/acquire":
                return 202, {"status": "queued", "ticket": "old-ticket"}
            if path == "/session/wait":
                wait_started.set()
                wait_can_finish.wait(2.0)
                return 200, {"status": "active", "lease_token": "wait-token"}
            if path == "/session/release":
                release_started.set()
                release_can_finish.wait(2.0)
                return 200, {"released": True}
            raise AssertionError(path)

        self._attach_control_transport(runtime, wait_request)
        await runtime.session_acquire("queued")
        wait = asyncio.create_task(runtime.session_wait("old-ticket", 0.0))
        self.assertTrue(await asyncio.to_thread(wait_started.wait, 1.0))
        release = asyncio.create_task(runtime.session_release("wait-token"))
        release_started_while_wait_blocked = await asyncio.to_thread(
            release_started.wait, 0.2
        )
        wait_can_finish.set()
        wait_result = await wait
        self.assertTrue(await asyncio.to_thread(release_started.wait, 1.0))
        success_matches_local_state = (
            wait_result["lease_token"] == runtime.active_lease_token
        )
        release_can_finish.set()
        await release

        self.assertFalse(release_started_while_wait_blocked)
        self.assertTrue(success_matches_local_state)
        self.assertIsNone(runtime.active_lease_token)
        self.assertIsNone(runtime.active_ticket)

    @slow_test
    async def test_heartbeat_serializes_acquire(self) -> None:
        runtime = self._standalone_client()
        heartbeat_started = threading.Event()
        heartbeat_can_finish = threading.Event()
        acquire_started = threading.Event()
        acquire_calls = 0

        def request_once(_method, path, *_args, **_kwargs):
            nonlocal acquire_calls
            if path == "/session/acquire":
                acquire_calls += 1
                if acquire_calls == 2:
                    acquire_started.set()
                return 200, {"status": "active", "lease_token": "old-token"}
            if path == "/session/heartbeat":
                heartbeat_started.set()
                heartbeat_can_finish.wait(2.0)
                return 200, {"ok": True}
            if path == "/session/status":
                return 200, {
                    "self": {
                        "state": "active",
                        "lease_id": "old-lease-id",
                        "position": 0,
                    }
                }
            raise AssertionError(path)

        self._attach_control_transport(runtime, request_once)
        await runtime.session_acquire("old")
        heartbeat = asyncio.create_task(runtime.session_heartbeat("old-token"))
        self.assertTrue(await asyncio.to_thread(heartbeat_started.wait, 1.0))
        acquire = asyncio.create_task(runtime.session_acquire("new"))
        acquire_started_while_heartbeat_blocked = await asyncio.to_thread(
            acquire_started.wait, 0.2
        )
        heartbeat_can_finish.set()
        _heartbeat_result, acquire_result = await asyncio.gather(heartbeat, acquire)

        self.assertFalse(acquire_started_while_heartbeat_blocked)
        self.assertEqual(acquire_result["lease_token"], runtime.active_lease_token)
        self.assertEqual(runtime.active_lease_token, "old-token")

    async def test_old_enqueue_error_cannot_clear_new_acquire(self) -> None:
        runtime = self._standalone_client()
        enqueue_started = threading.Event()
        enqueue_can_finish = threading.Event()
        acquire_tokens = iter(("old-token", "new-token"))
        sent_tokens: list[str] = []

        def request_once(_method, path, payload=None, *_args, **_kwargs):
            if path == "/session/acquire":
                return 200, {"status": "active", "lease_token": next(acquire_tokens)}
            if path == "/session/release":
                return 200, {"released": True}
            if path == "/enqueue":
                sent_tokens.append(payload["lease_token"])
                enqueue_started.set()
                enqueue_can_finish.wait(2.0)
                return 403, {"error": "lease_invalid"}
            raise AssertionError(path)

        self._attach_scripted_transports(runtime, request_once)
        await runtime.session_acquire("old")
        old_enqueue = asyncio.create_task(
            runtime.call_bridge("world_spawn", {}, "server", 1.0)
        )
        self.assertTrue(await asyncio.to_thread(enqueue_started.wait, 1.0))
        await runtime.session_release("old-token")
        await runtime.session_acquire("new")
        enqueue_can_finish.set()
        with self.assertRaises(Exception) as err:
            await old_enqueue
        self.assertIn("lease_invalid", str(err.exception))
        self.assertEqual(sent_tokens, ["old-token"])
        self.assertEqual(runtime.active_lease_token, "new-token")

    @slow_test
    async def test_two_clients_one_daemon_both_get_results(self) -> None:
        # F1: multiple sessions driving one game (offline proxy form).
        srv = self._daemon()
        self._peer(srv, "server", _VALID_PEER_VERSION)
        self._peer(srv, "client", _VALID_PEER_VERSION)
        client_a = self._client(srv)
        client_b = self._client(srv)
        await self._wait_bridge_ready(client_a)
        result_a, result_b = await asyncio.gather(
            client_a.call_bridge("query_player_state", {}, "server", 2.0),
            client_b.call_bridge("query_player_state", {}, "server", 2.0),
        )
        self.assertTrue(result_a["ok"])
        self.assertTrue(result_b["ok"])

    @slow_test
    async def test_version_blocked_world_read_surfaces_not_ready(self) -> None:
        srv = self._daemon(require_version=True)
        self._peer(srv, "server")  # polls with no version → legacy_blocked
        self._peer(srv, "client", _VALID_PEER_VERSION)
        runtime = self._client(srv)
        await self._wait_ready_reason(runtime, "version_mismatch")
        result = await runtime.call_bridge("query_player_state", {}, "server", 1.0)
        self.assertEqual(result["code"], "not_ready")
        self.assertEqual(result["reason"], "version_mismatch")

    @slow_test
    async def test_bridge_status_is_proxied(self) -> None:
        srv = self._daemon()
        self._peer(srv, "server")
        runtime = self._client(srv)
        status = await runtime.bridge_status_payload()
        self.assertIn("server_peer", status)
        self.assertEqual(status["server_version"], core.EXPECTED_BRIDGE_VERSION)

    @slow_test
    async def test_business_error_is_tool_error(self) -> None:
        srv = self._daemon()
        peer = GamePeer(srv.base, srv.key, "server",
                        version=_VALID_PEER_VERSION,
                        responder=lambda command: {"id": command["id"], "ok": 0, "error": "no_players"})
        peer.start()
        self.peers.append(peer)
        self._peer(srv, "client", _VALID_PEER_VERSION)
        runtime = self._client(srv)
        await self._wait_bridge_ready(runtime)
        with self.assertRaises(Exception) as err:
            await runtime.call_bridge("query_player_state", {}, "server", 1.5)
        self.assertEqual(type(err.exception).__name__, "ToolError")
        self.assertIn("no_players", str(err.exception))

    @slow_test
    async def test_world_read_fail_fast_includes_liveness_reason(self) -> None:
        # A trustworthy readiness snapshot now avoids both enqueue and timeout.
        srv = self._daemon()  # no game peer → command never resolves
        runtime = self._client(srv)
        started = time.monotonic()
        result = await runtime.call_bridge("query_player_state", {}, "server", 30.0)
        self.assertLess(time.monotonic() - started, 15.0)
        self.assertEqual(result["code"], "not_ready")
        self.assertEqual(result["reason"], "binding_not_ready")

    @slow_test
    async def test_timeout_degrades_when_peer_status_is_unavailable(self) -> None:
        # Negative control: inject a bridge_status_payload failure. The happy
        # path alone would stay green even if the degradation path were broken.
        srv = self._daemon()
        runtime = self._client(srv)
        with patch.object(
            runtime,
            "bridge_status_payload",
            new=AsyncMock(side_effect=RuntimeError("status down")),
        ):
            with self.assertRaises(Exception) as err:
                await runtime.call_bridge("query_player_state", {}, "server", 0.4)
        message = str(err.exception)
        self.assertIn("timeout waiting for", message)
        self.assertIn("server peer status unavailable", message)
        self.assertNotIn("queue_depth", message)

    @slow_test
    async def test_malformed_status_never_replaces_the_timeout_error(self) -> None:
        # The guard covered only the fetch, so a /status
        # answering 200 with an odd shape raised INSIDE the timeout handler and
        # substituted the timeout ToolError with an unrelated AttributeError or
        # TypeError. The invariant: the caller always learns it timed out.
        # The transport is scripted so the 0.3 s budget is spent waiting for
        # the answer, not reaching the daemon over HTTP: a loaded CPU could
        # otherwise spend it on the hop and answer daemon_unavailable.
        srv = self._daemon()
        runtime = self._client(srv)

        def scripted(method, path, payload=None, query=None, timeout=5.0):
            if path == "/enqueue":
                return 200, {"id": 7}
            return 200, {"status": "pending"}

        runtime._request_once = scripted
        for malformed in (
            {"server_peer": None},                        # .get on None
            {"server_peer": {"last_poll_age_s": "n/a"}},  # format str as float
            {},                                           # key absent entirely
            {"server_peer": []},                          # wrong container type
        ):
            with self.subTest(malformed=malformed):
                with patch.object(
                    runtime,
                    "bridge_status_payload",
                    new=AsyncMock(return_value=malformed),
                ):
                    with self.assertRaises(Exception) as err:
                        await runtime.call_bridge(
                            "query_player_state", {}, "server", 0.3
                        )
                self.assertEqual(type(err.exception).__name__, "ToolError")
                self.assertIn("timeout waiting for", str(err.exception))

    @slow_test
    async def test_build_app_client_mode_routes_tools_through_daemon(self) -> None:
        # Exercises the FastMCP wiring (build_app branch + bridge_status tool using
        # the async accessor), not just ClientRuntime in isolation.
        srv = self._daemon()
        self._peer(srv, "server", _VALID_PEER_VERSION)
        self._peer(srv, "client", _VALID_PEER_VERSION)
        config = ServerConfig(mode="client", key=srv.key, port=srv.port, log_sink=lambda _m: None)
        runtime = _fixture_client_runtime(config)
        self.assertIsInstance(runtime, server.ClientRuntime)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, built_runtime = server.build_app(config)
        self.assertIs(built_runtime, runtime)
        self._attach_fixture_transport(runtime, srv)
        await self._wait_bridge_ready(runtime)
        result = _content_json(await app.call_tool("query_player_state", {"timeout_s": 2.0}))
        self.assertTrue(result["ok"])
        status = _content_json(await app.call_tool("bridge_status", {}))
        self.assertIn("server_peer", status)
        self.assertEqual(status["server_version"], core.EXPECTED_BRIDGE_VERSION)

    @slow_test
    async def test_client_mode_session_tool_enables_existing_mutation(self) -> None:
        srv = self._daemon(adopt_fixture=False)
        self._peer(srv, "server")
        config = ServerConfig(
            mode="client", key=srv.key, port=srv.port,
            client_platform="codex", log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, built_runtime = server.build_app(config)
        self.assertIs(built_runtime, runtime)
        self._attach_fixture_transport(runtime, srv)

        with self.assertRaises(Exception) as denied:
            await app.call_tool(
                "world_spawn",
                {"type": "X", "pos": [1, 2, 3], "timeout_s": 2.0},
            )
        self.assertIn("lease_required", str(denied.exception))

        acquired = _content_json(
            await app.call_tool(
                "session_ticket", {"op": "open", "purpose": "spawn fixture"}
            )
        )
        self._adopt_run(srv, runtime, acquired["lease_token"])
        heartbeat = _content_json(
            await app.call_tool(
                "session_heartbeat", {"lease_token": acquired["lease_token"]}
            )
        )
        self.assertEqual(heartbeat["status"], "active")
        spawned = _content_json(
            await app.call_tool(
                "world_spawn",
                {"type": "X", "pos": [1, 2, 3], "timeout_s": 2.0},
            )
        )
        self.assertTrue(spawned["ok"])
        released = _content_json(
            await app.call_tool(
                "session_release", {"lease_token": acquired["lease_token"]}
            )
        )
        self.assertTrue(released["released"])

    @slow_test
    async def test_pure_read_of_all_players_needs_no_lease_while_mutations_do(self) -> None:
        # The observable is the MCP contract, not the HTTP layer. With no
        # lease held, query_all_players completes; the mutating verbs below are
        # the negative control -- without them a fully broken gate still passes.
        srv = self._daemon(live_profile=False)
        # The fixture bypasses _run_daemon's profile publication
        # (server.py:11443-11449). Confirm non-live so #302 reaches the lease gate.
        status_provider = srv.httpd.status_provider

        def status_with_profile() -> dict:
            return {**status_provider(), "live_profile": srv.state.live_profile}

        srv.httpd.status_provider = status_with_profile
        self._peer(srv, "server", _VALID_PEER_VERSION)
        client_peer = self._peer(srv, "client", _VALID_PEER_VERSION)

        def client_response(command: dict) -> dict:
            result = client_peer._default(command)
            if command["cmd"] == "vehicle_telemetry":
                result["seated"] = 0
            return result

        client_peer.responder = client_response
        config = ServerConfig(
            mode="client", key=srv.key, port=srv.port,
            client_platform="codex", log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, built_runtime = server.build_app(config)
        self.assertIs(built_runtime, runtime)
        self._attach_fixture_transport(runtime, srv)
        self.assertIsNone(runtime.active_lease_token)
        await self._wait_bridge_ready(runtime)
        self.assertIs(runtime._serving_live_profile, False)

        read = _content_json(
            await app.call_tool("query_all_players", {"timeout_s": 2.0})
        )
        self.assertTrue(read["ok"])

        for name, args in (
            ("world_spawn", {"type": "X", "pos": [1, 2, 3], "timeout_s": 2.0}),
            ("object_delete", {"object_id": 1, "timeout_s": 2.0}),
        ):
            with self.assertRaises(Exception) as denied:
                await app.call_tool(name, args)
            self.assertIn("lease_required", str(denied.exception), name)

    @slow_test
    async def test_full_catalog_opt_out_lists_lease_verbs_but_they_still_need_a_lease(
        self,
    ) -> None:
        # --no-progressive-disclosure (#93, e7ef) only changes what tools/list
        # shows: the mutating verb is listed before the lease and still refused.
        srv = self._daemon()
        self._peer(srv, "server", _VALID_PEER_VERSION)
        self._peer(srv, "client", _VALID_PEER_VERSION)
        config = ServerConfig(
            mode="client", key=srv.key, port=srv.port,
            client_platform="claude", progressive_disclosure=False,
            log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _built = server.build_app(config)
        self._attach_fixture_transport(runtime, srv)
        self.assertIsNone(runtime.active_lease_token)
        await self._wait_bridge_ready(runtime)

        self.assertIn("world_spawn", {tool.name for tool in await app.list_tools()})
        with self.assertRaises(Exception) as denied:
            await app.call_tool(
                "world_spawn", {"type": "X", "pos": [1, 2, 3], "timeout_s": 2.0}
            )
        self.assertIn("lease_required", str(denied.exception))

    @slow_test
    async def test_all_players_read_is_not_blocked_by_another_sessions_lease(self) -> None:
        # Second acceptance clause: with ANOTHER session holding
        # the lease, the pure read still completes. Negative control: the foreign
        # lease does not let this session mutate either.
        srv = self._daemon(adopt_fixture=False)
        self._peer(srv, "server", _VALID_PEER_VERSION)
        self._peer(srv, "client", _VALID_PEER_VERSION)
        holder = self._client(srv, client_platform="codex")
        acquired = await holder.session_acquire("hold the lease")
        self.assertEqual(acquired["status"], "active")
        self._adopt_run(srv, holder, acquired["lease_token"])

        config = ServerConfig(
            mode="client", key=srv.key, port=srv.port,
            client_platform="claude", log_sink=lambda _m: None,
        )
        reader = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=reader):
            app, _built = server.build_app(config)
        self._attach_fixture_transport(reader, srv)
        await self._wait_bridge_ready(reader)

        read = _content_json(
            await app.call_tool("query_all_players", {"timeout_s": 2.0})
        )
        self.assertTrue(read["ok"])

        with self.assertRaises(Exception) as denied:
            await app.call_tool(
                "world_spawn", {"type": "X", "pos": [1, 2, 3], "timeout_s": 2.0}
            )
        self.assertIn("lease_required", str(denied.exception))

        await holder.session_release(acquired["lease_token"])

    @slow_test
    async def test_logs_since_streams_only_new_lines_and_needs_no_lease(self) -> None:
        # F2.1 through the MCP contract: the profile comes from the active run,
        # the second call returns only what was appended, and no lease is held.
        srv = self._daemon()
        config = ServerConfig(
            mode="client", key=srv.key, port=srv.port,
            client_platform="codex", log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _built = server.build_app(config)
        self._attach_fixture_transport(runtime, srv)
        self.assertIsNone(runtime.active_lease_token)

        with tempfile.TemporaryDirectory() as directory:
            # Shape it as the worker builds it (dayz_test_worker.py:208-211), or
            # the profiles allowlist refuses it.
            profiles = Path(directory) / "_server" / "profiles"
            profiles.mkdir(parents=True)
            log = profiles / "script_2026-08-07.log"
            log.write_text("boot line\n", encoding="utf-8")
            rpt = profiles / "DayZDiag_x64_2026-08-07.rpt"
            rpt.write_text("engine warning\n", encoding="utf-8")
            lifecycle = AsyncMock(
                return_value={
                    "runs": [
                        {
                            "run_id": "run-a",
                            "mod": "@ExampleMod",
                            "profiles": str(profiles),
                        },
                        {  # deduped
                            "run_id": "run-a",
                            "mod": "@ExampleMod",
                            "profiles": str(profiles),
                        },
                    ]
                }
            )
            with patch.object(
                runtime, "lifecycle_status", new=lifecycle
            ), patch.object(
                dayz_test_tool, "_close_project_policy",
                # The sealed-project admission reads the approved-launcher
                # registry, which this fixture replaces; the recorded anchor is
                # still validated against this dev_root.
                return_value=SimpleNamespace(
                    mod="ExampleMod", dev_root=str(directory)
                ),
            ):
                first = _content_json(await app.call_tool("logs_since", {}))
                # H2: BOTH streams, not just the newest file -- engine errors
                # live in the RPT while the script log is the one being written.
                emitted = {
                    Path(item["path"]).name: item["lines"] for item in first["files"]
                }
                self.assertEqual(emitted[log.name], ["boot line"])
                self.assertEqual(emitted[rpt.name], ["engine warning"])

                # Negative control: nothing appended -> no lines, same marker.
                idle = _content_json(await app.call_tool("logs_since", {}))
                self.assertEqual(idle["files"], [])
                self.assertEqual(idle["marker"], first["marker"])

                with log.open("a", encoding="utf-8") as handle:
                    handle.write("second line\n")
                second = _content_json(await app.call_tool("logs_since", {}))

        self.assertEqual(len(second["files"]), 1)
        self.assertEqual(second["files"][0]["lines"], ["second line"])
        self.assertNotEqual(second["marker"], first["marker"])
        self.assertFalse(second["files"][0]["rotated"])

    @slow_test
    async def test_logs_since_rejects_bad_input_and_reports_no_active_run(self) -> None:
        srv = self._daemon()
        config = ServerConfig(
            mode="client", key=srv.key, port=srv.port,
            client_platform="codex", log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _built = server.build_app(config)
        self._attach_fixture_transport(runtime, srv)

        with patch.object(
            runtime, "lifecycle_status", new=AsyncMock(return_value={"runs": []})
        ):
            with self.assertRaises(Exception) as no_run:
                await app.call_tool("logs_since", {})
            self.assertIn("no_active_run", str(no_run.exception))

            with self.assertRaises(Exception) as bad_marker:
                await app.call_tool("logs_since", {"marker": "{not json"})
            self.assertIn("bad_marker", str(bad_marker.exception))

            for bad in (0, 5000):
                with self.assertRaises(Exception) as bad_max:
                    await app.call_tool("logs_since", {"max_lines": bad})
                self.assertIn("bad_args", str(bad_max.exception))

        # H4: a run whose `profiles` is not a run profile directory is refused
        # fail-closed instead of reading whatever host directory it names.
        with patch.object(
            runtime,
            "lifecycle_status",
            new=AsyncMock(
                return_value={
                    "runs": [{"run_id": "r", "profiles": r"C:\Users\example\Documents"}]
                }
            ),
        ):
            with self.assertRaises(Exception) as refused:
                await app.call_tool("logs_since", {})
            self.assertIn("bad_profiles", str(refused.exception))

    @slow_test
    async def test_connection_refused_triggers_spawn_and_retry(self) -> None:
        # No daemon initially: the first call must spawn one (self-healing) and retry.
        port = _free_port()
        started: dict[str, DaemonHttpServer] = {}

        def spawn() -> int:
            srv = DaemonHttpServer(_config(key="ckey"), port=port, adopt_fixture=True)
            srv.start()
            self.servers.append(srv)
            for peer in ("server", "client"):
                game = GamePeer(
                    srv.base, srv.key, peer, version=_VALID_PEER_VERSION
                )
                game.start()
                self.peers.append(game)
            started["srv"] = srv
            return 4321  # fake pid

        config = ServerConfig(mode="client", key="ckey", port=port, log_sink=lambda _m: None)
        runtime = _fixture_client_runtime(
            config,
            spawn_fn=spawn,
            probe_fn=lambda *_args, **_kwargs: "srv" in started,
            startup_budget_s=1.0,
        )
        runtime._request_once = lambda method, path, payload=None, query=None, timeout=5.0: (
            (_ for _ in ()).throw(
                control_client.transport.AccreditedTransportError(
                    "daemon_transport_failure",
                    request_stage="pre_request",
                    http_bytes_sent=0,
                )
            )
            if "srv" not in started
            else _http(
                started["srv"].base,
                method,
                path,
                started["srv"].key,
                payload=payload,
                query=query,
                timeout=timeout,
            )
        )
        first = await runtime.call_bridge("query_player_state", {}, "server", 3.0)
        if first.get("ok"):
            result = first
        else:
            self.assertEqual(first["code"], "not_ready")
            await self._wait_bridge_ready(runtime)
            result = await runtime.call_bridge(
                "query_player_state", {}, "server", 3.0
            )
        self.assertTrue(result["ok"])
        self.assertIn("srv", started)

    async def test_malformed_enqueue_response_is_tool_error(self) -> None:
        # C-2: a 200 enqueue response missing "id" surfaces as ToolError, not a raw
        # KeyError that crashes the tool.
        config = ServerConfig(mode="client", key="k", port=12345, log_sink=lambda _m: None)
        runtime = _fixture_client_runtime(config)
        runtime._request_once = lambda *_a, **_k: (200, {"unexpected": True})
        with self.assertRaises(Exception) as err:
            await runtime.call_bridge("query_player_state", {}, "server", 1.0)
        self.assertEqual(type(err.exception).__name__, "ToolError")
        self.assertIn("daemon_bad_enqueue_response", str(err.exception))

    def test_decode_body_rejects_non_json_and_non_object(self) -> None:
        # C-2: a non-JSON or non-object 200 body is a clean ToolError, not a crash.
        with self.assertRaises(Exception) as err:
            server.ClientRuntime._decode_body("not json{")
        self.assertEqual(type(err.exception).__name__, "ToolError")
        with self.assertRaises(Exception):
            server.ClientRuntime._decode_body("[1,2,3]")

    def test_client_identity_cli_flags_are_proxy_only(self) -> None:
        config = server.parse_args(
            [
                "--keyfile", "dummy.key", "--client", "--client-platform", "codex",
                "--task-label", "task-four",
            ]
        )

        self.assertEqual(config.mode, "client")
        self.assertEqual(config.client_platform, "codex")
        self.assertEqual(config.task_label, "task-four")
        daemon_argv = server.daemon.build_daemon_argv(config, python="python")
        self.assertNotIn("--client-platform", daemon_argv)
        self.assertNotIn("--task-label", daemon_argv)

    def test_no_daemon_autospawn_cli_is_client_local_and_defaults_on(self) -> None:
        default = server.parse_args(["--keyfile", "dummy.key", "--client"])
        disabled = server.parse_args(
            ["--keyfile", "dummy.key", "--client", "--no-daemon-autospawn"]
        )

        self.assertTrue(default.auto_spawn_daemon)
        self.assertFalse(disabled.auto_spawn_daemon)
        self.assertNotIn(
            "--no-daemon-autospawn", server.daemon.build_daemon_argv(disabled)
        )

    def test_parser_default_remains_embedded_and_config_has_coordination_fields(self) -> None:
        config = server.parse_args(["--keyfile", "dummy.key"])

        self.assertEqual(config.mode, "embedded")
        self.assertEqual(config.client_platform, "unknown")
        self.assertEqual(config.task_label, "")
        self.assertEqual(config.session_ttl_s, 120.0)
        self.assertIsNone(config.runtime_dir)


class ClientRuntimeProvenanceGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_text("fixture-key", encoding="utf-8")
        self.keyfile.chmod(0o600)
        self.foreign_keyfile = self.root / "foreign.key"
        self.foreign_keyfile.write_text("foreign-key", encoding="utf-8")
        self.foreign_keyfile.chmod(0o600)
        self.launcher = str(Path(sys.executable).resolve())
        native = self.root / "native-python.exe"
        native.write_bytes(b"native-fixture")
        self.native = str(native.resolve())
        self.launch_patch = patch.object(
            host_config, "_local_launch_executable", return_value=self.launcher
        )
        self.native_patch = patch.object(
            host_config, "_local_native_executable", return_value=self.native
        )
        self.launch_patch.start()
        self.native_patch.start()
        self.addCleanup(self.launch_patch.stop)
        self.addCleanup(self.native_patch.stop)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _provenance(self, **updates: object) -> host_config.DaemonProvenance:
        values: dict[str, object] = {
            "launch_executable": self.launcher,
            "native_executable": self.native,
            "argv": (
                self.launcher,
                "-m",
                "dayz_mcp",
                "--daemon",
                "--port",
                "18765",
                "--keyfile",
                str(self.keyfile.resolve()),
            ),
            "cwd": str(_TOOLS_DIR.resolve()),
            "port": 18765,
            "keyfile": str(self.keyfile.resolve()),
            "auto_spawn_daemon": True,
        }
        values.update(updates)
        return host_config.DaemonProvenance(**values)

    def _config(
        self,
        *,
        port: int = 18765,
        keyfile: Path | None = None,
        key: str | None = None,
        auto_spawn_daemon: bool = True,
    ) -> ServerConfig:
        return ServerConfig(
            mode="client",
            key=key,
            keyfile=str((keyfile or self.keyfile).resolve()),
            port=port,
            auto_spawn_daemon=auto_spawn_daemon,
            log_sink=lambda _message: None,
        )

    def test_consensus_precedes_key_read_and_supplies_all_transport_authority(self) -> None:
        events: list[str] = []
        requests: list[dict[str, object]] = []

        def resolve() -> host_config.DaemonProvenance:
            events.append("consensus")
            return self._provenance()

        def read_shared(path: str) -> str:
            events.append("shared_key_read")
            self.assertEqual(Path(path), self.keyfile.resolve())
            return "fixture-key"

        def request(**kwargs: object) -> tuple[int, bytes]:
            requests.append(kwargs)
            return 200, b"{}"

        with (
            patch.object(host_config, "resolve_daemon_provenance", side_effect=resolve),
            patch.object(
                server,
                "read_key",
                side_effect=AssertionError("client must not keep a second key"),
            ),
            patch.object(
                server.daemon_credential.pinned_keyfile,
                "read_pinned_keyfile",
                side_effect=read_shared,
            ),
            patch.object(
                server.orphan_guard,
                "verified_daemon_http_request",
                side_effect=request,
            ),
        ):
            runtime = server.ClientRuntime(self._config())
            runtime._request_once("GET", "/status")

        self.assertEqual(events.count("shared_key_read"), 1)
        key_read_index = events.index("shared_key_read")
        self.assertGreaterEqual(key_read_index, 2)
        self.assertTrue(
            all(event == "consensus" for event in events[:key_read_index])
        )
        self.assertEqual(runtime.port, 18765)
        self.assertEqual(runtime._daemon_executable, self.native)
        self.assertEqual(tuple(runtime._daemon_argv), self._provenance().argv)
        self.assertEqual(runtime._daemon_cwd, str(_TOOLS_DIR.resolve()))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["expected_executable"], self.native)
        self.assertEqual(tuple(requests[0]["expected_argv"]), self._provenance().argv)
        self.assertEqual(requests[0]["expected_cwd"], str(_TOOLS_DIR.resolve()))

    def test_unavailable_incomplete_or_conflicting_consensus_has_zero_key_or_request(self) -> None:
        for error in (
            "daemon_provenance_unavailable",
            "daemon_provenance_incomplete",
            "daemon_provenance_conflict",
        ):
            key_reads: list[str] = []
            requests: list[dict[str, object]] = []
            with (
                self.subTest(error=error),
                patch.object(
                    host_config,
                    "resolve_daemon_provenance",
                    side_effect=host_config.HostConfigError(error),
                ),
                patch.object(server, "read_key", side_effect=key_reads.append),
                patch.object(
                    server.orphan_guard,
                    "verified_daemon_http_request",
                    side_effect=lambda **kwargs: requests.append(kwargs),
                ),
                self.assertRaisesRegex(host_config.HostConfigError, f"^{error}$"),
            ):
                server.ClientRuntime(self._config())
            self.assertEqual(key_reads, [])
            self.assertEqual(requests, [])

    def test_port_keyfile_or_swapped_provenance_conflict_before_key_or_request(self) -> None:
        cases = (
            (self._config(port=18766), self._provenance()),
            (self._config(keyfile=self.foreign_keyfile), self._provenance()),
            (
                self._config(),
                self._provenance(
                    argv=(self.native, "-m", "dayz_mcp", "--daemon")
                ),
            ),
        )
        for config, provenance in cases:
            key_reads: list[str] = []
            requests: list[dict[str, object]] = []
            with (
                self.subTest(config=config, provenance=provenance),
                patch.object(
                    host_config,
                    "resolve_daemon_provenance",
                    return_value=provenance,
                ),
                patch.object(server, "read_key", side_effect=key_reads.append),
                patch.object(
                    server.orphan_guard,
                    "verified_daemon_http_request",
                    side_effect=lambda **kwargs: requests.append(kwargs),
                ),
                self.assertRaisesRegex(
                    host_config.HostConfigError, "^daemon_provenance_conflict$"
                ),
            ):
                server.ClientRuntime(config)
            self.assertEqual(key_reads, [])
            self.assertEqual(requests, [])

    def test_injected_key_cannot_bypass_consensus(self) -> None:
        with (
            patch.object(
                host_config,
                "resolve_daemon_provenance",
                side_effect=host_config.HostConfigError(
                    "daemon_provenance_unavailable"
                ),
            ),
            patch.object(server, "read_key") as read,
            self.assertRaisesRegex(
                host_config.HostConfigError, "^daemon_provenance_unavailable$"
            ),
        ):
            server.ClientRuntime(self._config(key="already-loaded"))
        read.assert_not_called()

    def test_coherent_launch_native_swap_fails_before_key_connect_or_request(self) -> None:
        swapped = self._provenance(
            launch_executable=self.native,
            native_executable=self.launcher,
            argv=(self.native, "-m", "dayz_mcp", "--daemon"),
        )
        key_reads: list[str] = []
        requests: list[dict[str, object]] = []
        with (
            patch.object(
                host_config, "resolve_daemon_provenance", return_value=swapped
            ),
            patch.object(server, "read_key", side_effect=key_reads.append),
            patch.object(
                server.orphan_guard,
                "verified_daemon_http_request",
                side_effect=lambda **kwargs: requests.append(kwargs),
            ),
            patch.object(
                server.orphan_guard.http.client, "HTTPConnection"
            ) as connection,
            self.assertRaisesRegex(
                host_config.HostConfigError, "^daemon_provenance_conflict$"
            ),
        ):
            server.ClientRuntime(self._config())

        self.assertEqual(key_reads, [])
        connection.assert_not_called()
        self.assertEqual(requests, [])

    def test_auto_spawn_cli_override_does_not_crash_construction(self) -> None:
        # Host registration may have auto_spawn=True while this process passed
        # --no-daemon-autospawn. Construction must succeed; spawn stays off.
        spawns: list[bool] = []
        with patch.object(
            host_config,
            "resolve_daemon_provenance",
            return_value=self._provenance(auto_spawn_daemon=True),
        ):
            runtime = server.ClientRuntime(
                self._config(auto_spawn_daemon=False),
                spawn_fn=lambda: spawns.append(True) or 4321,
                probe_fn=lambda *_args, **_kwargs: False,
                startup_budget_s=0.01,
            )

        self.assertFalse(runtime._auto_spawn_daemon)
        self.assertFalse(runtime._ensure_daemon())
        self.assertEqual(spawns, [])

    def test_registration_false_cli_true_does_not_conflict(self) -> None:
        # CLI is the spawn authority: host registration may disable autospawn
        # while this process did not pass --no-daemon-autospawn.
        spawns: list[bool] = []
        with patch.object(
            host_config,
            "resolve_daemon_provenance",
            return_value=self._provenance(auto_spawn_daemon=False),
        ):
            runtime = server.ClientRuntime(
                self._config(auto_spawn_daemon=True),
                spawn_fn=lambda: spawns.append(True) or 4321,
                probe_fn=lambda *_args, **_kwargs: False,
                startup_budget_s=0.01,
            )

        self.assertTrue(runtime._auto_spawn_daemon)
        self.assertFalse(runtime._ensure_daemon())
        self.assertEqual(spawns, [True])

    def test_consensual_no_autospawn_is_the_runtime_authority(self) -> None:
        spawns: list[bool] = []
        with patch.object(
            host_config,
            "resolve_daemon_provenance",
            return_value=self._provenance(auto_spawn_daemon=False),
        ):
            runtime = server.ClientRuntime(
                self._config(auto_spawn_daemon=False),
                spawn_fn=lambda: spawns.append(True) or 4321,
                probe_fn=lambda *_args, **_kwargs: False,
                startup_budget_s=0.01,
            )

        self.assertFalse(getattr(runtime, "_auto_spawn_daemon", True))
        self.assertFalse(runtime._ensure_daemon())
        self.assertEqual(spawns, [])


class ClientDaemonStartupBudgetTest(unittest.TestCase):
    class Clock:
        def __init__(self) -> None:
            self.value = 100.0
            self.sleeps: list[float] = []

        def now(self) -> float:
            return self.value

        def sleep(self, duration: float) -> None:
            self.sleeps.append(duration)
            self.value += duration

    def test_single_budget_exceeds_drain_activation_and_margin(self) -> None:
        self.assertGreater(
            server.daemon.DAEMON_STARTUP_BUDGET_S,
            server.daemon.MIGRATION_CANDIDATE_DRAIN_S
            + server.daemon.STATUS_ACTIVATION_TIMEOUT_S
            + server.daemon.STARTUP_BUDGET_MARGIN_S,
        )
        self.assertLessEqual(
            server.daemon.DAEMON_STARTUP_BUDGET_S,
            server.daemon.MAX_DAEMON_STARTUP_BUDGET_S,
        )

    def test_launch_argv_and_native_listener_image_are_distinct(self) -> None:
        launcher = r"C:\venv\Scripts\python.exe"
        native_image = r"C:\Python314\python.exe"
        with tempfile.TemporaryDirectory() as directory:
            keyfile = Path(directory) / "daemon.key"
            keyfile.write_text("fixture-key", encoding="utf-8")
            keyfile.chmod(0o600)
            config = ServerConfig(
                mode="client",
                key="fixture-key",
                keyfile=str(keyfile.resolve()),
                port=12345,
                log_sink=lambda _message: None,
            )
            provenance = host_config.DaemonProvenance(
                launch_executable=launcher,
                native_executable=native_image,
                argv=(launcher, "-m", "dayz_mcp", "--daemon"),
                cwd=str(_TOOLS_DIR.resolve()),
                port=12345,
                keyfile=str(keyfile.resolve()),
                auto_spawn_daemon=True,
            )
            with (
                patch.object(
                    host_config,
                    "resolve_daemon_provenance",
                    return_value=provenance,
                ),
                patch.object(
                    host_config,
                    "_local_launch_executable",
                    return_value=launcher,
                ),
                patch.object(
                    host_config,
                    "_local_native_executable",
                    return_value=native_image,
                ),
            ):
                runtime = server.ClientRuntime(config)

        self.assertEqual(runtime._daemon_executable, native_image)
        self.assertEqual(runtime._daemon_argv[0], launcher)

    def test_client_wait_uses_injectable_finite_shared_budget(self) -> None:
        clock = self.Clock()
        spawns: list[bool] = []
        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client", key="fixture-key", port=12345,
                log_sink=lambda _message: None,
            ),
            spawn_fn=lambda: spawns.append(True) or 4321,
            probe_fn=lambda *_args, **_kwargs: False,
            time_fn=clock.now,
            sleep_fn=clock.sleep,
            startup_budget_s=1.0,
        )

        self.assertFalse(runtime._ensure_daemon())
        self.assertEqual(spawns, [True])
        self.assertGreaterEqual(clock.value, 101.0)
        self.assertTrue(clock.sleeps)

    def test_non_finite_or_out_of_range_budget_fails_closed(self) -> None:
        config = ServerConfig(
            mode="client", key="fixture-key", port=12345,
            log_sink=lambda _message: None,
        )
        for value in (float("nan"), float("inf"), 0.0, -1.0, 3601.0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _fixture_client_runtime(config, startup_budget_s=value)

    def test_one_absolute_deadline_is_shared_from_first_probe(self) -> None:
        clock = self.Clock()
        deadlines: list[float] = []

        def probe(*_args: object, **kwargs: object) -> bool:
            deadlines.append(float(kwargs["deadline"]))
            clock.value += 0.2
            return False

        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client", key="fixture-key", port=12345,
                keyfile=r"C:\runtime\key.txt", log_sink=lambda _message: None,
            ),
            spawn_fn=lambda: 4321,
            probe_fn=probe,
            time_fn=clock.now,
            sleep_fn=clock.sleep,
            startup_budget_s=1.0,
        )

        self.assertFalse(runtime._ensure_daemon())
        self.assertGreaterEqual(len(deadlines), 2)
        self.assertEqual(set(deadlines), {101.0})

    def test_budget_exhausted_by_first_probe_never_spawns(self) -> None:
        clock = self.Clock()
        spawns: list[bool] = []

        def probe(*_args: object, **_kwargs: object) -> bool:
            clock.value += 1.0
            return False

        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client", key="fixture-key", port=12345,
                keyfile=r"C:\runtime\key.txt", log_sink=lambda _message: None,
            ),
            spawn_fn=lambda: spawns.append(True) or 4321,
            probe_fn=probe,
            time_fn=clock.now,
            sleep_fn=clock.sleep,
            startup_budget_s=1.0,
        )

        self.assertFalse(runtime._ensure_daemon())
        self.assertEqual(spawns, [])

    def test_direct_client_request_uses_connected_verified_transport(self) -> None:
        config = ServerConfig(
            mode="client", key="fixture-key", port=12345,
            keyfile=r"C:\runtime\key.txt", log_sink=lambda _message: None,
        )
        runtime = _fixture_client_runtime(config)
        expected = (200, b'{"ok":true}')
        with patch.object(
            server.orphan_guard,
            "verified_daemon_http_request",
            return_value=expected,
            create=True,
        ) as verified:
            status, payload = runtime._request_once("GET", "/status", timeout=2.0)

        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True})
        kwargs = verified.call_args.kwargs
        self.assertIsInstance(kwargs["expected_argv"], list)
        self.assertTrue(kwargs["expected_argv"])
        self.assertEqual(kwargs["expected_executable"], runtime._daemon_executable)
        self.assertEqual(kwargs["expected_argv"][0], runtime._daemon_argv[0])
        self.assertIsInstance(kwargs["expected_cwd"], str)
        self.assertTrue(kwargs["expected_cwd"])
        self.assertIn("deadline", kwargs)

    def test_direct_client_request_preserves_http_contract(self) -> None:
        runtime = _fixture_client_runtime(
            ServerConfig(
                mode="client", key="fixture-key", port=12345,
                keyfile=r"C:\runtime\key.txt", log_sink=lambda _message: None,
            )
        )
        with patch.object(
            server.orphan_guard,
            "verified_daemon_http_request",
            return_value=(202, b'{"queued":true}'),
        ) as verified:
            status, payload = runtime._request_once(
                "POST", "/enqueue", {"cmd": "fixture"}, {"peer": "client"}, 2.0
            )

        self.assertEqual((status, payload), (202, {"queued": True}))
        kwargs = verified.call_args.kwargs
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["path"], "/enqueue")
        self.assertEqual(kwargs["query"], {"peer": "client"})
        self.assertEqual(kwargs["body"], b'{"cmd":"fixture"}')
        self.assertEqual(kwargs["headers"], {"Content-Type": "application/json"})
        self.assertEqual(kwargs["key"], "fixture-key")


class _BoxWaitClient:
    """A box-status client whose answers, or errors, a test lists in order."""

    def __init__(self, statuses: list[object], session_id: str = "waiter-session") -> None:
        self.tool_lock = asyncio.Lock()
        self.identity = SimpleNamespace(session_id=session_id)
        self.statuses = list(statuses)
        self.calls: list[dict[str, object]] = []

    async def session_box_status(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(dict(kwargs))
        if not self.statuses:
            raise AssertionError("no remaining box statuses")
        status = self.statuses.pop(0)
        if isinstance(status, BaseException):
            raise status
        assert isinstance(status, dict)
        return dict(status)


class ClientDaemonSpawnAgainTest(unittest.TestCase):
    """fb-20261224-063357-ba54: a failed start no longer blocks the next one."""

    class Clock:
        def __init__(self) -> None:
            self.value = 100.0
            self.sleeps: list[float] = []

        def now(self) -> float:
            return self.value

        def sleep(self, duration: float) -> None:
            self.sleeps.append(duration)
            self.value += duration

    def _runtime(self, clock: Clock, *, spawn_fn, probe_fn):
        return _fixture_client_runtime(
            ServerConfig(
                mode="client", key="fixture-key", port=12345,
                keyfile=r"C:\runtime\key.txt", log_sink=lambda _message: None,
            ),
            spawn_fn=spawn_fn,
            probe_fn=probe_fn,
            time_fn=clock.now,
            sleep_fn=clock.sleep,
            startup_budget_s=10.0,
        )

    def test_a_failed_start_does_not_stop_the_launch_after_the_daemon_is_gone(self) -> None:
        clock = self.Clock()
        spawns: list[float] = []
        serving = [False]
        runtime = self._runtime(
            clock,
            spawn_fn=lambda: spawns.append(clock.now()) or 4321,
            probe_fn=lambda *_a, **_k: serving[0],
        )
        # A start that fails uses up the budget and never serves.
        self.assertFalse(runtime._ensure_daemon())
        self.assertEqual(spawns, [100.0])
        self.assertGreaterEqual(clock.value, 110.0)
        # Another client starts the daemon: calls work, none of them asks _ensure_daemon.
        serving[0] = True
        served: list[str] = []

        def request(method, path, payload=None, query=None, timeout=5.0):
            served.append(path)
            return 200, {"status": "ok"}

        runtime._request_once = request
        for _ in range(3):
            self.assertEqual(runtime._call("GET", "/status", timeout=5.0)[0], 200)
        self.assertEqual(served, ["/status"] * 3)
        # That daemon exits. The next call launches again.
        serving[0] = False
        clock.value += 600.0

        def offline(*_a, **_k):
            raise AccreditedTransportError(
                "daemon_transport_failure", request_stage="pre_request", http_bytes_sent=0
            )

        runtime._request_once = offline
        with self.assertRaises(server.ToolError) as ctx:
            runtime._call("GET", "/status", timeout=1.0)
        self.assertEqual(len(spawns), 2)
        self.assertGreater(spawns[1], spawns[0] + 10.0)
        self.assertEqual(runtime._spawn_attempted_at, spawns[1])
        self.assertTrue(str(ctx.exception).startswith("daemon_unavailable: "))

    def test_a_failed_start_launches_again_once_its_budget_is_over(self) -> None:
        clock = self.Clock()
        spawns: list[float] = []
        runtime = self._runtime(
            clock,
            spawn_fn=lambda: spawns.append(clock.now()) or 4321,
            probe_fn=lambda *_a, **_k: False,
        )
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 1.0))
        self.assertEqual(spawns, [100.0])
        # Inside the budget of that launch: nobody launches.
        clock.value = 109.5
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 0.1))
        self.assertEqual(spawns, [100.0])
        # A whole budget later: the next call launches again.
        clock.value = 110.0
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 0.1))
        self.assertEqual(spawns, [100.0, 110.0])

    def test_a_short_deadline_launches_and_the_next_call_waits_for_that_daemon(self) -> None:
        clock = self.Clock()
        spawns: list[float] = []
        serves_at = [float("inf")]
        runtime = self._runtime(
            clock,
            spawn_fn=lambda: spawns.append(clock.now()) or 4321,
            probe_fn=lambda *_a, **_k: clock.now() >= serves_at[0],
        )
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 1.0))
        self.assertEqual(spawns, [100.0])
        self.assertGreaterEqual(clock.value, 101.0)
        # Right after it, inside the budget: no second launch; it waits until the daemon answers.
        serves_at[0] = clock.value + 4.0
        self.assertTrue(runtime._ensure_daemon())
        self.assertEqual(spawns, [100.0])
        self.assertGreaterEqual(clock.value, serves_at[0])

    def test_two_threads_at_once_launch_one(self) -> None:
        clock = self.Clock()
        spawns: list[float] = []
        probes = [0]
        spawned = threading.Event()
        second_inside = threading.Event()
        second_waited: list[bool] = []

        def probe(*_a, **_k):
            probes[0] += 1
            if probes[0] >= 3:
                second_inside.set()
            return False

        def spawn():
            spawns.append(clock.now())
            spawned.set()
            second_waited.append(second_inside.wait(5.0))
            return 4321

        runtime = self._runtime(clock, spawn_fn=spawn, probe_fn=probe)
        results: list[bool] = []

        def run() -> None:
            results.append(runtime._ensure_daemon())

        first = threading.Thread(target=run)
        first.start()
        self.assertTrue(spawned.wait(5.0), "the first thread never launched")
        second = threading.Thread(target=run)
        second.start()
        first.join(5.0)
        second.join(5.0)
        self.assertEqual(second_waited, [True])
        self.assertEqual(spawns, [100.0])
        self.assertEqual(results, [False, False])

    def _blocking_prober(self, in_poll: threading.Event, release_poll: threading.Event):
        """A probe that parks the poller's loop probe until the test releases it."""
        poller: list[threading.Thread] = []
        probes = [0]

        def probe(*_a, **_k):
            if poller and threading.current_thread() is poller[0]:
                probes[0] += 1
                if probes[0] >= 3:
                    in_poll.set()
                    release_poll.wait(5.0)
            return False

        return poller, probe

    def test_a_waiting_call_does_not_hold_the_lock_past_another_calls_deadline(self) -> None:
        clock = self.Clock()
        spawns: list[float] = []
        in_poll = threading.Event()
        release_poll = threading.Event()
        poller, probe = self._blocking_prober(in_poll, release_poll)
        runtime = self._runtime(
            clock,
            spawn_fn=lambda: spawns.append(clock.now()) or 4321,
            probe_fn=probe,
        )
        # One launch at 100.0 uses up the budget at 101.0 and serves nothing.
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 1.0))
        self.assertEqual(spawns, [100.0])
        self.assertAlmostEqual(clock.value, 101.0, places=6)
        # A non-spawning waiter, inside the budget of that launch.
        waiter_results: list[bool] = []

        def wait_for_the_launch() -> None:
            waiter_results.append(runtime._ensure_daemon(deadline=clock.now() + 10.0))

        waiter = threading.Thread(target=wait_for_the_launch)
        poller.append(waiter)
        waiter.start()
        self.assertTrue(in_poll.wait(5.0), "the waiter never reached its poll loop")
        # Another call with its own short deadline arrives while it polls.
        short_results: list[bool] = []

        def short_call() -> None:
            short_results.append(runtime._ensure_daemon(deadline=clock.now() + 0.8))

        short = threading.Thread(target=short_call)
        short.start()
        short.join(2.0)
        returned_in_time = not short.is_alive()
        clock_at_return = clock.value
        release_poll.set()
        waiter.join(5.0)
        self.assertTrue(
            returned_in_time,
            "a waiting call held the launch lock past another call's deadline",
        )
        self.assertEqual(short_results, [False])
        self.assertAlmostEqual(clock_at_return, 101.8, places=6)
        self.assertEqual(waiter_results, [False])
        self.assertEqual(spawns, [100.0])

    def test_a_late_waiter_does_not_block_the_next_launch(self) -> None:
        clock = self.Clock()
        spawns: list[float] = []
        in_poll = threading.Event()
        release_poll = threading.Event()
        poller, probe = self._blocking_prober(in_poll, release_poll)
        runtime = self._runtime(
            clock,
            spawn_fn=lambda: spawns.append(clock.now()) or 4321,
            probe_fn=probe,
        )
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 1.0))
        self.assertEqual(spawns, [100.0])
        # A non-spawning waiter enters late in that launch's budget.
        clock.value = 109.0
        waiter_results: list[bool] = []

        def wait_late() -> None:
            waiter_results.append(runtime._ensure_daemon(deadline=clock.now() + 10.0))

        waiter = threading.Thread(target=wait_late)
        poller.append(waiter)
        waiter.start()
        self.assertTrue(in_poll.wait(5.0), "the waiter never reached its poll loop")
        # Once the budget is over, the next call launches without waiting for it.
        clock.value = 110.5
        later_results: list[bool] = []

        def launch_now() -> None:
            later_results.append(runtime._ensure_daemon(deadline=clock.now() + 0.5))

        later = threading.Thread(target=launch_now)
        later.start()
        later.join(2.0)
        launched_in_time = not later.is_alive()
        spawns_at_return = list(spawns)
        release_poll.set()
        waiter.join(5.0)
        self.assertTrue(launched_in_time, "a late waiter blocked the next launch")
        self.assertEqual(later_results, [False])
        self.assertEqual(spawns_at_return, [100.0, 110.5])
        self.assertEqual(waiter_results, [False])

    def test_a_healthy_probe_does_not_clear_a_launch_that_started_after_it(self) -> None:
        clock = self.Clock()
        clock.value = 99.9
        spawns: list[float] = []
        first_call: list[threading.Thread] = []
        probe_entered = threading.Event()
        probe_may_answer = threading.Event()

        def probe(*_a, **_k):
            if first_call and threading.current_thread() is first_call[0]:
                probe_entered.set()
                probe_may_answer.wait(5.0)
                return True
            return False

        runtime = self._runtime(
            clock,
            spawn_fn=lambda: spawns.append(clock.now()) or 4321,
            probe_fn=probe,
        )
        answers: list[bool] = []

        def first() -> None:
            answers.append(runtime._ensure_daemon(deadline=clock.now() + 10.0))

        thread = threading.Thread(target=first)
        first_call.append(thread)
        thread.start()
        self.assertTrue(probe_entered.wait(5.0))
        # While that probe is out, another call launches on a short deadline.
        clock.value = 100.0
        self.assertFalse(runtime._ensure_daemon(deadline=clock.now() + 1.0))
        self.assertEqual(spawns, [100.0])
        probe_may_answer.set()
        thread.join(5.0)
        self.assertEqual(answers, [True])
        self.assertEqual(runtime._spawn_attempted_at, 100.0)

    def test_a_healthy_call_does_not_wait_for_a_running_launch(self) -> None:
        clock = self.Clock()
        serving = [False]
        launching = threading.Event()
        release_launch = threading.Event()

        def spawn():
            launching.set()
            release_launch.wait(5.0)
            return 4321

        runtime = self._runtime(
            clock,
            spawn_fn=spawn,
            probe_fn=lambda *_a, **_k: serving[0],
        )
        launcher_results: list[bool] = []
        healthy_results: list[bool] = []

        def launch() -> None:
            launcher_results.append(runtime._ensure_daemon(deadline=clock.now() + 10.0))

        launcher = threading.Thread(target=launch)
        launcher.start()
        self.assertTrue(launching.wait(5.0), "the launcher never reached its spawn")
        # Another client has the daemon serving while this one is still launching.
        serving[0] = True

        def healthy_call() -> None:
            healthy_results.append(runtime._ensure_daemon(deadline=clock.now() + 0.5))

        healthy = threading.Thread(target=healthy_call)
        healthy.start()
        try:
            healthy.join(2.0)
            answered_while_launching = not healthy.is_alive()
        finally:
            release_launch.set()
            launcher.join(5.0)
            healthy.join(5.0)
        self.assertTrue(
            answered_while_launching,
            "a healthy call waited for a launch another call was holding",
        )
        self.assertEqual(healthy_results, [True])
        self.assertEqual(launcher_results, [True])


class ClientDaemonMissingTextTest(unittest.IsolatedAsyncioTestCase):
    """fb-20261224-063357-ba54: one autospawn miss text, compared by its code."""

    QUEUED = {
        "occupied": True, "runs": [], "foreign": [], "ports_in_use": [],
        "queue": [{"session": "waiter-session", "waiting_s": 0.0}],
    }
    FREE = {
        "occupied": False, "runs": [], "foreign": [], "ports_in_use": [],
        "queue": [{"session": "waiter-session", "waiting_s": 1.0}],
    }

    def _autospawn_runtime(self, auto_spawn_daemon: bool = True):
        return _fixture_client_runtime(
            ServerConfig(
                mode="client", key="fixture-key", port=12345,
                auto_spawn_daemon=auto_spawn_daemon,
                log_sink=lambda _message: None,
            )
        )

    async def _wait(self, client: _BoxWaitClient, wait_s: float = 5.0) -> dict[str, object]:
        clock = [0.0]

        async def sleeper(delay: float) -> None:
            clock[0] += delay

        return await server.execute_wait_for_box(
            client, wait_s, sleep_fn=sleeper, time_fn=lambda: clock[0], poll_interval_s=0.05
        )

    def test_autospawn_miss_text_names_the_daemon_and_the_next_step(self) -> None:
        text = self._autospawn_runtime()._daemon_missing_error()
        self.assertTrue(text.startswith("daemon_unavailable: "), text)
        self.assertIn("call again", text)
        self.assertIn("--daemon", text)
        self.assertNotIn("--no-daemon-autospawn", text)
        self.assertEqual(
            self._autospawn_runtime(auto_spawn_daemon=False)._daemon_missing_error(),
            server.DAEMON_AUTOSPAWN_DISABLED,
        )

    async def test_a_box_read_that_fails_with_the_text_keeps_the_ticket_and_reads_again(self) -> None:
        text = self._autospawn_runtime()._daemon_missing_error()
        client = _BoxWaitClient([
            {"box": self.QUEUED, "box_ticket": "t1"},
            server.ToolError(text),
            {"box": self.FREE, "box_ticket": "t1"},
            {"box": self.FREE, "box_ticket": "t1", "box_claimed": True},
        ])
        result = await self._wait(client)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["ticket"], "t1")
        self.assertEqual([call.get("ticket") for call in client.calls], [None, "t1", "t1", "t1"])
        self.assertFalse(any(call.get("done") for call in client.calls))

    async def test_a_claim_that_fails_with_the_text_keeps_the_ticket_and_reads_again(self) -> None:
        text = self._autospawn_runtime()._daemon_missing_error()
        client = _BoxWaitClient([
            {"box": self.FREE, "box_ticket": "t1"},
            server.ToolError(text),
            {"box": self.FREE, "box_ticket": "t1"},
            {"box": self.FREE, "box_ticket": "t1", "box_claimed": True},
        ])
        result = await self._wait(client)
        self.assertTrue(result["ok"], result)
        self.assertEqual([call.get("ticket") for call in client.calls], [None, "t1", "t1", "t1"])
        self.assertEqual(
            [bool(call.get("claim")) for call in client.calls],
            [False, True, False, True],
        )

    async def test_a_lost_read_that_uses_up_the_budget_answers_the_code(self) -> None:
        text = self._autospawn_runtime()._daemon_missing_error()
        client = _BoxWaitClient([server.ToolError(text)] * 20)
        result = await self._wait(client, 0.3)
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("error"), "daemon_unavailable")

    async def test_a_cancelled_box_wait_asks_for_nothing_for_that_text(self) -> None:
        text = self._autospawn_runtime()._daemon_missing_error()
        calls: list[dict[str, object]] = []
        sent = asyncio.Event()
        answer = asyncio.Event()

        class Client:
            tool_lock = asyncio.Lock()
            identity = SimpleNamespace(session_id="waiter-session")

            async def session_box_status(self, **kwargs: object) -> dict[str, object]:
                calls.append(dict(kwargs))
                if kwargs.get("wait"):
                    sent.set()
                    await answer.wait()
                    raise server.ToolError(text)
                return {"box_ticket": None}

        task = asyncio.create_task(
            server.execute_wait_for_box(
                Client(), 5.0, time_fn=lambda: 0.0, poll_interval_s=0.05
            )
        )
        await asyncio.wait_for(sent.wait(), 5.0)
        task.cancel()
        answer.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(calls, [{"wait": True, "ticket": None}])

    async def test_wait_for_aborts_on_the_text(self) -> None:
        text = self._autospawn_runtime()._daemon_missing_error()
        runtime = _FakeRuntime(player_counts=[text, 1])
        with self.assertRaises(server.ToolError) as ctx:
            await server.execute_wait_for(
                runtime, "players_at_least", value=1, timeout_s=5.0, poll_interval_s=0.2
            )
        self.assertEqual(str(ctx.exception), text)
        self.assertEqual(runtime.bridge_calls, 1)


class StrictParserTest(unittest.TestCase):
    def test_abbreviated_options_are_rejected_before_runtime(self) -> None:
        with self.assertRaises(SystemExit):
            server.parse_args(["--keyf", "K", "--client"])

    def test_silent_parser_matches_cli_without_writing_output(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        from dayz_mcp.server_cli import parse_server_tail_silent

        cases = (
            (["--client", "--keyfile", "K", "--idle-timeout", "-1"], "parsed", "client"),
            (["--client", "--keyfile=K", "--task-label=-nightly"], "parsed", "client"),
            (["--client", "--client", "--keyfile", "K"], "parsed", "client"),
            (["--daemon", "--keyfile", "K"], "parsed", "daemon"),
            (["--client", "--keyfile", "K", "--task-label", "-nightly"], "invalid", None),
            (["--client", "--keyfile", "K", "--task-label", "--daemon"], "invalid", None),
            (["--client", "--keyf", "K"], "invalid", None),
            (["--help"], "terminal", None),
        )
        for argv, expected_status, expected_mode in cases:
            with self.subTest(argv=argv):
                stdout = StringIO()
                stderr = StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    result = parse_server_tail_silent(list(argv))
                self.assertEqual(result.status, expected_status)
                self.assertEqual(
                    None if result.namespace is None else result.namespace.mode,
                    expected_mode,
                )
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), "")


class ClientStartupHostConfigErrorTest(unittest.TestCase):
    """Issue #422: --client startup writes HostConfigError:<code> to stderr."""

    def test_client_run_writes_host_config_error_code_to_stderr(self) -> None:
        from contextlib import redirect_stderr
        from io import StringIO

        from dayz_mcp.instance_context import reset_instance_context_for_tests

        self.addCleanup(reset_instance_context_for_tests)
        with tempfile.TemporaryDirectory(prefix="client-host-err-") as tmp:
            keyfile = Path(tmp) / "daemon.key"
            keyfile.write_text("fixture-key\n", encoding="ascii")
            keyfile.chmod(0o600)
            for code in (
                "daemon_provenance_conflict",
                "daemon_provenance_incomplete",
            ):
                with self.subTest(code=code):
                    stderr = StringIO()
                    with (
                        patch.object(
                            host_config,
                            "resolve_daemon_provenance",
                            side_effect=host_config.HostConfigError(code),
                        ),
                        patch.object(sys, "stdin", io.StringIO("")),
                        redirect_stderr(stderr),
                    ):
                        exit_code = server.run(
                            [
                                "--client",
                                "--port",
                                "18765",
                                "--keyfile",
                                str(keyfile),
                            ]
                        )
                    self.assertEqual(exit_code, 2)
                    self.assertIn(f"HostConfigError:{code}", stderr.getvalue())


class _RefusingPipeIn:
    def __init__(self, lines: list[bytes]) -> None:
        self.buffer = io.BytesIO(b"".join(lines))


class _ConsoleIn:
    """A stdin that is a console: reading it would block."""

    def __init__(self) -> None:
        self.buffer = self
        self.reads = 0

    def isatty(self) -> bool:
        return True

    def readline(self) -> bytes:
        self.reads += 1
        raise AssertionError("read from a console stdin")


class _RaisingIsattyPipeIn(_RefusingPipeIn):
    def isatty(self) -> bool:
        raise OSError("no console")


class _StaysOpenPipeIn:
    """A stdin that never reaches EOF: reading past its lines is a failure."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)
        self.buffer = self

    def readline(self) -> bytes:
        if not self._lines:
            raise AssertionError("read past the last line: stdin was still open")
        return self._lines.pop(0)


class _ClosedBuffer:
    def write(self, value: bytes) -> int:
        raise ValueError("write to closed file")

    def flush(self) -> None:
        raise ValueError("flush to closed file")


class _RefusingPipeOut:
    def __init__(self, *, closed: bool = False) -> None:
        self.buffer: object = _ClosedBuffer() if closed else io.BytesIO()

    def write(self, value: bytes) -> int:
        raise ValueError("write to closed file")

    def flush(self) -> None:
        return

    def lines(self) -> list[bytes]:
        return [raw for raw in self.buffer.getvalue().splitlines() if raw]  # type: ignore[attr-defined]


class ClientStartRefusalAnswerTest(unittest.TestCase):
    """A client-mode start refused by host configuration answers every request."""

    def setUp(self) -> None:
        from contextlib import redirect_stderr

        self._redirect_stderr = redirect_stderr
        self.temporary = tempfile.TemporaryDirectory(prefix="client-start-refusal-")
        self.addCleanup(self.temporary.cleanup)
        self.keyfile = Path(self.temporary.name) / "daemon.key"
        self.keyfile.write_text("fixture-key\n", encoding="ascii")

    def _argv(self, *extra: str) -> list[str]:
        return ["--port", "18765", "--keyfile", str(self.keyfile), *extra]

    def _run(
        self,
        exc: host_config.HostConfigError,
        lines: list[bytes],
        *,
        mode: str = "--client",
        out: _RefusingPipeOut | None = None,
        extra: tuple[str, ...] = (),
        stdin: object | None = None,
    ) -> tuple[int, _RefusingPipeOut, str]:
        writer = out if out is not None else _RefusingPipeOut()
        reader = stdin if stdin is not None else _RefusingPipeIn(lines)
        stderr = io.StringIO()
        with (
            patch.object(server, "build_app", side_effect=exc),
            patch.object(sys, "stdin", reader),
            patch.object(sys, "stdout", writer),
            self._redirect_stderr(stderr),
        ):
            code = server.run(self._argv(mode, *extra))
        return code, writer, stderr.getvalue()

    @staticmethod
    def _request(ident: object = 7) -> bytes:
        line = {
            "jsonrpc": "2.0",
            "id": ident,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        }
        return (json.dumps(line) + "\n").encode("utf-8")

    def _answer(self, writer: _RefusingPipeOut) -> dict:
        lines = writer.lines()
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    @staticmethod
    def _expected_remedy(instance_token: str | None = None) -> str:
        command = (
            f"{python_command()} -m dayz_mcp.doctor --daemon-policy normal --json"
        )
        if instance_token is not None:
            command += f" --instance {instance_token}"
        lead = "In PowerShell, run: " if sys.platform == "win32" else "Run: "
        return (
            f"{lead}{command}. It says what does not match and how to repair it. "
            "Then restart the MCP client."
        )

    def _assert_refusal(
        self, answer: dict, *, ident: object, code: str,
        instance_token: str | None = None,
    ) -> dict:
        self.assertEqual(answer["jsonrpc"], "2.0")
        self.assertEqual(answer["id"], ident)
        error = answer["error"]
        self.assertEqual(error["code"], -32603)
        data = error["data"]
        self.assertEqual(data["error"], "client_start_refused")
        self.assertEqual(data["reason"], code)
        remedy = data["remedy"]
        self.assertEqual(remedy, self._expected_remedy(instance_token))
        self.assertIn("restart the MCP client", remedy)
        self.assertEqual(
            error["message"], f"dayz-mcp did not start ({code}). {remedy}"
        )
        return data

    def test_a_request_gets_one_answer_with_the_code_and_the_remedy(self) -> None:
        code, writer, stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [self._request(7)],
        )
        self.assertEqual(code, 2)
        self.assertIn("HostConfigError:daemon_provenance_conflict", stderr)
        answer = self._answer(writer)
        data = self._assert_refusal(answer, ident=7, code="daemon_provenance_conflict")
        self.assertNotIn(str(self.keyfile), json.dumps(answer))
        self.assertNotIn(str(self.keyfile), data["remedy"])

    def test_the_answer_is_also_written_to_a_text_only_stdout(self) -> None:
        from contextlib import redirect_stdout

        written = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(
                server,
                "build_app",
                side_effect=host_config.HostConfigError("daemon_provenance_incomplete"),
            ),
            patch.object(sys, "stdin", io.StringIO(self._request(3).decode("utf-8"))),
            redirect_stdout(written),
            self._redirect_stderr(stderr),
        ):
            code = server.run(self._argv("--client"))
        self.assertEqual(code, 2)
        lines = written.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        answer = json.loads(lines[0])
        self._assert_refusal(answer, ident=3, code="daemon_provenance_incomplete")

    def test_lines_that_are_not_requests_are_skipped(self) -> None:
        lines = [
            b"not json\n",
            b"[1, 2, 3]\n",
            b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n',
            b'{"jsonrpc": "2.0", "id": null, "method": "tools/list"}\n',
            b'{"jsonrpc": "2.0", "id": true, "method": "tools/list"}\n',
            b'{"jsonrpc": "2.0", "id": 1, "method": 42}\n',
            b'{"jsonrpc": "2.0", "id": 2}\n',
            self._request(11),
            self._request(12),
        ]
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"), lines
        )
        self.assertEqual(code, 2)
        answer = self._answer(writer)
        self._assert_refusal(answer, ident=11, code="daemon_provenance_conflict")

    def test_a_string_id_is_answered_with_that_id(self) -> None:
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [self._request("abc-1")],
        )
        self.assertEqual(code, 2)
        self._assert_refusal(
            self._answer(writer), ident="abc-1", code="daemon_provenance_conflict"
        )

    def test_a_notification_alone_gets_no_answer(self) -> None:
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n'],
        )
        self.assertEqual(code, 2)
        self.assertEqual(writer.lines(), [])

    def test_a_line_that_is_not_json_and_a_closed_stdin_get_no_answer(self) -> None:
        for lines in ([b"not json\n"], []):
            with self.subTest(lines=lines):
                code, writer, _stderr = self._run(
                    host_config.HostConfigError("daemon_provenance_conflict"), lines
                )
                self.assertEqual(code, 2)
                self.assertEqual(writer.lines(), [])

    def test_a_closed_output_just_returns(self) -> None:
        code, _writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [self._request(7)],
            out=_RefusingPipeOut(closed=True),
        )
        self.assertEqual(code, 2)

    def test_a_reason_that_is_not_code_shaped_goes_out_as_host_config_error(self) -> None:
        for raw in ("Not A Code", "DAEMON_PROVENANCE_CONFLICT", "a" * 65, " "):
            with self.subTest(raw=raw[:20]):
                code, writer, stderr = self._run(
                    host_config.HostConfigError(raw), [self._request(4)]
                )
                self.assertEqual(code, 2)
                answer = self._answer(writer)
                self._assert_refusal(answer, ident=4, code="host_config_error")
                if raw.strip():
                    self.assertNotIn(raw.strip(), answer["error"]["message"])
                self.assertNotIn("Not A Code", json.dumps(answer))
                self.assertIn("HostConfigError:", stderr)

    def test_a_sixty_four_character_code_is_kept(self) -> None:
        code_shaped = "a" * 64
        code, writer, _stderr = self._run(
            host_config.HostConfigError(code_shaped), [self._request(4)]
        )
        self.assertEqual(code, 2)
        self._assert_refusal(self._answer(writer), ident=4, code=code_shaped)

    def test_a_named_instance_command_carries_its_instance_flag(self) -> None:
        from dayz_mcp.instance_context import reset_instance_context_for_tests

        self.addCleanup(reset_instance_context_for_tests)
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [self._request(7)],
            extra=("--instance", "demo"),
        )
        self.assertEqual(code, 2)
        data = self._assert_refusal(
            self._answer(writer), ident=7, code="daemon_provenance_conflict",
            instance_token="demo",
        )
        self.assertIn(
            f"{python_command()} -m dayz_mcp.doctor --daemon-policy normal --json"
            " --instance demo",
            data["remedy"],
        )

    def test_a_discover_probe_then_initialize_gets_both_answers_and_returns(self) -> None:
        discover = (
            json.dumps({
                "jsonrpc": "2.0",
                "id": "server-discover-probe-1",
                "method": "server/discover",
            }) + "\n"
        ).encode("utf-8")
        notification = (
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        ).encode("utf-8")
        # stdin never reaches EOF: after initialize the function must return
        # without reading again.
        stdin = _StaysOpenPipeIn([discover, notification, self._request(0)])
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [],
            stdin=stdin,
        )
        self.assertEqual(code, 2)
        lines = writer.lines()
        self.assertEqual(len(lines), 2)
        answers = [json.loads(line) for line in lines]
        self.assertEqual([answer["id"] for answer in answers], ["server-discover-probe-1", 0])
        for answer in answers:
            self._assert_refusal(
                answer, ident=answer["id"], code="daemon_provenance_conflict"
            )

    def test_two_requests_without_initialize_are_both_answered_at_end_of_stdin(self) -> None:
        lines = [
            (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n").encode("utf-8"),
            (
                json.dumps({"jsonrpc": "2.0", "id": "probe-2", "method": "server/discover"})
                + "\n"
            ).encode("utf-8"),
        ]
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"), lines
        )
        self.assertEqual(code, 2)
        answers = [json.loads(line) for line in writer.lines()]
        self.assertEqual([answer["id"] for answer in answers], [1, "probe-2"])
        for answer in answers:
            self._assert_refusal(
                answer, ident=answer["id"], code="daemon_provenance_conflict"
            )

    def test_initialize_first_gets_one_answer(self) -> None:
        tools_list = (
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
        ).encode("utf-8")
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [self._request(1), tools_list],
        )
        self.assertEqual(code, 2)
        self._assert_refusal(
            self._answer(writer), ident=1, code="daemon_provenance_conflict"
        )

    def test_a_closed_output_returns_without_reading_more(self) -> None:
        tools_list = (
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
        ).encode("utf-8")
        stdin = _StaysOpenPipeIn([self._request(1), tools_list])
        code, _writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [],
            out=_RefusingPipeOut(closed=True),
            stdin=stdin,
        )
        self.assertEqual(code, 2)

    def test_embedded_mode_raises_as_today(self) -> None:
        with self.assertRaises(host_config.HostConfigError):
            self._run(
                host_config.HostConfigError("daemon_provenance_conflict"),
                [self._request(7)],
                mode="--embedded",
            )

    def test_a_console_stdin_returns_at_once_without_reading(self) -> None:
        console = _ConsoleIn()
        code, writer, stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [],
            stdin=console,
        )
        self.assertEqual(code, 2)
        self.assertEqual(console.reads, 0)
        self.assertEqual(writer.lines(), [])
        self.assertIn("HostConfigError:daemon_provenance_conflict", stderr)

    def test_a_stdin_without_isatty_behaves_like_a_pipe(self) -> None:
        reader = _RefusingPipeIn([self._request(5)])
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [],
            stdin=reader,
        )
        self.assertEqual(code, 2)
        self._assert_refusal(
            self._answer(writer), ident=5, code="daemon_provenance_conflict"
        )

    def test_an_isatty_that_raises_behaves_like_a_pipe(self) -> None:
        reader = _RaisingIsattyPipeIn([self._request(9)])
        code, writer, _stderr = self._run(
            host_config.HostConfigError("daemon_provenance_conflict"),
            [],
            stdin=reader,
        )
        self.assertEqual(code, 2)
        self._assert_refusal(
            self._answer(writer), ident=9, code="daemon_provenance_conflict"
        )


if __name__ == "__main__":
    unittest.main()
