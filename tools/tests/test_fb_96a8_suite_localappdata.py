"""No test resolves the developer's own LOCALAPPDATA (fb-20261221-151908-96a8).

RuntimePaths.from_env() is %LOCALAPPDATA%\\DayZ_MCP, where the live daemon
keeps coordination.json, runs.json and its audit log. A test that activated
coordination without a folder of its own ran the daemon's startup recovery
there: Round4Tests.test_h1_done_touch_uses_manifest replaced coordination.json
with an empty one of generation gen-1 and left rows in the audit log.
tests/__init__.py now points LOCALAPPDATA at a folder of the run before any
test module imports.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dayz_mcp.runtime_state import RuntimePaths
from tests._tiers import slow_test

TOOLS = Path(__file__).resolve().parents[1]
HOST_LOCALAPPDATA_ENV = "DAYZ_MCP_TEST_HOST_LOCALAPPDATA"

_CHILD = """
import json
import os

import tests
from dayz_mcp.inbox import INBOX_DIR
from dayz_mcp.runtime_state import RuntimePaths

print(json.dumps({
    "tests": tests.__file__,
    "local": os.environ["LOCALAPPDATA"],
    "roots": [
        str(RuntimePaths.from_env().root),
        str(RuntimePaths.for_token("130").root),
        # Bound when the server is imported: the folder must be set before that.
        str(INBOX_DIR),
    ],
}))
"""


def _normal(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _under(path: str | Path, folder: str | Path) -> bool:
    path, folder = _normal(path), _normal(folder)
    return os.path.commonpath([path, folder]) == folder


class SuiteLocalAppDataTest(unittest.TestCase):
    def test_a_test_that_redirects_nothing_resolves_a_folder_of_the_run(self) -> None:
        host = os.environ[HOST_LOCALAPPDATA_ENV]
        local = os.environ["LOCALAPPDATA"]
        self.assertTrue(Path(local).is_dir(), local)
        if host:
            self.assertNotEqual(_normal(local), _normal(host))
            self.assertNotEqual(
                _normal(RuntimePaths.from_env().root), _normal(Path(host) / "DayZ_MCP")
            )

    def test_a_child_that_inherits_the_mark_keeps_the_folder_its_parent_chose(self) -> None:
        from tests import isolate_local_app_data

        inherited = {"LOCALAPPDATA": "chosen-by-the-parent", HOST_LOCALAPPDATA_ENV: "profile"}
        isolate_local_app_data(inherited)
        self.assertEqual(
            inherited,
            {"LOCALAPPDATA": "chosen-by-the-parent", HOST_LOCALAPPDATA_ENV: "profile"},
        )

        fresh = {"LOCALAPPDATA": "profile"}
        isolate_local_app_data(fresh)
        self.assertEqual(fresh[HOST_LOCALAPPDATA_ENV], "profile")
        self.assertNotEqual(fresh["LOCALAPPDATA"], "profile")

    def test_a_child_started_without_the_variable_gets_a_folder_of_its_own(self) -> None:
        # The server reads LOCALAPPDATA on import, so the mark alone is not enough:
        # test_steam_app_view_default starts such a child.
        from tests import isolate_local_app_data

        child = {HOST_LOCALAPPDATA_ENV: "profile"}
        isolate_local_app_data(child)
        self.assertEqual(child[HOST_LOCALAPPDATA_ENV], "profile")
        self.assertTrue(child.get("LOCALAPPDATA"))
        self.assertNotEqual(child["LOCALAPPDATA"], "profile")

    @slow_test
    def test_a_fresh_interpreter_that_imports_the_suite_leaves_the_profile_alone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "Local"
            profile.mkdir()
            environment = {
                key: value
                for key, value in os.environ.items()
                if key != HOST_LOCALAPPDATA_ENV
            }
            environment["LOCALAPPDATA"] = str(profile)
            completed = subprocess.run(
                [sys.executable, "-B", "-c", _CHILD],
                cwd=TOOLS,
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            seen = json.loads(completed.stdout.splitlines()[-1])
            try:
                self.assertEqual(_normal(Path(seen["tests"]).parent), _normal(TOOLS / "tests"))
                # Two runs at once, such as two shards, never share a folder.
                self.assertNotEqual(_normal(seen["local"]), _normal(os.environ["LOCALAPPDATA"]))
                for root in seen["roots"]:
                    self.assertFalse(_under(root, profile), root)
                self.assertEqual(sorted(profile.iterdir()), [])
            finally:
                # Only the child's own run folder, never the profile.
                runs = Path(tempfile.gettempdir()) / "dayz-mcp-test-localapp"
                local = seen["local"]
                if _under(local, runs) and _normal(local) != _normal(runs):
                    shutil.rmtree(local, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
