"""fb-20261222-172046-9956: a run is not extended while an external turn holds the box.

``python -m dayz_mcp.box_turn run`` gives the shared box to a program outside
dayz-mcp: its entry in the shared queue is claimed only while no DayZ lives.
A launch that extends a run (one that adds or replaces a client in it) looked
only at the processes and the ports, never at the queue, so it launched over
the claimed external turn. Now it is refused with the reason a new launch
gets, before anything of the run is touched, and a queue that cannot be read
refuses it after the same retries.
"""
from __future__ import annotations

import dataclasses
import time
import unittest

from dayz_mcp import shared_box_queue
from dayz_mcp.process_lifecycle import RunRecord
from dayz_mcp.session_coordination import ClientIdentity
from tests.box_start_helpers import (
    LOCKED,
    MINE,
    NO_QUEUE,
    NO_WRITE,
    RUN_ID,
    Start,
)
from tests.process_lifecycle_helpers import IDENTITY_A, IDENTITY_B, process, snapshot

EXTERNAL = ClientIdentity(
    "unknown", 33, 3, "2026-07-15T00:00:02Z", "external:other:1", "external"
)
_SERVER_PID, _CLIENT_PID = 6161, 9001


def _external_touch(start: Start, ticket: object = None, *, claim: bool) -> dict[str, object]:
    return start.coordinator.box_wait_touch(
        EXTERNAL,
        ticket,
        claim=claim,
        kind="external",
        instance="external",
        holder="external",
        purpose="box_turn",
    )


def external_claims(start: Start) -> None:
    """An external turn has the box: its entry is the claimed head of the queue."""
    joined = _external_touch(start, claim=False)
    held = _external_touch(start, joined["box_ticket"], claim=True)
    assert held.get("box_claimed") is True, held


def external_waits(start: Start) -> None:
    """An external turn is in the queue, still waiting for its turn."""
    joined = _external_touch(start, claim=False)
    assert joined.get("box_claimed") is False, joined


def recorded(start: Start) -> RunRecord:
    run = start.runs.get(RUN_ID)
    assert run is not None
    return run


def live_run(
    start: Start,
    roles: tuple[str, ...] = ("server",),
    *,
    witness: bool = False,
) -> dict[str, object]:
    """A RUNNING run of session A with those processes, and the client that extends it."""
    start.there.add(MINE)
    rows = []
    for pid, role in ((_SERVER_PID, "server"), (_CLIENT_PID, "client")):
        if role in roles:
            item = process(pid, role)
            start.guard.snapshots[pid] = snapshot(item)
            rows.append(item)
    start.runs.add(
        RunRecord(
            RUN_ID,
            IDENTITY_A.session_id,
            start.lease_id,
            "RUNNING",
            "start",
            "@ExampleMod",
            "profiles",
            "mission",
            rows,
        )
    )
    request: dict[str, object] = {
        "argv": [str(start.game / "DayZDiag_x64.exe"), "-connect=127.0.0.1", "-port=2302"],
        "cwd": str(start.game),
        "role": "client",
        "window_style": "normal",
        "run_id": RUN_ID,
    }
    if witness:
        request["replace_if_not_polling_since"] = int((time.time() - 1.0) * 1000)
    return request


class RecordingBindings:
    """Instance bindings that only record what the launch asked them to do."""

    def __init__(self) -> None:
        self.events: list[tuple[object, ...]] = []

    def retire_role(self, run_id: str, role: str, reason: str) -> None:
        self.events.append(("retire_role", run_id, role, reason))

    def prepare(self, run_id: str, role: str, profiles_dir: str) -> str:
        self.events.append(("prepare", run_id, role))
        return "minted-instance"

    def confirm(self, minted: str, record: object) -> None:
        self.events.append(("confirm", minted))


def hung_client_witness(start: Start) -> RecordingBindings:
    """The bridge row of a client that has not polled for this generation."""
    start.lifecycle.bridge_probe = lambda: {
        "peers": {
            "client": {"last_poll_age_s": 999.0, "bound_last_poll_age_s": None}
        }
    }
    bindings = RecordingBindings()
    start.lifecycle.bindings = bindings
    return bindings


def its_run_holds_the_claim(start: Start) -> None:
    """Session A's run is the claimed head of the queue, with session B waiting behind."""
    joined = start.coordinator.box_wait_touch(IDENTITY_A)
    ticket = str(joined["box_ticket"])
    held = start.coordinator.box_wait_touch(IDENTITY_A, ticket, claim=True)
    assert held.get("box_claimed") is True, held
    reason = shared_box_queue.bind_run(
        IDENTITY_A.session_id,
        ticket,
        RUN_ID,
        now=start.date(),
        root=start.shared,
    )
    assert reason is None, reason
    behind = start.coordinator.box_wait_touch(IDENTITY_B)
    assert behind.get("box_claimed") is False, behind


class StartCase(unittest.TestCase):
    def refused(self, start: Start, answer: dict[str, object], reason: str, stage: str | None) -> None:
        self.assertEqual((answer.get("error"), answer.get("_http_status")), ("active_run_exists", 409), answer)
        self.assertEqual(start.refusals(), [(reason, stage)])
        self.assertEqual((start.launches, start.guard.terminate_calls), ([], []))
        self.assertEqual(start.active_runs(), ["RUNNING"])

    def launched(self, start: Start, answer: dict[str, object], begin: float = 0.0, end: float = 0.0) -> None:
        self.assertEqual((answer.get("state"), answer.get("error")), ("RUNNING", None), answer)
        self.assertEqual(len(start.launches), 1, start.launches)
        self.assertTrue(begin <= start.launches[0][0] <= end, start.launches)
        self.assertEqual(start.refusals(), [])
        self.assertEqual(start.guard.terminate_calls, [])
        self.assertEqual(sorted(item.role for item in recorded(start).processes), ["client", "server"])


class AnExtensionWhileAnExternalTurnIsClaimed(StartCase):
    def test_an_external_turn_that_holds_the_box_refuses_it(self) -> None:
        start = Start(self)
        external_claims(start)
        request = live_run(start)
        before = dataclasses.asdict(recorded(start))

        answer = start.starts(request)

        self.refused(start, answer, "box_queue_ahead", None)
        self.assertEqual(answer, {"error": "active_run_exists", "_http_status": 409})
        self.assertEqual(dataclasses.asdict(recorded(start)), before)
        # The queue is left as the external turn wrote it.
        self.assertEqual(start.queue(), [(EXTERNAL.session_id, "claimed", None)])

    def test_the_client_it_would_replace_is_not_ended(self) -> None:
        start = Start(self)
        external_claims(start)
        request = live_run(start, ("server", "client"))
        before = dataclasses.asdict(recorded(start))

        answer = start.starts(request)

        self.refused(start, answer, "box_queue_ahead", None)
        self.assertEqual(dataclasses.asdict(recorded(start)), before)

    def test_a_claim_made_after_the_first_look_refuses_it_before_the_spawn(self) -> None:
        start = Start(self)
        request = live_run(start)
        # The turn claims after the admission look passed, before the last look.
        start.then.append(lambda start=start: external_claims(start))

        answer = start.starts(request)

        self.refused(start, answer, "box_queue_ahead", "pre_launch")
        self.assertEqual(start.now, 0.0)
        self.assertEqual(recorded(start).state, "RUNNING")
        self.assertEqual([item.pid for item in recorded(start).processes], [_SERVER_PID])

    def test_a_claim_made_after_the_first_look_refuses_it_before_the_client_is_replaced(self) -> None:
        start = Start(self)
        bindings = hung_client_witness(start)
        request = live_run(start, ("server", "client"), witness=True)
        before = dataclasses.asdict(recorded(start))
        start.then.append(lambda start=start: external_claims(start))

        answer = start.starts(request)

        self.refused(start, answer, "box_queue_ahead", "pre_launch")
        self.assertEqual(start.guard.terminate_calls, [])
        self.assertEqual(bindings.events, [])
        self.assertEqual(dataclasses.asdict(recorded(start)), before)
        self.assertEqual(
            [item.pid for item in recorded(start).processes],
            [_SERVER_PID, _CLIENT_PID],
        )

    def test_a_claim_made_after_the_first_look_refuses_before_the_instance_is_prepared(self) -> None:
        start = Start(self)
        bindings = hung_client_witness(start)
        request = live_run(start)
        start.then.append(lambda start=start: external_claims(start))

        answer = start.starts(request)

        self.refused(start, answer, "box_queue_ahead", "pre_launch")
        self.assertEqual(bindings.events, [])

    def test_a_refusal_at_the_last_look_keeps_the_claim_of_its_run(self) -> None:
        for what in (NO_QUEUE, LOCKED):
            with self.subTest(what):
                start = Start(self)
                its_run_holds_the_claim(start)
                request = live_run(start)
                start.then.append(lambda start=start, what=what: start.fails(what))
                before = [(IDENTITY_A.session_id, "claimed", RUN_ID), (IDENTITY_B.session_id, "waiting", None)]
                self.assertEqual(start.queue(), before)

                answer = start.starts(request)

                self.refused(start, answer, "box_queue_unreadable", "pre_launch")
                self.assertEqual(start.queue(), before)
                self.assertEqual(recorded(start).state, "RUNNING")
                self.assertEqual([item.pid for item in recorded(start).processes], [_SERVER_PID])

    def test_a_claim_during_the_role_replacement_refuses_it_before_the_spawn(self) -> None:
        start = Start(self)
        hung_client_witness(start)
        request = live_run(start, ("server", "client"), witness=True)
        original = start.lifecycle._ports_released

        def claim_then_scan(pids: set[int]) -> str | None:
            external_claims(start)
            return original(pids)

        start.lifecycle._ports_released = claim_then_scan  # type: ignore[method-assign]

        answer = start.starts(request)

        self.assertEqual(
            (answer.get("error"), answer.get("_http_status"), answer.get("state")),
            ("active_run_exists", 409, "RUNNING"),
            answer,
        )
        self.assertEqual(start.refusals(), [("box_queue_ahead", "pre_launch")])
        self.assertEqual(start.launches, [])
        self.assertEqual(start.queue(), [(EXTERNAL.session_id, "claimed", None)])
        # The refusal keeps the run RUNNING with the role it already replaced gone.
        self.assertEqual(recorded(start).state, "RUNNING")
        self.assertEqual([item.pid for item in recorded(start).processes], [_SERVER_PID])

    def test_a_claim_during_the_instance_preparation_refuses_it_before_the_spawn(self) -> None:
        start = Start(self)
        bindings = hung_client_witness(start)
        request = live_run(start)
        original = bindings.prepare

        def claim_then_prepare(run_id: str, role: str, profiles_dir: str) -> str:
            external_claims(start)
            return original(run_id, role, profiles_dir)

        bindings.prepare = claim_then_prepare  # type: ignore[method-assign]
        before_run = dataclasses.asdict(recorded(start))

        answer = start.starts(request)

        self.assertEqual(
            (answer.get("error"), answer.get("_http_status"), answer.get("state")),
            ("active_run_exists", 409, "RUNNING"),
            answer,
        )
        self.assertEqual(start.refusals(), [("box_queue_ahead", "pre_launch")])
        self.assertEqual(start.launches, [])
        self.assertEqual(start.queue(), [(EXTERNAL.session_id, "claimed", None)])
        self.assertEqual(dataclasses.asdict(recorded(start)), before_run)
        self.assertEqual(recorded(start).state, "RUNNING")

    def test_a_queue_that_cannot_be_read_refuses_it_after_the_retries(self) -> None:
        # A locked queue takes its 5 s of wait on each read before it fails.
        ends = {NO_QUEUE: (10.0, 11.0), LOCKED: (15.0, 17.0)}
        for what, (begin, end) in ends.items():
            with self.subTest(what):
                start = Start(self)
                start.fails(what)
                request = live_run(start)

                answer = start.starts(request)

                self.refused(start, answer, "box_queue_unreadable", None)
                self.assertEqual(answer, {"error": "active_run_exists", "_http_status": 409})
                self.assertTrue(begin <= start.now <= end, start.now)


class AnExtensionThatGoesOn(StartCase):
    def test_an_empty_queue_lets_it_launch(self) -> None:
        start = Start(self)
        request = live_run(start)
        self.launched(start, start.starts(request))

    def test_an_external_turn_that_waits_lets_it_launch(self) -> None:
        start = Start(self)
        external_waits(start)
        request = live_run(start)

        self.launched(start, start.starts(request))

        self.assertEqual(start.queue(), [(EXTERNAL.session_id, "waiting", None)])

    def test_the_claim_of_its_own_session_lets_it_launch(self) -> None:
        start = Start(self)
        start.claims()
        request = live_run(start)
        self.launched(start, start.starts(request))

    def test_the_claim_of_another_session_of_the_daemon_lets_it_launch(self) -> None:
        start = Start(self)
        joined = start.coordinator.box_wait_touch(IDENTITY_B)
        held = start.coordinator.box_wait_touch(IDENTITY_B, joined["box_ticket"], claim=True)
        self.assertTrue(held.get("box_claimed"), held)
        request = live_run(start)
        self.launched(start, start.starts(request))

    def test_a_queue_that_cannot_be_written_lets_it_launch(self) -> None:
        # An extension books nothing in the queue, so only a read can refuse it.
        start = Start(self)
        start.fails(NO_WRITE)
        request = live_run(start)
        self.launched(start, start.starts(request))


class ANewLaunch(StartCase):
    """A new launch behaves as before."""

    def test_an_external_turn_that_holds_the_box_still_refuses_it(self) -> None:
        start = Start(self)
        external_claims(start)

        answer = start.starts()

        self.assertEqual(answer, {"error": "active_run_exists", "_http_status": 409})
        self.assertEqual(start.refusals(), [("box_claimed", None)])
        self.assertEqual((start.launches, start.active_runs()), ([], []))

    def test_an_empty_queue_still_lets_it_launch(self) -> None:
        start = Start(self)

        answer = start.starts()

        self.assertEqual((answer.get("state"), answer.get("error")), ("RUNNING", None), answer)
        self.assertEqual(len(start.launches), 1, start.launches)
        self.assertEqual(start.active_runs(), ["RUNNING"])


if __name__ == "__main__":
    unittest.main()
