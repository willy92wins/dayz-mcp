"""Ficha 37da: the second connected player (mode=duo) in the harness.

What this file pins, in the order the brief asked for it:

* the worker starts server, client and client2 for ``mode=duo``, and the client
  stage of ``mode=all`` keeps the argv it had;
* the lifecycle records the second player, publishes it beside the first, keeps
  the run alive while either player lives and reaps it only when both are gone;
* ``close_run`` posts to both players' windows before the server's, a close of
  just the second role posts only that one, and the orderly close lists every
  player before the server;
* the second player is reachable through the server peer by uid (no tool
  carries a player selector: their schemas are closed), and the mode's restart
  debt, focus set and log roots know about ``client2``.

The fakes are the ones the lifecycle and worker suites already use
(process_lifecycle_helpers, steam_helpers, dayz_test_worker_helpers).
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from dayz_mcp import dayz_test_modes, dayz_test_request, dayz_test_worker
from dayz_mcp.process_lifecycle import (
    ProcessLifecycle,
    RunManifestStore,
    RunRecord,
    _is_close_role,
    _is_owned_role,
)
from dayz_mcp.runtime_state import RuntimePaths
from dayz_mcp.session_coordination import ClientIdentity, SessionCoordinator
from dayz_mcp.window_close import WM_CLOSE, Win32WindowFns

from tests.dayz_test_worker_helpers import POLICY, RUNTIME, _Broker, _raw, run_worker
from tests.process_lifecycle_helpers import (
    AuditSink,
    FakeGuard,
    FakeLauncher,
    process,
    snapshot,
)
from tests.steam_helpers import FakeSteamGate

IDENTITY_A = ClientIdentity("codex", 11, 1, "2026-07-15T00:00:00Z", "A", "owner")
RUN_ID = "run-existing"


# --- 1. the worker: two clients, one run -----------------------------------


class _DuoBroker(_Broker):
    """The shared broker, plus a knob to fail one exact role's start."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_role: str | None = None
        self.role_starts: list[str] = []

    async def invoke(self, frame):
        payload = json.loads(_stdin_of(frame)) if _stdin_of(frame) else {}
        if payload.get("start_phase") != "reserve":
            role = payload.get("role")
            if isinstance(role, str):
                self.role_starts.append(role)
            if role is not None and role == self.fail_role:
                from dayz_mcp import native_broker_protocol

                self.requests.append(native_broker_protocol.decode_request(frame))
                return {"ok": False}
        return await super().invoke(frame)


def _stdin_of(frame: bytes) -> str:
    from dayz_mcp import native_broker_protocol

    return native_broker_protocol.decode_request(frame).stdin


class DuoWorkerLaunchTest(unittest.TestCase):
    def test_duo_starts_the_server_then_both_clients_of_one_run(self) -> None:
        broker = _DuoBroker()

        result = run_worker(_raw(mode="duo"), broker)

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(broker.role_starts, ["server", "client", "client2"])
        run_ids = [
            request.payload.get("run_id")
            for request in broker.requests
            if request.payload.get("command") == "start"
            and json.loads(request.stdin).get("role") == "client2"
        ]
        self.assertEqual(len(run_ids), 1)
        self.assertEqual(run_ids[0], result.run_id)

    def test_mode_all_still_starts_exactly_two_roles(self) -> None:
        broker = _DuoBroker()

        result = run_worker(_raw(mode="all"), broker)

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(broker.role_starts, ["server", "client"])

    def test_a_failing_second_client_closes_the_run_it_created(self) -> None:
        broker = _DuoBroker()
        broker.fail_role = "client2"

        with self.assertRaises(dayz_test_worker.DayzTestWorkerError):
            run_worker(_raw(mode="duo"), broker)

        stops = [
            request.payload.get("run_id")
            for request in broker.requests
            if request.payload.get("command") == "stop"
        ]
        self.assertTrue(stops, "the attempt must close the run it created")

    def test_the_second_client_keeps_its_own_root_and_name(self) -> None:
        parsed = dayz_test_request.parse_dayz_test_request(
            _raw(mode="duo"), policies=(POLICY,)
        )

        first = dayz_test_worker._start_core(
            parsed.payload, RUNTIME, role="client", run_id=RUN_ID
        )
        second = dayz_test_worker._start_core(
            parsed.payload, RUNTIME, role="client2", run_id=RUN_ID
        )

        self.assertEqual(
            first["profiles"], str(Path(POLICY.dev_root, "_client", "profiles"))
        )
        self.assertEqual(
            second["profiles"], str(Path(POLICY.dev_root, "_client2", "profiles"))
        )
        self.assertIn("-name=Dev", first["argv"])
        self.assertIn("-name=Dev2", second["argv"])
        self.assertIn("-connect=127.0.0.1", second["argv"])
        self.assertEqual(second["role"], "client2")
        self.assertEqual(second["label"], "@ExampleMod client2")
        # Same mods, same port, same window: one server, two players.
        self.assertIn("-port=2302", second["argv"])

    def test_the_first_client_argv_is_what_mode_all_hands_the_engine(self) -> None:
        all_parsed = dayz_test_request.parse_dayz_test_request(
            _raw(mode="all"), policies=(POLICY,)
        )
        duo_parsed = dayz_test_request.parse_dayz_test_request(
            _raw(mode="duo"), policies=(POLICY,)
        )

        as_all = dayz_test_worker._start_core(
            all_parsed.payload, RUNTIME, role="client", run_id=RUN_ID
        )
        as_duo = dayz_test_worker._start_core(
            duo_parsed.payload, RUNTIME, role="client", run_id=RUN_ID
        )

        self.assertEqual(as_all["argv"], as_duo["argv"])
        self.assertEqual(as_all["profiles"], as_duo["profiles"])

    def test_the_second_player_root_is_the_authority_table(self) -> None:
        self.assertEqual(dayz_test_modes.role_profile_root("client2"), "_client2")
        self.assertEqual(dayz_test_modes.role_profile_root("client"), "_client")
        self.assertIsNone(dayz_test_modes.role_profile_root("nobody"))


# --- 2. the lifecycle: the second player is a player -----------------------


@dataclass
class _FakeWin32:
    windows: list[tuple[int, int, bool]] = field(default_factory=list)
    posts: list[tuple[int, int, int, int]] = field(default_factory=list)

    def as_fns(self) -> Win32WindowFns:
        def enum_windows(callback):
            for hwnd, _pid, _visible in list(self.windows):
                if not callback(hwnd):
                    return False
            return True

        def window_pid(hwnd: int) -> int:
            for handle, pid, _visible in self.windows:
                if handle == hwnd:
                    return pid
            return 0

        def is_visible(hwnd: int) -> bool:
            for handle, _pid, visible in self.windows:
                if handle == hwnd:
                    return visible
            return False

        def post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
            self.posts.append((hwnd, msg, wparam, lparam))
            return True

        return Win32WindowFns(
            enum_windows=enum_windows,
            window_pid=window_pid,
            is_visible=is_visible,
            post_message=post_message,
        )


class DuoLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.game = self.root / "DayZ"
        self.game.mkdir()
        for name in ("DayZDiag_x64.exe", "DayZ_x64.exe"):
            (self.game / name).write_bytes(b"")
        paths = RuntimePaths(
            self.root / "runtime",
            self.root / "runtime" / "audit",
            self.root / "runtime" / "coordination.json",
            self.root / "runtime" / "runs.json",
        )
        self.audit = AuditSink()
        self.coordinator = SessionCoordinator(
            token_fn=lambda: "token-A",
            id_fn=lambda: "lease-A",
            audit=self.audit,
        )
        status, acquired = self.coordinator.acquire(IDENTITY_A, "lifecycle")
        self.assertEqual(status, 200)
        self.token_a = acquired["lease_token"]
        self.store = RunManifestStore(paths)
        self.guard = FakeGuard()
        self.win32 = _FakeWin32()
        self.lifecycle = ProcessLifecycle(
            steam_gate=FakeSteamGate(),
            coordinator=self.coordinator,
            manifest=self.store,
            audit=self.audit,
            guard=self.guard,
            retail_probe=lambda: {"known": True, "processes": []},
            diag_probe=lambda: {"known": True, "processes": []},
            game_path=self.game,
            launcher=FakeLauncher(),
            id_fn=lambda: "run-1",
        )
        self.lifecycle.window_fns = self.win32.as_fns()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _run(self, *records) -> None:
        from dayz_mcp.process_lifecycle import RunRecord

        run = RunRecord(
            RUN_ID,
            "A",
            "lease-A",
            "RUNNING",
            "same",
            "@SameMod",
            "profiles",
            "mission",
            list(records),
        )
        self.store.add(run)

    def _alive(self, *pids: int) -> None:
        for pid in pids:
            self.guard.snapshots[pid] = snapshot(process(pid))

    def _dead(self, *pids: int) -> None:
        for pid in pids:
            self.guard.snapshots[pid] = {
                "error": "process_not_found",
                "exit_code": 4,
            }

    def test_the_run_without_a_second_player_is_unchanged(self) -> None:
        self._run(process(4100, "server"), process(4200, "client"))
        self._alive(4100, 4200)

        rows = self.lifecycle._client_role_diagnostics(self.store.get(RUN_ID))

        self.assertEqual([row["role"] for row in rows], ["client"])
        self.assertEqual([row["state"] for row in rows], ["alive"])

    def test_both_players_are_published_with_their_own_state(self) -> None:
        self._run(
            process(4100, "server"),
            process(4200, "client"),
            process(4300, "client2"),
        )
        self._alive(4100, 4200)
        self._dead(4300)

        rows = self.lifecycle._client_role_diagnostics(self.store.get(RUN_ID))
        by_role = {row["role"]: row for row in rows}

        self.assertEqual(set(by_role), {"client", "client2"})
        self.assertEqual(by_role["client"]["state"], "alive")
        self.assertEqual(by_role["client2"]["state"], "dead")
        self.assertEqual(by_role["client2"]["pid"], 4300)

    def test_the_reaper_leaves_the_run_while_one_player_lives(self) -> None:
        self._run(process(4200, "client"), process(4300, "client2"))
        self._alive(4200)
        self._dead(4300)

        self.assertEqual(self.lifecycle.reap_dead_runs(), [])
        self.assertEqual(self.store.get(RUN_ID).state, "RUNNING")

    def test_the_reaper_retires_the_run_once_both_players_are_gone(self) -> None:
        self._run(process(4200, "client"), process(4300, "client2"))
        self._dead(4200, 4300)

        self.assertEqual(self.lifecycle.reap_dead_runs(), [RUN_ID])
        self.assertEqual(self.store.get(RUN_ID).state, "EXITED")

    def _posted_pids(self) -> list[int]:
        by_hwnd = {hwnd: pid for hwnd, pid, _visible in self.win32.windows}
        return [
            by_hwnd.get(hwnd, 0)
            for hwnd, msg, _w, _l in self.win32.posts
            if msg == WM_CLOSE
        ]

    def test_close_posts_to_both_players_before_the_server(self) -> None:
        self._run(
            process(4100, "server"),
            process(4200, "client"),
            process(4300, "client2"),
        )
        self._alive(4100, 4200, 4300)
        self.win32.windows = [(100, 4100, True), (200, 4200, True), (300, 4300, True)]

        result = self.lifecycle.close_run(IDENTITY_A, self.token_a, RUN_ID)

        self.assertEqual(result["run_id"], RUN_ID)
        posted = self._posted_pids()
        self.assertEqual(sorted(posted), [4100, 4200, 4300])
        # Players first: the server is closed only after both of them.
        self.assertEqual(posted[-1], 4100)
        self.assertEqual(set(posted[:2]), {4200, 4300})

    def test_close_of_only_the_second_role_posts_only_that_window(self) -> None:
        self._run(
            process(4100, "server"),
            process(4200, "client"),
            process(4300, "client2"),
        )
        self._alive(4100, 4200, 4300)
        self.win32.windows = [(100, 4100, True), (200, 4200, True), (300, 4300, True)]

        result = self.lifecycle.close_run_roles(
            IDENTITY_A, self.token_a, RUN_ID, ["client2"]
        )

        self.assertEqual(result["run_id"], RUN_ID)
        self.assertEqual(self._posted_pids(), [4300])

    def test_the_second_player_is_a_known_player_role_and_a_close_role(self) -> None:
        self.assertTrue(dayz_test_modes.is_player_role("client2"))
        self.assertTrue(_is_close_role("client2"))
        # 37da fase 3: la regla no se cierra en el segundo.
        self.assertTrue(dayz_test_modes.is_player_role("client3"))
        self.assertTrue(_is_close_role("client3"))

    def test_focus_sees_the_second_player_window(self) -> None:
        """P1 ronda 2: el guardián de foco tiene que devolver también su ventana.

        Al sacar `client2` de `_RESTART_DEBT_ROLES` (deuda de peers) dejó de
        contarse en `_focus_live_pids` / `_focus_pid_owned`, y una ventana que
        el arnés roba al segundo cliente no se devolvía.
        """
        self._run(
            process(4100, "server"),
            process(4200, "client"),
            process(4300, "client2"),
        )
        self._alive(4100, 4200, 4300)

        self.assertEqual(
            self.lifecycle._focus_live_pids(RUN_ID), {4100, 4200, 4300}
        )
        self.assertTrue(self.lifecycle._focus_pid_owned(RUN_ID, 4300))
        self.assertTrue(self.lifecycle._focus_pid_owned(RUN_ID, 4200))

    def test_the_restart_debt_names_the_second_player(self) -> None:
        """P1 ronda 1 (fase 1) invertido en la fase 2: ahora client2 SÍ es peer.

        Allí se sacó de la deuda porque el coordinador sólo conocía
        server/client y un duo habría tumbado el arranque. Con el tercer peer
        abierto (`_require_peer`, `_peers_for_role`), un daemon reiniciado con
        un duo vivo debe la misma póliza de cierre a los dos jugadores. 37da
        fase 3: la lista no se cierra en client2; client3 es un peer igual.
        """
        from dayz_mcp.process_lifecycle import restart_debt_pairs
        from dayz_mcp.session_coordination import SessionCoordinator

        self.assertTrue(_is_owned_role("client2"))
        self.assertTrue(_is_owned_role("client3"))
        self.assertTrue(_is_close_role("client3"))
        self.assertFalse(_is_close_role("offline"))
        self.assertEqual(SessionCoordinator._peers_for_role("client2"), ("client2",))
        self.assertEqual(SessionCoordinator._peers_for_role("client3"), ("client3",))
        self.assertEqual(
            SessionCoordinator._peers_for_role(
                None, ("server", "client", "client2", "client3")
            ),
            ("client", "client2", "client3", "server"),
        )
        self.assertEqual(
            SessionCoordinator._peers_for_role("offline"), ("server", "client")
        )
        SessionCoordinator._require_peer("client2")
        SessionCoordinator._require_peer("client3")
        with self.assertRaises(ValueError):
            SessionCoordinator._require_peer("client0")
        run = RunRecord(
            RUN_ID,
            "A",
            "lease-A",
            "RUNNING",
            "same",
            "@SameMod",
            "profiles",
            "mission",
            [process(4100, "server"), process(4200, "client"), process(4300, "client2")],
        )
        self.assertEqual(
            restart_debt_pairs([run]),
            [(RUN_ID, "server"), (RUN_ID, "client"), (RUN_ID, "client2")],
        )

    def test_the_close_order_covers_every_player_then_the_server(self) -> None:
        """P1 ronda 1: el cierre del duo espera a los dos jugadores."""
        from dayz_mcp.dayz_test_tool import _players_then_server

        self.assertEqual(
            _players_then_server(["client", "client2", "server"]),
            ["client", "client2"],
        )
        self.assertEqual(_players_then_server(["client", "server"]), ["client"])
        self.assertIsNone(_players_then_server(["server"]))
        self.assertIsNone(_players_then_server(["offline", "server"]))
        self.assertIsNone(_players_then_server(["client", "client2"]))

    def test_the_second_player_logs_are_readable(self) -> None:
        """P1 ronda 2: `_client2` cuenta como raíz de perfiles legible.

        Sin esto `logs_since`, `wait_for(role="client2")` y `profile_file` no
        podían abrir los logs del segundo jugador, que es medio requisito de la
        ficha («sus propios logs»).
        """
        from dayz_mcp import launch_logs
        from dayz_mcp import log_tail

        with TemporaryDirectory() as folder:
            root = Path(folder)
            for side in ("_server", "_client", "_client2"):
                (root / side / "profiles").mkdir(parents=True)

            for side in ("_server", "_client", "_client2"):
                self.assertTrue(
                    log_tail.is_allowed_profiles_dir(str(root / side / "profiles")),
                    side,
                )

            siblings = launch_logs._sibling_profile_dirs(
                [str(root / "_server" / "profiles")],
                roles={"server", "client", "client2"},
            )
            self.assertEqual(
                sorted(siblings),
                sorted(
                    str(root / side / "profiles")
                    for side in ("_server", "_client", "_client2")
                ),
            )

    def test_a_run_without_the_second_player_does_not_read_its_logs(self) -> None:
        """P1 ronda 3: `_client2` se abre por rol lanzado, no por existir.

        Un `mode=all` con un `_client2` residual de un duo anterior leía la línea
        vieja: la expansión a tres raíces la admitía por estar en disco y la
        tolerancia de dos segundos del lookback dejaba pasar el fichero.
        """
        from dayz_mcp import launch_logs

        with TemporaryDirectory() as folder:
            root = Path(folder)
            for side in ("_server", "_client", "_client2"):
                (root / side / "profiles").mkdir(parents=True)

            for roles in (None, {"server", "client"}, {"server", "client", "offline"}):
                with self.subTest(roles=roles):
                    self.assertEqual(
                        sorted(
                            launch_logs._sibling_profile_dirs(
                                [str(root / "_server" / "profiles")], roles=roles
                            )
                        ),
                        sorted(
                            str(root / side / "profiles")
                            for side in ("_server", "_client")
                        ),
                    )

    def test_a_failed_server_close_reports_every_player(self) -> None:
        """El cierre parcial de un duo nombra los dos jugadores y el servidor."""
        import asyncio

        from dayz_mcp.dayz_test_tool import _partial_split_close, _RoleCloseFailure

        async def status() -> dict[str, object]:
            return {
                "runs": [
                    {
                        "run_id": RUN_ID,
                        "state": "RUNNING",
                        "processes": [
                            {"pid": 4100, "role": "server"},
                            {"pid": 4200, "role": "client"},
                            {"pid": 4300, "role": "client2"},
                        ],
                    }
                ]
            }

        player_close = {
            "run_id": RUN_ID,
            "client": {"pid": 4200, "windows_found": 1, "windows_posted": 1},
            "client2": {"pid": 4300, "windows_found": 1, "windows_posted": 1},
        }
        result = asyncio.run(
            _partial_split_close(
                status,
                RUN_ID,
                ["client", "client2", "server"],
                [{"player": "Dev", "logout_finished": True}],
                1.0,
                True,
                _RoleCloseFailure("close_failed", True),
                player_close,
                ["client", "client2"],
            )
        )

        self.assertEqual(result["close_order"], ["client", "client2", "server"])
        self.assertEqual(
            [row["role"] for row in result["close_roles"]],
            ["client", "client2", "server"],
        )
        self.assertTrue(result["stop_required"])
        self.assertIn("warnings", result)


class DuoLaunchAnswerTest(unittest.TestCase):
    """The launch answer says whether each connected player survived the call."""

    def _status(self, pid: object) -> dict[str, object]:
        return {
            "runs": [
                {
                    "run_id": RUN_ID,
                    "state": "RUNNING",
                    "processes": [
                        {"pid": 4100, "role": "server"},
                        {"pid": 4200, "role": "client"},
                        {"pid": pid, "role": "client2"},
                    ],
                }
            ]
        }

    def test_a_live_second_player_reads_true(self) -> None:
        from dayz_mcp.dayz_test_tool import _players_alive_from_status

        with patch("dayz_mcp.dayz_test_tool._pid_alive", return_value=True):
            self.assertIs(
                _players_alive_from_status(self._status(4300), RUN_ID).get("client2"),
                True,
            )

    def test_a_dead_second_player_reads_false(self) -> None:
        from dayz_mcp.dayz_test_tool import _players_alive_from_status

        with patch("dayz_mcp.dayz_test_tool._pid_alive", return_value=False):
            self.assertIs(
                _players_alive_from_status(self._status(4300), RUN_ID).get("client2"),
                False,
            )

    def test_a_run_without_a_second_player_reads_no_entry(self) -> None:
        from dayz_mcp.dayz_test_tool import _players_alive_from_status

        status = {
            "runs": [
                {
                    "run_id": RUN_ID,
                    "state": "RUNNING",
                    "processes": [
                        {"pid": 4100, "role": "server"},
                        {"pid": 4200, "role": "client"},
                    ],
                }
            ]
        }
        self.assertNotIn(
            "client2", _players_alive_from_status(status, RUN_ID)
        )
        self.assertEqual(_players_alive_from_status(None, RUN_ID), {})

    def test_a_three_player_run_reads_every_player(self) -> None:
        from dayz_mcp.dayz_test_tool import _players_alive_from_status

        status = {
            "runs": [
                {
                    "run_id": RUN_ID,
                    "state": "RUNNING",
                    "processes": [
                        {"pid": 4100, "role": "server"},
                        {"pid": 4200, "role": "client"},
                        {"pid": 4300, "role": "client2"},
                        {"pid": 4400, "role": "client3"},
                    ],
                }
            ]
        }
        with patch("dayz_mcp.dayz_test_tool._pid_alive", return_value=True):
            alive = _players_alive_from_status(status, RUN_ID)
        self.assertEqual(sorted(alive), ["client", "client2", "client3"])

    def test_the_launch_answer_carries_the_field_null_included(self) -> None:
        from dayz_mcp.dayz_test_tool import WorkerTerminal, _compact_result

        terminal = WorkerTerminal(
            cleanup_degraded=False,
            error_code=None,
            exit_code=0,
            ok=True,
            run_id=RUN_ID,
        )
        with patch("dayz_mcp.dayz_test_tool.time.monotonic", return_value=10.0):
            dead = _compact_result(
                terminal=terminal,
                project="ExampleMod",
                mode="duo",
                started_at=9.0,
                artifacts_paths=[],
                second_player_alive=False,
            )
            single = _compact_result(
                terminal=terminal,
                project="ExampleMod",
                mode="all",
                started_at=9.0,
                artifacts_paths=[],
            )

        self.assertIs(dead["second_player_alive"], False)
        self.assertIn("second_player_alive", single)
        self.assertIsNone(single["second_player_alive"])


if __name__ == "__main__":
    unittest.main()
