"""Issue #536: a fresh POSIX import of dayz_mcp.server initializes no Win32 APIs.

The child is a fresh interpreter, so no earlier import can warm the closure.
On POSIX the environment has no LOCALAPPDATA: the inbox resolves its state
root without writing os.environ. On Windows a sitecustomize shim simulates
POSIX by removing ctypes.WinDLL/windll, the Win32 stat tags and LOCALAPPDATA
before dayz_mcp is imported, while keeping a Windows filesystem for pathlib.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._tiers import slow_test

_TOOLS_DIR = Path(__file__).resolve().parents[1]

_POSIX_IMPORT_CHILD = r"""
import ctypes
import json
import os
from dayz_mcp import server
from dayz_mcp import dayz_test_worker, inbox, pinned_keyfile, request_path_authority

try:
    pinned_keyfile.read_pinned_keyfile(r"C:\keys\daemon.key")
    refused = False
except (OSError, ValueError):
    refused = True

proxies = (
    getattr(pinned_keyfile, "_kernel32", None),
    getattr(request_path_authority, "_kernel32", None),
    getattr(dayz_test_worker, "_KERNEL32", None),
)
print(json.dumps({
    "os_name": os.name,
    "localappdata": "LOCALAPPDATA" in os.environ,
    "inbox_dir": str(inbox.INBOX_DIR),
    "win_dll": hasattr(ctypes, "WinDLL"),
    "windll": hasattr(ctypes, "windll"),
    "kernel32_bound": any(
        getattr(proxy, "_bound", None) is not None for proxy in proxies
    ),
    "refused": refused,
}))
"""

# Pre-import the stdlib modules whose import-time choices depend on os.name,
# then make the platform branches in dayz_mcp see Linux. pathlib stays
# WindowsPath so the temp filesystem paths in the child remain usable.
_POSIX_SHIM = r"""
import asyncio
import ctypes
import ctypes.util
import os
import pathlib
import psutil
import selectors
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import types

os.environ.pop("LOCALAPPDATA", None)
os.name = "posix"
sys.platform = "linux"

pathlib.WindowsPath.__new__ = pathlib.PureWindowsPath.__new__
pathlib.Path = pathlib.WindowsPath
pathlib.PurePath = pathlib.PureWindowsPath

for _name in ("IO_REPARSE_TAG_MOUNT_POINT", "IO_REPARSE_TAG_SYMLINK"):
    if hasattr(stat, _name):
        delattr(stat, _name)
for _name in ("WinDLL", "windll", "oledll", "OleDLL"):
    if hasattr(ctypes, _name):
        delattr(ctypes, _name)


class _NoCdll:
    def __getattr__(self, name):
        raise AttributeError(name)


def _cdll(name, *_args, **_kwargs):
    if isinstance(name, str):
        folded = name.casefold()
        if any(part in folded for part in ("kernel32", "ntdll", "advapi32", "user32")):
            raise AssertionError("kernel32 loaded: %r" % name)
    return _NoCdll()


ctypes.CDLL = _cdll

_fcntl = types.ModuleType("fcntl")
_fcntl.LOCK_EX = 2
_fcntl.LOCK_NB = 4
_fcntl.LOCK_UN = 8
_fcntl.flock = lambda *_args, **_kwargs: None
_fcntl.lockf = lambda *_args, **_kwargs: None
sys.modules["fcntl"] = _fcntl
sys.modules["msvcrt"] = None
sys.modules["_winapi"] = None
"""


@slow_test
class FreshPosixImportTest(unittest.TestCase):
    def run_child(
        self,
        code: str,
        *,
        extra_env: dict[str, str],
        pythonpath: list[Path],
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        for key in (
            "DAYZ_MCP_FIXTURE_MODE",
            "DAYZ_MCP_SHARED_ROOT",
            "LOCALAPPDATA",
            "XDG_STATE_HOME",
        ):
            environment.pop(key, None)
        environment["PYTHONPATH"] = os.pathsep.join(str(path) for path in pythonpath)
        environment.update(extra_env)
        return subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(cwd),
            env=environment,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_fresh_import_on_real_host(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            home = root / "home"
            home.mkdir()
            extra = {"HOME": str(home), "USERPROFILE": str(home)}
            if os.name == "nt":
                local = root / "local"
                local.mkdir()
                extra["LOCALAPPDATA"] = str(local)
                expected_inbox = local / "DayZ_MCP" / "inbox"
            else:
                xdg = root / "xdg-state"
                xdg.mkdir()
                extra["XDG_STATE_HOME"] = str(xdg)
                expected_inbox = xdg / "DayZ_MCP" / "inbox"
            child = self.run_child(
                _POSIX_IMPORT_CHILD,
                extra_env=extra,
                pythonpath=[_TOOLS_DIR],
                cwd=root,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            payload = json.loads(child.stdout)
            self.assertEqual(payload["inbox_dir"], str(expected_inbox))
            if os.name == "nt":
                self.assertTrue(payload["localappdata"])
            else:
                self.assertEqual(payload["os_name"], "posix")
                self.assertFalse(payload["localappdata"], "import added LOCALAPPDATA")
                self.assertFalse(payload["win_dll"])
                self.assertFalse(payload["windll"])
                self.assertFalse(payload["kernel32_bound"], "kernel32 was bound at import")
                self.assertTrue(payload["refused"])

    @unittest.skipUnless(os.name == "nt", "the Windows simulated-POSIX shim")
    def test_simulated_posix_fresh_import_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            shim = root / "shim"
            shim.mkdir()
            (shim / "sitecustomize.py").write_text(
                textwrap.dedent(_POSIX_SHIM), encoding="utf-8"
            )
            home = root / "home"
            home.mkdir()
            xdg = root / "xdg-state"
            xdg.mkdir()
            child = self.run_child(
                _POSIX_IMPORT_CHILD,
                extra_env={
                    "HOME": str(home),
                    "USERPROFILE": str(home),
                    "XDG_STATE_HOME": str(xdg),
                },
                pythonpath=[shim, _TOOLS_DIR],
                cwd=root,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            payload = json.loads(child.stdout)
            self.assertEqual(payload["os_name"], "posix")
            self.assertFalse(payload["localappdata"], "import added LOCALAPPDATA")
            self.assertFalse(payload["win_dll"])
            self.assertFalse(payload["windll"])
            self.assertFalse(payload["kernel32_bound"], "kernel32 was bound at import")
            self.assertTrue(payload["refused"])
            self.assertEqual(payload["inbox_dir"], str(xdg / "DayZ_MCP" / "inbox"))

    @unittest.skipUnless(os.name != "nt", "Windows keeps its KeyError on missing LOCALAPPDATA")
    def test_posix_fallback_without_xdg_and_without_mutating_env(self) -> None:
        from dayz_mcp import inbox

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            home = root / "home"
            home.mkdir()
            with patch.dict(
                os.environ,
                {"HOME": str(home), "XDG_STATE_HOME": "relative/state"},
                clear=True,
            ):
                resolved = inbox._localappdata_root()
                self.assertEqual(resolved, os.path.join(str(home), ".local", "state"))
                self.assertNotIn("LOCALAPPDATA", os.environ)
            with patch.dict(
                os.environ,
                {"HOME": str(home), "XDG_STATE_HOME": str(root / "xdg")},
                clear=True,
            ):
                resolved = inbox._localappdata_root()
                self.assertEqual(resolved, str(root / "xdg"))
                self.assertNotIn("LOCALAPPDATA", os.environ)


if __name__ == "__main__":
    unittest.main()
