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
    """The command parses in PowerShell 5.1's own parser, without running it."""

    _PARSE = (
        "$errors = $null; $tokens = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseInput("
        "$env:DAYZ_MCP_TEST_COMMAND, [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { "
        "$errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )

    @slow_test
    def test_a_path_with_a_typographic_single_quote_parses(self) -> None:
        if shutil.which("powershell") is None:
            self.skipTest("powershell not available on this host")
        for quote in _TYPOGRAPHIC_SINGLE_QUOTES:
            with self.subTest(quote=quote):
                with (
                    patch.object(
                        sys, "executable", f"C:\\Program Files\\O{quote}Brien\\python.exe"
                    ),
                    patch.object(sys, "platform", "win32"),
                ):
                    command = f"{python_command()} -m dayz_mcp.knowledge_pack install"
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


if __name__ == "__main__":
    unittest.main()
