"""How a remedy names this Python, and the one shape of a host-config code."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import doctor, knowledge, knowledge_pack, mcp_supervisor, server  # noqa: E402
from dayz_mcp.instance_context import (  # noqa: E402
    bind_instance_context,
    host_config_code,
    python_command,
    reset_instance_context_for_tests,
)
from tests._tiers import slow_test  # noqa: E402


class HostConfigCodeTest(unittest.TestCase):
    """One definition of the code shape, read the same way everywhere."""

    def test_only_a_code_shaped_text_is_kept(self) -> None:
        self.assertEqual(
            host_config_code(" daemon_provenance_conflict "),
            "daemon_provenance_conflict",
        )
        self.assertEqual(host_config_code("a" * 64), "a" * 64)
        for value in (
            "a" * 65,
            "Not A Code",
            "DAEMON_PROVENANCE_CONFLICT",
            "",
            "   ",
            None,
            ["daemon"],
            42,
        ):
            with self.subTest(value=value):
                self.assertIsNone(host_config_code(value))

    def test_the_supervisor_reads_the_same_shape(self) -> None:
        self.assertEqual(
            mcp_supervisor._answer_error_reason(
                {"error": {"data": {"reason": " daemon_provenance_conflict "}}}
            ),
            "daemon_provenance_conflict",
        )
        self.assertIsNone(
            mcp_supervisor._answer_error_reason(
                {"error": {"data": {"reason": "Not A Code"}}}
            )
        )


class PythonCommandTest(unittest.TestCase):
    """The two forms of python_command(), on Windows and elsewhere."""

    def test_a_windows_path_without_special_characters_runs_as_it_is(self) -> None:
        with patch.object(sys, "platform", "win32"):
            self.assertEqual(
                python_command(r"C:\Python314\python.exe"),
                r"C:\Python314\python.exe",
            )

    def test_a_windows_path_with_a_space_uses_the_call_operator(self) -> None:
        with patch.object(sys, "platform", "win32"):
            self.assertEqual(
                python_command(r"C:\Program Files\Python 314\python.exe"),
                "& 'C:\\Program Files\\Python 314\\python.exe'",
            )

    def test_a_windows_path_with_an_apostrophe_doubles_it(self) -> None:
        with patch.object(sys, "platform", "win32"):
            self.assertEqual(
                python_command(r"C:\Day'z\python.exe"),
                "& 'C:\\Day''z\\python.exe'",
            )

    def test_a_windows_path_with_a_typographic_single_quote_doubles_it(self) -> None:
        with patch.object(sys, "platform", "win32"):
            for quote in "\u2018\u2019\u201a\u201b":
                with self.subTest(quote=quote):
                    path = f"C:\\Day{quote}z\\python.exe"
                    self.assertEqual(
                        python_command(path),
                        f"& 'C:\\Day{quote}{quote}z\\python.exe'",
                    )

    def test_elsewhere_the_path_is_shell_quoted(self) -> None:
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(python_command("/usr/bin/python3"), "/usr/bin/python3")
            self.assertEqual(
                python_command("/opt/my python/bin/python3"),
                "'/opt/my python/bin/python3'",
            )
            self.assertEqual(
                python_command("/opt/day'z/python3"),
                "'/opt/day'\"'\"'z/python3'",
            )

    def test_this_python_by_default(self) -> None:
        self.assertEqual(python_command(), python_command(sys.executable))


def _doctor_finding_remedy(root: Path) -> str:
    missing = root / "missing-pack"
    sources = doctor.DoctorSources(
        claude_config=None,
        codex_config=None,
        listener_pid=lambda port: None,
        process_argv=lambda pid: None,
        daemon_status=lambda port, keyfile: {},
        process_snapshot=lambda names: {"known": True, "processes": []},
        process_identity=lambda pid: {},
        runtime_paths=doctor.RuntimePaths(
            root / "runtime",
            root / "runtime" / "audit",
            root / "runtime" / "coordination.json",
            root / "runtime" / "runs.json",
        ),
        scan_roots=(),
        expected_command="python",
        knowledge_pack_dir=missing,
        knowledge_pack_manifest_path=root / "skills-manifest.json",
    )
    findings: list[dict[str, object]] = []
    doctor._check_knowledge_pack(sources, {}, findings)
    return str(findings[0]["remedy"])


def _start_refusal_lead() -> str:
    return "In PowerShell, run: " if sys.platform == "win32" else "Run: "


def _start_refusal_command(remedy: str) -> str:
    return remedy[len(_start_refusal_lead()):].split(". It says", 1)[0]


def _knowledge_pack_missing_error(root: Path) -> str:
    with patch.dict(os.environ, {"DAYZ_MCP_PACK_DIR": str(root / "missing-pack")}):
        return knowledge._query_unavailable_error(
            root / "knowledge.json", index_missing=True
        )


def _install_command_of(error_text: str) -> str:
    return error_text.split("install with ", 1)[1].split("; next_step=", 1)[0]


def _commands_of_the_three_texts(root: Path) -> dict[str, str]:
    """The command each remedy text names, as the text prints it."""
    start_command = _start_refusal_command(server._start_refusal_remedy())
    doctor_command = _doctor_finding_remedy(root)
    knowledge_command = _install_command_of(_knowledge_pack_missing_error(root))
    return {
        "start_refusal": start_command,
        "doctor_knowledge_pack": doctor_command,
        "knowledge_pack_missing": knowledge_command,
    }


class RemedyTextsTest(unittest.TestCase):
    """The three remedy texts start their command with this Python."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="remedy-texts-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_the_start_refusal_remedy_runs_this_python(self) -> None:
        remedy = server._start_refusal_remedy()
        self.assertTrue(remedy.startswith(_start_refusal_lead()), remedy)
        command = _start_refusal_command(remedy)
        self.assertTrue(command.startswith(python_command() + " -m dayz_mcp.doctor"), command)
        self.assertIn(
            "It says what does not match and how to repair it. "
            "Then restart the MCP client.",
            remedy,
        )

    def test_the_doctor_knowledge_pack_remedy_runs_this_python(self) -> None:
        remedy = _doctor_finding_remedy(self.root)
        self.assertTrue(
            remedy.startswith(python_command() + " -m dayz_mcp.knowledge_pack install"),
            remedy,
        )

    def test_the_knowledge_install_command_runs_this_python(self) -> None:
        with patch.dict(os.environ, {"DAYZ_MCP_PACK_DIR": str(self.root / "missing-pack")}):
            status = knowledge._status(self.root / "knowledge.json")
        self.assertEqual(
            status["install_command"],
            f"{python_command()} -m dayz_mcp.knowledge_pack install",
        )

    def test_the_two_knowledge_pack_errors_run_this_python(self) -> None:
        missing = _knowledge_pack_missing_error(self.root)
        self.assertIn(
            "knowledge_pack_missing: install with "
            f"{python_command()} -m dayz_mcp.knowledge_pack install",
            missing,
        )
        invalid_pack = self.root / "invalid-pack"
        invalid_pack.mkdir()
        with patch.dict(os.environ, {"DAYZ_MCP_PACK_DIR": str(invalid_pack)}):
            invalid = knowledge._query_unavailable_error(
                self.root / "knowledge.json", index_missing=True
            )
        self.assertIn(
            "knowledge_pack_invalid: install with "
            f"{python_command()} -m dayz_mcp.knowledge_pack install",
            invalid,
        )

    def test_a_named_instance_remedy_carries_its_instance_flag(self) -> None:
        bind_instance_context("demo", replace=True)
        self.addCleanup(reset_instance_context_for_tests)
        expected = (
            f"{python_command()} -m dayz_mcp.knowledge_pack install --instance demo"
        )
        self.assertEqual(knowledge_pack.install_command("demo"), expected)
        self.assertEqual(_doctor_finding_remedy(self.root), expected)
        self.assertIn(expected, _knowledge_pack_missing_error(self.root))
        with patch.dict(os.environ, {"DAYZ_MCP_PACK_DIR": str(self.root / "missing-pack")}):
            status = knowledge._status(self.root / "knowledge.json")
        self.assertEqual(status["install_command"], expected)

    def test_texts_do_not_mention_a_path_when_this_python_is_quoted(self) -> None:
        # A path that needs quotes is wrapped once, at the start of the command.
        if sys.platform != "win32":
            self.skipTest("the quoted form is the Windows call operator")
        with patch.object(sys, "executable", r"C:\Program Files\Day'z\python.exe"):
            for name, command in _commands_of_the_three_texts(self.root).items():
                with self.subTest(name=name):
                    self.assertTrue(
                        command.startswith("& 'C:\\Program Files\\Day''z\\python.exe'"),
                        command,
                    )


@unittest.skipUnless(sys.platform == "win32", "PowerShell is the Windows shell")
class PowerShellParseTest(unittest.TestCase):
    """The commands of the three texts parse in PowerShell's own parser."""

    _PARSE = (
        "$errors = $null; $tokens = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseInput("
        "$env:DAYZ_MCP_TEST_COMMAND, [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { "
        "$errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )

    def _assert_parses(self, command: str) -> None:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", self._PARSE],
            env=dict(os.environ, DAYZ_MCP_TEST_COMMAND=command),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"{command!r}: stdout={completed.stdout!r} stderr={completed.stderr!r}",
        )

    @slow_test
    def test_the_commands_of_the_three_texts_parse(self) -> None:
        if shutil.which("powershell") is None:
            self.skipTest("powershell not available on this host")
        temporary = tempfile.TemporaryDirectory(prefix="remedy-parse-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        for name, command in _commands_of_the_three_texts(root).items():
            with self.subTest(name=name):
                self._assert_parses(command)

        # And a path that needs quoting, and a named instance, still parse.
        with (
            patch.object(sys, "executable", r"C:\Program Files\Day'z\python.exe"),
            patch.object(sys, "platform", "win32"),
        ):
            for name, command in _commands_of_the_three_texts(root).items():
                with self.subTest(name=name, quoted=True):
                    self._assert_parses(command)
        self._assert_parses(
            f'{python_command(sys.executable)} -m dayz_mcp.knowledge_pack install'
            " --instance demo"
        )

    @slow_test
    def test_a_path_with_a_typographic_single_quote_parses(self) -> None:
        if shutil.which("powershell") is None:
            self.skipTest("powershell not available on this host")
        for quote in "\u2018\u2019\u201a\u201b":
            with self.subTest(quote=quote):
                with (
                    patch.object(
                        sys, "executable", f"C:\\Program Files\\O{quote}Brien\\python.exe"
                    ),
                    patch.object(sys, "platform", "win32"),
                ):
                    command = f"{python_command()} -m dayz_mcp.knowledge_pack install"
                self._assert_parses(command)


if __name__ == "__main__":
    unittest.main()
