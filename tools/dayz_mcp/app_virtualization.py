"""Where a new file of a directory really lands.

An MSIX app gives every process it starts a private copy of
``%LOCALAPPDATA%``. A file that already exists opens the real one, so only a
new file tells the two places apart.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_PROBE_PREFIX = ".dayz-mcp-new-file-"


def _resolve_path(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(path))


def private_copy_location(directory: str | os.PathLike[str]) -> Path | None:
    """The folder where a new file of ``directory`` lands, or None.

    None when the new file lands in the same resolved folder (junctions and
    8.3 names included), when it cannot be created or resolved, and outside
    Windows. The probe is always deleted.
    """

    if os.name != "nt":
        return None
    try:
        resolved_directory = _resolve_path(directory)
    except (OSError, ValueError):
        return None
    probe: str | None = None
    descriptor: int | None = None
    try:
        descriptor, probe = tempfile.mkstemp(
            prefix=_PROBE_PREFIX, dir=os.fspath(directory)
        )
        os.close(descriptor)
        descriptor = None
        try:
            landed = _resolve_path(probe)
        except (OSError, ValueError):
            return None
        landed_directory = os.path.dirname(landed)
        if os.path.normcase(os.path.normpath(landed_directory)) == os.path.normcase(
            os.path.normpath(resolved_directory)
        ):
            return None
        return Path(landed_directory)
    except (OSError, ValueError):
        return None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if probe is not None:
            try:
                os.unlink(probe)
            except OSError:
                pass
