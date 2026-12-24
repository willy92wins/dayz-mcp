"""Files of the starter mod that setup writes for a person without one.

The smallest mod that shows it loaded: ``config.cpp`` with ``CfgPatches`` and
``CfgMods`` (one mission script module) and a script that prints
``[MyFirstMod] loaded`` when the server's mission starts. The format follows
``addon/config.cpp`` and ``addon/scripts/5_Mission/MissionServer.c``.
"""

from __future__ import annotations

STARTER_MOD = "MyFirstMod"
LOADED_MESSAGE = f"[{STARTER_MOD}] loaded"

_CONFIG = """class CfgPatches
{{
\tclass {mod}
\t{{
\t\tunits[] = {{}};
\t\tweapons[] = {{}};
\t\trequiredVersion = 0.1;
\t\trequiredAddons[] = {{"DZ_Data"}};
\t}};
}};

class CfgMods
{{
\tclass {mod}
\t{{
\t\tdir = "{mod}";
\t\tname = "{mod}";
\t\ttype = "mod";
\t\thideName = 1;
\t\thidePicture = 1;
\t\tdependencies[] = {{"World", "Mission"}};
\t\tclass defs
\t\t{{
\t\t\tclass missionScriptModule
\t\t\t{{
\t\t\t\tvalue = "";
\t\t\t\tfiles[] = {{"{mod}/scripts/5_Mission"}};
\t\t\t}};
\t\t}};
\t}};
}};
"""

_SCRIPT = """modded class MissionServer
{{
\toverride void OnMissionStart()
\t{{
\t\tsuper.OnMissionStart();
\t\tPrint("{message}");
\t}}
}};
"""


def config_bytes(mod: str) -> bytes:
    return _CONFIG.format(mod=mod).encode("utf-8")


def script_bytes(mod: str) -> bytes:
    return _SCRIPT.format(message=f"[{mod}] loaded").encode("utf-8")


def files(mod: str) -> dict[str, bytes]:
    """Relative path under the project folder -> bytes of the starter mod."""
    return {
        "config.cpp": config_bytes(mod),
        f"scripts/5_Mission/{mod}.c": script_bytes(mod),
    }
