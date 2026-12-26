"""Decide whether a pull request run already tested the content pushed to main.

Run as a file from the repository root:

    python3 tools/tests/_already_tested.py

The workflow job `repeated` passes TREE (the pushed tree), BEFORE (the main
commit before this push), GITHUB_REPOSITORY, GITHUB_TOKEN, GITHUB_API_URL and
GITHUB_OUTPUT in the environment. The script prints the decision and the
reason, appends `tested=true` or `tested=false` to GITHUB_OUTPUT, and always
exits 0. It uses only the standard library and must not import the tests
package: CI starts it with the system python3, before anything is installed.

The rule: main skips the suite only when a pull request run on the same tree
finished green and its branch already contained the main this push builds on.
Any doubt runs the suite.

Why that is enough: a pull request run tests the merge of its branch with
main. Main only moves forward. If the branch contains the main this push
builds on (`before`), it also contains any earlier main that the run could
have merged with. So what the run tested is the branch content, and that
content is `tree`.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from collections.abc import Callable
from typing import Any

DEFAULT_API_URL = "https://api.github.com"

_RUNS = "actions/workflows/tests.yml/runs?event=pull_request&per_page=100"


def already_tested(tree: str, before: str, get: Callable[[str], Any]) -> tuple[bool, str]:
    """Say whether a pull request run proved this tree, and why in one sentence.

    When the answer is yes, the reason is the `html_url` of the run.
    """
    if not tree:
        return False, "the push carries no tree id"
    runs = get(_RUNS)["workflow_runs"]
    run = next(
        (
            item
            for item in runs
            if (item.get("head_commit") or {}).get("tree_id") == tree
        ),
        None,
    )
    if run is None:
        return False, "no pull request run tested this tree"
    url = str(run.get("html_url") or "")
    conclusion = run.get("conclusion")
    if conclusion != "success":
        return False, f"the run that tested this tree has conclusion {conclusion!r}: {url}"
    head_sha = run["head_sha"]
    compare = get(f"compare/{before}...{head_sha}?per_page=1")
    behind_by = compare["behind_by"]
    if behind_by != 0:
        return False, f"the tested branch is {behind_by} commits behind main: {url}"
    return True, url


def fetch_json(url: str, token: str) -> Any:
    """Read one URL of the GitHub API and return its JSON."""
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def api_get(api_url: str, repository: str, token: str) -> Callable[[str], Any]:
    """Return a get(path) that reads the repository's API with the run's token."""
    base = f"{api_url.rstrip('/')}/repos/{repository}/"

    def get(path: str) -> Any:
        return fetch_json(base + path, token)

    return get


def main() -> int:
    """Print the decision, write `tested` to GITHUB_OUTPUT, and return 0."""
    tree = os.environ.get("TREE", "")
    before = os.environ.get("BEFORE", "")
    get = api_get(
        os.environ.get("GITHUB_API_URL") or DEFAULT_API_URL,
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("GITHUB_TOKEN", ""),
    )
    try:
        tested, reason = already_tested(tree, before, get)
    except Exception as error:  # Any doubt runs the suite.
        tested, reason = False, f"{type(error).__name__}: {error}"
    answer = "true" if tested else "false"
    # A notice shows on the page of the run, where the skipped jobs are.
    print(f"::notice::tested={answer}: {reason}", flush=True)
    output = os.environ.get("GITHUB_OUTPUT", "")
    if output:
        try:
            with open(output, "a", encoding="utf-8") as handle:
                handle.write(f"tested={answer}\n")
        except OSError as error:
            print(f"could not write GITHUB_OUTPUT: {error}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
