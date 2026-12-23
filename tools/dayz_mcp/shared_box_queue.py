"""One shared FIFO for the physical box.

The document ``box-queue.json`` under ``server_cli.shared_root`` is the only
queue. Daemons keep their own ticket ids in RAM and mutate this file under
``box-queue.lock``. An unreadable document occupies the box and is not
rewritten.

The turn level (``normal`` / ``high``) is *not* part of that document: it
lives in the sibling ``box-queue-priority.json``, under the same lock. Every
installation of the dayz-mcp on the machine shares the root, so a daemon from
an older build must keep reading the queue this one writes; the entries of
``box-queue.json`` keep exactly the keys that build validates. The sibling can
be missing, broken, or name tickets that are gone: it never occupies the box,
and what it does not name is a normal turn.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

from dayz_mcp import byte_lock
from dayz_mcp.runtime_state import atomic_write_json

# Bound at import: the lock deadline runs on the real clock even where a
# caller patches time.monotonic for its own deadline.
_monotonic = time.monotonic

_LOG = logging.getLogger(__name__)


WAITING_TTL_S = 120.0
CLAIM_TTL_S = 600.0
LOCK_WAIT_S = 5.0
# A read of the box can fail for a moment while another DayZ closes. A wait for
# the box, or a start, ends after this many seconds in a row of failed reads
# with no other answer between them.
FAILED_READS_S = 10.0
DOCUMENT_NAME = "box-queue.json"
LOCK_NAME = "box-queue.lock"
VERSION = 1
# fb-a2fc: the level of a queued ticket, kept apart from the shared queue so a
# build that predates it still parses the queue byte for byte.
PRIORITY_DOCUMENT_NAME = "box-queue-priority.json"
PRIORITY_VERSION = 1

_ENTRY_KEYS = frozenset(
    {
        "ticket",
        "kind",
        "instance",
        "holder",
        "purpose",
        "session_id",
        "owner_pid",
        "owner_created",
        "state",
        "run_id",
        "created_at",
        "touched_at",
        "claimed_at",
        "ttl_s",
    }
)
_ENTRY_PRIORITIES = frozenset({"normal", "high"})
PRIORITY_NORMAL = "normal"
PRIORITY_HIGH = "high"


def parse_priority_document(text: str) -> frozenset[str]:
    """Tickets that asked for a priority turn, or nothing when it is unreadable.

    This document is a hint, never a gate: a missing file, broken JSON, a
    foreign shape, or a value that is not a ticket id means "no priority
    turns". It cannot make the box unreadable.
    """

    try:
        data = json.loads(
            text,
            parse_constant=lambda _name: (_ for _ in ()).throw(ValueError("nonfinite")),
        )
    except (ValueError, TypeError):
        return frozenset()
    if (
        not isinstance(data, dict)
        or set(data) != {"format_version", "high"}
        # ``True == 1`` and ``1.0 == 1`` in Python: the version is an int, not
        # anything that merely compares equal to one.
        or type(data.get("format_version")) is not int
        or data.get("format_version") != PRIORITY_VERSION
    ):
        return frozenset()
    listed = data.get("high")
    if not isinstance(listed, list):
        return frozenset()
    tickets: set[str] = set()
    for item in listed:
        if not isinstance(item, str) or not item:
            return frozenset()
        tickets.add(item)
    return frozenset(tickets)


def _is_high(ticket: object, high: frozenset[str] | set[str]) -> bool:
    return isinstance(ticket, str) and ticket in high


def _joining_index(
    entries: list[dict], priority: str, high: frozenset[str] | set[str]
) -> int:
    """Where a joining entry goes: claimed head first, then by level, then FIFO.

    A claimed head is never preempted; a priority turn is seated behind the
    last priority turn and before the first normal one; a normal one appends.
    """

    start = 1 if entries and entries[0].get("state") == "claimed" else 0
    if priority != PRIORITY_HIGH:
        return len(entries)
    index = start
    while index < len(entries) and _is_high(entries[index].get("ticket"), high):
        index += 1
    return index


def _process_is_test() -> bool:
    """True when this process is a test runner.

    ``server_cli`` is sealed, so the queue does not ask it. Production does
    not import pytest or unittest and does not launch via ``python -m unittest``.
    """

    if os.environ.get("PYTEST_CURRENT_TEST", "").strip():
        return True
    if "pytest" in sys.modules or "unittest" in sys.modules:
        return True
    if sys.argv:
        head = sys.argv[0].replace("\\", "/").casefold()
        if " -m unittest" in head:
            return True
    return False


def _refuse_real_profile(root: Path) -> None:
    """A test process must not write the real ``DayZ_MCP_shared`` profile."""

    if not _process_is_test():
        return
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        return
    real = Path(local) / "DayZ_MCP_shared"
    try:
        same = os.path.normcase(str(Path(root).resolve())) == os.path.normcase(
            str(real.resolve())
        )
    except OSError:
        same = os.path.normcase(str(root)) == os.path.normcase(str(real))
    if same:
        raise OSError("shared_root_uses_real_profile")


def queue_root() -> Path:
    """Directory of the shared document. ``server_cli.shared_root`` decides it."""

    from dayz_mcp.server_cli import shared_root

    root = shared_root()
    _refuse_real_profile(root)
    return root


def document_path(root: Path | None = None) -> Path:
    return (queue_root() if root is None else root) / DOCUMENT_NAME


def lock_path(root: Path | None = None) -> Path:
    return (queue_root() if root is None else root) / LOCK_NAME


def empty_document() -> dict:
    return {"version": VERSION, "entries": []}


def parse_document(text: str) -> dict | None:
    """Return the document, or None when it must not be rewritten."""

    try:
        data = json.loads(
            text,
            parse_constant=lambda _name: (_ for _ in ()).throw(ValueError("nonfinite")),
        )
    except (ValueError, TypeError):
        return None
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "entries"}
        or data.get("version") != VERSION
        or not isinstance(data.get("entries"), list)
    ):
        return None
    entries: list[dict] = []
    for item in data["entries"]:
        if not isinstance(item, dict) or set(item) != _ENTRY_KEYS:
            return None
        if not _entry_sane(item):
            return None
        entries.append(dict(item))
    tickets = [item["ticket"] for item in entries]
    if len(tickets) != len(set(tickets)):
        return None
    for index, item in enumerate(entries):
        if item.get("state") == "claimed" and (
            index != 0 or item.get("claimed_at") is None
        ):
            return None
    return {"version": VERSION, "entries": entries}


def _number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _entry_sane(item: dict) -> bool:
    if not isinstance(item.get("ticket"), str) or not item["ticket"]:
        return False
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in {"mcp", "external"}:
        return False
    if not isinstance(item.get("instance"), str) or not item["instance"]:
        return False
    if not isinstance(item.get("holder"), str) or not item["holder"]:
        return False
    if not isinstance(item.get("purpose"), str) or not item["purpose"].strip():
        return False
    if not isinstance(item.get("session_id"), str):
        return False
    if not isinstance(item.get("owner_pid"), int) or isinstance(item.get("owner_pid"), bool):
        return False
    if item["owner_pid"] <= 0:
        return False
    created = item.get("owner_created")
    if not isinstance(created, str) or not created:
        return False
    state = item.get("state")
    if not isinstance(state, str) or state not in {"waiting", "claimed"}:
        return False
    run_id = item.get("run_id")
    if run_id is not None and not isinstance(run_id, str):
        return False
    if not _number(item.get("created_at")) or not _number(item.get("touched_at")):
        return False
    claimed_at = item.get("claimed_at")
    if claimed_at is not None and not _number(claimed_at):
        return False
    ttl = item.get("ttl_s")
    if item["state"] == "waiting" and ttl != WAITING_TTL_S:
        return False
    if item["state"] == "claimed" and ttl != CLAIM_TTL_S:
        return False
    return True


def default_snapshot(pid: int) -> dict:
    from dayz_mcp.native_process_guard import NativeProcessGuard

    return NativeProcessGuard().snapshot(pid)


def owner_departed(entry: dict, snapshot: dict) -> bool:
    """True when the owner pid is gone or is a different process creation."""

    error = snapshot.get("error") if isinstance(snapshot, dict) else None
    if error == "identity_unavailable":
        return False
    if error == "process_not_found":
        return True
    if not isinstance(snapshot, dict) or snapshot.get("identity_complete") is not True:
        return False
    created = snapshot.get("creation_time_utc")
    if not isinstance(created, str) or not created:
        return False
    return created != entry.get("owner_created")


def purge_entries(
    entries: list[dict],
    now: float,
    snapshot_fn: Callable[[int], dict],
) -> tuple[list[dict], list[tuple[str, str]]]:
    kept: list[dict] = []
    removed: list[tuple[str, str]] = []
    for entry in entries:
        ttl = float(entry["ttl_s"])
        if now - float(entry["touched_at"]) >= ttl:
            removed.append((str(entry["session_id"]), str(entry["ticket"])))
            continue
        try:
            snap = snapshot_fn(int(entry["owner_pid"]))
        except Exception:
            snap = {"error": "identity_unavailable"}
        if owner_departed(entry, snap):
            removed.append((str(entry["session_id"]), str(entry["ticket"])))
            continue
        kept.append(entry)
    return kept, removed


def project_queue(
    entries: list[dict],
    now: float,
    high: frozenset[str] | set[str] = frozenset(),
) -> list[dict]:
    rows: list[dict] = []
    for entry in entries:
        session = entry.get("session_id") or ""
        public = session[:12] if isinstance(session, str) else ""
        rows.append(
            {
                "session": public,
                "instance": entry.get("instance"),
                "holder": entry.get("holder"),
                "purpose": entry.get("purpose"),
                "priority": (
                    PRIORITY_HIGH
                    if _is_high(entry.get("ticket"), high)
                    else PRIORITY_NORMAL
                ),
                "waiting_s": max(0.0, now - float(entry["created_at"])),
            }
        )
    return rows


def admission(
    entries: list[dict],
    session_id: str,
    ticket: object,
    now: float,
) -> str | None:
    """None when the start may proceed. Otherwise an audit reason.

    A start with a ticket must be the unexpired claimed head. A start without
    a ticket is an immediate start: it passes only while the document is empty.
    The daemon binds a claimed ticket onto the session before the sealed
    worker runs, and passes that ticket here. The same session is not a bypass.
    """

    supplied = ticket if isinstance(ticket, str) and ticket else None
    if supplied is not None:
        if not entries or entries[0].get("ticket") != supplied:
            return "box_queue_ahead"
        head = entries[0]
        if head.get("session_id") != session_id or head.get("state") != "claimed":
            return "box_queue_ahead"
        if now - float(head["touched_at"]) >= CLAIM_TTL_S:
            return "box_claim_lost"
        return None
    if not entries:
        return None
    head = entries[0]
    if head.get("state") == "claimed" and head.get("session_id") != session_id:
        return "box_claimed"
    return "box_queue_ahead"


def queue_occupies_caller(entries: list[dict], session_id: str) -> bool:
    """Plan rule for ``box.occupied`` from the queue alone."""

    if not entries:
        return False
    for entry in entries:
        if entry.get("state") == "claimed" and entry.get("session_id") != session_id:
            return True
    head = entries[0]
    return head.get("session_id") != session_id


def external_holder_payload(entries: list[dict]) -> dict | None:
    for entry in entries:
        if entry.get("kind") != "external" or entry.get("state") != "claimed":
            continue
        created = float(entry["created_at"])
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))
        return {
            "instance": "external",
            "holder": entry.get("holder") or "",
            "purpose": entry.get("purpose") or "",
            "run_id": entry.get("run_id"),
            "since": since,
        }
    return None


class QueueUnreadable(OSError):
    def __init__(self) -> None:
        super().__init__("box_queue_unreadable")


def _read(path: Path) -> dict | None:
    """Missing file is an empty document. Any other read failure is unreadable."""

    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return empty_document()
    except OSError:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return parse_document(text)


def _read_priority(path: Path) -> frozenset[str]:
    """The priority document is a hint: any failure here is "nothing high"."""

    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return frozenset()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return frozenset()
    return parse_priority_document(text)


def _write_priority(path: Path, tickets: frozenset[str] | set[str]) -> None:
    """Write the sibling on a best-effort basis.

    The sibling is a hint and never a gate: a directory, a read-only file, or
    an antivirus holding the target must cost the turn level, never the queue.
    The caller has already written ``box-queue.json``; a failure here is only
    logged, and the next successful write prunes whatever is left behind.
    """

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            path, {"format_version": PRIORITY_VERSION, "high": sorted(tickets)}
        )
    except (OSError, RuntimeError) as error:
        _LOG.warning("box_queue_priority_write_failed: %s", error)


def _write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, document)


class _Lock:
    def __init__(self, root: Path, wait_s: float) -> None:
        self.root = root
        self.wait_s = wait_s
        self.descriptor: int | None = None
        self.dir_descriptor: int | None = None

    def __enter__(self) -> _Lock:
        from dayz_mcp.server_cli import open_lock_file

        _refuse_real_profile(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / LOCK_NAME
        descriptor = open_lock_file(path)
        self.descriptor = descriptor
        deadline = _monotonic() + self.wait_s
        try:
            while True:
                try:
                    if os.fstat(descriptor).st_size == 0:
                        os.write(descriptor, b"\0")
                    byte_lock.try_lock(descriptor, 0)
                    # POSIX: the lock file can be unlinked while held, and a
                    # new inode would not conflict. The directory fd cannot.
                    if os.name != "nt":
                        if self.dir_descriptor is None:
                            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                            self.dir_descriptor = os.open(self.root, flags)
                        # OFD write locks need a writable fd; directories
                        # are read-only. flock is exclusive on the inode.
                        import fcntl
                        fcntl.flock(
                            self.dir_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB
                        )
                    return self
                except OSError:
                    if _monotonic() >= deadline:
                        raise TimeoutError("box_queue_lock_timeout")
                    time.sleep(0.01)
        except BaseException:
            dirfd = self.dir_descriptor
            self.dir_descriptor = None
            if dirfd is not None:
                try:
                    os.close(dirfd)
                except OSError:
                    pass
            try:
                os.close(descriptor)
            except OSError:
                pass
            self.descriptor = None
            raise

    def __exit__(self, *_) -> None:
        dirfd = self.dir_descriptor
        self.dir_descriptor = None
        descriptor = self.descriptor
        self.descriptor = None
        if dirfd is not None:
            try:
                import fcntl
                fcntl.flock(dirfd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(dirfd)
            except OSError:
                pass
        if descriptor is None:
            return
        try:
            byte_lock.unlock(descriptor, 0)
        except OSError:
            pass
        finally:
            os.close(descriptor)


def _resolve_now(now: float | Callable[[], float]) -> float:
    return now() if callable(now) else now


def locked_update(
    mutator: Callable[[dict, set[str]], tuple[dict, dict]],
    *,
    now: float | Callable[[], float],
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
    wait_s: float = LOCK_WAIT_S,
    write_purge: bool = True,
) -> dict:
    """Purge, then let ``mutator`` rewrite the document under the lock.

    ``mutator`` receives a readable document plus the set of tickets that hold
    a priority turn (from ``box-queue-priority.json``, same lock). It returns
    ``(document, result)`` and may add or drop tickets in that set. A false
    ``result['write']`` skips the replace. Unreadable input returns
    ``{'unreadable': True}`` and does not write. The priority document is
    pruned ticket by ticket against the entries actually kept, and only
    rewritten when it changes: a sibling that names a ticket the queue no
    longer has loses that one ticket and nothing else.
    """

    snap = snapshot_fn or default_snapshot
    base = queue_root() if root is None else root
    with _Lock(base, wait_s):
        clock = now() if callable(now) else now
        path = base / DOCUMENT_NAME
        priority_path = base / PRIORITY_DOCUMENT_NAME
        document = _read(path)
        if document is None:
            return {"unreadable": True, "entries": [], "removed": []}
        entries, removed = purge_entries(list(document["entries"]), clock, snap)
        # A ticket the queue no longer has (served or purged by a build that
        # does not know this document, or expired here) drops out of the level
        # set on its own. The turns of the tickets that are still waiting are
        # untouched: a mixed fleet demotes nobody but the ticket it removed.
        live = {str(entry["ticket"]) for entry in entries}
        on_disk = _read_priority(priority_path)
        high = set(on_disk) & live
        document = {"version": VERSION, "entries": entries}
        updated, result = mutator(document, high)
        high &= {str(entry["ticket"]) for entry in updated["entries"]}
        result = dict(result)
        # ``left`` is what this call removed. ``removed`` also carries the
        # TTL and dead-PID purges, which belong to other sessions.
        left = list(result.get("removed") or [])
        result["left"] = left
        result["removed"] = list(removed) + left
        wrote = False
        if result.get("write", True):
            _write(path, updated)
            wrote = True
        elif removed and write_purge:
            _write(path, document)
            wrote = True
        if wrote and high != on_disk:
            _write_priority(priority_path, high)
        result["entries"] = list(updated["entries"])
        result["unreadable"] = False
        return result


def _self_owner(snapshot_fn: Callable[[int], dict]) -> tuple[int, str]:
    pid = os.getpid()
    snap = snapshot_fn(pid)
    created = snap.get("creation_time_utc") if isinstance(snap, dict) else None
    if not isinstance(created, str) or not created:
        raise QueueUnreadable()
    return pid, created


def read_view(
    *,
    now: float | Callable[[], float],
    session_id: str = "",
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
    write_purge: bool = True,
) -> dict:
    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        current = _resolve_now(now)
        entries = document["entries"]
        claimed = next((item for item in entries if item.get("state") == "claimed"), None)
        claimed_s = None
        if claimed is not None and _number(claimed.get("claimed_at")):
            claimed_s = max(0.0, current - float(claimed["claimed_at"]))
        return document, {
            "write": False,
            "queue": project_queue(entries, current, high),
            "claimed": claimed is not None,
            "occupies": queue_occupies_caller(entries, session_id),
            "external_holder": external_holder_payload(entries),
            "blocked": bool(entries)
            and admission(entries, session_id, None, current) is not None,
            "claimed_s": claimed_s,
        }

    try:
        return locked_update(
            mutator,
            now=now,
            snapshot_fn=snapshot_fn,
            root=root,
            write_purge=write_purge,
        )
    except (TimeoutError, OSError):
        return {"unreadable": True, "entries": [], "removed": [], "queue": []}


def external_claimed_at(*, now: float) -> float | None:
    """When the external turn that holds the box now was claimed, or None.

    None too when the queue cannot be read. Expired and departed entries do
    not count; nothing is written.
    """

    view = read_view(now=now, write_purge=False)
    if view.get("unreadable"):
        return None
    for entry in view["entries"]:
        if entry.get("kind") == "external" and entry.get("state") == "claimed":
            return float(entry["claimed_at"])
    return None


def external_turn_refusal(
    *, now: float | Callable[[], float], root: Path | None = None
) -> str | None:
    """Why a launch that extends a live run is refused now, or None.

    Only a claimed external turn holds the queue against an extension: it
    waits for no run, and it was claimed while no DayZ lived. A waiting entry
    or the claim of a session of the daemon refuses nothing. An unreadable
    queue refuses, as it does for a new launch.
    """

    view = read_view(now=now, root=root, write_purge=False)
    if view.get("unreadable"):
        return "box_queue_unreadable"
    for entry in view["entries"]:
        if entry.get("kind") == "external" and entry.get("state") == "claimed":
            return "box_queue_ahead"
    return None


def touch(
    *,
    now: float,
    session_id: str,
    holder: str,
    purpose: str,
    instance: str,
    ticket: str | None,
    new_ticket: str | None,
    done: bool,
    claim: bool,
    kind: str = "mcp",
    run_id: str | None = None,
    capacity: int = 64,
    priority: str = PRIORITY_NORMAL,
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
    run_active: Callable[[str], bool] | None = None,
) -> dict:
    snap = snapshot_fn or default_snapshot

    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        current = _resolve_now(now)
        entries = list(document["entries"])
        removed: list[tuple[str, str]] = []
        if done:
            entries, gone = _leave(entries, session_id, ticket, run_active=run_active)
            removed.extend(gone)
            return {"version": VERSION, "entries": entries}, {
                "removed": removed,
                "response": {"box_ticket": None},
            }
        existing = None
        if ticket:
            for item in entries:
                if item["ticket"] == ticket and item["session_id"] == session_id:
                    existing = item
                    break
            if existing is None:
                return {"version": VERSION, "entries": entries}, {
                    "write": False,
                    "response": {
                        "box_ticket": None,
                        "box_claimed": False,
                        "box_wait_error": "box_ticket_invalid",
                    },
                }
        if existing is None:
            if len(entries) >= capacity:
                return {"version": VERSION, "entries": entries}, {
                    "write": False,
                    "response": {"box_ticket": None, "box_wait_error": "queue_full"},
                }
            try:
                pid, created = _self_owner(snap)
            except QueueUnreadable:
                return {"version": VERSION, "entries": entries}, {
                    "write": False,
                    "response": {
                        "box_ticket": None,
                        "box_wait_error": "box_queue_unreadable",
                    },
                }
            minted = new_ticket or ""
            seat = priority if priority in _ENTRY_PRIORITIES else PRIORITY_NORMAL
            existing = {
                "ticket": minted,
                "kind": kind,
                "instance": instance,
                "holder": holder,
                "purpose": purpose,
                "session_id": session_id,
                "owner_pid": pid,
                "owner_created": created,
                "state": "waiting",
                "run_id": run_id,
                "created_at": current,
                "touched_at": current,
                "claimed_at": None,
                "ttl_s": WAITING_TTL_S,
            }
            entries.insert(_joining_index(entries, seat, high), existing)
            if seat == PRIORITY_HIGH and minted:
                high.add(minted)
        else:
            existing["touched_at"] = current
        if claim and entries and entries[0] is existing:
            if existing.get("state") != "claimed":
                existing["claimed_at"] = current
            existing["state"] = "claimed"
            existing["ttl_s"] = CLAIM_TTL_S
        position = entries.index(existing) + 1
        claimed = (
            existing.get("state") == "claimed" and entries[0] is existing
        )
        return {"version": VERSION, "entries": entries}, {
            "removed": removed,
            "response": {
                "box_ticket": existing["ticket"],
                "box_position": position,
                "box_claimed": claimed,
            },
        }

    try:
        result = locked_update(mutator, now=now, snapshot_fn=snap, root=root)
    except TimeoutError as error:
        raise QueueUnreadable() from error
    if result.get("unreadable"):
        return {
            "unreadable": True,
            "removed": [],
            "response": {"box_ticket": None, "box_wait_error": "box_queue_unreadable"},
        }
    return result


def _leave(
    entries: list[dict],
    session_id: str,
    ticket: object,
    *,
    run_active: Callable[[str], bool] | None = None,
) -> tuple[list[dict], list[tuple[str, str]]]:
    removed: list[tuple[str, str]] = []
    if ticket in (None, ""):
        live = [item for item in entries if item["session_id"] == session_id]
        claiming = any(
            item["session_id"] == session_id and item["state"] == "claimed"
            for item in entries
        )
        if len(live) > 1 or (live and claiming):
            return entries, []
        kept = []
        for item in entries:
            if item["session_id"] == session_id:
                removed.append((session_id, item["ticket"]))
                continue
            kept.append(item)
        return kept, removed
    kept = []
    for item in entries:
        if item["ticket"] == ticket and item["session_id"] == session_id:
            bound = item.get("run_id")
            if (
                isinstance(bound, str)
                and bound
                and run_active is not None
                and run_active(bound)
            ):
                kept.append(item)
                continue
            removed.append((session_id, item["ticket"]))
            continue
        kept.append(item)
    return kept, removed


def leave_session(
    session_id: str,
    *,
    now: float,
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
) -> dict:
    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        kept = []
        removed = []
        for item in document["entries"]:
            if item["session_id"] == session_id:
                removed.append((session_id, item["ticket"]))
                continue
            kept.append(item)
        return {"version": VERSION, "entries": kept}, {"removed": removed}

    try:
        return locked_update(mutator, now=now, snapshot_fn=snapshot_fn, root=root)
    except (TimeoutError, OSError):
        return {"unreadable": True, "removed": []}


def release_run(
    session_id: str | None,
    run_id: str,
    *,
    now: float,
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
) -> dict:
    """Drop the claim that occupies this run, if any."""

    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        kept: list[dict] = []
        removed: list[tuple[object, object]] = []
        for item in document["entries"]:
            same_run = item.get("run_id") == run_id
            same_session = (
                not session_id or item.get("session_id") == session_id
            )
            if same_run and same_session:
                removed.append((item.get("session_id"), item.get("ticket")))
                continue
            kept.append(item)
        if not removed:
            return document, {"write": False, "removed": []}
        return {"version": VERSION, "entries": kept}, {"removed": removed}

    try:
        return locked_update(mutator, now=now, snapshot_fn=snapshot_fn, root=root)
    except (TimeoutError, OSError):
        return {"unreadable": True, "removed": []}


def bind_run(
    session_id: str,
    ticket: str | None,
    run_id: str,
    *,
    now: float,
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
    mint_if_empty: bool = False,
) -> str | None:
    """Attach ``run_id`` to the admitted head. Return an audit reason or None."""

    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        current = _resolve_now(now)
        entries = document["entries"]
        head = entries[0] if entries else None
        if (
            head is not None
            and head.get("state") == "claimed"
            and head.get("session_id") == session_id
            and head.get("run_id") == run_id
        ):
            # The booking of this run wrote this claim: it is only refreshed.
            head["touched_at"] = current
            return {"version": VERSION, "entries": entries}, {"reason": None}
        reason = admission(entries, session_id, ticket, current)
        if reason is not None:
            return document, {"write": False, "reason": reason}
        if not entries:
            # An immediate start must occupy the document so a concurrent
            # box_turn cannot claim the same empty queue and launch too.
            # ``mint_if_empty`` is accepted for phase 2 callers; #485 releases
            # minted claims on EXITED/launch_failed via ``release_run``.
            snap = snapshot_fn or default_snapshot
            try:
                pid, created = _self_owner(snap)
            except QueueUnreadable:
                return document, {"write": False, "reason": "box_queue_unreadable"}
            minted = ticket if isinstance(ticket, str) and ticket else f"bound:{run_id}"
            entries = [
                {
                    "ticket": minted,
                    "kind": "mcp",
                    "instance": "mcp",
                    "holder": session_id[:12],
                    "purpose": "dayz_test_run",
                    "session_id": session_id,
                    "owner_pid": pid,
                    "owner_created": created,
                    "state": "claimed",
                    "run_id": run_id,
                    "created_at": current,
                    "touched_at": current,
                    "claimed_at": current,
                    "ttl_s": CLAIM_TTL_S,
                }
            ]
            return {"version": VERSION, "entries": entries}, {"reason": None}
        head = entries[0]
        if ticket and head.get("ticket") != ticket:
            return document, {"write": False, "reason": "box_queue_ahead"}
        if head.get("session_id") != session_id or head.get("state") != "claimed":
            return document, {"write": False, "reason": "box_claim_lost"}
        bound = head.get("run_id")
        if isinstance(bound, str) and bound and bound != run_id:
            return document, {"write": False, "reason": "box_claim_already_bound"}
        head["run_id"] = run_id
        head["touched_at"] = current
        return {"version": VERSION, "entries": entries}, {"reason": None}

    try:
        result = locked_update(mutator, now=now, snapshot_fn=snapshot_fn, root=root)
    except (TimeoutError, OSError):
        return "box_queue_unreadable"
    if result.get("unreadable"):
        return "box_queue_unreadable"
    return result.get("reason")


def admit(
    session_id: str,
    ticket: object,
    *,
    now: float,
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
) -> str | None:
    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        reason = admission(document["entries"], session_id, ticket, _resolve_now(now))
        return document, {"write": False, "reason": reason}

    try:
        result = locked_update(mutator, now=now, snapshot_fn=snapshot_fn, root=root)
    except (TimeoutError, OSError):
        return "box_queue_unreadable"
    if result.get("unreadable"):
        return "box_queue_unreadable"
    return result.get("reason")


def claim_refresh_keeps(payload: object) -> bool:
    """The claim heartbeat keeps the launch unless the answer says it is gone.

    A refresh that could not be written leaves the claim as it was: the next
    refresh tries again.
    """

    if not isinstance(payload, dict):
        return True
    error = payload.get("box_wait_error")
    if error == "box_queue_unreadable":
        return True
    if error in {"box_ticket_invalid", "box_wait_cancelled"}:
        return False
    if payload.get("box_ticket") is None and error:
        return False
    if "box_claimed" not in payload:
        return True
    return payload.get("box_claimed") is True


def reset_empty(reason: str, *, root: Path | None = None) -> None:
    """Replace an unreadable document with an empty queue and leave an audit."""

    base = queue_root() if root is None else root
    with _Lock(base, LOCK_WAIT_S):
        _write(base / DOCUMENT_NAME, empty_document())
        # The tickets the wiped queue named are gone: so are their turns.
        _write_priority(base / PRIORITY_DOCUMENT_NAME, frozenset())
        audit = {
            "event": "box_queue_reset",
            "reason": reason,
            "document": DOCUMENT_NAME,
        }
        atomic_write_json(base / "box-queue-reset.json", audit)


def rebind_owner(
    session_id: str,
    ticket: str | None,
    *,
    owner_pid: int,
    owner_created: str,
    now: float,
    snapshot_fn: Callable[[int], dict] | None = None,
    root: Path | None = None,
) -> str | None:
    """Point a live claim at a child process so a wrapper exit does not purge it."""

    def mutator(document: dict, high: set[str]) -> tuple[dict, dict]:
        current = _resolve_now(now)
        for entry in document["entries"]:
            if entry.get("session_id") != session_id:
                continue
            if ticket and entry.get("ticket") != ticket:
                continue
            if entry.get("state") != "claimed":
                continue
            entry["owner_pid"] = owner_pid
            entry["owner_created"] = owner_created
            entry["touched_at"] = current
            return {"version": VERSION, "entries": document["entries"]}, {
                "reason": None
            }
        return document, {"write": False, "reason": "box_claim_lost"}

    try:
        result = locked_update(mutator, now=now, snapshot_fn=snapshot_fn, root=root)
    except (TimeoutError, OSError):
        return "box_queue_unreadable"
    if result.get("unreadable"):
        return "box_queue_unreadable"
    return result.get("reason")
