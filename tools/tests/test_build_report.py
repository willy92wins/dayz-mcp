"""The build failure block: the packer's errors, not its log.

Short neutral logs copied from the five measured AddonBuilder cases; the block
is one fixed mark, canonical JSON and an end of line, at most 3,000 bytes.
"""

from __future__ import annotations

import json
import locale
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
        self.assertEqual(report.errors, ())
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)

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

    def test_a_pack_only_log_of_a_broken_config_is_good(self) -> None:
        log = (
            "[2026-12-25 08:46:24,421] [INFO ]: Packing \"C:\\dev\\rota1\\temp\\myfirstmod\"...\n"
            "[2026-12-25 08:46:24,423] [INFO ]: Build Successful\n"
        ).encode("utf-8")
        report = build_report.addon_builder_report(log, pbo=PBO)
        self.assertEqual(report.errors, ())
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

    def test_the_packer_failed_remedy_is_the_generic_sentence(self) -> None:
        report = build_report.dayzmake_report(b"boom\n", pbo=PBO)
        self.assertEqual(report.cause, build_report.CAUSE_PACKER_FAILED)
        self.assertEqual(
            build_report.remediation(report),
            "AddonBuilder (dayzmake) could not pack this mod; its errors are in build_errors",
        )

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


if __name__ == "__main__":
    unittest.main()
