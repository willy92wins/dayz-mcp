"""The supervised entry point: own stdio without importing the MCP server.

``python -m dayz_mcp --client --supervised ...`` is the shape every registered
supervisor process has, and the supervised process serves nothing itself: it
owns the host's stdio and forwards it to a worker it can replace. Everything it
needs is the standard library plus ``server_cli``, ``instance_context``,
``tool_pack``, ``session_handoff`` and ``mcp_supervisor``. Importing
``dayz_mcp.server`` instead cost ~93 MB of private memory per process, times 40
live supervisors on this box, so the flag is decided here first and the server
module is imported only by a process that will actually serve.

The argument validation and the supervisor runner are moved here unchanged from
``server.py``; that module re-exports them so ``dayz_mcp.server.<name>`` keeps
resolving and ``run()`` still delegates the supervised branch for a direct
caller.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from dayz_mcp import session_handoff, tool_pack as tool_pack_mod
from dayz_mcp.instance_context import (
    InstanceSelectionError,
    bind_instance_context,
    reject_conflicting_environment,
    validate_game_path,
    validate_instance_token,
)
from dayz_mcp.mcp_supervisor import Supervisor
from dayz_mcp.server_cli import build_server_parser, reject_glued_selector_flags
from dayz_mcp.session_coordination import SESSION_TTL_S

# A supervised client worker is never retired for idleness sooner than this. Only a
# call renews the lease (SESSION_TTL_S), so by then it has run out and none has to
# cross the gap: the next worker finds the carrier older than the lease and refuses
# it. The 5 s are for a renewal or a carrier write that lands after the answer idle
# time counts from, as for a call the host cancelled while it ran (inbox d345,
# reviews F1 and F6 of #255).
MIN_IDLE_RETIREMENT_S = SESSION_TTL_S + 5.0

# A worker is retired this long after its last call, long before the daemon's own
# --idle-timeout runs out. That flag still governs the daemon's shutdown and has to
# match across hosts, so it cannot be lowered to park idle workers sooner: with the
# registered 1800 s, ~20 idle supervisors would each keep a ~97 MB worker alive for
# half an hour. When the registered timeout is shorter than this cap, it still wins;
# the floor above applies to both.
WORKER_IDLE_RETIREMENT_S = 300.0


@dataclass(frozen=True)
class ServerArgv:
    """One validated server argv: the namespace and what the scan canonicalized."""

    namespace: argparse.Namespace
    instance_token: str | None
    game_path: str | None
    tool_pack: str


def validate_server_argv(argv: list[str] | None = None) -> ServerArgv:
    """Parse and validate a server argv, refusing with the parser's own codes.

    Moved out of ``server.parse_args`` without a behaviour change: the same
    glued-selector refusal, instance and game-path validation, one-time binding
    with ``replace=True``, environment conflict check, and tool pack (from
    ``--tool-pack`` or ``DAYZ_MCP_TOOL_PACK``) checked against the closed set.
    Every refusal is ``parser.error``: the same message and exit code as before.
    """

    parser = build_server_parser()
    parser.allow_abbrev = False
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        reject_glued_selector_flags(raw_argv)
    except InstanceSelectionError as exc:
        parser.error(exc.code)
    args = parser.parse_args(raw_argv)

    try:
        instance_token = validate_instance_token(args.instance)
        game_path = validate_game_path(args.game_path)
        bind_instance_context(instance_token, game_path, replace=True)
        reject_conflicting_environment(instance_token, int(args.port), game_path)
    except InstanceSelectionError as exc:
        parser.error(exc.code)
    tool_pack = args.tool_pack
    tool_pack_was_explicit = "--tool-pack" in raw_argv or any(
        token.startswith("--tool-pack=") for token in raw_argv
    )
    if not tool_pack_was_explicit:
        environment_tool_pack = os.environ.get("DAYZ_MCP_TOOL_PACK", "").strip()
        if environment_tool_pack:
            tool_pack = environment_tool_pack
    try:
        tool_pack_mod.tool_names(tool_pack)
    except ValueError as exc:
        parser.error(str(exc))
    return ServerArgv(
        namespace=args,
        instance_token=instance_token,
        game_path=game_path,
        tool_pack=tool_pack,
    )


def run_supervisor(argv: list[str], *, idle_timeout_s: float = 0.0) -> int:
    """Own stdio and serve the host from a worker this process can replace.

    The worker is this same module with --supervised removed, so it keeps the mode and
    every other flag the host registered. The lease crosses each replacement through a
    carrier file whose PATH -- never the token -- travels in the child's environment.
    A worker idle for min(idle_timeout_s, WORKER_IDLE_RETIREMENT_S) -- and never less
    than MIN_IDLE_RETIREMENT_S -- is retired until the next host line (0 never). The
    cap keeps a registered --idle-timeout, which also governs the daemon, from holding
    an unused worker alive that long.
    """

    child_argv = [value for value in argv if value != "--supervised"]
    command = [sys.executable, "-u", "-m", "dayz_mcp", *child_argv]
    carrier = session_handoff.carrier_path(
        tempfile.mkdtemp(prefix="dayz-mcp-handoff-")
    )
    child_env = dict(os.environ)
    child_env[session_handoff.HANDOFF_ENV] = str(carrier)

    def log(message: str) -> None:
        print(f"[supervisor] {message}", file=sys.stderr, flush=True)

    def spawn() -> subprocess.Popen:
        return subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            env=child_env,
        )

    supervisor = Supervisor(
        spawn=spawn,
        out_stream=sys.stdout.buffer,
        log=log,
        idle_timeout_s=(
            0.0
            if idle_timeout_s <= 0
            else max(
                min(idle_timeout_s, WORKER_IDLE_RETIREMENT_S),
                MIN_IDLE_RETIREMENT_S,
            )
        ),
    )
    try:
        supervisor.run(sys.stdin.buffer)
    finally:
        session_handoff.clear_handoff(carrier)
        session_handoff.clear_supervisor_identity(
            session_handoff.supervisor_identity_path(carrier)
        )
        try:
            os.rmdir(carrier.parent)
        except OSError:
            pass
    return 0


def main(argv: list[str]) -> int | None:
    """Take the supervised branch, or return None for the server to run.

    A process that is not supervised imports nothing else: the flag is looked
    for in argv before any validation or import beyond this module's light
    closure. A parsed namespace without ``supervised`` (the flag was consumed
    as something else) is not a supervised process either. The idle timeout is
    the parsed one for a client worker and 0.0 for any other mode, which owns
    its own watchdog.
    """

    raw_argv = list(argv)
    if "--supervised" not in raw_argv:
        return None
    parsed = validate_server_argv(raw_argv)
    if not bool(parsed.namespace.supervised):
        return None
    idle_timeout_s = (
        float(parsed.namespace.idle_timeout)
        if parsed.namespace.mode == "client"
        else 0.0
    )
    return run_supervisor(raw_argv, idle_timeout_s=idle_timeout_s)
