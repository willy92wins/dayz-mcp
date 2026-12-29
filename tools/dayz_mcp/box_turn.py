"""One external turn on the shared DayZ box.

``python -m dayz_mcp.box_turn`` does not open an MCP client, does not read a
keyfile and does not start a daemon. It joins ``shared_box_queue`` and reads
the same probes the daemon already uses.

Probes, in production:

- DayZ by image name: ``orphan_guard.snapshot_retail_processes`` and
  ``orphan_guard.snapshot_processes_by_name`` (diag and dedicated server).
- DayZ by UDP holder: ``orphan_guard.snapshot_udp_port_holders``. A name in
  the DayZ image set occupies the box. A holder with no image name whose pid
  is alive (or unknown) is a read that failed: ``status`` calls it
  ``scan_unknown`` and still occupies, and the wait keeps its place and looks
  again. A holder with no image name and a dead pid is stale: the socket table
  kept an endpoint nobody owns, and it is ignored (CAJA-INFRA 2026-12-07).
  TCP listeners are not consulted.
- ``box_reservation.current_reservation`` (``m1.espera``).
- The shared queue (``shared_box_queue.read_view``).

Tests do not reach these probes through the environment. A test process
installs callables with ``install_probe_hooks`` (see
``tests/box_turn_driver.py``). Environment variables cannot hide a live DayZ
or ``m1.espera``.

When a new file in the shared root lands in an app's private copy,
``run`` and ``status --json`` refuse with ``private_queue_copy`` (exit code
76): the queue this process sees is private to an app, and the turn would
exclude nobody. When the shared root cannot be resolved or the probe cannot
verify where a new file lands, ``run`` and ``status --json`` fail closed with
``unreadable`` (exit code 70, ``"read": "box_queue"``). Run the same command
from outside the app, for example through WMI: ``Invoke-CimMethod -ClassName
Win32_Process -MethodName Create -Arguments @{CommandLine='"<python>" -m
dayz_mcp.box_turn run --purpose <purpose> -- <command>';
CurrentDirectory='<dir>'}``, as ``docs/INSTALL.md`` explains ("Files created
from the app's shells").
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

from dayz_mcp import app_virtualization, box_reservation, orphan_guard, shared_box_queue


# Same image set process_lifecycle uses for a UDP holder (process_lifecycle.py:119).
_DAYZ_IMAGES = frozenset(
    {
        "dayzdiag_x64.exe",
        "dayzserver_x64.exe",
        "dayz_x64.exe",
        "dayz_be.exe",
        "dayzserver",
    }
)
_POLL_S = 0.2
# The seconds in a row of failed passes after which the wait ends.
_FAILED_S = shared_box_queue.FAILED_READS_S
_REFRESH_S = 0.5
_DEFAULT_WAIT_S = 600.0
_CHILD_STOP_S = 5.0
PRIVATE_QUEUE_EXIT = 76

NameHook = Callable[[], list[dict]]
UdpHook = Callable[[], dict]
ReservationHook = Callable[[], dict | None]

_name_hook: NameHook | None = None
_udp_hook: UdpHook | None = None
_reservation_hook: ReservationHook | None = None


def install_probe_hooks(
    *,
    names: NameHook,
    udp: UdpHook,
    reservation: ReservationHook,
) -> None:
    """Replace the three read-only probes. Tests only. Not read from the environment."""

    global _name_hook, _udp_hook, _reservation_hook
    _name_hook = names
    _udp_hook = udp
    _reservation_hook = reservation


def clear_probe_hooks() -> None:
    global _name_hook, _udp_hook, _reservation_hook
    _name_hook = None
    _udp_hook = None
    _reservation_hook = None


def _emit(kind: str, code: int, read: str | None = None) -> int:
    body: dict[str, object] = {"box_turn": kind, "exit": code}
    if read is not None:
        body["read"] = read
    sys.stderr.write("\n")
    print(
        json.dumps(body, ensure_ascii=False),
        file=sys.stderr,
        flush=True,
    )
    return code


def _private_queue_location(root: Path) -> Path | None:
    """Where a new file of the shared root lands, or None when it is the root.

    A root that does not exist yet, or that exists only in an app's private
    copy, passes for the same folder; the closest folder of the root that
    exists tells instead, because the queue creates the root under it.
    """

    location = app_virtualization.private_copy_location(root)
    if location is not None:
        return location
    ancestor = root.parent
    while not ancestor.is_dir():
        if ancestor.parent == ancestor:
            if os.name != "nt":
                return None
            raise app_virtualization.PrivateCopyCheckError(
                f"no existing ancestor directory for {root}"
            )
        ancestor = ancestor.parent
    return app_virtualization.private_copy_location(ancestor)


def _private_queue_refusal() -> int | None:
    try:
        root = shared_box_queue.queue_root()
        location = _private_queue_location(root)
    except Exception:
        sys.stderr.write(
            "box_turn: cannot verify whether the shared queue root is a "
            "private copy of an app; refusing to continue.\n"
        )
        return _emit("unreadable", 70, "box_queue")
    if location is None:
        return None
    sys.stderr.write(
        "box_turn: the queue this process sees is private to an app; "
        "the turn would exclude nobody.\n"
        "Run the same command from outside the app, as docs/INSTALL.md "
        'explains ("Files created from the app\'s shells").\n'
    )
    return _emit("private_queue_copy", PRIVATE_QUEUE_EXIT)


def _name_snapshots() -> list[dict]:
    if _name_hook is not None:
        return _name_hook()
    diag_names = ["DayZDiag_x64.exe", "DayZServer_x64.exe"]
    if os.name != "nt":
        diag_names.append("DayZServer")
    return [
        orphan_guard.snapshot_retail_processes(),
        orphan_guard.snapshot_processes_by_name(diag_names),
    ]


def _udp_snapshot() -> dict:
    if _udp_hook is not None:
        return _udp_hook()
    return orphan_guard.snapshot_udp_port_holders()


def _reservation() -> dict | None:
    if _reservation_hook is not None:
        return _reservation_hook()
    return box_reservation.current_reservation()


def _name_reason(snapshot: dict) -> str | None:
    if snapshot.get("known") is not True:
        return "scan_unknown"
    processes = snapshot.get("processes")
    if not isinstance(processes, list):
        return "scan_unknown"
    if processes:
        return "dayz"
    return None


def _pid_alive(pid: int) -> bool:
    """Whether the pid of a nameless UDP holder still exists. Fail-closed: an
    access error reads as alive, so an unknown holder keeps occupying."""

    return orphan_guard.is_pid_alive(pid)


def _udp_scan(snapshot: dict) -> tuple[bool, str | None]:
    """What the UDP table shows: a DayZ image, and the read that failed, if any."""

    holders = snapshot.get("holders")
    if snapshot.get("known") is not True or not isinstance(holders, list):
        return False, "udp_ports"
    dayz = False
    unnamed = False
    for row in holders:
        if not isinstance(row, dict):
            return dayz, "udp_ports"
        name = row.get("name")
        if isinstance(name, str) and name.casefold() in _DAYZ_IMAGES:
            dayz = True
        elif name is None:
            pid = row.get("pid")
            if (
                isinstance(pid, int)
                and not isinstance(pid, bool)
                and not _pid_alive(pid)
            ):
                # A dead pid cannot be an engine: the socket table still lists
                # the endpoint, the process behind it is gone. This row used to
                # hold the whole box for ever (CAJA-INFRA 2026-12-07).
                continue
            unnamed = True
    return dayz, "udp_holder" if unnamed else None


def _udp_reason(snapshot: dict) -> str | None:
    """DayZ images occupy. An unnamed holder is indeterminate. TCP is absent."""

    dayz, failed = _udp_scan(snapshot)
    if failed is not None:
        return "scan_unknown"
    if dayz:
        return "dayz"
    return None


def probe_reason(
    name_snapshots: list[dict] | None = None,
    udp_snapshot: dict | None = None,
) -> str | None:
    """Physical reason, or None when the probes show a free box.

    ``scan_unknown`` wins over a DayZ image: an indeterminate scan is occupied
    even if another probe saw a name.
    """

    names = _name_snapshots() if name_snapshots is None else name_snapshots
    udp = _udp_snapshot() if udp_snapshot is None else udp_snapshot
    reasons = [_name_reason(item) for item in names]
    reasons.append(_udp_reason(udp))
    if "scan_unknown" in reasons:
        return "scan_unknown"
    if "dayz" in reasons:
        return "dayz"
    return None


def physical_reason() -> str | None:
    """Reservation, then the process probes. None means the hardware is free."""

    try:
        reservation = _reservation()
    except Exception:
        return "box_reserved"
    if reservation is not None:
        return "box_reserved"
    return probe_reason()


def _view() -> dict:
    try:
        return shared_box_queue.read_view(
            now=time.time(), session_id="", write_purge=False
        )
    except shared_box_queue.QueueUnreadable:
        return {"unreadable": True, "queue": []}


def collect_status() -> dict:
    """``occupied``, ``reason``, ``holder`` and ``queue`` for ``status --json``."""

    view = _view()
    if view.get("unreadable"):
        return {
            "occupied": True,
            "reason": "box_queue_unreadable",
            "holder": None,
            "queue": [],
        }
    queue = view.get("queue")
    if not isinstance(queue, list):
        queue = []
    reason = physical_reason()
    holder = None
    entries = view.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("state") == "claimed":
                holder = entry.get("holder")
                if reason is None:
                    reason = "box_claimed"
                break
        if reason is None and (view.get("occupies") is True or entries):
            head = entries[0] if entries and isinstance(entries[0], dict) else None
            if head is not None:
                holder = head.get("holder")
            reason = "box_queue_ahead"
    return {
        "occupied": reason is not None,
        "reason": reason,
        "holder": holder,
        "queue": queue,
    }


class Turn:
    def __init__(self, purpose: str, holder: str, wait_s: float, command: list[str]) -> None:
        self.purpose = purpose
        self.holder = holder
        self.wait_s = wait_s
        self.command = command
        # Unique: a process that was killed can have left a place in the queue, and Windows can use its pid again.
        self.session_id = f"external:{os.getpid()}:{uuid.uuid4().hex}"
        self.ticket: str | None = None
        # The read of the last failed pass of the wait. ``run`` prints it.
        self.last_read: str | None = None

    def _touch(self, *, claim: bool, done: bool = False) -> dict:
        return shared_box_queue.touch(
            now=time.time(),
            session_id=self.session_id,
            holder=self.holder,
            purpose=self.purpose,
            instance="external",
            ticket=self.ticket,
            new_ticket=None if self.ticket or done else str(uuid.uuid4()),
            done=done,
            claim=claim,
            kind="external",
        )

    def _remember(self, result: dict) -> dict:
        response = result.get("response")
        if not isinstance(response, dict):
            return {}
        if response.get("box_wait_error") == "box_ticket_invalid":
            # The queue dropped the place. The caller joins again.
            return response
        ticket = response.get("box_ticket")
        if isinstance(ticket, str) and ticket:
            self.ticket = ticket
        return response

    def _leave(self) -> None:
        """Drop the place.

        A write that fails leaves it: this process ends, and the next reader of the queue drops it as departed.
        """

        if self.ticket is None:
            return
        try:
            self._touch(claim=False, done=True)
        except Exception:
            return

    def _unreadable(self, result: dict, response: dict) -> bool:
        if result.get("unreadable"):
            return True
        return response.get("box_wait_error") == "box_queue_unreadable"

    def _own_entry(self, entries: list[dict]) -> dict | None:
        """The first entry of this turn. A write that failed can have reached the disk, so only the document knows."""

        for entry in entries:
            if entry["session_id"] == self.session_id:
                return entry
        return None

    def _gate(self) -> tuple[str, str | None]:
        """One look at the box: ``free``, ``busy`` or ``failed``, and the read that failed.

        A read that fails is not the end of the wait. While another entry or a
        DayZ holds the box the other reads do not count, so a failed one is not
        named. Only a free look can become a claim.
        """

        view = _view()
        if view.get("unreadable"):
            return "failed", "box_queue"
        entries = view.get("entries") or []
        own = self._own_entry(entries)
        if own is not None:
            self.ticket = own["ticket"]
        if entries and (self.ticket is None or entries[0]["ticket"] != self.ticket):
            return "busy", None

        try:
            if _reservation() is not None:
                return "busy", None
        except Exception:
            return "busy", None

        try:
            names = [_name_reason(snapshot) for snapshot in _name_snapshots()]
        except Exception:
            names = ["scan_unknown"]
        try:
            udp_dayz, udp_failed = _udp_scan(_udp_snapshot())
        except Exception:
            udp_dayz, udp_failed = False, "udp_ports"
        if "dayz" in names or udp_dayz:
            return "busy", None
        if "scan_unknown" in names:
            return "failed", "dayz_processes"
        if udp_failed is not None:
            return "failed", udp_failed
        return "free", None

    def wait_turn(self) -> str | None:
        """Wait until this process can start the command.

        Returns ``None`` to start it, ``wait_expired`` when the wait is over and
        ``unreadable`` when the reads kept failing or none of them ever worked.
        A failed pass keeps its ticket and looks again; only a free look whose
        answer is claimed starts the command. ``last_read`` names the read of
        the last failed pass.
        """

        deadline = time.monotonic() + self.wait_s
        failed_since: float | None = None
        any_good = False
        while True:
            try:
                look, read = self._gate()
            except Exception:
                look, read = "failed", "box_queue"
            response: dict = {}
            try:
                result = self._touch(claim=look == "free")
            except Exception:
                look, read = "failed", "box_queue"
            else:
                response = self._remember(result)
                if self._unreadable(result, response):
                    look, read = "failed", "box_queue"
                elif response.get("box_wait_error") == "box_ticket_invalid":
                    # The queue dropped the place: join again at the end.
                    self.ticket = None
            self.last_read = read if look == "failed" else None
            now = time.monotonic()
            if look == "free" and response.get("box_claimed") is True and now < deadline:
                return None
            if look == "failed":
                if failed_since is None:
                    failed_since = now
                if now - failed_since >= _FAILED_S:
                    self._leave()
                    return "unreadable"
            else:
                failed_since = None
                any_good = True
            if now >= deadline:
                self._leave()
                return "wait_expired" if any_good else "unreadable"
            time.sleep(min(_POLL_S, max(0.0, deadline - now)))

    def _attach_child(self, child: subprocess.Popen) -> None:
        """Keep the claim on the live child if the wrapper later exits. After a failure the next refresh tries again."""

        pid = getattr(child, "pid", None)
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return
        try:
            snap = shared_box_queue.default_snapshot(pid)
        except Exception:
            return
        created = snap.get("creation_time_utc") if isinstance(snap, dict) else None
        if not isinstance(created, str) or not created:
            return
        try:
            shared_box_queue.rebind_owner(
                self.session_id,
                self.ticket,
                owner_pid=pid,
                owner_created=created,
                now=time.time(),
            )
        except Exception:
            return

    def _popen(self) -> subprocess.Popen:
        """Foreground command. stdin, stdout and stderr stay the parent's.

        ``CREATE_BREAKAWAY_FROM_JOB`` lets a hard kill of this process leave
        the child running (F3-neg4) without detaching it from the console.
        """

        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_BREAKAWAY_FROM_JOB
        try:
            return subprocess.Popen(self.command, creationflags=flags)
        except OSError:
            if flags == 0:
                raise
            return subprocess.Popen(self.command)

    def _stop_child(self, child: subprocess.Popen) -> None:
        """Stop a command that survived the interrupt, then wait a bounded time."""

        if child.poll() is not None:
            return
        try:
            child.send_signal(signal.SIGTERM)
        except OSError:
            try:
                child.terminate()
            except OSError:
                return
        deadline = time.monotonic() + _CHILD_STOP_S
        while child.poll() is None and time.monotonic() < deadline:
            try:
                child.wait(timeout=0.2)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                continue

    def _refresh(self, child: subprocess.Popen) -> bool:
        """One pass over the queue while the command runs: first the look, then the write.

        False when another one has the turn. A pass that fails changes nothing:
        the command goes on and the next pass tries again.
        """

        try:
            view = _view()
            if view.get("unreadable"):
                return True
            entries = view["entries"]
            own = self._own_entry(entries)
            self.ticket = own["ticket"] if own is not None else None
            if entries and entries[0] is not own and entries[0]["state"] == "claimed":
                return False
            self._remember(self._touch(claim=True))
            if own is None or own["owner_pid"] != child.pid:
                self._attach_child(child)
        except Exception:
            pass
        return True

    def _refresh_while(self, child: subprocess.Popen) -> int | None:
        """The exit code of the command, or None when another one has the turn and the command is alive."""

        while True:
            try:
                return child.wait(timeout=_REFRESH_S)
            except subprocess.TimeoutExpired:
                if not self._refresh(child) and child.poll() is None:
                    return None
            except KeyboardInterrupt:
                # Ctrl+C on this console reaches a foreground child. If it is
                # still alive, stop it and wait. A child that will not die
                # keeps the claim: the departed-owner purge is the backstop,
                # and the box must not read free underneath it.
                self._stop_child(child)
                if child.poll() is None:
                    raise
                code = child.returncode
                return int(code if code is not None else 1)

    def run(self) -> int:
        refused = _private_queue_refusal()
        if refused is not None:
            return refused
        failed = self.wait_turn()
        if failed == "wait_expired":
            return _emit("wait_expired", 75, self.last_read)
        if failed is not None:
            return _emit("unreadable", 70, self.last_read)
        child: subprocess.Popen | None = None
        code: int | None = None
        try:
            try:
                child = self._popen()
            except OSError:
                return _emit("unreadable", 70)
            self._attach_child(child)
            code = self._refresh_while(child)
        finally:
            if child is not None and child.poll() is None:
                self._stop_child(child)
            if child is None or child.poll() is not None:
                self._leave()
        if code is None:
            return _emit("claim_lost", 70)
        return _emit("ran", int(code))


def _parse_run(args: list[str]) -> tuple[Turn | None, int | None]:
    purpose: str | None = None
    holder = "external"
    wait_s = _DEFAULT_WAIT_S
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            command = args[index + 1 :]
            if purpose is None or not purpose.strip() or not holder.strip():
                return None, 2
            if not command:
                return None, 2
            if isinstance(wait_s, bool) or not math.isfinite(wait_s) or wait_s <= 0:
                return None, 2
            return Turn(purpose.strip(), holder.strip(), float(wait_s), command), None
        if token in {"--purpose", "--holder", "--wait-s"}:
            if index + 1 >= len(args):
                return None, 2
            value = args[index + 1]
            index += 2
            if token == "--purpose":
                purpose = value
            elif token == "--holder":
                holder = value
            else:
                try:
                    wait_s = float(value)
                except ValueError:
                    return None, 2
            continue
        return None, 2
    return None, 2


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _emit("bad_args", 2)
    if args[0] == "status":
        if args[1:] != ["--json"]:
            return _emit("bad_args", 2)
        refused = _private_queue_refusal()
        if refused is not None:
            return refused
        json.dump(collect_status(), sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    if args[0] != "run":
        return _emit("bad_args", 2)
    turn, bad = _parse_run(args[1:])
    if turn is None or bad is not None:
        return _emit("bad_args", 2)
    return turn.run()


if __name__ == "__main__":
    sys.exit(main())
