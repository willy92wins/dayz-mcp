"""CAJA-INFRA (2026-12-07): a UDP holder with a dead pid does not occupy the box.

The socket table listed ``udp 2994 pid 37548 name null`` while no ``DayZ*.exe``
was alive. The row read as an indeterminate scan, ten seconds of failed reads
ended the wait with ``{"box_turn": "unreadable", "exit": 70, "read":
"udp_holder"}`` and every lane behind it stayed queued over a free box.

A name that cannot be resolved is only indeterminate while its pid lives: a dead
pid cannot be an engine. A live pid, or a pid nobody can attribute, still
occupies (fail-closed).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TOOLS = Path(__file__).resolve().parents[1]
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from tests._tiers import slow_test
from dayz_mcp import box_turn
from tests.hang_guard_helpers import HANG_GUARD_S

A_DEAD_PID = 37548
A_LIVE_PID = os.getpid()


def _udp(*holders: dict) -> dict:
    return {"known": True, "holders": list(holders)}


class UdpScanTest(unittest.TestCase):
    """The rule itself, without a box and without the host."""

    def test_a_nameless_holder_with_a_dead_pid_is_ignored(self) -> None:
        snapshot = _udp({"port": 2994, "pid": A_DEAD_PID, "name": None})
        with patch.object(box_turn, "_pid_alive", return_value=False):
            self.assertEqual(box_turn._udp_scan(snapshot), (False, None))
            self.assertIsNone(box_turn._udp_reason(snapshot))

    def test_a_nameless_holder_with_a_live_pid_still_occupies(self) -> None:
        snapshot = _udp({"port": 2302, "pid": A_LIVE_PID, "name": None})
        with patch.object(box_turn, "_pid_alive", return_value=True):
            self.assertEqual(box_turn._udp_scan(snapshot), (False, "udp_holder"))
            self.assertEqual(box_turn._udp_reason(snapshot), "scan_unknown")

    def test_the_liveness_of_a_nameless_row_is_asked_for_its_pid(self) -> None:
        snapshot = _udp({"port": 2994, "pid": A_DEAD_PID, "name": None})
        with patch.object(box_turn, "_pid_alive", return_value=False) as alive:
            box_turn._udp_scan(snapshot)
        alive.assert_called_once_with(A_DEAD_PID)

    def test_an_unattributable_pid_is_not_ruled_out(self) -> None:
        # netstat can answer ``n/a``: nobody can be named and nothing can be
        # discarded, so it keeps occupying.
        snapshot = _udp({"port": 2994, "pid": None, "name": None})
        with patch.object(box_turn, "_pid_alive", side_effect=AssertionError("no pid to ask")):
            self.assertEqual(box_turn._udp_scan(snapshot), (False, "udp_holder"))

    def test_a_dayz_image_wins_over_a_stale_row(self) -> None:
        snapshot = _udp(
            {"port": 2994, "pid": A_DEAD_PID, "name": None},
            {"port": 2302, "pid": 4242, "name": "DayZDiag_x64.exe"},
        )
        with patch.object(box_turn, "_pid_alive", return_value=False):
            self.assertEqual(box_turn._udp_scan(snapshot), (True, None))
            self.assertEqual(box_turn._udp_reason(snapshot), "dayz")

    def test_a_named_holder_is_never_asked_whether_it_lives(self) -> None:
        snapshot = _udp({"port": 5353, "pid": A_DEAD_PID, "name": "svchost.exe"})
        with patch.object(box_turn, "_pid_alive", side_effect=AssertionError("named row")):
            self.assertEqual(box_turn._udp_scan(snapshot), (False, None))

    def test_a_table_that_is_not_known_is_still_a_failed_read(self) -> None:
        with patch.object(box_turn, "_pid_alive", side_effect=AssertionError("no rows")):
            self.assertEqual(box_turn._udp_scan({"known": False, "holders": []}), (False, "udp_ports"))


class AStaleRowDoesNotHoldTheBox(unittest.TestCase):
    """The wait end to end: the row is there on every read and the turn is given."""

    def setUp(self) -> None:
        self._saved = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "shared"
        self.root.mkdir()
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.root)

    def tearDown(self) -> None:
        if self._saved is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved
        self._tmp.cleanup()

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["DAYZ_MCP_SHARED_ROOT"] = str(self.root)
        return env

    def _spec(self, **extra: object) -> Path:
        body: dict[str, object] = {
            "scan": "inject",
            "reservation": str(self.root / "no-espera"),
        }
        body.update(extra)
        path = self.root / f"probes-{len(list(self.root.glob('probes-*.json')))}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def _run(self, spec: Path, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "tests.box_turn_driver", str(spec), *args],
            cwd=str(_TOOLS),
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=HANG_GUARD_S,
        )

    @staticmethod
    def _line(completed: subprocess.CompletedProcess) -> dict:
        text = (completed.stderr or "").strip().splitlines()
        if not text:
            raise AssertionError(completed.stderr)
        return json.loads(text[-1])

    @slow_test
    def test_a_row_whose_pid_is_gone_every_read_still_gives_the_turn(self) -> None:
        reads = self.root / "udp-reads.txt"
        completed = self._run(
            self._spec(udp_stale_reads=10_000, udp_reads_file=str(reads)),
            [
                "run",
                "--purpose",
                "caja-infra",
                "--wait-s",
                "60",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(7)",
            ],
        )
        self.assertEqual(completed.returncode, 7, completed.stderr)
        self.assertEqual(self._line(completed), {"box_turn": "ran", "exit": 7})
        # The first look gives the turn. After a failed one it reads the table again.
        self.assertEqual(reads.read_text(encoding="utf-8").splitlines(), ["read"])

    @slow_test
    def test_a_row_whose_pid_lives_every_read_still_ends_the_wait(self) -> None:
        completed = self._run(
            self._spec(udp_unnamed_reads=10_000),
            [
                "run",
                "--purpose",
                "caja-infra",
                "--wait-s",
                "20",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(7)",
            ],
        )
        self.assertEqual(completed.returncode, 70, completed.stderr)
        self.assertEqual(
            self._line(completed),
            {"box_turn": "unreadable", "exit": 70, "read": "udp_holder"},
        )


if __name__ == "__main__":
    unittest.main()
