"""fb-20261202-151343-0816: storage_policy="keep", in the sealed module and in the daemon.

A launch whose mod set is not the one that wrote storage_1 sets that storage
aside. With "keep" it stays where it is, and the run says so. Two mod sets have
written a kept storage, so its seal stops being valid: the next launch without
the opt-in sets it aside, whatever it loads.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dayz_mcp import dayz_test_storage as storage
from dayz_mcp.process_lifecycle import RunManifestStore, RunRecord

from tests.opt_in_helpers import RUN, OptInDaemon

SEAL_A = "a" * 64
SEAL_B = "b" * 64
SEAL_C = "c" * 64
KEPT = "storage_kept_by_policy"
NOW = 1_790_000_000.0


def _files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _world(mission: Path, seal: str | None, *, marker: bytes | None = None) -> None:
    """A storage_1 that a run of ``seal`` left, with its marker beside it."""
    if seal is not None:
        storage.prepare_storage(str(mission), seal=seal, project="ExampleMod", now=NOW, txid="0" * 32)
    if marker is not None:
        (mission / storage.MARKER_NAME).write_bytes(marker)
    (mission / storage.STORAGE_NAME / "data").mkdir(parents=True)
    (mission / storage.STORAGE_NAME / "data" / "dynamic_000.bin").write_bytes(b"the world")
    (mission / storage.STORAGE_NAME / "players.db").write_bytes(b"the characters")


class _Missions(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.made = 0

    def mission(self) -> Path:
        self.made += 1
        path = self.root / f"mission-{self.made}" / "dayzOffline.enoch"
        path.mkdir(parents=True)
        return path

    def prepare(self, mission: Path, seal: str, policy: str | None = None) -> storage.RotationResult:
        options = {} if policy is None else {"policy": policy}
        return storage.prepare_storage(
            str(mission), seal=seal, project="ExampleMod", now=NOW + 60.0, txid="1" * 32, **options
        )


class KeepTest(_Missions):
    def assert_kept(self, result: storage.RotationResult, reason: str) -> None:
        self.assertEqual(
            (result.launch_allowed, result.storage_rotated, result.storage_recovery_required),
            (True, False, False),
        )
        self.assertEqual((result.storage_backup, result.storage_marker_backup), (None, None))
        self.assertEqual(
            (result.decision, result.reason, result.storage_reset_notice), ("keep", reason, KEPT)
        )

    def test_the_names_of_the_contract(self) -> None:
        self.assertEqual((storage.KEEP_NOTICE, storage.DECISION_KEEP), (KEPT, "keep"))

    def test_another_mod_set_leaves_the_storage_where_it_is_and_ends_its_seal(self) -> None:
        mission = self.mission()
        _world(mission, SEAL_A)
        world, names = _files(mission / storage.STORAGE_NAME), sorted(os.listdir(mission))

        self.assert_kept(self.prepare(mission, SEAL_B, "keep"), "kept_seal_mismatch")

        self.assertEqual(_files(mission / storage.STORAGE_NAME), world)
        # No copy, no journal and no temporary beside it.
        self.assertEqual(sorted(os.listdir(mission)), names)
        self.assertEqual(
            json.loads((mission / storage.MARKER_NAME).read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "algorithm": "sha256",
                "project": "ExampleMod",
                "seal": None,
                "tainted_by_keep": True,
                "previous_seal": SEAL_A,
                "kept_seal": SEAL_B,
            },
        )
        self.assertEqual(storage.read_marker(str(mission)).state, storage.MARKER_PRESENT_INVALID)

    def test_the_next_launch_without_it_sets_the_storage_aside_whatever_it_loads(self) -> None:
        for seal in (SEAL_A, SEAL_B, SEAL_C):
            with self.subTest(seal=seal[0]):
                mission = self.mission()
                _world(mission, SEAL_A)
                world = _files(mission / storage.STORAGE_NAME)
                self.prepare(mission, SEAL_B, "keep")
                result = self.prepare(mission, seal)
                self.assertEqual((result.storage_rotated, result.storage_reset_notice), (True, storage.RESET_NOTICE))
                self.assertEqual(_files(mission / result.storage_backup), world)
                self.assertFalse((mission / storage.STORAGE_NAME).exists())
                self.assertEqual(storage.read_marker(str(mission)).seal, seal)

    def test_keep_after_keep_changes_nothing_more(self) -> None:
        for seal in (SEAL_A, SEAL_B, SEAL_C):
            with self.subTest(seal=seal[0]):
                mission = self.mission()
                _world(mission, SEAL_A)
                self.prepare(mission, SEAL_B, "keep")
                before = _files(mission)
                self.assert_kept(self.prepare(mission, seal, "keep"), "kept_without_valid_seal")
                self.assertEqual(_files(mission), before)

    def test_a_storage_without_a_seal_that_reads_is_kept_as_it_is(self) -> None:
        for label, marker in (("absent", None), ("not a document", b"{"), ("another document", b'{"seal":"x"}')):
            with self.subTest(marker=label):
                mission = self.mission()
                _world(mission, None, marker=marker)
                before = _files(mission)
                self.assert_kept(self.prepare(mission, SEAL_B, "keep"), "kept_without_valid_seal")
                self.assertEqual(_files(mission), before)
                self.assertIs(self.prepare(mission, SEAL_B).storage_rotated, True)

    def test_where_there_is_nothing_to_set_aside_it_changes_nothing(self) -> None:
        for label, build in (("same mod set", lambda mission: _world(mission, SEAL_A)), ("no storage", lambda _mission: None)):
            with self.subTest(label):
                rotate, keep = self.mission(), self.mission()
                build(rotate)
                build(keep)
                expected = self.prepare(rotate, SEAL_A, "rotate")
                result = self.prepare(keep, SEAL_A, "keep")
                self.assertEqual(dataclasses.asdict(result), dataclasses.asdict(expected))
                self.assertIsNone(result.storage_reset_notice)
                self.assertEqual(_files(keep), _files(rotate))
                self.assertEqual(storage.read_marker(str(keep)).seal, SEAL_A)

    def test_without_the_policy_it_is_rotate(self) -> None:
        omitted, named = self.mission(), self.mission()
        for mission in (omitted, named):
            _world(mission, SEAL_A)
        first = self.prepare(omitted, SEAL_B)
        self.assertEqual(dataclasses.asdict(first), dataclasses.asdict(self.prepare(named, SEAL_B, "rotate")))
        self.assertIs(first.storage_rotated, True)

    def test_another_policy_is_a_programming_error(self) -> None:
        for policy in ("none", "", "KEEP", None, 1, True):
            with self.subTest(policy=policy):
                mission = self.mission()
                _world(mission, SEAL_A)
                before = _files(mission)
                with self.assertRaisesRegex(storage.StorageError, "invalid_policy"):
                    storage.prepare_storage(
                        str(mission), seal=SEAL_B, project="ExampleMod", now=NOW, txid="1" * 32, policy=policy
                    )
                self.assertEqual(_files(mission), before)

    def test_a_marker_that_cannot_be_replaced_refuses_and_leaves_the_old_one(self) -> None:
        # The launch does not go on over a seal that would still say A.
        mission = self.mission()
        _world(mission, SEAL_A)
        before = _files(mission)
        with patch.object(storage.os, "replace", side_effect=PermissionError("in use")), self.assertRaises(OSError):
            self.prepare(mission, SEAL_B, "keep")
        self.assertEqual(_files(mission), before)


class HalfDoneRotationTest(_Missions):
    """A rotation that an earlier launch left half done is finished first, as always."""

    def half_done(self, fail: str) -> Path:
        mission = self.mission()
        _world(mission, SEAL_A)
        with patch.object(storage, fail, side_effect=OSError("cut")):
            try:
                self.prepare(mission, SEAL_B)
            except OSError:
                pass
        self.assertEqual(len(storage._active_journals(str(mission))[0]), 1)
        return mission

    def test_a_storage_that_the_recovery_moved_is_never_called_kept(self) -> None:
        mission = self.half_done("_publish_marker")
        self.assertFalse((mission / storage.STORAGE_NAME).exists())
        twin = mission.parent / "twin"
        shutil.copytree(mission, twin)
        result = self.prepare(mission, SEAL_C, "keep")
        self.assertEqual(
            (result.storage_rotated, result.storage_reset_notice), (True, storage.RESET_NOTICE)
        )
        self.assertIn("players.db", _files(mission / result.storage_backup))
        # The same answer, and the same disk, as without the opt-in.
        self.assertEqual(dataclasses.asdict(result), dataclasses.asdict(self.prepare(twin, SEAL_C)))
        self.assertEqual(_files(mission), _files(twin))

    def test_a_rotation_that_moved_nothing_yet_leaves_the_storage_to_keep(self) -> None:
        mission = self.half_done("_rename_strict")
        world = _files(mission / storage.STORAGE_NAME)
        result = self.prepare(mission, SEAL_C, "keep")
        self.assertEqual((result.decision, result.storage_rotated), ("keep", False))
        self.assertEqual(_files(mission / storage.STORAGE_NAME), world)

    def test_what_cannot_be_read_is_refused_as_without_it(self) -> None:
        def two_journals(mission: Path) -> None:
            for digit in "23":
                (mission / f"storage_1.modset.rotation.{digit * 32}.json").write_bytes(b"{}")

        def world_is_a_file(mission: Path) -> None:
            shutil.rmtree(mission / storage.STORAGE_NAME)
            (mission / storage.STORAGE_NAME).write_bytes(b"x")

        def marker_is_a_folder(mission: Path) -> None:
            (mission / storage.MARKER_NAME).unlink()
            (mission / storage.MARKER_NAME).mkdir()

        for spoil in (two_journals, world_is_a_file, marker_is_a_folder):
            with self.subTest(spoil.__name__):
                mission = self.mission()
                _world(mission, SEAL_A)
                spoil(mission)
                before = _files(mission)
                result = self.prepare(mission, SEAL_B, "keep")
                self.assertIs(result.launch_allowed, False)
                self.assertEqual(_files(mission), before)
                self.assertEqual(dataclasses.asdict(result), dataclasses.asdict(self.prepare(mission, SEAL_B)))


class DaemonTest(unittest.TestCase):
    """The same policy through POST /lifecycle/start, with and without a build."""

    def setUp(self) -> None:
        self.daemon = self.use_daemon()

    def use_daemon(self) -> OptInDaemon:
        daemon = OptInDaemon(self)
        daemon.arm()
        return daemon

    def kept_rows(self, daemon: OptInDaemon) -> list[dict[str, object]]:
        return [event for event in daemon.audit.events if event.get("event") == "lifecycle_storage_kept"]

    def test_the_storage_of_another_mod_set_is_kept_and_the_run_says_so(self) -> None:
        # The request of OptInDaemon carries the seal a*64.
        for build in (False, True):
            with self.subTest(build=build):
                daemon = self.use_daemon()
                _world(daemon.mission, SEAL_B)
                world, names = _files(daemon.mission / storage.STORAGE_NAME), sorted(os.listdir(daemon.mission))
                code, started = daemon.start_both_ways(build, daemon.request(storage_policy="keep"))
                self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                self.assertEqual(_files(daemon.mission / storage.STORAGE_NAME), world)
                self.assertEqual(sorted(os.listdir(daemon.mission)), names)
                for row in (daemon.stored(), daemon.row()):
                    # An older daemon admits exactly these three and ignores the rest.
                    self.assertEqual(
                        (row["storage_rotated"], row["storage_backup"], row["storage_reset_notice"]),
                        (False, None, None),
                    )
                    self.assertEqual(row["storage_keep_notice"], KEPT)
                events = self.kept_rows(daemon)
                self.assertEqual([event["reason"] for event in events], ["kept_seal_mismatch"])
                self.assertEqual(events[0]["run_id"], RUN)

    def test_when_the_run_is_over_its_observation_still_says_it(self) -> None:
        daemon = self.daemon
        _world(daemon.mission, SEAL_B)
        self.assertEqual(daemon.start(daemon.request(storage_policy="keep"))[0], 200)
        self.assertEqual(daemon.route("stop", lease_token=daemon.token, run_id=RUN)[0], 200)
        for status in (daemon.route("status")[1], daemon.lifecycle.public_status()):
            observed = [item for item in status["storage_observations"] if item["run_id"] == RUN]
            self.assertEqual([item["storage_keep_notice"] for item in observed], [KEPT])
        # The next daemon prunes the row and keeps the observation.
        self.assertEqual(RunManifestStore(daemon.paths).storage_observations()[0]["storage_keep_notice"], KEPT)

    def test_where_nothing_was_kept_the_run_is_what_it_was(self) -> None:
        def rotated(daemon: OptInDaemon) -> dict[str, object]:
            _world(daemon.mission, SEAL_B)
            return daemon.request()

        def same_seal(daemon: OptInDaemon) -> dict[str, object]:
            _world(daemon.mission, SEAL_A)
            return daemon.request(storage_policy="keep")

        def no_storage(daemon: OptInDaemon) -> dict[str, object]:
            return daemon.request(storage_policy="keep")

        for build_request, was_rotated in ((rotated, True), (same_seal, False), (no_storage, False)):
            with self.subTest(build_request.__name__):
                daemon = self.use_daemon()
                self.assertEqual(daemon.start(build_request(daemon))[0], 200)
                self.assertIs(daemon.stored()["storage_rotated"], was_rotated)
                self.assertNotIn("storage_keep_notice", daemon.stored())
                self.assertNotIn("storage_keep_notice", daemon.row())
                self.assertNotIn("storage_keep_notice", daemon.route("status")[1]["storage_observations"][0])
                self.assertEqual(self.kept_rows(daemon), [])

    def test_a_storage_that_the_recovery_moved_is_reported_as_moved(self) -> None:
        daemon = self.daemon
        _world(daemon.mission, SEAL_B)
        with patch.object(storage, "_publish_marker", side_effect=OSError("cut")):
            storage.prepare_storage(str(daemon.mission), seal=SEAL_C, project="ExampleMod", now=NOW, txid="1" * 32)
        self.assertFalse((daemon.mission / storage.STORAGE_NAME).exists())
        self.assertEqual(daemon.start(daemon.request(storage_policy="keep"))[0], 200)
        row = daemon.stored()
        self.assertEqual((row["storage_rotated"], row["storage_reset_notice"]), (True, storage.RESET_NOTICE))
        self.assertTrue((daemon.mission / row["storage_backup"] / "players.db").is_file())
        self.assertNotIn("storage_keep_notice", row)
        self.assertEqual(self.kept_rows(daemon), [])

    def test_a_storage_that_cannot_be_kept_starts_nothing(self) -> None:
        daemon = self.daemon
        _world(daemon.mission, SEAL_B)
        with patch.object(storage, "_publish_payload", side_effect=OSError("disk")):
            _code, refused = daemon.start(daemon.request(storage_policy="keep"))
        self.assertEqual(refused.get("error"), "storage_rotate_failed", refused)
        self.assertEqual(daemon.launcher.calls, [])

    def test_another_policy_is_refused_and_nothing_starts(self) -> None:
        for value in ("none", "KEEP", 1, True, ["keep"]):
            with self.subTest(value=value):
                daemon = self.use_daemon()
                _code, refused = daemon.start(daemon.request(storage_policy=value))
                self.assertEqual(refused.get("error"), "invalid_start_request", refused)
                daemon.assert_nothing_started()

    def test_only_a_launch_that_creates_its_run_has_a_storage_to_keep(self) -> None:
        joins: dict[str, object] = {
            "run_id": RUN, "new_run_id": None, "launch_operation_id": None, "storage_seal": None,
        }
        client: dict[str, object] = {"role": "client", "storage_seal": None}
        for label, there, changes in (
            ("a client that joins", True, {**joins, **client}),
            ("a server that joins", True, joins),
            ("a client alone", False, client),
        ):
            for policy in (None, "keep"):
                with self.subTest(label, policy=policy):
                    daemon = self.use_daemon()
                    if there:
                        self.assertEqual(daemon.start(daemon.request())[0], 200)
                    argv = daemon.argv(server_flag=changes.get("role") != "client")
                    started = len(daemon.launcher.calls)
                    _code, answer = daemon.start(daemon.request(argv=argv, storage_policy=policy, **changes))
                    if policy is None:
                        self.assertNotEqual(answer.get("error"), "invalid_start_request", answer)
                    else:
                        self.assertEqual(answer.get("error"), "invalid_start_request", answer)
                        self.assertEqual(len(daemon.launcher.calls), started)

    def test_rotate_by_name_is_the_default(self) -> None:
        daemon = self.daemon
        _world(daemon.mission, SEAL_B)
        self.assertEqual(daemon.start(daemon.request(storage_policy="rotate"))[0], 200)
        self.assertIs(daemon.stored()["storage_rotated"], True)


class StoredRowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.daemon = OptInDaemon(self)
        self.daemon.arm()
        _world(self.daemon.mission, SEAL_B)
        self.assertEqual(self.daemon.start(self.daemon.request(storage_policy="keep"))[0], 200)

    def test_the_next_daemon_reads_the_row_back(self) -> None:
        self.assertEqual(RunManifestStore(self.daemon.paths).get(RUN).storage_keep_notice, KEPT)
        older = {key: value for key, value in self.daemon.stored().items() if key != "storage_keep_notice"}
        self.assertIsNone(RunRecord.from_payload(older).storage_keep_notice)

    def test_the_notice_belongs_to_a_storage_that_was_not_moved(self) -> None:
        row = self.daemon.stored()
        for changes in (
            {"storage_keep_notice": "something_else"},
            {"storage_keep_notice": 1},
            {"storage_rotated": None},
            {
                "storage_rotated": True,
                "storage_backup": "storage_1.modset-1",
                "storage_reset_notice": storage.RESET_NOTICE,
            },
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                RunRecord.from_payload({**row, **changes})

    def test_an_observation_that_says_something_else_is_dropped(self) -> None:
        document = json.loads(self.daemon.paths.runs_path.read_text(encoding="utf-8"))
        # Its row is gone, as after a pruning: only the observation says it.
        document["runs"] = []
        observation = document["storage_observations"][0]
        moved = {
            "storage_rotated": True,
            "storage_backup": "storage_1.modset-1",
            "storage_reset_notice": storage.RESET_NOTICE,
        }
        for changes, read in (
            ({}, [KEPT]),
            ({"storage_keep_notice": "something_else"}, []),
            ({"storage_keep_notice": 1}, []),
            (moved, []),
        ):
            with self.subTest(changes=changes):
                document["storage_observations"] = [{**observation, **changes}]
                self.daemon.paths.runs_path.write_text(json.dumps(document), encoding="utf-8")
                observed = RunManifestStore(self.daemon.paths).storage_observations()
                self.assertEqual([item["storage_keep_notice"] for item in observed], read)
        # The same moved storage without the notice is an observation of before.
        observation = {key: value for key, value in observation.items() if key != "storage_keep_notice"}
        document["storage_observations"] = [{**observation, **moved}]
        self.daemon.paths.runs_path.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(len(RunManifestStore(self.daemon.paths).storage_observations()), 1)


if __name__ == "__main__":
    unittest.main()
