"""Throwaway daemon instance owned by one gate process.

The manager gives the gate its own key, port, instance selector, state root and
host profile. Nothing here talks to the LIVE daemon: the child is launched from
``build_daemon_argv`` and stopped by this process only.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

_TOOLS = Path(__file__).resolve().parents[1]
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from dayz_mcp.daemon_contract import build_daemon_argv, daemon_runtime_cwd  # noqa: E402
from dayz_mcp.host_config import CLAUDE_TIMEOUT_MS  # noqa: E402
from dayz_mcp.server_cli import (  # noqa: E402
    registration_name,
    state_root_name,
    validate_instance_token,
)

_VENV_PYTHON = _TOOLS / ".venv-mcp" / "Scripts" / "python.exe"
_RESERVED_PORTS = frozenset({8765, 8776})


def _free_isolated_port() -> int:
    for _ in range(100):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        finally:
            sock.close()
        if port not in _RESERVED_PORTS:
            return port
    raise RuntimeError("isolated_daemon_port_unavailable")


def _unique_instance_token() -> str:
    token = "iso-" + secrets.token_hex(6)
    validate_instance_token(token)
    return token


def _launch_python() -> str:
    return str(_VENV_PYTHON)


def _require_venv_python() -> None:
    actual = Path(sys.executable)
    try:
        same = actual.resolve() == _VENV_PYTHON.resolve()
    except OSError:
        same = False
    if not same:
        raise RuntimeError(
            "isolated_daemon_requires_venv_python: "
            f"sys.executable={actual} expected={_VENV_PYTHON}"
        )


class IsolatedDaemon:
    """Own one daemon child under a private profile and state root."""

    def __init__(
        self,
        *,
        require_version: bool = True,
        idle_timeout_s: float = 1800.0,
        temp_root: str | Path | None = None,
    ) -> None:
        self.require_version = bool(require_version)
        self.idle_timeout_s = float(idle_timeout_s)
        self._root = Path(
            tempfile.mkdtemp(prefix="dayz-mcp-isolated-", dir=temp_root)
        )
        self.home = self._root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        # Windows resolves the known folders under USERPROFILE. Without this one a
        # child PowerShell writes its module cache in the working directory.
        self.localappdata = self.home / "AppData" / "Local"
        self.localappdata.mkdir(parents=True, exist_ok=True)
        self.keyfile = self._root / "auth.secret"
        self.keyfile.write_text(secrets.token_urlsafe(32), encoding="utf-8")
        self.port = _free_isolated_port()
        self.instance = _unique_instance_token()
        self._state_dir = self.localappdata / state_root_name(self.instance)
        self._process: subprocess.Popen | None = None
        self._daemon_log = self._root / "daemon.err.log"
        self._saved_env: dict[str, str | None] = {}
        self._entered = False
        self._cleaned = False

    def __enter__(self) -> "IsolatedDaemon":
        if self._entered:
            raise RuntimeError("isolated_daemon_already_entered")
        try:
            self._write_registration()
        except BaseException:
            self.cleanup()
            raise
        for name in ("USERPROFILE", "LOCALAPPDATA"):
            self._saved_env[name] = os.environ.get(name)
        os.environ["USERPROFILE"] = str(self.home)
        os.environ["LOCALAPPDATA"] = str(self.localappdata)
        self._entered = True
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.cleanup()

    @property
    def key(self) -> str:
        return self.keyfile.read_text(encoding="utf-8").strip()

    @property
    def work_dir(self) -> Path:
        return self._root

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def daemon_argv(self) -> list[str]:
        config = SimpleNamespace(
            port=self.port,
            keyfile=str(self.keyfile),
            require_version=self.require_version,
            idle_timeout_s=self.idle_timeout_s,
            instance_token=self.instance,
        )
        return build_daemon_argv(config, python=sys.executable)

    def proxy_argv(self, label: str, platform: str = "codex") -> list[str]:
        argv = [
            _launch_python(),
            "-m",
            "dayz_mcp",
            "--client",
            "--no-daemon-autospawn",
            "--port",
            str(self.port),
            "--keyfile",
            str(self.keyfile),
        ]
        if self.require_version:
            argv.append("--require-version")
        argv += [
            "--idle-timeout",
            str(self.idle_timeout_s),
            "--client-platform",
            platform,
            "--task-label",
            label,
            "--instance",
            self.instance,
        ]
        return argv

    def launch(self) -> subprocess.Popen:
        _require_venv_python()
        if not self._entered:
            raise RuntimeError("isolated_daemon_not_entered")
        if self._process is not None and self._process.poll() is None:
            raise RuntimeError("isolated_daemon_already_running")
        creationflags = (
            subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        )
        with self._daemon_log.open("a", encoding="utf-8") as errlog:
            self._process = subprocess.Popen(
                self.daemon_argv,
                cwd=daemon_runtime_cwd(),
                env=dict(os.environ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errlog,
                close_fds=True,
                creationflags=creationflags,
            )
        return self._process

    @property
    def process(self) -> subprocess.Popen | None:
        return self._process

    def wait_ready(self, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError(
                    f"isolated_daemon_exited:{self._process.returncode}"
                )
            try:
                with socket.create_connection(
                    ("127.0.0.1", self.port), timeout=0.5
                ):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("isolated_daemon_not_listening")

    def wait_exit(self, timeout: float = 30.0) -> int | None:
        if self._process is None:
            return None
        try:
            return self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self) -> int | None:
        process = self._process
        if process is None:
            return None
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=30.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10.0)
        return process.returncode

    def cleanup(self) -> None:
        if self._cleaned:
            return
        try:
            self.stop()
        finally:
            for name, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            self._saved_env.clear()
            self._entered = False
            # A daemon that did not stop keeps its folder, and a later call retries.
            if self._process is None or self._process.poll() is not None:
                self._cleaned = True
                shutil.rmtree(self._root, ignore_errors=True)

    def _write_registration(self) -> None:
        args = [
            "-m",
            "dayz_mcp",
            "--client",
            "--port",
            str(self.port),
            "--keyfile",
            str(self.keyfile),
        ]
        if self.require_version:
            args.append("--require-version")
        args += [
            "--idle-timeout",
            str(self.idle_timeout_s),
            "--client-platform",
            "claude",
            "--instance",
            self.instance,
        ]
        payload = {
            "mcpServers": {
                registration_name(self.instance): {
                    "type": "stdio",
                    "command": str(Path(sys.executable).resolve()),
                    "args": args,
                    "timeout": CLAUDE_TIMEOUT_MS,
                }
            }
        }
        (self.home / ".claude.json").write_text(
            json.dumps(payload, separators=(",", ":")),
            encoding="utf-8",
        )
