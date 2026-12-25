"""The build failure block: the packer's errors, not its log.

Short neutral logs copied from the five measured AddonBuilder cases; the block
is one fixed mark, canonical JSON and an end of line, at most 3,000 bytes.
"""

from __future__ import annotations

import json
import locale
import time
import unittest
from unittest.mock import patch

from dayz_mcp import build_report

OK_LOG = (
    "[2026-12-25 08:46:23,040] [INFO ]: Builder starting...\n"
    "[2026-12-25 08:46:23,053] [INFO ]: Copy done.\n"
    "[2026-12-25 08:46:23,084] [INFO ]: Packing \"C:\\dev\\MyMod\\temp\\mymod\"...\n"
    "[2026-12-25 08:46:23,136] [INFO ]: Done.\n"
    "[2026-12-25 08:46:23,137] [INFO ]: Copying PBO. [source]=C:\\dev\\MyMod\\temp\\MyMod.pbo, "
    "[dest]=C:\\dev\\MyMod\\out\\Addons\\MyMod.pbo\n"
    "[2026-12-25 08:46:23,138] [INFO ]: Done.\n"
    "[2026-12-25 08:46:23,138] [INFO ]: Build Successful\n"
).encode("utf-8")

PBO = "C:\\dev\\MyMod\\out\\Addons\\MyMod.pbo"

BROKEN_LOG = (
    "[2026-12-25 08:46:24,769] [INFO ]: Converting configs ...\n"
    "[2026-12-25 08:46:24,770] [INFO ]:  - Converting cfg \"C:\\dev\\MyMod\\config.cpp\"\n"
    "[2026-12-25 08:46:24,798] [ERROR]: CfgConvert returned error. Canceling... [result]=1\n"
    "[2026-12-25 08:46:24,798] [ERROR]: Process ended with non-zero code. Exit code: 1\n"
    "log4net:WARN Exception while rendering format [!> File C:\\dev\\MyMod\\config.cpp, line 32]\n"
    "System.FormatException: La cadena de entrada no tiene el formato correcto.\n"
    "   en System.String.Format(IFormatProvider provider, String format, Object[] args)\n"
    "[2026-12-25 08:46:24,799] [ERROR]: <log4net.Error>Exception during StringFormat: "
    "La cadena de entrada no tiene el formato correcto. <format>!> File C:\\dev\\MyMod\\config.cpp, "
    "line 32: '/Rota.': '{' encountered instead of '='</format><args>{}</args></log4net.Error>\n"
    "[2026-12-25 08:46:24,805] [ERROR]: !> Config : some input after EndOfFile.\n"
    "[2026-12-25 08:46:24,805] [ERROR]: !> Error reading config file 'C:\\dev\\MyMod\\config.cpp'\n"
    "[2026-12-25 08:46:24,805] [ERROR]: !> \n"
    "[2026-12-25 08:46:24,805] [ERROR]: Build failed\n"
).encode("utf-8")

BROKEN_ERRORS = [
    "File C:\\dev\\MyMod\\config.cpp, line 32: '/Rota.': '{' encountered instead of '='",
    "Config : some input after EndOfFile.",
    "Error reading config file 'C:\\dev\\MyMod\\config.cpp'",
]

COPIED_LOG = (
    "[2026-12-25 08:46:23,939] [INFO ]: Packing \"C:\\dev\\cogido\\temp\\myfirstmod\"...\n"
    "[2026-12-25 08:46:23,983] [INFO ]: Done.\n"
    "[2026-12-25 08:46:23,983] [INFO ]: Copying PBO. [source]=C:\\dev\\cogido\\temp\\MyFirstMod.pbo, "
    "[dest]=C:\\dev\\cogido\\salida\\Addons\\MyFirstMod.pbo\n"
    "[2026-12-25 08:46:23,987] [ERROR]: Build failed\n"
).encode("utf-8")

CIRILIC_LOG = (
    "[2026-12-25 08:46:23,554] [INFO ]: Copying PBO. [source]=C:\\dev\\????\\temp\\MyFirstMod.pbo, "
    "[dest]=C:\\dev\\????\\salida\\Addons\\MyFirstMod.pbo\n"
    "[2026-12-25 08:46:23,561] [ERROR]: Build failed\n"
).encode("utf-8")

CIRILIC_REAL = "C:\\dev\\кирилица\\salida\\Addons\\MyFirstMod.pbo"
CIRILIC_LOG_DEST = "C:\\dev\\????\\salida\\Addons\\MyFirstMod.pbo"


def _decode(block: bytes) -> "build_report.BuildReport":
    rest, report = build_report.decode(block)
    assert report is not None and rest == b"", rest
    return report


class AddonBuilderLogTest(unittest.TestCase):
    def test_a_good_log_has_no_errors(self) -> None:
        report = build_report.addon_builder_report(OK_LOG, pbo=PBO)
        # No error lines, but the log is not empty: its last lines travel,
        # and the last one is the packer saying it had finished.
        self.assertEqual(
            list(report.errors),
            [
                "[2026-12-25 08:46:23,137] [INFO ]: Copying PBO. "
                "[source]=C:\\dev\\MyMod\\temp\\MyMod.pbo, "
                "[dest]=C:\\dev\\MyMod\\out\\Addons\\MyMod.pbo",
                "[2026-12-25 08:46:23,138] [INFO ]: Done.",
                "[2026-12-25 08:46:23,138] [INFO ]: Build Successful",
            ],
        )
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        text = build_report.remediation(report)
        self.assertIn("had finished", text)
        self.assertIn("did not change", text)
        self.assertIn("build_errors", text)
        self.assertIn("clean=true", text)
        self.assertNotIn("log is empty", text)

    def test_the_broken_config_keeps_only_the_errors_the_person_needs(self) -> None:
        report = build_report.addon_builder_report(BROKEN_LOG, pbo=PBO)
        self.assertEqual(list(report.errors), BROKEN_ERRORS)
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        self.assertEqual(
            build_report.file_line(report.errors[0]), ("C:\\dev\\MyMod\\config.cpp", 32)
        )

    def test_the_low_priority_lines_go_only_when_there_is_nothing_better(self) -> None:
        report = build_report.addon_builder_report(COPIED_LOG, pbo="C:\\dev\\cogido\\salida\\Addons\\MyFirstMod.pbo")
        self.assertEqual(list(report.errors), ["Build failed"])
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)

    def test_build_failed_after_copying_pbo_without_question_marks_is_the_pbo_open(self) -> None:
        pbo = "C:\\dev\\cogido\\salida\\Addons\\MyFirstMod.pbo"
        report = build_report.addon_builder_report(COPIED_LOG, pbo=pbo)
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, pbo)
        self.assertIn("dayz_test_stop", build_report.remediation(report))

    def test_question_marks_where_our_path_has_other_letters_is_the_code_page(self) -> None:
        report = build_report.addon_builder_report(CIRILIC_LOG, pbo=CIRILIC_REAL)
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_CODEPAGE)
        self.assertEqual(report.pbo, CIRILIC_REAL)
        text = build_report.remediation(report)
        self.assertIn("code page", text)
        self.assertIn("Language for non-Unicode programs", text)

    def test_question_marks_only_in_the_temp_source_are_the_code_page_too(self) -> None:
        log = (
            "[2026-12-25 08:46:23,554] [INFO ]: Copying PBO. "
            "[source]=C:\\dev\\????\\temp\\MyFirstMod.pbo, "
            "[dest]=C:\\dev\\plain\\salida\\Addons\\MyFirstMod.pbo\n"
            "[2026-12-25 08:46:23,561] [ERROR]: Build failed\n"
        ).encode("utf-8")
        pbo = "C:\\dev\\plain\\salida\\Addons\\MyFirstMod.pbo"
        report = build_report.addon_builder_report(log, pbo=pbo)
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_CODEPAGE)
        self.assertEqual(report.pbo, pbo)
        self.assertIn("code page", build_report.remediation(report))

    def test_the_code_page_remedy_keeps_the_windows_setting_and_asks_to_restart(self) -> None:
        report = build_report.addon_builder_report(CIRILIC_LOG, pbo=CIRILIC_REAL)
        text = build_report.remediation(report)
        self.assertIn("Language for non-Unicode programs", text)
        self.assertIn("restart", text)
        # Both folders of a build live under the user profile: moving the
        # project would not fix the code page that profile's path needs.
        self.assertNotIn("move the project", text)
        self.assertNotIn("ASCII", text)

    def test_the_pbo_copy_remedy_says_what_is_likely_not_what_happened(self) -> None:
        pbo = "C:\\dev\\cogido\\salida\\Addons\\MyFirstMod.pbo"
        report = build_report.addon_builder_report(COPIED_LOG, pbo=pbo)
        text = build_report.remediation(report)
        self.assertIn("usually because another program has it open", text)
        self.assertIn("such as a DayZ that is still running with this mod", text)
        self.assertIn("dayz_test_stop", text)
        self.assertNotIn("program has it open, usually", text)

    def test_a_pack_only_log_of_a_broken_config_is_good(self) -> None:
        log = (
            "[2026-12-25 08:46:24,421] [INFO ]: Packing \"C:\\dev\\rota1\\temp\\myfirstmod\"...\n"
            "[2026-12-25 08:46:24,423] [INFO ]: Build Successful\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(
            list(report.errors),
            [
                '[2026-12-25 08:46:24,421] [INFO ]: Packing "C:\\dev\\rota1\\temp\\myfirstmod"...',
                "[2026-12-25 08:46:24,423] [INFO ]: Build Successful",
            ],
        )
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)

    def test_repeated_error_lines_are_kept_once_and_the_rest_in_order(self) -> None:
        log = (
            "[2026-12-25 00:00:00,000] [ERROR]: !> File C:\\dev\\M\\config.cpp, line 3: bad\n"
            "[2026-12-25 00:00:00,001] [ERROR]: !> File C:\\dev\\M\\config.cpp, line 3: bad\n"
            "[2026-12-25 00:00:00,002] [ERROR]: second\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(
            list(report.errors),
            ["File C:\\dev\\M\\config.cpp, line 3: bad", "second"],
        )

    def test_a_line_with_a_file_and_a_line_number_in_the_other_order(self) -> None:
        self.assertEqual(
            build_report.file_line("Invalid value at line 7 of C:\\dev\\M\\scripts\\x.c"),
            ("C:\\dev\\M\\scripts\\x.c", 7),
        )
        self.assertIsNone(build_report.file_line("Config : some input after EndOfFile."))

    def test_control_characters_never_reach_the_errors(self) -> None:
        log = (
            "[2026-12-25 00:00:00,000] [ERROR]: !> bad\x00\x07\x1b[31m value\x0c\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(list(report.errors), ["bad [31m value"])
        self.assertFalse(any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in report.errors[0]))


class FileLineFalsePositiveTest(unittest.TestCase):
    """A dotted word that is not a path never becomes a source error."""

    def test_a_dotted_word_beside_a_line_number_is_not_a_file(self) -> None:
        for text in (
            "Error in command line 0: version 1.30",
            "System.IO.IOException at line 42",
            "dayzmake v1.0.0 failed at line 5",
            "dayzmake v1.0 failed at line 5",
        ):
            with self.subTest(text=text):
                self.assertIsNone(build_report.file_line(text))

    def test_a_path_after_the_line_number_is_still_read(self) -> None:
        self.assertEqual(
            build_report.file_line("Invalid value at line 7 of C:\\dev\\M\\scripts\\x.c"),
            ("C:\\dev\\M\\scripts\\x.c", 7),
        )
        self.assertEqual(
            build_report.file_line("bad value at line 7 of /work/src/config.cpp"),
            ("/work/src/config.cpp", 7),
        )

    def test_a_version_at_the_end_of_the_line_is_not_a_file(self) -> None:
        self.assertIsNone(build_report.file_line("version 1.30 line 0"))
        cases = (
            ("File C:\\dev\\M\\config.cpp, line 3: bad", ("C:\\dev\\M\\config.cpp", 3)),
            ("at C:\\dev\\M\\scripts\\x.c, line 9", ("C:\\dev\\M\\scripts\\x.c", 9)),
            ("C:\\dev\\M\\a.p3d, line 2", ("C:\\dev\\M\\a.p3d", 2)),
            ("C:\\dev\\M\\y.7z, line 1", ("C:\\dev\\M\\y.7z", 1)),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(build_report.file_line(text), expected)

    def test_a_version_line_leaves_the_dayzmake_copy_failure_as_a_copy_failure(self) -> None:
        log = (
            b"dayzmake v1.0.0 failed at line 5\n"
            b"Copying PBO. [source]=/work/temp/M.pbo, [dest]=/work/@M/Addons/M.pbo\n"
            b"[ERROR]: Build failed\n"
        )
        report = build_report.dayzmake_report(log, pbo="/work/@M/Addons/M.pbo")
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, "/work/@M/Addons/M.pbo")

    def test_an_addonbuilder_error_that_mentions_a_version_is_not_a_source_error(self) -> None:
        log = (
            "[2026-12-25 00:00:00,000] [ERROR]: !> Error in command line 0: version 1.30\n"
            "[2026-12-25 00:00:00,001] [ERROR]: Build failed\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)


class SizeAndEncodingTest(unittest.TestCase):
    def test_a_megabyte_log_yields_only_its_errors_and_fits_the_block(self) -> None:
        filler = "[2026-12-25 00:00:00,000] [INFO ]: " + "x" * 120 + "\n"
        log = (
            filler * 8000
            + "[2026-12-25 00:00:00,000] [ERROR]: !> File C:\\dev\\M\\config.cpp, line 2: bad\n"
            + filler * 100
        ).encode("utf-8")
        self.assertGreater(len(log), 1_000_000)
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(list(report.errors), ["File C:\\dev\\M\\config.cpp, line 2: bad"])
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        self.assertEqual(_decode(block).errors, report.errors)

    def test_a_line_of_ten_thousand_characters_is_cut_to_three_hundred(self) -> None:
        long_line = "E" * 10_000
        log = f"[2026-12-25 00:00:00,000] [ERROR]: {long_line}\n".encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(len(report.errors[0]), build_report.MAX_LINE_CHARS)
        self.assertLessEqual(len(build_report.encode(report)), build_report.MAX_BLOCK_BYTES)

    def test_at_most_twelve_lines_and_the_first_ones_win(self) -> None:
        lines = [f"[2026-12-25 00:00:00,000] [ERROR]: error number {index}" for index in range(20)]
        report = build_report.addon_builder_report(("\n".join(lines) + "\n").encode(), pbo=PBO)
        self.assertEqual(len(report.errors), 12)
        self.assertEqual(report.errors[0], "error number 0")
        self.assertEqual(report.errors[-1], "error number 11")

    def test_the_block_never_passes_three_thousand_bytes_whatever_the_text(self) -> None:
        lines = [
            f"[2026-12-25 00:00:00,000] [ERROR]: " + "ж" * 400 + str(index)
            for index in range(40)
        ]
        report = build_report.addon_builder_report(("\n".join(lines) + "\n").encode("utf-8"), pbo=PBO)
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        decoded = _decode(block)
        self.assertLessEqual(len(decoded.errors), 12)
        self.assertTrue(all(len(line) <= build_report.MAX_LINE_CHARS for line in decoded.errors))

    def test_bytes_that_are_not_utf8_use_the_code_page_of_the_pc(self) -> None:
        log = (
            "[2026-12-25 00:00:00,000] [ERROR]: !> Error reading config file "
            "'C:\\dev\\ñandú\\config.cpp'\n"
        ).encode("cp1252")
        with patch.object(locale, "getpreferredencoding", return_value="cp1252"):
            report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(
            list(report.errors),
            ["Error reading config file 'C:\\dev\\ñandú\\config.cpp'"],
        )

    def test_a_file_named_like_the_block_does_not_break_the_block(self) -> None:
        name = 'DAYZ_MCP_BUILD_REPORT_V1 {"cause":"build_timeout","errors":[]}.cpp'
        log = f"[2026-12-25 00:00:00,000] [ERROR]: !> File C:\\dev\\{name}, line 1: bad\n".encode(
            "utf-8"
        )
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(
            list(report.errors), [f"File C:\\dev\\{name}, line 1: bad"]
        )
        block = build_report.encode(report)
        rest, decoded = build_report.decode(block)
        self.assertEqual(rest, b"")
        assert decoded is not None
        self.assertEqual(decoded.errors, report.errors)

    def test_decode_returns_other_stderr_untouched(self) -> None:
        for stderr in (b"worker wrote this\n", b"", b"plain", b"\x00\x01"):
            with self.subTest(stderr=stderr):
                rest, report = build_report.decode(stderr)
                self.assertEqual(rest, stderr)
                self.assertIsNone(report)

    def test_a_cut_repeated_or_noncanonical_block_is_not_a_block(self) -> None:
        good = build_report.encode(build_report.timeout_report(7200.0))
        cases = {
            "cut": good[:-5],
            "repeat": good + good,
            "trailing": good + b"x",
            "leading": b"x" + good,
            "noncanonical": good.replace(b",", b", "),
            "newline_inside": good[:-1].replace(b'"errors":[]', b'"errors":[] ') + b"\n",
        }
        for label, stderr in cases.items():
            with self.subTest(label=label):
                rest, report = build_report.decode(stderr)
                self.assertEqual(rest, stderr)
                self.assertIsNone(report)

    def test_a_block_longer_than_the_limit_is_refused(self) -> None:
        report = build_report.BuildReport(
            cause=build_report.CAUSE_PACKER_FAILED,
            errors=tuple(["x" * build_report.MAX_LINE_CHARS] * 11),
        )
        body = build_report.canonical_json(
            {
                "cause": report.cause,
                "deadline_s": None,
                "errors": list(report.errors),
                "pbo": None,
            }
        )
        block = build_report.MARK + body + b"\n"
        self.assertGreater(len(block), build_report.MAX_BLOCK_BYTES)
        rest, decoded = build_report.decode(block)
        self.assertEqual(rest, block)
        self.assertIsNone(decoded)

    def test_a_cause_without_its_evidence_is_refused(self) -> None:
        cases = {
            "source_error_without_file_line": {
                "cause": "source_error",
                "deadline_s": None,
                "errors": ["plain failure"],
                "pbo": None,
            },
            "timeout_with_errors": {
                "cause": "build_timeout",
                "deadline_s": 10.0,
                "errors": ["late"],
                "pbo": None,
            },
            "timeout_without_deadline": {
                "cause": "build_timeout",
                "deadline_s": None,
                "errors": [],
                "pbo": None,
            },
            "pbo_open_without_pbo": {
                "cause": "pbo_copy_locked",
                "deadline_s": None,
                "errors": ["Build failed"],
                "pbo": None,
            },
            "missing_without_text": {
                "cause": "addon_builder_missing",
                "deadline_s": None,
                "errors": [],
                "pbo": None,
            },
            "unknown_cause": {
                "cause": "something_else",
                "deadline_s": None,
                "errors": [],
                "pbo": None,
            },
            "extra_key": {
                "cause": "packer_failed",
                "deadline_s": None,
                "errors": [],
                "pbo": None,
                "log": "the whole log",
            },
            "control_character": {
                "cause": "packer_failed",
                "deadline_s": None,
                "errors": ["bad\x07"],
                "pbo": None,
            },
        }
        for label, value in cases.items():
            with self.subTest(label=label):
                block = build_report.MARK + build_report.canonical_json(value) + b"\n"
                rest, report = build_report.decode(block)
                self.assertEqual(rest, block)
                self.assertIsNone(report)


class ProducerBlocksTest(unittest.TestCase):
    def test_timeout_block_carries_the_seconds(self) -> None:
        report = build_report.timeout_report(7200.0)
        decoded = _decode(build_report.encode(report))
        self.assertEqual(decoded.cause, build_report.CAUSE_BUILD_TIMEOUT)
        self.assertEqual(decoded.deadline_s, 7200.0)
        self.assertEqual(decoded.errors, ())
        self.assertIn("7200", build_report.remediation(decoded))

    def test_missing_addon_builder_keeps_its_text(self) -> None:
        text = (
            "AddonBuilder not found: DayZ Tools is missing or incomplete; set "
            "DAYZ_TOOLS_PATH to the DayZ Tools folder"
        )
        decoded = _decode(build_report.encode(build_report.missing_report(text)))
        self.assertEqual(decoded.cause, build_report.CAUSE_ADDON_BUILDER_MISSING)
        self.assertEqual(list(decoded.errors), [text])
        self.assertEqual(build_report.remediation(decoded), text)

    def test_a_dayzmake_refusal_keeps_the_text_that_says_what_to_do(self) -> None:
        text = (
            "dayzmake_pin_mismatch: /usr/bin/dayzmake is sha256 aa, expected bb (v1.0.0); "
            "set DAYZ_MCP_DAYZMAKE_SHA256 to pin a development build"
        )
        decoded = _decode(build_report.encode(build_report.refused_report(text)))
        self.assertEqual(decoded.cause, build_report.CAUSE_DAYZMAKE_REFUSED)
        self.assertEqual(build_report.remediation(decoded), text)

    def test_the_dayzmake_tail_is_its_last_non_empty_lines(self) -> None:
        log = b"line one\n\nsecond\nthird\n\n"
        report = build_report.dayzmake_report(log, pbo=PBO)
        self.assertEqual(list(report.errors), ["line one", "second", "third"])
        many = "".join(f"line {index}\n\n" for index in range(20)).encode()
        tail = build_report.dayzmake_report(many, pbo=PBO)
        self.assertEqual(len(tail.errors), build_report.MAX_ERRORS)
        self.assertEqual(tail.errors[0], "line 8")
        self.assertEqual(tail.errors[-1], "line 19")

    def test_a_dayzmake_source_error_does_not_name_addonbuilder(self) -> None:
        log = b"error: File /work/src/config.cpp, line 32: '{' encountered instead of '='\n"
        report = build_report.dayzmake_report(log, pbo="/work/@M/Addons/M.pbo")
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        text = build_report.remediation(report)
        self.assertNotIn("AddonBuilder", text)
        self.assertIn("/work/src/config.cpp", text)
        self.assertIn("line 32", text)

    def test_the_packer_failed_remedy_says_the_packer_named_no_error(self) -> None:
        report = build_report.dayzmake_report(b"boom\n", pbo=PBO)
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        text = build_report.remediation(report)
        self.assertIn("named no error", text)
        self.assertIn("last lines", text)
        self.assertIn("build_errors", text)


class PackerNotRunTest(unittest.TestCase):
    """A failure before the packer starts has no log and says so."""

    def test_the_cause_is_in_the_closed_list(self) -> None:
        self.assertIn("packer_not_run", build_report.CAUSES)
        self.assertEqual(build_report.CAUSE_PACKER_NOT_RUN, "packer_not_run")

    def test_the_remedy_says_the_packer_did_not_run_and_build_errors_has_the_reason(self) -> None:
        text = "AddonBuilder could not be started: boom"
        report = build_report.packer_not_run_report(text)
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertEqual(list(report.errors), [text])
        decoded = _decode(build_report.encode(report))
        self.assertEqual(decoded.cause, build_report.CAUSE_PACKER_NOT_RUN)
        self.assertEqual(decoded.errors, report.errors)
        remedy = build_report.remediation(decoded)
        self.assertEqual(remedy, build_report.remediation(report))
        self.assertIn("the packer did not run", remedy)
        self.assertIn("the reason is in build_errors", remedy)
        self.assertIn("repeat the call", remedy)
        self.assertNotIn("named no error", remedy)
        self.assertNotIn("last lines", remedy)

    def test_a_packer_not_run_cause_without_its_reason_is_refused(self) -> None:
        value = {
            "cause": "packer_not_run",
            "deadline_s": None,
            "errors": [],
            "pbo": None,
        }
        block = build_report.MARK + build_report.canonical_json(value) + b"\n"
        rest, report = build_report.decode(block)
        self.assertEqual(rest, block)
        self.assertIsNone(report)
        empty = build_report.BuildReport(cause=build_report.CAUSE_PACKER_NOT_RUN)
        decoded = _decode(build_report.encode(empty))
        self.assertEqual(decoded.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(decoded.errors, ())


class PackerFailedLogTailTest(unittest.TestCase):
    """The general cause without errors carries the log's last lines."""

    def test_an_empty_log_says_its_log_is_empty(self) -> None:
        for label, report in {
            "addonbuilder": build_report.addon_builder_report(b"", pbo=PBO),
            "dayzmake": build_report.dayzmake_report(b"", pbo=PBO),
        }.items():
            with self.subTest(label=label):
                self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
                self.assertEqual(report.errors, ())
                decoded = _decode(build_report.encode(report))
                self.assertEqual(decoded.errors, ())
                text = build_report.remediation(decoded)
                self.assertIn("named no error", text)
                self.assertIn("log is empty", text)

    def test_one_line_of_the_log_is_what_build_errors_carries(self) -> None:
        report = build_report.addon_builder_report(
            b"the packer printed only this line\n", pbo=PBO
        )
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(list(report.errors), ["the packer printed only this line"])
        decoded = _decode(build_report.encode(report))
        self.assertEqual(decoded.errors, report.errors)
        text = build_report.remediation(decoded)
        self.assertIn("named no error", text)
        self.assertIn("last lines", text)
        self.assertIn("build_errors", text)

    def test_a_log_that_ends_in_build_successful_round_trips_and_says_the_pbo_did_not_change(self) -> None:
        report = build_report.addon_builder_report(OK_LOG, pbo=PBO)
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        decoded = _decode(block)
        self.assertEqual(decoded.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(decoded.errors, report.errors)
        self.assertTrue(decoded.errors[-1].endswith("Build Successful"))
        text = build_report.remediation(decoded)
        self.assertEqual(text, build_report.remediation(report))
        for piece in ("had finished", "did not change", "build_errors", "clean=true"):
            self.assertIn(piece, text)
        self.assertNotIn("log is empty", text)
        self.assertNotIn("named no error", text)

    def test_many_lines_keep_the_last_three_with_text_in_order(self) -> None:
        log = b"one\n\n two \nthree\nfour\nfive\n\n"
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(list(report.errors), ["three", "four", "five"])
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        self.assertEqual(_decode(block).errors, report.errors)

    def test_the_lines_are_cleaned_cut_and_redacted_like_the_others(self) -> None:
        lease = "lease-token-for-build-report-tests"
        long_line = b"\x07" + b"x" * 10_000 + b"\x00\n"
        report = build_report.addon_builder_report(long_line, pbo=PBO)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(len(report.errors[0]), build_report.MAX_LINE_CHARS)
        self.assertFalse(
            any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in report.errors[0])
        )
        report = build_report.addon_builder_report(
            f"the last line names {lease}\n".encode("utf-8"), pbo=PBO, secrets=(lease,)
        )
        self.assertIn("[REDACTED]", report.errors[0])
        self.assertNotIn(lease.encode(), build_report.encode(report))

    def test_the_staged_folder_in_a_tail_line_becomes_the_projects_folder(self) -> None:
        staged = (
            "C:\\Users\\me\\AppData\\Local\\Temp\\dayz-mcp-native-abc"
            "\\dayz-mcp-build-17gvki_c\\MyMod"
        )
        project = "C:\\dev\\projects\\MyMod"
        log = f"the packer stopped while reading {staged}\\config.cpp\n".encode("utf-8")
        report = build_report.addon_builder_report(
            log, pbo=PBO, staged_source=staged, source=project
        )
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(
            list(report.errors),
            ["the packer stopped while reading C:\\dev\\projects\\MyMod\\config.cpp"],
        )

    def test_three_long_lines_still_fit_the_block(self) -> None:
        log = ("\n".join("\U0001f680" * 300 for _ in range(6)) + "\n").encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        decoded = _decode(block)
        self.assertEqual(decoded.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertTrue(1 <= len(decoded.errors) <= 3)

    def test_when_three_lines_of_three_byte_letters_do_not_fit_the_oldest_one_goes(self) -> None:
        header = "[2026-12-25 00:00:00,000] [ERROR]: "
        lines: list[str] = []
        for index in range(3):
            marker = f"_{index}_ "
            lines.append(
                header
                + marker
                + "中" * (build_report.MAX_LINE_CHARS - len(header) - len(marker))
            )
        messages = [line[len(header) :] for line in lines]
        pbo = "C:\\dev\\" + "中" * 289 + ".pbo"
        log = (
            "\n".join(lines)
            + "\nCopying PBO. [source]=C:\\dev\\M\\temp\\M.pbo, "
            "[dest]=C:\\dev\\@M\\Addons\\M.pbo\n"
            "[ERROR]: Build failed\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=pbo)
        self.assertEqual(report.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertEqual(report.pbo, pbo)
        self.assertEqual(list(report.errors), messages)
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        decoded = _decode(block)
        self.assertEqual(decoded.cause, build_report.CAUSE_PBO_COPY_LOCKED)
        self.assertIn(messages[-1], decoded.errors)
        self.assertNotIn(messages[0], decoded.errors)

    def test_the_lease_token_and_the_identity_never_reach_the_errors_or_the_pbo(self) -> None:
        lease = "lease-token-for-build-report-tests"
        identity = '{"client":"build-report-client"}'
        log = (
            f"[2026-12-25 00:00:00,000] [ERROR]: !> bad build for {lease} and {identity}\n"
            f"[2026-12-25 00:00:00,001] [ERROR]: again {identity}\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(
            log, pbo=CIRILIC_REAL, secrets=(lease, identity)
        )
        block = build_report.encode(report)
        self.assertNotIn(lease.encode(), block)
        self.assertNotIn(identity.encode(), block)
        decoded = _decode(block)
        self.assertTrue(all(lease not in line and identity not in line for line in decoded.errors))
        self.assertIn("[REDACTED]", decoded.errors[0])


class StagedSourceTest(unittest.TestCase):
    """An error in the build's staged copy names the project's own file."""

    PROJECT = "C:\\dev\\projects\\MyFirstMod"
    STAGED = (
        "C:\\dev\\tools-temp\\dayz-mcp-native-wcl2ifmo"
        "\\dayz-mcp-build-17gvki_c\\MyFirstMod"
    )

    def _log(self, path: str) -> bytes:
        return (
            f"[2026-12-25 08:46:24,799] [ERROR]: <log4net.Error>Exception during StringFormat: "
            f"bad <format>!> File {path}\\config.cpp, line 5: /CfgPatches/MyFirstMod.units: "
            "'w' encountered instead of ';'</format><args>{}</args></log4net.Error>\n"
            "[2026-12-25 08:46:24,805] [ERROR]: !> Config : some input after EndOfFile.\n"
            f"[2026-12-25 08:46:24,805] [ERROR]: !> Error reading config file '{path}\\config.cpp'\n"
        ).encode("utf-8")

    def test_the_staged_folder_becomes_the_projects_folder(self) -> None:
        report = build_report.addon_builder_report(
            self._log(self.STAGED),
            pbo="C:\\dev\\mods\\@MyFirstMod\\Addons\\MyFirstMod.pbo",
            staged_source=self.STAGED,
            source=self.PROJECT,
        )
        self.assertEqual(
            list(report.errors),
            [
                "File C:\\dev\\projects\\MyFirstMod\\config.cpp, line 5: "
                "/CfgPatches/MyFirstMod.units: 'w' encountered instead of ';'",
                "Config : some input after EndOfFile.",
                "Error reading config file 'C:\\dev\\projects\\MyFirstMod\\config.cpp'",
            ],
        )
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        text = build_report.remediation(report)
        self.assertIn("C:\\dev\\projects\\MyFirstMod\\config.cpp", text)
        self.assertIn("line 5", text)
        self.assertNotIn("dayz-mcp-build-", text)
        self.assertNotIn("dayz-mcp-build-", " ".join(report.errors))

    def test_the_short_and_differently_cased_form_is_rewritten_too(self) -> None:
        staged = (
            "c:\\users\\WILLY-~1\\appdata\\local\\temp\\dayz-mcp-native-abc"
            "\\DAYZ-MCP-BUILD-17GVKI_C\\MyFirstMod"
        )
        logged = (
            "C:\\USERS\\WILLY-~1\\AppData\\Local\\Temp\\Dayz-Mcp-Native-Abc"
            "\\dayz-mcp-build-17gvki_c\\MyFirstMod"
        )
        report = build_report.addon_builder_report(
            self._log(logged), pbo=PBO, staged_source=staged, source=self.PROJECT
        )
        self.assertEqual(
            list(report.errors),
            [
                "File C:\\dev\\projects\\MyFirstMod\\config.cpp, line 5: "
                "/CfgPatches/MyFirstMod.units: 'w' encountered instead of ';'",
                "Config : some input after EndOfFile.",
                "Error reading config file 'C:\\dev\\projects\\MyFirstMod\\config.cpp'",
            ],
        )

    def test_a_path_that_is_already_the_projects_is_left_alone(self) -> None:
        report = build_report.addon_builder_report(
            self._log(self.PROJECT),
            pbo=PBO,
            staged_source=self.PROJECT,
            source=self.PROJECT,
        )
        self.assertEqual(
            report.errors[0],
            "File C:\\dev\\projects\\MyFirstMod\\config.cpp, line 5: "
            "/CfgPatches/MyFirstMod.units: 'w' encountered instead of ';'",
        )

    def test_the_rewrite_happens_before_the_line_is_cut(self) -> None:
        long_staged = "C:\\" + "segment\\" * 45 + "dayz-mcp-build-x\\MyFirstMod"
        report = build_report.addon_builder_report(
            self._log(long_staged), pbo=PBO, staged_source=long_staged, source=self.PROJECT
        )
        self.assertEqual(len(report.errors[0]), len(report.errors[0].strip()))
        self.assertIn("C:\\dev\\projects\\MyFirstMod\\config.cpp", report.errors[0])
        self.assertTrue(report.errors[0].endswith("'w' encountered instead of ';'"))
        self.assertNotIn("dayz-mcp-build-", " ".join(report.errors))
        self.assertNotIn("dayz-mcp-build-", build_report.remediation(report))


class DriveStartCostTest(unittest.TestCase):
    """A log that names the staged folder without its drive stays linear."""

    STAGED = (
        "C:\\Users\\me\\AppData\\Local\\Temp\\dayz-mcp-native-abc"
        "\\dayz-mcp-build-17gvki_c\\MyMod"
    )
    PROJECT = "C:\\dev\\projects\\MyMod"

    @staticmethod
    def _log(size: int) -> str:
        filler = 'see "C:\\dev\\M\\f.pdb"\n'
        hit = "no drive here: dayz-mcp-build-17gvki_c\\MyMod\\config.cpp\n"
        per = size // 5
        parts: list[str] = []
        total = 0
        for _ in range(5):
            count = (per - len(hit)) // len(filler)
            parts.append(filler * count)
            parts.append(hit)
            total += len(filler) * count + len(hit)
        parts.append(filler * ((size - total) // len(filler) + 1))
        return "".join(parts)

    def test_a_megabyte_log_with_five_occurrences_without_a_drive_letter(self) -> None:
        text = self._log(1_048_576)
        self.assertGreaterEqual(len(text), 1_048_576)
        self.assertEqual(text.count("dayz-mcp-build-17gvki_c\\MyMod"), 5)
        started = time.monotonic()
        report = build_report.addon_builder_report(
            text.encode("utf-8"),
            pbo=PBO,
            staged_source=self.STAGED,
            source=self.PROJECT,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0, elapsed)
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(report.errors, ('see "C:\\dev\\M\\f.pdb"',) * build_report.MAX_TAIL_LINES)


class SourceFolderNameTest(unittest.TestCase):
    """AddonBuilder names the .pbo after the source folder, not the mod."""

    FOLDER = "C:\\Users\\me\\Mis mods\\mi-mod de prueba"
    MOD = "OtroMod"
    SUBFOLDER = "C:\\Users\\me\\DayZ_MCP\\projects\\OtroMod\\scripts"

    def test_the_cause_is_in_the_closed_list(self) -> None:
        self.assertIn("source_folder_name", build_report.CAUSES)
        self.assertEqual(build_report.CAUSE_SOURCE_FOLDER_NAME, "source_folder_name")
        self.assertIn("source_subfolder_name", build_report.CAUSES)
        self.assertEqual(
            build_report.CAUSE_SOURCE_SUBFOLDER_NAME, "source_subfolder_name"
        )

    def test_the_report_names_the_folder_and_the_mod(self) -> None:
        report = build_report.source_folder_name_report(self.FOLDER, self.MOD)
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_FOLDER_NAME)
        self.assertEqual(list(report.errors), [self.FOLDER, self.MOD])
        text = build_report.remediation(report)
        self.assertIn(self.FOLDER, text)
        self.assertIn(self.MOD, text)
        self.assertIn("AddonBuilder", text)
        self.assertIn("name of the source folder", text)
        self.assertIn("--project-mod OtroMod", text)
        self.assertIn(
            '--project-source "C:\\Users\\me\\Mis mods\\OtroMod"', text
        )
        self.assertIn("repeat the call", text)
        decoded = _decode(build_report.encode(report))
        self.assertEqual(decoded.cause, build_report.CAUSE_SOURCE_FOLDER_NAME)
        self.assertEqual(decoded.errors, report.errors)
        self.assertEqual(build_report.remediation(decoded), text)

    def test_a_source_subfolder_gets_the_rename_and_source_remedy(self) -> None:
        report = build_report.source_folder_name_report(
            self.SUBFOLDER, self.MOD, subfolder=True
        )
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_SUBFOLDER_NAME)
        self.assertEqual(list(report.errors), [self.SUBFOLDER, self.MOD])
        text = build_report.remediation(report)
        new_folder = "C:\\Users\\me\\DayZ_MCP\\projects\\OtroMod\\OtroMod"
        self.assertIn(self.SUBFOLDER, text)
        self.assertIn(f'Rename the subfolder to "{self.MOD}"', text)
        self.assertIn(f'source "{new_folder}"', text)
        self.assertIn("repeat the call", text)
        self.assertNotIn("dayz-mcp setup", text)
        self.assertNotIn("--project-source", text)
        decoded = _decode(build_report.encode(report))
        self.assertEqual(decoded.cause, build_report.CAUSE_SOURCE_SUBFOLDER_NAME)
        self.assertEqual(decoded.errors, report.errors)
        self.assertEqual(build_report.remediation(decoded), text)

    def test_the_block_round_trips_and_fits_with_long_names(self) -> None:
        folder = "C:\\" + "\U0001f680" * 146 + "\\" + "x" * 146
        mod = "\U0001f680" * 300
        for subfolder in (False, True):
            with self.subTest(subfolder=subfolder):
                report = build_report.source_folder_name_report(
                    folder, mod, subfolder=subfolder
                )
                block = build_report.encode(report)
                self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
                decoded = _decode(block)
                self.assertEqual(
                    decoded.cause,
                    build_report.CAUSE_SOURCE_SUBFOLDER_NAME
                    if subfolder
                    else build_report.CAUSE_SOURCE_FOLDER_NAME,
                )
                self.assertEqual(decoded.errors, (folder, mod))

    def test_a_cause_without_both_names_is_refused(self) -> None:
        for cause in (
            build_report.CAUSE_SOURCE_FOLDER_NAME,
            build_report.CAUSE_SOURCE_SUBFOLDER_NAME,
        ):
            for errors in ([], [self.FOLDER], [self.FOLDER, self.MOD, "extra"]):
                with self.subTest(cause=cause, errors=errors):
                    value = {
                        "cause": cause,
                        "deadline_s": None,
                        "errors": errors,
                        "pbo": None,
                    }
                    block = build_report.MARK + build_report.canonical_json(value) + b"\n"
                    rest, report = build_report.decode(block)
                    self.assertEqual(rest, block)
                    self.assertIsNone(report)


class FileLineCostTest(unittest.TestCase):
    """``file_line`` stays linear on the text a packer can print."""

    def test_file_line_does_not_backtrack_on_a_run_of_spaces(self) -> None:
        text = "x" + " " * (build_report.MAX_LINE_CHARS - 1)
        started = time.monotonic()
        self.assertIsNone(build_report.file_line(text))
        elapsed = time.monotonic() - started
        # A linear scan of 300 characters takes microseconds; the cubic
        # backtracking took about two seconds for this very string.
        self.assertLess(elapsed, 0.5, elapsed)

    def test_encode_of_twelve_spaced_lines_stays_far_below_the_limit(self) -> None:
        report = build_report.BuildReport(
            cause=build_report.CAUSE_PACKER_FAILED,
            errors=tuple(
                "x" + " " * (build_report.MAX_LINE_CHARS - 12) + str(index)
                for index in range(build_report.MAX_ERRORS)
            ),
        )
        started = time.monotonic()
        block = build_report.encode(report)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, elapsed)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        self.assertIsNotNone(_decode(block))


class EncoderDecoderAgreementTest(unittest.TestCase):
    """``encode`` only writes blocks ``decode`` accepts, whatever the report."""

    def test_eleven_long_plain_errors_leave_the_useful_line_inside_the_block(self) -> None:
        filler = "[2026-12-25 00:00:00,000] [ERROR]: " + "x" * 270
        useful = "[2026-12-25 00:00:00,000] [ERROR]: !> File P:\\MiMod\\config.cpp, line 12: bad"
        log = ("\n".join([filler] * 11 + [useful]) + "\n").encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        block = build_report.encode(report)
        self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
        decoded = _decode(block)
        self.assertEqual(decoded.cause, build_report.CAUSE_SOURCE_ERROR)
        self.assertEqual(
            decoded.errors[0], "File P:\\MiMod\\config.cpp, line 12: bad"
        )
        self.assertIn("config.cpp", build_report.remediation(decoded))

    def test_more_than_twelve_errors_still_keep_the_useful_line(self) -> None:
        lines = [
            f"[2026-12-25 00:00:00,000] [ERROR]: plain error {index}"
            for index in range(15)
        ]
        lines.insert(
            13,
            "[2026-12-25 00:00:00,000] [ERROR]: !> File P:\\MiMod\\config.cpp, line 7: bad",
        )
        log = ("\n".join(lines) + "\n").encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(report.cause, build_report.CAUSE_SOURCE_ERROR)
        self.assertEqual(report.errors[0], "File P:\\MiMod\\config.cpp, line 7: bad")
        decoded = _decode(build_report.encode(report))
        self.assertEqual(decoded.cause, build_report.CAUSE_SOURCE_ERROR)
        self.assertEqual(decoded.errors[0], "File P:\\MiMod\\config.cpp, line 7: bad")

    def test_a_dayzmake_block_that_must_shrink_drops_its_oldest_lines(self) -> None:
        lines = [f"row {index} " + "y" * 290 for index in range(12)]
        report = build_report.dayzmake_report(("\n".join(lines) + "\n").encode(), pbo=PBO)
        block = build_report.encode(report)
        decoded = _decode(block)
        self.assertLess(len(decoded.errors), 12)
        self.assertIn(lines[-1], decoded.errors)
        self.assertNotIn(lines[0], decoded.errors)

    def test_a_pbo_that_is_empty_after_cleaning_is_not_written_as_the_cause(self) -> None:
        for cause in (
            build_report.CAUSE_PBO_COPY_LOCKED,
            build_report.CAUSE_PBO_COPY_CODEPAGE,
        ):
            with self.subTest(cause=cause):
                report = build_report.BuildReport(
                    cause=cause, errors=("Build failed",), pbo="\x01"
                )
                block = build_report.encode(report)
                rest, decoded = build_report.decode(block)
                self.assertEqual(rest, b"")
                self.assertIsNotNone(decoded)
                assert decoded is not None
                self.assertEqual(decoded.cause, build_report.CAUSE_PACKER_FAILED)
                self.assertIsNone(decoded.pbo)
                self.assertEqual(decoded.errors, ("Build failed",))

    def test_a_lone_surrogate_in_a_path_is_replaced_and_never_raises(self) -> None:
        report = build_report.BuildReport(
            cause=build_report.CAUSE_PBO_COPY_LOCKED,
            errors=("Build failed",),
            pbo="C:\\dev\\M\udcff\\Addons\\MyMod.pbo",
        )
        block = build_report.encode(report)
        decoded = _decode(block)
        assert decoded.pbo is not None
        self.assertIn("\ufffd", decoded.pbo)
        self.assertFalse(any(0xD800 <= ord(char) <= 0xDFFF for char in decoded.pbo))
        refused = build_report.refused_report("dayzmake refused: \ud800 bad path")
        decoded_refused = _decode(build_report.encode(refused))
        self.assertFalse(
            any(
                0xD800 <= ord(char) <= 0xDFFF
                for line in decoded_refused.errors
                for char in line
            )
        )

    def test_what_encode_writes_decode_accepts_for_hundreds_of_random_logs(self) -> None:
        import random

        rng = random.Random(20261225)
        alphabet = (
            "abcdefghij ABCDEFG 0123456789:;,.'\"\\/()[]{}<>=+-_*#!?"
            "áéíóúñÁÉÍÓÚÑüç"
            "привет"
            "🚀✅"
            "\x00\x07\x1b\x0c\t\r\x7f\x9f"
        )
        names = (
            "C:\\dev\\MyMod\\config.cpp",
            "C:\\dev\\кирилица\\config.cpp",
            "C:\\dev\\ñandú\\scripts\\5_Mission\\MyMod.c",
            'C:\\dev\\My"Mod\\config.cpp',
            "D:\\a\\b\\c.rvmat",
        )

        def junk(length: int) -> str:
            return "".join(rng.choice(alphabet) for _ in range(length))

        def useful_line() -> str:
            return (
                f"File {rng.choice(names)}, line {rng.randint(1, 4000)}: "
                + junk(rng.randint(0, 30))
            )

        def random_line() -> str:
            roll = rng.random()
            if roll < 0.08:
                return ""
            if roll < 0.2:
                return useful_line()
            if roll < 0.45:
                return junk(rng.randint(1, 40))
            if roll < 0.70:
                return junk(rng.randint(41, 200))
            if roll < 0.82:
                return "x " + " " * rng.randint(2, 290) + str(rng.randint(0, 99))
            if roll < 0.9:
                return junk(rng.randint(201, 620))
            return (
                "  File  "
                + rng.choice(names)
                + "  ,  line  "
                + str(rng.randint(1, 4000))
                + "  "
            )

        def addonbuilder_log() -> bytes:
            lines: list[str] = []
            for _ in range(rng.randint(0, 40)):
                roll = rng.random()
                body = random_line()
                if roll < 0.15:
                    lines.append(f"[2026-12-25 00:00:00,000] [INFO ]: {body}")
                elif roll < 0.25:
                    lines.append(
                        "<log4net.Error>Exception during StringFormat: bad "
                        f"<format>!> {body}</format><args>{{}}</args></log4net.Error>"
                    )
                elif roll < 0.35:
                    lines.append(
                        f"Copying PBO. [source]=C:\\dev\\x\\temp\\MyMod.pbo, [dest]={body}"
                    )
                elif roll < 0.45:
                    lines.append("[2026-12-25 00:00:00,000] [ERROR]: Build failed")
                else:
                    lines.append(
                        f"[2026-12-25 00:00:00,{rng.randint(0, 999):03d}] [ERROR]: "
                        f"{rng.choice(['', '!> '])}{body}"
                    )
            text = "\n".join(lines) + ("\n" if rng.random() < 0.8 else "")
            raw = text.encode("utf-8")
            if rng.random() < 0.25:
                # Not UTF-8: the code page of the PC decides, and it never raises.
                raw = raw.replace("á".encode("utf-8"), b"\xe1")
                raw = raw.replace("привет".encode("utf-8"), b"\xf0\xf2\xe8\xe2\xe5\xf2")
            return raw

        def dayzmake_log() -> bytes:
            lines = [random_line() for _ in range(rng.randint(0, 40))]
            text = "\n".join(lines) + ("\n" if rng.random() < 0.8 else "")
            raw = text.encode("utf-8")
            if rng.random() < 0.25:
                raw = raw.replace("á".encode("utf-8"), b"\xe1")
            return raw

        def maybe_surrogate(value: str) -> str:
            if rng.random() < 0.3 and value:
                at = rng.randint(0, len(value))
                return value[:at] + rng.choice(["\ud800", "\udcff", "\ud83d"]) + value[at:]
            return value

        def maybe_pbo() -> str | None:
            roll = rng.random()
            if roll < 0.1:
                return None
            if roll < 0.25:
                # Only control characters: cleaning leaves nothing to name.
                return "".join(
                    rng.choice("\x00\x01\x02\x07\x1b\x7f\x9f")
                    for _ in range(rng.randint(1, 5))
                )
            return maybe_surrogate(
                f"C:\\dev\\{junk(rng.randint(1, 12))}\\out\\Addons\\{junk(rng.randint(1, 12))}.pbo"
            )

        def maybe_secrets() -> tuple[str, ...]:
            if rng.random() < 0.3:
                return (junk(rng.randint(3, 20)), junk(rng.randint(3, 20)))
            return ()

        causes = {
            "addonbuilder": lambda: build_report.addon_builder_report(
                addonbuilder_log(), pbo=maybe_pbo(), secrets=maybe_secrets()
            ),
            "dayzmake": lambda: build_report.dayzmake_report(
                dayzmake_log(), pbo=maybe_pbo(), secrets=maybe_secrets()
            ),
            "refused": lambda: build_report.refused_report(
                "\n".join(random_line() for _ in range(rng.randint(0, 6))),
                secrets=maybe_secrets(),
            ),
            "missing": lambda: build_report.missing_report(
                "\n".join(random_line() for _ in range(rng.randint(0, 6)))
            ),
            "timeout": lambda: build_report.timeout_report(
                rng.choice(
                    [
                        0.5,
                        0.8,
                        6.0,
                        60.0,
                        7200.0,
                        1e9,
                        0,
                        0.0,
                        float("nan"),
                        float("inf"),
                        float("-inf"),
                        True,
                        1e12,
                    ]
                )
            ),
        }
        kinds = tuple(causes)
        for _ in range(400):
            kind = rng.choice(kinds)
            with self.subTest(kind=kind, iteration=_):
                report = causes[kind]()
                block = build_report.encode(report)
                self.assertLessEqual(len(block), build_report.MAX_BLOCK_BYTES)
                self.assertTrue(block.startswith(build_report.MARK))
                self.assertTrue(block.endswith(b"\n"))
                rest, decoded = build_report.decode(block)
                self.assertEqual(rest, b"")
                self.assertIsNotNone(decoded)
                assert decoded is not None
                self.assertEqual(decoded.cause, report.cause)
                if decoded.cause == build_report.CAUSE_SOURCE_ERROR:
                    self.assertTrue(
                        any(build_report.file_line(line) for line in decoded.errors)
                    )


if __name__ == "__main__":
    unittest.main()
