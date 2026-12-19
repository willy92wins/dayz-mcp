# Reference index

The README is the one-screen overview. Everything it used to carry in full is
here, plus the operational guides that were already in `docs/`.

## Start here

- [QUICKSTART.md](../QUICKSTART.md) — the five steps from the Workshop item and
  the v1.6 release to an agent reading live state; the clone (development) route
  is in its second half.
- [llms-install.md](../llms-install.md) — the install guide an AI agent
  follows: the Workshop mod, the release wheel with `uv`, and
  `dayz-mcp setup --json`.

## Reference

- [INSTALL.md](INSTALL.md) — requirements, the installer and its per-client
  registration (`-Register`, `-Clients`, pinning, supervisor, client mode), run
  modes, the host checks before a first test run, the Steam and app-shell
  traps, the machine-local pieces, and the test commands.
- [TOOLS.md](TOOLS.md) — the tool surface: the development loop as tools, the
  server-side verbs, `server_only_mods`, camera paths, and the full tool list.
- [HOW-IT-WORKS.md](HOW-IT-WORKS.md) — engine-native control, the two halves,
  leases, and the security model.
- [LIMITS.md](LIMITS.md) — what this cannot do and why, with the in-game
  numbers measured so far and what is still untested.
- [SERVERMOD.md](SERVERMOD.md) — loading the addon on the server only
  (`-serverMod=`), and which tools stop working on the client.
- [STORAGE_RECOVERY.md](STORAGE_RECOVERY.md) — a mission whose storage does not
  classify, and how to repair it without deleting world bytes.
- [VEHICLE_TESTING.md](VEHICLE_TESTING.md) — the vehicle fixture and trace
  workflow.
- [RELEASE.md](RELEASE.md) — the release runbook.

## Deeper contracts

- [`tools/README-mcp.md`](../tools/README-mcp.md) — the MCP server's own
  reference: tools in detail, transport, lease cadences, lexicons.
- [`dayz-mcp-architecture.md`](../dayz-mcp-architecture.md) — transport,
  security surface and the engine call sites.
- [`product-spec.md`](../product-spec.md) — the acceptance contract.
- [`ARCHITECTURE-DECISIONS.md`](../ARCHITECTURE-DECISIONS.md) — the rules that
  hold the design together, and why each one exists.
