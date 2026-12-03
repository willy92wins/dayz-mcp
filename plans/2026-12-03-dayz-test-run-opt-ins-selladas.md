# Plan técnico — opt-ins sellados de `dayz_test_run` (`0816`, `64b9`, `2acc`)

**Fecha:** 2026-12-03  
**Estado:** aprobado con enmiendas (2026-12-03; las enmiendas, al final, mandan sobre el texto)  
**Base de las citas `ruta:línea`:** origin/main 3ba64cb7 (la PR 499, posterior, mueve las de `server.py`)  
**Aplica a:** `dayz_test_run` (fichas `fb-20261202-151343-0816`, `fb-20261202-151343-64b9`, `fb-20261202-151343-2acc`), los 4 módulos Python sellados afectados de `tools/packaged-modules.lock.json` y ampliación de D-16 (`plans/2026-07-15-agent-session-coordination-retail-lifecycle-delta.md` §3) solo para servidor retail  
**No cambia:** la cuarentena retail (`DayZ_BE.exe`, `DayZ_x64.exe`), cliente nunca retail, `tools/native-launchers/dayz-test-v1/src/launcher.cpp`, `daemon_contract.py`, `server_cli.py`, ni los bytes canónicos o respuestas actuales con valores por defecto; no se crea ninguna tool MCP nueva

- `[EXACT]` **Regla del dueño:** «No añadas tools nuevas si una existente se puede ampliar; nada de tools para un solo caso o un solo mod; lo propio de un mod va en datos (adaptador JSON)».
- `[EXACT]` **Decisión del dueño para `2acc` (02/12/2026, 23:23:36Z):** «Sí, solo servidor». `dayz_test_run` gana opción de servidor retail (`DayZServer_x64.exe`) solo en proyectos habilitados en política, tras la prueba real de D-16 §3.1; nunca cliente.
- `[DESIGN]` **Un solo resellado y compatibilidad de peticiones:** las tres fichas se agrupan en una única versión de petición sellada (`version: 4`, `_REQUEST_KEYS_V4`, `(nuevo)`) para resellar `dayz-test-v1` una sola vez. La versión se decide al final con la petición completa (`dayz_test_tool.py:529-568`, `dayz_test_request.py:780`): si los tres opt-ins quedan en su valor por defecto (`storage_policy="rotate"`, `no_bridge=False`, `server_executable="diag"`), la petición canónica se emite exactamente en v1/v2/v3 sin claves nuevas y con el mismo `sha256`; si alguno está activo, se emite `version: 4` conservando todos los campos de v2/v3 (`project_mod_override`, `mod_dir`, `connect_host`, `server_only_mods`). Toda validación de opt-ins —incluida la política sellada del proyecto y las capacidades del daemon— corre **antes** de la cola FIFO y de `takeover=True` (`server.py:8383-8395, 8774`).

---

## 1. Ficha `fb-20261202-151343-0816` — `storage_policy="keep"`

### 1.1 Criterios de aceptación, esquema y tests

- `[EXACT]` Criterio 1 (EXCLUIDO): «Dos runs seguidos con `storage_instance=11` y modsets distintos escriben los dos en `<mission>\storage_11`, y el segundo devuelve `storage_rotated=false` (mtime de `storage_11/data/*.bin` posterior al primer run; no se crea ningún backup).» **Motivo de exclusión:** `instanceId` vive en `_server\serverDZ.cfg` del proyecto; elegirlo por run obligaría al lanzador sellado a generar y auditar un `serverDZ.cfg` temporal por run.
- `[EXACT]` Criterio 2: «`storage_policy="keep"` con un modset distinto deja `storage_1` sin rotar y lo dice en el resultado.»
- `[EXACT]` Criterio 3: «Un valor fuera del rango de la política se rechaza con un `error_code` nombrado.» (Aplicado al dominio cerrado de `storage_policy`).
- `[EXACT]` Criterio 4: «Sin el parámetro, el comportamiento de rotación de hoy no cambia (test de regresión).»

`[DESIGN]` **Esquema nuevo:**
- **MCP público (`dayz_test_run`):** `storage_policy: StrictStr = "rotate"` (`"rotate" | "keep"`, `(nuevo)`). Dos niveles de rechazo:
  1. **Esquema FastMCP (`StrictStr`, `server.py:8335-8366`):** tipos distintos de string (`11`, `True`, `None`) fallan con el error de esquema estándar antes de entrar en la tool.
  2. **Tool MCP y parser sellado:** un string fuera de `{"rotate", "keep"}` (`"none"`, `""`) falla antes de cola/takeover con `bad_dayz_test_request:storage_policy_invalid` `(nuevo)`. En JSON crudo directo al parser (`dayz_test_request.py`), los tipos no string también devuelven `storage_policy_invalid`.
- **Petición sellada v4 (`dayz_test_request.py`):** clave opcional `storage_policy` solo cuando es `"keep"` (omite la clave y mantiene v1/v2/v3 si es `"rotate"`). En `core` hacia `/lifecycle/start`, `dayz_test_worker.py` añade `"storage_policy": "keep"` solo cuando aplica (así `launch_request_sha256` no cambia por defecto).
- **Reglas de `prepare_storage(..., policy="keep")` y sello en disco (`dayz_test_storage.py`):** siempre ejecuta primero la recuperación de journals y validación de tipos de nodo (`:1363-1393`, fail-closed con `storage_recovery_required`). Luego aplica las 4 filas:
  1. **Sin `storage_1` todavía (`storage_present=False`):** publica `storage_1.modset.json` con `seal` (`_publish_marker`, `:746`), no rota (`decision=DECISION_SEAL_ONLY`, `reason="storage_absent"`), `storage_reset_notice=None`.
  2. **`storage_1` presente y sello válido igual (`marker.seal == seal`):** no rota ni invalida el marcador (`decision=DECISION_REUSE`, `reason="seal_matches"`), `storage_reset_notice=None` (la respuesta sigue indicando `storage_policy: "keep"`).
  3. **`storage_1` presente y sello ausente o ilegible:** no rota ni escribe sello válido (`decision=DECISION_KEEP`, `(nuevo)`, `reason="kept_without_valid_seal"`), devuelve `KEEP_NOTICE = "storage_kept_by_policy"` `(nuevo)`. El siguiente run por defecto rotará (`marker_absent` / `marker_unreadable`, `:322-325`).
  4. **`storage_1` presente y sello válido distinto (`marker.seal != seal`):** no rota `storage_1` ni crea backups, y **invalida el sello** reemplazando atómicamente `storage_1.modset.json` (`_publish_payload`, `:722`) por un marcador contaminado (`{"schema_version":1,"algorithm":"sha256","project":<p>,"seal":null,"tainted_by_keep":true,"previous_seal":<old>,"kept_seal":<new>}`, `(nuevo)`). `read_marker` (`:483-502`) lo clasifica como `MARKER_PRESENT_INVALID` (también en daemons antiguos tras rollback), así que `should_rotate` (`:324-325`) rotará el siguiente run por defecto **sea cual sea su modset, incluido el del sello anterior**. Devuelve `decision=DECISION_KEEP`, `reason="kept_seal_mismatch"`, `storage_reset_notice=KEEP_NOTICE`.
- **Manifiesto `runs.json` y compatibilidad de rollback (`process_lifecycle.py`):** `_validate_storage_rotation` (`:347-360`) rechaza `storage_rotated=False` con aviso no nulo y una sola fila inválida tumba `RunManifestStore._load` (`:2230-2253`) con `invalid_run_manifest`, incluso en `EXITED`. Por eso `RunRecord` y `storage_observations` (`:284-341`) mantienen las tres claves existentes en `storage_rotated: false`, `storage_backup: null`, `storage_reset_notice: null`, y guardan `KEEP_NOTICE` en una clave propia opcional `storage_keep_notice: str | None = None` `(nuevo)` (solo válida si `storage_rotated is False`, `storage_backup is None` y `storage_reset_notice is None`). `RunRecord.from_payload` (`:1868-1895`) ignora claves desconocidas, así que un daemon anterior lee la fila sin error. Además, `RunRecord.to_payload()` `(nuevo)` sustituye a `dataclasses.asdict(run)` en persistencia (`:2261`), proyección de estado (`:3139`), clonado (`:2255`), reparación (`:10948, 10973`) y guarda Steam (`:5694, 5724`), omitiendo las claves nuevas cuando tienen valor por defecto (`None`/`False`).
- **Respuesta (`dayz_test_tool.py`):** `_decode_storage_observation` (`:2957-2978`) lee `storage_keep_notice` cuando `storage_rotated is False` y publica `storage_rotated: false`, `storage_backup: null`, `storage_reset_notice: "storage_kept_by_policy"` (o `null` en las filas 1–2) y `storage_policy: "keep"`. Con `"rotate"`, sin cambios.
- **Códigos de error:** `bad_dayz_test_request:storage_policy_invalid` `(nuevo)`; `bad_dayz_test_request:storage_policy_requires_new_run` `(nuevo, si storage_policy="keep" con mode="client", kill=True o run_id no nulo)`; `daemon_opt_in_unsupported` `(nuevo, si el daemon vivo no anuncia "storage_policy_keep" en lifecycle_capabilities)`; `storage_recovery_required` (`[EXACT]` existente).

`[DESIGN]` **Fichero de test propuesto `(nuevo)`:** `tools/tests/test_storage_policy.py`
- Positivos y 4 filas (C2): probar las 4 filas de `prepare_storage(..., policy="keep")` (sin `storage_1`, sello igual, sello ausente/ilegible, sello distinto con marcador contaminado); secuencia **A (`rotate`) → B (`keep`, modset distinto) → A (`rotate`)**, comprobando que la segunda A rota `storage_1`; flujo con `build=true` (reserva → commit en `process_lifecycle`) comprueba journal y publica `storage_keep_notice`; flujo completo hasta `dayz_test_tool` publica `storage_rotated=False`, `storage_reset_notice="storage_kept_by_policy"`, `storage_policy="keep"` y audita `lifecycle_storage_kept` `(nuevo)`.
- Compatibilidad de manifiesto y huella: fixture copiando las reglas actuales de `_validate_storage_rotation` (`:347-360`) y `RunRecord.from_payload` (`:1868-1895`) lee filas `RUNNING` y `EXITED` de un run con `keep` sin fallo; un run por defecto omite `storage_keep_notice` en `_projected_run` (`:3138`) y conserva el `run_record_sha256` de `repair_recovery_fault` (`:10971`).
- Negativos (C3) por la tool MCP y por parser: en `dayz_test_run`, `"none"` y `""` → `storage_policy_invalid`, `11`/`True`/`None` → error de esquema FastMCP (y `storage_policy_invalid` en `parse_dayz_test_request`); `mode="client"`/`kill=True`/`run_id` → `storage_policy_requires_new_run` antes de cola/takeover (sin parar run ajeno); journal roto → `storage_recovery_required`; daemon sin `"storage_policy_keep"` → `daemon_opt_in_unsupported`.
- Regresión, invariancia y v4 (C4): `storage_policy` omitido o `"rotate"` produce el mismo `canonical_bytes` y `sha256` que hoy; `keep` + `project_mod_override=True` y `keep` + `mod_dir` emiten `version: 4` sin perder ninguno de los dos campos.

### 1.2 Corte mínimo

- **Requisito previo en `main` (PR 0, sin módulos sellados; hecho en la rama `buzon/rb-rotation-build`, con su test `tools/tests/test_reserved_commit_rotates_storage.py`):** `tools/dayz_mcp/process_lifecycle.py:4451-4460, 5904, 6335` — hoy `_rotation_applies(existing, launch_role)` devuelve `False` en `build=true` porque `existing` es la fila `STARTING` (`starting_phase="reserved"`) creada en `_persist_reserved_row` (`:5757-5772`). Pasar `reserved_commit` (`:5904`) a `_rotation_applies` para que el `commit` de una fila reservada cuente como run nueva y ejecute `_rotate_storage_for_launch` (`:6335`).
- **Sellados que cambian:**
  - `tools/dayz_mcp/dayz_test_request.py:15-161, 525-537, 576-581, 690-818`: añadir `_REQUEST_KEYS_V4`, `_CANONICAL_KEYSETS` v4, incluir `version == 4` en la lectura de `project_mod_override` (`:576`), decidir `version` al final (`:780`), razones `storage_policy_invalid` y `storage_policy_requires_new_run`, validación y emisión omitida cuando es `"rotate"`.
  - `tools/dayz_mcp/dayz_test_worker.py:737-743`: incluir `core["storage_policy"] = "keep"` antes de `launch_request_sha256` cuando `run_id is None` y `role in {"server", "offline"}`.
  - `tools/dayz_mcp/dayz_test_storage.py:1-27, 722-751, 1346-1424`: añadir `KEEP_NOTICE = "storage_kept_by_policy"` `(nuevo)`, `DECISION_KEEP = "keep"` `(nuevo)` y `policy: str = "rotate"` en `prepare_storage` con las 4 filas y la invalidación atómica del marcador en caso de sello distinto.
- **No sellados que cambian:**
  - `tools/dayz_mcp/process_lifecycle.py:262-360, 1842-1966, 2254-2267, 3138-3142, 4462-4585, 4700-4744, 5694, 5724, 10948, 10971-10978, 11363-11414`: aceptar `storage_policy` en `_parse_start_request`, pasarlo a `prepare_storage`, añadir `storage_keep_notice` y `RunRecord.to_payload()` `(nuevo)`, saltar `_pending_completed_rotation` cuando `storage_policy == "keep"`, auditar `lifecycle_storage_kept` y anunciar `lifecycle_capabilities` `(nuevo)` en `status()`/`public_status()`.
  - `tools/dayz_mcp/dayz_test_tool.py:469-590, 2801-2931, 2957-2978, 3178-3250, 3524-3638`: aceptar `storage_policy`, decidir `document["version"]` al final de `_compose` (`:549-568`), comprobar `lifecycle_capabilities` (`daemon_opt_in_unsupported`), decodificar `storage_keep_notice` en `_decode_storage_observation` y exponer `storage_policy: "keep"`.
  - `tools/dayz_mcp/server.py:706, 8162-8478, 15240`: parámetro `storage_policy: StrictStr = "rotate"`, validación completa previa a cola FIFO y takeover (`:8383-8395`) y descripción.

### 1.3 Fuera de alcance y daño residual

- **Fuera:** `storage_instance=<int>`, generación de `serverDZ.cfg` por run, limpieza automática de persistencia corrupta.
- **Daño residual:** con `storage_policy="keep"`, si el modset cambió de forma incompatible con `storage_1`, DayZ puede fallar al cargar persistencia (`Failed to read modstorage` / `Scripted variables corrupted`, `dayz_test_storage.py:1-27`). El riesgo pasa explícitamente al llamante; al volver al valor por defecto (`"rotate"`), el marcador contaminado por `keep` disparará la rotación segura en el siguiente arranque sea cual sea su modset.

### 1.4 Tests existentes que tocan estos módulos

- `tools/tests/test_dayz_test_request.py`, `tools/tests/test_dayz_test_worker.py`, `tools/tests/test_dayz_test_storage.py`, `tools/tests/test_process_lifecycle.py`, `tools/tests/test_dayz_test_tool.py`, `tools/tests/test_mcp_server.py`.

---

## 2. Ficha `fb-20261202-151343-64b9` — `no_bridge=true`

### 2.1 Criterios de aceptación, esquema y tests

- `[EXACT]` Criterio 1: «`dayz_test_run(..., no_bridge=true)` arranca un servidor cuya línea de comandos no contiene `@DayZ_MCP` en `-mod` ni en `-serverMod` (lo prueba el manifest del run).»
- `[EXACT]` Criterio 2: «El script log del run no tiene líneas del puente MCP (ningún poll a `:8765`).»
- `[EXACT]` Criterio 3: «`bridge_status`/`action_*` sobre ese `run_id` devuelven un `error_code` nombrado, no un timeout.»
- `[EXACT]` Criterio 4: «Sin el flag, el comportamiento de hoy no cambia.»

`[DESIGN]` **Esquema nuevo:**
- **MCP público (`dayz_test_run`):** `no_bridge: StrictBool = False` `(nuevo)`. Tipos no booleanos (`"true"`, `1`) los rechaza el esquema FastMCP antes de la tool; en JSON crudo el parser sellado devuelve `flag_not_boolean`.
- **Petición sellada v4 (`dayz_test_request.py`):** clave opcional `no_bridge: true` (omitida si es `False`, mantiene v1/v2/v3). En `core` hacia `/lifecycle/start`, `dayz_test_worker.py` añade `"no_bridge": True` solo cuando es `True`.
- **Prueba real en el manifiesto (`runs.json` y `/lifecycle/status`):** `ProcessRecord` (`process_lifecycle.py:1801`) solo guarda PID, rol y huellas, no la línea de órdenes. Para probar el Criterio 1 sin repetir lo pedido, `RunRecord` añade `no_bridge: bool = False` `(nuevo)` y `launched_mod_args: dict[str, list[str]] | None = None` `(nuevo)` (`{"mod": [...], "server_mod": [...]}` con los basenames extraídos del `parsed["argv"]` real pasado a `self.launcher(...)` en `process_lifecycle.py:6492`, vía helper junto a `parse_dayz_launch_argv`, `:421-454`, sin rutas absolutas). `RunRecord.to_payload()` `(nuevo)` omite ambas claves cuando están en su valor por defecto (`False` / `None`), así que ni `_projected_run` (`:3138`) ni `repair_recovery_fault` (`:10971`) cambian para runs normales, y `RunRecord.from_payload` en un daemon antiguo las ignora.
- **Respuesta (`dayz_test_tool.py`):** con `no_bridge=True`, incluye `no_bridge: true`, `bridge_ready: null`, `extra_mods_defaulted: []` y `server_boot`. Con `no_bridge=False`, sin cambios.
- **Estado, errores y orden en `action_*`:**
  - `bad_dayz_test_request:flag_not_boolean` (`[EXACT]` existente en parser crudo).
  - `bad_dayz_test_request:no_bridge_requires_server` `(nuevo)` si `no_bridge=True` y `mode != "server"`.
  - `bad_dayz_test_request:no_bridge_conflicts_with_bridge_mod` `(nuevo)` si `no_bridge=True` y `project == "DayZ_MCP"` o algún mod de `base_mods`/`extra_mods`/`server_mods`/`server_only_mods`/`mod_dir` nombra `@DayZ_MCP`/`DayZ_MCP`.
  - `daemon_opt_in_unsupported` `(nuevo)` si el daemon vivo no anuncia `"no_bridge"` en `lifecycle_capabilities`.
  - `bridge_disabled` `(nuevo, HTTP 409 en loopback.py y motivo en bridge_readiness.READY_REASONS)`:
    - **Orden estricto en mutaciones (`action_use`, `action_hold`, `world_spawn`, etc.):** (1) validación de argumentos; (2) comprobación de lease (`lease_required` sigue siendo la primera en `loopback.py:5808-5825`); (3) `bridge_disabled` va **antes** que cualquier comprobación de capacidades (`target_not_supported`, `door_not_supported`, `component_not_supported`, `hold_not_supported`, `bridge_capability_missing`). Para ello, en `action_use` (`server.py:14816-14824`, `action_hold.py:169`) y `action_hold` (`server.py:14901-14911`), si `status.get("no_bridge") is True` se omite el pre-check local de `announced` y la llamada pasa a `/enqueue`, donde el daemon verifica el lease primero (`:5808`) y `_enqueue_fence_target` (`:5453`, antes de `:6371-6378`) responde `409 bridge_disabled` → `ToolError("bridge_disabled")`.
    - Lecturas bridge (`query_all_players`, `server_perf`, etc.): fail-fast con `{ok: false, error: "game_not_ready:reason=bridge_disabled", code: "not_ready", reason: "bridge_disabled"}`.
    - `wait_for(players_at_least | players_at_most | entity_state)`: aborta en la primera sonda con `ToolError("game_not_ready:reason=bridge_disabled")` (no está en `_WAIT_FOR_RETRYABLE_NOT_READY`, `server.py:926-933`).
    - `bridge_status()`: responde al instante con `ready: {ready: false, reason: "bridge_disabled", next_step: "dayz_test_stop"}` y `error_code: "bridge_disabled"` (campo añadido solo cuando hay run `no_bridge` activo).
    - `logs_since`, `wait_for(log_matches)`, `wait_for(file_matches)`, `session_status`, `dayz_test_stop`, `dayz_test_close` siguen operativos.
  - **Preparación sin puente y vida tras espera (`dayz_test_tool.py`):** tras `_collect_server_boot` (`:2807-2817`), volver a consultar `await runtime.lifecycle_status()` y recalcular `server_alive` con `_liveness_from_status` (no usar la lectura previa de `:2768-2769`). Si `server_alive is False` —aunque `server_boot.complete` sea `True`— se ejecuta stop sellado y devuelve `status: "failed"`, `error_code: "server_exited_during_boot"` `(nuevo)`. Si `server_alive is True` pero `server_boot.complete` es `False` o `termination_countdown` es `True` dentro de `min(server_wait_s, 120)` s, stop sellado y `error_code: "server_boot_timeout"` `(nuevo)`. `"compile_error"` (`:2828-2858`) mantiene prioridad.

`[DESIGN]` **Fichero de test propuesto `(nuevo)`:** `tools/tests/test_no_bridge.py`
- Positivos y manifiesto (C1, C2): `build_run_request(..., no_bridge=True)` + `_start_core` producen `-mod=` y `-serverMod=` sin `@DayZ_MCP`; `process_lifecycle.start_run` salta `_prepare_instance` (no escribe `dayz_mcp.json` ni `profile=test`), guarda `no_bridge=True` y `launched_mod_args` extraído del `argv` pasado a `self.launcher` sin `@DayZ_MCP`; lector legado tolera la fila; run por defecto omite `no_bridge` y `launched_mod_args` en `_projected_run` (`:3138`) y `repair_recovery_fault` (`:10971`); `_execute_request` da `status="succeeded"` cuando `server_boot.complete=True` y `server_alive=True` tras la espera.
- Negativos (C3) por la tool MCP: sobre run `no_bridge=True` activo, `action_use(target="hands")` y `action_hold` sin lease → `lease_required`; con lease → `bridge_disabled` (nunca `target_not_supported`/`hold_not_supported` ni timeout); `bridge_status()` → `ready.reason="bridge_disabled"` + `error_code="bridge_disabled"`; `query_all_players` → `game_not_ready:reason=bridge_disabled`; `wait_for(players_at_least)` aborta en 1 sonda; `no_bridge="true"`/`1` en tool → error de esquema FastMCP (`flag_not_boolean` en parser crudo); `mode != "server"` / `project="DayZ_MCP"` / `@DayZ_MCP` en mods → rechazo antes de cola/takeover (sin parar run ajeno); daemon sin `"no_bridge"` → `daemon_opt_in_unsupported`.
- Puerta post-boot: `Mission` cargado (`server_boot.complete=True`) + proceso muerto tras `_collect_server_boot` (`server_alive=False` en la segunda lectura) → `server_exited_during_boot`; `server_boot.complete=False` al vencer `server_wait_s` → `server_boot_timeout` + stop del run.
- Regresión, invariancia y v4 (C4): `no_bridge` omitido o `False` sigue inyectando `@DayZ_MCP` y conserva `sha256` canónico; `no_bridge=True` + `project_mod_override=True` y `no_bridge=True` + `mod_dir` emiten `version: 4` conservando ambos campos.

### 2.2 Corte mínimo

- **Sellados que cambian:**
  - `tools/dayz_mcp/dayz_test_request.py:15-161, 525-581, 690-818`: añadir `no_bridge` a `_REQUEST_KEYS_V4` / `_CANONICAL_KEYSETS`, validar bool estricto, `mode == "server"`, ausencia de `@DayZ_MCP` en todas las listas, `mod_dir` y `policy.mod`, y emitirlo solo cuando es `True`.
  - `tools/dayz_mcp/dayz_test_worker.py:717-743`: propagar `core["no_bridge"] = True` solo cuando `payload.get("no_bridge") is True`.
- **No sellados que cambian:**
  - `tools/dayz_mcp/process_lifecycle.py:421-454, 1842-1966, 2254-2267, 3138-3142, 4700-4744, 6087-6110, 6246-6258, 6492, 6575, 10948, 10971-10978, 11363-11414`: `no_bridge: bool = False`, `launched_mod_args: dict[str, list[str]] | None = None`, `RunRecord.to_payload()`, defensa en profundidad (`role == "server"` y sin `@DayZ_MCP` en `argv`), omisión de `_prepare_instance` y publicación de `"no_bridge"` en `lifecycle_capabilities`.
  - `tools/dayz_mcp/loopback.py:5453-5522, 5808-5825, 6178-6383` y `tools/dayz_mcp/core.py:188-232`: detectar run activo `no_bridge=True` desde `self.lifecycle.manifest`; rechazar en `_enqueue_fence_target` (después de `authorize` y antes de `loopback.py:6371-6378`) con `409 {"error": "bridge_disabled", "run_id": ...}` y publicar `"no_bridge": True` en `status_snapshot`/`build_status`.
  - `tools/dayz_mcp/bridge_readiness.py:29-72, 144-260`: añadir `"bridge_disabled"` a `READY_REASONS` y `_READY_NEXT_TOOLS`, y devolverlo primero cuando `status.get("no_bridge") is True`.
  - `tools/dayz_mcp/dayz_test_tool.py:104, 400-643, 1317-1498, 2768-2945, 3133-3250, 3524-3916`: omitir `@DayZ_MCP` por defecto, `bridge_mod_missing` y `_bridge_contract_refusal`; re-leer `server_alive` tras `_collect_server_boot` y aplicar puerta `server_boot` + `server_alive == True`; comprobar `lifecycle_capabilities`; emitir `no_bridge: true`, `bridge_ready: null`, `extra_mods_defaulted: []`.
  - `tools/dayz_mcp/server.py:706, 3252-3357, 7735-7781, 8162-8478, 14816-14828, 14901-14918, 15240` y `tools/dayz_mcp/bridge_errors.py:56-141`: añadir `no_bridge: StrictBool = False`, validación previa a cola/takeover (`server.py:8383-8395`), saltar pre-check `announced` en `action_use`/`action_hold` si `status.get("no_bridge") is True`, añadir `"bridge_disabled"` a `_REMOTE_ERROR_CODES` y devolver `error_code: "bridge_disabled"` en `bridge_status`.

### 2.3 Fuera de alcance y daño residual

- **Fuera:** `no_bridge` en `mode="all"`/`"client"`/`"offline"`, observabilidad in-game sin bridge (cámara, telemetría, spawns).
- **Daño residual:** sin `@DayZ_MCP`, el MCP solo observa el proceso por OS (`session_status`) y sus logs (`logs_since`, `wait_for(log_matches|file_matches)`). Como `_prepare_instance` no corre, `_launch_intent_for` (`process_lifecycle.py:6682`) no crea launch-intent; si el daemon muriese entre `Popen` y el volcado de `runs.json`, el servidor quedaría como proceso ajeno visible por `orphan_guard`/`box_occupancy` hasta cierre manual.

### 2.4 Tests existentes que tocan estos módulos

- `tools/tests/test_dayz_test_request.py`, `tools/tests/test_dayz_test_worker.py`, `tools/tests/test_process_lifecycle.py`, `tools/tests/test_loopback.py`, `tools/tests/test_dayz_test_tool.py`, `tools/tests/test_server_boot.py`, `tools/tests/test_wait_for.py`, `tools/tests/test_mcp_server.py`.

---

## 3. Ficha `fb-20261202-151343-2acc` — `server_executable="retail"` (ampliación de D-16 §3)

### 3.1 Evidencia de la prueba real (D-16 §3.1)

- `[EXACT]` Medido el 2026-12-03 (00:11–00:13Z, `_inputs/ga294-INFORME.md`, `_inputs/d16-probe.json`): `C:\Program Files (x86)\Steam\steamapps\common\DayZServer\DayZServer_x64.exe` (v1.30.164.423, 24 929 336 B, sha256 `805f4f6361832a37f51d0a1a76ae19ebeaba67a6e8fcebc64846ac54b7c92b2a`) devuelve `identity_complete=true` (`psutil-argv-v2`, 4 campos completos desde la primera lectura y estables 20 s tras abrir puerto con `BEServer_x64.dll` cargada), rechaza 4/4 campos ausentes (`invalid_expected_identity`) y 4/4 falsificaciones (`process_identity_mismatch`), termina exactamente el PID registrado dejando vivo el ajeno, genera 0 hijos, abre UDP a los 11,4–12,1 s y termina de cargar `Mission` a los 20–22 s.
- **Dónde está `_inputs/`:** no está en el repositorio. Son copias del informe y del json de la prueba, que siguen en el PC de Guillermo (`%TEMP%\buzon-hops\ga294-d16\INFORME.md` y `d16-probe.json`, sha256 `449797e1…`). El json saneado entra en la PR 1, como dice el punto siguiente; las citas `_inputs/…` de este plan apuntan a esas copias.
- `[DESIGN]` **Evidencia versionada `(nuevo)`:** `tools/_session_coordination/retail-server-identity-evidence-2026-12-03.json` (nombre elegido para no casar con `.gitignore:57`, `tools/_session_coordination/*probe*.json`, ni con `*preflight*.json` de `:58`). Saneamiento obligatorio antes de commitear: eliminar procesos ajenos del host (`BraveCrashHandler.exe`, `GeminiCrashpadHandler.exe`, `DayZDiag_x64.exe`), rutas personales de usuario y PIDs/puertos/contraseñas efímeros; conservar versión, tamaño, `sha256` del binario, esquema `psutil-argv-v2`, resultados de los 4 negativos por ausencia y 4 por falsificación, aislamiento registrado vs ajeno, conteo de hijos (`0`), tiempos de puerto (11,4–12,1 s) y carga de `Mission` (20–22 s), y observaciones de `BEServer_x64.dll` y `-storage`.

### 3.2 Criterios de aceptación, esquema y tests

- `[EXACT]` Criterio 1: «`dayz_test_run(project="NexoTrain", mode="server", server_executable="retail")` arranca un proceso cuya imagen es `...\DayZServer\DayZServer_x64.exe`; la línea de comandos del PID que devuelve `session_status`/run manifest lo demuestra.» (Nota: `ProcessRecord` en `process_lifecycle.py:1801` guarda `pid` y `executable_sha256`, no la ruta; la ruta de imagen y argumentos del PID se contrastan contra el sistema operativo y su `executable_sha256` contra `runs.json`.)
- `[EXACT]` Criterio 2: «El RPT del run contiene la cabecera de versión del servidor retail, no la de Diag.»
- `[EXACT]` Criterio 3: «Con `mode="all"`/`"client"` o en un proyecto sin habilitar, la petición se rechaza con un `error_code` nombrado (no se ignora en silencio).»
- `[EXACT]` Criterio 4: «Sin el parámetro, el comportamiento queda idéntico al de hoy (test de regresión).»

`[DESIGN]` **Esquema nuevo:**
- **MCP público (`dayz_test_run`):** `server_executable: StrictStr = "diag"` (`"diag" | "retail"`, `(nuevo)`). Dos niveles: tipo distinto de string (`123`) → error de esquema FastMCP antes de la tool; string fuera de `{"diag", "retail"}` (`"be"`, `"client"`) → `bad_dayz_test_request:server_executable_invalid` `(nuevo)` desde la tool antes de cola/takeover (y también en parser crudo para tipos no string).
- **Petición sellada v4 (`dayz_test_request.py`):** clave opcional `server_executable: "retail"` (omitida si es `"diag"`, mantiene v1/v2/v3).
- **Política del proyecto (`launcher-policy.json` → `request-policy.json` y `worker-runtime.json`):**
  - En `launcher-policy.json`: `"allow_retail_server": false` (bool opcional, `false` por defecto) y `"retail_server_executable"` (ruta absoluta acabada en `DayZServer_x64.exe`, obligatoria si `allow_retail_server: true` y prohibida si `false`).
  - En `request-policy.json`: se sella `"allow_retail_server": true` únicamente en proyectos habilitados (ausente si es `false`, para no alterar bytes de proyectos sin habilitar). Cubierta por `request_policy_sha256` en `closure-manifest.json`.
  - En `worker-runtime.json`: `"retail_server_executable"` solo si `allow_retail_server: true`. No se añade `DayZServer_x64.exe` a `dayz_tools_paths.external_file_paths` (`:283-287`) porque el PE no lo lanza y no toda máquina tiene `DayZServer`.
- **Validación previa a cola y takeover (`server.py:8383-8395, 8774`):** cuando algún opt-in no está en su valor por defecto, la tool valida la petición completa contra la política sellada (`dayz_test_tool.validate_opt_in_request`, `(nuevo)`, leyendo `load_verified_bundle` sin tocar la caja ni el lease) **antes** de entrar en la cola FIFO y **antes** de que `takeover=True` detenga un run ajeno. Así `retail_server_not_allowed` nunca detiene ningún run.
- **Acreditación obligatoria del lanzador sellado en el daemon (`loopback.py:10865-10910`, `box_reserve.py:22-38, 68-86`):** en `/lifecycle/start` sin sobre de fases (`dayz_test_worker.py:1169-1175`), el daemon antes llegaba a `start_run` solo con el lease. Para cualquier petición cuyo `argv[0]` apunte a `DayZServer_x64.exe` (con o sin sobre de fases), `loopback.py` exige `box_reserve.require_sealed_peer(accreditor, getattr(self, "connection", None))` (`loopback.py:10873-10879`); si devuelve `False`, rechaza con HTTP 403 `{"error": "sealed_launcher_required"}` (ya en `dayz_test_worker.LIFECYCLE_REJECTION_CODES`, `dayz_test_worker.py:69`). Además, `box_reserve` publica un `ContextVar[bool]` de peer sellado verificado `(nuevo)` (cierto tanto para `SealedCaller` como para `True` en dobles de test) que `process_lifecycle._start_run_reserved_holding` (`process_lifecycle.py:5868`) exige al admitir `DayZServer_x64.exe`, rechazando invocaciones directas sin acreditación con `sealed_launcher_required`.
- **Respuesta (`dayz_test_tool.py`):** con `"retail"`, añade `server_executable: "retail"` y `server_boot`. Con `"diag"`, sin cambios.
- **Códigos de error:** `bad_dayz_test_request:server_executable_invalid` `(nuevo)`; `bad_dayz_test_request:retail_server_requires_server_mode` `(nuevo, mode en {"all", "client", "offline"} o kill=True)`; `bad_dayz_test_request:retail_server_not_allowed` `(nuevo, allow_retail_server=False)`; `daemon_opt_in_unsupported` `(nuevo, daemon sin "retail_server" en lifecycle_capabilities)`; en daemon: `sealed_launcher_required` (`[EXACT]` existente, HTTP 403), `executable_not_allowed` (`[EXACT]` existente, añadir a `dayz_test_worker.LIFECYCLE_REJECTION_CODES`, `:57-77`), `retail_manual_lifecycle_required` (`[EXACT]` existente para `DayZ_BE.exe` y `DayZ_x64.exe`).

### 3.3 Ruta canónica, `cwd`, cuarentena y preparación (específicos `2acc`)

- **Ruta canónica de `DayZServer_x64.exe` (`[DESIGN]`, sin `DAYZ_SERVER_PATH`):** el daemon arranca por WMI con el entorno del usuario (una variable puesta en la sesión del cliente no le llega) y no se añade argumento CLI porque `daemon_contract.py` y `server_cli.py` están sellados (`tools/packaged-modules.lock.json:5, 20`). En `process_lifecycle.py:4374-4406`, `_retail_server_executable()` `(nuevo)` deriva `DayZServer_x64.exe` exclusivamente por carpeta hermana desde `self.game_path` reutilizando el mapa ya existente (`{"DayZ": "DayZServer", "DayZ Exp": "DayZ Server Exp"}`, `:4374`) → `self.game_path.parent / server_app / "DayZServer_x64.exe"`. Basta para LIVE (`DayZ` → `DayZServer`); si el binario derivado no existe o no coincide con `argv[0].resolve()`, `_canonical_error` devuelve `executable_not_allowed`.
- **`cwd` del proceso:** `ntpath.dirname(runtime.retail_server_executable)` (la carpeta `DayZServer`), nunca `game_directory` de `DayZ`. En `argv`, omitir `-server` (`_inputs/d16-probe.json:30-37`).
- **Cuarentena retail sin cambios (`[EXACT]`):** `orphan_guard.py:306` (`RETAIL_PROCESS_NAMES = ("DayZ_BE.exe", "DayZ_x64.exe")`) y `daemon.py:798` (`retail_probe`) no se tocan. `daemon.py:801-804`, `process_lifecycle.py:120-122` y `box_turn.py:39-47, 96` ya incluyen `DayZServer_x64.exe`.
- **Sin contacto con Steam ni cliente:** en `process_lifecycle.py:5717, 6027, 6382`, sustituir `"-server" in argv[1:]` por `_is_server_launch_argv(argv)` `(nuevo)` (verdadero si lleva `-server` o si `argv[0]` resuelve a `_retail_server_executable()`). Así nunca dispara `steam_gate` (`:6027`) y sí activa `_begin_server_start_watch` (`:6619`). `_of_another_install` (`:11192-11210`) reconoce tanto `DayZDiag_x64.exe` como `DayZServer_x64.exe` canónico como propios de esta instalación.
- **Preparación (`[DESIGN]`):** abrir el puerto UDP (~11–12 s) **no** basta porque `Mission` no termina hasta ~20–22 s (`_inputs/ga294-INFORME.md:21`). Señal exigida: `server_boot.complete == True`, `termination_countdown == False`, sin `compile_error`, y **`server_alive == True` releído tras `_collect_server_boot`** (`dayz_test_tool.py:2807-2888`). Límite: `min(server_wait_s, 120)` s. En `_measure_server_boot_pbos` (`dayz_test_tool.py:1146-1176`), contar `vanilla_files` desde `Path(runtime.retail_server_executable).parent`. Si el proceso muere durante o tras `Mission`, stop sellado y `server_exited_during_boot`; si vence el límite vivo, stop sellado y `server_boot_timeout`.

`[DESIGN]` **Fichero de test propuesto `(nuevo)`:** `tools/tests/test_retail_server.py`
- Positivos (C1, C2): `build_native_launcher` sella `allow_retail_server: true` y `retail_server_executable`; `dayz_test_request` + `dayz_test_worker._start_core` producen `argv[0]=...\DayZServer\DayZServer_x64.exe`, sin `-server`, `cwd=...\DayZServer`; `/lifecycle/start` con peer sellado acreditado admite `DayZServer_x64.exe` con `role="server"`, salta `steam_gate` y `_of_another_install` devuelve `False`; `_execute_request` solo pasa cuando `server_boot.complete=True` y `server_alive=True` tras la espera.
- Negativos (C3) por la tool MCP y por daemon: petición directa `/lifecycle/start` con lease pero sin lanzador sellado hacia `DayZServer_x64.exe` → `403 sealed_launcher_required`; `takeover=True` con `server_executable="retail"` en proyecto sin habilitar → `retail_server_not_allowed` sin parar el run ajeno; `mode` en `{"all", "client", "offline"}` → `retail_server_requires_server_mode`; en tool `"be"`/`"client"` → `server_executable_invalid` y `123` → error de esquema FastMCP (`server_executable_invalid` en parser crudo); `Mission` cargado + proceso muerto tras `_collect_server_boot` → `server_exited_during_boot`; daemon sin `"retail_server"` → `daemon_opt_in_unsupported`; `_canonical_error` rechaza `DayZServer_x64.exe` con `role="client"` o copia fuera de la carpeta hermana (`executable_not_allowed`) y mantiene `DayZ_BE.exe`/`DayZ_x64.exe` en `retail_manual_lifecycle_required`; `orphan_guard.RETAIL_PROCESS_NAMES` sin cambios.
- Regresión, invariancia y v4 (C4): `server_executable` omitido o `"diag"` conserva `DayZDiag_x64.exe`, `-server`, `cwd=game_directory` y el `sha256` canónico de hoy; `retail` + `project_mod_override=True` y `retail` + `mod_dir` emiten `version: 4` conservando ambos campos.

### 3.4 Corte mínimo

- **Sellados que cambian:**
  - `tools/dayz_mcp/dayz_test_request.py:15-161, 433-499, 525-581, 690-818`: `allow_retail_server: bool = False` en `RequestProjectPolicy`, validación en `_validate_policies`, clave `server_executable` en `_REQUEST_KEYS_V4`/`_CANONICAL_KEYSETS` y las 3 razones nuevas.
  - `tools/dayz_mcp/dayz_test_worker.py:57-77, 163-176, 380-479, 637-743`: añadir `"executable_not_allowed"` a `LIFECYCLE_REJECTION_CODES`; `retail_server_executable: str | None = None` en `WorkerRuntimePolicy`; rama `server_executable == "retail"` en `_start_core` (`argv[0]`, sin `-server`, `cwd`).
  - `tools/native-launchers/dayz-test-v1/src/app_main.py:169-201`: admitir clave opcional bool `allow_retail_server` en `_semantic_policies`.
- **No sellados que cambian:**
  - `tools/build_native_launcher.py:470-789`: aceptar `allow_retail_server` y `retail_server_executable`, emitirlos en `seal_request_policy`/`derive_worker_runtime`, y actualizar `validate_request_policy_document` (`:773-776`) y `validate_worker_runtime_document`. (`linux_launcher.py:306-312` reutiliza `_emit_policy_documents`.)
  - `tools/dayz_mcp/native_bundle.py:1410-1450`: aceptar clave opcional bool `allow_retail_server` en `_parse_policy`.
  - `tools/dayz_mcp/box_reserve.py:22-38` y `tools/dayz_mcp/loopback.py:10865-10910`: exigir `require_sealed_peer` cuando `/lifecycle/start` pide `DayZServer_x64.exe` (rechazo `403 sealed_launcher_required`) y publicar estado de peer verificado para `start_run`.
  - `tools/dayz_mcp/process_lifecycle.py:4374-4406, 5717, 5868, 6027, 6382, 6619, 11192-11210, 11363-11414`: `_retail_server_executable()` por carpeta hermana (sin `daemon.py`), `_canonical_error` con `role == "server"` y peer sellado, `_is_server_launch_argv`, `_of_another_install`, y `"retail_server"` en `lifecycle_capabilities`.
  - `tools/dayz_mcp/dayz_test_tool.py:469-590, 1146-1176, 2768-2945, 3178-3250, 3524-3916`: propagar `server_executable`, `validate_opt_in_request`, `vanilla_files` desde `DayZServer`, puerta `server_boot` con relectura post-boot de `server_alive`, chequeo `lifecycle_capabilities` y devolver `server_executable: "retail"`.
  - `tools/dayz_mcp/server.py:706, 8162-8478, 15240`: `server_executable: StrictStr = "diag"`, validación previa a cola/takeover (`:8383-8395`) y descripción.
  - `tools/README-mcp.md`: documentar ejemplo opcional de política (manteniendo `tools/launcher-policy.example.json` válido).

### 3.5 Fuera de alcance y daño residual

- **Fuera:** cliente retail (`DayZ_x64.exe`/`DayZ_BE.exe`), `mode="all"`/`"client"`/`"offline"` con retail, firma/verificación BattlEye de cliente, gestión de SteamCMD o actualización de `DayZServer`, pin de `DayZServer_x64.exe` en `closure-manifest.json`, variable `DAYZ_SERVER_PATH`.
- **Daño residual:** `DayZServer_x64.exe` sigue creando `error_*.log` y `logs\connection_log_<port>.txt` en su directorio (`_inputs/ga294-INFORME.md:27`) y requiere `instanceId` en `serverDZ.cfg` (`:24`). Un cliente `DayZDiag_x64.exe` no puede conectarse a `DayZServer_x64.exe` retail (`0x00020017`, `tools/README-mcp.md:255-257`); el modo es estrictamente servidor.

### 3.6 Tests existentes que tocan estos módulos

- `tools/tests/test_dayz_test_request.py`, `tools/tests/test_dayz_test_worker.py`, `tools/tests/test_native_bundle.py`, `tools/tests/test_process_lifecycle.py`, `tools/tests/test_loopback.py`, `tools/tests/test_dayz_test_tool.py`, `tools/tests/test_server_boot.py`, `tools/tests/test_linux_launcher.py`, `tools/tests/test_security_runtime_audit.py`, `tools/tests/test_mcp_server.py`.

---

## 4. Matriz de combinaciones

| Combinación | Resultado | Regla / `error_code` |
|---|---|---|
| `storage_policy="keep"` + `server_executable="retail"` | **Permitida** (`mode="server"`, proyecto habilitado) | Conserva `storage_1` (contaminando el sello si difería) y lanza `DayZServer_x64.exe`; devuelve `storage_rotated=false`, `storage_reset_notice="storage_kept_by_policy"`, `server_executable="retail"`. |
| `storage_policy="keep"` + `no_bridge=true` + `server_executable="retail"` | **Permitida** (`mode="server"`, proyecto habilitado) | Caso objetivo de benchmark de `NexoTrain`: sin rotación, sin `@DayZ_MCP`, en `DayZServer_x64.exe`, listo al completar `server_boot` con `server_alive=true` tras la espera. |
| `server_executable="retail"` con puente (`no_bridge=false`) | **Permitida** (`mode="server"`, proyecto habilitado) | Carga `@DayZ_MCP` por defecto; `server_boot` exige `Mission` + `server_alive=true` y los verbos server del puente operan sobre retail. |
| `no_bridge=true` + `server_only_mods` con `@DayZ_MCP` | **Rechazada** | `bad_dayz_test_request:no_bridge_conflicts_with_bridge_mod` (antes de cola/takeover). Sin `@DayZ_MCP`, permitida. |
| `project_mod_override=true` + cualquiera de los 3 opt-ins | **Permitida** (con candidato válido y `build=false`) | Emite `version: 4` sin perder `project_mod_override`. Con `no_bridge=true`, no exige `@DayZ_MCP` pero sí un candidato (`project_mod_override_requires_candidate`). |
| `mod_dir` + cualquiera de los 3 opt-ins | **Permitida** (con `build=false` y reglas de `mod_dir`) | Emite `version: 4` sin perder `mod_dir`. Si `mod_dir` nombra `@DayZ_MCP` con `no_bridge=true`, rechazada con `no_bridge_conflicts_with_bridge_mod`. |
| `preflight=true` + cualquiera de los 3 opt-ins | **Permitida** | Valida esquema v4, política (`allow_retail_server`), mods y VPP sin lanzar ni tocar `storage_1` ni tomar la caja; si `no_bridge=true`, omite `_bridge_contract_refusal`. |
| `build=true` (con o sin `pack_only`/`clean`) + los 3 opt-ins | **Permitida** (tras PR 0; salvo conflictos ya existentes) | El build usa `AddonBuilder.exe` sellado; el `commit` de la fila reservada ejecuta `prepare_storage` (PR 0) y aplica `keep`/`no_bridge`/`retail`. Siguen rechazados `build=true` + `project_mod_override` y `build=true` + `mod_dir`. |
| `no_bridge=true` o `server_executable="retail"` + `mode` en `all`/`client`/`offline` | **Rechazada** | `no_bridge_requires_server` / `retail_server_requires_server_mode` (antes de cola FIFO y antes de `takeover=True`). |
| `connect_host` remoto + cualquiera de los 3 opt-ins | **Rechazada** | `connect_host_requires_client` (`no_bridge`/`retail`) o `storage_policy_requires_new_run` (`keep` en `mode="client"`). |
| `navmesh_data_server=true` + `server_executable="retail"` | **Rechazada** `[DESIGN]` | `bad_dayz_test_request:navmesh_data_server_requires_diag` `(nuevo, antes de cola/takeover; -startNavmeshDataServer es solo Diag)`. |
| `server_adminlog=true` + cualquiera de los 3 opt-ins (`mode="server"`) | **Permitida** | `-adminlog` funciona en `DayZServer_x64.exe` (`_inputs/d16-probe.json:35`). |

---

## 5. Comprobaciones con juego (dos ventanas de caja, solo servidor)

La política de experimental (`C:\temp\DayZ_MCP_130`, puerto `8776`) solo tiene `DayZ_MCP` y su `--game-path` es `E:\SteamLibrary\steamapps\common\DayZ Exp` (sin `DayZ Server Exp` al lado); además `no_bridge=true` rechaza `project="DayZ_MCP"`. Por eso las pruebas con juego se reparten en dos fases limpias (`session_status()` sin `m1.espera` ni retail, `mode="server"`, sin abrir cliente):

### Fase A — Experimental (`8776`, proyecto `DayZ_MCP`, tras resellar `130`)
1. **Regresión base (Diag + puente + rotación normal):** `dayz_test_run(project="DayZ_MCP", mode="server")` → comprobar `status="succeeded"`, `server_boot.complete=true`, servidor polling vivo (`server_peer.last_poll_age_s < 5`). `dayz_test_stop(run_id)`.
2. **0816 (`storage_policy="keep"`) y secuencia A → B → A:** anotar mtime, ficheros y backups previos de `<mission>\storage_1`; lanzar B con `dayz_test_run(project="DayZ_MCP", mode="server", storage_policy="keep", extra_mods=[<mod extra válido>])` → comprobar `storage_rotated=false`, `storage_backup=null`, `storage_reset_notice="storage_kept_by_policy"`, `storage_policy="keep"`, cero backups nuevos y `storage_1.modset.json` contaminado (`tainted_by_keep: true`); `dayz_test_stop(run_id)`. Relanzar A sin opt-in (`project="DayZ_MCP", mode="server"`) → comprobar que rota `storage_1` (`storage_rotated=true`, backup nuevo). `dayz_test_stop(run_id)`.
3. **Rechazos con nombre (sin lanzar proceso):** `no_bridge=true` con `DayZ_MCP` → `no_bridge_conflicts_with_bridge_mod`; `server_executable="retail"` con `DayZ_MCP` → `retail_server_not_allowed`; `storage_policy="none"` → `storage_policy_invalid`; `server_executable="be"` → `server_executable_invalid`.
4. **Cierre de fase A:** `session_status()` en `8776` confirma `runs=[]`, `foreign=[]`, sin lease ni ticket activos.

### Fase B — LIVE (`8765`, proyecto `NexoTrain`, solo tras verde en `130` y resellar LIVE)
1. **Regresión base (`NexoTrain`):** `dayz_test_run(project="NexoTrain", mode="server")` → comprobar `status="succeeded"`, `extra_mods_defaulted=["@DayZ_MCP"]`, `server_boot.complete=true`, servidor polling vivo. `dayz_test_stop(run_id)`.
2. **64b9 (`no_bridge=true`):** `dayz_test_run(project="NexoTrain", mode="server", no_bridge=true)` → comprobar: (a) `no_bridge=true`, `bridge_ready=null`, `extra_mods_defaulted=[]`, `server_boot.complete=true`; (b) `runs.json` (`launched_mod_args`) sin `@DayZ_MCP` en `mod` ni `server_mod`; (c) `logs_since` del `script_*.log` sin `[DayZ-MCP]` ni polls a `:8765`; (d) `bridge_status()` → `ready.reason="bridge_disabled"` y `error_code="bridge_disabled"`; (e) sin lease, `action_use` → `lease_required`; tras adquirir lease, `action_use(target="hands")`, `query_all_players` y `wait_for(condition="players_at_least", value=1, timeout_s=10)` fallan al instante (< 1 s) con `bridge_disabled`, nunca `target_not_supported` ni timeout. `dayz_test_stop(run_id)`.
3. **2acc + combinación triple (`retail` + `no_bridge=true` + `storage_policy="keep"`):** `dayz_test_run(project="NexoTrain", mode="server", server_executable="retail", no_bridge=true, storage_policy="keep")` → comprobar: (a) tomar el PID de `session_status`/`runs.json` y contrastar su imagen y línea de órdenes **contra el sistema operativo** (`Get-CimInstance Win32_Process` / `psutil`: imagen `...\DayZServer\DayZServer_x64.exe`, sin `-server`, y `executable_sha256` en `runs.json` coincide con el binario); (b) el `.RPT` lleva cabecera `DayZServer_x64` retail (no Diag) y `server_boot.complete=true` (~20–22 s); (c) `storage_rotated=false` y `storage_reset_notice="storage_kept_by_policy"`; (d) `dayz_test_close(run_id)` o `dayz_test_stop(run_id)` termina exactamente el PID registrado (`terminated=1`) y deja puertos libres.
4. **Cierre de fase B:** `session_status()` en `8765` confirma `runs=[]`, `foreign=[]`, `ports_in_use` libre, sin lease ni ticket activos.

---

## 6. Resellado, despliegue en LIVE y experimental, compatibilidad y rollback

### 6.1 Qué cambia en el bundle y en el lanzador

- **4 módulos sellados** (de los 21 de `tools/packaged-modules.lock.json`): `dayz_test_request.py`, `dayz_test_worker.py`, `dayz_test_storage.py`, `tools/native-launchers/dayz-test-v1/src/app_main.py`. **`launcher.cpp`, `daemon_contract.py` y `server_cli.py` no cambian.**
- **Lock:** regenerar `tools/packaged-modules.lock.json` con `python tools/write_packaged_modules_lock.py` (en Linux, si se despliega allí, además `python -m dayz_mcp.linux_launcher install`).
- **Política host (`%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json`):** añadir `"allow_retail_server": true` y `"retail_server_executable": "C:\\Program Files (x86)\\Steam\\steamapps\\common\\DayZServer\\DayZServer_x64.exe"` únicamente en `NexoTrain` (en LIVE); el resto de proyectos quedan sin cambios (`false` por defecto). Hacer copia de seguridad antes de editarlo.
- **Compilación y registro (en cada árbol, desde PowerShell fuera de Claude Desktop/Codex, `README.md:402-404`):**
  1. `.\.venv-mcp\Scripts\python.exe build_native_launcher.py --offline --verify-reproducible`
  2. Calcular `sha256` actual de `tools\approved-launchers.json` y ejecutar:
     `.\.venv-mcp\Scripts\python.exe -m dayz_mcp.launcher_registry_update replace-dayz-test-v1 --expected-sha256 <sha256>`
  3. Verificar con `.\.venv-mcp\Scripts\python.exe -m dayz_mcp.doctor --daemon-policy normal --json --require-clean`.

### 6.2 Orden LIVE vs experimental y reinicio de procesos

1. **Primero experimental (`C:\temp\DayZ_MCP_130`, puerto `8776`):**
   - Cerrar las sesiones MCP conectadas a `130` y detener el daemon de `8776` (evita `BundleInUseError`, `build_native_launcher.py:1357-1395`, y evita daemon viejo vivo).
   - Aplicar cambios, resellar bundle y renovar su `tools\approved-launchers.json` con `replace-dayz-test-v1`.
   - Reabrir la sesión MCP de `130` (arranca el daemon nuevo), pasar `doctor --require-clean` y ejecutar **§5 Fase A**.
2. **Después LIVE (`P:\DayZ_MCP_dev`, puerto `8765`):**
   - Solo tras verde en `130`: cerrar **todas** las sesiones MCP clientes conectadas a `8765` (Claude Desktop, Codex, CLI) y detener el daemon de `8765`.
   - Aplicar cambios, editar política host de LIVE (`NexoTrain`), resellar bundle y renovar `P:\DayZ_MCP_dev\tools\approved-launchers.json` con `replace-dayz-test-v1`.
   - Reabrir **todas** las sesiones MCP clientes sobre `8765` (arrancan/conectan al daemon nuevo), pasar `doctor --require-clean` y ejecutar **§5 Fase B**.

### 6.3 Compatibilidad cruzada (instalaciones a medio actualizar) y vuelta atrás

- **Cliente MCP viejo (abierto antes del resellado) + bundle nuevo:** **no es compatible si algún proyecto activa `allow_retail_server: true`** en `request-policy.json`: `native_bundle.py:1410-1450` solo admite `_policy_keys | {"attestation"}`, rechaza el bundle entero con `invalid_native_launcher_bundle` y ese cliente no puede lanzar nada hasta reabrirlo. (Solo si ningún proyecto lleva `allow_retail_server`, un cliente viejo sigue emitiendo v1/v2/v3).
- **Cliente y lanzador nuevos + daemon viejo aún vivo:** el daemon viejo copia claves desconocidas (`process_lifecycle.py:4710`) e ignoraría `storage_policy="keep"` rotando igualmente (`:4495`) o `no_bridge=true`. Por eso, antes de aceptar cualquier opt-in (y antes de cola/takeover), la tool consulta `lifecycle_capabilities` en `/lifecycle/status` (`process_lifecycle.py:11378`, `(nuevo)`) y falla cerrado con `daemon_opt_in_unsupported` `(nuevo)` si falta la capacidad requerida. Las llamadas sin opt-ins siguen funcionando.
- **Cliente MCP nuevo + lanzador viejo:** en el mismo árbol, `native_bundle.py:1482-1484, 1523` rechaza con `invalid_native_launcher_bundle` hasta completar el resellado; entre árboles, los valores por defecto emiten v1/v2/v3 y un opt-in v4 falla cerrado con `bad_dayz_test_request:version_unsupported` o `unknown_key`.
- **Vuelta atrás (rollback):**
  1. Cerrar todas las sesiones MCP clientes del árbol y detener su daemon.
  2. Restaurar el commit anterior (`git checkout` / `git revert`) y la copia previa de `%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json`.
  3. Recompilar el bundle del commit anterior con `.\.venv-mcp\Scripts\python.exe build_native_launcher.py --offline --verify-reproducible`.
  4. Renovar `tools\approved-launchers.json` con **`replace-dayz-test-v1`** (con su `--expected-sha256` actual), **no con `rollback-last`**: `_publish_bundle` (`tools/build_native_launcher.py:1638-1673`) elimina la carpeta anterior y la recompilación crea otra con distinto `root_file_id`, por lo que `rollback-last` dejaría el `root_file_id` antiguo y el siguiente lanzamiento fallaría con `launcher_root_identity_drift` (`tools/dayz_mcp/launcher_registry.py:471-479`). (`runs.json` sigue siendo legible por el daemon anterior gracias a las claves legacy `false / null / null` y a que `RunRecord.from_payload` ignora claves desconocidas.)
  5. Reabrir las sesiones MCP clientes (arranca el daemon anterior) y comprobar `doctor --require-clean`.

### 6.4 Frase exacta para pedir autorización de resellado al dueño

> «Autorizo resellar y reemplazar `dayz-test-v1` (recompilar el bundle con `build_native_launcher.py --offline --verify-reproducible` y ejecutar `launcher_registry_update replace-dayz-test-v1`) primero en la instalación experimental `C:\temp\DayZ_MCP_130` (puerto 8776) y, tras verificarla, en LIVE `P:\DayZ_MCP_dev` (puerto 8765), incluyendo la actualización de `tools/packaged-modules.lock.json` y de `%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json` para habilitar `allow_retail_server` en los proyectos aprobados.»

---

## 7. Orden de trabajo y corte en PRs

1. **PR 0 — Requisito previo en `main` (`build=true` + rotación, sin módulos sellados):**
   - Corregir `_rotation_applies` (`process_lifecycle.py:4451-4460, 5904, 6335`) para que el `commit` de una fila reservada (`starting_phase="reserved"`) cuente como run nueva y ejecute `_rotate_storage_for_launch`.
   - Hecho en la rama `buzon/rb-rotation-build`, con `tools/tests/test_reserved_commit_rotates_storage.py` (reserva y commit, con rotación, sin ella y rechazados). Tiene que estar en `main` antes que la PR 2.
2. **PR 1 — Evidencia D-16 y preparación del daemon (sin tocar módulos sellados):**
   - Añadir `tools/_session_coordination/retail-server-identity-evidence-2026-12-03.json` (saneado, fuera de `.gitignore:57`).
   - Cambios en `process_lifecycle.py` (`RunRecord.to_payload()`, `storage_keep_notice`, `no_bridge`, `launched_mod_args`, `lifecycle_capabilities`, `_retail_server_executable` por carpeta hermana, `_is_server_launch_argv`, `_of_another_install`, comprobación de peer sellado), `box_reserve.py` (estado de peer sellado verificado), `loopback.py` (`require_sealed_peer` para arranque retail y `bridge_disabled` en `_enqueue_fence_target`) y `bridge_readiness.py` (`bridge_disabled`).
   - Tests unitarios del daemon, `box_reserve`/`loopback` y `bridge_readiness` (todos pasan sin resellar `dayz-test-v1`).
3. **PR 2 — Los 3 opt-ins sellados + lock + builder + superficie MCP (un único corte de sellado):**
   - Cambios en `dayz_test_request.py`, `dayz_test_worker.py`, `dayz_test_storage.py`, `app_main.py`, `build_native_launcher.py`, `native_bundle.py`, `dayz_test_tool.py`, `server.py`, `bridge_errors.py`.
   - Regenerar `tools/packaged-modules.lock.json` con `write_packaged_modules_lock.py`.
   - Añadir `tools/tests/test_storage_policy.py`, `tools/tests/test_no_bridge.py`, `tools/tests/test_retail_server.py` (incluyendo invariancia de `sha256`, compatibilidad de manifiesto, matriz de §4, v4 con `project_mod_override`/`mod_dir`, `build=true`, `takeover=true`, relectura post-boot de `server_alive`, orden `lease_required` → `bridge_disabled`, y `daemon_opt_in_unsupported`).
   - Actualizar `tools/README-mcp.md` y pasar la suite completa (`unittest discover -s tests -t .`, los 4 shards de CI).
4. **Paso operativo post-merge (con autorización del dueño, §6.4):**
   - Cerrar sesiones/daemon de `130` → resellar `130` → reabrir sesión y pasar §5 Fase A (`DayZ_MCP`) → cerrar sesiones/daemon de LIVE → resellar `P:\DayZ_MCP_dev` → reabrir sesiones y pasar `doctor --require-clean` + §5 Fase B (`NexoTrain`).

---

## 8. Riesgos y dudas abiertas

1. **Sin `DayZ Server Exp` en la instalación experimental (`130`):** el daemon de `130` apunta a `DayZ Exp`, que no tiene carpeta hermana `DayZ Server Exp`, y su política solo incluye `DayZ_MCP`. La derivación por carpeta hermana (`process_lifecycle.py:4374`) cubre LIVE (`DayZ` → `DayZServer`) sin tocar `daemon_contract.py`/`server_cli.py`; el arranque retail y `no_bridge` con `NexoTrain` se verifican en vivo solo en LIVE (§5 Fase B) y en tests unitarios antes del resellado.
2. **Comportamiento de `-filePatching` en `DayZServer_x64.exe` retail en Windows:** en Linux nativo `-filePatching` colgó el arranque (`tools/README-mcp.md:236-238`), y la prueba de `03/12` en Windows (`_inputs/d16-probe.json:30-37`) lanzó sin `-filePatching`. **Recomendación:** mantener el contrato actual (si el llamante quiere evitar `-filePatching` pasa `no_file_patching=true`) y comprobar en §5 Fase B paso 3 si `DayZServer_x64.exe` Windows con `-filePatching` arranca normal; si bloquease, omitir `-filePatching` en retail o exigir `no_file_patching=true`.
3. **Resolución de `project` habilitados en `launcher-policy.json` de producción:** `%LOCALAPPDATA%\DayZ_MCP\launcher-policy.json` es local a la máquina. **Recomendación:** habilitar `"allow_retail_server": true` inicialmente solo en `NexoTrain` y dejar el resto sin clave (`false` por defecto).
4. **Cierre ordenado (`dayz_test_close`) en servidor retail con `no_bridge=true`:** `DayZServer_x64.exe` en Windows abre consola sin ventana gráfica de juego; `window_close` envía `WM_CLOSE` a ventanas asociadas al PID. **Recomendación:** comprobar en §5 Fase B paso 3 si `dayz_test_close` cierra limpiamente `DayZServer_x64.exe` o devuelve `stop_required=true`, manteniendo `dayz_test_stop` (guard por identidad completa) como cierre garantizado.

---

## Enmiendas de la revisión (2026-12-03)

Mandan sobre lo que dice el plan arriba.

1. **Capacidades del daemon.** `lifecycle_capabilities` anuncia cada capacidad en la PR que deja completo su lado del daemon. La PR 1 anuncia `no_bridge` y `retail_server`. `storage_policy_keep` necesita el `dayz_test_storage.py` sellado y se anuncia en la PR 2. Todo lo de `keep` en el daemon (`storage_keep_notice` incluido) va también en la PR 2; de aquello, la PR 1 solo trae `RunRecord.to_payload()`.
2. **Sin `launched_mod_args`.** El motor escribe la línea de órdenes entera en la cabecera de cada `.RPT`, que queda en la carpeta de perfil de la run, en Diag y en retail (comprobado el 2026-12-03; la fila de auditoría `lifecycle_start` no la guarda). El criterio 1 de `64b9` se prueba con ese fichero, y `RunRecord` solo gana `no_bridge`.
3. **Entradas compuestas.** `no_bridge_conflicts_with_bridge_mod` mira cada trozo separado por `;`, en todas las listas de mods y en `mod_dir`, con su test. El daemon hace lo mismo con `-mod=` y `-serverMod=`.
4. **Dos tests más de la puerta de arranque.** La cuenta atrás con `Mission` ya cargada, y un stop sellado que falla.
5. **`keep` con una rotación a medias.** La respuesta nunca dice `storage_kept_by_policy` si la recuperación movió `storage_1`. O se rechaza con `storage_recovery_required`, o se informa el movimiento tal cual (`storage_rotated: true` con su copia): lo más simple de las dos, con su test.
6. **`-filePatching` en el servidor retail.** Medido el 2026-12-03 en Windows: arranca igual con ella (puerto a los 12,5 s, `Mission` a los 22,5 s) que sin ella (15,1 s y 27,7 s), sin errores de script. Los datos están en `tools/_session_coordination/retail-server-identity-evidence-2026-12-03.json`. El contrato queda como está en la PR 2, y el riesgo 2 de §8 se cierra.
7. **Fase B: un paso más, antes del triple.** La llamada literal del criterio 1 de `2acc` (`NexoTrain`, `mode="server"`, `server_executable="retail"`, con puente): imagen y línea de órdenes contra el sistema, cabecera retail en el `.RPT`, `bridge_ready` y una lectura de servidor por el puente. En ese paso y en el triple se comprueba que el servidor escribe en el `storage_1` de la misión del proyecto (mtime posterior al arranque). Se anota el estado de `storage_1` de `NexoTrain` antes y después de la fase, con las rotaciones y copias que deje; no se borra nada.
8. **Subida.** La de LIVE sigue la receta de la de e8161dca: copia, árbol, lanzador por WMI, registro con `replace-dayz-test-v1` y comprobación del registro antes y después. No se cierra ninguna sesión ajena ni se mata ningún proceso: el daemon de 8765 se apaga solo por inactividad o por su ruta, y vuelve con el mismo argv. Va cuando `session_status` no muestre runs de otras sesiones, porque un cliente abierto antes del resellado no puede lanzar nada en cuanto un proyecto lleva `allow_retail_server`.
9. **La frase del §6.4** nombra `NexoTrain` como único proyecto con `allow_retail_server`. Se redacta cuando la PR 2 esté en `main`.
10. **Daño que queda de `no_bridge`.** Si el daemon muere entre lanzar el servidor y anotarlo, ese servidor queda como proceso ajeno hasta cerrarlo a mano.
11. **La espera del arranque es `server_wait_s` entera.** El texto la limita a 120 s. Ese tope no responde a ningún límite real y cerraría un servidor que todavía carga un juego de mods grande. Un proceso que ya no está corta la espera en la lectura siguiente. Sin los opt-ins, la espera informativa sigue en 60 s.
12. **`bridge_status` conserva su `next_step`.** Todo `ready: false` nombra `bridge_status` como siguiente paso, por una decisión anterior (fichas 1765 y baf9 del 2026-09-17), así que el `dayz_test_stop` del texto no va ahí. El motivo y `error_code` dicen `bridge_disabled`.
13. **La rotación completada y pendiente se cuenta igual con `keep`.** El texto la saltaba. Solo se mira cuando `storage_1` no existe, y decir que el mundo se movió en un arranque anterior es lo que pide la enmienda 5.
14. **Una run que el daemon ya ha retirado es un servidor que ya no está.** Su segador pasa cada 30 s, deja la fila en `EXITED` sin procesos y más tarde la quita. La puerta de arranque la trata como un proceso muerto: corta la espera, contesta `server_exited_during_boot` y no pide un stop que el daemon rechazaría. La respuesta solo manda a `dayz_test_stop` cuando queda algo por cerrar.

---

## Anexo. Tests de hoy que nombran lo que cambia

Sale de buscar en `tools/tests/test_*.py` los nombres que este plan toca en cada módulo (main 3ba64cb7). Se omite el prefijo `test_`. Son los que hay que pasar en la puerta, y los que pueden llevar una fixture que cambie. `server.py` no está: `dayz_test_run` lo nombran decenas de tests y la puerta es la suite entera.

- **dayz_test_request.py (sellado)** (41): `a3_lock_retry`, `b1p2_profile_not_persisted`, `b2_2edd_dae1`, `build_native_launcher_policy`, `client_death_dump_binding`, `connect_host`, `dayz_test_request`, `dayz_test_tool`, `dayz_test_tool_modes`, `dayz_test_worker`, `extra_mods_name_form`, `f2v4_nc26`, `f2v4_reserve`, `fb_1f21_steam_envelope`, `fb_222d_build_content`, `fb_3997_box_taken_during_build`, `fb_8604_orderly_close`, `fb_bf5c_8cf9_build_stage`, `fb_dae1_lifecycle_recovery`, `ff_485_hold`, `g5_r9_locks`, `g5_r9_step6`, `g5fix_named_profiles`, `h14_stale_policy`, `launch_contract_c561_31d2_2837`, `launch_focus_wiring`, `launch_modroot_authority`, `lifecycle_reconcile`, `mod_dir`, `native_launcher_transaction`, `navmesh_data_server`, `nt_compile_error`, `policy_extra_args`, `remote_client_runid`, `request_path_authority`, `server_adminlog`, `starting_cancel`, `starting_cancel_direct_route`, `steam_launch_guard`, `tool_registry_fingerprint`, `vpp_preflight`.
- **dayz_test_worker.py (sellado)** (24): `b1p2_profile_not_persisted`, `connect_host`, `dayz_test_tool`, `dayz_test_worker`, `fb_1233_server_start_hung`, `fb_222d_build_content`, `fb_3997_box_taken_during_build`, `fb_855c_storage_refusal_reason`, `fb_bad7_launch_output_capture`, `fb_bf5c_8cf9_build_stage`, `fb_dae1_lifecycle_recovery`, `g5_r9_locks`, `g5fix_named_profiles`, `instance_identity_97de`, `launch_contract_c561_31d2_2837`, `launch_modroot_authority`, `lifecycle_request_fixture_parity`, `mod_dir`, `native_launcher_transaction`, `nt_compile_error`, `policy_extra_args`, `remote_client_runid`, `storage_rotation_model`, `vpp_preflight`.
- **dayz_test_storage.py (sellado)** (3): `dayz_test_storage`, `storage_reset_visibility`, `storage_rotation_model`.
- **app_main.py (sellado)** (2): `a3_lock_retry`, `wait_for_log_resolution`.
- **process_lifecycle.py** (51): `adoption_protection`, `b1p2_profile_not_persisted`, `box_holder_6330`, `box_occupancy`, `box_port_occupancy`, `box_reservation_m1`, `box_use_state`, `bug104_reap_under_quarantine`, `client_lifecycle_7055_9336_9efc`, `client_process_gone`, `coordination_audit_faults`, `coordination_authority_fence`, `daemon`, `f2v4_reserve`, `fb_508a_client_early_exit`, `fb_54b8_foreground_denied_reason`, `fb_6310_human_input_holder`, `fb_7417_crash_reporter`, `fb_7ef2`, `fb_8604_orderly_close`, `fb_dae1_lifecycle_recovery`, `ff_479_postmerge`, `foreground_verb`, `h14_stale_policy`, `idle_warden`, `instance_fence`, `launch_focus_fixes`, `launch_focus_fixes_r2`, `launch_focus_wiring`, `lease_close_wiring`, `lease_ttl_and_file_wait`, `lease_work_idle`, `lifecycle_http`, `lifecycle_reconcile`, `mcp_tools`, `pleno_lease_and_orphans`, `process_lifecycle`, `process_lifecycle_authority`, `run_reaper`, `run_start_epoch_is_per_launch`, `runloss_diagnostics`, `session_http_contract`, `starting_cancel`, `steam_launch_guard`, `storage_reset_visibility`, `storage_rotation_model`, `supervisor_real_adapters`, `task7_final_lifecycle_regressions`, `wait_for_log_resolution`, `wait_for_requires_a_live_run`, `xai_group_state`.
- **loopback.py y core.py** (8): `a1_load_counters`, `bridge_status_generation`, `broker_binding_abandon`, `enqueue_refusal_reaches_the_caller`, `fence_canary_probe`, `loopback`, `loopback_authority_quarantine`, `mcp_tools`.
- **box_reserve.py** (1): `f2v4_reserve`.
- **bridge_readiness.py y bridge_errors.py** (21): `5ad8_respawn_survivor`, `arg_contract_hash`, `b3_player_names`, `capability_mask`, `client_mode`, `client_process_gone`, `dayz_test_tool`, `doctor_installed`, `enqueue_refusal_reaches_the_caller`, `fb_00bb_1004`, `fn_p0_small_model_loops`, `instance_fence`, `lifecycle_reconcile`, `loadout`, `lote_v_products`, `mcp_tools`, `playbook_runner`, `server_perf_nav_visibility`, `weak_agent_consumer_ux`, `world_time_get`, `xai_spawn`.
- **dayz_test_tool.py** (48): `a429_overlay`, `adoption_protection`, `box_holder_6330`, `box_occupancy`, `box_reservation_m1`, `bridge_contract_preflight`, `build_native_launcher_policy`, `client_death_dump_binding`, `client_lifecycle_7055_9336_9efc`, `d490_display_idle`, `dayz_test_tool`, `dayz_test_tool_modes`, `db05_preflight_diagnostics`, `extra_mods_name_form`, `f2v4_nc26`, `fb_050e`, `fb_1233_server_start_hung`, `fb_1f21_steam_envelope`, `fb_2223_box_queue_offer`, `fb_3997_box_taken_during_build`, `fb_508a_client_early_exit`, `fb_8604_orderly_close`, `fb_9359_client_start_stalled`, `fb_acf3_88c2_8575_4fdf_named_causes`, `ff_479_postmerge`, `ff_485_hold`, `g5_r9_locks`, `g5_r9_step6`, `launch_contract_c561_31d2_2837`, `launch_focus_wiring`, `lifecycle_reconcile`, `lote2_t2_steam`, `lote_v_products`, `mcp_tools`, `navmesh_data_server`, `nt_compile_error`, `policy_extra_args`, `prerun_desktop_gate`, `request_path_authority`, `server_freshness`, `server_only_mods`, `session_handoff_reload`, `shared_box_queue_f3`, `starting_cancel`, `steam_not_running_preflight`, `steampost_readiness`, `takeover_contract`, `vpp_preflight`.
- **action_hold.py y los verbos action_* de server.py** (24): `204e_deploy_hologram`, `204e_instant_action`, `5ad8_respawn_survivor`, `action_hold`, `action_use`, `actor_emote`, `b951_action_use_search`, `broker_binding_abandon`, `camera_path_focus_hud`, `capability_mask`, `command_validation_coverage`, `fa2b_player_triggers`, `fb98_quantity_vitals`, `fb_3fc1_action_use_target`, `lease_close_bridge`, `lote2_numeric_boundary`, `owned_scalar_census`, `player_trace`, `player_view_set`, `release_audit_sources`, `result_prune`, `tool_consolidation_a`, `validate_command_args_table`, `wire_coercion_census`.
- **build_native_launcher.py y native_bundle.py** (4): `build_native_launcher_policy`, `fb_855c_storage_refusal_reason`, `native_launcher_bundle`, `policy_extra_args`.
