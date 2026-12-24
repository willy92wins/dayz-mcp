"""Two requests that end the same lease, and a daemon that stops while a lease ends.

fb-20261205-030557-9b7c. A release writes its marker (what the coordination writes on disk before it changes
anything) with the lock of the coordinator let go. A request of another session that came meanwhile found the same
lease still there and still ended, and released it too: it cleaned that lease, wrote its end down and gave the box to
the next session. Then the first release went on: it ended the lease of that next session, which heard lease_invalid,
and cleaned the first lease a second time.

A daemon that stopped while a lease ended returned without waiting for that release. Its process ended with the
marker of the release armed on disk, and the next daemon read that marker as a fault: every acquire answered 503
coordination_audit_fault until an operator repaired it. A release that ended in a fault is not in flight: the box
waits for an operator there, and a daemon that stops does not wait for it. Nor does a daemon wait past the bound of
its stop: not for a request that holds the lock of the coordinator, not twice on its way out, and not for its own log.
When the drain of the releases has not ended at that bound, the daemon says that, and no more: the drain may not have
reached the coordinator, so a release may or may not have been in flight.

The repair of a fault of the lifecycle ends the release that waits for that fault. A release that only writes its
marker is not that one, and goes on by itself.

Real: the coordinator with its marker and its snapshots on disk, as the daemon wires it, and for the stop the daemon
itself (daemon.run_daemon) from its start to its wait. The test has the clock, the cleanup of a lease and the moment a
step goes on. No port is bound and no process starts.
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from dayz_mcp import daemon, loopback
from dayz_mcp.runtime_state import (
    CoordinationFaultStore,
    CoordinationSnapshotStore,
    RuntimePaths,
    recover_coordination_startup,
)
from dayz_mcp.session_coordination import SESSION_TTL_S, ClientIdentity, SessionCoordinator
from tests.lease_helpers import AuditSink, FakeClock
from tests.process_lifecycle_helpers import IDENTITY_A, IDENTITY_B
from tests._tiers import slow_test

# How long a test waits for what has to come.
LIMIT_S = 10.0
# How long a test waits for an answer that has nothing to wait for.
SOON_S = 5.0
# The time limit of the cleanup of a lease where the daemon stops. At that limit a release goes on without its cleanup.
CLEANUP_LIMIT_S = 1.0
# What the daemon logs when the drain of the lease releases has not ended at the bound of its stop.
DRAIN_LINE = "DAEMON: the lease release drain had not ended by its deadline at exit"


class _Call(threading.Thread):
    """A request from another thread, and its answer."""

    def __init__(self, request: Callable[[], object]) -> None:
        super().__init__(daemon=True)
        self._request = request
        self.answer: object = None
        self.start()

    def run(self) -> None:
        self.answer = self._request()

    def answered(self, seconds: float) -> bool:
        self.join(seconds)
        return not self.is_alive()


def _folder(test: unittest.TestCase) -> Path:
    folder = TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    return Path(folder.name)


def _rests(test: unittest.TestCase) -> None:
    """Every thread that the test starts ends with it: one that goes on would write in a folder that is gone. Call it
    after the folders of the test, so that it runs before they go."""
    before = set(threading.enumerate())

    def rest() -> None:
        # A thread can start another one while it ends: a release starts the one that writes its end down.
        end = time.monotonic() + 60.0
        while time.monotonic() < end:
            left = [thread for thread in threading.enumerate() if thread not in before]
            if not left:
                return
            for thread in left:
                thread.join(max(0.0, end - time.monotonic()))

    test.addCleanup(rest)


def _paths(root: Path) -> RuntimePaths:
    return RuntimePaths(root, root / "audit", root / "coordination.json", root / "runs.json")


class _Box:
    """The coordinator as the daemon wires it (daemon._activate_server_coordination): its marker and its snapshots are
    on disk. The test has the clock and the cleanup of a lease, and ``probe`` stands for the read of the runs of a lease
    that ended (daemon.py, attached_run_probe), which the coordinator makes with its lock held. With ``marker`` False
    the coordinator writes neither, as a coordinator without its stores."""

    def __init__(
        self,
        root: Path,
        *,
        generation: str = "generation-a",
        arm: Callable[[dict[str, object]], str] | None = None,
        cleanup: Callable[[str, str, str, bool], dict[str, object]] | None = None,
        cleanup_limit_s: float = LIMIT_S,
        recovered_fault: dict[str, object] | None = None,
        audit: AuditSink | None = None,
        marker: bool = True,
        probe: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.store = CoordinationFaultStore(_paths(root))
        self.clock = FakeClock()
        # The lease of each cleanup that the coordinator began, and why it began it.
        self.cleanups: list[tuple[str, str]] = []
        snapshots = CoordinationSnapshotStore(_paths(root), generation)
        self.coordinator = SessionCoordinator(
            time_fn=self.clock,
            daemon_generation=generation,
            audit=audit or AuditSink(),
            cleanup=cleanup or self._cleans,
            cleanup_timeout_s=cleanup_limit_s,
            recovered_audit_fault=recovered_fault,
            fault_arm=(arm or self.store.arm) if marker else None,
            fault_transition=self.store.transition if marker else None,
            fault_clear=self.store.clear if marker else None,
            persist_snapshot=snapshots.ensure_coordination if marker else None,
            attached_run_probe=probe,
        )

    def _cleans(self, _session_id: str, lease_id: str, reason: str, _vehicle_active: bool) -> dict[str, object]:
        self.cleanups.append((lease_id, reason))
        return {"cancelled": 0}


def _takes_the_box(test: unittest.TestCase, box: _Box, client: ClientIdentity) -> dict[str, object]:
    status, granted = box.coordinator.acquire(client, "start")
    test.assertEqual(status, 200, granted)
    return granted


class TwoRequestsEndOneLease(unittest.TestCase):
    """fb-20261205-030557-9b7c: a release writes its marker with the lock of the coordinator let go."""

    def test_a_request_while_a_release_writes_its_marker_does_not_release_that_lease_again(self) -> None:
        """The lease of A has ended, and a request begins its release. While that release writes its marker, B asks
        for the box and does not wait for that write, whatever it gets. The lease of A is cleaned once, the box ends
        with B, the lease of B stays good, and no marker stays armed."""
        root = _folder(self)
        _rests(self)
        writing = threading.Event()  # The first release of the lease of A writes its marker.
        goes_on = threading.Event()
        self.addCleanup(goes_on.set)

        def arm(marker: dict[str, object]) -> str:
            if marker.get("operation") == "release" and not writing.is_set():
                writing.set()
                goes_on.wait(LIMIT_S)
            return box.store.arm(marker)

        box = _Box(root, arm=arm)
        coordinator = box.coordinator
        lease_a = _takes_the_box(self, box, IDENTITY_A)["lease_id"]
        box.clock.advance(SESSION_TTL_S + 1.0)

        first = _Call(coordinator.expire_due)
        self.assertTrue(writing.wait(SOON_S), "nobody began to release the lease of A")
        second = _Call(lambda: coordinator.acquire(IDENTITY_B, "start"))
        self.assertTrue(second.answered(SOON_S), "B waited for the marker that a release of another session writes")
        status, answer = second.answer  # type: ignore[misc]
        ticket = None
        if status == 202:
            # B waits its turn. A release writes its end down in a thread of its own, and the box is free for the
            # next lease once that is written: B takes it then, unless something still holds it.
            ticket = answer["ticket"]
            with coordinator._condition:  # type: ignore[attr-defined]
                coordinator._condition.wait_for(  # type: ignore[attr-defined]
                    lambda: not coordinator._handoff_pending, SOON_S  # type: ignore[attr-defined]
                )
            status, answer = coordinator.wait(IDENTITY_B, ticket, 0.0)
        goes_on.set()
        self.assertTrue(first.answered(LIMIT_S), "the first release of the lease of A did not end")
        if status == 202:
            status, answer = coordinator.wait(IDENTITY_B, ticket, SOON_S)
        self.assertEqual(status, 200, answer)
        self.assertEqual(
            coordinator.heartbeat(IDENTITY_B, answer["lease_token"])[0],
            200,
            "a second release of the lease of A ended the lease of B",
        )
        seen = coordinator.status(IDENTITY_B)
        self.assertEqual((seen["owner"] or {}).get("lease_id"), answer["lease_id"], seen)
        self.assertEqual(
            [reason for lease, reason in box.cleanups if lease == lease_a],
            ["lease_expired"],
            "the lease of A was cleaned more than once",
        )
        self.assertIsNone(box.store.load(), "a marker stayed armed")

    def test_and_a_marker_that_cannot_be_written_leaves_the_lease_as_it_was(self) -> None:
        """A release whose marker cannot be written does not begin: the lease of A stays the active one and nothing is
        left releasing. Its next release, once the marker can be written, gives the box to B."""
        root = _folder(self)
        _rests(self)
        full = threading.Event()  # The disk takes no marker of a release.
        full.set()

        def arm(marker: dict[str, object]) -> str:
            if marker.get("operation") == "release" and full.is_set():
                raise OSError("no space left on the device")
            return box.store.arm(marker)

        box = _Box(root, arm=arm)
        coordinator = box.coordinator
        granted = _takes_the_box(self, box, IDENTITY_A)
        status, answer = coordinator.release(IDENTITY_A, granted["lease_token"])
        self.assertEqual(status, 503, answer)
        seen = coordinator.snapshot_payload()
        self.assertEqual(
            ((seen["active"] or {}).get("lease_id"), seen["releasing"]),
            (granted["lease_id"], None),
            "a release that did not begin left the lease releasing",
        )
        self.assertEqual(box.cleanups, [])
        full.clear()
        self.assertEqual(coordinator.release(IDENTITY_A, granted["lease_token"])[0], 200)
        with coordinator._condition:  # type: ignore[attr-defined]
            coordinator._condition.wait_for(  # type: ignore[attr-defined]
                lambda: not coordinator._handoff_pending, SOON_S  # type: ignore[attr-defined]
            )
        self.assertEqual(coordinator.acquire(IDENTITY_B, "start")[0], 200)
        self.assertIsNone(box.store.load(), "a marker stayed armed")

    def test_and_a_repair_of_the_lifecycle_ends_no_release_that_writes_its_marker(self) -> None:
        """B has the box, and a fault of the lifecycle that an earlier lease left waits for an operator. B releases
        its lease, and the operator repairs that fault while the release of B writes its marker. The repair ends a
        release that waits for the lifecycle, and the release of B does not: it goes on by itself. The box is not
        handed over before the marker of B is written, the release of B ends with its marker cleared, and the next
        session gets the box."""
        root = _folder(self)
        _rests(self)
        written = threading.Event()  # The marker of the release of B is on disk, and its write has not returned.
        goes_on = threading.Event()
        self.addCleanup(goes_on.set)

        def arm(marker: dict[str, object]) -> str:
            digest = box.store.arm(marker)
            if marker.get("operation") == "release" and not written.is_set():
                written.set()
                goes_on.wait(LIMIT_S)
            return digest

        box = _Box(root, arm=arm)
        coordinator = box.coordinator
        granted = _takes_the_box(self, box, IDENTITY_B)
        coordinator.arm_lifecycle_recovery_fault({"fault_id": "lifecycle-fault-of-a"})
        releasing = _Call(lambda: coordinator.release(IDENTITY_B, granted["lease_token"]))
        self.assertTrue(written.wait(SOON_S), "the release of B wrote no marker")
        self.assertTrue(coordinator.complete_lifecycle_recovery_fault("lifecycle-fault-of-a"), "the repair failed")
        seen = coordinator.snapshot_payload()
        self.assertFalse(seen["handoff_pending"], "the repair ended the release of B before its marker was written")
        self.assertIn(
            granted["lease_id"],
            ((seen["active"] or {}).get("lease_id"), (seen["releasing"] or {}).get("lease_id")),
            seen,
        )
        goes_on.set()
        self.assertTrue(releasing.answered(LIMIT_S), "the release of B did not end")
        self.assertEqual(releasing.answer[0], 200, releasing.answer)  # type: ignore[index]
        with coordinator._condition:  # type: ignore[attr-defined]
            coordinator._condition.wait_for(  # type: ignore[attr-defined]
                lambda: not coordinator._handoff_pending, SOON_S  # type: ignore[attr-defined]
            )
        self.assertIsNone(coordinator.snapshot_payload()["audit_fault"], "the release of B ended in a fault")
        self.assertIsNone(box.store.load(), "a marker stayed armed")
        self.assertEqual(coordinator.acquire(IDENTITY_A, "start")[0], 200)


def _config(log: Callable[[str], None] = lambda _message: None) -> SimpleNamespace:
    """A daemon that stops when it is idle: the watchdog of the test says when. What the daemon logs goes to ``log``."""
    return SimpleNamespace(
        key="fixture-key",
        keyfile=None,
        port=8765,
        idle_timeout_s=60.0,
        enable_exec_enforce=False,
        exec_allowlist=None,
        require_version=False,
        expected_game_version=None,
        log_sink=log,
    )


class _Httpd:
    """The server of the daemon. It serves until it is shut down, and binds no port."""

    server_address = ("127.0.0.1", 8765)

    def __init__(self) -> None:
        self.closed = threading.Event()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        self.closed.wait(LIMIT_S)

    def shutdown(self) -> None:
        self.closed.set()

    def server_close(self) -> None:
        self.closed.set()


class _Watchdog:
    """The idle watchdog of the daemon. The test says when the daemon is idle."""

    def __init__(self) -> None:
        self.installed = threading.Event()
        self.on_idle: Callable[[str], None] | None = None

    def __call__(self, **kwargs: object) -> None:
        self.on_idle = kwargs["on_idle"]  # type: ignore[assignment]
        self.installed.set()

    def idle(self) -> None:
        assert self.on_idle is not None
        self.on_idle("idle")


class _Stop(threading.Event):
    """The stop of the daemon. The test can make the wait of the daemon raise KeyboardInterrupt, as Ctrl+C does."""

    def __init__(self) -> None:
        super().__init__()
        self._interrupted = False

    def interrupt(self) -> None:
        self._interrupted = True
        super().set()

    def wait(self, timeout: float | None = None) -> bool:
        woke = super().wait(timeout)
        if timeout is None and self._interrupted:
            self._interrupted = False
            raise KeyboardInterrupt
        return woke


@contextmanager
def _a_daemon(
    test: unittest.TestCase, local: Path, state: loopback.ServerState, watchdog: _Watchdog
) -> Iterator[None]:
    """daemon.run_daemon with this state of the bridge, up to its wait. Its runtime root is in ``local``, a folder of
    the test, nobody else owns the port and its startup succeeds. Nothing outside the test is touched: no port, no
    probe of another daemon, no migration, no row in the log of the daemons."""
    environment = patch.dict(os.environ, {"LOCALAPPDATA": str(local)})
    environment.start()
    test.addCleanup(environment.stop)
    for selector in ("DAYZ_MCP_INSTANCE", "DAYZ_MCP_PORT", "DAYZ_MCP_GAME_PATH"):
        os.environ.pop(selector, None)
    httpd = _Httpd()
    test.addCleanup(httpd.closed.set)
    with (
        patch.object(daemon.orphan_guard, "full_image_path_of", return_value=sys.executable),
        patch.object(daemon.orphan_guard, "probe_status_healthy", return_value=False),
        patch.object(daemon.orphan_guard, "install_idle_watchdog", side_effect=watchdog),
        patch.object(daemon, "_ensure_identity_migration", return_value=None),
        patch.object(daemon, "build_server_state", return_value=state),
        patch.object(daemon, "make_status_provider", return_value=lambda: {}),
        patch.object(daemon, "_bind_with_reclaim", return_value=httpd),
        patch.object(daemon, "_activate_server_coordination", return_value=None),
        patch.object(daemon, "_status_accredits_generation", return_value=True),
        patch.object(daemon, "_record_daemon_started", return_value=None),
        patch.object(daemon, "_record_daemon_stopping", return_value=None),
    ):
        yield


class ADaemonThatStopsWhileALeaseEnds(unittest.TestCase):
    """fb-20261205-030557-9b7c: the daemon returned while the release of a lease was in flight."""

    def stops_while_a_lease_ends(self, how: str) -> None:
        local, root, left = _folder(self), _folder(self), _folder(self)
        _rests(self)
        returned = threading.Event()  # The daemon returned: its process ends there.
        self.addCleanup(returned.set)
        cleaning = threading.Event()

        def cleanup(_session_id: str, _lease_id: str, _reason: str, _vehicle_active: bool) -> dict[str, object]:
            # A cleanup that is not over before the daemon returns. A daemon that waits for the release waits until the
            # release goes on without its cleanup, at the time limit of that cleanup.
            cleaning.set()
            returned.wait(LIMIT_S)
            return {"cancelled": 0}

        box = _Box(root, cleanup=cleanup, cleanup_limit_s=CLEANUP_LIMIT_S)
        _takes_the_box(self, box, IDENTITY_A)
        box.clock.advance(SESSION_TTL_S + 1.0)
        state = loopback.ServerState("k", coordination=box.coordinator)
        stop, watchdog = _Stop(), _Watchdog()

        def runs() -> int:
            try:
                return daemon.run_daemon(_config(), stop=stop)
            finally:
                # The process of the daemon ends here. What is on disk now is what the next daemon finds.
                try:
                    shutil.copytree(root, left / "disk")
                finally:
                    returned.set()

        with _a_daemon(self, local, state, watchdog):
            running = _Call(runs)
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            releasing = _Call(box.coordinator.expire_due)  # A request of some session, or a pass of the reaper.
            self.assertTrue(cleaning.wait(SOON_S), "nobody began to release the lease that ended")
            self.assertEqual((box.store.load() or {}).get("state"), "armed", "the release armed no marker")
            if how == "idle":
                idle = _Call(watchdog.idle)
            elif how == "stop_signalled":
                stop.set()
            else:
                stop.interrupt()
            self.assertTrue(running.answered(LIMIT_S), "the daemon did not return")
            if how == "idle":
                self.assertTrue(idle.answered(LIMIT_S), "the daemon did not end its idle stop")
        self.assertEqual(running.answer, 130 if how == "keyboard_interrupt" else 0)
        self.assertTrue(releasing.answered(LIMIT_S), "the release did not end")
        disk = _paths(left / "disk")
        self.assertIsNone(
            CoordinationFaultStore(disk).load(), "the daemon returned while the marker of a release was armed"
        )
        recovered = recover_coordination_startup(disk, CoordinationFaultStore(disk), "generation-b")
        self.assertIsNone(recovered.audit_fault, "the next daemon starts with a fault")
        after = _Box(left / "disk", generation="generation-b", recovered_fault=recovered.audit_fault)
        self.assertEqual(after.coordinator.acquire(IDENTITY_B, "start")[0], 200)

    @slow_test
    def test_it_returns_once_the_release_in_flight_has_ended(self) -> None:
        """Whichever way it stops: idle, told to stop, or interrupted. The release goes on without its cleanup at the
        time limit of that cleanup, writes its end down and clears its marker, and then the daemon returns. The next
        daemon finds no marker and gives the box."""
        for how in ("idle", "stop_signalled", "keyboard_interrupt"):
            with self.subTest(how=how):
                self.stops_while_a_lease_ends(how)

    def test_and_begins_no_release_once_it_has_returned(self) -> None:
        """A request that was in flight when the daemon stopped, or a pass of the reaper, can still ask the coordinator
        once the daemon has returned, and the process ends under it. That ask begins no release: the release would arm
        its marker and end with the process."""
        local, root = _folder(self), _folder(self)
        _rests(self)
        box = _Box(root)
        _takes_the_box(self, box, IDENTITY_A)
        box.clock.advance(SESSION_TTL_S + 1.0)
        state = loopback.ServerState("k", coordination=box.coordinator)
        stop, watchdog = _Stop(), _Watchdog()
        with _a_daemon(self, local, state, watchdog):
            running = _Call(lambda: daemon.run_daemon(_config(), stop=stop))
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            stop.set()
            self.assertTrue(running.answered(LIMIT_S), "the daemon did not return")
        cleaned = list(box.cleanups)
        box.coordinator.expire_due()
        self.assertEqual(box.cleanups, cleaned, "a release began after the daemon returned")
        self.assertIsNone(box.store.load(), "a marker is armed after the daemon returned")

    def test_and_counts_a_release_from_before_its_marker_is_written(self) -> None:
        """A release is in flight from its start, before its marker is on disk: a daemon that returned while that
        marker was written would end with it armed. The stop answers at once, with no time to wait, whether a release
        is in flight."""
        root = _folder(self)
        _rests(self)
        writing = threading.Event()  # The release of the lease of A writes its marker.
        goes_on = threading.Event()
        self.addCleanup(goes_on.set)

        def arm(marker: dict[str, object]) -> str:
            if marker.get("operation") == "release":
                writing.set()
                goes_on.wait(LIMIT_S)
            return box.store.arm(marker)

        box = _Box(root, arm=arm)
        coordinator = box.coordinator
        _takes_the_box(self, box, IDENTITY_A)
        box.clock.advance(SESSION_TTL_S + 1.0)
        releasing = _Call(coordinator.expire_due)
        self.assertTrue(writing.wait(SOON_S), "nobody began to release the lease that ended")
        self.assertFalse(coordinator.stop_releases(0.0), "the stop did not count a release that writes its marker")
        goes_on.set()
        self.assertTrue(releasing.answered(LIMIT_S), "the release did not end")
        self.assertTrue(coordinator.stop_releases(LIMIT_S), "a release stayed in flight")
        self.assertIsNone(box.store.load(), "a marker stayed armed")

    def stops_after_a_release_that_ended_in_a_fault(self, marker: bool) -> None:
        local, root = _folder(self), _folder(self)
        _rests(self)
        audit = AuditSink()
        audit.fail_events.add("session_release_finished")
        box = _Box(root, audit=audit, marker=marker)
        _takes_the_box(self, box, IDENTITY_A)
        box.clock.advance(SESSION_TTL_S + 1.0)
        box.coordinator.expire_due()
        coordinator = box.coordinator
        with coordinator._condition:
            # The release writes its end down in a thread of its own.
            ended = coordinator._condition.wait_for(lambda: coordinator._handoff_audit_failed, LIMIT_S)
            handed_over = coordinator._handoff_pending
        self.assertTrue(ended, "the release did not end in a fault")
        self.assertTrue(handed_over, "the box is not left handed over, so this test shows nothing")
        state = loopback.ServerState("k", coordination=coordinator)
        stop, watchdog = _Stop(), _Watchdog()
        with _a_daemon(self, local, state, watchdog):
            running = _Call(lambda: daemon.run_daemon(_config(), stop=stop))
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            stop.set()
            self.assertTrue(running.answered(SOON_S), "the daemon waited for a release that ended in a fault")
        self.assertEqual(running.answer, 0)

    def test_but_does_not_wait_for_a_release_that_ended_in_a_fault(self) -> None:
        """A release that could not write its end down leaves the box to an operator: it stays handed over until the
        operator repairs it, and nothing more happens there by itself. With a marker on disk or without one, a daemon
        that stops does not wait for that release."""
        for marker in (True, False):
            with self.subTest(marker=marker):
                self.stops_after_a_release_that_ended_in_a_fault(marker)

    @slow_test
    def test_and_returns_at_its_bound_while_a_request_holds_the_coordinator(self) -> None:
        """A lease ends, and the request that releases it reads the runs of that lease with the lock of the
        coordinator held: the read waits for the manifest of the runs, which another thread writes. The daemon is told
        to stop meanwhile. It returns at the bound of its stop, the cleanup limit and a little more, and does not wait
        for that read: until it returns it holds its root, and no daemon can start there."""
        local, root = _folder(self), _folder(self)
        _rests(self)
        reading = threading.Event()  # The release reads the runs of the lease, with the lock of the coordinator held.
        goes_on = threading.Event()
        self.addCleanup(goes_on.set)

        def probe(_session_id: str, _lease_id: str) -> bool:
            reading.set()
            goes_on.wait(LIMIT_S)
            return False

        box = _Box(root, cleanup_limit_s=CLEANUP_LIMIT_S, probe=probe)
        _takes_the_box(self, box, IDENTITY_A)
        box.clock.advance(SESSION_TTL_S + 1.0)
        state = loopback.ServerState("k", coordination=box.coordinator)
        stop, watchdog = _Stop(), _Watchdog()
        with _a_daemon(self, local, state, watchdog):
            running = _Call(lambda: daemon.run_daemon(_config(), stop=stop))
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            releasing = _Call(box.coordinator.expire_due)  # A request of some session, or a pass of the reaper.
            self.assertTrue(reading.wait(SOON_S), "nobody began to release the lease that ended")
            stop.set()
            in_time = running.answered(SOON_S)
            # The daemon returns before its patches go, whatever it did.
            goes_on.set()
            self.assertTrue(running.answered(LIMIT_S), "the daemon did not return")
        self.assertTrue(in_time, "the daemon waited past the bound of its stop for a request holding the coordinator")
        self.assertEqual(running.answer, 0)
        self.assertTrue(releasing.answered(LIMIT_S), "the release did not end")

    @slow_test
    def test_and_an_idle_stop_waits_for_a_release_in_flight_once(self) -> None:
        """The daemon is idle while a release writes its end down, and that write does not end. The idle stop waits for
        that release up to the bound of the stop and says that the drain had not ended. Then the daemon returns: it does
        not wait for that release a second time."""
        local, root = _folder(self), _folder(self)
        _rests(self)
        writing = threading.Event()  # The release writes its end down.
        goes_on = threading.Event()
        self.addCleanup(goes_on.set)

        class Audit(AuditSink):
            def __call__(self, event: dict[str, object]) -> None:
                if event.get("event") == "session_release_finished" and not writing.is_set():
                    writing.set()
                    goes_on.wait(LIMIT_S)
                super().__call__(event)

        said: list[str] = []
        box = _Box(root, audit=Audit(), cleanup_limit_s=CLEANUP_LIMIT_S)
        _takes_the_box(self, box, IDENTITY_A)
        box.clock.advance(SESSION_TTL_S + 1.0)
        state = loopback.ServerState("k", coordination=box.coordinator)
        stop, watchdog = _Stop(), _Watchdog()
        with _a_daemon(self, local, state, watchdog):
            running = _Call(lambda: daemon.run_daemon(_config(said.append), stop=stop))
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            releasing = _Call(box.coordinator.expire_due)  # A request of some session, or a pass of the reaper.
            self.assertTrue(writing.wait(SOON_S), "the release did not write its end down")
            idle = _Call(watchdog.idle)
            stopped = idle.answered(LIMIT_S)
            # Once the idle stop has waited, the daemon returns at once, well before the cleanup limit.
            at_once = stopped and running.answered(CLEANUP_LIMIT_S)
            # The daemon returns before its patches go, whatever it did.
            self.assertTrue(running.answered(LIMIT_S), "the daemon did not return")
            goes_on.set()
        self.assertTrue(stopped, "the daemon did not end its idle stop")
        self.assertEqual(running.answer, 0)
        self.assertEqual(
            [line for line in said if "drain" in line],
            [DRAIN_LINE],
            "the daemon did not wait for the release in flight once",
        )
        self.assertTrue(at_once, "the daemon waited for the release in flight a second time")
        self.assertTrue(releasing.answered(LIMIT_S), "the release did not end")

    @slow_test
    def test_and_returns_at_its_bound_while_its_log_does_not_take_the_line_of_its_drain(self) -> None:
        """No lease ends, and a request holds the lock of the coordinator past the bound of the stop. The daemon is told
        to stop meanwhile, and its log does not take the line that the stop writes then, as a pipe that nobody reads.
        The daemon returns at its bound all the same: until it returns it holds its root. And the line says that the
        drain had not ended, not that a release was in flight: none was."""
        local, root = _folder(self), _folder(self)
        _rests(self)
        held = threading.Event()  # A request holds the lock of the coordinator.
        lets_go = threading.Event()  # That request lets the lock go.
        stopping = threading.Event()  # From here on the log of the daemon takes no line until the test says so.
        goes_on = threading.Event()  # The log takes its lines again.
        self.addCleanup(lets_go.set)
        self.addCleanup(goes_on.set)
        said: list[str] = []

        def log(message: str) -> None:
            if stopping.is_set():
                said.append(message)
                goes_on.wait(3 * LIMIT_S)

        box = _Box(root, cleanup_limit_s=CLEANUP_LIMIT_S)
        coordinator = box.coordinator

        def holds() -> None:
            with coordinator._condition:
                held.set()
                lets_go.wait(3 * LIMIT_S)

        state = loopback.ServerState("k", coordination=coordinator)
        stop, watchdog = _Stop(), _Watchdog()
        with _a_daemon(self, local, state, watchdog):
            running = _Call(lambda: daemon.run_daemon(_config(log), stop=stop))
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            holding = _Call(holds)  # A request of some session.
            self.assertTrue(held.wait(SOON_S), "nobody holds the lock of the coordinator")
            stopping.set()
            stop.set()
            in_time = running.answered(LIMIT_S)
            # The daemon returns before its patches go, whatever it did.
            goes_on.set()
            self.assertTrue(running.answered(LIMIT_S), "the daemon did not return")
            lets_go.set()
        self.assertTrue(in_time, "the daemon waited for its log past the bound of its stop")
        self.assertEqual(running.answer, 0)
        self.assertEqual(said, [DRAIN_LINE], "the daemon did not say that the drain had not ended, and only that")
        self.assertTrue(holding.answered(LIMIT_S), "the request did not end")

    @slow_test
    def test_and_a_log_that_fails_on_the_line_of_its_drain_reaches_no_hook_of_the_threads(self) -> None:
        """fb-20261205-235628-56db. As above, but the log fails on the line that the stop writes instead of holding it,
        as one whose stream was closed. The thread that writes the line loses it: what failed does not reach
        threading.excepthook, which would print its traceback to stderr from a daemon thread. The daemon returns 0."""
        local, root = _folder(self), _folder(self)
        _rests(self)
        held = threading.Event()  # A request holds the lock of the coordinator.
        lets_go = threading.Event()  # That request lets the lock go.
        stopping = threading.Event()  # From here on the log of the daemon fails.
        self.addCleanup(lets_go.set)
        said: list[str] = []
        hooked: list[str] = []

        def log(message: str) -> None:
            if stopping.is_set():
                said.append(message)
                raise ValueError("I/O operation on closed file.")

        box = _Box(root, cleanup_limit_s=CLEANUP_LIMIT_S)
        coordinator = box.coordinator

        def holds() -> None:
            with coordinator._condition:
                held.set()
                lets_go.wait(3 * LIMIT_S)

        state = loopback.ServerState("k", coordination=coordinator)
        stop, watchdog = _Stop(), _Watchdog()
        hook = patch.object(threading, "excepthook", lambda args: hooked.append(getattr(args.thread, "name", "?")))
        earlier = set(threading.enumerate())
        with hook, _a_daemon(self, local, state, watchdog):
            running = _Call(lambda: daemon.run_daemon(_config(log), stop=stop))
            self.assertTrue(watchdog.installed.wait(SOON_S), "the daemon did not get to its wait")
            holding = _Call(holds)  # A request of some session.
            self.assertTrue(held.wait(SOON_S), "nobody holds the lock of the coordinator")
            stopping.set()
            stop.set()
            self.assertTrue(running.answered(LIMIT_S), "the daemon did not return")
            # The thread that says the line can still be between said.append and its raise: the hook stays the
            # patch until that thread ends.
            for thread in set(threading.enumerate()) - earlier:
                if thread.name == "dayz-mcp-release-drain-log":
                    thread.join(LIMIT_S)
                    self.assertFalse(thread.is_alive(), "the thread that says the line did not end")
            lets_go.set()
        self.assertEqual(running.answer, 0)
        self.assertEqual(
            said, [DRAIN_LINE], "the daemon did not try to say that the drain had not ended, and only that"
        )
        self.assertEqual(hooked, [], "what the log raised reached threading.excepthook")
        self.assertTrue(holding.answered(LIMIT_S), "the request did not end")


if __name__ == "__main__":
    unittest.main()
