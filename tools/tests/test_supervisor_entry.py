"""The supervised entry point must not import the MCP server, and must validate alike.

``python -m dayz_mcp --client --supervised ...`` is the shape every supervisor
process is registered with. Importing ``dayz_mcp.server`` there costs ~93 MB of
private memory per process and serves nothing: the supervisor only needs
``server_cli``, ``instance_context``, ``tool_pack``, ``session_handoff`` and
``mcp_supervisor``. These tests pin that closure in a fresh subprocess and pin
the argument validation against ``server.parse_args`` itself.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tests._tiers import slow_test

TOOLS_DIR = Path(__file__).resolve().parent.parent
_HEAVY_MODULES = ("dayz_mcp.server", "mcp", "pydantic", "anyio")
_SELECTOR_ENV = (
    "DAYZ_MCP_INSTANCE",
    "DAYZ_MCP_PORT",
    "DAYZ_MCP_GAME_PATH",
    "DAYZ_MCP_TOOL_PACK",
)

# Runs one supervised entry in a clean process and reports what it loaded.
#   main  : supervisor_entry.main() with a stub Supervisor
#   runpy : the package run as `python -m dayz_mcp`
#   lease : main, then the lease_result_ttl helpers the supervisor calls
_PROBE = textwrap.dedent(
    """
    import json
    import os
    import runpy
    import sys
    import tempfile
    from unittest.mock import patch

    from dayz_mcp import supervisor_entry

    mode = sys.argv[1]
    keydir = tempfile.mkdtemp(prefix="dayz-mcp-key-")
    keyfile = os.path.join(keydir, "test.key")
    with open(keyfile, "wb") as handle:
        handle.write(b"k" * 32)

    sys.argv = ["dayz_mcp", "--keyfile", keyfile, "--client", "--supervised",
                "--idle-timeout", "1800"]

    class _Stub:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def run(self, stream):
            return 0

    rc = None
    with patch.object(supervisor_entry, "Supervisor", _Stub):
        if mode == "runpy":
            try:
                runpy.run_module("dayz_mcp", run_name="__main__")
            except SystemExit as exit:
                rc = exit.code
        else:
            rc = supervisor_entry.main(sys.argv[1:])

    if mode == "lease":
        from dayz_mcp import lease_result_ttl

        lease_result_ttl.classify_status(
            {
                "self": {"state": "active", "lease_id": "L"},
                "owner": {"state": "active", "lease_id": "L", "expires_in_s": 42},
            },
            "L",
        )
        lease_result_ttl.parse_tool_status(
            {"result": {"structuredContent": {"self": {"state": "none"}}}}
        )
        lease_result_ttl.visible_text({"lease_ttl_s": 1.0})
        lease_result_ttl.render_supervisor_result(
            {"status": "recycled"}, None, is_error=False
        )

    print("PROBE:" + json.dumps({"rc": rc, "modules": sorted(sys.modules)}))
    """
)


class FreshProcessImportTest(unittest.TestCase):
    def _probe(self, mode: str) -> dict:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _SELECTOR_ENV
        }
        completed = subprocess.run(
            [sys.executable, "-B", "-c", _PROBE, mode],
            cwd=str(TOOLS_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"probe failed:\n{completed.stdout}\n{completed.stderr}",
        )
        line = next(
            item
            for item in completed.stdout.splitlines()
            if item.startswith("PROBE:")
        )
        return json.loads(line[len("PROBE:") :])

    def _assert_light(self, modules: list[str]) -> None:
        self.assertIn("dayz_mcp.supervisor_entry", modules)
        heavy = sorted(name for name in _HEAVY_MODULES if name in modules)
        self.assertEqual(heavy, [], "the supervised entry imported the heavy closure")

    @slow_test
    def test_the_supervised_entry_never_imports_the_server(self) -> None:
        report = self._probe("main")
        self.assertEqual(report["rc"], 0)
        self._assert_light(report["modules"])

    @slow_test
    def test_the_package_run_as_main_never_imports_the_server(self) -> None:
        report = self._probe("runpy")
        self.assertEqual(report["rc"], 0)
        self._assert_light(report["modules"])

    @slow_test
    def test_the_lease_helpers_do_not_drag_mcp_into_the_supervisor(self) -> None:
        # server_reload synthesizes its answer through these helpers after a
        # worker died; a worker's death must not load mcp into this process.
        report = self._probe("lease")
        self._assert_light(report["modules"])


def _capture_exit(callable_, argv: list[str]) -> tuple[object, str]:
    stderr = io.StringIO()
    with redirect_stderr(stderr):
        try:
            callable_(argv)
        except SystemExit as exit:
            return exit.code, stderr.getvalue()
    raise AssertionError("expected SystemExit")


class ValidationParityTest(unittest.TestCase):
    """Every refusal is the one server.parse_args gives, message and code."""

    def setUp(self) -> None:
        from dayz_mcp import server, supervisor_entry

        self.server = server
        self.supervisor_entry = supervisor_entry

    def _clean_environment(self):
        saved = {key: os.environ.pop(key) for key in _SELECTOR_ENV if key in os.environ}
        self.addCleanup(lambda: self._restore(saved))
        return saved

    @staticmethod
    def _restore(saved: dict[str, str]) -> None:
        for key in _SELECTOR_ENV:
            os.environ.pop(key, None)
        os.environ.update(saved)

    def _assert_parity(self, argv: list[str], environment: dict[str, str] | None = None) -> str:
        self._clean_environment()
        os.environ.update(environment or {})
        expected_code, expected_stderr = _capture_exit(self.server.parse_args, argv)
        actual_code, actual_stderr = _capture_exit(
            self.supervisor_entry.validate_server_argv, argv
        )
        self.assertEqual(actual_code, expected_code)
        self.assertEqual(actual_stderr, expected_stderr)
        self.assertNotEqual(actual_code, 0)
        self.assertIn("error:", actual_stderr)
        return actual_stderr

    def test_an_invalid_instance_token_is_refused_the_same_way(self) -> None:
        stderr = self._assert_parity(
            ["--keyfile", "k", "--client", "--supervised", "--instance", "NOPE"]
        )
        self.assertIn("invalid_instance_token", stderr)

    def test_a_glued_instance_selector_is_refused_the_same_way(self) -> None:
        stderr = self._assert_parity(
            ["--keyfile", "k", "--client", "--supervised", "--instance=130"]
        )
        self.assertIn("glued_instance_flag", stderr)

    def test_an_unknown_tool_pack_in_the_environment_is_refused_the_same_way(self) -> None:
        stderr = self._assert_parity(
            ["--keyfile", "k", "--client", "--supervised"],
            {"DAYZ_MCP_TOOL_PACK": "bogus"},
        )
        self.assertIn("invalid tool_pack", stderr)

    def test_a_conflicting_environment_is_refused_the_same_way(self) -> None:
        stderr = self._assert_parity(
            ["--keyfile", "k", "--client", "--supervised", "--instance", "130"],
            {"DAYZ_MCP_INSTANCE": "other"},
        )
        self.assertIn("instance_environment_conflict", stderr)

    def test_a_missing_keyfile_is_refused_the_same_way(self) -> None:
        self._assert_parity(["--client", "--supervised"])


class RoutingTest(unittest.TestCase):
    def setUp(self) -> None:
        from dayz_mcp import supervisor_entry

        self.supervisor_entry = supervisor_entry

    def test_argv_without_supervised_is_left_to_the_server(self) -> None:
        # No validation happens here: the heavy entry owns the refusal, as today.
        self.assertIsNone(self.supervisor_entry.main(["--client", "--bogus"]))
        self.assertIsNone(self.supervisor_entry.main(["--keyfile", "k", "--client"]))

    def test_a_namespace_without_supervised_is_left_to_the_server(self) -> None:
        # Defensive: `--supervised` in argv but not in the parsed namespace.
        parsed = SimpleNamespace(
            namespace=SimpleNamespace(supervised=False, mode="client", idle_timeout=10.0)
        )
        with patch.object(
            self.supervisor_entry, "validate_server_argv", return_value=parsed
        ), patch.object(self.supervisor_entry, "run_supervisor") as supervise:
            self.assertIsNone(self.supervisor_entry.main(["--supervised"]))
        supervise.assert_not_called()

    def test_task_label_swallowing_supervised_is_refused_like_the_server(self) -> None:
        # `--task-label --supervised` never reaches a namespace: argparse
        # refuses the option value. Measured, not assumed (server_cli.py:659).
        argv = ["--keyfile", "k", "--client", "--task-label", "--supervised"]
        from dayz_mcp import server

        expected = _capture_exit(server.parse_args, argv)
        actual = _capture_exit(self.supervisor_entry.main, argv)
        self.assertEqual(actual, expected)


class _StubSupervisor:
    calls: list[dict] = []

    def __init__(self, **kwargs) -> None:
        _StubSupervisor.calls.append(kwargs)

    def run(self, stream) -> int:
        return 0


class IdleFloorTest(unittest.TestCase):
    def setUp(self) -> None:
        from dayz_mcp import supervisor_entry

        self.supervisor_entry = supervisor_entry
        saved = {key: os.environ.pop(key) for key in _SELECTOR_ENV if key in os.environ}
        self.addCleanup(lambda: self._restore(saved))

    @staticmethod
    def _restore(saved: dict[str, str]) -> None:
        for key in _SELECTOR_ENV:
            os.environ.pop(key, None)
        os.environ.update(saved)

    def _supervised(self, mode: str, idle_timeout: str) -> float:
        from dayz_mcp import session_handoff

        _StubSupervisor.calls.clear()
        stdio = {
            name: io.TextIOWrapper(io.BytesIO())
            for name in ("stdin", "stdout")
        }
        argv = [
            "--keyfile",
            "k",
            mode,
            "--supervised",
            "--idle-timeout",
            idle_timeout,
        ]
        with patch.object(
            self.supervisor_entry, "Supervisor", _StubSupervisor
        ), patch.multiple(sys, **stdio):
            self.assertEqual(self.supervisor_entry.main(argv), 0)
        self.assertEqual(len(_StubSupervisor.calls), 1)
        self.assertGreaterEqual(
            self.supervisor_entry.MIN_IDLE_RETIREMENT_S,
            session_handoff.MAX_HANDOFF_AGE_S + 5.0,
        )
        return _StubSupervisor.calls[0]["idle_timeout_s"]

    def test_a_short_idle_timeout_gets_the_retirement_floor(self) -> None:
        self.assertEqual(self._supervised("--client", "10"), 125.0)

    def test_the_registered_idle_timeout_is_capped_for_the_worker(self) -> None:
        # The registered --idle-timeout also governs the daemon's own shutdown and
        # has to match across hosts, so it cannot be lowered to retire workers
        # sooner: the worker gets its own cap, far below the daemon's timeout.
        for mode, given, expected in (
            ("--client", "1800", 300.0),
            ("--client", "600", 300.0),
            ("--client", "200", 200.0),
            ("--client", "60", 125.0),
            ("--client", "0", 0.0),
            ("--embedded", "1800", 0.0),
        ):
            with self.subTest(mode=mode, idle_timeout=given):
                self.assertEqual(self._supervised(mode, given), expected)
        self.assertEqual(self.supervisor_entry.WORKER_IDLE_RETIREMENT_S, 300.0)

    def test_a_long_idle_timeout_is_capped_for_the_worker(self) -> None:
        # The registered 1800 s also governs the daemon; the worker is parked at the
        # cap instead of staying alive that long.
        self.assertEqual(self._supervised("--client", "1800"), 300.0)

    def test_zero_never_retires(self) -> None:
        self.assertEqual(self._supervised("--client", "0"), 0.0)

    def test_an_embedded_supervised_worker_gets_no_idle_retirement(self) -> None:
        self.assertEqual(self._supervised("--embedded", "1800"), 0.0)


if __name__ == "__main__":
    unittest.main()
