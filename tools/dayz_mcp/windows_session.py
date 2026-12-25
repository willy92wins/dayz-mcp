"""Whether this process runs in Windows session 0, where there is no desktop.

An SSH logon, a service and a scheduled task that runs whether or not a user
is logged on all get session 0. An interactive desktop lives in another
session, so a capture or a client started here sees no window.
"""

from __future__ import annotations

import os
import sys


def _process_session_id() -> int | None:
    """The Windows session of this process, or None when it cannot be read."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        session = ctypes.c_uint(0xFFFFFFFF)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel32.ProcessIdToSessionId
        query.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
        query.restype = ctypes.c_int
        if not query(int(os.getpid()), ctypes.byref(session)):
            return None
        return int(session.value)
    except Exception:
        return None


def in_service_session() -> bool:
    """True in session 0; False in another session, off Windows, or on error."""
    return _process_session_id() == 0
