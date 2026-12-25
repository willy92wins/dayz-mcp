"""dayz_test_run names the profile folder that is missing, and preflight too.

A default instance needs dev_root\\_server\\profiles and
dev_root\\_client\\profiles (docs/INSTALL.md). When one was missing the launch
answered failed, instance_config_missing, remediation null, while
dayz_test_run(preflight=True) for the same call answered succeeded. The
failure now names the missing folder and says to create it (an empty folder
is enough): the default instance always names the leaf under the role root,
also when the root itself is missing, and a missing server root also says the
server needs its serverDZ.cfg there. The preflight checks the same folders
for every role the call would start and answers the same code and text. It
creates nothing. A named instance creates its own leaf during the launch, so
its missing leaf is not a failure; its missing role root is.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from pathlib import PureWindowsPath
from unittest.mock import AsyncMock, Mock, patch

import mcp_capture
from dayz_mcp import dayz_test_request, dayz_test_tool, server_cli, steam_preflight
from dayz_mcp.server_cli import (
    bind_instance_context,
    reset_instance_context_for_tests,
)
from tests import authority_owner_helpers
from tests._tiers import slow_test
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _sealed,
    _terminal,
    no_server_boot_wait,
)

_FOLDER_TEXT = re.compile(r"The profile folder (.+) is missing\.")


def _named_folder(remediation: str) -> str:
    match = _FOLDER_TEXT.search(remediation)
    if match is None:
        raise AssertionError(f"the text names no profile folder: {remediation}")
    return match.group(1)


def _policy(root: Path) -> dayz_test_request.RequestProjectPolicy:
    return dayz_test_request.RequestProjectPolicy(
        mod="ExampleMod",
        dev_root=str(root),
        default_source=str(root / "ExampleMod"),
        default_base_mods=(),
        mission_roots=(str(root / "_server" / "mpmissions"),),
        mod_roots=(str(root),),
    )


class _InstanceConfigMissingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        no_server_boot_wait(self)
        reset_instance_context_for_tests()
        self.addCleanup(reset_instance_context_for_tests)
        self._fresh_root()
        self.launch = AsyncMock()
        for owner, name, value in (
            (dayz_test_tool, "open_approved_launcher", Mock(return_value=_Opened())),
            (
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                # Reads the current bundle: a subtest gives every case its root.
                Mock(side_effect=lambda *_args, **_kwargs: self.bundle),
            ),
            (
                dayz_test_tool.secure_launcher,
                "execute_secure_launcher_request",
                self.launch,
            ),
            (
                dayz_test_tool,
                "evaluate_prerun_desktop",
                Mock(
                    return_value=mcp_capture.PrerunDesktopResult(
                        None, "unlocked", 80.0, 0.9, 0.01, ""
                    )
                ),
            ),
            (
                dayz_test_tool,
                "evaluate_display_idle",
                Mock(return_value=mcp_capture.DisplayIdle(1.0, 0, None)),
            ),
            (
                dayz_test_tool,
                "evaluate_steam_session",
                Mock(
                    return_value=steam_preflight.SteamSessionResult(
                        None, 1, (1,), "ok"
                    )
                ),
            ),
            (server_cli, "shared_root", Mock(return_value=PureWindowsPath(r"C:\t"))),
        ):
            patcher = patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fresh_root(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.policy = _policy(self.root)
        self.bundle = _Bundle(_sealed(self.policy))

    def _role_roots(self) -> None:
        (self.root / "_server").mkdir(exist_ok=True)
        (self.root / "_client").mkdir(exist_ok=True)

    def _folder_link(self, link: Path, target: Path) -> None:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(str(target), str(link), target_is_directory=True)
        self.addCleanup(self._remove_link, link)

    def _remove_link(self, link: Path) -> None:
        try:
            if os.name == "nt":
                os.rmdir(link)
            else:
                os.unlink(link)
        except OSError:
            pass

    def _broken_folder_link(self, link: Path) -> None:
        """A junction (Windows) or symlink (POSIX) at ``link`` whose target is gone."""
        target = self.root / "_gone_target"
        target.mkdir()
        self._folder_link(link, target)
        target.rmdir()

    async def run_tool(
        self,
        mode: str = "server",
        *,
        preflight: bool = True,
        runtime: _Runtime | None = None,
        no_bridge: bool = False,
    ) -> dict[str, object]:
        return await dayz_test_tool.execute_dayz_test_run(
            runtime or _Runtime(),
            project="ExampleMod",
            mode=mode,
            extra_mods=[] if no_bridge else ["@DayZ_MCP"],
            preflight=preflight,
            no_bridge=no_bridge,
        )

    async def launch_failing(self, error_code: str) -> dict[str, object]:
        # The shape of a start the daemon refused: the worker ends as
        # worker_failed with its run, and the daemon's last_start_error names
        # the cause (see test_worker_failed_carries_lifecycle_start_error).
        runtime = _Runtime(
            lifecycle={
                "runs": [{"run_id": RUN_ID, "state": "EXITED", "processes": []}],
                "last_start_error": error_code,
            }
        )

        async def launch(_raw: bytes, **kwargs: object) -> int:
            await kwargs["execution_started_cb"]()
            kwargs["output_sink"](
                "stdout",
                _terminal(
                    {
                        "cleanup_degraded": True,
                        "error_code": "worker_failed",
                        "exit_code": 2,
                        "ok": False,
                        "run_id": RUN_ID,
                    }
                ),
            )
            return 2

        self.launch.side_effect = launch
        return await self.run_tool("server", preflight=False, runtime=runtime)

    async def test_preflight_refuses_a_missing_default_server_leaf(self) -> None:
        (self.root / "_server").mkdir()
        missing = self.root / "_server" / "profiles"

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(
            (result["status"], result["error_code"]),
            ("failed", "instance_config_missing"),
        )
        self.assertEqual(result["phase"], "validating")
        remediation = str(result["remediation"])
        self.assertIn(str(missing), remediation)
        self.assertIn("Create it (an empty folder is enough)", remediation)
        self.assertNotIn("setup", remediation)
        self.assertNotIn("--instance", remediation)
        self.assertNotIn("serverDZ.cfg", remediation)
        self.assertFalse(missing.exists(), "preflight created the folder")
        self.launch.assert_not_awaited()

    async def test_preflight_refuses_a_missing_role_root(self) -> None:
        # The default instance always names the leaf: creating it creates the
        # missing root too, so one step is enough.
        leaf_missing = self.root / "_server" / "profiles"

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(leaf_missing), remediation)
        self.assertNotIn("setup", remediation)
        self.assertEqual(_named_folder(remediation), str(leaf_missing))
        # The server root is also missing, so is its serverDZ.cfg.
        self.assertIn(
            f"The server also needs its serverDZ.cfg in {self.root / '_server'}.",
            remediation,
        )
        self.assertFalse((self.root / "_server").exists())
        self.launch.assert_not_awaited()

    async def test_preflight_checks_the_role_root_of_every_started_role(self) -> None:
        (self.root / "_server").mkdir()
        (self.root / "_server" / "profiles").mkdir()
        missing = self.root / "_client" / "profiles"

        result = await self.run_tool("all", preflight=True)

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(missing), remediation)
        self.assertNotIn("setup", remediation)
        self.assertNotIn("serverDZ.cfg", remediation)
        self.assertFalse((self.root / "_client").exists())
        self.launch.assert_not_awaited()

    async def test_preflight_skips_the_folder_check_of_a_no_bridge_run(self) -> None:
        # no_bridge skips instance preparation, so the launch cannot answer
        # instance_config_missing: DayZ creates its profiles folder itself.
        (self.root / "_server").mkdir()
        (self.root / "_server" / "serverDZ.cfg").write_text("", encoding="utf-8")
        missing = self.root / "_server" / "profiles"

        result = await self.run_tool("server", preflight=True, no_bridge=True)

        self.assertEqual(result["status"], "succeeded", result.get("remediation"))
        self.assertIsNone(result["remediation"])
        self.assertTrue(result.get("no_bridge"))
        self.assertFalse(missing.exists(), "preflight created the folder")
        self.launch.assert_not_awaited()

    async def test_preflight_passes_when_every_folder_is_there(self) -> None:
        self._role_roots()
        (self.root / "_server" / "profiles").mkdir()

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(result["status"], "succeeded")
        self.assertIsNone(result["remediation"])

    async def test_preflight_accepts_a_named_instances_missing_leaf(self) -> None:
        self._role_roots()
        bind_instance_context("130", replace=True)

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(result["status"], "succeeded")
        self.assertFalse((self.root / "_server" / "profiles-130").exists())
        self.launch.assert_not_awaited()

    async def test_preflight_refuses_a_named_instances_missing_role_root(self) -> None:
        bind_instance_context("130", replace=True)

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(self.root / "_server"), remediation)
        self.assertNotIn("setup", remediation)
        self.assertNotIn("--instance", remediation)
        self.assertEqual(
            _named_folder(remediation), str(self.root / "_server")
        )
        self.assertIn(
            f"The server also needs its serverDZ.cfg in {self.root / '_server'}.",
            remediation,
        )
        self.launch.assert_not_awaited()

    async def test_a_launch_failure_names_the_folder_and_the_same_text(self) -> None:
        (self.root / "_server").mkdir()
        missing = self.root / "_server" / "profiles"

        preflight = await self.run_tool("server", preflight=True)
        self.launch.reset_mock()
        launched = await self.launch_failing("instance_config_missing")

        self.assertEqual(
            (launched["status"], launched["error_code"]),
            ("failed", "instance_config_missing"),
        )
        remediation = str(launched["remediation"])
        self.assertIn(str(missing), remediation)
        self.assertNotIn("setup", remediation)
        self.assertEqual(remediation, preflight["remediation"])

    async def test_a_named_launch_failure_names_the_role_root(self) -> None:
        bind_instance_context("130", replace=True)

        result = await self.launch_failing("instance_config_missing")

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(self.root / "_server"), remediation)
        self.assertNotIn("setup", remediation)
        self.assertEqual(
            _named_folder(remediation), str(self.root / "_server")
        )

    async def test_another_cause_stays_without_a_remediation(self) -> None:
        self._role_roots()
        (self.root / "_server" / "profiles").mkdir()

        result = await self.launch_failing("instance_config_missing")

        self.assertEqual(result["error_code"], "instance_config_missing")
        self.assertIsNone(result["remediation"])

    def _text_folder(self, result: dict[str, object]) -> Path:
        remediation = str(result["remediation"])
        self.assertNotIn("setup", remediation)
        self.assertNotIn("--instance", remediation)
        return Path(_named_folder(remediation))

    async def _follow_the_text_until_the_same_preflight_passes(
        self, mode: str
    ) -> list[str]:
        """Create the folder the text names, and nothing else, then repeat
        the same preflight call."""
        made: list[str] = []
        for _ in range(4):
            result = await self.run_tool(mode, preflight=True)
            if result["status"] == "succeeded":
                self.assertIsNone(result["error_code"])
                return made
            self.assertEqual(result["error_code"], "instance_config_missing")
            folder = self._text_folder(result)
            self.assertFalse(folder.exists())
            folder.mkdir(parents=True)
            made.append(str(folder))
        self.fail("the same preflight call did not pass after the named folder")

    async def test_doing_what_the_text_says_makes_the_same_preflight_pass(
        self,
    ) -> None:
        cases = (
            ("a_missing_leaf", "server", None, (("_server",),), (("_server", "profiles"),)),
            ("a_missing_server_root", "server", None, (), (("_server", "profiles"),)),
            (
                "both_roles_missing",
                "all",
                None,
                (),
                (("_server", "profiles"), ("_client", "profiles")),
            ),
            (
                "a_named_instances_missing_root",
                "server",
                "130",
                (),
                (("_server",),),
            ),
        )
        for label, mode, token, pre_made, expected in cases:
            with self.subTest(label):
                self._fresh_root()
                reset_instance_context_for_tests()
                if token is not None:
                    bind_instance_context(token, replace=True)
                for parts in pre_made:
                    self.root.joinpath(*parts).mkdir(parents=True)
                made = await self._follow_the_text_until_the_same_preflight_passes(
                    mode
                )
                self.assertEqual(
                    made, [str(self.root.joinpath(*parts)) for parts in expected]
                )

    async def test_preflight_refuses_a_file_at_the_profile_folder(self) -> None:
        (self.root / "_server").mkdir()
        folder = self.root / "_server" / "profiles"
        folder.write_text("not a folder", encoding="utf-8")

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(
            (result["status"], result["error_code"]),
            ("failed", "instance_config_missing"),
        )
        remediation = str(result["remediation"])
        self.assertIn(str(folder), remediation)
        self.assertIn("file", remediation)
        self.assertIn("Move it away", remediation)
        self.assertIn("create the folder", remediation)
        self.assertNotIn("is missing", remediation)
        self.assertTrue(folder.is_file())
        self.launch.assert_not_awaited()

    async def test_a_launch_failure_names_the_file_with_the_same_text(self) -> None:
        (self.root / "_server").mkdir()
        folder = self.root / "_server" / "profiles"
        folder.write_text("not a folder", encoding="utf-8")

        preflight = await self.run_tool("server", preflight=True)
        self.launch.reset_mock()
        launched = await self.launch_failing("instance_config_missing")

        self.assertEqual(launched["remediation"], preflight["remediation"])
        self.assertIn(str(folder), str(launched["remediation"]))

    async def test_preflight_refuses_a_profile_folder_that_cannot_be_read(
        self,
    ) -> None:
        folder = self.root / "_server" / "profiles"
        folder.mkdir(parents=True)
        real_scandir = os.scandir

        def deny(path: object) -> object:
            if Path(str(path)) == folder:
                error = PermissionError(13, "Access is denied")
                error.winerror = 5
                raise error
            return real_scandir(path)  # type: ignore[arg-type]

        with patch.object(dayz_test_tool.os, "scandir", deny):
            result = await self.run_tool("server", preflight=True)

        self.assertEqual(
            (result["status"], result["error_code"]),
            ("failed", "instance_config_missing"),
        )
        remediation = str(result["remediation"])
        self.assertIn(str(folder), remediation)
        self.assertIn("cannot be read", remediation)
        self.assertIn("WinError 5", remediation)
        self.assertIn("Access is denied", remediation)
        self.assertNotIn("is missing", remediation)
        self.launch.assert_not_awaited()

    async def test_preflight_refuses_a_broken_link_at_the_profile_folder(self) -> None:
        (self.root / "_server").mkdir()
        folder = self.root / "_server" / "profiles"
        self._broken_folder_link(folder)
        self.assertFalse(folder.exists())

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(
            (result["status"], result["error_code"]),
            ("failed", "instance_config_missing"),
        )
        remediation = str(result["remediation"])
        self.assertIn(str(folder), remediation)
        self.assertIn("file", remediation)
        self.assertIn("broken link", remediation)
        self.assertIn("Move it away", remediation)
        self.assertIn("create the folder", remediation)
        self.assertNotIn("is missing", remediation)
        self.launch.assert_not_awaited()

    async def test_preflight_refuses_a_profile_folder_under_a_file(self) -> None:
        server_root = self.root / "_server"
        server_root.write_text("not a folder", encoding="utf-8")

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(
            (result["status"], result["error_code"]),
            ("failed", "instance_config_missing"),
        )
        remediation = str(result["remediation"])
        self.assertIn(str(server_root), remediation)
        self.assertNotIn(str(server_root / "profiles"), remediation)
        self.assertIn("file", remediation)
        self.assertIn("Move it away", remediation)
        self.assertIn("create the folder", remediation)
        self.assertNotIn("is missing", remediation)
        self.assertTrue(server_root.is_file())
        self.launch.assert_not_awaited()

    def test_a_bad_first_folder_still_advises_when_it_becomes_ok_later(self) -> None:
        # Two bad folders: the old second read of the first folder could see
        # it ok and answer None, dropping the advice for the folder after it.
        policy = _policy(self.root)
        self._role_roots()
        server_leaf = self.root / "_server" / "profiles"
        real_state = dayz_test_tool._profile_folder_state
        reads: list[str] = []

        def state(folder: str) -> tuple[str, str]:
            reads.append(folder)
            if folder == str(server_leaf) and reads.count(folder) > 1:
                return "ok", ""
            return real_state(folder)

        with patch.object(dayz_test_tool, "_profile_folder_state", state):
            text = dayz_test_tool._instance_config_missing_remediation(policy, "all")

        self.assertIsNotNone(text)
        self.assertIn(str(server_leaf), str(text))
        self.assertIn("is missing", str(text))
        self.assertEqual(reads.count(str(server_leaf)), 1)

    async def test_preflight_accepts_a_link_to_an_existing_folder(self) -> None:
        self._role_roots()
        target = self.root / "_linked_profiles"
        target.mkdir()
        self._folder_link(self.root / "_server" / "profiles", target)

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(result["status"], "succeeded")
        self.assertIsNone(result["remediation"])
        self.launch.assert_not_awaited()


class ProfileFolderStateTest(unittest.TestCase):
    """A folder that exists but cannot be looked at is unreadable, not missing."""

    def setUp(self) -> None:
        reset_instance_context_for_tests()
        self.addCleanup(reset_instance_context_for_tests)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_a_stat_that_denies_access_is_unreadable(self) -> None:
        folder = self.root / "_server" / "profiles"
        folder.mkdir(parents=True)
        real_stat = os.stat

        def deny(path: object, *args: object, **kwargs: object) -> object:
            if Path(str(path)) == folder:
                raise PermissionError(13, "Access is denied", str(path))
            return real_stat(path, *args, **kwargs)

        with patch.object(dayz_test_tool.os, "stat", deny):
            state, detail = dayz_test_tool._profile_folder_state(str(folder))

        self.assertEqual(state, "unreadable")
        self.assertIn("Access is denied", detail)

    def test_the_remediation_of_a_stat_that_denies_access_is_unreadable(self) -> None:
        policy = _policy(self.root)
        folder = self.root / "_server" / "profiles"
        folder.mkdir(parents=True)
        real_stat = os.stat

        def deny(path: object, *args: object, **kwargs: object) -> object:
            if Path(str(path)) == folder:
                raise PermissionError(13, "Access is denied", str(path))
            return real_stat(path, *args, **kwargs)

        with patch.object(dayz_test_tool.os, "stat", deny):
            text = dayz_test_tool._instance_config_missing_remediation(
                policy, "server"
            )

        self.assertIsNotNone(text)
        self.assertIn("cannot be read", str(text))
        self.assertIn(str(folder), str(text))
        self.assertIn("Access is denied", str(text))

    def test_a_folder_under_a_parent_that_cannot_be_listed_is_unreadable(
        self,
    ) -> None:
        server_root = self.root / "_server"
        server_root.mkdir()
        folder = server_root / "profiles"
        real_scandir = os.scandir

        def deny(path: object) -> object:
            if Path(str(path)) == server_root:
                raise PermissionError(13, "Access is denied", str(path))
            return real_scandir(path)  # type: ignore[arg-type]

        with patch.object(dayz_test_tool.os, "scandir", deny):
            state, detail = dayz_test_tool._profile_folder_state(str(folder))

        self.assertEqual(state, "unreadable")
        self.assertIn(str(server_root), detail)

    @unittest.skipUnless(os.name == "nt", "real Windows permission list")
    @slow_test
    def test_a_real_denied_parent_folder_is_unreadable(self) -> None:
        server_root = self.root / "_server"
        authority_owner_helpers.create_directory_with_sddl(
            server_root, "D:P(A;;FA;;;SY)"
        )
        self.addCleanup(
            subprocess.run,
            ["icacls", str(server_root), "/reset"],
            capture_output=True,
        )
        try:
            with os.scandir(server_root):
                pass
        except PermissionError:
            pass
        else:
            self.skipTest("this account can still list the restricted folder")
        folder = server_root / "profiles"
        policy = _policy(self.root)

        state, detail = dayz_test_tool._profile_folder_state(str(folder))
        text = dayz_test_tool._instance_config_missing_remediation(policy, "server")

        self.assertEqual(state, "unreadable")
        self.assertIn(str(server_root), detail)
        self.assertIsNotNone(text)
        self.assertIn("cannot be read", str(text))
        self.assertIn(str(server_root), str(text))
        self.assertIn(str(folder), str(text))


if __name__ == "__main__":
    unittest.main()
