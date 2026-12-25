"""Run several shards of the suite at the same time on one machine.

From tools/, as a file and not with -m:

    python -B tests/_shards_at_once.py <i>/<N> <processes>

Job <i> of <N> runs shards i, i + N, i + 2N... (<processes> of them) of the
N * <processes> shards of tests/_shard.py, so jobs 1 to N together run every
shard once. `1/1 4` is the whole suite on one machine, in four processes.

This file must not import the tests package, and -m would. Importing it points
LOCALAPPDATA and DAYZ_MCP_SHARED_ROOT at a folder of the importing process
(tests/__init__.py): the shards would inherit those folders and share them.

Each shard has its own temporary folder, and writes its output to a file next
to that folder. A pipe would stay open while any process that a test left
behind is alive, and reading it would wait for that process.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_ARGUMENTS = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*) ([1-9][0-9]*)")
_USAGE = "usage: python -B tests/_shards_at_once.py <i>/<N> <processes>"


def shard_numbers(index: int, count: int, processes: int) -> list[int]:
    """The shards job <index> of <count> runs: index, index + count, index + 2 * count..."""
    return [index + count * step for step in range(processes)]


def run_at_once(shards: list[str], command: list[str]) -> int:
    """Run command + [shard] for every shard at the same time. 0 when all exit 0, else 1."""
    printing = threading.Lock()
    # Only an exit code of 0 adds a shard: one that could not start stays out.
    passed: set[str] = set()

    def run(shard: str) -> None:
        name = f"shard-{shard.replace('/', '-')}-{os.getpid()}"
        # Not mkdtemp: its folder is private on recent Pythons, and what the
        # tests create inside would inherit that ACL.
        folder = Path(tempfile.gettempdir()) / name
        folder.mkdir()
        log = folder.with_name(name + ".log")
        env = dict(os.environ, TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder))
        started = time.monotonic()
        try:
            with open(log, "wb") as output:
                code = subprocess.call(
                    [*command, shard],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
            seconds = time.monotonic() - started
            with printing:
                print(f"===== shard {shard}: exit {code}, {seconds:.0f} s =====", flush=True)
                sys.stdout.buffer.write(log.read_bytes())
                sys.stdout.buffer.flush()
            if code == 0:
                passed.add(shard)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            with contextlib.suppress(OSError):
                log.unlink()

    threads = [threading.Thread(target=run, args=(shard,)) for shard in shards]
    for thread in threads:
        thread.start()
    # Ctrl+C reaches the shards too: wait for what each one wrote.
    with contextlib.suppress(KeyboardInterrupt):
        for thread in threads:
            thread.join()
    for thread in threads:
        thread.join()
    failed = [shard for shard in shards if shard not in passed]
    print("failed shards: " + ", ".join(failed) if failed else "all shards passed", flush=True)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    match = _ARGUMENTS.fullmatch(" ".join(sys.argv[1:] if argv is None else argv))
    if match is None or int(match[1]) > int(match[2]):
        print(_USAGE, file=sys.stderr)
        return 2
    index, count, processes = map(int, match.groups())
    shards = [
        f"{number}/{count * processes}"
        for number in shard_numbers(index, count, processes)
    ]
    return run_at_once(shards, [sys.executable, "-B", "-m", "tests._shard"])


if __name__ == "__main__":
    sys.exit(main())
