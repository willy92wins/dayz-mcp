#!/usr/bin/env python3
"""Clean-room install check for a published dayz-mcp release.

Reproduces the documented install recipe from ``docs/RELEASE.md`` against a
throwaway profile root: fetch ``uv`` (pinned, checksummed), install Python
3.14, create a ``--without-pip`` venv, install the release wheel's
``--require-hashes`` requirements, run ``dayz-mcp setup --json`` against a
minimal Steam/DayZ/Workshop fixture and verify the registrations the setup
wrote. Every child runs with its user profile redirected inside ``--root``,
``CODEX_HOME`` pointing at the isolated ``.codex`` folder, and the digests of
the real ``~/.claude.json`` / ``~/.codex/config.toml`` registrations are
compared before and after the run.

Standard library only, Python >= 3.11.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

GITHUB_REPOSITORY = "willy92wins/dayz-mcp"
WHEEL_PROJECT = "dayz-mcp-tools"
WORKSHOP_APP_ID = "221100"
WORKSHOP_ITEM_ID = "3846741037"

# Written under --root when setup refuses with client_home_mismatch only: it
# replaces setup_cmd._windows_known_profile and calls the entry point.
SETUP_ISOLATED_FILENAME = "setup_isolated.py"
SETUP_ISOLATED_SOURCE = '''"""Run dayz-mcp setup with the isolated profile as the known home.

The clean room sets USERPROFILE and HOME inside --root. On Windows, setup
compares them with SHGetKnownFolderPath(FOLDERID_Profile), which ignores both
and refuses with client_home_mismatch (#568). This file replaces only that
check and calls the same entry point as dayz-mcp.exe.
"""

import sys
from pathlib import Path

from dayz_mcp import entry, setup_cmd

setup_cmd._windows_known_profile = lambda: Path.home().resolve()
sys.exit(entry.main())
'''

# Pinned uv release used when uv is not already on PATH.
UV_VERSION = "0.13.17"
UV_ARCHIVE = "uv-x86_64-pc-windows-msvc.zip"
UV_ARCHIVE_SHA256 = (
    "36f0b1614657755db8782842a627bc56f293a6275cfc5d14fa2d62b215646a55"
)

FORBIDDEN_INHERITED_ENV = (
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "DAYZ_MCP_SECURITY_DIR",
)
_SECRET_FIELD_NAMES = frozenset(
    {
        "key",
        "token",
        "secret",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "authorization",
        "instance",
    }
)
_KEY_VALUE_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9_])("?(?:api[_-]?key|key|token|secret|password|passwd|'
    r'authorization|instance)"?\s*[:=]\s*)'
    r'("(?:[^"\\]|\\.)*"|\'[^\']*\'|[^\s,;&]+)'
)
_STEAM_ID_PATTERNS = (
    re.compile(r"\b7656119\d{10}\b"),
    re.compile(r"\bSTEAM_[0-5]:[01]:\d+\b"),
    re.compile(r"\bU:1:\d+\b"),
)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_WHEEL_LINE_RE = re.compile(
    r"^(?P<project>[A-Za-z0-9][A-Za-z0-9._-]*)\s*@\s*(?P<url>\S+)\s+"
    r"--hash=sha256:(?P<digest>[0-9a-fA-F]{64})$"
)


class CleanroomError(Exception):
    """A clean-room step or validation failed with a public code."""

    def __init__(self, code: str, detail: str = "", remedy: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self.remedy = remedy


class IsolationError(CleanroomError):
    """A config path to be written resolves outside ``--root``."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def redact_text(text: str) -> str:
    """Mask key/token assignments and Steam identifiers in text."""

    def replace_key(match: re.Match[str]) -> str:
        name = match.group(1)
        value = match.group(2)
        if value[:1] in {'"', "'"}:
            return f'{name}"<redacted>"'
        return f"{name}<redacted>"

    result = _KEY_VALUE_RE.sub(replace_key, text)
    for pattern in _STEAM_ID_PATTERNS:
        result = pattern.sub("<redacted>", result)
    return result


def redact(value: object) -> object:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.casefold() in _SECRET_FIELD_NAMES:
                redacted[key_text] = "<redacted>"
            else:
                redacted[key_text] = redact(item)
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def isolation_paths(root: Path | str) -> dict[str, Path]:
    """Every profile path the clean room uses, all under ``root``."""

    base = Path(root)
    home = base / "home"
    appdata = base / "appdata" / "roaming"
    localappdata = base / "appdata" / "local"
    temp = base / "temp"
    return {
        "root": base,
        "home": home,
        "appdata": appdata,
        "localappdata": localappdata,
        "temp": temp,
        "claude_config": home / ".claude.json",
        "codex_config": home / ".codex" / "config.toml",
        "keyfile": localappdata / "DayZ_MCP" / "dayz_mcp.key",
    }


def build_child_env(
    root: Path | str, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Environment for every child: profile variables inside ``root``."""

    source = os.environ if base is None else base
    env = {
        str(name): str(value)
        for name, value in source.items()
        if str(name).upper() not in FORBIDDEN_INHERITED_ENV
    }
    paths = isolation_paths(root)
    env.update(
        {
            "USERPROFILE": str(paths["home"]),
            "HOME": str(paths["home"]),
            "APPDATA": str(paths["appdata"]),
            "LOCALAPPDATA": str(paths["localappdata"]),
            "TEMP": str(paths["temp"]),
            "TMP": str(paths["temp"]),
            # The Codex CLI resolves its home from CODEX_HOME first; pinning
            # it inside --root keeps it away from the real config on releases
            # without the Windows profile guard too.
            "CODEX_HOME": str(paths["codex_config"].parent),
            "UV_PYTHON_INSTALL_DIR": str(Path(root) / "uv-python"),
            "UV_CACHE_DIR": str(Path(root) / "uv-cache"),
            "UV_NO_CONFIG": "1",
            "PYTHONNOUSERSITE": "1",
        }
    )
    return env


def assert_isolation(
    root: Path | str, paths: Mapping[str, Path] | None = None
) -> None:
    """Abort unless every config path to be written is inside ``root``."""

    resolved_root = Path(root).resolve()
    checked = isolation_paths(root) if paths is None else paths
    for key in ("claude_config", "codex_config", "keyfile"):
        candidate = Path(checked[key])
        if not candidate.resolve().is_relative_to(resolved_root):
            raise IsolationError(
                "cleanroom_isolation_failed",
                f"{key} resolves outside --root: {candidate}",
            )


def _registration_digest(registrations: object) -> str:
    text = json.dumps(
        registrations, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _claude_registration_digest(path: Path) -> str:
    raw = path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return hashlib.sha256(raw).hexdigest()
    if not isinstance(payload, dict):
        return hashlib.sha256(raw).hexdigest()
    projects = payload.get("projects")
    project_servers: dict[str, object] = {}
    if isinstance(projects, dict):
        for project, entry in projects.items():
            if isinstance(entry, dict) and "mcpServers" in entry:
                project_servers[str(project)] = entry["mcpServers"]
    return _registration_digest(
        {"mcpServers": payload.get("mcpServers"), "projects": project_servers}
    )


def _codex_registration_digest(path: Path) -> str:
    raw = path.read_bytes()
    try:
        payload = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return hashlib.sha256(raw).hexdigest()
    return _registration_digest({"mcp_servers": payload.get("mcp_servers")})


def real_config_digests(home: Path | str) -> dict[str, str | None]:
    """Digest of the registrations in the real ``home`` configs, not the files.

    Claude Code rewrites ``.claude.json`` while any session is open, so only
    its ``mcpServers`` (user and per project) count; likewise only the
    ``mcp_servers`` table of ``config.toml``. A file that does not parse is
    compared by its bytes.
    """

    base = Path(home)
    result: dict[str, str | None] = {}
    for name, relative, digest in (
        ("claude", ".claude.json", _claude_registration_digest),
        ("codex", Path(".codex") / "config.toml", _codex_registration_digest),
    ):
        path = base / relative
        try:
            result[name] = digest(path) if path.is_file() else None
        except OSError:
            result[name] = None
    return result


def asset_names(version: str) -> list[str]:
    return [
        f"dayz_mcp_tools-{version}-py3-none-any.whl",
        "dayz-mcp-requirements.txt",
        f"DayZ_MCP-v{version}-addon.zip",
        "SHA256SUMS.txt",
        "VERSION.json",
    ]


def _download(url: str, destination: Path, timeout: float = 180.0) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url, headers={"User-Agent": "dayz-mcp-cleanroom"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        with destination.open("wb") as handle:
            shutil.copyfileobj(response, handle)


def _download_text(url: str, timeout: float = 60.0) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": "dayz-mcp-cleanroom"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def resolve_assets(
    assets_argument: str, root: Path
) -> tuple[Path, str, str]:
    """Return ``(assets_dir, version, source)`` for a folder or a release tag."""

    candidate = Path(assets_argument)
    if candidate.is_dir():
        directory = candidate.resolve()
        source = "directory"
    else:
        tag = assets_argument.strip()
        if re.fullmatch(r"v\d+\.\d+(?:\.\d+)?", tag) is None:
            raise CleanroomError(
                "assets_invalid",
                f"--assets must be an existing folder or a release tag like v1.6, got {assets_argument!r}",
            )
        version_hint = tag[1:]
        directory = root / "assets" / tag
        directory.mkdir(parents=True, exist_ok=True)
        try:
            for name in asset_names(version_hint):
                url = (
                    f"https://github.com/{GITHUB_REPOSITORY}/releases/download/"
                    f"{tag}/{name}"
                )
                _download(url, directory / name)
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise CleanroomError(
                "assets_download_failed", f"{tag}: {error}"
            ) from error
        source = f"github:{tag}"
    version_path = directory / "VERSION.json"
    try:
        version_payload = json.loads(version_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CleanroomError(
            "assets_invalid", f"VERSION.json unreadable: {error}"
        ) from error
    version = version_payload.get("version")
    if not isinstance(version, str) or not version:
        raise CleanroomError("assets_invalid", "VERSION.json has no version")
    missing = [name for name in asset_names(version) if not (directory / name).is_file()]
    if missing:
        raise CleanroomError(
            "assets_invalid", f"missing release assets: {', '.join(missing)}"
        )
    return directory, version, source


def verify_asset_checksums(directory: Path) -> list[str]:
    """Verify every SHA256SUMS.txt entry that is present in ``directory``."""

    sums_path = directory / "SHA256SUMS.txt"
    try:
        lines = sums_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise CleanroomError("assets_invalid", f"SHA256SUMS.txt: {error}") from error
    verified: list[str] = []
    for line in lines:
        match = _SHA256_LINE_RE.match(line.strip())
        if match is None:
            continue
        expected, name = match.group(1), match.group(2)
        candidate = directory / name
        if not candidate.is_file():
            continue
        actual = sha256_file(candidate)
        if actual.lower() != expected.lower():
            raise CleanroomError(
                "assets_checksum_mismatch",
                f"{name}: expected {expected.lower()}, got {actual.lower()}",
            )
        verified.append(name)
    return verified


def local_requirements_file(
    assets_dir: Path, root: Path, version: str
) -> tuple[Path, str]:
    """Copy a folder release's requirements under ``root`` with the wheel URI.

    The published requirements line names the wheel by its GitHub release
    address, which does not exist before publishing. The line must be the only
    wheel line, name this version's wheel at the expected release address and
    carry the sha256 of the wheel in the folder; the copy replaces only that
    address with the wheel's ``file:`` URI. Returns ``(path, wheel_uri)``.
    """

    source = assets_dir / "dayz-mcp-requirements.txt"
    try:
        text = source.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise CleanroomError(
            "assets_invalid", f"dayz-mcp-requirements.txt: {error}"
        ) from error
    lines = text.splitlines(keepends=True)
    wheel_lines = [
        index for index, line in enumerate(lines) if ".whl" in line.casefold()
    ]
    if len(wheel_lines) != 1:
        raise CleanroomError(
            "assets_invalid",
            "dayz-mcp-requirements.txt must have exactly one wheel line, "
            f"found {len(wheel_lines)}",
        )
    index = wheel_lines[0]
    match = _WHEEL_LINE_RE.match(lines[index].rstrip("\r\n"))
    if match is None:
        raise CleanroomError(
            "assets_invalid",
            "dayz-mcp-requirements.txt wheel line is not "
            "'name @ URL --hash=sha256:<hex>'",
        )
    wheel = assets_dir / f"dayz_mcp_tools-{version}-py3-none-any.whl"
    expected_url = (
        f"https://github.com/{GITHUB_REPOSITORY}/releases/download/"
        f"v{version}/{wheel.name}"
    )
    if match.group("project") != WHEEL_PROJECT:
        raise CleanroomError(
            "assets_invalid",
            f"wheel line names {match.group('project')}, expected {WHEEL_PROJECT}",
        )
    if match.group("url") != expected_url:
        raise CleanroomError(
            "assets_invalid",
            f"wheel address is {match.group('url')}, expected {expected_url}",
        )
    actual = sha256_file(wheel)
    if match.group("digest").lower() != actual:
        raise CleanroomError(
            "assets_invalid",
            f"wheel hash is {match.group('digest').lower()}, "
            f"the wheel in the folder is {actual}",
        )
    uri = wheel.resolve().as_uri()
    lines[index] = (
        lines[index][: match.start("url")]
        + uri
        + lines[index][match.end("url") :]
    )
    target = root / "requirements" / "dayz-mcp-requirements.txt"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes("".join(lines).encode("utf-8"))
    except OSError as error:
        raise CleanroomError(
            "assets_invalid", f"cannot write {target}: {error}"
        ) from error
    return target, uri


def write_setup_script(root: Path | str) -> Path:
    """Write the isolated-home setup runner under ``root`` and return it."""

    path = Path(root) / SETUP_ISOLATED_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SETUP_ISOLATED_SOURCE, encoding="utf-8")
    return path


def build_steam_fixture(
    root: Path | str, assets_dir: Path | str, version: str
) -> dict[str, str]:
    """Minimal Steam library + DayZ + extracted Workshop item under ``root``."""

    base = Path(root)
    assets = Path(assets_dir)
    paths = isolation_paths(base)
    for directory in (
        paths["home"],
        paths["appdata"],
        paths["localappdata"],
        paths["temp"],
        base / "profiles" / "server",
        base / "profiles" / "client",
        base / "uv",
        base / "uv-python",
        base / "uv-cache",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    steam = base / "steam"
    dayz = steam / "steamapps" / "common" / "DayZ"
    dayz.mkdir(parents=True, exist_ok=True)
    (dayz / "DayZ_x64.exe").write_bytes(b"")

    item_root = (
        steam
        / "steamapps"
        / "workshop"
        / "content"
        / WORKSHOP_APP_ID
        / WORKSHOP_ITEM_ID
    )
    addon_zip = assets / f"DayZ_MCP-v{version}-addon.zip"
    if not addon_zip.is_file():
        raise CleanroomError("assets_invalid", f"missing addon zip: {addon_zip}")
    prefix = "@DayZ_MCP/"
    try:
        with zipfile.ZipFile(addon_zip) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if not name.startswith(prefix):
                    continue
                relative = name[len(prefix) :]
                parts = PurePosixPath(relative).parts
                if not parts or any(part in {"", ".", ".."} or ":" in part for part in parts):
                    raise CleanroomError(
                        "assets_invalid", f"unsafe addon path: {info.filename}"
                    )
                target = item_root.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(info))
    except (OSError, zipfile.BadZipFile) as error:
        raise CleanroomError("assets_invalid", f"addon zip: {error}") from error
    if not (item_root / "Addons" / "DayZ_MCP.pbo").is_file():
        raise CleanroomError(
            "assets_invalid", f"addon zip has no {prefix}Addons/DayZ_MCP.pbo"
        )

    escaped_steam = str(steam).replace("\\", "\\\\").replace('"', '\\"')
    vdf = (
        '"libraryfolders"\n'
        "{\n"
        '\t"0"\n'
        "\t{\n"
        f'\t\t"path"\t\t"{escaped_steam}"\n'
        '\t\t"label"\t\t"cleanroom"\n'
        '\t\t"apps"\n'
        "\t\t{\n"
        f'\t\t\t"{WORKSHOP_APP_ID}"\t\t"0"\n'
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    (steam / "steamapps" / "libraryfolders.vdf").write_text(vdf, encoding="utf-8")

    return {
        "steam": str(steam),
        "dayz": str(dayz),
        "item": str(item_root),
        "server_profiles": str(base / "profiles" / "server"),
        "client_profiles": str(base / "profiles" / "client"),
    }


def parse_clients(value: str) -> tuple[str, ...]:
    text = (value or "").strip().casefold()
    if text in {"", "none"}:
        return ()
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not parts or any(part not in {"claude", "codex"} for part in parts):
        raise ValueError("invalid_clients")
    return tuple(client for client in ("claude", "codex") if client in parts)


def _command_string(command: Sequence[str] | str) -> str:
    if isinstance(command, str):
        return command
    return subprocess.list2cmdline([str(part) for part in command])


@dataclass
class ProcessResult:
    returncode: int | None
    stdout: str
    stderr: str


def _run_process(
    runner: Callable[..., object],
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    timeout: float = 1800.0,
) -> ProcessResult:
    try:
        completed = runner(
            [str(part) for part in command],
            shell=False,
            text=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env),
            cwd=str(cwd),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ProcessResult(None, "", f"timed out after {timeout:.0f}s")
    except OSError as error:
        return ProcessResult(None, "", str(error))
    returncode = getattr(completed, "returncode", None)
    stdout = getattr(completed, "stdout", "") or ""
    stderr = getattr(completed, "stderr", "") or ""
    if not isinstance(stdout, str):
        stdout = str(stdout)
    if not isinstance(stderr, str):
        stderr = str(stderr)
    return ProcessResult(
        returncode if isinstance(returncode, int) else None, stdout, stderr
    )


def _summarize_output(result: ProcessResult) -> dict[str, object]:
    output: dict[str, object] = {}
    stripped = result.stdout.strip()
    parsed = None
    if stripped:
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
    if parsed is not None:
        output["json"] = redact(parsed)
    elif stripped:
        output["stdout"] = redact_text(stripped)[:4000]
    if result.stderr.strip():
        output["stderr"] = redact_text(result.stderr.strip())[:4000]
    return output


def _stdout_json(stdout: str) -> object:
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _problem_fields(problem: Mapping[str, object]) -> tuple[str | None, str | None]:
    raw_code = problem.get("code")
    raw_remedy = problem.get("remedy")
    code: str | None = raw_code if isinstance(raw_code, str) else None
    remedy: str | None = raw_remedy if isinstance(raw_remedy, str) else None
    return code, remedy


def _setup_problems(payload: object) -> list[tuple[str | None, str | None]]:
    """Every complaint of a setup ``--json`` payload: ``missing``, else ``error``."""

    if not isinstance(payload, dict):
        return []
    problems: list[tuple[str | None, str | None]] = []
    missing = payload.get("missing")
    if isinstance(missing, list):
        for item in missing:
            if isinstance(item, dict):
                problems.append(_problem_fields(item))
    if not problems and isinstance(payload.get("error"), dict):
        problems.append(_problem_fields(payload["error"]))
    return problems


def _setup_problem(payload: object) -> tuple[str | None, str | None]:
    problems = _setup_problems(payload)
    return problems[0] if problems else (None, None)


def _setup_outcome(result: ProcessResult) -> tuple[object, bool]:
    payload = _stdout_json(result.stdout)
    ok = (
        result.returncode == 0
        and isinstance(payload, dict)
        and payload.get("ok") is True
    )
    return payload, ok


def run_checks(
    root: Path | str,
    paths: Mapping[str, Path],
    *,
    clients: Sequence[str],
    version: str,
    fixture: Mapping[str, str] | None = None,
) -> list[dict[str, object]]:
    """Verify keyfile, profile configs and per-client registrations."""

    base = Path(root)
    fixture_paths = dict(fixture or {})
    fixture_paths.setdefault("server_profiles", str(base / "profiles" / "server"))
    fixture_paths.setdefault("client_profiles", str(base / "profiles" / "client"))
    checks: list[dict[str, object]] = []

    keyfile = Path(paths["keyfile"])
    try:
        keyfile_ok = keyfile.is_file() and keyfile.stat().st_size > 0
    except OSError:
        keyfile_ok = False
    checks.append(
        {"name": "keyfile", "ok": keyfile_ok, "detail": str(keyfile)}
    )

    for check_name, folder_key in (
        ("profiles_server", "server_profiles"),
        ("profiles_client", "client_profiles"),
    ):
        folder = Path(fixture_paths[folder_key])
        config = folder / "dayz_mcp.json"
        ok = False
        host: str | None = None
        detail = str(config)
        try:
            payload = json.loads(config.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            detail = f"{config}: {error}"
        else:
            if isinstance(payload, dict):
                url = payload.get("url")
                if isinstance(url, str):
                    match = re.match(r"https?://([^/:]+)", url)
                    host = match.group(1) if match else None
                    ok = host == "127.0.0.1" and isinstance(payload.get("key"), str)
        checks.append(
            {"name": check_name, "ok": ok, "detail": detail, "host": host}
        )

    if "claude" in clients:
        path = Path(paths["claude_config"])
        ok = False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            servers = payload.get("mcpServers") if isinstance(payload, dict) else None
            ok = isinstance(servers, dict) and isinstance(servers.get("dayz-mcp"), dict)
        except (OSError, UnicodeError, json.JSONDecodeError):
            ok = False
        checks.append(
            {"name": "claude_registration", "ok": ok, "detail": str(path)}
        )

    if "codex" in clients:
        path = Path(paths["codex_config"])
        ok = False
        try:
            payload = tomllib.loads(path.read_text(encoding="utf-8"))
            servers = payload.get("mcp_servers")
            ok = isinstance(servers, dict) and isinstance(servers.get("dayz-mcp"), dict)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            ok = False
        checks.append(
            {"name": "codex_registration", "ok": ok, "detail": str(path)}
        )

    return checks


def _default_real_home() -> Path:
    return Path.home()


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., object] = subprocess.run,
    real_home: Callable[[], Path] | Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="cleanroom.py",
        description="Clean-room install check for a dayz-mcp release.",
        allow_abbrev=False,
    )
    parser.add_argument("--assets", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--clients", required=True)
    parser.add_argument("--claude-exe", default=None)
    parser.add_argument("--codex-exe", default=None)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(list(argv) if argv is not None else None)

    started = time.monotonic()
    root = Path(args.root).resolve()
    out_path = Path(args.out)
    report: dict[str, object] = {
        "schema_version": 1,
        "kind": "dayz-mcp-cleanroom-report-v1",
        "clients": args.clients,
        "root": str(root),
        "assets": {},
        "uv": {},
        "steps": [],
        "checks": [],
        "failed_step": None,
        "code": None,
        "remedy": None,
        "isolation": {},
        "real_config": {},
        "real_config_touched": False,
        "ok": False,
        "exit_code": 2,
        "total_duration_s": 0.0,
    }
    steps: list[dict[str, object]] = report["steps"]  # type: ignore[assignment]

    if real_home is None:
        real_home_path = _default_real_home()
    elif callable(real_home):
        real_home_path = Path(real_home())
    else:
        real_home_path = Path(real_home)
    before = real_config_digests(real_home_path)
    real_config_block: dict[str, object] = {
        "home": str(real_home_path),
        "before": before,
        "after": before,
        "touched": False,
    }
    report["real_config"] = real_config_block

    def finish() -> int:
        after = real_config_digests(real_home_path)
        touched = after != before
        real_config_block["after"] = after
        real_config_block["touched"] = touched
        report["real_config_touched"] = touched
        if touched and report["failed_step"] is None:
            report["failed_step"] = "real_config"
            report["code"] = "real_config_touched"
        ok = report["failed_step"] is None and not touched
        report["ok"] = ok
        exit_code = 0 if ok else 2
        report["exit_code"] = exit_code
        report["total_duration_s"] = round(time.monotonic() - started, 3)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(redact(report), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as error:
            print(f"cleanroom: cannot write report {out_path}: {error}", file=sys.stderr)
            return 2
        print(
            json.dumps(
                {
                    "ok": ok,
                    "exit_code": exit_code,
                    "failed_step": report["failed_step"],
                    "code": report["code"],
                    "report": str(out_path),
                },
                sort_keys=True,
            )
        )
        return exit_code

    try:
        clients = parse_clients(args.clients)
    except ValueError:
        report["code"] = "invalid_clients"
        report["failed_step"] = "arguments"
        print(f"cleanroom: invalid --clients {args.clients!r}", file=sys.stderr)
        return finish()

    paths = isolation_paths(root)
    report["isolation"] = {
        "verified": False,
        "paths": {key: str(value) for key, value in paths.items()},
    }
    try:
        assert_isolation(root, paths)
    except IsolationError as error:
        report["isolation"]["verified"] = False  # type: ignore[index]
        report["code"] = error.code
        report["failed_step"] = "isolation"
        report["error"] = {"code": error.code, "detail": redact_text(error.detail)}
        return finish()
    report["isolation"]["verified"] = True  # type: ignore[index]

    try:
        assets_dir, version, assets_source = resolve_assets(args.assets, root)
        if assets_source == "directory":
            requirements_path, wheel_uri = local_requirements_file(
                assets_dir, root, version
            )
            requirements_info: dict[str, object] = {
                "mode": "local_wheel",
                "path": str(requirements_path),
                "uri": wheel_uri,
            }
        else:
            requirements_path = assets_dir / "dayz-mcp-requirements.txt"
            requirements_info = {
                "mode": "published",
                "path": str(requirements_path),
            }
        verified = verify_asset_checksums(assets_dir)
    except CleanroomError as error:
        report["code"] = error.code
        report["failed_step"] = "assets"
        report["error"] = {"code": error.code, "detail": redact_text(error.detail)}
        return finish()
    report["assets"] = {
        "source": assets_source,
        "dir": str(assets_dir),
        "version": version,
        "checksums_verified": verified,
        "requirements": requirements_info,
    }

    try:
        fixture = build_steam_fixture(root, assets_dir, version)
    except CleanroomError as error:
        report["code"] = error.code
        report["failed_step"] = "steam_fixture"
        report["error"] = {"code": error.code, "detail": redact_text(error.detail)}
        return finish()

    env = build_child_env(root)
    # CODEX_HOME must exist before the first child runs (setup accepts only
    # this value, and the Codex CLI creates its config inside it).
    Path(env["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)

    def record_step(
        name: str,
        command: str,
        exit_code: int | None,
        duration_s: float,
        output: object | None = None,
        *,
        code: str | None = None,
        remedy: str | None = None,
    ) -> dict[str, object]:
        step: dict[str, object] = {
            "name": name,
            "command": redact_text(command),
            "exit_code": exit_code,
            "duration_s": round(duration_s, 3),
        }
        if output is not None:
            step["output"] = redact(output)
        if code:
            step["code"] = code
        if remedy:
            step["remedy"] = remedy
        steps.append(step)
        return step

    def fail_step(name: str, code: str | None, remedy: str | None = None) -> int:
        report["failed_step"] = name
        report["code"] = code or "step_failed"
        report["remedy"] = remedy
        return finish()

    def run_step(
        name: str,
        command: Sequence[str] | str,
        *,
        timeout: float = 1800.0,
    ) -> tuple[ProcessResult, float]:
        started_step = time.monotonic()
        if isinstance(command, str):
            result = ProcessResult(None, "", "not a runnable command")
        else:
            result = _run_process(runner, command, env=env, cwd=root, timeout=timeout)
        return result, time.monotonic() - started_step

    # (1) uv: from PATH or the pinned official archive with published sha256.
    started_step = time.monotonic()
    uv_exe = shutil.which("uv", path=env.get("PATH"))
    if uv_exe is not None:
        report["uv"] = {"version": UV_VERSION, "source": "path", "path": uv_exe}
        record_step(
            "uv",
            f"which uv -> {uv_exe}",
            0,
            time.monotonic() - started_step,
            {"source": "path", "path": uv_exe},
        )
    else:
        archive_url = (
            f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/"
            f"{UV_ARCHIVE}"
        )
        try:
            download_dir = root / "uv-download"
            archive_path = download_dir / UV_ARCHIVE
            _download(archive_url, archive_path)
            published_text = _download_text(archive_url + ".sha256")
            published_digest = (
                published_text.strip().split()[0].lower()
                if published_text.strip()
                else ""
            )
            actual_digest = sha256_file(archive_path)
            if actual_digest != UV_ARCHIVE_SHA256.lower():
                raise CleanroomError(
                    "uv_checksum_mismatch",
                    f"pinned {UV_ARCHIVE_SHA256.lower()}, downloaded {actual_digest}",
                )
            if published_digest and published_digest != actual_digest:
                raise CleanroomError(
                    "uv_checksum_mismatch",
                    f"published {published_digest}, downloaded {actual_digest}",
                )
            uv_dir = root / "uv"
            uv_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive_path) as archive:
                member = next(
                    (
                        name
                        for name in archive.namelist()
                        if PurePosixPath(name.replace("\\", "/")).name.casefold()
                        == "uv.exe"
                    ),
                    None,
                )
                if member is None:
                    raise CleanroomError(
                        "uv_download_failed", f"{UV_ARCHIVE} has no uv.exe"
                    )
                (uv_dir / "uv.exe").write_bytes(archive.read(member))
            uv_exe = str(uv_dir / "uv.exe")
            env["PATH"] = str(uv_dir) + os.pathsep + env.get("PATH", "")
            report["uv"] = {
                "version": UV_VERSION,
                "source": "download",
                "path": uv_exe,
                "sha256": actual_digest,
            }
            record_step(
                "uv",
                f"download uv {UV_VERSION} ({UV_ARCHIVE}) and verify sha256",
                0,
                time.monotonic() - started_step,
                report["uv"],
            )
        except CleanroomError as error:
            record_step(
                "uv",
                f"download uv {UV_VERSION} ({UV_ARCHIVE}) and verify sha256",
                1,
                time.monotonic() - started_step,
                {"error": redact_text(error.detail)},
                code=error.code,
            )
            return fail_step("uv", error.code)
        except (urllib.error.URLError, OSError, TimeoutError, zipfile.BadZipFile) as error:
            record_step(
                "uv",
                f"download uv {UV_VERSION} ({UV_ARCHIVE}) and verify sha256",
                1,
                time.monotonic() - started_step,
                {"error": redact_text(str(error))},
                code="uv_download_failed",
            )
            return fail_step("uv", "uv_download_failed")

    assert uv_exe is not None

    # (2) uv python install 3.14
    install_cmd = [uv_exe, "python", "install", "3.14", "--no-bin", "--no-registry"]
    result, duration = run_step("python_install", install_cmd)
    record_step(
        "python_install",
        _command_string(install_cmd),
        result.returncode,
        duration,
        _summarize_output(result),
        code=None if result.returncode == 0 else "uv_python_install_failed",
    )
    if result.returncode != 0:
        return fail_step("python_install", "uv_python_install_failed")

    # (3) resolve the managed interpreter and create the --without-pip venv.
    started_step = time.monotonic()
    find_cmd = [uv_exe, "python", "find", "--managed-python", "3.14"]
    find_result = _run_process(runner, find_cmd, env=env, cwd=root)
    managed_python = find_result.stdout.strip().splitlines()[-1].strip() if find_result.stdout.strip() else ""
    venv_dir = root / "venv"
    venv_cmd = [managed_python or "<managed python>", "-m", "venv", "--without-pip", str(venv_dir)]
    command_text = (
        _command_string(find_cmd) + " && " + _command_string(venv_cmd)
    )
    if find_result.returncode != 0 or not managed_python:
        record_step(
            "venv",
            command_text,
            find_result.returncode if find_result.returncode is not None else 1,
            time.monotonic() - started_step,
            {
                "managed_python": managed_python or None,
                "find": _summarize_output(find_result),
            },
            code="uv_python_find_failed",
        )
        return fail_step("venv", "uv_python_find_failed")
    venv_result = _run_process(
        runner, [managed_python, "-m", "venv", "--without-pip", str(venv_dir)], env=env, cwd=root
    )
    record_step(
        "venv",
        command_text,
        venv_result.returncode,
        time.monotonic() - started_step,
        {
            "managed_python": managed_python,
            "venv": str(venv_dir),
            "stderr": redact_text(venv_result.stderr.strip())[:4000] or None,
        },
        code=None if venv_result.returncode == 0 else "venv_create_failed",
    )
    if venv_result.returncode != 0:
        return fail_step("venv", "venv_create_failed")
    venv_python = venv_dir / "Scripts" / "python.exe"
    dayz_mcp_exe = venv_dir / "Scripts" / "dayz-mcp.exe"

    # (4) install the release requirements with hashes enforced.
    pip_cmd = [
        uv_exe,
        "pip",
        "install",
        "--python",
        str(venv_python),
        "--link-mode=copy",
        "--require-hashes",
        "-r",
        str(requirements_path),
    ]
    pip_result, pip_duration = run_step("install", pip_cmd)
    record_step(
        "install",
        _command_string(pip_cmd),
        pip_result.returncode,
        pip_duration,
        _summarize_output(pip_result),
        code=None if pip_result.returncode == 0 else "uv_pip_install_failed",
    )
    if pip_result.returncode != 0:
        return fail_step("install", "uv_pip_install_failed")

    # (5) compare the installed VERSION.json with the release asset.
    started_step = time.monotonic()
    installed_version = (
        venv_dir / "Lib" / "site-packages" / "dayz_mcp" / "VERSION.json"
    )
    asset_version = assets_dir / "VERSION.json"
    installed_digest = (
        sha256_file(installed_version) if installed_version.is_file() else None
    )
    asset_digest = sha256_file(asset_version)
    version_match = installed_digest is not None and installed_digest == asset_digest
    record_step(
        "version_match",
        "compare installed dayz_mcp/VERSION.json with assets/VERSION.json",
        0 if version_match else 1,
        time.monotonic() - started_step,
        {
            "match": version_match,
            "installed_sha256": installed_digest,
            "assets_sha256": asset_digest,
            "version": version,
        },
        code=None if version_match else "version_json_mismatch",
    )
    if not version_match:
        return fail_step("version_match", "version_json_mismatch")

    # (6) dayz-mcp setup --json against the fixture.
    try:
        assert_isolation(root, isolation_paths(root))
    except IsolationError as error:
        report["code"] = error.code
        report["failed_step"] = "setup"
        report["error"] = {"code": error.code, "detail": redact_text(error.detail)}
        return finish()
    setup_args: list[str] = [
        "setup",
        "--json",
        "--steam",
        fixture["steam"],
        "--dayz",
        fixture["dayz"],
        "--item",
        fixture["item"],
        "--server-profiles",
        fixture["server_profiles"],
        "--client-profiles",
        fixture["client_profiles"],
    ]
    if "claude" in clients and args.claude_exe:
        setup_args.extend(["--claude-exe", args.claude_exe])
    if "codex" in clients and args.codex_exe:
        setup_args.extend(["--codex-exe", args.codex_exe])
    setup_cmd: list[str] = [str(dayz_mcp_exe), *setup_args]
    setup_result, setup_duration = run_step("setup", setup_cmd)
    setup_payload, setup_ok = _setup_outcome(setup_result)
    problems = _setup_problems(setup_payload)
    guard_only = (
        not setup_ok
        and bool(problems)
        and all(code == "client_home_mismatch" for code, _ in problems)
    )
    if setup_ok:
        record_step(
            "setup",
            _command_string(setup_cmd),
            setup_result.returncode,
            setup_duration,
            _summarize_output(setup_result),
        )
    elif guard_only:
        # The #568 guard refusing the redirected USERPROFILE is expected here.
        step = record_step(
            "setup",
            _command_string(setup_cmd),
            setup_result.returncode,
            setup_duration,
            _summarize_output(setup_result),
            code="client_home_mismatch",
            remedy=problems[0][1],
        )
        step["accepted"] = True
        try:
            script = write_setup_script(root)
        except OSError as error:
            record_step(
                "setup_isolated",
                f"write {root / SETUP_ISOLATED_FILENAME}",
                1,
                0.0,
                {"error": redact_text(str(error))},
                code="setup_script_failed",
            )
            return fail_step("setup_isolated", "setup_script_failed")
        isolated_cmd = [str(venv_python), str(script), *setup_args]
        isolated_result, isolated_duration = run_step("setup_isolated", isolated_cmd)
        isolated_payload, isolated_ok = _setup_outcome(isolated_result)
        isolated_code: str | None = None
        isolated_remedy: str | None = None
        if not isolated_ok:
            isolated_code, isolated_remedy = _setup_problem(isolated_payload)
            if not isolated_code:
                isolated_code = (
                    "setup_failed"
                    if isolated_result.returncode != 0
                    else "setup_not_ok"
                )
        record_step(
            "setup_isolated",
            _command_string(isolated_cmd),
            isolated_result.returncode,
            isolated_duration,
            _summarize_output(isolated_result),
            code=isolated_code,
            remedy=isolated_remedy,
        )
        if not isolated_ok:
            return fail_step("setup_isolated", isolated_code, isolated_remedy)
    else:
        other = [
            (code, remedy)
            for code, remedy in problems
            if code != "client_home_mismatch"
        ]
        setup_code: str | None
        setup_remedy: str | None
        if other:
            setup_code, setup_remedy = other[0]
        elif problems:
            setup_code, setup_remedy = problems[0]
        else:
            setup_code, setup_remedy = None, None
        if not setup_code:
            setup_code = (
                "setup_failed"
                if setup_result.returncode != 0
                else "setup_not_ok"
            )
        record_step(
            "setup",
            _command_string(setup_cmd),
            setup_result.returncode,
            setup_duration,
            _summarize_output(setup_result),
            code=setup_code,
            remedy=setup_remedy,
        )
        return fail_step("setup", setup_code, setup_remedy)

    # (7) registrations, keyfile and profile configs inside the isolated root.
    started_step = time.monotonic()
    checks = run_checks(
        root, paths, clients=clients, version=version, fixture=fixture
    )
    report["checks"] = checks
    checks_ok = all(check.get("ok") is True for check in checks)
    record_step(
        "checks",
        "verify registrations, keyfile and dayz_mcp.json in the isolated profile",
        0 if checks_ok else 2,
        time.monotonic() - started_step,
        {"checks": checks},
        code=None if checks_ok else "cleanroom_check_failed",
    )
    if not checks_ok:
        return fail_step("checks", "cleanroom_check_failed")

    return finish()


if __name__ == "__main__":
    sys.exit(main())
