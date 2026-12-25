"""A free loopback port for a test that starts its server later."""

from __future__ import annotations

import os
import random
import socket

# Below the ports that Windows (from 49152) and Linux (from 32768) hand out.
_PORTS = range(10000, 32000)
_given: set[int] = set()


def free_port() -> int:
    """A port that no socket of this machine has now, a different one each time.

    Not the port of bind(("127.0.0.1", 0)): the system hands that one out
    again. Another process can get it before the test's server starts, and a
    client that polls it before then can get it as its own source port. It
    connects to itself and reads its own request as the answer
    (BadStatusLine: GET /status...).
    """
    while True:
        port = random.SystemRandom().choice(_PORTS)
        if port in _given:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if os.name == "nt":
                # Without it Windows lets this bind share a port in use.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(("", port))
            except OSError:
                continue
        _given.add(port)
        return port
