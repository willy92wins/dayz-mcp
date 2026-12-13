"""One ``box_turn`` wait in fake seconds over a real queue in a temporary folder.

The clock of ``box_turn`` is replaced and the writes do not wait for the disk (``fsync``). The rest is real: the
queue document, its lock and, when a test asks for it, the command. Each ``sleep`` of the wait moves the clock,
runs what the test planned up to that moment and writes down the place this process has in the queue. ``faults``
makes the reads and writes of the document fail; what the test itself does with the queue is not affected.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time as real_time
from pathlib import Path
from typing import Callable, NamedTuple
from unittest.mock import patch

from dayz_mcp import box_turn, shared_box_queue as queue

FREE_NAMES: list[dict] = [{"known": True, "processes": []}]
FREE_UDP: dict = {"known": True, "holders": []}
DAYZ_NAMES: list[dict] = [
    {"known": True, "processes": []},
    {"known": True, "processes": [{"pid": 4242, "name": "DayZDiag_x64.exe"}]},
]
DAYZ_UDP: dict = {"known": True, "holders": [{"port": 2302, "pid": 4242, "name": "DayZDiag_x64.exe"}]}
UNNAMED_UDP: dict = {
    "known": True,
    # The pid must be alive: a nameless row whose pid is gone is a stale socket
    # table entry and does not occupy (CAJA-INFRA 2026-12-07). This process is.
    "holders": [{"port": 5353, "pid": 900, "name": "svchost.exe"}, {"port": 2302, "pid": os.getpid(), "name": None}],
}
OTHER = "external:other"


class Place(NamedTuple):
    at: float
    position: int
    ticket: str
    state: str


class Clock:
    """Stands in for the ``time`` module inside ``box_turn``.

    Asking for the time costs a millisecond, so a loop that does not sleep still gets to its deadline.
    """

    def __init__(self) -> None:
        self.elapsed = 0.0
        self.on_sleep: Callable[[], None] = lambda: None

    def monotonic(self) -> float:
        self.elapsed += 0.001
        return 5000.0 + self.elapsed

    @staticmethod
    def time() -> float:
        return real_time.time()

    def sleep(self, seconds: float) -> None:
        self.elapsed += max(0.0, seconds)
        self.on_sleep()


class Wait:
    """Use it as a context manager. Its probes say that the box is free until a test replaces them."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.clock.on_sleep = self._after_sleep
        self.names: Callable[[], list[dict]] = lambda: FREE_NAMES
        self.udp: Callable[[], dict] = lambda: FREE_UDP
        self.reserved: Callable[[], dict | None] = lambda: None
        self.faults: dict[str, Callable[[], object]] = {}
        self.places: list[Place] = []
        self._plans: list[tuple[float, Callable[[], None]]] = []
        self._mine = True
        self._stack = contextlib.ExitStack()

    def __enter__(self) -> "Wait":
        self.root = Path(self._stack.enter_context(tempfile.TemporaryDirectory()))
        self.document = self.root / queue.DOCUMENT_NAME
        self._stack.enter_context(patch.dict(os.environ, {"DAYZ_MCP_SHARED_ROOT": str(self.root)}))
        self._stack.enter_context(patch.object(os, "fsync", lambda _fd: None))
        self._stack.enter_context(patch.object(box_turn, "time", self.clock))
        self._stack.enter_context(patch.object(queue, "_read", self._wrap("read", queue._read)))
        self._stack.enter_context(patch.object(queue, "_write", self._wrap("write", queue._write)))
        self._stack.enter_context(patch.object(queue, "_Lock", self._wrap("lock", queue._Lock)))
        self._stack.callback(box_turn.clear_probe_hooks)
        box_turn.install_probe_hooks(
            names=lambda: self.names(), udp=lambda: self.udp(), reservation=lambda: self.reserved()
        )
        return self

    def __exit__(self, *error: object) -> None:
        self._stack.__exit__(*error)

    # --- what happens around the wait -----------------------------------------------------------------------

    def between(self, start: float, end: float | None) -> bool:
        return self.clock.elapsed >= start and (end is None or self.clock.elapsed < end)

    def plan(self, at: float, action: Callable[[], None]) -> None:
        self._plans.append((at, action))

    def other_waits(self) -> None:
        self._other(claim=False, done=False)

    def other_claims(self) -> None:
        self._other(claim=True, done=False)

    def other_leaves(self) -> None:
        self._other(claim=False, done=True)

    def drops_me(self) -> None:
        """What a reset of the queue does, or 120 s without refreshing the place."""

        others = [entry for entry in self.entries() if entry["session_id"] == OTHER]
        self.document.write_text(json.dumps({"version": queue.VERSION, "entries": others}), encoding="utf-8")

    def entries(self) -> list[dict]:
        """The document as it is on disk, without the lock and without the faults."""

        if not self.document.is_file():
            return []
        return json.loads(self.document.read_text(encoding="utf-8"))["entries"]

    def _other(self, *, claim: bool, done: bool) -> None:
        self._mine = False
        try:
            present = any(entry["session_id"] == OTHER for entry in self.entries())
            result = queue.touch(
                now=real_time.time(),
                session_id=OTHER,
                holder="other",
                purpose="two clients",
                instance="external",
                ticket="ticket-other" if present else None,
                new_ticket=None if present else "ticket-other",
                done=done,
                claim=claim,
                kind="external",
                root=self.root,
            )
        finally:
            self._mine = True
        if result.get("unreadable"):
            raise AssertionError("the other holder could not use the queue")

    def _after_sleep(self) -> None:
        due = [plan for plan in self._plans if plan[0] <= self.clock.elapsed]
        self._plans = [plan for plan in self._plans if plan[0] > self.clock.elapsed]
        for _at, action in due:
            action()
        for index, entry in enumerate(self.entries()):
            if entry["session_id"] != OTHER:
                self.places.append(Place(self.clock.elapsed, index + 1, entry["ticket"], entry["state"]))

    def _wrap(self, kind: str, real: Callable) -> Callable:
        def call(*args: object, **kwargs: object) -> object:
            if self._fault(kind) == "unreadable":
                return None
            result = real(*args, **kwargs)
            self._fault(f"{kind} done")
            return result

        return call

    def _fault(self, kind: str) -> object:
        fault = self.faults.get(kind)
        outcome = fault() if fault is not None and self._mine else None
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    # --- the wait -------------------------------------------------------------------------------------------

    def turn(self, *, wait_s: float = 600.0, command: list[str] | None = None) -> box_turn.Turn:
        return box_turn.Turn("wait", "me", wait_s, command or ["not-started"])

    def main(self, command: list[str], *, wait_s: float = 600.0) -> tuple[int, dict]:
        """``python -m dayz_mcp.box_turn run``: its exit code and its last line."""

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = box_turn.main(
                ["run", "--purpose", "wait", "--holder", "me", "--wait-s", str(wait_s), "--", *command]
            )
        return code, json.loads(stderr.getvalue().strip().split("\n")[-1])


# --- how each read can fail -----------------------------------------------------------------------------------------


def refused() -> PermissionError:
    return PermissionError(13, "The process cannot access the file because it is being used by another process")


def answer(value: object) -> object:
    if isinstance(value, BaseException):
        raise value
    return value


def break_names(wait: Wait, broken: object, during: Callable[[], bool]) -> None:
    good = wait.names
    wait.names = lambda: answer(broken) if during() else good()


def break_udp(wait: Wait, broken: object, during: Callable[[], bool]) -> None:
    good = wait.udp
    wait.udp = lambda: answer(broken) if during() else good()


def break_queue(wait: Wait, kind: str, make: Callable[[], object], during: Callable[[], bool]) -> None:
    wait.faults[kind] = lambda: make() if during() else None


Fault = Callable[[Wait, Callable[[], bool]], None]

# What the last line calls each failure, and how to cause it while ``during()`` is true.
SCANS: dict[str, tuple[str, Fault]] = {
    "the process list is not known": (
        "dayz_processes",
        lambda wait, during: break_names(wait, [{"known": False, "processes": []}], during),
    ),
    "one of the two process lists is not a list": (
        "dayz_processes",
        lambda wait, during: break_names(wait, [*FREE_NAMES, {"known": True, "processes": None}], during),
    ),
    "the process list cannot be asked for": (
        "dayz_processes",
        lambda wait, during: break_names(wait, refused(), during),
    ),
    "the UDP table is not known": (
        "udp_ports",
        lambda wait, during: break_udp(wait, {"known": False, "holders": []}, during),
    ),
    "the UDP table is not a table": (
        "udp_ports",
        lambda wait, during: break_udp(wait, {"known": True, "holders": [7]}, during),
    ),
    "the UDP table cannot be asked for": ("udp_ports", lambda wait, during: break_udp(wait, refused(), during)),
    "a UDP port of a process without a name": ("udp_holder", lambda wait, during: break_udp(wait, UNNAMED_UDP, during)),
}
QUEUE: dict[str, tuple[str, Fault]] = {
    "the queue cannot be read": (
        "box_queue",
        lambda wait, during: break_queue(wait, "read", lambda: "unreadable", during),
    ),
    "the queue cannot be written": ("box_queue", lambda wait, during: break_queue(wait, "write", refused, during)),
    "the temporary file of the queue changed": (
        "box_queue",
        lambda wait, during: break_queue(wait, "write", lambda: RuntimeError("atomic_temporary_changed"), during),
    ),
    "the queue is written and the write still fails": (
        "box_queue",
        lambda wait, during: break_queue(
            wait, "write done", lambda: RuntimeError("atomic_replace_identity_mismatch"), during
        ),
    ),
    "the lock of the queue does not come": (
        "box_queue",
        lambda wait, during: break_queue(wait, "lock", lambda: TimeoutError("box_queue_lock_timeout"), during),
    ),
}
