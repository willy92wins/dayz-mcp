"""Who holds a DayZ that another dayz-mcp instance launched on this box.

fb-20261028-001246-6330 and fb-20261028-001458-95d7. Two daemons (the default
instance and an ``--instance`` one) can share one Windows box. Each sees the
other's DayZ only as a foreign process, so its refusal could not say whose run
holds the box or why. While a run of this daemon lives, one small record next
to ``box-admission.lock`` names it: instance, holder session, purpose, run id,
start time, pids and daemon pid. The end of the run removes it.

A daemon that refuses or queues because of a foreign DayZ names a holder only
when exactly one record of another instance accounts for every foreign pid it
sees, with creation times that agree wherever both sides know them. Anything
else (no record, unreadable, oversize, stale, other pids, its own instance)
names nobody and the answer stays what it was: a wrong name is worse than
none. Holder and purpose are text from another session. They lose control and
format characters, are capped, and travel only as JSON fields, never spliced
into an instruction.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import threading
import time
import unicodedata
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping

from dayz_mcp.runtime_state import atomic_write_json
from dayz_mcp.server_cli import (
    bound_instance_token,
    registration_name,
    shared_root,
    validate_instance_token,
)


RECORD_VERSION = 1
RECORD_PREFIX = "box-holder."
RECORD_SUFFIX = ".json"
MAX_RECORD_BYTES = 4096
MAX_TEXT_CHARS = 120
MAX_PROCESSES = 8
MAX_RECORDS = 16
CREATION_TOLERANCE_S = 1.0
# A DayZ just created has no record for a moment: its daemon writes one as
# soon as Popen returns the pid. Inside this window a DayZ no record names is
# "could not tell" for a manual unstick instead of "unowned" (fb-585). The
# automatic close needs no such check: its grace period is far longer.
STARTUP_WINDOW_S = 5.0
PUBLIC_FIELDS = ("instance", "holder", "purpose", "run_id", "since")
# Kill-authority sentinel: the scan could not tell whether another daemon
# owns the PID. Distinct from None (a complete scan found no claim).
UNKNOWN_HOLDER: Mapping[str, str] = MappingProxyType(
    {key: "" for key in PUBLIC_FIELDS}
)

_RECORD_KEYS = frozenset(
    {"version", "daemon_pid", "processes"} | set(PUBLIC_FIELDS)
)
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SINCE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
# One daemon writes and clears its own record; publish and clear never race.
_write_lock = threading.Lock()
# A record written by this very process is never another instance's run.
_process_id = os.getpid


def clean_text(value: object, limit: int = MAX_TEXT_CHARS) -> str:
    """Untrusted text as one capped line, without control or format characters."""
    if not isinstance(value, str):
        return ""
    kept: list[str] = []
    for char in value:
        if char.isspace():
            kept.append(" ")
        elif not unicodedata.category(char).startswith("C"):
            kept.append(char)
    return " ".join("".join(kept).split())[:limit]


def own_name() -> str:
    """This daemon's registration name, from the instance it was bound to."""
    return registration_name(bound_instance_token())


def valid_name(value: object) -> bool:
    """A registration name some instance can have, by the server_cli rules."""
    if not isinstance(value, str):
        return False
    base = registration_name(None)
    if value == base:
        return True
    if not value.startswith(base) or len(value) <= len(base) + 1:
        return False
    token = value[len(base) + 1 :]
    try:
        canonical = validate_instance_token(token)
    except ValueError:
        return False
    return canonical is not None and registration_name(canonical) == value


def record_path(root: Path, name: str) -> Path:
    return root / f"{RECORD_PREFIX}{name}{RECORD_SUFFIX}"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_pid(value: object) -> bool:
    return _is_int(value) and value > 0


def _valid_epoch(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0
    )


def _epoch_or_none(value: object) -> float | None:
    """``value`` as epoch seconds when it is a valid epoch, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        stamp = float(value)
        if math.isfinite(stamp) and stamp > 0:
            return stamp
    return None


def in_startup_window(created: object, *, now: float | None = None) -> bool:
    """True while a DayZ created at ``created`` may still be getting its record.

    fb-585: between CreateProcess and the launcher's box-holder record a
    second daemon sees the DayZ as a foreign process nobody names. A process
    that young is "could not tell" to the kill-authority scan, so a manual
    unstick does not close another daemon's launch in that window. A creation
    time in the future (clock skew) is not young: it fails open, as before.
    """
    stamp = _epoch_or_none(created)
    if stamp is None:
        return False
    clock = time.time() if now is None else float(now)
    age = clock - stamp
    return 0.0 <= age < STARTUP_WINDOW_S


def _build_record(
    *,
    run_id: object,
    holder: object,
    purpose: object,
    processes: object,
) -> dict | None:
    """The record ``publish()`` writes for this instance, or None if it refuses.

    Validation and normalisation live here, so a record already on disk can be
    compared with the one a publish would write (``needs_publish``).
    """
    name = own_name()
    if not valid_name(name) or not isinstance(run_id, str):
        return None
    if not _RUN_ID.fullmatch(run_id):
        return None
    rows: list[dict[str, object]] = []
    stamps: list[float] = []
    if isinstance(processes, Mapping):
        for pid, created in processes.items():
            if len(rows) >= MAX_PROCESSES:
                break
            if _valid_pid(pid):
                stamp = _epoch_or_none(created)
                rows.append({"pid": pid, "created": stamp})
                if stamp is not None:
                    stamps.append(stamp)
    holder_text = clean_text(holder)
    if not rows or not holder_text:
        return None
    started = min(stamps) if stamps else time.time()
    return {
        "version": RECORD_VERSION,
        "instance": name,
        "holder": holder_text,
        "purpose": clean_text(purpose),
        "run_id": run_id,
        "processes": rows,
        "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "daemon_pid": _process_id(),
    }


def publish(
    *,
    run_id: str,
    holder: str,
    purpose: str,
    processes: Mapping[int, float | None],
) -> bool:
    """Write this instance's record for a live run. Best effort: False on failure."""
    try:
        record = _build_record(
            run_id=run_id, holder=holder, purpose=purpose, processes=processes
        )
        if record is None:
            return False
        encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) + 1 > MAX_RECORD_BYTES:
            return False
        path = record_path(shared_root(), record["instance"])
        with _write_lock:
            atomic_write_json(path, record)
        return True
    except Exception:
        return False


def own_record() -> dict | None:
    """This instance's current record as ``_record()`` reads it, or None.

    The file is named after the instance, so a record another daemon with the
    same instance name wrote is returned too: ``daemon_pid`` tells them apart.
    """
    try:
        name = own_name()
        if not valid_name(name):
            return None
        data = _read_json(record_path(shared_root(), name))
        return _record(data, name) if data is not None else None
    except Exception:
        return None


def own_daemon_pid() -> int:
    """The pid this process writes as ``daemon_pid`` (patched in tests)."""
    return _process_id()


def needs_publish(
    *,
    run_id: str,
    holder: str,
    purpose: str,
    processes: Mapping[int, float | None],
) -> bool:
    """True unless this instance's record on disk already says exactly this.

    The housekeeping tick asks before it writes: every publish is a moment in
    which another daemon's scan can find the record unreadable, so a record
    that is already right is left alone. A record of another process (another
    daemon with this instance name, or one that died) answers True.
    """
    built = _build_record(
        run_id=run_id, holder=holder, purpose=purpose, processes=processes
    )
    if built is None:
        return True
    current = own_record()
    if current is None:
        return True
    name = built["instance"]
    return _record(built, name if isinstance(name, str) else "") != current


def clear(run_id: str) -> bool:
    """Remove this instance's record while it still names run_id."""
    try:
        path = record_path(shared_root(), own_name())
        with _write_lock:
            data = _read_json(path)
            if data is None or data.get("run_id") != run_id:
                return False
            path.unlink()
        return True
    except Exception:
        return False


def _read_holder_file(path: Path) -> tuple[str | None, dict | None, float | None]:
    """Read one box-holder file for kill-authority.

    Returns ``(None, data, written)`` when the file is a JSON object, where
    ``written`` is the file's modification time in epoch seconds (when the
    record was last published, for the recycled-pid checks), ``("vanished",
    None, None)`` if it is gone (``FileNotFoundError``), and ``("unreadable",
    None, None)`` on any other per-file read failure (sharing violation,
    corrupt JSON, …).
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ("vanished", None, None)
    except OSError:
        return ("unreadable", None, None)
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISREG(info.st_mode) or reparse or info.st_size > MAX_RECORD_BYTES:
        return ("unreadable", None, None)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        return ("vanished", None, None)
    except OSError:
        return ("unreadable", None, None)
    if len(raw) > MAX_RECORD_BYTES:
        return ("unreadable", None, None)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ("unreadable", None, None)
    if not isinstance(data, dict):
        return ("unreadable", None, None)
    return (None, data, float(info.st_mtime))


def _read_json(path: Path) -> dict | None:
    """A small regular file holding one JSON object, or None.

    Hint-only: ``attribute()`` still treats vanished and unreadable the same.
    """
    _status, data, _written = _read_holder_file(path)
    return data


def _record(data: dict, name: str) -> dict | None:
    """The record a file named for ``name`` holds, validated, or None."""
    if set(data) != _RECORD_KEYS:
        return None
    version = data["version"]
    if not _is_int(version) or version != RECORD_VERSION:
        return None
    if data["instance"] != name or not _valid_pid(data["daemon_pid"]):
        return None
    run_id, since = data["run_id"], data["since"]
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        return None
    if not isinstance(since, str) or not _SINCE.fullmatch(since):
        return None
    holder, purpose = data["holder"], data["purpose"]
    if not isinstance(holder, str) or not isinstance(purpose, str):
        return None
    holder, purpose = clean_text(holder), clean_text(purpose)
    if not holder:
        return None
    rows = data["processes"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_PROCESSES:
        return None
    created: dict[int, float | None] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"pid", "created"}:
            return None
        pid, stamp = row["pid"], row["created"]
        if not _valid_pid(pid) or pid in created:
            return None
        if stamp is not None and not _valid_epoch(stamp):
            return None
        created[pid] = float(stamp) if stamp is not None else None
    return {
        "instance": name,
        "holder": holder,
        "purpose": purpose,
        "run_id": run_id,
        "since": since,
        "daemon_pid": data["daemon_pid"],
        "processes": created,
    }


def _list_holder_paths(root: Path) -> list[Path]:
    """Sorted ``box-holder.*.json`` paths under ``root``.

    Uses ``os.scandir`` so a listing ``PermissionError`` is visible. Python
    3.14 ``Path.glob`` swallows that error and yields nothing, which a
    kill-authority scan must not treat as an empty directory.
    """
    names: list[str] = []
    with os.scandir(root) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith(RECORD_PREFIX) and name.endswith(RECORD_SUFFIX):
                names.append(name)
    names.sort()
    return [root / name for name in names]


def attribute(
    observed: Mapping[int, float | None],
    *,
    created_of: Callable[[int], float | None] | None = None,
    daemon_of: Callable[[int], tuple[bool, float | None] | None] | None = None,
) -> dict[str, str] | None:
    """The one other instance's run that accounts for these foreign pids, or None.

    ``observed`` maps each foreign pid this daemon sees to its creation time
    (epoch seconds) when the scan gave one. ``created_of`` reads a creation
    time the scan did not give; it is asked only for pids a record claims.
    ``daemon_of`` is the probe ``holder_for_pid`` takes: fb-585, a record
    whose daemon is gone or obsolete names nobody, or the box would name a
    holder that can no longer free it. A pid the record does not stamp is
    claimed unless the process appeared after the record was written.
    """
    pids = set(observed)
    if not pids:
        return None
    try:
        own = own_name()
        paths = sorted(shared_root().glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}"))
    except Exception:
        return None
    if len(paths) > MAX_RECORDS:
        return None
    matches: list[tuple[dict, float | None]] = []
    for path in paths:
        name = path.name[len(RECORD_PREFIX) : -len(RECORD_SUFFIX)]
        if name == own or not valid_name(name):
            continue
        status, data, written = _read_holder_file(path)
        record = _record(data, name) if status is None and data is not None else None
        if record is None or record["daemon_pid"] == _process_id():
            continue
        if not _daemon_still_owns(record, daemon_of, written):
            continue
        if pids <= set(record["processes"]):
            matches.append((record, written))
    if len(matches) != 1:
        return None
    record, written = matches[0]
    for pid in sorted(pids):
        published = record["processes"][pid]
        if published is None:
            seen = _epoch_or_none(observed.get(pid))
            if (
                seen is not None
                and written is not None
                and seen > written + CREATION_TOLERANCE_S
            ):
                return None
            continue
        seen = observed.get(pid)
        if seen is None and created_of is not None:
            try:
                seen = created_of(pid)
            except Exception:
                seen = None
        if seen is None:
            continue
        stamp = _epoch_or_none(seen)
        if stamp is None or abs(stamp - published) > CREATION_TOLERANCE_S:
            return None
    return {key: record[key] for key in PUBLIC_FIELDS}


def _daemon_still_owns(
    record: Mapping[str, object],
    daemon_of: Callable[[int], object] | None,
    written: float | None,
) -> bool:
    """False only when the record's daemon is known to be gone or another process.

    fb-585: ``daemon_of(daemon_pid)`` answers ``(alive, created)`` — created
    as an epoch or None — or None when it cannot be told. A daemon that
    cannot be read still protects its run (fail closed). A daemon that is
    gone does not: the run it names ended with it, and the DayZ it leaves is
    an orphan. A daemon pid that is alive but was created after the record
    was published (the file's modification time) is a recycled pid: the
    daemon that wrote the record is gone too.
    """
    if daemon_of is None:
        return True
    daemon_pid = record["daemon_pid"]
    if (
        not isinstance(daemon_pid, int)
        or isinstance(daemon_pid, bool)
        or daemon_pid <= 0
    ):
        return True
    try:
        state = daemon_of(daemon_pid)
    except Exception:
        return True
    if not (isinstance(state, tuple) and len(state) == 2):
        return True
    alive, created = state
    if alive is False:
        return False
    if alive is not True:
        return True
    stamp = _epoch_or_none(created)
    if stamp is not None and written is not None:
        if stamp > written + CREATION_TOLERANCE_S:
            return False
    return True


def holder_for_pid(
    pid: int,
    *,
    created: float | None = None,
    daemon_of: Callable[[int], tuple[bool, float | None] | None] | None = None,
) -> Mapping[str, str] | None:
    """Another daemon's active run record that claims ``pid``, or None.

    fb-20261221-235550-8d03: a second daemon on the same box must not treat a
    DayZ owned by another live daemon as an unowned foreign process. Unlike
    ``attribute()``, this checks a single PID (so a mix of owned and unowned
    PIDs still protects the owned one) and only skips records written by this
    very OS process (``daemon_pid == _process_id()``), so even two daemons with
    the same instance name on different state dirs protect each other's runs.

    fb-585: one record protects its pids only while the daemon that wrote it
    is still that very process. ``daemon_of`` is asked about ``daemon_pid``
    (see ``_daemon_still_owns``); a record whose daemon is gone, or whose
    daemon pid now belongs to a later process, is stale and skipped. A record
    that does not stamp a pid (``created: null``) does not claim a process
    created after the file was last written: that is a recycled pid. A
    ``box-holder.*.json`` file whose name is not a registration name of any
    instance is skipped, not fail-closed: ``publish()`` refuses such a name,
    so no daemon wrote it, it can name no run, and failing closed on it would
    block every unstick on the box.

    A scan error, a listing error other than a missing directory, a cap
    overflow without a match, a valid-named file that could not be read
    (other than a vanished file), or readable JSON that ``_record()``
    rejects (unknown schema version, extra keys, …) returns UNKNOWN_HOLDER
    (fail closed): this function is a kill-authority gate, so "could not
    tell" must not look like "nobody claims this PID". A missing
    ``shared_root()`` directory answers None. A file that disappears
    between listing and read is skipped; the scan keeps looking for a
    match. Listing uses ``os.scandir``, not ``Path.glob`` (Python 3.14
    glob swallows ``PermissionError``). An invalid ``created`` argument
    is not a mismatch: only a valid epoch that differs from the published
    stamp by more than ``CREATION_TOLERANCE_S`` skips a matching PID.
    """
    if not _valid_pid(pid):
        return None
    try:
        root = shared_root()
    except Exception:
        return UNKNOWN_HOLDER
    try:
        paths = _list_holder_paths(root)
    except FileNotFoundError:
        return None
    except Exception:
        return UNKNOWN_HOLDER
    checked = 0
    overflow = False
    unreadable = False
    for path in paths:
        name = path.name[len(RECORD_PREFIX) : -len(RECORD_SUFFIX)]
        if not valid_name(name):
            # No daemon writes this name (see the docstring): it names no run.
            continue
        if checked >= MAX_RECORDS:
            overflow = True
            break
        checked += 1
        try:
            status, data, written = _read_holder_file(path)
            if status == "vanished":
                continue
            if status == "unreadable" or data is None:
                unreadable = True
                continue
            record = _record(data, name)
            if record is None:
                unreadable = True
                continue
            if record["daemon_pid"] == _process_id():
                continue
            if pid not in record["processes"]:
                continue
            if not _daemon_still_owns(record, daemon_of, written):
                continue
            published = record["processes"][pid]
            # An unreadable/invalid ``created`` is not a mismatch. Skip when
            # both sides have a valid epoch and they differ past
            # CREATION_TOLERANCE_S (a recycled PID). A pid the record does not
            # stamp at all is claimed unless the process appeared after the
            # record was written (fb-585: a recycled pid, also).
            seen = _epoch_or_none(created)
            if published is None:
                if (
                    seen is not None
                    and written is not None
                    and seen > written + CREATION_TOLERANCE_S
                ):
                    continue
            elif seen is not None:
                if abs(seen - float(published)) > CREATION_TOLERANCE_S:
                    continue
            return {key: record[key] for key in PUBLIC_FIELDS}
        except Exception:
            unreadable = True
            continue
    if overflow or unreadable:
        return UNKNOWN_HOLDER
    return None


def public_holder(value: object) -> dict[str, str] | None:
    """A foreign_holder fit to pass on, or None: the MCP side checks it again."""
    if not isinstance(value, Mapping) or set(value) != set(PUBLIC_FIELDS):
        return None
    instance, run_id, since = value["instance"], value["run_id"], value["since"]
    holder, purpose = value["holder"], value["purpose"]
    external = instance == "external"
    if external:
        if run_id is not None and (
            not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)
        ):
            return None
    elif not valid_name(instance):
        return None
    elif not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        return None
    if not isinstance(since, str) or not _SINCE.fullmatch(since):
        return None
    if not isinstance(holder, str) or not isinstance(purpose, str):
        return None
    holder = clean_text(holder)
    if not holder:
        return None
    return {
        "instance": instance,
        "holder": holder,
        "purpose": clean_text(purpose),
        "run_id": run_id,
        "since": since,
    }
