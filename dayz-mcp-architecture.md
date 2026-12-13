# DayZ-MCP — Arquitectura (end-goal)

> **Objetivo:** un servidor MCP que expone DayZ (DayZDiag) como **tools tipadas**, para que un
> agente conduzca el juego y extraiga datos estructurados — server-authoritative, **sin teclas
> SO ni OCR**. (La captura visual es engine-native SI `MakeScreenshot` funciona en el exe diag;
> si no, cae a window-grab del cliente — ver §6 y el caveat T165276. Con `-autotest` sí escribe: §11.)
> **Base:** 2 workflows de investigación (≈2.5M tokens) + spot-check directo de Claude sobre
> cada API load-bearing (leídas en el source vanilla bajo `<vanilla scripts root>`).
> Generado 2026-06-06 como documento de diseño. **Implementado y en produccion desde
> entonces**: el servidor expone hoy 102 tools y el puente va por `MCP_BRIDGE_VERSION = "13"`.
> Esto queda como el diseño original — util para entender por que las piezas son como son,
> no como descripcion del estado actual. Para eso, `docs/TOOLS.md` (superficie de tools) y el
> bloque LIVE-STATE de `HANDOFF.md`.

---

## Resultado del probe in-game (2026-06-06) — `MakeScreenshot` descartado (sin `-autotest`; ver §11, probe del 2026-11-03)

> **Verificado end-to-end por Claude** (no solo T165276): mod client-side `@MCPTest`
> (`modded MissionGameplay`) cargado en el **exe diag** vía filepatching, player in-game
> (`SurvivorM_Francis`), `MakeScreenshot("$profile:mcpshot.dds")` + default llamados 2× →
> **cero `.dds`** en barrido exhaustivo (`%localappdata%\DayZ`, Documents, profiles cliente/
> server, game dir; ni la carpeta `ScreenShots` se crea). **`MakeScreenshot` es no-op también
> en DayZDiag**, no solo en retail.
> → **Decisión cerrada:** la captura visual del MCP usa **window-grab del cliente renderizado**
> (screen-grab del SO / computer-use, *pasivo* — leer pixeles, no inyectar input). NO afecta al
> control ni a los datos (siguen engine-native); solo a la captura.
> **RenderTarget descartado como alternativa (verificado en source):** `RenderTargetWidget`
> (enwidgets.c:236) es display-only — solo `SetRefresh`/`SetResolutionScale`, **sin readback a
> archivo**; el wrapper `RenderTarget` (rendertarget.c) es `#ifdef GAME_TEMPLATE`. Un barrido del
> source confirma que `MakeScreenshot` (proto.c:142, roto) era la **única** captura-a-disco del
> engine. → **window-grab del cliente renderizado es la única vía visual.**
> **RestApi tampoco (misma raíz):** `RestContext.POST` envía un `string` y `ReadFile`
> (ensystem.c:425) lee bytes raw del disco — el transporte existe; pero **ninguna API de script
> materializa la vista renderizada** como archivo/bytes (`MakeScreenshot` roto, `RenderTargetWidget`
> sin readback). El framebuffer está fuera del alcance del script → por eso el window-grab es
> **externo** (SO), no script. El RestApi sí es la columna ideal para todo lo NO-visual (datos/telemetría/raycast → JSON).
> El probe quedó reutilizable en `MCPTest/` (mod + `mcp-shot-test.ps1`) como
> plantilla de "test client-side autónomo".
>
> **Window-grab CONFIRMADO viable (probe 2026-06-06):** `Graphics.CopyFromScreen` (PowerShell,
> sin grant ni computer-use) capturó el display con contenido real (meanB 65, nbRatio 0.999) con el
> cliente in-game → la captura visual del MCP **es viable**. **Pendiente afinar la selección de
> ventana**: el primer intento usó `MainWindowHandle` y cogió la ventana equivocada (rect 868×517,
> capturó parte del escritorio, no solo el render). Fix: enumerar las top-level windows del proceso
> cliente y elegir la de título "DayZ"/tamaño de juego, **o** `PrintWindow(hwnd)` (caveat: apps
> DirectX a veces devuelven negro con PrintWindow). Mecanismo validado; queda la puntería.

---

## 1. El modelo mental correcto: 3 actores (no 1)

El error tentador es pensar "un peer server-authoritative que hace todo". **No.** El render de
DayZ es client-only, así que hay **tres** actores y el mod-puente cose dos de ellos:

| Actor | Qué es | Qué ejecuta |
|---|---|---|
| **MCP server** | Proceso externo (Python+FastMCP, stdio). Es además el **HTTP server** al que el mod llama. | Traduce tools MCP ↔ comandos; mantiene la sesión; convierte DDS→PNG. |
| **CONTROL peer** | `MissionServer` (server diag) | spawn/seat/drive/world/weather — **sin renderer** |
| **CAPTURE peer** | `DayZDiag_x64` cliente (renderer activo) | cámara + captura + scene-query visual |

Implicación dura: **una build server-only (CI headless) NO puede capturar** — `MakeScreenshot`/
`SetCamera` no producen nada sin renderer. La captura exige un cliente renderizado. Los datos
(spawn, telemetría, raycast) sí salen server-only.

---

## 2. Cimientos verificados (Claude leyó el source esta sesión)

Todas con cita `file:line`. Guard: `—` = unguarded (vanilla); `DIAG` = requiere `DayZDiag_x64 -define=DIAG_DEVELOPER`.

**Llegar a un player controlable** (CONTROL):
- `proto native int Connect(UIScriptedMenu parent, string IpAddress, int port, string password)` — game.c:251 `—`
- `OnClientNewEvent(PlayerIdentity, vector pos, ParamsReadContext)` — missionserver.c:549 `—`
- `CreateCharacter(PlayerIdentity, vector pos, ParamsReadContext, string name)` — missionserver.c:499 `—`
- `InvokeOnConnect(PlayerBase, PlayerIdentity)` — missionserver.c:435 `—` (gate de "controlable")

**Escenario** (CONTROL):
- `CreateObjectEx(string type, vector pos, int iFlags, int iRotation)` — game.c:702 `—`
- `World.SetDate(...)` — usado en tu autospawn_init.c:15 · `World.SetTimeMultiplier(float)` — world.c:14 `—`
- `WeatherPhenomenon` — weather.c:28 `—`

**Vehículo** (CONTROL):
- `StartCommand_Vehicle(Transport, posIdx, seat, bool)` — human.c:1526 `—` (asiento conductor = `(t,0,0)`)
- `Car.SetThrottle/SetSteering/SetBrake/ShiftTo` — car.c:191/185/203/260 `—`
- `IsGettingIn()` / `IsGettingOut()` — human.c:727/728 `—` (predicado de "ya sentado")

**Cámara + captura** (CAPTURE — client-only):
- `SetCameraEx(int cam, const vector mat[4])` — enworld.c:56 `—` (pose por matriz)
- `GetCamera(int cam, out vector mat[4])` — enworld.c:59 `—` (lee pose, conserva roll)
- `MakeScreenshot(string name)` — proto.c:142 `—` ⚠️ **el proto existe pero el runtime se reporta ROTO** ([T165276](https://feedback.bistudio.com/T165276): crea solo carpeta vacía en cliente retail, reproducido hasta 1.19; quizá solo el exe **diag**). **NO asumir funcional** — fallback de captura en §6. Actualización 2026-11-03: en DayZDiag escribe un BMP si el cliente arranca con `-autotest` (§11).
- `SetWidgetWorld(RenderTargetWidget, world, int camera)` — enwidgets.c:705 `—` (render off-screen multi-cam; salida a textura, extracción a archivo también a validar)

**Transporte + serialización + escape**:
- `RestContext.GET(RestCallback, request)` / `POST(RestCallback, request, data)` — restapi.c:103/123 `—` (**async, no bloqueante**)
- `RestContext.GET_now/POST_now` — restapi.c:108/128 `—` (**bloqueante — NO usar en el tick**)
- `class RestCallback : Managed` — restapi.c:50 `—`
- `JsonFileLoader<T>.JsonLoadFile/JsonSaveFile` — jsonfileloader.c:105/134 `—` · `JsonSerializer` — gameplay.c:49 `—`
- `ExecuteEnforceScript(string expr, string mainFnName)` — game.c:776 `—` (send), pero el **resultado** del script-console es `DIAG`
- Tick hook del loop de comandos: `MissionGameplay.TickScheduler(float)` — missiongameplay.c:225 `—`

---

## 3. Arquitectura de transporte

```
Claude ──stdio/JSON-RPC──> MCP server (Python+FastMCP)
                              │  (es también un HTTP server local en 127.0.0.1)
              mod hace HTTP async ↑ pull comandos / push resultados
                              │
   @DayZ_MCP_Bridge (Enforce) ── dispatch en TickScheduler ──> CONTROL APIs (server)
                              └── reenvía a ──────────────────> CAPTURE APIs (client, vía RPC/SyncVar)
```

- **MCP↔Claude:** stdio (JSON-RPC, single-user local, cero red, patrón Blender/Unreal MCP).
- **MCP↔mod:** HTTP vía `RestApi`, pero el lado in-game usa los callbacks **async** `GET()/POST()`
  (restapi.c:103/123), **nunca** `*_now` dentro del tick (son *thread-blocking* — congelarían el
  sim 60 Hz por el RTT). El mod **pull**ea comandos y **push**ea resultados; el MCP server es el
  HTTP endpoint.
- **Fallback:** file-bridge (`OpenFile`/`FGets`/`FPrintln`, ensystem.c) para 100% offline/CI.
  Ojo regla OneDrive race del proyecto: el file-bridge va fuera de OneDrive.

---

## 4. Tool surface (102 tools (+ `exec_enforce` when an allowlist is configured))

El recuento sale de `tools/tests/test_install_mcp.py::PublicToolCountDocsTest`:
`build_app` → `app._tool_manager.list_tools()`, sin descartar tools del número
público. El diseño de 2026-06-06 abajo
era 11 tools / 6 dominios; eso ya no es la superficie instanciada.

`dayz_test_run` no espera a que el juego esté listo para “parecer éxito”: un arranque
que no confirma devuelve `status=failed` y `error_code` (no un campo `error`). El
código concreto viaja en `error_code` (p.ej. `instance_config_missing`); `run_id` no
es señal de éxito. No hace falta que cada conductor reinvente un poll de 120 s.

Mapeadas a las APIs verificadas. 9 unguarded, 2 `DIAG`. (superficie inicial, 2026-06-06)

- **session:** `session_connect` (Connect + OnClientNewEvent) · `session_status` (player listo?) · `session_disconnect`
- **world:** `world_spawn` (CreateObjectEx) · `world_time_set` (SetDate/SetTimeMultiplier) · `world_weather_set` (WeatherPhenomenon)
- **vehicle:** `vehicle_enter` (StartCommand_Vehicle) · `vehicle_control` (client throttle/steer/brake)
- **scene:** `scene_raycast` (DayZPhysics.RaycastRVProxy + GetCrosshairObject) — "ver" sin pixeles
- **camera+capture:** `camera_set` (también con foco)/`camera_get`, `camera_path_play` (también `mode="release"`) · `gameplay_state` (lectura de controles, HUD y flag de simulación del bridge, sin lease) · `capture_screenshot` (MakeScreenshot **o** window-grab fallback → PNG→base64 ImageContent — ver §6)
- **exec (breakglass, `DIAG`):** `exec_enforce` (ExecuteEnforceScript) — **solo** para lo no mapeado, con whitelist
- **telemetry:** `telemetry_read` (XML/CSV del AutoTestFixture / JSON-lines)

Patrón de diseño (de prior-art Blender/Unreal MCP): `get_property`/`set_property` genéricos donde
quepa, `status()` antes de mutar, errores de negocio vía MCP `isError` (no excepción de protocolo).

### 4.1 Familia UI (2026-08-19; runs `08343f0c`, `fdf07db7`)

Verbos: `ui_tree`, `ui_set_text`, `ui_click`, `ui_dialog`, `ui_reload_layout`, `ui_focus`.
`ui_focus` da el foco de teclado a un widget por nombre y responde `ok` solo si
`GetFocus()` devuelve el que se pidio; un widget sin inputs contesta `found` con
`focus_not_taken`. Existe porque el relleno del estado Focus de
`ButtonWidget/EmptyHighlight` no se puede observar de ninguna otra forma sin
un humano al teclado, y `ui_click` no da foco: llama `OnClick` directamente.
Medido in-game, no re-derivado.

`ui_reload_layout` recarga un `.layout` desde `$profile:` en el cliente vivo y
devuelve los rects del motor. El fichero se relee en **cada** llamada. El prefijo
de addon lo sirve el PBO y **solo** el PBO. `FileExist` guarda contra un CTD
dentro de `CreateWidgets`. Un segundo `CreateWidgets` apila en vez de reemplazar.

---

## 5. Readiness protocol (resuelve "¿ya está listo?")

MCP es petición/respuesta; DayZ es tick-based y asíncrono. Cada comando devuelve un **job-id** y el
modelo consulta hasta que el **predicado de completitud** se cumple (el mod los evalúa en el tick):

| Comando | Predicado de "listo" |
|---|---|
| spawn player | entity existe **AND** `InvokeOnConnect` disparado |
| seat | `IsGettingIn()==false` + 1-2 ticks de asentamiento |
| drive | delta de posición/`GetSpeedometer()` > umbral |
| screenshot | archivo existe **AND** size>0 **AND** `GetCamera` == pose comandada |

Sin esto, el agente hace blind-poll o `sleep` fijo → frágil. El POC debe traer ya este protocolo.

---

## 6. Pipeline visual (la parte incierta — ver caveat MakeScreenshot)

1. **Condicionar** escena: `SetDate` + `SetTimeMultiplier(0)` + weather despejado → frame reproducible.
   ⚠️ `SetTimeMultiplier(0)` **congela TODA** la simulación (animaciones incluidas). No congelar
   mientras se espera una animación (p.ej. get-in) o se deadlockea: condicionar **después** de sentar.
2. **Encuadrar:** `SetCameraEx(pose)` por ángulo (orbital), `GetCamera` para medir/registrar.
3. **Capturar — INCIERTO:** intentar `MakeScreenshot` → **DDS** (salida observada en
   `%localappdata%\DayZ\ScreenShots\`, nombre con timestamp, no determinista). ⚠️ **Reportado
   no-funcional** en cliente retail (crea la carpeta vacía, [T165276](https://feedback.bistudio.com/T165276));
   incierto en el exe **diag** (un reporte sugiere que solo ahí funcionaba). **Fallback fiable si
   falla: captura de ventana externa** del cliente renderizado (screen-grab nativo / computer-use) —
   reintroduce dependencia de ventana, pero NO de teclas SO. **El POC visual decide cuál sirve; no
   construir la fase visual sobre `MakeScreenshot` hasta confirmarlo in-game.**
4. **Entregar:** si la fuente es DDS → conversión **out-of-band** en el host (Pillow/ImageMagick):
   DDS→PNG, downscale <1 MB (límite ImageContent), base64 → MCP `ImageContent`. Si es window-grab,
   ya es PNG. No hay encoder PNG in-engine.
5. **Multi-cam off-screen** (a validar): `SetWidgetWorld` + `RenderTargetWidget` para varias cámaras
   sin mover la del player — pero la extracción de esa textura a archivo también está sin verificar.

Riesgo de **stale-frame**: el render puede ir 1-2 frames por detrás del `SetCameraEx`; gate por
estabilidad antes de capturar o la imagen "medida" miente.

### 6.1 Resolución entregable y zoom (upgrade 2026-06-28)

El techo de ~25k tokens por respuesta de tool (CONFLICT-1, Claude Code #9152) limita el **payload
base64**, no los píxeles. Calibrado offline sobre un grab real (`fase3-evidence-subject.png`,
1302×776 nativo):

| Vía | Ancho útil dentro de 25k tokens |
|---|---|
| PNG (legacy) | **199 px** ← por esto las capturas eran ilegibles |
| JPEG q82 (default nuevo) | **588 px** |
| JPEG q70 | ~704 px |

Cuatro palancas, todas dentro del mismo presupuesto:

1. **JPEG en vez de PNG** (default). Un frame foto-realista comprime ~5-8× mejor. `image/jpeg`
   es válido como ImageContent; PNG sigue seleccionable (`fmt="png"`).
2. **`crop`** (`"center"`, `"center:0.4"`, o bbox normalizada `"l,t,r,b"`) — recorta ANTES del
   downscale a presupuesto → gasta todo el presupuesto en el sujeto (zoom de software). Fail-open:
   spec inválida devuelve el frame entero, nunca se pierde la captura.
3. **Zoom óptico in-game** vía `camera_set(fov=...)`. **Patrón de dos disparos**: wide (`fov≈70`)
   para verdict de encuadre/orientación + tight (`fov≈25-35` o acercar `cam_pos`) para detalle.
   El tight llena el frame con el sujeto a resolución nativa antes de cualquier downscale →
   detalle sin pérdida por compresión. Mejor que `crop` cuando el sujeto es pequeño en el wide.
4. **Canal dual (`save_fullres=True`)** — escribe el frame full-res a disco y devuelve su ruta en
   un bloque de texto JSON junto al thumbnail inline. El cap de 25k es solo sobre la salida del
   tool; el agente abre el JPEG full-res por el canal de lectura de imagen normal → **detalle
   ilimitado para el verdict fino**, thumbnail minúsculo para el vistazo rápido. Destino:
   `save_dir` > `$DAYZ_MCP_CAPTURE_DIR` > `<temp>/dayz_mcp_captures` (ruta absoluta).

Default sin `save_fullres` devuelve un único `Image` (ahora JPEG) — backward-compatible.

---

## 7. Seguridad — fail-closed desde el día 1 (no fase final)

`RestApi` habla con URLs arbitrarias **sin auth**, y el send-path de `ExecuteEnforceScript`
(playerbase.c:5982) ejecuta Enforce arbitrario server-side. Combinado = agujero de
server-takeover. Por R6 (fail-closed), de salida:

- **Bind 127.0.0.1** (nunca 0.0.0.0); fallar si no se puede constatar el binding.
- **API-key/token** por request (header `Authorization`); rechazar si falta.
- **Whitelist de comandos**; `exec_enforce` solo con allowlist de símbolos, tratado como breakglass
  auditado, no como tool universal (invita al modelo a saltarse las tools tipadas → mutaciones no auditables).
- Pinear un **snapshot de `ERPCs`** + hash de versión DayZ y validar en el handshake (los opcodes RPC
  son posicionales; un parche vanilla que inserte un enum desplaza todos y misrutea en silencio).

---

## 8. Plan de build por fases

| Fase | Entrega | Esfuerzo | Desbloquea |
|---|---|---|---|
| **0. POC** ⭐ | round-trip **async no bloqueante** + readiness ACK, server-only: `query_player_state` → mod despacha por callback `RestApi` desde TickScheduler → devuelve posición con correlation-id | ~1 sem | de-risca lo crítico: transporte sin bloquear el tick + protocolo de readiness |
| 1. Control | `world_spawn` + `vehicle_enter` (con `IsGettingIn`) | med | escenario + conducir sin input SO |
| 2. Observación | `scene_raycast` + `telemetry_read` (verdict sin pixeles) | low | tests headless |
| 3. Visual | cámara + `capture_screenshot` — **primero resolver MakeScreenshot vs window-grab** (ver §6); necesita cliente renderizado | med→alto | "ver" multi-ángulo |
| 4. MCP completo | tool surface entera + security + packaging/install | med | el end-goal |

**El POC (fase 0) es el de mayor leverage**: si el round-trip async + readiness funciona sin
estancar el sim, el resto es ingeniería sobre APIs ya verificadas. Es el primer in-game test real.
**Mover la decisión MakeScreenshot/window-grab a un mini-test temprano** (barato: una llamada +
mirar la carpeta) para no diseñar la fase 3 sobre una API rota.

---

## 9. Riesgos y límites honestos

- **`MakeScreenshot` reportado roto** ([T165276](https://feedback.bistudio.com/T165276)): carpeta vacía en retail → la captura puede tener que caer a **window-grab externo** (rompe el "sin captura de ventana"; control/datos siguen native). Confirmar en un mini-test antes de la fase 3.
- **Bloqueo del loop:** `*_now` en el tick congela 60 Hz por el RTT → usar callbacks async. (decidido)
- **Headless no captura:** server-only no rinde → la fase visual exige cliente con renderer.
- **Time-freeze deadlock:** `SetTimeMultiplier(0)` para animaciones pendientes → ordenar conditioning.
- **DIAG_DEVELOPER asimétrico:** el *resultado* de `exec_enforce` (script-console) es `#ifdef DIAG_DEVELOPER` (scriptconsoleenfscripttab.c:210) aunque el send sea `#ifdef DEVELOPER` → el harness exige build `DIAG_DEVELOPER`.
- **Stale-frame** en screenshots (best-of-N por frame-diff: `choose_stable_frame` elige el frame de menor delta adyacente; no hay umbral de rechazo).
- **Version drift** de opcodes RPC (pinear + validar en handshake).
- **BattlEye / filePatching** en loops de hot-reload (0x00020005) — ya cubierto por tu infra diag.
- **Concurrencia:** una instancia DayZDiag = un dueño; sin lock, dos tool-calls corrompen estado/cámara.

---

## 10. Nivel de verificación

- **Verificado por Claude** (leído en source esta sesión, el proto existe): TODAS las APIs de §2 — Connect, OnClientNewEvent/CreateCharacter/InvokeOnConnect, CreateObjectEx, SetTimeMultiplier, StartCommand_Vehicle, Car setters, IsGettingIn, SetCameraEx/GetCamera, SetWidgetWorld, RestApi GET/POST async y `*_now`, RestCallback, JsonFileLoader/JsonSerializer, ExecuteEnforceScript, TickScheduler. **`MakeScreenshot`: el proto existe (proto.c:142) pero su RUNTIME se reporta roto — ver abajo.**
- **De W2 (subagentes) + prior-art web, NO re-verificado por mí:** los patrones MCP (Blender/Unreal/Unity/Godot), límites de ImageContent (<1 MB), y los comportamientos runtime (latencia por tick, frame-lag de captura, `WeatherPhenomenon.Set`).
- **Reportado roto por fuente externa (verificado por el usuario):** `MakeScreenshot` — feedback tracker [T165276](https://feedback.bistudio.com/T165276) (carpeta vacía en retail hasta 1.19; posible solo en diag). El diseño lleva fallback window-grab. Resuelto en §11: escribe con `-autotest`, en diag y en retail (offline y con BattlEye).
- **A confirmar in-game (no verificable offline):** latencia del round-trip async; que el cliente diag spawnee controlable vía `Connect` programático; que la captura refleje la pose sin lag; y **si `MakeScreenshot` funciona en el exe diag** (mini-test temprano).

El primer gate real es el **POC (fase 0)**; la incógnita `MakeScreenshot` se resuelve con un mini-test aparte antes de la fase 3.

---

## 11. Probe in-game 2026-11-03 — `MakeScreenshot` sí escribe con `-autotest` (issue #315)

> **Verificado end-to-end por Claude** en DayZDiag 1.30.164.200 con un mod de prueba fuera del repo
> (`MCPShotProbe`: `MakeScreenshot` desde un `modded MissionGameplay`, comprobando `FileExist` frame a
> frame). Cinco procesos lanzados a mano por WMI, porque `dayz_test_run` no admite argumentos de
> cliente; todos salieron con `RequestExit`.

| Variante | Línea de comandos del cliente | Capturas con fichero |
|---|---|---|
| (a) | `-connect` + `-autotest=$profile:autotest_empty.json` | 5 de 5 |
| (b) | offline `-mission` + `-autotest` | 8 de 8 |
| (c) | `-connect` sin `-autotest` | 0 de 5 |
| (c2) | offline `-mission` sin `-autotest` | 0 de 6 |

- **Lo activa el motor.** Con `-connect` los scripts no entran en `AutoTestLaunch` (`dayzgame.c:2124-2142`;
  el probe lee `m_AutotestEnabled=0`), pero el motor añade `AUTOTEST,LOG_TO_FILE,LOG_TO_SCRIPT` a los
  defines de todos los módulos y escribe en el RPT `ENGINE : Screenshot successfully saved into …` por
  cada captura. Sin `-autotest`, ninguna línea así.
- **Formato.** Siempre BMP de 24 bits del fotograma compuesto (mundo + HUD + menús), a la resolución de
  `-x/-y` (1280×720 = 2 764 854 B), aunque el nombre acabe en `.png`, `.jpg` o `.dds`.
  - Con un nombre `$…`, la ruta exacta que se pasa, sin añadir extensión.
  - Sin `$`, `$profile:ScreenShots/DD.MM.YYYY H.MM.SS.mmm-<nombre>.bmp`. La doc de `proto.c:136-141`
    (DDS, carpeta `ScreenShotes`) no coincide.
  - Sin `-autotest`, ese nombre crea la carpeta `ScreenShots` vacía y nada más (el probe de junio no la vio).
- **Tiempo y ventana.** El fichero ya existe en la primera actualización de script tras la llamada (el
  probe la cuenta como su segundo frame, porque también comprueba nada más llamar), y el RPT anota
  `saved` 8-18 ms después de la llamada. Pasa con la ventana en primer plano, detrás de otra y
  minimizada.
- **Dónde.** En el `-profiles=` del cliente. El servidor dedicado (`NO_GUI`) no renderiza ni captura.
- **Efectos de `-autotest`.**
  - Cada `Print` sale también en el RPT: puede duplicar coincidencias en `logs_since` y `wait_for`.
  - Código vanilla bajo `AUTOTEST`: `debug.c:274`, `entityai.c:3942`, `dayzgame.c:2489-2495`.
  - Sin `-connect` y con un JSON de autotest que se carga bien (`m_AutotestEnabled=1`,
    `dayzgame.c:2366-2369`), el runner vanilla cierra el juego en cuanto termina (`missiongameplay.c:232-245`).
    Con `-autotest` sin valor la carga falla, el runner no se activa y no cierra nada, pero la captura
    funciona igual.
- **Segunda ronda, mismo día:**
  - **Basta `-autotest` sin valor.** Activa el modo y la captura igual, así que el launcher no necesita
    un JSON.
  - **Retail (build RELEASE) también captura con `-autotest`**, probado en offline (`-mission`), y no
    captura sin él. En retail el flag solo añade el define `AUTOTEST`, sin `LOG_TO_*`.
  - Observado una vez: un `DayZ_x64.exe` lanzado sin `DayZ_BE.exe` actualizó BattlEye al conectar y cayó
    al spawn con `0x000400F0 (Game restart required)`, contra un servidor local con `BattlEye = 0`. Con
    `DayZ_BE.exe` sí conectó (tercera ronda). No se aisló si es una exigencia general.
  - **Coste del frame de la captura**, con el juego sin limitar:
    - 1920×1080 (mediana de 4-6 ms por frame): 12-20 ms, en 11 muestras de una corrida de Diag.
    - 3840×2160 en retail (mediana de 5-10 ms): 31-69 ms en 8 muestras, más 120 y 179 ms en las dos
      primeras capturas de la corrida offline, justo después del spawn.
    - Con la ventana sin foco y el juego a ~52 ms por frame, la captura apenas se nota.
- **Tercera ronda (BattlEye):** retail lanzado con `DayZ_BE.exe 0 1 1 -exe DayZ_x64.exe` (la línea del
  launcher oficial) y `-autotest`, contra un servidor con `BattlEye = 1`, **captura y no lo expulsan**
  en dos sesiones de unos 2,5 y 3 minutos.
  - Sin `-noPause`, con la ventana sin foco, el cliente deja de renderizar: `MakeScreenshot` espera al
    siguiente frame renderizado y de las peticiones acumuladas solo escribe la última. Con `-noPause`
    captura también en segundo plano.
- **No verificado:**
  - que BattlEye del servidor estuviera activo: el del cliente está confirmado, el del servidor solo
    configurado, y no deja rastro en sus logs;
  - un servidor con firmas (`verifySignatures = 2`): las pruebas usaron `0`;
  - la sesión bloqueada o la pantalla apagada;
  - un run gestionado con `@DayZ_MCP`.
- **Estado.** `capture_screenshot` sigue con window-grab. Usar esta vía exige añadir `-autotest` a la
  política sellada del cliente (`tools/dayz_mcp/dayz_test_worker.py:669`) y un comando de cliente en el
  puente (PBO). El informe con comandos, extractos del RPT y el esbozo está fuera del repo, en el vault
  del dueño: `AI/10_Projects/DayZ_MCP/research/2026-11-03-makescreenshot-autotest-claude.md`.
