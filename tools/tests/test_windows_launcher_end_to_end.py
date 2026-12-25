"""The joined Windows Python launcher, proven together (Windows only).

In one temporary profile (LOCALAPPDATA, USERPROFILE, TEMP) and against a
made-up Steam folder:

1. ``setup``'s own functions write the launcher policy and the first project
   and install the launcher bundle (``windows_launcher.install`` is real).
2. ``dayz_test_run``'s real path starts a run with ``build=True,
   mode="server"``: the bundle's sealed worker, the relay, the host, a test
   ``AddonBuilder.exe`` that really packs through a child process, and a real
   lifecycle child. The lifecycle child talks over HTTP to a small test daemon
   described by the accredited policy (executable, arguments, folder, port,
   key file), so the real peer check of ``accredited_daemon_transport`` runs.

Nothing real is touched: the profile, the Steam folder, the interpreter,
the launcher registry path and the test daemon all live under the temporary
directory.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tests._tiers import slow_test

WINDOWS = os.name == "nt"

if WINDOWS:
    import install_mcp
    import mcp_capture
    from dayz_mcp import (
        control_client,
        daemon_policy_contract,
        dayz_test_tool,
        launcher_registry,
        native_launcher_transaction,
        setup_cmd,
        steam_preflight,
        windows_launcher,
    )
    from dayz_mcp.server_cli import reset_instance_context_for_tests
    from tests import windows_launcher_helpers as helpers
    from tests.pe_helpers import write_fake_x64_pe

TOOLS = Path(__file__).resolve().parent.parent
REPO = TOOLS.parent


_DAEMON_PROGRAM = r'''
"""A small test daemon: the lifecycle and session routes dayz_test_run uses.

It answers the in-process ControlClient and the lifecycle children the same
way, over HTTP on 127.0.0.1, behind the peer check of
accredited_daemon_transport (its own process image, command line and folder
are the ones the accredited policy names).
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

LOG = os.environ.get("DAYZ_TEST_DAEMON_LOG")


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.runs = {}
        self.ticket = None
        self.operation_id = None
        self.lease_token = "lease-token-e2e"
        self.lease_id = "lease-id-e2e"
        self.released = False

    def note(self, path, body):
        if not LOG:
            return
        entry = {"path": path, "body": body, "pid": os.getpid()}
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")


STATE = State()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *arguments):
        pass

    def _reply(self, status, body):
        raw = canonical(body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if urlsplit(self.path).path == "/health":
            self._reply(200, {"ok": True})
        else:
            self._reply(404, {"error": "not_found"})

    def do_POST(self):
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        STATE.note(path, body)
        if path == "/session/enqueue":
            with STATE.lock:
                STATE.ticket = "ticket-e2e"
                STATE.operation_id = body.get("operation_id")
                STATE.released = False
            self._reply(200, {
                "status": "queued",
                "ticket": STATE.ticket,
                "operation_id": STATE.operation_id,
                "position": 0,
            })
        elif path == "/session/wait":
            self._reply(200, {
                "status": "active",
                "ticket": body.get("ticket"),
                "operation_id": STATE.operation_id,
                "lease_token": STATE.lease_token,
                "lease_id": STATE.lease_id,
                "position": 0,
            })
        elif path == "/session/status":
            with STATE.lock:
                released = STATE.released
            own = (
                {"state": "none"}
                if released
                else {"state": "active", "lease_id": STATE.lease_id, "position": 1}
            )
            self._reply(200, {
                "self": own,
                "daemon_generation": "gen-e2e",
                "pending_commands": 0,
                "audit_fault": None,
                "lifecycle_recovery_fault": None,
                "cleanup_degraded": [],
            })
        elif path == "/session/heartbeat":
            self._reply(200, {"ok": True, "lease_id": STATE.lease_id})
        elif path == "/session/release":
            with STATE.lock:
                STATE.released = True
            self._reply(200, {"ok": True, "status": "released"})
        elif path == "/session/cancel-operation":
            self._reply(200, {"cancelled": True, "operation_id": body.get("operation_id")})
        elif path == "/lifecycle/focus":
            self._reply(200, {"ok": True, "mode": body.get("mode")})
        elif path == "/lifecycle/start":
            envelope = body.get("request") or {}
            phase = envelope.get("start_phase")
            spawn = envelope.get("spawn_request") or {}
            run_id = spawn.get("new_run_id")
            with STATE.lock:
                row = STATE.runs.setdefault(
                    run_id, {"run_id": run_id, "state": "STARTING", "processes": []}
                )
                if phase == "reserve":
                    row.update({"state": "STARTING", "starting_phase": "reserved"})
                    answer = {
                        "ok": True,
                        "run_id": run_id,
                        "state": "STARTING",
                        "starting_phase": "reserved",
                        "starting_remaining_s": 200.0,
                    }
                else:
                    row.update({
                        "state": "RUNNING",
                        "processes": [{"role": "server", "pid": os.getpid()}],
                    })
                    answer = {
                        "ok": True,
                        "run_id": run_id,
                        "state": "RUNNING",
                        "starting_remaining_s": 200.0,
                    }
            self._reply(200, answer)
        elif path == "/lifecycle/ack":
            run_id = body.get("run_id")
            with STATE.lock:
                row = STATE.runs.get(run_id)
                if row is not None:
                    row["launch_acknowledged"] = True
            self._reply(200, {"ok": True, "run_id": run_id, "state": "RUNNING"})
        elif path == "/lifecycle/status":
            run_id = body.get("run_id")
            with STATE.lock:
                rows = [
                    dict(row)
                    for row in STATE.runs.values()
                    if run_id is None or row["run_id"] == run_id
                ]
            self._reply(200, {"ok": True, "runs": rows})
        elif path == "/lifecycle/stop":
            run_id = body.get("run_id")
            with STATE.lock:
                row = STATE.runs.get(run_id)
                if row is not None:
                    row.update({"state": "EXITED", "processes": []})
            self._reply(200, {"ok": True, "run_id": run_id, "state": "EXITED"})
        else:
            self._reply(404, {"error": "not_found"})


def main():
    port = None
    for index, argument in enumerate(sys.argv):
        if argument == "--port" and index + 1 < len(sys.argv):
            port = int(sys.argv[index + 1])
    if port is None:
        return 2
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


_ADDON_PROGRAM = r'''
import json
import sys
import time
from pathlib import Path


def main():
    here = Path(__file__).resolve().parent
    behavior = json.loads((here / "addon.json").read_text(encoding="utf-8"))
    arguments = list(sys.argv[1:])
    target = None
    prefix = None
    temp = None
    for argument in arguments:
        if argument.startswith("-prefix="):
            prefix = argument.split("=", 1)[1]
        elif argument.startswith("-temp="):
            temp = Path(argument.split("=", 1)[1])
        elif argument in ("-clear", "-packonly"):
            continue
        elif target is None:
            target = Path(argument)
    if temp is not None:
        temp.mkdir(parents=True, exist_ok=True)
    sleep = float(behavior.get("sleep", 0))
    if sleep:
        time.sleep(sleep)
    pbo_name = behavior.get("pbo_name", prefix)
    pbo = None if target is None or pbo_name is None else target / (pbo_name + ".pbo")
    if pbo is not None:
        target.mkdir(parents=True, exist_ok=True)
        pbo.write_bytes(b"PBO" * int(behavior.get("size", 4)))
    return int(behavior.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for_port(port: int, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(("127.0.0.1", port))
            except OSError:
                time.sleep(0.05)
                continue
            probe.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            if b"200" in probe.recv(512):
                return
        time.sleep(0.05)
    raise AssertionError("the test daemon did not start listening")


@slow_test
@unittest.skipUnless(WINDOWS, "the Windows Python launcher end to end")
class WindowsLauncherEndToEndTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(os.path.realpath(self.temporary.name))
        self.local_appdata = self.base / "profile" / "LocalAppData"
        self.home = self.base / "profile" / "home"
        self.temp = self.base / "profile" / "temp"
        for folder in (self.local_appdata, self.home, self.temp):
            folder.mkdir(parents=True)
        self.state = self.local_appdata / "DayZ_MCP"

        pbo = b"workshop-pbo"
        self.steam = helpers.make_fake_steam(
            self.base / "steamroot", pbo=pbo, item_id=setup_cmd.WORKSHOP_ITEM_ID
        )
        # The test AddonBuilder.exe packs for real through a child process.
        self._install_fake_addon_builder(self.steam.tools)
        self.claude_exe = helpers.write_cli_stub(self.base / "claude.exe")
        self.codex_exe = helpers.write_cli_stub(self.base / "codex.exe")
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        (self.venv_root / "pyvenv.cfg").write_text("home = C:\\Python\n", encoding="utf-8")
        write_fake_x64_pe(self.venv_root / "Scripts" / "python.exe")
        self.wheel_version = self.base / "wheel_VERSION.json"
        self.wheel_version.write_bytes(self.steam.version)
        self.launcher_registry = self.base / "absent" / "approved-launchers.json"
        self.daemon_log = self.base / "daemon.jsonl"

        environ = {
            "LOCALAPPDATA": str(self.local_appdata),
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "TMPDIR": str(self.temp),
            "DAYZ_TOOLS_PATH": str(self.steam.tools),
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "PATH": os.environ.get("PATH", ""),
            "DAYZ_TEST_DAEMON_LOG": str(self.daemon_log),
        }
        self.env_patch = mock.patch.dict(os.environ, environ, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        cached_tempdir = tempfile.tempdir
        tempfile.tempdir = str(self.temp)
        self.addCleanup(setattr, tempfile, "tempdir", cached_tempdir)
        self.addCleanup(reset_instance_context_for_tests)

        self.runner = helpers.console_runner()
        self.register_calls: list[object] = []
        self._patches = [
            mock.patch.object(
                setup_cmd, "installed_venv_root", return_value=self.venv_root
            ),
            mock.patch.object(
                setup_cmd, "_wheel_version_path", return_value=self.wheel_version
            ),
            mock.patch.object(
                setup_cmd, "_windows_known_profile", return_value=self.home
            ),
            mock.patch.object(
                setup_cmd, "_in_packaged_process", return_value=False
            ),
            mock.patch.object(
                install_mcp, "register_transaction", side_effect=self._record_register
            ),
            mock.patch.object(
                launcher_registry, "_CANONICAL_REGISTRY", self.launcher_registry
            ),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.daemon: subprocess.Popen[bytes] | None = None
        self.addCleanup(self._stop_daemon)

    # ---------------------------------------------------------------- setup

    def _record_register(self, provider: object, desired: object, **kwargs: object) -> None:
        self.register_calls.append(desired)

    def _install_fake_addon_builder(self, tools: Path) -> None:
        builder = tools / "Bin" / "AddonBuilder"
        base = Path(sys.base_prefix)
        dll_name = "python%d%d.dll" % (sys.version_info.major, sys.version_info.minor)
        source = base / "python.exe"
        if not source.is_file():
            source = Path(getattr(sys, "_base_executable", "") or sys.executable)
        shutil.copyfile(source, builder / "AddonBuilder.exe")
        shutil.copyfile(base / dll_name, builder / dll_name)
        for name in ("vcruntime140.dll", "vcruntime140_1.dll"):
            if (base / name).is_file():
                shutil.copyfile(base / name, builder / name)
        (builder / (Path(dll_name).stem + "._pth")).write_text(
            str(base / "Lib") + "\n" + str(base / "DLLs") + "\n", encoding="utf-8"
        )

    def _run_setup(self) -> dict[str, object]:
        buffer = io.StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(buffer):
            code = setup_cmd.main(
                [
                    "--json",
                    "--steam",
                    str(self.steam.steam),
                    "--claude-exe",
                    str(self.claude_exe),
                    "--codex-exe",
                    str(self.codex_exe),
                ],
                runner=self.runner,  # type: ignore[arg-type]
                registry=lambda hive, subkey, value: None,
                token_factory=lambda: "test-key-123",
            )
        text = buffer.getvalue()
        self.assertEqual(code, 0, text)
        return json.loads(text)

    # ---------------------------------------------------------------- daemon

    def _start_daemon(self) -> object:
        port = _free_port()
        server_root = self.base / "test-daemon"
        package = server_root / "dayz_mcp"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "__main__.py").write_text(_DAEMON_PROGRAM, encoding="utf-8")
        python = str(Path(getattr(sys, "_base_executable", "") or sys.executable).resolve(strict=True))
        keyfile = str(self.state / "dayz_mcp.key")
        argv = [
            python,
            "-m",
            "dayz_mcp",
            "--daemon",
            "--port",
            str(port),
            "--keyfile",
            keyfile,
        ]
        child_env = {
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "DAYZ_TEST_DAEMON_LOG": str(self.daemon_log),
        }
        self.daemon = subprocess.Popen(
            argv,
            cwd=str(server_root),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_for_port(port, 20.0)
        payload = daemon_policy_contract.authority_payload(
            kind="normal",
            host="127.0.0.1",
            port=port,
            keyfile=keyfile,
            native_executable=python,
            argv=tuple(argv),
            cwd=str(server_root),
            security_build_id=None,
        )
        policy = daemon_policy_contract.AccreditedDaemonPolicy(
            kind="normal",
            host="127.0.0.1",
            port=port,
            keyfile=keyfile,
            native_executable=python,
            argv=tuple(argv),
            cwd=str(server_root),
            security_build_id=None,
            authority_sha256=daemon_policy_contract.authority_sha256(**payload),
        )
        return policy

    def _stop_daemon(self) -> None:
        child = self.daemon
        self.daemon = None
        if child is None or child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    def _daemon_entries(self) -> list[dict[str, object]]:
        if not self.daemon_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.daemon_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # ---------------------------------------------------------------- the run

    def test_setup_then_a_real_dayz_test_run_builds_and_starts_the_server(self) -> None:
        report = self._run_setup()
        self.assertTrue(report["ok"], report)
        outcome = report["dayz_test_run"]
        self.assertTrue(outcome["ready"], outcome)
        self.assertEqual(
            outcome["launcher"], {"kind": "python", "ok": True, "projects": ["MyFirstMod"]}
        )
        self.assertEqual(outcome["policy"]["state"], "written")
        self.assertEqual(len(self.register_calls), 1)

        source = self.home / "DayZ_MCP" / "projects" / "MyFirstMod"
        script = source / "scripts" / "5_Mission" / "MyFirstMod.c"
        self.assertTrue(script.is_file())
        script_text = script.read_text(encoding="utf-8")
        self.assertIn("[MyFirstMod] loaded", script_text)
        # What a new modder copies: the function closes with `}`, the class keeps `};`.
        self.assertTrue(script_text.endswith("\t}\n};\n"), script_text)
        self.assertEqual(script_text.count("};"), 1)
        # The test AddonBuilder packs this source: its program and settings
        # travel with the source, as a real project's content does.
        (source / "__main__.py").write_text(_ADDON_PROGRAM, encoding="utf-8")
        (source / "addon.json").write_text(
            json.dumps({"pbo": "create", "pbo_name": "MyFirstMod", "size": 4}),
            encoding="utf-8",
        )
        self.assertTrue((self.state / "windows-launchers" / "dayz-test-v1" / "app.pyz").is_file())

        policy = self._start_daemon()
        identity = control_client.ControlIdentity(
            platform="claude",
            pid=os.getpid(),
            ppid=os.getppid(),
            started_at_utc="2026-12-24T00:00:00.000000Z",
            session_id=str(uuid.uuid4()),
            task_label="launcher-end-to-end",
        )
        runtime = control_client.ControlClient(policy=policy, identity=identity)
        setattr(runtime, "daemon_policy", policy)
        setattr(runtime, "_control", runtime)

        with (
            mock.patch.object(
                dayz_test_tool,
                "evaluate_steam_session",
                return_value=steam_preflight.SteamSessionResult(
                    error_code=None,
                    steam_registered_pid=1,
                    steam_live_pids=(1,),
                    remediation=steam_preflight.REMEDIATION,
                ),
            ),
            mock.patch.object(
                dayz_test_tool,
                "evaluate_prerun_desktop",
                return_value=mcp_capture.PrerunDesktopResult(
                    error_code=None,
                    desktop="unlocked",
                    mean_brightness=80.0,
                    nonblack_ratio=0.9,
                    waited_s=0.01,
                    remediation="",
                ),
            ),
            mock.patch.object(
                dayz_test_tool,
                "preflight_vpp_request",
                return_value=native_launcher_transaction.VppPreflightResult(
                    error_code=None,
                    missing=(),
                    warnings=(),
                    hint=native_launcher_transaction.VPP_PREFLIGHT_HINT,
                ),
            ),
            mock.patch.object(dayz_test_tool, "_SERVER_BOOT_MAX_WAIT_S", 0.0),
        ):
            result = asyncio.run(
                dayz_test_tool.execute_dayz_test_run(
                    runtime,  # type: ignore[arg-type]
                    project="MyFirstMod",
                    mode="server",
                    build=True,
                )
            )

        self.assertEqual(result["status"], "succeeded", result)
        self.assertIsNone(result["error_code"], result)
        self.assertEqual(result["project"], "MyFirstMod")
        self.assertEqual(result["mode"], "server")
        self.assertIsInstance(result["run_id"], str)
        self.assertTrue(result["build_completed"])
        self.assertTrue(result["server_alive"], result)

        pbo = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod" / "Addons" / "MyFirstMod.pbo"
        self.assertTrue(pbo.is_file())
        self.assertEqual(pbo.read_bytes(), b"PBO" * 4)

        entries = self._daemon_entries()
        paths = [entry["path"] for entry in entries]
        self.assertIn("/session/enqueue", paths)
        self.assertIn("/session/wait", paths)
        self.assertIn("/session/release", paths)
        starts = [entry["body"] for entry in entries if entry["path"] == "/lifecycle/start"]
        phases = {
            body["request"]["start_phase"]: body["request"]["spawn_request"]
            for body in starts
        }
        self.assertEqual(sorted(phases), ["commit", "reserve"])
        self.assertEqual(phases["reserve"]["new_run_id"], result["run_id"])
        self.assertEqual(phases["commit"]["new_run_id"], result["run_id"])
        server_argv = phases["commit"]["argv"]
        self.assertTrue(server_argv[0] == str(self.steam.dayz_diag), server_argv)
        self.assertEqual(
            phases["commit"]["label"], "@MyFirstMod server"
        )
        mods = next(argument for argument in server_argv if argument.startswith("-mod="))
        listed = [Path(item) for item in mods.split("=", 1)[1].split(";")]
        bridge = self.home / "DayZ_MCP" / "mods" / "@DayZ_MCP"
        project = self.home / "DayZ_MCP" / "mods" / "@MyFirstMod"
        self.assertEqual(
            sorted(os.path.normcase(str(item)) for item in listed),
            sorted(os.path.normcase(str(item)) for item in (bridge, project)),
        )
        self.assertIn("/lifecycle/ack", paths)
        self.assertIn("/lifecycle/status", paths)
        self.assertIn("/lifecycle/focus", paths)

        shared = self.local_appdata / "DayZ_MCP_shared" / "build-locks"
        self.assertTrue(shared.is_dir(), shared)
        self.assertTrue(list(shared.glob("*.lock")), "the build locks are kept in the temporary profile")

    # ---------------------------------------------------------------- helpers


if __name__ == "__main__":
    unittest.main()
