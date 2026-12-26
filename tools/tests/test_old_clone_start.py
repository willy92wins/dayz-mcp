"""A clone updated with ``git pull`` alone must still start.

An editable install only finds the loose top-level modules that ``py-modules``
declared the day it was made.  These tests start a child that behaves like one
of those old installs: its finder knows ``dayz_mcp`` and ``mcp_capture`` and
nothing else.  ``python -m dayz_mcp`` must then find today's loose modules
through the folder that holds the package.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path

from tests._tiers import slow_test

TOOLS_DIR = Path(__file__).resolve().parent.parent
PYPROJECT = TOOLS_DIR / "pyproject.toml"
_SELECTOR_ENV = (
    "DAYZ_MCP_INSTANCE",
    "DAYZ_MCP_PORT",
    "DAYZ_MCP_GAME_PATH",
    "DAYZ_MCP_TOOL_PACK",
)

# Runs one probe in a child that behaves like an editable install of v1.0.0.
#   client : the package run as `python -m dayz_mcp --client --help`
#   loose  : import dayz_mcp.__main__, then look up every loose module named
#   path   : import dayz_mcp.__main__ with and without the package folder on sys.path
# argv[1] is the mode and argv[2] is the folder that holds the package.
_PROBE = textwrap.dedent(
    """
    import importlib.util
    import json
    import runpy
    import sys
    from importlib.util import spec_from_file_location
    from pathlib import Path

    mode = sys.argv[1]
    TOOLS = Path(sys.argv[2]).resolve()


    def _is_tools(entry):
        if not entry:
            return False
        try:
            return Path(entry).resolve() == TOOLS
        except OSError:
            return False


    class _FirstInstallFinder:
        \"\"\"The finder that an editable install of v1.0.0 made: the package and mcp_capture.\"\"\"

        @classmethod
        def find_spec(cls, fullname, path=None, target=None):
            if fullname == "dayz_mcp":
                package = TOOLS / "dayz_mcp"
                init = package / "__init__.py"
                if init.is_file():
                    return spec_from_file_location(
                        fullname, str(init), submodule_search_locations=[str(package)]
                    )
                return None
            if fullname == "mcp_capture":
                module = TOOLS / "mcp_capture.py"
                if module.is_file():
                    return spec_from_file_location(fullname, str(module))
            return None


    # Drop the editable finders of this interpreter and the package folder, so
    # only the finder of v1.0.0 can answer for dayz_mcp and mcp_capture.
    sys.meta_path[:] = [
        finder
        for finder in sys.meta_path
        if not str(getattr(finder, "__module__", "")).startswith("__editable__")
    ]
    sys.path[:] = [entry for entry in sys.path if not _is_tools(entry)]
    sys.meta_path.append(_FirstInstallFinder)


    def _report(payload):
        print("PROBE:" + json.dumps(payload))


    if mode == "client":
        sys.argv = ["dayz_mcp", "--client", "--help"]
        rc = None
        try:
            runpy.run_module("dayz_mcp", run_name="__main__", alter_sys=True)
        except SystemExit as exit_code:
            rc = exit_code.code
        _report({"rc": rc})
    elif mode == "loose":
        import dayz_mcp.__main__  # noqa: F401

        origins = {}
        for name in sys.argv[3:]:
            spec = importlib.util.find_spec(name)
            origins[name] = spec.origin if spec is not None else None
        _report({"origins": origins})
    elif mode == "path":
        fresh_before = list(sys.path)
        import dayz_mcp.__main__  # noqa: F401

        fresh_after = list(sys.path)
        del sys.modules["dayz_mcp.__main__"]
        present_before = [str(TOOLS)] + fresh_before
        sys.path[:] = present_before
        import dayz_mcp.__main__  # noqa: F401

        _report(
            {
                "fresh_before": fresh_before,
                "fresh_after": fresh_after,
                "present_before": present_before,
                "present_after": list(sys.path),
            }
        )
    else:
        raise SystemExit("unknown mode: " + mode)
    """
)


def _normalized(entry: str) -> str:
    return os.path.normcase(str(Path(entry).resolve()))


class OldCloneStartTest(unittest.TestCase):
    def _probe(self, mode: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _SELECTOR_ENV and key.upper() != "PYTHONPATH"
        }
        with tempfile.TemporaryDirectory(prefix="dayz-mcp-old-clone-") as cwd:
            return subprocess.run(
                [sys.executable, "-B", "-c", _PROBE, mode, str(TOOLS_DIR), *arguments],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )

    def _report(self, completed: subprocess.CompletedProcess[str]) -> dict:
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

    @slow_test
    def test_the_client_starts(self) -> None:
        completed = self._probe("client")
        report = self._report(completed)
        self.assertEqual(report["rc"], 0)
        self.assertIn("usage:", completed.stdout)

    @slow_test
    def test_every_loose_module_is_found(self) -> None:
        document = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        loose = document["tool"]["setuptools"]["py-modules"]
        self.assertTrue(loose, "pyproject.toml declares no py-modules")
        report = self._report(self._probe("loose", *loose))
        origins = report["origins"]
        wrong = {}
        for name in loose:
            origin = origins.get(name)
            expected = str(TOOLS_DIR / f"{name}.py")
            if origin is None or _normalized(origin) != _normalized(expected):
                wrong[name] = origin
        self.assertEqual(wrong, {}, "these loose modules were not found")

    @slow_test
    def test_the_folder_goes_last_and_only_once(self) -> None:
        report = self._report(self._probe("path"))
        fresh = report["fresh_after"]
        tools = str(TOOLS_DIR)
        self.assertTrue(fresh, "sys.path is empty")
        self.assertEqual(
            os.path.normcase(fresh[-1]),
            os.path.normcase(tools),
            "the folder that holds the package must be last on sys.path",
        )
        self.assertEqual(
            [entry for entry in fresh if os.path.normcase(entry) == os.path.normcase(tools)],
            [tools],
            "the folder that holds the package must appear once on sys.path",
        )
        self.assertEqual(
            report["present_after"],
            report["present_before"],
            "a sys.path that already holds the folder must stay as it was",
        )


if __name__ == "__main__":
    unittest.main()
