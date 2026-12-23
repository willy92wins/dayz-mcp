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
from dataclasses import dataclass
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
PUBLIC_FIELDS = ("instance", "holder", "purpose", "run_id", "since")
# Kill-authority sentinel: the scan could not tell whether another daemon
# owns the PID. Distinct from None (a complete scan found no claim).
UNKNOWN_HOLDER: Mapping[str, str] = MappingProxyType(
    {key: "" for key in PUBLIC_FIELDS}
)


@dataclass(frozen=True)
class HolderClaim:
    holder: Mapping[str, str]
    daemon_pid: int
    daemon_gone: bool
    published_created: float | None
    record_name: str


@dataclass(frozen=True)
class HolderLookup:
    claim: HolderClaim | None
    unknown: bool = False
    unknown_file: str | None = None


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


def _publish_rows(
    processes: Mapping[int, float | None],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for pid, created in processes.items():
        if len(rows) >= MAX_PROCESSES:
            break
        if _valid_pid(pid):
            stamp = float(created) if _valid_epoch(created) else None
            rows.append({"pid": pid, "created": stamp})
    return rows


def publish(
    *,
    run_id: str,
    holder: str,
    purpose: str,
    processes: Mapping[int, float | None],
) -> bool:
    """Write this instance's record for a live run. Best effort: False on failure."""
    try:
        name = own_name()
        if not valid_name(name) or not isinstance(run_id, str):
            return False
        if not _RUN_ID.fullmatch(run_id):
            return False
        rows = _publish_rows(processes)
        holder_text = clean_text(holder)
        if not rows or not holder_text:
            return False
        stamps = [row["created"] for row in rows if row["created"] is not None]
        started = min(stamps) if stamps else time.time()
        record = {
            "version": RECORD_VERSION,
            "instance": name,
            "holder": holder_text,
            "purpose": clean_text(purpose),
            "run_id": run_id,
            "processes": rows,
            "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "daemon_pid": _process_id(),
        }
        encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) + 1 > MAX_RECORD_BYTES:
            return False
        path = record_path(shared_root(), name)
        with _write_lock:
            atomic_write_json(path, record)
        return True
    except Exception:
        return False


def own_record() -> dict | None:
    """This daemon's own validated record, or None."""
    try:
        name = own_name()
        if not valid_name(name):
            return None
        data = _read_json(record_path(shared_root(), name))
        record = _record(data, name) if data is not None else None
        if record is None or record["daemon_pid"] != _process_id():
            return None
        return record
    except Exception:
        return None


def record_names_run(
    run_id: str, processes: Mapping[int, float | None]
) -> bool:
    """True when this daemon's own record on disk names ``run_id`` and these processes."""
    try:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            return False
        record = own_record()
        if record is None or record["run_id"] != run_id:
            return False
        expected = _publish_rows(processes)
        if not expected or set(record["processes"]) != {
            row["pid"] for row in expected
        }:
            return False
        for row in expected:
            published = record["processes"][row["pid"]]
            stamp = row["created"]
            if stamp is None or published is None:
                if stamp is not published:
                    return False
            elif abs(float(stamp) - published) > CREATION_TOLERANCE_S:
                return False
        return True
    except Exception:
        return False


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


def _read_holder_file(path: Path) -> tuple[str | None, dict | None]:
    """Read one box-holder file for kill-authority.

    Returns ``(None, data)`` when the file is a JSON object, ``("vanished",
    None)`` if it is gone (``FileNotFoundError``), and ``("unreadable", None)``
    on any other per-file read failure (sharing violation, corrupt JSON, …).
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ("vanished", None)
    except OSError:
        return ("unreadable", None)
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISREG(info.st_mode) or reparse or info.st_size > MAX_RECORD_BYTES:
        return ("unreadable", None)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        return ("vanished", None)
    except OSError:
        return ("unreadable", None)
    if len(raw) > MAX_RECORD_BYTES:
        return ("unreadable", None)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ("unreadable", None)
    if not isinstance(data, dict):
        return ("unreadable", None)
    return (None, data)


def _read_json(path: Path) -> dict | None:
    """A small regular file holding one JSON object, or None.

    Hint-only: ``attribute()`` still treats vanished and unreadable the same.
    """
    _status, data = _read_holder_file(path)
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
) -> dict[str, str] | None:
    """The one other instance's run that accounts for these foreign pids, or None.

    ``observed`` maps each foreign pid this daemon sees to its creation time
    (epoch seconds) when the scan gave one. ``created_of`` reads a creation
    time the scan did not give; it is asked only for pids a record claims.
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
    matches: list[dict] = []
    for path in paths:
        name = path.name[len(RECORD_PREFIX) : -len(RECORD_SUFFIX)]
        if name == own or not valid_name(name):
            continue
        data = _read_json(path)
        record = _record(data, name) if data is not None else None
        if record is None or record["daemon_pid"] == _process_id():
            continue
        if pids <= set(record["processes"]):
            matches.append(record)
    if len(matches) != 1:
        return None
    record = matches[0]
    for pid in sorted(pids):
        published = record["processes"][pid]
        if published is None:
            continue
        seen = observed.get(pid)
        if seen is None and created_of is not None:
            try:
                seen = created_of(pid)
            except Exception:
                seen = None
        if seen is None:
            continue
        if not _valid_epoch(seen) or abs(float(seen) - published) > CREATION_TOLERANCE_S:
            return None
    return {key: record[key] for key in PUBLIC_FIELDS}


def _mentions_pid(data: Mapping[str, object], pid: int) -> bool:
    rows = data.get("processes")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if isinstance(row, Mapping):
            value = row.get("pid")
            if _is_int(value) and value == pid:
                return True
    return False


def lookup_holder_for_pid(
    pid: int,
    *,
    created: float | None = None,
    daemon_alive: Callable[[int], bool] | None = None,
) -> HolderLookup:
    """Kill-authority lookup for ``pid`` with daemon liveness and file detail.

    Invalid-named files are read like valid ones: an object whose processes do
    not mention ``pid`` is ignored, one that mentions it or cannot be read is
    UNKNOWN. ``daemon_alive`` is supplied by the caller; without it, or if it
    raises, the daemon counts as alive. ``daemon_gone`` reports whether that
    check says no process has the record's daemon_pid; the caller decides the
    grace of a dead owner.
    """
    if not _valid_pid(pid):
        return HolderLookup(None)
    try:
        root = shared_root()
    except Exception:
        return HolderLookup(None, unknown=True)
    try:
        paths = _list_holder_paths(root)
    except FileNotFoundError:
        return HolderLookup(None)
    except Exception:
        return HolderLookup(None, unknown=True)
    checked = 0
    overflow = False
    unreadable = False
    culprit: str | None = None
    dead_claim: HolderClaim | None = None
    for path in paths:
        file_name = path.name
        name = file_name[len(RECORD_PREFIX) : -len(RECORD_SUFFIX)]
        if checked >= MAX_RECORDS:
            overflow = True
            culprit = culprit or file_name
            break
        checked += 1
        try:
            status, data = _read_holder_file(path)
            if status == "vanished":
                continue
            if status == "unreadable" or data is None:
                unreadable = True
                culprit = culprit or file_name
                continue
            if not valid_name(name):
                if _mentions_pid(data, pid):
                    unreadable = True
                    culprit = culprit or file_name
                continue
            record = _record(data, name)
            if record is None:
                unreadable = True
                culprit = culprit or file_name
                continue
            if record["daemon_pid"] == _process_id():
                continue
            if pid not in record["processes"]:
                continue
            published = record["processes"][pid]
            # An unreadable/invalid ``created`` is not a mismatch. Skip only
            # when both sides have a valid epoch and they differ past
            # CREATION_TOLERANCE_S (a recycled PID). Otherwise fail closed
            # on the matching PID.
            if (
                published is not None
                and created is not None
                and _valid_epoch(created)
                and abs(float(created) - published) > CREATION_TOLERANCE_S
            ):
                continue
            alive = True
            if daemon_alive is not None:
                try:
                    alive = bool(daemon_alive(record["daemon_pid"]))
                except Exception:
                    alive = True
            if published is None and not alive:
                # R3: a dead daemon's record without a creation time proves
                # nothing about this process.
                continue
            claim = HolderClaim(
                holder={key: record[key] for key in PUBLIC_FIELDS},
                daemon_pid=record["daemon_pid"],
                daemon_gone=not alive,
                published_created=published,
                record_name=file_name,
            )
            if alive:
                return HolderLookup(claim)
            # A dead owner's claim only answers when the rest of the scan
            # finds no live claim and no fail-closed condition.
            if dead_claim is None:
                dead_claim = claim
        except Exception:
            unreadable = True
            culprit = culprit or file_name
            continue
    if overflow or unreadable:
        return HolderLookup(None, unknown=True, unknown_file=culprit)
    if dead_claim is not None:
        return HolderLookup(dead_claim)
    return HolderLookup(None)


def holder_for_pid(
    pid: int,
    *,
    created: float | None = None,
) -> Mapping[str, str] | None:
    """Another daemon's active run record that claims ``pid``, or None.

    fb-20261221-235550-8d03: a second daemon on the same box must not treat a
    DayZ owned by another live daemon as an unowned foreign process. Unlike
    ``attribute()``, this checks a single PID (so a mix of owned and unowned
    PIDs still protects the owned one) and only skips records written by this
    very OS process (``daemon_pid == _process_id()``), so even two daemons with
    the same instance name on different state dirs protect each other's runs.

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
    lookup = lookup_holder_for_pid(pid, created=created)
    if lookup.unknown:
        return UNKNOWN_HOLDER
    if lookup.claim is None:
        return None
    return lookup.claim.holder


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
