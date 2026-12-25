"""dayz_test_run renews the bundle once through the daemon, then reopens.

The drift token is the loader's; the renewal is the daemon's; the tool only
retries. All three outcomes are checked here, on the preflight path (same
``_verified_bundle`` the real run uses).
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from dayz_mcp import dayz_test_tool
from dayz_mcp.secure_launcher import load_verified_bundle as _real_loader  # noqa: F401
from tests.dayz_test_tool_helpers import (
    RUN_ID,
    _Bundle,
    _Opened,
    _policy,
    _Runtime,
    _sealed,
)

EXTERNAL_DRIFT = "invalid_native_launcher_bundle__external_drift"


class _RenewingRuntime(_Runtime):
    def __init__(self, answer: dict[str, object] | None = None, error=None) -> None:
        super().__init__()
        self.renew_calls = 0
        self.answer = answer or {}
        self.error = error

    async def renew_native_launcher(
        self, *, reason: str, dry_run: bool = False
    ) -> dict[str, object]:
        self.renew_calls += 1
        self.last_reason = reason
        self.last_dry_run = dry_run
        if self.error is not None:
            raise self.error
        return dict(self.answer)


RENEWED = {
    "status": "renewed",
    "drifted": ["DayZDiag_x64.exe"],
    "drifted_count": 1,
    "manifest_sha256_before": "AA" * 32,
    "manifest_sha256_after": "AB" * 32,
    "registry_sha256_before": "BB" * 32,
    "registry_sha256_after": "BC" * 32,
    "duration_s": 21.5,
}


class DayzTestRunRenewalTest(unittest.IsolatedAsyncioTestCase):
    def _patches(self, loader):
        return (
            patch.object(dayz_test_tool, "open_approved_launcher", side_effect=[_Opened(), _Opened()]),
            patch.object(dayz_test_tool.secure_launcher, "load_verified_bundle", side_effect=loader),
            # The fixture policy's dev_root is not on disk: the instance folder
            # check has its own tests (test_instance_config_missing_remedy).
            patch.object(dayz_test_tool, "_instance_folder_missing", return_value=None),
        )

    async def _run(self, runtime, loader):
        opened, loading, folders = self._patches(loader)
        with opened, loading, folders:
            return await dayz_test_tool.execute_dayz_test_run(
                runtime,
                project="ExampleMod",
                mode="server",
                preflight=True,
                extra_mods=["@DayZ_MCP"],
            )

    async def test_a_renewal_retries_the_open_once_and_reports_it(self) -> None:
        policy = _policy()
        loader = [
            ValueError(EXTERNAL_DRIFT),
            _Bundle(_sealed(policy)),
        ]
        runtime = _RenewingRuntime(RENEWED)
        result = await self._run(runtime, loader)
        self.assertEqual(runtime.renew_calls, 1)
        self.assertEqual(runtime.last_reason, "dayz_test_run external_drift")
        self.assertFalse(runtime.last_dry_run)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["launcher_renewal"]["status"], "renewed")
        self.assertEqual(result["launcher_renewal"]["drifted_count"], 1)
        self.assertEqual(result["launcher_renewal"]["manifest_sha256_after"], "AB" * 32)
        self.assertEqual(result["launcher_renewal"]["duration_s"], 21.5)

    async def test_an_already_fresh_renewal_also_reopens(self) -> None:
        policy = _policy()
        loader = [ValueError(EXTERNAL_DRIFT), _Bundle(_sealed(policy))]
        runtime = _RenewingRuntime({"status": "already_fresh", "drifted_count": 0})
        result = await self._run(runtime, loader)
        self.assertEqual(runtime.renew_calls, 1)
        self.assertEqual(result["launcher_renewal"]["status"], "already_fresh")

    async def test_a_second_drift_is_named_and_never_loops(self) -> None:
        loader = [ValueError(EXTERNAL_DRIFT), ValueError(EXTERNAL_DRIFT)]
        runtime = _RenewingRuntime(RENEWED)
        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            await self._run(runtime, loader)
        self.assertEqual(
            caught.exception.code, "launcher_renewal_incomplete_drift_persists"
        )
        self.assertEqual(runtime.renew_calls, 1)

    async def test_a_refusal_names_the_reason_without_paths(self) -> None:
        loader = [ValueError(EXTERNAL_DRIFT)]
        runtime = _RenewingRuntime(
            {"status": "refused", "reason": "signature_missing", "drifted": ["x.dll"]}
        )
        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            await self._run(runtime, loader)
        self.assertEqual(
            caught.exception.code, "launcher_renewal_refused_signature_missing"
        )
        self.assertNotIn("\\", str(caught.exception))
        self.assertNotIn("/", str(caught.exception))
        self.assertEqual(runtime.renew_calls, 1)

    async def test_no_endpoint_names_the_next_step_instead_of_the_bare_drift(self) -> None:
        loader = [ValueError(EXTERNAL_DRIFT)]

        class _Plain(_Runtime):
            pass

        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            await self._run(_Plain(), loader)
        self.assertEqual(
            caught.exception.code, "launcher_renewal_refused_endpoint_unavailable"
        )

    async def test_a_transport_error_is_reported_as_its_code(self) -> None:
        loader = [ValueError(EXTERNAL_DRIFT)]

        class _Error(RuntimeError):
            code = "daemon_unavailable"

        runtime = _RenewingRuntime(error=_Error("no daemon"))
        with self.assertRaises(dayz_test_tool.DayzTestToolError) as caught:
            await self._run(runtime, loader)
        self.assertEqual(
            caught.exception.code, "launcher_renewal_refused_daemon_unavailable"
        )

    async def test_a_clean_open_never_renews(self) -> None:
        policy = _policy()
        loader = [_Bundle(_sealed(policy))]
        runtime = _RenewingRuntime(RENEWED)
        opened, loading, folders = self._patches(loader)
        with opened, loading, folders:
            result = await dayz_test_tool.execute_dayz_test_run(
                runtime,
                project="ExampleMod",
                mode="server",
                preflight=True,
                extra_mods=["@DayZ_MCP"],
            )
        self.assertEqual(runtime.renew_calls, 0)
        self.assertNotIn("launcher_renewal", result)
        self.assertEqual(result["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
