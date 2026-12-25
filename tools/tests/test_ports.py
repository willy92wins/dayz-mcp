"""tests._ports.free_port skips the ports it cannot give."""

from __future__ import annotations

import socket
import unittest
from unittest import mock

from tests import _ports


class FreePortTest(unittest.TestCase):
    def _next_after(self, port: int) -> tuple[int, int]:
        """What free_port answers when chance names port first, and the port it names next."""
        other = _ports.free_port()
        with (
            mock.patch.object(_ports, "_given", _ports._given - {other}),
            mock.patch.object(_ports.random, "SystemRandom") as chance,
        ):
            chance.return_value.choice.side_effect = [port, other]
            return _ports.free_port(), other

    def test_a_port_in_use_is_skipped(self) -> None:
        for address in ("127.0.0.1", ""):
            with self.subTest(address=address), socket.socket() as taken:
                taken.bind((address, 0))
                answer, other = self._next_after(taken.getsockname()[1])
                self.assertEqual(answer, other)

    def test_a_port_already_given_is_skipped(self) -> None:
        answer, other = self._next_after(_ports.free_port())
        self.assertEqual(answer, other)


if __name__ == "__main__":
    unittest.main()
