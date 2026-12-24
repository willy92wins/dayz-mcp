"""NC26 regression gates for review r3 P1 A (DZM1 byte-1 lock) and P1 B (build_completed).

Every P1 B test drives the real dayz_test_worker, app_main._write_worker_terminal,
dayz_test_tool.execute_dayz_test_run (parse_worker_terminal + _compact_result) and
server.py dayz_test_run without stubs that fabricate build_completed by hand.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import struct
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import mcp_capture
from dayz_mcp import (
    dayz_test_readiness,
    dayz_test_request,
    dayz_test_tool,
    dayz_test_worker,
    native_broker_protocol,
    native_launcher_backend,
    native_launcher_transaction,
    server,
    server_cli,
    steam_preflight,
)
from dayz_mcp.server import ServerConfig
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from tests.client_helpers import _fixture_client_runtime
from tests.dayz_test_tool_helpers import _Bundle, _Opened, _sealed
from tests.dayz_test_worker_helpers import _Broker
from tests.mcp_helpers import _content_json
from tests._tiers import slow_test

_APP_MAIN_PATH = _TOOLS_DIR / "native-launchers" / "dayz-test-v1" / "src" / "app_main.py"
_REAL_EXECUTE_WAIT_FOR_BOX = server.execute_wait_for_box
_TAKER = ClientIdentity(
    "claude",
    22,
    1,
    "2026-09-30T22:46:33Z",
    "a4317999-9c5d-4e1f-8a2b-0123456789ab",
    "fifo",
)
_TAKER_RUN = {
    "run_id": "db23a1df-a49c-4407-a4e4-eb62b895b342",
    "mod": "@DayZ_MCP",
    "label": "@DayZ_MCP server",
    "age_s": 0.5,
    "owner_session": "a4317999-9c5",
    "state": "RUNNING",
    "activity_state": "active",
    "last_activity_age_s": 0.0,
}


def _load_app_main():
    spec = importlib.util.spec_from_file_location("dayz_test_v1_app_nc26", _APP_MAIN_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError("app_main unavailable")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def _unwrap_dzw1(raw: bytes) -> bytes:
    if len(raw) < 8:
        raise AssertionError("truncated DZW1 frame")
    size = struct.unpack("<I", raw[:4])[0]
    framed = raw[4:]
    if len(framed) != size or not framed.startswith(b"DZW1"):
        raise AssertionError("invalid DZW1 terminal frame")
    return framed[4:]


def _claim_box(coordinator: SessionCoordinator, client: ClientIdentity) -> None:
    joined = coordinator.box_wait_touch(client)
    claimed = coordinator.box_wait_touch(client, joined["box_ticket"], claim=True)
    if claimed.get("box_claimed") is not True:
        raise AssertionError(f"{client.session_id} did not claim the box")


class _Box:
    """Real SessionCoordinator box FIFO plus the occupancy snapshot."""

    def __init__(self) -> None:
        self.seq = 0
        self.runs: list[dict[str, object]] = []
        self.joins = 0
        self.busy_answers = 0
        self.done: list[object] = []
        self.coordinator = SessionCoordinator(
            time_fn=lambda: 0.0,
            id_fn=self._next_id,
            token_fn=lambda: "unused",
        )

    def _next_id(self) -> str:
        self.seq += 1
        return f"ticket-{self.seq}"

    def snapshot(self) -> dict[str, object]:
        claim = self.coordinator.box_claim_public()
        box: dict[str, object] = {
            "occupied": bool(self.runs) or bool(claim.get("claimed")),
            "runs": list(self.runs),
            "foreign": [],
            "ports_in_use": [2302] if self.runs else [],
            "queue": self.coordinator.box_queue_public(),
            "scan_known": True,
            "port_scan_known": True,
            "foreign_ports": [],
        }
        if claim.get("claimed_s") is not None:
            box["claimed_s"] = claim["claimed_s"]
        return {"box": box}

    def bind(self, runtime: object) -> None:
        caller = runtime.identity  # type: ignore[attr-defined]

        async def session_status() -> dict[str, object]:
            await asyncio.sleep(0)
            return self.snapshot()

        async def session_box_status(**kwargs: object) -> dict[str, object]:
            await asyncio.sleep(0)
            if kwargs.get("done"):
                self.done.append(kwargs.get("ticket"))
            elif kwargs.get("wait") and not kwargs.get("ticket"):
                self.joins += 1
            touched = self.coordinator.box_wait_touch(
                caller,
                kwargs.get("ticket"),
                done=bool(kwargs.get("done")),
                claim=bool(kwargs.get("claim")),
            )
            snap = self.snapshot()
            polled = kwargs.get("wait") and not (
                kwargs.get("done") or kwargs.get("claim")
            )
            if polled and snap["box"]["occupied"]:
                self.busy_answers += 1
            snap["box_ticket"] = touched.get("box_ticket")
            if "box_claimed" in touched:
                snap["box_claimed"] = touched["box_claimed"]
            if touched.get("box_wait_error"):
                snap["box_wait_error"] = touched["box_wait_error"]
            return snap

        runtime.session_status = session_status  # type: ignore[attr-defined]
        runtime.session_box_status = session_box_status  # type: ignore[attr-defined]


@contextmanager
def _fast_box_wait():
    async def wrapped(client, wait_s, **kwargs):
        kwargs.setdefault("poll_interval_s", 0.02)
        return await _REAL_EXECUTE_WAIT_FOR_BOX(client, wait_s, **kwargs)

    with patch.object(server, "execute_wait_for_box", wrapped):
        yield


async def _until(
    predicate, *, timeout_s: float = 3.0, message: str = "condition"
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


async def _ready(_run_id: str, _port: int, _timeout_s: int) -> object:
    return dayz_test_readiness.ReadinessResult(ready=True, error_code=None)


class _ScenarioBroker(_Broker):
    """Real broker protocol double that rejects either reserve or commit."""

    def __init__(
        self,
        *,
        fail_phase: str | None = None,
        fail_on_attempts: set[int] | None = None,
        on_refusal: object = None,
    ) -> None:
        super().__init__()
        self.fail_phase = fail_phase
        self.fail_on_attempts = (
            fail_on_attempts if fail_on_attempts is not None else {1}
        )
        self.on_refusal = on_refusal
        self.attempt = 0
        self.builder_calls = 0
        self.reserve_calls = 0
        self.commit_calls = 0
        self.reserved_run_id: str | None = None

    async def invoke(self, frame: bytes) -> dict[str, object]:
        request = native_broker_protocol.decode_request(frame)
        if request.kind is native_broker_protocol.BrokerKind.ADDON_BUILDER:
            self.builder_calls += 1
            return await super().invoke(frame)
        command = request.payload.get("command")
        if command == "status" and self.reserved_run_id is not None:
            self.requests.append(request)
            return {
                "runs": [
                    {
                        "run_id": self.reserved_run_id,
                        "state": "STARTING",
                        "starting_phase": "reserved",
                        "processes": [],
                    }
                ]
            }
        if command == "start":
            payload = json.loads(request.stdin)
            phase = payload.get("start_phase")
            if phase == "reserve":
                self.reserve_calls += 1
                if (
                    self.fail_phase == "reserve"
                    and self.attempt in self.fail_on_attempts
                ):
                    self.requests.append(request)
                    if callable(self.on_refusal):
                        self.on_refusal()
                    return {"error": "active_run_exists"}
                reply = await super().invoke(frame)
                self.reserved_run_id = str(request.payload["run_id"])
                return reply
            if phase == "commit":
                self.commit_calls += 1
                if (
                    self.fail_phase == "commit"
                    and self.attempt in self.fail_on_attempts
                ):
                    self.requests.append(request)
                    if callable(self.on_refusal):
                        self.on_refusal()
                    return {"error": "active_run_exists"}
                self.reserved_run_id = None
        if command == "stop":
            self.reserved_run_id = None
        return await super().invoke(frame)


class SupervisorBuildByteTests(unittest.TestCase):
    """P1 A: Windows supervisor byte 1 must decode real DZM1 frames and fail closed."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f2v4-nc26-p1a-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self._saved_shared_root = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.root)
        self.addCleanup(self._restore_shared_root)
        self.paths = (
            str(self.root / "mods" / "@Mod" / "Addons"),
            str(self.root / "temp" / "Mod"),
        )

    def _restore_shared_root(self) -> None:
        if self._saved_shared_root is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved_shared_root

    @staticmethod
    def _worker_frame(body: bytes) -> bytes:
        return native_broker_protocol.encode_request(
            native_broker_protocol.BrokerKind.PRIVATE_WORKER,
            {"request_sha256": hashlib.sha256(body).hexdigest()},
            stdin=body,
        )

    def test_r3a_real_dzm1_frame_returns_none_when_another_supervisor_holds_byte1(
        self,
    ) -> None:
        req = json.dumps(
            {"build": True, "shared_lock_root": str(self.root)}
        ).encode("utf-8")
        frame = self._worker_frame(req)

        other = server_cli.try_hold_supervisor_byte(*self.paths, root=self.root)
        self.assertIsInstance(other, list)
        self.assertTrue(other)
        try:
            self.assertIsNone(
                native_launcher_backend._supervisor_build_byte(
                    frame, build_paths=self.paths
                )
            )
        finally:
            server_cli.release_supervisor_byte(other)

        # Positive control: once byte 1 is free, the same real DZM1 frame takes it.
        held = native_launcher_backend._supervisor_build_byte(
            frame, build_paths=self.paths
        )
        self.assertIsInstance(held, list)
        self.assertTrue(held)
        try:
            self.assertIsNone(
                server_cli.try_hold_supervisor_byte(*self.paths, root=self.root)
            )
        finally:
            server_cli.release_supervisor_byte(held)

    def test_real_dzm1_build_frame_without_published_paths_fails_closed(self) -> None:
        req = json.dumps(
            {"build": True, "shared_lock_root": str(self.root)}
        ).encode("utf-8")
        frame = self._worker_frame(req)

        self.assertIsNone(native_launcher_backend._supervisor_build_byte(frame))

        # Control: a real DZM1 frame that explicitly says build=False returns [].
        no_build = json.dumps(
            {"build": False, "shared_lock_root": str(self.root)}
        ).encode("utf-8")
        no_build_frame = self._worker_frame(no_build)
        self.assertEqual(
            native_launcher_backend._supervisor_build_byte(
                no_build_frame, build_paths=self.paths
            ),
            [],
        )
        self.assertEqual(
            native_launcher_backend._supervisor_build_byte(no_build_frame), []
        )

    def test_unreadable_frames_fail_closed(self) -> None:
        req = json.dumps(
            {"build": True, "shared_lock_root": str(self.root)}
        ).encode("utf-8")
        valid_frame = self._worker_frame(req)
        tampered = bytearray(valid_frame)
        tampered[-1] ^= 0xFF
        lifecycle_frame = native_broker_protocol.encode_request(
            native_broker_protocol.BrokerKind.LIFECYCLE_CLI,
            {
                "command": "status",
                "launch_operation_id": None,
                "run_id": None,
            },
        )
        cases = (
            ("truncated_dzm1", b"DZM1truncated"),
            ("tampered_dzm1", bytes(tampered)),
            ("dzm1_non_json_stdin", self._worker_frame(b"not-json")),
            ("dzm1_json_array_stdin", self._worker_frame(b"[1,2,3]")),
            ("dzm1_non_worker_kind", lifecycle_frame),
            ("dzm1_non_bool_build", self._worker_frame(b'{"build":"yes"}')),
            ("raw_garbage", b"\x00\x01\x02\xff"),
            ("raw_broken_json", b"{broken"),
            ("empty", b""),
        )
        for label, raw in cases:
            with self.subTest(label=label):
                self.assertIsNone(
                    native_launcher_backend._supervisor_build_byte(
                        raw, build_paths=self.paths
                    )
                )


class BuildCompletedRealPathTests(unittest.IsolatedAsyncioTestCase):
    """P1 B: build_completed travels end-to-end from worker -> app_main -> tool -> server."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="f2v4-nc26-p1b-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.shared_root = self.root / "shared"
        self.shared_root.mkdir(parents=True, exist_ok=True)
        self._saved_shared_root = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.shared_root)
        self.addCleanup(self._restore_shared_root)

        self.dev_root = self.root / "ExampleMod_Suite"
        self.mods_root = self.root / "Mods"
        self.source = self.root / "ExampleMod"
        self.dev_root.mkdir(parents=True, exist_ok=True)
        self.mods_root.mkdir(parents=True, exist_ok=True)
        self.source.mkdir(parents=True, exist_ok=True)

        self.policy = dayz_test_request.RequestProjectPolicy(
            mod="ExampleMod",
            dev_root=str(self.dev_root),
            default_source=str(self.source),
            default_base_mods=("@CF", "@Dabs Framework"),
            mission_roots=(str(self.dev_root / "_server" / "mpmissions"),),
            mod_roots=(str(self.mods_root),),
        )
        self.app_main = _load_app_main()

        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            log_sink=lambda _message: None,
        )
        self.runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=self.runtime):
            self.mcp_app, _built = server.build_app(config)
        self.box = _Box()
        self.box.bind(self.runtime)
        self.runtime.lifecycle_status = AsyncMock(return_value={"runs": []})  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = AsyncMock(  # type: ignore[method-assign]
            return_value={"ready": {"ready": True, "reason": "ready"}}
        )
        self.runtime.lifecycle_focus = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]
        self.runtime.client_dumps_open = AsyncMock(return_value={})  # type: ignore[method-assign]
        self.runtime.client_dumps_bind = AsyncMock(return_value={})  # type: ignore[method-assign]
        self.runtime.reconcile_idle_session = AsyncMock(  # type: ignore[method-assign]
            return_value={"reconciled": False}
        )

        for target, value in (
            (
                "evaluate_steam_session",
                steam_preflight.SteamSessionResult(
                    error_code=None,
                    steam_registered_pid=1,
                    steam_live_pids=(1,),
                    remediation=steam_preflight.REMEDIATION,
                ),
            ),
            (
                "evaluate_prerun_desktop",
                mcp_capture.PrerunDesktopResult(
                    error_code=None,
                    desktop="unlocked",
                    mean_brightness=80.0,
                    nonblack_ratio=0.9,
                    waited_s=0.01,
                    remediation="",
                ),
            ),
            (
                "evaluate_display_idle",
                None,
            ),
            (
                "preflight_vpp_request",
                native_launcher_transaction.VppPreflightResult(
                    error_code=None,
                    missing=(),
                    warnings=(),
                    hint=native_launcher_transaction.VPP_PREFLIGHT_HINT,
                ),
            ),
        ):
            patcher = patch.object(dayz_test_tool, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        boot_patcher = patch.object(
            dayz_test_tool, "_collect_server_boot", new=AsyncMock(return_value=None)
        )
        boot_patcher.start()
        self.addCleanup(boot_patcher.stop)

        self.launches: list[dict[str, object]] = []
        self.worker_errors: list[dayz_test_worker.DayzTestWorkerError] = []
        self.emitted_terminals: list[dict[str, object]] = []
        self.tool_results: list[dict[str, object]] = []

    def _restore_shared_root(self) -> None:
        if self._saved_shared_root is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved_shared_root

    def _take_box(self, *, launch: bool = True) -> None:
        _claim_box(self.box.coordinator, _TAKER)
        if launch:
            self.box.runs = [dict(_TAKER_RUN)]

    async def _call_through_real_stack(
        self, broker: _ScenarioBroker, **arguments: object
    ) -> dict[str, object]:
        bundle = _Bundle(_sealed(self.policy))
        worker_runtime = bundle.validated_worker_runtime(
            self.policy.mod, self.policy.dev_root
        )
        real_execute = dayz_test_tool.execute_dayz_test_run

        async def recording_tool(client, **kwargs: object) -> dict[str, object]:
            self.launches.append(
                {key: kwargs[key] for key in ("build", "clean", "pack_only")}
            )
            broker.attempt = len(self.launches)
            result = await real_execute(client, **kwargs)
            self.tool_results.append(dict(result))
            return result

        async def run_real_worker(raw_request: bytes, **kwargs: object) -> int:
            await kwargs["execution_started_cb"]()
            incoming = json.loads(raw_request.decode("utf-8"))
            incoming["shared_lock_root"] = str(self.shared_root)
            parsed = dayz_test_request.parse_dayz_test_request(
                json.dumps(incoming, ensure_ascii=False).encode("utf-8"),
                policies=(self.policy,),
            )
            output = io.BytesIO()
            try:
                worker_result = await dayz_test_worker.execute_dayz_test_worker(
                    parsed.canonical_bytes,
                    request_sha256=parsed.sha256,
                    request_policies=(self.policy,),
                    runtime_policy=worker_runtime,
                    broker=broker,
                    readiness_probe=_ready,
                    has_binarizable_assets=lambda _source: False,
                )
            except dayz_test_worker.DayzTestWorkerError as error:
                self.worker_errors.append(error)
                with patch.object(
                    self.app_main.sys,
                    "stdout",
                    types.SimpleNamespace(buffer=output),
                ):
                    self.app_main._write_worker_terminal(
                        2,
                        error.run_id,
                        error.code,
                        error.cleanup_degraded,
                        error.attempt_run_id,
                        error.launch_operation_id,
                        error.attestation,
                        error.storage_recovery_reason,
                        error.storage_recovery_hint,
                        build_completed=error.build_completed is True,
                    )
                exit_code = 2
            else:
                with patch.object(
                    self.app_main.sys,
                    "stdout",
                    types.SimpleNamespace(buffer=output),
                ):
                    self.app_main._write_worker_terminal(
                        worker_result.exit_code,
                        worker_result.run_id,
                        None,
                        False,
                        attestation=worker_result.attestation,
                        build_completed=worker_result.build_completed,
                    )
                exit_code = worker_result.exit_code
            terminal_bytes = _unwrap_dzw1(output.getvalue())
            self.emitted_terminals.append(json.loads(terminal_bytes.decode("utf-8")))
            kwargs["output_sink"]("stdout", terminal_bytes)
            return exit_code

        with patch.object(
            server.dayz_test_tool, "execute_dayz_test_run", side_effect=recording_tool
        ), patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=bundle,
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=run_real_worker,
        ), _fast_box_wait():
            return _content_json(
                await self.mcp_app.call_tool(
                    "dayz_test_run",
                    {"project": "ExampleMod", "mode": "all", **arguments},
                )
            )

    @slow_test
    async def test_r3b_reserve_refusal_without_build_does_not_report_box_taken_during_build(
        self,
    ) -> None:
        broker = _ScenarioBroker(
            fail_phase="reserve",
            fail_on_attempts={1},
            on_refusal=self._take_box,
        )

        payload = await self._call_through_real_stack(
            broker, build=True, clean=True
        )

        self.assertEqual(broker.reserve_calls, 1)
        self.assertEqual(broker.builder_calls, 0)
        self.assertEqual(len(self.emitted_terminals), 1)
        self.assertIs(self.emitted_terminals[0]["build_completed"], False)
        self.assertIs(self.tool_results[0]["build_completed"], False)
        self.assertIs(payload["build_completed"], False)
        self.assertEqual(payload["error_code"], "active_run_exists")
        self.assertEqual(payload["reason"], "box_taken_before_launch")
        self.assertNotEqual(payload["reason"], "box_taken_during_build")
        self.assertEqual(
            payload["queue_offer"]["retry"],
            {"tool": "dayz_test_run", "same_args": True, "on_busy": "queue"},
        )

    @slow_test
    async def test_reserve_refusal_with_on_busy_queue_keeps_build_on_retry(
        self,
    ) -> None:
        refused = asyncio.Event()

        def take_on_reserve() -> None:
            self.box.runs = [dict(_TAKER_RUN)]
            refused.set()

        broker = _ScenarioBroker(
            fail_phase="reserve",
            fail_on_attempts={1},
            on_refusal=take_on_reserve,
        )

        async def free_once_requeued() -> None:
            await asyncio.wait_for(refused.wait(), timeout=5.0)
            await _until(
                lambda: self.box.joins >= 2,
                timeout_s=3.0,
                message="never re-joined",
            )
            self.box.runs = []

        payload, _freed = await asyncio.wait_for(
            asyncio.gather(
                self._call_through_real_stack(
                    broker,
                    build=True,
                    clean=True,
                    on_busy="queue",
                    wait_for_box_s=5.0,
                ),
                free_once_requeued(),
            ),
            timeout=10.0,
        )

        self.assertEqual(
            self.launches,
            [
                {"build": True, "clean": True, "pack_only": False},
                {"build": True, "clean": True, "pack_only": False},
            ],
        )
        self.assertEqual(broker.reserve_calls, 2)
        self.assertEqual(broker.builder_calls, 1)
        self.assertIs(self.emitted_terminals[0]["build_completed"], False)
        self.assertIs(self.emitted_terminals[1]["build_completed"], True)
        self.assertEqual(payload["status"], "succeeded")
        self.assertIs(payload["box_requeued"], True)

    @slow_test
    async def test_post_build_refusal_reports_box_taken_during_build_and_strips_rebuild_on_retry(
        self,
    ) -> None:
        # Without on_busy -> box_taken_during_build and retry disables build/clean/pack_only.
        broker_no_queue = _ScenarioBroker(
            fail_phase="commit",
            fail_on_attempts={1},
            on_refusal=self._take_box,
        )
        refused_payload = await self._call_through_real_stack(
            broker_no_queue, build=True, clean=True
        )

        self.assertEqual(broker_no_queue.builder_calls, 1)
        self.assertEqual(broker_no_queue.commit_calls, 1)
        self.assertEqual(len(self.worker_errors), 1)
        self.assertIs(self.worker_errors[0].build_completed, True)
        self.assertIs(self.emitted_terminals[0]["build_completed"], True)
        self.assertIs(self.tool_results[0]["build_completed"], True)
        self.assertIs(refused_payload["build_completed"], True)
        self.assertEqual(refused_payload["error_code"], "active_run_exists")
        self.assertEqual(refused_payload["reason"], "box_taken_during_build")
        self.assertEqual(
            refused_payload["queue_offer"]["retry"],
            {
                "tool": "dayz_test_run",
                "same_args": True,
                "on_busy": "queue",
                "build": False,
                "clean": False,
                "pack_only": False,
            },
        )
        # Worker ContextVar must not leak to the next execution.
        self.assertIs(dayz_test_worker._BUILD_COMPLETED.get(), False)

    @slow_test
    async def test_post_build_refusal_with_on_busy_queue_strips_rebuild_on_retry(
        self,
    ) -> None:
        # With on_busy="queue" -> re-enters FIFO and strips rebuild on retry.
        refused_event = asyncio.Event()

        def take_on_commit() -> None:
            self.box.runs = [dict(_TAKER_RUN)]
            refused_event.set()

        broker_queue = _ScenarioBroker(
            fail_phase="commit",
            fail_on_attempts={1},
            on_refusal=take_on_commit,
        )

        async def free_once_requeued() -> None:
            await asyncio.wait_for(refused_event.wait(), timeout=5.0)
            await _until(
                lambda: self.box.joins >= 2,
                timeout_s=3.0,
                message="never re-joined",
            )
            self.box.runs = []

        retried_payload, _freed = await asyncio.wait_for(
            asyncio.gather(
                self._call_through_real_stack(
                    broker_queue,
                    build=True,
                    clean=True,
                    on_busy="queue",
                    wait_for_box_s=5.0,
                ),
                free_once_requeued(),
            ),
            timeout=10.0,
        )

        self.assertEqual(
            self.launches,
            [
                {"build": True, "clean": True, "pack_only": False},
                {"build": False, "clean": False, "pack_only": False},
            ],
        )
        self.assertEqual(broker_queue.builder_calls, 1)
        self.assertIs(self.emitted_terminals[0]["build_completed"], True)
        self.assertIs(self.emitted_terminals[1]["build_completed"], False)
        self.assertIs(retried_payload["build_completed"], False)
        self.assertEqual(retried_payload["status"], "succeeded")
        self.assertIs(retried_payload["box_requeued"], True)
        self.assertIs(dayz_test_worker._BUILD_COMPLETED.get(), False)

    @slow_test
    async def test_absent_build_completed_reads_false_and_terminal_contract_validates_bool(
        self,
    ) -> None:
        # Terminal contract accepts explicit false and true, and rejects non-bool.
        run_id = "12345678-1234-4234-8234-1234567890ab"
        for ok_flag, exit_code, error_code, rid in (
            (True, 0, None, run_id),
            (False, 2, "active_run_exists", None),
        ):
            for completed in (False, True):
                body = json.dumps(
                    {
                        "build_completed": completed,
                        "cleanup_degraded": False,
                        "error_code": error_code,
                        "exit_code": exit_code,
                        "ok": ok_flag,
                        "run_id": rid,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                parsed = dayz_test_tool.parse_worker_terminal(body, b"", exit_code)
                self.assertIs(parsed.build_completed, completed)

        for bad_value in ("true", 1, None):
            bad_body = json.dumps(
                {
                    "build_completed": bad_value,
                    "cleanup_degraded": False,
                    "error_code": "active_run_exists",
                    "exit_code": 2,
                    "ok": False,
                    "run_id": None,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            with self.subTest(bad_value=bad_value):
                with self.assertRaisesRegex(
                    dayz_test_tool.DayzTestToolError, "terminal_invalid"
                ):
                    dayz_test_tool.parse_worker_terminal(bad_body, b"", 2)

        # Direct r3b check: an answer dict missing build_completed never falls back to bool(build).
        real_execute = dayz_test_tool.execute_dayz_test_run
        bundle = _Bundle(_sealed(self.policy))
        worker_runtime = bundle.validated_worker_runtime(
            self.policy.mod, self.policy.dev_root
        )
        broker = _ScenarioBroker(
            fail_phase="reserve",
            fail_on_attempts={1},
            on_refusal=self._take_box,
        )

        async def strip_key_from_real_tool(client, **kwargs: object) -> dict[str, object]:
            broker.attempt = 1
            result = await real_execute(client, **kwargs)
            self.assertIs(result["build_completed"], False)
            result.pop("build_completed", None)
            return result

        async def run_worker_only(raw_request: bytes, **kwargs: object) -> int:
            await kwargs["execution_started_cb"]()
            incoming = json.loads(raw_request.decode("utf-8"))
            incoming["shared_lock_root"] = str(self.shared_root)
            parsed = dayz_test_request.parse_dayz_test_request(
                json.dumps(incoming, ensure_ascii=False).encode("utf-8"),
                policies=(self.policy,),
            )
            output = io.BytesIO()
            try:
                await dayz_test_worker.execute_dayz_test_worker(
                    parsed.canonical_bytes,
                    request_sha256=parsed.sha256,
                    request_policies=(self.policy,),
                    runtime_policy=worker_runtime,
                    broker=broker,
                    readiness_probe=_ready,
                    has_binarizable_assets=lambda _source: False,
                )
            except dayz_test_worker.DayzTestWorkerError as error:
                with patch.object(
                    self.app_main.sys,
                    "stdout",
                    types.SimpleNamespace(buffer=output),
                ):
                    self.app_main._write_worker_terminal(
                        2,
                        error.run_id,
                        error.code,
                        error.cleanup_degraded,
                        error.attempt_run_id,
                        error.launch_operation_id,
                        error.attestation,
                        error.storage_recovery_reason,
                        error.storage_recovery_hint,
                        build_completed=error.build_completed is True,
                    )
                kwargs["output_sink"]("stdout", _unwrap_dzw1(output.getvalue()))
                return 2
            raise AssertionError("expected reserve refusal")

        with patch.object(
            server.dayz_test_tool,
            "execute_dayz_test_run",
            side_effect=strip_key_from_real_tool,
        ), patch.object(
            dayz_test_tool, "open_approved_launcher", return_value=_Opened()
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "load_verified_bundle",
            return_value=bundle,
        ), patch.object(
            dayz_test_tool.secure_launcher,
            "execute_secure_launcher_request",
            side_effect=run_worker_only,
        ), _fast_box_wait():
            payload = _content_json(
                await self.mcp_app.call_tool(
                    "dayz_test_run",
                    {
                        "project": "ExampleMod",
                        "mode": "all",
                        "build": True,
                        "clean": True,
                    },
                )
            )

        self.assertEqual(payload["reason"], "box_taken_before_launch")
        self.assertNotIn("build", payload["queue_offer"]["retry"])


if __name__ == "__main__":
    unittest.main()
