"""Incremental tailing of DayZ RPT / script logs (F2.1).

Pure host-side file reading: nothing here talks to the bridge, the daemon or the
game, so the whole contract is exercisable with fixtures.

The marker is (path, offset, size) per file. Size is carried alongside offset so
truncation is detectable: DayZ rotates logs by starting a new file per launch,
but a profile directory can also be wiped between runs, and silently resuming at
a stale offset would skip lines with no signal that anything was lost.
"""
from __future__ import annotations

import json
import os
import zlib
from dataclasses import dataclass
from pathlib import Path


MAX_TAIL_BYTES = 256 * 1024
# .adm is the admin log. DayZDiag's file name is not pinned: any file
# with that extension in the profile directory qualifies.
LOG_SUFFIXES = (".rpt", ".log", ".adm")
_LOG_SUFFIXES = frozenset(LOG_SUFFIXES)
# Bytes hashed to identify the file. A rewrite in place keeps the path and can
# keep or exceed the old size, so size alone cannot detect it.
IDENTITY_PREFIX_BYTES = 512
# Cooperative readers take a tail window in chunks of this size and check the
# stop signal between chunks; one blocking read() cannot be interrupted.
READ_CHUNK_BYTES = 65536


def read_window(handle, max_bytes: int, stop: object = None) -> bytes:
    """Read up to ``max_bytes`` from ``handle`` in bounded chunks.

    ``stop`` is a cooperative signal with ``stopped`` and ``wait(timeout)``.
    It is checked between chunk reads, and its own deadline turns ``stopped``
    true, so a stalled read ends instead of blocking its thread forever. With
    no signal this is one plain ``handle.read(max_bytes)``. An aborted read
    raises ``TimeoutError``: the window did not finish inside its budget and
    a partial window must not look like file content.
    """

    if stop is None:
        return handle.read(max_bytes)
    chunks: list[bytes] = []
    remaining = max_bytes
    while remaining > 0:
        if stop.stopped:
            raise TimeoutError("tail window did not finish inside its deadline")
        chunk = handle.read(min(READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class LogTailError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class TailMarker:
    path: str
    offset: int
    size: int
    identity: int = 0


def encode_marker(markers: dict[str, TailMarker]) -> str:
    return json.dumps(
        {
            path: [marker.offset, marker.size, marker.identity]
            for path, marker in sorted(markers.items())
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def decode_marker(value: str | None) -> dict[str, TailMarker]:
    if value is None or value == "":
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError) as error:
        raise LogTailError("bad_marker") from error
    if not isinstance(parsed, dict):
        raise LogTailError("bad_marker")
    markers: dict[str, TailMarker] = {}
    for path, fields in parsed.items():
        # Two-element markers are the pre-identity format; accept them so an
        # in-flight caller is not hard-failed, and treat identity as unknown.
        if (
            not isinstance(path, str)
            or not isinstance(fields, list)
            or len(fields) not in (2, 3)
            or any(type(item) is not int or item < 0 for item in fields)
        ):
            raise LogTailError("bad_marker")
        markers[path] = TailMarker(
            path=path,
            offset=fields[0],
            size=fields[1],
            identity=fields[2] if len(fields) == 3 else 0,
        )
    return markers


def _crc_prefix(prefix: bytes) -> int:
    """crc32 of an already-buffered prefix. 0 is reserved for "unknown"."""
    return zlib.crc32(prefix) or 1


def _prefix_length(size: int) -> int:
    if size <= 0:
        return 0
    return min(IDENTITY_PREFIX_BYTES, size)


def _file_identity(handle, length: int) -> int:
    """crc32 of the first `length` bytes; 0 means "unknown", never "mismatch".

    The prefix length is bounded by the size ALREADY seen, never by the current
    size: hashing "the first 512 bytes" of a file shorter than that would change
    on every append and report each append as a rotation.
    """
    if length <= 0:
        return 0
    position = handle.tell()
    try:
        handle.seek(0)
        prefix = handle.read(length)
    finally:
        handle.seek(position)
    if len(prefix) < length:
        return 0  # shorter than expected: the size checks own that case
    return _crc_prefix(prefix)


def _identity_for_window(
    handle,
    *,
    size: int,
    marker: TailMarker | None,
    previous: int,
    rotated: bool,
    start: int,
    payload: bytes,
) -> int:
    """Identity of the current prefix without a second disk read when possible.

    An incremental append keeps the same prefix length, so the crc just taken
    to detect rotation is the new identity. A window that already starts at
    byte 0 carries that prefix in ``payload``.
    """
    now = _prefix_length(size)
    if now == 0:
        return 0
    then = 0 if marker is None else _prefix_length(marker.size)
    if marker is not None and not rotated and previous != 0 and now == then:
        return previous
    if start == 0 and len(payload) >= now:
        return _crc_prefix(payload[:now])
    return _file_identity(handle, now)


def read_open_handle(
    handle,
    path: str,
    marker: TailMarker | None,
    *,
    max_bytes: int = MAX_TAIL_BYTES,
    max_lines: int | None = None,
    stop: object = None,
) -> dict[str, object]:
    """Same contract as ``read_since`` for a handle the caller already opened.

    The caller closes the handle. Reading it here, instead of reopening the
    path, keeps a directory swap from pointing the second open somewhere else.
    ``stop`` makes the window read cooperative: see ``read_window``.
    """

    size = os.fstat(handle.fileno()).st_size
    previous = 0
    if marker is not None:
        previous = _file_identity(handle, _prefix_length(marker.size))
    rotated = marker is not None and (
        size < marker.size
        or size < marker.offset
        or (marker.identity != 0 and previous != marker.identity)
    )
    start = 0 if (marker is None or rotated) else marker.offset
    truncated = False
    if size - start > max_bytes:
        start = size - max_bytes
        truncated = True
    handle.seek(start)
    payload = read_window(handle, max_bytes, stop)
    new_identity = _identity_for_window(
        handle,
        size=size,
        marker=marker,
        previous=previous,
        rotated=rotated,
        start=start,
        payload=payload,
    )
    last_newline = payload.rfind(b"\n")
    complete = b"" if last_newline == -1 else payload[: last_newline + 1]
    if max_lines is not None:
        cut = 0
        for _ in range(max_lines):
            nxt = complete.find(b"\n", cut)
            if nxt == -1:
                break
            cut = nxt + 1
        if cut < len(complete):
            truncated = True
        complete = complete[:cut]
    consumed = start + len(complete)
    lines = complete.decode("utf-8", errors="replace").splitlines()
    return {
        "path": path,
        "lines": lines,
        "rotated": rotated,
        "truncated": truncated,
        "marker": TailMarker(
            path=path, offset=consumed, size=size, identity=new_identity
        ),
    }


def is_allowed_profiles_dir(value: object) -> bool:
    """Fail-closed check on a profiles path taken from lifecycle state.

    `profiles` reaches this tool from the run manifest, i.e. it is data, not a
    caller argument -- but it still decides which host directory gets read, so it
    is validated rather than trusted. The admitted leaf is the bound instance's
    leaf (`profiles`, or `profiles-<token>`). Another token and the legacy leaf
    of a named instance are refused. The parent is `_server`, `_client` or a
    `_clientK` (37da fase 3: every connected player keeps its own root).
    """
    if not isinstance(value, str) or not value:
        return False
    try:
        path = Path(value)
    except (OSError, ValueError):
        return False
    if not path.is_absolute() or ".." in path.parts:
        return False
    from dayz_mcp import dayz_test_modes
    from dayz_mcp.server_cli import InstanceSelectionError, bound_instance_token, profile_leaf_name

    try:
        leaf = profile_leaf_name(bound_instance_token())
    except InstanceSelectionError:
        return False
    parent_name = path.parent.name.casefold()
    return path.name.casefold() == leaf.casefold() and (
        parent_name in {"_server", "_client"}
        or dayz_test_modes.role_for_profile_root(parent_name) is not None
    )


def resolve_log_files(profiles_dir: str) -> list[str]:
    """Newest-last list of RPT, script and admin logs in a profile directory.

    One ``scandir`` pass: ``Path.iterdir`` plus ``is_file`` plus ``stat``
    issued a fresh status call per entry, and a profile directory holds
    thousands of non-log files. ``DirEntry.stat`` reuses the directory
    listing on Windows.
    """
    found: list[tuple[float, str]] = []
    try:
        with os.scandir(profiles_dir) as scan:
            for item in scan:
                suffix = os.path.splitext(item.name)[1].casefold()
                if suffix not in _LOG_SUFFIXES:
                    continue
                try:
                    if not item.is_file():
                        continue
                    mtime = item.stat().st_mtime
                except OSError:
                    continue
                found.append((mtime, item.path))
    except OSError:
        return []
    found.sort(key=lambda row: row[0])
    return [path for _, path in found]


def read_since(
    path: str,
    marker: TailMarker | None,
    *,
    max_bytes: int = MAX_TAIL_BYTES,
    max_lines: int | None = None,
    pattern: str | None = None,
) -> dict[str, object]:
    """Read what was appended since `marker`.

    `rotated` is True when the file cannot be a pure append of what the marker
    described: it shrank, it is shorter than where we stopped, or its first bytes
    changed (a wipe-and-rewrite keeps the path and can keep the size, so size
    alone misses it). The read then restarts at zero instead of resuming at an
    offset that now points into unrelated content.

    `max_lines` caps what is RETURNED, and the returned marker advances only to
    the end of the lines actually handed over -- capping output while reporting a
    marker past the withheld lines would drop them silently on the next call.

    `pattern` is a literal, case-sensitive substring, never a regex: only lines
    containing it are returned and `max_lines` counts only those. The marker
    then advances to the end of the last line examined, matching or not, and
    never past a matching line the cap withheld, so a later call still sees it.

    Line terminator is LF; CRLF works because it ends in LF. A file using lone CR
    would not be split, which DayZ on Windows does not produce.
    """
    file_path = Path(path)
    try:
        with file_path.open("rb") as handle:
            size = file_path.stat().st_size
            # Compare over the SAME prefix length the marker was built with, so
            # an append (which only adds bytes after it) cannot look like a change.
            previous = 0
            if marker is not None:
                previous = _file_identity(handle, _prefix_length(marker.size))
            rotated = marker is not None and (
                size < marker.size
                or size < marker.offset
                or (marker.identity != 0 and previous != marker.identity)
            )
            start = 0 if (marker is None or rotated) else marker.offset
            truncated = False
            if size - start > max_bytes:
                # Keep the NEWEST bytes: on a burst the tail diagnoses the run.
                start = size - max_bytes
                truncated = True
            starts_inside_line = False
            if pattern is not None and start > 0:
                handle.seek(start - 1)
                starts_inside_line = handle.read(1) != b"\n"
            handle.seek(start)
            payload = handle.read(max_bytes)
            new_identity = _identity_for_window(
                handle,
                size=size,
                marker=marker,
                previous=previous,
                rotated=rotated,
                start=start,
                payload=payload,
            )
    except OSError as error:
        raise LogTailError("log_unavailable") from error

    # Split on BYTES, never on decoded text: with errors="replace" an invalid
    # byte becomes U+FFFD, which re-encodes to 3 bytes, so measuring the withheld
    # tail in characters would desynchronise the offset. A trailing partial line
    # is left for next time -- half a line reported as whole is a lie the
    # consumer cannot detect.
    last_newline = payload.rfind(b"\n")
    complete = b"" if last_newline == -1 else payload[: last_newline + 1]
    if pattern is None:
        if max_lines is not None:
            cut = 0
            for _ in range(max_lines):
                nxt = complete.find(b"\n", cut)
                if nxt == -1:
                    break
                cut = nxt + 1
            if cut < len(complete):
                truncated = True
            complete = complete[:cut]
        consumed = start + len(complete)
        lines = complete.decode("utf-8", errors="replace").splitlines()
    else:
        lines = []
        examined = 0
        position = 0
        if starts_inside_line:
            # The window cut this line: its fragment is not a line, so it is
            # never matched, but the marker still advances over it.
            first_newline = complete.find(b"\n")
            if first_newline != -1:
                position = first_newline + 1
                examined = position
        while position < len(complete):
            newline = complete.find(b"\n", position)
            if newline == -1:
                break
            text = complete[position:newline].decode("utf-8", errors="replace")
            if text.endswith("\r"):
                text = text[:-1]
            if (
                pattern in text
                and max_lines is not None
                and len(lines) >= max_lines
            ):
                truncated = True
                break
            examined = newline + 1
            if pattern in text:
                lines.append(text)
            position = newline + 1
        consumed = start + examined
    return {
        "path": str(file_path),
        "lines": lines,
        "rotated": rotated,
        "truncated": truncated,
        "marker": TailMarker(
            path=str(file_path),
            offset=consumed,
            size=size,
            identity=new_identity,
        ),
    }
