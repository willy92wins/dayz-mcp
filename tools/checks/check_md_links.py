"""Check that relative Markdown links (and their fragments) resolve.

Usage:
    python tools/checks/check_md_links.py [FILE ...]

With no FILE, checks the user-facing pages this repository keeps at the root
and under docs/. A link is broken when its target file does not exist, when it
escapes the repository, or when its `#fragment` does not match a heading of
the target. External URLs (http, https, mailto) are not fetched.

Anchors follow GitHub's heading slugs: lowercased, inline markup removed,
punctuation dropped, spaces turned into hyphens. Duplicate headings get the
`-1`, `-2` suffix GitHub appends.
"""

from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_FILES = (
    "README.md",
    "QUICKSTART.md",
    "llms-install.md",
    "docs/README.md",
    "docs/INSTALL.md",
    "docs/TOOLS.md",
    "docs/HOW-IT-WORKS.md",
    "docs/LIMITS.md",
    "docs/RELEASE.md",
)

LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
REF_RE = re.compile(r"(?m)^ {0,3}\[[^\]]+\]:\s*(\S+)")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
INLINE_RE = re.compile(r"(`[^`]*`|\*\*[^*]*\*\*|\*[^*]*\*|~~[^~]*~~)")
EXTERNAL_PREFIXES = ("http://", "https://", "mailto:", "tel:", "data:")


def _slug(text: str) -> str:
    text = INLINE_RE.sub(lambda m: m.group(1).strip("`*~"), text)
    text = text.strip().lower()
    out = []
    for char in text:
        if char.isalnum() or char in {"-", "_", " "}:
            out.append(char)
        elif unicodedata.category(char).startswith("M"):
            out.append(char)
    return "".join(out).replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    found: set[str] = set()
    in_fence = False
    fence = ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = FENCE_RE.match(line)
        if match:
            token = match.group(1)
            if not in_fence:
                in_fence, fence = True, token[0]
            elif token[0] == fence:
                in_fence = False
            continue
        if in_fence:
            continue
        heading = HEADING_RE.match(line)
        if not heading:
            continue
        slug = _slug(heading.group(2))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        found.add(slug if count == 0 else f"{slug}-{count}")
    return found


def _prose(text: str) -> list[str]:
    """Lines outside fenced code blocks: what GitHub would render as prose."""
    prose: list[str] = []
    in_fence = False
    fence = ""
    for line in text.splitlines():
        match = FENCE_RE.match(line)
        if match:
            token = match.group(1)
            if not in_fence:
                in_fence, fence = True, token[0]
            elif token[0] == fence:
                in_fence = False
            continue
        if not in_fence:
            prose.append(line)
    return prose


def links(text: str) -> list[str]:
    prose = "\n".join(_prose(text))
    targets = [m.group(2) for m in LINK_RE.finditer(prose)]
    targets.extend(REF_RE.findall(prose))
    return targets


def check(paths: list[Path], repo: Path = REPO) -> list[str]:
    broken: list[str] = []
    cache: dict[Path, set[str]] = {}
    for source in paths:
        source = source.resolve()
        base = source.parent
        text = source.read_text(encoding="utf-8", errors="replace")
        for target in links(text):
            if target.startswith(EXTERNAL_PREFIXES) or target.startswith("#!"):
                continue
            if target.startswith("//"):
                continue
            file_part, _, fragment = target.partition("#")
            if not file_part:
                resolved = source
            else:
                resolved = (base / file_part).resolve()
                try:
                    resolved.relative_to(repo)
                except ValueError:
                    broken.append(f"{source.relative_to(repo)}: {target} escapes the repo")
                    continue
                if not resolved.exists():
                    broken.append(f"{source.relative_to(repo)}: {target} (no such file)")
                    continue
            if fragment:
                if re.fullmatch(r"L\d+(?:-L\d+)?", fragment):
                    # A GitHub line anchor (#L42, #L2-L10) is not a heading slug.
                    continue
                if resolved.is_dir() or resolved.suffix.lower() != ".md":
                    broken.append(
                        f"{source.relative_to(repo)}: {target} (fragment on a non-Markdown file)"
                    )
                    continue
                if resolved not in cache:
                    cache[resolved] = anchors(resolved)
                if fragment.lower() not in cache[resolved]:
                    broken.append(
                        f"{source.relative_to(repo)}: {target} (no such heading)"
                    )
    return broken


def main(argv: list[str]) -> int:
    if argv:
        paths = [Path(item) for item in argv]
    else:
        paths = [REPO / item for item in DEFAULT_FILES]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        print("\n".join(f"missing input: {item}" for item in missing))
        return 2
    broken = check(paths)
    for item in broken:
        print(item)
    print(f"{len(paths)} files, {len(broken)} broken links")
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
