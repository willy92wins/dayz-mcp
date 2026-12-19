"""The log files of the current launch, and reading them from a marker.

Which RPT and script logs belong to the live run, the logs_since marker form,
the tail markers wait_for rewinds, and the report of what a wait read. Moved
out of server.py unchanged (backlog 71fc); server.py imports every name back,
so dayz_mcp.server.<name> is the same object.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from mcp.server.fastmcp.exceptions import ToolError

from dayz_mcp import log_tail


def _check_stop(stop: Any) -> None:
    if stop is not None and stop.stopped:
        raise TimeoutError


def _sibling_profile_dirs(
    profiles: list[str], *, roles: Iterable[str] | None = None, stop: Any = None
) -> list[str]:
    """Add the sibling roots when the run only recorded one side.

    37da: a multi run keeps one root per connected player (`_client2`, ...,
    `_clientN`); a recorded `_server` leaf also brings `_client` of the same
    leaf, and a recorded `_client` leaf brings `_server`. A clientK root is
    added **only** when `roles` says this launch started that client: a
    `_clientK` folder left on disk by an earlier run is not this launch's log,
    and its residual files fall inside the two second lookback tolerance, so
    admitting it by existence alone makes an `all` run report a previous run's
    line (`roles=None` means "the caller does not know the roles", and then
    only the two always-present roots are expanded).
    """
    from dayz_mcp import dayz_test_modes

    extra: list[str] = []
    roots = ["_server", "_client"]
    for role in roles or ():
        root = dayz_test_modes.role_profile_root(role)
        if dayz_test_modes.is_client_role(role) and root and root not in roots:
            roots.append(root)
    for item in profiles:
        _check_stop(stop)
        path = Path(item)
        parent = path.parent.name.casefold()
        leaf = path.name
        if parent not in {root.casefold() for root in roots}:
            continue
        siblings = tuple(
            str(path.parent.parent / other / leaf)
            for other in roots
            if other.casefold() != parent
        )
        for sibling in siblings:
            if log_tail.is_allowed_profiles_dir(sibling) and Path(sibling).is_dir():
                extra.append(sibling)
    return sorted(set(profiles + extra))


def _run_start_epoch(runs: list[dict[str, Any]]) -> float | None:
    """Start of the launch in progress: the newest run's earliest process.

    `min` inside a run is when that run started -- process_lifecycle._run_age_s
    aggregates the same way. `max` across runs keeps the floor on the current
    launch, so a second live run cannot pull it back and readmit the first
    one's logs as if they belonged to this one.

    Only a live run reaches here with a stamp at all: RunRecord.validate makes
    EXITED carry an empty `processes` and RUNNING/RUNNING_IDLE a non-empty one.
    With a single live run -- the only shape observed on this host across the
    store and its six pre-prune backups -- both aggregations return the same
    float, so this is a guard rather than a repair.
    """

    starts: list[float] = []
    for run in runs:
        times: list[float] = []
        for proc in run.get("processes") or []:
            if not isinstance(proc, dict):
                continue
            raw = proc.get("creation_time_utc")
            if not isinstance(raw, str) or not raw:
                continue
            try:
                times.append(
                    datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
                )
            except ValueError:
                continue
        if times:
            starts.append(min(times))
    return max(starts) if starts else None


def _newest_rpt_and_script(dated: list[tuple[float, str]]) -> list[str]:
    """Newest .rpt and newest .log, independent of mtime gap.

    A .adm is never chosen here. Without a launch timestamp it cannot be
    told from a previous run that shared the profile.
    """
    newest: dict[str, tuple[float, str]] = {}
    for mtime, path in dated:
        suffix = Path(path).suffix.casefold()
        if suffix not in {".rpt", ".log"}:
            continue
        current = newest.get(suffix)
        if current is None or mtime >= current[0]:
            newest[suffix] = (mtime, path)
    return [newest[suffix][1] for suffix in (".rpt", ".log") if suffix in newest]


def _current_launch_logs(
    profiles_dir: str, start_epoch: float | None, *, stop: Any = None
) -> list[str]:
    """Return RPT, script and, when the launch time is known, .adm files.

    Without a launch timestamp, keep the newest .rpt and the newest .log.
    A .adm is included only when start_epoch is set and the file's mtime is
    at or after that floor, so a leftover from another run is not read.
    """
    _check_stop(stop)
    paths = log_tail.resolve_log_files(profiles_dir)
    dated: list[tuple[float, str]] = []
    for path in paths:
        _check_stop(stop)
        # crash_*.log dumps are excluded even when freshly touched: a crash dump
        # carries CE world-create noise by the hundred thousand lines and starves
        # the wait_for scan budget (fb-20260823-130809-413a).
        if Path(path).name.casefold().startswith("crash"):
            continue
        try:
            dated.append((Path(path).stat().st_mtime, path))
        except OSError:
            continue
    if not dated:
        return []
    if start_epoch is None:
        return _newest_rpt_and_script(dated)
    floor = start_epoch - 2.0
    return [path for mtime, path in dated if mtime >= floor]


def _coerce_logs_since_marker(marker: object) -> str:
    """Normalize a logs_since marker to the encoded JSON string.

    The tool returns an encoded JSON string. FastMCP pre-parses JSON-looking
    strings into dicts before the handler runs because the parameter type is a
    union, not bare ``str`` (``FuncMetadata.pre_parse_json``). Clients that
    JSON-decode the returned marker also pass a dict. Accept both; reject
    anything else as ``bad_marker``.
    """
    if isinstance(marker, str):
        return marker
    if isinstance(marker, dict):
        try:
            return json.dumps(marker, separators=(",", ":"), sort_keys=True)
        except (TypeError, ValueError) as error:
            raise ToolError("bad_marker") from error
    raise ToolError("bad_marker")


def _recorded_anchor_in_sealed_project(run: dict[str, Any]) -> bool:
    """The recorded profiles leaf belongs to this run's sealed project.

    The run's ``mod`` must resolve to exactly one sealed project policy, and
    that policy must accept the complete recorded anchor. A row whose project
    cannot be resolved -- a missing, empty, or non-string ``mod``, or a mod no
    sealed policy claims -- has no approved anchor and is rejected exactly
    like a wrong project root.
    """
    from dayz_mcp.dayz_test_tool import (
        _close_project_policy,
        _validated_recorded_leaf,
    )

    policy = _close_project_policy(run)
    if policy is None:
        return False
    return _validated_recorded_leaf(policy, run) is not None


def _profile_dirs_from_runs(
    runs: list[dict[str, Any]], *, stop: Any = None
) -> list[str]:
    from dayz_mcp.dayz_test_tool import _close_policy_memo_scope

    allowed: list[str] = []
    roles: set[str] = set()
    with _close_policy_memo_scope():
        for item in runs:
            _check_stop(stop)
            profiles = item.get("profiles")
            if not log_tail.is_allowed_profiles_dir(profiles):
                continue
            if not _recorded_anchor_in_sealed_project(item):
                continue
            allowed.append(str(profiles))
            for proc in item.get("processes") or []:
                role_name = proc.get("role") if isinstance(proc, dict) else None
                if isinstance(role_name, str) and role_name:
                    roles.add(role_name)
    _check_stop(stop)
    return _sibling_profile_dirs(sorted(set(allowed)), roles=roles, stop=stop)


def _offset_before_last_lines(data: bytes, lookback_lines: int) -> int:
    """Byte offset of the start of the last ``lookback_lines`` lines.

    The result is always ``0`` or the byte just after a ``\\n``: a reader
    resuming there sees whole lines, never a half-line.
    """
    if lookback_lines <= 0 or not data:
        return len(data)
    parts = data.split(b"\n")
    line_count = len(parts) - 1 if parts and parts[-1] == b"" else len(parts)
    skip = max(0, line_count - lookback_lines)
    if skip == 0:
        return 0
    offset = 0
    seen = 0
    for part in parts:
        if seen >= skip:
            break
        offset += len(part) + 1
        seen += 1
    # `offset` is measured from byte 0 of `data` (each skipped line contributes
    # its length plus its terminating newline), so it is already an absolute
    # file offset; no window base is added.
    return min(offset, len(data))


def _window_lookback(
    window: bytes, window_start: int, lookback_lines: int
) -> tuple[int, bool]:
    """Return the rewind offset and whether clipping lost requested lines."""
    size = len(window)
    if lookback_lines <= 0:
        return window_start + size, False
    if not size:
        return window_start, window_start > 0

    # A clipped window starts in a fragment, not a complete first line.
    first_lf = window.find(b"\n") if window_start > 0 else -1
    if window_start > 0 and first_lf < 0:
        # Keep the legacy offset when there is no complete line to return.
        return window_start + size + 1, True
    base = first_lf + 1
    ends_with_lf = window.endswith(b"\n")
    line_count = window.count(b"\n", base) + int(base < size and not ends_with_lf)
    skip = line_count - lookback_lines
    truncated = window_start > 0 and line_count < lookback_lines
    if skip <= 0:
        return window_start + base, truncated

    # Search from the nearer end; a trailing LF is not another line.
    if skip <= lookback_lines:
        separator = base - 1
        for _ in range(skip):
            separator = window.find(b"\n", separator + 1)
    else:
        separator = size - int(ends_with_lf)
        for _ in range(lookback_lines):
            separator = window.rfind(b"\n", base, separator)
    return window_start + separator + 1, truncated


def _offset_before_last_lines_in_window(
    window: bytes, window_start: int, lookback_lines: int
) -> int:
    """Byte offset of the rewind; preserve the clipped-fragment contract.

    Offset-only entry. A bounded forward probe (at most 8 ``find`` calls, no
    slicing) gets every separator of a sparse window and answers from them.
    Dense windows walk separators backward and stop after ``lookback_lines``
    hits (R8). Raw, negative, or >200 arguments keep the R7 path unchanged.
    """
    size = len(window)
    if lookback_lines <= 0:
        return window_start + size
    if not size:
        return window_start
    if (
        type(lookback_lines) is not int
        or type(window_start) is not int
        or window_start < 0
        or lookback_lines > 200
    ):
        return _window_lookback(window, window_start, lookback_lines)[0]

    find = window.find
    pos = find(b"\n")
    if pos < 0:
        # Clipped with no LF: legacy end+1. Unclipped: one line, so rewind to 0.
        return window_start + size + 1 if window_start else 0
    seps = [pos]
    for _ in range(7):
        pos = find(b"\n", pos + 1)
        if pos < 0:
            break
        seps.append(pos)
    else:
        # Dense (8 or more LFs): R8 backward walk. A trailing LF ends the last
        # line; it is not a separator before it.
        limit = size - int(window.endswith(b"\n"))
        for _ in range(lookback_lines):
            separator = window.rfind(b"\n", 0, limit)
            if separator < 0:
                if not window_start:
                    return 0  # unclipped: rewind to the file start
                break  # clipped: limit is the first LF, so the result is base
            limit = separator
        return window_start + limit + 1

    # Sparse: seps holds every LF. Use the ones in [base, size - trailing LF).
    lo = 1 if window_start else 0  # the clipped first LF only marks base
    hi = len(seps) - (seps[-1] == size - 1)
    i = hi - lookback_lines
    if i >= lo:
        return window_start + seps[i] + 1  # the separator R7 would pick
    # Too few lines: rewind to base. With only a trailing LF that is size.
    return window_start + seps[0] + 1 if window_start else 0


def _marker_rewound_handle(
    handle, path: str, lookback_lines: int, *, stop: object = None
) -> log_tail.TailMarker:
    """``_marker_rewound`` on a handle the caller already holds open.

    ``stop`` makes the window read cooperative; see ``log_tail.read_window``.
    """

    size = os.fstat(handle.fileno()).st_size
    identity = log_tail._file_identity(
        handle, min(log_tail.IDENTITY_PREFIX_BYTES, size)
    )
    read_size = min(size, log_tail.MAX_TAIL_BYTES)
    window_start = size - read_size
    handle.seek(window_start)
    window = log_tail.read_window(handle, read_size, stop)
    offset = _offset_before_last_lines_in_window(window, window_start, lookback_lines)
    return log_tail.TailMarker(
        path=path, offset=offset, size=size, identity=identity
    )


def _window_lost_lookback_lines(
    window: bytes, window_start: int, lookback_lines: int
) -> bool:
    """Whether capping the tail rewind at ``window_start`` lost requested lines."""
    if lookback_lines <= 0 or window_start <= 0:
        return False
    parts = window.split(b"\n")
    tail_parts = parts[1:]
    if not tail_parts:
        return True
    line_count = len(tail_parts) - 1 if tail_parts[-1] == b"" else len(tail_parts)
    return line_count < lookback_lines


def _rewound_marker(
    path: str, lookback_lines: int, *, stop: object = None
) -> tuple[log_tail.TailMarker, bool]:
    file_path = Path(path)
    with file_path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        identity = log_tail._file_identity(
            handle, min(log_tail.IDENTITY_PREFIX_BYTES, size)
        )
        read_size = min(size, log_tail.MAX_TAIL_BYTES)
        window_start = size - read_size
        handle.seek(window_start)
        window = log_tail.read_window(handle, read_size, stop)
    offset, truncated = _window_lookback(window, window_start, lookback_lines)
    return (
        log_tail.TailMarker(
            path=str(file_path), offset=offset, size=size, identity=identity
        ),
        truncated,
    )


def _marker_rewound(path: str, lookback_lines: int) -> log_tail.TailMarker:
    """Marker rewound by ``lookback_lines``, reading only the file's tail.

    D40: this used to read the file whole. DayZ RPTs reach hundreds of MB in a
    long session, and every ``wait_for(log_matches, lookback_lines>0)`` paid for
    it. ``log_tail`` already caps its own reads at ``MAX_TAIL_BYTES``; this now
    respects the same ceiling. Size comes from ``os.fstat`` on the open handle,
    not from ``stat(path)``: the game is appending to this file while we read it,
    so the size has to describe the bytes we actually took.
    """
    marker, _truncated = _rewound_marker(path, lookback_lines)
    return marker


def _log_markers_at_end(
    paths: list[str], *, stop: Any = None
) -> dict[str, log_tail.TailMarker]:
    markers: dict[str, log_tail.TailMarker] = {}
    for path in paths:
        _check_stop(stop)
        try:
            result = log_tail.read_since(path, None)
        except log_tail.LogTailError:
            continue
        markers[path] = result["marker"]
    return markers


def _log_markers_with_lookback_status(
    paths: list[str], lookback_lines: int, *, stop: Any = None
) -> tuple[dict[str, log_tail.TailMarker], bool]:
    if lookback_lines <= 0:
        return _log_markers_at_end(paths, stop=stop), False
    markers: dict[str, log_tail.TailMarker] = {}
    truncated = False
    for path in paths:
        _check_stop(stop)
        try:
            marker, cut = _rewound_marker(path, lookback_lines, stop=stop)
        except TimeoutError:
            raise
        except (OSError, log_tail.LogTailError):
            continue
        markers[path] = marker
        truncated = truncated or cut
    return markers, truncated


def _log_markers_with_lookback(
    paths: list[str], lookback_lines: int
) -> dict[str, log_tail.TailMarker]:
    markers, _truncated = _log_markers_with_lookback_status(paths, lookback_lines)
    return markers


def _new_log_lines(
    paths: list[str],
    markers: dict[str, log_tail.TailMarker],
    *,
    stop: Any = None,
) -> tuple[list[str], dict[str, log_tail.TailMarker], dict[str, int], bool]:
    """New lines since ``markers``, plus how many each file contributed.

    A path missing from the returned counts could not be read at all. That is
    the difference between "the file had nothing new" and "the file was never
    opened", and wait_for used to collapse both into silence.
    """
    lines: list[str] = []
    updated = dict(markers)
    counts: dict[str, int] = {}
    truncated = False
    for path in paths:
        _check_stop(stop)
        try:
            result = log_tail.read_since(path, markers.get(path))
        except log_tail.LogTailError:
            continue
        updated[path] = result["marker"]
        lines.extend(result["lines"])
        counts[path] = len(result["lines"])
        truncated = truncated or bool(result["truncated"])
    return lines, updated, counts, truncated


def _log_label(path: str) -> str:
    """Side-qualified file name for the wire; no host path leaves the daemon."""
    item = Path(path)
    side = item.parent.parent.name
    return f"{side}/{item.name}" if side.startswith("_") else item.name


def _record_scan(
    paths: list[str],
    counts: dict[str, int],
    seen: list[str],
    totals: dict[str, int],
    unreadable: set[str],
) -> None:
    """Fold one probe's per-file counts into the cumulative scan report."""
    for path in paths:
        if path not in totals:
            seen.append(path)
            totals[path] = 0
        if path in counts:
            totals[path] += counts[path]
            unreadable.discard(path)
        else:
            unreadable.add(path)


def _scanned_report(
    paths: list[str],
    totals: dict[str, int],
    unreadable: set[str],
    lookback_from: str,
    scan_truncated: bool,
    truncated: bool | None = None,
) -> dict[str, Any]:
    """What wait_for actually read, so a no-match is visible as a no-match.

    Reported by two sessions on 2026-08-21: ``observed`` carries only the last
    line of the newest file, so when the RPT sorts newest it looks like the
    script log was never opened. It was; nothing in it matched. Names are
    side-qualified file names, never host paths -- this crosses the MCP wire.
    """
    files = [
        {
            "name": _log_label(path),
            "lines": totals.get(path, 0),
            "readable": path not in unreadable,
        }
        for path in paths
    ]
    report: dict[str, Any] = {
        "pattern_kind": "substring",
        "lookback_from": lookback_from,
        "files": files,
        "lines_total": sum(int(item["lines"]) for item in files),
    }
    if truncated is not None:
        report["truncated"] = truncated
    if lookback_from == "launch":
        report["scan_truncated"] = scan_truncated
    return report
