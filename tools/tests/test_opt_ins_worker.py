"""What the sealed worker sends to the daemon for the three opt-ins of dayz_test_run.

storage_policy="keep" (fb-20261202-151343-0816), no_bridge (64b9) and
server_executable="retail" (2acc). A request without them starts what it started.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from dayz_mcp import dayz_test_readiness, dayz_test_request, dayz_test_worker, native_broker_protocol
from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _Broker

RETAIL_EXE = r"C:\Program Files (x86)\Steam\steamapps\common\DayZServer\DayZServer_x64.exe"
RETAIL_DIR = r"C:\Program Files (x86)\Steam\steamapps\common\DayZServer"
OPT_INS: dict[str, object] = {"storage_policy": "keep", "no_bridge": True, "server_executable": "retail"}
# The keys of a start that creates its run, before the opt-ins.
CORE_KEYS = {"argv", "cwd", "label", "mission", "mod", "profiles", "role", "window_style", "storage_seal"}


def _policy() -> dayz_test_request.RequestProjectPolicy:
    return dataclasses.replace(POLICY, allow_retail_server=True)


def _runtime(**changes: object) -> dayz_test_worker.WorkerRuntimePolicy:
    return dataclasses.replace(RUNTIME, **{"retail_server_executable": RETAIL_EXE, **changes})


def _parsed(
    policy: dayz_test_request.RequestProjectPolicy | None = None, **changes: object
) -> dayz_test_request.ParsedDayzTestRequest:
    value = {"version": 4, "dev_root": POLICY.dev_root, "mod": POLICY.mod, "mode": "server", **changes}
    return dayz_test_request.parse_dayz_test_request(
        json.dumps(value).encode("utf-8"), policies=(policy or _policy(),)
    )


def _core(role: str = "server", run_id: str | None = None, **changes: object) -> dict[str, object]:
    return dayz_test_worker._start_core(_parsed(**changes).payload, _runtime(), role=role, run_id=run_id)


class StartCoreTest(unittest.TestCase):
    def test_without_them_it_is_what_it_was(self) -> None:
        for role in ("server", "offline"):
            with self.subTest(role=role):
                core = _core(role, mode=role)
                expected = CORE_KEYS | ({"auto_remediate_steam"} if role == "offline" else set())
                self.assertEqual(set(core), expected)
                self.assertEqual((core["argv"][0], core["cwd"]), (RUNTIME.diag_executable, RUNTIME.game_directory))
        self.assertEqual(_core()["argv"][1], "-server")

    def test_the_retail_server_gets_the_line_of_the_diag_without_its_flag(self) -> None:
        options = {
            "extra_mods": ["@DayZ_MCP"],
            "server_mods": ["@Server"],
            "server_adminlog": True,
            "port": 2402,
        }
        for more in ({}, {"no_file_patching": True}):
            with self.subTest(more=more):
                diag = _core(**options, **more)
                retail = _core(**options, **more, server_executable="retail")
                self.assertEqual(retail["argv"], [RETAIL_EXE, *diag["argv"][2:]])
                self.assertNotIn("-server", retail["argv"])
                self.assertEqual(retail["cwd"], RETAIL_DIR)
                same = {key for key in CORE_KEYS if key not in {"argv", "cwd"}}
                self.assertEqual({key: retail[key] for key in same}, {key: diag[key] for key in same})
                self.assertEqual(set(retail), CORE_KEYS)

    def test_the_arguments_of_the_host_follow_it_too(self) -> None:
        payload = _parsed(server_executable="retail").payload
        runtime = _runtime(server_extra_args=("-cpuCount=4", "-freezecheck"))
        core = dayz_test_worker._start_core(payload, runtime, role="server", run_id=None)
        self.assertEqual(core["argv"][-2:], ["-cpuCount=4", "-freezecheck"])

    def test_a_run_without_the_bridge_says_so_to_the_daemon(self) -> None:
        core = _core(no_bridge=True)
        self.assertIs(core.pop("no_bridge"), True)
        self.assertEqual(core, _core())

    def test_keep_goes_with_a_launch_that_creates_its_run(self) -> None:
        for role in ("server", "offline"):
            with self.subTest(role=role):
                core = _core(role, mode=role, storage_policy="keep")
                self.assertEqual(core.pop("storage_policy"), "keep")
                self.assertEqual(core, _core(role, mode=role))

    def test_the_client_that_follows_the_server_carries_none(self) -> None:
        run_id = "12345678-1234-4234-8234-1234567890ab"
        self.assertEqual(
            _core("client", run_id, mode="all", storage_policy="keep"), _core("client", run_id, mode="all")
        )

    def test_retail_without_its_path_in_the_runtime_starts_nothing(self) -> None:
        payload = _parsed(server_executable="retail").payload
        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as refused:
            dayz_test_worker._start_core(payload, RUNTIME, role="server", run_id=None)
        self.assertEqual(refused.exception.code, "runtime_policy_invalid")


class WholeWorkerTest(unittest.TestCase):
    """The frames that reach the broker, from the sealed bytes."""

    def setUp(self) -> None:
        # A build reads its source folder, which has to be there.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = Path(temporary.name).resolve() / POLICY.mod
        source.mkdir()
        self.policy = dataclasses.replace(_policy(), default_source=str(source))

    def run_worker(self, broker: _Broker, **changes: object) -> dayz_test_worker.WorkerResult:
        parsed = _parsed(self.policy, **changes)
        ids = iter(f"{index}2345678-1234-4234-8234-1234567890ab" for index in range(1, 8))

        async def ready(_run_id: str, _port: int, _timeout: int) -> dayz_test_readiness.ReadinessResult:
            return dayz_test_readiness.ReadinessResult(ready=True, error_code=None)

        return asyncio.run(
            dayz_test_worker.execute_dayz_test_worker(
                parsed.canonical_bytes,
                request_sha256=parsed.sha256,
                request_policies=(self.policy,),
                runtime_policy=_runtime(),
                broker=broker,
                id_fn=lambda: next(ids),
                readiness_probe=ready,
                has_binarizable_assets=lambda _source: False,
            )
        )

    @staticmethod
    def starts(broker: _Broker) -> list[dict[str, object]]:
        return [
            json.loads(request.stdin)
            for request in broker.requests
            if request.kind is native_broker_protocol.BrokerKind.LIFECYCLE_CLI
            and request.payload.get("command") == "start"
        ]

    def test_the_hash_of_the_launch_covers_them(self) -> None:
        for asked in ({name: value} for name, value in OPT_INS.items()):
            with self.subTest(asked=asked):
                broker = _Broker()
                result = self.run_worker(broker, **asked)
                self.assertEqual(result.exit_code, 0)
                body = self.starts(broker)[0]
                digest = body.pop("launch_request_sha256")
                canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                self.assertEqual(hashlib.sha256(canonical).hexdigest(), digest)
                if asked != {"server_executable": "retail"}:
                    self.assertEqual({key: body[key] for key in asked}, asked)

    def test_with_a_build_both_phases_carry_them(self) -> None:
        broker = _Broker()
        result = self.run_worker(broker, build=True, pack_only=True, **OPT_INS)
        self.assertEqual(result.exit_code, 0)
        starts = self.starts(broker)
        self.assertEqual([start.get("start_phase") for start in starts], ["reserve", "commit"])
        bodies = [start["spawn_request"] for start in starts]
        for body in bodies:
            self.assertEqual((body["storage_policy"], body["no_bridge"]), ("keep", True))
            self.assertEqual((body["argv"][0], body["cwd"]), (RETAIL_EXE, RETAIL_DIR))
        self.assertEqual(bodies[0]["launch_request_sha256"], bodies[1]["launch_request_sha256"])

    def test_the_daemon_that_does_not_admit_the_executable_is_heard(self) -> None:
        class Refusing(_Broker):
            async def invoke(self, frame: bytes) -> dict[str, object]:
                answer = await super().invoke(frame)
                if self.requests[-1].payload.get("command") == "start":
                    return {"ok": False, "error": "executable_not_allowed"}
                return answer

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError) as refused:
            self.run_worker(Refusing(), server_executable="retail")
        self.assertEqual(refused.exception.code, "executable_not_allowed")


class RuntimeDocumentTest(unittest.TestCase):
    """retail_server_executable in worker-runtime.json: optional, and only that program."""

    def document(self, **changes: object) -> dict[str, object]:
        project = {
            "build_source_basename": None,
            "build_temp_root": RUNTIME.build_temp_root,
            "dev_root": RUNTIME.dev_root,
            "diag_executable": RUNTIME.diag_executable,
            "game_directory": RUNTIME.game_directory,
            "mission_aliases": dict(RUNTIME.mission_aliases),
            "mod": RUNTIME.mod,
            "mods_root": RUNTIME.mods_root,
            **changes,
        }
        return {"format_version": 1, "projects": [project]}

    def read(self, **changes: object) -> dayz_test_worker.WorkerRuntimePolicy:
        return dayz_test_worker.worker_runtime_from_document(self.document(**changes), RUNTIME.mod, RUNTIME.dev_root)

    def test_it_is_optional(self) -> None:
        self.assertIsNone(self.read().retail_server_executable)
        self.assertEqual(self.read(), RUNTIME)
        for path in (RETAIL_EXE, RETAIL_EXE.lower(), r"D:\Servers\DAYZSERVER_X64.EXE"):
            with self.subTest(path=path):
                self.assertEqual(self.read(retail_server_executable=path).retail_server_executable, path)

    def test_another_path_is_no_runtime(self) -> None:
        for path in (
            None,
            "",
            1,
            [RETAIL_EXE],
            "DayZServer_x64.exe",
            r"DayZServer\DayZServer_x64.exe",
            RETAIL_EXE.replace("\\", "/"),
            RETAIL_DIR,
            RETAIL_DIR + r"\..\DayZServer\DayZServer_x64.exe",
            r"C:\Program Files (x86)\Steam\steamapps\common\DayZ\DayZ_x64.exe",
            r"C:\Program Files (x86)\Steam\steamapps\common\DayZ\DayZ_BE.exe",
            RUNTIME.diag_executable,
        ):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "^worker_runtime_invalid$"):
                self.read(retail_server_executable=path)


if __name__ == "__main__":
    unittest.main()
