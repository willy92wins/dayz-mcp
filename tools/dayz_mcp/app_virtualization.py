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


class PrivateCopyCheckError(OSError):
    """Raised when the probe cannot verify where a new file lands."""


def _resolve_path(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(path), strict=True)


def private_copy_location(directory: str | os.PathLike[str]) -> Path | None:
    """The folder where a new file of ``directory`` lands, or None.

    Returns None when the new file lands in the same resolved folder
    (junctions, symlinks and 8.3 names included), when ``directory`` does not
    exist, and outside Windows. Raises ``PrivateCopyCheckError`` when the
    directory or probe cannot be created or resolved for any other reason.
    The probe is always deleted.
    """

    if os.name != "nt":
        return None
    try:
        resolved_directory = _resolve_path(directory)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise PrivateCopyCheckError(
            f"cannot resolve directory {os.fspath(directory)!r}: {exc}"
        ) from exc
    probe: str | None = None
    descriptor: int | None = None
    try:
        try:
            descriptor, probe = tempfile.mkstemp(
                prefix=_PROBE_PREFIX, dir=os.fspath(directory)
            )
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise PrivateCopyCheckError(
                f"cannot create probe in {os.fspath(directory)!r}: {exc}"
            ) from exc
        try:
            os.close(descriptor)
        except OSError as exc:
            raise PrivateCopyCheckError(
                f"cannot close probe {probe!r}: {exc}"
            ) from exc
        descriptor = None
        try:
            landed = _resolve_path(probe)
        except (OSError, ValueError) as exc:
            raise PrivateCopyCheckError(
                f"cannot resolve probe {probe!r}: {exc}"
            ) from exc
        landed_directory = os.path.dirname(landed)
        if os.path.normcase(os.path.normpath(landed_directory)) == os.path.normcase(
            os.path.normpath(resolved_directory)
        ):
            return None
        return Path(landed_directory)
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
