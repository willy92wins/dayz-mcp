from __future__ import annotations

import sys

from dayz_mcp import linux_compat

# Outside Windows, put the Linux implementations in place before any other module
# binds the Windows ones. A no-op on Windows.
linux_compat.install()


if __name__ == "__main__":
    from dayz_mcp import supervisor_entry  # noqa: E402

    # A supervised process owns stdio and serves nothing itself, so it must not
    # import the MCP server: that import is ~93 MB per supervisor for nothing.
    supervised = supervisor_entry.main(sys.argv[1:])
    if supervised is None:
        from dayz_mcp.server import run  # noqa: E402

        raise SystemExit(run())
    raise SystemExit(supervised)

