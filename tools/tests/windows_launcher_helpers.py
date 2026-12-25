"""Shared fixtures for the Windows launcher tests: Steam folders and console stubs.

Nothing here reads or writes the real machine's Steam, DayZ, DayZ Tools or
%LOCALAPPDATA%: every folder is made under the test's temporary directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

from tests.pe_helpers import write_fake_x64_pe

VANILLA_MISSIONS = (
    "dayzOffline.chernarusplus",
    "dayzOffline.enoch",
    "dayzOffline.sakhal",
)


def version_document(pbo: bytes, version: str = "1.6") -> bytes:
    """The VERSION.json a workshop item and its wheel share byte for byte."""
    return json.dumps(
        {"pbo_sha256": hashlib.sha256(pbo).hexdigest(), "version": version},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def make_fake_steam(
    base: Path,
    *,
    pbo: bytes,
    item_id: str,
    version: bytes | None = None,
) -> SimpleNamespace:
    """A made-up Steam folder with one library holding DayZ, tools and the item.

    The layout is what ``setup_cmd`` reads through ``--steam``:
    ``steamapps/libraryfolders.vdf`` names one library with app 221100;
    ``common/DayZ`` holds ``DayZ_x64.exe`` and ``DayZDiag_x64.exe``;
    ``common/DayZ Tools/Bin/AddonBuilder/AddonBuilder.exe`` is the builder;
    ``common/DayZServer/mpmissions`` holds the three vanilla missions; and the
    workshop item ``221100/<item_id>`` carries ``Addons/DayZ_MCP.pbo`` and its
    ``VERSION.json``.
    """
    base = Path(base)
    steam = base / "Steam"
    library = steam
    (steam / "steamapps").mkdir(parents=True, exist_ok=True)
    (steam / "steamclient.dll").write_bytes(b"steamclient")
    escaped = str(library).replace("\\", "\\\\")
    (steam / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n    "0"\n    {\n'
        f'        "path"    "{escaped}"\n'
        '        "apps"\n        {\n            "221100"    "200"\n        }\n'
        "    }\n}\n",
        encoding="utf-8",
    )
    dayz = library / "steamapps" / "common" / "DayZ"
    dayz.mkdir(parents=True, exist_ok=True)
    (dayz / "DayZ_x64.exe").write_bytes(b"dayz-x64")
    (dayz / "DayZDiag_x64.exe").write_bytes(b"dayz-diag-x64")
    tools = library / "steamapps" / "common" / "DayZ Tools"
    builder = tools / "Bin" / "AddonBuilder"
    builder.mkdir(parents=True, exist_ok=True)
    (builder / "AddonBuilder.exe").write_bytes(b"addon-builder")
    server = library / "steamapps" / "common" / "DayZServer"
    for mission in VANILLA_MISSIONS:
        (server / "mpmissions" / mission).mkdir(parents=True, exist_ok=True)
    item = library / "steamapps" / "workshop" / "content" / "221100" / item_id
    (item / "Addons").mkdir(parents=True, exist_ok=True)
    (item / "Addons" / "DayZ_MCP.pbo").write_bytes(pbo)
    payload = version_document(pbo) if version is None else version
    (item / "VERSION.json").write_bytes(payload)
    return SimpleNamespace(
        steam=steam,
        library=library,
        dayz=dayz,
        dayz_diag=dayz / "DayZDiag_x64.exe",
        tools=tools,
        addon_builder=builder / "AddonBuilder.exe",
        server=server,
        item=item,
        version=payload,
    )


def write_cli_stub(path: Path) -> Path:
    """A file that passes the pinned-CLI x64 PE check; it is never executed."""
    write_fake_x64_pe(path)
    return path


def console_runner(record: list[list[str]] | None = None):
    """A subprocess.run stand-in for the pinned CLIs and the runs gate.

    ``pin_installer_clis`` asks each CLI for an absent server name and pins the
    exact output; ``run_runs_backup_gate`` asks the runs gate for its verdict.
    """

    class _Completed:
        def __init__(self, code: int, out: str, err: str) -> None:
            self.returncode, self.stdout, self.stderr = code, out, err

    def runner(argv, **_kwargs):
        command = [str(item) for item in argv]
        if record is not None:
            record.append(command)
        if any(item.endswith("p0s_gate.py") for item in command):
            return _Completed(0, '{"source_absent":true,"status":"verified"}\n', "")
        name = Path(command[0]).name.casefold()
        if name == "claude.exe":
            return _Completed(
                1,
                "",
                'No MCP server named "p0s-absent-fixture-do-not-create". '
                "Run `claude mcp add` to add one.\n",
            )
        if name == "codex.exe":
            return _Completed(
                1, "", "Error: No MCP server named 'p0s-absent-fixture-do-not-create' found.\n"
            )
        raise AssertionError(f"unexpected command: {command}")

    return runner


def tree_state(root: Path) -> dict[str, tuple[int, int, str]]:
    """Relative path -> (size, mtime_ns, sha256) for every file under root."""
    state: dict[str, tuple[int, int, str]] = {}
    for entry in sorted(Path(root).rglob("*")):
        if not entry.is_file() or entry.is_symlink() or _is_junction(entry):
            continue
        info = entry.stat()
        state[entry.relative_to(root).as_posix()] = (
            info.st_size,
            info.st_mtime_ns,
            hashlib.sha256(entry.read_bytes()).hexdigest(),
        )
    return state


def _is_junction(path: Path) -> bool:
    try:
        return bool(os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (AttributeError, OSError):
        return False
