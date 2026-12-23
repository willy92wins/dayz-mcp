"""#578, the daemon's side: a client run whose server is on another machine.

The client starts with `-connect=<host>` and that host is not loopback, so the
daemon knows the server of the run does not poll here. The run row, the /status
snapshot, the ready verdict and the enqueue gate all say so, while no other run
is live. A run with its server on this machine keeps every answer as it was.
"""

from __future__ import annotations

import dataclasses
import json
import time
import unittest

from dayz_mcp import bridge_errors, bridge_readiness, core, loopback
from dayz_mcp.bridge_readiness import _BRIDGE_COMMAND_TOOLS
from dayz_mcp.process_lifecycle import RUN_STATES, RunManifestStore, RunRecord

from tests.opt_in_helpers import IDENTITY, MODS, RUN, OptInDaemon

REMOTE_HOSTS = ("192.0.2.10", "192.0.2.77")
LOOPBACK_HOSTS = ("127.0.0.1", "127.0.0.2", "localhost", "localhost.", "[::1]")
CLIENT_READS = {
    "action_cursor": {},
    "camera_get": {},
    "chat_read": {},
    "gameplay_state": {},
    "input_describe": {"name": "Space"},
    "ui_tree": {},
    "vehicle_telemetry": {},
}
SERVER_COMMANDS = {
    "query_all_players": {},
    "world_spawn": {"type": "Barrel_Green", "pos": [7500, 0, 7500], "flags": 0, "rotation": 0},
}
REMOTE_HINT = (
    "The server of this run is on another machine: send this to the dayz-mcp of "
    "that machine. This one drives only the client."
)
OTHER_RUN = "44444444-4444-4444-8444-444444444444"


def _status(daemon: OptInDaemon) -> dict[str, object]:
    """What GET /status answers, from which bridge_status and its ready come."""
    return core.build_status(
        daemon.state.status_snapshot(), require_version=False, expected_game_version=None
    )


def _client_argv(daemon: OptInDaemon, connect: str | None = None, *, flag: str = "-connect") -> list[str]:
    argv = [
        str(daemon.diag),
        "-mod=" + MODS,
        "-port=2302",
        "-profiles=" + str(daemon.profiles),
        "-name=Dev",
        "-window",
        "-x=1920",
        "-y=1080",
    ]
    if connect is not None:
        argv.append(f"{flag}={connect}")
    return argv


def _remote_request(daemon: OptInDaemon, connect: str | None = REMOTE_HOSTS[0], **more: object) -> dict[str, object]:
    """A client start that creates its run, as the sealed worker writes it."""
    daemon.arm("client", 9002)
    return daemon.request(role="client", argv=_client_argv(daemon, connect), **more)


def _queued(daemon: OptInDaemon) -> list[object]:
    queues = [
        item
        for queue in daemon.state._bound_queues.values()
        for item in queue
    ] + [
        item
        for queue in daemon.state._legacy_queues.values()
        for item in queue
    ]
    return [item.get("cmd") for item in queues]


class RemoteStartTest(unittest.TestCase):
    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()

    def test_the_row_and_the_status_say_it(self) -> None:
        for build in (False, True):
            for connect in REMOTE_HOSTS:
                with self.subTest(build=build, connect=connect):
                    self.setUp()
                    daemon = self.daemon
                    code, started = daemon.start_both_ways(build, _remote_request(daemon, connect))
                    self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                    self.assertIs(daemon.row()["remote_server"], True)
                    self.assertIs(daemon.stored()["remote_server"], True)
                    self.assertIs(daemon.state.status_snapshot()["remote_server"], True)
                    self.assertIs(_status(daemon)["remote_server"], True)

    def test_the_reserved_row_says_it_too(self) -> None:
        daemon = self.daemon
        body = _remote_request(daemon)
        code, reserved = daemon.start(daemon.envelope("reserve", body))
        self.assertEqual((code, reserved.get("starting_phase")), (200, "reserved"), reserved)
        self.assertIs(daemon.stored()["remote_server"], True)

    def test_the_flag_is_read_in_any_case(self) -> None:
        for flag, connect, expected in (
            ("-CONNECT", REMOTE_HOSTS[0], True),
            ("-Connect", "LOCALHOST", False),
        ):
            with self.subTest(flag=flag, connect=connect):
                self.setUp()
                daemon = self.daemon
                code, started = daemon.start(_remote_request(daemon, connect, flag=flag))
                self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                self.assertEqual("remote_server" in daemon.stored(), expected)

    def test_a_loopback_or_missing_connect_does_not_say_it(self) -> None:
        self.assertIn("remote_server", {field.name for field in dataclasses.fields(RunRecord)})
        for connect in (*LOOPBACK_HOSTS, None):
            with self.subTest(connect=connect):
                self.setUp()
                daemon = self.daemon
                code, started = daemon.start(_remote_request(daemon, connect))
                self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                self.assertNotIn("remote_server", daemon.row())
                self.assertNotIn("remote_server", daemon.stored())
                self.assertNotIn("remote_server", daemon.state.status_snapshot())
                self.assertNotIn("remote_server", _status(daemon))

    def test_a_client_joining_a_local_run_does_not_turn_it_on(self) -> None:
        daemon = self.daemon
        self.assertIn("remote_server", {field.name for field in dataclasses.fields(RunRecord)})
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        daemon.arm("client", 9002)
        joining = daemon.request(
            role="client",
            run_id=RUN,
            new_run_id=None,
            launch_operation_id=None,
            storage_seal=None,
            argv=_client_argv(daemon, REMOTE_HOSTS[0]),
            replace_if_not_polling_since=int(time.time() * 1000),
        )
        code, joined = daemon.start(joining)
        self.assertEqual((code, joined.get("state")), (200, "RUNNING"), joined)
        self.assertNotIn("remote_server", daemon.stored())
        self.assertNotIn("remote_server", _status(daemon))

    def test_a_server_or_offline_process_cannot_join_it_and_a_client_can(self) -> None:
        daemon = self.daemon
        code, started = daemon.start(_remote_request(daemon))
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
        before = daemon.stored()
        for role in ("server", "offline"):
            with self.subTest(role=role):
                daemon.arm(role, 9003)
                joining = daemon.request(
                    role=role,
                    run_id=RUN,
                    new_run_id=None,
                    launch_operation_id=None,
                    storage_seal=None,
                    argv=daemon.argv(server_flag=role == "server"),
                )
                code, refused = daemon.start(joining)
                self.assertEqual((code, refused.get("error")), (409, "run_not_extensible"), refused)
                self.assertEqual((len(daemon.launcher.calls), daemon.stored()), (1, before))
        daemon.arm("client", 9004)
        joining = daemon.request(
            role="client",
            run_id=RUN,
            new_run_id=None,
            launch_operation_id=None,
            storage_seal=None,
            argv=_client_argv(daemon, REMOTE_HOSTS[0]),
            replace_if_not_polling_since=int(time.time() * 1000),
        )
        code, refused = daemon.start(joining)
        # A client is not refused by the remote gate; the other rules of today
        # still apply (a client-only run refuses to empty itself).
        self.assertNotEqual(refused.get("error"), "run_not_extensible", refused)
        self.assertIs(daemon.stored()["remote_server"], True)

    def test_a_client_label_with_a_server_argv_is_not_a_remote_server(self) -> None:
        daemon = self.daemon
        daemon.arm("client", 9002)
        argv = _client_argv(daemon, REMOTE_HOSTS[0]) + ["-server"]
        code, started = daemon.start(daemon.request(role="client", argv=argv))
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
        self.assertNotIn("remote_server", daemon.stored())
        self.assertNotIn("remote_server", _status(daemon))

    def test_a_client_label_with_a_server_argv_cannot_join_a_remote_run(self) -> None:
        daemon = self.daemon
        code, started = daemon.start(_remote_request(daemon))
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
        before = daemon.stored()
        daemon.arm("client", 9003)
        joining = daemon.request(
            role="client",
            run_id=RUN,
            new_run_id=None,
            launch_operation_id=None,
            storage_seal=None,
            argv=_client_argv(daemon, REMOTE_HOSTS[0]) + ["-server"],
            replace_if_not_polling_since=int(time.time() * 1000),
        )
        code, refused = daemon.start(joining)
        self.assertEqual((code, refused.get("error")), (409, "run_not_extensible"), refused)
        self.assertEqual((len(daemon.launcher.calls), daemon.stored()), (1, before))

    def test_the_next_daemon_reads_it_back(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(_remote_request(daemon))[0], 200)
        loaded = RunManifestStore(daemon.paths).get(RUN)
        self.assertIs(loaded.remote_server, True)
        # A key of a later version is ignored, as this one is by an older daemon.
        self.assertIs(
            RunRecord.from_payload({**daemon.stored(), "of_a_later_version": {"x": 1}}).remote_server,
            True,
        )
        legacy = {key: value for key, value in daemon.stored().items() if key != "remote_server"}
        self.assertIs(RunRecord.from_payload(legacy).remote_server, False)

    def test_a_run_without_it_stores_no_key(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        self.assertNotIn("remote_server", daemon.stored())
        self.assertIs(RunRecord.from_payload(daemon.stored()).remote_server, False)

    def test_a_value_that_is_not_a_bool_is_not_read(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(_remote_request(daemon))[0], 200)
        for value in (1, 0, "true", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RunRecord.from_payload({**daemon.stored(), "remote_server": value})


class InForceTest(unittest.TestCase):
    """The fact holds only while every live row is such a run, and there is one."""

    def remote_daemon(self) -> OptInDaemon:
        daemon = OptInDaemon(self)
        daemon.arm()
        code, started = daemon.start(_remote_request(daemon))
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
        self.assertIs(_status(daemon)["remote_server"], True)
        return daemon

    def test_it_ends_when_the_run_is_over(self) -> None:
        daemon = self.remote_daemon()
        self.assertIs(_status(daemon)["remote_server"], True)
        code, stopped = daemon.route("stop", lease_token=daemon.token, run_id=RUN)
        self.assertEqual((code, stopped.get("state")), (200, "EXITED"), stopped)
        self.assertNotIn("remote_server", daemon.state.status_snapshot())
        self.assertNotIn("remote_server", _status(daemon))

    def test_it_holds_in_every_state_but_over(self) -> None:
        daemon = self.remote_daemon()
        running = daemon.store.get(RUN)
        for state in sorted(RUN_STATES - {"EXITED"}):
            with self.subTest(state=state):
                row = RunRecord.from_payload(dataclasses.asdict(running))
                row.state = state
                row.starting_phase = None
                if state in {"RUNNING_IDLE", "UNRECONCILED"}:
                    row.owner_session_id = row.owner_lease_id = None
                daemon.store.replace(row)
                self.assertIs(daemon.state.status_snapshot()["remote_server"], True)
                self.assertIs(_status(daemon)["remote_server"], True)

    def test_another_live_row_ends_it_in_every_state(self) -> None:
        for other_state in sorted(RUN_STATES - {"EXITED"}):
            with self.subTest(state=other_state):
                daemon = self.remote_daemon()
                other = RunRecord.from_payload(dataclasses.asdict(daemon.store.get(RUN)))
                other.run_id = OTHER_RUN
                other.remote_server = False
                other.state = other_state
                other.starting_phase = None
                if other_state in {"RUNNING_IDLE", "UNRECONCILED"}:
                    other.owner_session_id = other.owner_lease_id = None
                daemon.store.add(other)
                self.assertNotIn("remote_server", daemon.state.status_snapshot())
                self.assertNotIn("remote_server", _status(daemon))
                code, answer = daemon.command("query_all_players", {})
                self.assertNotEqual(answer.get("error"), "server_remote", answer)

    def test_a_server_command_is_refused_only_while_it_is_in_force(self) -> None:
        daemon = self.remote_daemon()
        code, answer = daemon.command("query_all_players", {})
        self.assertEqual((code, answer.get("error")), (409, "server_remote"), answer)
        self.assertEqual(daemon.route("stop", lease_token=daemon.token, run_id=RUN)[0], 200)
        code, answer = daemon.command("query_all_players", {})
        self.assertNotEqual(answer.get("error"), "server_remote", answer)


class CommandTest(unittest.TestCase):
    """The seven client reads queue; a server command is refused at once."""

    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()
        daemon = self.daemon
        code, started = daemon.start(_remote_request(daemon))
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
        binding = next(binding for binding in daemon.state._bindings.values() if binding.role == "client")
        code, polled = daemon.state.record_poll(
            "client",
            core.EXPECTED_BRIDGE_VERSION + "~1.28.0",
            instance=binding.instance,
            source_pid=binding.pid,
            source_creation_time=binding.creation_time_utc,
            caps=",".join(sorted(_BRIDGE_COMMAND_TOOLS["client"])),
        )
        self.assertEqual(code, 200, polled)

    def test_the_ready_verdict_ignores_the_server_peer_while_the_client_polls(self) -> None:
        def verdict(snapshot: dict[str, object]) -> dict[str, object]:
            return bridge_readiness.compute_bridge_ready(
                core.build_status(snapshot, require_version=False, expected_game_version=None)
            )

        snapshot = self.daemon.state.status_snapshot()
        self.assertEqual(verdict(snapshot), {"ready": True, "reason": "ready"})
        legacy = dict(snapshot)
        self.assertIs(legacy.pop("remote_server"), True)
        self.assertEqual(verdict(legacy), {"ready": False, "reason": "server_poll_stale"})

    def test_the_seven_client_reads_reach_the_queue(self) -> None:
        daemon = self.daemon
        self.assertIs(_status(daemon)["remote_server"], True)
        for cmd, args in CLIENT_READS.items():
            with self.subTest(cmd=cmd):
                code, answer = daemon.command(cmd, args)
                self.assertEqual(code, 200, answer)
        self.assertEqual(_queued(daemon), list(CLIENT_READS))

    def test_a_server_read_and_a_mutation_are_refused_with_the_hint(self) -> None:
        daemon = self.daemon
        for cmd, args in SERVER_COMMANDS.items():
            with self.subTest(cmd=cmd):
                code, answer = daemon.command(cmd, args)
                self.assertEqual(
                    (code, answer.get("error"), answer.get("run_id")),
                    (409, "server_remote", RUN),
                    answer,
                )
                self.assertEqual(answer.get("hint"), REMOTE_HINT)
                self.assertEqual(
                    bridge_errors._public_enqueue_error(answer), "server_remote: " + REMOTE_HINT
                )
        self.assertEqual(_queued(daemon), [])

    def test_so_is_exec_enforce(self) -> None:
        daemon = self.daemon
        code, answer = daemon.state.enqueue_command(
            "exec_enforce",
            {"expr": "Print(1)"},
            identity_payload=IDENTITY.to_payload(),
            lease_token=daemon.token,
        )
        self.assertEqual((code, answer.get("error"), answer.get("run_id")), (409, "server_remote", RUN), answer)
        self.assertEqual(_queued(daemon), [])
        self.assertEqual(daemon.exec_audited, [])

    def test_the_lease_comes_first(self) -> None:
        args = SERVER_COMMANDS["world_spawn"]
        code, answer = self.daemon.command("world_spawn", args, lease=False)
        self.assertNotEqual(code, 200)
        self.assertEqual(answer.get("error"), "lease_required", answer)
        code, answer = self.daemon.command("world_spawn", args)
        self.assertEqual((code, answer.get("error")), (409, "server_remote"), answer)

    def test_the_answer_keeps_the_client_queue_too(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.command("camera_get", {})[0], 200)
        code, answer = daemon.command("query_all_players", {})
        self.assertEqual((code, answer.get("error")), (409, "server_remote"), answer)
        self.assertEqual(_queued(daemon), ["camera_get"])


class RegistrationTest(unittest.TestCase):
    def test_the_code_is_published_with_its_next_tool(self) -> None:
        self.assertIn("server_remote", bridge_readiness.READY_REASONS)
        self.assertEqual(bridge_readiness._READY_NEXT_TOOLS["server_remote"], "bridge_status")
        self.assertIn("server_remote", bridge_errors._REMOTE_ERROR_CODES)
        self.assertEqual(bridge_errors._remote_error_code({"error": "server_remote"}), "server_remote")

    def test_the_status_description_names_it(self) -> None:
        from dayz_mcp import server

        description = server._bridge_status_description()
        self.assertIn("server_remote", description)
        self.assertIn("remote_server", description)


LIVE_CLIENT = {
    "last_poll_age_s": 0.2,
    "version_state": "ok",
    "binding_state": "BOUND",
    "bound_last_poll_age_s": 0.2,
}
STALE_SERVER = {
    "last_poll_age_s": 900.0,
    "version_state": "ok",
    "binding_state": "BOUND",
    "bound_last_poll_age_s": 900.0,
}
CLIENT_CASES: tuple[tuple[dict[str, object], object], ...] = (
    ({}, "client_not_polling"),
    ({"binding_state": "BOUND"}, "binding_not_ready"),
    ({"binding_state": "STARTING"}, "binding_not_ready"),
    ({"binding_state": "AMBIGUOUS"}, "binding_ambiguous"),
    ({"binding_state": "RETIRED"}, "binding_retired"),
    ({"binding_state": "UNBOUND"}, "client_not_polling"),
    ({"binding_state": "LEGACY_UNBOUND", "last_poll_age_s": 0.2}, "legacy_unbound"),
    ({"binding_state": "LEGACY_UNBOUND"}, "client_not_polling"),
    ({**LIVE_CLIENT, "version_state": "legacy_blocked"}, "client_legacy_blocked"),
    ({**LIVE_CLIENT, "version_state": "version_mismatch"}, "version_mismatch"),
    ({**LIVE_CLIENT, "bound_last_poll_age_s": 900.0}, "client_not_polling"),
    ({**LIVE_CLIENT, "binding_state": "BOUND", "bound_last_poll_age_s": None}, "binding_not_ready"),
    (LIVE_CLIENT, True),
)
SERVER_NOISE: tuple[dict[str, object], ...] = (
    {},
    STALE_SERVER,
    {"binding_state": "AMBIGUOUS"},
    {"binding_state": "RETIRED"},
    {**STALE_SERVER, "version_state": "version_mismatch"},
)


class ReadinessTest(unittest.TestCase):
    """With the key the verdict judges only the client, in the order of today."""

    def test_a_table_over_the_states_of_the_client(self) -> None:
        for server in SERVER_NOISE:
            for client, expected in CLIENT_CASES:
                with self.subTest(server=server, client=client):
                    status = {
                        "remote_server": True,
                        "server_peer": server,
                        "client_peer": client,
                    }
                    verdict = bridge_readiness.compute_bridge_ready(status)
                    if expected is True:
                        self.assertEqual(verdict, {"ready": True, "reason": "ready"})
                    else:
                        self.assertEqual(verdict, {"ready": False, "reason": expected})

    def test_without_the_key_the_same_snapshot_is_server_poll_stale(self) -> None:
        status = {"server_peer": STALE_SERVER, "client_peer": LIVE_CLIENT}
        self.assertEqual(
            bridge_readiness.compute_bridge_ready({**status, "remote_server": True}),
            {"ready": True, "reason": "ready"},
        )
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(status),
            {"ready": False, "reason": "server_poll_stale"},
        )

    def test_a_ready_verdict_never_covers_a_local_server(self) -> None:
        status = {"remote_server": True, "server_peer": STALE_SERVER, "client_peer": LIVE_CLIENT}
        self.assertIs(bridge_readiness.compute_bridge_ready(status)["ready"], True)
        local = {"no_bridge": False, **status, "remote_server": False}
        self.assertNotEqual(bridge_readiness.compute_bridge_ready(local)["reason"], "ready")

    def test_only_the_daemons_true_counts(self) -> None:
        status = {"server_peer": STALE_SERVER, "client_peer": LIVE_CLIENT}
        self.assertEqual(
            bridge_readiness.compute_bridge_ready({**status, "remote_server": True}),
            {"ready": True, "reason": "ready"},
        )
        for value in (False, None, 1, "true"):
            with self.subTest(value=value):
                self.assertEqual(
                    bridge_readiness.compute_bridge_ready({**status, "remote_server": value}),
                    bridge_readiness.compute_bridge_ready(status),
                )

    def test_no_bridge_still_wins(self) -> None:
        status = {
            "no_bridge": True,
            "remote_server": True,
            "server_peer": STALE_SERVER,
            "client_peer": LIVE_CLIENT,
        }
        self.assertEqual(
            bridge_readiness.compute_bridge_ready({**status, "no_bridge": False}),
            {"ready": True, "reason": "ready"},
        )
        self.assertEqual(
            bridge_readiness.compute_bridge_ready(status),
            {"ready": False, "reason": "bridge_disabled"},
        )
        self.assertEqual(
            bridge_readiness._server_read_ready(status),
            {"ready": False, "reason": "bridge_disabled"},
        )

    def test_a_server_read_answers_the_new_reason(self) -> None:
        status = {"remote_server": True, "server_peer": LIVE_CLIENT, "client_peer": LIVE_CLIENT}
        self.assertEqual(
            bridge_readiness._server_read_ready(status),
            {"ready": False, "reason": "server_remote"},
        )

    def test_a_server_verb_reason_is_not_a_wait(self) -> None:
        status = {"remote_server": True, "server_peer": {}, "client_peer": {}}
        self.assertEqual(
            bridge_readiness._game_not_ready_reason(status, "server"), "server_remote"
        )


if __name__ == "__main__":
    unittest.main()
