"""The main push skips the suite only when a pull request run proved the same tree."""

from __future__ import annotations

import io
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests import _already_tested

_TREE = "tree-abc"
_BEFORE = "before-sha"
_HEAD_SHA = "merge-sha"
_URL = "https://github.com/owner/repo/actions/runs/42"
_API = "https://api.github.com/repos/owner/repo/"
_RUNS_PATH = "actions/workflows/tests.yml/runs?event=pull_request&per_page=100"
_COMPARE_PATH = f"compare/{_BEFORE}...{_HEAD_SHA}?per_page=1"
_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "tests.yml"
_JOB_START = re.compile(r"^  [A-Za-z_][A-Za-z0-9_-]*:")


class FakeGet:
    """A fake get(path) that answers known paths and records every path asked."""

    def __init__(self, runs: list[dict[str, object]], behind_by: int = 0) -> None:
        self.runs = runs
        self.behind_by = behind_by
        self.paths: list[str] = []

    def __call__(self, path: str) -> object:
        self.paths.append(path)
        if path == _RUNS_PATH:
            return {"workflow_runs": self.runs}
        if path == _COMPARE_PATH:
            return {"behind_by": self.behind_by}
        raise AssertionError(f"unexpected API path: {path}")


def _run(
    tree: str | None = _TREE,
    conclusion: str | None = "success",
    url: str = _URL,
) -> dict[str, object]:
    """One entry of workflow_runs; the caller orders them newest first."""
    return {
        "head_commit": None if tree is None else {"tree_id": tree},
        "conclusion": conclusion,
        "head_sha": _HEAD_SHA,
        "html_url": url,
    }


class AlreadyTestedTest(unittest.TestCase):
    def test_a_green_run_on_the_same_tree_on_an_up_to_date_branch_is_tested(self) -> None:
        api = FakeGet([_run()])
        tested, reason = _already_tested.already_tested(_TREE, _BEFORE, api)
        self.assertEqual((tested, reason), (True, _URL))
        self.assertEqual(api.paths, [_RUNS_PATH, _COMPARE_PATH])

    def test_no_run_with_that_tree_is_not_tested_and_compare_is_not_asked(self) -> None:
        api = FakeGet([_run(tree=None), _run(tree="another-tree")])
        tested, reason = _already_tested.already_tested(_TREE, _BEFORE, api)
        self.assertFalse(tested, reason)
        self.assertEqual(api.paths, [_RUNS_PATH])

    def test_the_newest_run_with_that_tree_decides_even_with_an_older_green_one(self) -> None:
        newest = _run(conclusion="failure", url="https://github.com/owner/repo/actions/runs/2")
        older = _run(conclusion="success", url="https://github.com/owner/repo/actions/runs/1")
        api = FakeGet([newest, older])
        tested, reason = _already_tested.already_tested(_TREE, _BEFORE, api)
        self.assertFalse(tested, reason)
        self.assertEqual(api.paths, [_RUNS_PATH])

    def test_a_run_still_in_progress_is_not_tested(self) -> None:
        api = FakeGet([_run(conclusion=None)])
        tested, reason = _already_tested.already_tested(_TREE, _BEFORE, api)
        self.assertFalse(tested, reason)
        self.assertEqual(api.paths, [_RUNS_PATH])

    def test_a_branch_that_misses_commits_of_main_is_not_tested(self) -> None:
        api = FakeGet([_run()], behind_by=2)
        tested, reason = _already_tested.already_tested(_TREE, _BEFORE, api)
        self.assertFalse(tested, reason)
        self.assertEqual(api.paths, [_RUNS_PATH, _COMPARE_PATH])

    def test_an_empty_tree_is_not_tested_without_asking_anything(self) -> None:
        api = FakeGet([_run()])
        tested, reason = _already_tested.already_tested("", _BEFORE, api)
        self.assertFalse(tested, reason)
        self.assertEqual(api.paths, [])


class MainTest(unittest.TestCase):
    def test_main_writes_false_when_the_request_fails_and_true_for_a_green_run(self) -> None:
        env = {
            "TREE": _TREE,
            "BEFORE": _BEFORE,
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_TOKEN": "run-token",
        }
        with tempfile.TemporaryDirectory(prefix="already-tested-") as tmp:
            output = Path(tmp) / "github-output"
            output.write_text("kept=yes\n", encoding="utf-8")
            with mock.patch.dict(os.environ, env):
                os.environ.pop("GITHUB_API_URL", None)
                os.environ["GITHUB_OUTPUT"] = str(output)
                printed = io.StringIO()
                with mock.patch.object(
                    _already_tested, "fetch_json", side_effect=OSError("no route")
                ), redirect_stdout(printed):
                    code = _already_tested.main()
                self.assertEqual(code, 0)
                self.assertIn("tested=false", printed.getvalue())
                self.assertIn("no route", printed.getvalue())

                def green_fetch(url: str, token: str) -> object:
                    self.assertEqual(token, "run-token")
                    self.assertTrue(url.startswith(_API), url)
                    if url.endswith(_RUNS_PATH):
                        return {"workflow_runs": [_run()]}
                    if url == _API + _COMPARE_PATH:
                        return {"behind_by": 0}
                    raise AssertionError(url)

                with mock.patch.object(
                    _already_tested, "fetch_json", side_effect=green_fetch
                ), redirect_stdout(io.StringIO()):
                    code = _already_tested.main()
                self.assertEqual(code, 0)
            text = output.read_text(encoding="utf-8")
        self.assertEqual(text, "kept=yes\ntested=false\ntested=true\n")


def _job(text: str, name: str) -> list[str]:
    """The lines of one job of tests.yml, from its key to the next job."""
    lines = text.splitlines()
    start = lines.index(f"  {name}:")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _JOB_START.match(lines[index]):
            end = index
            break
    return lines[start:end]


class WorkflowTest(unittest.TestCase):
    def test_the_workflow_gates_the_suite_on_the_repeated_job(self) -> None:
        text = _WORKFLOW.read_text(encoding="utf-8")
        why = (
            "with another condition the suite might not run on a pull request, "
            "and the run would still be green"
        )
        gate = (
            "    needs: repeated",
            "    if: ${{ !cancelled() && needs.repeated.outputs.tested != 'true' }}",
        )
        for name in ("full", "linux"):
            lines = _job(text, name)
            for line in gate:
                self.assertIn(line, lines, f"{name}: {why}")
        self.assertIn("    if: github.event_name == 'push'", _job(text, "repeated"), why)


if __name__ == "__main__":
    unittest.main()
