"""install-mcp.ps1 -Register delegates to install_mcp.py --register.

The registration path is exercised through -ValidateRegisterInvocation, which
leaves before the venv, pip, or any host write. The Python process is a seam
command, never the installer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import install_mcp
from install_mcp import InstallerContractError
from tests.pe_helpers import write_fake_x64_pe
from tests._tiers import slow_test

INSTALLER = TOOLS_DIR / "install-mcp.ps1"
# The interpreter running the tests: a CI runner creates its venv inside the checkout.
VENV_PYTHON = Path(sys.executable)

_SEAM = """@echo off
:loop
if "%~1"=="" goto done
>>"%DAYZ_MCP_SEAM_LOG%" echo %~1
shift
goto loop
:done
if "%DAYZ_MCP_SEAM_CODE%"=="" exit /b 0
echo {"status":"error","error":"%DAYZ_MCP_SEAM_TOKEN%"} 1>&2
exit /b %DAYZ_MCP_SEAM_CODE%
"""


def _powershell_env(
    root: Path,
    *,
    code: str = "",
    token: str = "",
    clients: tuple[str, ...] = ("claude", "codex"),
    native: tuple[str, ...] = ("claude", "codex"),
) -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "DAYZ_MCP_INSTANCE",
        "DAYZ_MCP_PORT",
        "DAYZ_MCP_GAME_PATH",
        "DAYZ_MCP_SEAM_CODE",
        "DAYZ_MCP_SEAM_TOKEN",
    ):
        env.pop(name, None)
    bindir = root / "bin"
    bindir.mkdir()
    if "claude" in native:
        write_fake_x64_pe(bindir / "claude.exe")
    if "codex" in native:
        write_fake_x64_pe(bindir / "codex.exe")
    if "claude" in clients:
        (bindir / "claude.cmd").write_text("@echo off\r\n", encoding="ascii")
    # The registration probe still talks to the shim. The pin must not.
    if "codex" in clients:
        (bindir / "codex.cmd").write_text("@echo off\r\n", encoding="ascii")
    seam = root / "seam.cmd"
    seam.write_text(_SEAM, encoding="ascii", newline="\r\n")
    env["PATH"] = str(bindir)
    env["PATHEXT"] = ".CMD;.EXE;.BAT"
    env["DAYZ_MCP_REGISTER_SEAM"] = str(seam)
    env["DAYZ_MCP_SEAM_LOG"] = str(root / "seam.log")
    if code:
        env["DAYZ_MCP_SEAM_CODE"] = code
        env["DAYZ_MCP_SEAM_TOKEN"] = token
    return env


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-File",
            str(INSTALLER),
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


def _seam_args(root: Path) -> list[str]:
    log = root / "seam.log"
    if not log.is_file():
        return []
    return [line.strip() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


class InstallPs1DelegateTest(unittest.TestCase):
    def test_script_has_no_direct_mcp_add_or_remove_call(self) -> None:
        source = INSTALLER.read_text(encoding="utf-8")
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("&") and ("mcp add" in stripped or "mcp remove" in stripped):
                self.fail(stripped)
        self.assertNotIn("function Undo-DayZMcpClaudeRegistration", source)
        self.assertIn("Submit-DayZMcpRegistration -Python $VenvPython", source)
        self.assertIn(
            "-AllowOptionRemoval:([bool]$registrationDecision.AllowOptionRemoval)",
            source,
        )
        self.assertIn(
            "default is registration print-only; rerun with -Register",
            source,
        )

    @slow_test
    def test_validate_only_exits_before_any_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles = root / "server-profiles"
            env = os.environ.copy()
            for name in ("DAYZ_MCP_INSTANCE", "DAYZ_MCP_PORT", "DAYZ_MCP_GAME_PATH"):
                env.pop(name, None)
            completed = _run(
                ["-ValidateOnly", "-ServerProfiles", str(profiles), "-Register"],
                env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(profiles.exists())
            self.assertFalse((root / "seam.log").exists())

    @slow_test
    def test_client_list_rejects_mixed_auto_and_empty_tokens(self) -> None:
        # Same contract as _normalize_clients in install_mcp.py.
        with tempfile.TemporaryDirectory() as tmp:
            env = _powershell_env(Path(tmp))
            for value in ("auto,claude", "auto,bogus", "claude,,codex"):
                with self.subTest(value=value):
                    completed = _run(
                        ["-ValidateRegisterInvocation", "-Clients", value], env
                    )
                    self.assertEqual(completed.returncode, 1, completed.stderr)
                    self.assertIn("invalid_clients", completed.stderr)
                    self.assertFalse((Path(tmp) / "seam.log").exists())

    @slow_test
    def test_probe_accepts_a_native_codex_exe_without_the_cmd_shim(self) -> None:
        # A machine can have codex.exe on PATH and no codex.cmd: detection and
        # the pre-check must agree, or -Register refuses a client it found.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, clients=("claude",), native=("claude", "codex"))
            shutil.copyfile(VENV_PYTHON, root / "bin" / "codex.exe")
            completed = _run(["-ValidateRegisterInvocation", "-Clients", "codex"], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertNotIn("command missing", completed.stderr)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--clients") + 1], "codex")
        self.assertTrue(args[args.index("--codex-exe") + 1].endswith("codex.exe"))

    @slow_test
    def test_default_register_invocation_uses_install_mcp_register(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = _run(["-ValidateRegisterInvocation"], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertIn("-B", args)
        installer = args[args.index("-B") + 1]
        self.assertTrue(installer.endswith("install_mcp.py"))
        self.assertEqual(args[args.index("-B") + 2], "--register")
        self.assertNotIn("--instance", args)
        self.assertNotIn("--game-path", args)
        self.assertNotIn("--allow-option-removal", args)
        self.assertIn("--claude-exe", args)
        self.assertIn("--codex-exe", args)
        self.assertTrue(args[args.index("--claude-exe") + 1].lower().endswith("claude.exe"))
        self.assertTrue(args[args.index("--codex-exe") + 1].lower().endswith("codex.exe"))

    @slow_test
    def test_named_instance_register_invocation_forwards_selectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = _run(
                [
                    "-ValidateRegisterInvocation",
                    "-Instance",
                    "130",
                    "-GamePath",
                    r"C:\DayZGames\DayZ",
                ],
                env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--register") - 1].split("\\")[-1], "install_mcp.py")
        self.assertEqual(args[args.index("--instance") + 1], "130")
        self.assertEqual(args[args.index("--game-path") + 1], r"C:\DayZGames\DayZ")
        self.assertNotIn("--allow-option-removal", args)

    @slow_test
    def test_python_nonzero_exit_propagates_with_its_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, code="2", token="registration_busy")
            completed = _run(["-ValidateRegisterInvocation"], env)
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("registration_busy", completed.stderr.splitlines())

    @slow_test
    def test_replace_switch_on_the_invocation_entry_passes_option_removal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = _run(
                ["-ValidateRegisterInvocation", "-ReplaceExistingRegistration"],
                env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertIn("--allow-option-removal", args)
        self.assertIn("--register", args)

    @slow_test
    def test_delegate_codex_argument_satisfies_the_pin_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = _run(["-ValidateRegisterInvocation"], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
            codex = Path(args[args.index("--codex-exe") + 1])
            claude = Path(args[args.index("--claude-exe") + 1])
            self.assertEqual(
                install_mcp._resolve_pin_cli("CODEX", codex).name.casefold(),
                "codex.exe",
            )
            self.assertEqual(
                install_mcp._resolve_pin_cli("CLAUDE", claude).name.casefold(),
                "claude.exe",
            )
            shim = codex.with_name("codex.cmd")
            with self.assertRaises(InstallerContractError) as raised:
                install_mcp._resolve_pin_cli("CODEX", shim)
            self.assertEqual(raised.exception.code, "installer_cli_not_native_exe")

    @slow_test
    def test_trailing_backslash_reaches_native_python_argv(self) -> None:
        game_path = "C:\\DayZGames\\DayZ\\"
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "argv_consumer.ps1"
            probe.write_text(
                r'''
param([string]$SourcePath, [string]$Python, [string]$GamePath)
$ErrorActionPreference = 'Stop'
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($SourcePath, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'PowerShell source did not parse' }
foreach ($name in @('Format-DayZMcpNativeCommandLine', 'Invoke-NativeRegistrationCommand')) {
  $functionAst = $ast.Find({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true)
  if ($null -eq $functionAst) { throw "Missing function $name" }
  . ([scriptblock]::Create($functionAst.Extent.Text))
}
$captured = Invoke-NativeRegistrationCommand -CommandPath $Python -Arguments @(
  '-c',
  'import json,sys; print(json.dumps(sys.argv[1:]))',
  '--game-path',
  $GamePath,
  '--no-supervised'
)
if ($captured.ExitCode -ne 0) { throw $captured.Stderr }
Write-Output $captured.Stdout.Trim()
''',
                encoding="utf-8",
            )
            completed = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-File",
                    str(probe),
                    "-SourcePath",
                    str(INSTALLER),
                    "-Python",
                    str(VENV_PYTHON),
                    "-GamePath",
                    game_path,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        received = json.loads(completed.stdout.strip())
        self.assertEqual(
            received,
            ["--game-path", game_path, "--no-supervised"],
        )
        options = install_mcp.parse_args(["--register", *received])
        self.assertEqual(options.game_path, os.path.normpath(game_path))
        self.assertFalse(options.supervised)

    @slow_test
    def test_removed_rollback_switch_is_refused_by_name(self) -> None:
        env = os.environ.copy()
        for name in ("DAYZ_MCP_INSTANCE", "DAYZ_MCP_PORT", "DAYZ_MCP_GAME_PATH"):
            env.pop(name, None)
        completed = _run(["-ValidateRegistrationRollback"], env)
        self.assertEqual(completed.returncode, 2, completed.stdout)
        self.assertIn("registration_rollback_seam_removed", completed.stderr.splitlines())


class InstallPs1ClientSelectionTest(unittest.TestCase):
    """-Clients and the auto default, exercised through the seam argv."""

    def _invoke(self, root: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return _run(["-ValidateRegisterInvocation", *args], env)

    @slow_test
    def test_codex_only_passes_only_the_codex_exe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, clients=("codex",), native=("codex",))
            completed = self._invoke(root, ["-Clients", "codex"], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--clients") + 1], "codex")
        self.assertTrue(args[args.index("--codex-exe") + 1].lower().endswith("codex.exe"))
        self.assertNotIn("--claude-exe", args)

    @slow_test
    def test_claude_only_passes_only_the_claude_exe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, clients=("claude",), native=("claude",))
            completed = self._invoke(root, ["-Clients", "claude"], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--clients") + 1], "claude")
        self.assertTrue(args[args.index("--claude-exe") + 1].lower().endswith("claude.exe"))
        self.assertNotIn("--codex-exe", args)

    @slow_test
    def test_auto_registers_the_only_client_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, clients=("codex",), native=("codex",))
            completed = self._invoke(root, [], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("skipping Claude: command not found", completed.stdout)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--clients") + 1], "codex")
        self.assertNotIn("--claude-exe", args)

    @slow_test
    def test_auto_with_both_present_registers_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = self._invoke(root, [], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--clients") + 1], "claude,codex")
        self.assertIn("--claude-exe", args)
        self.assertIn("--codex-exe", args)

    @slow_test
    def test_explicit_request_for_missing_client_names_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, clients=("claude",), native=("claude",))
            completed = self._invoke(root, ["-Clients", "codex"], env)
            self.assertFalse((root / "seam.log").exists())
        self.assertEqual(completed.returncode, 1)
        self.assertIn(
            "registration check failed for Codex: command missing", completed.stderr
        )

    @slow_test
    def test_no_client_found_refuses_with_installer_no_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root, clients=(), native=())
            completed = self._invoke(root, [], env)
            self.assertFalse((root / "seam.log").exists())
        self.assertEqual(completed.returncode, 2)
        self.assertIn("installer_no_clients", completed.stderr)

    @slow_test
    def test_unknown_client_name_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = self._invoke(root, ["-Clients", "shell"], env)
            self.assertFalse((root / "seam.log").exists())
        self.assertEqual(completed.returncode, 1)
        self.assertIn("invalid_clients", completed.stderr)

    @slow_test
    def test_selected_client_without_a_native_exe_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # A shim on PATH, no claude.exe: the pre-check finds it, the pin
            # cannot use it.
            env = _powershell_env(
                root, clients=("claude",), native=()
            )
            completed = self._invoke(root, ["-Clients", "claude"], env)
            self.assertFalse((root / "seam.log").exists())
        self.assertEqual(completed.returncode, 2)
        self.assertIn("installer_cli_not_native_exe", completed.stderr)

    @slow_test
    def test_comma_separated_list_selects_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _powershell_env(root)
            completed = self._invoke(root, ["-Clients", "claude,codex"], env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            args = _seam_args(root)
        self.assertEqual(args[args.index("--clients") + 1], "claude,codex")


if __name__ == "__main__":
    unittest.main()
