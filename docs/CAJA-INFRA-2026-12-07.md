# CAJA-INFRA (2026-12-07) — `box_turn` con la caja libre y el `AddonBuilder` de DayZ Tools

Tarjeta `t_fe0ca203` (board `lfvstorage`). Sale de `t_cd2c32e7` (EFT-PROFUNDO), que
esquivó las dos averías por su cuenta. Este documento fija el diagnóstico medido, el
criterio decidido y lo que queda por hacer.

## 1. `box_turn` daba la caja por ocupada indefinidamente

### Síntoma medido

```
{"box_turn": "unreadable", "exit": 70, "read": "udp_holder"}
```

tras 10 s (`shared_box_queue.FAILED_READS_S = 10.0`), **con la caja sin ningún
`DayZ*.exe` vivo**. Repetido 3 veces el 2026-12-07 (`turno3.log`, 3 intentos rc=70).

### Causa

`orphan_guard.snapshot_udp_port_holders()` devolvía una fila de la tabla UDP con
`name: null` y un PID que ya no existía (`{"port": 2994, "pid": 37548, "name": null}`,
recibo en `gates/EFT-PROFUNDO/evidencias/motor/diagnostico-caja.log`).

- `box_turn._udp_scan` marcaba **todo** titular sin nombre como indeterminado.
- `box_turn._udp_reason` lo convertía en `scan_unknown`.
- `Turn._gate` contaba cada pasada como lectura fallida; 10 s de fallos →
  `unreadable`, rc 70, y el turno muere aunque la caja esté libre.
- Efecto colateral: la FIFO se llenaba de entradas `box_wait` que no podían reclamar
  la caja.

### Criterio decidido

**Un titular sin nombre con PID muerto no puede ser un motor y se ignora. Uno con PID
vivo, o con PID que nadie puede atribuir (`null`), sigue ocupando.** Es fail-closed:
la ambigüedad nunca libera la caja, solo la descarta la certeza de que el dueño del
socket ya no existe.

Se aplica en dos capas, con el mismo predicado
(`orphan_guard.is_pid_alive`, que lee como vivo cualquier error de acceso):

1. **Fuente** — `orphan_guard.snapshot_udp_port_holders()`: una fila sin nombre cuyo
   PID no vive se descarta y se cuenta en la clave nueva `stale` del resultado (hoy 0
   en operación normal; >0 explica un «la caja está libre pero el árbitro no da
   turno»). Además, si la foto de nombres vino vacía (ToolHelp/WMI falló bajo carga),
   se reintentan los nombres con `psutil` antes de declarar ninguna fila
   indeterminada.
2. **Consumidor** — `box_turn._udp_scan()`: mismo criterio, para que un `orphan_guard`
   viejo (o un snapshot inyectado) no vuelva a matar el turno.

### Quién lo arregla

Arreglado en el upstream `willy92wins/dayz-mcp` (copia de trabajo `P:\DayZ_MCP_dev`),
rama **`caja-infra-udp-c4ae568d`** sobre `c4ae568d`, commit al final de este documento.
Ficheros: `tools/dayz_mcp/orphan_guard.py`, `tools/dayz_mcp/box_turn.py`,
`tools/tests/test_orphan_guard_udp.py`, `tools/tests/box_turn_helpers.py`,
`tools/tests/box_turn_driver.py`, `tools/tests/test_box_turn_f3.py`,
`tools/tests/test_box_turn_udp_stale.py` (nuevo).

Pruebas: `tests.test_box_turn_udp_stale` (9 casos nuevos, unitarios y de punta a punta)
y `tests.test_orphan_guard_udp` (20 casos, 4 nuevos). Regresión: ver §3.

### Mientras no esté desplegado

Si una lane ve `rc=70` / `read=udp_holder` con la caja libre (sin `DayZ*.exe` vivo),
**no es la caja: es este defecto**. No reintentar en bucle ni tocar `m1.espera`; usar
el conductor con el criterio nuevo (o esperar al merge de la rama). El `stale` del
snapshot dice cuántas filas muertas se están viendo.

## 2. `AddonBuilder` de DayZ Tools

### Estado medido (2026-12-07 22:2x)

| fichero | bytes | sha256 | papel |
|---|---:|---|---|
| `Bin\AddonBuilder\real\AddonBuilder.exe` | 1.479.600 | `c113de9c…b45e1` | **original**, con su nombre y su config al lado |
| `Bin\AddonBuilder\AddonBuilder.exe` | 12.800 | `1715b726…27fd0` | shim v2 (lanzador oficial) |
| `Bin\AddonBuilder\AddonBuilder.real.exe` | 1.479.600 | `c113de9c…b45e1` | copia renombrada del original; **NO usar** (renombrada reproduce el FATAL) |
| `state\backup-20261207-ab\AddonBuilder.original.ORIGINAL.exe` | 1.479.600 | `c113de9c…b45e1` | backup |

`install_ab_shim.ps1 -Check` → `OK: shim v2 activo (original en real\)`.

### Decisión

**Se adopta la ruta oficial actual: `AddonBuilder.exe` (shim v2) → `real\AddonBuilder.exe`.
No se restaura el binario original en el `.exe` raíz.**

Motivo medido: el binario renombrado (`AddonBuilder.real.exe`) sigue reproduciendo
`ConfigurationErrorsException … 0x80131040` y **sale con rc=0 pese al `[FATAL]`**. Volver
al original en la raíz devolvería ese falso OK y perdería el guard de disco/slots y la
validación de PBO. El original no está perdido: está byte-idéntico en `real\`, que es
donde su `.config` resuelve el ensamblado `AddonBuilder`.

### Verificación por ejecución (no por informe)

- Build real de sonda (`LFV_CajaInfraSonda`, `-packonly`): `Build Successful`, **rc=0**,
  PBO de 327 B validado por la propia shim (`VALIDO ok 2 entradas 327 bytes`).
- Build roto (origen inexistente): **rc=11**, `[ab-shim] FALLO rc=11` (antes: rc=0).
- `C:\tmp\lfv-guard\tools\test_ab_shim.py`: **14/14 OK** (incluye `FATAL` con rc=0 → 10,
  el caso exacto de la shim v1). El doble `E:\lfv-build\_fixtest\fakeab` faltaba y se
  reconstruyó para poder correrlo.
- Cada build deja recibo en `state\ab-receipts.jsonl` (rc real, rc devuelto, PBO, motivo).

### Consecuencia para las lanes

El escape privado de EFT-PROFUNDO (`gates/EFT-PROFUNDO/tools/prepara_addonbuilder.py`
+ `LFV_ADDONBUILDER`) **ya no hace falta**: la ruta oficial compila. Mantener el override
no rompe nada, pero empaquetar por una copia privada deja el build fuera de los recibos
y del gate v2. Usar `C:\Program Files (x86)\Steam\steamapps\common\DayZ Tools\Bin\AddonBuilder\AddonBuilder.exe`.

Riesgo residual declarado: `AddonBuilder.real.exe` sigue en la carpeta raíz y es una
trampa (parece el original y devuelve falso OK). Recomendación para RP: moverlo a
`state\backup-20261207-ab\` o borrarlo; no se toca aquí porque la instalación no es de
esta tarjeta.

## 3. Regresión ejecutada

Intérprete: venv propio con `tools/requirements-mcp.txt` (mcp 1.27.2, Pillow 12.2.0,
psutil 7.2.2). El `python` de Hermes trae mcp 2.x y no puede importar
`dayz_mcp.server` (FastMCP), así que la suite no corre con él.

Módulos: `test_box_turn_f3`, `test_box_turn_failed_reads`, `test_box_turn_hold`,
`test_box_turn_udp_stale`, `test_box_start_failed_reads`, `test_box_wait_failed_reads`,
`test_box_occupancy`, `test_box_port_occupancy`, `test_box_port_wait`,
`test_box_holder_6330`, `test_box_use_state`, `test_box_reservation_m1`,
`test_ff_483_postmerge`, `test_orphan_guard_udp`, `test_fb_dae1_lifecycle_recovery`.

Resultado: **467 tests, `OK (skipped=3)`** en 230 s (incluye
`test_fb_dae1_lifecycle_recovery`). La primera pasada dio 1 fallo real —
`test_p3_wait_s_isfinite_udp_unknown_wins_and_invalid_ticket_clears` usaba una fila sin
nombre con `pid: 2`, que en este host está muerta; con el criterio nuevo el `dayz` gana.
Se corrigió el fixture a un PID vivo (`os.getpid()`), que es lo que ese test quiere
medir: «indeterminado gana sobre un DayZ nombrado».

### Cambios de contrato que un test viejo podía notar

- `snapshot_udp_port_holders()` devuelve una clave más, `stale` (entero). Los
  consumidores leen `known`/`holders`; nadie compara el dict entero fuera de los tests.
- Un snapshot sintético con `{"name": null}` y un PID inventado **ya no bloquea**. Los
  tests que querían ejercitar «titular vivo sin nombre» usan ahora `os.getpid()`.
- `box_turn_driver` acepta `udp_stale_reads` (fila con PID muerto garantizado) además de
  `udp_unnamed_reads` (fila con PID vivo), que antes usaba el PID fijo 4242.

## 4. Entrega

- Rama: `caja-infra-udp-7067281` (rebasada sobre `origin/main 70672814`), commit
  `58be731b` «fix(box): a UDP holder whose pid is gone no longer holds the box for
  ever». Copia de trabajo durable del árbol: `E:\lfv-build\CAJA-INFRA-t_fe0ca203\wt`.
- PR: **https://github.com/willy92wins/dayz-mcp/pull/520** (draft; no fusionar sin
  revisión). CI de GitHub al cerrar esta tarjeta: `whole suite shard 1..4/4` (Windows
  3.11 y 3.14) **SUCCESS** y `Linux port` (3.11 y 3.14) **SUCCESS**; solo el `fast tier`
  de Windows seguía `IN_PROGRESS` (es un subconjunto de la suite que ya pasó).
- Recibo de regresión de esta entrega:
  `repos/LFVStorage-audits/CAJA-INFRA-t_fe0ca203/regresion-20261207.log`.
