# DayZ_MCP - location map

Generated 2026-11-01 19:29:07 UTC by `tools\gen-project-map.ps1`.
Este mapa indica DÓNDE están las cosas. El estado actual vive en `HANDOFF.md`.
Regenerar tras mover o cambiar archivos: `powershell -NoProfile -ExecutionPolicy Bypass -File tools\gen-project-map.ps1`.
Tamaños tomados al generar; KB = KiB (1024 bytes), redondeados al entero más cercano.

## Anchors

| What | Path |
|---|---|
| Dev / docs | `.` (raíz del repositorio) |
| Mod source (censo Enforce) | `addon` |
| Tools | `tools` |
| Tests | `tools\tests` |
| 296-servermod: parámetro MCP y composición de request | `tools/dayz_mcp/server.py`, `tools/dayz_mcp/dayz_test_tool.py` |
| 296-servermod: payload v3 y acreditación de roles/rutas | `tools/dayz_mcp/dayz_test_request.py`, `tools/dayz_mcp/request_path_authority.py` |
| 296-servermod: argv y provenance del sello de mods | `tools/dayz_mcp/dayz_test_worker.py`, `tools/dayz_mcp/dayz_test_storage.py` |
| 296-servermod: pruebas públicas y preflight | `tools/tests/test_server_only_mods.py`; regresiones en `test_dayz_test_request.py`, `test_dayz_test_tool.py`, `test_dayz_test_worker.py`, `test_dayz_test_storage.py`, `test_request_path_authority.py` bajo `tools/tests/` |
| B1-P2: préstamo de profile, transición recuperable y reconciliación de endpoint | `tools/dayz_mcp/loopback.py` |
| B1-P2: regresiones de salida abrupta sin finally y prior presente/ausente | `tools/tests/test_b1p2_profile_not_persisted.py` |
| Expansion AI adapter (optional PBO) | `addon_expansion_ai/` (`$PBOPREFIX$`, `config.cpp`, `scripts/5_Mission/MCPExpansionAI.c`); guide `docs/expansion-ai-adapter.md` |
| Expansion AI adapter: `ai_group_state` (90f9) | `addon_expansion_ai/scripts/5_Mission/MCPExpansionAI.c` (DispatchAIGroupState); tool en `tools/dayz_mcp/server.py`; admisión en `tools/dayz_mcp/loopback.py` y `tools/dayz_mcp/bridge_readiness.py`; `tools/tests/test_xai_group_state.py`; doc en `docs/expansion-ai-adapter.md` |
| Expansion AI adapter: `ai_emote` (36fa NPC) | `addon_expansion_ai/scripts/5_Mission/MCPExpansionAI.c` (DispatchAIEmote); parámetro `object_id` de `actor_emote` en `tools/dayz_mcp/server.py`; admisión en `tools/dayz_mcp/loopback.py` y `tools/dayz_mcp/bridge_readiness.py`; `tools/tests/test_xai_emote.py`; doc en `docs/expansion-ai-adapter.md` |
| Build failure block of `dayz_test_run` (packer errors on stderr) | `tools/dayz_mcp/build_report.py`; pruebas en `tools/tests/test_build_report.py` |
| Stale AddonBuilder working copy check of `dayz_test_run` | `tools/dayz_mcp/working_copy.py`; pruebas en `tools/tests/test_working_copy.py` |
| Plans | `plans` |
| Reviews | `reviews` |
| Decisions | `decisions` (ausente en este checkout) |
| Server logs (RPT + script.log) | `_server\profiles` (ausente en este checkout) |
| Client logs (RPT + script.log) | `_client\profiles` (ausente en este checkout) |
| Destino PBO | `tools/pack-addon.ps1`: parámetro `-Destination`; evidencias de builds en `reviews/` |

## HANDOFF: cuánto leer

En `HANDOFF.md`, leer el bloque entre `<!-- LIVE-STATE:START -->` y `<!-- LIVE-STATE:END -->`.
Detener la lectura inicial en `LIVE-STATE:END`; buscar después solo las secciones necesarias.
No fijar números de línea, límites de lectura ni tamaños: el bloque cambia en cada cierre.
El histórico separado, si existe, está en `HANDOFF-ARCHIVE.md`.

## Enforce scripts (29 files, 893 KB)

Rutas relativas a la fuente del mod: `addon`.
Censo de `scripts/**/*.c`; no se atraviesan ni se cuentan reparse points (incluidos junctions).

**4_World/**

- `scripts/4_World/MCP_ActionHold.c` - 29 KB
- `scripts/4_World/MCP_AnimTimeline.c` - 14 KB
- `scripts/4_World/MCP_BotState.c` - 472 B
- `scripts/4_World/MCP_CarDoor.c` - 4 KB
- `scripts/4_World/MCP_CarScript.c` - 20 KB
- `scripts/4_World/MCP_DiagPlugins.c` - 3 KB
- `scripts/4_World/MCP_Emote.c` - 2 KB
- `scripts/4_World/MCP_HeldInput.c` - 1 KB
- `scripts/4_World/MCP_InventoryMove.c` - 7 KB
- `scripts/4_World/MCP_LookAt.c` - 34 KB
- `scripts/4_World/MCP_PlayerCare.c` - 15 KB
- `scripts/4_World/MCP_PlayerMove.c` - 34 KB
- `scripts/4_World/MCP_PlayerTrace.c` - 17 KB
- `scripts/4_World/MCP_PlayerTriggers.c` - 6 KB
- `scripts/4_World/MCP_Weapon.c` - 37 KB

**5_Mission/**

- `scripts/5_Mission/MCP_ActionCursor.c` - 7 KB
- `scripts/5_Mission/MCP_BotControl.c` - 10 KB
- `scripts/5_Mission/MCP_CameraPath.c` - 11 KB
- `scripts/5_Mission/MCP_InfectedDrive.c` - 4 KB
- `scripts/5_Mission/MCP_SurvivorDrive.c` - 8 KB
- `scripts/5_Mission/MCPBridge.c` - 237 KB
- `scripts/5_Mission/MCPCallbacks.c` - 2 KB
- `scripts/5_Mission/MCPChatLog.c` - 12 KB
- `scripts/5_Mission/MCPClientBridge.c` - 252 KB
- `scripts/5_Mission/MCPDialogController.c` - 17 KB
- `scripts/5_Mission/MCPJobRunner.c` - 3 KB
- `scripts/5_Mission/MCPMessages.c` - 52 KB
- `scripts/5_Mission/MCPVehicleEject.c` - 12 KB
- `scripts/5_Mission/MissionGameplay.c` - 2 KB
- `scripts/5_Mission/MissionServer.c` - 3 KB

- **config.cpp** -> `addon\config.cpp` (536 B)

## Build / test entry points

Rutas relativas a `tools/`. Scripts `.ps1`, `.bat` y `.cmd` en su raíz y en
`_session_coordination/`, `publish/` y `spike0/` (recursivos, sin reparse points).
Se excluyen dependencias, entornos virtuales, fixtures y archivos de trabajo de otras carpetas.
Los módulos unittest están en `tools/tests/`; el gate de este mapa es `tests.test_docs_truth`.

- `_session_coordination/process-identity-probe.ps1`
- `_session_coordination/process-native-query-probe.ps1`
- `clear-app-steam-shadow.ps1`
- `deploy-addon.ps1`
- `gen-project-map.ps1`
- `install-mcp.ps1`
- `mcp-grab.ps1`
- `pack-addon.ps1`
- `process-guard.ps1`
- `run-tests.ps1`

## Docs in this project

Documentos `.md` de la raíz; el mapa se excluye del inventario para evitar autorreferencia.
- `HANDOFF.md` - estado vivo; leer hasta `LIVE-STATE:END`.
- `AGENTS.md` - 1269 B, touched 2026-11-27 (UTC)
- `ARCHITECTURE-DECISIONS.md` - 14 KB, touched 2026-11-01 (UTC)
- `CHANGELOG.md` - historial append-only; crece con cada cambio, sin tamaño fijado.
- `CLAUDE.md` - 8 KB, touched 2026-11-27 (UTC)
- `dayz-harness-apis.md` - 26 KB, touched 2026-11-01 (UTC)
- `dayz-mcp-architecture.md` - 25 KB, touched 2026-11-10 (UTC)
- `GATES.md` - 4 KB, touched 2026-11-01 (UTC)
- `product-spec.md` - 78 KB, touched 2026-12-25 (UTC)
- `QUICKSTART.md` - 17 KB, touched 2026-12-25 (UTC)
- `README.md` - 9 KB, touched 2026-12-25 (UTC)
- `docs/README.md` - 2 KB, touched 2026-12-17 (UTC)
- `docs/INSTALL.md` - 27 KB, touched 2026-12-25 (UTC)
- `docs/TOOLS.md` - 15 KB, touched 2026-12-25 (UTC)
- `docs/HOW-IT-WORKS.md` - 3 KB, touched 2026-12-11 (UTC)
- `docs/LIMITS.md` - 12 KB, touched 2026-12-26 (UTC)

## Reparse points omitidos

Se comprueba `FILE_ATTRIBUTE_REPARSE_POINT` (`0x400`) antes de descender o contar.
Ninguno encontrado dentro de los directorios censados.
