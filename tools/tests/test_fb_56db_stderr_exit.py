"""A daemon thread whose line blocks on a full stderr does not make the daemon abort at its exit.

fb-20261205-235628-56db. The default sink of the log of the daemon (daemon._log_sink) printed each line to
sys.stderr, and print holds the lock of the buffer under sys.stderr for as long as its write blocks. When stderr is a
pipe that is full and that nobody reads, a daemon thread that logs still holds that lock when the interpreter ends.
CPython flushes stderr at its end, waits 1 s for that lock, and then aborts: "Fatal Python error:
_enter_buffered_busy", 0xC0000409 on Windows, SIGABRT elsewhere. The daemon threads of the daemon that log are the one
that writes the line of its release drain, the run reaper and the input sampler.

Real: the sink that the daemon gets when its config names none, in a child interpreter whose stderr is a pipe that
the test does not read until the child has ended or LIMIT_S have passed; the reaper and the sampler as the daemon arms
them. Fake: the lifecycle that the reaper and the sampler call, which fails with a line longer than a pipe holds. The
line of the release drain is a closure of the daemon, so the child writes it as the daemon does: from a daemon thread of
its own, waited for DAEMON_EVENT_WRITE_BUDGET_S.
"""

from __future__ import annotations

import io
import os
import re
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
# How long the test waits for the child to end by itself, its stderr unread. Then the test reads it.
LIMIT_S = 10.0
# How long the child may take to import the daemon and get its thread into its write.
START_S = 60.0
# More than a pipe holds: the write of such a line blocks until somebody reads the pipe.
LINE_CHARS = 4 * 1024 * 1024

_CHILD = r'''
import os
import sys
import threading
import time
from types import SimpleNamespace

if os.name == "nt":
    import ctypes

    # No error-reporting dialog if this child aborts: SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX.
    ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)

from dayz_mcp import linux_compat

linux_compat.install()  # As python -m dayz_mcp does first: outside Windows, the Linux implementations. A no-op here.

from dayz_mcp import daemon

which, chars, marker = sys.argv[1], int(sys.argv[2]), sys.argv[3]
log = daemon._log_sink(SimpleNamespace())  # A config without a sink: the sink that the daemon gets.
in_its_write = threading.Event()


def line() -> str:
    in_its_write.set()
    return "x" * chars


class Lifecycle:
    def reap_dead_runs(self):
        raise RuntimeError(line())

    def record_input_sample(self, _sample):
        raise RuntimeError(line())


if which == "drain":
    thread = threading.Thread(target=lambda: log(line()), name="dayz-mcp-release-drain-log", daemon=True)
    thread.start()
    thread.join(daemon.DAEMON_EVENT_WRITE_BUDGET_S)
elif which == "reaper":
    daemon.install_run_reaper(Lifecycle(), interval_s=3600.0, log=log)
elif which == "sampler":
    daemon.install_input_sampler(Lifecycle(), SimpleNamespace(), interval_s=3600.0, log=log)
else:
    raise SystemExit("no such thread: " + which)
in_its_write.wait(60.0)
time.sleep(1.0)  # By now the thread is in its write, and it stays there: nobody reads the pipe.
with open(marker + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(os.path.abspath(daemon.__file__))
os.replace(marker + ".tmp", marker)
'''


def _shown(err: bytes) -> str:
    """What the child said on its stderr, with the runs of x of its line cut."""
    return re.sub(rb"x{64,}", b"x...", err).decode("utf-8", "replace")[-1500:]


class ADaemonThreadWhoseLineBlocksOnAFullStderr(unittest.TestCase):
    """The child ends by itself with 0, its stderr unread, while a daemon thread of it is still in a write to it."""

    def ends_with_0(self, which: str) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        marker = os.path.join(folder.name, "measured")
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", _CHILD, which, str(LINE_CHARS), marker],
            cwd=str(_TOOLS_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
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
            _out, err = child.communicate(timeout=LIMIT_S)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=LIMIT_S)
        code = child.returncode
        self.assertTrue(ready, f"the child did not get its {which} thread into its write: {_shown(err)}")
        assert_same_checkout(__file__, Path(marker).read_text(encoding="utf-8"))
        fatal = "Fatal Python error" in _shown(err)
        self.assertEqual(
            (ended_unread, code, fatal),
            (True, 0, False),
            f"{which}: ended by itself with its stderr unread: {ended_unread}; "
            f"exit code {code} (0x{code & 0xFFFFFFFF:08X}); its stderr: {_shown(err)}",
        )

    def test_the_line_of_the_release_drain(self) -> None:
        self.ends_with_0("drain")

    def test_the_run_reaper(self) -> None:
        self.ends_with_0("reaper")

    def test_the_input_sampler(self) -> None:
        self.ends_with_0("sampler")


_SAME_BYTES = r'''
import sys
from types import SimpleNamespace

from dayz_mcp import linux_compat

linux_compat.install()

from dayz_mcp import daemon

daemon._log_sink(SimpleNamespace())(sys.argv[1])
print(sys.argv[1], file=sys.stderr, flush=True)
'''


class _Raw:
    """A raw file under a buffer that takes at most ``part`` bytes a call, or none: ``full``, as one that does not
    block and is full."""

    def __init__(self, part: int, *, full: bool = False) -> None:
        self.part = part
        self.full = full
        self.taken = bytearray()
        self.calls = 0

    def write(self, data: memoryview) -> int | None:
        self.calls += 1
        if self.full:
            return None
        taken = bytes(data[: self.part])
        self.taken += taken
        return len(taken)


def _stderr_over(raw: _Raw) -> SimpleNamespace:
    return SimpleNamespace(buffer=SimpleNamespace(raw=raw), encoding="utf-8", errors="strict")


class TheDefaultSinkOfTheLog(unittest.TestCase):
    """What the line is when it does not go through print: the same bytes, all of them, and never a wait for a raw
    file that does not block."""

    def test_writes_the_bytes_that_print_writes(self) -> None:
        """A child writes one line with the sink of the daemon and then with print, to its stderr: a pipe that the test
        reads. The line has a newline inside, a letter that the encoding of the pipe may have and one that it may not."""
        line = "first\nsecond é → end"
        child = subprocess.run(
            [sys.executable, "-B", "-c", _SAME_BYTES, line],
            cwd=str(_TOOLS_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=START_S,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        half = len(child.stderr) // 2
        by_the_sink, by_print = child.stderr[:half], child.stderr[half:]
        self.assertEqual(by_the_sink, by_print, "the sink did not write what print writes")
        self.assertEqual(by_the_sink.count(os.linesep.encode("ascii")), 2, by_the_sink)
        self.assertTrue(by_the_sink.endswith(os.linesep.encode("ascii")), by_the_sink)

    def test_writes_all_of_a_line_that_its_raw_file_takes_in_parts(self) -> None:
        raw = _Raw(3)
        with patch.object(sys, "stderr", _stderr_over(raw)):
            daemon._write_log_line("a line é")
        expected = ("a line é" + os.linesep).encode("utf-8")
        self.assertEqual(bytes(raw.taken), expected)
        self.assertEqual(raw.calls, -(-len(expected) // 3))

    def test_does_not_wait_for_a_raw_file_that_does_not_block_and_is_full(self) -> None:
        raw = _Raw(3, full=True)
        with patch.object(sys, "stderr", _stderr_over(raw)):
            daemon._write_log_line("a line")
        self.assertEqual((bytes(raw.taken), raw.calls), (b"", 1))

    def test_prints_to_a_stderr_with_no_raw_file(self) -> None:
        stream = io.StringIO()
        with patch.object(sys, "stderr", stream):
            daemon._log_sink(SimpleNamespace())("a line")
        self.assertEqual(stream.getvalue(), "a line\n")


if __name__ == "__main__":
    unittest.main()
