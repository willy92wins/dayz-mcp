# Plan: una cola de la caja para todos (fases 2 y 3), v2

Pedido por Guillermo el 27/11 («Todo lo P0, por fases»), sobre la consultoría de Neon (solo lectura, main 1e105d1; informe en el PC, `C:\temp\neon-cola-1127\INFORME-neon.md`, sha256 ac35ed65…059374). La fase 1 (docs) es #466. Cada fase es una PR aparte, Python y docs, sin PBO ni Enforce.

v2 incorpora la revisión R22 de Sol sobre la v1 (084e6a3; veredicto CHANGES, 6 P1 y 3 P2, sin P0; `C:\temp\neon-cola-1127\REVIEW-plan-sol.md`, sha256 47505b1f…5fd510). Cada hallazgo es ahora una regla de diseño o un criterio, marcado [S1]…[S9]. Sin segunda ronda: la revisión de código de cada PR la hace Sol.

Problema que traza cada cambio:

- P-a: la cola de la caja vive en la RAM de cada daemon (`session_coordination.py:420`, `box_wait_touch` :2559). LIVE, experimental, xai y los daemons de los arneses de Grok Bot (8797, 8801) no ven las colas de los demás.
- P-b: lo que se lanza fuera del MCP no puede pedir turno: el cliente B del #432, LFPowerGrid y el banco dsbx. Solo existe `m1.espera`, que es binaria (`box_reservation.py`).
- P-c: un lease sin run se renueva siempre con solo latir (`daemon.py:170-171` → `session_coordination.py:1473`). Es la ficha 37a3.

Fuera de alcance: Workbench, el exit 75 por cwd, tocar LFPG, dsbx o Grok Bot (lo hace Guillermo con el texto que le demos) y quitar `m1.espera`, que se queda tal cual.

## Fase 2: el lease sin run también caduca (P-c), v3

Historia. En la v2 la señal del launcher era un registro interno ligado al `lease_id`. NC3 (Grok, 27/11, con las citas comprobadas) mostró que esa señal no existe sin un endpoint nuevo:
- la transacción y la espera del build lock corren en el proceso cliente (`secure_launcher.py:161`, `dayz_test_worker.py:1812-1827`);
- el latido solo manda `lease_token` (`control_client.py:911-917`);
- `SESSION_ROUTES` (`loopback.py:375-384`) no tiene ningún verbo de transacción.

Guillermo eligió el 27/11 15:22:50Z «Mover la espera al daemon».

Diseño. El run existe en el daemon antes de que empiece la espera:

1. `dayz_test_run` (y el CLI del launcher) pide al daemon, ya con el lease y antes del build lock, que cree la fila del run en `STARTING`, con dueño, lease y `run_id`. Es la misma admisión que hoy hace `start_run`: la caja, `m1.espera` y, con 3A, el ticket de la cola. Después pasa al build y por fin al spawn sobre esa misma fila.
   - El implementador elige si eso es partir `start_run` en «reservar» y «lanzar», o adelantar la fila que ya crea, y lo justifica.
   - No hay endpoint para «marcar mi lease como vivo». La fila es un run de verdad: ocupa la caja, se ve en `session_status` y la paran las mismas vías.
2. Una fila en `STARTING` tiene un plazo duro: la espera del build lock, más el build, más el arranque del servidor, del payload ya acreditado, con un tope fijo. Al vencer, el daemon la pasa a `EXITED` con `reason="starting_timeout"`, sin spawn si aún no lo hubo.
3. `idle_hold_probe`: sin ningún run propio en `RUNNING`, `STARTING`, `STOPPING` ni `UNRECONCILED`, el lease sin run hace hold y caduca a los 1800 s sin trabajo. Con una fila propia en `STARTING` no hace hold, pero esa fila ya tiene su plazo.

Efecto de rebote buscado: la caja queda reservada desde que empieza el build. Desaparece el `box_taken_during_build` (`box_occupancy.py:782-823`), y la cola común de 3A pasa su claim a esa fila.

Criterios:
- F2-pos [S2]: un lease sin run que solo late cada 40 s recibe `renewal_refused="work_idle"` en t=1800, con el vencimiento del último latido válido; el siguiente con ticket vivo obtiene el lease.
- F2-neg1 [S2]: una operación autorizada mueve `last_work_at` y el latido extiende el lease.
- F2-neg2 [S1]: un `dayz_test_run` por la ruta real con el build lock retenido 1900 s (con un presupuesto mayor que el default) tiene su fila en `STARTING` todo el rato y su lease no caduca. `session_status` muestra la caja ocupada por esa fila.
- F2-neg2b [S1]: un lease público que solo late, con `purpose="dayz-test"` y sin fila, sí caduca.
- F2-timeout: una fila en `STARTING` que pasa su plazo queda en `EXITED`, con `starting_timeout`, cero spawns y la caja libre. Si el build acaba después, no lanza.
- F2-cancel: cancelar la llamada durante el build deja la fila en `EXITED` sin spawn (los caminos de cancelación de `STARTING` existen: `process_lifecycle.py:2763`).
- F2-neg3 [S2]: `STARTING`, `STOPPING` o `UNRECONCILED` de otro lease no protegen.
- F2-race [S2]: una operación registrada con el lock del probe soltado hace que el latido no rehúse.
- F2-reg: #391 (entrada humana), la suite de `start_run` y la de cancelación de `STARTING` siguen en verde. Se actualiza `test_lease_work_idle.py:718`.

Va después de 3A, porque las dos tocan la admisión de `start_run`.

### R22 de Sol sobre la v3 (NC5, 27/11; CHANGES, 5 P1 y 1 P2, sin P0; `C:\temp\cola-f2\REVIEW-f2v3-sol.md`, sha256 e5169c3d…1d68ad3). Reglas y criterios añadidos, sin segunda ronda:

- [T1] Ruta: `start_run` se parte por dentro y se reutiliza `POST /lifecycle/start`, sin endpoint nuevo.
  - La admisión persiste el `STARTING` con dueño, lease y `run_id`, responde en cuanto lo persiste y suelta `box_admission()` y los demás locks.
  - El daemon espera el build lock y continúa con el broker sellado y el payload acreditado.
  - La continuación se liga a sesión, lease, generación, `run_id`, `launch_operation_id` y hash. Un reintento exacto observa el mismo intento y conserva su plazo; el launcher lo sigue por `/lifecycle/status` y confirma por `/lifecycle/ack`.
  - El start directo conserva su contrato.
  - Criterio: reintentar el mismo intento no da `launch_identity_conflict` ni `run_not_extensible` (`process_lifecycle.py:5311`, :5372).
- [T2] Plazo: un vencimiento monotónico que se fija en el daemon al admitir. Es la espera acreditada del lock, más el build, más la preparación y el spawn, con un tope numérico de política, y F2-neg2 tiene que caber en él.
  - Un temporizador del daemon liquida la reserva aunque el caller desaparezca.
  - El último guard antes de `Popen` comprueba plazo, autoridad y cancelación.
  - Antes de `Popen`, `starting_timeout` identifica el intento y acredita cero spawns. Después, se cierra por identidad y queda `UNRECONCILED` si hay un proceso sin confirmar.
  - La espera UDP consume el remanente en `RUNNING` (`dayz_test_readiness.py:64`).
- [T3] Cancelación: `_LaunchCancel` se registra antes de publicar la fila. El daemon liquida de forma idempotente el intento exacto ante el stop del titular, la cancelación MCP o CLI, la pérdida del lease y un fallo del build.
  - Bloquea la continuación antes de soltar el claim.
  - El build lock se mantiene hasta que acaba el builder.
  - En la ventana `RUNNING` sin ack, el stop gana al ack.
  - F2-cancel fuerza tres casos: la espera del lock, el build en curso y la carrera entre `Popen` y el ack (`process_lifecycle.py:5555`, :7421, :6382).
- [T4] Persistir una fase que pruebe que el spawn aún era imposible.
  - `admin_reconcile --empty` respeta una reserva viva o la cancela por la misma vía.
  - Tras un reinicio, se retira la reserva demostrada y se conserva la recuperación por intent e identidad donde pudo haber spawn.
  - Criterio: un reinicio a cada lado de esa frontera.
  - El vigilante y el watchdog no liquidan `STARTING`: el plazo es solo de T2 (`process_lifecycle.py:11217`, :10088).
- [T5] Con 3A, bajo `box_admission()` el claim exacto se liga a la fila, también en el start inmediato y en el CLI con la FIFO vacía.
  - Antes del spawn se revalidan el claim, `m1.espera` y las sondas de proceso y puerto.
  - Si se pierde el claim, no continúa aunque el build acabe.
  - `takeover` sigue eligiendo solo `RUNNING` o `RUNNING_IDLE`, y mira la cola antes de desalojar.
  - Criterios: la ocupación vista desde otro daemon, la pérdida del claim y el avance del siguiente ticket.
- [T6] Ajustes de criterios:
  - F2-pos usa el probe real y comprueba los dos bordes: rehúsa en t=1800 y el siguiente obtiene el lease en t=1880 con latidos cada 40 s.
  - F2-neg2 observa desde otro cliente (el `session_status` del caller espera su `tool_lock`) y exige un solo lanzamiento con el mismo ID al soltar el build lock.
  - F2-reg cubre el CLI sellado, `preflight` y las extensiones `client` y `offline` con `run_id`, que preservan el proceso previo si falla su preparación. Se mantienen los negativos de #391 (entrada humana, señal incierta, binding ausente).

## Fase 2 v4: reserva de la caja (variante mínima)

Plan corregido sobre `main` (`39244a9`, con 3A y 3B dentro) bajo la **variante mínima R25** elegida por Guillermo, cerrando los 8 P1, 1 P2 y ajustes de aceptación de la revisión R22 de Sol (`ctx/REVIEW-plan-f2v4-sol.md`). Se elimina por completo la máquina con hilo en el daemon, `DRAINING_LOCK`, `RESERVED_WAIT_LOCK`/`BUILDING`, `build_finished`/`build_settled` y `_signal_build_done`. La excepción aprobada respecto a T1 (`plans/2026-11-27-cola-caja-comun.md:51`) se limita únicamente a quién espera el build lock: el daemon reserva la caja (`starting_phase="reserved"`) y el worker sellado conserva `async_shared_build_lock` + `ADDON_BUILDER`.

**Premisa física acotada**: reservar la caja desde `reserve` elimina `box_taken_during_build` **entre participantes con claim 3A vigente**. No excluye a `m1.espera` ni a procesos o puertos DayZ no gestionados, que siguen pudiendo aparecer hasta la última comprobación previa a `Popen` (`tools/dayz_mcp/process_lifecycle.py:5847-5877`). Asimismo, la exclusión del build lock durante la salida del builder (T3, §2) impide que un `build=False` posterior lea el artefacto mientras el escritor aún no ha drenado.

**Restricciones de superficie y módulos sellados (`tools/packaged-modules.lock.json`)**:
- **Cero endpoints nuevos**: se reutilizan `POST /lifecycle/start`, `/lifecycle/status`, `/lifecycle/ack`, `/lifecycle/stop` y `SESSION_ROUTES` (`tools/dayz_mcp/loopback.py:379-399`).
- **Módulos sellados tocados** (cero cambios en `launcher.cpp`, `native_broker_protocol.py`, `dayz_test_request.py`, `normal_daemon_policy.py`, `accredited_daemon_transport.py`, `native_process_guard.py`, `native_process_snapshot.py` ni en `secure_launcher.py`, fijado por `dependency-lock.json`, `tools/dayz_mcp/native_launcher_transaction.py:138-140`):
  1. `tools/dayz_mcp/dayz_test_worker.py` (autorizado): sobre de fase `reserve`/`commit`, chequeo post-lock de estado/plazo, blindaje de cancelación sobre `ADDON_BUILDER`, marca `build_completed`, propagación de `starting_remaining_s` antes de `ack` y código `starting_timeout`.
  2. `tools/dayz_mcp/dayz_test_readiness.py` (estricto, S-P3): revalidar `monotonic() >= deadline` al regreso de `await broker.invoke()` y sondas `psutil` antes de devolver `ReadinessResult(True, None)` (`:135-154`).
  3. `tools/dayz_mcp/server_cli.py` (estricto, S-P4): sondear el byte 1 del fichero de build lock en `shared_build_lock`/`async_shared_build_lock` (`:250-383`) para excluir contendientes si el worker muere con `AddonBuilder` aún drenando bajo el supervisor.
  4. `app_main.py` no se toca. `build_completed` viaja en el dict que el worker ya devuelve al broker; el terminal DZW1 no hizo falta.
- Módulos no sellados tocados: `loopback.py`, `process_lifecycle.py`, `session_coordination.py`, `shared_box_queue.py`, `daemon.py`, `server.py`, `box_occupancy.py`, `dayz_test_tool.py`, `native_launcher_transaction.py`, `native_launcher_backend.py`, `linux_launcher.py` y `control_client.py` (paso de `box_ticket` en `session_acquire_wait`, `native_launcher_transaction.py:41-47`).

---

### 1. Estados, contrato de wire, presupuesto T2 y frontera T4

#### 1.1 Estados de `RunRecord` (`tools/dayz_mcp/process_lifecycle.py:78-80,1841-1942`)

`RUN_STATES` conserva sus seis valores públicos y añade `starting_phase: Literal["reserved", "spawning"] | None = None`. En `RunRecord.validate()` (`:1892-1942`): `starting_phase` solo puede ser no nulo con `state == "STARTING"`, y `starting_phase == "reserved"` exige **`processes == []`, `owner_session_id` y `owner_lease_id` no vacíos, `launch_operation_id` UUID4, `launch_request_sha256` hex64, `launch_acknowledged is False` y `daemon_generation_at_launch` no vacío**.

| Estado lógico | Persistido en `runs.json` (`RunRecord`) | En RAM del daemon | ¿Prueba spawn imposible? |
| :--- | :--- | :--- | :---: |
| **`RESERVED`** | `state="STARTING"`, `starting_phase="reserved"`, `processes=[]`, dueño+lease, `launch_operation_id`, `launch_request_sha256`, `launch_acknowledged=False`, `daemon_generation_at_launch` | `starting_deadline` monotónico (fijo al admitir), `_LaunchCancel` (registrado antes de `manifest.add`, `:5572`), `SealedCaller`, `run_box_ticket` | **SÍ (única prueba durable)** |
| **`SPAWNING`** | `state="STARTING"`, `starting_phase="spawning"`, `processes=[]` (o previos en extensión), `launch_acknowledged=False` (creación) | `_LaunchCancel` reutilizado sin sobrescribir (`R1-H2`), `starting_deadline`, `run_box_ticket`, `launch-intent.json` pre-`Popen` (`:5813-5831`) | **NO** |
| *(Legacy `STARTING`)* | `state="STARTING"`, `starting_phase=None` (con o sin `launch_operation_id`) | Ninguno | **NO** (fail-closed) |
| **`RUNNING` (sin ack)** | `state="RUNNING"`, `starting_phase=None`, `processes=[...]`, `launch_acknowledged=False` | Ventana de spawn (`_in_spawn_window`, `:2774-2788`); `starting_deadline` retenido para remanente pre-`ack` | **NO** (proceso vivo) |
| **`RUNNING` (acked)** | `state="RUNNING"`, `starting_phase=None`, `processes=[...]`, `launch_acknowledged=True` | Vigente hasta `stop`/`close`/`reap`/release | **NO** |
| **`STOPPING`** / **`RUNNING_IDLE`** | `starting_phase=None`; `STOPPING` solo desde `RUNNING`; `RUNNING_IDLE` sin dueño (`:2424-2481`) | — | **NO** |
| **`EXITED`** / **`UNRECONCILED`** | `starting_phase=None`, `owner_*=None`; `EXITED` con `processes=[]` | `exit_reason` acotado; `UNRECONCILED` exige `admin_reconcile` o `adopt+stop` | Terminal / cuarentena |

**Transiciones**: `(ausente)` → `RESERVED` (creador con `build=True`, suelta `box_admission()` y `_operation_lock` al persistir) | `SPAWNING` (directo sin build o extensión, conserva `:5326-6057`); `RESERVED` → `SPAWNING` (durable antes de preparar/`Popen`, con `previous=None`) | `EXITED`; `SPAWNING` → `RUNNING (sin ack)` | `EXITED` | `UNRECONCILED`.

#### 1.2 Contrato de wire: sobre de fase, payload inmutable y reintento observacional (S-P1)

1. **Sobre de fase incompatible con el parser viejo**: el arranque directo y las extensiones siguen enviando `body["request"]` plano. Un lanzamiento creador con `build=True` (`run_id is None`: `server`, `all`, `offline` sin `run_id`, `client` remoto sin `run_id`, `dayz_test_worker.py:796-800,1918-1961`) construye **una sola vez** el `spawn_request` inmutable con `_start_core` + `new_run_id` + `launch_operation_id` + `launch_request_sha256` (`dayz_test_worker.py:1122-1131`; `storage_seal` solo hashea rutas normalizadas, `:737-746`, por lo que es determinista antes del build) y lo envuelve en `body["request"]`:
   ```json
   {"start_envelope_version": 1, "start_phase": "reserve" | "commit", "spawn_request": { "...inmutable..." }, "shared_lock_root": "...", "build_lock_wait_s": 900.0, "server_wait_s": 60}
   ```
   `native_broker_protocol.py:145-156` y `app_main.py:301-305` transportan cualquier dict JSON canónico en `stdin` sin cambios. Un daemon anterior (`39244a9`) valida `request.get("argv")` en `_parse_start_request` (`process_lifecycle.py:4613-4631`) y rechaza inmediatamente con `400 invalid_start_request` (**cero spawns antes del build**).
2. **Acreditación y `client_dumps` antes del lifecycle (`loopback.py:10772-10786`)**: si `request` contiene `start_envelope_version` o `start_phase`, `loopback.py` ejecuta primero `peer_accreditor(self.connection)` (§4); si falla, devuelve `403 {"error": "sealed_launcher_required"}` **antes** de tocar `client_dumps`, `coordinator` o `lifecycle` (cero filas, cero spawns, cero renovación de lease). `client_dumps.note_launch(claimed)` (`:10781`) **no se llama** en `start_phase="reserve"` ni en reintentos observacionales; solo en arranque directo o `commit` efectivo.
3. **Reintento observacional antes de `_authorize()`**: en `ProcessLifecycle.start_run` (`process_lifecycle.py:4914-4926`), antes de llamar a `_authorize()` (que muta `lease.last_work_at` y `lease.expires_at` en `session_coordination.py:1691-1693`):
   - En `start_phase="reserve"`, si `manifest.get(new_run_id)` ya existe: se valida el lease en **modo solo lectura** (`validate_active_lease_readonly(client, token)` sin tocar `last_work_at`/`expires_at` ni crear `_PendingAuthorization`). Si la fila sigue en `RESERVED`, no ha vencido y coinciden `(session_id, lease_id, launch_operation_id, launch_request_sha256, daemon_generation_at_launch, SealedCaller)`, responde `{"ok": True, "run_id": run_id, "state": "STARTING", "starting_phase": "reserved", "starting_remaining_s": ...}` **sin mutar relojes ni `starting_deadline`**. Si hay divergencia o la fila ya es terminal (`EXITED`/`UNRECONCILED`), rechaza (`starting_timeout`, `launch_cancelled` o `launch_identity_conflict`) sin renovar el lease.
   - En `start_phase="commit"`, si `existing` ya está en `RUNNING` con identidad + generación + `SealedCaller` exactos (respuesta perdida del commit), devuelve observación idempotente con `starting_remaining_s` sin mutar `last_work_at`.
4. **Reglas de `commit`**: exige fila viva en `RESERVED`, `processes == []`, misma `(session_id, lease_id, launch_operation_id, launch_request_sha256, daemon_generation_at_launch == current_generation, SealedCaller)`, plazo vigente y claim 3A vigente. Si falta, caducó o es de otra generación/launcher, rechaza con 0 spawns. Bajo `box_admission()` + `_operation_lock`, persiste `starting_phase="spawning"` **antes** de `_prepare_instance`/M15/intent/`Popen`, reutiliza `_LaunchCancel` sin sobrescribirlo y ejecuta el spawn con **`previous=None`** (`R1-H2`: rotación M15 intacta y fallo/cancelación liquida a `EXITED`/`UNRECONCILED`, nunca vuelve a `STARTING`).

#### 1.3 Presupuesto T2, último guard sin reautorizar y tope UDP (S-P3)

1. **Cálculo único al admitir `reserve`**: el daemon fija `t0 = monotonic()` y calcula una sola vez `starting_deadline = t0 + min(STARTING_DEADLINE_CAP_S, lock_wait_s + build_budget_s + spawn_budget_s + udp_budget_s)` con techo duro de política `STARTING_DEADLINE_CAP_S = 11_700.0` s (3 h 15 m):
   - `lock_wait_s`: `server_cli.build_lock_wait_s()` del daemon (`server_cli.py:133-148`, default `900.0`, tope de política `3600.0`, cubre `F2-neg2` con `>1900 s`).
   - `build_budget_s`: `7200.0` s (iguala el tope real del broker nativo en `launcher.cpp:1731-1732`, inyectable en tests).
   - `spawn_budget_s`: `240.0` s (cubre `app_main.py:328` 235 s / `linux_launcher.py:75` 240 s).
   - `udp_budget_s`: `float(server_wait_s)` si `mode == "all"` (else `0.0`), validado contra el techo de `dayz_test_request.py` (`[SUPUESTO: tope actual <= 600 s]`).
2. **Recorte por fases y temporizador**: `reserve` devuelve `starting_remaining_s`; el worker fija `worker_deadline = monotonic() + starting_remaining_s` y acota `async_shared_build_lock(..., wait_s=min(accredited_wait_s, max(0.0, worker_deadline - monotonic())))`. Un temporizador del daemon liquida la fila `RESERVED` al vencer `starting_deadline` aunque el caller desaparezca (`expire_due_starting`).
3. **Último guard pre-`Popen` sin reautorizar**: tras `_commit_reserved()` (`process_lifecycle.py:5532`), la autorización pendiente ya fue consumida (`session_coordination.py:1740-1752`), por lo que reutilizar `reservation_active()` fallaría. El último guard pre-`Popen` (`:5856+`) comprueba: (a) autoridad ya comprometida mediante `coordinator.claim_dispatch(authority[0], authority[1], command_id, command)` (`session_coordination.py:1767-1780`) y lease activo exacto sin reautorizar; (b) `not _starting_expired(run_id)`; (c) `not cancel.requested.is_set()`; (d) claim 3A, `m1.espera` y sondas (§3). Si vence antes de `Popen`, liquida con `starting_timeout` (0 spawns).
4. **Guard post-`Popen` / post-snapshot (`:5962+`, R1-H8B)**: tras `guard.snapshot(pid)` y antes de persistir `RUNNING`, vuelve a comprobar `_starting_expired(run_id)`, `cancel.requested` y autoridad comprometida; si venció, termina el `record` exacto por identidad vía `_settle_failed_launch(..., confirmed_error="starting_timeout", release_owner_on_unreconciled=True)` → `EXITED` o `UNRECONCILED` (nunca `RUNNING`).
5. **Entrega pre-`ack` y tope UDP (`dayz_test_worker.py:1200`, `dayz_test_readiness.py:106-163`)**: `commit` devuelve `starting_remaining_s = max(0.0, starting_deadline - monotonic())` en la respuesta `RUNNING` **antes** del `ack`. Si `starting_remaining_s <= 0.0`, el worker no hace `ack`: ejecuta `_stop_best_effort` y falla con `starting_timeout` (añadido a `LIFECYCLE_REJECTION_CODES` y `WORKER_ERROR_CODES`, `dayz_test_worker.py:56-96`). En `mode="all"`, el worker acota `readiness_probe` a `min(server_wait_s, max(0.0, attempt_deadline - monotonic()))`. En `dayz_test_readiness.wait_for_owned_udp` (`:135-154`), se comprueba `if monotonic() >= deadline: return ReadinessResult(False, "readiness_timeout")` **al regreso de cada llamada bloqueante** (`await broker.invoke`, `pid_exists`, `net_connections`) antes de aceptar `ReadinessResult(True, None)`; si `attempt_deadline` venció, el worker lo traduce a `starting_timeout` y detiene el run.

#### 1.4 Frontera T4, liquidación única idempotente, reinicio y legacy (S-P5)

- **Liquidación única `_liquidate_reserved_locked(run_id, ...)`**: usada por `stop_run`, `begin_release_owner`, `expire_due_starting` y `admin_reconcile --empty` (si vencida). Bajo `_operation_lock`: (1) si la fila ya es `EXITED` con el mismo `(run_id, launch_operation_id)`, `launch_acknowledged=False` y `processes=[]`, responde éxito idempotente; (2) señala `cancel.requested.set()` para bloquear cualquier `commit`; (3) persiste `EXITED` (`starting_phase=None`, `owner_*=None`, `processes=[]`, conservando `launch_operation_id`/`launch_request_sha256` y registrando `exit_reason`) vía `_commit_retirement` (`:2970-2989`); (4) libera el claim 3A (§3); (5) invalida caché y asienta `_LaunchCancel`.
- **Sondas y `admin_reconcile`**: `idle_hold_probe` (`daemon.py:125-203`, renombrando variables locales para no sombrear) devuelve `False` (protege el lease) si existe fila propia del mismo `(session_id, lease_id)` en `STARTING`, `STOPPING` o `UNRECONCILED`, o en `RUNNING` protegido por `#391`; devuelve `True` (habilita `work_idle` a `t=1800`, `session_coordination.py:1456-1501`) si no hay fila protectora propia. `reap_dead_runs` e `IdleWarden` siguen sin tocar `STARTING`. `admin_reconcile --empty` (`process_lifecycle.py:11268-11276`) rechaza con `409 starting_reserved` si `state=="STARTING" and starting_phase=="reserved"` y no ha vencido su plazo; si venció, liquida vía `_liquidate_reserved_locked`.
- **Reinicio (`daemon.py:812-862`, `:206-242`, `process_lifecycle.py:2449-2481`)**: (1) `recover_launch_intent()` solo intenta emparejar `STARTING` con `starting_phase != "reserved"`; si empareja, sube a `RUNNING` (`starting_phase=None`, `launch_acknowledged=False`). (2) `recover_unacknowledged_before_listen` **salta `run.state == "STARTING"`** (solo liquida `RUNNING` sin ack, evitando que `:10152-10200` retire una fila `spawning` o legacy con `processes=[]` a `EXITED`). (3) `audit` + `manifest.recover_after_restart()` retira a **`EXITED`** (`retired_run_ids`) únicamente filas `STARTING` validadas con `starting_phase == "reserved"`, y lleva a **`UNRECONCILED`** (`unreconciled_run_ids`) toda fila `STARTING` con `starting_phase in {"spawning", None}` (tenga o no `launch_operation_id`) y `STOPPING`.
- **Filas legacy sin `launch_operation_id`**: en reinicio pasan a `UNRECONCILED` sin armar fault `scope="run"`. En `begin_release_owner` en vivo (`process_lifecycle.py:10097-10220`), se incluyen todas las filas `STARTING` del dueño (tengan o no `launch_operation_id`): si `starting_phase=="reserved"`, liquidan a `EXITED`; si `starting_phase in {"spawning", None}` y hay `_LaunchCancel` activo, señalan y esperan su asiento; si no hay `_LaunchCancel` activo, persisten **`UNRECONCILED` sin dueño** y solo llaman `_arm_cleanup_fault` cuando `launch_operation_id` es UUID4 válido (`runtime_state.py:752-759`), auditando `unreconciled_legacy` con `terminal_safe=False` cuando `launch_operation_id is None`.

---

### 2. Matriz Estado × Evento (variante mínima) y exclusión T3

| Estado \ Evento | Stop del titular (`stop_run`) | Cancelación MCP/CLI (`cancel_event`) | Pérdida de lease (`begin_release_owner`) | Fallo de build/lock (worker) | `starting_timeout` (T2) | Reinicio del daemon |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`RESERVED`** (`STARTING`, `starting_phase="reserved"`) | `_liquidate_reserved_locked` inmediato bajo `_operation_lock` → **`EXITED`** (`launch_cancelled`, sin `launch_cancel_pending`). 0 procs. | Si espera lock: `BuildLockCancelled` inmediato; si `ADDON_BUILDER` activo: blindaje espera drenado del broker (`launcher.cpp:1736-1758`) dentro del lock, luego `_stop_best_effort` → **`EXITED`**. | `_liquidate_reserved_locked` → **`EXITED`** (`owner_released`). Bloquea `commit` y suelta 3A. | `try/except` único post-reserva (cubre lock, namespace, staging, `ADDON_BUILDER`, `_attest_artifacts_or_raise`, `capture`) llama `_stop_best_effort` tras salir builder → **`EXITED`**. | Timer `starting-deadline` llama `_liquidate_reserved_locked` → **`EXITED`** (`starting_timeout`). Worker aborta en chequeo post-lock o en `commit` rechazado. | `recover_unacknowledged_before_listen` salta `STARTING`; `recover_after_restart` retira a **`EXITED`** (`retired_run_ids`). 0 procs. |
| **`SPAWNING`** (`starting_phase="spawning"` o legacy `None`) | Marca `cancel.requested.set()` en `_LaunchCancel` existente y espera `cancel.settled` (`:7479-7491`) → **`EXITED`** o **`UNRECONCILED`** (con `previous=None`). | `_stop_best_effort` → misma vía; si ya pasó a `RUNNING (sin ack)`, stop gana al `ack` (`:6424-6429`). | Si hay `_LaunchCancel`: cancela y espera asiento. Si huérfana/legacy sin `_LaunchCancel`: **`UNRECONCILED`** sin dueño (`terminal_safe=False`, sin crashear fault si `launch_operation_id=None`). | No aplica (build ya acabó). Fallo en preparación/M15/Steam/`Popen` → `_settle_failed_launch(previous=None)` → **`EXITED`** o **`UNRECONCILED`**. | Guard pre-`Popen` (autoridad comprometida) y post-`Popen`/snapshot → `_settle_failed_launch(..., "starting_timeout")` → **`EXITED`** o **`UNRECONCILED`**. Timer no toca `SPAWNING`. | (1) `recover_launch_intent` si empareja → `RUNNING (sin ack)` y (2) lo cierra por identidad; si no empareja, (3) `recover_after_restart` → **`UNRECONCILED`** (`unreconciled_run_ids`). |
| **`RUNNING` (sin ack)** | `_begin_start_stop` (`:7439`) + kill por identidad (`:7534`) + `_note_spawn_window_cancel` → **`EXITED`** o **`UNRECONCILED`**. `ack` tardío recibe `launch_cancelled`. | `_stop_best_effort` antes de `ack` → igual que stop del titular. | `begin_release_owner` (`:10104-10212`) verifica identidad, termina y retira → **`EXITED`** o **`UNRECONCILED`** + fault. | No aplica. | Si `starting_remaining_s <= 0`, worker no hace `ack` y llama `_stop_best_effort`; si vence en UDP (`mode=all`), `wait_for_owned_udp` corta y worker detiene el run. | `recover_unacknowledged_before_listen` → `begin_release_owner` termina por identidad → **`EXITED`** o **`UNRECONCILED`** + fault. |
| **`RUNNING` (acked)** | `stop_run` estándar (`:7492+`) → `STOPPING` → `_commit_retirement`. | Durante readiness/client (`mode=all`), `except` llama `_stop_best_effort` (`dayz_test_worker.py:1995-2005`). | `_quiesce_then_release_owner` (`:10114`) → **`RUNNING_IDLE`** (dueño `None`). | No aplica. | Remanente UDP en `mode=all` acota `wait_for_owned_udp` hasta decisión (`dayz_test_readiness.py:129-158`). | `recover_after_restart` (`:2459-2463`) → **`RUNNING_IDLE`** (`released_run_ids`). |

**Exclusión T3 del build lock con el builder activo (S-P4)**:
1. **Cancelación cooperativa (`app_main.py:263-272`, `app_main.py:159-160`, `dayz_test_worker.py:1822-1855`)**: en `dayz_test_worker.py`, la invocación `ADDON_BUILDER` se ejecuta blindada (`while not task.done(): await asyncio.shield(task)` capturando `asyncio.CancelledError`) **dentro** de `with staging:` y **dentro** de `async with async_shared_build_lock(...)`. Aunque `worker_task.cancel()` interrumpa el bucle, el worker no abandona el staging ni suelta el byte 0 del build lock hasta que el broker responda (después de que `launcher.cpp:1736-1758` termine `AddonBuilder`, espere su salida y cierre `child_job`) o el pipe se cierre.
2. **Muerte abrupta del worker (byte 1 en el supervisor)**: `native_launcher_backend.py` (no sellado) supervisa el árbol entero bajo depurador y Job Object (`[SUPUESTO: created.job_handle lleva JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE]`). Al aceptar `CREATE_PROCESS` de `BrokerKind.ADDON_BUILDER` (`native_launcher_backend.py:1538-1540`) y **antes** de reanudar `AddonBuilder` (`_complete_debug_event`), el supervisor adquiere el **byte 1** (exclusivo, no bloqueante; si está ocupado cierra el job y rechaza) de `shared_build_lock_paths(target, temp, root=accredited_root)` y lo retiene hasta que `addon_builder_pids | addon_helper_pids` queden vacíos y el job drene (`:1550-1612`); si el proceso worker (`PRIVATE_WORKER`) sale con `addon_builder_pids` activo, el supervisor llama de inmediato a `created.close_job()` y drena antes de soltar el byte 1. En Linux (`linux_launcher.py:729-731`), `_supervise_worker` rodea `linux_build.run_addon_builder` con el mismo bloqueo del byte 1 (`byte_lock.try_lock(fd, 1)`). En `server_cli.py:250-383`, tras tomar el **byte 0**, `shared_build_lock`/`async_shared_build_lock` comprueban que el **byte 1** está libre (lock+unlock inmediato del byte 1; si está ocupado, sueltan byte 0 y reintentan hasta `deadline`/`cancel`). Así, si el worker muere y el SO libera el byte 0, ningún contendiente entra mientras el `AddonBuilder` drenando mantenga el byte 1 en el supervisor (y si el supervisor muere, el Job Object del SO mata a `AddonBuilder` y cierra el byte 1).
3. **Stop o timeout previo al despacho del builder**: inmediatamente tras adquirir `async_shared_build_lock` y antes de `stage_build_source`/`ADDON_BUILDER`, el worker consulta `/lifecycle/status(run_id=reserved_run_id)` y comprueba `worker_deadline` y `cancelled()`; si la fila ya no está en `STARTING` (`starting_phase=="reserved"`), aborta sin despachar `ADDON_BUILDER`.

---

### 3. Ciclo de vida del claim 3A (T5, S-P6) y negativa de reserva (S-P7)

1. **Ticket ligado a la llamada exacta, sin fallback por sesión (`session_coordination.py:2649-2652`)**: se elimina `_box_bound_ticket` y `_bound_ticket()`. En la ruta MCP (`server.py:7714,7871` → `dayz_test_tool.py` → `native_launcher_transaction.py:919` → `control_client.py`), `session_acquire_wait` envía el `box_ticket` exacto de esa llamada (`None` en arranque inmediato) y el daemon lo fija inmutablemente en `Lease.box_ticket` (clave `lease_id`, jamás `session_id`). Un arranque hermano de la misma sesión sin ticket tiene `lease.box_ticket = None` y `shared_box_queue.admission()` lo rechaza con `box_queue_ahead` (`F3-sib`). En `/lifecycle/start` directo se usa `request.get("box_ticket")` (si ambos existen y difieren → rechazo `box_queue_ahead`).
2. **Atado atómico sin reasignación (`shared_box_queue.py:631-665`)**: en `reserve` (o arranque directo sin build), bajo `box_admission()` → `_operation_lock` → `box-queue.lock` (orden de cerrojos único y acíclico):
   - `bind_run` rechaza si `head.get("run_id") not in (None, run_id)` (`box_claim_already_bound`).
   - Si `entries == []` (arranque inmediato o CLI con FIFO vacía), `bind_run` acuña atómicamente una entrada `claimed` (`kind="mcp"`, `owner_pid=os.getpid()`, `owner_created`, `run_id=run_id`, `ttl_s=CLAIM_TTL_S`) y devuelve `(minted_ticket, None)`.
   - Al persistir `STARTING`, la propiedad del claim pasa al run (`self._run_box_tickets[run_id] = ticket`). Una llamada `box_wait_touch(done=True)` (`server.py:8154`) **no retira** una entrada ya ligada a un run activo (`entry.get("run_id") is not None` con fila activa en `ProcessLifecycle`), cerrando la carrera entre `leave` y `Popen` (`box_admission.py:23` vs `shared_box_queue.py:390`).
3. **Refresco, revalidación atómica y entrega al run vivo**: durante `STARTING`, el temporizador del daemon refresca `touched_at` cada ~60 s exigiendo coincidencia exacta `(ticket, session_id, run_id, state="claimed")` sin recrear jamás un claim perdido. En `commit`, justo antes de `Popen` (`process_lifecycle.py:5878-5905`), dentro de `box_admission()` + `_operation_lock`, el daemon ejecuta `verify_and_touch_bound_run(session_id, ticket, run_id, now)` bajo `box-queue.lock` (verificando además `m1.espera`, `_foreign_diag_reason` y `_foreign_port_reason`), dejando el claim refrescado y retenido hasta el despacho. Si el claim se perdió en `RESERVED`, liquida a `EXITED` (0 spawns); si se perdió en `SPAWNING`, aplica liquidación por identidad (`EXITED` o `UNRECONCILED`). Al pasar a `RUNNING`, el claim queda entregado al run vivo hasta su retirada a `EXITED` (`_commit_retirement`, `_persist_failed_launch_target`, `_liquidate_reserved_locked`).
4. **Fallo de escritura de FIFO tras `EXITED`**: si `release_run(run_id, ticket=ticket)` falla tras persistir `EXITED`, se registra `(run_id, ticket)` en una cola acotada `_pending_box_releases` (auditando `box_claim_release_pending`) y el temporizador del daemon (más el siguiente `box_admit_start`/`box_status_snapshot`) reintenta la retirada exacta por `(run_id, ticket)` hasta confirmarla sin afectar claims posteriores. `takeover` sigue restringido a `RUNNING`/`RUNNING_IDLE` y consulta la cola y `box_queue_unreadable` antes de desalojar (`server.py:7909-7995`).
5. **Negativa de reserva conserva `build`, `clean` y `pack_only` (S-P7)**: `dayz_test_worker.py` solo fija `build_completed = True` cuando `ADDON_BUILDER` termina con `ok=True, exit_code=0, pbo_size > 0` y `_attest_artifacts_or_raise` pasa (`:1860-1877`), y lo propaga en `WorkerResult`/`DayzTestWorkerError` → terminal `DZW1` (`app_main.py:55-86`) → `dayz_test_tool.py:166-195`. En `server.py:7772,8118-8121` y `box_occupancy.py:821-835`, `built` deja de inferirse de `bool(build)` y pasa a ser `result.get("build_completed") is True`: ante una negativa en `reserve` (p. ej. `m1.espera` apareciendo antes del build), `built` es `False`, el retry automático conserva `build`/`clean`/`pack_only`, la razón es `BOX_TAKEN_BEFORE_LAUNCH` y `queue_offer.retry` **no** aplica `BOX_TAKEN_NO_REBUILD`.

---

### 4. Acreditación del peer (S-P2) y raíz/presupuesto de lock del CLI (S-P8)

#### 4.1 Decisión de acreditación del peer y justificación

Se evalúan dos opciones:
- **Alternativa de capacidad efímera del supervisor (`native_launcher_backend.py:1451` → `app_main.py:285`)**: **descartada** bajo las restricciones vigentes porque: (a) `native_launcher_backend.py` corre en el proceso cliente (MCP o CLI), **no** en el proceso `daemon.py`; trasladar su prueba de depuración al daemon exige un endpoint nuevo (prohibido, `loopback.py:389-399`) o un fichero/IPC del mismo usuario que no aporta mayor aislamiento frente a un proceso hostil del mismo usuario (y una capacidad emitida en `/session/acquire` también la obtendría cualquier caller público); (b) inyectarla a través de `dayz-test-launcher.exe` hasta `app_main.py:285` sin modificar `launcher.cpp:705-714` obligaría a cargarla en `DAYZ_MCP_NORMAL_POLICY_JSON` (tocando el módulo sellado `normal_daemon_policy.py:18-31,96`, fuera de los autorizados) o a sobrecargar `DAYZ_MCP_LEASE_TOKEN` sin resolver el punto (a).
- **Opción elegida: acreditación endurecida del peer TCP en `loopback.py` con identidad de fichero + SHA-256 de bytes del bundle + handles abiertos** (cero endpoints nuevos, cero cambios a `launcher.cpp`, `app_main.py` ni `normal_daemon_policy.py`):
  1. **Resolución de peer y handles fijados**: resuelve el PID único cliente `C` en conexiones `ESTABLISHED` sobre `127.0.0.1` (`accredited_daemon_transport.py:78-112`), abre handle `PROCESS_QUERY_LIMITED_INFORMATION` a `C`, obtiene `T_C`, ruta de imagen (`QueryFullProcessImageNameW`, `native_process_snapshot.py:36-56`), `argv` (`:76-99`) y `ppid = P`, y abre handle `PROCESS_QUERY_LIMITED_INFORMATION` a `P` obteniendo `T_P` (`T_P <= T_C`) y su ruta de imagen. Mantener ambos handles abiertos impide la reutilización de PID durante la verificación.
  2. **Integridad de bytes e identidad de fichero (corrige `native_process_guard.py:70-93` y MSIX)**: **nunca** se usa `NativeProcessGuard.executable_sha256` (hashea la ruta normalizada). Se abren handles de lectura sin `FILE_SHARE_DELETE` (`launcher_registry.py:471-498`) sobre la imagen observada de `P` y de `C`:
     - `P` se acredita contra `launcher_registry.try_open_approved_launcher("dayz-test-v1")` (`:428-498`): debe coincidir por **identidad de fichero** (`BY_HANDLE_FILE_INFORMATION` / `os.fstat`) **y** SHA-256 de bytes del PE (`entry["sha256"]`). Si MSIX expone una copia virtualizada con identidad de fichero distinta, solo se acredita si sus bytes PE coinciden con `entry["sha256"]` y reside bajo una raíz de paquete MSIX acreditada; imagen ambigua → rechazo fail-closed.
     - `C` se acredita contra `<bundle_root>\runtime\python.exe` del `closure-manifest.json` (`native_bundle.py:99`): coincidencia por identidad de fichero **y** SHA-256 de bytes (resolviendo alias MSIX/subst por identidad de fichero, no por igualdad literal `exe() == argv[0]`). Un redirector de `.venv` tiene imagen distinta y falla.
     - `argv` de `C`: `argv[1:4] == ["-I", "-B", "-S"]`, `argv[5:] == ["--lifecycle-child"]`, `argv[0]` coincide con la imagen de `C` por identidad de fichero (`same_path`/`samefile`, `native_process_snapshot.py:59-73`), y `argv[4]` coincide con `<bundle_root>\app.pyz` por identidad de fichero (y SHA-256 del manifiesto).
  3. **Doble validación anti-TOCTOU**: antes y después de leer ficheros y `argv`, se revalida que el socket sigue `ESTABLISHED` con propietario único `C`, que ambos handles siguen activos con idénticos `(pid, creation_time_utc)` y que `ppid(C) == P` con `T_P <= T_C`.
  4. **Identidad `SealedCaller(launcher_pid=P, launcher_created_utc=T_P, pe_sha256)`**: permite que `reserve` (`C1`) y `commit` (`C2`) procedan de hijos `--lifecycle-child` distintos del mismo launcher `P`, rechazando a otro launcher `P2` con el mismo lease (`403 sealed_launcher_required`).
  5. **Modelo de confianza explícito y política Linux**: en Windows, el daemon, MCP y cualquier script local corren bajo el mismo usuario; este control bloquea a todo caller no sellado (HTTP público, scripts, `.venv-mcp`, Python directo, segundo launcher), asumiendo —igual que `linux_launcher.py:28-29`— que no existe frontera kernel contra un proceso hostil del mismo usuario capaz de depurar el PE o falsificar `UpdateProcThreadAttribute(PROC_THREAD_ATTRIBUTE_PARENT_PROCESS)`. En Linux (`os.name != "nt"`, `linux_launcher.py:1-29`), sin PE nativo, producción exige que el bundle `linux_launcher.load_verified_bundle` esté instalado y verifica por identidad de fichero + `cmdline` que `C` es el intérprete aprobado ejecutando `-I -S -c` del host sellado y su padre `P` corresponde al relay del bundle verificado (o rechaza fail-closed con `sealed_launcher_required` si falta). Tests inyectan `peer_accreditor` (fail-closed por defecto).

#### 4.2 Acreditación de raíz y presupuesto de build lock para MCP y CLI (S-P8)

Para cubrir tanto MCP (`dayz_test_tool.py:571-577`) como CLI (`secure_launcher.py:241-248`, sin modificar `secure_launcher.py`) en el punto común `native_launcher_transaction.py:900-910`:
- Resuelve la raíz física acreditada `expected_root = server_cli.shared_root()` (normalizada vía `GetFinalPathNameByHandleW`/`realpath`) y el presupuesto `expected_wait_s = server_cli.build_lock_wait_s()` de la instancia.
- Si la petición CLI omite `shared_lock_root` o `build_lock_wait_s` (que el worker Windows sin `LOCALAPPDATA` en `launcher.cpp:696-704` no puede derivar), los inyecta desde la política de instancia y recalcula la forma canónica antes de sellar el frame.
- Si la petición suministra `shared_lock_root` o `build_lock_wait_s`, exige que `shared_lock_root` resuelva a la **misma identidad física de directorio** que `expected_root` (detectando divergencias de virtualización MSIX) y `build_lock_wait_s <= expected_wait_s`; si diverge, rechaza fail-closed antes de adquirir lease.
- Además, el daemon valida en `start_phase="reserve"` que `shared_lock_root` del sobre resuelve por identidad física (`samefile`/`GetFinalPathNameByHandleW`) a su propio `server_cli.shared_root()` y que `build_lock_wait_s` no excede su política (`403 shared_lock_root_mismatch`).

---

### 5. Extensiones `client` y `offline` con `run_id` y `build=True` (T6)

Cuando `payload["build"] is True` y `payload.get("run_id") is not None` (`dayz_test_worker.py:1795-1956`): (1) **no** se envía `reserve` ni se crea fila `STARTING` (el run ya ocupa la caja, `R1-H9B`); (2) ejecuta el bloque completo de `async_shared_build_lock` (con sondeo de byte 1 y blindaje cooperativo de `ADDON_BUILDER`), traduciendo `BuildLockBusy` → `build_busy` y `BuildLockCancelled` → `operation_cancelled` (`R2-H7`); (3) si el build falla o se cancela antes de `_start(..., existing_run_id=run_id)`, `created_run_id` sigue siendo `None` (`:1907,1997-1998`), preservando intactos los procesos previos — incluido cuando el grant real (`loopback.py:10444`, `_adopt_on_grant`) auto-adoptó un `RUNNING_IDLE` antes del build.

---

### 6. Puerta de aceptación y criterios verificables (S-P9, R1-Hn, R2-Hn, S-Pn)

**Ajustes explícitos en `tools/tests/test_g5_r9_locks.py` (S-P9)**: al anteponer `start_phase="reserve"` en creadores con `build=True`, se actualizan: (a) `test_contender_waits_for_a_fifteen_second_holder_then_builds` (`:278-281`), donde `broker.requests[0]` pasa a ser `LIFECYCLE_CLI(start/reserve)` y se afirma que `ADDON_BUILDER` es el primer frame de build y nunca precede a `finished.is_set()`; (b) `test_cancel_during_lock_wait_does_not_dispatch_the_builder` (`:355-376`), sustituyendo `assertFalse(broker.requests)` por aserciones de que solo hubo `reserve` + limpieza `stop`, con **0 `ADDON_BUILDER`** y **0 `commit`**; (c) el doble `_Broker` de `:283-354` responde `STARTING/reserved` a `reserve` y `EXITED` a `stop`, conservando `build_busy` y 0 `ADDON_BUILDER`. También se actualiza `test_lease_work_idle.py:718` (`plans/2026-11-27-cola-caja-comun.md:43`). Se descartan `R1-H1` y los tests de hilo/lock del daemon (`DRAINING_LOCK`, `build_finished`/`build_settled`, `_signal_build_done`).

Todos los tests de lifecycle corren con spawns simulados (`FakeLauncher`/`FakeGuard`), `DAYZ_MCP_SHARED_ROOT` temporal y reloj inyectado; la acreditación Windows añade una prueba real de broker con sustitutos inocuos de builder y spawn.

| Hallazgo / Regla | Criterio verificable y test |
| :--- | :--- |
| **S-P1, R1-H3** | `test_sp1_wire_envelope_old_parser_reject_and_pure_retry`: (A) sobre `start_phase="reserve"` rechazado con `400 invalid_start_request` y 0 spawns por el parser antiguo (`39244a9`); (B) `spawn_request` + `launch_request_sha256` idénticos entre `reserve` y `commit`; (C) reintento exacto de `reserve` (respuesta perdida) devuelve `STARTING/reserved` sin mover `last_work_at`, sin renovar lease, sin `client_dumps.note_launch` y sin mover `starting_deadline`; (D) `commit` duplicado y `commit` de generación previa rechazados/observados sin doble spawn. |
| **S-P2, R1-H7, R2-H5** | `test_sp2_windows_real_broker_accreditation_and_msix`: sobre HTTP + broker real (`launcher.cpp:1701`, sustitutos inocuos de builder/spawn) en host y vista MSIX: (A) `reserve` (`C1`) y `commit` (`C2`) desde dos hijos `--lifecycle-child` distintos del mismo launcher pasan; (B) otro launcher con el mismo lease, HTTP público, `runtime\python.exe` directo, redirector `.venv`, PID reutilizado, peer desaparecido e imagen ambigua reciben `403 sealed_launcher_required` con **0 filas, 0 spawns, 0 renovación de lease y 0 dump**; (C) política Linux verificada con bundle instalado y fail-closed sin bundle. |
| **S-P3, R1-H8B** | `test_sp3_t2_budget_committed_guard_post_popen_and_late_udp`: (A) `starting_deadline` fijado una vez con política (`lock_wait + build + spawn + udp <= 11700 s`); (B) último guard pre-`Popen` usa `claim_dispatch` sin reautorizar y rechaza en expiración con 0 spawns; (C) vencimiento durante `Popen`/snapshot cierra por identidad (`EXITED`/`UNRECONCILED`, nunca `RUNNING`); (D) `starting_remaining_s <= 0` antes de `ack` detiene sin `ack`; (E) respuesta UDP tardía al volver `await broker.invoke()` tras `deadline` devuelve timeout (`starting_timeout`/`readiness_timeout`) y detiene el run. |
| **S-P4, R1-H8A*, R2-H1*** | `test_sp4_build_lock_held_on_coop_cancel_and_abrupt_worker_death`: (A) cancelación cooperativa durante `ADDON_BUILDER` mantiene staging y byte 0 hasta que el broker drena el builder (barrera); (B) muerte abrupta del worker mientras `AddonBuilder` sigue vivo mantiene el byte 1 en el supervisor hasta `active_zero`, bloqueando a un segundo contendiente; (C) stop/timeout en `RESERVED` responde `EXITED` de inmediato (sin `launch_cancel_pending`) y el chequeo post-lock del worker impide despachar `ADDON_BUILDER`. |
| **S-P5, R1-H6, R2-H4** | `test_sp5_t4_reserved_frontier_unified_liquidation_restart_and_legacy`: (A) `admin_reconcile --empty` devuelve `409 starting_reserved` en `reserved` viva y usa `_liquidate_reserved_locked` si venció; (B) repetición idempotente de stop/timeout/release/admin sobre `reserved` ya retirada; (C) reinicio real (`daemon._activate_server_coordination`): `reserved` → `EXITED` (`retired_run_ids`), `spawning` sin intent → `UNRECONCILED` (`unreconciled_run_ids`), `spawning` con intent emparejado → `RUNNING` → cerrado por identidad, legacy `starting_phase=None` (con y sin `launch_operation_id`) → `UNRECONCILED`; (D) `begin_release_owner` en vivo sobre legacy `STARTING` sin `launch_operation_id` deja `UNRECONCILED` sin crashear `validate_fault` (`terminal_safe=False`). |
| **S-P6, R1-H5, R2-H2, R2-H3** | `test_sp6_t5_exact_call_ticket_claim_retention_and_fifo_retry`: (A) `F3-sib` a través de `box_admit_start`: llamada sin ticket de sesión A con ticket hermano en FIFO recibe `box_queue_ahead` (sin fallback por sesión); (B) `bind_run` rechaza reasignar claim ya ligado y acuña claim con FIFO vacía (inmediato/CLI); (C) `box_wait_touch(done=True)` no expulsa un claim ligado a run activo; (D) carrera con barrera de pérdida/reemplazo de claim justo antes de `Popen` (0 spawns en `reserved`, liquidación por identidad en `spawning`); (E) refresco >600 s y fallo de escritura en `runs.json`/`launch-intent.json`/`box-queue.json` (incluido reintento tras `EXITED` y avance del siguiente ticket). |
| **S-P7** | `test_sp7_reserve_refusal_preserves_build_clean_pack_only`: con `m1.espera` apareciendo antes de `reserve`, `build_completed=False` hace que el reencolado automático y `queue_offer.retry` conserven `build`/`clean`/`pack_only` (`BOX_TAKEN_BEFORE_LAUNCH`); solo con `build_completed=True` tras `ADDON_BUILDER` + atestación se aplica `BOX_TAKEN_NO_REBUILD`. |
| **S-P8** | `test_sp8_cli_lock_root_budget_msix_and_real_grant_extension`: (A) CLI omitiendo `shared_lock_root`/`build_lock_wait_s` recibe la raíz física y presupuesto acreditados de la instancia en `native_launcher_transaction.py`; (B) raíz distinta o vista MSIX divergente falla fail-closed en cliente y en daemon; (C) extensión `client`/`offline` con `run_id` y `build=True` pasando por el grant real (`_adopt_on_grant` sobre `RUNNING_IDLE`) preserva los procesos si falla el build. |
| **S-P9** | Actualización de `tools/tests/test_g5_r9_locks.py` (`:278`, `:355`, `:283-354`) preservando espera real de lock, `build_busy` y 0 `ADDON_BUILDER` sin lock. |
| **R1-H2, R1-H4, R1-H9, R2-H6, R2-H7** | `test_r1_h2_commit_previous_none_and_m15`, `test_r1_h4_r2_h6_worker_cleanup_attest_order_and_exit_reasons` (`try` único post-reserva, `starting_timeout`, `UNRECONCILED`, `_attest_artifacts_or_raise` + `capture` antes de `commit`), `test_r1_h9_concurrent_starts_and_offline_ext`, `test_r2_h7_extension_build_lock_busy_cancel`. |
| **P-c / F2-pos / F2-neg2 / T6** | `test_pc_real_probe_edges_and_f2_neg2`: (A) probe real con latidos cada 40 s, `renewal_refused="work_idle"` en `t=1800` y grant al siguiente ticket vivo en `t=1880` (`F2-pos`); (B) `purpose="dayz-test"` sin fila caduca (`F2-neg2b`), filas de otro lease no protegen (`F2-neg3`), trabajo autorizado durante probe no rehúsa (`F2-neg1`/`F2-race`), negativos `#391` intactos; (C) `F2-neg2` observado desde un **segundo cliente**: mismo `run_id` en `STARTING/reserved` durante 1900 s, claim refrescado, único spawn al soltar el lock; (D) `preflight` y CLI sellado en verde. |

## Fase 3: una sola cola para la caja física (P-a, P-b)

### 3A. La FIFO compartida es la única autoridad [S3]

Un documento, `box-queue.json`, en `server_cli.shared_root()` (`%LOCALAPPDATA%\DayZ_MCP_shared`).
- Se muta solo bajo `box-queue.lock`, abierto con `server_cli.open_lock_file` (el abridor por plataforma: en Windows impide borrar el lock abierto). `byte_lock.open_lock_file` no vale aquí, porque usa `O_CLOEXEC` y `O_NOFOLLOW`. [S5]
- La espera al lock es acotada.
- Se escribe con `runtime_state.atomic_write_json`, y un fallo de `os.replace` conserva el documento anterior. [S5]

Módulo nuevo `tools/dayz_mcp/shared_box_queue.py`, con funciones puras sobre el documento y una capa fina de E/S.

`_box_queue` deja de ser una cola propia. Altas, refrescos, claims, cancelaciones y purgas van todas al documento compartido bajo el mismo lock, y la RAM del daemon solo guarda el `ticket` propio de cada espera. No hay dos FIFO que puedan discrepar.

Cada entrada tiene:
- `ticket`;
- `kind` (`mcp` o `external`);
- `instance`;
- `holder` (el session id público, o en un externo el `--holder` dado, por defecto `external`);
- `purpose`, obligatorio;
- `owner_pid` y `owner_created`, la creación canónica del proceso según `native_process_guard.snapshot`, no un campo nuevo;
- `state` (`waiting` o `claimed`);
- `run_id`, cuando ya lo hay;
- `created_at` y `touched_at`, en epoch UTC;
- `ttl_s`: 120 en `waiting` y 600 en `claimed`.

Purga [S6]: una entrada vencida por ttl, o cuyo titular salió. El titular salió si su PID no existe (`process_not_found`) o si el PID está vivo con otra creación. Con `identity_unavailable` (por ejemplo AccessDenied), la entrada se queda y la caja sigue ocupada.

Admisión [S3][S4]: toda admisión de un arranque nuevo se decide bajo `box_admission()` (`box_admission.py`), que ya serializa entre instancias. Eso vale para `start_run`, sea por la cola, inmediato o por lifecycle directo. Dentro de esa sección:
- Solo admite el arranque que trae el `ticket` exacto de la cabeza, en `claimed` y sin vencer. Un arranque sin ticket se rechaza si la cola no está vacía: es un `active_run_exists` con `audit_reason="box_queue_ahead"`, sin adelantar a nadie.
- Al admitir, la entrada guarda el `run_id`. Mientras el run vive, la entrada sigue, porque el claim se refresca con el latido existente (`server.py:6551`), que ahora lee la respuesta. Al acabar el run o la llamada, se borra.
- Si el claim se pierde (latido tardío, ttl), la llamada aborta o se vuelve a poner en la cola dentro de su presupuesto original. Nunca lanza con un claim perdido.

`box_occupancy` y `session_status.box`:
- `box.occupied` es True si hay una entrada `claimed` que no es del caller, o la cola no está vacía y el caller no es la cabeza.
- `box.queue` proyecta la FIFO común (instancia, holder, purpose, waiting_s; sin tokens).
- `box.foreign_holder` se proyecta también para un turno externo sin run [S9]: `instance="external"`, `holder`, `purpose` y `run_id=null`. Esto cambia el requisito de `run_id` de `box_holder.py:299` solo para `kind=external`.

Fichero ilegible o de un esquema desconocido [S7]: la caja queda ocupada (`reason="box_queue_unreadable"`), sin reset por edad. Se recupera a mano, como `m1.espera`: la negativa nombra el fichero, y `admin_cli` (TTY, motivo y confirmación, la ruta que ya existe) lo rehace vacío y deja audit. Un `takeover` tampoco desaloja nada con la cola ilegible: se rechaza antes de `execute_dayz_test_stop` (`server.py:7920`).

### 3B. `python -m dayz_mcp.box_turn`: solo `status` y `run` [S8]

Funciona sin cliente MCP, sin keyfile y sin arrancar daemon.

- `status --json`: devuelve `occupied`, `reason`, `holder` y `queue`. Usa las mismas sondas de solo lectura (DayZ por nombre y por UDP, `m1.espera`, la cola común). Un puerto TCP que solo escucha no cuenta. Un escaneo indeterminado da `occupied`.
- `run --purpose TEXTO [--holder NOMBRE] [--wait-s N] -- COMANDO...`:
  - se pone en la cola común y espera a ser cabeza con la caja libre (sin DayZ vivo, sin `m1.espera` y sin otra `claimed`);
  - pasa a `claimed`, lanza el comando en primer plano, refresca el claim mientras el comando viva y suelta en un `finally`;
  - el comando tiene que durar toda la partida: para un DayZ lanzado por WMI, el comando es un script que espera, por handle, a que salga ese PID tras comprobar su identidad.
- Salida: el comando sale con su propio código y `box_turn` lo devuelve tal cual. Antes de lanzarlo, `box_turn` sale con 2 (argumentos), 75 (no llegó el turno en `--wait-s`) o 70 (cola ilegible o escaneo indeterminado). Para distinguir un 75 propio de uno del comando [S9], `box_turn` escribe al final una línea JSON en stderr: `{"box_turn": "ran" | "wait_expired" | "bad_args" | "unreadable", "exit": N}`.

### Criterios de la fase 3

Tests con un `shared_root` temporal y, donde se dice, procesos Windows reales independientes (no dos coordinadores en el mismo proceso [S5]), con los spawns de DayZ simulados:

- F3-pos1 [S3]: con un run vivo en la instancia 1, se ponen en cola B (instancia 2) y C (instancia 1). Al acabar el run, un arranque inmediato sin ticket intenta colarse en el hueco y es rechazado con `box_queue_ahead`. Entra B, y C cuando B suelta.
- F3-pos1b [S3]: si falla la escritura del alta de C y C lo reintenta, el orden queda B y luego C, sin duplicados.
- F3-pos2 [S6]: titular con PID y creación que coinciden: la entrada se queda. Proceso muerto: se purga. PID vivo con otra creación: se purga. AccessDenied: se queda y la caja sigue ocupada.
- F3-pos3 [S9]: con un run MCP vivo, `box_turn run --purpose t --holder hb -- python -c "espera"` espera. Al acabar el run, corre. Mientras corre, sin ningún DayZ, `session_status` de otra instancia da `occupied` con `foreign_holder.holder="hb"` y `purpose="t"`, y su `dayz_test_run` con `on_busy="queue"` espera. Al salir el comando, la caja queda libre.
- F3-pos4: con un socket TCP escuchando y sin DayZ, `box_turn status --json` da `occupied: false`. Con `m1.espera` o con un escaneo indeterminado, `occupied: true`.
- F3-pos5 [S5]: dos procesos daemon de instancias distintas con el mismo root temporal: el segundo `on_busy="queue"` espera detrás del run del primero y no lanza mientras dure. Hay contención del lock, un intento de borrar el lock abierto que falla, y un fallo de `os.replace` que deja el documento anterior. Todas las esperas son acotadas.
- F3-claim [S4]: el claim en el borde 599/600 s. Con un latido tardío A pierde el claim durante el build, B coge y suelta, A se reanuda: A tiene cero spawns y se vuelve a poner en la cola o aborta.
- F3-sib [S4][S6]: un ticket hermano de la misma sesión no reclama ni suelta el de otro. Otra sesión del mismo daemon (mismo PID) tampoco.
- F3-neg1 [S7]: un fichero truncado reciente, uno antiguo, uno de versión desconocida y uno con titular activo: en todos `occupied` con `box_queue_unreadable`, cero spawns y cero desalojos, también con `takeover=true`.
- F3-neg3: `box_turn run` sin `--purpose` o con él vacío sale con 2, no escribe nada y deja la línea `bad_args`.
- F3-neg4 [S8]: si `box_turn run` muere a la fuerza, su entrada se purga por titular salido. Si deja un DayZ hijo vivo, la caja sigue ocupada por la sonda de DayZ hasta que el hijo salga.
- F3-exit [S9]: un comando que sale con 75 da exit 75 y la línea `ran`. Una espera agotada da 75 y `wait_expired`.
- F3-reg: siguen en verde la suite de la cola local (`on_busy`, reencolado, `m1.espera`) y la de `box_admission`.

Prueba en el PC (después del merge, sin tocar lo ajeno):
- `box_turn status --json` con un arnés de Grok Bot abierto da libre.
- Un `box_turn run` corto desde una sesión de agente comprueba que el clasificador del PC no lo para.
- Con la caja ocupada por LIVE, un `box_turn run` espera y entra después.

### Docs (en la PR de 3)

- La regla de bolsillo de #466 añade: «fuera del MCP, `python -m dayz_mcp.box_turn run --purpose ... -- ...`».
- `tools/README-mcp.md` junto a la línea 439.
- CHANGELOG.

## Orden y reparto

1. Fase 3A (Grok implementa en el PC, revisa Sol).
2. Fase 2 v3: R22 de Sol sobre su sección y luego el mismo reparto.
3. Fase 3B, con el mismo reparto.
4. Texto para Guillermo para LFPG, dsbx y Grok Bot (envolver con `box_turn run`, un turno por partida), tras la prueba en el PC.
