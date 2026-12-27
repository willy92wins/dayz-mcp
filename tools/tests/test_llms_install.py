"""Docs truth watchdog for llms-install.md and its pointers across the repo.

Ground truth is extracted from the tree (tools/pyproject.toml, the header of
tools/release/requirements.lock.txt, and module-level string constants parsed
with ast from tools/dayz_mcp/setup_cmd.py and tools/make_release.py without
importing those modules, so this suite runs on Linux as well as Windows).
"""

from __future__ import annotations

import ast
import re
import tomllib
import unittest
from pathlib import Path
from tests._tiers import slow_test

REPO = Path(__file__).resolve().parents[2]

# User-facing install guides only. plans/ and reviews/ are out of scope for
# the release-asset GET, so a stray URL there cannot hide a missing one here.
USER_GUIDE_DOCS = ("llms-install.md", "README.md", "QUICKSTART.md")
RELEASE_ASSET_URL_RE = re.compile(
    r"https://github.com/willy92wins/dayz-mcp/releases/download/"
    r"v[0-9][^/\s\"'`)]+/[A-Za-z0-9._+-]+"
)
# Release assets the user guides name on purpose now that the wheel path is
# public: the hashed requirements and the checksum list must be real files of
# the cited release, so test_documented_release_assets_return_http_200 GETs them.
PUBLISHED_WHEEL_ASSETS = (
    "SHA256SUMS.txt",
    "dayz-mcp-requirements.txt",
    "VERSION.json",
)
STALE_CLONE_ONLY_PHRASES = (
    "does not use those assets yet",
    "still uses the clone path",
    "do not invent a `releases/download/...` url",
    "unused here",
)


def collect_documented_release_asset_urls(
    doc_texts: dict[str, str],
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name in USER_GUIDE_DOCS:
        body = doc_texts.get(name, "")
        for url in RELEASE_ASSET_URL_RE.findall(body):
            if url in seen:
                continue
            seen.add(url)
            found.append((name, url))
    return found


def is_offline_get_error(error: BaseException) -> bool:
    import urllib.error

    if isinstance(error, urllib.error.HTTPError):
        return False
    return isinstance(error, (urllib.error.URLError, TimeoutError, OSError))


def summarize_release_asset_gets(
    outcomes: list[tuple[str, str, int | None, Exception | None]],
) -> tuple[int, list[str], list[str]]:
    """Classify GET outcomes.

    HTTP 403/404 are failures. A mix of HTTP 200 and a timeout is a failure
    (the timeouts join the failure list). Offline is only when every GET
    failed with a network or timeout error.
    """
    successes = 0
    failures: list[str] = []
    offline: list[str] = []
    for rel, url, status, error in outcomes:
        if error is not None:
            if is_offline_get_error(error):
                offline.append(f"{rel}: GET {url} -> {error}")
            else:
                code = getattr(error, "code", error)
                failures.append(f"{rel}: GET {url} -> {code}")
        elif status == 200:
            successes += 1
        else:
            failures.append(f"{rel}: GET {url} -> {status}")
    if offline and (successes or failures):
        failures.extend(offline)
        offline = []
    return successes, failures, offline


def release_tag_from_asset_url(url: str) -> str | None:
    """Return the release tag of a documented asset URL, or None."""
    marker = "/releases/download/"
    if marker not in url:
        return None
    rest = url.split(marker, 1)[1]
    tag, _sep, asset = rest.partition("/")
    if not tag or not asset:
        return None
    return tag


def classify_release_tag_page(status: int | None, error: BaseException | None) -> str:
    """Classify the GET of a release tag page.

    ``missing`` means GitHub has no release for that tag yet (HTTP 404), so
    its assets cannot exist; ``published`` is HTTP 200. Only a network or
    timeout error is ``offline``. Anything else is ``unknown`` and leaves the
    asset check as a failure.
    """
    if error is not None:
        if is_offline_get_error(error):
            return "offline"
        if getattr(error, "code", None) == 404:
            return "missing"
        return "unknown"
    if status == 200:
        return "published"
    if status == 404:
        return "missing"
    return "unknown"


def partition_urls_by_tag_status(
    found: list[tuple[str, str]],
    tag_statuses: dict[str, str],
    *,
    expected_unpublished_tag: str,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Split documented URLs into those to GET now and the pending tag.

    Only the release tag of the version in tools/pyproject.toml may be
    ``missing``: GitHub has no release for it yet because it is the next one
    being prepared. A 404 release page for any other tag is an errata in the
    guides, so its URLs stay in the check and their GET reports the 404 as a
    failure instead of skipping silently.
    """
    unpublished = [
        tag
        for tag, verdict in tag_statuses.items()
        if verdict == "missing" and tag == expected_unpublished_tag
    ]
    pending = set(unpublished)
    to_check = [
        (rel, url)
        for rel, url in found
        if release_tag_from_asset_url(url) not in pending
    ]
    return to_check, unpublished


def decide_release_asset_check(
    *,
    failures: list[str],
    offline: list[str],
    unpublished: list[str],
) -> tuple[str, str] | None:
    """Classify the documented release asset check.

    Returns ``("fail", message)``, ``("skip", reason)`` or None when every
    checked asset answered HTTP 200. A transient failure of a release tag
    page adds no skip of its own: its assets stayed in the check, so the
    asset GETs decide (all 200 passes, 403/404 fails, all offline skips).
    """
    if failures:
        return (
            "fail",
            "documented release asset URL(s) did not return HTTP 200:\n"
            + "\n".join(failures),
        )
    if offline:
        return (
            "skip",
            "offline: cannot GET GitHub to verify release assets: "
            + "; ".join(offline),
        )
    if unpublished:
        return (
            "skip",
            "release tag(s) not published yet: "
            + ", ".join(unpublished)
            + "; their documented asset URLs are checked once the release "
            "is published",
        )
    return None


def fetch_url_status(
    url: str, *, timeout: float = 30
) -> tuple[int | None, Exception | None]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "dayz-mcp-docs-asset-check"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            response.read(64)
    except urllib.error.HTTPError as error:
        try:
            error.close()
        except Exception:
            pass
        return None, error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return None, error
    return status, None


_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_H2_RE = re.compile(r"^##[ \t]+")
_WORKSHOP_LINK_RE = re.compile(
    r"https://steamcommunity\.com/sharedfiles/filedetails/\?id=([^\s)\"'>`]*)"
)


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_MD_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")


def _heading_anchors(rel: str) -> set[str]:
    """GitHub-style anchors of the headings in a document."""
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    fence_char: str | None = None
    fence_len = 0
    for line in _read(rel).splitlines():
        if fence_char is not None:
            if _is_closing_fence(line, fence_char, fence_len):
                fence_char = None
                fence_len = 0
            continue
        fence = _FENCE_OPEN_RE.match(line)
        if fence:
            fence_char = fence.group(1)[0]
            fence_len = len(fence.group(1))
            continue
        match = _HEADING_RE.match(line)
        if not match:
            continue
        text = re.sub(r"`([^`]*)`", r"\1", match.group(2)).strip().lower()
        slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _relative_links(rel: str) -> list[tuple[str, str]]:
    """(repo-relative target path, anchor) of every relative Markdown link."""
    document = (REPO / rel).resolve()
    links: list[tuple[str, str]] = []
    for target in _MD_LINK_RE.findall(_read(rel)):
        if "://" in target or target.startswith("mailto:"):
            continue
        path, _sep, anchor = target.partition("#")
        resolved = (document.parent / path).resolve() if path else document
        try:
            repo_rel = resolved.relative_to(REPO.resolve())
        except ValueError:
            continue
        links.append((repo_rel.as_posix(), anchor))
    return links


def _module_string_constant(rel: str, name: str) -> str:
    path = REPO / rel
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    values: list[str] = []
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == name
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            values.append(node.value.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            values.append(node.value.value)
    if len(values) != 1:
        raise AssertionError(
            f"{rel} must define module-level string constant {name} exactly once "
            f"(found {len(values)})"
        )
    return values[0]


def _string_literals(rel: str) -> set[str]:
    """Every plain string literal of a module, read with ast and never imported."""
    tree = ast.parse(_read(rel), filename=rel)
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _project_version() -> str:
    data = tomllib.loads(
        (REPO / "tools/pyproject.toml").read_text(encoding="utf-8")
    )
    project = data.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version:
        raise AssertionError(
            "tools/pyproject.toml [project].version must be a non-empty string "
            f"(found {version!r})"
        )
    return version


def _lock_python_version() -> str:
    header_lines: list[str] = []
    for line in _read("tools/release/requirements.lock.txt").splitlines():
        if line.startswith("#"):
            header_lines.append(line)
        else:
            break
    header = "\n".join(header_lines)
    matches = re.findall(r"--python-version\s+([^\s]+)", header)
    if len(matches) != 1:
        raise AssertionError(
            "tools/release/requirements.lock.txt header must carry exactly one "
            f"--python-version flag (found {matches!r})"
        )
    return matches[0]


def _is_closing_fence(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    token = stripped.rstrip()
    return len(token) >= fence_len and token == fence_char * len(token)


def _extract_h2_section(text: str, heading: str, *, doc_name: str) -> list[str]:
    lines = text.splitlines()
    in_fence_char: str | None = None
    in_fence_len = 0
    starts: list[int] = []
    for idx, line in enumerate(lines):
        if in_fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                in_fence_char = match.group(1)[0]
                in_fence_len = len(match.group(1))
                continue
            if line.rstrip() == heading:
                starts.append(idx)
        elif _is_closing_fence(line, in_fence_char, in_fence_len):
            in_fence_char = None
            in_fence_len = 0
    if len(starts) != 1:
        raise AssertionError(
            f"{doc_name} must contain heading {heading!r} exactly once "
            f"(found {len(starts)})"
        )
    start = starts[0] + 1
    in_fence_char = None
    in_fence_len = 0
    end = len(lines)
    for idx in range(start, len(lines)):
        line = lines[idx]
        if in_fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                in_fence_char = match.group(1)[0]
                in_fence_len = len(match.group(1))
                continue
            if _H2_RE.match(line):
                end = idx
                break
        elif _is_closing_fence(line, in_fence_char, in_fence_len):
            in_fence_char = None
            in_fence_len = 0
    return lines[start:end]


def _extract_fenced_blocks(
    lines: list[str], *, context: str
) -> list[tuple[str, list[str]]]:
    blocks: list[tuple[str, list[str]]] = []
    in_fence_char: str | None = None
    in_fence_len = 0
    opener = ""
    body: list[str] = []
    for line in lines:
        if in_fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                in_fence_char = match.group(1)[0]
                in_fence_len = len(match.group(1))
                opener = line.strip()
                body = []
        elif _is_closing_fence(line, in_fence_char, in_fence_len):
            blocks.append((opener, body))
            in_fence_char = None
            in_fence_len = 0
            opener = ""
            body = []
        else:
            body.append(line)
    if in_fence_char is not None:
        raise AssertionError(
            f"{context} has an unclosed fenced code block opened by {opener!r}"
        )
    return blocks


class LlmsInstallDocsTest(unittest.TestCase):
    """llms-install.md, its pointers, and docs/RELEASE.md must match the tree."""

    def _commands_blocks(self) -> list[tuple[str, list[str]]]:
        section = _extract_h2_section(
            _read("llms-install.md"), "## Commands", doc_name="llms-install.md"
        )
        blocks = _extract_fenced_blocks(
            section, context="llms-install.md '## Commands'"
        )
        self.assertEqual(
            len(blocks),
            2,
            "llms-install.md '## Commands' section must contain exactly 2 fenced "
            "code blocks (block 1: uv + Python 3.14; block 2: release assets, venv "
            f"and setup), found {len(blocks)}",
        )
        return blocks

    def _commands_block_text(self) -> str:
        return "\n".join(
            "\n".join(body) for _opener, body in self._commands_blocks()
        )

    def test_commands_section_has_bounded_powershell_blocks(self) -> None:
        blocks = self._commands_blocks()
        for index, (opener, body) in enumerate(blocks, start=1):
            with self.subTest(block=index):
                self.assertEqual(
                    opener,
                    "```powershell",
                    f"llms-install.md '## Commands' block {index} opener is "
                    f"{opener!r}; expected '```powershell'",
                )
                non_empty = [line for line in body if line.strip()]
                self.assertTrue(
                    1 <= len(non_empty) <= 20,
                    f"llms-install.md '## Commands' block {index} has "
                    f"{len(non_empty)} non-empty lines; expected between 1 and 20",
                )

    def test_commands_blocks_stop_on_first_error(self) -> None:
        block_text = self._commands_block_text()
        self.assertIn(
            "$ErrorActionPreference = 'Stop'",
            block_text,
            "llms-install.md '## Commands' blocks must set "
            "$ErrorActionPreference = 'Stop'",
        )
        for index, (_opener, body) in enumerate(self._commands_blocks(), start=1):
            joined = "\n".join(body)
            with self.subTest(block=index):
                self.assertIn(
                    "& {",
                    joined,
                    f"block {index} must be wrapped in '& {{ ... }}' so a block "
                    "pasted into a console aborts on the first throw instead of "
                    "running the next pasted line",
                )
                self.assertTrue(
                    joined.rstrip().endswith("}"),
                    f"block {index} must close its '& {{ ... }}' wrapper",
                )

    def test_every_native_command_checks_last_exit_code(self) -> None:
        native_invocations = (
            re.compile(r"\bwinget\s+install\b"),
            re.compile(r"\buv\s+python\s+(?:install|find)\b"),
            re.compile(r"\buv\s+pip\s+install\b"),
            re.compile(r"&\s*\$Python\b"),
            re.compile(r'&\s*"\$Venv\\Scripts\\dayz-mcp\.exe"\s+setup\b'),
        )
        found = 0
        for index, (_opener, body) in enumerate(self._commands_blocks(), start=1):
            non_empty = [line for line in body if line.strip()]
            for pos, line in enumerate(non_empty):
                match = None
                for pattern in native_invocations:
                    candidate = pattern.search(line)
                    if candidate and (match is None or candidate.start() < match.start()):
                        match = candidate
                if match is None:
                    continue
                found += 1
                tail = line[match.end() :]
                next_line = non_empty[pos + 1] if pos + 1 < len(non_empty) else ""
                with self.subTest(block=index, line=line.strip()):
                    self.assertTrue(
                        "if ($LASTEXITCODE" in tail
                        or "if ($LASTEXITCODE" in next_line,
                        "native command is not followed by an explicit "
                        f"$LASTEXITCODE check: {line.strip()!r}",
                    )
        self.assertGreaterEqual(
            found,
            6,
            "expected at least 6 native invocations in the '## Commands' blocks "
            "(winget, uv python install, uv python find, python -m venv, "
            f"uv pip install, dayz-mcp.exe setup); found {found}",
        )

    def test_installed_version_json_is_compared_before_setup(self) -> None:
        block_text = self._commands_block_text()
        check_pos = block_text.find(
            'Get-FileHash "$Venv\\Lib\\site-packages\\dayz_mcp\\VERSION.json"'
        )
        self.assertNotEqual(
            check_pos,
            -1,
            "llms-install.md '## Commands' must compare the installed "
            "$Venv\\Lib\\site-packages\\dayz_mcp\\VERSION.json with the "
            "downloaded one before running setup",
        )
        setup_pos = block_text.find('dayz-mcp.exe" setup --json')
        self.assertNotEqual(setup_pos, -1)
        self.assertLess(
            check_pos,
            setup_pos,
            "the VERSION.json comparison must run before 'setup'",
        )

    def test_setup_is_invoked_by_absolute_venv_path(self) -> None:
        block_text = self._commands_block_text()
        self.assertIn(
            '& "$Venv\\Scripts\\dayz-mcp.exe" setup --json',
            block_text,
            "the recipe must invoke setup by the venv's absolute dayz-mcp.exe path",
        )
        self.assertNotIn(
            'cd "$Venv\\Scripts"',
            block_text,
            "the recipe must not cd into Scripts and rely on a relative dayz-mcp.exe",
        )
        self.assertNotIn(".\\dayz-mcp.exe setup", block_text)

    def test_block_two_installs_python_before_finding_it(self) -> None:
        # Resuming in a new console after block 1 stopped on a missing uv
        # skipped `uv python install`, so `uv python find` came back empty.
        blocks = self._commands_blocks()
        self.assertEqual(len(blocks), 2)
        second = "\n".join(blocks[1][1])
        install = second.find("uv python install 3.14")
        find = second.find("uv python find")
        self.assertNotEqual(install, -1, "block 2 must run uv python install 3.14")
        self.assertNotEqual(find, -1)
        self.assertLess(install, find)

    def test_profile_trim_keeps_a_drive_root(self) -> None:
        # `"C:\\".TrimEnd('\\')` is `C:`, a relative path that setup resolved
        # against the working directory.
        for doc_name in ("llms-install.md", "QUICKSTART.md"):
            body = _read(doc_name)
            for variable in ("$ServerProfiles", "$ClientProfiles"):
                with self.subTest(doc=doc_name, variable=variable):
                    self.assertIn(
                        f"if ({variable} -match '^[A-Za-z]:$') {{ {variable} += '\\' }}",
                        body,
                    )

    def test_profile_paths_trim_trailing_backslash(self) -> None:
        block_text = self._commands_block_text()
        for variable in ("$ServerProfiles", "$ClientProfiles"):
            with self.subTest(variable=variable):
                self.assertRegex(
                    block_text,
                    rf"{re.escape(variable)}\s*=\s*\"[^\"]*\"\.TrimEnd\('\\'\)",
                    "llms-install.md must strip a trailing backslash from "
                    f"{variable} with .TrimEnd('\\') before passing it to setup "
                    "(PowerShell 5.1 drops the closing quote of a path ending "
                    'in a backslash and delivers client")',
                )

    def test_quickstart_public_steps_route_the_game_through_dayz_test_run(self) -> None:
        body = _read("QUICKSTART.md")
        public, separator, _clone = body.partition(
            "## Development install from a clone"
        )
        self.assertTrue(
            separator,
            "QUICKSTART.md lost the '## Development install from a clone' heading",
        )
        self.assertNotRegex(
            public,
            r"(?i)have an agent read live state|read live state (?:out of|from) your server",
            "the public Quickstart must not promise live game-state reads",
        )
        self.assertIn(
            "**4 — Check the installation.**",
            public,
            "Quickstart step 4 must be the installation check (session_status "
            "and doctor), before any game is started",
        )
        self.assertIn(
            "**5 — Start the game and check it.**",
            public,
            "Quickstart step 5 must be the first game, started by the agent "
            "with dayz_test_run",
        )
        self.assertNotIn("**5 — Check it.**", public)
        step4 = public[public.index("**4 —") : public.index("**5 —")]
        step5 = public[public.index("**5 —") :]
        for token in ("session_status", "doctor --daemon-policy normal --json"):
            self.assertIn(token, step4)
        self.assertRegex(step4, r"(?i)does not read live game")
        # A hand-launched game stays legacy_unbound; a run started by
        # dayz_test_run is ready once the bridge polls.
        for token in ("list_projects", "dayz_test_run", "bridge_status", "`ready.ready` true"):
            self.assertIn(token, step5)
        self.assertIn("legacy_unbound", step5)
        self.assertIn(
            "TrimEnd('\\')",
            body,
            "Quickstart step 3 must also strip a trailing backslash from the "
            "profile paths before calling setup",
        )

    def test_commands_block_is_the_release_wheel_path(self) -> None:
        block_text = self._commands_block_text()
        required_tokens = (
            "uv python install 3.14",
            "uv pip install",
            "--require-hashes",
            "--link-mode=copy",
            "SHA256SUMS.txt",
            "dayz-mcp-requirements.txt",
            "VERSION.json",
            "setup --json",
            "--server-profiles",
            "--client-profiles",
        )
        for token in required_tokens:
            self.assertIn(
                token,
                block_text,
                f"llms-install.md '## Commands' block omits required token "
                f"{token!r} from the release-wheel recipe",
            )
        urls = RELEASE_ASSET_URL_RE.findall(block_text)
        self.assertTrue(
            urls,
            "llms-install.md '## Commands' block names no concrete "
            "releases/download/v.../ asset URL",
        )
        for asset in PUBLISHED_WHEEL_ASSETS:
            self.assertTrue(
                any(url.endswith(f"/{asset}") for url in urls),
                f"llms-install.md '## Commands' block omits the release URL "
                f"for {asset}",
            )
        for token in ("git clone", "install-mcp.ps1", "uvx", "pip install --user"):
            self.assertNotIn(
                token,
                block_text,
                f"llms-install.md '## Commands' block still carries {token!r}",
            )
        for line in block_text.splitlines():
            if "pip install" in line:
                self.assertIn(
                    "--require-hashes",
                    line,
                    "llms-install.md '## Commands' block runs pip without "
                    f"--require-hashes: {line!r}",
                )
        self.assertIsNone(
            re.search(r"\buv\s+venv\b", block_text),
            "llms-install.md '## Commands' block uses forbidden 'uv venv': "
            "its launcher starts from another directory, which makes the "
            "installed daemon block other instances; use python -m venv",
        )

    def test_guide_sells_the_published_wheel_path(self) -> None:
        body = _read("llms-install.md")
        lowered = body.casefold()
        release = f"v{_project_version()}"
        self.assertNotIn("no clone.", lowered)
        self.assertNotIn("without a clone", lowered)
        self.assertNotIn("sin clonar", lowered)
        self.assertIn(
            "https://github.com/willy92wins/dayz-mcp/releases/download/"
            f"{release}/dayz-mcp-requirements.txt",
            body,
            f"llms-install.md must point at the published {release} requirements "
            "asset that the wheel install consumes",
        )
        self.assertNotIn(
            "v1.6",
            body,
            "llms-install.md still names the v1.6 release that the wheel "
            "install of this branch does not use",
        )
        for phrase in STALE_CLONE_ONLY_PHRASES:
            self.assertNotIn(
                phrase,
                lowered,
                f"llms-install.md still carries the stale phrase {phrase!r}",
            )
        for doc_name in USER_GUIDE_DOCS:
            other = _read(doc_name).casefold()
            with self.subTest(doc=doc_name):
                for phrase in STALE_CLONE_ONLY_PHRASES:
                    self.assertNotIn(
                        phrase,
                        other,
                        f"{doc_name} still carries the stale phrase {phrase!r}",
                    )

    def _assert_wheel_path_takes_either_client(self, body: str, label: str) -> None:
        lowered = body.casefold()
        self.assertNotIn("codex is optional", lowered, label)
        self.assertIn("Python 3.11", body, label)
        self.assertIn("Claude Code", body, label)
        self.assertIn("Codex", body, label)
        self.assertIn("native", lowered, label)
        self.assertIn("claude.exe", body, label)
        self.assertIn("codex.exe", body, label)
        self.assertIn("installer_cli_missing", body, label)
        self.assertIn("--clients", body, label)
        self.assertRegex(
            body,
            r"Claude Code or Codex",
            f"{label}: the release install must name Claude Code and Codex as "
            "alternative clients",
        )
        self.assertRegex(
            body,
            r"(?i)either (?:one|client)(?: of the two| of them)? is enough",
            f"{label}: the release install must say that either client is enough",
        )
        for old in ("requires claude code", "codex-only support"):
            self.assertNotIn(
                old,
                lowered,
                f"{label}: the guide still says that a Codex-only host is not "
                f"supported yet ({old!r})",
            )

    def test_setup_accepts_python_311_and_native_claude_code_or_codex(self) -> None:
        body = _read("llms-install.md")
        self._assert_wheel_path_takes_either_client(body, "llms-install.md")

    def test_wheel_guide_going_back_to_claude_code_only_turns_red(self) -> None:
        body = _read("llms-install.md")
        old_sentence = (
            " `dayz-mcp setup` requires Claude Code today: a Codex-only host "
            "stops with `installer_cli_missing` for the claude role, and "
            "Codex-only support comes later.\n"
        )
        with self.assertRaises(AssertionError):
            self._assert_wheel_path_takes_either_client(
                body + old_sentence, "llms-install.md + old sentence"
            )
        claude_only = body.replace("Claude Code or Codex", "Claude Code")
        self.assertNotEqual(claude_only, body)
        with self.assertRaises(AssertionError):
            self._assert_wheel_path_takes_either_client(
                claude_only, "llms-install.md without Codex as a choice"
            )

    def test_guide_documents_workshop_mod_and_client_profiles(self) -> None:
        body = _read("llms-install.md")
        workshop_id = _module_string_constant(
            "tools/dayz_mcp/setup_cmd.py", "WORKSHOP_ITEM_ID"
        )
        self.assertIn(
            rf"steamapps\workshop\content\221100\{workshop_id}",
            body,
        )
        self.assertIn("-mod=", body)
        self.assertIn("-profiles=", body)
        self.assertIn("--client-profiles", body)
        self.assertIn("--client-profiles", self._commands_block_text())
        self.assertIn("--server-profiles", self._commands_block_text())
        self.assertIn("mod_arg", body)
        self.assertIn("server_profiles_arg", body)
        self.assertIn("client_profiles_arg", body)
        self.assertRegex(
            body,
            r"Without `--client-profiles`.{0,120}dayz_mcp\.json"
            r"|without `--client-profiles`.{0,120}dayz_mcp\.json",
            "llms-install.md must say that without --client-profiles setup "
            "writes dayz_mcp.json into its own default profiles folder",
        )

    def test_doctor_check_uses_doctor_module_and_daemon_policy(self) -> None:
        body = _read("llms-install.md")
        self.assertIn(
            "-m dayz_mcp.doctor --daemon-policy normal --json",
            body,
        )
        self.assertIsNone(
            re.search(r"-m dayz_mcp doctor\b", body),
            "llms-install.md must not invoke `python -m dayz_mcp doctor` "
            "(that hits server.run and requires --keyfile)",
        )

    def test_doctor_remedy_is_not_promised_for_every_finding(self) -> None:
        body = _read("llms-install.md")
        self.assertNotIn(
            "each finding carries a `remedy`",
            body,
            "llms-install.md promises a remedy on findings that carry none; "
            "say to follow it only when the finding has one",
        )
        self.assertGreaterEqual(
            body.count("follow its `remedy` when it has one"),
            2,
            "both doctor passages of llms-install.md must say to follow the "
            "remedy only when the finding has one",
        )

    def test_requirements_docs_do_not_carry_a_stale_verified_version(self) -> None:
        current = f"v{_project_version()}"
        for doc_name in ("README.md", "docs/INSTALL.md"):
            body = _read(doc_name)
            with self.subTest(doc=doc_name):
                self.assertRegex(body, r"DayZ 1\.30")
                self.assertIn("1.30.164484", body)
                named = re.findall(r"\bv(\d+(?:\.\d+)+)\s+is verified\b", body)
                stale = [tag for tag in named if f"v{tag}" != current]
                self.assertEqual(
                    stale,
                    [],
                    f"{doc_name} still says v{stale[0] if stale else ''} is "
                    f"verified while tools/pyproject.toml is {current}",
                )

    def test_changelog_1_6_does_not_promise_no_clone_install(self) -> None:
        changelog = _read("CHANGELOG.md")
        start = changelog.index("## [1.6]")
        end = changelog.index("## [1.5]")
        section = changelog[start:end].casefold()
        self.assertNotIn("without a clone", section)
        self.assertNotIn("from the github release with uv", section)

    def test_powershell_invokes_dayz_mcp_exe_with_dot_slash(self) -> None:
        text = _read("llms-install.md")
        self.assertIn(
            ".\\dayz-mcp.exe",
            text,
            "llms-install.md must tell a clean PowerShell to invoke "
            ".\\dayz-mcp.exe, not a bare dayz-mcp or dayz-mcp.exe",
        )
        bare = re.compile(r"(?m)(?:^|[;&|]\s*)dayz-mcp(?:\.exe)?\b")
        for opener, body in _extract_fenced_blocks(
            text.splitlines(), context="llms-install.md"
        ):
            if not opener.endswith("powershell"):
                continue
            joined = "\n".join(body)
            self.assertIsNone(
                bare.search(joined),
                "a PowerShell block invokes dayz-mcp without the .\\ prefix: "
                f"{joined!r}",
            )

    def test_exit_2_is_not_always_a_missing_list(self) -> None:
        text = _read("llms-install.md")
        self.assertRegex(
            text,
            r"exit(?:s| code)? 2.{0,160}missing",
        )
        self.assertRegex(
            text,
            r"missing.{0,120}empty.{0,80}error|error.{0,80}missing.{0,80}empty",
            "llms-install.md must say that exit 2 with an empty missing list "
            "is read from error, not treated as missing",
        )


    def test_workshop_item_id_is_digits_and_matches_all_workshop_links(self) -> None:
        workshop_id = _module_string_constant(
            "tools/dayz_mcp/setup_cmd.py", "WORKSHOP_ITEM_ID"
        )
        self.assertIsNotNone(
            re.fullmatch(r"[0-9]+", workshop_id),
            f"tools/dayz_mcp/setup_cmd.py WORKSHOP_ITEM_ID is {workshop_id!r}; "
            "expected non-empty ASCII digits",
        )
        for doc_name in ("llms-install.md", "README.md", "QUICKSTART.md"):
            ids = _WORKSHOP_LINK_RE.findall(_read(doc_name))
            if doc_name == "llms-install.md":
                self.assertGreaterEqual(
                    len(ids),
                    1,
                    "llms-install.md has no Steam Workshop item link; expected at "
                    "least one carrying tools/dayz_mcp/setup_cmd.py "
                    f"WORKSHOP_ITEM_ID {workshop_id!r}",
                )
            bad_ids = [found for found in ids if found != workshop_id]
            self.assertEqual(
                bad_ids,
                [],
                f"{doc_name} Steam Workshop link id(s) {bad_ids!r} differ from "
                f"tools/dayz_mcp/setup_cmd.py WORKSHOP_ITEM_ID {workshop_id!r}",
            )

    def test_readme_and_quickstart_link_to_llms_install(self) -> None:
        self.assertTrue(
            (REPO / "llms-install.md").is_file(),
            "llms-install.md is missing from the repository root while README.md "
            "and QUICKSTART.md link to it",
        )
        for doc_name in ("README.md", "QUICKSTART.md"):
            self.assertIn(
                "](llms-install.md)",
                _read(doc_name),
                f"{doc_name} does not link to llms-install.md with "
                "'](llms-install.md)'",
            )

    def test_release_runbook_step_1_names_llms_install(self) -> None:
        lines = _read("docs/RELEASE.md").splitlines()
        step1_indices = [
            idx for idx, line in enumerate(lines) if line.startswith("## 1.")
        ]
        step2_indices = [
            idx for idx, line in enumerate(lines) if line.startswith("## 2.")
        ]
        self.assertEqual(
            len(step1_indices),
            1,
            f"docs/RELEASE.md must have exactly one '## 1.' heading (found {len(step1_indices)})",
        )
        self.assertEqual(
            len(step2_indices),
            1,
            f"docs/RELEASE.md must have exactly one '## 2.' heading (found {len(step2_indices)})",
        )
        self.assertLess(
            step1_indices[0],
            step2_indices[0],
            f"docs/RELEASE.md '## 1.' (line {step1_indices[0] + 1}) must precede "
            f"'## 2.' (line {step2_indices[0] + 1})",
        )
        step1_text = "\n".join(lines[step1_indices[0] : step2_indices[0]])
        self.assertIn(
            "llms-install.md",
            step1_text,
            "docs/RELEASE.md step 1 ('## 1.' to '## 2.') does not name "
            "'llms-install.md' as a file to update with tools/pyproject.toml",
        )

    def test_quickstart_does_not_prescribe_v15_addon_zip_for_current_clone(self) -> None:
        body = _read("QUICKSTART.md")
        self.assertNotIn(
            "DayZ_MCP-v1.5-addon.zip",
            body,
            "QUICKSTART must not prescribe the v1.5 addon zip for a current clone",
        )
        self.assertIn(
            "https://github.com/willy92wins/dayz-mcp/releases/download/v1.5/VERSION.json",
            body,
        )
        self.assertIn("git checkout v1.5", body)
        self.assertRegex(body, r"version_mismatch|bridge_version")
        self.assertRegex(body, r"(?i)historical")

    def test_quickstart_and_readme_register_require_claude_and_codex(self) -> None:
        # llms-install.md now installs the release wheel through `dayz-mcp
        # setup`; the clone installer's -Register pre-check lives in the two
        # development guides that still document it.
        for doc_name in ("QUICKSTART.md", "README.md"):
            body = _read(doc_name)
            with self.subTest(doc=doc_name):
                lowered = body.casefold()
                self.assertNotIn("codex is optional", lowered)
                self.assertNotIn("from claude alone", lowered)
                self.assertIn("-Register", body)
                self.assertIn("Claude", body)
                self.assertIn("Codex", body)
                self.assertIn("registration check failed for Codex", body)

    def _assert_register_precheck_docs(self, body: str, doc_name: str) -> None:
        lowered = body.casefold()
        self.assertNotIn("for the add itself", lowered)
        self.assertNotIn("shim is fine", lowered)
        self.assertNotIn("the printed lines run automatically", lowered)
        self.assertNotIn("claude.cmd", body)
        self.assertIn("pre-check", lowered)
        self.assertIn("codex.cmd", body)
        self.assertIn("claude.exe", body)
        self.assertIn("codex.exe", body)
        self.assertIn("install_mcp.py", body)
        self.assertIn("installer_cli_not_native_exe", body)
        self.assertRegex(
            body,
            r"(?s)mcp add.{0,80}(by hand|a mano|manual)"
            r"|(by hand|a mano|manual).{0,80}mcp add",
            f"{doc_name} must say the printed mcp add lines are only "
            "for doing the registration by hand",
        )

    def test_register_docs_distinguish_precheck_from_native_exe(self) -> None:
        for doc_name in ("QUICKSTART.md", "README.md"):
            body = _read(doc_name)
            with self.subTest(doc=doc_name):
                self._assert_register_precheck_docs(body, doc_name)

    def test_register_docs_reject_claude_cmd_precheck_and_automatic_printed_lines(self) -> None:
        """Mutations the looser wording test accepted must now fail."""
        precheck = r"The pre-check uses\s+`claude`\s*/\s*`codex\.cmd`"
        for doc_name in ("QUICKSTART.md", "README.md"):
            body = _read(doc_name)
            self.assertRegex(body, precheck, f"{doc_name} lost the pre-check sentence")
            with self.subTest(doc=doc_name, mutation="claude.cmd"):
                mutated, n = re.subn(
                    precheck,
                    "The pre-check uses `claude.cmd` / `codex.cmd`",
                    body,
                    count=1,
                )
                self.assertEqual(n, 1)
                with self.assertRaises(AssertionError):
                    self._assert_register_precheck_docs(mutated, doc_name)
            with self.subTest(doc=doc_name, mutation="automatic"):
                mutated = body + "\nThe printed lines run automatically.\n"
                with self.assertRaises(AssertionError):
                    self._assert_register_precheck_docs(mutated, doc_name)

    @slow_test
    def test_documented_release_assets_return_http_200(self) -> None:
        """Every concrete GitHub release asset URL in the user guides must exist.

        The no-clone install path advertised a requirements file that returned
        404. The test fails if the guides name no asset to check. HTTP 403/404
        are failures once the release tag is published; only a network or
        timeout error is treated as offline. Only the release tag of the
        version in tools/pyproject.toml may be unpublished (its release page
        answers 404 while preparing the next release), so its assets are not
        required to exist and the test skips while naming that tag; a 404 on
        any other tag's page is an errata and its assets stay in the check.
        An offline release tag page adds no skip of its own: its assets stay
        in the check and their GET decides.
        """
        doc_texts = {name: _read(name) for name in USER_GUIDE_DOCS}
        found = collect_documented_release_asset_urls(doc_texts)
        self.assertGreater(
            len(found),
            0,
            "user guides document no release asset URL to verify; the GET "
            "must fail when it finds 0 URLs",
        )

        tags: list[str] = []
        for _rel, url in found:
            tag = release_tag_from_asset_url(url)
            if tag is not None and tag not in tags:
                tags.append(tag)
        tag_statuses: dict[str, str] = {}
        for tag in tags:
            status, error = fetch_url_status(
                f"https://github.com/willy92wins/dayz-mcp/releases/tag/{tag}"
            )
            tag_statuses[tag] = classify_release_tag_page(status, error)
        expected_unpublished_tag = f"v{_project_version()}"
        to_check, unpublished = partition_urls_by_tag_status(
            found,
            tag_statuses,
            expected_unpublished_tag=expected_unpublished_tag,
        )

        outcomes: list[tuple[str, str, int | None, Exception | None]] = []
        for rel, url in to_check:
            status, error = fetch_url_status(url)
            outcomes.append((rel, url, status, error))

        _successes, failures, offline = summarize_release_asset_gets(outcomes)
        outcome = decide_release_asset_check(
            failures=failures, offline=offline, unpublished=unpublished
        )
        if outcome is None:
            return
        verdict, message = outcome
        if verdict == "fail":
            self.fail(message)
        self.skipTest(message)


class DocumentedReleaseAssetGetHelpersTest(unittest.TestCase):
    def test_zero_urls_is_a_failure_not_a_pass(self) -> None:
        found = collect_documented_release_asset_urls(
            {name: "no asset URLs here" for name in USER_GUIDE_DOCS}
        )
        self.assertEqual(found, [])

    def test_collects_urls_only_from_user_guides(self) -> None:
        self.assertEqual(
            USER_GUIDE_DOCS,
            ("llms-install.md", "README.md", "QUICKSTART.md"),
        )
        self.assertNotIn("plans/", USER_GUIDE_DOCS)
        self.assertNotIn("reviews/", USER_GUIDE_DOCS)
        url = (
            "https://github.com/willy92wins/dayz-mcp/releases/download/"
            "v1.5/DayZ_MCP-v1.5-addon.zip"
        )
        found = collect_documented_release_asset_urls(
            {
                "QUICKSTART.md": f"see {url}",
                "plans/secret.md": "https://github.com/willy92wins/dayz-mcp/"
                "releases/download/v1.6/dayz-mcp-requirements.txt",
                "reviews/note.md": "https://github.com/willy92wins/dayz-mcp/"
                "releases/download/v0.0/ignored.whl",
            }
        )
        self.assertEqual(found, [("QUICKSTART.md", url)])

    def test_http_403_and_404_are_not_offline(self) -> None:
        import urllib.error

        for code in (403, 404):
            error = urllib.error.HTTPError(
                url="https://example.invalid/asset",
                code=code,
                msg="gone",
                hdrs=None,
                fp=None,
            )
            with self.subTest(code=code):
                self.assertFalse(is_offline_get_error(error))
                self.assertIsInstance(error, urllib.error.URLError)

    def test_network_and_timeout_errors_are_offline(self) -> None:
        import urllib.error

        self.assertTrue(
            is_offline_get_error(urllib.error.URLError("name or service not known"))
        )
        self.assertTrue(is_offline_get_error(TimeoutError("timed out")))

    def test_mixed_200_and_timeout_is_a_failure(self) -> None:
        successes, failures, offline = summarize_release_asset_gets(
            [
                ("QUICKSTART.md", "https://example.invalid/a", 200, None),
                (
                    "QUICKSTART.md",
                    "https://example.invalid/b",
                    None,
                    TimeoutError("timed out"),
                ),
            ]
        )
        self.assertEqual(successes, 1)
        self.assertTrue(
            failures,
            "a mix of HTTP 200 and a timeout must be a failure, not a pass or skip",
        )
        self.assertEqual(offline, [])

    def test_all_timeouts_stay_offline(self) -> None:
        successes, failures, offline = summarize_release_asset_gets(
            [
                (
                    "QUICKSTART.md",
                    "https://example.invalid/a",
                    None,
                    TimeoutError("timed out"),
                )
            ]
        )
        self.assertEqual(successes, 0)
        self.assertEqual(failures, [])
        self.assertEqual(len(offline), 1)

    def test_release_tag_from_asset_url(self) -> None:
        cases = (
            (
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v2.0/VERSION.json",
                "v2.0",
            ),
            (
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v1.5/DayZ_MCP-v1.5-addon.zip",
                "v1.5",
            ),
            (
                "https://github.com/willy92wins/dayz-mcp/releases/tag/v2.0",
                None,
            ),
            (
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v2.0/",
                None,
            ),
        )
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(release_tag_from_asset_url(url), expected)

    def test_classify_release_tag_page(self) -> None:
        import urllib.error

        def http_error(code: int) -> urllib.error.HTTPError:
            return urllib.error.HTTPError(
                url="https://example.invalid/tag", code=code, msg="x", hdrs=None, fp=None
            )

        cases = (
            (200, None, "published"),
            (404, None, "missing"),
            (None, http_error(404), "missing"),
            (None, http_error(403), "unknown"),
            (None, urllib.error.URLError("name or service not known"), "offline"),
            (503, None, "unknown"),
        )
        for status, error, expected in cases:
            with self.subTest(status=status, error=error):
                self.assertEqual(classify_release_tag_page(status, error), expected)
                if isinstance(error, urllib.error.HTTPError):
                    error.close()

    def test_unpublished_tag_does_not_hide_a_failure_of_a_published_tag(self) -> None:
        found = [
            (
                "llms-install.md",
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v2.0/VERSION.json",
            ),
            (
                "QUICKSTART.md",
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v1.6/VERSION.json",
            ),
        ]
        to_check, unpublished = partition_urls_by_tag_status(
            found,
            {"v2.0": "missing", "v1.6": "published"},
            expected_unpublished_tag="v2.0",
        )
        self.assertEqual(unpublished, ["v2.0"])
        self.assertEqual(to_check, [found[1]])
        _successes, failures, _offline = summarize_release_asset_gets(
            [("QUICKSTART.md", found[1][1], 404, None)]
        )
        self.assertEqual(len(failures), 1)
        self.assertEqual(unpublished, ["v2.0"])

    def test_a_404_page_for_any_other_tag_stays_in_the_check(self) -> None:
        found = [
            (
                "README.md",
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v1.99/VERSION.json",
            )
        ]
        to_check, unpublished = partition_urls_by_tag_status(
            found,
            {"v1.99": "missing"},
            expected_unpublished_tag="v2.0",
        )
        self.assertEqual(unpublished, [])
        self.assertEqual(to_check, found)

    def test_unknown_tag_status_keeps_its_assets_in_the_check(self) -> None:
        found = [
            (
                "llms-install.md",
                "https://github.com/willy92wins/dayz-mcp/releases/download/"
                "v2.0/VERSION.json",
            )
        ]
        to_check, unpublished = partition_urls_by_tag_status(
            found,
            {"v2.0": "unknown"},
            expected_unpublished_tag="v2.0",
        )
        self.assertEqual(unpublished, [])
        self.assertEqual(to_check, found)

    def test_a_typo_tag_404_fails_the_documented_asset_check(self) -> None:
        """The review repro: a 404 page for v1.99 must not skip as pending."""
        import sys
        from unittest import mock

        test_module = sys.modules[__name__]
        original_read = _read
        docs = {
            "llms-install.md": "https://github.com/willy92wins/dayz-mcp/"
            "releases/download/v1.5/VERSION.json",
            "README.md": "https://github.com/willy92wins/dayz-mcp/"
            "releases/download/v1.99/VERSION.json",
            "QUICKSTART.md": "",
        }
        case = LlmsInstallDocsTest(
            "test_documented_release_assets_return_http_200"
        )
        with mock.patch.object(
            test_module,
            "_read",
            side_effect=lambda rel: docs[rel] if rel in docs else original_read(rel),
        ), mock.patch.object(
            test_module,
            "fetch_url_status",
            side_effect=lambda url, timeout=30: (200, None)
            if "/v1.5" in url
            else (404, None),
        ):
            with self.assertRaises(AssertionError) as caught:
                case.test_documented_release_assets_return_http_200()
        self.assertIn("v1.99/VERSION.json", str(caught.exception))

    def test_an_offline_tag_page_with_every_asset_at_200_does_not_skip(self) -> None:
        """The review repro: a transient tag-page failure must not skip a pass."""
        import sys
        import urllib.error
        from unittest import mock

        test_module = sys.modules[__name__]
        original_read = _read
        pending = f"v{_project_version()}"
        docs = {
            "llms-install.md": "https://github.com/willy92wins/dayz-mcp/"
            f"releases/download/{pending}/VERSION.json",
            "README.md": "",
            "QUICKSTART.md": "",
        }
        case = LlmsInstallDocsTest(
            "test_documented_release_assets_return_http_200"
        )
        calls: list[str] = []

        def fetch(url: str, timeout: float = 30) -> tuple[int | None, Exception | None]:
            calls.append(url)
            if "/releases/tag/" in url:
                return None, urllib.error.URLError("name or service not known")
            return 200, None

        with mock.patch.object(
            test_module,
            "_read",
            side_effect=lambda rel: docs[rel] if rel in docs else original_read(rel),
        ), mock.patch.object(test_module, "fetch_url_status", side_effect=fetch):
            case.test_documented_release_assets_return_http_200()
        self.assertEqual(
            len(calls),
            2,
            "the tag page and the asset were both requested",
        )


class StorageRotationDocsTest(unittest.TestCase):
    """docs/LIMITS.md and llms-install.md describe storage_1 as the code does."""

    LIMITS_MARKER = "**A test run sets aside the saved world of the mission.**"

    def _limits_section(self) -> str:
        text = _read("docs/LIMITS.md")
        self.assertIn(
            self.LIMITS_MARKER,
            text,
            "docs/LIMITS.md lost its storage_1 section",
        )
        start = text.index(self.LIMITS_MARKER)
        end = text.find("\n**", start + len(self.LIMITS_MARKER))
        return text[start:] if end == -1 else text[start:end]

    def test_limits_and_install_guide_name_the_documented_storage_fields(self) -> None:
        limits = " ".join(self._limits_section().split())
        for token in (
            "storage_1",
            "storage_1.modset-<date>-<seal>",
            "storage_rotated",
            "storage_backup",
            "storage_reset_notice",
            'storage_policy="keep"',
            ".marker.json",
            "storage_1.modset.json",
            "Nothing is deleted",
        ):
            with self.subTest(doc="docs/LIMITS.md", token=token):
                self.assertIn(
                    token,
                    limits,
                    f"docs/LIMITS.md storage_1 section no longer names {token!r}",
                )
        install = _read("llms-install.md")
        with self.subTest(doc="llms-install.md", token="storage_1"):
            self.assertIn("storage_1", install)
        with self.subTest(doc="llms-install.md", token="nothing is deleted"):
            self.assertIn("nothing is deleted", install.casefold())
        with self.subTest(doc="llms-install.md", token="docs/LIMITS.md"):
            self.assertIn("docs/LIMITS.md", install)

    def test_code_carries_the_names_the_docs_promise(self) -> None:
        storage_source = _read("tools/dayz_mcp/dayz_test_storage.py")
        for literal in (
            'STORAGE_NAME = "storage_1"',
            'MARKER_NAME = "storage_1.modset.json"',
            'RESET_NOTICE = "mission_world_and_character_reset"',
            'KEEP_NOTICE = "storage_kept_by_policy"',
            'backup = f"{STORAGE_NAME}.modset-{_backup_stamp(now)}-{old_seal8}"',
            'marker_backup = f"{backup}.marker.json"',
        ):
            with self.subTest(literal=literal):
                self.assertIn(
                    literal,
                    storage_source,
                    f"dayz_test_storage.py no longer carries {literal!r}",
                )
        tool_source = _read("tools/dayz_mcp/dayz_test_tool.py")
        for field_name in (
            "storage_rotated",
            "storage_backup",
            "storage_reset_notice",
            "storage_policy",
        ):
            with self.subTest(field=field_name):
                self.assertIn(
                    field_name,
                    tool_source,
                    f"dayz_test_tool.py no longer carries {field_name}",
                )
        request_source = _read("tools/dayz_mcp/dayz_test_request.py")
        self.assertRegex(
            request_source,
            r'storage_policy\s+not\s+in\s+\{"rotate",\s*"keep"\}',
            "dayz_test_request.py no longer accepts exactly rotate and keep",
        )

    def test_rotate_and_keep_behave_as_the_limits_page_says(self) -> None:
        import json
        from tempfile import TemporaryDirectory

        from dayz_mcp import dayz_test_storage as storage

        def make_mission(root: Path, seal: str) -> Path:
            mission = root / "dayzOffline.chernarusplus"
            tree = mission / storage.STORAGE_NAME
            (tree / "players").mkdir(parents=True)
            (tree / "players" / "p1.bin").write_bytes(b"world-and-characters")
            marker = {
                "schema_version": storage.MARKER_SCHEMA_VERSION,
                "algorithm": storage.MARKER_ALGORITHM,
                "seal": seal,
                "project": "DayZ_MCP",
            }
            (mission / storage.MARKER_NAME).write_text(
                json.dumps(marker), encoding="utf-8"
            )
            return mission

        old_seal = "a" * 64
        new_seal = "b" * 64
        with TemporaryDirectory() as temp:
            root = Path(temp)
            # Another mod set wrote the world: it is renamed, not deleted.
            mission = make_mission(root / "rotate", old_seal)
            result = storage.prepare_storage(
                str(mission),
                seal=new_seal,
                project="DayZ_MCP",
                now=1_756_000_000.0,
                txid="0" * 32,
                policy="rotate",
            )
            self.assertTrue(result.launch_allowed)
            self.assertTrue(result.storage_rotated)
            self.assertEqual(result.storage_reset_notice, storage.RESET_NOTICE)
            backup = result.storage_backup
            self.assertIsNotNone(backup)
            self.assertRegex(
                str(backup),
                r"^storage_1\.modset-\d{8}-\d{6}-" + old_seal[:8] + r"$",
            )
            self.assertTrue((mission / str(backup) / "players" / "p1.bin").is_file())
            self.assertTrue((mission / (str(backup) + ".marker.json")).is_file())
            self.assertFalse((mission / storage.STORAGE_NAME).exists())

            # storage_policy="keep": the world stays in place for the test.
            mission = make_mission(root / "keep", old_seal)
            result = storage.prepare_storage(
                str(mission),
                seal=new_seal,
                project="DayZ_MCP",
                now=1_756_000_000.0,
                txid="1" * 32,
                policy="keep",
            )
            self.assertTrue(result.launch_allowed)
            self.assertFalse(result.storage_rotated)
            self.assertIsNone(result.storage_backup)
            self.assertEqual(result.storage_reset_notice, storage.KEEP_NOTICE)
            self.assertTrue(
                (mission / storage.STORAGE_NAME / "players" / "p1.bin").is_file()
            )
            backups = [
                entry.name
                for entry in mission.iterdir()
                if entry.name.startswith(storage.STORAGE_NAME + ".modset-")
            ]
            self.assertEqual(
                backups,
                [],
                "keep must not set the world aside",
            )


class UpdatingFromEarlierVersionDocsTest(unittest.TestCase):
    """A guide says how to update from an earlier version, within its limits."""

    LLMS_HEADING = "## Updating from an earlier version"
    INSTALL_HEADING = "## Updating"
    LLMS_MAX_LINES = 35
    INSTALL_MAX_LINES = 25

    def _llms_section(self) -> str:
        body = _extract_h2_section(
            _read("llms-install.md"), self.LLMS_HEADING, doc_name="llms-install.md"
        )
        return "\n".join([self.LLMS_HEADING, *body])

    def _install_section(self) -> str:
        body = _extract_h2_section(
            _read("docs/INSTALL.md"), self.INSTALL_HEADING, doc_name="docs/INSTALL.md"
        )
        return "\n".join([self.INSTALL_HEADING, *body])

    def test_sections_exist_and_respect_their_line_limits(self) -> None:
        for label, section, limit in (
            ("llms-install.md '## Updating from an earlier version'", self._llms_section(), self.LLMS_MAX_LINES),
            ("docs/INSTALL.md '## Updating'", self._install_section(), self.INSTALL_MAX_LINES),
        ):
            with self.subTest(section=label):
                lines = section.splitlines()
                self.assertLessEqual(
                    len(lines),
                    limit,
                    f"{label} has {len(lines)} lines; limit is {limit}",
                )

    def test_llms_section_follows_checking_the_installation_later(self) -> None:
        headings = [
            line.strip()
            for line in _read("llms-install.md").splitlines()
            if line.startswith("## ")
        ]
        self.assertIn(
            "## Checking the installation later",
            headings,
            "llms-install.md lost '## Checking the installation later'",
        )
        index = headings.index("## Checking the installation later")
        self.assertLess(index + 1, len(headings))
        self.assertEqual(
            headings[index + 1],
            self.LLMS_HEADING,
            "the updating section must come right after "
            "'## Checking the installation later'",
        )

    def test_install_section_comes_before_tests(self) -> None:
        headings = [
            line.strip()
            for line in _read("docs/INSTALL.md").splitlines()
            if line.startswith("## ")
        ]
        self.assertIn(self.INSTALL_HEADING, headings)
        self.assertIn("## Tests", headings)
        self.assertLess(
            headings.index(self.INSTALL_HEADING),
            headings.index("## Tests"),
            "docs/INSTALL.md '## Updating' must come before '## Tests'",
        )

    def test_llms_section_closes_clients_before_running_block_2(self) -> None:
        section = self._llms_section().casefold()
        close_pos = section.find("close dayz")
        run_pos = section.find("run block 2")
        self.assertNotEqual(
            close_pos, -1, "the updating section does not tell to close DayZ"
        )
        self.assertNotEqual(
            run_pos, -1, "the updating section does not tell to run block 2"
        )
        self.assertLess(
            close_pos,
            run_pos,
            "closing the clients and waiting for the daemon must come before "
            "running block 2",
        )

    def test_llms_section_names_setup_error_codes(self) -> None:
        section = self._llms_section()
        setup_source = _read("tools/dayz_mcp/setup_cmd.py")
        for code in ("runs_backup_gate_failed", "halves_mismatch"):
            with self.subTest(code=code):
                self.assertIn(
                    code,
                    section,
                    f"llms-install.md updating section does not name {code}",
                )
                self.assertIn(
                    code,
                    setup_source,
                    f"setup_cmd.py no longer knows the error code {code}",
                )

    def test_llms_section_daemon_listing_prints_the_command_line_it_matches(self) -> None:
        section = self._llms_section()
        contract = _read("tools/dayz_mcp/daemon_contract.py")
        argv = contract[contract.index("def build_daemon_argv") :]
        positions = [
            argv.index(token) for token in ('"-m"', '"dayz_mcp"', '"--daemon"')
        ]
        self.assertEqual(
            positions,
            sorted(positions),
            "the daemon argv contract no longer passes -m dayz_mcp --daemon in order",
        )
        listings = [line for line in section.splitlines() if "Get-CimInstance" in line]
        self.assertEqual(
            len(listings),
            1,
            "the updating section must have one process-listing command",
        )
        command = listings[0]
        self.assertIn(
            "-m dayz_mcp --daemon",
            command,
            "the listing must match the contiguous daemon argv",
        )
        self.assertNotIn(
            "dayz_mcp.*--daemon",
            section,
            "the loose 'dayz_mcp.*--daemon' regex also matches unrelated python "
            "processes and other --client commands",
        )
        self.assertRegex(
            command,
            r"\|\s*(Format-List|Select-Object)[^|]*\bCommandLine\b",
            "the listing must print CommandLine so the reader can see which "
            "process and --instance each row is",
        )
        self.assertIn(
            "command line",
            section.casefold(),
            "the section must tell the reader to read each command line before "
            "stopping it",
        )

    def test_install_updating_launcher_errors_are_the_ones_the_loader_raises(self) -> None:
        section = self._install_section()
        loader = _read("tools/dayz_mcp/native_bundle.py")
        tool = _read("tools/dayz_mcp/dayz_test_tool.py")
        self.assertIn(
            '_EXTERNAL_DRIFT = "invalid_native_launcher_bundle__external_drift"', tool
        )
        self.assertIn("invalid_native_launcher_bundle__{first['key']}", loader)
        for name in ("src/app_main.py", "src/launcher.cpp"):
            self.assertIn(name, loader)
        for token in (
            "invalid_native_launcher_bundle__external_drift",
            "launcher_renew",
            "invalid_native_launcher_bundle__<pin_key>",
            "invalid_native_launcher_bundle",
            "src/app_main.py",
            "src/launcher.cpp",
        ):
            with self.subTest(token=token):
                self.assertIn(
                    token,
                    section,
                    f"docs/INSTALL.md '## Updating' does not name {token}",
                )
        for module in (
            "dayz_test_readiness.py",
            "dayz_test_request.py",
            "dayz_test_worker.py",
            "native_broker_protocol.py",
        ):
            with self.subTest(module=module):
                self.assertIn(module, loader)
                self.assertIn(
                    module,
                    section,
                    "docs/INSTALL.md '## Updating' does not name the pinned "
                    f"module {module}",
                )
        refused = [
            line for line in section.splitlines() if "launcher_renewal_refused" in line
        ]
        self.assertTrue(
            refused,
            "docs/INSTALL.md '## Updating' does not mention "
            "launcher_renewal_refused_<reason>",
        )
        for line in refused:
            self.assertIn(
                "external",
                line.casefold(),
                "launcher_renewal_refused_<reason> is only the answer when a "
                "sealed external drifted: state that on the same line",
            )

    def test_llms_section_links_removed_tools_to_the_changelog(self) -> None:
        section = self._llms_section()
        self.assertIn("CHANGELOG.md#removed-breaking", section)
        self.assertIn(
            "removed-breaking",
            _heading_anchors("CHANGELOG.md"),
            "CHANGELOG.md lost the 'Removed (breaking)' heading",
        )

    def test_readme_and_install_links_to_the_updating_section_resolve(self) -> None:
        anchor = "updating-from-an-earlier-version"
        self.assertIn(anchor, _heading_anchors("llms-install.md"))
        for doc_name in ("README.md", "QUICKSTART.md", "docs/INSTALL.md"):
            with self.subTest(doc=doc_name):
                self.assertIn(
                    f"llms-install.md#{anchor}",
                    _read(doc_name),
                    f"{doc_name} does not link to the updating section of "
                    "llms-install.md",
                )
                checked = 0
                for path, link_anchor in _relative_links(doc_name):
                    if path != "llms-install.md" or not link_anchor:
                        continue
                    checked += 1
                    self.assertIn(
                        link_anchor,
                        _heading_anchors("llms-install.md"),
                        f"{doc_name} links to llms-install.md#{link_anchor}, "
                        "which is not a heading of llms-install.md",
                    )
                self.assertGreaterEqual(checked, 1)


class FirstRunAndRemovalDocsTest(unittest.TestCase):
    """The 2.0 guides: first run in the right order, removal, bug form."""

    REMOVAL_HEADING = "## Removing it"
    REMOVAL_MAX_LINES = 32
    REPORT_HEADING = "## Report a problem"
    CLONE_DOCTOR = (
        ".venv-mcp\\Scripts\\python.exe -m dayz_mcp.doctor --daemon-policy normal --json"
    )

    def _removal_section(self) -> str:
        body = _extract_h2_section(
            _read("llms-install.md"), self.REMOVAL_HEADING, doc_name="llms-install.md"
        )
        return "\n".join([self.REMOVAL_HEADING, *body])

    def _first_run_text(self) -> dict[str, str]:
        quickstart = _read("QUICKSTART.md").partition(
            "## Development install from a clone"
        )[0]
        return {
            "QUICKSTART.md": quickstart[quickstart.index("**4 —") :],
            "README.md": "\n".join(
                _extract_h2_section(_read("README.md"), "## First run", doc_name="README.md")
            ),
        }

    def _busy_texts(self) -> dict[str, str]:
        """Every place of the guides that says what happens with another DayZ open."""
        llms = _read("llms-install.md")
        texts = dict(self._first_run_text())
        for heading in ("## What the person does", "## Finish and verify"):
            texts[f"llms-install.md {heading.removeprefix('## ')}"] = "\n".join(
                _extract_h2_section(llms, heading, doc_name="llms-install.md")
            )
        return texts

    def test_removing_it_section_exists_after_updating_and_respects_its_limit(self) -> None:
        headings = [
            line.strip()
            for line in _read("llms-install.md").splitlines()
            if line.startswith("## ")
        ]
        self.assertIn(
            self.REMOVAL_HEADING,
            headings,
            "llms-install.md has no '## Removing it' section",
        )
        index = headings.index(self.REMOVAL_HEADING)
        self.assertGreater(index, 0)
        self.assertEqual(
            headings[index - 1],
            "## Updating from an earlier version",
            "'## Removing it' must come right after '## Updating from an earlier version'",
        )
        lines = self._removal_section().splitlines()
        self.assertLessEqual(
            len(lines),
            self.REMOVAL_MAX_LINES,
            f"llms-install.md '## Removing it' has {len(lines)} lines; "
            f"limit is {self.REMOVAL_MAX_LINES}",
        )

    def test_removing_it_closes_the_clients_before_taking_the_entries_out(self) -> None:
        from dayz_mcp.server_cli import registration_name

        section = self._removal_section()
        folded = section.casefold()
        close_pos = folded.find("close dayz")
        wait_pos = folded.find("daemon has ended")
        entry_pos = folded.find("mcp remove")
        for label, pos in (
            ("close DayZ and its clients", close_pos),
            ("wait until the daemon has ended", wait_pos),
            ("remove the client entries", entry_pos),
        ):
            self.assertNotEqual(pos, -1, f"the removal section does not say to {label}")
        self.assertLess(
            close_pos,
            entry_pos,
            "closing DayZ and its clients must come before taking the entries out",
        )
        self.assertLess(
            wait_pos,
            entry_pos,
            "waiting for the daemon to end must come before taking the entries out",
        )
        self.assertIn(
            "updating-from-an-earlier-version",
            section,
            "the removal section must link to that step of 'Updating from an "
            "earlier version' instead of repeating it",
        )
        self.assertNotIn(
            "Get-CimInstance",
            section,
            "the removal section repeats the daemon listing of 'Updating from an "
            "earlier version'",
        )
        default_name = registration_name(None)
        for command in (
            f"claude mcp remove -s user {default_name}",
            f"codex mcp remove {default_name}",
        ):
            self.assertIn(command, section)
        instance_name = registration_name("token").replace("token", "<token>")
        self.assertIn(
            instance_name,
            section,
            f"the removal section must name {instance_name!r} for --instance installations",
        )

    def test_removing_it_leaves_the_user_base_when_another_installation_stays(
        self,
    ) -> None:
        section = self._removal_section()
        paragraphs = [
            " ".join(line.split())
            for line in section.splitlines()
            if "`%USERPROFILE%\\DayZ_MCP`" in line
        ]
        self.assertTrue(
            paragraphs,
            "the removal section no longer names %USERPROFILE%\\DayZ_MCP "
            "(with an underscore)",
        )
        self.assertEqual(
            len(paragraphs),
            1,
            "step 6 of '## Removing it' must be the one paragraph that names "
            "%USERPROFILE%\\DayZ_MCP",
        )
        paragraph = paragraphs[0].casefold()
        self.assertRegex(
            paragraph,
            r"\bonly (?:when|if)\b[^.]*(?:no other|only) installation",
            "step 6 must delete %USERPROFILE%\\DayZ_MCP only when no other "
            "installation remains on the PC",
        )
        self.assertIn(
            "another installation stays",
            paragraph,
            "step 6 must say that %USERPROFILE%\\DayZ_MCP is left when another "
            "installation stays on the PC",
        )
        self.assertRegex(
            paragraph,
            r"\bleav(?:e|es|ing)\b",
            "step 6 must say to leave %USERPROFILE%\\DayZ_MCP when another "
            "installation stays on the PC",
        )
        self.assertIn(
            "launcher-policy.json",
            paragraph,
            "step 6 must name the launcher policy that still points at the "
            "projects and packed mods of %USERPROFILE%\\DayZ_MCP",
        )
        self.assertIn("`projects`", paragraph)

    def test_removing_it_names_no_folder_the_code_does_not_create(self) -> None:
        from dayz_mcp.server_cli import state_root_name

        section = self._removal_section()
        code: set[str] = set()
        for rel in (
            "tools/dayz_mcp/setup_cmd.py",
            "tools/dayz_mcp/windows_launcher.py",
            "tools/dayz_mcp/runtime_state.py",
            "tools/dayz_mcp/server_cli.py",
            "tools/dayz_mcp/starter_project.py",
            "tools/dayz_mcp/install_layout.py",
            "tools/install_mcp.py",
        ):
            code |= _string_literals(rel)
        base = _module_string_constant("tools/dayz_mcp/setup_cmd.py", "_USER_BASE_DIR")
        guide_leaves = set(
            re.findall(
                r"\$env:USERPROFILE\\dayz-mcp\\([A-Za-z0-9._-]+)", _read("llms-install.md")
            )
        )
        self.assertTrue(
            guide_leaves,
            "block 2 of llms-install.md no longer creates anything under "
            "%USERPROFILE%\\dayz-mcp; update this test",
        )
        user_root = f"%userprofile%\\{base}".casefold()
        guide_root = re.search(
            r"\$env:USERPROFILE\\([A-Za-z0-9._-]+)\\release", _read("llms-install.md")
        )
        self.assertIsNotNone(
            guide_root,
            "block 2 of llms-install.md no longer downloads into "
            "%USERPROFILE%\\<folder>\\release; update this test",
        )
        assert guide_root is not None
        user_roots = {user_root, f"%userprofile%\\{guide_root.group(1)}".casefold()}
        local_root = f"%localappdata%\\{state_root_name(None)}".casefold()
        instance_prefix = (
            f"%localappdata%\\{state_root_name('tag')[: -len('tag')]}".casefold()
        )
        shared_names = [
            name
            for name in _string_literals("tools/dayz_mcp/server_cli.py")
            if re.fullmatch(r"DayZ_MCP_[a-z]+", name)
        ]
        self.assertEqual(
            len(shared_names), 1, "server_cli.shared_root() changed; update this test"
        )
        shared_root = f"%LOCALAPPDATA%\\{shared_names[0]}"
        self.assertIn(
            f"`{shared_root}`",
            section,
            "the removal section must name the folder every installation shares",
        )
        roots: list[str] = []
        leaves: list[str] = []
        for line in section.splitlines():
            for token in re.findall(r"`([^`]+)`", line):
                if token.startswith("%"):
                    roots.append(token)
                elif "%" in line:
                    leaves.append(token)
        self.assertTrue(
            roots, "the removal section names no %USERPROFILE% or %LOCALAPPDATA% folder"
        )
        for root in roots:
            with self.subTest(root=root):
                folded = root.casefold()
                if folded in user_roots or folded in (local_root, shared_root.casefold()):
                    continue
                self.assertTrue(
                    folded.startswith(instance_prefix),
                    f"the removal section names {root!r}, which is neither the user "
                    "base nor the state root the code creates",
                )
                self.assertEqual(root[len(instance_prefix) :], "<token>")
        for leaf in leaves:
            if any(ch in leaf for ch in " /<>") or leaf.startswith("-") or "." in leaf:
                continue
            if not re.fullmatch(r"[A-Za-z@_][A-Za-z0-9_*-]*", leaf):
                continue
            with self.subTest(leaf=leaf):
                found = leaf in code or leaf in guide_leaves
                if not found and leaf.endswith("*"):
                    found = any(name.startswith(leaf[:-1]) for name in guide_leaves)
                self.assertTrue(
                    found,
                    f"the removal section names {leaf!r}, a folder neither the code "
                    "nor block 2 of llms-install.md creates",
                )

    def test_first_run_names_dayz_test_run_before_any_start_by_hand(self) -> None:
        for label, text in self._first_run_text().items():
            with self.subTest(doc=label):
                self.assertIn("dayz_test_run", text)
                self.assertIn("MyFirstMod", text)
                self.assertIn(
                    "-mod=",
                    text,
                    f"{label} must keep the game started by hand as a note",
                )
                self.assertLess(
                    text.index("dayz_test_run"),
                    text.index("-mod="),
                    f"{label} gives the hand-started game before it names dayz_test_run",
                )

    def test_links_to_the_new_sections_point_to_headings_that_exist(self) -> None:
        self.assertIn(
            "removing-it",
            _heading_anchors("llms-install.md"),
            "llms-install.md lost the '## Removing it' heading; links to "
            "llms-install.md#removing-it point nowhere",
        )
        self.assertIn(
            "report-a-problem",
            _heading_anchors("README.md"),
            "README.md lost the '## Report a problem' heading; links to "
            "README.md#report-a-problem point nowhere",
        )
        for doc_name in ("QUICKSTART.md", "docs/INSTALL.md"):
            with self.subTest(doc=doc_name):
                anchors = [
                    anchor
                    for path, anchor in _relative_links(doc_name)
                    if path == "llms-install.md"
                ]
                self.assertIn(
                    "removing-it",
                    anchors,
                    f"{doc_name} does not link to llms-install.md#removing-it",
                )
        anchors = [
            anchor
            for path, anchor in _relative_links("llms-install.md")
            if path == "README.md"
        ]
        self.assertIn(
            "report-a-problem",
            anchors,
            "llms-install.md does not link to README.md#report-a-problem",
        )

    def test_bug_report_form_asks_for_both_doctors_and_not_execution_mode(self) -> None:
        form = _read(".github/ISSUE_TEMPLATE/bug_report.md")
        self.assertIn("dayz-mcp.exe doctor --daemon-policy normal --json", form)
        self.assertIn(
            self.CLONE_DOCTOR,
            form,
            "the bug report form must carry the doctor command of a clone too",
        )
        self.assertNotIn(
            "execution mode",
            form.casefold(),
            "the bug report form still asks for 'Execution mode', which nobody who "
            "installs dayz-mcp can answer",
        )
        self.assertNotIn("from the `tools` directory", form)
        for token in (
            "VERSION.json",
            "Workshop",
            "addon zip",
            "Claude Code",
            "Codex",
            "with its arguments",
            "whole answer",
            "Steam IDs",
            "user name",
        ):
            with self.subTest(token=token):
                self.assertIn(token, form)
        self.assertLess(
            form.index("user name"),
            form.index("dayz-mcp.exe doctor"),
            "the warning about folder names and the Windows user name must come "
            "before the doctor commands",
        )

    def test_bug_report_form_warns_before_the_call_and_its_answer_section(self) -> None:
        form = _read(".github/ISSUE_TEMPLATE/bug_report.md")
        heading = "## The call and its answer"
        self.assertIn(heading, form, "the bug report form lost its first paste section")
        first_paste = form.index(heading)
        for token in ("API keys", "lease tokens", "Steam IDs", "user name"):
            with self.subTest(token=token):
                position = form.find(token)
                self.assertNotEqual(
                    position, -1, f"the bug report form does not warn about {token}"
                )
                self.assertLess(
                    position,
                    first_paste,
                    "the warning about API keys, lease tokens, Steam IDs, folder "
                    "names and the Windows user name must come before "
                    f"'{heading}', the first section that asks for pasted output",
                )
        doctor_start = form.index("## Doctor output")
        doctor_end = form.index("```powershell", doctor_start)
        doctor_warning = form[doctor_start:doctor_end]
        doctor_source = _read("tools/dayz_mcp/doctor.py")
        for field in (
            "path",
            "manifest_path",
            "pack_dir",
            "renewal_policy.path",
            "remedy",
            "command",
        ):
            with self.subTest(field=field):
                self.assertIn(
                    f"`{field}`",
                    doctor_warning,
                    "the doctor warning must name the fields that carry the "
                    f"Windows user name; {field} is missing",
                )
                self.assertIn(field.split(".")[0], doctor_source)

    def test_guides_name_the_refusals_that_another_open_dayz_produces(self) -> None:
        retail = _module_string_constant(
            "tools/dayz_mcp/dayz_test_tool.py", "_RETAIL_QUARANTINE"
        )
        takeover = _module_string_constant(
            "tools/dayz_mcp/box_occupancy.py", "TAKEOVER_REQUIRED"
        )
        literals = _string_literals("tools/dayz_mcp/box_occupancy.py")
        self.assertEqual(retail, "retail_quarantine")
        self.assertEqual(takeover, "takeover_required")
        self.assertIn("run_protected", literals)
        for label, text in self._busy_texts().items():
            with self.subTest(doc=label):
                flat = " ".join(text.split())
                sentences = [
                    sentence
                    for sentence in re.split(r"(?<=[.!?]) ", flat)
                    if "another DayZ" in sentence or "another session" in sentence
                ]
                self.assertTrue(
                    sentences,
                    f"{label} no longer says what happens while another DayZ is open",
                )
                for sentence in sentences:
                    self.assertIn(retail, sentence)
                    self.assertIn(takeover, sentence)
                    self.assertIn("run_protected", sentence)
                    self.assertNotIn(
                        "active_run_exists",
                        sentence,
                        f"{label} still says another open DayZ answers "
                        "active_run_exists",
                    )
                self.assertIn('on_busy="queue"', text)

    def test_addon_zip_sentence_shows_the_optional_setup_line(self) -> None:
        body = _read("llms-install.md")
        self.assertIn('--item "<that folder>" --port <free port>', body)
        self.assertIn("$ServerProfiles --client-profiles $ClientProfiles", body)
        default_port = re.search(
            r'"--port",\s*type=int,\s*default=(\d+)', _read("tools/dayz_mcp/setup_cmd.py")
        )
        self.assertIsNotNone(default_port, "the --port default moved in setup_cmd.py")
        assert default_port is not None
        self.assertIn(
            default_port.group(1),
            body,
            "llms-install.md must name the port setup uses when --port is left out",
        )


if __name__ == "__main__":
    unittest.main()
