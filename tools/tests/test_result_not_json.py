"""fb-20261226-035635-6ff6: a game reply with numbers that JSON cannot spell.

The addon serialises its reply with the engine's JsonSerializer, which writes
a NaN or an infinite float as text json.loads refuses (``nan``, ``inf``,
``nan(ind)``, ``1.#IND`` ...). POST /result reads such a reply anyway: the
tokens become null outside strings, the lost paths travel back in
``non_finite_fields``, and a reply that still does not read finishes its
command at once with ``reply_not_json``. An order the daemon has something to
undo for is released at that same moment.
"""
from __future__ import annotations

import copy
import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from dayz_mcp import game_json, loopback, result_prune, server
from dayz_mcp.bridge_errors import _bridge_error
from dayz_mcp.core import EXPECTED_BRIDGE_VERSION
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from tests._tiers import slow_test
from tests.fence_helpers import (
    INST_CLIENT,
    INST_SERVER,
    bind_both_peers,
    poll_census_query,
)
from tests.lease_helpers import SequentialIds
from tests.xai_helpers import _base_commands, wire_caps, xai_wire

KEY = "test-key"

# The spellings of SPEC point 2: the engine's words with an optional sign and
# the old Microsoft runtime forms with the digits it appends.
TOKENS = (
    "nan",
    "NaN",
    "+nan",
    "-nan",
    "nan(ind)",
    "NaN(IND)",
    "-nan(snan)",
    "nan(snan)",
    "inf",
    "Inf",
    "+inf",
    "-inf",
    "infinity",
    "Infinity",
    "+Infinity",
    "-Infinity",
    "1.#QNAN",
    "1.#qnan",
    "-1.#SNAN",
    "1.#IND",
    "-1.#IND00",
    "+1.#INF",
    "1.#INF0",
)


class _ReplyHttpCase(unittest.TestCase):
    """The real loopback HTTP server, as test_loopback and test_d67f drive it."""

    def setUp(self) -> None:
        self.state = loopback.ServerState(KEY)
        bind_both_peers(self.state)
        self.log: list[str] = []
        self.httpd = loopback.create_http_server(0, self.state, log_sink=self.log.append)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        address = self.httpd.server_address
        self.base = f"http://{address[0]}:{address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.thread.join(timeout=2.0)
        self.httpd.server_close()

    def request(self, method: str, path: str, data: bytes | None = None, **query: str):
        query["key"] = KEY
        request = urllib.request.Request(
            self.base + path + "?" + urllib.parse.urlencode(query),
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=10.0) as response:
                return int(response.status), json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return int(exc.code), json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def post_result(self, text: str | bytes, *, inst: str | None = None, retry: bool = False):
        data = text.encode("utf-8") if isinstance(text, str) else text
        query: dict[str, str] = {}
        if inst is not None:
            query["inst"] = inst
        if retry:
            query["retry"] = "1"
        return self.request("POST", "/result", data, **query)

    def delivered(self) -> int:
        body = json.dumps({"cmd": "query_player_state", "args": {}}).encode("utf-8")
        status, enqueued = self.request("POST", "/enqueue", body)
        self.assertEqual(status, 200, enqueued)
        command_id = int(enqueued["id"])
        status, poll = self.request("GET", "/poll", inst=INST_SERVER)
        self.assertEqual(status, 200, poll)
        self.assertEqual([item["id"] for item in poll["commands"]], [command_id])
        return command_id

    def await_result(self, command_id: int) -> dict:
        status, body = self.request("GET", "/await", id=str(command_id))
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("status"), "done", body)
        return body["result"]

    @staticmethod
    def without_meta(result: dict) -> dict:
        return {key: value for key, value in result.items() if key != "_server"}

    def raw_result_post(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlparse(self.base)
        host = parsed.hostname or "127.0.0.1"
        port = int(parsed.port or 80)
        head = (
            f"POST /result?key={KEY}&inst={INST_SERVER} HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Connection: keep-alive\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "\r\n"
        ).encode("ascii")
        sock = socket.create_connection((host, port), timeout=10.0)
        try:
            sock.sendall(head + body)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            sock.close()
        raw = b"".join(chunks)
        header, _separator, payload = raw.partition(b"\r\n\r\n")
        lines = header.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        return status, headers, payload


class ResultTokenTest(_ReplyHttpCase):
    @slow_test
    def test_each_token_reads_as_null_and_names_its_path(self) -> None:
        command_id = self.delivered()
        for token in TOKENS:
            with self.subTest(token=token):
                raw = (
                    '{"id": %d, "ok": 1, "telemetry": '
                    '{"speedo": %s, "fuel_fraction": 0.25, '
                    '"wheels": [{"x": 1.5}, {"x": %s, "y": 2.0}], "found": 1}}'
                ) % (command_id, token, token)
                self.assertEqual(
                    self.post_result(raw, inst=INST_SERVER), (200, {"ok": True})
                )
                result = self.await_result(command_id)
                self.assertEqual(
                    self.without_meta(result),
                    {
                        "id": command_id,
                        "ok": 1,
                        "telemetry": {
                            "speedo": None,
                            "fuel_fraction": 0.25,
                            "wheels": [{"x": 1.5}, {"x": None, "y": 2.0}],
                            "found": 1,
                        },
                        "non_finite_fields": [
                            "telemetry.speedo",
                            "telemetry.wheels[1].x",
                        ],
                    },
                )

    def test_nan_and_infinity_python_accepts_become_null_too(self) -> None:
        command_id = self.delivered()
        raw = json.dumps(
            {
                "id": command_id,
                "ok": 1,
                "telemetry": {
                    "speedo": float("nan"),
                    "agl": float("inf"),
                    "z": float("-inf"),
                },
            }
        )
        self.assertIn("NaN", raw)
        self.assertIn("Infinity", raw)
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(
            self.without_meta(result),
            {
                "id": command_id,
                "ok": 1,
                "telemetry": {"speedo": None, "agl": None, "z": None},
                "non_finite_fields": ["telemetry.speedo", "telemetry.agl", "telemetry.z"],
            },
        )

    def test_the_words_inside_strings_stay_as_they_are(self) -> None:
        command_id = self.delivered()
        note = 'say "nan" and \\nan and -inf and 1.#IND, "Infinity"'
        label = 'NaN \\"inf\\" 1.#QNAN'
        original = {
            "id": command_id,
            "ok": 1,
            "note": note,
            "telemetry": {"label": label, "speedo": 1.25},
        }
        text = json.dumps(original)
        self.assertIn('\\"nan\\"', text)
        self.assertIn("\\\\nan", text)
        self.assertEqual(self.post_result(text, inst=INST_SERVER), (200, {"ok": True}))
        self.assertEqual(self.without_meta(self.await_result(command_id)), original)

        # The same strings beside a real token: only the token changes.
        mixed = text.replace('"speedo": 1.25', '"speedo": nan')
        self.assertIn('"speedo": nan', mixed)
        self.assertEqual(self.post_result(mixed, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(
            self.without_meta(result),
            {
                "id": command_id,
                "ok": 1,
                "note": note,
                "telemetry": {"label": label, "speedo": None},
                "non_finite_fields": ["telemetry.speedo"],
            },
        )
        # A string with no token at all carries no non_finite_fields.
        status, body = self.post_result(
            json.dumps({"id": command_id, "ok": 1, "note": "nan inf"}), inst=INST_SERVER
        )
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(
            self.without_meta(self.await_result(command_id)),
            {"id": command_id, "ok": 1, "note": "nan inf"},
        )

    def test_a_string_spelled_with_escapes_is_not_a_lost_value(self) -> None:
        command_id = self.delivered()
        # A string of the reply is never taken for a lost number, however it is
        # spelled: this one, in unicode escapes, stands next to a real token and
        # must arrive unchanged.
        raw = (
            '{"id": %d, "ok": 1, "note": "\\u0000\\u006e\\u0000", '
            '"telemetry": {"speedo": nan}}'
        ) % command_id
        self.assertIn('"note": "\\u0000\\u006e\\u0000"', raw)
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(
            self.without_meta(result),
            {
                "id": command_id,
                "ok": 1,
                "note": "\x00n\x00",
                "telemetry": {"speedo": None},
                "non_finite_fields": ["telemetry.speedo"],
            },
        )

    def test_a_reply_without_lost_values_is_not_walked(self) -> None:
        command_id = self.delivered()
        original = game_json._clear_placeholders
        calls: list[tuple] = []

        def spy(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        with mock.patch.object(game_json, "_clear_placeholders", side_effect=spy):
            status, body = self.post_result(
                '{"id": %d, "ok": 1, "telemetry": {"speedo": 1.5}}' % command_id,
                inst=INST_SERVER,
            )
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(calls, [])
        self.assertEqual(
            self.without_meta(self.await_result(command_id)),
            {"id": command_id, "ok": 1, "telemetry": {"speedo": 1.5}},
        )

    def test_a_repaired_reply_logs_the_id_and_the_count_never_the_body(self) -> None:
        command_id = self.delivered()
        before = len(self.log)
        raw = (
            '{"id": %d, "ok": 1, "secret_marker": "body-text-marker", '
            '"telemetry": {"speedo": nan, "agl": -inf}}'
        ) % command_id
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        lines = [
            line
            for line in self.log[before:]
            if line.startswith(f"RESULT id={command_id} ") and "non_finite=" in line
        ]
        self.assertEqual(lines, [f"RESULT id={command_id} ok=1 non_finite=2"])
        self.assertNotIn("body-text-marker", "".join(self.log))

    def test_non_finite_fields_survives_result_prune(self) -> None:
        command_id = self.delivered()
        raw = (
            '{"id": %d, "ok": 1, "telemetry": {"speedo": nan, "fuel_fraction": 0.5}, '
            '"camera": {}}'
        ) % command_id
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        pruned = result_prune.prune_unfilled_fields("telemetry_read", result)
        self.assertEqual(pruned["non_finite_fields"], ["telemetry.speedo"])
        self.assertIsNone(pruned["telemetry"]["speedo"])


class UnreadableReplyTest(_ReplyHttpCase):
    def test_a_cut_reply_with_a_readable_id_finishes_the_command_at_once(self) -> None:
        command_id = self.delivered()
        raw = (
            '{"id": %d, "ok": 1, "telemetry": {"speedo": 3.5, "wheels": [{"x": 1.0'
        ) % command_id
        before = len(self.log)
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(result.get("id"), command_id)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "reply_not_json")
        detail = result.get("detail")
        if not isinstance(detail, str):
            self.fail(f"a refused reply carries a string detail: {detail!r}")
        self.assertTrue(detail.startswith("position "), detail)
        head, _separator, excerpt = detail.partition(": ")
        position = int(head[len("position "):])
        self.assertGreaterEqual(position, 0)
        self.assertLessEqual(position, len(raw))
        self.assertTrue(0 < len(excerpt) <= 80, detail)
        refusal = [
            line
            for line in self.log[before:]
            if line.startswith(f"RESULT id={command_id} ") and "reply_not_json=1" in line
        ]
        self.assertEqual(
            refusal,
            [f"RESULT id={command_id} reply_not_json=1 non_finite=0 http=200"],
        )
        self.assertNotIn("speedo", "".join(self.log))

        # The caller is told the game answered, the reply did not read, and a
        # command that changes something may already have run.
        message = str(_bridge_error(result, "telemetry_read"))
        self.assertTrue(message.startswith("reply_not_json; "), message)
        self.assertIn("the game answered", message)
        self.assertIn("could not be read", message)
        self.assertIn("before repeating", message)
        self.assertIn(detail, message)

        # The bridge's second post of the same reply changes nothing.
        row = self.state._results[command_id]
        self.assertEqual(
            self.post_result(raw, inst=INST_SERVER, retry=True),
            (200, {"ok": True, "duplicate": True}),
        )
        self.assertIs(self.state._results[command_id], row)
        again = self.await_result(command_id)
        self.assertEqual(
            (again.get("error"), again.get("detail")), ("reply_not_json", detail)
        )

    def test_a_cut_reply_that_lost_values_reports_how_many(self) -> None:
        command_id = self.delivered()
        raw = (
            '{"id": %d, "ok": 1, "telemetry": {"speedo": nan, "agl": inf, '
            '"wheels": [{"x": 1.0'
        ) % command_id
        before = len(self.log)
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(result.get("error"), "reply_not_json")
        refusal = [
            line
            for line in self.log[before:]
            if line.startswith(f"RESULT id={command_id} ") and "reply_not_json=1" in line
        ]
        self.assertEqual(
            refusal, [f"RESULT id={command_id} reply_not_json=1 non_finite=2 http=200"]
        )
        self.assertTrue(str(result.get("detail")).startswith(f"position {len(raw)}: "), result)
        # The command already has its answer: another unreadable reply is a
        # duplicate and leaves that answer as it was.
        self.assertEqual(
            self.post_result(raw, inst=INST_SERVER),
            (200, {"ok": True, "duplicate": True}),
        )
        self.assertEqual(self.await_result(command_id), result)
        # The position still points into the text the game sent after tokens of
        # another length were replaced.
        command_id = self.delivered()
        raw = (
            '{"id": %d, "ok": 1, "telemetry": {"speedo": 1.#IND00, "agl": Infinity, '
            '"wheels": [{"x": 1.0, "y": }]}}'
        ) % command_id
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(result.get("error"), "reply_not_json")
        expected = raw.index('"y": }') + len('"y": ')
        self.assertTrue(
            str(result.get("detail")).startswith(f"position {expected}: "), result
        )

    def test_without_a_readable_id_the_answer_stays_bad_json_and_closes(self) -> None:
        command_id = self.delivered()
        cases = (
            b'{"ok": 1, "telemetry": {"speedo": nan',
            b'{"ok": 1, "telemetry": {"speedo": ',
            b'{"id": "7", "ok": 1, "x": ',
            b'{"id": 0, "ok": 1, "x": ',
            b'{"id": -5, "ok": 1, "x": ',
            b'{"ok": 1, "id": 7, "x": ',
            b'{"id": 7',
            b'{"id":7',
            b"not json at all",
        )
        for body in cases:
            with self.subTest(body=body[:40]):
                status, headers, payload = self.raw_result_post(body)
                self.assertEqual(status, 400, payload)
                self.assertEqual(json.loads(payload.decode("utf-8")), {"error": "bad_json"})
                self.assertNotIn("connection", headers)
        self.assertNotIn(command_id, self.state._results)

    def test_a_bare_token_as_a_key_is_reply_not_json(self) -> None:
        command_id = self.delivered()
        raw = '{"id": %d, "ok": 1, nan : 2}' % command_id
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(result.get("id"), command_id)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "reply_not_json")
        self.assertTrue(str(result.get("detail")).startswith("position "), result)

    def test_a_reply_for_another_instance_or_an_answered_one_follows_valid_rules(
        self,
    ) -> None:
        command_id = self.delivered()
        repaired = '{"id": %d, "ok": 1, "telemetry": {"speedo": nan}}' % command_id
        cut = '{"id": %d, "ok": 1, "telemetry": {"speedo": ' % command_id

        # Another instance: discarded, 200, nothing stored, repaired or not.
        for raw in (repaired, cut):
            with self.subTest(instance_mismatch=raw[-12:]):
                self.assertEqual(
                    self.post_result(raw, inst=INST_CLIENT),
                    (200, {"ok": True, "discarded": True}),
                )
                self.assertNotIn(command_id, self.state._results)

        # The right instance stores the repaired reply, as it does a valid one.
        self.assertEqual(self.post_result(repaired, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertIsNone(result["telemetry"]["speedo"])
        self.assertEqual(result["non_finite_fields"], ["telemetry.speedo"])

        # Already answered: a copy with retry=1 is a duplicate and changes nothing.
        row = self.state._results[command_id]
        for raw in (repaired, cut):
            with self.subTest(retry_duplicate=raw[-12:]):
                self.assertEqual(
                    self.post_result(raw, inst=INST_SERVER, retry=True),
                    (200, {"ok": True, "duplicate": True}),
                )
                self.assertIs(self.state._results[command_id], row)
                self.assertEqual(self.await_result(command_id), result)

        # Without retry a second post for an answered command is stored again,
        # as a valid one is.
        second = '{"id": %d, "ok": 1, "telemetry": {"wheels": [nan]}}' % command_id
        self.assertEqual(self.post_result(second, inst=INST_SERVER), (200, {"ok": True}))
        self.assertEqual(
            self.without_meta(self.await_result(command_id)),
            {
                "id": command_id,
                "ok": 1,
                "telemetry": {"wheels": [None]},
                "non_finite_fields": ["telemetry.wheels[0]"],
            },
        )


class OtherRoutesAndSizeTest(_ReplyHttpCase):
    def test_enqueue_with_nan_or_broken_json_answers_as_before(self) -> None:
        status, body = self.request(
            "POST",
            "/enqueue",
            b'{"cmd":"query_player_state","args":{},"x":NaN}',
        )
        self.assertEqual(status, 200, body)
        self.assertIn("id", body)
        status, body = self.request(
            "POST", "/enqueue", b'{"cmd":"query_player_state","args":{"x":nan}}'
        )
        self.assertEqual((status, body), (400, {"error": "bad_json"}))
        status, body = self.request("POST", "/enqueue", b'{"cmd":')
        self.assertEqual((status, body), (400, {"error": "bad_json"}))

    def test_a_megabyte_of_quotes_reads_promptly(self) -> None:
        command_id = self.delivered()
        quoted = '"' * 499_000
        raw = (
            '{"id": %d, "ok": 1, "note": "' % command_id
            + '\\"' * 499_000
            + '", "telemetry": {"speedo": nan}}'
        )
        self.assertLessEqual(len(raw.encode("utf-8")), loopback.MAX_BODY_BYTES)
        self.assertGreater(len(raw.encode("utf-8")), 990_000)
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(len(result["note"]), len(quoted))
        self.assertIsNone(result["telemetry"]["speedo"])
        self.assertEqual(result["non_finite_fields"], ["telemetry.speedo"])

    @slow_test
    def test_a_megabyte_of_tokens_reads_promptly(self) -> None:
        command_id = self.delivered()
        count = 230_000
        raw = (
            '{"id": %d, "ok": 1, "telemetry": {"wheels": [' % command_id
            + ",".join(["nan"] * count)
            + "]}}"
        )
        self.assertLessEqual(len(raw.encode("utf-8")), loopback.MAX_BODY_BYTES)
        self.assertGreater(len(raw.encode("utf-8")), 900_000)
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        wheels = result["telemetry"]["wheels"]
        self.assertEqual(len(wheels), count)
        self.assertIsNone(wheels[0])
        self.assertIsNone(wheels[-1])
        self.assertEqual(
            result["non_finite_fields"], [f"telemetry.wheels[{index}]" for index in range(20)]
        )


HOLD_SESSION = "session-unreadable"
HOLD_OWNER = {
    "platform": "unknown",
    "pid": 4343,
    "ppid": 10,
    "started_at_utc": "2026-07-14T20:00:01Z",
    "session_id": HOLD_SESSION,
    "task_label": "unreadable",
}
HOLD_ARGS = {"action": "ActionDeployObject", "selector": "world", "hold_timeout_s": 1.0}
CAMERA_KEYS = [
    {"t": t, "cam_pos": [t, 2.0, 0.0], "cam_orientation": [0.0, 0.0, 0.0]}
    for t in (0, 3.0, 6.0)
]
SPAWN_WIRE = {
    "faction": "West",
    "count": 2,
    "pos": [1.0, 2.0, 3.0],
    "loadout": "",
    "formation": "Vee",
    "behaviour": "HOLD",
    "waypoints": [],
    "spawn_token": "b" * 32,
}
# Wire arguments each RELEASE_REGISTRY source needs to be admitted. A new
# registry entry without them fails the walk.
RELEASE_WIRES = {
    "player_look_at": ("client", {"pos": [0.0, 1.0, 10.0], "timeout_s": 4.0}),
    "action_hold": ("client", HOLD_ARGS),
    "survivor_drive": (
        "server",
        {"object_id": 7, "heading": 90.0, "heading_set": True, "speed": 1.0, "speed_set": True},
    ),
    "camera_path_play": (
        "client",
        {"mode": "play", "keys": CAMERA_KEYS, "easing": "linear", "path_id": "unreadable"},
    ),
    "ai_group_spawn": ("server", SPAWN_WIRE),
}


class _AuditSink(list):
    """Audit writer that keeps every event written to it, in order."""

    def write(self, event: dict) -> bool:
        self.append(event)
        return True


class UnreadableReplyReleaseTest(_ReplyHttpCase):
    """An unreadable reply ends its order and publishes its release at once."""

    def _poll_commands(self, peer: str, *, expansion: bool = False) -> list[dict]:
        query: dict[str, str] = {
            "peer": peer,
            "inst": INST_SERVER if peer == "server" else INST_CLIENT,
            "ver": f"{EXPECTED_BRIDGE_VERSION}~1.29",
        }
        if expansion and peer == "server":
            commands = list(
                dict.fromkeys(
                    [*_base_commands(), "ai_group_spawn", "ai_group_release", "lease_close"]
                )
            )
            query["caps"] = ",".join(wire_caps(commands))
            query["ach"] = server.EXPECTED_SERVER_ARG_CONTRACT_HASH
            query["xai"] = xai_wire(commands)
        else:
            query.update(poll_census_query(peer))
        status, body = self.request("GET", "/poll", None, **query)
        self.assertEqual(status, 200, body)
        return list(body["commands"])

    def _owned(self, cleanup=None) -> tuple[SessionCoordinator, str]:
        state = self.state
        state.daemon_generation = "gen-unreadable"
        state.retail_probe = lambda: {"known": True, "processes": []}
        coordinator = SessionCoordinator(
            token_fn=SequentialIds("unreadable-token"),
            id_fn=SequentialIds("unreadable-lease"),
            audit=lambda _event: True,
            cleanup=cleanup or state.cleanup_owner,
        )
        state.coordination = coordinator
        self._poll_commands("client")
        status, active = coordinator.acquire(
            ClientIdentity.from_payload(HOLD_OWNER), "unreadable"
        )
        self.assertEqual(status, 200, active)
        return coordinator, str(active["lease_token"])

    def _armed_hold(self, token: str, *, timeout_s: float = 0.0) -> tuple[int, str]:
        # /enqueue stores 0.0 when the order names no time limit.
        status, queued = self.state.enqueue_command(
            "action_hold",
            copy.deepcopy(HOLD_ARGS),
            peer="client",
            identity_payload=HOLD_OWNER,
            lease_token=token,
            operation_timeout_s=timeout_s,
        )
        self.assertEqual(status, 200, queued)
        command_id = int(queued["id"])
        hold_id = str(queued["hold_id"])
        delivered = self._poll_commands("client")
        self.assertIn(command_id, [item["id"] for item in delivered])
        self.assertIs(self.state._holds[hold_id]["delivered"], True)
        return command_id, hold_id

    def _abandon(self, command_id: int, token: str) -> tuple[int, dict]:
        body = json.dumps(
            {
                "identity": HOLD_OWNER,
                "generation": self.state.daemon_generation,
                "id": command_id,
                "reason": "cancelled",
                "lease_token": token,
            }
        ).encode("utf-8")
        return self.request("POST", "/abandon", body)

    def _cut(self, command_id: int, hold_id: str) -> str:
        return (
            '{"id": %d, "ok": 1, "hold_protocol": 1, "hold_id": "%s", '
            '"telemetry": {"speedo": ' % (command_id, hold_id)
        )

    def _result_lines(self, before: int, command_id: int) -> list[str]:
        return [
            line
            for line in self.log[before:]
            if line.startswith(f"RESULT id={command_id} ")
        ]

    def test_an_unreadable_hold_reply_ends_it_and_releases_the_hold_at_once(self) -> None:
        audits = _AuditSink()
        self.state.audit_writer = audits
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token)
        before = len(self.log)
        self.assertEqual(
            self.post_result(self._cut(command_id, hold_id), inst=INST_CLIENT),
            (200, {"ok": True}),
        )
        result = self.await_result(command_id)
        self.assertEqual(
            (result.get("id"), result.get("ok"), result.get("error")),
            (command_id, 0, "reply_not_json"),
        )
        self.assertIn("position ", str(result.get("detail")))
        self.assertEqual(
            self._result_lines(before, command_id),
            [
                f"RESULT id={command_id} reply_not_json=1 non_finite=0 http=200 "
                "release=release_queued"
            ],
        )
        released = [event for event in audits if event.get("event") == "abandon_release"]
        self.assertEqual(
            [
                (event.get("command_id"), event.get("reason"), event.get("decision"))
                for event in released
            ],
            [(command_id, "reply_not_json", "release_queued")],
        )
        delivered = self._poll_commands("client")
        self.assertEqual(
            [(item["cmd"], item["args"]) for item in delivered],
            [("action_hold_cancel", {"hold_id": hold_id})],
        )
        status, again = self.state.enqueue_command(
            "action_hold",
            copy.deepcopy(HOLD_ARGS),
            peer="client",
            identity_payload=HOLD_OWNER,
            lease_token=token,
        )
        self.assertEqual((status, again.get("error")), (409, "hold_unreconciled"))
        self.assertEqual(self._abandon(command_id, token), (200, {"status": "noop"}))
        self.assertEqual(self._poll_commands("client"), [])

    def test_the_addons_retry_of_an_unreadable_reply_is_a_duplicate_with_one_release(
        self,
    ) -> None:
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token)
        raw = self._cut(command_id, hold_id)
        before = len(self.log)
        self.assertEqual(self.post_result(raw, inst=INST_CLIENT), (200, {"ok": True}))
        self.assertEqual(
            self.post_result(raw, inst=INST_CLIENT, retry=True),
            (200, {"ok": True, "duplicate": True}),
        )
        self.assertEqual(
            self._result_lines(before, command_id),
            [
                f"RESULT id={command_id} reply_not_json=1 non_finite=0 http=200 "
                "release=release_queued",
                f"RESULT id={command_id} reply_not_json=1 non_finite=0 http=200 "
                "retry=1 duplicate=1",
            ],
        )
        result = self.await_result(command_id)
        self.assertEqual(result.get("error"), "reply_not_json")
        cancels = [
            item
            for item in self._poll_commands("client")
            if item["cmd"] == "action_hold_cancel"
        ]
        self.assertEqual([item["args"] for item in cancels], [{"hold_id": hold_id}])

    def test_an_unreadable_reply_from_another_instance_is_discarded_and_audited(
        self,
    ) -> None:
        audits = _AuditSink()
        self.state.audit_writer = audits
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token, timeout_s=30.0)
        self.assertEqual(
            self.post_result(self._cut(command_id, hold_id), inst=INST_SERVER),
            (200, {"ok": True, "discarded": True}),
        )
        fenced = [event for event in audits if event.get("event") == "late_result_fenced"]
        self.assertEqual(len(fenced), 1, audits)
        self.assertEqual(
            (
                fenced[0].get("command_id"),
                fenced[0].get("reason"),
                fenced[0].get("decision"),
            ),
            (command_id, "instance_mismatch", "discarded"),
        )
        self.assertEqual(
            [event for event in audits if event.get("event") == "abandon_release"], []
        )
        self.assertNotIn(command_id, self.state._results)
        self.assertIn(command_id, self.state._broker_rows)
        self.assertEqual(self._poll_commands("client"), [])
        record = self.state._holds[hold_id]
        self.assertIs(record["closed"], False)
        self.assertIs(record["needs_fence"], False)

        good = json.dumps(
            {
                "id": command_id,
                "ok": 1,
                "hold_protocol": 1,
                "hold_id": hold_id,
                "cleanup_complete": 1,
            }
        )
        self.assertEqual(self.post_result(good, inst=INST_CLIENT), (200, {"ok": True}))
        self.assertEqual(self.await_result(command_id)["ok"], 1)
        record = self.state._holds[hold_id]
        self.assertIs(record["closed"], True)
        self.assertIs(record["needs_fence"], False)
        self.assertNotIn(command_id, self.state._broker_rows)

    def test_another_instance_cannot_touch_the_error_of_a_released_order(self) -> None:
        audits = _AuditSink()
        self.state.audit_writer = audits
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token, timeout_s=30.0)
        self.assertEqual(
            self.post_result(self._cut(command_id, hold_id), inst=INST_CLIENT),
            (200, {"ok": True}),
        )
        self.assertEqual(
            self.post_result(json.dumps({"id": command_id, "ok": 1}), inst=INST_SERVER),
            (200, {"ok": True, "discarded": True}),
        )
        fenced = [event for event in audits if event.get("event") == "late_result_fenced"]
        self.assertEqual([event.get("command_id") for event in fenced], [command_id], audits)
        self.assertEqual(self.await_result(command_id)["error"], "reply_not_json")

    def test_an_unreadable_copy_of_a_stored_spawn_answer_changes_nothing(self) -> None:
        _coordinator, token = self._owned()
        self._poll_commands("server", expansion=True)
        status, queued = self.state.enqueue_command(
            "ai_group_spawn",
            copy.deepcopy(SPAWN_WIRE),
            peer="server",
            identity_payload=HOLD_OWNER,
            lease_token=token,
            operation_timeout_s=30.0,
        )
        self.assertEqual(status, 200, queued)
        command_id = int(queued["id"])
        delivered = self._poll_commands("server", expansion=True)
        self.assertIn(command_id, [item["id"] for item in delivered])
        good = json.dumps({"id": command_id, "ok": 1, "spawned": 2})
        self.assertEqual(self.post_result(good, inst=INST_SERVER), (200, {"ok": True}))
        self.assertIs(self.state._broker_rows[command_id]["answered"], True)
        raw = '{"id": %d, "ok": 1, "spawned": 2, "telemetry": {"speedo": ' % command_id
        self.assertEqual(
            self.post_result(raw, inst=INST_SERVER),
            (200, {"ok": True, "duplicate": True}),
        )
        result = self.await_result(command_id)
        self.assertEqual((result.get("ok"), result.get("spawned")), (1, 2))
        self.assertEqual(self._poll_commands("server", expansion=True), [])
        self.assertEqual(
            [item["cmd"] for item in self.state._bound_queues[INST_SERVER]], []
        )

    def test_an_unreadable_reply_past_the_deadline_is_discarded_and_releases(self) -> None:
        now = [time.monotonic()]
        self.state._time_fn = lambda: now[0]
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token, timeout_s=5.0)
        now[0] += 6.0
        before = len(self.log)
        self.assertEqual(
            self.post_result(self._cut(command_id, hold_id), inst=INST_CLIENT),
            (200, {"ok": True, "discarded": True}),
        )
        self.assertNotIn(command_id, self.state._results)
        self.assertEqual(
            self._result_lines(before, command_id),
            [
                f"RESULT id={command_id} reply_not_json=1 non_finite=0 http=200 "
                "discarded=1 release=release_queued"
            ],
        )
        cancels = [
            item
            for item in self._poll_commands("client")
            if item["cmd"] == "action_hold_cancel"
        ]
        self.assertEqual([item["args"] for item in cancels], [{"hold_id": hold_id}])

    def test_the_lease_operation_is_finished_once_and_its_release_does_not_wait(
        self,
    ) -> None:
        coordinator, token = self._owned()
        status, queued = self.state.enqueue_command(
            "player_look_at",
            copy.deepcopy(RELEASE_WIRES["player_look_at"][1]),
            peer="client",
            identity_payload=HOLD_OWNER,
            lease_token=token,
            operation_timeout_s=30.0,
        )
        self.assertEqual(status, 200, queued)
        command_id = int(queued["id"])
        self.assertIn(command_id, [item["id"] for item in self._poll_commands("client")])
        self.assertEqual(self.state.pending_for_owner(HOLD_SESSION), 1)
        finished = mock.patch.object(
            coordinator,
            "finish_operation_exact",
            wraps=coordinator.finish_operation_exact,
        )
        spy = finished.start()
        self.addCleanup(finished.stop)
        raw = '{"id": %d, "ok": 1, "telemetry": {"speedo": ' % command_id
        self.assertEqual(self.post_result(raw, inst=INST_CLIENT), (200, {"ok": True}))
        self.assertNotIn(command_id, self.state._command_owner)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(spy.call_args.args[2], command_id)
        self.assertIs(spy.call_args.kwargs.get("command_succeeded"), False)
        releases = [
            item
            for item in self._poll_commands("client")
            if item["cmd"] == "player_look_at_release"
        ]
        self.assertEqual([item["args"] for item in releases], [{"command_id": command_id}])
        client = ClientIdentity.from_payload(HOLD_OWNER)
        status, released = coordinator.release(client, token, "owner_release")
        self.assertEqual((status, released.get("released")), (200, True), released)
        self.assertEqual(spy.call_count, 1)

    def test_a_quarantined_retail_release_is_degraded_and_the_answer_arrives(self) -> None:
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token)
        self.state.retail_probe = lambda: {
            "known": True,
            "processes": [{"name": "DayZ_x64.exe"}],
        }
        before = len(self.log)
        self.assertEqual(
            self.post_result(self._cut(command_id, hold_id), inst=INST_CLIENT),
            (200, {"ok": True}),
        )
        result = self.await_result(command_id)
        self.assertEqual(
            (result.get("id"), result.get("error")), (command_id, "reply_not_json")
        )
        self.assertEqual(
            self._result_lines(before, command_id),
            [
                f"RESULT id={command_id} reply_not_json=1 non_finite=0 http=200 "
                "release=cleanup_degraded"
            ],
        )
        self.assertEqual(
            [item["cmd"] for item in self.state._bound_queues[INST_CLIENT]], []
        )
        self.assertIn("test-run", self.state._hold_blocked_runs)

    def test_a_readable_hold_reply_with_a_lost_number_still_closes_the_hold(self) -> None:
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token)
        raw = (
            '{"id": %d, "ok": 1, "hold_protocol": 1, "hold_id": "%s", '
            '"cleanup_complete": 1, "duration_s": nan}'
        ) % (command_id, hold_id)
        self.assertEqual(self.post_result(raw, inst=INST_CLIENT), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(result["ok"], 1)
        self.assertIsNone(result["duration_s"])
        self.assertEqual(result["non_finite_fields"], ["duration_s"])
        record = self.state._holds[hold_id]
        self.assertIs(record["closed"], True)
        self.assertIs(record["needs_fence"], False)
        self.assertNotIn("test-run", self.state._hold_blocked_runs)

    def test_an_unreadable_lease_close_reply_is_rejected_and_never_clean(self) -> None:
        state = self.state
        client = ClientIdentity.from_payload(HOLD_OWNER)

        def cleanup(session_id: str, lease_id: str, reason: str, vehicle_active: bool):
            result = state.cleanup_owner(session_id, lease_id, reason, vehicle_active)
            state.fence_runs(["test-run"])
            return result

        coordinator, token = self._owned(cleanup)
        status, queued = state.enqueue_command(
            "camera_path_play",
            copy.deepcopy(RELEASE_WIRES["camera_path_play"][1]),
            peer="client",
            identity_payload=HOLD_OWNER,
            lease_token=token,
            operation_timeout_s=30.0,
        )
        self.assertEqual(status, 200, queued)
        play_id = int(queued["id"])
        self.assertIn(play_id, [item["id"] for item in self._poll_commands("client")])
        self.assertEqual(
            self.post_result('{"id": %d, "ok": 1}' % play_id, inst=INST_CLIENT),
            (200, {"ok": True}),
        )
        status, released = coordinator.release(client, token, "owner_release")
        self.assertEqual(status, 200, released)
        self.assertEqual(released["cleanup"].get("lease_close_enqueued"), 1, released)
        closes = [
            item for item in self._poll_commands("client") if item["cmd"] == "lease_close_client"
        ]
        self.assertEqual(len(closes), 1, closes)
        close_id = int(closes[0]["id"])
        raw = '{"id": %d, "ok": 1, "lease_close_client": {"state": "clean"' % close_id
        self.assertEqual(self.post_result(raw, inst=INST_CLIENT), (200, {"ok": True}))
        row = coordinator._lease_end_rows[("test-run", "client")]
        self.assertEqual(row.state, "owed")
        self.assertEqual(row.reasons, ["close_rejected:reply_not_json"])
        round_ = coordinator._lease_end_round
        self.assertIsNotNone(round_)
        assert round_ is not None
        self.assertEqual(
            [item for item in round_.settled if item.get("peer") == "client"], []
        )

    def test_an_unreadable_cancel_reply_is_discarded_and_clears_no_fence(self) -> None:
        _coordinator, token = self._owned()
        command_id, hold_id = self._armed_hold(token)
        abandoned = self.state.abandon_command(command_id, "cancelled")
        self.assertEqual(abandoned.get("status"), "release_queued", abandoned)
        cancel_id = int(abandoned["release_id"])
        delivered = self._poll_commands("client")
        self.assertIn(
            cancel_id,
            [item["id"] for item in delivered if item["cmd"] == "action_hold_cancel"],
        )
        self.assertIn("test-run", self.state._hold_blocked_runs)
        raw = (
            '{"id": %d, "ok": 1, "hold_protocol": 1, "hold_id": "%s", "note": "'
            % (cancel_id, hold_id)
        )
        self.assertEqual(
            self.post_result(raw, inst=INST_CLIENT), (200, {"ok": True})
        )
        self.assertNotIn(cancel_id, self.state._results)
        self.assertIsNone(self.state.take_result(cancel_id))
        self.assertNotIn(cancel_id, self.state._fire_and_forget_ids)
        self.assertIn("test-run", self.state._hold_blocked_runs)
        self.assertIs(self.state._holds[hold_id]["closed"], False)
        self.assertIs(self.state._holds[hold_id]["needs_fence"], True)

    def test_a_duplicated_key_leaves_no_empty_non_finite_fields(self) -> None:
        command_id = self.delivered()
        raw = '{"id": %d, "ok": 1, "a": nan, "a": 1.0}' % command_id
        self.assertEqual(self.post_result(raw, inst=INST_SERVER), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(self.without_meta(result), {"id": command_id, "ok": 1, "a": 1.0})

    def test_every_release_source_releases_on_its_unreadable_reply(self) -> None:
        registry = loopback.RELEASE_REGISTRY
        self.assertTrue(registry)
        for index, (source, release, _builder) in enumerate(registry):
            with self.subTest(source=source):
                if index:
                    self.tearDown()
                    self.setUp()
                self._registry_entry_releases_once(source, release)

    def _registry_entry_releases_once(self, source: str, release: str) -> None:
        self.assertIn(source, RELEASE_WIRES, f"no wire arguments for {source}")
        peer, wire = RELEASE_WIRES[source]
        _coordinator, token = self._owned()
        if peer == "server":
            self._poll_commands("server", expansion=True)
        status, queued = self.state.enqueue_command(
            source,
            copy.deepcopy(wire),
            peer=peer,
            identity_payload=HOLD_OWNER,
            lease_token=token,
        )
        self.assertEqual(status, 200, queued)
        command_id = int(queued["id"])
        delivered = self._poll_commands(peer, expansion=peer == "server")
        self.assertIn(command_id, [item["id"] for item in delivered])
        instance = INST_SERVER if peer == "server" else INST_CLIENT
        raw = '{"id": %d, "ok": 1, "telemetry": {"speedo": ' % command_id
        self.assertEqual(self.post_result(raw, inst=instance), (200, {"ok": True}))
        result = self.await_result(command_id)
        self.assertEqual(
            (result.get("id"), result.get("ok"), result.get("error")),
            (command_id, 0, "reply_not_json"),
        )
        after = self._poll_commands(peer, expansion=peer == "server")
        self.assertEqual([item["cmd"] for item in after], [release], after)


if __name__ == "__main__":
    unittest.main()
