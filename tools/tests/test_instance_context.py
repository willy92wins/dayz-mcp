"""Typographic single quotes inside python_command()'s Windows form."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp.instance_context import python_command  # noqa: E402
from tests._tiers import slow_test  # noqa: E402

# Windows PowerShell also ends a single-quoted string at these typographic quotes.
_TYPOGRAPHIC_SINGLE_QUOTES = "\u2018\u2019\u201a\u201b"


class PythonCommandSingleQuoteTest(unittest.TestCase):
    def test_a_windows_path_with_a_typographic_single_quote_doubles_it(self) -> None:
        with patch.object(sys, "platform", "win32"):
            for quote in _TYPOGRAPHIC_SINGLE_QUOTES:
                with self.subTest(quote=quote):
                    self.assertEqual(
                        python_command(f"C:\\Day{quote}z\\python.exe"),
                        f"& 'C:\\Day{quote}{quote}z\\python.exe'",
                    )


@unittest.skipUnless(sys.platform == "win32", "PowerShell is the Windows shell")
class PowerShellParseTest(unittest.TestCase):
    """PowerShell 5.1's own parser reads the path back, without running it."""

    # One process for every command. The paths are compared inside PowerShell,
    # so the console's code page does not touch them.
    _READ_BACK = (
        "$commands = $env:DAYZ_MCP_TEST_COMMANDS -split \"`n\"; "
        "$paths = $env:DAYZ_MCP_TEST_PATHS -split \"`n\"; "
        "for ($i = 0; $i -lt $commands.Count; $i++) { "
        "$errors = $null; $tokens = $null; "
        "$ast = [System.Management.Automation.Language.Parser]::ParseInput("
        "$commands[$i], [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { Write-Output \"$i does not parse\"; continue }; "
        "$text = $ast.Find({ $args[0] -is "
        "[System.Management.Automation.Language.StringConstantExpressionAst] }, $true); "
        "if (-not [string]::Equals($text.Value, $paths[$i], 'Ordinal')) { "
        "Write-Output \"$i names another path\" } }; "
        "Write-Output \"$($commands.Count) read\""
    )

    @slow_test
    def test_powershell_reads_back_the_path_of_the_command(self) -> None:
        if shutil.which("powershell") is None:
            self.skipTest("powershell not available on this host")
        # The last four are not quotes for PowerShell: doubling them would parse
        # and name another path.
        characters = "'" + _TYPOGRAPHIC_SINGLE_QUOTES + "\u2032\uff07`$"
        paths = [f"C:\\Program Files\\O{c}Brien\\python.exe" for c in characters]
        commands = []
        for path in paths:
            with (
                patch.object(sys, "executable", path),
                patch.object(sys, "platform", "win32"),
            ):
                commands.append(f"{python_command()} -m dayz_mcp.knowledge_pack install")
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", self._READ_BACK],
            env=dict(
                os.environ,
                DAYZ_MCP_TEST_COMMANDS="\n".join(commands),
                DAYZ_MCP_TEST_PATHS="\n".join(paths),
            ),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            (completed.returncode, completed.stdout.split("\n")),
            (0, [f"{len(characters)} read", ""]),
            f"{list(enumerate(characters))!r} stderr={completed.stderr!r}",
        )


if __name__ == "__main__":
    unittest.main()
