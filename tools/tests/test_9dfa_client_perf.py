"""9dfa: server_perf(peer="client") measures client frame rate via client_perf.

Covers:
- P1: server_perf() without peer sends server_perf to peer "server" with today's args.
- P2: server_perf(peer="client") sends client_perf to peer "client" and returns
  avg_fps, min_fps, insufficient_samples, peer="client", without counts.
- N1: peer="otro" (or any unknown peer) raises bad_args without enqueueing.
- N2: peer="client" with window_s 0.5 or 61 raises bad_args without enqueueing.
- N3: client_perf with insufficient_samples drops avg_fps and min_fps.
- N4: a client PBO without client_perf capability returns bridge_capability_missing.
- Enforce contract: IsClientPerfReady (translated line-for-line from MCPClientBridge.c),
  DispatchClientPerf, PostClientPerfSuccess, O(1) hot path, lease_close / HasExclusiveJob
  exemptions, and capability mask / bridge version pins.
"""
from __future__ import annotations

import copy
import math
import re
import types
import unittest
from unittest.mock import AsyncMock, patch

from dayz_mcp import bridge_readiness, loopback, result_prune, server
from dayz_mcp.bridge_readiness import (
    CLIENT_CAPABILITY_BITS,
    EXPECTED_SERVER_ARG_CONTRACT_HASH,
    encode_capability_mask,
    parse_capability_mask,
)
from dayz_mcp.core import EXPECTED_BRIDGE_VERSION
from dayz_mcp.server import (
    DEFAULT_TOOL_TIMEOUT_S,
    SERVER_PERF_SLACK_S,
    SERVER_PERF_WINDOW_MAX_S,
    SERVER_PERF_WINDOW_MIN_S,
    ServerConfig,
    ToolError,
    build_app,
)
from dayz_mcp.session_coordination import (
    READ_ONLY_COMMANDS,
    SessionCoordinator,
    command_requires_lease,
)
from tests._addon_paths import addon_root
from tests.bridge_client_capabilities_helpers import announced_caps, dispatch_census
from tests.fence_helpers import (
    INST_CLIENT,
    PID_CLIENT,
    bind_both_peers,
    bound_queue,
)
from tests.mcp_helpers import _content_json


SCRIPTS = addon_root() / "scripts" / "5_Mission"
CLIENT_BRIDGE_PATH = SCRIPTS / "MCPClientBridge.c"
JOB_RUNNER_PATH = SCRIPTS / "MCPJobRunner.c"
MESSAGES_PATH = SCRIPTS / "MCPMessages.c"

_COMMENT_OR_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*[\s\S]*?\*/')
_FLOAT_CONST = re.compile(r"protected const float (\w+) = (-?[0-9.]+);")
_ENFORCE_LOCAL = re.compile(r"(?:int|float|bool|vector)\s+(\w+)(?:\s*=\s*(.+))?;")
_ENFORCE_HEADER = re.compile(r"(if|while) \((.+)\)")

IDENTITY = {
    "platform": "codex",
    "pid": 12,
    "ppid": 1,
    "started_at_utc": "2026-12-31T00:00:00Z",
    "session_id": "R-9dfa",
    "task_label": "client-perf",
}


class _EnforceMath:
    Floor = staticmethod(math.floor)


def _block_after(source: str, start: int) -> str:
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1 : index]
    raise AssertionError(f"unterminated block at offset {start}")


def _without_comments(source: str) -> str:
    def replace(match: re.Match[str]) -> str:
        text = match.group(0)
        return text if text.startswith('"') else re.sub(r"[^\n]", " ", text)

    return _COMMENT_OR_STRING.sub(replace, source)


def _method_code(source: str, name: str, modifier: str = "protected") -> str:
    clean = _without_comments(source)
    pattern = (
        rf"\b{re.escape(modifier)}\s+[\w<>]+\s+{re.escape(name)}\("
        if modifier
        else rf"\b[\w<>]+\s+{re.escape(name)}\("
    )
    found = list(re.finditer(pattern, clean))
    if len(found) != 1:
        raise AssertionError(f"{name} is declared {len(found)} times")
    return _block_after(clean, found[0].end())


def _python_expression(text: str) -> str:
    text = text.replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"!(?!=)", " not ", text)
    return re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", text))


def _translate_perf_method(source: str, name: str, **names: object):
    clean = _without_comments(source)
    found = list(re.finditer(rf"\bprotected\s+\w+\s+{re.escape(name)}\(([^)]*)\)", clean))
    if len(found) != 1:
        raise AssertionError(f"{name} is declared {len(found)} times")
    params = [part.split()[-1] for part in found[0].group(1).split(",") if part.strip()]
    lines = [f"def {name}({', '.join(params)}):"]
    depth = 1
    for raw in _block_after(clean, found[0].end()).splitlines():
        line = raw.strip()
        if line in ("", "{"):
            continue
        if line == "}":
            depth -= 1
            continue
        indent = "    " * depth
        header = _ENFORCE_HEADER.fullmatch(line)
        local = _ENFORCE_LOCAL.fullmatch(line)
        if header:
            lines.append(f"{indent}{header.group(1)} {_python_expression(header.group(2))}:")
            depth += 1
        elif local:
            value = local.group(2)
            lines.append(f"{indent}{local.group(1)} = {_python_expression(value) if value else 0}")
        elif line.startswith("return ") and line.endswith(";"):
            lines.append(f"{indent}return {_python_expression(line[len('return '):-1])}")
        elif re.fullmatch(r"[\w.]+ = .+;", line):
            target, value = line[:-1].split(" = ", 1)
            lines.append(f"{indent}{target} = {_python_expression(value)}")
        else:
            raise AssertionError(f"{name}: no translation for {line!r}")
    namespace: dict[str, object] = {"Math": _EnforceMath, **names}
    namespace.update((constant, float(value)) for constant, value in _FLOAT_CONST.findall(source))
    exec("\n".join(lines), namespace)
    return namespace[name]


def _bound_client_state() -> loopback.ServerState:
    state = loopback.ServerState(key="k")
    state.daemon_generation = "gen-9dfa"
    state.install_bound_peer(
        instance=INST_CLIENT, role="client", pid=PID_CLIENT, run_id="run-9dfa"
    )
    return state


def _poll_client(
    state: loopback.ServerState,
    *,
    caps: str | None = None,
    cm: str | None = None,
):
    return state.record_poll(
        "client",
        f"{EXPECTED_BRIDGE_VERSION}~1.30.0",
        instance=INST_CLIENT,
        source_pid=PID_CLIENT,
        caps=caps,
        cm=cm,
    )


class ClientPerfToolTest(unittest.IsolatedAsyncioTestCase):
    """P1, P2, N1, N2, N3 at the MCP tool surface."""

    def setUp(self) -> None:
        self.app, self.runtime = build_app(
            ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )

    async def _call(self, bridge_answer: dict[str, object], **arguments: object):
        call = AsyncMock(return_value=bridge_answer)
        with patch.object(self.runtime, "call_bridge", new=call):
            result = _content_json(await self.app.call_tool("server_perf", dict(arguments)))
        return result, call

    async def _refused(self, arguments: dict[str, object]) -> str:
        call = AsyncMock(return_value={"ok": 1})
        with patch.object(self.runtime, "call_bridge", new=call):
            with self.assertRaises(ToolError) as raised:
                await self.app.call_tool("server_perf", arguments)
        call.assert_not_awaited()
        return str(raised.exception)

    async def test_p1_default_peer_sends_server_perf_to_server(self) -> None:
        counts = {"players": 1, "ai": 0, "infected": 5, "animals": 0, "vehicles": 1, "items": 100}
        answer = {
            "ok": 1,
            "avg_fps": 60.0,
            "min_fps": 58,
            "insufficient_samples": 0,
            "counts": dict(counts),
        }
        result, call = await self._call(dict(answer))
        call.assert_awaited_once_with(
            "server_perf",
            {"window_s": 10.0},
            "server",
            max(DEFAULT_TOOL_TIMEOUT_S, 10.0 + SERVER_PERF_SLACK_S),
        )
        self.assertEqual(result, answer)
        self.assertNotIn("peer", result)

    async def test_p2_client_peer_sends_client_perf_without_counts(self) -> None:
        answer = {
            "ok": 1,
            "avg_fps": 94.5,
            "min_fps": 88,
            "insufficient_samples": 0,
        }
        handed = copy.deepcopy(answer)
        result, call = await self._call(answer, peer="client", window_s=5.0)
        call.assert_awaited_once_with(
            "client_perf",
            {"window_s": 5.0},
            "client",
            max(DEFAULT_TOOL_TIMEOUT_S, 5.0 + SERVER_PERF_SLACK_S),
        )
        self.assertEqual(result["avg_fps"], 94.5)
        self.assertEqual(result["min_fps"], 88)
        self.assertEqual(result["insufficient_samples"], 0)
        self.assertEqual(result["peer"], "client")
        self.assertNotIn("counts", result)
        # Input dict from call_bridge is never mutated.
        self.assertEqual(answer, handed)

    async def test_p2_client_peer_drops_any_counts_field_and_preserves_errors(self) -> None:
        with_counts = {
            "ok": 1,
            "avg_fps": 72.0,
            "min_fps": 65,
            "insufficient_samples": 0,
            "counts": {},
        }
        result, _call = await self._call(with_counts, peer="client")
        self.assertNotIn("counts", result)
        self.assertEqual(result["peer"], "client")

        # Fail-fast game_not_ready envelope passes through untouched.
        not_ready = {
            "ok": False,
            "error": "game_not_ready:reason=client_not_polling",
            "reason": "client_not_polling",
        }
        early, _call = await self._call(dict(not_ready), peer="client")
        self.assertEqual(early, not_ready)

    async def test_n1_invalid_peer_is_bad_args_without_enqueueing(self) -> None:
        for bad_peer in ("otro", "", "Client", "SERVER", "both"):
            with self.subTest(peer=bad_peer):
                text = await self._refused({"peer": bad_peer})
                self.assertIn("bad_args", text)
                self.assertIn("peer", text)

    async def test_n2_client_peer_out_of_range_window_is_bad_args_without_enqueueing(self) -> None:
        for bad_window in (0.5, 61, 61.0, 0.0, -2.0, math.nan, math.inf):
            with self.subTest(window_s=bad_window):
                text = await self._refused({"peer": "client", "window_s": bad_window})
                self.assertIn("bad_args", text)
                self.assertIn("window_s", text)

    async def test_n3_client_perf_insufficient_samples_drops_rates(self) -> None:
        bridge_answer = {
            "ok": 1,
            "avg_fps": 0.0,
            "min_fps": 0,
            "insufficient_samples": 1,
        }
        handed = copy.deepcopy(bridge_answer)
        result, call = await self._call(bridge_answer, peer="client", window_s=1.0)
        call.assert_awaited_once_with(
            "client_perf",
            {"window_s": 1.0},
            "client",
            max(DEFAULT_TOOL_TIMEOUT_S, 1.0 + SERVER_PERF_SLACK_S),
        )
        self.assertNotIn("avg_fps", result)
        self.assertNotIn("min_fps", result)
        self.assertNotIn("counts", result)
        self.assertEqual(result["insufficient_samples"], 1)
        self.assertEqual(result["peer"], "client")
        self.assertEqual(bridge_answer, handed)


class ClientPerfIngressAndCapabilityTest(unittest.TestCase):
    """N4 + lease partition + wire validation + result_prune contract."""

    def test_client_perf_is_a_lease_free_client_read(self) -> None:
        self.assertIn("client_perf", loopback.CLIENT_COMMANDS)
        self.assertNotIn("client_perf", loopback.SERVER_COMMANDS)
        self.assertNotIn("client_perf", loopback.EXEC_COMMANDS)
        self.assertEqual(loopback.peer_for_command("client_perf"), "client")
        self.assertIn("client_perf", READ_ONLY_COMMANDS)
        self.assertFalse(command_requires_lease("client_perf"))
        self.assertNotIn("client_perf", loopback.LIVE_ALLOWED_COMMANDS)
        self.assertEqual(
            loopback._CLIENT_ANNOUNCED_COMMANDS.get("client_perf"),
            "bridge_capability_missing",
        )

    def test_client_perf_cannot_go_to_server_peer(self) -> None:
        state = loopback.ServerState("test-key")
        bind_both_peers(state)
        self.assertEqual(
            state.enqueue_command("client_perf", {"window_s": 5.0}, peer="server"),
            (400, {"error": "bad_peer"}),
        )

    def test_session_without_lease_can_enqueue_client_perf(self) -> None:
        events: list[dict[str, object]] = []
        state = _bound_client_state()
        self.assertEqual(_poll_client(state, cm="1.7ffffffffffff")[0], 200)
        state.coordination = SessionCoordinator(
            token_fn=lambda: "token",
            id_fn=lambda: "lease",
            audit=lambda event: events.append(event) or True,
            cleanup=lambda session, lease, reason, active: state.cleanup_owner(
                session, lease, reason, active
            ),
        )
        status, body = state.enqueue_command(
            "client_perf", {"window_s": 5.0}, peer="client", identity_payload=IDENTITY
        )
        self.assertEqual((status, body.get("cmd")), (200, "client_perf"), body)
        self.assertEqual([e.get("decision") for e in events], ["read"])

    def test_n4_pbo_without_client_perf_capability_answers_bridge_capability_missing(self) -> None:
        # Both a legacy 50-bit cm= mask (pre-9dfa PBO) and a caps= string
        # omitting client_perf must refuse at enqueue before minting an id.
        legacy_mask = "1.3ffffffffffff"
        reduced_caps = ",".join(
            name for name in sorted(CLIENT_CAPABILITY_BITS) if name != "client_perf"
        )
        for label, kwargs in (("cm_50bit", {"cm": legacy_mask}), ("caps_without", {"caps": reduced_caps})):
            with self.subTest(form=label):
                state = _bound_client_state()
                self.assertEqual(_poll_client(state, **kwargs)[0], 200)
                before = state._next_id
                status, body = state.enqueue_command(
                    "client_perf", {"window_s": 10.0}, peer="client"
                )
                self.assertEqual((status, body), (409, {"error": "bridge_capability_missing"}))
                self.assertEqual(state._next_id, before)
                self.assertEqual(bound_queue(state, "client"), [])

    def test_n4_capability_lost_before_delivery_discards_client_perf(self) -> None:
        state = _bound_client_state()
        self.assertEqual(_poll_client(state, cm="1.7ffffffffffff")[0], 200)
        status, body = state.enqueue_command(
            "client_perf", {"window_s": 10.0}, peer="client"
        )
        self.assertEqual(status, 200, body)
        # Re-poll with a 50-bit mask lacking client_perf: delivery discards it.
        status, polled = _poll_client(state, cm="1.3ffffffffffff")
        self.assertEqual(status, 200)
        self.assertEqual(polled["commands"], [])
        stored = state.take_result(body["id"])
        self.assertEqual(stored["error"], "bridge_capability_missing")

    def test_client_perf_with_capability_enqueues_exact_wire_args(self) -> None:
        state = _bound_client_state()
        self.assertEqual(_poll_client(state, cm="1.7ffffffffffff")[0], 200)
        status, body = state.enqueue_command(
            "client_perf", {"window_s": 10.0}, peer="client"
        )
        self.assertEqual(status, 200, body)
        queued = [
            {key: value for key, value in item.items() if key != "_broker_pin"}
            for item in bound_queue(state, "client")
        ]
        self.assertEqual(queued, [{"id": body["id"], "cmd": "client_perf", "args": {"window_s": 10.0}}])

    def test_result_prune_keeps_perf_scalars_and_drops_empty_counts_for_client_perf(self) -> None:
        wire = {
            "ok": 1,
            "avg_fps": 0.0,
            "min_fps": 0,
            "insufficient_samples": 1,
            "counts": {},
            "points": [],
        }
        pruned = result_prune.prune_unfilled_fields("client_perf", dict(wire))
        self.assertEqual(
            pruned,
            {"ok": 1, "avg_fps": 0.0, "min_fps": 0, "insufficient_samples": 1},
        )
        self.assertNotIn("counts", pruned)
        self.assertNotIn("points", pruned)

    def test_capability_bit_50_and_bridge_version_pin(self) -> None:
        self.assertEqual(CLIENT_CAPABILITY_BITS[50], "client_perf")
        self.assertEqual(
            parse_capability_mask("client", "1.4000000000000"),
            (("client_perf",), "ok"),
        )
        self.assertEqual(
            encode_capability_mask("client", CLIENT_CAPABILITY_BITS),
            "1.7ffffffffffff",
        )
        self.assertEqual(EXPECTED_SERVER_ARG_CONTRACT_HASH, "934a5eee9ea6ef82")
        self.assertIn(
            'const string MCP_BRIDGE_VERSION = "13";',
            MESSAGES_PATH.read_text(encoding="utf-8"),
        )


class ClientPerfEnforceTest(unittest.TestCase):
    """Static and translated-Enforce checks on MCPClientBridge.c and MCPJobRunner.c."""

    def setUp(self) -> None:
        self.client_source = CLIENT_BRIDGE_PATH.read_text(encoding="utf-8")
        self.runner_source = JOB_RUNNER_PATH.read_text(encoding="utf-8")

    def test_caps_dispatch_and_bounds_match_python(self) -> None:
        caps = announced_caps(self.client_source)
        self.assertIn("client_perf", caps)
        self.assertEqual(caps, sorted(caps))
        self.assertIn("client_perf", dispatch_census(self.client_source))
        self.assertIn('CLIENT_POLL_CAPS_MASK = "1.7ffffffffffff";', self.client_source)
        constants = {name: float(value) for name, value in _FLOAT_CONST.findall(self.client_source)}
        self.assertEqual(constants["CLIENT_PERF_WINDOW_MIN_S"], SERVER_PERF_WINDOW_MIN_S)
        self.assertEqual(constants["CLIENT_PERF_WINDOW_MAX_S"], SERVER_PERF_WINDOW_MAX_S)
        self.assertEqual(constants["CLIENT_PERF_JOB_SLACK_S"], 5.0)

    def test_dispatch_validates_and_queues_client_perf_job(self) -> None:
        code = _method_code(self.client_source, "DispatchClientPerf")
        self.assertEqual(set(re.findall(r'result\.error = "(\w+)"', code)), {"bad_args", "busy"})
        self.assertIn("!IsFiniteFloat(command.args.window_s)", code)
        self.assertIn("command.args.window_s < CLIENT_PERF_WINDOW_MIN_S", code)
        self.assertIn("command.args.window_s > CLIENT_PERF_WINDOW_MAX_S", code)
        self.assertIn('job.kind = "client_perf";', code)
        self.assertIn("m_JobRunner.AddJob(job);", code)

    def test_is_client_perf_ready_matches_server_algorithm_and_is_allocation_free(self) -> None:
        ready_hook = _method_code(self.client_source, "MCP_IsJobReady", modifier="override")
        self.assertIn('job.kind == "client_perf"', ready_hook)
        self.assertIn("return IsClientPerfReady(job);", ready_hook)

        code = _method_code(self.client_source, "IsClientPerfReady")
        # O(1) hot path: no allocations, no string literals, no FPS API.
        self.assertNotIn("new ", code)
        self.assertNotIn('"', code)
        self.assertNotRegex(code, r"(?i)\bget\w*fps\b")

        clock = types.SimpleNamespace(now=0.0)
        game = types.SimpleNamespace(GetTickTime=lambda: clock.now)
        ready = _translate_perf_method(self.client_source, "IsClientPerfReady", GetGame=lambda: game)

        # Case 1: 10 frames in [0, 1), 2 in [1, 2), partial third second dropped.
        job = types.SimpleNamespace(
            phase=0,
            sample_s_target=2.5,
            sample_start_s=0.0,
            perf_frames=0,
            perf_second=0,
            perf_second_frames=0,
            perf_whole_seconds=0,
            perf_min_frames=0,
            perf_measured_s=0.0,
        )
        times = [tenth / 10 for tenth in range(10)] + [1.0, 1.5, 2.0, 2.5]
        answers = []
        for now in times:
            clock.now = now
            answers.append(ready(job))
        self.assertEqual(answers, [False] * 13 + [True])
        self.assertEqual((job.perf_whole_seconds, job.perf_min_frames), (2, 2))
        self.assertEqual((job.perf_frames, job.perf_measured_s), (13, 2.5))

        # Case 2: fewer than 2 frames across the window -> perf_frames == 1 (insufficient).
        sparse = types.SimpleNamespace(
            phase=0,
            sample_s_target=1.0,
            sample_start_s=0.0,
            perf_frames=0,
            perf_second=0,
            perf_second_frames=0,
            perf_whole_seconds=0,
            perf_min_frames=0,
            perf_measured_s=0.0,
        )
        clock.now = 10.0
        self.assertFalse(ready(sparse))
        clock.now = 11.2
        self.assertTrue(ready(sparse))
        self.assertEqual(sparse.perf_frames, 1)

    def test_post_client_perf_success_omits_counts_and_gates_rates(self) -> None:
        success_hook = _method_code(self.client_source, "MCP_PostJobSuccess", modifier="override")
        self.assertIn('if (job.kind == "client_perf")', success_hook)
        self.assertIn("PostClientPerfSuccess(job);", success_hook)

        code = _method_code(self.client_source, "PostClientPerfSuccess")
        self.assertNotIn("counts", code)
        self.assertNotRegex(code, r"(?i)\bget\w*fps\b")
        self.assertIn(
            "result.insufficient_samples = (job.perf_whole_seconds == 0 || job.perf_frames < 2);",
            code,
        )
        self.assertIn("result.avg_fps = frames / job.perf_measured_s;", code)
        self.assertIn("result.min_fps = job.perf_min_frames;", code)
        self.assertIn("result.ok = true;", code)
        self.assertIn("PostResult(result);", code)

    def test_lifecycle_exempts_client_perf_from_lease_close_and_exclusive_jobs(self) -> None:
        abort_body = _method_code(self.runner_source, "AbortAll", modifier="")
        self.assertIn('job.kind != "client_perf"', abort_body)
        self.assertNotIn('job.kind != "lease_close"', abort_body)

        census_body = _method_code(self.client_source, "BuildLeaseCloseCensus")
        self.assertIn(
            'm_JobRunner.CountExcluding("lease_close") - m_JobRunner.CountOfKind("client_perf") > 0',
            census_body,
        )

        exclusive_body = _method_code(self.client_source, "HasExclusiveJob")
        self.assertIn('m_JobRunner.CountOfKind("client_perf")', exclusive_body)

    def test_a_second_measurement_is_busy_before_a_job_is_queued(self) -> None:
        code = _method_code(self.client_source, "DispatchClientPerf")
        guard = code.index('m_JobRunner.CountOfKind("client_perf") > 0')
        self.assertLess(guard, code.index("new MCPJob()"))
        self.assertIn('result.error = "busy";', code[guard:code.index("new MCPJob()")])

    def test_shutdown_posts_client_perf_timeout_before_the_sink_goes(self) -> None:
        code = _method_code(self.client_source, "Shutdown", modifier="")
        clean = code
        abort = clean.index('m_JobRunner.AbortKind(this, "client_perf");')
        self.assertLess(abort, clean.index("m_RestSink.Disconnect();"))
        runner = _method_code(self.runner_source, "AbortKind", modifier="")
        self.assertIn("job.kind == kind", runner)
        self.assertIn("owner.MCP_PostJobTimeout(aborted);", runner)
        self.assertIn("m_Jobs.Remove(ids.Get(i));", runner)


if __name__ == "__main__":
    unittest.main()
