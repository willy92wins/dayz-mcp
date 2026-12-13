# Stance cancellation: evidence before changing retry behavior

Companion to [#542](https://github.com/willy92wins/dayz-mcp/issues/542). Isolated test-mode evidence only. This plan does not change the addon or establish a native pass.

## What the pinned source shows

- [Owner cancellation](https://github.com/willy92wins/dayz-mcp/blob/4a5eac8e043e281d6f0c313a162b00a5155ea956/addon/scripts/4_World/MCP_PlayerStance.c#L861-L905) raises the closed request floor before attempting to send. A false return leaves the cancellation pending; a true return clears the pending target and writes the local `cancelled` log. That log is not proof of receipt.
- [The send function](https://github.com/willy92wins/dayz-mcp/blob/4a5eac8e043e281d6f0c313a162b00a5155ea956/addon/scripts/4_World/MCP_PlayerStance.c#L1141-L1175) can return true without transmitting when the owner is dead and the slot is unavailable or the generation is zero. Keep those conditions separate in the evidence. A successful call to send is still distinct from a matching server acknowledgement.
- [The command-handler paths](https://github.com/willy92wins/dayz-mcp/blob/4a5eac8e043e281d6f0c313a162b00a5155ea956/addon/scripts/4_World/MCP_PlayerStance.c#L665-L676) treat a pending cancellation and a standalone input-data retry separately. The source does not prove that the engine keeps calling the owner handler after death or routes it to the same entity after respawn.
- [The server's timeout](https://github.com/willy92wins/dayz-mcp/blob/4a5eac8e043e281d6f0c313a162b00a5155ea956/addon/scripts/4_World/MCP_PlayerStance.c#L622-L650) is a diagnostic, not permission to clear outstanding state. A late apply can still matter. [Reconnect](https://github.com/willy92wins/dayz-mcp/blob/4a5eac8e043e281d6f0c313a162b00a5155ea956/addon/scripts/4_World/MCP_PlayerStance.c#L1197-L1213) already resets the prior transaction.

## Run matrix

In a separately scheduled, disposable DayZDiag client/server pair, record the exact revision and PBO hash, matching engine builds, and anonymized entity, request and connection generation. Pair the owner attempt, actual send and server receipt. Record handler ticks, input-data availability and pending state separately. The existing `cancelled` and `no_cancel_ack` lines help correlate events but do not by themselves establish that the slot was unavailable or that an acknowledgement was sent or received.

| Case | What must be visible to evaluate a future change |
| --- | --- |
| Available slot, stable generation | Owner sends once; matching server receipt clears the pending cancel. |
| Slot unavailable for one tick, then available; same owner still ticks | No send and no server clear on the blocked tick. A later owner attempt sends once, then matching receipt clears. |
| Unavailable for several ticks, generation unchanged | Pending remains visible without marking the operation accepted; if the slot becomes available, verify the same request completes once. |
| Owner no longer ticks, or respawn uses a different owner entity | Record the missing tick/changed entity. Do not claim a retry fix covers this case; keep it separate from temporary slot pressure. |
| Lease close or same-generation respawn | Neither elapsed time nor lease close alone is receipt evidence. Compare both identity and transaction state before concluding that a pending cancel cleared. |
| Reconnect and stale acknowledgement | Confirm the old transaction resets via the existing generation boundary. A stale acknowledgement is not evidence that a different active transaction cleared. |

If the slot never recovers or the owner handler stops, report the corresponding case as unresolved. First compare baseline and candidate locally with fake inputs, then require an authorized native run before merging any addon change. No native run was performed for this document.
