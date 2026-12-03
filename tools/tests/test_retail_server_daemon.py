"""fb-20261202-151343-2acc, the daemon's side: DayZServer_x64.exe, the retail dedicated server.

D-16 left it out of the allowlist until a real probe passed; it passed on
2026-12-03. The daemon starts it only for the sealed launcher, only as the server
of a new run, and only the one of the Steam app beside its own game folder. The
project's permission lives in the sealed policy, which only that launcher reads:
a lease alone never starts it. A retail client is still never started, and it
still puts the box in quarantine.

No tool offers it yet: the sealed request that carries it comes later.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

from dayz_mcp import orphan_guard

from tests.opt_in_helpers import IDENTITY, RUN, OptInDaemon


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.use(OptInDaemon(self))

    def use(self, daemon: OptInDaemon) -> OptInDaemon:
        self.daemon = daemon
        daemon.arm()
        return daemon

    def body(self, exe: Path | None = None, **changes: object) -> dict[str, object]:
        """The start of a retail server: no -server flag, its own folder as cwd."""
        exe = exe or self.daemon.retail_server
        return self.daemon.request(
            **{"argv": self.daemon.argv(exe=exe, server_flag=False), "cwd": str(exe.parent), **changes}
        )

    def assert_refused(self, answer: tuple[int, dict[str, object]], code: int, error: str) -> None:
        self.assertEqual((answer[0], answer[1].get("error")), (code, error), answer[1])
        self.daemon.assert_nothing_started()


@unittest.skipUnless(sys.platform == "win32", "the retail server of a Windows install")
class AdmissionTest(_Case):
    def test_the_sealed_launcher_starts_it(self) -> None:
        for build in (False, True):
            for extra in ({}, {"no_bridge": True}):
                with self.subTest(build=build, extra=extra):
                    daemon = self.use(OptInDaemon(self))
                    body = self.body(**extra)

                    code, started = daemon.start_both_ways(build, body)

                    self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                    self.assertEqual(
                        [(call[0], call[1]) for call in daemon.launcher.calls],
                        [(body["argv"], str(daemon.retail_server.parent))],
                    )
                    self.assertGreaterEqual(daemon.peer_checks, 1)
                    # A dedicated server has nothing to do with the person's Steam.
                    self.assertEqual((daemon.steam.preparations, daemon.steam.claimed), ([], False))
                    self.assertEqual((daemon.profiles / "dayz_mcp.json").is_file(), not extra)

    def test_a_lease_alone_does_not(self) -> None:
        for peer in (False, None, 1, "launcher", RuntimeError("no process")):
            for build in (False, True):
                with self.subTest(peer=peer, build=build):
                    daemon = self.use(OptInDaemon(self))
                    daemon.peer = peer
                    self.assert_refused(
                        daemon.start_both_ways(build, self.body()), 403, "sealed_launcher_required"
                    )

    def test_a_name_that_the_route_does_not_read_is_no_way_round_it(self) -> None:
        # Windows opens a file by its name with a dot or a space at the end.
        for written in ("DayZServer_x64.exe.", "DayZServer_x64.exe "):
            with self.subTest(written=written):
                daemon = self.use(OptInDaemon(self))
                daemon.peer = False
                self.assertTrue(os.path.samefile(str(daemon.retail_server.parent) + "\\" + written, daemon.retail_server))
                code, refused = daemon.start(self.body(daemon.retail_server.with_name(written)))
                self.assertIn(refused.get("error"), {"sealed_launcher_required", "executable_not_allowed"}, refused)
                self.assertNotEqual(code, 200)
                daemon.assert_nothing_started()

    def test_the_diag_asks_for_nothing_new(self) -> None:
        daemon = self.daemon
        daemon.peer = False
        code, started = daemon.start(daemon.request())
        self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
        self.assertEqual(daemon.peer_checks, 0)

    def test_a_call_from_inside_the_daemon_is_not_the_launcher(self) -> None:
        daemon = self.daemon
        for after_a_good_one in (False, True):
            with self.subTest(after_a_good_one=after_a_good_one):
                if after_a_good_one:
                    # What the route found out about one connection ends with it.
                    self.assertEqual(daemon.start(self.body())[0], 200)
                    self.assertEqual(daemon.route("stop", lease_token=daemon.token, run_id=RUN)[0], 200)
                    daemon.launcher.calls.clear()
                refused = daemon.lifecycle.start_run(
                    IDENTITY, daemon.token, self.body(new_run_id="44444444-4444-4444-8444-444444444444")
                )
                self.assertEqual(refused.get("error"), "sealed_launcher_required", refused)
                self.assertEqual(daemon.launcher.calls, [])

    def test_only_as_the_server_of_a_new_run(self) -> None:
        for role in ("client", "offline"):
            with self.subTest(role=role):
                daemon = self.use(OptInDaemon(self))
                self.assert_refused(daemon.start(self.body(role=role)), 409, "executable_not_allowed")
        daemon = self.use(OptInDaemon(self))
        self.assertEqual(daemon.start(daemon.request())[0], 200)
        daemon.arm("server", 9002)
        for role in ("server", "client", "offline"):
            with self.subTest(joins_as=role):
                joining = self.body(
                    role=role, run_id=RUN, new_run_id=None, launch_operation_id=None, storage_seal=None
                )
                _code, refused = daemon.start(joining)
                self.assertEqual(refused.get("error"), "executable_not_allowed", refused)
                self.assertEqual(len(daemon.launcher.calls), 1)

    def test_only_the_one_beside_the_game(self) -> None:
        daemon = self.daemon
        for label, exe in (
            ("inside the game folder", daemon.game / "DayZServer_x64.exe"),
            ("another folder", daemon.root / "elsewhere" / "DayZServer_x64.exe"),
            ("another name beside it", daemon.retail_server.with_name("DayZServer_x64_copy.exe")),
            ("a client beside it", daemon.retail_server.with_name("DayZ_x64.exe")),
        ):
            with self.subTest(label):
                exe.parent.mkdir(exist_ok=True)
                exe.write_bytes(b"")
                self.assert_refused(daemon.start(self.body(exe)), 409, "executable_not_allowed")
        for name in ("DayZ_BE.exe", "DayZ_x64.exe"):
            with self.subTest(client=name):
                self.assert_refused(
                    daemon.start(self.body(daemon.game / name)), 409, "retail_manual_lifecycle_required"
                )

    def test_a_path_that_leads_to_it_is_started_by_its_own(self) -> None:
        for label, written in (
            ("through the game folder", lambda d: d.game / ".." / "DayZServer" / "DayZServer_x64.exe"),
            ("in capitals", lambda d: d.retail_server.with_name("DAYZSERVER_X64.EXE")),
        ):
            with self.subTest(label):
                daemon = self.use(OptInDaemon(self))
                code, started = daemon.start(self.body(written(daemon)))
                self.assertEqual((code, started.get("state")), (200, "RUNNING"), started)
                self.assertTrue(os.path.samefile(daemon.launcher.calls[0][0][0], daemon.retail_server))

    def test_each_steam_app_has_its_own_server(self) -> None:
        daemon = self.use(OptInDaemon(self, game="DayZ Exp", server="DayZ Server Exp"))
        self.assertEqual(daemon.start(self.body())[0], 200)
        for game, server in (("DayZ Exp", "DayZServer"), ("DayZ", "DayZ Server Exp"), ("DayZ Custom", "DayZServer")):
            with self.subTest(game=game, server=server):
                daemon = self.use(OptInDaemon(self, game=game, server=server))
                self.assert_refused(daemon.start(self.body()), 409, "executable_not_allowed")

    def test_a_server_that_is_not_installed_is_not_allowed(self) -> None:
        daemon = self.use(OptInDaemon(self, server=None))
        self.assert_refused(daemon.start(self.body()), 409, "executable_not_allowed")

    def test_the_retry_of_the_launcher_gets_the_same_run(self) -> None:
        # The sealed worker repeats a start whose answer was lost.
        daemon = self.daemon
        body = self.body()
        self.assertEqual(daemon.start(body)[0], 200)
        code, again = daemon.start(body)
        self.assertEqual((code, again.get("run_id"), again.get("state")), (200, RUN, "RUNNING"), again)
        self.assertEqual(len(daemon.launcher.calls), 1)


@unittest.skipUnless(sys.platform == "win32", "the retail server of a Windows install")
class RunTest(_Case):
    """Once it runs it is the daemon's server, like the Diag's."""

    def test_it_is_watched_and_stopped_by_its_identity(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(self.body())[0], 200)
        self.assertIn(RUN, daemon.lifecycle._server_start_watches)
        self.assertEqual([record["role"] for record in daemon.row()["processes"]], ["server"])
        code, stopped = daemon.route("stop", lease_token=daemon.token, run_id=RUN)
        self.assertEqual((code, stopped.get("state")), (200, "EXITED"), stopped)
        self.assertEqual([record.pid for record in daemon.guard.terminate_calls], [9001])

    def test_its_image_is_one_of_this_install(self) -> None:
        daemon = self.daemon
        other = daemon.root / "other" / "DayZServer_x64.exe"
        other.parent.mkdir()
        other.write_bytes(b"")
        for image, of_another in ((daemon.retail_server, False), (daemon.diag, False), (other, True)):
            with self.subTest(image=image.name, folder=image.parent.name):
                daemon.lifecycle.image_path_of = lambda _pid, image=image: str(image)
                self.assertIs(daemon.lifecycle._of_another_install(9001), of_another)

    def test_steam_may_be_prepared_next_to_it_as_next_to_the_diag(self) -> None:
        daemon = self.daemon
        self.assertEqual(daemon.start(self.body())[0], 200)
        daemon.diags = [{"pid": 9001, "name": "DayZServer_x64.exe"}]
        for argv, allowed in (
            (self.daemon.argv(exe=daemon.retail_server, server_flag=False), True),
            (self.daemon.argv(), True),
            (self.daemon.argv(exe=daemon.root / "x" / "DayZServer_x64.exe", server_flag=False), False),
            (self.daemon.argv(server_flag=False), False),
        ):
            with self.subTest(argv=argv[:2]):
                daemon.lifecycle.argv_of = lambda _pid, argv=argv: list(argv)
                self.assertIs(daemon.lifecycle._steam_mutation_allowed(), allowed)


@unittest.skipUnless(sys.platform == "win32", "the retail server of a Windows install")
class BoxTest(_Case):
    def test_the_quarantine_is_still_the_one_of_the_clients(self) -> None:
        self.assertEqual(orphan_guard.RETAIL_PROCESS_NAMES, ("DayZ_BE.exe", "DayZ_x64.exe"))
        daemon = self.daemon
        daemon.retail = [{"pid": 4242, "name": "DayZ_x64.exe"}]
        self.assert_refused(daemon.start(self.body()), 409, "retail_quarantine")

    def test_a_server_of_someone_else_still_holds_the_box(self) -> None:
        daemon = self.daemon
        daemon.diags = [{"pid": 4243, "name": "DayZServer_x64.exe"}]
        self.assert_refused(daemon.start(self.body()), 409, "active_run_exists")


if __name__ == "__main__":
    unittest.main()
