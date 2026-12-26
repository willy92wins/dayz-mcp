"""Own the host's stdio and forward it to a worker that can be replaced in place.

An MCP server process imports its tool modules once, so a fix applied to those modules
is not served until a NEW process serves it. The shape that fixes it, accredited by the
spike of 2026-09-09 (reviews/council-mcpreload-2026-09-09/SPIKE-RESULT.md, 14/14): the
process that writes to the host is not the process being replaced. The response bytes
are in this process's hands before anything is killed, and admission is the exact set of
forwarded ids rather than a snapshot of "looks idle".

Two measured facts shape what is here and what is deliberately absent:

  - Forwarding by lines is fine. The spike measured 32 MB in 15.63 s through a
    supervisor and concluded a production one needs length framing. The control it did
    not run says otherwise: the same payload WITHOUT a supervisor takes 12.154 s against
    12.543 s with it, so the curve belongs to the MCP SDK at both ends and the
    supervisor's share is 3%. Line forwarding stays; the bytes are relayed verbatim
    rather than re-serialised, which is both simpler and cheaper than what the spike did.
  - Popen.pid is not the pid that serves. Launched from a venv, Popen returns the venv
    redirector and the real interpreter is its child. Nothing here treats that number as
    a handle to the serving process: it is reported as launcher_pid, and termination
    goes through the process TREE.

A generation whose transport dies is not left to swallow requests. EOF on its
stdout outside a planned retirement, or a failed write into its stdin, marks the
generation failed under the state lock: its pending requests are detached and
answered exactly once -- a tools/call with an isError result whose payload says
the completion is unknown, anything else with a JSON-RPC -32603 error -- and
further admission into that generation is refused. The supervisor's own reserved
requests fail internally and are never answered to the host. server_reload is the way out:
it retires the failed generation and replays the handshake into a replacement.
Interrupted calls are never retried on the caller's behalf; their effects may
already have reached the daemon.

The lease is carried by dayz_mcp.session_handoff, whose contract the rehearsal of
2026-09-10 fixed (REHEARSAL-LEASE.md, 34/34). This module never reads the token: it
hands the carrier PATH to each worker generation and lets the worker write and consume
it, which also covers a worker that dies unplanned. A recycle renews the lease for the
same reason through the worker, which names its token itself and answers only how it went.

A worker that has had no host line, no answer, no call in flight and no request of its
own waiting on the host for the idle timeout is retired, and the next host line starts
a new one and replays the handshake into it, as a recycle does. A host that keeps the
stdin of a finished thread open then holds this process alone, not the worker too
(inbox d345). A request of the worker's that the host never answers keeps it, as every
worker was kept before: the SDK says nothing when its own wait for that answer times
out (review F8 of #255). The session's identity crosses the gap as it crosses a
recycle. The lease does not have to: only a call renews it (SESSION_TTL_S), and
run_supervisor sets no idle timeout shorter than it lasts after the last one
(server.MIN_IDLE_RETIREMENT_S), so it has run out before the worker is retired.

A 2026-07-28 (modern stateless) client never sends ``initialize``. Each of its requests
says in ``params._meta`` which version it speaks and who it is, so a new worker can serve
it with nothing replayed. What takes the place of the replay is the request such a client
starts with, ``server/discover``, sent with the ``_meta`` of the last one in that version:
its answer says that the worker is up, and an error, a dead transport or silence is a
handshake that failed. A host that sent ``initialize``, also after a ``server/discover``
that took too long, gets the replay.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from dayz_mcp.instance_context import host_config_code


# Reserved ids the supervisor sends on its own behalf. The host never issued them, so
# their responses are swallowed rather than forwarded: a client that sees a response it
# has no pending request for logs it as a protocol fault, which the spike hit.
REPLAY_ID = "__dayz_mcp_supervisor_replay__"
STATUS_ID = "__dayz_mcp_supervisor_status__"
_RESERVED_IDS = frozenset({REPLAY_ID, STATUS_ID})
_OBSERVE_PREFIX = "__dayz_mcp_supervisor_obs_"


def _is_observe_id(ident: object) -> bool:
    return isinstance(ident, str) and ident.startswith(_OBSERVE_PREFIX)

RELOAD_TOOL_NAME = "server_reload"
_MODERN_PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
# The one that dual_era serves; it answers any other with an error that says so.
_MODERN_VERSION = "2026-07-28"
# The part of a 2026-07-28 _meta that is the same in every request of a session. The
# rest is one request's own: its progressToken, for one, must not be used again.
_MODERN_SESSION_KEYS = (
    _MODERN_PROTOCOL_VERSION_KEY,
    "io.modelcontextprotocol/clientInfo",
    "io.modelcontextprotocol/clientCapabilities",
)
RELOAD_TOOL = {
    "name": RELOAD_TOOL_NAME,
    "description": (
        "Replace the worker process so it serves the sources on disk now. Waits for "
        "calls in flight, renews the session lease and carries it across, and refuses "
        "rather than recycle while a call cannot be drained."
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}

# Nobody beats while a recycle waits, so each of its waits gets a ceiling far below
# SESSION_TTL_S (120 s), which starts again at the beat sent before it. The spike's recycle
# took 2.24 s with a call in flight; 30 s is generous for the drain.
DRAIN_TIMEOUT_S = 30.0
STDIN_CLOSE_GRACE_S = 5.0
# Bound for taskkill in terminate_tree before it falls back to process.kill().
TERMINATE_TREE_TIMEOUT_S = 10.0
# Worst case of Supervisor._retire: close stdin, wait, end the tree, wait again.
RETIRE_TIMEOUT_S = 2 * STDIN_CLOSE_GRACE_S + TERMINATE_TREE_TIMEOUT_S
# On a machine short of memory 13 of 367 starts took over 15 s, and one 38 s. Giving up on
# one of those does not spare the lease: the next call starts another worker while it runs,
# and the one given up on may have consumed the carrier. After the worst retirement this
# still leaves the lease 40 s.
REPLAY_TIMEOUT_S = 60.0
# The same wait after an idle retirement, when no lease is running out. It has an end
# because the thread that reads the host is the one waiting, and a worker hung at its start
# would hold it for good.
WAKE_TIMEOUT_S = 120.0
HEARTBEAT_TIMEOUT_S = 5.0
# Bound for the session_status the supervisor reads before it annotates a
# result it synthesized. A heartbeat receipt is not a TTL. Also for the renewal by a
# worker that a reload has just woken.
LEASE_STATUS_TIMEOUT_S = 1.0


class WorkerProcess(Protocol):
    """The slice of subprocess.Popen this module uses. Kept small so tests can stand in."""

    @property
    def stdin(self) -> object: ...

    @property
    def stdout(self) -> object: ...

    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def kill(self) -> None: ...


@dataclass
class _Generation:
    """One worker and the bookkeeping that belongs to it, not to the supervisor."""

    process: WorkerProcess
    number: int
    pump: threading.Thread | None = None
    inflight: dict[object, str] = field(default_factory=dict)
    # Terminal transport failure, decided under the supervisor's _state lock: no
    # further admission, no further forwarding for this generation.
    failed: bool = False
    failure_reason: str | None = None
    # Ids the failure path detached and answered; the pump swallows a late response
    # for one of these so the host never sees a second terminal answer.
    detached: set[object] = field(default_factory=set)
    # Bodies of reserved supervisor requests. The pump does not forward them.
    reserved_bodies: dict[object, dict] = field(default_factory=dict)
    # Lease id the worker process currently holds, from the freshest local
    # probe. It is never ownership proof on its own: a TTL requires the
    # status's own lease id to match the local id read around the status.
    local_lease_id: str | None = None
    expired_observe_ids: set[object] = field(default_factory=set)
    # Set before a planned retirement closes stdin, so the pump reads the EOF that
    # follows as the expected end and not as a transport failure, and forwards no
    # request of the worker's from then on (review F7 of #255).
    retired: bool = False
    # Ids of the requests this worker sent the host that the host has not answered.
    # They keep it from being retired for idleness, also one the worker's SDK gave up
    # waiting on, which it says nothing of (review F8 of #255).
    awaiting_host: set[object] = field(default_factory=set)
    # Code carried by an error answer to the replayed initialize, when it looked
    # like one. A start refusal is an answer, not a handshake.
    replay_error_reason: str | None = None
    # Same code, only when the refusal met a line after an idle retirement:
    # its worker_died answer carries it as start_refused.
    start_refused: str | None = None


def _answer_error_reason(message: dict) -> str | None:
    error = message.get("error")
    if not isinstance(error, dict):
        return None
    data = error.get("data")
    if not isinstance(data, dict):
        return None
    # A start refusal reason travels only when it is shaped like a code; free
    # text never does. One shape, shared with server and doctor.
    return host_config_code(data.get("reason"))


def _start_thread(thread: threading.Thread) -> None:
    """Start it, or raise OSError as a refused process does: both mean that there is no room."""
    try:
        thread.start()
    except (RuntimeError, MemoryError) as exc:
        raise OSError(errno.EAGAIN, str(exc)) from exc


def terminate_tree(process: WorkerProcess, *, log: Callable[[str], None]) -> None:
    """End the worker and anything it spawned.

    Killing Popen.pid alone is not enough from a venv: that pid is the redirector and
    the interpreter that holds the pipes is its child, which would survive as an orphan
    still owning stdio. taskkill walks the tree; elsewhere the process group does.
    """
    pid = process.pid
    if sys.platform == "win32":
        try:
            # Its output goes nowhere rather than to pipes: reading those takes two threads,
            # and a system short of memory refuses them.
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=TERMINATE_TREE_TIMEOUT_S,
            )
            return
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"taskkill failed for pid={pid}: {exc}")
    try:
        process.kill()
    except OSError as exc:
        log(f"kill failed for pid={pid}: {exc}")


class Supervisor:
    """Relay host <-> worker, publish server_reload, and replace the worker on demand."""

    def __init__(
        self,
        *,
        spawn: Callable[[], WorkerProcess],
        out_stream: object,
        log: Callable[[str], None],
        monotonic: Callable[[], float] = time.monotonic,
        drain_timeout_s: float = DRAIN_TIMEOUT_S,
        stdin_close_grace_s: float = STDIN_CLOSE_GRACE_S,
        replay_timeout_s: float = REPLAY_TIMEOUT_S,
        wake_timeout_s: float = WAKE_TIMEOUT_S,
        heartbeat_timeout_s: float = HEARTBEAT_TIMEOUT_S,
        lease_status_timeout_s: float = LEASE_STATUS_TIMEOUT_S,
        idle_timeout_s: float = 0.0,
    ) -> None:
        self._spawn = spawn
        self._out = out_stream
        self._log = log
        self._monotonic = monotonic
        self._drain_timeout_s = drain_timeout_s
        self._stdin_close_grace_s = stdin_close_grace_s
        self._replay_timeout_s = replay_timeout_s
        self._wake_timeout_s = wake_timeout_s
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._lease_status_timeout_s = lease_status_timeout_s
        # 0 keeps the worker for the life of the host, as before.
        self._idle_timeout_s = idle_timeout_s

        self._out_lock = threading.Lock()
        self._state = threading.Condition()
        self._current: _Generation | None = None
        self._generation = 0
        self._draining = False
        # The handshake, kept verbatim, so a replacement reaches the state the host
        # believes its server is in without the host being told to do it again.
        self._initialize_line: bytes | None = None
        self._initialized_line: bytes | None = None
        # What a 2026-07-28 host says of its session, from the last request that did.
        self._modern_meta: dict | None = None
        self._last_activity_s = self._monotonic()
        # parked: the worker was retired for idleness and none runs. parking: that
        # retirement is under way, and a host line waits for it before starting one.
        # routing: host lines being routed, which keep the worker from being retired.
        self._parked = False
        self._parking = False
        self._routing = 0
        self._stopped = threading.Event()

    # -- wire ------------------------------------------------------------------

    def _write_host(self, raw: bytes) -> None:
        with self._out_lock:
            self._out.write(raw if raw.endswith(b"\n") else raw + b"\n")
            self._out.flush()

    def _send_host(self, message: dict) -> None:
        self._write_host((json.dumps(message) + "\n").encode("utf-8"))

    def _send_worker(self, generation: _Generation, raw: bytes) -> bool:
        with self._state:
            if generation.failed:
                # The transport is known dead. Refuse rather than lose bytes into a
                # pipe that can no longer produce a response.
                return False
        try:
            generation.process.stdin.write(raw if raw.endswith(b"\n") else raw + b"\n")
            generation.process.stdin.flush()
        except (OSError, ValueError) as exc:
            self._log(f"worker generation={generation.number} write failed: {exc}")
            self._fail_generation(generation, "write_failed")
            return False
        return True

    def _fail_generation(self, generation: _Generation, reason: str) -> None:
        """Mark the transport dead, detach its pending requests, answer them once.

        Idempotent: whichever racer gets here first (EOF in the pump, a failed write)
        does the work, and later callers observe the flag and return. Detaching happens
        under the same lock hold that sets the flag, so a response that lost the race
        cannot be forwarded after the failure answer.
        """
        with self._state:
            if generation.failed:
                return
            generation.failed = True
            generation.failure_reason = reason
            pending = list(generation.inflight.items())
            generation.inflight.clear()
            generation.detached.update(ident for ident, _ in pending)
            self._state.notify_all()
        host_pending = [
            (ident, method)
            for ident, method in pending
            if ident not in _RESERVED_IDS and not _is_observe_id(ident)
        ]
        self._log(
            f"worker generation={generation.number} transport failed ({reason}); "
            f"detached {len(pending)} pending request(s), answered {len(host_pending)}"
        )
        for ident, method in host_pending:
            self._answer_worker_died(
                ident, method, generation.number, reason,
                start_refused=generation.start_refused,
            )

    def _worker_died_payload(
        self, generation_number: int, reason: str, *, start_refused: str | None = None
    ) -> dict:
        # completion is deliberately unknown: the call may or may not have reached the
        # daemon, so nothing here may invite an automatic retry.
        payload = {
            "error": "worker_died",
            "generation": generation_number,
            "reason": reason,
            "completion": "unknown",
        }
        if start_refused is not None:
            payload["start_refused"] = start_refused
        return payload

    def _answer_worker_died(
        self, ident: object, method: str | None, generation_number: int, reason: str,
        *, start_refused: str | None = None,
    ) -> None:
        """Give one host request the terminal answer its dead transport owes it.

        A tools/call gets the tool-shaped isError result the host expects from a call;
        any other request method gets a JSON-RPC error, because a tools/call result
        would not be a valid answer to an initialize or a tools/list.
        """
        payload = self._worker_died_payload(
            generation_number, reason, start_refused=start_refused
        )
        if method == "tools/call":
            self._reply(ident, payload, is_error=True)
            return
        self._send_host(
            {
                "jsonrpc": "2.0",
                "id": ident,
                "error": {
                    "code": -32603,  # JSON-RPC internal error
                    "message": "worker transport failed; request completion is unknown",
                    "data": payload,
                },
            }
        )

    # -- worker lifecycle ------------------------------------------------------

    def start_worker(self) -> _Generation:
        number = self._generation + 1
        generation: _Generation | None = None
        spawned = threading.Event()

        def pump() -> None:
            spawned.wait()
            if generation is not None:
                self._pump_worker(generation)

        reader = threading.Thread(target=pump, daemon=True, name=f"dayz-mcp-pump-{number}")
        # The thread goes first. Refused once the process runs, it would leave a worker that
        # nobody reads, and that takes the session's lease away with it.
        _start_thread(reader)
        try:
            process = self._spawn()
            generation = _Generation(process=process, number=number, pump=reader)
        except MemoryError as exc:
            # Popen takes the buffers of the pipes before it creates the process.
            raise OSError(errno.ENOMEM, "no memory for the worker's pipes") from exc
        finally:
            spawned.set()
        self._generation = number
        with self._state:
            self._current = generation
            # A worker runs again, whoever started it: the next host line must not
            # start another (review F3 of #255).
            self._parked = False
        self._log(
            f"worker generation={generation.number} launcher_pid={process.pid} "
            "(launcher, not necessarily the serving interpreter)"
        )
        return generation

    def _pump_worker(self, generation: _Generation) -> None:
        """Forward worker -> host and retire ids from the admission set as they answer.

        The bytes are relayed as they arrived. Parsing happens to read the id and to see
        a tools/list result worth amending; it never becomes the thing that is written,
        so a response cannot be reshaped by a round-trip through this process.
        """
        stdout = generation.process.stdout
        for raw in iter(stdout.readline, b""):
            if not raw.strip():
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                # Not JSON: not ours to interpret. Pass it through unchanged.
                self._write_host(raw)
                continue
            if not isinstance(message, dict):
                self._write_host(raw)
                continue

            ident = message.get("id")
            is_response = ident is not None and "method" not in message
            if is_response:
                with self._state:
                    # An answer is activity too: idle time counts from the end of a call.
                    self._last_activity_s = self._monotonic()
                    generation.inflight.pop(ident, None)
                    superseded = ident in generation.detached
                    observe = _is_observe_id(ident)
                    if observe and ident in generation.expired_observe_ids:
                        generation.reserved_bodies.pop(ident, None)
                    elif (ident in _RESERVED_IDS or observe) and isinstance(message, dict):
                        generation.reserved_bodies[ident] = message
                    self._state.notify_all()
                if superseded:
                    # A terminal failure already answered this request; relaying this
                    # late response would give the host a second terminal answer.
                    continue
                if ident in _RESERVED_IDS or _is_observe_id(ident):
                    # The supervisor asked for this, not the host. Forwarding it makes
                    # the client log a response with no pending request.
                    continue
                amended = self._amend_tools_list(message)
                if amended is not None:
                    self._send_host(amended)
                    continue
            elif ident is not None:
                # A request of the worker's own. Counted before the host can answer it,
                # and not forwarded once the worker is being retired: the answer would
                # reach the next one.
                with self._state:
                    retiring = generation.retired
                    if not retiring:
                        generation.awaiting_host.add(ident)
                if retiring:
                    self._log(
                        f"worker generation={generation.number} sent a request while "
                        "being retired; not forwarded"
                    )
                    continue
            self._write_host(raw)
        with self._state:
            retired = generation.retired
        if not retired:
            # EOF without a planned retirement: nothing else will ever come out of
            # this transport, so whatever is still pending is answered from here.
            self._fail_generation(generation, "stdout_eof")
        self._log(f"worker generation={generation.number} stdout closed")

    def _amend_tools_list(self, message: dict) -> dict | None:
        """Add server_reload to a worker's catalogue; it is the supervisor's own tool."""
        result = message.get("result")
        if not isinstance(result, dict):
            return None
        tools = result.get("tools")
        if not isinstance(tools, list):
            return None
        if any(
            isinstance(tool, dict) and tool.get("name") == RELOAD_TOOL_NAME
            for tool in tools
        ):
            return None
        tools.append(dict(RELOAD_TOOL))
        return message

    # -- the recycle -----------------------------------------------------------

    def recycle(self, request_id: object) -> None:
        if self._reserve_recycle(request_id):
            self._recycle_reserved(request_id)

    def _reserve_recycle(self, request_id: object) -> bool:
        """Mark a recycle as running, or answer why none can start.

        The host line that asks for one reserves it before the thread that runs it
        starts, so no idle retirement can come in between (review F3 of #255).
        """
        with self._state:
            if self._current is None:
                self._reply(request_id, {"error": "no_worker"}, is_error=True)
                return False
            if self._draining:
                self._reply(request_id, {"error": "recycle_already_running"}, is_error=True)
                return False
            self._draining = True
            return True

    def _recycle_reserved(self, request_id: object) -> None:
        started = self._monotonic()
        with self._state:
            generation = self._current

        try:
            with self._state:
                in_flight = bool(generation.inflight)
            # The lease TTL runs while nobody is beating. Renew it through the worker that
            # still owns it, so the replacement inherits a full window rather than whatever
            # was left. Before the drain: it may outlast what was left, and a call in flight
            # that only reads does not renew.
            beat = self._heartbeat(generation, self._heartbeat_timeout_s)
            drained, remaining = self._drain(generation)
            if not drained:
                # Refusing is the whole point of admission: a call still in flight would
                # be answered by a process that is about to stop existing.
                self._reply(
                    request_id,
                    {"error": "drain_timeout", "still_in_flight": sorted(map(str, remaining))},
                    is_error=True,
                )
                return

            if in_flight and beat["lease_heartbeat"] != "not_renewed":
                # The drain spent some of that window. Not after a refusal: a worker whose
                # lease was gone has forgotten it, and would now say that it has none.
                beat = self._heartbeat(generation, self._heartbeat_timeout_s)

            self._retire(generation)
            try:
                replacement = self.start_worker()
            except OSError as exc:
                # A PC short of memory refuses new processes and threads. Parked as after a
                # failed wake, so the next host line tries again.
                self._park_after_failed_wake(generation)
                self._answer_start_failed(request_id, exc)
                return
            replayed = self._replay_handshake(replacement, self._replay_timeout_s)
            if not replayed:
                # The replacement's exit code when the reload gave up on it, or
                # None if it had not exited by then. It does not say whether the
                # replacement answered initialize first (fb-20261102-134653-e0ce).
                exit_code = replacement.process.poll()
                reason = replacement.replay_error_reason
                # Retired and parked as after a failed wake: a replacement that
                # never took the handshake must not be left as the current
                # worker for the next request to reach.
                self._park_after_failed_wake(replacement)
                failure: dict[str, object] = {
                    "error": "initialize_replay_failed",
                    "replacement_exit_code": exit_code,
                }
                if reason is not None:
                    failure["reason"] = reason
                self._reply(request_id, failure, is_error=True)
                return
        finally:
            with self._state:
                self._draining = False

        self._answer_recycled(request_id, replacement, beat, started)
        self._announce_catalogue()

    def _answer_start_failed(self, request_id: object, exc: OSError) -> None:
        self._log(f"no worker could be started for the reload: {exc}")
        refusal = getattr(exc, "winerror", None) or exc.errno
        self._reply(
            request_id, {"error": "worker_start_failed", "os_error": refusal}, is_error=True
        )

    def _answer_recycled(
        self, request_id: object, generation: _Generation, beat: dict[str, str], started: float
    ) -> None:
        self._reply(
            request_id,
            {
                "status": "recycled",
                "generation": generation.number,
                "launcher_pid": generation.process.pid,
                "supervisor_pid": os.getpid(),
                **beat,
                "elapsed_s": round(self._monotonic() - started, 3),
            },
            is_error=False,
        )

    def _drain(self, generation: _Generation) -> tuple[bool, list[object]]:
        deadline = self._monotonic() + self._drain_timeout_s
        with self._state:
            while generation.inflight:
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    return False, list(generation.inflight)
                self._state.wait(timeout=min(remaining, 1.0))
            return True, []

    def _heartbeat(self, generation: _Generation, timeout_s: float) -> dict[str, str]:
        """Have the worker renew the lease it holds, and say how that went.

        A session without a lease, or one whose lease could not be renewed, is recycled all
        the same: the outcome is reported so that a failed renewal is visible rather than
        assumed. Only the worker's own word makes it "renewed".
        """
        from dayz_mcp.lease_result_ttl import LEASE_RENEW_TOOL, parse_tool_status

        answer = self._ask_worker(generation, LEASE_RENEW_TOOL, self._monotonic() + timeout_s)
        if answer is None:
            with self._state:
                died = generation.failed or generation.retired
            return {"lease_heartbeat": "worker_died" if died else "timeout"}
        body = parse_tool_status(answer) or {}
        outcome = body.get("renewal")
        if outcome in ("renewed", "no_lease"):
            return {"lease_heartbeat": outcome}
        return {
            "lease_heartbeat": "not_renewed",
            "lease_heartbeat_reason": host_config_code(body.get("reason")) or "unknown_answer",
        }

    def _retire(self, generation: _Generation) -> None:
        """Close stdin first: the stdio contract says a worker exits when its peer goes."""
        with self._state:
            generation.retired = True
        try:
            generation.process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            generation.process.wait(timeout=self._stdin_close_grace_s)
            return
        except subprocess.TimeoutExpired:
            self._log(
                f"worker generation={generation.number} outlived stdin close; killing tree"
            )
        terminate_tree(generation.process, log=self._log)
        try:
            generation.process.wait(timeout=self._stdin_close_grace_s)
        except subprocess.TimeoutExpired:
            self._log(f"worker generation={generation.number} did not die after kill")

    def _session_meta(self) -> dict | None:
        """The _meta of a 2026-07-28 session, or None when the host sent initialize."""
        return self._modern_meta if self._initialize_line is None else None

    def _replay_handshake(self, generation: _Generation, timeout_s: float) -> bool:
        """Bring a new worker to where the host believes its server is."""
        meta = self._session_meta()
        if self._initialize_line is not None:
            try:
                replay = json.loads(self._initialize_line)
            except ValueError:
                return False
            replay["id"] = REPLAY_ID
        elif meta is not None:
            replay = {
                "jsonrpc": "2.0",
                "id": REPLAY_ID,
                "method": "server/discover",
                "params": {"_meta": meta},
            }
        else:
            self._log("no initialize recorded; cannot bring the replacement up")
            return False
        method = replay["method"]
        with self._state:
            if generation.failed:
                return False
            generation.inflight[REPLAY_ID] = method
        deadline = self._monotonic() + timeout_s
        if not self._send_worker(generation, (json.dumps(replay) + "\n").encode("utf-8")):
            return False
        with self._state:
            while True:
                if REPLAY_ID in generation.detached:
                    # The replacement's transport died mid-replay: a failure to report,
                    # never a success to build on.
                    self._log(f"{method} replay lost to a dead worker transport")
                    return False
                if REPLAY_ID not in generation.inflight:
                    break
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    generation.inflight.pop(REPLAY_ID, None)
                    self._log(f"{method} replay timed out")
                    return False
                self._state.wait(timeout=min(remaining, 0.5))
        with self._state:
            answer = generation.reserved_bodies.pop(REPLAY_ID, None)
        if isinstance(answer, dict) and "error" in answer:
            # A start refusal answers the replayed initialize with an error. That
            # is not the handshake the host believes its server already has.
            with self._state:
                generation.replay_error_reason = _answer_error_reason(answer)
            self._log(f"{method} replay was answered with an error")
            return False
        if self._initialized_line is not None:
            if not self._send_worker(generation, self._initialized_line):
                return False
        # The send can report success while a death is being marked on another
        # thread: the bytes were accepted, the reader is gone. Resolving the
        # outcome under the state lock keeps a failed replacement from being
        # announced as a success the very next call would contradict.
        with self._state:
            if generation.failed:
                self._log(f"{method} replay lost to a dead worker transport")
                return False
        return True

    def park_if_idle(self) -> bool:
        """Retire the worker if it has had nothing to do for the idle timeout."""
        with self._state:
            generation = self._current
            idle_s = self._monotonic() - self._last_activity_s
            if (
                self._idle_timeout_s <= 0
                or generation is None
                or self._parked
                or self._draining
                or self._routing
                # A new worker could not be brought up for a host that has said nothing.
                or (self._initialize_line is None and self._modern_meta is None)
                or generation.failed
                or generation.retired
                or generation.inflight
                or generation.awaiting_host
                or idle_s < self._idle_timeout_s
            ):
                return False
            self._parked = True
            self._parking = True
            # In the same hold as the checks, so a request the worker sends from here is
            # not forwarded (review F7 of #255).
            generation.retired = True
        self._log(
            f"worker generation={generation.number} idle for {idle_s:.0f} s; "
            "retired until the next host line"
        )
        try:
            self._retire(generation)
        finally:
            with self._state:
                self._parking = False
                self._state.notify_all()
        return True

    def _wake(self) -> bool:
        """Start a worker for the host line that found the last one parked.

        When none can be started, the line meets the retired worker, which answers
        it as a dead one does, and the next line tries again.
        """
        try:
            replacement = self.start_worker()
        except OSError as exc:
            self._log(f"no worker could be started after the idle retirement: {exc}")
            return False
        if not self._replay_handshake(replacement, self._wake_timeout_s):
            if replacement.replay_error_reason is not None:
                with self._state:
                    replacement.start_refused = replacement.replay_error_reason
            self._log("the worker started after the idle retirement did not take the handshake")
            self._park_after_failed_wake(replacement)
            return False
        # It serves the sources on disk now, as a recycle does.
        self._announce_catalogue()
        return True

    def _announce_catalogue(self) -> None:
        """Tell the host its tools may have changed, unless it speaks 2026-07-28.

        That version has no such notification for a client that did not ask for it with
        subscriptions/listen, which the worker refuses.
        """
        if self._session_meta() is None:
            self._send_host({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def _park_after_failed_wake(self, generation: _Generation) -> None:
        """Give up on a replacement that did not take the handshake, and park again.

        The line being routed meets this worker, which answers it as a dead one does;
        the next line finds the supervisor parked and wakes a new worker, exactly as
        when no worker could be started at all. Left as it was, a dead replacement
        answered every later line worker_died for the session's life, and a live one
        whose replay timed out took the host's tools/call without having received
        notifications/initialized (review R1 of 8986).

        A failed replacement is retired too: its stdout may have closed while the
        process (or a child behind the venv launcher) lives on, and nothing else would
        close it. Only the generation still current parks the supervisor again: a
        recycle that started meanwhile may already serve a healthy worker, which a
        stale park would orphan (review R2 of 8986).
        """
        with self._state:
            discard = not generation.retired
        if discard:
            self._retire(generation)
        with self._state:
            if self._current is generation:
                self._parked = True

    def _watch_idle(self, poll_s: float) -> None:
        while not self._stopped.wait(poll_s):
            self.park_if_idle()

    def _observe_seq(self) -> str:
        self._observe_n = getattr(self, "_observe_n", 0) + 1
        return f"{_OBSERVE_PREFIX}{self._observe_n}"

    def _unknown_if_held(self, generation: _Generation) -> dict | None:
        with self._state:
            held = generation.local_lease_id
        if not isinstance(held, str) or not held:
            return None
        return {"lease_ttl_s": None, "lease_ttl_status": "unknown"}

    def _own_call(self, ident: str, tool_name: str) -> bytes:
        """A tools/call of the supervisor's, in the form the host's own ones have.

        A worker that has served no request of a 2026-07-28 session yet refuses a call
        without its _meta.
        """
        params: dict[str, object] = {"name": tool_name, "arguments": {}}
        meta = self._session_meta()
        if meta is not None:
            params["_meta"] = meta
        request = {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": params}
        return (json.dumps(request) + "\n").encode("utf-8")

    def _ask_worker(self, generation: _Generation, tool_name: str, deadline: float) -> dict | None:
        """One correlated tools/call. A late body for an expired id is ignored."""

        with self._state:
            if generation.failed or generation.retired:
                return None
            # Numbered in here: a refused host line reads the lease on another thread.
            ident = self._observe_seq()
            generation.inflight[ident] = "tools/call"
        if not self._send_worker(generation, self._own_call(ident, tool_name)):
            with self._state:
                generation.inflight.pop(ident, None)
                generation.expired_observe_ids.add(ident)
            return None
        with self._state:
            while ident in generation.inflight and ident not in generation.detached:
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    generation.inflight.pop(ident, None)
                    generation.expired_observe_ids.add(ident)
                    generation.reserved_bodies.pop(ident, None)
                    return None
                self._state.wait(timeout=min(remaining, 0.05))
            if ident in generation.detached:
                generation.expired_observe_ids.add(ident)
                return None
            return generation.reserved_bodies.pop(ident, None)

    def _observe_lease_ttl(self, generation: _Generation) -> dict | None:
        """Local lease id, authoritative status, local lease id again.

        A TTL is published only when the status's own active lease id equals
        the worker's current generation-local lease id, read right before the
        status and re-read right after it. A mismatch, an ownership change, or
        missing evidence is the unknown annotation -- never another lease's
        TTL, and never a stale cache as ownership proof. A heartbeat is not a
        TTL. Never called on the generation's pump thread: that thread is the
        one that would have to deliver the answer. Each call uses its own id
        so a late body cannot satisfy the next observation.
        """

        from dayz_mcp.lease_result_ttl import (
            LEASE_LOCAL_TOOL,
            LEASE_TTL_OBSERVE_TOOL,
            classify_status,
            parse_tool_status,
        )

        if generation.pump is threading.current_thread():
            return self._unknown_if_held(generation)
        deadline = self._monotonic() + self._lease_status_timeout_s

        def _local_lease() -> tuple[str | None, bool]:
            message = self._ask_worker(generation, LEASE_LOCAL_TOOL, deadline)
            body = parse_tool_status(message) if message is not None else None
            if not isinstance(body, dict):
                return None, False
            found = body.get("local_lease_id")
            if isinstance(found, str) and found:
                return found, True
            return None, True

        local_before, seen_before = _local_lease()
        with self._state:
            if seen_before:
                generation.local_lease_id = local_before
        if not seen_before:
            return self._unknown_if_held(generation)
        status_message = self._ask_worker(generation, LEASE_TTL_OBSERVE_TOOL, deadline)
        status = parse_tool_status(status_message) if status_message is not None else None
        if status is None:
            return self._unknown_if_held(generation)
        local_after, seen_after = _local_lease()
        with self._state:
            if seen_after:
                generation.local_lease_id = local_after
        if not seen_after or local_after != local_before:
            # Ownership changed or its evidence went missing while the status
            # was in flight: the observed TTL may belong to a lease this
            # result never held.
            return {"lease_ttl_s": None, "lease_ttl_status": "unknown"}
        if local_before is None:
            # The worker holds no lease: the field stays absent, and another
            # owner's status is not a TTL.
            return None
        return classify_status(status, local_before)

    def _reply(self, request_id: object, payload: dict, *, is_error: bool) -> None:
        from dayz_mcp.lease_result_ttl import render_supervisor_result

        if is_error:
            self._log(f"server_reload: {payload}")
        with self._state:
            generation = self._current
        annotation = None
        if (
            generation is not None
            and not generation.failed
            and not generation.retired
        ):
            annotation = self._observe_lease_ttl(generation)
        result = render_supervisor_result(payload, annotation, is_error=is_error)
        if self._session_meta() is not None:
            result["resultType"] = "complete"
        self._send_host({"jsonrpc": "2.0", "id": request_id, "result": result})

    # -- host side -------------------------------------------------------------

    def handle_host_line(self, raw: bytes) -> None:
        """Route one line from the host. Anything not understood is forwarded intact.

        A line that comes while the worker is retired for idleness waits for that
        retirement and starts a worker, and no worker is retired while a line is routed.
        """
        with self._state:
            self._last_activity_s = came_at = self._monotonic()
            while self._parking:
                self._state.wait()
            # A recycle in progress brings its own worker up: a line that comes
            # meanwhile is answered by the routing below, never by a competing wake
            # (review R2 of 8986).
            parked = self._parked and not self._draining
            self._routing += 1
        try:
            if parked and self._wake():
                self._route_host_line(raw, woken_at=came_at)
            else:
                self._route_host_line(raw)
        finally:
            with self._state:
                self._routing -= 1

    def _route_host_line(self, raw: bytes, *, woken_at: float | None = None) -> None:
        """Hand one host line to whoever answers it.

        woken_at: when the line came, if a worker was started for it.
        """
        with self._state:
            generation = self._current
        if generation is None:
            return
        try:
            message = json.loads(raw)
        except ValueError:
            self._send_worker(generation, raw)
            return
        if not isinstance(message, dict):
            self._send_worker(generation, raw)
            return

        method = message.get("method")
        ident = message.get("id")
        if ident is not None and not (
            isinstance(ident, (str, int)) and not isinstance(ident, bool)
        ):
            # Not a usable id (a list or object is not even hashable): the worker answers
            # it under a sentinel id. Nothing here may track it.
            self._send_worker(generation, raw)
            return

        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        modern = isinstance(meta, dict) and _MODERN_PROTOCOL_VERSION_KEY in meta
        # A version that the worker refuses is not the session's, and a reload in it is
        # not run: a new worker asked in it would not come up.
        refused = modern and meta[_MODERN_PROTOCOL_VERSION_KEY] != _MODERN_VERSION
        if method == "initialize":
            self._initialize_line = raw
        elif method == "notifications/initialized":
            self._initialized_line = raw
        elif modern and not refused:
            self._modern_meta = {key: meta[key] for key in _MODERN_SESSION_KEYS if key in meta}

        if ident in _RESERVED_IDS:
            # A host that used one of these would collide with the supervisor's own
            # bookkeeping. Refuse rather than let the two share a slot.
            self._reply(ident, {"error": "reserved_request_id"}, is_error=True)
            return

        if (
            method == "tools/call"
            and isinstance(params, dict)
            and params.get("name") == RELOAD_TOOL_NAME
            and not refused
        ):
            if woken_at is not None:
                # The worker that this call has just woken serves the sources on disk now, so
                # it is the answer, unless it is gone already. It can hold a lease: a reload
                # that failed renews it and leaves no worker, and the next one takes it over.
                # The host is not read meanwhile, so the wait is short. This worker stays: it
                # renews the lease all the same if it is late to say so.
                beat = self._heartbeat(generation, self._lease_status_timeout_s)
                if beat["lease_heartbeat"] != "worker_died":
                    self._answer_recycled(ident, generation, beat, woken_at)
                    return
            if self._reserve_recycle(ident):
                try:
                    _start_thread(threading.Thread(
                        target=self._recycle_reserved, args=(ident,), daemon=True,
                        name="dayz-mcp-recycle",
                    ))
                except OSError as exc:
                    # No thread runs the recycle to end its reservation (review F9 of #255).
                    # The worker has not been touched, and goes on serving.
                    with self._state:
                        self._draining = False
                    self._answer_start_failed(ident, exc)
            return

        if ident is not None and method is not None:
            with self._state:
                if self._draining:
                    # Admitting it now would put a call in flight against a worker that
                    # is being replaced, which is what the drain just finished ruling out.
                    self._reply(ident, {"error": "server_recycling"}, is_error=True)
                    return
                if generation.failed:
                    # The transport is dead: admitting would swallow the request. The
                    # refusal is answered from here, never forwarded.
                    self._answer_worker_died(
                        ident, method, generation.number,
                        generation.failure_reason or "worker_died",
                        start_refused=generation.start_refused,
                    )
                    return
                generation.inflight[ident] = method
        elif ident is not None:
            # The host's answer to a request of the worker's.
            with self._state:
                generation.awaiting_host.discard(ident)
        self._send_worker(generation, raw)

    def run(self, in_stream: object) -> None:
        self.start_worker()
        if self._idle_timeout_s > 0:
            threading.Thread(
                target=self._watch_idle,
                args=(min(60.0, max(5.0, self._idle_timeout_s / 4.0)),),
                daemon=True,
                name="dayz-mcp-idle",
            ).start()
        for raw in iter(in_stream.readline, b""):
            if not raw.strip():
                continue
            self.handle_host_line(raw)
        self._stopped.set()
        self._log("host stdin closed")
        with self._state:
            generation = self._current
        if generation is not None:
            self._retire(generation)
