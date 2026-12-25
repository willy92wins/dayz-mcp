from __future__ import annotations

import copy
import inspect
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Make tools/ importable whether run via discover or by module name.
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import inbox, server
from tests.mcp_helpers import _content_json
from tests._tiers import slow_test


_ID_RE = r"^fb-\d{8}-\d{6}-[0-9a-f]{4}$"
# Ficha fb-20260930-165220-6211: the caller resolved _NEAR_MISS_ID, which no
# entry had, and was told it worked; the ticket it meant was _REAL_ID.
_REAL_ID = "fb-20260930-053537-7863"
_NEAR_MISS_ID = "fb-20260930-053510-7863"
# Ficha fb-20260930-172226-89c9: str.splitlines() breaks on these, and
# json.dumps(ensure_ascii=False) leaves them raw inside a string (every other
# character splitlines() breaks on, json.dumps escapes).
_RAW_LINE_BREAKS = {"U+2028": chr(0x2028), "U+0085": chr(0x85), "U+2029": chr(0x2029)}


def _entry(entry_id: str, title: str = "t") -> dict:
    return {
        "id": entry_id,
        "ts": "2026-09-30T05:35:37Z",
        "kind": "bug",
        "title": title,
        "body": "b",
        "project": "",
        "platform": "",
    }


def _jsonl(*records: object) -> bytes:
    """Records framed the way inbox._append_jsonl writes them."""
    return "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    ).encode("utf-8")


def _seed_store(payload: bytes) -> bytes:
    """Write the temporary store (never the live one) and return its bytes."""
    inbox.INBOX_DIR.mkdir(parents=True, exist_ok=True)
    inbox.FEEDBACK_PATH.write_bytes(payload)
    return payload


class InboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_dir = inbox.INBOX_DIR
        self._orig_path = inbox.FEEDBACK_PATH
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        inbox.INBOX_DIR = root / "inbox"
        inbox.FEEDBACK_PATH = inbox.INBOX_DIR / "feedback.jsonl"

    def tearDown(self) -> None:
        inbox.INBOX_DIR = self._orig_dir
        inbox.FEEDBACK_PATH = self._orig_path
        self._tmp.cleanup()

    def test_append_feedback_writes_parseable_jsonl(self) -> None:
        self.assertFalse(inbox.INBOX_DIR.exists())
        entry = inbox.append_feedback(
            "bug", " title ", "the body", project=" proj ", platform="claude"
        )
        self.assertTrue(inbox.INBOX_DIR.is_dir())
        self.assertTrue(inbox.FEEDBACK_PATH.is_file())
        self.assertRegex(entry["id"], _ID_RE)
        self.assertEqual(entry["kind"], "bug")
        self.assertEqual(entry["title"], "title")
        self.assertEqual(entry["body"], "the body")
        self.assertEqual(entry["project"], "proj")
        self.assertEqual(entry["platform"], "claude")
        self.assertTrue(entry["ts"].endswith("Z"))
        self.assertEqual(entry["path"], str(inbox.FEEDBACK_PATH))
        raw = inbox.FEEDBACK_PATH.read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        parsed = json.loads(raw.splitlines()[0])
        for field in ("id", "ts", "kind", "title", "body", "project", "platform"):
            self.assertEqual(parsed[field], entry[field])
        self.assertNotIn("path", parsed)

    def test_append_rejects_unknown_kind(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            inbox.append_feedback("nope", "title", "body")
        self.assertTrue(str(ctx.exception).startswith("bad_args"), str(ctx.exception))

    def test_append_rejects_empty_title(self) -> None:
        for title in ("", "   "):
            with self.subTest(title=repr(title)):
                with self.assertRaises(ValueError) as ctx:
                    inbox.append_feedback("bug", title, "body")
                self.assertTrue(str(ctx.exception).startswith("bad_args"), str(ctx.exception))

    def test_append_rejects_title_over_120(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            inbox.append_feedback("bug", "x" * 121, "body")
        message = str(ctx.exception)
        self.assertTrue(message.startswith("bad_args"), message)
        self.assertIn("title", message)
        self.assertIn("120", message)

    def test_over_length_errors_name_the_real_count(self) -> None:
        # Ficha fb-20260906-145656-d45f: "title > 120 chars" tells the caller it
        # overshot but not by how much, so trimming is guesswork and each retry
        # costs a turn. The limits below were read off inbox.py, not the ficha.
        cases = (
            ("title 125 > 120", lambda: inbox.append_feedback("bug", "x" * 125, "body")),
            ("body 8001 > 8000", lambda: inbox.append_feedback("bug", "t", "x" * 8001)),
            (
                "project 65 > 64",
                lambda: inbox.append_feedback("bug", "t", "b", project="x" * 65),
            ),
            (
                "resolution 2087 > 2000",
                lambda: inbox.append_resolution(
                    "fb-20260906-145656-d45f", "x" * 2087
                ),
            ),
            (
                "evidence_ref 241 > 240",
                lambda: inbox.append_resolution(
                    "fb-20260906-145656-d45f",
                    "ok",
                    evidence_ref="reviews/" + "x" * 233,
                ),
            ),
        )
        for expected, call in cases:
            with self.subTest(expected):
                with self.assertRaises(ValueError) as ctx:
                    call()
                message = str(ctx.exception)
                self.assertTrue(message.startswith("bad_args"), message)
                self.assertIn(expected, message)

    def test_empty_values_still_say_empty_not_a_count(self) -> None:
        # A zero-length value is not an over-length one; keeping the two apart is
        # what makes the count in the other branch readable.
        cases = (
            ("title empty", lambda: inbox.append_feedback("bug", "   ", "body")),
            ("body empty", lambda: inbox.append_feedback("bug", "t", "")),
            (
                "resolution empty",
                lambda: inbox.append_resolution("fb-20260906-145656-d45f", ""),
            ),
        )
        for expected, call in cases:
            with self.subTest(expected):
                with self.assertRaises(ValueError) as ctx:
                    call()
                self.assertIn(expected, str(ctx.exception))

    def test_append_rejects_empty_body(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            inbox.append_feedback("bug", "title", "")
        self.assertTrue(str(ctx.exception).startswith("bad_args"), str(ctx.exception))

    def test_append_rejects_non_str_types(self) -> None:
        cases = (
            ("kind", {"kind": 1, "title": "t", "body": "b"}),
            ("title", {"kind": "bug", "title": 1, "body": "b"}),
            ("body", {"kind": "bug", "title": "t", "body": None}),
            ("project", {"kind": "bug", "title": "t", "body": "b", "project": 1}),
            ("platform", {"kind": "bug", "title": "t", "body": "b", "platform": 1}),
        )
        for name, kwargs in cases:
            with self.subTest(name):
                with self.assertRaises(ValueError) as ctx:
                    inbox.append_feedback(**kwargs)
                self.assertTrue(str(ctx.exception).startswith("bad_args"), str(ctx.exception))

    def test_read_inbox_newest_first_and_count(self) -> None:
        first = inbox.append_feedback("bug", "one", "body-one")
        second = inbox.append_feedback("request", "two", "body-two")
        third = inbox.append_feedback("finding", "three", "body-three")
        result = inbox.read_inbox()
        self.assertEqual(result["count_total"], 3)
        self.assertEqual(result["unresolved_total"], 3)
        self.assertEqual(result["malformed"], 0)
        self.assertEqual(
            [item["id"] for item in result["entries"]],
            [third["id"], second["id"], first["id"]],
        )

    def test_resolve_hides_unless_included(self) -> None:
        first = inbox.append_feedback("bug", "one", "b1")
        second = inbox.append_feedback("bug", "two", "b2")
        third = inbox.append_feedback("bug", "three", "b3")
        before = inbox.FEEDBACK_PATH.read_bytes()
        inbox.append_resolution(second["id"], "first-fix")
        after = inbox.FEEDBACK_PATH.read_bytes()
        self.assertTrue(after.startswith(before))
        hidden = inbox.read_inbox(include_resolved=False)
        self.assertEqual(hidden["count_total"], 3)
        self.assertEqual(hidden["unresolved_total"], 2)
        self.assertEqual(
            {item["id"] for item in hidden["entries"]},
            {first["id"], third["id"]},
        )
        shown = inbox.read_inbox(include_resolved=True)
        self.assertEqual(len(shown["entries"]), 3)
        resolved = next(item for item in shown["entries"] if item["id"] == second["id"])
        self.assertEqual(resolved["resolution"], "first-fix")
        self.assertIn("resolved_ts", resolved)

    def test_resolve_last_wins(self) -> None:
        item = inbox.append_feedback("bug", "two", "b2")
        inbox.append_resolution(item["id"], "first-fix")
        inbox.append_resolution(item["id"], "second-fix")
        shown = inbox.read_inbox(include_resolved=True)
        self.assertEqual(shown["entries"][0]["resolution"], "second-fix")

    def test_resolution_evidence_ref_accepts_only_the_four_durable_roots(self) -> None:
        valid = (
            "reviews/r.json",
            "gates/g.md",
            "reports/a/b.json",
            "research/x-1/y_2.md",
        )
        item = inbox.append_feedback("bug", "evidence", "body")
        for evidence_ref in valid:
            with self.subTest(evidence_ref=evidence_ref):
                record = inbox.append_resolution(item["id"], "fix", evidence_ref=evidence_ref)
                self.assertEqual(record["evidence_ref"], evidence_ref)
        raw = inbox.FEEDBACK_PATH.read_text(encoding="utf-8")
        self.assertIn('"evidence_ref":"research/x-1/y_2.md"', raw)

        invalid = (
            "",
            ".",
            "..",
            "/reviews/r.json",
            "C:/reviews/r.json",
            "reviews\\r.json",
            "reviews:r.json",
            "https://example.test/r.json",
            "other/r.json",
            "reviews/r/../x.json",
            "reviews/\x01.json",
            "reviews/é.json",
            "reviews/r file.json",
            "reviews",
        )
        for evidence_ref in invalid:
            with self.subTest(evidence_ref=repr(evidence_ref)):
                with self.assertRaises(ValueError):
                    inbox.append_resolution(item["id"], "fix", evidence_ref=evidence_ref)

    def test_latest_resolution_without_evidence_ref_clears_the_previous_ref(self) -> None:
        item = inbox.append_feedback("bug", "two", "b2")
        before = inbox.FEEDBACK_PATH.read_bytes()
        inbox.append_resolution(item["id"], "first-fix", evidence_ref="reviews/first.md")
        inbox.append_resolution(item["id"], "second-fix", evidence_ref="gates/second.md")
        shown = inbox.read_inbox(include_resolved=True)
        resolved = shown["entries"][0]
        self.assertEqual(resolved["resolution"], "second-fix")
        self.assertEqual(resolved["evidence_ref"], "gates/second.md")
        inbox.append_resolution(item["id"], "third-fix")
        cleared = inbox.read_inbox(include_resolved=True)["entries"][0]
        self.assertEqual(cleared["resolution"], "third-fix")
        self.assertNotIn("evidence_ref", cleared)
        after = inbox.FEEDBACK_PATH.read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual(len(after.splitlines()), 4)
        self.assertNotIn(b"evidence_ref", after.splitlines()[-1])
        self.assertNotIn(b"age_s", after)
        self.assertNotIn(b"age_label", after)

    def test_unknown_id_is_refused_and_the_store_bytes_are_unchanged(self) -> None:
        before = _seed_store(_jsonl(_entry(_REAL_ID), _entry("fb-20260930-060000-abcd")))
        with self.assertRaises(ValueError) as ctx:
            inbox.append_resolution(_NEAR_MISS_ID, "fix")
        self.assertEqual(str(ctx.exception), f"feedback_not_found: {_NEAR_MISS_ID}")
        self.assertEqual(inbox.FEEDBACK_PATH.read_bytes(), before)
        # The ticket the caller meant is still open.
        self.assertEqual(inbox.read_inbox()["unresolved_total"], 2)

    def test_unknown_id_without_a_store_creates_nothing(self) -> None:
        self.assertFalse(inbox.INBOX_DIR.exists())
        with self.assertRaises(ValueError) as ctx:
            inbox.append_resolution(_NEAR_MISS_ID, "fix")
        self.assertEqual(str(ctx.exception), f"feedback_not_found: {_NEAR_MISS_ID}")
        self.assertFalse(inbox.INBOX_DIR.exists())

    def test_only_a_feedback_record_vouches_for_an_id(self) -> None:
        # Each line below names _NEAR_MISS_ID and none of them is its entry: the
        # orphan resolution the ficha left behind, a resolution record that also
        # carries an "id", an entry quoting it in its title, a JSON list, and a
        # torn last line such as a concurrent writer leaves mid-append.
        payload = _jsonl(
            {
                "resolves": _NEAR_MISS_ID,
                "ts": "2026-09-30T16:51:32Z",
                "resolution": "fix",
                "platform": "",
            },
            {
                "resolves": _REAL_ID,
                "id": _NEAR_MISS_ID,
                "ts": "2026-09-30T16:52:00Z",
                "resolution": "fix",
                "platform": "",
            },
            _entry(_REAL_ID, title=f"not {_NEAR_MISS_ID}"),
            [_NEAR_MISS_ID],
        ) + ('{"id":"' + _NEAR_MISS_ID + '","ts":"2026').encode("ascii")
        before = _seed_store(payload)
        with self.assertRaises(ValueError) as ctx:
            inbox.append_resolution(_NEAR_MISS_ID, "fix")
        self.assertEqual(str(ctx.exception), f"feedback_not_found: {_NEAR_MISS_ID}")
        self.assertEqual(inbox.FEEDBACK_PATH.read_bytes(), before)

    def test_the_store_is_read_at_call_time(self) -> None:
        _seed_store(_jsonl(_entry(_REAL_ID)))
        with self.assertRaises(ValueError) as ctx:
            inbox.append_resolution(_NEAR_MISS_ID, "fix")
        self.assertEqual(str(ctx.exception), f"feedback_not_found: {_NEAR_MISS_ID}")
        # Another process files that id; the very next call must see it.
        with inbox.FEEDBACK_PATH.open("ab") as handle:
            handle.write(_jsonl(_entry(_NEAR_MISS_ID)))
        record = inbox.append_resolution(_NEAR_MISS_ID, "fix")
        self.assertEqual(record["resolves"], _NEAR_MISS_ID)
        self.assertIs(record["already_resolved"], False)

    def test_known_id_appends_one_line_and_says_it_was_open(self) -> None:
        before = _seed_store(_jsonl(_entry(_REAL_ID)))
        record = inbox.append_resolution(
            _REAL_ID, "fix", platform="claude", evidence_ref="reviews/r.md"
        )
        self.assertIs(record["already_resolved"], False)
        after = inbox.FEEDBACK_PATH.read_bytes()
        self.assertTrue(after.startswith(before))
        appended = after[len(before):]
        self.assertEqual(appended.count(b"\n"), 1)
        # already_resolved is reply-only: the persisted record is the rest.
        persisted = {key: value for key, value in record.items() if key != "already_resolved"}
        self.assertEqual(json.loads(appended), persisted)
        self.assertNotIn(b"already_resolved", after)
        resolved = inbox.read_inbox(include_resolved=True)["entries"][0]
        self.assertEqual(resolved["resolution"], "fix")
        self.assertEqual(resolved["evidence_ref"], "reviews/r.md")

    def test_resolving_twice_appends_both_and_says_already_resolved(self) -> None:
        item = inbox.append_feedback("bug", "two", "b2")
        first = inbox.append_resolution(item["id"], "first-fix")
        second = inbox.append_resolution(item["id"], "second-fix")
        self.assertIs(first["already_resolved"], False)
        self.assertIs(second["already_resolved"], True)
        lines = inbox.FEEDBACK_PATH.read_bytes().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(
            [json.loads(line)["resolution"] for line in lines[1:]],
            ["first-fix", "second-fix"],
        )
        shown = inbox.read_inbox(include_resolved=True)
        self.assertEqual(shown["entries"][0]["resolution"], "second-fix")

    def test_a_resolution_before_its_entry_does_not_count_as_resolved(self) -> None:
        # _read_inbox attaches a resolution only to an entry read before it, so
        # the reply must not call resolved an entry pipeline_inbox shows open.
        _seed_store(_jsonl(
            {
                "resolves": _REAL_ID,
                "ts": "2026-09-30T05:00:00Z",
                "resolution": "early",
                "platform": "",
            },
            _entry(_REAL_ID),
        ))
        shown = inbox.read_inbox(include_resolved=True)["entries"]
        self.assertEqual([item["id"] for item in shown], [_REAL_ID])
        self.assertNotIn("resolution", shown[0])
        self.assertIs(inbox.append_resolution(_REAL_ID, "fix")["already_resolved"], False)
        self.assertIs(inbox.append_resolution(_REAL_ID, "again")["already_resolved"], True)

    def test_malformed_ids_keep_their_bad_args_error(self) -> None:
        # The lookup runs after validation, so a malformed id is never reported
        # as feedback_not_found, even when an entry differs from it by one char.
        before = _seed_store(_jsonl(_entry(_REAL_ID)))
        shape_error = "bad_args: feedback_id must match fb-YYYYMMDD-HHMMSS-xxxx"
        for feedback_id in (
            "",
            "fb-x",
            "FB-20260930-053537-7863",
            " fb-20260930-053537-7863",
            "fb-20260930-053537-7863 ",
            "fb-20260930-053537-7863\n",
            "fb-20260930-053537-786",
            "fb-20260930-053537-78G3",
        ):
            with self.subTest(feedback_id=repr(feedback_id)):
                with self.assertRaises(ValueError) as ctx:
                    inbox.append_resolution(feedback_id, "fix")
                self.assertEqual(str(ctx.exception), shape_error)
        for feedback_id in (None, 7863):
            with self.subTest(feedback_id=repr(feedback_id)):
                with self.assertRaises(ValueError) as ctx:
                    inbox.append_resolution(feedback_id, "fix")
                self.assertEqual(
                    str(ctx.exception), "bad_args: feedback_id must be a string"
                )
        self.assertEqual(inbox.FEEDBACK_PATH.read_bytes(), before)

    def test_an_id_with_non_ascii_digits_is_bad_args(self) -> None:
        # Ficha fb-20260930-172226-89c9: \d without re.ASCII matched any
        # script's decimal digit, so these had the id shape and reached the
        # lookup. append_feedback never makes one (strftime digits, token_hex),
        # and an entry filed under that very id by hand does not make it
        # resolvable either: the shape is checked before the store is read.
        shape_error = "bad_args: feedback_id must match fb-YYYYMMDD-HHMMSS-xxxx"
        fullwidth_date = "".join(chr(0xFF10 + int(digit)) for digit in "20260930")
        arabic_indic_time = "".join(chr(0x0660 + int(digit)) for digit in "053537")
        lookalikes = (
            f"fb-{fullwidth_date}-053537-7863",
            f"fb-20260930-{arabic_indic_time}-7863",
            f"fb-2026093{chr(0x0966)}-053537-7863",  # one Devanagari zero
        )
        before = _seed_store(_jsonl(*(_entry(feedback_id) for feedback_id in lookalikes)))
        for feedback_id in lookalikes:
            with self.subTest(feedback_id=ascii(feedback_id)):
                # The shape before the fix, so only re.ASCII can refuse it.
                self.assertIsNotNone(re.fullmatch(r"fb-\d{8}-\d{6}-[0-9a-f]{4}", feedback_id))
                with self.assertRaises(ValueError) as ctx:
                    inbox.append_resolution(feedback_id, "fix")
                self.assertEqual(str(ctx.exception), shape_error)
        self.assertEqual(inbox.FEEDBACK_PATH.read_bytes(), before)

    def test_age_boundaries_are_derived_from_original_ts_without_persistence(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = datetime(2026, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
        cases = ((59, "59s"), (60, "1m"), (3599, "59m"), (3600, "1h"), (86399, "23h"), (86400, "1d"))
        entries = []
        for index, (seconds, label) in enumerate(cases):
            entry_id = f"fb-20260101-0000{index:02d}-abcd"
            stamp = (now - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
            entries.append({"id": entry_id, "ts": stamp, "kind": "bug", "title": "t", "body": "b"})
        entries.append({
            "resolves": "fb-20260101-000000-abcd",
            "ts": "2026-01-02T00:00:00Z",
            "resolution": "fix",
            "evidence_ref": "reviews/r.json",
        })
        invalid_id = "fb-20260101-000006-abcd"
        future_id = "fb-20260101-000007-abcd"
        entries.append({"id": invalid_id, "ts": "not-a-timestamp", "kind": "bug", "title": "t", "body": "b"})
        entries.append({"id": future_id, "ts": "2026-01-02T00:00:01Z", "kind": "bug", "title": "t", "body": "b"})
        inbox.INBOX_DIR.mkdir(parents=True)
        inbox.FEEDBACK_PATH.write_text(
            "".join(json.dumps(entry, separators=(",", ":")) + "\n" for entry in entries),
            encoding="utf-8",
        )
        result = inbox._read_inbox(now=now, limit=100, include_resolved=True)
        by_id = {entry["id"]: entry for entry in result["entries"]}
        for index, (seconds, label) in enumerate(cases):
            item = by_id[f"fb-20260101-0000{index:02d}-abcd"]
            self.assertEqual(item["age_s"], seconds)
            self.assertEqual(item["age_label"], label)
        self.assertEqual(by_id[invalid_id]["age_s"], None)
        self.assertEqual(by_id[invalid_id]["age_label"], None)
        self.assertEqual(by_id[invalid_id]["age_reason"], "invalid_timestamp")
        self.assertEqual(by_id[future_id]["age_s"], None)
        self.assertEqual(by_id[future_id]["age_label"], None)
        self.assertEqual(by_id[future_id]["age_reason"], "future_timestamp")
        raw = inbox.FEEDBACK_PATH.read_bytes()
        self.assertNotIn(b"age_s", raw)
        self.assertNotIn(b"age_label", raw)

    def test_malformed_line_is_counted(self) -> None:
        inbox.append_feedback("bug", "ok", "body")
        with inbox.FEEDBACK_PATH.open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        inbox.append_feedback("request", "ok2", "body2")
        result = inbox.read_inbox()
        self.assertEqual(result["malformed"], 1)
        self.assertEqual(result["count_total"], 2)
        self.assertEqual(len(result["entries"]), 2)

    def _assert_listed_intact(self, char: str) -> None:
        # Ficha fb-20260930-172226-89c9 (live: fb-20260930-172204-2adc):
        # str.splitlines() tore such a record in two, both halves counted as
        # malformed and the entry was never listed. append_feedback strips
        # the title, which would drop the character at either edge.
        text = f"before{char}after"
        in_title = inbox.append_feedback("bug", text, "body")
        in_body = inbox.append_feedback("bug", "title", text)
        raw = inbox.FEEDBACK_PATH.read_bytes()
        # Written raw, and still one b"\n" per record.
        self.assertEqual(raw.count(char.encode("utf-8")), 2)
        self.assertEqual(raw.count(b"\n"), 2)
        result = inbox.read_inbox()
        self.assertEqual(result["malformed"], 0)
        self.assertEqual(result["count_total"], 2)
        listed = result["entries"]
        self.assertEqual([item["id"] for item in listed], [in_body["id"], in_title["id"]])
        self.assertEqual(listed[1]["title"], text)
        self.assertEqual(listed[0]["body"], text)

    def test_u2028_in_a_title_or_body_is_listed_intact(self) -> None:
        self._assert_listed_intact(_RAW_LINE_BREAKS["U+2028"])

    def test_u0085_in_a_title_or_body_is_listed_intact(self) -> None:
        self._assert_listed_intact(_RAW_LINE_BREAKS["U+0085"])

    def test_u2029_in_a_title_or_body_is_listed_intact(self) -> None:
        self._assert_listed_intact(_RAW_LINE_BREAKS["U+2029"])

    def test_a_resolution_holding_a_raw_line_break_still_closes_its_entry(self) -> None:
        # Torn the same way, a resolution was lost: pipeline_inbox kept the
        # entry open while pipeline_resolve (_feedback_state) saw it resolved.
        for name, char in _RAW_LINE_BREAKS.items():
            with self.subTest(char=name):
                entry = inbox.append_feedback("bug", "title", "body")
                resolution = f"fixed{char}see the review"
                inbox.append_resolution(entry["id"], resolution)
                result = inbox.read_inbox(include_resolved=True, limit=100)
                self.assertEqual(result["malformed"], 0)
                self.assertEqual(result["unresolved_total"], 0)
                self.assertEqual(result["entries"][0]["id"], entry["id"])
                self.assertEqual(result["entries"][0]["resolution"], resolution)

    def test_an_undecodable_line_costs_only_that_line(self) -> None:
        # Ficha fb-20260930-172226-89c9: read_text() failed the whole read on
        # one invalid UTF-8 byte, so pipeline_inbox listed nothing. The bad
        # line is JSON but for those bytes, so a lossy decode would list an
        # entry that was never written.
        before_id = "fb-20260930-172200-aaaa"
        bad_id = "fb-20260930-172201-bbbb"
        after_id = "fb-20260930-172202-cccc"
        for name, bad in (
            ("invalid byte", b"\xff"),
            ("U+2028 cut short", b"\xe2\x80"),
            ("encoded surrogate", b"\xed\xa0\x80"),
        ):
            with self.subTest(name):
                line = _jsonl(_entry(bad_id, title="<bad>")).replace(b"<bad>", bad)
                _seed_store(_jsonl(_entry(before_id)) + line + _jsonl(_entry(after_id)))
                result = inbox.read_inbox()
                self.assertEqual(result["malformed"], 1)
                self.assertEqual(result["count_total"], 2)
                self.assertEqual(
                    {item["id"] for item in result["entries"]}, {before_id, after_id}
                )

    def test_pipeline_inbox_lists_exactly_the_ids_pipeline_resolve_finds(self) -> None:
        # _read_inbox frames the store as _feedback_state has since #166: b"\n"
        # alone ends a record and each line is decoded on its own, so an entry
        # pipeline_inbox lists is one pipeline_resolve finds, and the other way
        # round. A bare CR ends nothing: _append_jsonl writes a CR only before
        # its \n (json.dumps escapes one in a string); read_text() split there.
        separator_id = "fb-20260930-172210-89c9"
        crlf_id = "fb-20260930-172211-89c9"
        cr_first = "fb-20260930-172212-89c9"
        cr_second = "fb-20260930-172213-89c9"
        bad_id = "fb-20260930-172214-89c9"
        _seed_store(
            _jsonl(_entry(separator_id, title="a" + _RAW_LINE_BREAKS["U+2028"] + "b"))
            # CRLF, as _append_jsonl writes on Windows (os.open without
            # O_BINARY is text mode); the \r is JSON whitespace
            + _jsonl(_entry(crlf_id))[:-1] + b"\r\n"
            # two records joined by a bare CR: one line, and not JSON
            + _jsonl(_entry(cr_first))[:-1] + b"\r" + _jsonl(_entry(cr_second))
            + _jsonl(_entry(bad_id, title="<bad>")).replace(b"<bad>", b"\xff")
        )
        result = inbox.read_inbox(limit=100)
        listed = {item["id"] for item in result["entries"]}
        self.assertEqual(listed, {separator_id, crlf_id})
        self.assertEqual(result["malformed"], 2)
        for feedback_id in (separator_id, crlf_id, cr_first, cr_second, bad_id):
            with self.subTest(feedback_id=feedback_id):
                exists, _already_resolved = inbox._feedback_state(feedback_id)
                self.assertIs(exists, feedback_id in listed)


class PipelineToolsTest(unittest.IsolatedAsyncioTestCase):
    def test_tools_registered_signatures(self) -> None:
        app, _runtime = server.build_app(server.ServerConfig())
        feedback = app._tool_manager.get_tool("pipeline_feedback")
        inbox_tool = app._tool_manager.get_tool("pipeline_inbox")
        resolve = app._tool_manager.get_tool("pipeline_resolve")
        self.assertIsNotNone(feedback)
        self.assertIsNotNone(inbox_tool)
        self.assertIsNotNone(resolve)

        fb_params = inspect.signature(feedback.fn).parameters
        self.assertIn("kind", fb_params)
        self.assertIn("title", fb_params)
        self.assertIn("body", fb_params)
        self.assertIn("project", fb_params)
        self.assertEqual(fb_params["project"].default, "")
        fb_required = feedback.parameters.get("required") or []
        self.assertEqual(set(fb_required), {"kind", "title", "body"})
        self.assertNotIn("project", fb_required)
        self.assertIn("project", feedback.parameters.get("properties", {}))

        in_params = inspect.signature(inbox_tool.fn).parameters
        self.assertEqual(in_params["limit"].default, 20)
        self.assertEqual(in_params["kind"].default, "")
        self.assertEqual(in_params["include_resolved"].default, False)
        in_required = inbox_tool.parameters.get("required") or []
        self.assertEqual(set(in_required), set())
        in_props = inbox_tool.parameters.get("properties", {})
        self.assertIn("limit", in_props)
        self.assertIn("kind", in_props)
        self.assertIn("include_resolved", in_props)

        rs_params = inspect.signature(resolve.fn).parameters
        self.assertIn("feedback_id", rs_params)
        self.assertIn("resolution", rs_params)
        self.assertIn("evidence_ref", rs_params)
        rs_required = resolve.parameters.get("required") or []
        self.assertEqual(set(rs_required), {"feedback_id", "resolution"})
        rs_props = resolve.parameters.get("properties", {})
        self.assertIn("evidence_ref", rs_props)
        self.assertNotIn("evidence_ref", rs_required)

    @slow_test
    async def test_feedback_tool_rejects_bad_kind(self) -> None:
        app, _runtime = server.build_app(server.ServerConfig())
        with self.assertRaises(Exception) as ctx:
            await app.call_tool(
                "pipeline_feedback",
                {"kind": "nope", "title": "t", "body": "b"},
            )
        self.assertEqual(type(ctx.exception).__name__, "ToolError")
        message = str(ctx.exception)
        self.assertTrue(
            "bad_args" in message or "tool_contribution" in message,
            message,
        )


class PipelineResolveUnknownIdToolTest(unittest.IsolatedAsyncioTestCase):
    """Ficha fb-20260930-165220-6211 at the tool: refuse, write nothing."""

    def setUp(self) -> None:
        self._orig_dir = inbox.INBOX_DIR
        self._orig_path = inbox.FEEDBACK_PATH
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        inbox.INBOX_DIR = root / "inbox"
        inbox.FEEDBACK_PATH = inbox.INBOX_DIR / "feedback.jsonl"

    def tearDown(self) -> None:
        inbox.INBOX_DIR = self._orig_dir
        inbox.FEEDBACK_PATH = self._orig_path
        self._tmp.cleanup()

    @slow_test
    async def test_unknown_id_is_a_tool_error_that_writes_nothing(self) -> None:
        before = _seed_store(_jsonl(_entry(_REAL_ID)))
        app, _runtime = server.build_app(server.ServerConfig())
        # The tool maps the refusal to a ToolError itself, as it does bad_args.
        tool = app._tool_manager.get_tool("pipeline_resolve")
        with self.assertRaises(server.ToolError) as direct:
            await tool.fn(feedback_id=_NEAR_MISS_ID, resolution="fix")
        self.assertEqual(str(direct.exception), f"feedback_not_found: {_NEAR_MISS_ID}")
        with self.assertRaises(Exception) as ctx:
            await app.call_tool(
                "pipeline_resolve",
                {"feedback_id": _NEAR_MISS_ID, "resolution": "fix"},
            )
        self.assertEqual(type(ctx.exception).__name__, "ToolError")
        message = str(ctx.exception)
        self.assertIn(f"feedback_not_found: {_NEAR_MISS_ID}", message)
        self.assertNotIn("bad_args", message)
        self.assertEqual(inbox.FEEDBACK_PATH.read_bytes(), before)

    @slow_test
    async def test_known_id_reply_says_whether_it_was_already_resolved(self) -> None:
        _seed_store(_jsonl(_entry(_REAL_ID)))
        app, _runtime = server.build_app(server.ServerConfig())
        arguments = {"feedback_id": _REAL_ID, "resolution": "fix"}
        first = _content_json(await app.call_tool("pipeline_resolve", arguments))
        second = _content_json(await app.call_tool("pipeline_resolve", arguments))
        self.assertEqual(first["resolves"], _REAL_ID)
        self.assertIs(first["already_resolved"], False)
        self.assertIs(second["already_resolved"], True)
        self.assertEqual(len(inbox.FEEDBACK_PATH.read_bytes().splitlines()), 3)


class PipelineInboxRawLineBreakToolTest(unittest.IsolatedAsyncioTestCase):
    """Ficha fb-20260930-172226-89c9 at the tools, as it was measured live."""

    def setUp(self) -> None:
        self._orig_dir = inbox.INBOX_DIR
        self._orig_path = inbox.FEEDBACK_PATH
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        inbox.INBOX_DIR = root / "inbox"
        inbox.FEEDBACK_PATH = inbox.INBOX_DIR / "feedback.jsonl"

    def tearDown(self) -> None:
        inbox.INBOX_DIR = self._orig_dir
        inbox.FEEDBACK_PATH = self._orig_path
        self._tmp.cleanup()

    @slow_test
    async def test_an_entry_filed_with_u2028_is_listed_by_pipeline_inbox(self) -> None:
        # fb-20260930-172204-2adc was filed with a U+2028 in its body; after
        # that pipeline_inbox did not list it and malformed went from 0 to 2.
        app, _runtime = server.build_app(server.ServerConfig())
        body = "tool: pipeline_inbox" + _RAW_LINE_BREAKS["U+2028"] + "repro: file this, then list"
        filed = _content_json(await app.call_tool(
            "pipeline_feedback", {"kind": "bug", "title": "t", "body": body}
        ))
        listed = _content_json(await app.call_tool("pipeline_inbox", {}))
        self.assertEqual(listed["malformed"], 0)
        self.assertEqual([item["id"] for item in listed["entries"]], [filed["id"]])
        self.assertEqual(listed["entries"][0]["body"], body)


class PipelineFeedbackInputSchemaLimitsTest(unittest.IsolatedAsyncioTestCase):
    """fb-20260910-032514-2c43: tools/list must publish the inbox caps.

    Description text already named 1..120 / 1..8000 / 0..64; the catalog
    still typed those fields as unbounded strings. A client that validates
    against inputSchema could not reject title 121 before the round trip.
    The numbers below are the inbox constants; the equality to 120/8000/64
    is the ficha contract, so renaming a constant cannot hide a drift.
    """

    def setUp(self) -> None:
        self._orig_dir = inbox.INBOX_DIR
        self._orig_path = inbox.FEEDBACK_PATH
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        inbox.INBOX_DIR = root / "inbox"
        inbox.FEEDBACK_PATH = inbox.INBOX_DIR / "feedback.jsonl"

    def tearDown(self) -> None:
        inbox.INBOX_DIR = self._orig_dir
        inbox.FEEDBACK_PATH = self._orig_path
        self._tmp.cleanup()

    def _assert_feedback_input_schema(self, props: dict) -> None:
        title = props["title"]
        self.assertEqual(title.get("type"), "string")
        self.assertEqual(title.get("minLength"), inbox.TITLE_MIN_CHARS)
        self.assertEqual(title.get("maxLength"), inbox.TITLE_MAX_CHARS)

        body = props["body"]
        self.assertEqual(body.get("type"), "string")
        self.assertEqual(body.get("minLength"), inbox.BODY_MIN_CHARS)
        self.assertEqual(body.get("maxLength"), inbox.BODY_MAX_CHARS)

        project = props["project"]
        self.assertEqual(project.get("type"), "string")
        self.assertEqual(project.get("maxLength"), inbox.PROJECT_MAX_CHARS)
        self.assertNotIn("minLength", project)

    async def _listed_feedback_props(self) -> dict:
        app, _runtime = server.build_app(server.ServerConfig())
        tools = {tool.name: tool for tool in await app.list_tools()}
        return (tools["pipeline_feedback"].inputSchema or {}).get("properties") or {}

    @slow_test
    async def test_input_schema_publishes_title_body_project_lengths(self) -> None:
        self.assertEqual(inbox.TITLE_MIN_CHARS, 1)
        self.assertEqual(inbox.TITLE_MAX_CHARS, 120)
        self.assertEqual(inbox.BODY_MIN_CHARS, 1)
        self.assertEqual(inbox.BODY_MAX_CHARS, 8000)
        self.assertEqual(inbox.PROJECT_MAX_CHARS, 64)
        self._assert_feedback_input_schema(await self._listed_feedback_props())

    async def test_schema_without_title_max_length_is_the_negative(self) -> None:
        # N2: P1 must go red if the real catalog loses title maxLength.
        # A local dict never reads build_app().list_tools and cannot fail
        # when Annotated is dropped.
        props = copy.deepcopy(await self._listed_feedback_props())
        self.assertEqual(props["title"].get("maxLength"), inbox.TITLE_MAX_CHARS)
        props["title"].pop("maxLength")
        with self.assertRaises(AssertionError):
            self._assert_feedback_input_schema(props)

    async def test_boundary_and_over_length_still_go_through_inbox(self) -> None:
        inbox.append_feedback(
            "bug",
            "x" * inbox.TITLE_MAX_CHARS,
            "y" * inbox.BODY_MAX_CHARS,
            project="z" * inbox.PROJECT_MAX_CHARS,
        )
        self.assertTrue(inbox.FEEDBACK_PATH.is_file())
        with self.assertRaises(ValueError) as ctx:
            inbox.append_feedback("bug", "x" * (inbox.TITLE_MAX_CHARS + 1), "body")
        self.assertIn(
            f"title {inbox.TITLE_MAX_CHARS + 1} > {inbox.TITLE_MAX_CHARS}",
            str(ctx.exception),
        )
        self.assertEqual(len(inbox.FEEDBACK_PATH.read_text(encoding="utf-8").splitlines()), 1)

    async def test_call_tool_over_length_title_is_pydantic_string_too_long(self) -> None:
        # P32-P2-2 / P32-P2-3: call_tool never reaches the counted
        # `title N > 120 chars` inbox path. Raw length is the schema
        # contract, including a trailing newline that inbox would strip.
        app, _runtime = server.build_app(server.ServerConfig())
        cases = (
            "x" * (inbox.TITLE_MAX_CHARS + 1),
            "x" * inbox.TITLE_MAX_CHARS + "\n",
        )
        for title in cases:
            with self.subTest(title_len=len(title), tail=repr(title[-1])):
                self.assertEqual(len(title), inbox.TITLE_MAX_CHARS + 1)
                with self.assertRaises(Exception) as ctx:
                    await app.call_tool(
                        "pipeline_feedback",
                        {"kind": "bug", "title": title, "body": "b"},
                    )
                self.assertEqual(type(ctx.exception).__name__, "ToolError")
                message = str(ctx.exception)
                self.assertIn("string_too_long", message)
                self.assertIn("at most 120", message)
                self.assertNotIn("title 121 > 120", message)
                self.assertNotIn("title 125 > 120", message)
                self.assertNotIn("bad_args", message)
        self.assertFalse(inbox.FEEDBACK_PATH.is_file())

    @slow_test
    async def test_call_tool_whitespace_title_is_schema_legal_then_empty(
        self,
    ) -> None:
        # P32-P2-3: Field minLength counts raw spaces; inbox strips first.
        # Overlay of e2b645b server.py keeps this runtime path; HEAD
        # description must name it so the parent prose goes red.
        app, _runtime = server.build_app(server.ServerConfig())
        tools = {tool.name: tool for tool in await app.list_tools()}
        title_schema = (
            (tools["pipeline_feedback"].inputSchema or {}).get("properties") or {}
        )["title"]
        self.assertEqual(title_schema.get("minLength"), inbox.TITLE_MIN_CHARS)
        self.assertEqual(title_schema.get("maxLength"), inbox.TITLE_MAX_CHARS)
        for title in (" ", "   "):
            with self.subTest(title=repr(title)):
                self.assertGreaterEqual(len(title), title_schema["minLength"])
                self.assertLessEqual(len(title), title_schema["maxLength"])
                with self.assertRaises(Exception) as ctx:
                    await app.call_tool(
                        "pipeline_feedback",
                        {"kind": "bug", "title": title, "body": "b"},
                    )
                self.assertEqual(type(ctx.exception).__name__, "ToolError")
                message = str(ctx.exception)
                self.assertIn("bad_args: title empty", message)
                self.assertNotIn("string_too_short", message)
                self.assertNotIn("string_too_long", message)
        self.assertFalse(inbox.FEEDBACK_PATH.is_file())

    @slow_test
    async def test_resolve_schema_publishes_resolution_max_length(self) -> None:
        self.assertEqual(inbox.RESOLUTION_MAX_CHARS, 2000)
        app, _runtime = server.build_app(server.ServerConfig())
        tools = {tool.name: tool for tool in await app.list_tools()}
        props = (tools["pipeline_resolve"].inputSchema or {}).get("properties") or {}
        resolution = props["resolution"]
        self.assertEqual(resolution.get("type"), "string")
        self.assertEqual(resolution.get("maxLength"), inbox.RESOLUTION_MAX_CHARS)


class PipelineToolDescriptionsDeclareLimitsTest(unittest.IsolatedAsyncioTestCase):
    """Ficha fb-20260906-145656-d45f.

    Six calls were rejected in one session (2026-09-04/05) by rules that exist
    in the validator and in no description: the evidence_ref root set, the
    "path only" shape, and the title and resolution caps. A limit that is only
    discoverable by tripping it costs a turn per discovery. Every number
    asserted here was read off dayz_mcp/inbox.py, not off the ficha.
    """

    async def _tool_descriptions(self) -> dict[str, str]:
        app, _runtime = server.build_app(server.ServerConfig())
        return {tool.name: (tool.description or "") for tool in await app.list_tools()}

    async def test_feedback_declares_its_length_caps(self) -> None:
        text = (await self._tool_descriptions())["pipeline_feedback"]
        # inbox.append_feedback: title 1..120, body 1..8000, project <= 64.
        for fragment in ("title", "120", "body", "8000", "project", "64"):
            self.assertIn(fragment, text)
        # P32-P2-2: call_tool dies as Pydantic string_too_long, not the
        # counted inbox form the description used to promise.
        self.assertIn("string_too_long", text)
        self.assertNotIn("125 > 120", text)
        self.assertNotIn("naming its real count", text)
        # P32-P2-3 discriminator vs e2b645b: parent prose never named
        # the strip vs minLength whitespace path.
        self.assertIn("title empty", text)
        self.assertIn("schema-legal", text)

    async def test_feedback_says_the_inbox_stays_on_this_pc(self) -> None:
        # A 2.0 user's agent read a bare id as "the authors were told".
        text = (await self._tool_descriptions())["pipeline_feedback"]
        repo = Path(__file__).resolve().parents[2]
        for where, blob in (
            ("pipeline_feedback description", text),
            (
                "tools/README-mcp.md",
                (repo / "tools" / "README-mcp.md").read_text(encoding="utf-8"),
            ),
            (
                "docs/TOOLS.md",
                (repo / "docs" / "TOOLS.md").read_text(encoding="utf-8"),
            ),
        ):
            with self.subTest(where=where):
                self.assertIn("on this PC only", blob)
                self.assertIn("sent to nobody", blob)
                self.assertIn(
                    "https://github.com/willy92wins/dayz-mcp/issues", blob
                )
                self.assertIn("if the person wants", blob)
                self.assertIn("does not open it on its own", blob)

    @slow_test
    def test_e2b645b_server_overlay_fails_head_description_pins(self) -> None:
        # R26 overlay: HEAD description pins vs leftover parent server.py.
        repo = Path(__file__).resolve().parents[2]
        parent = subprocess.check_output(
            ["git", "-C", str(repo), "show", "e2b645b:tools/dayz_mcp/server.py"],
            text=True,
            encoding="utf-8",
        )
        self.assertIn("title 125 > 120 chars", parent)
        self.assertNotIn("string_too_long", parent)
        self.assertNotIn("title empty", parent)
        self.assertNotIn("schema-legal", parent)
        self.assertNotIn(
            "resolution: Annotated[str, Field(max_length=inbox.RESOLUTION_MAX_CHARS)]",
            parent,
        )

    @slow_test
    async def test_resolve_declares_the_evidence_ref_shape_and_both_caps(self) -> None:
        text = (await self._tool_descriptions())["pipeline_resolve"]
        # inbox.append_resolution: resolution 1..2000.
        # inbox._validate_evidence_ref: 1..240, ASCII, first segment in
        # {reviews, gates, reports, research}, later segments [A-Za-z0-9._-].
        for fragment in (
            "resolution",
            "2000",
            "evidence_ref",
            "240",
            "reviews",
            "gates",
            "reports",
            "research",
        ):
            self.assertIn(fragment, text)
        lowered = text.lower()
        # The two rejections that cost the most turns were a repo-prefixed path
        # and a path with a note glued onto it, so both must be named.
        self.assertIn("relative", lowered)
        self.assertIn("path only", lowered)
        self.assertIn("string_too_long", text)
        self.assertNotIn("2087 > 2000", text)
        self.assertNotIn("naming its real count", text)

    @slow_test
    async def test_resolve_declares_the_unknown_id_refusal(self) -> None:
        # Ficha fb-20260930-165220-6211: a caller must learn from the catalog
        # that an unknown id is refused, not only by tripping it.
        text = (await self._tool_descriptions())["pipeline_resolve"]
        self.assertIn("feedback_not_found", text)


if __name__ == "__main__":
    unittest.main()
