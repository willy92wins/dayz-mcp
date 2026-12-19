"""37da fases 2 y 3: N jugadores conectados, cada uno con su peer (`clientK`).

Tres capas, cada una con lo que puede probarse sin DayZ:

* Enforce: el nombre del peer sale del `dayz_mcp.json` del perfil, acepta
  `client` y `clientK` (K >= 2) y el cliente normal sigue enviando exactamente
  lo de siempre. Se ejecuta el constructor y `StartPoll` reales con el harness
  traducido de `tests.poll_harness_helpers`.
* Daemon: cada `clientK` es un peer de pleno derecho (colas, bindings, status,
  cierre diferido) en cuanto la partida lo lanza, y `prepare` escribe
  `peer: "clientK"` solo para ese rol. Un `clientK` que no se lanzó se rechaza
  antes de encolar.
* Tools: el selector `player` de los cinco verbos de cliente, como índice
  entero; 1 no cambia nada y K solo se acepta con el puente de ese jugador
  BOUND.

Nada aquí lanza DayZ ni el daemon (`build_app` y `ServerState` en proceso).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from dayz_mcp import core, dayz_test_tool, loopback
from dayz_mcp import server
from dayz_mcp.server import ServerConfig, build_app
from tests._addon_paths import addon_root
from tests.poll_harness_helpers import _bridge_harness

# El texto con el que el borde rechaza un jugador que la partida no lanzó. Se
# afirma por prefijo y no importando la constante: el contrato es lo que lee el
# coordinador, y así el rojo previo del árbol base falla por su motivo y no por
# un import.
PLAYER_ABSENT = "player_absent"

_MISSION = addon_root() / "scripts" / "5_Mission"
_MESSAGES = _MISSION / "MCPMessages.c"
_CLIENT_BRIDGE = _MISSION / "MCPClientBridge.c"

# Tres jugadores y el servidor en el fixture.
INST_SERVER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
INST_FIRST = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
INST_SECOND = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
INST_THIRD = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
PID_SERVER = 41001
PID_FIRST = 41002
PID_SECOND = 41003
PID_THIRD = 41004
RUN_ID = "multi-run"
_CTIME = "2026-08-18T00:00:00.000000Z"


def _wire(wire: Any) -> bytes:
    """Bytes de un `WireString` del harness (o de un `bytes` ya hecho)."""

    return bytes(getattr(wire, "data", wire))


class EnforcePeerNameTest(unittest.TestCase):
    """El puente de cliente anuncia el peer que le dice su perfil."""

    def test_a_config_without_the_field_still_sends_client(self) -> None:
        ns = _bridge_harness("MCPClientBridge.c")
        ns["StartPoll"]()
        self.assertEqual(len(ns["polls"]), 1)
        wire = ns["polls"][0]
        self.assertTrue(
            wire.startswith(b"poll?peer=client&key="),
            f"el cliente normal cambió su wire: {wire[:48]!r}",
        )
        # Y sigue siendo el nombre que el daemon conoce.
        self.assertTrue(loopback.is_valid_peer("client"))

    def test_a_client_k_sends_its_own_name(self) -> None:
        for name in ("client2", "client3", "client12"):
            with self.subTest(name=name):
                ns = _bridge_harness("MCPClientBridge.c")
                ns["m_Peer"] = ns["_S"].of(name)
                ns["StartPoll"]()
                wire = ns["polls"][0]
                self.assertTrue(
                    wire.startswith(f"poll?peer={name}&key=".encode("ascii")),
                    f"{name} no se anunció con su nombre: {wire[:48]!r}",
                )
                self.assertTrue(loopback.is_valid_peer(name))

    def test_the_client_name_format(self) -> None:
        ns = _bridge_harness("MCPClientBridge.c")
        name = ns["ClientPeerName"]
        cases = {
            "": b"client",
            "client": b"client",
            # "client1" es el primero escrito largo: el nombre histórico.
            "client1": b"client",
            "client0": b"client",
            "client02": b"client",
            "client2": b"client2",
            "client3": b"client3",
            "client10": b"client10",
            "client123456789": b"client123456789",
            # El formato es el mismo en el daemon y en el mod.
            "client1234567890": b"client",
            "client2x": b"client",
            "CLIENT2": b"client",
            # Un cliente nunca anuncia el peer del servidor: se quedaría con
            # su única binding.
            "server": b"client",
        }
        for configured, expected in cases.items():
            with self.subTest(configured=configured):
                self.assertEqual(_wire(name(ns["_S"].of(configured))), expected)

    def test_the_config_class_carries_the_peer_field(self) -> None:
        source = _MESSAGES.read_text(encoding="utf-8")
        match = source.split("class MCPConfig", 1)[1].split("};", 1)[0]
        self.assertIn("string peer;", match)
        # El campo se lee del fichero que ya lleva url/key/instance: no hay
        # una segunda ruta de configuración.
        bridge = _CLIENT_BRIDGE.read_text(encoding="utf-8")
        self.assertIn("m_Peer = ClientPeerName(cfg.peer);", bridge)

    def test_the_close_census_names_the_same_peer(self) -> None:
        bridge = _CLIENT_BRIDGE.read_text(encoding="utf-8")
        self.assertIn("census.peer = PeerName();", bridge)
        self.assertNotIn('census.peer = "client";', bridge)
        self.assertNotIn('poll?peer=client&key=', bridge)


class DaemonMultiPeerTest(unittest.TestCase):
    """Cada `clientK` como destino del daemon: colas, status, cierre y prepare."""

    def setUp(self) -> None:
        self.state = loopback.ServerState("multi-key")
        for instance, role, pid in (
            (INST_SERVER, "server", PID_SERVER),
            (INST_FIRST, "client", PID_FIRST),
            (INST_SECOND, "client2", PID_SECOND),
        ):
            self.state.install_bound_peer(
                instance=instance, role=role, pid=pid, run_id=RUN_ID
            )

    def _poll(self, peer: str, instance: str, pid: int, version: str = "13~1.29.0"):
        return self.state.record_poll(
            peer, version, instance=instance, source_pid=pid
        )

    def test_the_peer_name_format_is_open(self) -> None:
        self.assertTrue(loopback.is_valid_peer("server"))
        self.assertTrue(loopback.is_valid_peer("client"))
        for index in range(2, 13):
            self.assertTrue(loopback.is_valid_peer(f"client{index}"))
            self.assertTrue(
                loopback.command_reaches_peer("vehicle_control", f"client{index}")
            )
        for name in ("client1", "client0", "client02", "CLIENT2", "player2", ""):
            self.assertFalse(loopback.is_valid_peer(name), name)
        self.assertFalse(loopback.command_reaches_peer("vehicle_control", "server"))
        self.assertFalse(loopback.command_reaches_peer("query_all_players", "client2"))
        self.assertFalse(loopback.command_reaches_peer("vehicle_control", "player3"))

    def test_a_client_command_routes_to_its_own_player(self) -> None:
        status, payload = self.state.enqueue_command(
            "camera_get", {}, peer="client2"
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["peer"], "client2")

        status, poll = self._poll("client2", INST_SECOND, PID_SECOND)
        self.assertEqual(status, 200, poll)
        ids = [command["id"] for command in poll.get("commands", [])]
        self.assertEqual(ids, [payload["id"]])

        # Y el primer cliente no ha recibido nada.
        status, first_poll = self._poll("client", INST_FIRST, PID_FIRST)
        self.assertEqual(status, 200, first_poll)
        self.assertEqual(first_poll.get("commands") or [], [])

    def test_three_players_each_get_their_own_command(self) -> None:
        self.state.install_bound_peer(
            instance=INST_THIRD, role="client3", pid=PID_THIRD, run_id=RUN_ID
        )
        queued: dict[str, int] = {}
        for peer in ("client", "client2", "client3"):
            status, payload = self.state.enqueue_command(
                "camera_get", {}, peer=peer
            )
            self.assertEqual(status, 200, payload)
            queued[peer] = payload["id"]

        for peer, instance, pid in (
            ("client", INST_FIRST, PID_FIRST),
            ("client2", INST_SECOND, PID_SECOND),
            ("client3", INST_THIRD, PID_THIRD),
        ):
            with self.subTest(peer=peer):
                status, poll = self._poll(peer, instance, pid)
                self.assertEqual(status, 200, poll)
                ids = [command["id"] for command in poll.get("commands") or []]
                self.assertEqual(
                    ids, [queued[peer]], "la cola de un jugador no es la de otro"
                )

    def test_the_client_queues_do_not_cross(self) -> None:
        for _ in range(2):
            status, _payload = self.state.enqueue_command(
                "camera_get", {}, peer="client2"
            )
            self.assertEqual(status, 200)
        status, first_poll = self._poll("client", INST_FIRST, PID_FIRST)
        self.assertEqual(status, 200)
        self.assertEqual(first_poll.get("commands") or [], [])

    def test_a_server_command_is_refused_for_a_client_peer(self) -> None:
        status, payload = self.state.enqueue_command(
            "query_all_players", {}, peer="client2"
        )
        self.assertEqual((status, payload), (400, {"error": "bad_peer"}))
        status, payload = self.state.enqueue_command(
            "camera_get", {}, peer="player3"
        )
        self.assertEqual((status, payload), (400, {"error": "bad_peer"}))

    def test_a_player_the_run_did_not_launch_is_refused_before_queueing(self) -> None:
        """37da fase 3: generaliza `second_player_absent` al índice del jugador.

        Este run lanzó client y client2. `client3` es un nombre válido, pero no
        hay puente que lo sondee: encolarlo dejaría el comando en una cola que
        nadie drena hasta el timeout del verbo.
        """

        for peer, index in (("client3", 3), ("client7", 7)):
            with self.subTest(peer=peer):
                status, payload = self.state.enqueue_command(
                    "camera_get", {}, peer=peer
                )
                self.assertEqual(status, 400, payload)
                self.assertEqual(
                    payload, {"error": "player_absent", "player": index}
                )
        self.assertEqual(self.state._legacy_queues.get("client3") or [], [])

    def test_the_player_absent_refusal_reaches_the_caller_by_name(self) -> None:
        # El código que emite el enqueue del daemon para un clientK no
        # lanzado viaja con su nombre (no como remote_error).
        self.assertIn("player_absent", server._REMOTE_ERROR_CODES)
        self.assertEqual(
            server._public_enqueue_error({"error": "player_absent", "player": 3}),
            "player_absent",
        )

    def test_a_player_that_never_polled_reads_an_empty_block(self) -> None:
        # P3_R1 P1: un jugador con binding pero sin contadores todavía (la fila
        # nace en prepare o en el bind) leía `/status` con KeyError porque su
        # instancia y la del censo eran ambas "ninguna". Ahora contesta ceros.
        self.state.install_bound_peer(
            instance=INST_THIRD, role="client3", pid=PID_THIRD, run_id=RUN_ID
        )
        snapshot = self.state.status_snapshot()
        self.assertIn("client3", snapshot["peers"])
        self.assertEqual(
            snapshot["peers"]["client3"]["load"], loopback._empty_peer_load()
        )
        payload = core.build_status(
            snapshot, require_version=False, expected_game_version=None
        )
        self.assertIn("client3_peer", payload)
        # Y el camino de lectura repetida tampoco rompe.
        self.assertEqual(
            self.state.status_snapshot()["peers"]["client3"]["load"],
            loopback._empty_peer_load(),
        )

    def test_a_retired_player_row_is_not_bound(self) -> None:
        # P3_R1 P2: una fila que sobrevive al retiro no puede seguir leyendo
        # BOUND; si lo hiciera, el selector del borde aceptaría un `player=3`
        # que el daemon sólo puede rechazar.
        self.state.install_bound_peer(
            instance=INST_THIRD, role="client3", pid=PID_THIRD, run_id=RUN_ID
        )
        self._poll("client3", INST_THIRD, PID_THIRD)
        self.state.retire_run(RUN_ID, "lease_close")
        snapshot = self.state.status_snapshot()
        self.assertIn("client3", snapshot["peers"])
        self.assertNotEqual(
            snapshot["peers"]["client3"]["binding_state"], "BOUND"
        )
        payload = core.build_status(
            snapshot, require_version=False, expected_game_version=None
        )
        self.assertNotEqual(payload["client3_peer"]["binding_state"], "BOUND")

    def test_a_previous_run_player_is_not_a_player_of_the_next_one(self) -> None:
        # P3_R2 P2: el tombstone de un clientK de un run cerrado no convierte al
        # run siguiente en un run con ese jugador (ni fila en /status, ni
        # binding_retired en vez de player_absent).
        self.state.install_bound_peer(
            instance=INST_THIRD, role="client3", pid=PID_THIRD, run_id=RUN_ID
        )
        self.state.retire_run(RUN_ID, "lease_close")
        run2 = "second-run"
        inst_server2 = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        inst_client2 = "99999999-9999-4999-8999-999999999999"
        self.state.install_bound_peer(
            instance=inst_server2, role="server", pid=PID_SERVER + 10, run_id=run2
        )
        self.state.install_bound_peer(
            instance=inst_client2, role="client", pid=PID_FIRST + 10, run_id=run2
        )
        self.assertNotIn("client3", self.state.status_snapshot()["peers"])
        status, payload = self.state.enqueue_command("camera_get", {}, peer="client3")
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload, {"error": "player_absent", "player": 3})

    def test_the_status_publishes_one_row_per_player(self) -> None:
        status, _poll = self._poll("client2", INST_SECOND, PID_SECOND)
        self.assertEqual(status, 200)
        snapshot = self.state.status_snapshot()
        self.assertIn("client2", snapshot["peers"])
        self.assertNotIn("client3", snapshot["peers"])
        self.assertEqual(snapshot["peers"]["client2"]["version"], "13~1.29.0")
        self.assertIsNotNone(snapshot["peers"]["client2"]["last_poll_at"])

        payload = core.build_status(
            snapshot, require_version=False, expected_game_version=None
        )
        self.assertIn("client2_peer", payload)
        # El segundo jugador puntúa con su propia fila, no con la del primero
        # (que en este fixture no ha sondeado nunca).
        self.assertEqual(payload["client2_peer"]["version_state"], "ok")
        self.assertEqual(
            payload["client_peer"]["version_state"], "never_polled_this_generation"
        )
        self.assertEqual(
            set(payload["version_state"]), {"server", "client", "client2"}
        )

        # La misma fila llega por el /status que sirve el daemon (status_provider
        # con core.build_status), que es el que lee bridge_status sobre HTTP.
        from dayz_mcp import daemon

        provider = daemon.make_status_provider(ServerConfig(), self.state)
        served = provider()
        self.assertIn("client2_peer", served)
        self.assertEqual(served["client2_peer"]["version_state"], "ok")
        self.assertEqual(served["client2_peer"]["run_id"], RUN_ID)

        # Con un tercer jugador lanzado, su fila aparece sin tocar nada más.
        self.state.install_bound_peer(
            instance=INST_THIRD, role="client3", pid=PID_THIRD, run_id=RUN_ID
        )
        payload = core.build_status(
            self.state.status_snapshot(),
            require_version=False,
            expected_game_version=None,
        )
        self.assertIn("client3_peer", payload)
        self.assertEqual(
            set(payload["version_state"]),
            {"server", "client", "client2", "client3"},
        )

    def test_prepare_writes_the_peer_of_each_player(self) -> None:
        self.state.config_port = 5555
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaves = {}
            for role, dirname in (
                ("client", "_client"),
                ("client2", "_client2"),
                ("client3", "_client3"),
            ):
                leaf = root / dirname / "leaf"
                leaf.mkdir(parents=True)
                leaves[role] = leaf

            for role, expected in (
                ("client2", "client2"),
                ("client3", "client3"),
            ):
                with self.subTest(role=role):
                    self.state.prepare(RUN_ID, role, str(leaves[role]))
                    written = json.loads(
                        (leaves[role] / "dayz_mcp.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(written["peer"], expected)
                    self.assertIn("instance", written)

            self.state.prepare(RUN_ID, "client", str(leaves["client"]))
            written = json.loads(
                (leaves["client"] / "dayz_mcp.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("peer", written)
            self.assertIn("instance", written)

            # Un config que conserva el nombre de un clientK anterior lo
            # pierde al prepararse para el primer cliente.
            document = json.loads(
                (leaves["client"] / "dayz_mcp.json").read_text(encoding="utf-8")
            )
            document["peer"] = "client3"
            (leaves["client"] / "dayz_mcp.json").write_text(
                json.dumps(document), encoding="utf-8"
            )
            self.state.prepare(RUN_ID, "client", str(leaves["client"]))
            written = json.loads(
                (leaves["client"] / "dayz_mcp.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("peer", written)

    def test_an_offline_binding_is_not_a_player(self) -> None:
        """Ronda 1 de la fase 2 (P1): `offline` cubre server y client, nada más.

        Con `_peer_covers` devolviendo True para cualquier rol `offline`,
        `client2_peer` salía BOUND en un run offline, el selector aceptaba el
        segundo jugador y su cola ligada entregaba el comando al poll del
        cliente: el arnés conducía al único jugador del run.
        """

        state = loopback.ServerState("multi-key")
        state.install_bound_peer(
            instance="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            role="offline",
            pid=41005,
            run_id=RUN_ID,
        )
        self.assertEqual(state._active_bindings_for_peer("client2"), [])
        self.assertEqual(state._active_bindings_for_peer("client3"), [])
        self.assertEqual(len(state._active_bindings_for_peer("server")), 1)
        self.assertEqual(len(state._active_bindings_for_peer("client")), 1)

        payload = core.build_status(
            state.status_snapshot(), require_version=False, expected_game_version=None
        )
        self.assertNotIn("client2_peer", payload)
        self.assertEqual(set(payload["version_state"]), {"server", "client"})

        status, _queued = state.enqueue_command("camera_get", {}, peer="client2")
        self.assertEqual(status, 400)
        status, poll = state.record_poll(
            "client",
            "13~1.29.0",
            instance="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            source_pid=41005,
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            poll.get("commands") or [],
            [],
            "un run offline no puede recibir el comando de otro jugador",
        )

    def test_the_mission_scan_also_runs_for_every_player_root(self) -> None:
        """P2 de la ronda 2: desde `_clientK` también se miran las copias `$mission:`.

        El barrido de restauración recorre `mpmissions` para no borrar el
        config de un rol mientras una copia de misión sigue diciendo
        `profile=test`. Con `_client2` fuera de esa lista, la pasada lanzada
        desde el segundo jugador se saltaba esas copias.
        """

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for dirname in ("_client2", "_client3", "_client", "_server"):
                (root / dirname / "leaf").mkdir(parents=True)
            mission = root / "mpmissions" / "dayzOffline.chernarusplus"
            mission.mkdir(parents=True)
            (mission / "dayz_mcp.json").write_text("{}", encoding="utf-8")

            for dirname in ("_client2", "_client3", "_client", "_server"):
                with self.subTest(root=dirname):
                    found = loopback._mission_configs(root / dirname / "leaf", None)
                    self.assertEqual(
                        [path.parent.name for path in found],
                        ["dayzOffline.chernarusplus"],
                    )

            # Y el barrido de vecinos ve todas las raíces del mismo leaf, con
            # la del propio jugador delante.
            near = loopback._configs_near(root / "_client3" / "leaf")
            self.assertEqual(
                [path.parent.parent.name for path in near],
                ["_client3", "_client", "_client2", "_server"],
            )

    def test_the_deferred_server_close_waits_for_each_player(self) -> None:
        key = (1, RUN_ID)
        self.state._deferred_server_closes[key] = {
            "instance": INST_SERVER,
            "generation": "gen",
            "lease_id": "lease",
            "since": 0.0,
            "clients_pending": ["client", "client2", "client3"],
        }
        first_floor: dict[str, Any] = {
            "net_low": 1,
            "net_high": 2,
            "conn_gen": 3,
            "move_id": 0,
            "weapon_id": 0,
            "look_id": 0,
        }
        second_floor = dict(first_floor, net_low=4, net_high=5)
        third_floor = dict(first_floor, net_low=6, net_high=7)

        def outcome(peer: str) -> dict[str, object]:
            return {
                "round": 1,
                "run_id": RUN_ID,
                "peer": peer,
                "close_id": "7",
            }

        self.state._append_close_outcome_locked(
            outcome("client"), "clean", floor=first_floor
        )
        entry = self.state._deferred_server_closes[key]
        self.assertIsNone(
            entry.get("client_outcome"),
            "el cierre del servidor no puede irse con un jugador sin cerrar",
        )
        self.state._append_close_outcome_locked(
            outcome("client2"), "clean", floor=second_floor
        )
        entry = self.state._deferred_server_closes[key]
        self.assertIsNone(
            entry.get("client_outcome"),
            "el tercer jugador sigue pendiente",
        )
        self.state._append_close_outcome_locked(
            outcome("client3"), "clean", floor=third_floor
        )
        entry = self.state._deferred_server_closes[key]
        closed = cast(dict, entry.get("client_outcome") or {})
        self.assertEqual(closed.get("kind"), "clean")
        carried = cast(list, entry["client_floors"])
        self.assertEqual(
            [item.get("net_low") for item in carried if isinstance(item, dict)],
            [1, 4, 6],
        )


class _FakeRuntime:
    """Runtime de `build_app` con call_bridge y status grabados."""

    def __init__(self, *, bound: tuple[str, ...] = (), live: bool = True) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.status_reads = 0
        self.bound = set(bound)
        self.live = live

    def _peer_row(self, live: bool, binding: str) -> dict[str, Any]:
        return {
            "last_poll_age_s": 0.1 if live else None,
            "queue_depth": 0,
            "capabilities": {
                "state": "unknown",
                "reason": "absent",
                "announced_commands": [],
            },
            "version": "13~1.29.0" if live else None,
            "version_state": "ok" if live else "never_polled_this_generation",
            "version_detail": "",
            "observed_this_generation": live,
            "binding_state": binding,
            "instance_prefix": None,
            "run_id": RUN_ID,
            "bound_last_poll_age_s": 0.1 if live else None,
            "load": {},
        }

    async def bridge_status_payload(self, **_kwargs: Any) -> dict[str, Any]:
        self.status_reads += 1
        payload = {
            "server_peer": self._peer_row(True, "BOUND"),
            "client_peer": self._peer_row(True, "BOUND"),
        }
        for peer in ("client2", "client3", "client4"):
            payload[f"{peer}_peer"] = self._peer_row(
                self.live,
                "BOUND" if peer in self.bound else "LEGACY_UNBOUND",
            )
        return payload

    async def call_bridge(
        self,
        command: str,
        args: dict[str, Any],
        peer: str,
        timeout_s: float,
        expected_fence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del timeout_s, expected_fence
        self.calls.append((command, dict(args), peer))
        return {"ok": 1, "seated": 1, "found": 1, "type": "CarScript"}


class PlayerSelectorTest(unittest.IsolatedAsyncioTestCase):
    """El selector `player` de los cinco verbos de cliente."""

    VERBS = (
        ("vehicle_control", {"throttle": 0.5}),
        ("vehicle_telemetry", {}),
        ("engine_set", {"mode": "start"}),
        ("player_move", {"speed": "walk", "phase": "hold", "hold_s": 0.1}),
        ("vehicle_enter", {"pos": [1.0, 2.0, 3.0], "authority": "client"}),
    )

    def setUp(self) -> None:
        self.app, self.runtime = build_app(ServerConfig(log_sink=lambda _m: None))

    def _install(self, fake: _FakeRuntime) -> None:
        self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = fake.bridge_status_payload  # type: ignore[method-assign]

    def _peers(self, fake: _FakeRuntime) -> list[str]:
        return [peer for _cmd, _args, peer in fake.calls]

    async def test_the_first_player_is_the_client_peer_and_reads_no_status(self) -> None:
        for tool, arguments in self.VERBS:
            with self.subTest(tool=tool):
                fake = _FakeRuntime(bound=("client2", "client3"))
                self._install(fake)
                # Una respuesta del puente que este verbo no sabe leer despues
                # del envio no cambia a quien fue: el destino es lo que se mide.
                try:
                    await self.app.call_tool(tool, dict(arguments))
                except Exception:
                    pass
                self.assertIn(
                    "client", self._peers(fake), f"{tool} no fue al peer client"
                )
                self.assertNotIn("client2", self._peers(fake))
                self.assertEqual(
                    fake.status_reads, 0, f"{tool} leyó /status para el primer jugador"
                )

    async def test_each_player_goes_to_its_own_peer(self) -> None:
        for tool, arguments in self.VERBS:
            for index, peer in ((2, "client2"), (3, "client3")):
                with self.subTest(tool=tool, player=index):
                    fake = _FakeRuntime(bound=("client2", "client3"))
                    self._install(fake)
                    try:
                        await self.app.call_tool(tool, dict(arguments, player=index))
                    except Exception:
                        pass
                    self.assertIn(
                        peer, self._peers(fake), f"{tool} no fue al peer {peer}"
                    )
                    self.assertNotIn("client", self._peers(fake))
                    self.assertEqual(fake.status_reads, 1)

    async def test_a_player_without_a_bound_bridge_is_refused(self) -> None:
        for tool, arguments in self.VERBS:
            with self.subTest(tool=tool):
                fake = _FakeRuntime(bound=("client2",))
                self._install(fake)
                with self.assertRaises(Exception) as caught:
                    await self.app.call_tool(tool, dict(arguments, player=3))
                self.assertIn(PLAYER_ABSENT, str(caught.exception))
                self.assertIn("player=3", str(caught.exception))
                self.assertEqual(fake.calls, [], f"{tool} envió un comando sin peer")

    async def test_the_index_must_be_a_positive_integer(self) -> None:
        fake = _FakeRuntime(bound=("client2",))
        self._install(fake)
        for value in (0, -1):
            with self.subTest(player=value):
                with self.assertRaises(Exception) as caught:
                    await self.app.call_tool("vehicle_control", {"player": value})
                self.assertIn("bad_player", str(caught.exception))
        # Una cadena no es un índice: el esquema la rechaza antes del verbo.
        with self.assertRaises(Exception):
            await self.app.call_tool("vehicle_control", {"player": "second"})
        self.assertEqual(fake.calls, [])

    async def test_vehicle_enter_server_seat_refuses_the_selector(self) -> None:
        fake = _FakeRuntime(bound=("client2",))
        self._install(fake)
        with self.assertRaises(Exception) as caught:
            await self.app.call_tool(
                "vehicle_enter",
                {"pos": [1.0, 2.0, 3.0], "uid": "76561198000000000", "player": 2},
            )
        self.assertIn(
            "player only applies to authority='client'", str(caught.exception)
        )
        self.assertEqual(fake.calls, [])

    async def test_an_offline_run_refuses_every_other_player(self) -> None:
        """El status que ve el borde en un run offline no ofrece ningún clientK.

        Es el P1 de la ronda 1 de la fase 2: el caso no se simula con un
        fixture a mano, se construye con un `ServerState` real y su binding
        `offline`.
        """

        state = loopback.ServerState("multi-key")
        state.install_bound_peer(
            instance="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            role="offline",
            pid=41005,
            run_id=RUN_ID,
        )
        payload = core.build_status(
            state.status_snapshot(), require_version=False, expected_game_version=None
        )
        fake = _FakeRuntime()

        async def offline_status(**_kwargs: Any) -> dict[str, Any]:
            fake.status_reads += 1
            return payload

        self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = offline_status  # type: ignore[method-assign]
        for index in (2, 3):
            with self.subTest(player=index):
                with self.assertRaises(Exception) as caught:
                    await self.app.call_tool(
                        "vehicle_control", {"throttle": 1.0, "player": index}
                    )
                self.assertIn(PLAYER_ABSENT, str(caught.exception))
        self.assertEqual(fake.calls, [])

    async def test_the_five_client_verbs_publish_the_selector(self) -> None:
        for tool in (
            "vehicle_control",
            "vehicle_telemetry",
            "engine_set",
            "player_move",
            "vehicle_enter",
        ):
            with self.subTest(tool=tool):
                registered = self.app._tool_manager.get_tool(tool)
                schema = registered.parameters
                self.assertIn("player", schema["properties"], tool)
                self.assertEqual(schema["properties"]["player"]["default"], 1)
                self.assertEqual(schema["properties"]["player"]["type"], "integer")
                self.assertIn(
                    "player is the connected player",
                    registered.description,
                    tool,
                )
                self.assertIn("player_absent", registered.description)


class MultiLaunchWiringTest(unittest.IsolatedAsyncioTestCase):
    """El tool público lleva `clients` hasta el ejecutor y el sello lo exige.

    P3_R2 P1: `dayz_test_run(mode="multi", clients=3)` perdía el conteo en dos
    saltos (server -> `execute_dayz_test_run`, y esa función no lo declaraba),
    así que ningún multi podía sellarse por el tool.
    """

    async def _seen_kwargs(self, arguments: dict) -> dict:
        from unittest.mock import patch

        from tests.client_helpers import _fixture_client_runtime

        config = ServerConfig(
            mode="client",
            key="k",
            port=12345,
            client_platform="codex",
            log_sink=lambda _m: None,
        )
        runtime = _fixture_client_runtime(config)
        with patch.object(server, "ClientRuntime", return_value=runtime):
            app, _built = build_app(config)
        seen: dict = {}

        async def spy(*_args: object, **kwargs: object) -> dict:
            seen.update(kwargs)
            return {
                "status": "succeeded",
                "project": "ExampleMod",
                "mode": "multi",
                "run_id": "12345678-1234-4234-8234-1234567890ab",
                "phase": "completed",
                "elapsed_s": 0.1,
                "artifacts_paths": [],
                "error_code": None,
                "cleanup_degraded": False,
            }

        with patch.object(server.dayz_test_tool, "execute_dayz_test_run", spy):
            await app.call_tool(
                "dayz_test_run", {"project": "ExampleMod", **arguments}
            )
        return seen

    async def test_the_public_tool_forwards_the_client_count(self) -> None:
        seen = await self._seen_kwargs(
            {"mode": "multi", "clients": 3, "preflight": True}
        )
        self.assertEqual(seen.get("clients"), 3)
        self.assertEqual(seen.get("mode"), "multi")

    def test_the_wrapper_forwards_to_the_executor(self) -> None:
        from unittest.mock import patch

        async def fake(*_args: object, **kwargs: object) -> dict:
            return {"seen": dict(kwargs)}

        with patch.object(dayz_test_tool, "_execute_dayz_test_run", fake):
            result = asyncio.run(
                dayz_test_tool.execute_dayz_test_run(
                    cast(Any, object()),
                    project="ExampleMod",
                    mode="multi",
                    clients=4,
                    preflight=True,
                )
            )
        seen = cast("dict[str, object]", result["seen"])
        self.assertEqual(seen.get("clients"), 4)

    def test_a_client_count_needs_its_mode(self) -> None:
        from tests.dayz_test_tool_helpers import _policy, _sealed

        policy = _policy()
        for mode in ("duo", "all"):
            with self.subTest(mode=mode), self.assertRaisesRegex(
                dayz_test_tool.DayzTestToolError, "clients_requires_multi_mode"
            ):
                dayz_test_tool.build_run_request(
                    _sealed(policy), project=policy.mod, mode=mode, clients=3
                )


if __name__ == "__main__":
    unittest.main()
