"""fb-20261202-151343-64b9, the daemon's side: a server run that loads no @DayZ_MCP.

The bridge costs server time (its own OnUpdate and polls), so a run that measures
the server wants to be without it. The daemon prepares no bridge instance for
such a run, its row says so, and every bridge command answers bridge_disabled at
once instead of waiting for a peer that will never poll. A run with the bridge
leaves the manifest, the status and every answer as they were.

No tool offers it yet: the sealed request that carries it comes later.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import unittest
from unittest.mock import patch

from dayz_mcp import bridge_errors, bridge_readiness, core, daemon as daemon_module, loopback
from dayz_mcp.process_lifecycle import RUN_STATES, RunManifestStore, RunRecord

from tests.opt_in_helpers import IDENTITY, MODS, OPERATION, RUN, OptInDaemon
from tests._tiers import slow_test

# The keys of a run in runs.json before this change. A run with the bridge keeps
# exactly these: an older daemon, the status and the recovery hash read them.
STORED_KEYS = {
    "run_id",
    "owner_session_id",
    "owner_lease_id",
    "state",
    "label",
    "mod",
    "profiles",
    "mission",
    "processes",
    "launch_operation_id",
    "launch_request_sha256",
    "launch_acknowledged",
    "daemon_generation_at_launch",
    "storage_rotated",
    "storage_backup",
    "storage_reset_notice",
    "starting_phase",
}
# Every bridge command that takes no arguments, and two that do.
COMMANDS = {
    "action_cursor": {},
    "camera_get": {},
    "chat_read": {},
    "gameplay_state": {},
    "loadout_get": {},
    "player_respawn": {},
    "query_all_players": {},
    "query_player_state": {},
    "restore_gameplay": {},
    "ui_pause": {},
    "ui_tree": {},
    "vehicle_release": {},
    "vehicle_telemetry": {},
    "weapon_fire": {},
    "weapon_state": {},
    "world_time_get": {},
    "world_spawn": {"type": "Barrel_Green", "pos": [7500, 0, 7500], "flags": 0, "rotation": 0},
}


def _status(daemon: OptInDaemon) -> dict[str, object]:
    """What GET /status answers, from which bridge_status and its ready come."""
    return core.build_status(
        daemon.state.status_snapshot(), require_version=False, expected_game_version=None
    )


class StartTest(unittest.TestCase):
    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()

    def test_no_instance_is_prepared_and_the_row_says_so(self) -> None:
        for build in (False, True):
            with self.subTest(build=build):
                self.setUp()
                daemon = self.daemon
                body = daemon.request(no_bridge=True)
                with patch.object(daemon.state, "prepare", wraps=daemon.state.prepare) as prepare:
                    code, started = daemon.start_both_ways(build, body)

                self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                self.assertEqual(prepare.call_count, 0)
                self.assertFalse((daemon.profiles / "dayz_mcp.json").exists())
                self.assertEqual(list(daemon.state._bindings.values()), [])
                self.assertEqual([call[0] for call in daemon.launcher.calls], [body["argv"]])
                self.assertIs(daemon.row()["no_bridge"], True)
                self.assertIs(daemon.stored()["no_bridge"], True)

    def test_a_run_with_the_bridge_is_what_it_was(self) -> None:
        for build in (False, True):
            for extra in ({}, {"no_bridge": False}):
                with self.subTest(build=build, extra=extra):
                    self.setUp()
                    daemon = self.daemon
                    code, started = daemon.start_both_ways(build, daemon.request(**extra))

                    self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                    self.assertTrue((daemon.profiles / "dayz_mcp.json").is_file())
                    self.assertEqual(len(daemon.state._bindings), 1)
                    self.assertEqual(set(daemon.stored()), STORED_KEYS)
                    self.assertNotIn("no_bridge", daemon.row())
                    public = [row for row in daemon.lifecycle.public_status()["runs"] if row["run_id"] == RUN]
                    self.assertNotIn("no_bridge", public[0])

    def test_the_reserved_row_says_it_too(self) -> None:
        daemon = self.daemon
        body = daemon.request(no_bridge=True)
        code, reserved = daemon.start(daemon.envelope("reserve", body))
        self.assertEqual((code, reserved.get("starting_phase")), (200, "reserved"), reserved)
        self.assertIs(daemon.stored()["no_bridge"], True)

    def test_the_bridge_in_the_mods_of_a_run_without_it_is_refused(self) -> None:
        for mods, server_mods in (
            (MODS + r";P:\Mods\@DayZ_MCP", None),
            (r"P:\Mods\@dayz_mcp;" + MODS, None),
            (MODS + ";P:/Mods/@DayZ_MCP/", None),
            (r"P:\Mods\DayZ_MCP", None),
            (MODS, r"P:\Mods\@Admin;P:\Mods\@DayZ_MCP"),
        ):
            for build in (False, True):
                with self.subTest(mods=mods, server_mods=server_mods, build=build):
                    self.setUp()
                    daemon = self.daemon
                    argv = daemon.argv(mods=mods, server_mods=server_mods)
                    code, refused = daemon.start_both_ways(build, daemon.request(argv=argv, no_bridge=True))
                    self.assertEqual(refused.get("error"), "invalid_start_request", refused)
                    self.assertNotEqual(code, 200)
                    daemon.assert_nothing_started()

    def test_the_flags_of_the_mods_are_read_in_any_case(self) -> None:
        for flag, written in (("-mod=", "-MOD="), ("-serverMod=", "-servermod=")):
            with self.subTest(written=written):
                argv = self.daemon.argv(mods="@DayZ_MCP" if flag == "-mod=" else MODS, server_mods="@DayZ_MCP")
                argv = [item.replace(flag, written) for item in argv if flag == "-serverMod=" or "-serverMod=" not in item]
                _code, refused = self.daemon.start(self.daemon.request(argv=argv, no_bridge=True))
                self.assertEqual(refused.get("error"), "invalid_start_request", refused)
                self.daemon.assert_nothing_started()

    def test_a_mod_whose_name_only_looks_like_it_is_another_mod(self) -> None:
        argv = self.daemon.argv(mods=r"P:\Mods\@DayZ_MCP_Tools;P:\Mods\@NotDayZ_MCP", server_mods=r"P:\@DayZ_MCP_dev\@Admin")
        code, started = self.daemon.start(self.daemon.request(argv=argv, no_bridge=True))
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)

    def test_only_a_server_that_creates_its_run_can_be_without_it(self) -> None:
        daemon = self.daemon
        for role in ("client", "offline"):
            with self.subTest(role=role):
                code, refused = daemon.start(daemon.request(role=role, no_bridge=True))
                self.assertEqual(refused.get("error"), "invalid_start_request", refused)
                self.assertNotEqual(code, 200)
                daemon.assert_nothing_started()

    def test_a_process_that_joins_a_run_cannot_turn_the_bridge_off(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        daemon.arm("client", 9002)
        before = daemon.stored()
        for role in ("server", "client", "offline"):
            with self.subTest(role=role):
                joining = daemon.request(
                    role=role, no_bridge=True, run_id=RUN, new_run_id=None, launch_operation_id=None, storage_seal=None
                )
                _code, refused = daemon.start(joining)
                self.assertEqual(refused.get("error"), "invalid_start_request", refused)
                self.assertEqual((len(daemon.launcher.calls), daemon.stored()), (1, before))

    def test_no_process_joins_a_run_without_it(self) -> None:
        # A client in it would never poll, and a run with a live client that no
        # bridge names is kept from everyone once its launcher is gone.
        daemon = self.daemon
        self.assertEqual(daemon.start(daemon.request(no_bridge=True))[0], 200)
        before = daemon.stored()
        daemon.arm("client", 9002)
        for role in ("client", "server", "offline"):
            for flag in ({}, {"no_bridge": False}):
                for mods in (MODS, MODS + r";P:\Mods\@DayZ_MCP"):
                    with self.subTest(role=role, flag=flag, mods=mods):
                        joining = daemon.request(
                            role=role, run_id=RUN, new_run_id=None, launch_operation_id=None, storage_seal=None,
                            argv=daemon.argv(mods=mods, server_flag=role == "server"), **flag,
                        )
                        code, refused = daemon.start(joining)
                        self.assertEqual((code, refused.get("error")), (409, "run_not_extensible"), refused)
                        self.assertEqual((len(daemon.launcher.calls), daemon.stored()), (1, before))
        self.assertFalse((daemon.profiles / "dayz_mcp.json").exists())

    def test_a_client_still_joins_a_run_with_it(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        daemon.arm("client", 9002)
        joining = daemon.request(
            role="client", run_id=RUN, new_run_id=None, launch_operation_id=None, storage_seal=None,
            argv=daemon.argv(server_flag=False),
        )
        code, joined = daemon.start(joining)
        self.assertEqual((code, joined.get("state")), (200, "RUNNING"), joined)

    def test_a_flag_that_is_not_a_bool_is_refused(self) -> None:
        daemon = self.daemon
        for value in (1, 0, "true", "", [], {}):
            with self.subTest(value=value):
                _code, refused = daemon.start(daemon.request(no_bridge=value))
                self.assertEqual(refused.get("error"), "invalid_start_request", refused)
                daemon.assert_nothing_started()


class CommandTest(unittest.TestCase):
    """The bridge commands while a run without the bridge is there."""

    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()

    def run_without_bridge(self) -> OptInDaemon:
        code, started = self.daemon.start(self.daemon.request(no_bridge=True))
        self.assertEqual(code, 200, started)
        return self.daemon

    def assert_refused(self, daemon: OptInDaemon) -> None:
        for cmd, args in COMMANDS.items():
            with self.subTest(cmd=cmd):
                code, answer = daemon.command(cmd, args)
                self.assertEqual((code, answer.get("error"), answer.get("run_id")), (409, "bridge_disabled", RUN), answer)
        self.assertEqual([queue for queue in daemon.state._legacy_queues.values() if queue], [])
        self.assertEqual([queue for queue in daemon.state._bound_queues.values() if queue], [])

    def test_every_command_is_refused_at_once_and_nothing_is_queued(self) -> None:
        self.assert_refused(self.run_without_bridge())

    @slow_test
    def test_nothing_that_a_peer_said_before_answers_first(self) -> None:
        # The gate of the bridge's version looks at the last poll of each peer,
        # which outlives its run, and at whether one is asked for at all.
        for require_version in (False, True):
            for version in (None, "12~1.28.0", "13~1.28.0", "not a version"):
                with self.subTest(require_version=require_version, version=version):
                    self.daemon = OptInDaemon(self, require_version=require_version)
                    self.daemon.arm()
                    if version is not None:
                        for peer in ("server", "client"):
                            self.daemon.state._poll_versions[peer] = version
                    self.assert_refused(self.run_without_bridge())

    def test_nor_do_the_commands_with_a_gate_of_their_own(self) -> None:
        daemon = self.run_without_bridge()
        destination = {"generation": "g", "peers": {"server": {"run_id": RUN, "binding_token": "t"}}}
        for fence in ({}, {"expected_fence": destination}):
            for cmd, args in (("exec_enforce", {"expr": "Print(1)"}), ("world_spawn", COMMANDS["world_spawn"])):
                with self.subTest(cmd=cmd, fence=bool(fence)):
                    code, answer = daemon.state.enqueue_command(
                        cmd, args, identity_payload=IDENTITY.to_payload(), lease_token=daemon.token, **fence
                    )
                    self.assertEqual(
                        (code, answer.get("error"), answer.get("run_id")), (409, "bridge_disabled", RUN), answer
                    )
        # Nothing was written down as sent.
        self.assertEqual(daemon.exec_audited, [])

    def test_so_it_is_while_the_build_runs(self) -> None:
        code, reserved = self.daemon.start(self.daemon.envelope("reserve", self.daemon.request(no_bridge=True)))
        self.assertEqual(code, 200, reserved)
        self.assert_refused(self.daemon)

    @slow_test
    def test_in_every_state_but_over(self) -> None:
        daemon = self.run_without_bridge()
        running = daemon.store.get(RUN)
        for state in sorted(RUN_STATES - {"EXITED", "STARTING"}):
            with self.subTest(state=state):
                row = RunRecord.from_payload(dataclasses.asdict(running))
                row.state = state
                if state in {"RUNNING_IDLE", "UNRECONCILED"}:
                    row.owner_session_id = row.owner_lease_id = None
                daemon.store.replace(row)
                self.assert_refused(daemon)

    def test_the_caller_reads_the_code_of_the_refusal(self) -> None:
        _code, answer = self.run_without_bridge().command("world_spawn", COMMANDS["world_spawn"])
        self.assertEqual(bridge_errors._public_enqueue_error(answer), "bridge_disabled")

    def test_the_lease_comes_first(self) -> None:
        daemon = self.run_without_bridge()
        for cmd in ("vehicle_release", "world_spawn"):
            with self.subTest(cmd=cmd):
                code, answer = daemon.command(cmd, COMMANDS[cmd], lease=False)
                self.assertNotEqual(code, 200)
                self.assertEqual(answer.get("error"), "lease_required", answer)

    def test_the_end_of_the_lease_has_nothing_of_the_bridge_to_undo(self) -> None:
        # The release of a lease tells the bridge to let go of what it held.
        fresh = OptInDaemon(self)
        daemon = self.run_without_bridge()
        answers = []
        for each in (fresh, daemon):
            lease_id = each.coordinator.status(IDENTITY)["self"]["lease_id"]
            answers.append(each.state.cleanup_owner(IDENTITY.session_id, lease_id, "owner_release", False))
        self.assertEqual(answers[1], answers[0])

    def test_when_the_run_is_over_every_answer_is_the_one_of_a_free_daemon(self) -> None:
        fresh = OptInDaemon(self)
        expected = {cmd: self._shape(fresh.command(cmd, args)) for cmd, args in COMMANDS.items()}
        daemon = self.run_without_bridge()
        code, stopped = daemon.route("stop", lease_token=daemon.token, run_id=RUN)
        self.assertEqual((code, stopped.get("state")), (200, "EXITED"), stopped)
        for cmd, args in COMMANDS.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(self._shape(daemon.command(cmd, args)), expected[cmd])

    def test_a_run_with_the_bridge_is_never_disabled(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        for cmd, args in COMMANDS.items():
            with self.subTest(cmd=cmd):
                _code, answer = daemon.command(cmd, args)
                self.assertNotEqual(answer.get("error"), "bridge_disabled")

    @staticmethod
    def _shape(answer: tuple[int, dict[str, object]]) -> tuple[int, object, object]:
        code, payload = answer
        return code, payload.get("error"), sorted(payload)


class StatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()

    def test_the_status_says_it_only_while_such_a_run_is_there(self) -> None:
        daemon = self.daemon
        self.assertNotIn("no_bridge", daemon.state.status_snapshot())
        free = _status(daemon)
        self.assertNotIn("no_bridge", free)
        self.assertEqual(daemon.start(daemon.request(no_bridge=True))[0], 200)
        self.assertIs(_status(daemon)["no_bridge"], True)
        self.assertEqual(daemon.route("stop", lease_token=daemon.token, run_id=RUN)[0], 200)
        self.assertEqual(sorted(_status(daemon)), sorted(free))

    def test_a_run_with_the_bridge_leaves_the_status_as_it_was(self) -> None:
        daemon = self.daemon
        keys = sorted(_status(daemon))
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        self.assertEqual(sorted(_status(daemon)), keys)

    def test_ready_names_it_before_anything_the_peers_say(self) -> None:
        live = {"last_poll_age_s": 0.1, "version_state": "ok", "binding_state": "BOUND", "bound_last_poll_age_s": 0.1}
        for server_peer, client_peer in (
            ({}, {}),
            (live, live),
            ({**live, "binding_state": "AMBIGUOUS"}, live),
            ({**live, "version_state": "version_mismatch"}, {**live, "version_state": "legacy_blocked"}),
            ({**live, "last_poll_age_s": 900.0}, {}),
        ):
            status = {"server_peer": server_peer, "client_peer": client_peer}
            with self.subTest(status=status):
                for verdict in (bridge_readiness.compute_bridge_ready, bridge_readiness._server_read_ready):
                    named = verdict({**status, "no_bridge": True})
                    self.assertEqual(named, {"ready": False, "reason": "bridge_disabled"})
                    # Only the daemon's own True says so.
                    for value in (False, None, 1, "true"):
                        self.assertEqual(verdict({**status, "no_bridge": value}), verdict(status))

    def test_the_reason_is_published_with_its_next_step(self) -> None:
        self.assertIn("bridge_disabled", bridge_readiness.READY_REASONS)
        self.assertEqual(bridge_readiness._READY_NEXT_TOOLS["bridge_disabled"], "dayz_test_stop")

    def test_the_daemon_announces_what_it_can_do(self) -> None:
        daemon = self.daemon
        for status in (daemon.route("status")[1], daemon.lifecycle.public_status()):
            self.assertEqual(status["lifecycle_capabilities"], ["no_bridge", "retail_server", "storage_policy_keep"])


class LifecycleTest(unittest.TestCase):
    """Such a run is adopted, stopped and read back like any other."""

    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()
        code, started = self.daemon.start(self.daemon.request(no_bridge=True))
        self.assertEqual(code, 200, started)

    def idle(self) -> None:
        row = self.daemon.store.get(RUN)
        row.state = "RUNNING_IDLE"
        row.owner_session_id = row.owner_lease_id = None
        self.daemon.store.replace(row)

    def test_it_can_be_adopted_and_stopped(self) -> None:
        daemon = self.daemon
        self.idle()
        code, adopted = daemon.route("adopt", lease_token=daemon.token, run_id=RUN)
        self.assertEqual((code, adopted.get("ok"), adopted.get("state")), (200, True, "RUNNING"), adopted)
        self.assertIs(daemon.row()["no_bridge"], True)
        code, stopped = daemon.route("stop", lease_token=daemon.token, run_id=RUN)
        self.assertEqual((code, stopped.get("state")), (200, "EXITED"), stopped)
        self.assertEqual([record.pid for record in daemon.guard.terminate_calls], [9001])

    def test_the_next_daemon_reads_it_back(self) -> None:
        daemon = self.daemon
        loaded = RunManifestStore(daemon.paths).get(RUN)
        self.assertIs(loaded.no_bridge, True)
        # A key of a later version is ignored, as this one is by an older daemon.
        self.assertIs(RunRecord.from_payload({**daemon.stored(), "of_a_later_version": {"x": 1}}).no_bridge, True)
        legacy = {key: value for key, value in daemon.stored().items() if key in STORED_KEYS}
        self.assertIs(RunRecord.from_payload(legacy).no_bridge, False)

    def test_a_daemon_that_restarts_owes_it_no_goodbye(self) -> None:
        # A restart owes each live peer the end of its lease. There is no peer here.
        for no_bridge in (False, True):
            with self.subTest(no_bridge=no_bridge):
                daemon = OptInDaemon(self)
                daemon.arm()
                self.assertEqual(daemon.start(daemon.request(no_bridge=no_bridge or None))[0], 200)
                self.assertEqual(daemon.route("ack", lease_token=daemon.token, run_id=RUN, launch_operation_id=OPERATION)[0], 200)
                after = loopback.ServerState("k")
                with (
                    patch.dict(os.environ, {"LOCALAPPDATA": str(daemon.root)}),
                    patch.object(daemon_module, "NativeProcessGuard", return_value=daemon.guard),
                ):
                    daemon_module._activate_server_coordination(after, "the-next-generation", game_path=daemon.game)
                self.assertEqual(after.lifecycle.manifest.get(RUN).state, "RUNNING_IDLE")
                owed = [(row.run_id, row.peer) for row in after.coordination._lease_end_rows.values()]
                self.assertEqual(owed, [] if no_bridge else [(RUN, "server")])

    def test_a_row_that_says_something_else_is_not_read(self) -> None:
        for value in (1, "true", []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RunRecord.from_payload({**self.daemon.stored(), "no_bridge": value})


class RecoveryHashTest(unittest.TestCase):
    """A run that a daemon could not clean up is named by the digest of its row."""

    def unfinished_run(self, *, no_bridge: bool) -> tuple[OptInDaemon, RunRecord]:
        daemon = OptInDaemon(self)
        daemon.arm()
        self.assertEqual(daemon.start(daemon.request(no_bridge=no_bridge or None))[0], 200)
        row = daemon.store.get(RUN)
        row.launch_acknowledged = False
        row.state = "UNRECONCILED"
        row.owner_session_id = row.owner_lease_id = None
        daemon.store.replace(row)
        return daemon, row

    def test_the_daemon_repairs_the_fault_that_it_wrote(self) -> None:
        # It writes the digest when it starts and compares it in the repair.
        for no_bridge in (False, True):
            with self.subTest(no_bridge=no_bridge):
                before, _row = self.unfinished_run(no_bridge=no_bridge)
                after = loopback.ServerState("k")
                with (
                    patch.dict(os.environ, {"LOCALAPPDATA": str(before.root)}),
                    patch.object(daemon_module, "NativeProcessGuard", return_value=before.guard),
                ):
                    daemon_module._activate_server_coordination(after, "the-next-generation", game_path=before.game)
                fault = after.lifecycle_recovery_fault_store.load_active()["fault"]
                self.assertEqual((fault["scope"], fault["run_id"]), ("run", RUN))
                repaired = after.lifecycle.repair_recovery_fault(fault)
                self.assertEqual((repaired.get("terminal_safe"), repaired.get("state")), (True, "EXITED"), repaired)

    def test_the_repair_of_a_run_with_the_bridge_still_matches_its_hash(self) -> None:
        # The fault was written by a daemon that did not know the key. Its hash
        # covers the row as runs.json had it.
        daemon, row = self.unfinished_run(no_bridge=False)
        fault = {
            "scope": "run",
            "run_id": RUN,
            "launch_operation_id": row.launch_operation_id,
            "run_record_sha256": hashlib.sha256(
                json.dumps(daemon.stored(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
        }
        self.assertEqual(set(daemon.stored()), STORED_KEYS)
        drifted = daemon.lifecycle.repair_recovery_fault({**fault, "run_record_sha256": "0" * 64})
        self.assertEqual(drifted.get("error"), "manifest_drift", drifted)
        repaired = daemon.lifecycle.repair_recovery_fault(fault)
        self.assertIs(repaired.get("terminal_safe"), True, repaired)


class WhitelistTest(unittest.TestCase):
    def test_the_commands_above_are_bridge_commands(self) -> None:
        state = loopback.ServerState("k")
        for cmd, args in COMMANDS.items():
            with self.subTest(cmd=cmd):
                self.assertIn(cmd, state.whitelisted_commands())
                self.assertIs(loopback.validate_command_args(cmd, args)[0], True)

    def test_the_identity_of_the_fixture_is_the_one_of_the_lease(self) -> None:
        self.assertEqual(OptInDaemon(self).coordinator.status(IDENTITY)["self"]["state"], "active")


if __name__ == "__main__":
    unittest.main()
