"""The sink of the log fills the page that its flush of a part of a line leaves half full.

fb-20261208-014632-b478. Round 2 of the review of #516 (ficha 56db): the default sink of the log of the daemon
(daemon._write_log_line) sends the part of a line that another writer left in stderr with a flush, and then the
line to the raw file under the buffer of stderr: two writes where print made one. On Linux a pipe holds pages, and a
write that does not fit in what is left of the last one starts another, so the two writes can take a page more than
the one write of print. With every slot of the pipe taken, what stdout or stderr still hold when the process ends
wait for a reader, and the process does not end by itself: measured with a pipe of two pages, a part of a line and a
line of 4095 bytes, "ended by itself unread False", where main (print) and round 1 end.

The bytes of the part are inside the buffers of the text layer and of the buffer under it. Their only way out is
their flush, which writes them while it holds the lock of the buffer (print holds it while a write blocks: the #516
defect), and they cannot be read: tell() is ESPIPE on a pipe and does not count what the text layer holds on a file,
getsizeof does not change with what they hold, and no attribute names it. So the part and the line in ONE write are
not available. What the single write left is the page layout, and that is what this module measures: the sink
completes the page the flush left half full with the first bytes of the line, and writes the rest from a page
boundary, which is the layout a single write of the part and the line leaves.

Real: a pipe of N pages that the test does not read until the child has ended or LIMIT_S have passed, and a
recording raw file on the write end of a pipe. Fake: nothing but the config of the daemon, which has no sink.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from dayz_mcp import daemon
from tests._tree_identity import assert_same_checkout

_TOOLS_DIR = Path(__file__).resolve().parents[1]
# How long the test waits for the child to end by itself, its pipe unread. Then the test reads it.
LIMIT_S = 10.0
# How long the child may take to import the daemon and get its thread into its write.
START_S = 60.0
# The line of the probe: 4095 bytes with its newline, one byte short of a page.
LINE_CHARS = 4094
# More than one page: the line cannot fit in what the part leaves of its page, carries on in the next one.
LONG_LINE_CHARS = 5000

_LINUX = sys.platform.startswith("linux")
# Linux rounds F_SETPIPE_SZ up to a power of two and refuses less than a page: 1031 is its value there.
_F_SETPIPE_SZ = 1031
_PAGE = os.sysconf("SC_PAGESIZE") if _LINUX else 0

_CHILD = r'''
import os
import sys
import threading
from types import SimpleNamespace

from dayz_mcp import linux_compat

linux_compat.install()  # As python -m dayz_mcp does first: outside Windows, the Linux implementations. A no-op here.

from dayz_mcp import daemon

chars, marker = int(sys.argv[1]), sys.argv[2]
part = sys.argv[3] if len(sys.argv) > 3 else ""
log = daemon._log_sink(SimpleNamespace())  # A config without a sink: the sink that the daemon gets.
if part:
    sys.stderr.write(part)  # No newline: it stays in the buffer of stderr until something flushes it.
sys.stdout.write("ok")  # In the buffer of stdout: it goes out when the interpreter ends, if the pipe takes it.
thread = threading.Thread(target=lambda: log("x" * chars), daemon=True)
thread.start()
thread.join()
with open(marker + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(os.path.abspath(daemon.__file__))
os.replace(marker + ".tmp", marker)
'''


def _read_all(descriptor: int, timeout_s: float = 30.0) -> bytes:
    """Everything the pipe gives, to its end, or what it gave in ``timeout_s``."""
    import select

    data = bytearray()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ready, _, _ = select.select([descriptor], [], [], 1.0)
        if ready:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            data += chunk
    return bytes(data)


@unittest.skipUnless(_LINUX, "the pages of a pipe and F_SETPIPE_SZ: Linux")
class ADaemonThreadOfALogLineOnAPipeThatNobodyReads(unittest.TestCase):
    """The child ends by itself with 0, its pipe unread, and what it wrote is the part and then the line."""

    def ends_by_itself(self, part: str, chars: int, pages: int) -> bytes:
        import fcntl  # Reached on Linux only: the class is skipped elsewhere.

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        marker = os.path.join(folder.name, "measured")
        read_end, write_end = os.pipe()
        fcntl.fcntl(write_end, _F_SETPIPE_SZ, pages * 4096)
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", _CHILD, str(chars), marker] + ([part] if part else []),
            cwd=str(_TOOLS_DIR),
            stdin=subprocess.DEVNULL,
            stdout=write_end,
            stderr=write_end,
        )
        os.close(write_end)
        try:
            started = time.monotonic()
            while not os.path.exists(marker) and child.poll() is None and time.monotonic() - started < START_S:
                time.sleep(0.05)
            ready = os.path.exists(marker)
            try:
                child.wait(LIMIT_S)
            except subprocess.TimeoutExpired:
                pass
            ended_unread = child.poll() is not None
            # From here on the test reads the pipe: a child that waits for a reader goes on.
            data = _read_all(read_end)
        finally:
            os.close(read_end)
            if child.poll() is None:
                child.kill()
        code = child.wait(LIMIT_S)
        self.assertTrue(ready, "the child did not get its thread into its write")
        assert_same_checkout(__file__, Path(marker).read_text(encoding="utf-8"))
        self.assertEqual(
            (ended_unread, code),
            (True, 0),
            f"a part {part!r} and a line of {chars}: ended by itself with its pipe unread: {ended_unread}; "
            f"exit code {code}; {len(data)} bytes read: {data[:80]!r}",
        )
        return data

    def test_the_line_after_a_part_of_a_line_fills_the_page_of_the_part(self) -> None:
        """The probe of the ficha: two pages, "p " without its newline and a line of 4095 bytes. The part fills the
        first byte of the pipe and the line would start a page of its own; the sink completes the page of the part,
        and the two bytes of stdout go out at the end."""
        data = self.ends_by_itself("p ", LINE_CHARS, 2)
        self.assertTrue(
            data.startswith(b"p " + b"x" * LINE_CHARS + b"\n"),
            f"the part and then the line: {data[:64]!r}",
        )

    def test_the_line_after_a_part_of_a_page_and_a_half(self) -> None:
        data = self.ends_by_itself("a" * 3000, LONG_LINE_CHARS, 2)
        self.assertTrue(
            data.startswith(b"a" * 3000 + b"x" * LONG_LINE_CHARS + b"\n"),
            f"the part and then the line: {data[:64]!r}",
        )

    def test_the_line_with_nothing_pending(self) -> None:
        """The #516 case: nothing pending, and the line has the page of the pipe to itself."""
        self.ends_by_itself("", LINE_CHARS, 2)


class _RecordingRaw(io.RawIOBase):
    """A raw file on a pipe that notes the bytes each write took."""

    def __init__(self, descriptor: int) -> None:
        super().__init__()
        self._file = io.FileIO(descriptor, "wb", closefd=False)
        self.calls: list[bytes] = []

    def writable(self) -> bool:  # noqa: D102 - io.RawIOBase
        return True

    def fileno(self) -> int:  # noqa: D102 - io.RawIOBase
        return self._file.fileno()

    def write(self, data) -> int:  # type: ignore[override]  # noqa: D102 - io.RawIOBase
        taken = self._file.write(data)
        self.calls.append(bytes(data[:taken]))
        return taken


@unittest.skipUnless(_LINUX, "the pages of a pipe: Linux")
class TheWritesOfTheSinkToAPipe(unittest.TestCase):
    """What each write of the sink takes, on the write end of a pipe of its own."""

    def sink_on_a_pipe(self, part: str, line: str) -> tuple[list[bytes], bytes]:
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        raw = _RecordingRaw(write_end)
        stream = io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8", errors="strict")
        self.addCleanup(stream.detach)
        if part:
            stream.write(part)  # No newline: it stays in the buffers of the stream.
        with patch.multiple(sys, stderr=stream, __stderr__=stream):
            daemon._write_log_line(line)
        return list(raw.calls), _read_all(read_end, timeout_s=5.0)

    def test_completes_the_page_of_the_part_and_writes_the_rest_from_a_page_boundary(self) -> None:
        page = _PAGE
        line = "x" * LONG_LINE_CHARS
        calls, written = self.sink_on_a_pipe("p ", line)
        self.assertEqual(
            [len(call) for call in calls],
            [2, page - 2, LONG_LINE_CHARS + 1 - (page - 2)],
            "the part, the bytes that complete its page and the rest",
        )
        self.assertEqual(
            written, b"p " + line.encode("utf-8") + os.linesep.encode("ascii"), "in that order"
        )

    def test_writes_the_line_in_one_call_when_nothing_was_pending(self) -> None:
        line = "x" * LONG_LINE_CHARS
        calls, written = self.sink_on_a_pipe("", line)
        self.assertEqual([len(call) for call in calls], [LONG_LINE_CHARS + 1], "one write for the line")
        self.assertEqual(written, line.encode("utf-8") + os.linesep.encode("ascii"))

    def test_writes_the_line_in_one_call_when_the_part_fills_its_page(self) -> None:
        """A part of a whole page leaves nothing to fill: the line goes out from the next page, in one write."""
        page = _PAGE
        line = "x" * LONG_LINE_CHARS
        calls, written = self.sink_on_a_pipe("q" * page, line)
        self.assertEqual([len(call) for call in calls], [page, LONG_LINE_CHARS + 1], "the part, then the line")
        self.assertEqual(written, b"q" * page + line.encode("utf-8") + os.linesep.encode("ascii"))


class TheSinkOnARawFileThatIsNotAPipe(unittest.TestCase):
    """A stderr whose raw file is not a pipe says nothing about pages: the part goes out, and then the line."""

    def test_sends_the_part_of_a_line_first_and_then_the_line(self) -> None:
        class Recording(io.RawIOBase):
            def __init__(self) -> None:
                super().__init__()
                self._sink = io.BytesIO()
                self.calls: list[bytes] = []

            def writable(self) -> bool:
                return True

            def write(self, data) -> int:  # type: ignore[override]
                taken = self._sink.write(data)
                self.calls.append(bytes(data[:taken]))
                return taken

        raw = Recording()
        stream = io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8", errors="strict")
        self.addCleanup(stream.detach)
        stream.write("first part, ")
        with patch.multiple(sys, stderr=stream, __stderr__=stream):
            daemon._write_log_line("then the line")
        self.assertEqual(
            b"".join(raw.calls), b"first part, then the line" + os.linesep.encode("ascii"), "the part first"
        )
        self.assertEqual([len(call) for call in raw.calls], [12, len("then the line" + os.linesep)],
                         "the part, then the line")


if __name__ == "__main__":
    unittest.main()
