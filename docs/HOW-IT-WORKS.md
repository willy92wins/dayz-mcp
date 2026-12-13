# How it works

## Engine-native, server-authoritative

Control and data are engine-native and server-authoritative: `CreateObjectEx`,
`StartCommand_Vehicle`, the `Car` setters, `RaycastRVProxy`,
`SetTimeMultiplier`, read back in `MissionServer`. No synthesised keystrokes, no
OCR. The one exception is visual capture — `MakeScreenshot` writes nothing
unless the client starts with `-autotest` (T165276), and dayz-mcp does not
start it that way yet, so frames come from an external window grab of the
rendered client, which only reads pixels. The hard limits that follow from
this are in [LIMITS.md](LIMITS.md).

## Two halves

| | |
|---|---|
| [`addon/`](../addon/) | The in-game bridge, in Enforce Script. A `modded class MissionServer` that dispatches commands on `OnUpdate` and answers over HTTP. Build it into a PBO, or run it with file patching. Tracked in git; the development tree sparse-excludes it, so it exists in a full clone but not in every checkout. |
| [`tools/`](../tools/) | The Python MCP server, its installer, and the offline gates. |

The mod **pulls** commands and **pushes** results; the Python side is a passive
endpoint. Positions and state are read in `MissionServer`, the authority. The
one exception is driving: a PHYSICS car only moves from its owning client, so
`vehicle_control` runs there (see the B3 probe in [LIMITS.md](LIMITS.md)).

## Leases and sharing one game

Several agent sessions can share one running game through a single daemon that
owns the port and hands out one lease at a time; it audits what each holder
did. A lease reveals the mutating tools; releasing it, or a call that finds it
expired or lost, hides them again. Lease cadences (heartbeat 45 s, TTL 120 s)
and the coordination details are in
[`tools/README-mcp.md#lease-cadences`](../tools/README-mcp.md#lease-cadences).
The lifecycle tools (`session_acquire_wait`, `session_heartbeat`,
`session_release`, `session_status`, `session_ticket`, `dayz_test_close`,
`dayz_test_stop`) are the hand-over path; their descriptions in the MCP client
are the contract.

## Security model

Fail-closed from the first line: the listener binds `127.0.0.1` only, every
request carries an API key, and commands outside the whitelist are rejected.
The key travels as a query parameter because the engine's
`RestContext.SetHeader()` only sets `Content-Type` — with a loopback bind the
exposure stays local, and the key is generated per install and never committed.

The full transport and security surface is in
[`dayz-mcp-architecture.md`](../dayz-mcp-architecture.md); the acceptance
contract is in [`product-spec.md`](../product-spec.md).
