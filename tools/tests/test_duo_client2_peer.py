"""37da fase 2: el segundo jugador como peer propio (`client2`).

Tres capas, cada una con lo que puede probarse sin DayZ:

* Enforce: el nombre del peer sale del `dayz_mcp.json` del perfil y el
  cliente normal sigue enviando exactamente lo de siempre. Se ejecuta el
  constructor y `StartPoll` reales con el harness traducido de
  `tests.poll_harness_helpers`.
* Daemon: `client2` es un peer de pleno derecho (`VALID_PEERS`, colas,
  bindings, status, cierre diferido) y `prepare` escribe `peer: "client2"`
  solo para ese rol.
* Tools: el selector `player` de los cinco verbos de cliente; `first` no
  cambia nada y `second` solo se acepta con el puente del segundo jugador
  BOUND.

Nada aquí lanza DayZ ni el daemon (`build_app` y `ServerState` en proceso).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from dayz_mcp import core, loopback
from dayz_mcp.server import ServerConfig, build_app
from tests._addon_paths import addon_root
from tests.poll_harness_helpers import _bridge_harness

# El texto con el que el borde rechaza `player="second"` sin peer. Se afirma
# por prefijo y no importando la constante: el contrato es lo que lee el
# coordinador, y así el rojo previo del árbol base falla por su motivo y no
# por un import.
SECOND_PLAYER_ABSENT = "second_player_absent"

_MISSION = addon_root() / "scripts" / "5_Mission"
_MESSAGES = _MISSION / "MCPMessages.c"
_CLIENT_BRIDGE = _MISSION / "MCPClientBridge.c"

# Tres peers fijos del fixture: dos clientes y el servidor.
INST_SERVER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
INST_FIRST = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
INST_SECOND = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
PID_SERVER = 41001
PID_FIRST = 41002
PID_SECOND = 41003
RUN_ID = "duo-run"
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
        self.assertIn("client", loopback.VALID_PEERS)

    def test_the_second_player_sends_client2(self) -> None:
        ns = _bridge_harness("MCPClientBridge.c")
        ns["m_Peer"] = ns["_S"].of("client2")
        ns["StartPoll"]()
        wire = ns["polls"][0]
        self.assertTrue(
            wire.startswith(b"poll?peer=client2&key="),
            f"el segundo jugador no se anunció como client2: {wire[:48]!r}",
        )
        self.assertIn("client2", loopback.VALID_PEERS)

    def test_only_the_two_client_names_are_honoured(self) -> None:
        ns = _bridge_harness("MCPClientBridge.c")
        name = ns["ClientPeerName"]
        cases = {
            "": b"client",
            "client": b"client",
            "client2": b"client2",
            # Un cliente nunca anuncia el peer del servidor: se quedaría con
            # su única binding.
            "server": b"client",
            "client3": b"client",
            "CLIENT2": b"client",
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


class DaemonSecondPeerTest(unittest.TestCase):
    """`client2` como destino del daemon: colas, status, cierre y prepare."""

    def setUp(self) -> None:
        self.state = loopback.ServerState("duo-key")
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

    def test_the_daemon_lists_three_peers(self) -> None:
        self.assertEqual(
            loopback.VALID_PEERS, {"server", "client", "client2"}
        )
        self.assertEqual(loopback.CLIENT_SIDE_PEERS, ("client", "client2"))
        self.assertTrue(loopback.command_reaches_peer("vehicle_control", "client2"))
        self.assertTrue(loopback.command_reaches_peer("vehicle_control", "client"))
        self.assertFalse(loopback.command_reaches_peer("vehicle_control", "server"))
        self.assertFalse(loopback.command_reaches_peer("query_all_players", "client2"))

    def test_a_client_command_routes_to_the_second_peer(self) -> None:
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

    def test_the_two_client_queues_do_not_cross(self) -> None:
        for _ in range(2):
            status, _payload = self.state.enqueue_command(
                "camera_get", {}, peer="client2"
            )
            self.assertEqual(status, 200)
        status, first_poll = self._poll("client", INST_FIRST, PID_FIRST)
        self.assertEqual(status, 200)
        self.assertEqual(first_poll.get("commands") or [], [])

    def test_a_server_command_is_refused_for_the_second_peer(self) -> None:
        status, payload = self.state.enqueue_command(
            "query_all_players", {}, peer="client2"
        )
        self.assertEqual((status, payload), (400, {"error": "bad_peer"}))
        status, payload = self.state.enqueue_command(
            "camera_get", {}, peer="client3"
        )
        self.assertEqual((status, payload), (400, {"error": "bad_peer"}))

    def test_the_status_publishes_the_second_peer_row(self) -> None:
        status, _poll = self._poll("client2", INST_SECOND, PID_SECOND)
        self.assertEqual(status, 200)
        snapshot = self.state.status_snapshot()
        self.assertIn("client2", snapshot["peers"])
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
        self.assertEqual(set(payload["version_state"]), {"server", "client", "client2"})

    def test_prepare_writes_the_peer_only_for_the_second_player(self) -> None:
        self.state.config_port = 5555
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            second = root / "_client2" / "leaf"
            second.mkdir(parents=True)
            first = root / "_client" / "leaf"
            first.mkdir(parents=True)

            self.state.prepare(RUN_ID, "client2", str(second))
            written = json.loads((second / "dayz_mcp.json").read_text(encoding="utf-8"))
            self.assertEqual(written["peer"], "client2")
            self.assertIn("instance", written)

            self.state.prepare(RUN_ID, "client", str(first))
            written = json.loads((first / "dayz_mcp.json").read_text(encoding="utf-8"))
            self.assertNotIn("peer", written)
            self.assertIn("instance", written)

            # Un config que conserva el nombre de un client2 anterior lo
            # pierde al prepararse para el primer cliente.
            document = json.loads(
                (first / "dayz_mcp.json").read_text(encoding="utf-8")
            )
            document["peer"] = "client2"
            (first / "dayz_mcp.json").write_text(
                json.dumps(document), encoding="utf-8"
            )
            self.state.prepare(RUN_ID, "client", str(first))
            written = json.loads((first / "dayz_mcp.json").read_text(encoding="utf-8"))
            self.assertNotIn("peer", written)

    def test_an_offline_binding_is_not_a_second_player(self) -> None:
        """Ronda 1 de la fase 2 (P1): `offline` cubre server y client, no client2.

        Con `_peer_covers` devolviendo True para cualquier rol `offline`,
        `client2_peer` salía BOUND en un run offline, el selector aceptaba
        `player="second"` y su cola ligada entregaba el comando al poll del
        cliente: el arnés conducía al único jugador del run.
        """

        state = loopback.ServerState("duo-key")
        state.install_bound_peer(
            instance="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            role="offline",
            pid=41004,
            run_id=RUN_ID,
        )
        self.assertEqual(state._active_bindings_for_peer("client2"), [])
        self.assertEqual(len(state._active_bindings_for_peer("server")), 1)
        self.assertEqual(len(state._active_bindings_for_peer("client")), 1)

        payload = core.build_status(
            state.status_snapshot(), require_version=False, expected_game_version=None
        )
        self.assertNotEqual(payload["client2_peer"]["binding_state"], "BOUND")

        status, _queued = state.enqueue_command("camera_get", {}, peer="client2")
        self.assertEqual(status, 200)
        status, poll = state.record_poll(
            "client",
            "13~1.29.0",
            instance="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            source_pid=41004,
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            poll.get("commands") or [],
            [],
            "un run offline no puede recibir el comando de player=\"second\"",
        )

    def test_the_mission_scan_also_runs_for_the_second_player(self) -> None:
        """P2 de la ronda 2: desde `_client2` también se miran las copias `$mission:`.

        El barrido de restauración recorre `mpmissions` para no borrar el
        config de un rol mientras una copia de misión sigue diciendo
        `profile=test`. Con `_client2` fuera de esa lista, la pasada lanzada
        desde el segundo jugador se saltaba esas copias.
        """

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaf = root / "_client2" / "leaf"
            leaf.mkdir(parents=True)
            mission = root / "mpmissions" / "dayzOffline.chernarusplus"
            mission.mkdir(parents=True)
            (mission / "dayz_mcp.json").write_text("{}", encoding="utf-8")

            found = loopback._mission_configs(leaf, None)
            self.assertEqual(
                [path.parent.name for path in found],
                ["dayzOffline.chernarusplus"],
            )
            # Y la raíz del primer cliente ve lo mismo: una sola regla.
            first = root / "_client" / "leaf"
            first.mkdir(parents=True)
            self.assertEqual(
                [path.parent.name for path in loopback._mission_configs(first, None)],
                ["dayzOffline.chernarusplus"],
            )

    def test_the_deferred_server_close_waits_for_each_player(self) -> None:
        key = (1, RUN_ID)
        self.state._deferred_server_closes[key] = {
            "instance": INST_SERVER,
            "generation": "gen",
            "lease_id": "lease",
            "since": 0.0,
            "clients_pending": ["client", "client2"],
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

        def outcome(peer: str, floor: dict[str, Any]) -> dict[str, object]:
            return {
                "round": 1,
                "run_id": RUN_ID,
                "peer": peer,
                "close_id": "7",
            }

        self.state._append_close_outcome_locked(
            outcome("client", first_floor), "clean", floor=first_floor
        )
        entry = self.state._deferred_server_closes[key]
        self.assertIsNone(
            entry.get("client_outcome"),
            "el cierre del servidor no puede irse con un jugador sin cerrar",
        )
        self.state._append_close_outcome_locked(
            outcome("client2", second_floor), "clean", floor=second_floor
        )
        entry = self.state._deferred_server_closes[key]
        self.assertEqual(entry.get("client_outcome", {}).get("kind"), "clean")
        carried = cast(list, entry["client_floors"])
        self.assertEqual(
            [item.get("net_low") for item in carried if isinstance(item, dict)],
            [1, 4],
        )


class _FakeRuntime:
    """Runtime de `build_app` con call_bridge y status grabados."""

    def __init__(self, *, second_bound: bool, second_live: bool = True) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.status_reads = 0
        self.second_bound = second_bound
        self.second_live = second_live

    def _peer_row(self, live: bool, binding: str) -> dict[str, Any]:
        return {
            "last_poll_age_s": 0.1 if live else None,
            "queue_depth": 0,
            "capabilities": {"state": "unknown", "reason": "absent", "announced_commands": []},
            "version": "13~1.29.0" if live else None,
            "version_state": "ok" if live else "never_polled_this_generation",
            "version_detail": "",
            "observed_this_generation": live,
            "binding_state": binding if live or binding == "BOUND" else binding,
            "instance_prefix": None,
            "run_id": RUN_ID,
            "bound_last_poll_age_s": 0.1 if live else None,
            "load": {},
        }

    async def bridge_status_payload(self, **_kwargs: Any) -> dict[str, Any]:
        self.status_reads += 1
        return {
            "server_peer": self._peer_row(True, "BOUND"),
            "client_peer": self._peer_row(True, "BOUND"),
            "client2_peer": self._peer_row(
                self.second_live,
                "BOUND" if self.second_bound else "LEGACY_UNBOUND",
            ),
        }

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

    def setUp(self) -> None:
        self.app, self.runtime = build_app(ServerConfig(log_sink=lambda _m: None))

    async def _run(self, fake: _FakeRuntime, tool: str, arguments: dict[str, Any]):
        self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = fake.bridge_status_payload  # type: ignore[method-assign]
        try:
            return await self.app.call_tool(tool, arguments)
        except Exception:
            return None

    def _peers(self, fake: _FakeRuntime) -> list[str]:
        return [peer for _cmd, _args, peer in fake.calls]

    async def test_the_first_player_is_the_client_peer_and_reads_no_status(self) -> None:
        cases = (
            ("vehicle_control", {"throttle": 0.5}),
            ("vehicle_telemetry", {}),
            ("engine_set", {"mode": "start"}),
            ("player_move", {"speed": "walk", "phase": "hold", "hold_s": 0.1}),
            ("vehicle_enter", {"pos": [1.0, 2.0, 3.0], "authority": "client"}),
        )
        for tool, arguments in cases:
            with self.subTest(tool=tool):
                fake = _FakeRuntime(second_bound=True)
                await self._run(fake, tool, dict(arguments))
                self.assertIn("client", self._peers(fake), f"{tool} no fue al peer client")
                self.assertNotIn("client2", self._peers(fake))
                self.assertEqual(
                    fake.status_reads, 0, f"{tool} leyó /status para el primer jugador"
                )

    async def test_the_second_player_goes_to_client2(self) -> None:
        cases = (
            ("vehicle_control", {"throttle": 0.5}),
            ("vehicle_telemetry", {}),
            ("engine_set", {"mode": "start"}),
            ("player_move", {"speed": "walk", "phase": "hold", "hold_s": 0.1}),
            ("vehicle_enter", {"pos": [1.0, 2.0, 3.0], "authority": "client"}),
        )
        for tool, arguments in cases:
            with self.subTest(tool=tool):
                fake = _FakeRuntime(second_bound=True)
                await self._run(fake, tool, dict(arguments, player="second"))
                self.assertIn(
                    "client2", self._peers(fake), f"{tool} no fue al peer client2"
                )
                self.assertNotIn("client", self._peers(fake))
                self.assertEqual(fake.status_reads, 1)

    async def test_the_second_player_is_refused_without_a_bound_bridge(self) -> None:
        for tool, arguments in (
            ("vehicle_control", {"throttle": 0.5}),
            ("vehicle_telemetry", {}),
            ("engine_set", {"mode": "start"}),
            ("player_move", {"speed": "walk", "phase": "hold", "hold_s": 0.1}),
            ("vehicle_enter", {"pos": [1.0, 2.0, 3.0], "authority": "client"}),
        ):
            with self.subTest(tool=tool):
                fake = _FakeRuntime(second_bound=False)
                self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
                self.runtime.bridge_status_payload = fake.bridge_status_payload  # type: ignore[method-assign]
                with self.assertRaises(Exception) as caught:
                    await self.app.call_tool(tool, dict(arguments, player="second"))
                self.assertIn(SECOND_PLAYER_ABSENT, str(caught.exception))
                self.assertEqual(fake.calls, [], f"{tool} envió un comando sin peer")

    async def test_an_unknown_selector_is_refused(self) -> None:
        fake = _FakeRuntime(second_bound=True)
        self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = fake.bridge_status_payload  # type: ignore[method-assign]
        with self.assertRaises(Exception) as caught:
            await self.app.call_tool("vehicle_control", {"player": "third"})
        self.assertIn("bad_player", str(caught.exception))
        self.assertEqual(fake.calls, [])

    async def test_vehicle_enter_server_seat_refuses_the_selector(self) -> None:
        fake = _FakeRuntime(second_bound=True)
        self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = fake.bridge_status_payload  # type: ignore[method-assign]
        with self.assertRaises(Exception) as caught:
            await self.app.call_tool(
                "vehicle_enter",
                {"pos": [1.0, 2.0, 3.0], "uid": "76561198000000000", "player": "second"},
            )
        self.assertIn("player only applies to authority='client'", str(caught.exception))
        self.assertEqual(fake.calls, [])

    async def test_an_offline_run_refuses_the_second_player(self) -> None:
        """El status que ve el borde en un run offline no ofrece client2.

        Es el P1 de la ronda 1: el caso no se simula con un fixture a mano,
        se construye con un `ServerState` real y su binding `offline`.
        """

        state = loopback.ServerState("duo-key")
        state.install_bound_peer(
            instance="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            role="offline",
            pid=41004,
            run_id=RUN_ID,
        )
        payload = core.build_status(
            state.status_snapshot(), require_version=False, expected_game_version=None
        )
        fake = _FakeRuntime(second_bound=False)

        async def offline_status(**_kwargs: Any) -> dict[str, Any]:
            fake.status_reads += 1
            return payload

        self.runtime.call_bridge = fake.call_bridge  # type: ignore[method-assign]
        self.runtime.bridge_status_payload = offline_status  # type: ignore[method-assign]
        with self.assertRaises(Exception) as caught:
            await self.app.call_tool("vehicle_control", {"throttle": 1.0, "player": "second"})
        self.assertIn(SECOND_PLAYER_ABSENT, str(caught.exception))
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
                self.assertEqual(schema["properties"]["player"]["default"], "first")
                self.assertIn(
                    "player selects which connected player",
                    registered.description,
                    tool,
                )
                self.assertIn("second_player_absent", registered.description)


if __name__ == "__main__":
    unittest.main()
