"""Stale AddonBuilder working copy check for ``dayz_test_run``.

AddonBuilder keeps a working copy under
``<build_temp_root>\\<mod>\\<source folder>`` and never removes from it what the
next build would not write. A script or config left there still lands in the
PBO, so the tool asks for ``clean=true`` by itself when it finds one.
"""

from __future__ import annotations

import os
from pathlib import Path

from dayz_mcp import pack_only as _pack_only


def working_copy_root(build_temp_root: str, mod: str, source: str) -> str:
    """The folder AddonBuilder builds from: ``<build_temp_root>\\<mod>\\<basename>``."""
    return os.path.join(
        build_temp_root, mod, os.path.basename(os.path.normpath(source))
    )


def _is_name_surrogate(entry: os.DirEntry[str]) -> bool:
    return _pack_only._is_name_surrogate_tag(_pack_only._reparse_tag(Path(entry.path)))


def _stale(
    parts: tuple[str, ...], name: str, sources: str, binarize: bool
) -> bool:
    """Whether the working-copy file ``parts`` is one this build would not write."""
    if name == "config.cpp":
        return binarize or not os.path.isfile(os.path.join(sources, *parts))
    if name == "config.bin":
        if binarize:
            parent = parts[:-1]
            return not (
                os.path.isfile(os.path.join(sources, *parent, "config.cpp"))
                or os.path.isfile(os.path.join(sources, *parent, "config.bin"))
            )
        return not os.path.isfile(os.path.join(sources, *parts))
    if name.endswith(".c"):
        return not os.path.isfile(os.path.join(sources, *parts))
    return False


def has_stale_input(
    build_temp_root: str, mod: str, source: str, *, pack_only: bool = False
) -> bool:
    """True when the working copy holds a script or config this build would not write.

    A missing working copy is never stale. Links and junctions inside it are not followed.
    """
    root = working_copy_root(build_temp_root, mod, source)
    if not os.path.isdir(root):
        return False
    binarize = not _pack_only.should_pack_only(source, pack_only=pack_only)
    pending: list[tuple[str, tuple[str, ...]]] = [(root, ())]
    while pending:
        current, parts = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if _is_name_surrogate(entry):
                        continue
                    pending.append((entry.path, parts + (entry.name,)))
                    continue
                if entry.is_file(follow_symlinks=False) and _stale(
                    parts + (entry.name,), entry.name.casefold(), source, binarize
                ):
                    return True
    return False
