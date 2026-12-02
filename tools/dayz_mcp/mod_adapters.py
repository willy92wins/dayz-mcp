"""Mod adapters: closed JSON descriptions of a mod's family and profile files.

An adapter names the vehicle types a mod publishes, the family those types
belong to, and the profile-relative globs a host tool may read or write.
Packaged adapters live in ``dayz_mcp/adapters``. ``load_adapters`` validates
every file; one bad document fails the whole load. Callers receive copies.
"""
from __future__ import annotations

import copy
import functools
import json
import math
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any


class AdapterError(ValueError):
    """A packaged or caller-supplied adapter document is not usable."""


_ADAPTER_DIR = Path(__file__).resolve().parent / "adapters"
_TOP_KEYS = ("classes", "types", "family", "fields", "controls", "profile_paths", "log_tags")
_FAMILIES = frozenset({"aircraft", "ground", "water"})
_FIELD_TYPES = frozenset({"float", "int", "bool", "string"})
_PATH_KINDS = ("read", "write", "deny")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _bad(source: str, offending: object) -> None:
    raise AdapterError(f"bad_adapter: {source}: {offending}")


def _string_list(value: object, source: str, key: str) -> list[str]:
    if not isinstance(value, list) or any(type(item) is not str or item == "" for item in value):
        _bad(source, key)
    return list(value)


def _identifier_list(value: object, source: str, key: str) -> list[str]:
    items = _string_list(value, source, key)
    for item in items:
        _identifier(item, source, item)
    return items


def _identifier(value: object, source: str, label: object) -> str:
    if type(value) is not str or _IDENT.fullmatch(value) is None:
        _bad(source, label)
    return value


def _glob(value: object, source: str) -> str:
    if type(value) is not str or value == "":
        _bad(source, value)
    if value.startswith("/") or value.startswith("\\") or ":" in value:
        _bad(source, value)
    segments = value.replace("\\", "/").split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        _bad(source, value)
    for segment in segments:
        if segment != segment.strip() or segment.endswith(".") or any(ord(char) < 32 or ord(char) == 127 for char in segment):
            _bad(source, value)
    return value


def _field(name: str, body: object, source: str) -> dict[str, Any]:
    if type(name) is not str or not isinstance(body, dict):
        _bad(source, name)
    _identifier(name, source, name)
    unknown = set(body) - {"var", "getter", "type", "enum"}
    if unknown:
        _bad(source, sorted(unknown)[0])
    has_var = "var" in body
    has_getter = "getter" in body
    if has_var == has_getter:
        _bad(source, name)
    accessor = "var" if has_var else "getter"
    _identifier(body[accessor], source, body[accessor])
    field_type = body.get("type")
    if type(field_type) is not str or field_type not in _FIELD_TYPES:
        _bad(source, field_type)
    parsed: dict[str, Any] = {accessor: body[accessor], "type": body["type"]}
    if "enum" in body:
        enum = body["enum"]
        if not isinstance(enum, dict):
            _bad(source, name)
        cleaned: dict[str, int] = {}
        for label, number in enum.items():
            if type(label) is not str or type(number) is not int:
                _bad(source, label if type(label) is str and label else name)
            _identifier(label, source, label)
            cleaned[label] = number
        parsed["enum"] = cleaned
    return parsed


def _control(name: str, body: object, source: str) -> dict[str, Any]:
    if type(name) is not str or not isinstance(body, dict):
        _bad(source, name)
    _identifier(name, source, name)
    if set(body) != {"setter", "min", "max", "side"}:
        _bad(source, name)
    _identifier(body["setter"], source, body["setter"] if type(body["setter"]) is str else name)
    if type(body["min"]) not in (int, float) or type(body["max"]) not in (int, float):
        _bad(source, name)
    if isinstance(body["min"], bool) or isinstance(body["max"], bool):
        _bad(source, name)
    if not math.isfinite(body["min"]) or not math.isfinite(body["max"]) or body["min"] > body["max"]:
        _bad(source, name)
    if type(body["side"]) is not str or body["side"] not in {"server", "owner"}:
        _bad(source, name)
    return {"setter": body["setter"], "min": body["min"], "max": body["max"], "side": body["side"]}


def parse_adapter(data: object, *, source: str) -> dict[str, Any]:
    """Return a validated copy of one adapter document.

    ``source`` is the file or fixture name carried in ``AdapterError``.
    """
    if not isinstance(data, dict):
        _bad(source, type(data).__name__)
    if set(data) != set(_TOP_KEYS):
        missing = [key for key in _TOP_KEYS if key not in data]
        unknown = sorted(set(data) - set(_TOP_KEYS))
        _bad(source, missing[0] if missing else unknown[0])
    family = data["family"]
    if type(family) is not str or family not in _FAMILIES:
        _bad(source, family)
    fields_in = data["fields"]
    controls_in = data["controls"]
    paths_in = data["profile_paths"]
    if not isinstance(fields_in, dict) or not isinstance(controls_in, dict) or not isinstance(paths_in, dict):
        _bad(source, "fields" if not isinstance(fields_in, dict) else "controls" if not isinstance(controls_in, dict) else "profile_paths")
    if set(paths_in) != set(_PATH_KINDS):
        missing = [key for key in _PATH_KINDS if key not in paths_in]
        unknown = sorted(set(paths_in) - set(_PATH_KINDS))
        _bad(source, missing[0] if missing else unknown[0])
    paths = {kind: [_glob(item, source) for item in _string_list(paths_in[kind], source, kind)] for kind in _PATH_KINDS}
    write_folded = {item.replace("\\", "/").lower() for item in paths["write"]}
    for denied in paths["deny"]:
        if denied.replace("\\", "/").lower() in write_folded:
            _bad(source, denied)
    parsed = {
        "classes": _identifier_list(data["classes"], source, "classes"),
        "types": _identifier_list(data["types"], source, "types"),
        "family": family,
        "fields": {name: _field(name, body, source) for name, body in fields_in.items()},
        "controls": {name: _control(name, body, source) for name, body in controls_in.items()},
        "profile_paths": paths,
        "log_tags": _string_list(data["log_tags"], source, "log_tags"),
    }
    if parsed != data:
        # Validation must not rewrite a document the caller handed in.
        _bad(source, "document")
    return copy.deepcopy(parsed)


def _load_directory(directory: Path) -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise AdapterError(f"bad_adapter: {path.name}: {error}") from error
        try:
            loaded[path.stem] = parse_adapter(document, source=path.name)
        except AdapterError as error:
            if path.name not in str(error) and path.stem not in str(error):
                raise AdapterError(f"bad_adapter: {path.name}: {error}") from error
            raise
    return loaded


@functools.lru_cache(maxsize=1)
def _packaged_adapters() -> str:
    return json.dumps(_load_directory(_ADAPTER_DIR))


def load_adapters(directory: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Load every ``*.json`` adapter. The default is the packaged folder.

    The packaged result is cached. Each call returns a fresh copy.
    """
    if directory is None:
        return json.loads(_packaged_adapters())
    return _load_directory(Path(directory))


def adapter_for_type(vehicle_type: object) -> dict[str, Any] | None:
    """The adapter whose ``types`` contain ``vehicle_type`` exactly, or None.

    Always reads through ``load_adapters`` so a test patch of that function
    is the document source.
    """
    if type(vehicle_type) is not str:
        return None
    for document in load_adapters().values():
        if not isinstance(document, dict):
            continue
        types = document.get("types")
        if isinstance(types, list) and vehicle_type in types:
            return document
    return None


def bridge_mod_args(vehicle_type: object) -> dict[str, Any] | None:
    """``mod_classes`` and ``mod_fields`` for an adapter type, or None.

    Field specs follow the adapter's order. Each spec is ``name``, ``type``
    and exactly one of ``var`` or ``getter``, and those names come only from
    the adapter.
    """
    adapter = adapter_for_type(vehicle_type)
    if adapter is None:
        return None
    classes = adapter.get("classes")
    fields = adapter.get("fields")
    if not isinstance(classes, list) or not isinstance(fields, dict):
        return None
    mod_fields: list[dict[str, str]] = []
    for name, body in fields.items():
        if not isinstance(body, dict):
            return None
        spec: dict[str, str] = {"name": name, "type": body["type"]}
        if "var" in body:
            spec["var"] = body["var"]
        else:
            spec["getter"] = body["getter"]
        mod_fields.append(spec)
    return {"mod_classes": list(classes), "mod_fields": mod_fields}


def family_for_type(vehicle_type: object, adapters: dict[str, Any] | None = None) -> str | None:
    """Family of an adapter whose ``types`` contain ``vehicle_type`` exactly."""
    if type(vehicle_type) is not str:
        return None
    documents = load_adapters() if adapters is None else adapters
    for document in documents.values():
        if not isinstance(document, dict):
            continue
        types = document.get("types")
        if isinstance(types, list) and vehicle_type in types:
            family = document.get("family")
            if type(family) is str:
                return family
    return None


def _folded_segments(value: str) -> tuple[str, ...] | None:
    if type(value) is not str or value == "":
        return None
    return tuple(segment.lower() for segment in value.replace("\\", "/").split("/"))


def _glob_matches(relative: str, pattern: str) -> bool:
    path_segments = _folded_segments(relative)
    glob_segments = _folded_segments(pattern)
    if path_segments is None or glob_segments is None or len(path_segments) != len(glob_segments):
        return False
    return all(fnmatchcase(segment, pattern_segment) for segment, pattern_segment in zip(path_segments, glob_segments))


def profile_path_allowed(relative: str, access: str, adapters: dict[str, Any] | None = None) -> bool:
    """Whether ``relative`` matches ``access`` (``read`` or ``write``).

    ``*`` stays inside one path segment. Matching ignores case. A deny glob
    of any adapter wins over every allow.
    """
    if access not in {"read", "write"} or type(relative) is not str:
        return False
    documents = load_adapters() if adapters is None else adapters
    denied = False
    allowed = False
    for document in documents.values():
        if not isinstance(document, dict):
            continue
        paths = document.get("profile_paths")
        if not isinstance(paths, dict):
            continue
        deny = paths.get("deny")
        if isinstance(deny, list) and any(type(item) is str and _glob_matches(relative, item) for item in deny):
            denied = True
        globs = paths.get(access)
        if isinstance(globs, list) and any(type(item) is str and _glob_matches(relative, item) for item in globs):
            allowed = True
    return allowed and not denied
