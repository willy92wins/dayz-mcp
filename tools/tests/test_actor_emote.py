"""actor_emote (inbox 36fa): catalog, wait, admission and the client bridge contract."""

from __future__ import annotations

import functools
import math
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp.core import EXPECTED_BRIDGE_VERSION
from dayz_mcp import loopback, result_prune, server
from dayz_mcp.bridge_errors import _bridge_error
from dayz_mcp.session_coordination import READ_ONLY_COMMANDS, command_requires_lease
from tests._addon_paths import addon_root
from tests.bridge_client_capabilities_helpers import _method_body
from tests.enforce_subset_helpers import EnforceString, declared_fields, method_body, translate
from tests.fence_helpers import (
    INST_CLIENT,
    PID_CLIENT,
    bind_both_peers,
    bound_queue,
    poll_census_query,
)
from tests._tiers import slow_test


COMMAND = "actor_emote"
CLIENT_BRIDGE = addon_root() / "scripts" / "5_Mission" / "MCPClientBridge.c"
EMOTE_HELPER = addon_root() / "scripts" / "4_World" / "MCP_Emote.c"
MESSAGES = addon_root() / "scripts" / "5_Mission" / "MCPMessages.c"
RUNNER = addon_root() / "scripts" / "5_Mission" / "MCPJobRunner.c"
OLDER_CLIENT_CAPS = "camera_get,key_press,player_respawn,ui_dialog"
WIRE = {"emote": "greeting", "wait_s": 10.0}


def _tool_error_text(exc: BaseException) -> str:
    text = str(exc)
    nested = getattr(exc, "exceptions", None)
    if nested:
        text = text + " " + str(nested)
    return text


def _strip_comments(source: str) -> str:
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)


def _in_order(test: unittest.TestCase, body: str, *tokens: str) -> None:
    positions = []
    for token in tokens:
        test.assertIn(token, body)
        positions.append(body.index(token))
    test.assertEqual(positions, sorted(positions), tokens)


def _client_state(caps: str | None) -> loopback.ServerState:
    state = loopback.ServerState("test-key")
    bind_both_peers(state)
    if caps is not None:
        state.record_poll(
            "client", f"{EXPECTED_BRIDGE_VERSION}~1.29", instance=INST_CLIENT, source_pid=PID_CLIENT, caps=caps
        )
    return state


class ActorEmoteToolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.app, self.runtime = server.build_app(
            server.ServerConfig(key="test-key", port=0, log_sink=lambda _message: None)
        )
        self.tool = self.app._tool_manager.get_tool(COMMAND)

    async def _call(self, arguments: dict, reply: dict | None = None) -> tuple[tuple, dict]:
        answer = dict(reply or {"ok": 1, "emote_state": "finished"})
        with patch.object(self.runtime, "call_bridge", new=AsyncMock(return_value=answer)) as call:
            result = await self.app.call_tool(COMMAND, arguments)
        call.assert_awaited_once()
        return call.await_args.args, result

    async def _refused(self, arguments: dict) -> str:
        with patch.object(self.runtime, "call_bridge", new=AsyncMock(return_value={"ok": 1})) as call:
            with self.assertRaises(Exception) as caught:
                await self.app.call_tool(COMMAND, arguments)
        call.assert_not_awaited()
        return _tool_error_text(caught.exception)

    def test_closed_schema_with_one_required_name(self) -> None:
        self.assertIsNotNone(self.tool)
        parameters = self.tool.parameters
        self.assertEqual(set(parameters["properties"]), {"emote", "wait_s", "object_id", "timeout_s"})
        self.assertEqual(parameters.get("required"), ["emote"])
        self.assertIs(parameters.get("additionalProperties"), False)
        self.assertIn(COMMAND, server._CLOSED_SCHEMA_TOOLS)

    def test_lease_verb_and_not_read_only(self) -> None:
        self.assertTrue(command_requires_lease(COMMAND))
        self.assertNotIn(COMMAND, READ_ONLY_COMMANDS)
        self.assertTrue(self.tool.description.startswith(server.LEASE_TOOL_LINE))
        for code in (
            "no_player",
            "no_emote_manager",
            "emote_rejected",
            "no_emote_playing",
            "emote_timed_out",
            "bridge_capability_missing",
        ):
            self.assertIn(code, self.tool.description)
        for part in (
            "emote_rejected when an emote is already playing, still requested or the player "
            "surrendered (IsEmotePlaying(); end a playing one first), when another actor_emote "
            "is still watching its own, end included",
            "watches EmoteManager.m_bEmoteIsPlaying, which a request still pending does not set",
            "A looping emote (greeting, sita, salute...) answers started and plays until "
            "emote='end'; on a member a static pose also ends by itself about wait_s "
            "after it starts (Expansion's autoCancel); temporary gestures are not "
            "cancelled; a one-time one (nod, clap, shrug...) answers finished when it "
            "ends within wait_s.",
            "Without object_id, only the local player.",
            "or for end the emote still plays (the end may not have been sent:",
            "no_emote_playing for end while no emote plays",
            "rps_s, nod, shake, shrug, or end,",
            "sent at the first client tick past wait_s",
            "What the client sees after wait_s changes nothing.",
            "A call that times out or is cancelled after the client received it still runs: "
            "the emote is not stopped.",
            # 36fa.
            "reason=is_emote_playing, can_play_emote or can_play_emote_client_check, and adds "
            "stance= to observed=",
            "rps_r, rps_p and rps_s play standing only",
            "dabbing does not exist in DayZ 1.30",
        ):
            self.assertIn(part, self.tool.description)
        # dabbing stays on the list: a later DayZ may register it again.
        self.assertIn("dabbing", loopback.ACTOR_EMOTES)
        self.assertIn(", dabbing,", self.tool.description)
        for name in ("surrender", "vomit"):
            self.assertNotIn(f", {name},", self.tool.description)

    async def test_wire_goes_to_the_client_with_wait_s(self) -> None:
        args, _result = await self._call({"emote": "greeting"})
        self.assertEqual(args, (COMMAND, {"emote": "greeting", "wait_s": 10.0}, "client", 15.0))
        args, _result = await self._call({"emote": "end", "wait_s": 2})
        self.assertEqual(args[1], {"emote": "end", "wait_s": 2.0})
        self.assertIsInstance(args[1]["wait_s"], float)

    @slow_test
    async def test_transport_wait_is_extended_by_wait_s(self) -> None:
        for arguments, expected in (
            ({"emote": "sita", "wait_s": 30.0}, 30.0 + loopback.ACTOR_EMOTE_WAIT_SLACK_S),
            ({"emote": "sita", "wait_s": 12.0, "timeout_s": 15.0}, 17.0),
            ({"emote": "sita", "wait_s": 5.0, "timeout_s": 60.0}, 60.0),
            ({"emote": "sita", "wait_s": 0.5}, 15.0),
        ):
            with self.subTest(arguments=arguments):
                args, _result = await self._call(arguments)
                self.assertEqual(args[3], expected)
        self.assertEqual(loopback.ACTOR_EMOTE_WAIT_SLACK_S, 5.0)

    async def test_unknown_emote_is_bad_args_listing_every_allowed_name(self) -> None:
        for emote in ("nope", "Greeting", "ID_EMOTE_GREETING", "suicide", "debug", "surrender", "vomit", ""):
            with self.subTest(emote=emote):
                text = await self._refused({"emote": emote})
                self.assertIn(f"bad_args: emote {emote!r} must be one of", text)
                listed = text.split("must be one of ", 1)[1]
                for name in (*loopback.ACTOR_EMOTES, loopback.ACTOR_EMOTE_END):
                    self.assertRegex(listed, rf"(^|, ){re.escape(name)}(,|$|\s)")

    @slow_test
    async def test_wait_s_out_of_range_or_not_finite_is_bad_args(self) -> None:
        for wait_s in (0.0, 0.49, 30.01, 31, -1.0, math.nan, math.inf):
            with self.subTest(wait_s=wait_s):
                text = await self._refused({"emote": "greeting", "wait_s": wait_s})
                self.assertIn("bad_args: wait_s", text)
                self.assertIn("[0.5, 30]", text)

    @slow_test
    async def test_extra_keys_and_wrong_types_never_reach_the_bridge(self) -> None:
        for arguments, part in (
            ({"emote": "greeting", "uid": "4"}, "unexpected arguments: uid"),
            ({"emote": "greeting", "timeout": 4}, "unexpected arguments: timeout"),
            ({"emote": "greeting", "wait_s": True}, "wait_s"),
            ({"emote": 1}, "emote"),
            ({}, "emote"),
        ):
            with self.subTest(arguments=arguments):
                self.assertIn(part, await self._refused(arguments))

    async def test_times_are_kept_only_where_the_state_reached_them(self) -> None:
        wire = {"ok": 1, "started_after_s": 0.25, "finished_after_s": 2.5}
        for emote, state, kept, dropped in (
            ("nod", "finished", ("started_after_s", "finished_after_s"), ()),
            ("sita", "started", ("started_after_s",), ("finished_after_s",)),
            ("end", "finished", ("finished_after_s",), ("started_after_s",)),
        ):
            with self.subTest(emote=emote, state=state):
                _args, result = await self._call(
                    {"emote": emote}, {**wire, "emote_state": state}
                )
                text = str(result)
                self.assertIn(f"'emote_state': '{state}'", text)
                for field in kept:
                    self.assertIn(f"'{field}'", text)
                for field in dropped:
                    self.assertNotIn(f"'{field}'", text)

    @slow_test
    def test_error_codes_carry_the_observed_state_only(self) -> None:
        for code, state in (
            ("emote_rejected", "rejected"),
            ("no_emote_playing", "rejected"),
            ("emote_timed_out", "timed_out"),
        ):
            with self.subTest(code=code):
                error = _bridge_error({"ok": 0, "error": code, "emote_state": state}, COMMAND)
                self.assertEqual(str(error), f"{code}; observed=emote_state={state}")
        # An unknown state, another code or another verb keeps the bare code.
        self.assertEqual(
            str(_bridge_error({"ok": 0, "error": "emote_rejected", "emote_state": "x y"}, COMMAND)),
            "emote_rejected",
        )
        self.assertEqual(
            str(_bridge_error({"ok": 0, "error": "no_player", "emote_state": "rejected"}, COMMAND)),
            "no_player",
        )
        self.assertEqual(
            str(_bridge_error({"ok": 0, "error": "emote_rejected", "emote_state": "rejected"}, "ui_tree")),
            "emote_rejected",
        )

    def test_a_rejected_new_emote_carries_its_check_and_stance(self) -> None:
        # 36fa: the check that refused it and the player's stance then. Only
        # their known names cross, and only on emote_rejected.
        wire = {"ok": 0, "error": "emote_rejected", "emote_state": "rejected"}
        for fields, expected in (
            (
                {"reason": "can_play_emote", "stance": "crouch"},
                "emote_rejected; reason=can_play_emote; observed=emote_state=rejected stance=crouch",
            ),
            (
                {"reason": "is_emote_playing", "stance": "raised_erect"},
                "emote_rejected; reason=is_emote_playing; observed=emote_state=rejected stance=raised_erect",
            ),
            (
                {"reason": "can_play_emote_client_check", "stance": ""},
                "emote_rejected; reason=can_play_emote_client_check; observed=emote_state=rejected",
            ),
            ({"reason": "x y", "stance": "squat"}, "emote_rejected; observed=emote_state=rejected"),
            ({"reason": "", "stance": ""}, "emote_rejected; observed=emote_state=rejected"),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(str(_bridge_error({**wire, **fields}, COMMAND)), expected)
        extra = {"reason": "can_play_emote", "stance": "crouch"}
        self.assertEqual(
            str(_bridge_error({"ok": 0, "error": "no_emote_playing", "emote_state": "rejected", **extra}, COMMAND)),
            "no_emote_playing; observed=emote_state=rejected",
        )
        self.assertEqual(
            str(_bridge_error({"ok": 0, "error": "emote_timed_out", "emote_state": "timed_out", **extra}, COMMAND)),
            "emote_timed_out; observed=emote_state=timed_out",
        )
        # The two keys are actor_emote's (reason action_hold's too) and no one else's.
        self.assertEqual(result_prune.OWNED_SCALAR_FIELDS["stance"], frozenset({COMMAND}))
        self.assertEqual(result_prune.OWNED_SCALAR_FIELDS["reason"], frozenset({COMMAND, "action_hold"}))
        kept = result_prune.prune_unfilled_fields(COMMAND, {"ok": 1, "reason": "", "stance": ""})
        self.assertEqual(kept, {"ok": 1, "reason": "", "stance": ""})
        self.assertEqual(
            result_prune.prune_unfilled_fields("player_move", {"ok": 1, "reason": "", "stance": ""}), {"ok": 1}
        )

    def test_the_watch_scalars_are_owned_by_actor_emote(self) -> None:
        for field in ("emote_state", "started_after_s", "finished_after_s"):
            with self.subTest(field=field):
                self.assertEqual(
                    result_prune.OWNED_SCALAR_FIELDS[field], frozenset({COMMAND, "ai_emote"})
                )
                kept = result_prune.prune_unfilled_fields(COMMAND, {"ok": 1, field: 0.0})
                self.assertIn(field, kept)
                dropped = result_prune.prune_unfilled_fields("player_move", {"ok": 1, field: 0.0})
                self.assertNotIn(field, dropped)


class ActorEmoteAdmissionTest(unittest.TestCase):
    def test_lists_name_the_client_verb(self) -> None:
        self.assertIn(COMMAND, loopback.CLIENT_COMMANDS)
        self.assertNotIn(COMMAND, loopback.SERVER_COMMANDS)
        self.assertIn(COMMAND, loopback._CLIENT_ANNOUNCED_COMMANDS)
        self.assertNotIn(COMMAND, loopback._CAPABILITY_ADMISSION_COMMANDS)
        self.assertEqual(server._BRIDGE_COMMAND_TOOLS["client"][COMMAND], COMMAND)
        self.assertNotIn(COMMAND, server.SERVER_ARG_CONTRACT)

    def test_older_client_census_queues_nothing(self) -> None:
        for caps in (None, OLDER_CLIENT_CAPS):
            with self.subTest(caps=caps):
                state = _client_state(caps)
                before = state._next_id
                status, body = state.enqueue_command(COMMAND, dict(WIRE), peer="client")
                self.assertEqual((status, body.get("error")), (409, "bridge_capability_missing"))
                self.assertEqual(state._next_id, before)
                self.assertEqual(bound_queue(state, "client"), [])

    def test_current_client_census_admits_and_delivers(self) -> None:
        caps = poll_census_query("client")["caps"]
        self.assertIn(COMMAND, caps.split(","))
        state = _client_state(caps)
        status, body = state.enqueue_command(COMMAND, dict(WIRE), peer="client")
        self.assertEqual(status, 200, body)
        status, poll = state.record_poll(
            "client", f"{EXPECTED_BRIDGE_VERSION}~1.29", instance=INST_CLIENT, source_pid=PID_CLIENT, caps=caps
        )
        self.assertEqual(status, 200)
        self.assertEqual(poll["commands"], [{"id": body["id"], "cmd": COMMAND, "args": WIRE}])

    def test_a_destination_that_lost_the_verb_is_not_handed_it(self) -> None:
        state = _client_state(poll_census_query("client")["caps"])
        status, body = state.enqueue_command(COMMAND, dict(WIRE), peer="client")
        self.assertEqual(status, 200, body)
        status, poll = state.record_poll(
            "client", f"{EXPECTED_BRIDGE_VERSION}~1.29", instance=INST_CLIENT, source_pid=PID_CLIENT, caps=OLDER_CLIENT_CAPS
        )
        self.assertEqual(status, 200)
        self.assertEqual(poll["commands"], [])
        result = state.take_result(body["id"], remove=False)
        self.assertEqual(result.get("error"), "bridge_capability_missing")

    def test_action_hold_keeps_its_own_refusal(self) -> None:
        state = _client_state(OLDER_CLIENT_CAPS)
        status, body = state.enqueue_command(
            "action_hold",
            {"action": "ActionDeployObject", "selector": "world", "hold_timeout_s": 1.0},
            peer="client",
        )
        self.assertEqual((status, body.get("error")), (409, "hold_not_supported"))


class ActorEmoteEnforceContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = CLIENT_BRIDGE.read_text(encoding="utf-8")
        cls.code = _strip_comments(cls.source)

    def test_bridge_catalog_is_the_python_catalog(self) -> None:
        body = _method_body(self.code, "protected int ActorEmoteId(string emote)")
        pairs = re.findall(
            r'if \(emote == "([a-z_]+)"\)\s*\{\s*return EmoteConstants\.(ID_EMOTE_[A-Z_]+);\s*\}',
            body,
        )
        self.assertEqual(tuple(name for name, _constant in pairs), loopback.ACTOR_EMOTES)
        for name, constant in pairs:
            self.assertEqual(constant, "ID_EMOTE_" + name.upper())
        self.assertEqual(body.count("return EmoteConstants."), len(loopback.ACTOR_EMOTES))
        self.assertTrue(body.rstrip().endswith("return 0;"))
        self.assertEqual(len(loopback.ACTOR_EMOTES), 37)
        self.assertEqual(len(set(loopback.ACTOR_EMOTES)), 37)
        # Out of the catalog: in 1.30 surrender's EmoteStartOverride only
        # changes the surrender state and returns true, so PlayEmote creates
        # no callback; in 1.29 it plays its own surrender in/out callbacks and
        # changes the state and the hands; vomit queues a symptom in both.
        for excluded in ("SUICIDE", "DEBUG", "SURRENDER", "VOMIT"):
            self.assertNotIn(excluded, body)
            self.assertNotIn(excluded.lower(), loopback.ACTOR_EMOTES)
        self.assertNotIn(loopback.ACTOR_EMOTE_END, loopback.ACTOR_EMOTES)

    def test_wait_bounds_match_the_ingress(self) -> None:
        for name, value in (
            ("ACTOR_EMOTE_WAIT_MIN_S", loopback.ACTOR_EMOTE_WAIT_MIN_S),
            ("ACTOR_EMOTE_WAIT_MAX_S", loopback.ACTOR_EMOTE_WAIT_MAX_S),
        ):
            match = re.search(rf"protected const float {name} = ([0-9.]+);", self.code)
            self.assertIsNotNone(match, name)
            self.assertEqual(float(match.group(1)), value)
        self.assertEqual((loopback.ACTOR_EMOTE_WAIT_MIN_S, loopback.ACTOR_EMOTE_WAIT_MAX_S), (0.5, 30.0))

    def test_dispatch_refuses_before_it_asks_and_then_queues_the_watch(self) -> None:
        dispatch = _method_body(self.code, "protected void Dispatch(MCPCommand command)")
        self.assertIn(
            'else if (command.cmd == "actor_emote")\n\t\t{\n\t\t\tpostNow = DispatchActorEmote(command, result);',
            dispatch,
        )
        body = _method_body(self.code, "protected bool DispatchActorEmote(MCPCommand command, MCPResult result)")
        _in_order(
            self,
            body,
            'isEnd = command.args.emote == "end";',
            "emoteId = ActorEmoteId(command.args.emote);",
            "if (!isEnd && emoteId <= 0)",
            "if (!IsStrictFinite(waitS) || waitS < ACTOR_EMOTE_WAIT_MIN_S || waitS > ACTOR_EMOTE_WAIT_MAX_S)",
            'if (m_JobRunner.CountOfKind("actor_emote") > 0)',
            "player = PlayerBase.Cast(GetGame().GetPlayer());",
            'result.error = "no_player";',
            "emotes = player.GetEmoteManager();",
            'result.error = "no_emote_manager";',
            "if (!emotes.m_bEmoteIsPlaying)",
            'result.error = "no_emote_playing";',
            "if (!emotes.MCP_RequestEmoteEnd())",
            "if (emotes.IsEmotePlaying())",
            'result.reason = "is_emote_playing";',
            "if (!emotes.CanPlayEmote(emoteId))",
            'result.reason = "can_play_emote";',
            "if (!emotes.CanPlayEmoteClientCheck(emoteId))",
            'result.reason = "can_play_emote_client_check";',
            "emotes.CreateEmoteCBFromMenu(emoteId);",
            'job.kind = "actor_emote";',
            "job.emote_request_s = GetGame().GetTickTime();",
            "job.wait_s = waitS;",
            "job.deadline_s = m_JobRunner.GetElapsedS() + waitS;",
            "m_JobRunner.AddJob(job);",
        )
        self.assertEqual(body.count('result.error = "emote_rejected";'), 5)
        self.assertEqual(body.count('result.emote_state = "rejected";'), 6)
        # 36fa: each of the three checks refuses on its own block, which names
        # it and the stance; no other refusal writes either.
        for condition, reason in (
            ("emotes.IsEmotePlaying()", "is_emote_playing"),
            ("!emotes.CanPlayEmote(emoteId)", "can_play_emote"),
            ("!emotes.CanPlayEmoteClientCheck(emoteId)", "can_play_emote_client_check"),
        ):
            with self.subTest(condition=condition):
                needle = f"if ({condition})\n"
                self.assertEqual(body.count(needle), 1)
                block = body[body.index(needle) :]
                block = block[: block.index("}") + 1]
                self.assertEqual(
                    " ".join(block.split()),
                    f'if ({condition}) {{ result.ok = false; result.error = "emote_rejected"; '
                    f'result.emote_state = "rejected"; result.reason = "{reason}"; '
                    "result.stance = ActorEmoteStance(player); return true; }",
                )
        self.assertEqual(body.count("result.reason = "), 3)
        self.assertEqual(body.count("result.stance = ActorEmoteStance(player);"), 3)
        self.assertEqual(body.count("CreateEmoteCBFromMenu("), 1)
        self.assertNotIn("PlayEmote(", body.replace("CanPlayEmote(", ""))

    def test_a_second_actor_emote_while_one_is_watched_is_rejected(self) -> None:
        # The first emote may still be on its way (IsEmotePlaying() reads false
        # until Update sends the request), so only the job count tells; end is
        # refused too, and nothing is sent.
        body = _method_body(self.code, "protected bool DispatchActorEmote(MCPCommand command, MCPResult result)")
        guard = 'if (m_JobRunner.CountOfKind("actor_emote") > 0)'
        self.assertEqual(body.count(guard), 1)
        block = body[body.index(guard) :]
        block = block[: block.index("}") + 1]
        for line in (
            "result.ok = false;",
            'result.error = "emote_rejected";',
            'result.emote_state = "rejected";',
            "return true;",
        ):
            self.assertIn(line, block)
        for later in (
            "if (isEnd)",
            "emotes.MCP_RequestEmoteEnd()",
            "emotes.CreateEmoteCBFromMenu(emoteId);",
            "m_JobRunner.AddJob(job);",
        ):
            self.assertLess(body.index(guard), body.index(later), later)

    def test_the_job_watches_the_playing_flag_and_answers_once(self) -> None:
        process = _method_body(self.code, "override bool MCP_ProcessJob(MCPJob job)")
        self.assertIn(
            'else if (job.kind == "actor_emote")\n\t\t{\n\t\t\treturn ProcessActorEmoteJob(job);',
            process,
        )
        watch = _method_body(self.code, "protected bool ProcessActorEmoteJob(MCPJob job)")
        self.assertIn("playing = emotes.m_bEmoteIsPlaying;", watch)
        self.assertNotIn("IsEmotePlaying", watch)
        # Past wait_s nothing is recorded (#266 Y11), before anything is read.
        _in_order(
            self,
            watch,
            "nowS = GetGame().GetTickTime();",
            "if (nowS - job.emote_request_s > job.wait_s)\n\t\t{\n\t\t\treturn false;\n\t\t}",
            "playing = false;",
        )
        self.assertEqual(watch.count("nowS = GetGame().GetTickTime();"), 1)
        self.assertIn("job.emote_started_s = nowS;", watch)
        self.assertEqual(watch.count("job.emote_finished_s = nowS;"), 2)
        success = _method_body(self.code, "override void MCP_PostJobSuccess(MCPJob job)")
        self.assertIn("PostActorEmoteJob(job, true);", success)
        timeout = _method_body(self.code, "override void MCP_PostJobTimeout(MCPJob job)")
        self.assertIn("PostActorEmoteJob(job, false);", timeout)
        post = _method_body(self.code, "protected void PostActorEmoteJob(MCPJob job, bool finished)")
        self.assertEqual(post.count("PostResult("), 1)
        _in_order(
            self,
            post,
            "result.started_after_s = job.emote_started_s - job.emote_request_s;",
            'result.emote_state = "finished";',
            "result.finished_after_s = job.emote_finished_s - job.emote_request_s;",
            'result.emote_state = "started";',
            'result.error = "emote_timed_out";',
            'result.emote_state = "timed_out";',
            "PostResult(result);",
        )
        states = set(re.findall(r'emote_state = "([a-z_]+)";', self.code))
        self.assertEqual(states, {"finished", "started", "timed_out", "rejected"})

    def test_the_watch_does_not_make_camera_set_busy(self) -> None:
        exclusive = _method_body(self.code, "protected bool HasExclusiveJob()")
        self.assertIn('emoteJobs = m_JobRunner.CountOfKind("actor_emote");', exclusive)
        self.assertIn("blocking = blocking - emoteJobs;", exclusive)

    def test_end_is_the_class_own_request(self) -> None:
        helper = _strip_comments(EMOTE_HELPER.read_text(encoding="utf-8"))
        self.assertIn("modded class EmoteManager", helper)
        body = _method_body(helper, "bool MCP_RequestEmoteEnd()")
        _in_order(
            self,
            body,
            "if (!CanPlayEmote(CALLBACK_CMD_END) || !CanPlayEmoteClientCheck(CALLBACK_CMD_END))",
            "return false;",
            "SendEmoteRequestSync(CALLBACK_CMD_END);",
            "return true;",
        )
        self.assertNotIn("override", helper)
        self.assertNotIn("MCPResult", helper)


DISPATCH = "protected bool DispatchActorEmote(MCPCommand command, MCPResult result)"
CATALOG = "protected int ActorEmoteId(string emote)"
STANCE = "protected string ActorEmoteStance(PlayerBase player)"
# DayZPlayerConstants' stance indexes, by name (the values do not matter here).
STANCES = ("ERECT", "CROUCH", "PRONE", "RAISEDERECT", "RAISEDCROUCH", "RAISEDPRONE")
WATCH = "protected bool ProcessActorEmoteJob(MCPJob job)"
ANSWER = "protected void PostActorEmoteJob(MCPJob job, bool finished)"
END_HELPER = "bool MCP_RequestEmoteEnd()"
# The client's own job overrides (MCPClientBridge.c), which the runner calls.
OWNER_METHODS = (
    "override bool MCP_ProcessJob(MCPJob job)",
    "override bool MCP_IsJobReady(MCPJob job)",
    "override void MCP_PostJobSuccess(MCPJob job)",
    "override void MCP_PostJobFailure(MCPJob job)",
    "override void MCP_PostJobTimeout(MCPJob job)",
    "override void MCP_ClearJobRefs(MCPJob job)",
)
# MCPJobRunner.c, the runner the client bridge ticks.
RUNNER_METHODS = (
    "float GetElapsedS()",
    "int CountOfKind(string kind)",
    "void AddJob(MCPJob job)",
    "void Tick(float timeslice, MCPJobRunnerOwner owner)",
    "protected void ProcessJobs(MCPJobRunnerOwner owner)",
)
# The translator has no `new`: these two become factory calls, nothing else changes.
_NEW = (
    ("new MCPJob()", "NewJob()"),
    ("new MCPResult()", "NewResult()"),
    ("new HumanMovementState()", "HumanMovementState()"),
)
# Nor does it assign a bare member: the runner's two members and the client's
# m_DialogJob become fields of R and B.
_MEMBERS = (
    (re.compile(r"(?<![\w.])(m_Jobs|m_ElapsedS)\b"), r"R.\1"),
    (re.compile(r"(?<![\w.])m_DialogJob\b"), "B.m_DialogJob"),
    (re.compile(r"(?<![\w.])m_MCPEmoteStarted\b"), "B.m_MCPEmoteStarted"),
)
_TICK_S = 0.1
# The id the end helper asks both checks about and sends. Its value does not
# matter here: the model checks that it is the one id asked about and sent.
CALLBACK_CMD_END = -2


@functools.cache
def _declared(class_name: str) -> dict[str, object]:
    return declared_fields(MESSAGES.read_text(encoding="utf-8"), class_name)


@functools.cache
def _end_helper_source() -> str:
    return EMOTE_HELPER.read_text(encoding="utf-8")


class _Instance(SimpleNamespace):
    """A new MCPJob or MCPResult: the fields MCPMessages.c declares, with the
    values a new instance holds (declared_fields). Setting a field the class
    does not declare fails, as it would not compile."""

    def __setattr__(self, name: str, value: object) -> None:
        if name not in self.__dict__:
            raise AssertionError(f"{name} is not a declared field")
        super().__setattr__(name, value)


def _new(class_name: str) -> _Instance:
    return _Instance(**_declared(class_name))


class _Emotes:
    """EmoteManager as the bridge reads it. IsEmotePlaying() is vanilla's
    m_bEmoteIsPlaying || IsSurrendered() || m_bEmoteIsRequestPending
    (emotemanager.c:1328-1331); the model's timeline sets the two flags.
    MCP_RequestEmoteEnd is MCP_Emote.c's own, translated and run on the two
    checks below; SendEmoteRequestSync and CreateEmoteCBFromMenu record the id
    they are given in `sent`, and each check what it was asked in `asked`.
    The three that ask for something log each call in `requests` and fail
    while `job_running` is set: the job only watches."""

    def __init__(
        self,
        *,
        playing: bool = False,
        pending: bool = False,
        surrendered: bool = False,
        can_play: bool = True,
        client_check: bool = True,
    ) -> None:
        self.m_bEmoteIsPlaying = playing
        self.m_bEmoteIsRequestPending = pending
        self.surrendered = surrendered
        self.can_play = can_play
        self.client_check = client_check
        self.sent: list[int] = []
        self.asked: list[tuple[str, int]] = []
        self.requests: list[str] = []
        self.job_running = False
        self._request_end = translate(
            _end_helper_source(),
            END_HELPER,
            {
                "CanPlayEmote": self.CanPlayEmote,
                "CanPlayEmoteClientCheck": self.CanPlayEmoteClientCheck,
                "SendEmoteRequestSync": self.SendEmoteRequestSync,
                "CALLBACK_CMD_END": CALLBACK_CMD_END,
            },
        )

    def _request(self, name: str) -> None:
        if self.job_running:
            raise AssertionError(f"{name} called while the job runs: the job only watches")
        self.requests.append(name)

    def MCP_RequestEmoteEnd(self) -> bool:
        self._request("MCP_RequestEmoteEnd")
        return self._request_end()

    def SendEmoteRequestSync(self, emote_id: int) -> None:
        self._request("SendEmoteRequestSync")
        self.sent.append(emote_id)

    def IsEmotePlaying(self) -> bool:
        return self.m_bEmoteIsPlaying or self.surrendered or self.m_bEmoteIsRequestPending

    def CanPlayEmote(self, emote_id: int) -> bool:
        self.asked.append(("CanPlayEmote", emote_id))
        return self.can_play

    def CanPlayEmoteClientCheck(self, emote_id: int) -> bool:
        self.asked.append(("CanPlayEmoteClientCheck", emote_id))
        return self.client_check

    def CreateEmoteCBFromMenu(self, emote_id: int) -> None:
        self._request("CreateEmoteCBFromMenu")
        self.sent.append(emote_id)


class _JobMap:
    """MCPJobRunner's map<int, ref MCPJob>, in insertion order. An index or a
    key outside it fails."""

    def __init__(self) -> None:
        self.items: dict[int, object] = {}

    def Count(self) -> int:
        return len(self.items)

    def GetKey(self, index: int) -> int:
        return list(self.items)[self._check(index)]

    def GetElement(self, index: int) -> object:
        return list(self.items.values())[self._check(index)]

    def Insert(self, key: int, value: object) -> bool:
        self.items[key] = value
        return True

    def Remove(self, key: int) -> None:
        if key not in self.items:
            raise AssertionError(f"key {key!r} is not in the map")
        del self.items[key]

    def _check(self, index: int) -> int:
        if type(index) is not int or not 0 <= index < len(self.items):
            raise AssertionError(f"index {index!r} outside a map of {len(self.items)}")
        return index


class _ClientModel:
    """DispatchActorEmote, ActorEmoteId, ProcessActorEmoteJob and
    PostActorEmoteJob, with the client's job overrides (MCP_ProcessJob,
    MCP_PostJobSuccess, MCP_PostJobTimeout...), translated from
    MCPClientBridge.c and run by MCPJobRunner.c's own Tick and ProcessJobs,
    translated too: each tick the job's own check first (true:
    MCP_PostJobSuccess, PostActorEmoteJob(job, true)), then its deadline
    (MCP_PostJobTimeout, PostActorEmoteJob(job, false)). The job and the
    results are MCPMessages.c's MCPJob and MCPResult as declared, and a job's
    answer must be exactly one PostResult, on either path."""

    def __init__(self, source: str, emotes: _Emotes, *, watching: int = 0, stance: str = "ERECT") -> None:
        self.emotes = emotes
        self.stance = stance
        self.now = 100.0
        self.posted: list[_Instance] = []
        self.answers: list[str] = []
        self.R = SimpleNamespace(m_Jobs=_JobMap(), m_ElapsedS=40.0)
        runner_source = RUNNER.read_text(encoding="utf-8")
        runner: dict[str, object] = {"R": self.R}
        for signature in RUNNER_METHODS:
            body = method_body(runner_source, signature)
            for pattern, replacement in _MEMBERS:
                body = pattern.sub(replacement, body)
            translate(signature + "\n{" + body + "}\n", signature, runner, class_types=("MCPJob",))
        self.runner = SimpleNamespace(**{_name(signature): runner[_name(signature)] for signature in RUNNER_METHODS})
        # Another actor_emote's job, still watching.
        self._placeholders = set()
        for index in range(watching):
            placeholder = _new("MCPJob")
            placeholder.id = 1000 + index
            placeholder.kind = EnforceString.of(COMMAND)
            placeholder.deadline_s = 1.0e9
            self.R.m_Jobs.Insert(placeholder.id, placeholder)
            self._placeholders.add(placeholder.id)
        def movement_state(state: SimpleNamespace) -> None:
            state.m_iStanceIdx = STANCES.index(self.stance) if self.stance in STANCES else 99

        player = SimpleNamespace(GetEmoteManager=lambda: emotes, GetMovementState=movement_state)
        game = SimpleNamespace(GetPlayer=lambda: player, GetTickTime=lambda: self.now)
        names = (*loopback.ACTOR_EMOTES, "surrender", "vomit", "suicide")
        self.namespace: dict[str, object] = {
            "GetGame": lambda: game,
            "PlayerBase": SimpleNamespace(Cast=lambda item: item),
            "EmoteConstants": SimpleNamespace(
                **{f"ID_EMOTE_{name.upper()}": index + 1 for index, name in enumerate(names)}
            ),
            "m_JobRunner": self.runner,
            "B": SimpleNamespace(m_DialogJob=None, m_MCPEmoteStarted=False),
            "m_Dialog": None,
            "IsStrictFinite": math.isfinite,
            "ACTOR_EMOTE_WAIT_MIN_S": loopback.ACTOR_EMOTE_WAIT_MIN_S,
            "ACTOR_EMOTE_WAIT_MAX_S": loopback.ACTOR_EMOTE_WAIT_MAX_S,
            "NewJob": lambda: _new("MCPJob"),
            "NewResult": lambda: _new("MCPResult"),
            "PostResult": self.posted.append,
            "HumanMovementState": lambda: SimpleNamespace(m_iStanceIdx=-1),
            "DayZPlayerConstants": SimpleNamespace(
                **{f"STANCEIDX_{name}": index for index, name in enumerate(STANCES)}
            ),
        }
        for signature in (CATALOG, STANCE, DISPATCH, WATCH, ANSWER, *OWNER_METHODS):
            body = method_body(source, signature)
            for old, new in _NEW:
                body = body.replace(old, new)
            for pattern, replacement in _MEMBERS:
                body = pattern.sub(replacement, body)
            translate(
                signature + "\n{" + body + "}\n",
                signature,
                self.namespace,
                class_types=(
                    "PlayerBase",
                    "EmoteManager",
                    "MCPJob",
                    "MCPResult",
                    "HumanCommandVehicle",
                    "Transport",
                    "HumanMovementState",
                ),
            )
        # The runner's owner is the client bridge. The answer's path is noted
        # before the client's own override runs.
        self.owner = SimpleNamespace(
            MCP_ProcessJob=self.namespace["MCP_ProcessJob"],
            MCP_IsJobReady=self.namespace["MCP_IsJobReady"],
            MCP_PostJobSuccess=self._noting("success", "MCP_PostJobSuccess"),
            MCP_PostJobFailure=self._noting("failure", "MCP_PostJobFailure"),
            MCP_PostJobTimeout=self._noting("timeout", "MCP_PostJobTimeout"),
            MCP_ClearJobRefs=self.namespace["MCP_ClearJobRefs"],
        )

    def _noting(self, path: str, name: str):
        override = self.namespace[name]

        def post(job: _Instance) -> None:
            self.answers.append(path)
            override(job)

        return post

    @property
    def jobs(self) -> list[_Instance]:
        """The jobs in the runner, the placeholders of `watching` aside."""
        return [job for key, job in self.R.m_Jobs.items.items() if key not in self._placeholders]

    def dispatch(self, emote: str, wait_s: float = 2.0) -> _Instance | None:
        """The immediate answer, or None when the watch was queued. The
        handler posts nothing itself: Dispatch posts what it returns."""
        command = SimpleNamespace(id=7, args=SimpleNamespace(emote=EnforceString.of(emote), wait_s=wait_s))
        result = _new("MCPResult")
        answered = self.namespace["DispatchActorEmote"](command, result)
        if self.posted:
            raise AssertionError("DispatchActorEmote posted a result itself")
        return result if answered else None

    def run(self, timeline, times=None) -> _Instance:
        """Ticks the runner until the job answers. timeline(seconds) ->
        (playing, pending) at each tick; `times` are the ticks' seconds after
        the request, every _TICK_S by default; GetTickTime and the runner's
        clock advance together. `answers` gets the path: success, failure or
        timeout. While it runs, the emote manager refuses every request."""
        start = self.now
        previous = 0.0
        ticks = times if times is not None else [index * _TICK_S for index in range(1, 1001)]
        self.emotes.job_running = True
        try:
            for seconds in ticks:
                self.now = start + seconds
                self.emotes.m_bEmoteIsPlaying, self.emotes.m_bEmoteIsRequestPending = timeline(seconds)
                self.runner.Tick(seconds - previous, self.owner)
                previous = seconds
                if not self.answers:
                    if self.posted:
                        raise AssertionError("a result was posted while the job still watched")
                    continue
                if self.jobs:
                    raise AssertionError("the job answered and stayed in the runner")
                if len(self.answers) != 1 or len(self.posted) != 1:
                    raise AssertionError(
                        f"the {self.answers} answer posted {len(self.posted)} results, not one"
                    )
                return self.posted[0]
        finally:
            self.emotes.job_running = False
        raise AssertionError("the job never answered")


def _state(result: _Instance) -> tuple[bool, str, str]:
    return bool(result.ok), result.error.text, result.emote_state.text


def _name(signature: str) -> str:
    return signature[: signature.index("(")].split()[-1]


class ActorEmoteWatchModelTest(unittest.TestCase):
    """The real dispatch, watch and answer, run on a fake EmoteManager with
    the real end helper. A pending request is not a started emote: the watch
    reads m_bEmoteIsPlaying, and IsEmotePlaying() (which also counts the
    pending request and the surrender state) only refuses a new emote."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = CLIENT_BRIDGE.read_text(encoding="utf-8")

    def _model(self, emotes: _Emotes, **kwargs: int) -> _ClientModel:
        return _ClientModel(self.source, emotes, **kwargs)

    def test_a_request_that_stays_pending_times_out_and_never_reads_as_started(self) -> None:
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("greeting", wait_s=2.0))
        self.assertEqual(len(model.emotes.sent), 1)
        result = model.run(lambda _s: (False, True))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (False, "emote_timed_out", "timed_out"))
        self.assertEqual(result.started_after_s, 0.0)
        self.assertEqual(result.finished_after_s, 0.0)

    def test_a_new_job_is_born_unstarted_so_a_pending_request_never_finishes(self) -> None:
        # The job is MCPMessages.c's MCPJob as declared: only the watch marks
        # it started. A job born started would answer finished at the first
        # tick that reads m_bEmoteIsPlaying false, for an emote that never
        # played.
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("nod", wait_s=2.0))
        job = model.jobs[0]
        self.assertEqual((job.emote_started, job.emote_started_s, job.emote_finished_s), (False, 0.0, 0.0))
        result = model.run(lambda _s: (False, True))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (False, "emote_timed_out", "timed_out"))

    def test_a_request_the_server_refuses_times_out_and_never_finishes(self) -> None:
        # The server answers a refused request with an INSTACANCEL
        # (emotemanager.c:537-552) whose hard cancel clears the pending flag
        # with no callback (:304-312): pending, then nothing, m_bEmoteIsPlaying
        # never true. Read through IsEmotePlaying() that was started, then
        # finished, for an emote that never played (the ticket's NEG).
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("nod", wait_s=2.0))
        result = model.run(lambda s: (False, s <= 0.35))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (False, "emote_timed_out", "timed_out"))
        self.assertEqual((result.started_after_s, result.finished_after_s), (0.0, 0.0))

    def test_a_one_time_emote_finishes_and_a_looping_one_is_started_at_wait_s(self) -> None:
        # Pending for 0.35 s, then playing: the start is the first playing tick.
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("nod", wait_s=2.0))
        result = model.run(lambda s: (0.35 < s < 1.25, s <= 0.35))
        self.assertEqual(_state(result), (True, "", "finished"))
        self.assertAlmostEqual(result.started_after_s, 0.4)
        self.assertAlmostEqual(result.finished_after_s, 1.3)
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("greeting", wait_s=2.0))
        result = model.run(lambda s: (s > 0.35, s <= 0.35))
        self.assertEqual(_state(result), (True, "", "started"))
        self.assertAlmostEqual(result.started_after_s, 0.4)
        self.assertEqual(result.finished_after_s, 0.0)

    @slow_test
    def test_each_job_answers_with_exactly_one_post_on_either_path(self) -> None:
        # run() refuses a second post; this names the three answers and their
        # path: finished through MCP_PostJobSuccess, started and timed_out
        # through MCP_PostJobTimeout.
        for emote, timeline, path, state in (
            ("nod", lambda s: (0.35 < s < 1.25, s <= 0.35), "success", "finished"),
            ("greeting", lambda s: (s > 0.35, s <= 0.35), "timeout", "started"),
            ("nod", lambda _s: (False, True), "timeout", "timed_out"),
        ):
            with self.subTest(emote=emote, state=state):
                model = self._model(_Emotes())
                self.assertIsNone(model.dispatch(emote, wait_s=2.0))
                result = model.run(timeline)
                self.assertEqual((model.answers, len(model.posted)), ([path], 1))
                self.assertEqual(result.emote_state.text, state)
                self.assertEqual(result.id, 7)

    def test_end_finishes_when_the_playing_flag_drops_and_times_out_while_it_stays(self) -> None:
        model = self._model(_Emotes(playing=True))
        self.assertIsNone(model.dispatch("end", wait_s=2.0))
        self.assertEqual(model.emotes.sent, [CALLBACK_CMD_END])
        result = model.run(lambda s: (s < 0.55, False))
        self.assertEqual(model.answers, ["success"])
        self.assertEqual(_state(result), (True, "", "finished"))
        self.assertAlmostEqual(result.finished_after_s, 0.6)
        self.assertEqual(result.started_after_s, 0.0)
        # SendEmoteRequestSync's own checks (CanStoreInputUserData, canProceed)
        # can drop the end: the emote plays on and the job times out.
        model = self._model(_Emotes(playing=True))
        self.assertIsNone(model.dispatch("end", wait_s=2.0))
        result = model.run(lambda _s: (True, False))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (False, "emote_timed_out", "timed_out"))

    def test_what_the_watch_sees_after_wait_s_changes_nothing(self) -> None:
        # With wait_s 0.5, a start seen at 0.4 and a stop seen at 0.55 answer
        # started with no finished_after_s, and a first start seen at 0.55
        # answers timed_out (#266 Y11). Both answer at 0.55, the first runner
        # tick past wait_s, through the deadline.
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("nod", wait_s=0.5))
        result = model.run(lambda s: (0.4 <= s < 0.55, s < 0.4), times=(0.2, 0.4, 0.55))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (True, "", "started"))
        self.assertAlmostEqual(result.started_after_s, 0.4)
        self.assertEqual(result.finished_after_s, 0.0)
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("nod", wait_s=0.5))
        result = model.run(lambda s: (s >= 0.55, s < 0.55), times=(0.2, 0.4, 0.55))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (False, "emote_timed_out", "timed_out"))
        self.assertEqual((result.started_after_s, result.finished_after_s), (0.0, 0.0))

    @slow_test
    def test_a_tick_at_exactly_wait_s_still_counts(self) -> None:
        # Seconds exact in binary, so the tick at 0.5 is wait_s itself.
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("nod", wait_s=0.5))
        result = model.run(lambda s: (s == 0.25, s < 0.25), times=(0.125, 0.25, 0.5, 0.625))
        self.assertEqual(model.answers, ["success"])
        self.assertEqual(_state(result), (True, "", "finished"))
        self.assertEqual((result.started_after_s, result.finished_after_s), (0.25, 0.5))
        model = self._model(_Emotes())
        self.assertIsNone(model.dispatch("greeting", wait_s=0.5))
        result = model.run(lambda s: (s >= 0.5, s < 0.5), times=(0.25, 0.5, 0.625))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (True, "", "started"))
        self.assertEqual(result.started_after_s, 0.5)

    def test_for_end_a_stop_after_wait_s_changes_nothing(self) -> None:
        model = self._model(_Emotes(playing=True))
        self.assertIsNone(model.dispatch("end", wait_s=0.5))
        result = model.run(lambda s: (s < 0.55, False), times=(0.2, 0.4, 0.55))
        self.assertEqual(model.answers, ["timeout"])
        self.assertEqual(_state(result), (False, "emote_timed_out", "timed_out"))
        self.assertEqual(result.finished_after_s, 0.0)
        # At exactly wait_s the stop still counts.
        model = self._model(_Emotes(playing=True))
        self.assertIsNone(model.dispatch("end", wait_s=0.5))
        result = model.run(lambda s: (s < 0.5, False), times=(0.25, 0.5, 0.625))
        self.assertEqual(model.answers, ["success"])
        self.assertEqual(_state(result), (True, "", "finished"))
        self.assertEqual(result.finished_after_s, 0.5)

    @slow_test
    def test_after_the_dispatch_the_job_asks_for_nothing(self) -> None:
        # The job only watches (#266 Y13): every request comes from the
        # dispatch, and while the job runs the doubles of
        # CreateEmoteCBFromMenu, SendEmoteRequestSync and MCP_RequestEmoteEnd
        # fail.
        gesture = ["CreateEmoteCBFromMenu"]
        end = ["MCP_RequestEmoteEnd", "SendEmoteRequestSync"]
        for emote, emotes, timeline, requests in (
            ("nod", _Emotes(), lambda s: (0.35 < s < 1.25, s <= 0.35), gesture),
            ("greeting", _Emotes(), lambda s: (s > 0.35, s <= 0.35), gesture),
            ("nod", _Emotes(), lambda _s: (False, True), gesture),
            ("end", _Emotes(playing=True), lambda s: (s < 0.55, False), end),
            ("end", _Emotes(playing=True), lambda _s: (True, False), end),
        ):
            with self.subTest(emote=emote, requests=requests):
                model = self._model(emotes)
                self.assertIsNone(model.dispatch(emote, wait_s=2.0))
                self.assertEqual(emotes.requests, requests)
                logged = (list(emotes.requests), list(emotes.sent), list(emotes.asked))
                model.run(timeline)
                self.assertEqual((emotes.requests, emotes.sent, emotes.asked), logged)
        emotes = _Emotes(playing=True)
        emotes.job_running = True
        for request in (
            lambda: emotes.CreateEmoteCBFromMenu(1),
            lambda: emotes.SendEmoteRequestSync(CALLBACK_CMD_END),
            emotes.MCP_RequestEmoteEnd,
        ):
            with self.assertRaisesRegex(AssertionError, "while the job runs"):
                request()
        self.assertEqual((emotes.requests, emotes.sent, emotes.asked), ([], [], []))

    def test_declared_fields_reads_one_string_literal_and_refuses_a_concatenation(self) -> None:
        # #266 Y14: one literal, with no quote and no escape inside. A
        # concatenation is refused, never read as some other string.
        for literal, expected in (('""', b""), ('"ok"', b"ok")):
            with self.subTest(literal=literal):
                fields = declared_fields(f"class Probe\n{{\n\tstring s = {literal};\n}};\n", "Probe")
                self.assertEqual(fields, {"s": EnforceString(expected)})
        for initializer in ('"" + ""', '"a" + "b"'):
            with self.subTest(initializer=initializer):
                with self.assertRaisesRegex(AssertionError, "unsupported initializer"):
                    declared_fields(f"class Probe\n{{\n\tstring s = {initializer};\n}};\n", "Probe")

    def test_end_the_helper_checks_refuse_is_rejected_and_sends_nothing(self) -> None:
        for can_play, client_check in ((False, True), (True, False)):
            with self.subTest(can_play=can_play, client_check=client_check):
                emotes = _Emotes(playing=True, can_play=can_play, client_check=client_check)
                model = self._model(emotes)
                result = model.dispatch("end")
                self.assertIsNotNone(result)
                self.assertEqual(_state(result), (False, "emote_rejected", "rejected"))
                self.assertEqual((emotes.sent, model.jobs), ([], []))

    @slow_test
    def test_end_needs_the_playing_flag_not_a_pending_request(self) -> None:
        for emotes in (_Emotes(pending=True), _Emotes(surrendered=True), _Emotes()):
            with self.subTest(pending=emotes.m_bEmoteIsRequestPending, surrendered=emotes.surrendered):
                model = self._model(emotes)
                result = model.dispatch("end")
                self.assertIsNotNone(result)
                self.assertEqual(_state(result), (False, "no_emote_playing", "rejected"))
                self.assertEqual((emotes.sent, emotes.asked, model.jobs), ([], [], []))

    @slow_test
    def test_a_new_emote_is_refused_while_one_plays_is_pending_or_the_player_surrenders(self) -> None:
        for emotes in (_Emotes(playing=True), _Emotes(pending=True), _Emotes(surrendered=True)):
            with self.subTest(
                playing=emotes.m_bEmoteIsPlaying,
                pending=emotes.m_bEmoteIsRequestPending,
                surrendered=emotes.surrendered,
            ):
                model = self._model(emotes)
                result = model.dispatch("nod")
                self.assertIsNotNone(result)
                self.assertEqual(_state(result), (False, "emote_rejected", "rejected"))
                self.assertEqual((result.reason.text, result.stance.text), ("is_emote_playing", "erect"))
                self.assertEqual((emotes.sent, emotes.asked, model.jobs), ([], [], []))

    @slow_test
    def test_each_refusing_check_names_itself_and_the_stance(self) -> None:
        # 36fa: rps_r was emote_rejected with nothing to tell which check
        # refused it. Each check now refuses alone and names itself; the ones
        # after it are not asked.
        for emotes, reason, asked in (
            (_Emotes(can_play=False), "can_play_emote", ["CanPlayEmote"]),
            (_Emotes(client_check=False), "can_play_emote_client_check", ["CanPlayEmote", "CanPlayEmoteClientCheck"]),
            (_Emotes(can_play=False, client_check=False), "can_play_emote", ["CanPlayEmote"]),
        ):
            for stance, name in (("ERECT", "erect"), ("CROUCH", "crouch"), ("PRONE", "prone"),
                                 ("RAISEDERECT", "raised_erect"), ("RAISEDCROUCH", "raised_crouch"),
                                 ("RAISEDPRONE", "raised_prone"), ("OTHER", "")):
                with self.subTest(reason=reason, stance=stance):
                    emotes.asked.clear()
                    model = _ClientModel(self.source, emotes, stance=stance)
                    result = model.dispatch("rps_r")
                    self.assertIsNotNone(result)
                    self.assertEqual(_state(result), (False, "emote_rejected", "rejected"))
                    self.assertEqual((result.reason.text, result.stance.text), (reason, name))
                    self.assertEqual([check for check, _id in emotes.asked], asked)
                    self.assertEqual((emotes.sent, model.jobs), ([], []))
        # Both checks passing plays it, and the answer names no reason.
        emotes = _Emotes()
        model = _ClientModel(self.source, emotes, stance="CROUCH")
        self.assertIsNone(model.dispatch("rps_r"))
        self.assertEqual(len(emotes.sent), 1)

    @slow_test
    def test_a_watch_in_progress_refuses_every_emote_end_included(self) -> None:
        for emote, emotes in (("nod", _Emotes()), ("end", _Emotes(playing=True))):
            with self.subTest(emote=emote):
                model = self._model(emotes, watching=1)
                result = model.dispatch(emote)
                self.assertIsNotNone(result)
                self.assertEqual(_state(result), (False, "emote_rejected", "rejected"))
                self.assertEqual((emotes.sent, model.jobs), ([], []))

    @slow_test
    def test_surrender_vomit_and_suicide_are_bad_args_in_the_bridge_too(self) -> None:
        for emote in ("surrender", "vomit", "suicide", "debug"):
            with self.subTest(emote=emote):
                model = self._model(_Emotes())
                result = model.dispatch(emote)
                self.assertIsNotNone(result)
                self.assertEqual(result.error.text, "bad_args")
                self.assertEqual(model.emotes.sent, [])
        for emote in loopback.ACTOR_EMOTES:
            with self.subTest(emote=emote):
                model = self._model(_Emotes())
                self.assertIsNone(model.dispatch(emote))
                self.assertEqual(len(model.emotes.sent), 1)


class ActorEmoteEndHelperTest(unittest.TestCase):
    """MCP_Emote.c's MCP_RequestEmoteEnd, translated and run on doubles of its
    two checks: exactly one SendEmoteRequestSync(CALLBACK_CMD_END) when both
    pass, and nothing sent and false when either refuses."""

    def test_both_checks_pass_and_one_end_request_is_sent(self) -> None:
        emotes = _Emotes(playing=True)
        self.assertIs(emotes.MCP_RequestEmoteEnd(), True)
        self.assertEqual(emotes.sent, [CALLBACK_CMD_END])
        self.assertEqual(
            emotes.asked,
            [("CanPlayEmote", CALLBACK_CMD_END), ("CanPlayEmoteClientCheck", CALLBACK_CMD_END)],
        )

    def test_either_check_refusing_sends_nothing(self) -> None:
        for can_play, client_check in ((False, True), (True, False), (False, False)):
            with self.subTest(can_play=can_play, client_check=client_check):
                emotes = _Emotes(playing=True, can_play=can_play, client_check=client_check)
                self.assertIs(emotes.MCP_RequestEmoteEnd(), False)
                self.assertEqual(emotes.sent, [])


if __name__ == "__main__":
    unittest.main()
