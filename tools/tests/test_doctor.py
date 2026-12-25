from __future__ import annotations

import importlib
import hashlib
import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import host_config
from dayz_mcp.daemon_policy import AccreditedDaemonPolicy

try:
    doctor = importlib.import_module("dayz_mcp.doctor")
except ModuleNotFoundError:
    doctor = None


CLAUDE_GOOD = """dayz-mcp:
  Type: stdio
  Command: C:\\Python\\python.exe
  Args: -m dayz_mcp --client --keyfile C:\\DayZ MCP\\shared.key --port 8765 --client-platform claude
"""


def codex_config(
    *args: str,
    transport_type: str = "stdio",
    command: str = "C:\\Python\\python.exe",
) -> str:
    return json.dumps(
        {
            "name": "dayz-mcp",
            "transport": {
                "type": transport_type,
                "command": command,
                "args": list(args),
            },
        }
    )


CODEX_GOOD = codex_config(
    "-m",
    "dayz_mcp",
    "--client",
    "--keyfile",
    "C:\\DayZ MCP\\shared.key",
    "--port",
    "8765",
    "--client-platform",
    "codex",
)

DAEMON_GOOD = (
    '"C:\\Python\\python.exe" -m dayz_mcp --daemon --port 8765 '
    '--keyfile "C:\\DayZ MCP\\shared.key" --idle-timeout 1800.0'
)


def daemon_argv(command_line: str) -> list[str]:
    return [
        value[1:-1]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}
        else value
        for value in shlex.split(command_line, posix=False)
    ]


def clean_status(captured: float = 1000.0) -> dict[str, object]:
    return {
        "daemon_generation": "generation",
        "coordination": {
            "revision": 1,
            "captured_at_monotonic": captured,
            "active": None,
            "releasing": None,
            "granting": None,
            "handoff_pending": False,
            "claimable": True,
            "audit_fault": None,
            "operation_tombstones": {"count": 0, "capacity": 128, "saturated": False},
            "queue": [],
            "cleanup_workers": {"capacity": 4, "active": 0, "saturated": 0},
        },
    }


def accredited_policy(keyfile: Path) -> AccreditedDaemonPolicy:
    authority = {
        "argv": [
            r"P:\Runtime\python.exe",
            "-m",
            "dayz_mcp",
            "--daemon",
            "--port",
            "8765",
        ],
        "cwd": r"P:\DayZ_MCP_dev\tools",
        "host": "127.0.0.1",
        "keyfile": str(keyfile),
        "kind": "normal",
        "native_executable": r"P:\Runtime\python.exe",
        "port": 8765,
        "security_build_id": None,
    }
    authority_sha256 = hashlib.sha256(
        json.dumps(
            authority, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    return AccreditedDaemonPolicy(
        kind="normal",
        host="127.0.0.1",
        port=8765,
        keyfile=str(keyfile),
        native_executable=r"P:\Runtime\python.exe",
        argv=tuple(authority["argv"]),
        cwd=r"P:\DayZ_MCP_dev\tools",
        security_build_id=None,
        authority_sha256=authority_sha256,
    )


def public_audit_fault() -> dict[str, object]:
    return {
        "format_version": 1,
        "fault_id": "fault-1",
        "daemon_generation": "generation",
        "state": "fault",
        "operation": "grant",
        "phase": "audit_failed",
        "lease_id": "lease-1",
        "ticket_id": "ticket-1",
        "client": {
            "platform": "codex",
            "session": "session-a",
            "started_at_utc": "2026-07-22T00:00:00Z",
            "task_label": "queue wait",
        },
        "reason": "fifo_head",
        "armed_at_utc": "2026-07-22T00:00:00Z",
        "failure": "audit_failed",
        "expected_snapshot_revision": 7,
        "repair_phase": "none",
    }


class DoctorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.scan_root = self.root / "launchers"
        self.scan_root.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def require_doctor(self):
        self.assertIsNotNone(doctor, "dayz_mcp.doctor is not implemented")
        return doctor

    def sources(self, **overrides):
        module = self.require_doctor()

        def snapshot(names: list[str]) -> dict[str, object]:
            return {"known": True, "processes": []}

        values = {
            "claude_config": lambda: (0, CLAUDE_GOOD),
            "codex_config": lambda: (0, CODEX_GOOD),
            "listener_pid": lambda port: 700 if port == 8765 else None,
            "process_argv": lambda pid: (
                daemon_argv(DAEMON_GOOD) if pid == 700 else None
            ),
            "daemon_status": lambda port, keyfile: clean_status(),
            "process_snapshot": snapshot,
            "process_identity": lambda pid: {"error": "process_not_found", "exit_code": 4},
            "runtime_paths": module.RuntimePaths(
                self.runtime,
                self.runtime / "audit",
                self.runtime / "coordination.json",
                self.runtime / "runs.json",
            ),
            "scan_roots": (self.scan_root,),
        }
        if "expected_command" in module.DoctorSources.__dataclass_fields__:
            values["expected_command"] = "C:\\Python\\python.exe"
        values.update(overrides)
        return module.DoctorSources(**values)

    @staticmethod
    def codes(payload: dict[str, object]) -> list[str]:
        return [item["code"] for item in payload["findings"]]

    def execute(self, **overrides):
        module = self.require_doctor()
        require_clean = bool(overrides.pop("require_clean", False))
        return module.execute(self.sources(**overrides), require_clean=require_clean)

    def write_run(
        self,
        *,
        pid: int = 900,
        state: str = "RUNNING_IDLE",
        command_hash: str = "b" * 64,
        identity_scheme: str | None = "psutil-argv-v2",
    ) -> dict[str, object]:
        record = {
            "pid": pid,
            "creation_time_utc": "2026-07-15T00:00:00.0000000Z",
            "executable_sha256": "a" * 64,
            "command_line_sha256": command_hash,
            "role": "client",
        }
        if identity_scheme is not None:
            record["identity_scheme"] = identity_scheme
        run = {
            "run_id": "run-1",
            "owner_session_id": None,
            "owner_lease_id": None,
            "state": state,
            "label": "fixture",
            "mod": "@Fixture",
            "profiles": "profiles",
            "mission": "mission",
            "processes": [record],
        }
        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": [run]}), encoding="utf-8"
        )
        return record

    def test_clean_state_has_stable_schema_and_exit_zero(self) -> None:
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            payload,
            {
                "ok": True,
                "findings": [
                    {
                        "code": "DAEMON_STATUS_OK",
                        "severity": "INFO",
                        "port": 8765,
                        "pid": 700,
                    }
                ],
                "summary": {"fail": 0, "warn": 0},
                "daemon_authority": {
                    "present": False,
                    "ok": True,
                    "clients": [],
                    "remedy": None,
                },
            },
        )

    def test_fb_0e4c_healthy_daemon_publishes_status_ok(self) -> None:
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"], {"fail": 0, "warn": 0})
        self.assertEqual(
            payload["findings"],
            [
                {
                    "code": "DAEMON_STATUS_OK",
                    "severity": "INFO",
                    "port": 8765,
                    "pid": 700,
                }
            ],
        )

    def test_fb_0e4c_require_clean_keeps_exit_zero_on_healthy_run(self) -> None:
        payload, exit_code = self.execute(require_clean=True)
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"], {"fail": 0, "warn": 0})
        self.assertEqual(self.codes(payload), ["DAEMON_STATUS_OK"])

    def test_named_instance_keeps_the_setup_remedy_flag_in_cli_not_pinned(self) -> None:
        from dayz_mcp.instance_context import (
            bind_instance_context,
            reset_instance_context_for_tests,
        )

        self.addCleanup(reset_instance_context_for_tests)
        bind_instance_context("demo", replace=True)
        payload, exit_code = self.execute(installed=True, claude_config=None)
        self.assertEqual(exit_code, 1)
        finding = next(
            item for item in payload["findings"] if item["code"] == "CLI_NOT_PINNED"
        )
        self.assertEqual(
            finding["remedy"], "dayz-mcp setup --json --instance demo"
        )

    def test_named_instance_keeps_the_setup_remedy_flag_in_authority_findings(
        self,
    ) -> None:
        from dayz_mcp.instance_context import (
            bind_instance_context,
            reset_instance_context_for_tests,
        )

        self.addCleanup(reset_instance_context_for_tests)
        bind_instance_context("demo", replace=True)
        with patch.object(
            host_config,
            "read_daemon_authority",
            side_effect=host_config.HostConfigError("daemon_authority_invalid"),
        ):
            payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        finding = next(
            item
            for item in payload["findings"]
            if item["code"] == "DAEMON_AUTHORITY_INVALID"
        )
        self.assertEqual(
            finding["remedy"], "dayz-mcp setup --json --instance demo"
        )

    def test_fb_0e4c_coordination_or_credential_finding_omits_status_ok(
        self,
    ) -> None:
        status_fault = clean_status()
        status_fault["coordination"]["claimable"] = False
        status_fault["coordination"]["audit_fault"] = public_audit_fault()
        status_recovery = clean_status()
        status_recovery["credential_recovery"] = {
            "recovered_count": 3,
            "recent": True,
            "last_recovered_age_s": 1.25,
        }
        cases = (
            ("coordination", status_fault, "COORDINATION_AUDIT_FAULT", 1),
            ("credential", status_recovery, "STALE_CLIENT_CREDENTIAL_RECOVERED", 0),
        )
        for name, status, expected, expected_exit in cases:
            with self.subTest(name=name):
                payload, exit_code = self.execute(
                    daemon_status=lambda _port, _key, status=status: status
                )
                self.assertEqual(exit_code, expected_exit)
                self.assertIn(expected, self.codes(payload))
                self.assertNotIn("DAEMON_STATUS_OK", self.codes(payload))

    def test_fb_0e4c_unread_or_unparsed_daemon_omits_status_ok(self) -> None:
        cases = (
            (
                "missing_listener",
                {"listener_pid": lambda _port: None},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "unreadable_status",
                {"daemon_status": lambda _port, _key: "not-a-status"},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "unparseable_registrations",
                {
                    "claude_config": lambda: (0, "not-a-registration"),
                    "codex_config": lambda: (0, "not-json"),
                },
                "CONFIG_UNREADABLE",
            ),
        )
        for name, overrides, expected in cases:
            with self.subTest(name=name):
                payload, exit_code = self.execute(**overrides)
                self.assertEqual(exit_code, 1)
                self.assertIn(expected, self.codes(payload))
                self.assertNotIn("DAEMON_STATUS_OK", self.codes(payload))

    def test_current_key_401_is_daemon_credential_desynchronized(self) -> None:
        module = self.require_doctor()
        keyfile = self.root / "daemon.key"
        policy = accredited_policy(keyfile)
        with (
            patch.object(
                module.pinned_keyfile,
                "read_pinned_keyfile",
                return_value="fixture-current-key",
            ),
            patch.object(
                module.transport,
                "verified_daemon_http_request",
                return_value=(401, b'{"error":"unauthorized"}'),
            ),
        ):
            with self.assertRaises(module._DaemonStatusError) as captured:
                module._read_daemon_status(policy)
        self.assertEqual(captured.exception.code, "daemon_credential_desynchronized")
        self.assertNotIn("fixture-current-key", str(captured.exception))

        payload, exit_code = self.execute(
            daemon_status=lambda _port, _key: (_ for _ in ()).throw(
                module._DaemonStatusError("daemon_credential_desynchronized")
            )
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(
            [
                finding
                for finding in payload["findings"]
                if finding["code"] == "DAEMON_CREDENTIAL_DESYNCHRONIZED"
            ],
            [
                {
                    "code": "DAEMON_CREDENTIAL_DESYNCHRONIZED",
                    "severity": "FAIL",
                    "port": 8765,
                    "pid": 700,
                }
            ],
        )
        self.assertNotIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_doctor_revalidates_policy_after_read_before_sending_key(
        self,
    ) -> None:
        module = self.require_doctor()
        keyfile = self.root / "daemon.key"
        policy = accredited_policy(keyfile)
        revalidations = 0

        def revalidate() -> None:
            nonlocal revalidations
            revalidations += 1
            if revalidations > 1:
                raise ValueError("daemon_policy_drift")

        object.__setattr__(policy, "_revalidation_hook", revalidate)
        with (
            patch.object(
                module.pinned_keyfile,
                "read_pinned_keyfile",
                return_value="fixture-current-key",
            ),
            patch.object(
                module.transport,
                "verified_daemon_http_request",
                return_value=(401, b'{"error":"unauthorized"}'),
            ) as request,
        ):
            with self.assertRaisesRegex(
                ValueError,
                "^daemon_policy_drift$",
            ):
                module._read_daemon_status(policy)

        request.assert_not_called()
        self.assertEqual(revalidations, 2)

    def test_recent_credential_recovery_is_sanitized_info(self) -> None:
        status = clean_status()
        status["credential_recovery"] = {
            "recovered_count": 3,
            "recent": True,
            "last_recovered_age_s": 1.25,
        }
        payload, exit_code = self.execute(
            daemon_status=lambda _port, _key: status
        )
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            payload["findings"],
            [
                {
                    "code": "STALE_CLIENT_CREDENTIAL_RECOVERED",
                    "severity": "INFO",
                    "port": 8765,
                    "recovered_count": 3,
                    "last_recovered_age_s": 1.25,
                }
            ],
        )
        self.assertEqual(payload["summary"], {"fail": 0, "warn": 0})

    def test_daemon_without_credential_recovery_field_remains_compatible(self) -> None:
        payload, exit_code = self.execute(
            daemon_status=lambda _port, _key: clean_status()
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            payload["findings"],
            [
                {
                    "code": "DAEMON_STATUS_OK",
                    "severity": "INFO",
                    "port": 8765,
                    "pid": 700,
                }
            ],
        )

    def test_invalid_credential_recovery_schema_is_unreadable(self) -> None:
        variants = (
            None,
            {},
            {
                "recovered_count": True,
                "recent": False,
                "last_recovered_age_s": None,
            },
            {
                "recovered_count": 1,
                "recent": True,
                "last_recovered_age_s": None,
            },
            {
                "recovered_count": 1,
                "recent": False,
                "last_recovered_age_s": 1.0,
            },
            {
                "recovered_count": 1,
                "recent": True,
                "last_recovered_age_s": 301.0,
            },
            {
                "recovered_count": 1,
                "recent": True,
                "last_recovered_age_s": 1.0,
                "unexpected": "field",
            },
        )
        for recovery in variants:
            with self.subTest(recovery=recovery):
                status = clean_status()
                status["credential_recovery"] = recovery
                payload, exit_code = self.execute(
                    daemon_status=lambda _port, _key, status=status: status
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_fb_4554_supervised_registrations_reach_the_daemon_checks(self) -> None:
        claude = CLAUDE_GOOD.replace("--client ", "--client --supervised ")
        self.assertIn("--supervised", claude)
        codex = codex_config(
            "-m",
            "dayz_mcp",
            "--client",
            "--supervised",
            "--keyfile",
            "C:\\DayZ MCP\\shared.key",
            "--port",
            "8765",
            "--client-platform",
            "codex",
        )
        registrations = {
            "claude_config": lambda: (0, claude),
            "codex_config": lambda: (0, codex),
        }

        payload, exit_code = self.execute(**registrations)
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            payload["findings"],
            [
                {
                    "code": "DAEMON_STATUS_OK",
                    "severity": "INFO",
                    "port": 8765,
                    "pid": 700,
                }
            ],
        )

        status = clean_status()
        status["credential_recovery"] = {
            "recovered_count": 1,
            "recent": True,
            "last_recovered_age_s": 1.0,
            "unexpected": "field",
        }
        payload, exit_code = self.execute(
            daemon_status=lambda _port, _key: status, **registrations
        )
        self.assertEqual(exit_code, 1)
        self.assertNotIn("CONFIG_UNREADABLE", self.codes(payload))
        self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_fb_4554_doctor_parses_every_option_host_config_registers(self) -> None:
        module = self.require_doctor()
        host_config = importlib.import_module("dayz_mcp.host_config")
        self.assertEqual(
            set(), set(host_config._VALUE_OPTIONS) - set(module._VALUE_OPTIONS)
        )
        self.assertEqual(
            set(), set(host_config._BOOLEAN_OPTIONS) - set(module._BOOLEAN_OPTIONS)
        )

    def test_missing_client_or_embedded_registration_is_config_embedded(self) -> None:
        for platform, value in (
            ("claude", CLAUDE_GOOD.replace("--client ", "--embedded ")),
            (
                "codex",
                codex_config(
                    "-m",
                    "dayz_mcp",
                    "--embedded",
                    "--keyfile",
                    "C:\\DayZ MCP\\shared.key",
                    "--port",
                    "8765",
                    "--client-platform",
                    "codex",
                ),
            ),
        ):
            with self.subTest(platform=platform):
                override = {f"{platform}_config": lambda value=value: (0, value)}
                payload, exit_code = self.execute(**override)
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_EMBEDDED", self.codes(payload))

    def test_config_embedded_finding_carries_the_setup_remedy(self) -> None:
        value = CLAUDE_GOOD.replace("--client ", "--embedded ")
        payload, exit_code = self.execute(
            claude_config=lambda: (0, value)
        )
        self.assertEqual(exit_code, 1)
        finding = next(
            item for item in payload["findings"] if item["code"] == "CONFIG_EMBEDDED"
        )
        remedy = str(finding.get("remedy"))
        self.assertIn("dayz-mcp setup --json", remedy)
        self.assertIn("claude", remedy)

    def _config_embedded_remedy(self, platform: str, value: str) -> str:
        payload, exit_code = self.execute(
            **{f"{platform}_config": lambda value=value: (0, value)}
        )
        self.assertEqual(exit_code, 1)
        finding = next(
            item for item in payload["findings"] if item["code"] == "CONFIG_EMBEDDED"
        )
        return str(finding.get("remedy"))

    def test_config_embedded_remedy_removes_an_embedded_or_daemon_entry_first(
        self,
    ) -> None:
        for platform, option in (
            ("claude", "--embedded"),
            ("claude", "--daemon"),
            ("codex", "--embedded"),
            ("codex", "--daemon"),
        ):
            with self.subTest(platform=platform, option=option):
                if platform == "claude":
                    value = CLAUDE_GOOD.replace("--client ", f"{option} ")
                else:
                    value = codex_config(
                        "-m",
                        "dayz_mcp",
                        option,
                        "--keyfile",
                        r"C:\DayZ MCP\shared.key",
                        "--port",
                        "8765",
                        "--client-platform",
                        "codex",
                    )
                remedy = self._config_embedded_remedy(platform, value)
                remove = (
                    "claude mcp remove -s user dayz-mcp"
                    if platform == "claude"
                    else "codex mcp remove dayz-mcp"
                )
                self.assertIn(remove, remedy)
                self.assertIn("does not drop those options on its own", remedy)
                self.assertIn(
                    f"Then run dayz-mcp setup --json to rewrite it for {platform}.",
                    remedy,
                )
                self.assertLess(
                    remedy.index(remove), remedy.index("dayz-mcp setup --json")
                )

    def test_config_embedded_remedy_names_the_instance_registration(self) -> None:
        from dayz_mcp.instance_context import (
            bind_instance_context,
            reset_instance_context_for_tests,
        )

        self.addCleanup(reset_instance_context_for_tests)
        bind_instance_context("demo", replace=True)
        for platform, value, remove in (
            (
                "claude",
                CLAUDE_GOOD.replace("--client ", "--embedded "),
                "claude mcp remove -s user dayz-mcp-demo",
            ),
            (
                "codex",
                codex_config(
                    "-m",
                    "dayz_mcp",
                    "--daemon",
                    "--keyfile",
                    r"C:\DayZ MCP\shared.key",
                    "--port",
                    "8765",
                    "--client-platform",
                    "codex",
                ),
                "codex mcp remove dayz-mcp-demo",
            ),
        ):
            with self.subTest(platform=platform):
                remedy = self._config_embedded_remedy(platform, value)
                self.assertIn(remove, remedy)
                self.assertIn(
                    "dayz-mcp setup --json --instance demo", remedy
                )

    def test_config_embedded_remedy_without_client_keeps_todays_text(self) -> None:
        for platform, value in (
            ("claude", CLAUDE_GOOD.replace("--client ", "")),
            (
                "codex",
                codex_config(
                    "-m",
                    "dayz_mcp",
                    "--keyfile",
                    r"C:\DayZ MCP\shared.key",
                    "--port",
                    "8765",
                    "--client-platform",
                    "codex",
                ),
            ),
        ):
            with self.subTest(platform=platform):
                remedy = self._config_embedded_remedy(platform, value)
                self.assertEqual(
                    remedy,
                    f"The {platform} dayz-mcp registration has no --client "
                    "entry or embeds the server. Run dayz-mcp setup --json "
                    f"to rewrite it for {platform}.",
                )
                self.assertNotIn("mcp remove", remedy)

    def test_platform_and_endpoint_divergence_is_config_mismatch(self) -> None:
        bad_codex = codex_config(
            "-m",
            "dayz_mcp",
            "--client",
            "--keyfile",
            "C:\\other.key",
            "--port",
            "8766",
            "--client-platform",
            "claude",
        )
        payload, exit_code = self.execute(
            codex_config=lambda: (0, bad_codex),
            listener_pid=lambda port: {8765: 700, 8766: 701}.get(port),
            process_argv=lambda pid: daemon_argv(
                f"python -m dayz_mcp --daemon --port {pid}"
            ),
            daemon_status=lambda port, keyfile: clean_status(),
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("CONFIG_MISMATCH", self.codes(payload))
        self.assertIn("MULTIPLE_LISTENERS", self.codes(payload))

    def test_successful_probe_with_invalid_config_is_config_unreadable(self) -> None:
        for override in (
            {"claude_config": lambda: (0, "not-a-registration")},
            {"codex_config": lambda: (0, "not-json")},
        ):
            with self.subTest(override=tuple(override)):
                payload, exit_code = self.execute(**override)
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_UNREADABLE", self.codes(payload))
                self.assertNotIn("CONFIG_PROBE_FAILED", self.codes(payload))
                self.assertNotIn("error", payload)

    def test_failed_probe_is_distinct_actionable_fail_finding(self) -> None:
        failed_output = "DO_NOT_EXPOSE_PROBE_OUTPUT"
        payload, exit_code = self.execute(
            claude_config=lambda: (1, failed_output)
        )

        self.assertEqual(exit_code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            payload["findings"],
            [
                {
                    "code": "CONFIG_PROBE_FAILED",
                    "severity": "FAIL",
                    "platform": "claude",
                    "message": (
                        "The CLI probe failed; this does not prove the registration "
                        "is invalid. Read the platform config file directly before "
                        "changing anything; do not re-register."
                    ),
                    "remedy": (
                        "Make the client CLI run again: run its mcp get command by hand "
                        "to see why it failed, repair the CLI, then run the doctor again."
                    ),
                },
                {
                    "code": "DAEMON_STATUS_OK",
                    "severity": "INFO",
                    "port": 8765,
                    "pid": 700,
                },
            ],
        )
        self.assertNotIn("CONFIG_UNREADABLE", self.codes(payload))
        rendered_json = self.require_doctor().render_json(payload)
        rendered_human = self.require_doctor().render_human(payload)
        self.assertNotIn(failed_output, rendered_json)
        self.assertIn("[FAIL] CONFIG_PROBE_FAILED (claude):", rendered_human)
        self.assertIn("does not prove the registration is invalid", rendered_human)
        self.assertIn("Read the platform config file directly", rendered_human)
        self.assertIn("do not re-register", rendered_human)

    def test_failed_probe_on_both_platforms_is_two_fail_findings(self) -> None:
        payload, exit_code = self.execute(
            claude_config=lambda: (1, ""),
            codex_config=lambda: (127, ""),
        )

        self.assertEqual(exit_code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["summary"], {"fail": 2, "warn": 0})
        self.assertEqual(
            [
                (finding["code"], finding["severity"], finding["platform"])
                for finding in payload["findings"]
            ],
            [
                ("CONFIG_PROBE_FAILED", "FAIL", "claude"),
                ("CONFIG_PROBE_FAILED", "FAIL", "codex"),
            ],
        )
        self.assertNotIn("CONFIG_UNREADABLE", self.codes(payload))
        rendered_human = self.require_doctor().render_human(payload)
        self.assertIn("[FAIL] CONFIG_PROBE_FAILED (claude):", rendered_human)
        self.assertIn("[FAIL] CONFIG_PROBE_FAILED (codex):", rendered_human)

    def test_two_listener_pids_are_reported_without_reclaim(self) -> None:
        codex = CODEX_GOOD.replace('"8765"', '"8766"')
        payload, exit_code = self.execute(
            codex_config=lambda: (0, codex),
            listener_pid=lambda port: {8765: 700, 8766: 701}.get(port),
            process_argv=lambda pid: daemon_argv(
                f"python -m dayz_mcp --daemon --port {pid}"
            ),
            daemon_status=lambda port, keyfile: clean_status(),
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("MULTIPLE_LISTENERS", self.codes(payload))

    def test_unreadable_listener_identity_is_process_scan_failed(self) -> None:
        payload, exit_code = self.execute(process_argv=lambda _pid: None)
        self.assertEqual(exit_code, 1)
        self.assertIn("PROCESS_SCAN_FAILED", self.codes(payload))

    def test_listener_requires_exact_daemon_mode_and_port_before_status(self) -> None:
        variants = (
            (DAEMON_GOOD, 0, None),
            (
                DAEMON_GOOD.replace("--daemon", "--embedded"),
                1,
                "PROCESS_SCAN_FAILED",
            ),
            (
                DAEMON_GOOD.replace("--daemon", "--client"),
                1,
                "PROCESS_SCAN_FAILED",
            ),
            (
                DAEMON_GOOD.replace("-m dayz_mcp", "-m dayz_mcp -m attacker"),
                1,
                "PROCESS_SCAN_FAILED",
            ),
            (
                DAEMON_GOOD + " --port 9999",
                1,
                "PROCESS_SCAN_FAILED",
            ),
        )
        for command_line, expected_exit, expected_code in variants:
            with self.subTest(command_line=command_line):
                status_calls: list[tuple[int, str]] = []
                payload, exit_code = self.execute(
                    process_argv=lambda _pid, value=command_line: daemon_argv(value),
                    daemon_status=lambda port, keyfile: (
                        status_calls.append((port, keyfile)) or clean_status()
                    ),
                )
                self.assertEqual(exit_code, expected_exit)
                self.assertEqual(len(status_calls), 1 if expected_exit == 0 else 0)
                if expected_code is None:
                    self.assertNotIn("PROCESS_SCAN_FAILED", self.codes(payload))
                else:
                    self.assertIn(expected_code, self.codes(payload))

    def test_listener_identity_and_quote_aware_argv_are_fail_closed(self) -> None:
        variants = (
            (DAEMON_GOOD, 0),
            (
                DAEMON_GOOD
                + ' --task-label "decoy --client --port 9999 --keyfile C:\\evil.key"',
                1,
            ),
            (DAEMON_GOOD.replace('"C:\\Python\\python.exe"', "fake.exe"), 1),
            (DAEMON_GOOD.replace("shared.key", "other.key"), 1),
            (DAEMON_GOOD.replace("--daemon", "--daem"), 1),
            (DAEMON_GOOD.replace("--port 8765", "--port=8765"), 1),
        )
        for command_line, expected_exit in variants:
            with self.subTest(command_line=command_line):
                status_calls: list[tuple[int, str]] = []
                payload, exit_code = self.execute(
                    process_argv=lambda _pid, value=command_line: daemon_argv(value),
                    daemon_status=lambda port, keyfile: (
                        status_calls.append((port, keyfile)) or clean_status()
                    ),
                )
                self.assertEqual(exit_code, expected_exit)
                self.assertEqual(len(status_calls), 1 if expected_exit == 0 else 0)
                if expected_exit == 0:
                    self.assertNotIn("PROCESS_SCAN_FAILED", self.codes(payload))
                else:
                    self.assertIn("PROCESS_SCAN_FAILED", self.codes(payload))

    def test_listener_none_is_fail_closed_not_clean(self) -> None:
        payload, exit_code = self.execute(listener_pid=lambda _port: None)
        self.assertEqual(exit_code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_wrong_effective_transport_or_command_is_config_unreadable(self) -> None:
        variants = (
            {"claude_config": lambda: (0, CLAUDE_GOOD.replace("Type: stdio", "Type: http"))},
            {
                "claude_config": lambda: (
                    0,
                    CLAUDE_GOOD.replace(
                        "Command: C:\\Python\\python.exe",
                        "Command: C:\\Python\\python.exe.evil",
                    ),
                )
            },
            {
                "codex_config": lambda: (
                    0,
                    codex_config(
                        "-m", "dayz_mcp", "--client", "--keyfile",
                        "C:\\DayZ MCP\\shared.key", "--port", "8765",
                        "--client-platform", "codex", transport_type="http",
                    ),
                )
            },
            {
                "codex_config": lambda: (
                    0,
                    codex_config(
                        "-m", "dayz_mcp", "--client", "--keyfile",
                        "C:\\DayZ MCP\\shared.key", "--port", "8765",
                        "--client-platform", "codex",
                        command="C:\\Python\\python.exe.evil",
                    ),
                )
            },
        )
        for index, override in enumerate(variants):
            with self.subTest(index=index):
                payload, exit_code = self.execute(**override)
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_UNREADABLE", self.codes(payload))

    def test_claude_duplicate_type_command_or_args_field_is_unreadable(self) -> None:
        conflicts = (
            "  Type: http\n",
            "  Command: C:\\Python\\python.exe.evil\n",
            "  Args: -m dayz_mcp --embedded --keyfile C:\\evil.key --port 9999 --client-platform codex\n",
        )
        for conflict in conflicts:
            with self.subTest(conflict=conflict.strip().split(":", 1)[0]):
                payload, exit_code = self.execute(
                    claude_config=lambda conflict=conflict: (0, CLAUDE_GOOD + conflict)
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_UNREADABLE", self.codes(payload))

    def test_claude_duplicate_or_conflicting_runtime_flags_are_rejected(self) -> None:
        replacements = (
            ("-m dayz_mcp", "-m dayz_mcp -m attacker"),
            ("--client ", "--client --client "),
            ("--client ", "--client --daemon "),
            ("--port 8765", "--port 8765 --port 9999"),
            (
                "--keyfile C:\\DayZ MCP\\shared.key",
                "--keyfile C:\\DayZ MCP\\shared.key --keyfile C:\\evil.key",
            ),
            (
                "--client-platform claude",
                "--client-platform claude --client-platform codex",
            ),
        )
        for old, new in replacements:
            with self.subTest(new=new):
                payload, exit_code = self.execute(
                    claude_config=lambda old=old, new=new: (
                        0, CLAUDE_GOOD.replace(old, new)
                    )
                )
                self.assertEqual(exit_code, 1)
                self.assertTrue(
                    {"CONFIG_UNREADABLE", "CONFIG_EMBEDDED"}
                    & set(self.codes(payload))
                )

    def test_codex_duplicate_or_conflicting_runtime_flags_are_rejected(self) -> None:
        base = [
            "-m", "dayz_mcp", "--client", "--keyfile",
            "C:\\DayZ MCP\\shared.key", "--port", "8765",
            "--client-platform", "codex",
        ]
        variants = (
            [*base, "-m", "attacker"],
            [*base, "--client"],
            [*base, "--daemon"],
            [*base, "--port", "9999"],
            [*base, "--keyfile", "C:\\evil.key"],
            [*base, "--client-platform", "claude"],
        )
        for args in variants:
            with self.subTest(args=args[-2:]):
                payload, exit_code = self.execute(
                    codex_config=lambda args=args: (0, codex_config(*args))
                )
                self.assertEqual(exit_code, 1)
                self.assertTrue(
                    {"CONFIG_UNREADABLE", "CONFIG_EMBEDDED"}
                    & set(self.codes(payload))
                )

    def test_claude_unknown_abbreviated_or_equals_options_are_rejected(self) -> None:
        options = (
            "--port=9999",
            "--keyfile=C:\\evil.key",
            "--client-platform=codex",
            "--daem",
            "--stray",
        )
        for option in options:
            with self.subTest(option=option):
                payload, exit_code = self.execute(
                    claude_config=lambda option=option: (
                        0, CLAUDE_GOOD.replace("Args: ", f"Args: {option} ")
                    )
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_UNREADABLE", self.codes(payload))

    def test_codex_unknown_abbreviated_or_equals_options_are_rejected(self) -> None:
        base = [
            "-m", "dayz_mcp", "--client", "--keyfile",
            "C:\\DayZ MCP\\shared.key", "--port", "8765",
            "--client-platform", "codex",
        ]
        for option in (
            "--port=9999",
            "--keyfile=C:\\evil.key",
            "--client-platform=claude",
            "--daem",
            "--stray",
        ):
            with self.subTest(option=option):
                payload, exit_code = self.execute(
                    codex_config=lambda option=option: (
                        0, codex_config(option, *base)
                    )
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_UNREADABLE", self.codes(payload))

    def test_codex_duplicate_json_keys_are_rejected(self) -> None:
        arguments = json.dumps(
            [
                "-m", "dayz_mcp", "--client", "--keyfile",
                "C:\\DayZ MCP\\shared.key", "--port", "8765",
                "--client-platform", "codex",
            ]
        )
        command = json.dumps("C:\\Python\\python.exe")
        transport = f'{{"type":"stdio","command":{command},"args":{arguments}}}'
        duplicate_payloads = (
            '{"transport":' + transport + ',"transport":' + transport + '}',
            f'{{"transport":{{"type":"stdio","type":"stdio",'
            f'"command":{command},"args":{arguments}}}}}',
            f'{{"transport":{{"type":"stdio","command":{command},'
            f'"command":{command},"args":{arguments}}}}}',
            f'{{"transport":{{"type":"stdio","command":{command},'
            f'"args":[],"args":{arguments}}}}}',
        )
        for payload_text in duplicate_payloads:
            with self.subTest(payload_text=payload_text[:48]):
                payload, exit_code = self.execute(
                    codex_config=lambda value=payload_text: (0, value)
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_UNREADABLE", self.codes(payload))

    def test_registration_policy_divergence_is_config_mismatch(self) -> None:
        policy_options = (
            "--expected-game-version 1.29",
            "--require-version",
            "--idle-timeout 12",
            "--enable-exec-enforce",
            "--exec-allowlist C:\\allow.json",
        )
        for policy in policy_options:
            with self.subTest(policy=policy):
                payload, exit_code = self.execute(
                    claude_config=lambda policy=policy: (
                        0, CLAUDE_GOOD.replace("Args: ", f"Args: {policy} ")
                    )
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("CONFIG_MISMATCH", self.codes(payload))

    def test_listener_policy_must_match_normalized_registration_policy(self) -> None:
        status_calls: list[tuple[int, str]] = []
        payload, exit_code = self.execute(
            process_argv=lambda _pid: daemon_argv(
                DAEMON_GOOD.replace(
                    "--idle-timeout 1800.0", "--idle-timeout 12"
                )
            ),
            daemon_status=lambda port, keyfile: (
                status_calls.append((port, keyfile)) or clean_status()
            ),
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("PROCESS_SCAN_FAILED", self.codes(payload))
        self.assertEqual(status_calls, [])

    def test_matching_optional_policy_is_clean_across_clients_and_listener(self) -> None:
        policy_args = (
            "--expected-game-version 1.29 --require-version --idle-timeout 12 "
            "--enable-exec-enforce --exec-allowlist C:\\DayZ MCP\\allow.json"
        )
        claude = CLAUDE_GOOD.replace(
            "--client-platform claude", f"{policy_args} --client-platform claude"
        )
        codex = codex_config(
            "-m", "dayz_mcp", "--client", "--keyfile",
            "C:\\DayZ MCP\\shared.key", "--port", "8765",
            "--expected-game-version", "1.29", "--require-version",
            "--idle-timeout", "12", "--enable-exec-enforce",
            "--exec-allowlist", "C:\\DayZ MCP\\allow.json",
            "--client-platform", "codex",
        )
        listener = (
            '"C:\\Python\\python.exe" -m dayz_mcp --daemon --port 8765 '
            '--keyfile "C:\\DayZ MCP\\shared.key" '
            '--expected-game-version 1.29 --require-version --idle-timeout 12 '
            '--enable-exec-enforce --exec-allowlist "C:\\DayZ MCP\\allow.json"'
        )
        payload, exit_code = self.execute(
            claude_config=lambda: (0, claude),
            codex_config=lambda: (0, codex),
            process_argv=lambda _pid: daemon_argv(listener),
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.codes(payload), ["DAEMON_STATUS_OK"])

    def test_fb_4554_every_forwarded_option_reaches_the_daemon_checks(self) -> None:
        from types import SimpleNamespace

        daemon_contract = importlib.import_module("dayz_mcp.daemon_contract")
        config = SimpleNamespace(
            port=8765,
            keyfile="C:\\DayZ MCP\\shared.key",
            expected_game_version="1.29",
            require_version=True,
            idle_timeout_s=12.0,
            enable_exec_enforce=True,
            exec_allowlist="C:\\DayZ MCP\\allow.json",
            exec_audit_path="C:\\DayZ MCP\\audit.jsonl",
        )
        listener = daemon_contract.build_daemon_argv(
            config, python="C:\\Python\\python.exe"
        )
        self.assertEqual(
            listener[:4], ["C:\\Python\\python.exe", "-m", "dayz_mcp", "--daemon"]
        )
        forwarded = listener[4:]
        self.assertIn("--exec-audit-path", forwarded)

        def registrations(claude_forwarded: list[str]) -> dict[str, object]:
            claude_args = " ".join(
                ["-m", "dayz_mcp", "--client", "--supervised", *claude_forwarded]
            )
            claude = (
                "dayz-mcp:\n"
                "  Type: stdio\n"
                "  Command: C:\\Python\\python.exe\n"
                f"  Args: {claude_args} --client-platform claude\n"
            )
            codex = codex_config(
                "-m", "dayz_mcp", "--client", "--supervised", *forwarded,
                "--client-platform", "codex",
            )
            return {
                "claude_config": lambda: (0, claude),
                "codex_config": lambda: (0, codex),
            }

        status_calls: list[tuple[int, str]] = []

        def status(port: int, keyfile: str) -> dict[str, object]:
            status_calls.append((port, keyfile))
            return clean_status()

        payload, exit_code = self.execute(
            process_argv=lambda _pid: list(listener),
            daemon_status=status,
            **registrations(forwarded),
        )
        self.assertEqual(self.codes(payload), ["DAEMON_STATUS_OK"])
        self.assertEqual(exit_code, 0)
        self.assertTrue(status_calls)

        other_audit = "C:\\DayZ MCP\\other-audit.jsonl"
        moved = [other_audit if value == config.exec_audit_path else value for value in listener]
        status_calls.clear()
        payload, exit_code = self.execute(
            process_argv=lambda _pid: moved,
            daemon_status=status,
            **registrations(forwarded),
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("PROCESS_SCAN_FAILED", self.codes(payload))
        self.assertEqual(status_calls, [])

        claude_elsewhere = [
            other_audit if value == config.exec_audit_path else value
            for value in forwarded
        ]
        payload, exit_code = self.execute(
            process_argv=lambda _pid: list(listener),
            daemon_status=status,
            **registrations(claude_elsewhere),
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("CONFIG_MISMATCH", self.codes(payload))

    def test_partial_coordination_status_is_unreadable(self) -> None:
        status = {"coordination": {"captured_at_monotonic": 100.0}}
        payload, exit_code = self.execute(daemon_status=lambda _port, _key: status)
        self.assertEqual(exit_code, 1)
        self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_daemon_generation_is_required_and_nonempty(self) -> None:
        variants = []
        missing = clean_status()
        missing.pop("daemon_generation")
        variants.append(missing)
        for value in ("", 42):
            status = clean_status()
            status["daemon_generation"] = value
            variants.append(status)
        for index, status in enumerate(variants):
            with self.subTest(index=index):
                payload, exit_code = self.execute(
                    daemon_status=lambda _port, _key, status=status: status
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_coordination_lease_states_are_mutually_exclusive(self) -> None:
        lease = {
            "lease_id": "lease",
            "session": "session",
            "granted_at_monotonic": 100.0,
            "expires_at_monotonic": 1100.0,
        }
        for first, second in (
            ("active", "granting"),
            ("active", "releasing"),
            ("releasing", "granting"),
        ):
            with self.subTest(first=first, second=second):
                status = clean_status()
                status["coordination"][first] = dict(lease, lease_id=first)
                status["coordination"][second] = dict(lease, lease_id=second)
                payload, exit_code = self.execute(
                    daemon_status=lambda _port, _key, status=status: status
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_coordination_temporal_invariants_are_fail_closed(self) -> None:
        lease_granted_after_capture = clean_status(captured=100.0)
        lease_granted_after_capture["coordination"]["active"] = {
            "lease_id": "lease",
            "session": "session",
            "granted_at_monotonic": 101.0,
            "expires_at_monotonic": 110.0,
        }
        lease_expires_before_grant = clean_status(captured=100.0)
        lease_expires_before_grant["coordination"]["active"] = {
            "lease_id": "lease",
            "session": "session",
            "granted_at_monotonic": 90.0,
            "expires_at_monotonic": 89.0,
        }
        ticket_created_after_touch = clean_status(captured=100.0)
        ticket_created_after_touch["coordination"]["queue"] = [
            {
                "ticket": "ticket",
                "session": "session",
                "created_at_monotonic": 91.0,
                "touched_at_monotonic": 90.0,
            }
        ]
        ticket_touched_after_capture = clean_status(captured=100.0)
        ticket_touched_after_capture["coordination"]["queue"] = [
            {
                "ticket": "ticket",
                "session": "session",
                "created_at_monotonic": 90.0,
                "touched_at_monotonic": 101.0,
            }
        ]
        for status in (
            lease_granted_after_capture,
            lease_expires_before_grant,
            ticket_created_after_touch,
            ticket_touched_after_capture,
        ):
            with self.subTest(status=status):
                payload, exit_code = self.execute(
                    daemon_status=lambda _port, _key, status=status: status
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_duplicate_queue_ticket_ids_are_unreadable(self) -> None:
        status = clean_status(captured=100.0)
        status["coordination"]["queue"] = [
            {
                "ticket": "duplicate",
                "session": f"session-{index}",
                "created_at_monotonic": 10.0 + index,
                "touched_at_monotonic": 20.0 + index,
            }
            for index in range(2)
        ]
        payload, exit_code = self.execute(daemon_status=lambda _port, _key: status)
        self.assertEqual(exit_code, 1)
        self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_config_and_daemon_status_fail_findings_have_a_remedy(self) -> None:
        module = self.require_doctor()
        missing_generation = clean_status()
        missing_generation.pop("daemon_generation")
        not_dict = clean_status()
        not_dict["coordination"] = "not-a-coordination"  # type: ignore[index]
        invalid_coordination = clean_status()
        invalid_coordination["coordination"] = {}  # type: ignore[index]
        invalid_audit_fault = clean_status()
        invalid_audit_fault["coordination"]["audit_fault"] = {"bad": 1}
        audit_fault_claimable = clean_status()
        audit_fault_claimable["coordination"]["audit_fault"] = public_audit_fault()
        bad_recovery_shape = clean_status()
        bad_recovery_shape["credential_recovery"] = "not-a-recovery"
        bad_recovery_values = clean_status()
        bad_recovery_values["credential_recovery"] = {
            "recovered_count": -1,
            "recent": False,
            "last_recovered_age_s": None,
        }

        def status_unavailable(_port: int, _key: str) -> dict[str, object]:
            raise module._DaemonStatusError("status_unavailable")

        def status_raises(_port: int, _key: str) -> dict[str, object]:
            raise RuntimeError("boom")

        cases = (
            (
                "config_probe_failed",
                {"claude_config": lambda: (1, "")},
                "CONFIG_PROBE_FAILED",
            ),
            (
                "config_unreadable",
                {"claude_config": lambda: (0, "not-a-registration")},
                "CONFIG_UNREADABLE",
            ),
            (
                "config_mismatch_platform",
                {
                    "claude_config": lambda: (
                        0,
                        CLAUDE_GOOD.replace(
                            "--client-platform claude", "--client-platform codex"
                        ),
                    )
                },
                "CONFIG_MISMATCH",
            ),
            (
                "config_mismatch_shared",
                {
                    "codex_config": lambda: (
                        0,
                        CODEX_GOOD.replace("shared.key", "other.key"),
                    )
                },
                "CONFIG_MISMATCH",
            ),
            (
                "daemon_status_missing_generation",
                {"daemon_status": lambda _port, _key: missing_generation},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_not_dict_coordination",
                {"daemon_status": lambda _port, _key: not_dict},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_invalid_coordination",
                {"daemon_status": lambda _port, _key: invalid_coordination},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_invalid_audit_fault",
                {"daemon_status": lambda _port, _key: invalid_audit_fault},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_audit_fault_claimable",
                {"daemon_status": lambda _port, _key: audit_fault_claimable},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_bad_recovery_shape",
                {"daemon_status": lambda _port, _key: bad_recovery_shape},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_bad_recovery_values",
                {"daemon_status": lambda _port, _key: bad_recovery_values},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_listener_missing",
                {"listener_pid": lambda _port: None},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_unavailable",
                {"daemon_status": status_unavailable},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_raises",
                {"daemon_status": status_raises},
                "DAEMON_STATUS_UNREADABLE",
            ),
            (
                "daemon_status_not_a_dict",
                {"daemon_status": lambda _port, _key: "not-a-status"},
                "DAEMON_STATUS_UNREADABLE",
            ),
        )
        target_codes = {
            "CONFIG_PROBE_FAILED",
            "CONFIG_UNREADABLE",
            "CONFIG_MISMATCH",
            "DAEMON_STATUS_UNREADABLE",
        }
        for name, overrides, expected_code in cases:
            with self.subTest(name=name):
                payload, exit_code = self.execute(**overrides)
                self.assertEqual(exit_code, 1)
                relevant = [
                    item
                    for item in payload["findings"]
                    if item["code"] in target_codes
                ]
                self.assertIn(expected_code, [item["code"] for item in relevant])
                for item in relevant:
                    self.assertIsInstance(item.get("remedy"), str)
                    self.assertTrue(item["remedy"].strip(), item)

    def test_well_formed_non_null_coordination_snapshot_is_clean(self) -> None:
        status = clean_status(captured=100.0)
        status["coordination"]["active"] = {
            "lease_id": "lease",
            "session": "session",
            "granted_at_monotonic": 10.0,
            "expires_at_monotonic": 110.0,
        }
        status["coordination"]["queue"] = [
            {
                "ticket": "ticket",
                "session": "queued-session",
                "created_at_monotonic": 20.0,
                "touched_at_monotonic": 30.0,
            }
        ]
        payload, exit_code = self.execute(daemon_status=lambda _port, _key: status)
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.codes(payload), ["DAEMON_STATUS_OK"])

    def test_public_coordination_fault_is_distinct_fail_finding(self) -> None:
        status = clean_status()
        status["coordination"]["claimable"] = False
        status["coordination"]["audit_fault"] = public_audit_fault()
        payload, exit_code = self.execute(daemon_status=lambda _port, _key: status)

        self.assertEqual(exit_code, 1)
        findings = [
            item
            for item in payload["findings"]
            if item["code"] == "COORDINATION_AUDIT_FAULT"
        ]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], "FAIL")
        self.assertEqual(findings[0]["fault_id"], "fault-1")
        self.assertEqual(findings[0]["operation"], "grant")
        self.assertEqual(findings[0]["phase"], "audit_failed")
        self.assertNotIn("lease_token", repr(findings))

    def test_operation_tombstone_saturation_is_public_fail_finding(self) -> None:
        status = clean_status()
        status["coordination"]["operation_tombstones"] = {
            "count": 128,
            "capacity": 128,
            "saturated": True,
        }

        payload, exit_code = self.execute(daemon_status=lambda _port, _key: status)

        self.assertEqual(exit_code, 1)
        findings = [
            item
            for item in payload["findings"]
            if item["code"] == "OPERATION_TOMBSTONES_SATURATED"
        ]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], "FAIL")
        self.assertEqual(findings[0]["count"], 128)
        self.assertEqual(findings[0]["capacity"], 128)
        self.assertNotIn("session", repr(findings))

    def test_malformed_nested_coordination_status_is_unreadable(self) -> None:
        variants: list[dict[str, object]] = []
        bad_cleanup = clean_status()
        bad_cleanup["coordination"]["cleanup_workers"]["active"] = True
        variants.append(bad_cleanup)
        bad_lease = clean_status()
        bad_lease["coordination"]["active"] = {
            "lease_id": "lease",
            "session": "session",
            "granted_at_monotonic": 1.0,
        }
        variants.append(bad_lease)
        bad_ticket = clean_status()
        bad_ticket["coordination"]["queue"] = [
            {
                "ticket": "ticket",
                "session": "",
                "created_at_monotonic": 1.0,
                "touched_at_monotonic": 2.0,
            }
        ]
        variants.append(bad_ticket)
        bad_workers = clean_status()
        bad_workers["coordination"]["cleanup_workers"] = {
            "capacity": 4,
            "active": 5,
            "saturated": 0,
        }
        variants.append(bad_workers)
        for index, status in enumerate(variants):
            with self.subTest(index=index):
                payload, exit_code = self.execute(
                    daemon_status=lambda _port, _key, status=status: status
                )
                self.assertEqual(exit_code, 1)
                self.assertIn("DAEMON_STATUS_UNREADABLE", self.codes(payload))

    def test_stale_lease_and_ticket_are_distinct_findings(self) -> None:
        status = clean_status(captured=500.0)
        status["coordination"] = {
            "revision": 1,
            "captured_at_monotonic": 500.0,
            "active": {
                "lease_id": "lease",
                "session": "session",
                "granted_at_monotonic": 100.0,
                "expires_at_monotonic": 499.0,
            },
            "releasing": None,
            "granting": None,
            "handoff_pending": False,
            "claimable": True,
            "audit_fault": None,
            "operation_tombstones": {"count": 0, "capacity": 128, "saturated": False},
            "queue": [
                {
                    "ticket": "ticket",
                    "session": "session",
                    "created_at_monotonic": 100.0,
                    "touched_at_monotonic": 379.0,
                }
            ],
            "cleanup_workers": {"capacity": 4, "active": 0, "saturated": 0},
        }
        payload, exit_code = self.execute(daemon_status=lambda port, keyfile: status)
        self.assertEqual(exit_code, 1)
        self.assertIn("LEASE_STALE", self.codes(payload))
        self.assertIn("TICKET_STALE", self.codes(payload))

    def test_retail_is_warn_normally_and_fail_when_clean_is_required(self) -> None:
        def snapshot(names: list[str]) -> dict[str, object]:
            if "DayZ_BE.exe" in names:
                return {
                    "known": True,
                    "processes": [
                        {"pid": 42, "name": "DayZ_x64.exe"},
                        {"pid": 41, "name": "DayZ_BE.exe"},
                    ],
                }
            return {"known": True, "processes": []}

        normal, normal_exit = self.execute(process_snapshot=snapshot)
        strict, strict_exit = self.execute(process_snapshot=snapshot, require_clean=True)
        self.assertEqual((normal_exit, normal["ok"]), (0, True))
        self.assertEqual((strict_exit, strict["ok"]), (1, False))
        self.assertEqual(normal["findings"][0]["code"], "DAEMON_STATUS_OK")
        self.assertEqual(normal["findings"][1]["code"], "RETAIL_MANUAL_CLOSE_REQUIRED")
        self.assertEqual(normal["findings"][1]["severity"], "WARN")
        self.assertEqual(strict["findings"][1]["severity"], "FAIL")
        self.assertEqual(normal["findings"][1]["processes"][0]["pid"], 41)
        self.assertNotIn("PROCESS_UNREGISTERED", self.codes(normal))

    def test_unknown_toolhelp_snapshot_is_never_clean(self) -> None:
        payload, exit_code = self.execute(
            process_snapshot=lambda names: {"known": False, "processes": []}
        )
        self.assertEqual(exit_code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("PROCESS_SCAN_FAILED", self.codes(payload))

    def test_undecodable_process_output_is_decode_failed_not_process_scan(self) -> None:
        module = self.require_doctor()
        undecodable = UnicodeDecodeError("cp1252", b"\xa2", 0, 1, "ordinal not in range")

        def boom_listener(_port: int) -> int | None:
            raise undecodable

        payload, exit_code = self.execute(listener_pid=boom_listener)
        self.assertEqual(exit_code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("PROCESS_SCAN_DECODE_FAILED", self.codes(payload))
        self.assertNotIn("PROCESS_SCAN_FAILED", self.codes(payload))

        class _BytesResult:
            returncode = 0
            stdout = b"ok \xa2 end"
            stderr = b""

        with patch.object(module.subprocess, "run", return_value=_BytesResult()):
            code, text = module._run_command(["netstat"])
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("ok "))
        self.assertIn("end", text)

    def test_listener_pid_from_netstat_bytes_replaces_undecodable_and_returns_pid(self) -> None:
        if os.name != "nt":
            self.skipTest("netstat listener parse is Windows-only")
        module = self.require_doctor()

        class _NetstatResult:
            returncode = 0
            stdout = (
                b"Active \xa2 Connections\r\n"
                b"  TCP    127.0.0.1:8765         0.0.0.0:0              LISTENING       4242\r\n"
            )
            stderr = b""

        with patch.object(module.subprocess, "run", return_value=_NetstatResult()):
            pid = module._listener_pid_from_netstat_bytes(8765)
        self.assertEqual(pid, 4242)

    def test_live_diag_without_strong_run_record_is_process_unregistered(self) -> None:
        def snapshot(names: list[str]) -> dict[str, object]:
            if "DayZDiag_x64.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 900, "name": "DayZDiag_x64.exe"}],
                }
            return {"known": True, "processes": []}

        payload, exit_code = self.execute(process_snapshot=snapshot)
        self.assertEqual(exit_code, 1)
        self.assertIn("PROCESS_UNREGISTERED", self.codes(payload))

    def test_registered_run_is_revalidated_and_mismatch_is_not_unregistered(self) -> None:
        record = self.write_run()

        def snapshot(names: list[str]) -> dict[str, object]:
            if "DayZDiag_x64.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 900, "name": "DayZDiag_x64.exe"}],
                }
            return {"known": True, "processes": []}

        clean, clean_exit = self.execute(
            process_snapshot=snapshot,
            process_identity=lambda pid: {**record, "identity_complete": True},
        )
        self.assertEqual((clean_exit, self.codes(clean)), (0, ["DAEMON_STATUS_OK"]))

        mismatch, mismatch_exit = self.execute(
            process_snapshot=snapshot,
            process_identity=lambda pid: {
                **record,
                "identity_complete": True,
                "command_line_sha256": "c" * 64,
            },
        )
        self.assertEqual(mismatch_exit, 1)
        self.assertIn("RUN_IDENTITY_MISMATCH", self.codes(mismatch))
        self.assertNotIn("PROCESS_UNREGISTERED", self.codes(mismatch))

    def test_legacy_process_identity_is_reported_without_native_guard_match(self) -> None:
        self.write_run(identity_scheme=None)

        def snapshot(names: list[str]) -> dict[str, object]:
            if "DayZDiag_x64.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 900, "name": "DayZDiag_x64.exe"}],
                }
            return {"known": True, "processes": []}

        def identity_must_not_run(_pid: int) -> dict[str, object]:
            raise AssertionError("legacy identity must not reach native matching")

        payload, exit_code = self.execute(
            process_snapshot=snapshot,
            process_identity=identity_must_not_run,
        )

        self.assertEqual(exit_code, 1)
        self.assertIn("LEGACY_PROCESS_IDENTITY_SCHEME", self.codes(payload))
        self.assertNotIn("RUN_IDENTITY_MISMATCH", self.codes(payload))
        self.assertNotIn("PROCESS_SCAN_FAILED", self.codes(payload))

    def test_absent_registered_process_is_run_stale(self) -> None:
        self.write_run()
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        self.assertIn("RUN_STALE", self.codes(payload))
        self.assertNotIn("PROCESS_UNREGISTERED", self.codes(payload))

    def test_empty_unreconciled_run_is_stale_until_explicit_admin_resolution(self) -> None:
        run = {
            "run_id": "run-empty",
            "owner_session_id": None,
            "owner_lease_id": None,
            "state": "UNRECONCILED",
            "label": "fixture",
            "mod": "@Fixture",
            "profiles": "profiles",
            "mission": "mission",
            "processes": [],
        }
        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": [run]}), encoding="utf-8"
        )
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        stale = [item for item in payload["findings"] if item["code"] == "RUN_STALE"]
        self.assertEqual(stale, [{"code": "RUN_STALE", "severity": "FAIL", "run_id": "run-empty"}])

    def test_empty_transitional_or_running_run_is_stale(self) -> None:
        for state in ("STARTING", "STOPPING", "RUNNING"):
            with self.subTest(state=state):
                run = {
                    "run_id": f"run-{state.casefold()}",
                    "owner_session_id": "session" if state == "RUNNING" else None,
                    "owner_lease_id": "lease" if state == "RUNNING" else None,
                    "state": state,
                    "label": "fixture",
                    "mod": "@Fixture",
                    "profiles": "profiles",
                    "mission": "mission",
                    "processes": [],
                }
                (self.runtime / "runs.json").write_text(
                    json.dumps({"version": 1, "runs": [run]}), encoding="utf-8"
                )
                payload, exit_code = self.execute()
                self.assertEqual(exit_code, 1)
                self.assertIn("RUN_STALE", self.codes(payload))

    def test_duplicate_live_pid_in_two_runs_is_identity_mismatch(self) -> None:
        record = self.write_run()
        first = json.loads((self.runtime / "runs.json").read_text(encoding="utf-8"))["runs"][0]
        second = {**first, "run_id": "run-2"}
        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": [first, second]}), encoding="utf-8"
        )

        def snapshot(names: list[str]) -> dict[str, object]:
            if "DayZDiag_x64.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 900, "name": "DayZDiag_x64.exe"}],
                }
            return {"known": True, "processes": []}

        payload, exit_code = self.execute(
            process_snapshot=snapshot,
            process_identity=lambda pid: {**record, "identity_complete": True},
        )
        self.assertEqual(exit_code, 1)
        mismatch = [
            item for item in payload["findings"] if item["code"] == "RUN_IDENTITY_MISMATCH"
        ]
        self.assertEqual(mismatch[0]["pid"], 900)
        self.assertEqual(mismatch[0]["run_ids"], ["run-1", "run-2"])

    def test_invalid_manifest_is_run_manifest_unreadable(self) -> None:
        (self.runtime / "runs.json").write_text("not-json", encoding="utf-8")
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        self.assertIn("RUN_MANIFEST_UNREADABLE", self.codes(payload))

    def test_preprune_backup_slots_exhausted_is_reported_only_when_full(self) -> None:
        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": []}), encoding="utf-8"
        )
        base = self.runtime / "runs.json.bak-preprune"
        base.write_bytes(b"slot-1\n")
        for index in range(2, 11):
            (self.runtime / f"runs.json.bak-preprune.{index}").write_bytes(
                f"slot-{index}\n".encode("utf-8")
            )

        full, full_exit = self.execute()
        self.assertEqual(full_exit, 1)
        exhausted = [
            item
            for item in full["findings"]
            if item["code"] == "RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED"
        ]
        self.assertEqual(len(exhausted), 1)
        self.assertEqual(exhausted[0]["severity"], "FAIL")
        self.assertEqual(exhausted[0]["slots"], 10)
        self.assertEqual(Path(exhausted[0]["path"]).resolve(), base.resolve())

        (self.runtime / "runs.json.bak-preprune.10").unlink()
        free, free_exit = self.execute()
        self.assertEqual(free_exit, 0)
        self.assertNotIn("RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED", self.codes(free))

    def _readable_preprune_slots(self, count: int) -> list[Path]:
        empty = json.dumps({"version": 1, "runs": []})
        (self.runtime / "runs.json").write_text(empty, encoding="utf-8")
        slots = [self.runtime / "runs.json.bak-preprune"] + [
            self.runtime / f"runs.json.bak-preprune.{index}" for index in range(2, 11)
        ]
        for slot in slots[:count]:
            slot.write_text(empty, encoding="utf-8")
        return slots

    def _exhausted(self, payload: dict[str, object]) -> list[dict[str, object]]:
        return [
            item
            for item in payload["findings"]
            if item["code"] == "RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED"
        ]

    def test_ten_readable_preprune_backups_are_not_a_finding(self) -> None:
        self._readable_preprune_slots(10)

        payload, exit_code = self.execute()

        self.assertEqual(exit_code, 0)
        self.assertNotIn("RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED", self.codes(payload))

    def test_full_preprune_slots_name_the_first_unreadable_file(self) -> None:
        slots = self._readable_preprune_slots(10)
        slots[3].write_text("{", encoding="utf-8")

        payload, exit_code = self.execute()

        self.assertEqual(exit_code, 1)
        exhausted = self._exhausted(payload)
        self.assertEqual(len(exhausted), 1)
        self.assertEqual(exhausted[0]["severity"], "FAIL")
        self.assertEqual(exhausted[0]["slots"], 10)
        self.assertEqual(Path(exhausted[0]["path"]).resolve(), slots[3].resolve())

        slots[3].write_text(json.dumps({"version": 1, "runs": []}), encoding="utf-8")
        targets = self.runtime / "runs.json.bak-preprune.targets"
        targets.write_text(json.dumps({"version": 1}), encoding="utf-8")

        payload, exit_code = self.execute()

        self.assertEqual(exit_code, 1)
        exhausted = self._exhausted(payload)
        self.assertEqual(len(exhausted), 1)
        self.assertEqual(Path(exhausted[0]["path"]).resolve(), targets.resolve())

    def test_nine_preprune_backups_are_not_a_finding_even_one_unreadable(self) -> None:
        slots = self._readable_preprune_slots(9)
        slots[3].write_text("{", encoding="utf-8")
        (self.runtime / "runs.json.bak-preprune.targets").write_text("{", encoding="utf-8")

        payload, exit_code = self.execute()

        self.assertEqual(exit_code, 0)
        self.assertNotIn("RUN_PREPRUNE_BACKUP_SLOTS_EXHAUSTED", self.codes(payload))

    def _hex_backup_dir(self, index: int) -> Path:
        backups = self.runtime / "lifecycle-recovery-faults" / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        directory = backups / f"{index:064x}"
        directory.mkdir()
        return directory

    def test_fb_160e_manifest_backup_retention_stalled_for_blocker(self) -> None:
        (self.runtime / "lifecycle-recovery-faults" / "stray-child").mkdir(
            parents=True
        )
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        stalled = [
            item
            for item in payload["findings"]
            if item["code"] == "MANIFEST_BACKUP_RETENTION_STALLED"
        ]
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["severity"], "WARN")
        self.assertEqual(stalled[0]["blocker"], "unexpected_child")
        self.assertEqual(stalled[0]["count"], 0)
        self.assertEqual(payload["summary"]["fail"], 0)
        self.assertGreaterEqual(payload["summary"]["warn"], 1)

    def test_fb_160e_manifest_backup_retention_stalled_when_count_exceeds_twice_retain(
        self,
    ) -> None:
        for index in range(5):
            self._hex_backup_dir(index)
        with patch(
            "dayz_mcp.runtime_state.MANIFEST_BACKUP_RETAIN", 2, create=True
        ):
            payload, exit_code = self.execute()
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        stalled = [
            item
            for item in payload["findings"]
            if item["code"] == "MANIFEST_BACKUP_RETENTION_STALLED"
        ]
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["severity"], "WARN")
        self.assertEqual(stalled[0]["count"], 5)
        self.assertEqual(stalled[0]["retain"], 2)
        self.assertIsNone(stalled[0]["blocker"])

    def test_fb_160e_manifest_backup_retention_stalled_absent_for_healthy_or_missing(
        self,
    ) -> None:
        missing, missing_exit = self.execute()
        self.assertEqual(missing_exit, 0)
        self.assertNotIn("MANIFEST_BACKUP_RETENTION_STALLED", self.codes(missing))

        self._hex_backup_dir(1)
        healthy, healthy_exit = self.execute()
        self.assertEqual(healthy_exit, 0)
        self.assertTrue(healthy["ok"])
        self.assertNotIn("MANIFEST_BACKUP_RETENTION_STALLED", self.codes(healthy))

    def test_fb_160e_manifest_backup_retention_stalled_keeps_ok_and_exit_in_normal_mode(
        self,
    ) -> None:
        (self.runtime / "lifecycle-recovery-faults" / "stray-child").mkdir(
            parents=True
        )
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["fail"], 0)
        self.assertIn("MANIFEST_BACKUP_RETENTION_STALLED", self.codes(payload))
        self.assertIn("DAEMON_STATUS_OK", self.codes(payload))

    def test_fb_160e_retention_status_failure_is_reported_not_silent(self) -> None:
        module = self.require_doctor()
        with patch.object(
            module.LifecycleRecoveryFaultStore,
            "manifest_backup_retention_status",
            side_effect=RuntimeError("boom"),
        ):
            payload, exit_code = self.execute()
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["ok"])
        stalled = [
            item
            for item in payload["findings"]
            if item["code"] == "MANIFEST_BACKUP_RETENTION_STALLED"
        ]
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["severity"], "WARN")
        self.assertEqual(stalled[0]["blocker"], "status_failed")

    def test_active_blind_kill_is_reported_and_backup_is_ignored(self) -> None:
        active = self.scan_root / "Active" / "dayz-test.ps1"
        backup = self.scan_root / "_BACKUPS" / "dayz-test.ps1"
        active.parent.mkdir()
        backup.parent.mkdir()
        active.write_text("Get-Process DayZ | Stop-Process -Force\n", encoding="utf-8")
        backup.write_text("Stop-Process -Id 123\n", encoding="utf-8")
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        findings = [
            item for item in payload["findings"] if item["code"] == "LEGACY_BLIND_KILL"
        ]
        self.assertEqual(len(findings), 1)
        self.assertEqual(Path(findings[0]["path"]), active.resolve())
        self.assertEqual(findings[0]["line"], 1)

    def test_findings_are_deterministic_and_do_not_leak_secrets(self) -> None:
        secret = "DO_NOT_PRINT_THIS_KEY"
        payload, exit_code = self.execute(
            daemon_status=lambda port, keyfile: (_ for _ in ()).throw(OSError(secret)),
        )
        rendered = self.require_doctor().render_json(payload)
        self.assertEqual(exit_code, 1)
        self.assertNotIn(secret, rendered)
        self.assertNotIn("lease_token", rendered)
        order = [
            (item["code"], item.get("path", ""), item.get("pid", 0))
            for item in payload["findings"]
        ]
        self.assertEqual(order, sorted(order))

    def test_total_internal_failure_has_stable_exit_two(self) -> None:
        payload, exit_code = self.execute(
            claude_config=lambda: (_ for _ in ()).throw(RuntimeError("sensitive"))
        )
        self.assertEqual(exit_code, 2)
        # 88c2 part 3: the failure names its check and exception class, never
        # the exception's message.
        self.assertEqual(
            payload,
            {
                "ok": False,
                "error": "diagnostic_failure",
                "failed_check": "registrations",
                "exception_class": "RuntimeError",
                "findings": [],
                "summary": {"fail": 0, "warn": 0},
            },
        )
        self.assertNotIn("sensitive", self.require_doctor().render_json(payload))

    def test_doctor_source_has_no_mutating_process_or_admin_path(self) -> None:
        module = self.require_doctor()
        source = Path(module.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "kill_pid",
            "try_reclaim",
            ".terminate(",
            "subprocess.Popen",
            '"/admin/',
            '"/lifecycle/',
        ):
            self.assertNotIn(forbidden, source)

    def test_installer_contains_exact_dual_client_registration_contract(self) -> None:
        script = (_TOOLS_DIR / "install-mcp.ps1").read_text(encoding="utf-8")
        self.assertIn(
            "$claudeArgs = $serverArgs + @('--client-platform','claude')", script
        )
        self.assertIn(
            "$codexArgs  = $serverArgs + @('--client-platform','codex')", script
        )
        self.assertIn("install_mcp.py", script)
        self.assertIn("'--register'", script)
        self.assertIn("Submit-DayZMcpRegistration -Python $VenvPython", script)
        self.assertNotIn("& claude mcp add", script)
        self.assertNotIn("& claude mcp remove", script)
        self.assertNotIn("mcp remove", script)
        self.assertIn("function Test-ClaudeRegistration", script)
        self.assertIn("function Test-CodexRegistration", script)
        self.assertIn("function Test-CodexJsonShape", script)
        self.assertNotIn("$effectiveClaude.Contains($KeyFile)", script)
        self.assertNotIn("[Array]::IndexOf", script)

    def test_t11_crash_reporter_snapshot_scopes_stale_and_scan_failed(self) -> None:
        reporter = {
            "pid": 40784,
            "creation_time_utc": "2026-07-15T00:01:00.0000000Z",
            "executable_sha256": "a" * 64,
            "command_line_sha256": "b" * 64,
            "role": "crash_reporter",
            "identity_scheme": "psutil-argv-v2",
        }
        run = {
            "run_id": "run-1",
            "owner_session_id": None,
            "owner_lease_id": None,
            "state": "RUNNING_IDLE",
            "label": "fixture",
            "mod": "@Fixture",
            "profiles": "profiles",
            "mission": "mission",
            "processes": [reporter],
        }
        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": [run]}), encoding="utf-8"
        )

        def live_snapshot(names: list[str]) -> dict[str, object]:
            if "CrashReporter.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 40784, "name": "CrashReporter.exe"}],
                }
            return {"known": True, "processes": []}

        payload, _exit_code = self.execute(
            process_snapshot=live_snapshot,
            process_identity=lambda pid: {**reporter, "identity_complete": True},
        )
        stale = [
            item
            for item in payload["findings"]
            if item["code"] == "RUN_STALE" and item.get("pid") == 40784
        ]
        self.assertEqual(stale, [])

        payload, _exit_code = self.execute(
            process_snapshot=lambda names: {"known": True, "processes": []},
            process_identity=lambda pid: {**reporter, "identity_complete": True},
        )
        stale = [
            item
            for item in payload["findings"]
            if item["code"] == "RUN_STALE" and item.get("pid") == 40784
        ]
        self.assertEqual(len(stale), 1)

        def failed_crash(names: list[str]) -> dict[str, object]:
            if "CrashReporter.exe" in names:
                return {"known": False, "processes": []}
            return {"known": True, "processes": []}

        payload, _exit_code = self.execute(
            process_snapshot=failed_crash,
            process_identity=lambda pid: {**reporter, "identity_complete": True},
        )
        scan_failed = [
            item
            for item in payload["findings"]
            if item["code"] == "PROCESS_SCAN_FAILED"
            and item.get("scope") == "crash_reporter"
        ]
        self.assertEqual(len(scan_failed), 1)
        stale = [
            item
            for item in payload["findings"]
            if item["code"] == "RUN_STALE" and item.get("pid") == 40784
        ]
        self.assertEqual(stale, [])

        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": []}), encoding="utf-8"
        )

        def unregistered(names: list[str]) -> dict[str, object]:
            if "CrashReporter.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 40784, "name": "CrashReporter.exe"}],
                }
            return {"known": True, "processes": []}

        payload, _exit_code = self.execute(process_snapshot=unregistered)
        self.assertNotIn("PROCESS_UNREGISTERED", self.codes(payload))
        self.assertNotIn(
            40784,
            [
                item.get("pid")
                for item in payload["findings"]
                if item["code"] in {"PROCESS_UNREGISTERED", "RUN_STALE"}
            ],
        )

    def test_t22_crash_reporter_unknown_snapshot_and_identity_mismatch(self) -> None:
        reporter = {
            "pid": 40784,
            "creation_time_utc": "2026-07-15T00:01:00.0000000Z",
            "executable_sha256": "a" * 64,
            "command_line_sha256": "b" * 64,
            "role": "crash_reporter",
            "identity_scheme": "psutil-argv-v2",
        }
        run = {
            "run_id": "run-1",
            "owner_session_id": None,
            "owner_lease_id": None,
            "state": "RUNNING_IDLE",
            "label": "fixture",
            "mod": "@Fixture",
            "profiles": "profiles",
            "mission": "mission",
            "processes": [reporter],
        }
        (self.runtime / "runs.json").write_text(
            json.dumps({"version": 1, "runs": [run]}), encoding="utf-8"
        )

        def failed_crash(names: list[str]) -> dict[str, object]:
            if "CrashReporter.exe" in names:
                return {"known": False, "processes": []}
            return {"known": True, "processes": []}

        payload, _exit_code = self.execute(
            process_snapshot=failed_crash,
            process_identity=lambda pid: {**reporter, "identity_complete": True},
        )
        self.assertNotEqual(payload.get("error"), "diagnostic_failure")
        scan_failed = [
            item
            for item in payload["findings"]
            if item["code"] == "PROCESS_SCAN_FAILED"
            and item.get("scope") == "crash_reporter"
        ]
        self.assertEqual(len(scan_failed), 1)
        stale = [
            item
            for item in payload["findings"]
            if item["code"] == "RUN_STALE" and item.get("pid") == 40784
        ]
        self.assertEqual(stale, [])

        def live_snapshot(names: list[str]) -> dict[str, object]:
            if "CrashReporter.exe" in names:
                return {
                    "known": True,
                    "processes": [{"pid": 40784, "name": "CrashReporter.exe"}],
                }
            return {"known": True, "processes": []}

        other = {
            **reporter,
            "identity_complete": True,
            "creation_time_utc": "2099-01-01T00:00:00.0000000Z",
        }
        payload, _exit_code = self.execute(
            process_snapshot=live_snapshot,
            process_identity=lambda pid: dict(other),
        )
        mismatch = [
            item
            for item in payload["findings"]
            if item["code"] == "RUN_IDENTITY_MISMATCH" and item.get("pid") == 40784
        ]
        self.assertEqual(len(mismatch), 1)


class ConfigEmbeddedRemedyTransactionTest(unittest.TestCase):
    """The CONFIG_EMBEDDED remedy, checked against the registration transaction."""

    class _Provider:
        def __init__(self, states: dict[str, object]) -> None:
            self.states = dict(states)

        def get(self, role: str):
            return self.states.get(role)

        def remove(self, role: str) -> None:
            self.states[role] = None

        def add(self, role: str, spec: object) -> None:
            self.states[role] = spec

    def setUp(self) -> None:
        import install_mcp as installer

        self.installer = installer
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.journal = Path(self.temporary.name) / "registration-transaction"

    def _spec(self, *options: str):
        return self.installer.RegistrationSpec(
            command=Path(r"C:\new\python.exe"),
            arguments=(
                "-m",
                "dayz_mcp",
                *options,
                "--keyfile",
                r"C:\DayZ MCP\shared.key",
                "--port",
                "8765",
                "--client-platform",
                "claude",
            ),
        )

    def test_an_embedded_entry_is_refused_by_the_registration_transaction(self) -> None:
        embedded = self._spec("--embedded")
        desired = self._spec("--client")
        provider = self._Provider({"CLAUDE": embedded})
        with self.assertRaises(self.installer.InstallerContractError) as raised:
            self.installer.register_transaction(
                provider, {"CLAUDE": desired}, journal_root=self.journal
            )
        self.assertEqual(raised.exception.code, "registration_would_drop_options")
        self.assertIn("CLAUDE:--embedded", str(raised.exception))
        self.assertEqual(provider.states, {"CLAUDE": embedded})

    def test_the_same_entry_without_a_previous_one_is_registered(self) -> None:
        desired = self._spec("--client")
        provider = self._Provider({"CLAUDE": None})
        self.installer.register_transaction(
            provider, {"CLAUDE": desired}, journal_root=self.journal
        )
        self.assertEqual(provider.states, {"CLAUDE": desired})

    def test_an_entry_that_only_misses_client_is_rewritten(self) -> None:
        previous = self._spec()
        desired = self._spec("--client")
        provider = self._Provider({"CLAUDE": previous})
        self.installer.register_transaction(
            provider, {"CLAUDE": desired}, journal_root=self.journal
        )
        self.assertEqual(provider.states, {"CLAUDE": desired})


class NativeBundleExternalsTests(unittest.TestCase):
    def test_all_matching_externals_emit_ok_finding(self) -> None:
        if doctor is None:
            self.skipTest("dayz_mcp.doctor unavailable")
        entries = [
            {
                "kind": "external",
                "path": r"C:\ext\one.dll",
                "size": 10,
                "sha256": "aa" * 32,
            },
            {
                "kind": "external",
                "path": r"C:\ext\two.dll",
                "size": 20,
                "sha256": "bb" * 32,
            },
            {
                "kind": "bundle",
                "path": "runtime/python.exe",
                "size": 5,
                "sha256": "cc" * 32,
            },
        ]
        table = {
            entries[0]["path"]: (10, "aa" * 32),
            entries[1]["path"]: (20, "bb" * 32),
        }

        def stat_ok(path: str) -> tuple[int, str] | None:
            return table.get(str(path))

        findings = doctor.check_native_bundle_externals(entries, stat=stat_ok)
        self.assertEqual([item["code"] for item in findings], ["NATIVE_BUNDLE_EXTERNALS_OK"])
        self.assertEqual(findings[0]["severity"], "INFO")
        self.assertEqual(findings[0]["checked"], 2)

    def test_size_drift_emits_fail_with_remediation(self) -> None:
        if doctor is None:
            self.skipTest("dayz_mcp.doctor unavailable")
        entries = [
            {
                "kind": "external",
                "path": r"C:\ext\one.dll",
                "size": 10,
                "sha256": "aa" * 32,
            },
            {
                "kind": "external",
                "path": r"C:\ext\two.dll",
                "size": 20,
                "sha256": "bb" * 32,
            },
        ]
        table = {
            entries[0]["path"]: (10, "aa" * 32),
            entries[1]["path"]: (20, "bb" * 32),
        }

        def stat_drift(path: str) -> tuple[int, str] | None:
            if str(path) == entries[0]["path"]:
                return (11, "aa" * 32)
            return table.get(str(path))

        findings = doctor.check_native_bundle_externals(entries, stat=stat_drift)
        drift = next(
            item for item in findings if item["code"] == "NATIVE_BUNDLE_EXTERNAL_DRIFT"
        )
        self.assertEqual(drift["severity"], "FAIL")
        self.assertIn(entries[0]["path"], drift["drifted"])
        # c9aa: rollback-last then install fails once a replace has run. From tools/,
        # "python tools/build_native_launcher.py" names a file that is not there.
        self.assertEqual(
            drift["remediation"],
            "From tools/, renew the native bundle: "
            "python build_native_launcher.py --offline --verify-reproducible, then "
            "python -m dayz_mcp.launcher_registry_update replace-dayz-test-v1 "
            "--expected-sha256 <sha256 of the current tools/approved-launchers.json>.",
        )

    def test_missing_external_is_reported_not_bundle_entries(self) -> None:
        if doctor is None:
            self.skipTest("dayz_mcp.doctor unavailable")
        entries = [
            {
                "kind": "external",
                "path": r"C:\ext\one.dll",
                "size": 10,
                "sha256": "aa" * 32,
            },
            {
                "kind": "external",
                "path": r"C:\ext\two.dll",
                "size": 20,
                "sha256": "bb" * 32,
            },
            {
                "kind": "bundle",
                "path": "runtime/python.exe",
                "size": 5,
                "sha256": "cc" * 32,
            },
        ]
        table = {
            entries[0]["path"]: (10, "aa" * 32),
            entries[1]["path"]: (20, "bb" * 32),
        }

        def stat_missing(path: str) -> tuple[int, str] | None:
            if str(path) == entries[1]["path"]:
                return None
            return table.get(str(path))

        findings = doctor.check_native_bundle_externals(entries, stat=stat_missing)
        drift = next(
            item for item in findings if item["code"] == "NATIVE_BUNDLE_EXTERNAL_DRIFT"
        )
        self.assertIn(entries[1]["path"], drift["drifted"])
        self.assertNotIn(entries[2]["path"], drift["drifted"])


if __name__ == "__main__":
    unittest.main()


class NativeBundleClosureWiringTests(unittest.TestCase):
    """The closure check runs only for sources that name a launcher (ronda 2, orquestador).

    Injected sources default to ``native_launcher_id=None`` so a synthetic diagnosis never
    opens the host's real registry; ``default_sources`` names ``dayz-test-v1``.
    """

    def test_sources_without_launcher_id_add_no_finding(self) -> None:
        if doctor is None:
            self.skipTest("dayz_mcp.doctor unavailable")
        from types import SimpleNamespace

        findings: list[dict[str, object]] = []
        doctor._check_native_bundle_closure(SimpleNamespace(native_launcher_id=None), findings)
        self.assertEqual([], findings)

    def test_unreadable_launcher_is_a_single_warn_finding(self) -> None:
        if doctor is None:
            self.skipTest("dayz_mcp.doctor unavailable")
        from types import SimpleNamespace
        from unittest import mock

        import dayz_mcp.launcher_registry as registry

        findings: list[dict[str, object]] = []
        with mock.patch.object(registry, "open_approved_launcher", side_effect=OSError("boom")):
            doctor._check_native_bundle_closure(SimpleNamespace(native_launcher_id="dayz-test-v1"), findings)
        self.assertEqual(
            [{"code": "NATIVE_BUNDLE_MANIFEST_UNREADABLE", "severity": "FAIL"}], findings
        )


class ClientStartRefusedDoctorTest(unittest.TestCase):
    """Doctor asks the client's own provenance rule after the registration checks pass."""

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory(prefix="doctor-client-start-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.scan_root = self.root / "launchers"
        self.scan_root.mkdir()
        self.keyfile = self.root / "daemon.key"
        self.keyfile.write_bytes(b"test-fixture-only")
        self.keyfile.chmod(0o600)
        self.launch = str(Path(sys.executable).resolve())
        self.authority_dir = self.runtime / "daemon-authority"
        self.env = {"USERPROFILE": str(self.home), "HOME": str(self.home)}

    def _args(self, platform: str) -> list[str]:
        return [
            "-m",
            "dayz_mcp",
            "--client",
            "--port",
            "8765",
            "--keyfile",
            str(self.keyfile),
            "--idle-timeout",
            "1800.0",
            "--client-platform",
            platform,
        ]

    def _entry(self, platform: str, *, env: object = None) -> dict[str, object]:
        entry: dict[str, object] = {"command": self.launch, "args": self._args(platform)}
        if platform == "claude":
            entry.update(type="stdio", timeout=host_config.CLAUDE_TIMEOUT_MS)
        else:
            entry["tool_timeout_sec"] = host_config.CODEX_TIMEOUT_SECONDS
        if env is not None:
            entry["env"] = env
        return entry

    def _write_claude(self, entry: dict[str, object] | None = None) -> None:
        payload = {"mcpServers": {}}
        if entry is not None:
            payload["mcpServers"] = {"dayz-mcp": entry}
        (self.home / ".claude.json").write_text(json.dumps(payload), encoding="utf-8")

    def _write_codex(self, entry: dict[str, object] | None = None) -> None:
        path = self.home / ".codex" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["[mcp_servers.dayz-mcp]"]
        if entry is not None:
            lines.extend(f"{key} = {json.dumps(value)}" for key, value in entry.items())
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _write_authority_record(
        self, clients: list[str], mutate=None
    ) -> dict[str, object]:
        record = host_config.build_daemon_authority_record(
            server_name="dayz-mcp",
            clients=tuple(clients),
            launch_executable=Path(self.launch),
            client_args={client: tuple(self._args(client)) for client in clients},
        )
        if mutate is not None:
            mutate(record)
        host_config._mkdir_restricted(self.authority_dir)
        payload = (
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        host_config._write_private(self.authority_dir / "daemon-authority.json", payload)
        return record

    def _claude_output(self) -> str:
        args = " ".join(
            f'"{value}"' if " " in value else value for value in self._args("claude")
        )
        return (
            f"dayz-mcp:\n  Type: stdio\n  Command: {self.launch}\n  Args: {args}\n"
        )

    def _codex_output(self) -> str:
        return json.dumps(
            {
                "name": "dayz-mcp",
                "transport": {
                    "type": "stdio",
                    "command": self.launch,
                    "args": self._args("codex"),
                },
            }
        )

    def _daemon_argv(self) -> list[str]:
        return [
            self.launch,
            "-m",
            "dayz_mcp",
            "--daemon",
            "--port",
            "8765",
            "--keyfile",
            str(self.keyfile),
            "--idle-timeout",
            "1800.0",
        ]

    def sources(self, **overrides: object):
        values: dict[str, object] = {
            "claude_config": lambda: (0, self._claude_output()),
            "codex_config": lambda: (0, self._codex_output()),
            "listener_pid": lambda port: 700 if port == 8765 else None,
            "process_argv": lambda pid: (
                self._daemon_argv() if pid == 700 else None
            ),
            "daemon_status": lambda port, keyfile: clean_status(),
            "process_snapshot": lambda names: {"known": True, "processes": []},
            "process_identity": lambda pid: {
                "error": "process_not_found",
                "exit_code": 4,
            },
            "runtime_paths": doctor.RuntimePaths(
                self.runtime,
                self.runtime / "audit",
                self.runtime / "coordination.json",
                self.runtime / "runs.json",
            ),
            "scan_roots": (self.scan_root,),
            "expected_command": self.launch,
            "client_provenance": self._client_provenance(),
        }
        values.update(overrides)
        return doctor.DoctorSources(**values)  # type: ignore[arg-type]

    def _client_provenance(self):
        return lambda: host_config.resolve_daemon_provenance(
            server_name="dayz-mcp", authority_dir=self.authority_dir
        )

    def execute(self, **overrides: object):
        with patch.dict(os.environ, self.env, clear=True):
            return doctor.execute(self.sources(**overrides))

    @staticmethod
    def codes(payload: dict[str, object]) -> list[str]:
        return [item["code"] for item in payload["findings"]]

    def _refused(self, payload: dict[str, object]) -> dict[str, object]:
        found = [
            item
            for item in payload["findings"]
            if item["code"] == "CLIENT_START_REFUSED"
        ]
        self.assertEqual(len(found), 1, payload["findings"])
        return found[0]

    def test_an_entry_env_with_one_variable_is_client_start_refused(self) -> None:
        self._write_claude(self._entry("claude", env={"X": "1"}))
        self._write_codex(self._entry("codex"))
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            self._refused(payload),
            {
                "code": "CLIENT_START_REFUSED",
                "severity": "FAIL",
                "reason": "daemon_provenance_conflict",
                "remedy": "dayz-mcp setup --json",
            },
        )
        self.assertNotIn("X", doctor.render_json(payload))

    def test_both_clients_with_one_env_variable_are_client_start_refused(self) -> None:
        self._write_claude(self._entry("claude"))
        entry = self._entry("codex")
        entry["env"] = {"X": "1"}
        self._write_codex(entry)
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        self.assertEqual(
            self._refused(payload)["reason"], "daemon_provenance_conflict"
        )

    def test_empty_or_absent_env_gives_no_finding(self) -> None:
        for name, claude_env in (("absent", None), ("empty", {})):
            with self.subTest(name=name):
                claude = self._entry("claude", env=claude_env)
                if claude_env is None:
                    claude.pop("env", None)
                self._write_claude(claude)
                self._write_codex(self._entry("codex"))
                payload, exit_code = self.execute()
                self.assertEqual(exit_code, 0)
                self.assertTrue(payload["ok"])
                self.assertEqual(self.codes(payload), ["DAEMON_STATUS_OK"])

    def test_an_entry_with_another_finding_does_not_get_a_second_one(self) -> None:
        self._write_claude(self._entry("claude", env={"X": "1"}))
        self._write_codex(self._entry("codex"))

        def refuse_to_run() -> None:
            raise AssertionError("the client rule must not be asked here")

        payload, exit_code = self.execute(
            claude_config=lambda: (1, ""), client_provenance=refuse_to_run
        )
        self.assertEqual(exit_code, 1)
        self.assertIn("CONFIG_PROBE_FAILED", self.codes(payload))
        self.assertNotIn("CLIENT_START_REFUSED", self.codes(payload))

    def test_an_authority_mismatch_keeps_the_client_rule_out(self) -> None:
        self._write_claude(self._entry("claude", env={"X": "1"}))
        self._write_codex(self._entry("codex"))

        def mismatched(record: dict[str, object]) -> None:
            record["daemon"]["port"] = 19999  # type: ignore[index]

        self._write_authority_record(["claude", "codex"], mismatched)

        def refuse_to_run() -> None:
            raise AssertionError("the client rule must not be asked here")

        payload, exit_code = self.execute(client_provenance=refuse_to_run)
        self.assertEqual(exit_code, 1)
        self.assertIn("DAEMON_AUTHORITY_MISMATCH", self.codes(payload))
        self.assertNotIn("CLIENT_START_REFUSED", self.codes(payload))

    def test_codex_only_without_an_authority_record_is_refused_as_incomplete(self) -> None:
        self._write_codex(self._entry("codex"))
        payload, exit_code = self.execute(
            claude_config=None, claude_expected=False, codex_expected=True
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(
            self._refused(payload),
            {
                "code": "CLIENT_START_REFUSED",
                "severity": "FAIL",
                "reason": "daemon_provenance_incomplete",
                "remedy": "dayz-mcp setup --json",
            },
        )

    def test_codex_only_with_its_authority_record_is_accepted(self) -> None:
        self._write_codex(self._entry("codex"))
        self._write_authority_record(["codex"])
        payload, exit_code = self.execute(
            claude_config=None, claude_expected=False, codex_expected=True
        )
        self.assertEqual(exit_code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(self.codes(payload), ["DAEMON_STATUS_OK"])

    def test_sources_without_the_client_rule_do_not_read_the_configuration(self) -> None:
        self._write_claude(self._entry("claude", env={"X": "1"}))
        self._write_codex(self._entry("codex"))
        payload, exit_code = self.execute(client_provenance=None)
        self.assertEqual(exit_code, 0)
        self.assertNotIn("CLIENT_START_REFUSED", self.codes(payload))

    def test_default_sources_wires_the_clients_own_rule(self) -> None:
        from types import SimpleNamespace

        self._write_claude(self._entry("claude", env={"X": "1"}))
        local_appdata = self.root / "localappdata"
        (local_appdata / "DayZ_MCP").mkdir(parents=True)
        env = {
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "LOCALAPPDATA": str(local_appdata),
        }
        guard = SimpleNamespace(snapshot=lambda pid: {})
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(doctor, "resolve_pack_dir", return_value=None),
            patch.object(doctor, "default_manifest_path", return_value=None),
            patch.object(doctor, "NativeProcessGuard", return_value=guard),
            patch.object(doctor.shutil, "which", return_value=None),
        ):
            sources = doctor.default_sources(None)
            self.assertIsNotNone(sources.client_provenance)
            with self.assertRaises(host_config.HostConfigError) as caught:
                sources.client_provenance()  # type: ignore[misc]
        self.assertEqual(str(caught.exception), "daemon_provenance_conflict")

    def test_main_without_an_authority_record_and_a_broken_entry_is_client_start_refused(
        self,
    ) -> None:
        from contextlib import redirect_stdout
        from io import StringIO

        from dayz_mcp.instance_context import reset_instance_context_for_tests

        self.addCleanup(reset_instance_context_for_tests)
        self._write_claude(self._entry("claude", env={"X": "1"}))
        self._write_codex(self._entry("codex"))
        local_appdata = self.root / "localappdata"
        local_appdata.mkdir()
        env = {
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "LOCALAPPDATA": str(local_appdata),
        }
        output = StringIO()
        assert doctor is not None
        with patch.dict(os.environ, env, clear=True), redirect_stdout(output):
            exit_code = doctor.main(["--daemon-policy", "normal", "--json"])
        self.assertEqual(exit_code, 2)
        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "ok": False,
                "findings": [
                    {
                        "code": "CLIENT_START_REFUSED",
                        "severity": "FAIL",
                        "reason": "daemon_provenance_conflict",
                        "remedy": "dayz-mcp setup --json",
                    }
                ],
                "summary": {"fail": 1, "warn": 0},
            },
        )

    def test_a_named_instance_remedy_carries_its_instance_flag(self) -> None:
        from dayz_mcp.instance_context import (
            bind_instance_context,
            reset_instance_context_for_tests,
        )

        self.addCleanup(reset_instance_context_for_tests)
        bind_instance_context("demo", replace=True)
        self._write_claude(self._entry("claude", env={"X": "1"}))
        self._write_codex(self._entry("codex"))
        payload, exit_code = self.execute()
        self.assertEqual(exit_code, 1)
        self.assertEqual(
            self._refused(payload)["remedy"],
            "dayz-mcp setup --json --instance demo",
        )


class DoctorRenderHumanTest(unittest.TestCase):
    """render_human prints a finding's reason and remedy under its first line."""

    def render(self, finding: dict[str, object]) -> list[str]:
        assert doctor is not None
        payload: dict[str, object] = {
            "ok": False,
            "summary": {"fail": 1, "warn": 0},
            "findings": [finding],
        }
        return doctor.render_human(payload).splitlines()

    def test_a_finding_with_reason_and_remedy_adds_one_indented_line_each(self) -> None:
        lines = self.render(
            {
                "code": "CLIENT_START_REFUSED",
                "severity": "FAIL",
                "reason": "daemon_provenance_conflict",
                "remedy": "dayz-mcp setup --json",
            }
        )
        self.assertEqual(
            lines,
            [
                "DayZ-MCP doctor: FINDINGS",
                "[FAIL] CLIENT_START_REFUSED",
                "    reason: daemon_provenance_conflict",
                "    remedy: dayz-mcp setup --json",
            ],
        )

    def test_a_text_with_line_breaks_prints_on_a_single_line(self) -> None:
        lines = self.render(
            {
                "code": "CLIENT_START_REFUSED",
                "severity": "FAIL",
                "reason": "first\nsecond",
                "remedy": "run setup\n\nthen retry\r\n",
            }
        )
        self.assertEqual(
            lines[2:],
            [
                "    reason: first second",
                "    remedy: run setup then retry",
            ],
        )

    def test_the_spaces_of_a_path_in_a_remedy_are_kept(self) -> None:
        # A remedy is a command to paste: two spaces in a path are not one.
        remedy = "& 'C:\\My  Folder\\a\u00a0b\\python.exe' -m dayz_mcp.knowledge_pack install"
        lines = self.render(
            {"code": "KNOWLEDGE_PACK_MISSING", "severity": "WARN", "remedy": remedy}
        )
        self.assertEqual(lines[2:], [f"    remedy: {remedy}"])

    def test_empty_text_adds_no_line(self) -> None:
        lines = self.render(
            {"code": "X", "severity": "WARN", "reason": "", "remedy": "  "}
        )
        self.assertEqual(lines, ["DayZ-MCP doctor: FINDINGS", "[WARN] X"])

    def test_config_probe_failed_keeps_its_message_and_gains_the_remedy(self) -> None:
        lines = self.render(
            {
                "code": "CONFIG_PROBE_FAILED",
                "severity": "FAIL",
                "platform": "claude",
                "message": "The CLI probe failed.",
                "remedy": "Run it by hand.",
            }
        )
        self.assertEqual(
            lines[1:],
            [
                "[FAIL] CONFIG_PROBE_FAILED (claude): The CLI probe failed.",
                "    remedy: Run it by hand.",
            ],
        )
