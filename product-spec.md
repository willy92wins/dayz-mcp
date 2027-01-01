# product-spec.md — DayZ-MCP

> **Definición de Producto Final (DPF)** — el contrato de "qué es terminado".
> Lo lee toda sesión al entrar (referenciado desde `CLAUDE.md`). Es el target estable;
> el progreso vivo va en `HANDOFF.md` y handoffs (`30_Sessions/`), NO aquí.
> Se cierra/actualiza con el Grill de producto (workflow.md §"Grill — Modo A").
> Diseño completo en [`dayz-mcp-architecture.md`](dayz-mcp-architecture.md).

## Qué es "terminado" (alcance acordado)

Un **servidor MCP** que expone DayZ (DayZDiag) como **tools tipadas** para que un agente
**conduzca el juego y extraiga datos estructurados**, server-authoritative, **sin teclas SO
ni OCR**. "Terminado" = la **tool surface completa** (11 tools / 6 dominios en el alcance
original, ver `dayz-mcp-architecture.md` §4; hoy son 104 tools registradas, ver
`README.md`) operativa vía MCP stdio, con **seguridad fail-closed**, y
captura visual por **window-grab** del cliente renderizado. Se entrega por las 5 fases del
§8 del architecture doc (POC → Control → Observación → Visual → MCP completo).

**Confirmado con usuario 2026-06-06** (Grill Modo A; ver Changelog).

## Cláusula de desafío (el criterio sirve a la intención)

Cada criterio de abajo es la forma *verificable* de una **intención** (`Intent` de su grupo).
El criterio binario es el gate y **no se cumple a la letra rompiendo el espíritu**. Si al
planificar/implementar una fase se detecta que (a) un criterio **choca** con su `Intent`,
(b) hay un camino **más simple** que satisface el `Intent` igual, o (c) el `Intent` revela un
**criterio que falta**, hay que **surfacearlo en el Grill de plan (Modo B)** ANTES de
implementar. El usuario adjudica; todo cambio baja al *Changelog de alcance*.

## Criterios de aceptación verificables

> Estado: ✓ hecho · ⏳ en curso · ❓ sin empezar · [verify] correcto offline, falta validación in-game.

### A — Transporte & readiness (POC fase 0)

> **Intent**: probar que un agente puede mandar un comando y recibir **datos estructurados**
> de DayZ **sin estancar el sim de 60Hz**. Es el cimiento de todo el resto: si el round-trip
> async no funciona o bloquea el tick, ninguna otra tool es viable.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| A1 | `query_player_state` devuelve la **posición autoritativa** del player | pos devuelta == coord del **spawn determinista de la mission de test** (no la tool `world_spawn`; la mission *setea* la coord, el POC la *lee*), error < 0.5 m | ✓ **in-game 2026-06-07 (re-cert X.5)** — bridge vs marker independiente = **0.0313 m** < 0.5 m (`target`=marker, fallback a `playerReadyPos` eliminado) |
| A2 | El round-trip **no bloquea el tick** `[intent: el RTT no debe congelar el sim]` | el tick avanza durante un GET async en vuelo: `tick_poll_callback − tick_poll_sent` ≥ 5 con `/poll` retrasado por el server | ✓ **in-game 2026-06-07** (ticks_in_flight=4741 con delay 600ms; run_045213) |
| A3 | **Correlation-id** casa pedido↔resultado | 2 comandos encolados resuelven cada uno a su propio resultado, sin cruce | ✓ **in-game 2026-06-07** (ids 9,10, pos_distance 0.0) |
| A4 | **Fail-closed** | request sin key → 401; key incorrecta → 401; comando fuera de whitelist → rechazado; si el servidor no puede confirmar bind 127.0.0.1 → aborta al arrancar | ✓ **in-game 2026-06-07** (sin key→401, key mala→401, `/enqueue` sin key→401, `evil`→400) |
| A5 | **Resiliencia** del lazo | servidor Python caído: el mod no crashea ni spamea (reintenta en cadencia con backoff); al volver el servidor, el round-trip se reanuda solo | ✓ **in-game 2026-06-07** (server caído 6s: backoff `error=7` 1→2, sin crash; post-relaunch `ok=1`) |

### B — Control (fase 1)

> **Intent**: montar un escenario y **conducir sin input del SO**.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| B1 | `world_spawn` crea la entidad pedida en la pos pedida | entidad existe server-side post-spawn (enumeración / raycast) | ✓ **in-game 2026-06-08** (id=22 `Hatchback_02` found=1, pos_real verificado; + negativos unknown_type/bad_pos×2/bad_flags/args-no-dict→400) |
| B2 | `vehicle_enter` sienta al player | `GetCommand_Vehicle()!=null` + `!IsGettingIn()` + `GetVehicleSeat()==DayZPlayerConstants.VEHICLESEAT_DRIVER` (constante nombrada, NO literal 0) + 1-2 ticks | ✓ **in-game 2026-06-08** (id=27 seated=1 seat="driver"; requirió fix de deadlines tick→tiempo, anim ~2 s) |
| B3 | `vehicle_drive` mueve el vehículo | PROBE de decisión completado **in-game 2026-06-08**: motor controlable server-side (`engine_on_server=1`) pero **movimiento client-authoritative** (speedo≈0 / pos_delta≈0 con throttle 1.0, fixture_ready=true, net=PHYSICS — confirma `actionstartengine.c:51-58`). Conducir desde el server **descartado**. | ✓ probe (client-auth); **conducción DIFERIDA a fase client-peer** → retomada por el **grupo G** (fase 5, peer owner) |
| B4 | Control UI e input engine-native | La superficie pública conduce teclas y widgets sin input del SO. Una búsqueda ambigua falla cerrada o se acota por raíz; cada respuesta identifica la petición y, si existe, el match, y `ui_click` identifica además el handler cuando aplique. `ui_click(mode="complete")` sintetiza por script `OnMouseButtonDown`→`OnMouseButtonUp`→`OnClick` en el centro de pantalla del widget (redondeado): cada fase recorre el mismo walk que `direct` y las tres corren siempre, aunque una anterior consuma. `bubble=false` detiene cada fase en el primer handler hallado; `bubble=true` pasa la fase que un handler declina al siguiente de la cadena y al menú. La respuesta añade `click_sequence` (centro y, por fase, `handler`, `consumed` y `received`); `ok` si alguna fase consumió, `not_handled` si hubo handlers y ninguno consumió, `no_handler` si ninguna fase halló handler. No hay input del SO, ni movimiento de cursor, ni foco: el estado que solo mueve un ratón real (el aspecto pulsado de un botón) no cambia. Gates independientes: una tecla cambia el estado del consumidor y el control no; un `ScriptView` muta estado; un handler que escucha down/up recibe las tres fases en orden; homónimos sin raíz devuelven `ambiguous_path`; auth/validación/readiness siguen siendo errores fail-closed. | parcial, in-game (2026-09-30/10-01): una tecla cambia el consumidor (`input_trigger` ESC cierra un confirm por mission y por game); `complete` entrega down, up y click en orden al handler del diálogo, con `bubble=false` y `bubble=true`, y responde `not_handled` sin efecto. Sin prueba en juego en esta versión: el gate de `ScriptView` y `ambiguous_path` |

### C — Observación sin píxeles (fase 2)

> **Intent**: emitir **verdicts de test headless** sin necesitar captura visual.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| C1 | `scene_raycast` devuelve hit estructurado | objeto/dist/normal vs un objeto a distancia conocida | ✓ **in-game 2026-06-08** (run PBO, `C:\tmp\fase2-verdict.json` overall_pass): smoke al suelo, din `Hatchback_02` + estático `Land_Misc_Well_Pump_Blue` (server golpea geo estática), negativo al cielo `hit=0`. **Primaria=`RayCastBullet`** (normal unitaria; el `dir` de `RaycastRVProxy` no lo es). Sin `GetCrosshairObject` (from/to explícitos) |
| C2 | `telemetry_read` devuelve datos del fixture | parse correcto de un fixture/JSON-lines conocido | ✓ **in-game 2026-06-08** (run PBO): `object_at` (Hatchback `health01=1.0`, pos/orient/vel) + `fixture_jsonl` (`fx2`, value 7.5, 2 líneas) + 5 negativos (bad_args/fixture_not_found/parse_error/type-not-found/ambiguous) |
| C3 | Observabilidad semántica de cargo, vehículo y presencia | `entities_query` expone capacidad real de cargo (`GetCargo()!=null`), sin listas de classnames; un contenedor vacío da `has_cargo=true` y una entidad sin cargo da `false`. Una consulta remota acreditada sin jugadores devuelve `reason=no_player_connected`, mientras un fallo de consulta conserva `remote_unverified`. `vehicle_telemetry` rellena coherentemente presencia, asiento, tipo y classname para conductor y jugador no sentado antes de las métricas exclusivas de `CarScript`. El caso del pasajero se retira (D-95): `vehicle_enter` solo sienta al conductor. | ❓ |
| C4 | Esperas headless conservan señales inmediatas | `wait_for(log_matches)` usa un lookback acotado para no perder una respuesta ya emitida justo antes de crear su marker: con una ventana de 200 líneas, el borde 200 satisface y 201 no; en el flujo causal `action→respuesta ya publicada→wait_for`, 200 satisface y 0 vence. El timeout normal sigue siendo `ok=true,satisfied=false`. `wait_for(file_matches)` espera una subcadena (no regex) en un fichero relativo al `$profile` del rol lanzado en el único run poseído o adoptado; el directorio sale de la policy de proyecto/modo, no de una ruta del caller. Rechaza `lookback_from=launch`, traversal, ADS y reparse. El lookback por defecto puede coincidir con texto ya presente; un marker de ese fichero con `lookback_lines=0` fija el borde. Cada poll, también si el fichero falta, renueva el lease con `session_heartbeat`. Un fichero ilegible queda en `scanned` y no satisface. | ✓ offline + in-game (BUG-086 en validation-matrix; tests de lookback de `test_wait_for`; `file_matches` offline en `test_lease_ttl_and_file_wait`) |

### D — Visual (fase 3)

> **Intent**: "ver" multi-ángulo para verdicts que **requieren píxeles**. Exige cliente con renderer.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| D1 | `camera_set`/`camera_get` posan y miden la cámara | **`Camera.GetCurrentCamera().GetTransform`** == pose comandada (tolerancia), conserva roll (set vía `SetOrientation` yaw/pitch/roll; NO el indexado `GetCamera(0,…)`, solo GAME_TEMPLATE) | ✓ **in-game 2026-06-10** (`camera_set`/`camera_get`: matrix==pose `matrix_max_error 3.4e-05`, roll preservado, pos 3.9e-05 m, fov exacto; fail-closed cliente OK; GATE=PASS) |
| D2 | `capture_screenshot` entrega la imagen por window-grab (**síncrono, sin job-id, acotado a un run en estado vivo**) | imagen no-negra con contenido real, **JPEG q82 por defecto** (PNG seleccionable, `DEFAULT_FORMAT` en `mcp_capture.py`), **≤ ~25k tokens (Claude Code; NO 1MB)** vía downscale agresivo, y **best-of-N host-side** por frame-diff (`choose_stable_frame` elige el frame de menor delta adyacente: es **selección, no gate**). Lo que SÍ rechaza `grab_stable_frame`: captura fallida, `clientStats` no verificables (`frame_client_area_unverified`) y client-area todo-negro (`frame_client_all_black`); la inestabilidad **no** es motivo de rechazo. El gate de estado es de lifecycle (`_CAPTURE_LIVE_RUN_STATES`), no de readiness in-world | ✓ **in-game 2026-06-10** (host-side: selector `class=='DayZ'`+DPI-aware, best-of-N, downscale a presupuesto, ImageContent síncrono; frame real meanB 155 / nonBlack 0.9999, ≤ tokens; GATE=PASS) |
| D3 | Espacio de coordenadas de captura | El crop normalizado usa por defecto el client area que comparte coordenadas con `ui_tree`; `crop_space=window` conserva el espacio legacy exterior. Una fixture sintética con chrome y viewport de colores distintos valida píxeles contra un client rect independiente. Pedir `client` con rect ausente o inválido falla cerrado, incluso con crop vacío. | ✓ offline (`4567fe3`; contrato `crop_space` de `test_mcp_capture`) |

### E — MCP completo & seguridad endurecida (fase 4)

> **Intent**: el end-goal **usable e instalable**, con la seguridad llevada a producción-local.
>
> **Intent de E7 y E8** (2026-11-25): que quien tenga DayZ y un agente monte el puente sin clonar ni compilar, con la misma seguridad: solo loopback, clave por instalación y lista blanca.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| E1 | Tool surface completa vía **MCP stdio** | las **12 tools canónicas** (lista en `plans/2026-06-10-fase4-mcp.md` §2; con install default `tools/list` muestra 11 — `exec_enforce` solo con flag ON) aparecen y responden desde un cliente MCP real | ✓ **in-game 2026-06-10 (gate 4A+4B)** — 9 tools 4A (gate 4A) + `world_time_set`/`world_weather_set`/`exec_enforce` (gate 4B: tools/list=12 con flag, applied read-after-write, rangos fail-closed). Caveat: la EJECUCIÓN de `exec_enforce` es limitación de engine (ver Fuera de alcance) |
| E2 | Seguridad endurecida | **handshake de versión bridge+juego** validado fail-closed (`ver=` en `/poll`; sin snapshot ERPCs — el transporte T-A no usa RPCs); `exec_enforce` OFF-default + allowlist exacta + audit log (breakglass auditado) | ✓ **in-game 2026-06-10 (gate 4B)** — handshake `version_state` 4 casos (ok / bridge-version mala / game-version mala / legacy_blocked) fail-closed; key/whitelist/bind ✓ (A4); `exec_enforce` gating exacto + audit JSONL + OFF-default ✓ (la ejecución del script es limitación de engine) |
| E3 | Packaging / install | instala y arranca con un comando documentado (host-path test, no rutas de sandbox) | ✓ **in-game 2026-06-10 (gate 4A)** — `install-mcp.ps1` end-to-end en venv limpio (Pillow added to requirements) + registro `claude mcp add` real |
| E4 | Concurrencia | lock de instancia (bind exclusivo del puerto loopback) + mutex global de tool-calls (el SDK MCP no serializa): dos tool-calls no corrompen estado/cámara | ✓ **in-game 2026-06-10 (gate 4A)** — lock exclusivo verificado con 2ª instancia real (`allow_reuse_address` left False on Windows) + 2 `camera_set` paralelas serializadas sin corrupción |
| E5 | Superficie autocontenida, interpretable y auditable | El Knowledge Pack se prepara desde MCP usando solo el pack instalado y rutas selladas, valida un índice no vacío antes de reemplazar y conserva el anterior ante fallo. El esquema efectivo se obtiene post-registro/aliases/perfiles, materializa validadores públicos y produce un fingerprint canónico; una sesión con registro obsoleto indica `reopen_mcp_client` sin reiniciar el daemon. Instrucciones y descripciones distinguen classname Enforce de texto visible, transporte `ok` de efecto observado y explican el contrato C4; las resoluciones de inbox conservan JSONL legacy y añaden edad derivada más referencia durable acotada. Mutantes independientes de tool/parámetro/modo cambian el veredicto; snapshots, contadores o expected derivados del mismo input no acreditan PASS. | ❓ |
| E6 | Integridad de artefactos auxiliares usados por el harness | Un gate de versión compara fuentes independientes del mod y un build se valida en staging antes de publicar: un destino preexistente, un marcador fatal aun con exit 0 o una divergencia source→artefacto fallan. El publish es recuperable; un rebuild determinista puede conservar SHA sólo si el artefacto candidato nació y se validó en staging. Fixtures coherente/drift y success/fatal/stale/publish-failed prueban el consumidor real, no el output contra sí mismo. | retirada (D-95): los artefactos del harness no son producto |
| E7 | PBO firmado en el Workshop | Cada release publica en el item DayZ-MCP el PBO firmado, su `.bisign`, `Keys\DayZ_MCP.bikey`, `mod.cpp` y `VERSION.json`, y el PBO del item y el del zip tienen el sha256 de `VERSION.json`. Con `verifySignatures = 2`, el servidor admite al cliente suscrito si tiene nuestra `.bikey` en `keys`, y sin ella lo echa con kick 120. `make_release.py` rechaza un PBO sin firma o firmado con otra clave, y la clave privada no está en git ni en la release. | ❓ fase 1 de `plans/2026-11-11-distribucion.md` |
| E8 | Mitad Python instalable por un agente | En un perfil de Windows sin Python ni `uv`, con Steam, DayZ, el item suscrito, y Claude Code y Codex, un agente sigue `llms-install.md` con seis órdenes como mucho: `dayz-mcp setup --json` sale con 0 y, con el juego arrancado, `bridge_status` da `ready.ready` en `true`. `doctor --json` nombra un PBO de otra release con la orden que lo arregla. Desde el clon todo sigue como hoy. | ❓ fase 2 de `plans/2026-11-11-distribucion.md` |

### F — Broker / multi-sesión (refactor 2026-06-23)

> **Intent**: que VARIAS sesiones Cowork tengan las tools `dayz-mcp` cargadas y operativas a la
> vez sobre UN único juego, sin que la 2ª sesión se quede sin tools por el lock exclusivo del
> puerto. Un daemon standalone es el único dueño de `:8765` y de la conversación con el juego; las
> sesiones corren en modo cliente y proxyan por HTTP. Reencuadra E4: el lock de instancia pasa a
> ser del DAEMON. Python-only: el juego sigue sondeando un único `:8765`, Enforce/PBO intactos.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| F1 | N sesiones con tools cargadas+respondiendo contra un juego | offline: ≥2 clientes HTTP contra un daemon reciben resultado (`test_client_mode.test_two_clients_one_daemon_both_get_results`) + E2E binario real 2 clientes concurrentes (`_broker/e2e_daemon.py` P3); in-game: usuario | ✓ in-game (validation-matrix: H8 cuatro agentes y MULTI_AGENT_CERTIFIED) + gate real H9 de 2 Claude + 2 Codex contra el daemon vivo (2026-09-30) |
| F2 | Lifecycle del daemon: auto-spawn lazy detached, sobrevive al spawner, idle self-shutdown sin juego ni clientes | E2E binario real: bind+`/status` (P1), idle libera puerto exit 0 (P4), sobrevive a la salida del spawner detached (P5) | [verify] offline ✓ (`_broker/e2e_result.json`); la cláusula de supervivencia bajo el Job-Object de Cowork se retira (D-95) |
| F3 | Fail-closed preservado en el split | key/whitelist/version-gate/exec-chokepoint enforced daemon-side (`test_daemon`: `/status` 401 sin key, `/enqueue` 409 `version_blocked`; suites exec/x5 intactas) | ✓ offline |
| F4 | Concurrencia: comandos serializados; conduce una a la vez | el lock `ServerState._lock` serializa cada comando en el daemon; cruce cámara/captura entre sesiones = limitación documentada (Fuera de alcance), sin lease en v1 | ✓ offline |
| F5 | Reclaim no mata un daemon sano; recupera el puerto de un holder no-responsivo | `test_daemon`: `try_reclaim_unresponsive_listener` aborta si `/status` responde sano, reclama solo un dayz_mcp no-responsivo; C1 (embedded orphan) sigue cubierto por `test_port_reclaim` | ✓ offline |

### G — Drivability real & diagnóstico de acceso (fase 5)

> **Intent**: cerrar el bucle de test de coches **conducibles** vía MCP — el agente itera un coche
> (rip → conducible) sin humano en el juego: que se MUEVA (no probe inerte), que se diagnostique por
> qué "Get in" no aparece, con verbos granulares en el peer **owner**. Recoge la conducción que B3
> difirió (B3 probó que server-side no mueve PHYSICS). La orquestación de la escalera vive en la skill
> `dayz-mcp-verify`, NO en el MCP.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| G0 | (Spike S0, de-risk) conducir desde el peer **owner** mueve un coche PHYSICS | `pos_real` de `vehicle_telemetry` se desplaza >1,0 m tras 2 s con throttle=1.0 (CivilianSedan) **+ reporta `IsOwner()`/`GetOwnerIdentity()`/net id** (evidencia directa de ownership, no solo conductual). STOP si no se desplaza. `pos_delta` ya no se escribe y se poda de los resultados | ✓ in-game (validation-matrix: sitio canónico NWAF certificado; MULTI_AGENT_CERTIFIED, conducción de 163 m) |
| G1 | Verbos de control en el peer **cliente**: `engine_set`, `vehicle_control` (throttle/steer/brake/handbrake **sostenido + bounded/deadman**, `release=True` lo suelta), `vehicle_telemetry`. **No existe ni se exige un verbo público `gear_shift`.** | gate A: acelera/gira/frena y se observa progresión automática de marcha bajo throttle; el held-state se reaplica cada tick; `vehicle_control(release=True)` **y** un TTL/deadman auto-sueltan; fail-closed por **rango Y NaN/Inf**. La marcha se observa en telemetría, no se ordena mediante una tool inexistente. | ✓ in-game (2026-10-01, `CivilianSedan`): acelera hasta 2ª, gira, frena de 6,3 a 0,04 m/s en 1,5 s y el TTL suelta el acelerador (`throttle_applied=0`, `control_active=false`). El rango lo fija `test_validate_command_args_table`; NaN e Inf los rechaza la tool con `math.isfinite`, sin test propio |
| G2 | `query_get_in_condition` (server) reporta el primer gate que bloquea el radial | gate B: coche OK→`available`; fixture con `component` válido + asiento mapeado pero `CrewCanGetThrough=false`→`first_block`; componentNN ausente→`first_block`. **`component` OBLIGATORIO para un veredicto PASS** (sin él, diagnóstico parcial, nunca PASS) | ✓ in-game (2026-10-01, `CivilianSedan`): un componente sin asiento da `componentNN`; el componente del conductor con la puerta cerrada da `crew_can_get_through`; con la puerta abierta y el jugador a su alcance da `available` |
| G3 | `vehicle_trace` owner-client entrega un stream atómico pull, append-only y lease-gated del mismo coche/reloj: 20–60 Hz, ≤8192 muestras, chunks ≤64, control solicitado+aplicado, pose/velocidad/dirección, 4 ruedas, engine/marcha, `IsOwner()`/net id y `OnContact` raw no-wheel; release/expiry/shutdown limpia trace+control; artefacto host determinista con hashes calculados; `mode=dump` persiste el buffer en `$profile:dayz_mcp_trace_<trace_id>.jsonl` (JSONL; autodump en `stop`; el wire no pagina las N muestras); no sustituye el curso live ni el artefacto G3 | fixtures adversariales RED→GREEN + suite host; source-contract y bridge v6; PACKONLY; control live `CivilianSedan` ≥2 s y ≥19,5 Hz efectivos (umbral fijado en D-95; se midieron 19,97 Hz) con owner/net id estable, readback ≤0,001 y al menos un contacto corporal observado en owner client; bundle repetido byte-idéntico; ausencia de callback/overflow/gap/cleanup/lifecycle limpio = RED | ✓ in-game (2026-10-01): 20,01 Hz efectivos durante 15 s de control live, un contacto de carrocería con otro coche y la traza limpia tras `vehicle_control(release=True)`. La parte offline está en `test_vehicle_trace` y `test_vehicle_trace_contract` |
| G4 | `restore_gameplay` devuelve al jugador local simulación, input y HUD tras control de cámara; `vehicle_enter(authority="client")` aplica el mismo restore idempotente antes del get-in | contratos offline de whitelist/args/peer/tool/dispatch y orden del guard; PACKONLY; gate in-game freecam→restore y freecam→get-in sin `not_seated`. No implica desactivar/borrar la cámara activa | ✓ in-game (2026-09-30/10-01: `lookat`, `orient` y `free` → `restore_gameplay` con vista viva; cámara libre → `restore_gameplay` → `vehicle_enter(authority="client")` con `seated=1`) |

Fuera de G (fase 5): simulación de input crudo / radial UI; la orquestación de la escalera (skill).
Aceptación detallada: gates S0/A/B de `plans/2026-06-28-fase5-drivability-autonoma.md`.

### H — Coordinación segura de sesiones de agentes

> **Intent**: que Claude y Codex compartan una sola caja DayZ sin intercalar secuencias
> mutantes, abandonar ownership ni terminar procesos ajenos. Las lecturas puras no esperan el
> lease; mutaciones y lifecycle usan una cola FIFO con recuperación fail-closed y evidencia auditable.

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| H1 | Topología única: todas las sesiones interactivas Claude/Codex usan `--client`; un daemon/listener autoritativo | topología, installer y launchers verificados offline; las configs efectivas de 2 Claude + 2 Codex se ejercitan en H8 | ✓ offline |
| H2 | Identidad y autorización: ticket/lease ligados al cliente; token ajeno, expirado o de otra generación no autoriza | tests HTTP/MCP de suplantación y restart; rechazo antes de `/poll` y sin side effects | ✓ offline |
| H3 | Lecturas puras admitidas sin lease; mutaciones y comandos desconocidos requieren lease activo. Una lectura del owner, incluidas sondas de jugador y entidad, no renueva el TTL; mutaciones y `session_heartbeat` sí. `wait_for(file_matches)` es la excepción de lectura que renueva, por heartbeat en cada poll. Mientras el caller tiene lease activo, cada resultado de tool lleva `lease_ttl_s` advisory (en `_meta` y en texto); si la observación autoritativa falla, `lease_ttl_s` es null y `lease_ttl_status` es `unknown`; si no hay lease del caller, el campo no está. El número incluye el pin de operación y no autoriza. | A mantiene lease, B lee; mutación de B devuelve `lease_required`; comando nuevo cae en mutating-default. Una lectura del owner a t=119 no alarga el vencimiento. | ✓ offline |
| H4 | Cola FIFO estricta salvo ventana de gracia post-TTL de 90 s en la que solo la identidad titular a t=TTL puede acquire/wait-claim si a t=TTL tenía un RUNNING propio (snapshot antes de release_owner); el token sigue inválido a 120 s; extraños solo promocionan con session_ticket(op="wait") vivo después de la gracia; como máximo 1 reacquire preferente consecutivo cuando la cola no está vacía; `acquire` idempotente. El TTL de 120 s no se extiende por lecturas del owner: hace falta `session_heartbeat` o una mutación. Un daemon anterior todavía renueva esas lecturas; el comportamiento nuevo exige este daemon. | A→B→C, ticket duplicado no duplica posición, reloj inyectable 119/120/121 s; release/expiry sin `session_ticket(op="wait")` vivo no conceden leases; gracia 90 s con probe de RUNNING; B no 200 durante la ventana. Lectura de owner a t=119 y mutación en el vencimiento original → `lease_expired` salvo heartbeat explícito. | ✓ offline |
| H5 | Release/expiry cancelan comandos no entregados; si el fin del lease abre ronda de cierre, publican un cierre a cada peer conocido que alcanzan y cuyo censo lo anuncia; la fila de uno alcanzable cuyo censo fresco no lo anuncia se salda sin cierre ni deuda (`close_not_supported`, la exención del bridge 12, que no confirma que el juego quede limpio), y la de cualquier otro al que el cierre no llega queda debida (`lease_end.unconfirmed`); sin ronda, intentan `vehicle_release`; bajo cuarentena retail no mutan; no matan DayZ/daemon y no reviven comandos al reconectar | tests de cleanup owner-scoped + reconnect; con ronda, 0 `vehicle_release` y un cierre al cliente (`test_lease_close_cleanup_is_enqueued_exactly_once`), sin ronda 1 (`test_release_enqueues_internal_vehicle_release_without_wire_owner_metadata`) y sin censo la fila queda debida (`test_f1_absent_census_owes_at_hook`), mientras que un censo fresco sin el cierre la salda sin publicarlo (`test_f1_client_not_supported_server_published`); bajo cuarentena omiten la mutación, dejan debidas todas las filas y auditan `cleanup_degraded=retail_quarantine` (`test_k15_quarantine_at_lease_end_owes_every_row_at_once`); caída del stdio owner concede al siguiente tras TTL; restart invalida leases/tickets previos | ✓ offline |
| H6 | Lifecycle solo opera sobre runs registrados y revalida PID + creation time + executable/command-line fingerprint | mismo mod en dos agentes no confunde ownership; PID reutilizado, foreign, legacy o identidad incompleta quedan intactos; la admisión de un comando de cliente usa esa misma identidad fijada para declarar el cliente muerto | ✓ offline |
| H7 | Auditoría y protocolo durable: JSONL sin secretos, doctor y cierre verificable | reconstruir acquire→wait→grant→use→release/expiry; negativos de key/token; fixture E2E final con `own_lease=none`, `own_ticket=none`, `pending_commands=0`; el `session_status` real se exige en H8 | ✓ offline |
| H8 | Gate combinado real sobre una caja y un juego | 2 Claude + 2 Codex: lecturas paralelas, mutaciones FIFO, release, expiry por caída, adopción/reemplazo seguro y estado final limpio | ✓ in-game — sustitución 4-Codex aprobada |
| H9 | Adquisición en espera request-bound y liveness de cola | `session_acquire_wait` request-bound nunca devuelve `queued`; timeout/cancel no deja ticket/lease oculto; sólo `session_ticket(op="wait")` vivo promueve cabeza; release/expiry no hacen grant ciego; launcher nativo/neutral respecto al consumidor, registrado (path+SHA, sin identidad/token), no autoriza PowerShell ni `.ps1`; gate local `fifo_grants_without_live_wait=0`; gate real 2 Claude+2 Codex abierto hasta proveniencia externa | ✓ offline + gate real 2 Claude + 2 Codex (2026-09-30: `fifo_grants_without_live_wait=0` en 17 grants; cancelación y timeout sin ticket ni lease ocultos) |
| H10 | Acreditación pre-request del daemon y confidencialidad del control | Todo cliente HTTP autenticado acredita sobre el socket loopback ya conectado un owner PID único y estable, executable/argv/cwd canónicos y dos snapshots nativos v2 idénticos **antes de emitir el primer byte HTTP**, incluido `?key` y cualquier body con identidad/lease; listener foreign, rebind, PID reuse/drift o identidad parcial/ambigua fallan cerrados con `http_bytes_sent=0` y `key_disclosed=0`. Gate de routing sobre ClientRuntime, doctor, admin y lifecycle, más fixtures foreign/rebind. H10 no cambia para listener foreign, rebind, PID reuse/drift ni identidad parcial. La excepción H14 no autoriza emitir el primer byte HTTP hacia un destino cuya tupla de autoridad cambió. Sólo omite el fail-closed de `policy.revalidate()` en los verbos enumerados de H14 cuando la autoridad del socket **no** ha cambiado. `key_disclosed` sigue 0: no se emite ni copia una clave nueva. | ✓ offline |
| H11 | Ejecución y parada de tests como tools MCP de primera clase | `dayz_test_run` y `dayz_test_stop(run_id)` aparecen como tools tipadas en client mode; la llamada espera FIFO hasta terminar, comunica progreso `validating → queued(position) → executing → finalizing`, reutiliza la transacción nativa H9 y nunca acepta `dev_root`, source, ejecutable, PID, argv ni lease token. Mission pública acepta aliases o una ruta absoluta que resuelva dentro de `mission_roots` sellados del proyecto; toda ruta externa o no acreditable falla cerrada. Mods públicos se limitan a identificadores relativos de un segmento; defaults internos pueden proceder de la policy sellada. Antes de crear un server/offline nuevo, un fingerprint por roles protege `<mission>/storage_1`: mismatch o storage legacy rota por rename recuperable el árbol y su marker aplicable; al entrar, todo journal incompleto se compensa y reacredita por digest canónico del árbol o bloquea con `storage_recovery_required`; el aviso de reset de mundo/personaje persiste hasta acreditar storage nuevo. `client`/reattach, kill, preflight y build-only nunca rotan. Todo `run_id` de extensión debe estar idle y pertenecer al proyecto seleccionado antes de enqueue; `adopt` cierra la carrera. Run exitoso devuelve `run_id` y queda `RUNNING_IDLE`; stop deriva el proyecto del manifiesto, adquiere lease, adopta y detiene sólo ese run. Resultado compacto y acotado, cancel/fallo sin ticket/lease oculto y cleanup del run nuevo verificados offline; smoke real controlado posterior. Un caller no lanza encima ni detiene un run que no posee. `dayz_test_stop` queda reservado al dueño del run (o al que adoptó la caja por lease); el desalojo de un run ajeno vivo se pide sólo por `dayz_test_run(..., takeover=true)`, que lo detiene y lo declara `evicted_run_id`. `preflight=true` valida sin la caja y puede terminar en éxito con `box_busy` y `occupied_by_run_id` (null si la observación no está): eso no prueba caja libre ni un lanzamiento futuro. `project_mod_override` omite el mod implícito del proyecto y el resultado lleva `project_mod_replaced`. La `attestation` de proyecto es opt-in; sin policy no se afirma, y `passed` no es aceptación de la feature. | parcial, in-game (2026-10-01): una ruta absoluta dentro de `mission_roots` se admite y lanza, y una de fuera o con `..` se rechaza con `mission_not_allowed`; un cambio de modset rota `storage_1` por rename, con marcador y fila de auditoría. Pendiente: el aviso de reset de mundo y personaje queda solo en la auditoría y `dayz_test_run` no lo devuelve (ficha c8c7) |
| H12 | Recuperación de credencial obsoleta en clientes MCP vivos | Ante un 401 de un daemon ya acreditado, bridge y control revalidan la misma policy/keyfile/provenance, releen la credencial mediante el lector endurecido y reintentan exactamente una vez el mismo request bajo el deadline original. Un segundo 401, una fuente no acreditada o un fallo de acreditación fallan cerrados con código estable y sin secretos. El mecanismo es común a todas las tools, seguro bajo concurrencia, no inicia/reemplaza daemons por un fallo de autenticación y no crea, adopta, libera ni altera leases, tickets, runs u ownership. Un cambio de `daemon_generation` conserva la invalidación H2/H5 | ✓ offline + E2E multiproceso aislado |
| H13 | Diagnóstico seguro de lifecycle y runs compartidos | Preflight detecta `Steam ActiveProcess` obsoleto antes de lanzar, devuelve PID registrado/vivos acotados más remedio seguro y readiness no equivale a PID vivo; reattach `mode=client` conserva el run y los errores de la matriz `mode × run_id` nombran la restricción concreta; ocupación y `active_run_exists` informan edad/actividad, y el audit existente explica generation de runs activos o retirados sin preemptar. Gates pos/neg/inconclusos prueban cada cláusula y todo fallo de identidad, path, proceso o fuente falla cerrado. Cuando la caja está ocupada por un run gestionado en `RUNNING` que el caller no posee, el error MCP de `dayz_test_run` es `takeover_required` con `occupied_by_run_id`, no `active_run_exists`. Un `RUNNING_IDLE` sin dueño que no está `abandoned` y que esta sesión no lanzó se rechaza con `run_protected` (estado y, si procede, `retry_after_s`) al adoptar, al hacer `takeover` y en `dayz_test_stop`; `session_acquire_wait` suelta ese grant y responde `box_protected`. `abandoned`, o la sesión que lo lanzó, siguen el `takeover_required` anterior. `active_run_exists` se conserva para el resto de ocupaciones (transitorias, sin `state`, puerto foreign) y para el wire sellado de lifecycle `start_run`. Un comando de cliente cuyo proceso cliente registrado está muerto (PID + creation time fijados en la confirmación del binding) se rechaza al momento en la admisión del daemon con `client_process_gone` (409), en vez de agotar el timeout de encolado; con liveness desconocida sigue el camino anterior. El preflight lee la caja en solo lectura (runs gestionados, procesos DayZ ajenos y `scan_known`/`port_scan_known`); un escaneo desconocido deja `box_busy` null y no convierte la ocupación en éxito ni en fallo de validación. | ✓ offline; en juego solo la parte de FIFO y `takeover_required` (validation-matrix: H8 0ab2 wall-clock) |
| H14 | Lectura H3 y `dayz_test_stop` propio tras fallo de `policy.revalidate()` | Un cliente en `client_policy_untrusted_open_new_session` conserva dos verbos lícitos. **(a)** `server_reload`: camino primario de reacreditación; el supervisor lo intercepta en `tools/call` y no pasa por `ControlClient.revalidate`. **(b)** Excepción enumerada: las tools de lectura de H3 y `dayz_test_stop` de un run que `_caller_owns_run` acepta (`item.owner_session` ∈ `{caller_session, caller_session[:12]}`) no se rechazan por el fallo de `policy.revalidate()` ni en `ControlClient._request_once` ni en `daemon_credential._revalidate_authority`. `_assert_authority_unchanged` sigue fail-closed: policy que ya no es `AccreditedDaemonPolicy`, rebind, PID reuse o tupla de autoridad distinta → `client_policy_untrusted_open_new_session` con `http_bytes_sent=0`. La petición eximida viaja con la credencial ya emitida hacia el daemon actual. `owner_session` identifica al **cliente MCP**, no a la sesión Claude (`9195` punto 4). El stop sigue siendo forced kill de **ese** único run (H11). `session_acquire_wait` **no** está eximido. Taskkill manual sigue prohibido. Todo otro verbo del daemon sigue fail-closed con `http_bytes_sent=0`. | ✓ offline |
| H15 | Runs idle: estado de uso por actividad, protección y el vigilante | (1) Señal y reloj, sin cambiar quién adopta. `input_activity.py` muestra cada `SAMPLE_INTERVAL_S` (0,25 s) el tick de `GetLastInputInfo` y el proceso de la ventana en primer plano. La entrada cuenta para un run si el tick avanzó y una ventana de un proceso registrado del run estaba delante en esa muestra o en la anterior; el foco que pasa de un run a otro cuenta para los dos. La entrada en otra ventana no cuenta (D-81). Una identidad completa que no cuadra, o un proceso que ya no existe, no cuenta, así que un PID reutilizado no se acredita como entrada del run. Una identidad que el guard no puede leer es una duda: esa entrada se guarda aparte y el run se lee `unknown` (`identity_unverified`) mientras no pasen `RUN_IDLE_CUT_S` (600 s). Si la API falla, o pasan más de `INPUT_SIGNAL_STALE_S` (2 s) sin una muestra buena, un run cuyo cliente puede estar vivo se lee `unknown` (`input_signal_unavailable`) y el reloj vuelve a contar desde que la señal se recupera. Una excursión completa de foco más corta que un intervalo, con otra ventana delante en las dos muestras, no se cuenta y queda como residuo declarado. Un reinicio del daemon pone el reloj a cero y pierde `launched_by` (`runs.json` no guarda estos relojes). `server_reload` conserva el id de sesión de quien lanzó; reabrir el cliente no. `_use_projection` publica, por este orden, `closing`, `agent`, `unknown`, `human`, `idle` y, pasado el corte, `idle_waiting` (con motivo) o `abandoned`, junto con `idle_s`, `human_input_age_s` y `launched_by`. `STARTING`, `STOPPING` y `UNRECONCILED` no se clasifican. (2) Protecciones en `ProcessLifecycle.adopt_run` (`_adoption_protection`, revalidación bajo `_operation_lock`). Solo entra `RUNNING_IDLE`. Quien lanzó, por id de sesión completo, puede adoptar, hacer `takeover` o parar en cualquier `RUNNING_IDLE` sin dueño. Sobre un `RUNNING_IDLE`, otra sesión solo puede cuando `use_state` es `abandoned`; si no, el daemon responde `run_protected` con el estado y, en `idle` y `human`, `retry_after_s`. Un `UNRECONCILED` sin dueño no tiene `use_state` y conserva la adopción de recuperación: otra sesión puede adoptarlo. `takeover=true` no desaloja un run protegido. `session_acquire_wait` suelta ese grant y responde `box_protected`. El lado MCP elige el mensaje; el derecho del lanzador lo decide el daemon con la identidad completa, no con el prefijo público. (3) Vigilante en `idle_warden.py`, encendido salvo con `{"enabled": false}`. Cada ciclo relee `%LOCALAPPDATA%\DayZ_MCP\idle-warden.json`: ausente o el objeto `{"enabled": true}` lo enciende; `{"enabled": false}`, ilegible o cualquier otra forma lo deja apagado y no toma lease, no adopta, no encola un comando de puente y no cambia `use_state`. Apagarlo antes del `WM_CLOSE` suelta lo que tenga y no cierra nada. Después del `WM_CLOSE` ya enviado, apagarlo no deshace ese cierre e impide el stop de respaldo. Encendido, el candidato es un único run activo, `RUNNING_IDLE` y `abandoned`, con escaneo de diag y de puertos conocido y sin cuarentena retail. Pasa a ser candidato al cumplir el corte de 600 s. El aviso espera a que el vigilante tenga el lease, así que una cola por delante lo retrasa. Con el cliente vivo el run tiene que ser de esta generación y el aviso (`query_all_players` y `notify_players` a cada `uid`, `show_time` `WARNING_SHOW_S` (60), texto fijo) tiene que confirmarse (`ok` verdadero o el entero 1, sin error); la cuenta atrás `COUNTDOWN_S` (60 s) corre desde ese último envío confirmado y el cierre no es antes de ese plazo. Sin esa evidencia el run queda `idle_waiting` y el reintento no es antes de `WARNING_RETRY_S` (300 s). Un `ok` acredita el envío a ese `uid`. Con el cliente confirmado muerto (`client_gone`), también si el servidor es de una generación anterior, no hay aviso. Muerto lo confirma el guard de identidad: un registro de cliente que el guard lee ausente (`gone`) cuenta como muerto aunque el censo de diag aún liste su PID; un PID reutilizado (identidad completa que no cuadra) o una identidad que el guard no puede leer no. Pero si al adoptar todos los registros de cliente ya no existen por PID y hora de creación (también con `client_gone`, o aunque el escaneo de diag aún liste el PID), el servidor sí se avisa, porque puede tener otros jugadores; esos procesos no cuentan como cambio y el cierre los salta, y entre avisos fallidos se espera igual `WARNING_RETRY_S` (df05). Tras `WARNING_FAILURES_BEFORE_SILENT_CLOSE` (3) avisos seguidos en el mismo run que no alcanzaron al servidor (sin binding, no despachable, `query_all_players` sin respuesta o con error), sin entrada ni petición de quien lanzó desde el primero, la cuenta atrás corre sin aviso y con sus comprobaciones de entrada, y antes del cierre y antes del stop de respaldo se vuelve a preguntar: si el servidor nombra un jugador, no cierra ni para. Un aviso confirmado o una respuesta que nombra un jugador reinician la racha. Cada aviso fallido queda en el audit como `warning_failed` con su detalle y su cuenta. El cierre es `WM_CLOSE` (`close_run`) tras repetir escaneo, identidad, generación y lease. Después espera como máximo `EXIT_WAIT_S` (45 s) a que cada rol lanzado salga de la foto del process guard y hace el reap; `run_not_reapable` seguido de una lectura conocida y vacía es un reap más, todavía dentro de ese plazo, y no empieza un reap cuando el plazo se ha gastado (a22b, #145). Un pid que el process guard da por ausente (`process_not_found`) no mantiene el reap aunque el censo de diag aún lo liste: ese censo es por nombre y puede listar un proceso que ya salió, o un pid reutilizado. Si un rol sigue vivo, el stop de respaldo solo ocurre tras una segunda revalidación (escaneo, cuarentena retail, generación, identidad completa de cada superviviente y lease). Si pasa, el stop es el del lifecycle guard por identidad (`stop_run`). Si no pasa, el audit anota `failed` y no hay stop. `run_once()` puede devolver `release_pending` hasta que el lease se suelta (el token sigue retenido), o `release_cleanup_pending` o `release_lost`. El audit lleva `idle_timeout` y el resultado `orderly`, `fallback_stop` o `failed`. Antes del `WM_CLOSE` abortan la entrada del run, una petición de quien lanzó, un cambio de proceso, un escaneo desconocido o la cuarentena retail. No cierra un run con dueño agente, un humano jugando, un escaneo desconocido o cuarentena retail. (4) Pase en juego. (A) Con el vigilante apagado: a pantalla completa, teclado y ratón llevan `human_input_age_s` a cero y otra ventana delante no cuenta; otra sesión recibe `run_protected` al adoptar, en `takeover` y en `dayz_test_stop`. (B) Solo si A pasa y la cola del lease está vacía: el aviso se ve a las 10:00 y el cierre llega a las 11:00 con `idle_timeout` `orderly`. Eso es lo que midió la vuelta 1 del pase B, no un plazo garantizado. Mover el ratón durante el aviso deja la partida en marcha. Tests offline: `test_input_activity.py`, `test_adoption_protection.py`, `test_idle_warden.py`. | [verify] offline ✓; pase A en verde; pase B vuelta 1 en verde (aviso visto, cierre `idle_timeout` `orderly`); falta el rescate moviendo el ratón durante el aviso; el vigilante viene encendido salvo con `{"enabled": false}` |
| H16 | Instancias independientes en un mismo host: cada token tiene estado, registro y puerto propios; la admisión de la caja física es una; un almacén legacy se adopta solo en quiescencia; un conflicto de selector se rechaza antes de cualquier efecto | Dos árboles de tools con tokens distintos arrancan con raíces `%LOCALAPPDATA%\DayZ_MCP_<token>` distintas, nombres `dayz-mcp-<token>` distintos y puertos distintos, y comparten la admisión de la caja DayZ, los build locks y el journal de host-config. El token `default` se rechaza. Un almacén legacy del mismo state root solo migra si no hay listener en su puerto ni escritor del mismo root (ni escritor sin contrato de selección); el recibo `runs-backup-receipt.json` asentado sigue bloqueando a un escritor vivo del mismo root. `DAYZ_MCP_INSTANCE`, `DAYZ_MCP_PORT` o `DAYZ_MCP_GAME_PATH` no seleccionan la instancia: si están presentes tienen que coincidir con el flag, y un desacuerdo, un flag duplicado o un flag pegado fallan con código estable y sin escribir sidecar, venv ni registro. Una raíz compartida relativa no es ese rechazo: el instalador no la comprueba y puede crear el venv; `relative_shared_root` sale cuando algo llama a `shared_root()`. Un segundo daemon del mismo root registra `DAEMON: state root already has a writer` y sale 75; la activación coordinada eleva `state_root_writer_busy` antes de activar stores, y el escaneo de migración usa `dayz_mcp_process_present` | ✓ offline |

**Excepción de ejecución aprobada 2026-07-16:** mientras no haya créditos Claude, el usuario
autoriza sustituir el reparto 2+2 de H8 por **4 sesiones Codex fresh**. Para acreditar el gate
funcional deben conservar cuatro `session_id` y PID distintos, una misma `daemon_generation`,
la secuencia completa y el cierre limpio. La evidencia se etiqueta `4-Codex`; esta excepción no
convierte en verificación in-game la mitad Claude de H1.

Estado de cierre 2026-07-16: H8 funcional pasó en una ejecución real de 4 sesiones Codex fresh,
con una generación compartida, FIFO/TTL/lifecycle completos y cierre limpio. El doctor final quedó
sin findings y no quedaron procesos DayZ ni UDP 2302. Evidencia:
`reviews/2026-07-16-h8-real-4-codex.json` (SHA256
`E49A4A224EE782C99C86C5D71F8DEE8EB502213B94683D619AF3BF2F26CD873A`). La configuración
efectiva mixta 2 Claude + 2 Codex de H1 sigue sin verificación in-game.

Aceptación detallada: `plans/2026-07-14-agent-session-coordination-design.md` §13.

## Fuera de alcance (explícito)

- **Teclas SO / OCR / inyección de input raw**: el control es engine-native; el único elemento
  externo es el window-grab **pasivo** (lee píxeles, no inyecta input).
- **Build headless-only para la fase visual**: la captura exige un cliente con renderer; una
  build server-only no rinde imagen (sí datos).
- **Multi-instancia concurrente** en fases 0-3 (histórico): era "un DayZDiag = un dueño"; el
  broker (grupo F, 2026-06-23) lo convierte en feature soportada — muchas sesiones, un juego,
  comandos serializados por el daemon. Sigue siendo un único JUEGO (no multi-instancia de DayZ).
- **`exec_enforce` como tool universal**: es breakglass auditado con allowlist, no la vía normal.
- **Exposición a red / multi-usuario**: solo `127.0.0.1`, local single-user. Nada de `0.0.0.0`.
- **Arreglar `MakeScreenshot`**: sin `-autotest` el engine no escribe nada (T165276); no es nuestro trabajo — se
  rodea con window-grab. Con `-autotest` sí escribe (probe 2026-11-03, `dayz-mcp-architecture.md` §11); usarlo es una decisión aparte.
- **Ejecución funcional de `exec_enforce` en el server headless** (2026-06-10):
  `ExecuteEnforceScript` es proto "Developer only" (`game.c:776`) y devuelve `false` en el
  server diag `NO_GUI` incluso con el wrapper vanilla EXACTO del script-console — limitación de
  engine análoga a `MakeScreenshot` sin `-autotest`. Lo que la tool SÍ garantiza y está verificado in-game es la
  **salvaguarda de seguridad** del breakglass (gating allowlist-exacto + audit JSONL + OFF-default);
  el efecto del script en el server headless es best-effort, no contractual. No es nuestro trabajo
  hacer funcionar una API Developer-only en contexto headless.
- **Distribución por el Workshop y para agentes (E7 y E8, 2026-11-25)**: repartir el lanzador nativo compilado de `dayz_test_run` dentro del wheel (sigue saliendo del clon); el modo instalado en Linux y macOS; PyPI, MSI y `.mcpb`; y suscribirse al item o arrancar el juego sin la persona. En Windows, una instalación hecha con el wheel y `dayz-mcp setup` ya puede arrancar y controlar DayZ con `dayz_test_run` sin compilar nada: sin `approved-launchers.json` junto al paquete, `setup` crea la policy y el proyecto inicial `MyFirstMod` e instala el lanzador Python; donde existe el registro, el lanzador compilado y aprobado sigue mandando.

## Referencia de paridad (anatomía del "MCP que controla un juego")

> Aquí el referente no es un vanilla DayZ sino el **prior-art de MCP servers de control de
> juego/3D**. De ahí sale la anatomía de "qué trae de serie un MCP server de este tipo".

- **Referencia**: MCP servers existentes — Blender MCP, Unreal MCP, Unity/Godot MCP (patrones:
  `get_property`/`set_property` genéricos, `status()` antes de mutar, errores de negocio vía
  `isError` y no excepción de protocolo, límite `ImageContent` <1 MB, transporte stdio JSON-RPC).
- **Anatomía extraída**: tool surface tipada por dominio · readiness/job-id para ops asíncronas ·
  status-before-mutate · imagen como `ImageContent` base64 <1MB · seguridad por bind local.
  ⚠️ **Verificación**: este prior-art viene de W2 (subagentes) + web, **NO re-verificado por
  Claude** (pre-output-discipline Pattern 2). Confirmar contra los repos reales antes de tratar
  un patrón como obligatorio.
- **Residuo genuinamente nuevo** (no hay referente DayZ): transporte async **dentro del tick**
  DayZ sin bloquear 60Hz, server-authoritative vía `MissionServer`, captura por **window-grab**
  (porque `MakeScreenshot` no escribe sin `-autotest`). Marcado `[verify in-game]`; es lo que el POC de-risca.
- **Estado de extracción**: patrones recogidos en `dayz-mcp-architecture.md`; APIs DayZ
  re-verificadas por Claude (`dayz-harness-apis.md` + spot-checks de esta sesión).

## Changelog de alcance

- **2026-11-25 (E7 y E8 — distribución por el Workshop y para agentes; grill de plan, confirmado con usuario):** El gate del grill de `plans/2026-11-11-distribucion.md` vio que sus fases 1 y 2 no trazaban a ningún criterio: E3 cubre la instalación desde el clon con `install-mcp.ps1` y está cumplido desde el 2026-06-10. Se añaden **E7** (el PBO firmado en el item del Workshop, con su `.bisign`, la `.bikey`, `mod.cpp` y `VERSION.json`, y `make_release.py` rechaza un PBO sin firma o firmado con otra clave) y **E8** (la mitad Python, que un agente instala desde la release siguiendo `llms-install.md` en seis órdenes como mucho, sin Python ni `uv` de antemano), con su `Intent` y lo que queda fuera de alcance. Cláusula de desafío: E8 pide hoy Claude Code y Codex a la vez, y eso choca con su `Intent`; aceptar un solo cliente MCP va en la fase 3 del plan, con su propio grill de producto, porque toca H1 y H10. No reescribe E3, H1 ni H10.

- **2026-11-12 (0dac — reloj de trabajo del lease y vigilante encendido por omisión):** En `session_coordination.py` (`LEASE_WORK_IDLE_S = 1800.0`), con un run `RUNNING` suyo enlazado al puente (`daemon.py` `idle_hold_probe`), sin entrada humana ni dudosa en los últimos 1800 s (`human_input_at`, `uncertain_input_at`) y con la señal de entrada buena, sin huecos, durante esos 1800 s (`input_signal_good_since`), `session_heartbeat` deja de alargar `expires_at` tras 1800 s sin una mutación ni una lectura con su lease (`authorize` mueve `last_work_at`), audita `decision="work_idle"` y devuelve `renewal_refused: "work_idle"` con `work_idle_s`; `wait_for(file_matches)` renueva por latido y tampoco cuenta, y el lease caduca por su vía habitual. En `idle_warden.py`, `read_idle_warden_enabled` pasa a encender el vigilante cuando `%LOCALAPPDATA%\DayZ_MCP\idle-warden.json` falta o vale `{"enabled": true}`, y lo deja apagado con `{"enabled": false}`, error de lectura, JSON inválido o cualquier otra forma (H15 punto 3, invariante 5). No reescribe las notas del 2026-09-29.

- **2026-09-29 (250f PRs 1-3 y a22b — estado de uso, protección y vigilante):** El PR 1 (#125, `067b6f4`) publica `use_state` desde la actividad observada (`input_activity.py`, corte `RUN_IDLE_CUT_S` de 600 s) sin cambiar quién puede adoptar. El PR 2 (#135, `5631b5f`) es la protección de `adopt_run` anotada en la línea siguiente. El PR 3 (#139, `28f76cd`) añade el vigilante apagado (`idle_warden.py`): solo `{"enabled": true}` en `%LOCALAPPDATA%\DayZ_MCP\idle-warden.json` lo enciende; cierra un único run `abandoned`, con aviso confirmado si el cliente vive, `WM_CLOSE` primero y, solo si la segunda revalidación pasa, el stop del lifecycle guard por identidad (`failed` y sin stop si no pasa). a22b (#145, `41f9dd0`) reintenta el reap dentro de `EXIT_WAIT_S` (45 s) cuando `run_not_reapable` va seguido de una lectura conocida y vacía, y no abre un reap fuera de ese plazo. H15 deja el pase en juego a medias: A en verde, B vuelta 1 en verde (`idle_timeout` `orderly`, aviso visto), rescate pendiente, vigilante apagado. La excepción de la invariante 5 nombra D-81 y D-82. No reescribe H13 ni la nota del PR 2.

- **2026-09-29 (250f PR 2 — protección de `adopt_run`):** Mientras un `RUNNING_IDLE` no está `abandoned`, solo la sesión que lo lanzó (id de sesión completo) puede adoptarlo, pararlo o tomarlo. El chequeo vive en `ProcessLifecycle.adopt_run`. El lado MCP traduce `run_protected` a mensajes (`box_protected` suelta el grant de `session_acquire_wait`). `UNRECONCILED` no entra en la protección. `active_run_exists` del wire sellado de `start_run` no cambia. No reescribe la nota histórica de H13 del 2026-09-13.

- **2026-09-14 (H14(b) — stop propio `RUNNING_IDLE` ownerless):** Live D4: H3 sobrevivió `client_policy_untrusted_open_new_session`; `dayz_test_stop` del run idle del caller fail-closed porque `_h14_owned_stop` exigía `_caller_owns_run` y `RunRecord` borra `owner_session_id` en `RUNNING_IDLE`. La exención del kill-path H14(b) cubre esa fila ownerless stoppable (H11 adopt-then-kill). Un `owner_session` ajeno y F0 siguen fail-closed. No reescribe el párrafo grill de H14/H10. No reabre PARO `3fc1`/`1025`. `050e` sigue aparcada a verificación viva.

- **2026-09-13 (W5 occupancy — H11/H13):** Grill W5 `[EXACT-W5-3]` / `[EXACT-W5-4]`. Enmienda **H11**: un caller no lanza encima ni detiene un run que no posee; `dayz_test_stop` queda reservado al dueño del run (o al que adoptó la caja por lease); el desalojo de un run ajeno vivo se pide sólo por `dayz_test_run(..., takeover=true)`, que lo detiene y lo declara `evicted_run_id`. Enmienda **H13**: ocupación de un run gestionado `RUNNING`/`RUNNING_IDLE` que el caller no posee → error MCP `takeover_required` con `occupied_by_run_id`, no `active_run_exists`; `active_run_exists` se conserva para el resto de ocupaciones y el wire sellado de lifecycle `start_run`. No reescribe H10/H14. No reabre PARO `3fc1`/`1025`.

- **2026-09-12 (G3 — `546d` dump):** `vehicle_trace` añade `mode=dump`: JSONL canónico `$profile:dayz_mcp_trace_<trace_id>.jsonl`, autodump en `stop`, wire sin las N muestras. Group G sigue ❓. Plan: `docs/plan-546d.md`.

- **2026-09-12 (H14 — lectura H3 y stop propio bajo `policy.revalidate()` fallido):** Grill W4 Decisión 4 (`050e`). Nuevo criterio **H14** y enmienda a **H10**: un cliente `client_policy_untrusted_open_new_session` conserva `server_reload` y, como red de seguridad, las lecturas H3 más `dayz_test_stop` de un run que `_caller_owns_run` acepta. El fail-closed de `policy.revalidate()` se omite en `ControlClient._request_once` y `daemon_credential._revalidate_authority` para esos verbos; `_assert_authority_unchanged` sigue fail-closed (`http_bytes_sent=0`). `session_acquire_wait` no está eximido. `owner_session` es el cliente MCP, no la sesión Claude (`9195` punto 4). `050e` se aparca a esta cita; no se marca resuelta hasta verificación viva. No reabre PARO `3fc1`/`1025`.

- **2026-08-31 (protocolo de revisión vigente; última decisión explícita del usuario):** las
  revisiones de plan aún no iniciadas y la revisión posterior a la implementación usan
  `cursor-grok-4.6-medium` mediante `cursor-agent`. Cada feedback conserva un único gate formal
  de plan y otro de bytes finales, ambos en sesiones Grok/Cursor frescas y separados. Las corridas
  Opus ya iniciadas antes del cambio quedan como descubrimiento histórico y no satisfacen el gate
  vivo. Sonnet permanece retirado; ninguna preauditoría sustituye el gate Grok/Cursor.

- **2026-08-30 (triaje integral del inbox; decisión explícita del usuario; reclasificación R29):** se añaden
  **B4, C3, C4, D3, E5, E6 y H13** como criterios pendientes para cerrar control UI/input,
  observabilidad semántica, esperas headless, crop en client area, superficie autocontenida/auditable,
  integridad de artefactos auxiliares y diagnóstico operativo. Se enmienda H11 para aceptar una misión absoluta únicamente
  cuando resuelve dentro de los `mission_roots` sellados; fuera de ellos sigue siendo
  fail-closed y para aislar `storage_1` por modset antes de lanzamientos nuevos, nunca en reattach.
  C4 y la redistribución C3/E5/H11/H13 formalizan scope ya aprobado; no añaden una feature al inbox.
  Ningún criterio nuevo se declara completado por la aprobación del diseño:
  cada uno requiere sus gates; el protocolo de revisión vigente es el de 2026-08-31.

- **2026-08-07 (Fase 1 + Fase 2 del plan v2 — DOS cambios de contrato observables):**
  el servidor está publicado a la comunidad, así que ambos se declaran aquí.
  1. **`dayz_test_run` / `dayz_test_stop` ya no emiten el literal exacto
     `dayz_test_failed`**: pasan a `dayz_test_failed:<TipoDeExcepción>` (p. ej.
     `dayz_test_failed:NativeLauncherBackendError`). Se emite el TIPO, nunca el
     mensaje, que puede llevar rutas del host. Un consumidor que compare por
     igualdad exacta se rompe; el contrato soportado pasa a ser
     `startswith("dayz_test_failed")`. Motivo: el `except Exception` tapaba la
     causa y hacía indiagnosticable `build:true` (F1.4, precondición de F5.1).
  2. **Los campos de referencia que un verbo no rellena dejan de viajar**: hasta
     ahora `MCPResult` es una clase plana única, así que todo verbo emitía
     `players:[]`, `raycast:{}`, `telemetry:{}`… aunque no los produjera, y el
     consumidor no podía distinguir «cero jugadores» de «este verbo no informa de
     jugadores» (el problema anotado contra GameMaster el 2026-07-29). Ahora esos
     campos se omiten. **Excepción preservada**: `query_all_players` sigue
     devolviendo `players: []` con cero jugadores — es éxito semántico verificado
     in-game el 2026-07-29. Solo se podan contenedores de referencia vacíos;
     los escalares (`deleted:0`, `found:false`, `seated:false`) nunca se tocan,
     porque un falsy no se distingue de un campo sin asignar (F2.2).

  Añadido además el verbo `logs_since(marker)` — lectura incremental de RPT y
  `script_*.log` del perfil del run activo, sin lease (F2.1) — y el aviso
  `daemon_module_stale` en `bridge_status`, que delata que `loopback.py` o
  `server.py` se editaron después de arrancar el daemon y que por tanto lo que
  corre no es lo que hay en disco (F2.3). Sin PBO, sin tocar Enforce.
  Plan: `plans/2026-08-07-mejoras-y-capacidades-plan-v2.md`.

- **2026-08-17 (dos cambios de contrato observables):**
  1. **`entities` entra en la poda de referencias.** El campo se quedó fuera de
     `PRUNABLE_FIELDS` cuando se añadió `entities_query`, así que hasta hoy TODO
     verbo emitía `entities: []`. Ahora se poda como los demás contenedores de
     referencia vacíos. **Sin excepción semántica**, a diferencia de
     `query_all_players`: `entities_query` informa además de `count_total`, que
     es un entero y por tanto nunca se poda, de modo que un resultado vacío
     sigue diciéndolo. La excepción solo aplica cuando el contenedor es la
     ÚNICA salida del verbo, que es el caso de `players` y no el de `entities`.
  2. **`ui_set_text` acepta `TextWidget`.** Antes devolvía `text_not_writable`
     para una etiqueta plana, pese a que `SetText` existe
     (`1_core\proto\enwidgets.c:195`); quedaba fuera por omisión, no por
     política, ya que `ButtonWidget` —igual de no-legible— sí se aceptaba. Es
     un ensanchamiento: ninguna llamada que antes funcionara cambia. Cubre
     también `MultilineTextWidget`, que deriva de `TextWidget`. Caveat que el
     consumidor debe conocer: escribir una etiqueta cambia lo que se DIBUJA, no
     el estado del juego, y `TextWidget` no tiene getter, así que `ui_tree`
     reporta `text_readable: false` para ella. No condiciones un gate sobre un
     texto que escribió este verbo.

- **2026-07-25 (H12 — credencial viva tras rotación/restart):** aprobado e
  implementado un provider único por `ClientRuntime`. Un 401 de un daemon ya
  acreditado permite revalidar la autoridad original, releer el mismo keyfile y
  repetir una sola vez el mismo request bajo el deadline original. Segundo 401,
  source drift e identidad no acreditada fallan cerrados sin `spawn` ni cambios
  de lease/ticket/run. Telemetría RAM-only sanitizada y doctor distinguen
  recovery de desincronización. Gate: 290 focales verdes (1 skip), shake
  concurrente 25/25 y E2E A→B 3/3 con el mismo proceso MCP stdio. Discover:
  1224 tests, con los mismos 14 failures + 29 errors + 4 skips históricos y
  cero rojo H12.
  Plan/review: `plans/2026-07-25-stale-client-credential-recovery.md` y
  `reviews/2026-07-25-stale-client-credential-implementation.md`.

- **2026-07-25 (G3 — `vehicle_trace` atómico owner-client)**: por autorización explícita del
  usuario se añade el criterio G3 para cerrar la instrumentación que H1–H6 de Mercedes necesita
  antes de tuning. Diseño pull por chunks con command ids independientes, `IsOwner()` como
  requisito (`IsAuthorityOwner()` solo diagnóstico), DTO preinstanciados fuera de hooks,
  `OnContact` copiado a primitivas y cleanup lease-aware. No toca Mercedes ni inicia S2.
  Spec/plan: `plans/2026-07-25-vehicle-trace-feature-spec.md` y
  `plans/2026-07-25-vehicle-trace-atomic-instrumentation.md`.
- **2026-07-22 (H11 — lifecycle de test first-class MCP)**: el usuario aprueba dos tools tipadas,
  `dayz_test_run` y `dayz_test_stop(run_id)`, síncronas/request-bound y montadas sobre H9. No se
  añade daemon de jobs, subprocess CLI, rutas libres ni un segundo protocolo de cola. El lease
  sigue siendo privado del harness y nunca forma parte de argv, request pública, logs o resultado.
- **2026-07-22 (D-18 — acreditación pre-request del daemon)**: nuevo criterio **H10**.
  Todo cliente HTTP autenticado debe acreditar la identidad OS exacta del owner del socket
  conectado antes de emitir key, identidad, lease o cualquier otro byte HTTP. Respuestas
  2xx, schemas plausibles o un PID observado antes de conectar no constituyen proveniencia.
  No cambia payload ni formato persistente; endurece A4/F3/H7 sobre el borde cliente→daemon.
- **2026-07-16 (D-17 — excepción H8 4-Codex)**: por falta de créditos Claude, el usuario aprobó
  cerrar el gate funcional H8 con cuatro sesiones Codex fresh, preservando cuatro identidades/PID,
  una generación, la secuencia completa y el cierre limpio. La evidencia queda etiquetada
  `4-Codex`; H1 no adquiere por ello verificación mixta Claude+Codex.
- **2026-07-15 (D-16 — lifecycle retail fail-closed)**: H3/H5/H6/H8 se concretan sin cambiar su
  intención. Lifecycle gestionado inicial solo para la ruta canónica de DayZDiag; Server sigue
  gated por probe y retail no se inicia desde launchers oficiales. Presencia retail externa o
  snapshot desconocido pone las mutaciones/lifecycle en cuarentena hasta rescan cero; lecturas
  puras y coordinación siguen disponibles. El nombre se usa solo para bloquear, nunca para
  ownership ni terminación. Diseño:
  `plans/2026-07-15-agent-session-coordination-retail-lifecycle-delta.md`.
- **2026-07-14 (Coordinación multiagente — diseño aprobado)**: nuevo grupo **H (H1-H8)**.
  Extiende el broker D-14 con identidad por cliente, lease exclusivo para mutaciones/lifecycle,
  lecturas puras sin lease, FIFO estricta, TTL 120 s, cleanup owner-scoped, manifiesto de procesos,
  auditoría JSONL, doctor y protocolo durable Claude/Codex. No crea un segundo servicio ni promete
  aislamiento de SO frente a un usuario con shell completo. Diseño:
  `plans/2026-07-14-agent-session-coordination-design.md`.
- **2026-06-28 (Fase 5 — grill/R22 del plan, adjudicado con usuario)**: nuevo grupo **G (G0-G2)**
  "drivability real & diagnóstico de acceso" — recoge la conducción que **B3 difirió** (server-side
  no mueve PHYSICS) vía peer **owner/cliente** + verbos granulares (`engine_set`/`vehicle_control`/
  `vehicle_telemetry`/`vehicle_release`) + `query_get_in_condition`. La lista original incluía
  `gear_shift`; ese requisito quedó retirado por la decisión del 2026-08-29 descrita abajo. Orquestación de la
  escalera = skill `dayz-mcp-verify`, no el MCP. **R22 Codex 2026-06-28**: NEEDS-WORK, 3 P1 + 6 P2
  (F5-001..009), los 9 aceptados → plan v2. F5-001 (cerrar el gate DPF antes de S0) adjudicado con
  el usuario (AskUserQuestion): **añadir grupo G** (vs reabrir B3). Plan:
  `plans/2026-06-28-fase5-drivability-autonoma.md`. Review: `reviews/2026-06-28-plan-review-fase5-codex.md`.

- **2026-08-29 (corrección de contrato G1):** se retira `gear_shift` de la
  superficie pública exigida. `docs/TOOLS.md` enumera las tools públicas sin
  ese verbo, mientras el benchmark vivo observó que el sedán vanilla progresa
  de N a 1ª y después a 2ª bajo `vehicle_control`, sin `gear_shift`
  (`plans/2026-08-23-showcase-benchmark.md:81,94,101`). El intent de producto se
  conserva como conducción verificable: G1 exige observar la progresión
  automática en telemetría, no implementar una primitiva que el consumidor no
  necesita.
- **2026-06-23 (Broker / multi-sesión — IMPLEMENTADO, offline-verified)**: refactor Python-only a
  modelo daemon/cliente para que varias sesiones Cowork tengan las tools `dayz-mcp` a la vez sobre
  un único juego. Decisiones (AskUserQuestion, confirmadas con usuario): (a) auto-spawn lazy
  detached por la 1ª sesión + discovery por `/status`; (b) cliente por defecto, `--embedded` como
  fallback (bare = embedded → gates 0-4 intactos); (c) first-come serializado, sin lease,
  limitación "conduce una a la vez" documentada; (d) version-gate / exec-chokepoint / lock E4 /
  orphan-guard viven en el DAEMON, el cliente solo proxya; (e) registración pasa a `--client`.
  Nuevo grupo **F (F1-F5)**; **E4 reencuadrado** (lock de instancia = del daemon); se retira la
  exclusión "multi-instancia 0-3". Código: `dayz_mcp/{core,daemon}.py` (nuevos) + `loopback.py`
  (`/status`, `touch_client`, 409 `version_blocked` guard-validador, `status_provider`),
  `orphan_guard.py` (`probe_status_healthy`, `try_reclaim_unresponsive_listener`), `server.py`
  (`ClientRuntime` + modos), `install-mcp.ps1` (`--client`). Gates: suite **113/113** (era 91;
  +22 broker) + **E2E binario real 5/5** (`_broker/e2e_daemon.py`: bind, round-trip, 2 clientes,
  idle-shutdown, supervivencia-spawner). **Pendiente: gate in-vivo** (2 sesiones Cowork reales con
  tools cargadas a la vez; matar la spawner) — usuario. Plan: `plans/2026-06-23-broker-refactor.md`.
  Review R21 del código: pendiente (el usuario decide R22-del-plan o R21-del-código).
- **2026-06-10 (Fase 4 — IMPLEMENTADA + gates 4A/4B PASS in-game)**: 4A (wrapper MCP stdio, Codex + receptor + gate 4A PASS: smoke 9/9, regresión fase3, ingame 8/8) + 4B (3 handlers Enforce + version-report, Codex source-only + receptor + rebuild + gate 4B PASS 11/11). **Criterios E1/E2/E3/E4 → ✓ in-game**. Bugs de producto cazados por los gates y arreglados: **GATE4A-001** (Pillow ausente de requirements), **GATE4A-002** (`allow_reuse_address` anulaba el lock E4 en Windows → `ExclusiveThreadingHTTPServer`), **GATE4B-001** (`result.get("ok") is False` nunca matcheaba el int 0/1 del bridge → errores de negocio se devolvían como éxito; afectaba TODAS las tools), **GATE4B-002** (allowlist con BOM crasheaba el arranque → `utf-8-sig`). **GATE4B-LIM** (decisión con usuario, AskUserQuestion): `exec_enforce` mantiene gating+audit como salvaguarda verificada; su ejecución funcional en server headless es limitación de engine documentada (Fuera de alcance, tipo MakeScreenshot). Trail: `reviews/2026-06-10-fase4a-gate-ingame.md` + `2026-06-10-fase4b-gate-ingame.md`.
- **2026-06-10 (Fase 4 — grill de plan + R22, adjudicado con usuario)**: 7 adjudicaciones del Grill Modo B (G-1..G-7, `plans/2026-06-10-fase4-mcp.md` §1): wrapper = SDK oficial `mcp`/FastMCP (smoke-verificado `mcp==1.27.2` sobre Python 3.14.3 host); topología 1 proceso 2 caras (loopback embebido como lib; contrato HTTP hacia DayZ intacto, `/set_poll_delay` incluido). **E1 reformulado**: lista canónica = 12 tools (la cuenta "11/6" del architecture §4 era internamente inconsistente) — `vehicle_drive` FUERA (B3 client-auth, diferida a fase client-peer futura), `session_connect/disconnect` FUERA (orquestación host vía `.ps1`/skill), `+bridge_status` (health Python-only). **E2 reformulado**: el "snapshot de ERPCs" se elimina (D-12/T-A dejó el transporte sin RPCs — el riesgo de opcode-drift que lo motivaba ya no existe); en su lugar handshake de versión bridge+juego fail-closed (`version_state` 4-estados); `exec_enforce` entra en F4 OFF-default + allowlist exacta + audit. **E4 precisado**: lock de instancia = bind del puerto + mutex global de tool-calls (verificado que el SDK no serializa). Deuda heredada (scene-freeze, migración `MCPBridge.c`→`MCPJobRunner`) fuera de F4 → backlog. **R22 Codex el mismo día**: approve with minor changes (1 FAIL handshake + 4 WARN + 1 NIT) → R22-F4-001..006 aplicados en plan v2. Plan: `plans/2026-06-10-fase4-mcp.md`. Review: `AI/10_Projects/DayZ_MCP/reviews/2026-06-10-plan-review-fase4-codex.md`.
- **2026-06-09 (Fase 3 — ratificación post-review)**: tras la review adversarial (3 subagentes), el usuario ratificó **SUP-1** (D1 sobre el `Camera` entity, no el indexado — D-11; fila D1 actualizada a la medida vía `GetTransform`), **SUP-2** (transporte T-A poller cliente HTTP, no RPC — D-12) y el diseño (tools `camera_*`/`capture` separadas, `SetOrientation` primario, `MCPJobRunner` base compartida — D-13). Plan v2 + review: `plans/2026-06-09-fase3-visual.md`, `AI/10_Projects/DayZ_MCP/reviews/2026-06-09-adversarial-review-fase3-plan.md`.
- **2026-06-09 (Fase 3 — grill de plan, adjudicado con usuario)**: D1/D2 entran a planificación (research dual fase 0 consolidado, `research/2026-06-09-fase3-visual.md`). **CONFLICT-1 (D2)**: el criterio `<1MB` se reescribe a **presupuesto de tokens ~25k (Claude Code, issue #9152; un screenshot reventó con ~137k)** + downscale agresivo small-by-default; el `<1MB` era de Claude Desktop y no aplica. **CONFLICT-2 (D2)**: `capture_screenshot` es **síncrono con readiness-gate + timeout, sin job-id async** (idiomático en MCP de captura; corrige la anatomía prior-art LL-030 que listaba job-id). Ambos adjudicados vía AskUserQuestion 2026-06-09 (usuario despierto). Derivación host-direct + plan en `plans/2026-06-09-fase3-visual.md`.
- **2026-06-09 (X.5 cierre fase 2)**: R21 del bridge fase-2 procesada → 2 FAIL (P1) corregidos por Codex (X.5 sesión 28), 3 WARN (P2) → backlog (`bug-ledger.md` BUG-010/011/012). **D-10**: el allowlist de `fixture_jsonl.path` es **harden-prefix deny-by-default** (prefijo exacto `$mission:dayz_mcp/` + basename sin `/`, `\` ni `..`), NO igualdad exacta de una ruta — el single-exact rompería los negativos `fixture_not_found`/`parse_error` del harness, que usan rutas distintas bajo el prefijo (ripple R7). Fixture vacío → `parse_error`/`found=false`. Verificado host-direct + re-run in-game `GATE=PASS`/`overall_pass`. C1/C2 siguen ✓.

- **2026-06-08 (fase 2)**: C1/C2 ✓ in-game (run PBO, overall_pass). **Drop de `GetCrosshairObject`** (cliente-only) ratificado — `scene_raycast` usa `from/to` explícitos server-authoritative (cláusula de desafío al architecture §6, confirmada por el spike). Primaria C1 = `RayCastBullet` (normal unitaria; el `dir` de `RaycastRVProxy` no es unitario). Ver decision-log D-09.

- **2026-06-08** (test in-game fase 1, confirmado con usuario) — **B1** y **B2** validados in-game. B2 requirió un fix real: los deadlines del bridge estaban en ticks pero el `OnTick` corre a ~6000-8000 Hz (300 ticks ≈ 50 ms « anim de seat ~2 s) → migrados a **tiempo de pared** (timeslice acumulado). **B3**: probe ejecutado con todos los confounds controlados (fixture_ready=true) → **movimiento client-authoritative confirmado** (motor server-side OK, pero throttle server-side no mueve el coche bajo PHYSICS). Decisión: conducir desde el server **descartado**; la tool de conducción se **difiere a una fase dedicada client-peer**. El Intent "conducir sin input SO" se mantiene como objetivo.
- **2026-06-07** (R22 plan-review fase 1, confirmado con usuario) — **B2** corregido: predicado con `DayZPlayerConstants.VEHICLESEAT_DRIVER` (constante nombrada), NO el literal `==0` (el enum ≠ 0, `dayzplayer.c:674`). **B3** redefinido: fase-1b = PROBE server-side de decisión (coches PHYSICS client-auth, `actionstartengine.c:51-58`); el criterio de producto "mueve el vehículo" queda pendiente de la decisión post-probe (server/client/diferir). El Intent ("conducir sin input del SO") se mantiene.
- **2026-06-06** (R22 plan-review fase 0) — A1 precisado: la "coordenada conocida" la fija el **spawn
  determinista de la mission de test** (no la tool `world_spawn`, que sigue fuera de alcance). Se
  mantiene el umbral <0.5 m. Confirmado con usuario (Cláusula de desafío, R22-004).
- **2026-06-06** — Alcance inicial definido (confirmado con usuario, Grill Modo A). Tool surface
  y fases tomadas de `dayz-mcp-architecture.md` (diseño cerrado, ~2.5M tokens de research +
  spot-check directo de APIs load-bearing). Decisiones de arranque: POC server-side (modded
  MissionServer), transporte HTTP crudo, no-bloqueo probado por tick-counter + RTT.

## Changelog de contrato — 2026-08-18 (`ui_dialog` y `playbook_run`)

Publicación de la fase 4 del plan `plans/2026-08-17-ui-dialog-plan-fusionado.md` §4. No reabre
A–H de arriba: añade superficie y un campo podable en `MCPResult`. Límites y estados copiados
del árbol (no de memoria). Marcado `[EXACT]` = leído en esta copia.

### `ui_dialog` — firma, `kind` y límites `[EXACT]`

Tool MCP (`tools/dayz_mcp/server.py`, `async def ui_dialog`) y comando de puente del mismo nombre (`tools/dayz_mcp/loopback.py`, `CLIENT_COMMANDS`, peer `client`). Exige lease: no está en
`READ_ONLY_COMMANDS` (`tools/dayz_mcp/session_coordination.py:18-38`).

```
ui_dialog(kind, title, message="", fields=None, timeout_s=60.0)
```

| Campo | Regla `[EXACT]` | Sitio |
|---|---|---|
| `kind` | `acknowledge` \| `confirm` \| `form` | `ui_dialog.py`, `KINDS` |
| `title` | str, 1..80 chars **tras strip** | `ui_dialog.py:20-21,97-99` |
| `message` | str, 0..600 chars (sin strip de longitud). **Obligatorio no vacío** (tras strip) en `acknowledge` y `confirm`. Opcional en `form` | `ui_dialog.py:22,101-105` |
| `fields` | solo si `kind="form"` (otro `kind` + `fields` → `bad_args`). Lista de **1..6** objetos | `ui_dialog.py:23-24,118-127` |
| `timeout_s` | número finito **5.0..240.0**; default 60.0 | `ui_dialog.py:28-30,107-116` |

Cada elemento de `fields` acepta en la tool las claves exactas `{id, label}` más opcionales
`{required: bool = true, default: str = ""}` (`ui_dialog.py:34,37,175-198`). Ninguna otra clave
(`ui_dialog.py:156-159`). En el cable Enforce la clave es `default_text` (`default` es reservada):
`bridge_args` traduce (`ui_dialog.py:229-251`; DTO `MCPDialogField` en
`DayZ_MCP\scripts\5_Mission\MCPMessages.c:12-19`).

- `id` casa `^[a-z][a-z0-9_]{0,31}$` y es **único** en la lista (`ui_dialog.py:32,165-167,131-138`).
- `label` 1..60 chars tras strip (`ui_dialog.py:25-26,168-173`).
- `default` / `default_text` ≤ 256 chars (`ui_dialog.py:27,186-196`).
- 7 campos (N+1) → `bad_args` **antes** de encolar (`ui_dialog.py:126-127`).
- Presupuesto Python del puente = `timeout_s + 10.0` (`BRIDGE_SLACK_S`, `ui_dialog.py:31,67-69`)
  → ≤ 250 s, por debajo de `MAX_TIMEOUT_S` 300.0 (`tool_args.py`). El `operation_timeout_s`
  encolado es ese presupuesto, no el timeout del jugador. El sondeo usa
  `WAIT_FOR_MIN_POLL_INTERVAL_S` 0.5 s (`server.py`, constante y bucle de sondeo).

Alcance v1: el cliente local donde corre el puente. Sin `target_player`. Relación con
`notify_players`: no se duplica; el toast vanilla sigue unidireccional. `ui_dialog` existe
cuando hay que **saber** que el jugador respondió.

### Seis estados terminales `[EXACT]`

`completed` · `cancelled` · `timed_out` · `disconnected` · `rejected` · `lease_closed`
(`ui_dialog.py:17-19`; contrato `plans/2026-08-18-ui-dialog-contrato-v1.md:157-159`).

`cancelled` y `timed_out` son **respuestas válidas**: `ok` true y `state` lo dice. **Nunca** se
convierten en `choice:"no"` ni en error de tool (`ui_dialog.py:339-343`;
contrato v1 `:157-159` y `:287-288`). Cancelar una confirmación (botón Cancelar) no es «No».
Nada de `values` parciales si el jugador no envía. `timed_out` lo produce el job del cliente
cuando el jugador no contesta; el vencimiento del presupuesto Python **sin** resultado es
transporte (`ToolError("timeout waiting for ui_dialog …")`, `execute_ui_dialog` en `server.py`) y no se falsifica
como `timed_out`.

`rejected` exige `reason:"busy"` (`ui_dialog.py:333-337`): segundo diálogo con uno abierto,
rápido, sin alterar el primero (`MCPClientBridge.c`, `rejected.reason = "busy"`).

### Resultado público (aplanado) `[EXACT]`

El cable anida el desenlace bajo `dialog` porque `MCPResult.state` ya es `ref MCPPlayerState`
(`MCPMessages.c`, `class MCPResult` / `ref MCPDialogResult dialog`). Python (`interpret_result`, `ui_dialog.py:270-365`) valida
el objeto y devuelve al agente:

`{ok, state, dismissed_by?, choice?, values?, values_by_id?, reason?, elapsed_s}`
más passthrough de `id` y `_server` si vienen.

- `values`: array ordenado `{id, value}` en el **orden declarado** de `fields`
  (`ui_dialog.py:368-388`). Python añade `values_by_id` (dict) cuando hay `values`
  (`ui_dialog.py:360-364`).
- `dialog` ausente o no-objeto → `ToolError("bridge_bad_result: dialog missing")`
  (`ui_dialog.py:291-293`).
- `state` fuera del enum, `values` que no casan con los ids declarados (mismo conjunto,
  mismo orden) o `choice` fuera de `yes`/`no` → `ToolError("bridge_bad_result: …")`
  (`ui_dialog.py:295-297,324-328,368-388`).
- Enforce emite strings sin asignar como `""` y arrays como `[]`. Python normaliza **antes**
  de validar: `choice`/`dismissed_by`/`reason` `== ""` → ausente; `values == []` → ausente
  salvo `completed` de `form` (`ui_dialog.py:307-316`). `elapsed_s` sigue obligatorio
  (`ui_dialog.py:299-301`).
- `ok` true en todo estado terminal (contrato v1.1 `:397-398`).

### Dos familias de error `[EXACT]`

1. **`bad_args: <campo> …`** — del llamante, en la tool MCP (`ui_dialog.py:72-73,92-94` y
   el resto de `_bad` / `UiDialogError`; `server.py` lo reexpone como `ToolError` en su manejo de `UiDialogError`).
   En el daemon (`POST /enqueue`) el token es solo `"bad_args"`, sin eco del texto del
   llamante (`ui_dialog.py:203-211,224-225`).
2. **`bridge_bad_result: …`** — del puente / resultado mal formado
   (`ui_dialog.py:254-255,277-280`).

### Cambio observable para un consumidor ya existente

`MCPResult` gana el miembro `ref MCPDialogResult dialog` (`MCPMessages.c`, dentro de `class MCPResult`). Es la
única clave de primer nivel nueva. En Python `dialog` entra en `PRUNABLE_FIELDS`
(`tools/dayz_mcp/result_prune.py:45`): los verbos que no lo rellenan lo omiten (vacío /
`null` = no asignado). **Excepción semántica**: `("ui_dialog", "dialog")` está en
`SEMANTIC_EMPTY_FIELDS` (`result_prune.py:53-55`) — un objeto vacío en `ui_dialog` es un
defecto del puente, no ruido a esconder.

`ui_tree` / `ui_set_text` / `ui_click` / `action_use` / `notify_players` no cambian de
firma ni de semántica por este campo (se poda cuando van vacíos).

### `playbook_run(name, params)` — una línea `[EXACT]`

`playbook_run(name, params)` (`server.py`, `async def playbook_run`) corre un checklist nombrado
(`playbooks/<name>.toml`) contra las tools **ya registradas de la misma sesión/lease**;
no lanza DayZ; tope 32 pasos; `certified` es **siempre false** hoy
(`certified_reason: "no_frozen_registry"`, `playbook_tool.py:25,140-141,244-245`).

### Versión de puente (esta copia) `[EXACT]`

El bump 7→8 que este documento daba por aplazado (D-52) **ya se aplicó**. Verificado
2026-08-29: `MCP_BRIDGE_VERSION = "10"` (`addon/scripts/5_Mission/MCPMessages.c:1`) y
`EXPECTED_BRIDGE_VERSION = "10"` (`tools/dayz_mcp/core.py:17`). Los dos lados coinciden,
que es lo único que este apartado necesita afirmar; el número concreto se lee del
código, no de aquí.

### Qué no entra (plan fusionado §7 + aparcados)

RPC cliente→servidor · jugadores remotos · cola de diálogos · `ui_open` / `ui_close` ·
tres tools públicas · duplicar `notify_players` · un layout por pregunta ·
`CreateWidgets` por apertura · tratar cancelar/timeout como `"no"` · devolver texto
parcial · heredar de Dabs · recarga de layouts en caliente.
