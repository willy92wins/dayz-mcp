"""logs_since reads one side and filters by a literal substring (ficha b0e8, part one).

Frozen contract:

- ``logs_since`` gains two optional parameters and nothing else.
  ``role``: "server", "client" or "offline" (the client side), or absent. Like
  ``wait_for(log_matches, role=...)``, the run's profile folders are filtered
  by side (``_filter_profiles_for_role``): with ``run_id`` that run, without it
  every active run, a run without that side skipped; no folder of that side
  left is ToolError ``profile_unresolved``. Any other value is ``bad_args``.
  ``pattern``: a literal, case-sensitive substring, not a regex ("[NT]" as it
  is); empty or longer than 200 characters is ``bad_args``.
- With ``pattern`` only the lines that contain it come back and ``max_lines``
  counts only those. The marker of each file advances to the end of the last
  line examined, matching or not, and never past a matching line that the cap
  withheld. A file with no match advances its marker and is not listed in
  ``files``. The byte caps of log_tail do not change.
- With ``role`` the returned marker keeps, unchanged, the entries the input
  marker carried for the other side's files.
- The session-stored marker is kept per (run_id, role, pattern): a filtered
  read never consumes lines of an unfiltered one, nor the reverse. Without
  role and pattern the key is today's.
- Without role and pattern the answer is main's, byte for byte.
- ``log_tail.read_since(path, marker, *, max_bytes, max_lines, pattern=None)``:
  the filter is that optional keyword; without it every caller gets main's
  output.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import dayz_test_tool, log_tail, server
from dayz_mcp.server import ServerConfig, build_app
from tests.client_helpers import _fixture_client_runtime
from tests.mcp_helpers import _content_json
from tests._tiers import slow_test

SERVER_LINES = [
    "04:36:51.817 SCRIPT       : Module: World; server",
    "04:36:52.000 [NT] train service started side=server",
    "04:36:53.000 plain server line",
]
CLIENT_LINES = [
    "04:37:01.000 SCRIPT       : Module: World; client",
    "04:37:02.000 [NT] route source kind=pbo0 side=client",
    "04:37:03.000 NT without brackets",
    "04:37:04.000 [nt] lower case",
    "04:37:05.000 x[NT]y inline",
]
CLIENT_RPT_LINES = ["client rpt line", "[NT] in the client rpt"]
PATTERNED = [
    "a [NT] 1",
    "x",
    "b [NT] 2",
    "y",
    "c [NT] 3",
    "[NT] 4",
    "z",
    "[NT] 5",
]


def _write(path: Path, lines: list[str]) -> None:
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def _append(path: Path, lines: list[str]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(line + "\n" for line in lines))


class ReadSinceFilterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "script_x.log"

    def test_only_lines_with_the_literal_substring_come_back(self) -> None:
        _write(self.path, CLIENT_LINES)
        result = log_tail.read_since(str(self.path), None, max_lines=50, pattern="[NT]")
        self.assertEqual(
            result["lines"],
            [
                "04:37:02.000 [NT] route source kind=pbo0 side=client",
                "04:37:05.000 x[NT]y inline",
            ],
        )

    def test_max_lines_counts_matches_and_nothing_is_lost_or_repeated(self) -> None:
        _write(self.path, PATTERNED)
        seen: list[list[str]] = []
        marker = None
        offsets: list[int] = []
        for _ in range(4):
            result = log_tail.read_since(str(self.path), marker, max_lines=2, pattern="[NT]")
            seen.append(result["lines"])
            marker = result["marker"]
            offsets.append(marker.offset)
        self.assertEqual(seen[:3], [["a [NT] 1", "b [NT] 2"], ["c [NT] 3", "[NT] 4"], ["[NT] 5"]])
        self.assertEqual(seen[3], [])
        data = self.path.read_bytes()
        # Never past the first withheld match ("c [NT] 3" starts after "y\n").
        first_withheld = data.index(b"c [NT] 3")
        self.assertGreaterEqual(offsets[0], data.index(b"b [NT] 2") + len(b"b [NT] 2\n"))
        self.assertLessEqual(offsets[0], first_withheld)
        self.assertEqual(offsets[-1], len(data))

    def test_no_match_advances_the_marker_over_the_examined_lines(self) -> None:
        _write(self.path, ["one", "two", "three"])
        result = log_tail.read_since(str(self.path), None, max_lines=5, pattern="[NT]")
        self.assertEqual(result["lines"], [])
        self.assertEqual(result["marker"].offset, len(self.path.read_bytes()))
        _append(self.path, ["four [NT]"])
        again = log_tail.read_since(str(self.path), result["marker"], max_lines=5, pattern="[NT]")
        self.assertEqual(again["lines"], ["four [NT]"])

    def test_a_trailing_partial_line_is_left_for_next_time(self) -> None:
        self.path.write_bytes(b"done [NT]\nhalf [NT]")
        result = log_tail.read_since(str(self.path), None, max_lines=5, pattern="[NT]")
        self.assertEqual(result["lines"], ["done [NT]"])
        self.assertEqual(result["marker"].offset, len(b"done [NT]\n"))

    def test_the_byte_cap_still_applies_and_says_truncated(self) -> None:
        _write(self.path, ["line %03d [NT]" % index for index in range(100)])
        result = log_tail.read_since(
            str(self.path), None, max_bytes=200, max_lines=500, pattern="[NT]"
        )
        self.assertIs(result["truncated"], True)
        self.assertTrue(result["lines"])
        for line in result["lines"]:
            self.assertIn("[NT]", line)
        self.assertLessEqual(sum(len(line) + 1 for line in result["lines"]), 200)
        self.assertEqual(result["marker"].offset, len(self.path.read_bytes()))

    def test_without_pattern_read_since_is_main(self) -> None:
        _write(self.path, PATTERNED)
        first = log_tail.read_since(str(self.path), None, max_lines=3)
        second = log_tail.read_since(str(self.path), first["marker"], max_lines=3)
        capped = log_tail.read_since(str(self.path), None, max_bytes=20)
        observed = [
            {
                "lines": item["lines"],
                "rotated": item["rotated"],
                "truncated": item["truncated"],
                "offset": item["marker"].offset,
                "size": item["marker"].size,
                "identity": item["marker"].identity,
            }
            for item in (first, second, capped)
        ]
        self.assertEqual(observed, GOLDEN_READ_SINCE)

    def test_pattern_none_is_the_same_as_no_pattern(self) -> None:
        _write(self.path, PATTERNED)
        plain = log_tail.read_since(str(self.path), None, max_lines=3)
        explicit = log_tail.read_since(str(self.path), None, max_lines=3, pattern=None)
        self.assertEqual(plain, explicit)


class _App:
    """The registered tools over a client runtime that reaches no daemon."""

    def __init__(
        self, case: unittest.IsolatedAsyncioTestCase, *, platform: str = "codex"
    ) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        case.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        config = ServerConfig(
            mode="client", key="k", port=12345, client_platform=platform, log_sink=lambda _m: None
        )
        self.runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=self.runtime):
            self.app, _built = build_app(config)
        self.server_profiles = self.root / "_server" / "profiles"
        self.client_profiles = self.root / "_client" / "profiles"
        self.server_profiles.mkdir(parents=True)
        self.client_profiles.mkdir(parents=True)
        self.server_log = self.server_profiles / "script_2026-12-02_04-00-00.log"
        self.client_log = self.client_profiles / "script_2026-12-02_04-00-10.log"
        self.client_rpt = self.client_profiles / "DayZDiag_x64_2026-12-02_04-00-10.RPT"
        _write(self.server_log, SERVER_LINES)
        _write(self.client_log, CLIENT_LINES)
        _write(self.client_rpt, CLIENT_RPT_LINES)
        # log_tail lists a folder oldest first by mtime: distinct times keep the
        # order of files deterministic.
        now = datetime.now(timezone.utc).timestamp()
        for offset, path in ((-9, self.server_log), (-8, self.client_rpt), (-7, self.client_log)):
            os.utime(path, (now + offset, now + offset))
        started = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        self.both_sides = {
            "run_id": "run-a",
            "mod": "@ExampleMod",
            "profiles": str(self.server_profiles),
            "processes": [
                {"pid": 4242, "role": "server", "creation_time_utc": started},
                {"pid": 4243, "role": "client", "creation_time_utc": started},
            ],
        }
        self.dirs = [str(self.client_profiles), str(self.server_profiles)]
        lifecycle = AsyncMock(return_value={"runs": [self.both_sides]})
        for item in (
            patch.object(self.runtime, "lifecycle_status", new=lifecycle),
            patch.object(
                dayz_test_tool,
                "_close_project_policy",
                return_value=SimpleNamespace(mod="ExampleMod", dev_root=str(self.root)),
            ),
            patch.object(server, "_profile_dirs_from_runs", side_effect=lambda runs, **_: self._dirs_for(runs)),
        ):
            item.start()
            case.addCleanup(item.stop)

    def _dirs_for(self, runs: list[dict]) -> list[str]:
        dirs: list[str] = []
        for run in runs:
            dirs.extend(run.get("_dirs", self.dirs))
        return dirs

    def server_only(self) -> None:
        run = dict(self.both_sides)
        run["processes"] = [run["processes"][0]]
        run["_dirs"] = [str(self.server_profiles)]
        self.runtime.lifecycle_status.return_value = {"runs": [run]}

    async def call(self, **arguments) -> dict:
        return _content_json(await self.app.call_tool("logs_since", arguments))

    def lines(self, response: dict) -> dict[str, list[str]]:
        return {Path(item["path"]).name: item["lines"] for item in response["files"]}

    def normalize(self, value: object) -> object:
        root = str(self.root)
        escaped = root.replace("\\", "\\\\")
        if isinstance(value, str):
            return value.replace(escaped, "<root>").replace(root, "<root>")
        if isinstance(value, dict):
            return {self.normalize(key): self.normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.normalize(item) for item in value]
        return value


class LogsSinceRoleTest(unittest.IsolatedAsyncioTestCase):
    @slow_test
    async def test_role_reads_only_that_side(self) -> None:
        for role, expected in (
            ("server", {"script_2026-12-02_04-00-00.log"}),
            ("client", {"script_2026-12-02_04-00-10.log", "DayZDiag_x64_2026-12-02_04-00-10.RPT"}),
            ("offline", {"script_2026-12-02_04-00-10.log", "DayZDiag_x64_2026-12-02_04-00-10.RPT"}),
        ):
            with self.subTest(role=role):
                fixture = _App(self)
                response = await fixture.call(role=role)
                self.assertEqual(set(fixture.lines(response)), expected)

    async def test_a_side_the_run_lacks_is_profile_unresolved(self) -> None:
        fixture = _App(self)
        fixture.server_only()
        with self.assertRaises(Exception) as raised:
            await fixture.call(role="client")
        self.assertIn("profile_unresolved", str(raised.exception))
        with self.assertRaises(Exception) as raised_with_run:
            await fixture.call(role="client", run_id="run-a")
        self.assertIn("profile_unresolved", str(raised_with_run.exception))
        response = await fixture.call(role="server")
        self.assertEqual(set(fixture.lines(response)), {"script_2026-12-02_04-00-00.log"})

    @slow_test
    async def test_an_unknown_role_is_bad_args(self) -> None:
        fixture = _App(self)
        for role in ("foo", "both", "Server", ""):
            with self.subTest(role=role):
                with self.assertRaises(Exception) as raised:
                    await fixture.call(role=role)
                self.assertIn("bad_args", str(raised.exception))

    @slow_test
    async def test_role_keeps_the_other_sides_marker_entries(self) -> None:
        fixture = _App(self)
        both = await fixture.call()
        incoming = json.loads(both["marker"])
        server_key = next(key for key in incoming if "_server" in key)
        _append(fixture.client_log, ["later client line"])
        _append(fixture.server_log, ["later server line"])
        response = await fixture.call(role="client", marker=both["marker"])
        returned = json.loads(response["marker"])
        self.assertEqual(returned[server_key], incoming[server_key])
        self.assertEqual(fixture.lines(response), {fixture.client_log.name: ["later client line"]})
        # The server side kept its place: a later server read still gets its line.
        server_read = await fixture.call(role="server", marker=response["marker"])
        self.assertEqual(fixture.lines(server_read), {fixture.server_log.name: ["later server line"]})


class LogsSincePatternTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_lines_with_the_literal_pattern(self) -> None:
        fixture = _App(self)
        response = await fixture.call(pattern="[NT]")
        self.assertEqual(
            fixture.lines(response),
            {
                fixture.server_log.name: ["04:36:52.000 [NT] train service started side=server"],
                fixture.client_log.name: [
                    "04:37:02.000 [NT] route source kind=pbo0 side=client",
                    "04:37:05.000 x[NT]y inline",
                ],
                fixture.client_rpt.name: ["[NT] in the client rpt"],
            },
        )

    @slow_test
    async def test_role_client_and_pattern_is_the_ticket_criterion(self) -> None:
        fixture = _App(self)
        response = await fixture.call(role="client", pattern="[NT] route source")
        self.assertEqual(
            fixture.lines(response),
            {fixture.client_log.name: ["04:37:02.000 [NT] route source kind=pbo0 side=client"]},
        )

    async def test_max_lines_two_over_five_matches_gives_two_two_one(self) -> None:
        fixture = _App(self)
        _write(fixture.server_log, PATTERNED)
        fixture.server_only()
        got = []
        for _ in range(3):
            response = await fixture.call(role="server", pattern="[NT]", max_lines=2)
            got.append(fixture.lines(response).get(fixture.server_log.name, []))
        self.assertEqual(got, [["a [NT] 1", "b [NT] 2"], ["c [NT] 3", "[NT] 4"], ["[NT] 5"]])
        last = await fixture.call(role="server", pattern="[NT]", max_lines=2)
        self.assertEqual(last["files"], [])

    @slow_test
    async def test_a_file_without_matches_is_not_listed_and_advances(self) -> None:
        fixture = _App(self)
        fixture.server_only()
        first = await fixture.call(role="server", pattern="no such text")
        self.assertEqual(first["files"], [])
        marker = json.loads(first["marker"])
        key = next(iter(marker))
        self.assertEqual(marker[key][0], len(fixture.server_log.read_bytes()))

    @slow_test
    async def test_bad_patterns(self) -> None:
        fixture = _App(self)
        for pattern in ("", "x" * 201):
            with self.subTest(length=len(pattern)):
                with self.assertRaises(Exception) as raised:
                    await fixture.call(pattern=pattern)
                self.assertIn("bad_args", str(raised.exception))
        response = await fixture.call(pattern="x" * 200)
        self.assertEqual(response["files"], [])

    @slow_test
    async def test_session_markers_are_kept_apart(self) -> None:
        fixture = _App(self)
        filtered = await fixture.call(pattern="[NT]")
        self.assertTrue(filtered["files"])
        plain = await fixture.call()
        self.assertEqual(
            fixture.lines(plain)[fixture.server_log.name], SERVER_LINES
        )
        client_only = await fixture.call(role="client")
        self.assertEqual(
            fixture.lines(client_only)[fixture.client_log.name], CLIENT_LINES
        )
        _append(fixture.server_log, ["new [NT] server line", "new plain"])
        filtered_again = await fixture.call(pattern="[NT]")
        self.assertEqual(
            fixture.lines(filtered_again), {fixture.server_log.name: ["new [NT] server line"]}
        )
        plain_again = await fixture.call()
        self.assertEqual(
            fixture.lines(plain_again),
            {fixture.server_log.name: ["new [NT] server line", "new plain"]},
        )


class LogsSinceUnchangedTest(unittest.IsolatedAsyncioTestCase):
    async def test_without_role_or_pattern_the_answers_are_main(self) -> None:
        fixture = _App(self)
        first = await fixture.call()
        _append(fixture.client_log, ["appended"])
        second = await fixture.call()
        capped = await fixture.call(max_lines=1)
        explicit = await fixture.call(marker=first["marker"], max_lines=5)
        self.assertEqual(
            fixture.normalize([first, second, capped, explicit]), GOLDEN_UNFILTERED
        )

    @slow_test
    async def test_the_description_keeps_main_and_adds_role_and_pattern(self) -> None:
        # The claude platform lists the full description; codex lists a compact
        # first sentence that would hide both texts.
        fixture = _App(self, platform="claude")
        tools = {tool.name: tool for tool in await fixture.app.list_tools()}
        description = tools["logs_since"].description
        added = description.replace(GOLDEN_DESCRIPTION, "", 1)
        self.assertIn(GOLDEN_DESCRIPTION, description)
        self.assertIn("role", added)
        self.assertIn("pattern", added)
        self.assertLessEqual(len(added), 600)

    @slow_test
    async def test_the_schema_adds_exactly_role_and_pattern(self) -> None:
        fixture = _App(self)
        tools = {tool.name: tool for tool in await fixture.app.list_tools()}
        properties = set(tools["logs_since"].inputSchema["properties"])
        self.assertEqual(properties, {"marker", "max_lines", "run_id", "role", "pattern"})
        self.assertNotIn("role", tools["logs_since"].inputSchema.get("required", []))
        self.assertNotIn("pattern", tools["logs_since"].inputSchema.get("required", []))


# ------------------------------------------------- review round 1 (Sol, P1/P2)


class PreparseTest(unittest.IsolatedAsyncioTestCase):
    """role and pattern reach logs_since as the caller wrote them.

    FastMCP pre-parses a JSON-looking string argument whose annotation is not
    plain ``str`` (``func_metadata.pre_parse_json``): "null" would become None
    and silently turn a filtered read into an unfiltered one.
    """

    @slow_test
    async def test_pattern_null_is_the_literal_text(self) -> None:
        fixture = _App(self)
        fixture.server_only()
        _write(fixture.server_log, ["plain", "has null", "has {}", "has [1]"])
        filtered = await fixture.call(pattern="null")
        self.assertEqual(fixture.lines(filtered), {fixture.server_log.name: ["has null"]})
        unfiltered = await fixture.call()
        self.assertEqual(
            fixture.lines(unfiltered),
            {fixture.server_log.name: ["plain", "has null", "has {}", "has [1]"]},
        )

    @slow_test
    async def test_json_looking_patterns_are_literal(self) -> None:
        for pattern, expected in (("{}", ["has {}"]), ("[1]", ["has [1]"])):
            with self.subTest(pattern=pattern):
                fixture = _App(self)
                fixture.server_only()
                _write(fixture.server_log, ["plain", "has null", "has {}", "has [1]"])
                response = await fixture.call(pattern=pattern)
                self.assertEqual(fixture.lines(response), {fixture.server_log.name: expected})

    async def test_role_null_is_bad_args(self) -> None:
        fixture = _App(self)
        with self.assertRaises(Exception) as raised:
            await fixture.call(role="null")
        self.assertIn("bad_args", str(raised.exception))


class RoleWindowPerRunTest(unittest.IsolatedAsyncioTestCase):
    """With role, each eligible active run keeps its own launch window."""

    def _two_runs(self, fixture: _App, *, a_alive: bool) -> tuple[Path, Path]:
        now = datetime.now(timezone.utc)
        a_server = fixture.root / "A" / "_server" / "profiles"
        b_client = fixture.root / "B" / "_client" / "profiles"
        a_server.mkdir(parents=True)
        b_client.mkdir(parents=True)
        a_log = a_server / "script_2026-12-02_03-59-00.log"
        b_log = b_client / "script_2026-12-02_04-00-50.log"
        _write(a_log, ["before", "match in A"])
        _write(b_log, ["client line", "match in B"])
        a_written = (now - timedelta(seconds=50)).timestamp() if a_alive else now.timestamp()
        os.utime(a_log, (a_written, a_written))

        def stamp(seconds_ago: int) -> str:
            return (now - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        run_a = {
            "run_id": "run-a",
            "mod": "@ExampleMod",
            "profiles": str(a_server),
            "state": "RUNNING_IDLE" if a_alive else "EXITED",
            "processes": [{"pid": 5001, "role": "server", "creation_time_utc": stamp(60)}] if a_alive else [],
            "_dirs": [str(a_server)],
        }
        run_b = {
            "run_id": "run-b",
            "mod": "@ExampleMod",
            "profiles": str(b_client),
            "state": "RUNNING_IDLE",
            "processes": [{"pid": 5002, "role": "client", "creation_time_utc": stamp(10)}],
            "_dirs": [str(b_client)],
        }
        fixture.runtime.lifecycle_status.return_value = {"runs": [run_a, run_b]}
        return a_log, b_log

    @slow_test
    async def test_an_older_server_run_is_read_although_a_newer_run_has_no_server(self) -> None:
        fixture = _App(self)
        a_log, _b_log = self._two_runs(fixture, a_alive=True)
        response = await fixture.call(role="server", pattern="match")
        self.assertEqual(fixture.lines(response), {a_log.name: ["match in A"]})
        by_run = await fixture.call(role="server", pattern="match", run_id="run-a")
        self.assertEqual(fixture.lines(by_run), {a_log.name: ["match in A"]})

    @slow_test
    async def test_a_retired_run_is_not_an_active_side(self) -> None:
        fixture = _App(self)
        self._two_runs(fixture, a_alive=False)
        with self.assertRaises(Exception) as raised:
            await fixture.call(role="server", pattern="match")
        self.assertIn("profile_unresolved", str(raised.exception))
        client = await fixture.call(role="client", pattern="match")
        self.assertEqual(
            fixture.lines(client), {"script_2026-12-02_04-00-50.log": ["match in B"]}
        )


class FilteredTruncationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "script_x.log"

    def test_a_window_that_starts_inside_a_line_does_not_match_its_fragment(self) -> None:
        self.path.write_bytes(b"x" * 50 + b" prefix match\r\n" + b"tail match\r\n")
        size = len(self.path.read_bytes())
        window = len(b"fix match\r\ntail match\r\n")
        result = log_tail.read_since(str(self.path), None, max_bytes=window, pattern="match")
        self.assertIs(result["truncated"], True)
        self.assertEqual(result["lines"], ["tail match"])
        self.assertEqual(result["marker"].offset, size)

    def test_a_window_that_starts_on_a_line_keeps_that_line(self) -> None:
        self.path.write_bytes(b"x" * 50 + b"\nfirst match\ntail match\n")
        window = len(b"first match\ntail match\n")
        result = log_tail.read_since(str(self.path), None, max_bytes=window, pattern="match")
        self.assertEqual(result["lines"], ["first match", "tail match"])


class FilteredTruncationToolTest(unittest.IsolatedAsyncioTestCase):
    @slow_test
    async def test_a_byte_cap_with_no_returned_match_is_still_reported(self) -> None:
        fixture = _App(self)
        fixture.server_only()
        _write(fixture.server_log, ["match one"])
        first = await fixture.call(role="server", pattern="match")
        self.assertEqual(fixture.lines(first), {fixture.server_log.name: ["match one"]})
        with fixture.server_log.open("a", encoding="utf-8") as handle:
            handle.write("match two\n" + "x\n" * (log_tail.MAX_TAIL_BYTES // 2 + 10))
        second = await fixture.call(role="server", pattern="match")
        entries = [item for item in second["files"] if Path(item["path"]).name == fixture.server_log.name]
        self.assertEqual(len(entries), 1, second["files"])
        self.assertIs(entries[0]["truncated"], True)


# ------------------------------------------------- review round 2 (Sol, P1-2)


class RoleNeedsThatProcessTest(unittest.IsolatedAsyncioTestCase):
    """A side counts only when the run launched a process of that side.

    The real resolver lists a run's sibling profile folder too, so a
    server-only run in a dev root that holds a _client folder from an earlier
    launch must still answer profile_unresolved for role client.
    """

    def _server_only_with_old_client_folder(self, fixture: _App) -> None:
        run = dict(fixture.both_sides)
        run["processes"] = [run["processes"][0]]
        run["_dirs"] = [str(fixture.client_profiles), str(fixture.server_profiles)]
        fixture.runtime.lifecycle_status.return_value = {"runs": [run]}

    @slow_test
    async def test_role_client_on_a_server_only_run_is_profile_unresolved(self) -> None:
        for kwargs in ({}, {"run_id": "run-a"}):
            for role in ("client", "offline"):
                with self.subTest(role=role, **kwargs):
                    fixture = _App(self)
                    self._server_only_with_old_client_folder(fixture)
                    with self.assertRaises(Exception) as raised:
                        await fixture.call(role=role, pattern="[NT]", **kwargs)
                    self.assertIn("profile_unresolved", str(raised.exception))

    @slow_test
    async def test_role_server_on_that_run_still_reads_the_server_side(self) -> None:
        fixture = _App(self)
        self._server_only_with_old_client_folder(fixture)
        response = await fixture.call(role="server")
        self.assertEqual(set(fixture.lines(response)), {fixture.server_log.name})

    @slow_test
    async def test_an_offline_process_counts_as_the_client_side(self) -> None:
        fixture = _App(self)
        run = dict(fixture.both_sides)
        run["processes"] = [dict(run["processes"][1], role="offline")]
        run["_dirs"] = [str(fixture.client_profiles)]
        fixture.runtime.lifecycle_status.return_value = {"runs": [run]}
        response = await fixture.call(role="offline", pattern="[NT] route source")
        self.assertEqual(
            fixture.lines(response),
            {fixture.client_log.name: ["04:37:02.000 [NT] route source kind=pbo0 side=client"]},
        )


# main 0c6edb06 answers for the fixtures above (paths under the temporary root
# replaced by <root>). Filled from main before the implementation.
GOLDEN_READ_SINCE: list[dict[str, object]] = [{'identity': 480337664,
  'lines': ['a [NT] 1', 'x', 'b [NT] 2'],
  'offset': 23,
  'rotated': False,
  'size': 55,
  'truncated': True},
 {'identity': 480337664,
  'lines': ['y', 'c [NT] 3', '[NT] 4'],
  'offset': 44,
  'rotated': False,
  'size': 55,
  'truncated': True},
 {'identity': 480337664,
  'lines': ['', '[NT] 4', 'z', '[NT] 5'],
  'offset': 55,
  'rotated': False,
  'size': 55,
  'truncated': True}]
GOLDEN_UNFILTERED: list[dict[str, object]] = [{'files': [{'lines': ['client rpt line', '[NT] in the client rpt'],
             'path': '<root>\\_client\\profiles\\DayZDiag_x64_2026-12-02_04-00-10.RPT',
             'rotated': False,
             'truncated': False},
            {'lines': ['04:37:01.000 SCRIPT       : Module: World; client',
                       '04:37:02.000 [NT] route source kind=pbo0 side=client',
                       '04:37:03.000 NT without brackets',
                       '04:37:04.000 [nt] lower case',
                       '04:37:05.000 x[NT]y inline'],
             'path': '<root>\\_client\\profiles\\script_2026-12-02_04-00-10.log',
             'rotated': False,
             'truncated': False},
            {'lines': ['04:36:51.817 SCRIPT       : Module: World; server',
                       '04:36:52.000 [NT] train service started side=server',
                       '04:36:53.000 plain server line'],
             'path': '<root>\\_server\\profiles\\script_2026-12-02_04-00-00.log',
             'rotated': False,
             'truncated': False}],
  'marker': '{"<root>\\\\_client\\\\profiles\\\\DayZDiag_x64_2026-12-02_04-00-10.RPT":[41,41,1355337815],"<root>\\\\_client\\\\profiles\\\\script_2026-12-02_04-00-10.log":[197,197,3097590411],"<root>\\\\_server\\\\profiles\\\\script_2026-12-02_04-00-00.log":[136,136,3616801443]}',
  'ok': 1},
 {'files': [{'lines': ['appended'],
             'path': '<root>\\_client\\profiles\\script_2026-12-02_04-00-10.log',
             'rotated': False,
             'truncated': False}],
  'marker': '{"<root>\\\\_client\\\\profiles\\\\DayZDiag_x64_2026-12-02_04-00-10.RPT":[41,41,1355337815],"<root>\\\\_client\\\\profiles\\\\script_2026-12-02_04-00-10.log":[207,207,517351278],"<root>\\\\_server\\\\profiles\\\\script_2026-12-02_04-00-00.log":[136,136,3616801443]}',
  'ok': 1},
 {'files': [],
  'marker': '{"<root>\\\\_client\\\\profiles\\\\DayZDiag_x64_2026-12-02_04-00-10.RPT":[41,41,1355337815],"<root>\\\\_client\\\\profiles\\\\script_2026-12-02_04-00-10.log":[207,207,517351278],"<root>\\\\_server\\\\profiles\\\\script_2026-12-02_04-00-00.log":[136,136,3616801443]}',
  'ok': 1},
 {'files': [{'lines': ['appended'],
             'path': '<root>\\_client\\profiles\\script_2026-12-02_04-00-10.log',
             'rotated': False,
             'truncated': False}],
  'marker': '{"<root>\\\\_client\\\\profiles\\\\DayZDiag_x64_2026-12-02_04-00-10.RPT":[41,41,1355337815],"<root>\\\\_client\\\\profiles\\\\script_2026-12-02_04-00-10.log":[207,207,517351278],"<root>\\\\_server\\\\profiles\\\\script_2026-12-02_04-00-00.log":[136,136,3616801443]}',
  'ok': 1}]
GOLDEN_DESCRIPTION: str = ("Read RPT/script log lines appended since a marker, from the active run's _server and _client "
 'profiles. Without a marker, reads the tail of the current launch -- each file is capped at '
 'its last 256 KiB -- never a historic dump. No lease. Pass back the marker this tool returns '
 'unchanged: encoded JSON string or the decoded object {path:[offset,size,identity]}. The '
 'marker advances only to the end of the lines RETURNED, never to EOF: without a marker, '
 'max_lines=1 marks one line INTO the launch tail and a later read from it replays the whole '
 "boot. To mark 'now', read with a large max_lines until a call returns 0 new lines and keep "
 'that marker, or use wait_for(log_matches), whose window is measured from EOF. The mod probe '
 'writes to script_<date>.log, not to the .RPT: a positive control searched only in the RPT '
 'reads as zero.')


if __name__ == "__main__":
    unittest.main()
