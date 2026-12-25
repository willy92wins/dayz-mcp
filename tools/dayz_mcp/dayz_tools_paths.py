"""Resolve DayZ Tools, Steam, and DayZDiag roots without assuming C:\\Program Files.

Order, and only this order:
  1. ``DAYZ_TOOLS_PATH`` if set to a non-empty value;
  2. the registry, which is where a normal install records itself (see below);
  3. the historical default under ``C:\\Program Files (x86)\\Steam`` as last-resort
     fallback.

Step 2 exists because a Steam library on another drive is the common case, not the
exotic one, and the registry answers it without parsing ``libraryfolders.vdf``. The
keys below were READ on a live Windows 11 host on 2026-08-21, not inferred:

    HKCU\\Software\\Bohemia Interactive\\DayZ Tools    path         -> ...\\common\\DayZ Tools
    HKCU\\Software\\Valve\\Steam                       SteamPath    -> c:/program files (x86)/steam
    HKLM\\SOFTWARE\\WOW6432Node\\Valve\\Steam          InstallPath  -> C:\\Program Files (x86)\\Steam
    HKLM\\SOFTWARE\\Valve\\Steam                        InstallPath  -> C:\\Program Files (x86)\\Steam

The Bohemia key is tried first: it points AT the Tools, so it stays correct when the
library moves. Note ``SteamPath`` comes back lowercased with forward slashes, which is
why every value goes through ``Path`` before use.

Every registry read is best-effort by design. ``winreg`` does not exist off Windows and
a key can be missing, renamed or of the wrong type on Windows too -- a portable Steam, a
per-user install, a machine where DayZ Tools was never launched. None of that is an
error here: the step contributes nothing and the chain falls through to the default,
which is exactly what the caller would have got before this step existed.
"""

from __future__ import annotations

import os
import stat as _stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


TOOLS_ENV = "DAYZ_TOOLS_PATH"
# (hive, subkey, value). Order matters: the Bohemia key names the Tools directly.
REGISTRY_TOOLS_KEYS: tuple[tuple[str, str, str], ...] = (
    ("HKEY_CURRENT_USER", r"Software\Bohemia Interactive\DayZ Tools", "path"),
)
# Steam roots; the Tools live under <steam>\steamapps\common\DayZ Tools.
REGISTRY_STEAM_KEYS: tuple[tuple[str, str, str], ...] = (
    ("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath"),
    ("HKEY_LOCAL_MACHINE", r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
    ("HKEY_LOCAL_MACHINE", r"SOFTWARE\Valve\Steam", "InstallPath"),
)
# Last-resort fallback. Not a discovered install — the path the package used to hardcode.
DEFAULT_STEAM_ROOT = Path(r"C:\Program Files (x86)\Steam")
DEFAULT_TOOLS_ROOT = DEFAULT_STEAM_ROOT / "steamapps" / "common" / "DayZ Tools"
DEFAULT_DAYZ_ROOT = DEFAULT_STEAM_ROOT / "steamapps" / "common" / "DayZ"
DIAG_NAME = "DayZDiag_x64.exe"
STEAM_CLIENT_DLL = "steamclient.dll"


def default_game_path() -> Path:
    """Game folder the daemon uses when --game-path and DAYZ_GAME_PATH are absent."""
    if os.name == "nt":
        return DEFAULT_DAYZ_ROOT
    return Path.home() / ".steam" / "steam" / "steamapps" / "common" / "DayZ"


# The AddonBuilder directory, relative to the DayZ Tools root. Sealing may
# choose another one through DAYZ_ADDON_BUILDER_DIR (fb-20261207-185020-d3ce):
# on this host Bin\AddonBuilder\AddonBuilder.exe is a shim whose python.exe
# child the sealed debug gate cannot approve, while the real toolchain lives
# in Bin\AddonBuilder\real. The choice is made only at seal time and recorded
# in closure-manifest.json; runtime code reads it from the sealed bundle,
# never from the environment.
ADDON_BUILDER_DIR_ENV = "DAYZ_ADDON_BUILDER_DIR"
DEFAULT_ADDON_BUILDER_DIR: tuple[str, ...] = ("Bin", "AddonBuilder")
ADDON_BUILDER_EXE_NAME = "AddonBuilder.exe"
ADDON_BUILDER_RELATIVE = (*DEFAULT_ADDON_BUILDER_DIR, ADDON_BUILDER_EXE_NAME)
# Files of the AddonBuilder tree, relative to the AddonBuilder directory.
ADDON_BUILDER_TREE_FILES: tuple[tuple[str, ...], ...] = (
    ("AddonBuilder.exe",),
    ("AddonBuilder.exe.config",),
    ("log4net.dll",),
    ("NDesk.Options.dll",),
    ("SharedResources.dll",),
    ("SteamHelper.dll",),
    ("SteamLayerWrap.dll",),
    ("steam_api.dll",),
    ("Utils.dll",),
    ("en-US", "SharedResources.resources.dll"),
    ("logger.xml",),
    ("steam_appid.txt",),
)
_TOOLS_OTHER_FILES: tuple[tuple[str, ...], ...] = (
    ("Bin", "Binarize", "binarize.exe"),
    ("Bin", "Binarize", "steam_api64.dll"),
    ("Bin", "Binarize", "bin.txt"),
    ("Bin", "Binarize", "bin", "config.cpp"),
    ("Bin", "CfgConvert", "CfgConvert.exe"),
    ("Bin", "PboUtils", "FileBank.exe"),
    ("Bin", "PboUtils", "NativeMethods.dll"),
    ("Bin", "PboUtils", "log4net.dll"),
    ("Bin", "PboUtils", "LibCommon.dll"),
    ("Bin", "PboUtils", "exclude.lst"),
)


def addon_builder_relative(
    addon_builder_dir: tuple[str, ...] = DEFAULT_ADDON_BUILDER_DIR,
) -> tuple[str, ...]:
    return (*addon_builder_dir, ADDON_BUILDER_EXE_NAME)


def tools_relative_files(
    addon_builder_dir: tuple[str, ...] = DEFAULT_ADDON_BUILDER_DIR,
) -> tuple[tuple[str, ...], ...]:
    """Closure files under the Tools root, AddonBuilder tree first."""
    tree = tuple(
        (*addon_builder_dir, *parts) for parts in ADDON_BUILDER_TREE_FILES
    )
    return tree + _TOOLS_OTHER_FILES


# Same files the builder used to pin as absolute paths under the default Tools root.
TOOLS_RELATIVE_FILES: tuple[tuple[str, ...], ...] = tools_relative_files()


_DOS_DEVICE_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{digit}" for digit in range(1, 10)}
    | {f"lpt{digit}" for digit in range(1, 10)}
)


def parse_addon_builder_dir(raw: object) -> tuple[str, ...]:
    """Parse a Tools-relative AddonBuilder directory, fail-closed.

    ``None`` and blank select the default. Absolute paths, drive/UNC
    spellings, ``:`` and any empty, ``.`` or ``..`` segment are rejected, so a
    parsed value can never leave the Tools root. Both separators are accepted
    on input; the tuple is the canonical form.
    """
    if raw is None:
        return DEFAULT_ADDON_BUILDER_DIR
    if type(raw) is not str:
        raise ValueError("addon_builder_dir_invalid")
    value = raw.strip()
    if not value:
        return DEFAULT_ADDON_BUILDER_DIR
    pure = PureWindowsPath(value)
    if (
        pure.is_absolute()
        or pure.drive
        or value.startswith(("\\\\", "//"))
        or ":" in value
        or "\0" in value
    ):
        raise ValueError("addon_builder_dir_invalid")
    parts = tuple(value.replace("\\", "/").split("/"))
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("addon_builder_dir_invalid")
    # Checked on the raw segments: stripping the whole value first would
    # hide a trailing dot or space on the last component.
    for part in raw.replace("\\", "/").split("/"):
        # Windows strips a trailing dot or space and resolves DOS device
        # names (with or without an extension) to devices, not directories:
        # either spelling would name something other than the sealed path.
        if part.endswith((".", " ")):
            raise ValueError("addon_builder_dir_invalid")
        if part.strip().split(".", 1)[0].casefold() in _DOS_DEVICE_STEMS:
            raise ValueError("addon_builder_dir_invalid")
    return parts


def addon_builder_dir_posix(addon_builder_dir: tuple[str, ...]) -> str:
    return "/".join(addon_builder_dir)


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction is not None and is_junction())


def validate_addon_builder_dir(
    parts: tuple[str, ...],
    *,
    tools_root: Path,
    is_file: Callable[[Path], bool] | None = None,
    is_reparse: Callable[[Path], bool] | None = None,
) -> tuple[str, ...]:
    """Filesystem-check an explicitly chosen AddonBuilder directory.

    No directory component on the way to the chosen directory, and no
    directory component below it on the way to any file of
    ``ADDON_BUILDER_TREE_FILES`` (e.g. a junction in ``real\\en-US``), may be
    a reparse point, and the directory must hold ``AddonBuilder.exe``.
    """
    check_reparse = _is_reparse_point if is_reparse is None else is_reparse
    root = Path(tools_root)
    current = root
    for part in parts:
        current = current / part
        if check_reparse(current):
            raise ValueError(f"addon_builder_dir_invalid:reparse:{current}")
    chosen = current
    for tree_parts in ADDON_BUILDER_TREE_FILES:
        node = chosen
        for part in tree_parts[:-1]:
            node = node / part
            if check_reparse(node):
                raise ValueError(f"addon_builder_dir_invalid:reparse:{node}")
    exists = Path.is_file if is_file is None else is_file
    if not exists(chosen / ADDON_BUILDER_EXE_NAME):
        raise ValueError(f"addon_builder_dir_invalid:missing_exe:{chosen}")
    return parts


def resolve_addon_builder_dir(
    environ: Mapping[str, str] | None = None,
    *,
    tools_root: Path,
    is_file: Callable[[Path], bool] | None = None,
    is_reparse: Callable[[Path], bool] | None = None,
) -> tuple[str, ...]:
    """The seal-time AddonBuilder directory under ``tools_root``.

    Only an explicitly set ``DAYZ_ADDON_BUILDER_DIR`` is filesystem-checked
    (see ``validate_addon_builder_dir``). The default needs no check here;
    ``require_dayz_layout`` already pins its marker. Raises
    ``ValueError("addon_builder_dir_invalid...")``.
    """
    raw = _mapping(environ).get(ADDON_BUILDER_DIR_ENV)
    parts = parse_addon_builder_dir(raw)
    if raw is None or (type(raw) is str and not raw.strip()):
        return parts
    return validate_addon_builder_dir(
        parts, tools_root=tools_root, is_file=is_file, is_reparse=is_reparse
    )
# Steam's own client DLLs stay out of the launcher closure. Steam updates them on its own
# schedule, so pinning them by hash makes the bundle verifier fail on a third party's release
# calendar, and a red that cannot separate an update from tampering is a red nobody reads.
# The closure keeps what this project builds or freezes: the bundle, DayZ Tools and the diag
# executable. Recorded in plans/inbox-20260830/physical-ownership-addendum-v1.md, section
# "Enmienda 2026-09-02".
STEAM_RELATIVE_FILES: tuple[str, ...] = ()
ADDON_HELPER_RELATIVE: tuple[tuple[str, ...], ...] = (
    ("Bin", "Binarize", "binarize.exe"),
    ("Bin", "CfgConvert", "CfgConvert.exe"),
    ("Bin", "PboUtils", "FileBank.exe"),
)


@dataclass(frozen=True, slots=True)
class DayZLayout:
    tools: Path
    steam: Path
    dayz: Path


def _mapping(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _env_tools(environ: Mapping[str, str] | None) -> Path | None:
    value = _mapping(environ).get(TOOLS_ENV)
    if type(value) is not str or not value.strip():
        return None
    return Path(value.strip())


def read_registry_string(hive: str, subkey: str, value: str) -> str | None:
    """One registry string, or None. Never raises -- see the module docstring."""
    try:
        import winreg
    except ImportError:
        return None
    try:
        root = getattr(winreg, hive)
        with winreg.OpenKey(root, subkey) as handle:
            data, kind = winreg.QueryValueEx(handle, value)
    except OSError:
        return None
    except AttributeError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or type(data) is not str:
        return None
    data = data.strip()
    return data or None


def _registry_tools(
    reader: Callable[[str, str, str], str | None] | None = None,
) -> list[Path]:
    """Tools roots the registry knows about, best first, no duplicates yet."""
    read = reader if reader is not None else read_registry_string
    found: list[Path] = []
    for hive, subkey, value in REGISTRY_TOOLS_KEYS:
        raw = read(hive, subkey, value)
        if raw:
            found.append(Path(raw))
    for hive, subkey, value in REGISTRY_STEAM_KEYS:
        raw = read(hive, subkey, value)
        if raw:
            found.append(Path(raw) / "steamapps" / "common" / "DayZ Tools")
    return found


def _unique(paths: list[Path]) -> list[Path]:
    """Drop later paths equal under os.path.normcase; the first spelling wins.

    On Windows, case-only and separator-only differences collapse to one entry.
    """
    seen: set[str] = set()
    ordered: list[Path] = []
    for path in paths:
        folded = os.path.normcase(str(path))
        if folded in seen:
            continue
        seen.add(folded)
        ordered.append(path)
    return ordered


def _steam_root_from_tools(tools: Path) -> Path | None:
    if tools.name.casefold() != "dayz tools":
        return None
    common = tools.parent
    steamapps = common.parent
    if common.name.casefold() != "common" or steamapps.name.casefold() != "steamapps":
        return None
    return steamapps.parent


def tools_root_candidates(
    environ: Mapping[str, str] | None = None,
    registry: Callable[[str, str, str], str | None] | None = None,
) -> list[Path]:
    paths: list[Path] = []
    env_tools = _env_tools(environ)
    if env_tools is not None:
        paths.append(env_tools)
    paths.extend(_registry_tools(registry))
    paths.append(DEFAULT_TOOLS_ROOT)
    return _unique(paths)


def steam_root_candidates(tools: Path) -> list[Path]:
    paths: list[Path] = []
    inferred = _steam_root_from_tools(tools)
    if inferred is not None:
        paths.append(inferred)
    paths.append(DEFAULT_STEAM_ROOT)
    return _unique(paths)


def dayz_root_candidates(tools: Path, steam: Path) -> list[Path]:
    paths: list[Path] = []
    if tools.parent.name.casefold() == "common":
        paths.append(tools.parent / "DayZ")
    paths.append(steam / "steamapps" / "common" / "DayZ")
    paths.append(DEFAULT_DAYZ_ROOT)
    return _unique(paths)


def selected_layout(environ: Mapping[str, str] | None = None) -> DayZLayout:
    """Env if set, else the historical default. Does not touch the filesystem."""
    tools = _env_tools(environ) or DEFAULT_TOOLS_ROOT
    steam = _steam_root_from_tools(tools) or DEFAULT_STEAM_ROOT
    if tools.parent.name.casefold() == "common":
        dayz = tools.parent / "DayZ"
    else:
        dayz = steam / "steamapps" / "common" / "DayZ"
    return DayZLayout(tools=tools, steam=steam, dayz=dayz)


def _first_file(
    roots: list[Path],
    relative: Path,
    is_file: Callable[[Path], bool],
) -> Path | None:
    for root in roots:
        if is_file(root / relative):
            return root
    return None


def require_dayz_layout(
    *,
    environ: Mapping[str, str] | None = None,
    is_file: Callable[[Path], bool] | None = None,
    registry: Callable[[str, str, str], str | None] | None = None,
    addon_builder_dir: tuple[str, ...] = DEFAULT_ADDON_BUILDER_DIR,
) -> DayZLayout:
    """First candidate whose marker file exists; otherwise name every path tried."""
    exists = Path.is_file if is_file is None else is_file
    tools_tried = tools_root_candidates(environ, registry=registry)
    tools = _first_file(
        tools_tried, Path(*addon_builder_relative(addon_builder_dir)), exists
    )
    if tools is None:
        raise ValueError(
            "dayz_tools_not_found: tried "
            + "; ".join(str(path) for path in tools_tried)
            + f"; set {TOOLS_ENV} to the DayZ Tools directory"
        )
    steam_tried = steam_root_candidates(tools)
    steam = _first_file(steam_tried, Path(STEAM_CLIENT_DLL), exists)
    if steam is None:
        raise ValueError(
            "steam_root_not_found: tried "
            + "; ".join(str(path) for path in steam_tried)
            + f"; set {TOOLS_ENV} to the DayZ Tools directory under steamapps\\common"
        )
    dayz_tried = dayz_root_candidates(tools, steam)
    dayz = _first_file(dayz_tried, Path(DIAG_NAME), exists)
    if dayz is None:
        raise ValueError(
            "dayz_diag_not_found: tried "
            + "; ".join(str(path / DIAG_NAME) for path in dayz_tried)
            + f"; set {TOOLS_ENV} so DayZDiag sits next to DayZ Tools, or install DayZDiag"
        )
    return DayZLayout(tools=tools, steam=steam, dayz=dayz)


def resolved_layout(
    *,
    environ: Mapping[str, str] | None = None,
    is_file: Callable[[Path], bool] | None = None,
    registry: Callable[[str, str, str], str | None] | None = None,
    addon_builder_dir: tuple[str, ...] = DEFAULT_ADDON_BUILDER_DIR,
) -> DayZLayout:
    """The layout the bundle builder seals: require_dayz_layout, else selected_layout.

    build_native_launcher resolves through the env var, the registry and marker files.
    A check that asked selected_layout instead compared a bundle sealed with DayZ Tools
    on another drive against C: and refused it (fb-20260927-170437-19b5). When nothing
    is found the builder cannot seal, and this falls back to the pure selection.

    The marker is the AddonBuilder exe of ``addon_builder_dir``: at runtime
    that directory comes from the sealed bundle, so a Tools root that only
    carries the historical shim does not shadow the root the seal chose.
    """
    try:
        return require_dayz_layout(
            environ=environ,
            is_file=is_file,
            registry=registry,
            addon_builder_dir=addon_builder_dir,
        )
    except ValueError:
        return selected_layout(environ)


def external_file_paths(
    layout: DayZLayout,
    addon_builder_dir: tuple[str, ...] = DEFAULT_ADDON_BUILDER_DIR,
) -> tuple[Path, ...]:
    files = [
        layout.tools.joinpath(*parts)
        for parts in tools_relative_files(addon_builder_dir)
    ]
    files.extend(layout.steam / name for name in STEAM_RELATIVE_FILES)
    files.append(layout.dayz / DIAG_NAME)
    return tuple(files)


def addon_builder_exe(
    environ: Mapping[str, str] | None = None,
    addon_builder_dir: tuple[str, ...] = DEFAULT_ADDON_BUILDER_DIR,
) -> str:
    # The directory is an explicit argument, never read from
    # DAYZ_ADDON_BUILDER_DIR here: at runtime it comes from the sealed bundle.
    return str(
        selected_layout(environ).tools.joinpath(
            *addon_builder_relative(addon_builder_dir)
        )
    )


def addon_helper_exes(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    tools = selected_layout(environ).tools
    return tuple(str(tools.joinpath(*parts)) for parts in ADDON_HELPER_RELATIVE)


def dayz_diag_exe(environ: Mapping[str, str] | None = None) -> str:
    return str(selected_layout(environ).dayz / DIAG_NAME)
