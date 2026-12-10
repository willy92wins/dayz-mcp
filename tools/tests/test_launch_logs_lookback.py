"""Offline regression for rewind markers on real temporary log files."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dayz_mcp import launch_logs, log_tail


class RewindRealFilesTest(unittest.TestCase):
    def test_offsets_and_truncation(self):
        with TemporaryDirectory() as directory:
            with patch.object(log_tail, "MAX_TAIL_BYTES", 6):
                self.check_cases(Path(directory) / "tail.rpt")

    def check_cases(self, path):
        cases = (
            (b"", 3, 0, False),
            (b"abcdefghi", 0, 9, False),
            (b"abcdefghi", 3, 10, True),  # legacy end+1 with no LF in the clip
            (b"abcde\nx\n", 1, 6, False),
            (b"abcde\nx\ny\n", 2, 6, False),  # exactly two complete lines
            (b"abcde\nx\ny\n", 3, 6, True),
            (b"abcde\nx\ny", 2, 6, False),
            (b"abc", 2, 0, False),
            (b"a\r\nb\r\n", 1, 3, False),
            (b"a\nb\nc\n", 1, 4, False),  # exercise the backward search
            (b"a\nb\nc\n", 2, 2, False),
            (b"a\nb\nc", 1, 4, False),  # unterminated trailing line counts as a line
            (b"q\na\nb\nc\n", 1, 6, False),  # file larger than clip, line found inside it
            (b"qqq\n\n\n\n\n", 1, 7, False),  # empty lines count as lines
            # LF just before the clip is not visible, so the first clipped line
            # is treated as partial (legacy quirk).
            (b"ab\ncd\nef\n", 2, 6, True),
        )
        for data, lookback, expected_offset, expected_lost in cases:
            with self.subTest(data=data, lookback=lookback):
                path.write_bytes(data)
                marker, lost = launch_logs._rewound_marker(str(path), lookback)
                self.assertEqual((marker.offset, lost), (expected_offset, expected_lost))
                self.assertEqual((marker.path, marker.size), (str(path), len(data)))
                with path.open("rb") as handle:
                    attached = launch_logs._marker_rewound_handle(handle, str(path), lookback)
                self.assertEqual(attached, marker)

    def test_offset_seams_on_clipped_and_long_files(self):
        seven_lf = b"old-part\na\nb\nc\nd\ne\nf\n"
        eight_lf_with_partial = seven_lf + b"g\npartial"
        long_file = b"line\r\n" * 220 + b"tail"
        cases = (
            (seven_lf, len(seven_lf) - 3, 2, 17, False),
            (seven_lf, len(seven_lf) - 3, 7, 9, True),
            (eight_lf_with_partial, len(eight_lf_with_partial) - 3, 2, 21, False),
            (eight_lf_with_partial, len(eight_lf_with_partial) - 3, 9, 9, True),
            (long_file, len(long_file) - 1, 199, 132, False),
            (long_file, len(long_file) - 1, 200, 126, False),
            (long_file, len(long_file) - 1, 201, 120, False),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "seam.rpt"
            for data, cap, lookback, offset, lost in cases:
                with self.subTest(cap=cap, lookback=lookback):
                    path.write_bytes(data)
                    with patch.object(log_tail, "MAX_TAIL_BYTES", cap):
                        marker, clipped = launch_logs._rewound_marker(str(path), lookback)
                        with path.open("rb") as handle:
                            held = launch_logs._marker_rewound_handle(handle, str(path), lookback)
                    self.assertEqual((marker.offset, clipped), (offset, lost))
                    self.assertEqual(held.offset, offset)
