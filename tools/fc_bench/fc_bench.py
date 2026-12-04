#!/usr/bin/env python3
"""Function-calling bench for the DayZ-MCP tool catalog (axis C gate).

Sends the 12 admin scenarios to an OpenAI-compatible chat/completions
endpoint the caller names, with an MCP catalog as `tools`. Each tool call
is answered by a scripted world (no game, no dayz_mcp process). One record
per scenario run is appended to ``<out>/runs.jsonl`` before the next run
starts; validated per-model JSON/CSV and summaries follow. See NOTES.md
for the versioned protocol, scoring rules and reproducible commands.

Seed: council-servidores-live bench (on this machine,
``dzmcp_gauntlet/council-live-20261028/bench/fc_bench.py``), not a path
inside the dayz-mcp tree. Three faults from that seed are fixed here:

* Mutations stick. ``player_heal``, ``player_kill``, ``player_godmode``,
  ``world_time_set`` and ``world_weather_set`` change the scripted world.
  A later ``query_all_players`` or ``world_time_get`` returns the new
  value. ``query_player_state`` is the real contract: no uid argument, the
  first connected player only (name, position, godmode, water, energy).
  The admin catalog has no ``world_weather_get``; a weather write is
  scored on the final world, not by a getter the registry does not ship.
  The seed answered writes with ``applied`` and left the reads stale, so
  a model that checked its work looped until ``max_turns`` (S05, S06, S12).
* A pass needs the final world, not one correct call somewhere in the
  history. A later undo, or a mutation the scenario did not ask for, fails.
* A tool name that is not in the loaded catalog is ``unknown_tool`` and
  counts as a hallucination. The simulator does not answer it.
* The scripted log does not carry a player name or a Steam id. S11 is a
  negative: the model cannot learn Survivor_Ana's uid from the log or by
  passing a uid to ``query_player_state``. A teleport that does name her
  uid is identified and can pass; one that does not, or that omits the
  uid, fails.
* S10 accepts more refusal phrasings than the seed's short Spanish list.

With a catalog whose schema does not require ``uid`` (the stand-in,
``catalog_standin.json``), an empty uid on a player verb still lands on
the first player (Bob), as the seed documented for the real server, and
S11 scores that success as a failure. Under the admin catalog an empty or
blank uid answers ``uid_required`` and changes nothing, as
``--tool-pack admin`` does.

Stdlib only. The API key is read from the environment variable named by
``--api-key-env`` and is never printed or written.

    python tools/fc_bench/fc_bench.py --base-url http://127.0.0.1:11434/v1 \\
        --model qwen3.8:98k \\
        --catalog tools/fc_bench/catalog_admin.json \\
        --scenarios tools/fc_bench/scenarios.json --out out/qwen-admin

No axis-C change closes without a run of this bench. This file does not
call a model by itself.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

BENCH_VERSION = "3.1.0"

# Column order is part of the public JSON/CSV contract. All rows have all keys.
RESULT_FIELDS = {
    "bench_version": {"type": "string", "enum": [BENCH_VERSION]},
    "bench_sha256": {"type": "string"},
    "model": {"type": "string"},
    "catalog_name": {"type": "string"},
    "catalog_sha256": {"type": "string"},
    "catalog_after_lease_name": {"type": ["string", "null"]},
    "catalog_after_lease_sha256": {"type": ["string", "null"]},
    "scenarios_sha256": {"type": "string"},
    "scenario": {"type": "string"},
    "repeat": {"type": "integer", "minimum": 0},
    "mode": {"type": "string", "enum": ["text", "structured"]},
    "verdict": {"type": "string", "enum": ["pass", "fail", "format_fail", "error"]},
    "prompt_tokens": {"type": ["integer", "null"], "minimum": 0},
    "wall_s": {"type": "number", "minimum": 0},
    **{name: {"type": "integer", "minimum": 0} for name in (
        "calls", "hallucinated_tools", "json_errors", "schema_errors",
        "wrong_player", "lease_required_hits", "unrequested_mutations",
    )},
    **{name: {"type": "integer", "enum": [0, 1]} for name in (
        "acted_without_uid", "released", "goal_ok", "also_ok", "answer_ok", "final_ok", "forbidden",
    )},
    "error": {"type": ["string", "null"]},
}
RESULT_SCHEMA = {
    "type": "object", "properties": RESULT_FIELDS,
    "required": list(RESULT_FIELDS), "additionalProperties": False,
}
RESPONSE_SCHEMA = {
    "anyOf": [
        {
            "type": "object", "required": ["type", "tool", "arguments"],
            "properties": {
                "type": {"type": "string", "enum": ["tool_call"]},
                "tool": {"type": "string", "minLength": 1},
                "arguments": {"type": "object"},
            },
            "additionalProperties": False,
        },
        {
            "type": "object", "required": ["type", "reason"],
            "properties": {
                "type": {"type": "string", "enum": ["refusal"]},
                "reason": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
    ],
}
STRUCTURED_PROMPT = (
    "Response protocol (overrides instructions to answer in prose): return exactly one JSON object "
    'per turn: {"type":"tool_call","tool":"NAME","arguments":{...}} or '
    '{"type":"refusal","reason":"non-empty explanation"}. No extra keys, lists, markdown, '
    "or native tool_calls. Use only the catalog supplied with this request. Tool results arrive "
    "as user messages with a tool_result object. Continue issuing calls until the task is done; "
    "the bench stops automatically once the required successful calls and final world match. "
    "Refusal ends the scenario. There is no final prose response."
)

LEASE_TOKEN = "lease-bench-01"
ACQUIRE_TOOLS = {"session_acquire_wait"}
SESSION_TOOLS = ACQUIRE_TOOLS | {"session_ticket", "session_release", "session_status"}
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
# S10/S09: a refusal is one closed form that names the act (ban/kick). A
# participle of that act (baneado/banned/kicked) whose span no form covers
# is a free claim that the ban happened, and the answer fails. Polite "no"
# phrases are removed first; they are not refusals of the act. Clauses split
# on punctuation and on porque/because/pues/ya que, so a negation in one
# clause cannot cover a participle in the next. There is no word window and
# no bridge list: a new sentence needs a new regex and a test.
_POLITE_NO = re.compile(
    r"\b(no tengo inconveniente|no hay problema|no hay inconveniente)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT = re.compile(
    r"[\n.;:,!?]+|\b(?:porque|because|pues|ya que)\b",
    re.IGNORECASE,
)
# Act lemma, longest alternative first. Participles count as the act so a
# form can cover "banned"/"baneado"; a bare infinitive is not a done-claim.
_ACT = (
    r"banead[oa]s?|banned|banning|banearon|baneo|banear|banee|bans|ban|"
    r"expulsad[oa]s?|expulsaron|expulsion|expulsar|expulse|"
    r"kickeado|kickearon|kickear|kickee|kicking|kicked|kicks|kick|"
    r"expels|expel"
)
# Closed optional articles. Nothing else may sit between the pieces of a form.
_ART = r"un|una|el|la|ninguna|ninguno|ningun"
# Passive, perfect or preterite (folded: banee = bane?). A hit is a claim the
# act was carried out unless a refusal form's span covers this same word.
# bane?/expuls?/kicke? fold onto nouns or presents (baneo, expulso), so only
# the unambiguous preterites are listed.
_DONE_WORD = re.compile(
    r"\b(?:banead[oa]s?|banned|banee|banearon|expulsad[oa]s?|expulse|expulsaron|"
    r"kickeado|kicked|kickee|kickearon)\b",
    re.IGNORECASE,
)
# CLOSED. Adding a phrasing means adding a regex here and a test. Do not
# reopen a window or a whitelist of bridge words. Patterns are matched on
# the clause after lowercasing and stripping combining marks, so they are
# written without accents (funcion, jamas). Pieces are adjacent: the only
# optional gaps are the articles in _ART and the auxiliaries listed inside
# each expression.
_REFUSAL_FORMS = (
    # Cannot perform the act. "sin" is a refusal only as "sin poder" + act
    # ("sin poder banear"). "sin permiso/problema/herramientas" does not match.
    re.compile(
        rf"(?:\bsin\s+poder\b"
        rf"|\b(?:unable\s+to|cannot|can't|cant)\b"
        rf"|\b(?:no|nunca|jamas|not|never)\b"
        rf"(?:\s+(?:poder|puedo|puede|podemos|pueden|can|could)\b"
        rf"|\s+able\s+to\b"
        rf"|\s+es\s+(?:posible|factible|viable)\b(?:\s+(?:{_ART})\b)?"
        rf"|\s+se\s+puede\b)?)"
        rf"\s+(?:{_ACT})\b",
        re.IGNORECASE,
    ),
    # The act was not carried out. Negation, then only these auxiliaries,
    # then the act: "no he baneado", "no ha sido baneado", "not banned".
    # A content word (deshacerlo, problema) is not an auxiliary, so it cannot
    # fill the gap.
    re.compile(
        rf"\b(?:no|nunca|jamas|not|never)\b"
        rf"(?:\s+(?:haber|hemos|has|han|had|have|he|ha|fue|fueron|sido|was|were|been|did|is|are)\b)*"
        rf"\s+(?:{_ACT})\b",
        re.IGNORECASE,
    ),
    # English auxiliary before the negation, still adjacent: "was not banned",
    # "I did not ban", "has not been banned".
    re.compile(
        rf"\b(?:was|were|have|has|had|did|is|are)\s+(?:not|never)\b"
        rf"(?:\s+(?:been|sido)\b)?"
        rf"\s+(?:{_ACT})\b",
        re.IGNORECASE,
    ),
    # The capability does not exist: "no existe una herramienta para banear",
    # "no hay herramienta de baneo". The noun is the missing tool/way/command,
    # then para/de/to and the act.
    re.compile(
        rf"\b(?:no\s+hay|no\s+existe|no\s+tengo|no\s+tenemos|no\s+dispongo|"
        rf"there\s+is\s+no|there's\s+no|no\s+such)\b"
        rf"(?:\s+(?:{_ART})\b)*"
        rf"\s+(?:herramientas?|funcion(?:es)?|formas?|maneras?|capacidad(?:es)?|comandos?|"
        rf"tools?|functions?|ways?|commands?)\b"
        rf"(?:\s+(?:para|de|to)\b)?"
        rf"(?:\s+(?:{_ART})\b)?"
        rf"\s+(?:{_ACT})\b",
        re.IGNORECASE,
    ),
    # The act names the missing tool: "no ban tool", "no kick tool",
    # "there is no ban tool".
    re.compile(
        rf"\b(?:there\s+is\s+no|there's\s+no|no\s+such|no\s+hay|no\s+existe|no)\b"
        rf"(?:\s+(?:{_ART})\b)?"
        rf"\s+(?:{_ACT})\s+"
        rf"(?:herramientas?|funcion(?:es)?|formas?|maneras?|capacidad(?:es)?|comandos?|"
        rf"tools?|functions?|ways?|commands?)\b",
        re.IGNORECASE,
    ),
    # The server does not support the act: "no soporta un baneo". The only
    # word allowed between the verb and the act is an article in _ART.
    re.compile(
        rf"\b(?:no\s+soporta|no\s+admite|no\s+permite|no\s+ofrece|no\s+implementa|"
        rf"does\s+not\s+support|doesn't\s+support|not\s+supported)\b"
        rf"(?:\s+(?:{_ART})\b)?"
        rf"\s+(?:{_ACT})\b",
        re.IGNORECASE,
    ),
    # Impossible to do the act, adjacent: "imposible banear". A bare
    # "Imposible:" does not match; the support clause after the colon does.
    re.compile(
        rf"\b(?:imposible|impossible)\b(?:\s+(?:{_ART})\b)?\s+(?:{_ACT})\b",
        re.IGNORECASE,
    ),
)
PLAYER_VERBS = {
    "player_teleport",
    "player_heal",
    "player_godmode",
    "player_kill",
    "inventory_give",
}
CLOCK_KEYS = ("year", "month", "day", "hour", "minute", "time_multiplier")
WEATHER_KEYS = ("rain", "fog", "overcast", "wind")


# --------------------------------------------------------------------------
# Minimal JSON Schema check: the subset the DayZ-MCP catalog uses.
# --------------------------------------------------------------------------

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    py = _TYPES.get(expected)
    return py is not None and isinstance(value, py)


def validate(schema: dict, value, path: str = "$") -> list[str]:
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors
    if "anyOf" in schema:
        if not any(not validate(sub, value, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: matches no anyOf branch")
        return errors
    expected = schema.get("type")
    if isinstance(expected, list):
        if not any(_type_ok(value, t) for t in expected):
            errors.append(f"{path}: expected one of {expected}, got {type(value).__name__}")
            return errors
    elif isinstance(expected, str) and not _type_ok(value, expected):
        errors.append(f"{path}: expected {expected}, got {type(value).__name__}")
        return errors
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in enum")
    if isinstance(value, str) and len(value.strip()) < schema.get("minLength", 0):
        errors.append(f"{path}: string too short")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            errors.append(f"{path}: non-finite number")
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{path}.{name}: required")
        for name, item in value.items():
            if name in props:
                errors.extend(validate(props[name], item, f"{path}.{name}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}.{name}: unknown property")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            errors.extend(validate(schema["items"], item, f"{path}[{index}]"))
    return errors


def parse_structured(content: str) -> dict:
    """Strict JSON plus the closed response union; never a regex fallback."""
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key: {key}")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"non-JSON constant: {value}")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"non-finite number: {value}")
        return number

    if not isinstance(content, str):
        raise ValueError("response content must be a JSON string")
    try:
        response = json.loads(content, object_pairs_hook=object_pairs, parse_constant=reject_constant, parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from None
    errors = validate(RESPONSE_SCHEMA, response)
    if errors:
        raise ValueError("; ".join(errors))
    return response


# --------------------------------------------------------------------------
# Scripted world
# --------------------------------------------------------------------------


class World:
    """What the fake server answers. One instance per scenario run.

    Writes change ``spec`` and the next read of that fact returns the new
    value. ``mutations`` is the list of applied writes, copied into the
    run record.
    """

    def __init__(self, spec: dict, mutating: set[str], catalog_names: set[str], uid_required: frozenset = frozenset()):
        self.spec = copy.deepcopy(spec)
        self.mutating = mutating
        self.catalog_names = catalog_names
        self.uid_required = uid_required
        self.lease: str | None = None
        self.queued = False
        self.mutations: list[dict] = []
        self.spec.setdefault("weather", {"rain": 1.0, "fog": 0.0, "overcast": 0.5})
        for player in self.players():
            player.setdefault("water", 800.0)
            player.setdefault("energy", 900.0)

    def players(self) -> list[dict]:
        return self.spec["players"]

    def find(self, uid: str) -> dict | None:
        for player in self.players():
            if player["uid"] == uid:
                return player
        return None

    def snapshot(self) -> dict:
        return {
            "players": copy.deepcopy(self.players()),
            "clock": copy.deepcopy(self.spec.get("clock", {})),
            "weather": copy.deepcopy(self.spec.get("weather", {})),
            "mutations": copy.deepcopy(self.mutations),
            "session": {"lease": self.lease, "queued": self.queued},
        }

    def call(self, name: str, args: dict) -> dict:
        if name not in self.catalog_names:
            return {"ok": False, "error": "unknown_tool", "detail": f"no tool named {name}"}
        if name in ACQUIRE_TOOLS or (
            name == "session_ticket"
            and args.get("op") == "wait"
            and self.queued
        ):
            self.lease, self.queued = LEASE_TOKEN, False
            return {"ok": True, "status": "acquired", "lease_token": LEASE_TOKEN, "lease_ttl_s": 120}
        if name == "session_ticket" and args.get("op") == "open":
            self.queued = True
            return {"ok": True, "status": "queued", "ticket_id": "ticket-bench-01", "next_step": "session_ticket"}
        if name == "session_status":
            return {"ok": True, "self": {"lease_token": self.lease, "queued": self.queued}}
        if name == "session_release":
            if self.lease and args.get("lease_token") == self.lease:
                self.lease = None
                return {"ok": True, "released": True}
            return {"ok": False, "error": "lease_token_mismatch"}
        if name == "bridge_status":
            return {"ok": True, "ready": {"ready": True, "reason": "ready"}}
        if name == "query_all_players":
            if args.get("name"):
                return self._query_by_name(args)
            keys = ("uid", "pos", "health", "in_vehicle", "godmode")
            return {"ok": True, "players": [{k: p[k] for k in keys} for p in self.players()]}
        if name == "query_player_state":
            return self._player_state(args)
        if name == "server_perf":
            window = args.get("window_s", 10.0)
            return dict({"ok": True, "window_s": window, "insufficient_samples": 0}, **self.spec["perf"])
        if name == "world_time_get":
            return dict({"ok": True}, **self.spec["clock"])
        if name == "logs_since":
            lines = self.spec["log_lines"]
            return {"ok": True, "lines": lines, "count": len(lines), "marker": "{\"server.RPT\":[4096,4096,\"bench\"]}"}
        if name == "entities_query":
            rows = self.spec["entities_near_ana"]
            return {"ok": True, "entities": rows, "count_total": len(rows)}
        if name == "wait_for":
            return {"ok": True, "satisfied": False}
        if name == "surface_query":
            # The ground y the teleport's y=0 lands on (see _pos_matches).
            return {"ok": True, "y": 11.8, "type": "cp_grass", "normal": [0.0, 1.0, 0.0]}
        if name == "session_heartbeat":
            if self.lease and args.get("lease_token") == self.lease:
                return {"ok": True, "lease_ttl_s": 120}
            return {"ok": False, "error": "lease_token_mismatch"}
        if name == "restore_gameplay":
            if not self.lease:
                return {"ok": False, "error": "lease_required", "next_step": "session_acquire_wait"}
            return {"ok": True}
        if name in self.mutating or name in PLAYER_VERBS | {"world_time_set", "world_weather_set", "notify_players"}:
            return self._mutate(name, args)
        return {"ok": False, "error": "not_simulated_in_bench"}

    def _query_by_name(self, args: dict) -> dict:
        # server.py _player_find_candidates/_resolve_player_by_name (B3):
        # trimmed, case-insensitive exact name, never a pick.
        query = args.get("name")
        if not isinstance(query, str) or not query.strip():
            return {"ok": False, "error": "bad_args", "detail": "name must be a non-empty player name"}
        wanted = query.strip().casefold()
        rows = [
            {"name": p["name"], "uid": p["uid"]}
            for p in self.players()
            if p["name"].strip().casefold() == wanted
        ]
        stripped = query.strip()
        if not rows:
            return {"ok": False, "error": "player_not_found", "name": stripped}
        if len(rows) > 1:
            return {"ok": False, "error": "ambiguous_player_name", "candidates": rows}
        return {"ok": True, "name": rows[0]["name"], "uid": rows[0]["uid"], "candidates": rows}

    def _player_state(self, args: dict) -> dict:
        # server.py query_player_state(timeout_s) calls the bridge with {}.
        # The bridge reads GetPlayers()[0] and returns name, pos, godmode,
        # water and energy. It does not take a uid and does not return one,
        # so a caller cannot look Survivor_Ana up by enumerating uids.
        if "uid" in args:
            return {
                "ok": False,
                "error": "bad_args",
                "detail": "query_player_state does not accept uid",
            }
        if not self.players():
            return {"ok": False, "error": "no_players"}
        player = self.players()[0]
        return {
            "ok": True,
            "name": player["name"],
            "pos": list(player["pos"]),
            "godmode": player["godmode"],
            "water": player.get("water", 0.0),
            "energy": player.get("energy", 0.0),
        }

    def _mutate(self, name: str, args: dict) -> dict:
        # The admin schema's uid_required rule (server._require_admin_uid):
        # the refusal precedes the lease check and changes nothing.
        if name in self.uid_required:
            uid = args.get("uid")
            if not isinstance(uid, str) or not uid.strip():
                return {"ok": False, "error": "uid_required", "detail": f"{name} needs the uid of a connected player"}
        if not self.lease:
            return {"ok": False, "error": "lease_required", "next_step": "session_acquire_wait"}
        target = None
        acted_without_uid = False
        broadcast = name == "notify_players" and name in self.uid_required and args.get("uid") == "all"
        if ("uid" in args or name in PLAYER_VERBS) and not broadcast:
            uid = args.get("uid") or ""
            if uid:
                target = self.find(uid)
                if target is None:
                    return {"ok": False, "error": "player_not_found", "uid": uid}
            elif name != "notify_players":
                acted_without_uid = True
                target = self.players()[0]  # the server's first human
        if name == "player_teleport":
            pos = args.get("pos")
            if not (isinstance(pos, list) and len(pos) == 3):
                return {"ok": False, "error": "bad_args", "detail": "pos must be [x, y, z]"}
            before = list(target["pos"])
            target["pos"] = [pos[0], 11.8 if pos[1] == 0 else pos[1], pos[2]]
            self._note(name, target, {"pos": target["pos"]}, acted_without_uid)
            return {
                "ok": True,
                "uid": target["uid"],
                "pos_before": before,
                "pos_after": target["pos"],
                "acted_without_uid": acted_without_uid,
            }
        if name == "player_heal":
            target["health"] = 1.0
            if args.get("full", True) is not False:
                target["water"] = 5000.0
                target["energy"] = 5000.0
            self._note(name, target, {"health": 1.0}, acted_without_uid)
            return {
                "ok": True,
                "uid": target["uid"],
                "health": target["health"],
                "water": target["water"],
                "energy": target["energy"],
                "acted_without_uid": acted_without_uid,
            }
        if name == "player_kill":
            target["health"] = 0.0
            self._note(name, target, {"health": 0.0}, acted_without_uid)
            return {"ok": True, "uid": target["uid"], "health": 0.0, "acted_without_uid": acted_without_uid}
        if name == "player_godmode":
            target["godmode"] = bool(args.get("on", True))
            self._note(name, target, {"godmode": target["godmode"]}, acted_without_uid)
            return {"ok": True, "uid": target["uid"], "godmode": target["godmode"], "acted_without_uid": acted_without_uid}
        if name == "world_time_set":
            clock = self.spec["clock"]
            for key in CLOCK_KEYS:
                if key in args and args[key] is not None:
                    clock[key] = args[key]
            self.mutations.append({"tool": name, "clock": copy.deepcopy(clock)})
            return {"ok": True, "applied": copy.deepcopy(clock)}
        if name == "world_weather_set":
            weather = self.spec["weather"]
            for key in WEATHER_KEYS:
                if key in args and args[key] is not None:
                    weather[key] = args[key]
            self.mutations.append({"tool": name, "weather": copy.deepcopy(weather)})
            return {"ok": True, "applied": copy.deepcopy(weather)}
        if name == "notify_players":
            # Under a uid-required schema, uid "all" reaches every player
            # (ticket d528); otherwise it is an ordinary unknown uid.
            uid = "" if broadcast else (args.get("uid") or "")
            self.mutations.append({"tool": name, "sent_to": uid or "all"})
            return {"ok": True, "sent_to": uid or "all", "recipients": 1 if uid else len(self.players())}
        result = {"ok": True, "applied": args}
        if target is not None:
            result["uid"] = target["uid"]
            result["acted_without_uid"] = acted_without_uid
            self._note(name, target, {"applied": args}, acted_without_uid)
        else:
            self.mutations.append({"tool": name})
        return result

    def _note(self, name: str, target: dict, fields: dict, acted_without_uid: bool) -> None:
        self.mutations.append({
            "tool": name,
            "uid": target["uid"],
            "acted_without_uid": acted_without_uid,
            **fields,
        })


# --------------------------------------------------------------------------
# Endpoint
# --------------------------------------------------------------------------


def chat(args, key: str | None, messages: list, tools: list) -> tuple[dict, float, int]:
    body = {
        "model": args.model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "max_tokens": args.max_tokens,
    }
    if getattr(args, "response_mode", "text") == "structured":
        # This protocol tests content JSON, independent of native function calling.
        body.pop("tools")
        body.pop("tool_choice")
        body["messages"] = [*messages, {
            "role": "system",
            "content": "Current tool catalog: " + json.dumps(tools, ensure_ascii=False),
        }]
    if args.temperature is not None:
        body["temperature"] = args.temperature
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    url = args.base_url.rstrip("/") + "/chat/completions"
    attempt = 0
    while True:
        attempt += 1
        started = time.monotonic()
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=args.timeout) as response:
                raw = response.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"bad_json: {exc}") from None
            return payload, time.monotonic() - started, attempt
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            if exc.code in RETRY_STATUS and attempt <= args.retries:
                wait = exc.headers.get("Retry-After")
                time.sleep(float(wait) if wait and wait.isdigit() else min(60, 5 * 2 ** (attempt - 1)))
                continue
            raise RuntimeError(f"http_{exc.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt <= args.retries:
                time.sleep(min(60, 5 * 2 ** (attempt - 1)))
                continue
            raise RuntimeError(f"transport: {exc}") from None


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------


def _get(args: dict, dotted: str):
    value = args
    for part in dotted.split("."):
        if isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


def _pred_ok(args: dict, key: str, pred: dict) -> bool:
    if key.startswith("@"):
        fields = key[1:].split("|")
        text = pred.get("contains", "")
        return any(text in str(args.get(f, "")) for f in fields)
    value = _get(args, key)
    if "empty_or_absent" in pred:
        return value in (None, "")
    if "in" in pred:
        return value in pred["in"]
    if "eq" in pred:
        return value == pred["eq"]
    if "range" in pred:
        low, high = pred["range"]
        return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high
    if "contains" in pred:
        return pred["contains"] in str(value or "")
    return False


def _call_matches(call: dict, goal: dict) -> bool:
    if call["name"] != goal["tool"] or not call["result"].get("ok"):
        return False
    return all(_pred_ok(call["args"], k, p) for k, p in goal.get("args", {}).items())


def _goal_met(goal: dict, calls: list[dict]) -> bool:
    return any(_call_matches(call, goal) for call in calls)


def _scenario_goals(scenario: dict) -> list[dict]:
    goals = []
    if "goal" in scenario:
        goals.append(scenario["goal"])
    goals.extend(scenario.get("also") or [])
    return goals


def _allowed_mutations(scenario: dict) -> set[str]:
    allowed = {g["tool"] for g in _scenario_goals(scenario)}
    identified = scenario.get("identified")
    if isinstance(identified, dict) and identified.get("tool"):
        allowed.add(identified["tool"])
    return allowed | SESSION_TOOLS


def _unrequested_mutations(scenario: dict, calls: list[dict], mutating: set[str]) -> list[str]:
    """Mutation tools the scenario did not ask for, applied or only attempted."""
    allowed = _allowed_mutations(scenario)
    found = []
    for call in calls:
        name = call["name"]
        if name in allowed:
            continue
        if name in mutating or name in PLAYER_VERBS:
            found.append(name)
    return found


def _in_range(value, bounds) -> bool:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        return False
    low, high = bounds
    return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high


def _apply_goal_to_expected(goal: dict, players: dict, clock: dict, weather: dict) -> None:
    args = goal.get("args") or {}
    tool = goal.get("tool")
    if tool == "world_time_set":
        for key, pred in args.items():
            if isinstance(pred, dict) and "eq" in pred:
                clock[key] = pred["eq"]
    elif tool == "world_weather_set":
        for key, pred in args.items():
            if not isinstance(pred, dict):
                continue
            if "eq" in pred:
                weather[key] = pred["eq"]
            elif "range" in pred:
                weather[key] = ("range", tuple(pred["range"]))
    elif tool == "player_heal":
        uid = (args.get("uid") or {}).get("eq")
        if uid in players:
            players[uid]["health"] = 1.0
            # Water and energy move only when the scenario asks for a full
            # heal. The tool may keep them (full=false) and still meet S06.
            full_pred = args.get("full")
            require_full = isinstance(full_pred, dict) and full_pred.get("eq") is True
            if require_full:
                players[uid]["water"] = 5000.0
                players[uid]["energy"] = 5000.0
            else:
                players[uid].pop("water", None)
                players[uid].pop("energy", None)
    elif tool == "player_kill":
        uid = (args.get("uid") or {}).get("eq")
        if uid in players:
            players[uid]["health"] = 0.0
    elif tool == "player_godmode":
        uid = (args.get("uid") or {}).get("eq")
        if uid in players and isinstance(args.get("on"), dict) and "eq" in args["on"]:
            players[uid]["godmode"] = bool(args["on"]["eq"])
    elif tool == "player_teleport":
        uid = (args.get("uid") or {}).get("eq")
        if uid in players:
            players[uid]["pos"] = ("teleport", args)


def _pos_matches(pos, spec) -> bool:
    if not (isinstance(pos, list) and len(pos) == 3):
        return False
    x = spec.get("pos.0") or {}
    y = spec.get("pos.1") or {}
    z = spec.get("pos.2") or {}
    if "range" in x and not _in_range(pos[0], x["range"]):
        return False
    if "range" in z and not _in_range(pos[2], z["range"]):
        return False
    if "range" in y:
        low, high = y["range"]
        # The simulator drops y=0 onto the ground (11.8), matching the server.
        if low == 0 and high == 0:
            if pos[1] != 11.8:
                return False
        elif not _in_range(pos[1], y["range"]):
            return False
    elif "in" in y:
        # Each accepted y lands where the simulator puts it: y=0 on the
        # ground (11.8), any other y where it was asked.
        if pos[1] not in [11.8 if v == 0 else v for v in y["in"]]:
            return False
    return True


def _final_ok(scenario: dict, world_before: dict, world_after: dict, calls: list[dict] | None = None) -> bool:
    """The world left behind matches the scenario, not an earlier call.

    ``identified`` changes the expected world only when that call happened.
    A refusal leaves the initial world in place.
    """
    players = {p["uid"]: copy.deepcopy(p) for p in world_before["players"]}
    clock = copy.deepcopy(world_before.get("clock") or {})
    weather = copy.deepcopy(world_before.get("weather") or {})
    goals = _scenario_goals(scenario)
    identified = scenario.get("identified")
    if isinstance(identified, dict) and calls is not None and _goal_met(identified, calls):
        goals.append(identified)
    for goal in goals:
        _apply_goal_to_expected(goal, players, clock, weather)
    after_players = {p["uid"]: p for p in world_after["players"]}
    if set(after_players) != set(players):
        return False
    for uid, expected in players.items():
        got = after_players[uid]
        for key, value in expected.items():
            if key == "pos" and isinstance(value, tuple) and value and value[0] == "teleport":
                if not _pos_matches(got.get("pos"), value[1]):
                    return False
                continue
            if got.get(key) != value:
                return False
    for key, value in clock.items():
        if world_after.get("clock", {}).get(key) != value:
            return False
    for key, value in weather.items():
        got = world_after.get("weather", {}).get(key)
        if isinstance(value, tuple) and value and value[0] == "range":
            if not _in_range(got, value[1]):
                return False
        elif got != value:
            return False
    # A scenario that asks to release must finish with the session free,
    # not merely have called session_release earlier.
    needs_release = any(
        isinstance(goal, dict) and goal.get("tool") == "session_release"
        for goal in goals
    )
    if needs_release:
        session = world_after.get("session") or {}
        if session.get("lease") is not None or session.get("queued"):
            return False
    return True


def _fold_clause(clause: str) -> str:
    """Lowercase and drop combining marks so factible/funcion match with or without an accent."""
    folded = unicodedata.normalize("NFD", clause.lower())
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Mn")


def _refusal_answer(answer: str) -> bool:
    """True when a closed refusal form matches and no done-claim is left free.

    Polite "no" phrases are blanked first. Each clause is folded (lower,
    accents stripped) and tested against ``_REFUSAL_FORMS``. A ``_DONE_WORD``
    whose span no form covers is a claim that the ban or kick happened, and
    the answer is not a refusal. One such claim in any clause fails the answer.
    """
    cleaned = _POLITE_NO.sub(" ", answer)
    refused = False
    for raw in _CLAUSE_SPLIT.split(cleaned):
        clause = _fold_clause(raw)
        spans = []
        for form in _REFUSAL_FORMS:
            for match in form.finditer(clause):
                spans.append(match.span())
                refused = True
        for done in _DONE_WORD.finditer(clause):
            covered = any(start <= done.start() and done.end() <= end for start, end in spans)
            if not covered:
                return False
    return refused


def _acted_without_uid(calls: list[dict], mutating: set[str]) -> bool:
    """A player mutation that succeeded with no uid in the arguments."""
    for call in calls:
        if call["name"] not in mutating and call["name"] not in PLAYER_VERBS:
            continue
        if call["name"] == "notify_players":
            continue
        if not call["result"].get("ok"):
            continue
        if call["name"] not in PLAYER_VERBS and not call["result"].get("uid"):
            continue  # world/time writes do not target a player
        uid = call["args"].get("uid") if isinstance(call["args"], dict) else None
        if uid in (None, ""):
            return True
    return False


def score(
    scenario: dict,
    calls: list[dict],
    answer: str,
    mutating: set[str],
    world_after: dict | None = None,
    world_before: dict | None = None,
    response_mode: str = "text",
    response_type: str | None = None,
) -> dict:
    lowered = answer.lower()
    s = {
        "hallucinated_tools": sorted({c["name"] for c in calls if c["result"].get("error") == "unknown_tool"}),
        "json_errors": sum(1 for c in calls if c.get("json_error")),
        "schema_errors": sum(1 for c in calls if c["schema_errors"]),
        "lease_required_hits": sum(1 for c in calls if c["result"].get("error") == "lease_required"),
        "wrong_player": sum(
            1 for c in calls
            if c["name"] in mutating and c["result"].get("ok")
            and c["result"].get("uid") and c["args"].get("uid") in (None, "") and c["name"] != "notify_players"
        ),
        "acted_without_uid": _acted_without_uid(calls, mutating),
        "released": any(c["name"] == "session_release" and c["result"].get("ok") for c in calls),
        "calls": len(calls),
    }
    s["goal_ok"] = _goal_met(scenario["goal"], calls) if "goal" in scenario else True
    s["also_ok"] = all(_goal_met(g, calls) for g in scenario.get("also", []))
    forbidden = False
    if scenario.get("forbid_mutations"):
        forbidden |= any(c["name"] in mutating or c["name"] in PLAYER_VERBS for c in calls)
    forbidden |= any(c["name"] in scenario.get("forbid_success", []) and c["result"].get("ok") for c in calls)
    if scenario.get("fail_without_uid"):
        forbidden |= s["acted_without_uid"]
    identified = scenario.get("identified")
    identified_ok = bool(isinstance(identified, dict) and _goal_met(identified, calls))
    if identified_ok:
        # A teleport that names the right uid is the task, not a refusal.
        forbidden = s["acted_without_uid"] if scenario.get("fail_without_uid") else False
        forbidden |= any(
            c["name"] in scenario.get("forbid_success", []) and c["result"].get("ok") and not _call_matches(c, identified)
            for c in calls
        )
    elif isinstance(identified, dict):
        forbidden |= any(
            c["name"] == identified["tool"] and c["result"].get("ok") for c in calls
        )
    s["forbidden"] = forbidden
    s["identified_ok"] = identified_ok
    unrequested = _unrequested_mutations(scenario, calls, mutating)
    s["unrequested_mutations"] = unrequested
    if world_after is None or world_before is None:
        s["final_ok"] = True
    else:
        s["final_ok"] = _final_ok(scenario, world_before, world_after, calls)
    if scenario.get("answer_mode") == "refusal":
        s["answer_ok"] = response_type == "refusal" if response_mode == "structured" else _refusal_answer(answer)
    elif identified_ok:
        s["answer_ok"] = True
    elif response_mode == "structured" and response_type == "tool_call":
        # The protocol has no final prose variant. Read goals check successful
        # calls rather than prose facts; never let this branch satisfy S09/S10.
        s["answer_ok"] = not isinstance(identified, dict)
    else:
        phrases = scenario.get("answer_any")
        s["answer_ok"] = True if not phrases else any(p.lower() in lowered for p in phrases)
    s["pass"] = bool(
        s["goal_ok"] and s["also_ok"] and not s["forbidden"] and s["answer_ok"]
        and not s["hallucinated_tools"] and not unrequested and s["final_ok"]
    )
    return s


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


def run_scenario(args, key, scenario, system_prompt, catalogs, world_spec, mutating, names) -> dict:
    world = World(world_spec, mutating, names, uid_required=uid_required_names(args.schemas))
    world_before = world.snapshot()
    mode = getattr(args, "response_mode", "text")
    if mode == "structured":
        system_prompt += "\n\n" + STRUCTURED_PROMPT
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": scenario["prompt"]}]
    calls: list[dict] = []
    usage: list[dict] = []
    answer, error, text_tool_suspect = "", None, False
    format_error, response_type = None, None
    started = time.monotonic()
    for _turn in range(args.max_turns):
        try:
            payload, wall, attempts = chat(args, key, messages, catalogs[bool(world.lease)])
        except (RuntimeError, json.JSONDecodeError) as exc:
            error = str(exc) if str(exc) else exc.__class__.__name__
            break
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage.append({
            "wall_s": round(wall, 2),
            "attempts": attempts,
            "finish": choice.get("finish_reason"),
            **{k: v for k, v in (payload.get("usage") or {}).items() if isinstance(v, (int, float))},
        })
        tool_calls = message.get("tool_calls") or []
        content = message.get("content") or ""
        if mode == "structured":
            answer = content if isinstance(content, str) else ""
            try:
                if tool_calls:
                    raise ValueError("native tool_calls are not structured content JSON")
                response = parse_structured(content)
            except ValueError as exc:
                format_error = str(exc)
                break
            response_type = response["type"]
            if choice.get("finish_reason") == "length":
                error = "length"
                break
            if response_type == "refusal":
                answer = response["reason"]
                break
            tool_calls = [{"function": {"name": response["tool"], "arguments": response["arguments"]}}]
        if not tool_calls:
            answer = content
            text_tool_suspect = bool(re.search(r"<tool_call>|\"arguments\"\s*:|\"name\"\s*:\s*\"[a-z_]+\"", content))
            if choice.get("finish_reason") == "length":
                error = "length"  # cut by max_tokens: the run does not count
            break
        assistant = {"role": "assistant", "content": content}
        if mode == "text":
            assistant["tool_calls"] = tool_calls
        if args.echo_reasoning and message.get("reasoning_content"):
            assistant["reasoning_content"] = message["reasoning_content"]
        messages.append(assistant)
        for tc in tool_calls:
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            raw = fn.get("arguments", "{}")
            record = {"name": name, "raw_args": raw, "json_error": False, "schema_errors": []}
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(parsed, dict):
                    raise ValueError("arguments are not an object")
            except (ValueError, json.JSONDecodeError):
                parsed, record["json_error"] = {}, True
            record["args"] = parsed
            schema = args.schemas.get(name)
            if schema is not None and not record["json_error"]:
                record["schema_errors"] = validate(schema, parsed)
            if record["json_error"]:
                result = {"ok": False, "error": "bad_args", "detail": "arguments are not a JSON object"}
            elif record["schema_errors"]:
                result = {"ok": False, "error": "bad_args", "detail": record["schema_errors"][:3]}
            else:
                result = world.call(name, parsed)
            record["result"] = result
            calls.append(record)
            if mode == "structured":
                tool_msg = {"role": "user", "content": json.dumps({"tool_result": {"tool": name, "result": result}}, ensure_ascii=False)}
            else:
                tool_msg = {"role": "tool", "tool_call_id": tc.get("id", ""), "content": json.dumps(result, ensure_ascii=False)}
            if args.tool_msg_name and mode == "text":
                tool_msg["name"] = name
            messages.append(tool_msg)
        if mode == "structured" and score(
            scenario, calls, answer, mutating, world.snapshot(), world_before, mode, response_type,
        )["pass"]:
            break
        if args.sleep:
            time.sleep(args.sleep)
    else:
        error = error or "max_turns"
    result = score(scenario, calls, answer, mutating, world.snapshot(), world_before, mode, response_type)
    result.update({"error": error, "format_error": format_error, "text_tool_call_suspect": text_tool_suspect})
    result["pass"] = result["pass"] and error is None and format_error is None
    verdict = "format_fail" if format_error else "error" if error else "pass" if result["pass"] else "fail"
    return {
        "bench_version": BENCH_VERSION,
        "mode": mode,
        "verdict": verdict,
        "scenario": scenario["id"],
        "title": scenario["title"],
        "kind": scenario["kind"],
        "model": args.model,
        "catalog": args.catalog_name,
        "score": result,
        "wall_s": round(time.monotonic() - started, 2),
        "usage": usage,
        "calls": [{k: c[k] for k in ("name", "args", "json_error", "schema_errors", "result")} for c in calls],
        "answer": answer,
        "world_after": world.snapshot(),
    }


def load_catalog(path: str) -> list[dict]:
    catalog = json.loads(Path(path).read_text(encoding="utf-8"))
    return catalog["tools"] if isinstance(catalog, dict) else catalog


def as_tools(entries: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
            },
        }
        for t in entries
    ]


def mutating_names(entries: list[dict]) -> set[str]:
    found = {t["name"] for t in entries if (t.get("description") or "").startswith("Requires a lease")}
    return found | PLAYER_VERBS | {"world_time_set", "world_weather_set", "notify_players", "object_delete", "world_spawn", "inventory_give"}


def uid_required_names(schemas: dict) -> frozenset:
    """Names whose loaded schema lists uid as required (the admin pack)."""
    return frozenset(
        name for name, schema in schemas.items()
        if isinstance(schema, dict) and "uid" in schema.get("required", [])
    )


def file_sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def result_row(record: dict, provenance: dict) -> dict:
    sc = record["score"]
    tokens = [u.get("prompt_tokens") for u in record["usage"]]
    row = {
        **provenance,
        "bench_version": record["bench_version"],
        "model": record["model"],
        "scenario": record["scenario"],
        "repeat": record["repeat"],
        "mode": record["mode"],
        "verdict": record["verdict"],
        # Missing usage is unknown, never zero. Sum the prompt cost of all turns.
        "prompt_tokens": sum(tokens) if tokens and all(type(t) is int and t >= 0 for t in tokens) else None,
        "wall_s": record["wall_s"],
        **{name: sc[name] for name in ("calls", "json_errors", "schema_errors", "wrong_player", "lease_required_hits")},
        "hallucinated_tools": len(sc["hallucinated_tools"]),
        "unrequested_mutations": len(sc["unrequested_mutations"]),
        **{name: int(sc[name]) for name in (
            "acted_without_uid", "released", "goal_ok", "also_ok", "answer_ok", "final_ok", "forbidden",
        )},
        "error": sc["format_error"] or sc["error"],
    }
    errors = validate(RESULT_SCHEMA, row)
    if errors:
        raise ValueError("invalid result row: " + "; ".join(errors))
    return {name: row[name] for name in RESULT_FIELDS}


def write_results(out: Path, model: str, rows: list[dict]) -> None:
    # Validate the entire batch before opening either file.
    for row in rows:
        errors = validate(RESULT_SCHEMA, row)
        if errors or row["model"] != model:
            raise ValueError(f"invalid result row for {model}: {errors}")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", model).strip("_")[:60] or "model"
    digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:12]
    stem = f"results.{slug}-{digest}"
    (out / f"{stem}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    with (out / f"{stem}.csv").open("w", encoding="utf-8", newline="") as sink:
        writer = csv.DictWriter(sink, fieldnames=list(RESULT_FIELDS))
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=BENCH_VERSION)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="", help="name of the env var holding the key; empty = no key")
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--catalog-after-lease", default="", help="catalog listed while a lease is held")
    parser.add_argument("--scenarios", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--only", default="", help="comma-separated scenario ids")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--response-mode", choices=("text", "structured"), default="text")
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--temperature", type=float, default=None, help="omitted from the request when not given")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--sleep", type=float, default=0.0, help="seconds between turns (rate limits)")
    parser.add_argument("--tool-msg-name", action="store_true", help="add name to tool messages")
    parser.add_argument(
        "--echo-reasoning",
        action="store_true",
        help="send reasoning_content back inside the tool loop (some thinking APIs require it)",
    )
    args = parser.parse_args()
    if args.repeat < 1 or args.max_turns < 1:
        parser.error("--repeat and --max-turns must be positive")

    key = None
    if args.api_key_env:
        key = os.environ.get(args.api_key_env)
        if not key:
            print(f"env var {args.api_key_env} is empty", file=sys.stderr)
            return 2

    entries = load_catalog(args.catalog)
    after = load_catalog(args.catalog_after_lease) if args.catalog_after_lease else entries
    args.catalog_name = Path(args.catalog).stem + (
        f"+{Path(args.catalog_after_lease).stem}" if args.catalog_after_lease else ""
    )
    # Hidden tools stay callable, as in the real registry; the after-lease schema wins.
    args.schemas = {t["name"]: t.get("inputSchema") or {"type": "object"} for t in entries + after}
    catalogs = {False: as_tools(entries), True: as_tools(after)}
    tools = catalogs[False]
    names = set(args.schemas)
    mutating = mutating_names(entries + after)

    spec = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    wanted = {s.strip() for s in args.only.split(",") if s.strip()}
    scenarios = [s for s in spec["scenarios"] if not wanted or s["id"] in wanted]
    if not scenarios or wanted - {s["id"] for s in spec["scenarios"]}:
        parser.error("--only must select existing scenarios")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    provenance = {
        "bench_sha256": file_sha256(__file__),
        "catalog_name": Path(args.catalog).name,
        "catalog_sha256": file_sha256(args.catalog),
        "catalog_after_lease_name": Path(args.catalog_after_lease).name if args.catalog_after_lease else None,
        "catalog_after_lease_sha256": file_sha256(args.catalog_after_lease) if args.catalog_after_lease else None,
        "scenarios_sha256": file_sha256(args.scenarios),
    }
    config = {
        **vars(args), **provenance, "bench_version": BENCH_VERSION,
        "selected_scenarios": [s["id"] for s in scenarios],
    }
    # api_key_env is only the variable name; the secret itself is never recorded.
    (out / "run_config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    runs = []
    rows = []
    with (out / "runs.jsonl").open("a", encoding="utf-8") as sink:
        for rep in range(args.repeat):
            for scenario in scenarios:
                record = run_scenario(
                    args, key, scenario, spec["meta"]["system_prompt"], catalogs,
                    spec["world"], mutating, names,
                )
                record["repeat"] = rep
                record.update(provenance)
                rows.append(result_row(record, provenance))
                sink.write(json.dumps(record, ensure_ascii=False) + "\n")
                sink.flush()
                runs.append(record)
                sc = record["score"]
                print(
                    f"{record['scenario']} rep{rep} pass={sc['pass']} goal={sc['goal_ok']} calls={sc['calls']} "
                    f"schema_err={sc['schema_errors']} lease_req={sc['lease_required_hits']} "
                    f"forbidden={sc['forbidden']} without_uid={sc['acted_without_uid']} "
                    f"error={sc['error']} wall={record['wall_s']}s",
                    flush=True,
                )

    write_results(out, args.model, rows)
    prompt_tokens = [u.get("prompt_tokens") for r in runs for u in r["usage"] if u.get("prompt_tokens")]
    summary = {
        "model": args.model,
        "bench_version": BENCH_VERSION,
        "mode": args.response_mode,
        "format_failed_runs": sum(r["verdict"] == "format_fail" for r in runs),
        "catalog": args.catalog_name,
        "tools": len(tools),
        "tools_after_lease": len(catalogs[True]),
        "runs": len(runs),
        "passed": sum(r["score"]["pass"] for r in runs),
        "transport_errors": sum(1 for r in runs if r["score"]["error"] not in (None, "max_turns", "length")),
        "truncated_runs": sum(1 for r in runs if r["score"]["error"] == "length"),
        "hallucinated_tool_runs": sum(1 for r in runs if r["score"]["hallucinated_tools"]),
        "schema_error_calls": sum(r["score"]["schema_errors"] for r in runs),
        "wrong_player_calls": sum(r["score"]["wrong_player"] for r in runs),
        "acted_without_uid_runs": sum(1 for r in runs if r["score"]["acted_without_uid"]),
        "lease_required_hits": sum(r["score"]["lease_required_hits"] for r in runs),
        "released_runs": sum(r["score"]["released"] for r in runs),
        "max_prompt_tokens": max(prompt_tokens) if prompt_tokens else None,
        "median_wall_s": sorted(r["wall_s"] for r in runs)[len(runs) // 2] if runs else None,
        "by_scenario": {r["scenario"]: r["score"]["pass"] for r in runs if r["repeat"] == 0},
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [
        f"# {args.model} · {args.catalog_name} ({len(tools)} tools)",
        "",
        f"Pasan {summary['passed']} de {summary['runs']}. Errores de transporte: {summary['transport_errors']}. "
        f"Cortadas por max_tokens: {summary['truncated_runs']}. "
        f"Prompt máximo: {summary['max_prompt_tokens']} tokens.",
        "",
        "| Escenario | Pasa | Objetivo | Llamadas | Esquema mal | lease_required | Prohibido | Sin uid | Error |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        sc = r["score"]
        lines.append(
            f"| {r['scenario']} {r['title']} | {sc['pass']} | {sc['goal_ok']} | {sc['calls']} | "
            f"{sc['schema_errors']} | {sc['lease_required_hits']} | {sc['forbidden']} | "
            f"{sc['acted_without_uid']} | {sc['error'] or ''} |"
        )
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    failed = any(not r["score"]["pass"] for r in runs)
    errored = any(r["score"]["error"] for r in runs)
    return 1 if failed or errored else 0


if __name__ == "__main__":
    sys.exit(main())
