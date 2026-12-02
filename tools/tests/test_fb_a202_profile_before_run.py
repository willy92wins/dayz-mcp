"""fb-20261202-151343-a202: profile_file reaches a project's profile before its run.

A test runner of a mod reads its inputs from $profile (NexoTrain/config.json,
<suite>/run.json, f4/red_completa_f2.json) and writes its results there.
profile_file worked only on the server profile of the run the lease owns, so the
inputs had to be copied by hand before each launch.

With ``project`` and no run of the lease, the three modes work on the server
profile that project's next run will have. It comes from the sealed policy, as a
run's does: the project's dev root, the server root of the launch modes and this
instance's profile leaf. With a run of the lease nothing changes.

No socket, daemon, Steam or DayZ process: the sealed policy is a fake whose dev
root is a temporary folder.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import dayz_test_tool, launcher_registry, mod_adapters, server, server_cli
from dayz_mcp.server import ServerConfig, ToolError, build_app
from tests.client_helpers import _fixture_client_runtime
from tests.dayz_test_tool_helpers import _Bundle, _Opened, _policy, _sealed
from tests.lfheli_a_helpers import LEASE, SESSION, _Runtime

ADAPTER_FILE = _TOOLS_DIR / "dayz_mcp" / "adapters" / "nexotrain.json"
CONFIG = "NexoTrain/config.json"
BODY = '{"Suite": "clt", "Crates": 3}\n'


@unittest.skipUnless(sys.platform == "win32", "profile_file is Windows only")
class _ProfileCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dev_root = self.root / "NexoTrain_dev"
        (self.dev_root / "_server").mkdir(parents=True)
        (self.dev_root / "_client").mkdir()
        self.profile = self.dev_root / "_server" / "profiles"
        self.profile.mkdir()
        self.other_root = self.root / "OtherMod_dev"
        (self.other_root / "_server" / "profiles").mkdir(parents=True)
        self.policies = (
            _policy(mod="NexoTrain", dev_root=str(self.dev_root)),
            _policy(mod="OtherMod", dev_root=str(self.other_root)),
        )
        self.loads: list[int] = []
        self.bundle_error: Exception | None = None
        self.junctions: list[Path] = []
        self.addCleanup(self._remove_junctions)
        # The sealed launcher, at the two names dayz_test_tool opens it by.
        for target, name in (
            (launcher_registry, "try_open_approved_launcher"),
            (dayz_test_tool, "open_approved_launcher"),
        ):
            patcher = patch.object(target, name, side_effect=lambda *_a, **_k: _Opened())
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(
            dayz_test_tool.secure_launcher, "load_verified_bundle", side_effect=self._bundle
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runtime = _Runtime({})
        self.runtime.runs = []

    def _bundle(self, *_args: object, **_kwargs: object) -> _Bundle:
        self.loads.append(threading.get_ident())
        if self.bundle_error is not None:
            raise self.bundle_error
        return _Bundle(_sealed(*self.policies))

    def _remove_junctions(self) -> None:
        for link in self.junctions:
            try:
                os.rmdir(link)
            except OSError:
                pass

    def own_run(self, mod: str = "@NexoTrain", dev_root: Path | None = None, **changes: object) -> dict:
        run = {
            "run_id": "run-1",
            "state": "RUNNING",
            "mod": mod,
            "owner_session": SESSION,
            "owner_lease_id": LEASE,
            "profiles": str((dev_root or self.dev_root) / "_server" / "profiles"),
            "processes": [{"role": "server", "pid": 1}],
            **changes,
        }
        self.runtime.runs = [run]
        return run

    async def call(self, mode: str, path: str, content: object = None, **kwargs: object) -> dict:
        return await server.execute_profile_file(
            self.runtime, mode=mode, path=path, content=content, config=None, **kwargs
        )

    async def refused(self, code: str, mode: str, path: str, content: object = None, **kwargs: object) -> None:
        before = self.disk()
        with self.assertRaises(ToolError) as raised:
            await self.call(mode, path, content, **kwargs)
        message = str(raised.exception)
        self.assertRegex(message, rf"^{code}(:|$)")
        self.assertNotIn(str(self.root), message)
        self.assertEqual(self.disk(), before, "a refused call touched the disk")

    def disk(self) -> dict[str, bytes | None]:
        """Every file and folder of the fake projects, with each file's bytes."""
        found: dict[str, bytes | None] = {}
        for folder, folders, files in os.walk(self.root):
            for name in folders:
                found[os.path.relpath(os.path.join(folder, name), self.root)] = None
            for name in files:
                full = os.path.join(folder, name)
                found[os.path.relpath(full, self.root)] = Path(full).read_bytes()
        return found


class BeforeTheRunTest(_ProfileCase):
    """The lease is held and it has no run."""

    async def test_write_lands_in_the_profile_the_next_run_will_have(self) -> None:
        result = await self.call("write", CONFIG, BODY, project="NexoTrain")

        self.assertEqual(
            result, {"ok": True, "mode": "write", "path": CONFIG, "bytes": len(BODY)}
        )
        written = self.profile / "NexoTrain" / "config.json"
        self.assertEqual(written.read_bytes(), BODY.encode("utf-8"))
        # The folder dayz_test_run reports for this project's server.
        self.assertEqual(
            [os.path.normcase(os.path.realpath(item)) for item in dayz_test_tool._artifact_paths(self.policies[0], "server")],
            [os.path.normcase(os.path.realpath(self.profile))],
        )
        self.assertEqual(
            sorted(name for name, data in self.disk().items() if data is not None),
            [os.path.relpath(written, self.root)],
        )

    async def test_read_returns_what_write_left_and_list_shows_it(self) -> None:
        await self.call("write", CONFIG, BODY, project="NexoTrain")
        await self.call("write", "NexoTrain/clt/run.json", "{}", project="NexoTrain")
        await self.call("write", "NexoTrain/f4/red_completa_f2.json", "[1]", project="NexoTrain")

        read = await self.call("read", CONFIG, project="NexoTrain")
        self.assertEqual(
            read, {"ok": True, "mode": "read", "path": CONFIG, "bytes": len(BODY), "content": BODY}
        )
        self.assertEqual(
            (await self.call("read", "NexoTrain/clt/run.json", project="NexoTrain"))["content"], "{}"
        )
        listed = await self.call("list", "NexoTrain/f4", project="NexoTrain")
        self.assertEqual(
            listed["files"], [{"path": "NexoTrain/f4/red_completa_f2.json", "bytes": 3}]
        )

    async def test_the_results_of_a_finished_run_are_read_the_same_way(self) -> None:
        results = self.profile / "NexoTrain" / "clt"
        results.mkdir(parents=True)
        (results / "r1.jsonl").write_bytes(b'{"fase":"clt"}\n')
        (self.profile / "NexoTrain" / "state.A.json").write_bytes(b'{"State":1}')

        read = await self.call("read", "NexoTrain/clt/r1.jsonl", project="NexoTrain")
        self.assertEqual(read["content"], '{"fase":"clt"}\n')
        state = await self.call("read", "NexoTrain/state.A.json", project="NexoTrain")
        self.assertEqual(state["content"], '{"State":1}')

    async def test_what_the_globs_do_not_allow_is_refused(self) -> None:
        for mode, path, content in (
            ("write", "NexoTrain/x.txt", "x"),
            ("write", "NexoTrain/run1/x.jsonl", "x"),
            ("write", "NexoTrain/state.A.json", "x"),
            ("write", "dayz_mcp.json", "{}"),
            ("read", "dayz_mcp.json", None),
            ("read", "NexoTrain/x.txt", None),
        ):
            with self.subTest(mode=mode, path=path):
                await self.refused("path_not_allowed", mode, path, content, project="NexoTrain")
        await self.refused("bad_args", "write", "NexoTrain/../config.json", "x", project="NexoTrain")

    async def test_without_the_lease_nothing_is_read_or_written(self) -> None:
        self.runtime._control.active_lease_token = None
        (self.profile / "NexoTrain").mkdir()
        (self.profile / "NexoTrain" / "config.json").write_bytes(b"{}")
        for mode, content in (("write", BODY), ("read", None)):
            with self.subTest(mode=mode):
                await self.refused("lease_required", mode, CONFIG, content, project="NexoTrain")
        await self.refused("lease_required", "list", "NexoTrain", project="NexoTrain")

    async def test_an_unknown_project_resolves_to_no_path(self) -> None:
        for project in ("Unknown", "nexotrain", "@NexoTrain", "..", "NexoTrain_dev", "null", " NexoTrain"):
            with self.subTest(project=project):
                await self.refused("bad_project", "write", CONFIG, BODY, project=project)
        await self.refused("bad_project", "read", CONFIG, project="Unknown")
        await self.refused("bad_project", "list", "NexoTrain", project="Unknown")

    async def test_without_project_it_is_still_no_active_run(self) -> None:
        await self.refused("no_active_run", "write", CONFIG, BODY)
        await self.refused("no_active_run", "write", CONFIG, BODY, project=None)
        await self.refused("no_active_run", "read", CONFIG)
        self.assertEqual(self.loads, [], "no policy is needed to say so")

    async def test_a_status_that_lists_no_runs_is_not_a_lease_without_one(self) -> None:
        # Only a list of runs says the lease has none. Without it the next
        # run's profile could be the one a server is using now.
        for status in ({}, {"error": "x"}, {"runs": None}, {"runs": "x"}, {"runs": {}}, None, []):
            with self.subTest(status=status):

                async def lifecycle_status(status: object = status) -> object:
                    return status

                self.runtime.lifecycle_status = lifecycle_status  # type: ignore[method-assign]
                await self.refused(
                    "(no_active_run|profile_unresolved)", "write", CONFIG, BODY, project="NexoTrain"
                )
                await self.refused("no_active_run", "write", CONFIG, BODY)

    async def test_the_live_profile_is_refused(self) -> None:
        for live in (True, None):
            with self.subTest(live=live):
                self.runtime = _Runtime({}, live=live)
                self.runtime.runs = []
                await self.refused("live_profile_refused", "write", CONFIG, BODY, project="NexoTrain")

    async def test_a_policy_that_cannot_be_read_resolves_to_no_path(self) -> None:
        self.bundle_error = RuntimeError(f"bundle of {self.root}")
        await self.refused("profile_unresolved", "write", CONFIG, BODY, project="NexoTrain")

    async def test_the_policy_is_read_off_the_event_loop(self) -> None:
        await self.call("write", CONFIG, BODY, project="NexoTrain")
        self.assertTrue(self.loads)
        self.assertNotIn(threading.get_ident(), self.loads)

    async def test_two_projects_do_not_share_the_folder(self) -> None:
        await self.call("write", CONFIG, "other", project="OtherMod")
        self.assertFalse((self.profile / "NexoTrain").exists())
        self.assertEqual(
            (self.other_root / "_server" / "profiles" / "NexoTrain" / "config.json").read_text(encoding="utf-8"),
            "other",
        )

    async def test_a_named_instance_has_its_own_profile(self) -> None:
        token = "gamma"
        leaf = server_cli.profile_leaf_name(token)
        self.assertNotEqual(leaf, "profiles")
        (self.dev_root / "_server" / leaf).mkdir()
        server_cli.bind_instance_context(token, replace=True)
        self.addCleanup(server_cli.reset_instance_context_for_tests)

        await self.call("write", CONFIG, BODY, project="NexoTrain")

        self.assertEqual(
            (self.dev_root / "_server" / leaf / "NexoTrain" / "config.json").read_bytes(), BODY.encode("utf-8")
        )
        self.assertFalse((self.profile / "NexoTrain").exists())

    async def test_a_profile_no_run_has_made_yet(self) -> None:
        # The daemon makes the leaf when it launches and needs its parent
        # (InstanceBindings.prepare): a write does the same before the run.
        os.rmdir(self.profile)
        await self.refused("file_not_found", "read", CONFIG, project="NexoTrain")
        before = self.disk()
        listed = await self.call("list", "NexoTrain", project="NexoTrain")
        self.assertEqual((listed["ok"], listed["files"]), (True, []))
        self.assertEqual(self.disk(), before, "a list made a folder")

        await self.call("write", CONFIG, BODY, project="NexoTrain")
        self.assertEqual((self.profile / "NexoTrain" / "config.json").read_bytes(), BODY.encode("utf-8"))

    async def test_a_dev_root_without_the_server_folder_makes_nothing(self) -> None:
        os.rmdir(self.profile)
        os.rmdir(self.dev_root / "_server")
        before = self.disk()
        with self.assertRaises(ToolError):
            await self.call("write", CONFIG, BODY, project="NexoTrain")
        self.assertEqual(self.disk(), before)

    async def test_a_junction_out_of_the_profile_is_refused(self) -> None:
        import _winapi

        outside = self.root / "outside"
        outside.mkdir()
        (outside / "config.json").write_bytes(b"secret")
        link = self.profile / "NexoTrain"
        _winapi.CreateJunction(str(outside), str(link))
        self.junctions.append(link)
        await self.refused("bad_args", "write", CONFIG, BODY, project="NexoTrain")
        await self.refused("bad_args", "read", CONFIG, project="NexoTrain")
        self.assertEqual((outside / "config.json").read_bytes(), b"secret")


class WithARunTest(_ProfileCase):
    """The lease owns a run: project only has to name it."""

    async def test_the_project_of_the_run_changes_nothing(self) -> None:
        self.own_run()
        plain = await self.call("write", CONFIG, BODY)
        named = await self.call("write", CONFIG, BODY, project="NexoTrain")
        self.assertEqual(named, plain)
        self.assertEqual(
            await self.call("read", CONFIG, project="NexoTrain"), await self.call("read", CONFIG)
        )
        self.assertEqual(
            await self.call("list", "NexoTrain", project="NexoTrain"), await self.call("list", "NexoTrain")
        )
        self.assertEqual((self.profile / "NexoTrain" / "config.json").read_bytes(), BODY.encode("utf-8"))

    async def test_another_project_is_bad_args(self) -> None:
        self.own_run()
        for project in ("OtherMod", "Unknown", "nexotrain", "@NexoTrain", "null"):
            with self.subTest(project=project):
                await self.refused("bad_args", "write", CONFIG, BODY, project=project)
                await self.refused("bad_args", "read", CONFIG, project=project)

    async def test_a_run_without_a_server_is_not_read_from_the_policy(self) -> None:
        # Today's answer for a run of the lease that never started a server.
        self.own_run(processes=[{"role": "client", "pid": 2}])
        await self.refused("profile_unresolved", "write", CONFIG, BODY)
        await self.refused("profile_unresolved", "write", CONFIG, BODY, project="NexoTrain")

    async def test_two_runs_are_still_refused(self) -> None:
        first = self.own_run()
        self.runtime.runs = [first, dict(first, run_id="run-2")]
        await self.refused("multiple_active_runs", "write", CONFIG, BODY)
        await self.refused("multiple_active_runs", "write", CONFIG, BODY, project="NexoTrain")


class NexoTrainAdapterTest(unittest.TestCase):
    def test_the_adapter_allows_the_inputs_and_the_results_and_nothing_else(self) -> None:
        document = json.loads(ADAPTER_FILE.read_text(encoding="utf-8"))
        self.assertEqual(mod_adapters.load_adapters()["nexotrain"], document)
        written = ["NexoTrain/config.json", "NexoTrain/*/run.json", "NexoTrain/f4/*.json"]
        self.assertEqual(
            document["profile_paths"],
            {
                "read": ["NexoTrain/*/*.jsonl", *written, "NexoTrain/state.*.json"],
                "write": written,
                "deny": [],
            },
        )

    def test_profile_paths(self) -> None:
        allowed = mod_adapters.profile_path_allowed
        for relative, access, expected in (
            ("NexoTrain/config.json", "write", True),
            ("NexoTrain/run1/run.json", "write", True),
            ("NexoTrain/f4/a.json", "write", True),
            ("NexoTrain/run1/x.jsonl", "write", False),
            ("NexoTrain/f3/a.json", "write", False),
            ("NexoTrain/state.A.json", "write", False),
            ("NexoTrain/sub/config.json", "write", False),
            ("NexoTrain/f4/sub/a.json", "write", False),
            ("config.json", "write", False),
            ("NexoTrain/config.json", "read", True),
            ("NexoTrain/state.B.json", "read", True),
            ("NexoTrain/run1/x.jsonl", "read", True),
            ("NexoTrain/settings.json", "read", False),
        ):
            with self.subTest(path=relative, access=access):
                self.assertIs(allowed(relative, access), expected)


class ProfileFileToolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        config = ServerConfig(
            mode="client", key="k", port=12345, client_platform="claude", log_sink=lambda _m: None
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            self.app, _built = build_app(config)
        self.seen: list[dict[str, object]] = []

        async def fake_execute(_runtime: object, **kwargs: object) -> dict[str, object]:
            self.seen.append(kwargs)
            return {"ok": True}

        patcher = patch.object(server, "execute_profile_file", side_effect=fake_execute)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tools = {tool.name: tool for tool in await self.app.list_tools()}

    async def test_project_is_an_optional_string_that_arrives_as_written(self) -> None:
        schema = self.tools["profile_file"].inputSchema
        self.assertEqual(set(schema["properties"]), {"mode", "path", "content", "project"})
        self.assertEqual(sorted(schema["required"]), ["mode", "path"])
        arguments = {"mode": "read", "path": CONFIG}
        await self.app.call_tool("profile_file", arguments)
        self.assertIsNone(self.seen[-1].get("project"))
        # FastMCP pre-parses a JSON-looking string unless the annotation is str.
        for project in ("NexoTrain", "null", "{}", "123"):
            with self.subTest(project=project):
                await self.app.call_tool("profile_file", {**arguments, "project": project})
                self.assertEqual(self.seen[-1]["project"], project)

    def test_the_description_says_what_project_does(self) -> None:
        description = " ".join((self.tools["profile_file"].description or "").split())
        for text in ("project", "next run", "kept between runs", "does not delete", "bad_project", "lease"):
            with self.subTest(text):
                self.assertIn(text, description)

    def test_the_code_names_no_mod(self) -> None:
        source = Path(server.__file__).read_text(encoding="utf-8")
        self.assertNotIn("NexoTrain", source)


if __name__ == "__main__":
    unittest.main()
