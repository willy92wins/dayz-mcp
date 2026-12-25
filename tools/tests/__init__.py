"""Install the fast-tier desktop-gate guard, a Steam view, a Steam manifest observation and a bridge PBO reader that read nothing, before any test module imports.

session_ticket, session_acquire_wait and session_status observe this app's
view of Steam (server.observe_app_steam_view), which on Windows reads WMI and
the process list. Every test gets a view that agrees instead; a test of the
observation patches its own. The same tools read Steam's appmanifest for DayZ
and DayZ Tools (server.observe_steam_update_pending); every test gets an
observation that reads no manifest. A child whose PYTHONPATH is the fixture site
(tests/fixtures/dayz_mcp) imports this package from its sitecustomize, so it
gets the same view.

dayz_test_run reads the arg contract out of the @DayZ_MCP PBO a server start
would load (native_launcher_transaction.read_bridge_pbos). The fixture policies
name P:\\Mods, where the deployed PBO lives on the development PC, so every test
gets a reader that reads nothing; a test of the gate patches its own.

The daemon reads the DayZ Studio (M1) reservation of the box from a file on
the development PC (box_reservation.read_box_reservation), which M1 creates
and removes while this suite may run. Every test gets a reader that finds no
reservation; a test of the reservation patches its own.

No test sees the developer's own LOCALAPPDATA (fb-20261221-151908-96a8).
RuntimePaths.from_env() is %LOCALAPPDATA%\\DayZ_MCP, where the live daemon
keeps coordination.json, runs.json and its audit log, and a test that
activated coordination without a folder of its own ran the daemon's startup
recovery on them. Every run gets a folder under the temp directory instead,
before anything below imports (inbox.py, which the server imports, reads
LOCALAPPDATA on import). DAYZ_MCP_TEST_HOST_LOCALAPPDATA keeps the profile's
value and marks the process tree: a child that inherits it, such as one whose
sitecustomize imports this package, keeps the folder its parent chose, and one
started without LOCALAPPDATA gets a folder of its own. A test that looks for a
host file under LOCALAPPDATA looks in the run's folder: the
launcher-policy test in test_native_launcher_bundle skips unless
DAYZ_MCP_LAUNCHER_POLICY names the policy, and test_setup_worktree finds a
per-user Git Bash only through git on PATH.

Building the app costs about 0.2 s on a CI runner, nearly all of it FastMCP
deriving the models of its tools, and over a thousand tests do it. Every app of
the process reuses them (_tool_models.py), unless its test asks for the real
registration with @real_tool_models.
"""

import functools
import itertools
import os
import tempfile
from collections.abc import MutableMapping
from pathlib import Path

from tests._tiers import install_fast_tier_desktop_gate_guard

HOST_LOCALAPPDATA_ENV = "DAYZ_MCP_TEST_HOST_LOCALAPPDATA"


def isolate_local_app_data(environ: MutableMapping[str, str]) -> None:
    """Point LOCALAPPDATA at a folder of this run, once per process tree."""
    if HOST_LOCALAPPDATA_ENV in environ and environ.get("LOCALAPPDATA"):
        return
    environ.setdefault(HOST_LOCALAPPDATA_ENV, environ.get("LOCALAPPDATA", ""))
    folder = (
        Path(tempfile.gettempdir()) / "dayz-mcp-test-localapp" / f"suite-{os.getpid()}"
    )
    folder.mkdir(parents=True, exist_ok=True)
    environ["LOCALAPPDATA"] = str(folder)


isolate_local_app_data(os.environ)

install_fast_tier_desktop_gate_guard()

# The sealed server_cli.shared_root uses the real profile unless this override
# is set. A test that needs the variable absent clears it in its own setUp.
_suite_shared_root = (
    Path(tempfile.gettempdir()) / "dayz-mcp-test-shared" / f"suite-{os.getpid()}"
)
if not os.environ.get("DAYZ_MCP_SHARED_ROOT", "").strip():
    _suite_shared_root.mkdir(parents=True, exist_ok=True)
    os.environ["DAYZ_MCP_SHARED_ROOT"] = str(_suite_shared_root)
_suite_shared_root_value = os.environ["DAYZ_MCP_SHARED_ROOT"]

if os.name != "nt":
    # The Linux implementations, as python -m dayz_mcp installs them first. Without
    # them the imports below stop at ctypes.WinDLL.
    from dayz_mcp import linux_compat  # noqa: E402

    linux_compat.install()

from dayz_mcp import box_reservation as _box_reservation  # noqa: E402
from dayz_mcp import native_launcher_transaction as _launcher_transaction  # noqa: E402
from dayz_mcp import server as _server  # noqa: E402
from tests._tool_models import install_tool_model_cache  # noqa: E402

install_tool_model_cache()


def no_steam_app_view() -> None:
    return None


_server.observe_app_steam_view = no_steam_app_view


def no_steam_update_pending() -> None:
    return None


_server.observe_steam_update_pending = no_steam_update_pending


def no_bridge_pbos(mod_path: str) -> list[bytes]:
    raise OSError("tests read no deployed PBO")


_launcher_transaction.read_bridge_pbos = no_bridge_pbos


def no_box_reservation() -> None:
    return None


_box_reservation.read_box_reservation = no_box_reservation


def _isolate_box_queue_per_coordinator() -> None:
    """One shared-queue directory per coordinator unless the test set one.

    The CI runner is unittest and every daemon in that process would otherwise
    share a single ``box-queue.json``. A test that sets ``DAYZ_MCP_SHARED_ROOT``
    before constructing the coordinator keeps that directory.
    """

    from dayz_mcp.session_coordination import SessionCoordinator

    roots = itertools.count(1)
    original = SessionCoordinator.__init__

    # wraps keeps inspect.signature(SessionCoordinator) on the real __init__.
    @functools.wraps(original)
    def _init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        current = os.environ.get("DAYZ_MCP_SHARED_ROOT", "").strip()
        # The suite default stays per coordinator. A test that picks its own
        # directory wants every coordinator in the process to share it.
        if current and os.path.normcase(current) != os.path.normcase(
            _suite_shared_root_value
        ):
            self._box_root = None
            return
        root = (
            Path(tempfile.gettempdir())
            / "dayz-mcp-test-shared"
            / f"{os.getpid()}-{next(roots)}"
        )
        root.mkdir(parents=True, exist_ok=True)
        self._box_root = root

    SessionCoordinator.__init__ = _init


_isolate_box_queue_per_coordinator()
