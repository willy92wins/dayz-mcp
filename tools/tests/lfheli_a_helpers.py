"""Shared fixtures of the three LFHeli A test modules (adapters, hardening, hold).

The extracted lfheli.json adapter as data, a document builder, a temporary profile
run with its leased runtime double, and the outside-folder constants and 8.3
short-name reader of the containment tests.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace

LFHELI_TYPES = [
    "LFHeli_Placeholder",
    "LFHeli_OH1",
    "LFHeli_HH60G",
    "LFHeli_HH60G_V18",
    "LFHeli_OH1_W",
    "LFHeli_MH6",
    "LFHeli_MH6_Transport",
    "LFHeli_Gaviota",
]

# Extracted from willy92wins/LFHeli 0358a4c9 (V1, GA284). Only plain scalar
# members and getters: the m_Inputs axes are nested and stay out.
LFHELI = {
    "classes": ["LFHeli_Base"],
    "types": list(LFHELI_TYPES),
    "family": "aircraft",
    "fields": {
        "state": {
            "var": "m_State",
            "type": "int",
            "enum": {
                "PARKED": 0,
                "SPOOLING": 1,
                "GROUND_READY": 2,
                "FLIGHT": 3,
                "EMERGENCY_RECOVERY": 4,
                "CRASHED": 5,
                "SPIKE": 6,
            },
        },
        "rotor": {"var": "m_RotorSpin", "type": "float"},
        "collective": {"var": "m_CollectiveNet", "type": "float"},
        "collective_level": {"var": "m_CollectiveLevel", "type": "int"},
        "recover_active": {"var": "m_RecoverActiveNet", "type": "bool"},
        "engine_on_synced": {"getter": "LFHeliEngineOnSynced", "type": "bool"},
        "store_crashed": {"var": "m_StoreCrashed", "type": "bool"},
        "agl": {"getter": "LFHeliHudAGL", "type": "float"},
        "vertical_speed": {"getter": "LFHeliHudVerticalSpeed", "type": "float"},
        "heading_deg": {"getter": "LFHeliHudHeadingDeg", "type": "float"},
        "ground_speed_kmh": {"getter": "LFHeliHudGroundSpeedKmh", "type": "float"},
        "fuel_fraction": {"getter": "LFHeliHudFuelFraction", "type": "float"},
    },
    "controls": {},
    "profile_paths": {
        "read": ["LFHeli/crash/*.json", "LFHeli/*.json"],
        "write": ["LFHeli/force_crash", "LFHeli/crash/*.json"],
        "deny": ["LFHeli/crash/0_0_0_0.json"],
    },
    "log_tags": [
        "[LFHELI-CRASH]",
        "[LFHELI-STORE]",
        "[LFHELI-IGNITION]",
        "[LFHELI-BOOT]",
        "[LFHELI-TUNING]",
    ],
}


def _doc(**changes: object) -> dict:
    doc = copy.deepcopy(LFHELI)
    doc.update(changes)
    return doc


SESSION = "session-lfheli-a-0001"
LEASE = "lease-lfheli-a"


def _run(root: Path, *, owner: str = SESSION, lease: str = LEASE) -> dict:
    server_dir = root / "_server" / "profiles"
    client_dir = root / "_client" / "profiles"
    server_dir.mkdir(parents=True)
    client_dir.mkdir(parents=True)
    return {
        "run_id": "run-1",
        "state": "RUNNING",
        "owner_session": owner,
        "owner_lease_id": lease,
        "profiles": str(server_dir),
        "profiles_by_role": {"server": str(server_dir), "client": str(client_dir), "offline": str(client_dir)},
        "processes": [{"role": "server", "pid": 1}, {"role": "client", "pid": 2}],
    }


class _Runtime:
    """A leased caller with one owned run; ``state`` is the serving authority."""

    def __init__(self, run: dict, *, token: str | None = "tok", live: bool | None = False) -> None:
        self.identity = SimpleNamespace(session_id=SESSION)
        self.tool_lock = asyncio.Lock()
        self._control = SimpleNamespace(active_lease_token=token, active_lease_id=LEASE)
        self.runs = [run]
        self.beats: list[str] = []
        if live is not None:
            self.state = SimpleNamespace(live_profile=live)

    async def lifecycle_status(self) -> dict:
        return {"runs": list(self.runs)}

    async def session_heartbeat(self, token: str) -> dict:
        self.beats.append(token)
        return {"ok": True}

    async def call_bridge(self, *_args, **_kwargs):
        raise AssertionError("profile_file must not reach the bridge")


OUTSIDE_SECRET = '{"secret": 1}'
OUTSIDE_ORIGINAL = "OUTSIDE-ORIGINAL"


def _short_name(path: Path) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetShortPathNameW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(1024)
    if kernel32.GetShortPathNameW(str(path), buffer, 1024) == 0:
        return path.name
    return Path(buffer.value).name
