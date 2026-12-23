"""#578, the fingerprint of the mods a dayz_test_run request loads on -mod=.

The fingerprint is a report for comparing the packed files of both machines:
never refuses or delays a launch, never carries a path, and is null when the
folders cannot be resolved, in a refusal and in a failure.
"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import dayz_test_tool, native_launcher_transaction, server_boot
from tests.dayz_test_tool_helpers import RUN_ID, _Bundle, _policy, _sealed
from tests.server_boot_helpers import LAUNCHED, BootEnv, StopRuntime

HEX16 = re.compile(r"\A[0-9a-f]{16}\Z")
TAIL_21 = b"\x00" + bytes(range(1, 21))
RPT = "== DayZServer_x64.exe\nVersion 1.30.164423\n"
MODULES = (
    '04:36:51.817 SCRIPT       : Module: GameLib; loaded 1x files; 2x classes; defines: "x"\n'
    '04:36:52.464 SCRIPT       : Module: Game; loaded 2x files; 4x classes; defines: "x"\n'
    '04:36:54.618 SCRIPT       : Module: World; loaded 4x files; 8x classes; defines: "x"\n'
)
MISSION = '04:37:09.995  SCRIPT       : Module: Mission; loaded 3x files; 6x classes; defines: "x"\n'


def _mod(root: Path, name: str, files: dict[str, bytes]) -> Path:
    folder = root / name
    (folder / "addons").mkdir(parents=True)
    for file_name, data in files.items():
        (folder / "addons" / file_name).write_bytes(data)
    return folder


class FingerprintTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.counter = 0

    def mod(self, files: dict[str, bytes], name: str = "@Mod") -> Path:
        self.counter += 1
        return _mod(self.root / f"case{self.counter}", name, files)

    def fingerprint(self, files: dict[str, bytes]) -> dict[str, object]:
        return server_boot.mod_fingerprints([self.mod(files)])[0]

    def test_an_item_per_folder_in_load_order_with_its_name(self) -> None:
        first = self.mod({"a.pbo": b"a" * 40 + TAIL_21}, name="@First")
        second = self.mod({"b.pbo": b"b" * 40 + TAIL_21}, name="@Second")
        items = server_boot.mod_fingerprints([str(first), str(second)])
        self.assertEqual([item["mod"] for item in items], ["@First", "@Second"])
        for item in items:
            self.assertEqual(sorted(item), ["fingerprint", "mod", "pbos"])
            self.assertEqual(item["pbos"], 1)
            self.assertRegex(item["fingerprint"], HEX16)

    def test_two_folders_with_the_same_files_agree_whatever_the_order(self) -> None:
        files = {
            "Beta.pbo": b"1" * 32 + TAIL_21,
            "alpha.pbo": b"2" * 32 + TAIL_21,
            "gamma.pbo": b"3" * 32 + TAIL_21,
        }
        one = self.mod(dict(files))
        two = self.mod(dict(reversed(list(files.items()))))
        self.assertEqual(
            server_boot.mod_fingerprints([str(one)])[0]["fingerprint"],
            server_boot.mod_fingerprints([str(two)])[0]["fingerprint"],
        )

    def test_another_ending_with_the_same_size_is_another_value(self) -> None:
        first = self.fingerprint({"a.pbo": b"p" * 40 + TAIL_21})
        second = self.fingerprint({"a.pbo": b"p" * 40 + b"\x00" + bytes(range(2, 22))})
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual((first["pbos"], second["pbos"]), (1, 1))

    def test_another_size_is_another_value(self) -> None:
        first = self.fingerprint({"a.pbo": b"p" * 40 + TAIL_21})
        second = self.fingerprint({"a.pbo": b"p" * 41 + TAIL_21})
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_another_name_is_another_value(self) -> None:
        first = self.fingerprint({"a.pbo": b"p" * 40 + TAIL_21})
        second = self.fingerprint({"b.pbo": b"p" * 40 + TAIL_21})
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_a_name_in_other_case_is_the_same_file(self) -> None:
        first = self.fingerprint({"Example.pbo": b"p" * 40 + TAIL_21})
        second = self.fingerprint({"eXAMPLE.PBO": b"p" * 40 + TAIL_21})
        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_one_more_or_one_less_pbo_is_another_value(self) -> None:
        one = {"a.pbo": b"p" * 40 + TAIL_21}
        first = self.fingerprint(one)
        more = self.fingerprint({**one, "b.pbo": b"q" * 40 + TAIL_21})
        less = self.fingerprint({})
        self.assertNotEqual(first["fingerprint"], more["fingerprint"])
        self.assertNotEqual(first["fingerprint"], less["fingerprint"])
        self.assertEqual((first["pbos"], more["pbos"], less["pbos"]), (1, 2, 0))
        self.assertRegex(less["fingerprint"], HEX16)

    def test_only_the_last_21_bytes_count(self) -> None:
        first = self.fingerprint({"a.pbo": b"p" * 40 + TAIL_21})
        other = self.fingerprint({"a.pbo": b"Z" * 40 + TAIL_21})
        self.assertEqual(first["fingerprint"], other["fingerprint"])

    def test_a_folder_that_cannot_be_read_has_null_counts(self) -> None:
        missing = self.root / "nowhere" / "@Missing"
        readable = self.mod({"a.pbo": b"p" * 40 + TAIL_21})
        items = server_boot.mod_fingerprints([str(missing), str(readable)])
        for item in items:
            with self.subTest(item=item):
                self.assertEqual(sorted(item), ["fingerprint", "mod", "pbos"])
        self.assertEqual(items[0], {"mod": "@Missing", "pbos": None, "fingerprint": None})
        self.assertEqual(items[1]["pbos"], 1)

    def test_no_path_is_in_the_answer(self) -> None:
        mod = self.mod({"a.pbo": b"p" * 40 + TAIL_21})
        items = server_boot.mod_fingerprints([str(mod)])
        text = json.dumps(items)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.root).replace("\\", "\\\\"), text)
        self.assertNotIn("addons", text)

    def test_a_pbo_that_is_not_a_valid_sha1_ending_still_counts(self) -> None:
        first = self.fingerprint({"a.pbo": b"\xff" * 21})
        self.assertRegex(first["fingerprint"], HEX16)
        self.assertEqual(first["pbos"], 1)


class MeasureTest(unittest.IsolatedAsyncioTestCase):
    async def test_folders_that_cannot_be_resolved_give_none(self) -> None:
        bundle = _Bundle(_sealed(_policy()))
        measured = await dayz_test_tool._measure_mod_fingerprints(
            b"not a sealed request", bundle, _policy()
        )
        self.assertIsNone(measured)


class AnswerTest(unittest.IsolatedAsyncioTestCase):
    def env(self) -> BootEnv:
        env = BootEnv(self, mod="ExampleMod")
        addons = env.mods_dir / "@ExampleMod" / "addons"
        addons.mkdir(parents=True)
        (addons / "example.pbo").write_bytes(b"\x00" + bytes(range(32)))
        return env

    def expected(self, env: BootEnv) -> list[dict[str, object]]:
        return server_boot.mod_fingerprints(
            [str(env.mods_dir / "@ExampleMod"), str(env.mods_dir / "@DayZ_MCP")]
        )

    def launch(self, env: BootEnv, terminal: dict[str, object] | None = None, **arguments: object):
        env.clock.speed = 20.0
        runtime = StopRuntime({"runs": [env.run_row(alive=True)]})

        def launched() -> None:
            env.write_logs(RPT, MODULES + MISSION)

        return env.run(
            runtime,
            dict(LAUNCHED if terminal is None else terminal),
            on_executing=launched,
            **{"mode": "server", "server_wait_s": 60, **arguments},
        )

    async def test_a_succeeded_run_answers_the_fingerprints(self) -> None:
        env = self.env()
        result = await self.launch(env)
        self.assertEqual((result["status"], result["error_code"]), ("succeeded", None))
        fingerprints = result["mod_fingerprints"]
        self.assertEqual(fingerprints, self.expected(env))
        self.assertEqual([item["mod"] for item in fingerprints], ["@ExampleMod", "@DayZ_MCP"])
        self.assertEqual([item["pbos"] for item in fingerprints], [1, 1])
        for item in fingerprints:
            self.assertRegex(item["fingerprint"], HEX16)
        text = json.dumps(fingerprints)
        self.assertNotIn(str(env.mods_dir), text)

    async def test_a_preflight_that_passed_answers_them_too(self) -> None:
        env = self.env()
        result = await env.run(StopRuntime(), dict(LAUNCHED), mode="server", preflight=True)
        self.assertEqual((result["status"], result["preflight"]), ("succeeded", True))
        self.assertEqual(result["mod_fingerprints"], self.expected(env))

    async def test_a_refusal_has_null(self) -> None:
        env = self.env()
        refused = native_launcher_transaction.VppPreflightResult(
            error_code="vpp_required_missing", missing=("x.pbo",), warnings=(), hint="fixture"
        )
        with patch.object(dayz_test_tool, "preflight_vpp_request", return_value=refused):
            result = await env.run(StopRuntime(), dict(LAUNCHED), mode="server", preflight=True)
        self.assertEqual((result["status"], result["error_code"]), ("failed", "vpp_required_missing"))
        self.assertIn("mod_fingerprints", result)
        self.assertIsNone(result["mod_fingerprints"])

    async def test_a_failed_run_has_null(self) -> None:
        env = self.env()
        failed = {"cleanup_degraded": False, "error_code": "readiness_failed", "exit_code": 2, "ok": False, "run_id": None}
        result = await self.launch(env, terminal=failed)
        self.assertEqual(result["status"], "failed")
        self.assertIn("mod_fingerprints", result)
        self.assertIsNone(result["mod_fingerprints"])


if __name__ == "__main__":
    unittest.main()
