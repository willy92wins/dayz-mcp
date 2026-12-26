"""Read a game reply whose JSON may carry a number JSON has no form for.

The addon writes its reply with the engine's JsonSerializer, which prints a
NaN or an infinite float as text json.loads refuses: ``nan``, ``inf``,
``nan(ind)`` or the old Microsoft runtime forms such as ``1.#IND``. This
reader turns each such token outside strings, where a value can start, into
``null`` and names the paths of the values lost; a reply that still does not
read names the position where it broke and the command id when it is readable.
Only POST /result reads with it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

# Paths of lost values a stored reply keeps (SPEC fb-20261226-035635-6ff6).
NON_FINITE_FIELDS_MAX = 20
# Printable characters of an unreadable reply that travel around its position.
EXCERPT_CHARS = 80

# A non-finite number where a value can start, outside a string: an optional
# sign and the engine's words, or the Microsoft runtime's 1.# form with the
# digits it appends (1.#IND00).
_NON_FINITE_TOKEN = re.compile(
    r"[+-]?(?:nan\((?:ind|snan)\)|nan|infinity|inf|1\.#(?:qnan|snan|ind|inf)[0-9]*)",
    re.IGNORECASE | re.ASCII,
)
# Where a value token can end: whitespace or the JSON delimiter after a value.
_AFTER_VALUE = frozenset(" \t\r\n,]}")
# The last significant character before a position where a value can start.
_BEFORE_VALUE = frozenset(":[,")
_WHITESPACE = frozenset(" \t\r\n")
# The first field of a reply is "id" (MCPResult, MCPMessages.c:1813).
_FIRST_ID = re.compile(r'\s*\{\s*"id"\s*:\s*([1-9][0-9]*)\s*[,}]')
_MARKER = "\x00n\x00"


class _Lost:
    """Stands for a number json.loads accepted as NaN or Infinity."""

    __slots__ = ()


@dataclass(frozen=True)
class ReplyRead:
    """What reading one game reply gave.

    body is the parsed value when the text read as JSON (read is True) and
    None otherwise. non_finite_values counts the numbers turned into null and
    non_finite_fields names them in document order, NON_FINITE_FIELDS_MAX
    paths at most. When read is False, position and excerpt describe the break
    and command_id is the first "id" field, when that is readable.
    """

    body: Any = None
    read: bool = False
    non_finite_fields: tuple[str, ...] = ()
    non_finite_values: int = 0
    position: int = 0
    excerpt: str = ""
    command_id: int | None = None

    def detail(self) -> str:
        """The position and its excerpt, as a failed reply carries them."""
        return f"position {self.position}: {self.excerpt}"


def read_reply(text: str) -> ReplyRead:
    """Read one game reply: its JSON value, or why it is not one."""
    original = text or "{}"
    constants: list[str] = []

    def placeholder(name: str) -> _Lost:
        constants.append(name)
        return _Lost()

    def is_lost(value: object) -> bool:
        return type(value) is _Lost

    try:
        body = json.loads(original, parse_constant=placeholder)
    except (ValueError, RecursionError) as error:
        marker = _marker_for(original)
        literal = json.dumps(marker)
        repaired, replaced = _replace_tokens(original, literal)
        if not replaced:
            return _unreadable(original, _position(error, len(original)), 0)
        seen = len(constants)
        try:
            body = json.loads(repaired, parse_constant=placeholder)
        except (ValueError, RecursionError) as again:
            position = _position(again, len(repaired))
            return _unreadable(
                original,
                _original_position(replaced, len(literal), position),
                len(replaced),
            )

        def is_marked(value: object) -> bool:
            return type(value) is _Lost or (type(value) is str and value == marker)

        paths = _clear_placeholders(body, is_marked)
        return ReplyRead(
            body=body,
            read=True,
            non_finite_fields=tuple(paths),
            non_finite_values=len(replaced) + len(constants) - seen,
        )

    if type(body) is _Lost:
        body = None
    paths = _clear_placeholders(body, is_lost)
    return ReplyRead(
        body=body,
        read=True,
        non_finite_fields=tuple(paths),
        non_finite_values=len(constants),
    )


def _unreadable(text: str, position: int, lost: int) -> ReplyRead:
    position = max(0, min(position, len(text)))
    return ReplyRead(
        read=False,
        non_finite_values=lost,
        position=position,
        excerpt=_excerpt(text, position),
        command_id=_first_command_id(text),
    )


def _position(error: BaseException, length: int) -> int:
    """Where json.loads stopped; a RecursionError carries no position."""
    position = getattr(error, "pos", None)
    if type(position) is int and 0 <= position <= length:
        return position
    return 0


def _excerpt(text: str, position: int) -> str:
    """At most EXCERPT_CHARS printable characters around position."""
    start = position - EXCERPT_CHARS // 2
    start = max(0, min(start, len(text) - EXCERPT_CHARS))
    window = text[start : start + EXCERPT_CHARS]
    return "".join(char if char.isprintable() else "." for char in window)


def _first_command_id(text: str) -> int | None:
    """The command id when the object's first field is a positive "id"."""
    match = _FIRST_ID.match(text)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _marker_for(text: str) -> str:
    """A string neither spelled raw nor escaped in text, for replaced values."""
    marker = _MARKER
    while marker in text or json.dumps(marker) in text:
        marker += "\x00"
    return marker


def _string_end(text: str, start: int) -> int:
    """Index just past the JSON string opening at start; len(text) if unterminated."""
    index = start + 1
    while True:
        quote = text.find('"', index)
        if quote < 0:
            return len(text)
        backslashes = 0
        probe = quote - 1
        while probe > start and text[probe] == "\\":
            backslashes += 1
            probe -= 1
        if backslashes % 2 == 0:
            return quote + 1
        index = quote + 1


def _replace_tokens(text: str, literal: str) -> tuple[str, list[tuple[int, int]]]:
    """Every non-finite token where a value can start becomes ``literal``.

    Strings are skipped whole, so a word inside one never changes. Returns the
    new text and the (start, end) of each token replaced. One pass, no
    backtracking: each character is visited once.
    """
    pieces: list[str] = []
    replaced: list[tuple[int, int]] = []
    length = len(text)
    index = 0
    copied = 0
    previous = ""
    while index < length:
        char = text[index]
        if char == '"':
            index = _string_end(text, index)
            previous = '"'
            continue
        if previous in _BEFORE_VALUE and char not in _WHITESPACE:
            match = _NON_FINITE_TOKEN.match(text, index)
            if match is not None:
                end = match.end()
                if end == length or text[end] in _AFTER_VALUE:
                    pieces.append(text[copied:index])
                    pieces.append(literal)
                    replaced.append((index, end))
                    copied = end
                    index = end
                    previous = '"'
                    continue
        if char not in _WHITESPACE:
            previous = char
        index += 1
    if not replaced:
        return text, []
    pieces.append(text[copied:])
    return "".join(pieces), replaced


def _original_position(
    replaced: list[tuple[int, int]], literal_len: int, position: int
) -> int:
    """Map an offset of the repaired text back to the text the game sent."""
    shift = 0
    for start, end in replaced:
        repaired_start = start + shift
        if position < repaired_start:
            return position - shift
        if position < repaired_start + literal_len:
            return start
        shift = repaired_start + literal_len - end
    return position - shift


def _clear_placeholders(root: Any, is_placeholder) -> list[str]:
    """Turn every placeholder value into None in place; returns its path, in order."""
    paths: list[str] = []
    if type(root) not in (dict, list):
        return paths

    def children(node: Any, path: str):
        if type(node) is dict:
            for key, value in node.items():
                yield (f"{path}.{key}" if path else str(key)), key, value
        else:
            for index, value in enumerate(node):
                yield f"{path}[{index}]", index, value

    frames: list[tuple[Any, Any]] = [(root, children(root, ""))]
    while frames:
        node, pending = frames[-1]
        try:
            child_path, key, value = next(pending)
        except StopIteration:
            frames.pop()
            continue
        if is_placeholder(value):
            node[key] = None
            if len(paths) < NON_FINITE_FIELDS_MAX:
                paths.append(child_path)
        elif type(value) in (dict, list):
            frames.append((value, children(value, child_path)))
    return paths
