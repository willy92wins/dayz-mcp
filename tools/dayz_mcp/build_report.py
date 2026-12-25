"""One block on stderr that carries a failed build's errors, not its log.

AddonBuilder writes a long log and exits with code 0 even when it fails; the
relay knows the build failed because the ``.pbo`` did not change, and the
worker's terminal then says ``build_failed``.  The packer's text cannot travel
on stderr as it is, because any stderr byte makes the worker's terminal
invalid, so this module turns the log into one block: a fixed mark, canonical
JSON and an end of line, at most ``MAX_BLOCK_BYTES`` bytes, which always fits
in the 4,096 the tool keeps.  ``decode`` is its other half: it takes the block
out of stderr and leaves every other byte for the terminal rule.

The block carries the errors only: the ``[ERROR]`` lines of AddonBuilder, or
the last non-empty lines of dayzmake.  When the packer names no error at all
(``packer_failed``), AddonBuilder's last three log lines travel instead, and
the remedy says the packer named no error: that its log is empty when it is,
or, when the last line is the packer's ``Build Successful``, that it said it
had finished but the ``.pbo`` did not change.  ``cause`` names what the log
itself shows, and ``remediation`` is the sentence the tool publishes for it.
One cause has no log: ``source_folder_name`` is decided by the relay before
the packer starts, and its ``errors`` are the source folder and the mod's name.
When the call's source is a folder inside the project's own, not the project's,
the cause is ``source_subfolder_name``: the subfolder is renamed and the call
passes its new path as ``source``, with no setup run.  A build whose packer
never started, or whose .pbo could not be looked at, is ``packer_not_run``:
its ``errors`` carry the reason and it has no log either.
"""

from __future__ import annotations

import json
import locale
import math
import ntpath
import re
import unicodedata
from dataclasses import dataclass

# A fixed mark no packer line can start with; the tool looks for it first.
MARK = b"DAYZ_MCP_BUILD_REPORT_V1 "
MAX_BLOCK_BYTES = 3000
MAX_ERRORS = 12
MAX_TAIL_LINES = 3
MAX_LINE_CHARS = 300
MAX_DEADLINE_S = 1e9

CAUSE_SOURCE_ERROR = "source_error"
CAUSE_SOURCE_FOLDER_NAME = "source_folder_name"
CAUSE_SOURCE_SUBFOLDER_NAME = "source_subfolder_name"
CAUSE_PBO_COPY_CODEPAGE = "pbo_copy_codepage"
CAUSE_PBO_COPY_LOCKED = "pbo_copy_locked"
CAUSE_ADDON_BUILDER_MISSING = "addon_builder_missing"
CAUSE_DAYZMAKE_REFUSED = "dayzmake_refused"
CAUSE_BUILD_TIMEOUT = "build_timeout"
CAUSE_PACKER_FAILED = "packer_failed"
CAUSE_PACKER_NOT_RUN = "packer_not_run"
CAUSES = frozenset(
    {
        CAUSE_SOURCE_ERROR,
        CAUSE_SOURCE_FOLDER_NAME,
        CAUSE_SOURCE_SUBFOLDER_NAME,
        CAUSE_PBO_COPY_CODEPAGE,
        CAUSE_PBO_COPY_LOCKED,
        CAUSE_ADDON_BUILDER_MISSING,
        CAUSE_DAYZMAKE_REFUSED,
        CAUSE_BUILD_TIMEOUT,
        CAUSE_PACKER_FAILED,
        CAUSE_PACKER_NOT_RUN,
    }
)

PACKER_FAILED_REMEDIATION = (
    "AddonBuilder (dayzmake) could not pack this mod and named no error: "
    "the last lines of its log are in build_errors"
)
PACKER_FAILED_EMPTY_REMEDIATION = (
    "AddonBuilder (dayzmake) could not pack this mod and named no error: its log is empty"
)
PACKER_FAILED_BUILD_SUCCESSFUL_REMEDIATION = (
    "AddonBuilder said it had finished, but the .pbo did not change: the last "
    "lines of its log are in build_errors. Repeat the call with clean=true"
)
PACKER_NOT_RUN_REMEDIATION = (
    "the packer did not run: the reason is in build_errors. Correct it and "
    "repeat the call"
)
REDACTED = "[REDACTED]"
_BLOCK_KEYS = frozenset({"cause", "deadline_s", "errors", "pbo"})

_ERROR_LINE = re.compile(r"^(?:\[[^\]\r\n]*\]\s*)?\[ERROR\]\s*:\s?(.*)$")
_LOG4NET_FORMAT = re.compile(r"<format>(.*?)</format>", re.S)
_MARK_PREFIX = re.compile(r"^\s*!>\s?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
# A Windows path can carry a lone surrogate; UTF-8 cannot write it.
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_BUILD_FAILED = re.compile(r"\[ERROR\]\s*:\s*(?:!>\s*)?Build failed\s*$")
_PBO_DEST = re.compile(r"\[dest\]=(.+)$")
_FILE_LINE = re.compile(r"(?P<path>[^\r\n]+?)\s*,?\s+line\s+(?P<line>\d+)\b", re.I)
_PATH_TOKEN = re.compile(r"[^\s\"'<>|,]+?\.[A-Za-z0-9]{1,8}\b")
_LINE_NUMBER = re.compile(r"\bline\s+(?P<line>\d+)\b", re.I)
_LEADING_PATH_WORDS = re.compile(r"^(?:file|in|at)\s+", re.I)
_PATH_SEPARATOR = re.compile(r"[/\\]")
_NAMED_EXTENSION = re.compile(r"\.(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,8}$")


@dataclass(frozen=True, slots=True)
class BuildReport:
    cause: str
    errors: tuple[str, ...] = ()
    pbo: str | None = None
    deadline_s: float | None = None
    # dayzmake prints what went wrong last: when the block must lose lines,
    # its oldest ones go first.
    trim_oldest_first: bool = False


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


# ---------------------------------------------------------------- decoding text


def decode_text(raw: bytes) -> str:
    """UTF-8, else the code page of this PC; never a raised UnicodeError."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        code_page = locale.getpreferredencoding(False) or "utf-8"
        try:
            text = raw.decode(code_page, "replace")
        except LookupError:
            text = raw.decode("utf-8", "replace")
    return text[1:] if text.startswith("\ufeff") else text


def _lines(text: str) -> list[str]:
    return [line.rstrip("\r") for line in text.split("\n")]


def _clean(text: str) -> str:
    return _SURROGATE.sub("\ufffd", _CONTROL.sub(" ", text)).strip()


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            text = text.replace(secret, REDACTED)
    return text


def _secret_list(secrets: object) -> tuple[str, ...]:
    if not isinstance(secrets, (tuple, list)):
        return ()
    return tuple(item for item in secrets if isinstance(item, str) and item)


def _low_priority(message: str) -> bool:
    return (
        message.startswith("CfgConvert returned error")
        or message.startswith("Process ended with non-zero code")
        or message == "Build failed"
    )


def _looks_like_file(path: str) -> bool:
    return re.search(r"\.[A-Za-z0-9]{1,8}$", path) is not None


_WRAPPER_PREFIX = re.compile(r"^.*(?:<format>|!>\s*)")
_INLINE_FILE = re.compile(r"^.*\bfile\s+", re.I)
_WHITESPACE_RUN = re.compile(r"\s+")


def _is_file_token(token: str) -> bool:
    """A path in a folder with a named extension; "version 1.30" is neither."""
    return bool(_PATH_SEPARATOR.search(token)) and _NAMED_EXTENSION.search(token) is not None


def file_line(text: str) -> tuple[str, int] | None:
    """The file and line number a packer line names, if it names one."""
    if "line" not in text.lower():
        return None
    # A run of spaces makes _FILE_LINE backtrack for seconds; one space says
    # the same for every line it recognized.
    text = _WHITESPACE_RUN.sub(" ", text)
    for match in _FILE_LINE.finditer(text):
        path = match.group("path").strip()
        path = _WRAPPER_PREFIX.sub("", path)
        path = _INLINE_FILE.sub("", path)
        path = _LEADING_PATH_WORDS.sub("", path).strip(" ,:'\"")
        if _looks_like_file(path):
            return path, int(match.group("line"))
    number = _LINE_NUMBER.search(text)
    if number is not None:
        for match in _PATH_TOKEN.finditer(text):
            if _is_file_token(match.group(0)):
                return match.group(0), int(number.group("line"))
    return None


def _drive_start(text: str, end: int, floor: int) -> int | None:
    """Where the drive-lettered path that ends at ``end`` begins, if it does."""
    for index in range(end - 2, floor - 1, -1):
        letter = text[index]
        # A path never crosses a line break or a quote: nothing before it can
        # be its start, and the walk back stops there instead of the floor.
        if letter in "\r\n\"'":
            return None
        if (
            ("A" <= letter <= "Z" or "a" <= letter <= "z")
            and text[index + 1] == ":"
            and index + 2 < end
            and text[index + 2] in "\\/"
            and (
                index == floor
                or not (text[index - 1].isalnum() or text[index - 1] == "_")
            )
        ):
            return index
    return None


def _rewrite_staged(text: str, staged: str | None, source: str | None) -> str:
    """Name the project's folder where the log names the build's stage copy.

    The stage is a fresh folder in the launcher's TEMP, so the log can carry
    its long or short form and another case: only its last two names are
    known to be there, and the path is replaced from its drive letter.
    """
    if not staged or not source:
        return text
    if ntpath.normcase(ntpath.normpath(staged)) == ntpath.normcase(
        ntpath.normpath(source)
    ):
        return text
    parts = [part for part in re.split(r"[\\/]+", staged) if part]
    if len(parts) < 2:
        return text
    tail = re.compile(
        re.escape(parts[-2]) + r"[\\/]" + re.escape(parts[-1]) + r"(?=$|[\\/\s,;'\"\)\]])",
        re.I,
    )
    pieces: list[str] = []
    copied = 0
    for match in tail.finditer(text):
        start = _drive_start(text, match.start(), copied)
        if start is None:
            continue
        pieces.append(text[copied:start])
        pieces.append(source)
        copied = match.end()
    if not pieces:
        return text
    pieces.append(text[copied:])
    return "".join(pieces)


def _named_first(lines: list[str]) -> list[str]:
    """Lines that name a file and a line number go first: they are the evidence
    of a source error, and the ones a block that must shrink cannot lose."""
    named = [line for line in lines if file_line(line) is not None]
    return named + [line for line in lines if file_line(line) is None]


# ---------------------------------------------------------------- the errors


def _addonbuilder_errors(text: str, secrets: tuple[str, ...]) -> list[str]:
    better: list[str] = []
    fallback: list[str] = []
    seen: set[str] = set()
    for raw_line in _lines(text):
        match = _ERROR_LINE.match(raw_line)
        if match is None:
            continue
        message = match.group(1)
        if "<log4net.Error>" in message:
            # The rest of that line is the fault of AddonBuilder's logger, in
            # the language of Windows; only its format carries the error.
            formatted = _LOG4NET_FORMAT.search(message)
            if formatted is None:
                continue
            message = formatted.group(1)
        message = _MARK_PREFIX.sub("", message)
        message = _clean(_redact(message, secrets))[:MAX_LINE_CHARS].strip()
        if not message or message in seen:
            continue
        seen.add(message)
        (fallback if _low_priority(message) else better).append(message)
    chosen = better if better else fallback
    return _named_first(chosen)[:MAX_ERRORS]


def _text_tail(text: str, secrets: tuple[str, ...], maximum: int) -> list[str]:
    lines: list[str] = []
    for raw_line in _lines(text):
        line = _clean(_redact(raw_line, secrets))[:MAX_LINE_CHARS].strip()
        if line:
            lines.append(line)
    return lines[-maximum:]


def _dayzmake_errors(text: str, secrets: tuple[str, ...]) -> list[str]:
    return _text_tail(text, secrets, MAX_ERRORS)


def _pbo_copy_line(text: str) -> str | None:
    """The ``Copying PBO.`` line that a ``Build failed`` right follows."""
    lines = _lines(text)
    for index, line in enumerate(lines):
        if _BUILD_FAILED.search(line) is None:
            continue
        previous = index - 1
        while previous >= 0 and not lines[previous].strip():
            previous -= 1
        if previous < 0 or "Copying PBO." not in lines[previous]:
            continue
        if _PBO_DEST.search(lines[previous]) is not None:
            return lines[previous]
    return None


def _classified(
    errors: list[str], copied_line: str | None, pbo: str | None
) -> tuple[str, str | None]:
    for line in errors:
        if file_line(line) is not None:
            return CAUSE_SOURCE_ERROR, None
    if copied_line is not None:
        dest = _PBO_DEST.search(copied_line)
        named = dest.group(1).strip() if dest is not None else copied_line.strip()
        # A '?' in either path of the copy is where our own path has another
        # character; the working copy under the temp root counts too.
        if "?" in copied_line and (pbo is None or "?" not in pbo):
            return CAUSE_PBO_COPY_CODEPAGE, (pbo or named)
        return CAUSE_PBO_COPY_LOCKED, (pbo or named)
    return CAUSE_PACKER_FAILED, None


def _pbo_field(pbo: str | None, secrets: tuple[str, ...]) -> str | None:
    if not pbo:
        return None
    value = _clean(_redact(pbo, secrets))[:MAX_LINE_CHARS].strip()
    return value or None


def _named_pbo_cause(
    cause: str, named: str | None, secrets: tuple[str, ...]
) -> tuple[str, str | None]:
    """The pbo copy causes need a file to name; with none left, nothing was seen."""
    pbo = _pbo_field(named, secrets)
    if pbo is None and cause in (CAUSE_PBO_COPY_CODEPAGE, CAUSE_PBO_COPY_LOCKED):
        return CAUSE_PACKER_FAILED, None
    return cause, pbo


def _encoded_deadline(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 < number <= MAX_DEADLINE_S:
        return None
    return number


# ---------------------------------------------------------------- reports


def packer_not_run_report(text: str, *, secrets: object = ()) -> BuildReport:
    """The packer never started: its reason is the one line kept in errors."""
    hidden = _secret_list(secrets)
    line = _clean(_redact(text, hidden))[:MAX_LINE_CHARS].strip()
    return BuildReport(cause=CAUSE_PACKER_NOT_RUN, errors=(line,) if line else ())


def packer_failed_report(text: str, *, secrets: object = ()) -> BuildReport:
    """``packer_failed`` with the one line that says what happened."""
    hidden = _secret_list(secrets)
    line = _clean(_redact(text, hidden))[:MAX_LINE_CHARS].strip()
    return BuildReport(cause=CAUSE_PACKER_FAILED, errors=(line,) if line else ())


def pbo_copy_locked_report(
    pbo: str, detail: str, *, secrets: object = ()
) -> BuildReport:
    """The packed file in place cannot even be opened: another program holds it."""
    hidden = _secret_list(secrets)
    line = _clean(_redact(detail, hidden))[:MAX_LINE_CHARS].strip()
    return BuildReport(
        cause=CAUSE_PBO_COPY_LOCKED,
        errors=(line,) if line else (),
        pbo=_pbo_field(pbo, hidden),
    )


def source_folder_name_report(
    folder: str, mod: str, *, subfolder: bool = False, secrets: object = ()
) -> BuildReport:
    """AddonBuilder would name the .pbo after the source folder, not the mod.

    ``subfolder`` is the call whose ``source`` is a folder inside the project's
    own: renaming it and passing the new ``source`` is all it takes.
    """
    hidden = _secret_list(secrets)
    names = [
        _clean(_redact(value, hidden))[:MAX_LINE_CHARS].strip() for value in (folder, mod)
    ]
    if not all(names):
        return BuildReport(cause=CAUSE_PACKER_FAILED)
    cause = CAUSE_SOURCE_SUBFOLDER_NAME if subfolder else CAUSE_SOURCE_FOLDER_NAME
    return BuildReport(cause=cause, errors=tuple(names))


def addon_builder_report(
    raw: bytes,
    *,
    pbo: str | None = None,
    secrets: object = (),
    staged_source: str | None = None,
    source: str | None = None,
) -> BuildReport:
    """The report of one AddonBuilder log (Windows relay)."""
    hidden = _secret_list(secrets)
    text = _rewrite_staged(decode_text(raw), staged_source, source)
    errors = _addonbuilder_errors(text, hidden)
    cause, named = _classified(errors, _pbo_copy_line(text), pbo)
    cause, pbo_field = _named_pbo_cause(cause, named, hidden)
    if cause == CAUSE_PACKER_FAILED and not errors:
        # Also when the log ends in Build Successful: the .pbo did not change,
        # so its last lines are the evidence and the remedy says so.
        errors = _text_tail(text, hidden, MAX_TAIL_LINES)
    return BuildReport(
        cause=cause,
        errors=tuple(errors),
        pbo=pbo_field,
        trim_oldest_first=True,
    )


def dayzmake_report(
    raw: bytes, *, pbo: str | None = None, secrets: object = ()
) -> BuildReport:
    """The report of one dayzmake log (Linux relay)."""
    hidden = _secret_list(secrets)
    text = decode_text(raw)
    errors = _dayzmake_errors(text, hidden)
    cause, named = _classified(errors, _pbo_copy_line(text), pbo)
    cause, pbo_field = _named_pbo_cause(cause, named, hidden)
    return BuildReport(
        cause=cause,
        errors=tuple(errors),
        pbo=pbo_field,
        trim_oldest_first=True,
    )


def refused_report(text: str, *, secrets: object = ()) -> BuildReport:
    """A dayzmake refusal whose own text already says what to do."""
    hidden = _secret_list(secrets)
    errors: list[str] = []
    for raw_line in _lines(text):
        line = _clean(_redact(raw_line, hidden))[:MAX_LINE_CHARS].strip()
        if line and line not in errors:
            errors.append(line)
    if not errors:
        # decode refuses a refusal with no text; with none, the generic answer
        # is the same sentence remediation() already gives it.
        return BuildReport(cause=CAUSE_PACKER_FAILED)
    return BuildReport(cause=CAUSE_DAYZMAKE_REFUSED, errors=tuple(errors[:MAX_ERRORS]))


def missing_report(text: str) -> BuildReport:
    """No AddonBuilder at all: the relay's own message, kept as it was."""
    line = _clean(text)[:MAX_LINE_CHARS].strip()
    if not line:
        return BuildReport(cause=CAUSE_PACKER_FAILED)
    return BuildReport(cause=CAUSE_ADDON_BUILDER_MISSING, errors=(line,))


def timeout_report(deadline_s: float) -> BuildReport:
    """The build reached its deadline and was stopped without any text."""
    deadline = _encoded_deadline(deadline_s)
    if deadline is None:
        # decode accepts a timeout only with the seconds that name it.
        return BuildReport(cause=CAUSE_PACKER_FAILED)
    return BuildReport(cause=CAUSE_BUILD_TIMEOUT, deadline_s=deadline)


# ---------------------------------------------------------------- the answer


def remediation(report: BuildReport) -> str:
    """The sentence the tool publishes as ``remediation`` for this cause."""
    if report.cause == CAUSE_SOURCE_ERROR:
        for line in report.errors:
            found = file_line(line)
            if found is not None:
                path, number = found
                return (
                    f'the build stopped on an error in "{path}" at line {number}: '
                    "correct that file and repeat the call"
                )
    elif (
        report.cause in (CAUSE_SOURCE_FOLDER_NAME, CAUSE_SOURCE_SUBFOLDER_NAME)
        and len(report.errors) >= 2
    ):
        folder, mod = report.errors[0], report.errors[1]
        parent = ntpath.dirname(folder.rstrip("\\/"))
        new_folder = ntpath.join(parent, mod) if parent else mod
        lead = (
            f'AddonBuilder gives the .pbo the name of the source folder, and "{folder}" '
            f'is not the name of the mod "{mod}". '
        )
        if report.cause == CAUSE_SOURCE_SUBFOLDER_NAME:
            return (
                lead
                + f'Rename the subfolder to "{mod}" and repeat the call with '
                f'source "{new_folder}"'
            )
        return (
            lead
            + f'Rename the folder to "{mod}", run dayz-mcp setup --json '
            f'--project-mod {mod} --project-source "{new_folder}" and repeat the call'
        )
    elif report.cause == CAUSE_PBO_COPY_CODEPAGE:
        return (
            f'AddonBuilder could not write "{report.pbo}" in its place: it cannot use '
            "a folder whose name has letters outside the code page of this Windows. "
            'Set "Language for non-Unicode programs" to a language with those letters, '
            "restart Windows and repeat the call"
        )
    elif report.cause == CAUSE_PBO_COPY_LOCKED:
        return (
            f'the packed file "{report.pbo}" could not be written in its place: usually '
            "because another program has it open, such as a DayZ that is still running "
            "with this mod: stop that run (dayz_test_stop) and repeat the call"
        )
    elif report.cause == CAUSE_ADDON_BUILDER_MISSING:
        if report.errors:
            return report.errors[0]
    elif report.cause == CAUSE_DAYZMAKE_REFUSED:
        if report.errors:
            return " ".join(report.errors)
    elif report.cause == CAUSE_BUILD_TIMEOUT:
        seconds = report.deadline_s if report.deadline_s is not None else 0.0
        return (
            f"the build was stopped after {seconds:g} s, the time limit of a build "
            "(BUILD_DEADLINE_S), and this mod was not packed. Repeat the call when "
            "the build can finish within that time"
        )
    elif report.cause == CAUSE_PACKER_FAILED and not report.errors:
        return PACKER_FAILED_EMPTY_REMEDIATION
    elif report.cause == CAUSE_PACKER_NOT_RUN:
        return PACKER_NOT_RUN_REMEDIATION
    elif (
        report.cause == CAUSE_PACKER_FAILED
        and report.errors[-1].endswith("Build Successful")
    ):
        # Deduced from the block alone: the last line of its errors is the
        # packer saying it had finished, yet the .pbo did not change.
        return PACKER_FAILED_BUILD_SUCCESSFUL_REMEDIATION
    return PACKER_FAILED_REMEDIATION


# ---------------------------------------------------------------- the block


def _clean_line(value: object) -> str:
    return _clean(str(value))[:MAX_LINE_CHARS].strip()


def _encodable_cause(
    cause: str, errors: list[str], pbo: str | None, deadline: float | None
) -> str:
    """The cause the block can carry: each one only with its own evidence."""
    if cause == CAUSE_BUILD_TIMEOUT and deadline is not None and not errors:
        return cause
    if cause == CAUSE_SOURCE_ERROR and any(file_line(line) for line in errors):
        return cause
    if (
        cause in (CAUSE_SOURCE_FOLDER_NAME, CAUSE_SOURCE_SUBFOLDER_NAME)
        and len(errors) == 2
        and pbo is None
    ):
        return cause
    if (
        cause in (CAUSE_ADDON_BUILDER_MISSING, CAUSE_DAYZMAKE_REFUSED, CAUSE_PACKER_NOT_RUN)
        and errors
    ):
        return cause
    if cause in (CAUSE_PBO_COPY_CODEPAGE, CAUSE_PBO_COPY_LOCKED) and pbo is not None:
        return cause
    return CAUSE_PACKER_FAILED


def _drop_one(errors: list[str], *, oldest_first: bool, keep_evidence: bool) -> bool:
    """Drop one line; a line naming a file and a line number goes last."""
    named = [index for index, line in enumerate(errors) if file_line(line) is not None]
    plain = [index for index, line in enumerate(errors) if file_line(line) is None]
    candidates = plain
    if not candidates:
        if keep_evidence and len(named) <= 1:
            return False
        candidates = named
    del errors[candidates[0] if oldest_first else candidates[-1]]
    return True


def encode(report: BuildReport) -> bytes:
    """Mark + canonical JSON + newline, at most MAX_BLOCK_BYTES bytes.

    Whatever report comes in, the block written is one ``decode`` accepts: a
    cause without its evidence in the block is not written, and the lines that
    name a file and a line number are the last ones to go.
    """
    errors = _named_first(
        [line for line in map(_clean_line, report.errors[:MAX_ERRORS]) if line]
    )
    raw_pbo = report.pbo if isinstance(report.pbo, str) else ""
    pbo: str | None = _clean_line(raw_pbo) or None
    deadline = _encoded_deadline(report.deadline_s)
    cause = _encodable_cause(report.cause, errors, pbo, deadline)
    if cause != CAUSE_BUILD_TIMEOUT:
        deadline = None
    value: dict[str, object] = {
        "cause": cause,
        "deadline_s": deadline,
        "errors": errors,
        "pbo": pbo,
    }
    while True:
        block = MARK + canonical_json(value) + b"\n"
        if len(block) <= MAX_BLOCK_BYTES:
            return block
        if cause in (CAUSE_SOURCE_FOLDER_NAME, CAUSE_SOURCE_SUBFOLDER_NAME):
            # Its two names are its whole evidence and always fit the limit.
            raise ValueError("build_report_too_large")
        if _drop_one(
            errors,
            oldest_first=report.trim_oldest_first,
            keep_evidence=cause == CAUSE_SOURCE_ERROR,
        ):
            continue
        if value["pbo"] is not None and cause not in (
            CAUSE_PBO_COPY_CODEPAGE,
            CAUSE_PBO_COPY_LOCKED,
        ):
            value["pbo"] = None
            continue
        raise ValueError("build_report_too_large")


class _InvalidJson(ValueError):
    pass


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _InvalidJson("duplicate_key")
        result[key] = value
    return result


def _constant(_value: str) -> object:
    raise _InvalidJson("constant")


def _valid_text(value: object, *, maximum: int) -> bool:
    if type(value) is not str or not value or len(value) > maximum:
        return False
    return not any(unicodedata.category(char) == "Cc" for char in value)


def _validate(value: dict[str, object]) -> BuildReport | None:
    if set(value) != _BLOCK_KEYS:
        return None
    cause = value.get("cause")
    if type(cause) is not str or cause not in CAUSES:
        return None
    raw_errors = value.get("errors")
    if type(raw_errors) is not list or len(raw_errors) > MAX_ERRORS:
        return None
    if not all(_valid_text(item, maximum=MAX_LINE_CHARS) for item in raw_errors):
        return None
    errors = tuple(str(item) for item in raw_errors)
    raw_pbo = value.get("pbo")
    if raw_pbo is not None and not _valid_text(raw_pbo, maximum=MAX_LINE_CHARS):
        return None
    pbo = raw_pbo if isinstance(raw_pbo, str) else None
    deadline = value.get("deadline_s")
    if deadline is not None:
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, (int, float))
            or not math.isfinite(float(deadline))
            or not 0.0 < float(deadline) <= MAX_DEADLINE_S
        ):
            return None
        deadline = float(deadline)
    # Each cause only with the evidence its own log line gives.
    if cause == CAUSE_BUILD_TIMEOUT:
        if deadline is None or errors:
            return None
    elif deadline is not None:
        return None
    if cause == CAUSE_SOURCE_ERROR and not any(file_line(line) for line in errors):
        return None
    if cause in (CAUSE_SOURCE_FOLDER_NAME, CAUSE_SOURCE_SUBFOLDER_NAME) and (
        len(errors) != 2 or pbo is not None
    ):
        return None
    if (
        cause in (CAUSE_ADDON_BUILDER_MISSING, CAUSE_DAYZMAKE_REFUSED, CAUSE_PACKER_NOT_RUN)
        and not errors
    ):
        return None
    if cause in (CAUSE_PBO_COPY_CODEPAGE, CAUSE_PBO_COPY_LOCKED) and pbo is None:
        return None
    return BuildReport(cause=cause, errors=errors, pbo=pbo, deadline_s=deadline)


def decode(stderr: bytes) -> tuple[bytes, BuildReport | None]:
    """Split stderr into the bytes left for the terminal rule and the block.

    Only one complete block that is the whole of stderr is accepted.  Anything
    else is returned untouched, so the terminal rule still refuses any other
    byte (a cut, repeated or malformed block included).
    """
    if (
        type(stderr) is not bytes
        or not stderr.startswith(MARK)
        or not stderr.endswith(b"\n")
        or len(stderr) > MAX_BLOCK_BYTES
    ):
        return stderr, None
    body = stderr[len(MARK) : -1]
    try:
        value = json.loads(
            body.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant
        )
    except (UnicodeDecodeError, ValueError, TypeError):
        return stderr, None
    if type(value) is not dict:
        return stderr, None
    try:
        canonical = canonical_json(value)
    except (ValueError, TypeError):
        return stderr, None
    if canonical != body:
        return stderr, None
    if len(body) + len(MARK) + 1 > MAX_BLOCK_BYTES:
        return stderr, None
    report = _validate(value)
    if report is None:
        return stderr, None
    return b"", report
