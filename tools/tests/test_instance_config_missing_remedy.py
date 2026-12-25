"""dayz_test_run names the profile folder that is missing, and preflight too.

A default instance needs dev_root\\_server\\profiles and
dev_root\\_client\\profiles (docs/INSTALL.md). When one was missing the launch
answered failed, instance_config_missing, remediation null, while
dayz_test_run(preflight=True) for the same call answered succeeded. The
failure now names the missing folder and the command that creates it, and
the preflight checks the same folders for every role the call would start
and answers the same code and text. It creates nothing. A named instance
creates its own leaf during the launch, so its missing leaf is not a
failure; its missing role root is.
"""
from __future__ import annotations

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
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _Runtime,
    _sealed,
    _terminal,
    no_server_boot_wait,
)

MKDIR = re.compile(r'mkdir\s+"([^"]+)"')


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
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.policy = _policy(self.root)
        self.bundle = _Bundle(_sealed(self.policy))
        self.launch = AsyncMock()
        for owner, name, value in (
            (dayz_test_tool, "open_approved_launcher", Mock(return_value=_Opened())),
            (
                dayz_test_tool.secure_launcher,
                "load_verified_bundle",
                Mock(return_value=self.bundle),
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

    def _role_roots(self) -> None:
        (self.root / "_server").mkdir(exist_ok=True)
        (self.root / "_client").mkdir(exist_ok=True)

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
        self.assertIn(f'mkdir "{missing}"', remediation)
        self.assertNotIn("dayz-mcp setup", remediation)
        self.assertNotIn("--instance", remediation)
        self.assertFalse(missing.exists(), "preflight created the folder")
        self.launch.assert_not_awaited()

    async def test_preflight_refuses_a_missing_role_root(self) -> None:
        missing = self.root / "_server"

        result = await self.run_tool("server", preflight=True)

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(missing), remediation)
        self.assertIn(f'mkdir "{missing}"', remediation)
        self.assertNotIn("dayz-mcp setup", remediation)
        self.assertFalse(missing.exists())
        self.launch.assert_not_awaited()

    async def test_preflight_checks_the_role_root_of_every_started_role(self) -> None:
        (self.root / "_server").mkdir()
        (self.root / "_server" / "profiles").mkdir()
        missing = self.root / "_client"

        result = await self.run_tool("all", preflight=True)

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(missing), remediation)
        self.assertIn(f'mkdir "{missing}"', remediation)
        self.assertNotIn("dayz-mcp setup", remediation)
        self.assertFalse(missing.exists())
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
        self.assertIn(f'mkdir "{self.root / "_server"}"', remediation)
        self.assertNotIn("dayz-mcp setup", remediation)
        self.assertNotIn("--instance", remediation)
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
        self.assertIn(f'mkdir "{missing}"', remediation)
        self.assertNotIn("dayz-mcp setup", remediation)
        self.assertEqual(remediation, preflight["remediation"])

    async def test_a_named_launch_failure_names_the_missing_folder(self) -> None:
        bind_instance_context("130", replace=True)

        result = await self.launch_failing("instance_config_missing")

        self.assertEqual(result["error_code"], "instance_config_missing")
        remediation = str(result["remediation"])
        self.assertIn(str(self.root / "_server"), remediation)
        self.assertIn(f'mkdir "{self.root / "_server"}"', remediation)
        self.assertNotIn("dayz-mcp setup", remediation)
        self.assertNotIn("--instance", remediation)

    async def test_the_remediation_command_creates_the_missing_folder(self) -> None:
        # The command the agent is told to run has to work as printed:
        # dayz-mcp setup exits early without writing once the policy exists.
        (self.root / "_server").mkdir()
        missing = self.root / "_server" / "profiles"

        result = await self.run_tool("server", preflight=True)

        remediation = str(result["remediation"])
        match = MKDIR.search(remediation)
        if match is None:
            self.fail(f"no mkdir command in {remediation!r}")
        self.assertFalse(missing.exists())
        subprocess.run(match.group(0), shell=True, check=True)
        self.assertTrue(missing.is_dir(), f"command did not create {missing}")

    async def test_another_cause_stays_without_a_remediation(self) -> None:
        self._role_roots()
        (self.root / "_server" / "profiles").mkdir()

        result = await self.launch_failing("instance_config_missing")

        self.assertEqual(result["error_code"], "instance_config_missing")
        self.assertIsNone(result["remediation"])


if __name__ == "__main__":
    unittest.main()
