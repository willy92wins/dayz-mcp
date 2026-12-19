"""Box reservation envelope for phase 2 v4.

The daemon keeps the build lock in the worker. This module only names the
wire envelope, the deadline pieces and the peer check the loopback runs
before it records a launch.
"""

from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass
from typing import Callable

from dayz_mcp import dayz_test_modes


@dataclass(frozen=True, slots=True)
class SealedCaller:
    launcher_pid: int
    launcher_created_utc: float
    pe_sha256: str

_SEALED_CALLER: contextvars.ContextVar[SealedCaller | None] = contextvars.ContextVar(
    "dayz_mcp_sealed_caller", default=None
)


def publish_sealed_caller(caller: SealedCaller | None) -> contextvars.Token:
    """The loopback publishes the peer. ``start_run`` reads it on this task."""

    return _SEALED_CALLER.set(caller)


def reset_sealed_caller(token: contextvars.Token) -> None:
    _SEALED_CALLER.reset(token)


def current_sealed_caller() -> SealedCaller | None:
    return _SEALED_CALLER.get()


_SEALED_PEER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "dayz_mcp_sealed_peer", default=False
)


def publish_sealed_peer(verdict: object) -> contextvars.Token:
    """Publish that this call's peer was verified as the sealed launcher."""

    return _SEALED_PEER.set(
        verdict is True or isinstance(verdict, SealedCaller)
    )


def reset_sealed_peer(token: contextvars.Token) -> None:
    _SEALED_PEER.reset(token)


def sealed_peer_verified() -> bool:
    return _SEALED_PEER.get() is True


STARTING_DEADLINE_CAP_S = 11_700.0
DEFAULT_BUILD_BUDGET_S = 7200.0
DEFAULT_SPAWN_BUDGET_S = 240.0


def split_envelope(
    request: object,
) -> tuple[str | None, object, str | None]:
    """Return ``(phase, spawn_or_request, error)``.

    A flat start request has phase None and is returned unchanged. An
    envelope the old parser would reject is not flattened here.
    """

    if not isinstance(request, dict):
        return None, request, None
    if "start_envelope_version" not in request and "start_phase" not in request:
        return None, request, None
    if request.get("start_envelope_version") != 1:
        return None, None, "invalid_start_request"
    phase = request.get("start_phase")
    spawn = request.get("spawn_request")
    if phase not in {"reserve", "commit"} or not isinstance(spawn, dict):
        return None, None, "invalid_start_request"
    return phase, spawn, None


def require_sealed_peer(
    accreditor: object, connection: object
) -> bool | SealedCaller:
    """Fail closed unless the injected accreditor accepts this connection.

    The production Windows check is the same hook. Tests pass a double.
    ``True`` admits. A ``SealedCaller`` admits and is the identity the
    reserve must see again at commit. Anything else refuses.
    """

    if not callable(accreditor):
        return False
    try:
        verdict = accreditor(connection)
    except Exception:
        return False
    if verdict is True or isinstance(verdict, SealedCaller):
        return verdict
    return False


def production_peer_accreditor(connection: object) -> bool | SealedCaller:
    """Windows sealed-launcher peer. Missing proof or any error is refusal.

    A test double replaces this on the daemon state. Linux has no PE here
    and stays fail-closed until a verified bundle is installed.
    """

    try:
        if os.name != "nt":
            return False
        verdict = _windows_sealed_peer(connection)
        if isinstance(verdict, SealedCaller):
            return verdict
        return False
    except Exception:
        return False


def _sha256_twice(path: str) -> str | None:
    import hashlib

    def once() -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    first = once()
    if first != once():
        return None
    return first


def _approved_parent_sha(parent_path: str, digest: str) -> bool:
    import json
    from pathlib import Path

    wanted = digest.lower()
    try:
        from dayz_mcp.launcher_registry import try_open_approved_launcher

        opened = try_open_approved_launcher("dayz-test-v1")
        try:
            if (
                str(opened.digest).lower() == wanted
                and os.path.samefile(parent_path, opened.target)
            ):
                return True
        finally:
            opened.close()
    except Exception:
        pass
    root = Path(__file__).resolve().parents[1]
    for name in ("approved-launchers.json", "approved-launchers.baseline.json"):
        path = root / name
        if not path.is_file():
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rows = document if isinstance(document, list) else document.get("launchers", [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("id") not in (None, "dayz-test-v1"):
                continue
            listed = str(row.get("sha256") or "").lower()
            if not listed or listed != wanted:
                continue
            listed_path = row.get("path") or row.get("executable")
            if not isinstance(listed_path, str) or not listed_path:
                base = row.get("root")
                relative = row.get("relative_path")
                if isinstance(base, str) and isinstance(relative, str):
                    listed_path = str(Path(base) / relative)
            if not isinstance(listed_path, str) or not listed_path:
                continue
            try:
                if os.path.samefile(parent_path, listed_path):
                    return True
            except OSError:
                continue
    return False


def _client_pid(connection: object) -> int | None:
    import psutil

    peer = connection.getpeername()
    local = connection.getsockname()
    found: list[int] = []
    for conn in psutil.net_connections(kind="tcp"):
        if getattr(conn, "status", None) != "ESTABLISHED" or conn.pid is None:
            continue
        laddr = conn.laddr
        raddr = conn.raddr
        if not laddr or not raddr:
            continue
        if getattr(laddr, "ip", None) != "127.0.0.1" or getattr(raddr, "ip", None) != "127.0.0.1":
            continue
        if int(laddr.port) == int(peer[1]) and int(raddr.port) == int(local[1]):
            found.append(int(conn.pid))
    unique = set(found)
    if len(unique) != 1:
        return None
    return next(iter(unique))


def _bundle_member_matches(bundle_root: str, relative: str, image: str) -> bool:
    import json
    from pathlib import Path

    manifest = Path(bundle_root) / "closure-manifest.json"
    if not manifest.is_file():
        return False
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    rows = document.get("entries") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        rows = document if isinstance(document, list) else []
    wanted = relative.replace("/", "\\").lower()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("kind") not in (None, "bundle"):
            continue
        name = str(row.get("path") or row.get("relative_path") or "").replace("/", "\\").lower()
        if name != wanted:
            continue
        digest = str(row.get("sha256") or "")
        actual = _sha256_twice(image)
        if not actual or actual.lower() != digest.lower():
            return False
        try:
            return os.path.samefile(image, str(Path(bundle_root) / relative))
        except OSError:
            return False
    return False


def _windows_sealed_peer(connection: object) -> SealedCaller | bool:
    import psutil

    if not callable(getattr(connection, "getpeername", None)):
        return False
    if not callable(getattr(connection, "getsockname", None)):
        return False
    pid = _client_pid(connection)
    if pid is None:
        return False
    child = psutil.Process(pid)
    parent = child.parent()
    if parent is None:
        return False
    argv = child.cmdline()
    if len(argv) < 6 or argv[1:4] != ["-I", "-B", "-S"]:
        return False
    if "--lifecycle-child" not in argv[5:]:
        return False
    if not str(argv[4]).lower().endswith("app.pyz"):
        return False
    image = child.exe()
    try:
        same_image = os.path.samefile(image, argv[0])
    except OSError:
        same_image = False
    if not same_image:
        image_sha = _sha256_twice(image)
        argv_sha = _sha256_twice(str(argv[0]))
        if not image_sha or image_sha != argv_sha:
            return False
    normalized = image.replace("/", "\\").lower()
    if not normalized.endswith("\\runtime\\python.exe"):
        return False
    parent_image = parent.exe()
    parent_sha = _sha256_twice(parent_image)
    if parent_sha is None or not _approved_parent_sha(parent_image, parent_sha):
        return False
    bundle_root = os.path.dirname(parent_image)
    if not _bundle_member_matches(bundle_root, "runtime\\python.exe", image):
        return False
    if not _bundle_member_matches(bundle_root, "app.pyz", str(argv[4])):
        return False
    created = child.create_time()
    parent_created = parent.create_time()
    if parent_created > created:
        return False
    if child.parent() is None or child.parent().pid != parent.pid:
        return False
    if _client_pid(connection) != pid:
        return False
    if child.create_time() != created or parent.create_time() != parent_created:
        return False
    return SealedCaller(parent.pid, float(parent_created), parent_sha)


def same_directory(left: str, right: str) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
            os.path.normpath(right)
        )


def udp_budget_s(envelope: dict, server_wait_s: float) -> float:
    # 37da: every mode that starts a server *and* waits for a readiness step
    # needs the same UDP bind budget: all, and the multi-client modes (duo is
    # multi at two players). A bare `server` run has no readiness step, so it
    # keeps the zero budget it always had.
    if dayz_test_modes.is_server_mode(envelope.get("launch_mode")) and (
        envelope.get("launch_mode") != "server"
    ):
        return server_wait_s
    return 0.0
