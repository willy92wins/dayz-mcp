"""Shared offline fakes for the setup safety tests (ticket 688d step 3).

The fake Claude and Codex CLIs operate on the config files they resolve on
their own, never on an environment-derived path handed to them by a test: the
Codex fake rewrites its own config.toml section the way the real CLI does,
dropping keys its registration spec does not carry (tool_timeout_sec and
friends). That is the behaviour the setup guard and rollback must survive.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

ABSENT_PROBE_NAME = "p0s-absent-fixture-do-not-create"


def completed(returncode: int, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _codex_header(server_name: str) -> re.Pattern[str]:
    return re.compile(
        r"(?ms)^\s*\[mcp_servers\." + re.escape(server_name) + r"\]\s*(?:#.*)?$.*?(?=^\s*\[|\Z)"
    )


def _claude_not_found(server_name: str) -> str:
    return (
        f'No MCP server named "{server_name}". Run `claude mcp add` to add one.\n'
    )


def _codex_not_found(server_name: str) -> str:
    return f"Error: No MCP server named '{server_name}' found.\n"


class FakeClientRunner:
    """Runner for claude.exe / codex.exe that edits the CLIs' own config files."""

    def __init__(
        self,
        claude_config: Path,
        codex_config: Path,
        *,
        fail_next_codex_add: bool = False,
        on_codex_add_failed: Callable[[], None] | None = None,
    ) -> None:
        self.claude_config = claude_config
        self.codex_config = codex_config
        self.fail_next_codex_add = fail_next_codex_add
        self.on_codex_add_failed = on_codex_add_failed
        self.calls: list[list[str]] = []

    # -- config helpers -------------------------------------------------------
    def _codex_load(self) -> tuple[str, dict[str, dict[str, object]]]:
        if not self.codex_config.exists():
            return "", {}
        text = self.codex_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(text)
        servers = parsed.get("mcp_servers", {})
        return text, servers if isinstance(servers, dict) else {}

    def _codex_remove(self, name: str) -> None:
        if not self.codex_config.exists():
            return
        text = self.codex_config.read_text(encoding="utf-8")
        updated = _codex_header(name).sub("", text).rstrip("\n")
        self.codex_config.write_text(updated + ("\n" if updated else ""), encoding="utf-8")

    def _codex_write_entry(self, name: str, command: str, arguments: list[str]) -> None:
        # Like the real CLI: the entry carries only what `mcp add` was given.
        quoted = ", ".join(json.dumps(argument) for argument in arguments)
        section = (
            f"[mcp_servers.{name}]\n"
            f"command = {json.dumps(command)}\n"
            f"args = [{quoted}]\n"
        )
        self._codex_remove(name)
        existing = (
            self.codex_config.read_text(encoding="utf-8")
            if self.codex_config.exists()
            else ""
        )
        if existing and not existing.endswith("\n"):
            existing += "\n"
        self.codex_config.parent.mkdir(parents=True, exist_ok=True)
        self.codex_config.write_bytes((existing + section).encode("utf-8"))

    def _claude_load(self) -> dict[str, object]:
        if not self.claude_config.exists():
            return {}
        return json.loads(self.claude_config.read_text(encoding="utf-8"))

    def _claude_store(self, value: dict[str, object]) -> None:
        self.claude_config.parent.mkdir(parents=True, exist_ok=True)
        self.claude_config.write_text(
            json.dumps(value, indent=2) + "\n", encoding="utf-8"
        )

    # -- CLI dispatch ---------------------------------------------------------
    def __call__(self, argv: object, **_kwargs: object) -> SimpleNamespace:
        command = [str(part) for part in argv]  # type: ignore[arg-type]
        self.calls.append(command)
        if any(part.endswith("p0s_gate.py") for part in command):
            return completed(
                0, '{"source_absent":true,"status":"verified"}\n', ""
            )
        name = Path(command[0]).name.casefold()
        if name == "claude.exe":
            return self._claude(command[1:])
        if name == "codex.exe":
            return self._codex(command[1:])
        raise AssertionError(f"unexpected runner command: {command!r}")

    def _claude(self, args: list[str]) -> SimpleNamespace:
        if args[:2] == ["mcp", "get"]:
            server = args[2]
            servers = self._claude_load().get("mcpServers")
            entry = servers.get(server) if isinstance(servers, dict) else None
            if not isinstance(entry, dict):
                return completed(1, "", _claude_not_found(server))
            arguments = " ".join(str(part) for part in entry.get("args", []))
            lines = [
                f"{server}:",
                "  Scope: User config",
                "  Type: stdio",
                f"  Command: {entry.get('command')}",
                f"  Args: {arguments}",
                "  Environment:",
            ]
            if "timeout" in entry:
                lines.append(f"  Timeout: {entry['timeout']}ms")
            return completed(0, "\n".join(lines) + "\n", "")
        if args[:2] == ["mcp", "remove"]:
            server = args[2]
            value = self._claude_load()
            servers = value.get("mcpServers")
            if isinstance(servers, dict):
                servers.pop(server, None)
            self._claude_store(value)
            return completed(0, f"Removed MCP server {server}\n", "")
        if args[:2] == ["mcp", "add"]:
            server = args[2]
            rest = args[3:]
            if rest[:2] == ["-s", "user"]:
                rest = rest[2:]
            if rest and rest[0] == "--":
                rest = rest[1:]
            if not rest:
                return completed(1, "", "missing command\n")
            value = self._claude_load()
            servers = value.setdefault("mcpServers", {})
            assert isinstance(servers, dict)
            # The real `claude mcp add -s user` also writes an empty env
            # (host_config.py accepts it as claude_default_env).
            servers[server] = {
                "type": "stdio",
                "command": rest[0],
                "args": rest[1:],
                "env": {},
            }
            self._claude_store(value)
            return completed(0, f"Added MCP server {server}\n", "")
        raise AssertionError(f"unexpected claude arguments: {args!r}")

    def _codex(self, args: list[str]) -> SimpleNamespace:
        if args[:2] == ["mcp", "remove"]:
            self._codex_remove(args[2])
            return completed(0, f"Removed {args[2]}\n", "")
        if args[:2] == ["mcp", "add"]:
            server = args[2]
            rest = args[3:]
            if rest and rest[0] == "--":
                rest = rest[1:]
            if self.fail_next_codex_add:
                self.fail_next_codex_add = False
                if self.on_codex_add_failed is not None:
                    self.on_codex_add_failed()
                return completed(1, "", "codex: failed to write registration\n")
            self._codex_write_entry(server, rest[0], rest[1:])
            return completed(0, f"Added {server}\n", "")
        if args[:2] == ["mcp", "get"]:
            server = args[2]
            _text, servers = self._codex_load()
            entry = servers.get(server)
            if not isinstance(entry, dict):
                return completed(1, "", _codex_not_found(server))
            payload = {
                "name": server,
                "enabled": True,
                "disabled_reason": None,
                "startup_timeout_sec": None,
                "tool_timeout_sec": entry.get("tool_timeout_sec"),
                "enabled_tools": None,
                "disabled_tools": None,
                "transport": {
                    "type": "stdio",
                    "command": entry.get("command"),
                    "args": list(entry.get("args", [])),
                    "cwd": None,
                    "env": None,
                    "env_vars": None,
                },
            }
            return completed(0, json.dumps(payload) + "\n", "")
        raise AssertionError(f"unexpected codex arguments: {args!r}")
