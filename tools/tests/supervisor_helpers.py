from __future__ import annotations

import json
import queue
import threading
import time

from dayz_mcp.mcp_supervisor import RELOAD_TOOL_NAME


DEADLINE_S = 5.0


def _wait_for_the_reload_to_end() -> None:
    """Its answer goes out a little before the end."""
    for thread in threading.enumerate():
        if thread.name == "dayz-mcp-recycle":
            thread.join(DEADLINE_S)


class _RefusingThreading:
    """threading as mcp_supervisor sees it, where the thread of that name cannot start."""

    def __init__(self, refused: str) -> None:
        self._refused = refused

    def __getattr__(self, name: str) -> object:
        return getattr(threading, name)

    def Thread(self, *, target, args=(), daemon=None, name=None) -> threading.Thread:  # noqa: N802
        thread = threading.Thread(target=target, args=args, daemon=daemon, name=name)
        if name == self._refused:

            def refuse() -> None:
                raise RuntimeError("can't start new thread")

            thread.start = refuse  # type: ignore[method-assign]
        return thread


class _BlockingLines:
    """A stdout the pump can readline() on, fed by the test thread."""

    def __init__(self) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue()

    def push(self, raw: bytes) -> None:
        self._queue.put(raw)

    def close(self) -> None:
        self._queue.put(None)

    def readline(self) -> bytes:
        item = self._queue.get()
        return b"" if item is None else item


class _CapturingStdin:
    def __init__(self, worker: "FakeWorker") -> None:
        self._worker = worker
        self.closed = False

    def write(self, raw: bytes) -> None:
        if self.closed:
            raise ValueError("write to closed stdin")
        self._worker.record(raw)

    def flush(self) -> None:
        return

    def close(self) -> None:
        self.closed = True
        self._worker.stdin_closed.set()


class FakeWorker:
    """A worker process double: records what it is sent, emits what the test says.

    auto_answer replies to the two requests the supervisor issues on its own behalf --
    the initialize replay and the lease heartbeat -- because a recycle cannot complete
    without them and every test that is not about them wants them out of the way.
    """

    def __init__(self, pid: int, *, auto_answer: bool = True, exit_on_stdin_close: bool = True) -> None:
        self.pid = pid
        self.stdout = _BlockingLines()
        self.stdin = _CapturingStdin(self)
        self.sent: list[dict] = []
        self.raw_sent: list[bytes] = []
        self.stdin_closed = threading.Event()
        self.killed = False
        self._auto_answer = auto_answer
        self._exit_on_stdin_close = exit_on_stdin_close
        self._lock = threading.Lock()

    # -- the WorkerProcess slice ---------------------------------------------
    def poll(self) -> int | None:
        return 0 if self.stdin_closed.is_set() and self._exit_on_stdin_close else None

    def wait(self, timeout: float | None = None) -> int:
        if self._exit_on_stdin_close and self.stdin_closed.wait(timeout or 0.0):
            self.stdout.close()
            return 0
        import subprocess

        raise subprocess.TimeoutExpired("worker", timeout or 0.0)

    def kill(self) -> None:
        self.killed = True
        self.stdin_closed.set()
        self.stdout.close()

    # -- test helpers ---------------------------------------------------------
    def record(self, raw: bytes) -> None:
        with self._lock:
            self.raw_sent.append(raw)
            try:
                message = json.loads(raw)
            except ValueError:
                return
            self.sent.append(message)
        if not self._auto_answer:
            return
        ident = message.get("id")
        if isinstance(ident, str) and ident.startswith("__dayz_mcp_supervisor_"):
            # Replay, heartbeat, and the status read used to annotate a
            # synthesized result. {"ok": True} is not an active lease.
            self.answer(ident, {"ok": True})

    def answer(self, ident: object, result: object) -> None:
        self.stdout.push((json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}) + "\n").encode("utf-8"))

    def answer_error(self, ident: object, error: object) -> None:
        self.stdout.push((json.dumps({"jsonrpc": "2.0", "id": ident, "error": error}) + "\n").encode("utf-8"))

    def push_raw(self, raw: bytes) -> None:
        self.stdout.push(raw)

    def wait_for_sent(self, predicate, timeout: float = DEADLINE_S) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for message in self.sent:
                    if predicate(message):
                        return message
            time.sleep(0.005)
        raise AssertionError(f"worker {self.pid} never received a matching message: {self.sent}")


class _HostStream:
    def __init__(self) -> None:
        self.lines: list[bytes] = []
        self._lock = threading.Lock()
        self._arrived = threading.Condition(self._lock)

    def write(self, raw: bytes) -> None:
        with self._arrived:
            self.lines.append(raw)
            self._arrived.notify_all()

    def flush(self) -> None:
        return

    def wait_for(self, predicate, timeout: float = DEADLINE_S) -> dict:
        deadline = time.monotonic() + timeout
        with self._arrived:
            while True:
                for raw in self.lines:
                    try:
                        message = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and predicate(message):
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"host never saw a matching message: {self.lines}")
                self._arrived.wait(timeout=min(remaining, 0.1))

    def messages(self) -> list[dict]:
        out = []
        with self._lock:
            for raw in self.lines:
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    continue
        return out


def reload_call(ident: object = 7) -> bytes:
    return (
        json.dumps(
            {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
             "params": {"name": RELOAD_TOOL_NAME, "arguments": {}}}
        ) + "\n"
    ).encode("utf-8")


def result_text(message: dict) -> dict:
    content = message.get("result", {}).get("content", [])
    return json.loads(content[0]["text"]) if content else {}
