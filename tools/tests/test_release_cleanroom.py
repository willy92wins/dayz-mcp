"""Offline contract for tools/release/cleanroom.py.

The clean-room install check reproduces a fresh-user install of the published
dayz-mcp release against a throwaway profile root. These tests run with a fake
subprocess runner (no network, no uv, no Python download): they pin profile
isolation, the abort when a config path lands outside --root, detection of a
touched real Claude/Codex config, secret redaction in the report, the Steam
fixture shape, and exit 2 with the first failed step.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from collections.abc import Callable
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
RELEASE_DIR = TOOLS_DIR / "release"
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

import cleanroom  # noqa: E402


VERSION = "1.6"
PBO_BYTES = b"\x00DayZ_MCP cleanroom fixture PBO\xff"
WHEEL_BYTES = b"synthetic cleanroom wheel bytes\n"
OTHER_REQUIREMENT_LINES = (
    "# pinned dependencies\n"
    "annotated-types==0.8.0 \\\n"
    "    --hash=sha256:13b2beaad985e05e2d6407ee4c4f35590b11f8d693a258a561055cac8f64cab7\n"
)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wheel_name(version: str = VERSION) -> str:
    return f"dayz_mcp_tools-{version}-py3-none-any.whl"


def published_wheel_url(version: str = VERSION) -> str:
    return (
        f"https://github.com/{cleanroom.GITHUB_REPOSITORY}/releases/download/"
        f"v{version}/{wheel_name(version)}"
    )


def wheel_requirement_line(version: str = VERSION) -> str:
    return (
        f"dayz-mcp-tools @ {published_wheel_url(version)} "
        f"--hash=sha256:{sha256_hex(WHEEL_BYTES)}\n"
    )


def make_assets(directory: Path, version: str = VERSION) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    version_payload = {
        "bridge_version": "13",
        "built_utc": "2026-11-27T23:53:43Z",
        "git_sha": "52bbd29c718e5c98120bcdae16250572bffb4885",
        "pbo_sha256": sha256_hex(PBO_BYTES),
        "version": version,
    }
    version_bytes = (json.dumps(version_payload, indent=2) + "\n").encode("utf-8")
    (directory / "VERSION.json").write_bytes(version_bytes)
    (directory / wheel_name(version)).write_bytes(WHEEL_BYTES)
    (directory / "dayz-mcp-requirements.txt").write_text(
        OTHER_REQUIREMENT_LINES + wheel_requirement_line(version),
        encoding="utf-8",
    )
    addon = directory / f"DayZ_MCP-v{version}-addon.zip"
    with zipfile.ZipFile(addon, "w") as archive:
        archive.writestr("@DayZ_MCP/Addons/DayZ_MCP.pbo", PBO_BYTES)
        archive.writestr(
            "@DayZ_MCP/Addons/DayZ_MCP.pbo.DayZ_MCP.bisign", b"bisign"
        )
        archive.writestr("@DayZ_MCP/Keys/DayZ_MCP.bikey", b"bikey")
        archive.writestr("@DayZ_MCP/mod.cpp", b'name = "DayZ-MCP";\n')
        archive.writestr("@DayZ_MCP/VERSION.json", version_bytes)
    requirements_digest = sha256_hex((directory / "dayz-mcp-requirements.txt").read_bytes())
    sums = [
        f"{sha256_hex(PBO_BYTES)}  DayZ_MCP.pbo",
        f"{sha256_hex(addon.read_bytes())}  {addon.name}",
        f"{sha256_hex(version_bytes)}  VERSION.json",
        f"{sha256_hex(WHEEL_BYTES)}  dayz_mcp_tools-{version}-py3-none-any.whl",
        f"{requirements_digest}  dayz-mcp-requirements.txt",
    ]
    (directory / "SHA256SUMS.txt").write_text(
        "\n".join(sums) + "\n", encoding="utf-8"
    )
    return directory


class FakeRunner:
    """Stand-in for subprocess.run: records calls and simulates the steps."""

    def __init__(
        self,
        assets_dir: Path,
        *,
        fail_on: str | None = None,
        setup_failure: dict | None = None,
        setup_failures: list[dict | None] | None = None,
        setup_stdout: str | None = None,
        touch_real_config: Path | None = None,
        real_home: Path | None = None,
        rewrite_claude: Callable[[dict], None] | None = None,
        rewrite_codex: Callable[[str], str] | None = None,
        report_dir: Path | None = None,
    ) -> None:
        self.assets_dir = assets_dir
        self.fail_on = fail_on
        self.setup_failure = setup_failure
        self.setup_failures = (
            None if setup_failures is None else list(setup_failures)
        )
        self.setup_stdout = setup_stdout
        self.touch_real_config = touch_real_config
        self.real_home = real_home
        self.rewrite_claude = rewrite_claude
        self.rewrite_codex = rewrite_codex
        self.calls: list[tuple[list[str], dict]] = []
        self.codex_home_ready: list[bool] = []

    def __call__(self, cmd, **kwargs):
        arguments = [str(part) for part in cmd]
        self.calls.append((arguments, kwargs))
        text = " ".join(arguments)
        rc = 0
        stdout = ""
        stderr = ""
        env = {str(k).upper(): str(v) for k, v in (kwargs.get("env") or {}).items()}
        self.codex_home_ready.append(
            bool(env.get("CODEX_HOME")) and Path(env["CODEX_HOME"]).is_dir()
        )
        if self.fail_on and self.fail_on in text:
            return subprocess_result(arguments, 1, "", "simulated failure")
        if arguments[0].casefold().endswith("uv.exe"):
            sub = arguments[1:]
            if sub[:2] == ["python", "find"]:
                stdout = str(Path(env.get("UV_PYTHON_INSTALL_DIR", ".")) / "python.exe")
            elif sub[:2] == ["pip", "install"]:
                # venv lives at <root>/venv; USERPROFILE is <root>/home.
                venv_site = (
                    Path(env["USERPROFILE"]).parent
                    / "venv"
                    / "Lib"
                    / "site-packages"
                    / "dayz_mcp"
                )
                venv_site.mkdir(parents=True, exist_ok=True)
                (venv_site / "VERSION.json").write_bytes(
                    (self.assets_dir / "VERSION.json").read_bytes()
                )
        elif "setup" in arguments and arguments[0].casefold().endswith(".exe"):
            self._rewrite_real_configs()
            failure = self.setup_failure
            if self.setup_failures:
                failure = self.setup_failures.pop(0)
            if failure is not None:
                return subprocess_result(arguments, 2, json.dumps(failure), "")
            home = Path(env["USERPROFILE"])
            local = Path(env["LOCALAPPDATA"])
            local_dayz = local / "DayZ_MCP"
            local_dayz.mkdir(parents=True, exist_ok=True)
            (local_dayz / "dayz_mcp.key").write_text("fixture-key\n", encoding="utf-8")
            registered: list[str] = []
            if "--claude-exe" in arguments:
                payload = {"mcpServers": {"dayz-mcp": {"command": "python"}}}
                merged = {}
                claude_path = home / ".claude.json"
                if claude_path.exists():
                    merged = json.loads(claude_path.read_text(encoding="utf-8"))
                merged.setdefault("mcpServers", {}).update(payload["mcpServers"])
                claude_path.write_text(json.dumps(merged), encoding="utf-8")
                registered.append("claude")
            if "--codex-exe" in arguments:
                codex_path = home / ".codex" / "config.toml"
                codex_path.parent.mkdir(parents=True, exist_ok=True)
                codex_path.write_text(
                    '[mcp_servers.dayz-mcp]\ncommand = "python"\n',
                    encoding="utf-8",
                )
                registered.append("codex")
            for flag in ("--server-profiles", "--client-profiles"):
                if flag in arguments:
                    folder = Path(arguments[arguments.index(flag) + 1])
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "dayz_mcp.json").write_text(
                        json.dumps(
                            {
                                "url": "http://127.0.0.1:8765/",
                                "key": "fixture-key",
                                "pollHz": 5,
                            }
                        ),
                        encoding="utf-8",
                    )
            if self.touch_real_config is not None:
                self.touch_real_config.parent.mkdir(parents=True, exist_ok=True)
                self.touch_real_config.write_text(
                    "touched by codex\n", encoding="utf-8"
                )
            if self.setup_stdout is not None:
                return subprocess_result(arguments, 0, self.setup_stdout, "")
            stdout = json.dumps({"ok": True, "registered": registered})
        return subprocess_result(arguments, rc, stdout, stderr)

    def _rewrite_real_configs(self) -> None:
        if self.real_home is None:
            return
        if self.rewrite_claude is not None:
            claude_path = self.real_home / ".claude.json"
            payload = (
                json.loads(claude_path.read_text(encoding="utf-8"))
                if claude_path.is_file()
                else {}
            )
            self.rewrite_claude(payload)
            claude_path.write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
        if self.rewrite_codex is not None:
            codex_path = self.real_home / ".codex" / "config.toml"
            codex_path.parent.mkdir(parents=True, exist_ok=True)
            text = codex_path.read_text(encoding="utf-8") if codex_path.is_file() else ""
            codex_path.write_text(self.rewrite_codex(text), encoding="utf-8")

    def command_texts(self) -> list[str]:
        return [" ".join(cmd) for cmd, _ in self.calls]

    def pip_requirements_path(self) -> Path:
        commands = [
            cmd
            for cmd, _ in self.calls
            if cmd[0].casefold().endswith("uv.exe") and cmd[1:3] == ["pip", "install"]
        ]
        if len(commands) != 1:
            raise AssertionError(f"expected one pip install call, got {commands}")
        command = commands[0]
        return Path(command[command.index("-r") + 1])


def subprocess_result(arguments: list[str], rc: int, stdout: str, stderr: str):
    import subprocess

    return subprocess.CompletedProcess(arguments, rc, stdout, stderr)


def run_cleanroom(
    root: Path,
    assets: Path,
    *,
    clients: str = "claude,codex",
    runner: FakeRunner,
    real_home: Path | None = None,
    extra_args: list[str] | None = None,
    report_path: Path | None = None,
) -> tuple[int, dict]:
    out = report_path or (root.parent / f"{root.name}-report.json")
    argv = [
        "--assets",
        str(assets),
        "--root",
        str(root),
        "--clients",
        clients,
        "--out",
        str(out),
        "--claude-exe",
        str(Path("C:/fake/claude.exe")),
        "--codex-exe",
        str(Path("C:/fake/codex.exe")),
    ]
    if clients == "none":
        argv = [
            "--assets",
            str(assets),
            "--root",
            str(root),
            "--clients",
            clients,
            "--out",
            str(out),
        ]
    if extra_args:
        argv.extend(extra_args)
    rc = cleanroom.main(
        argv, runner=runner, real_home=lambda: (real_home or root.parent / "real-home")
    )
    report = json.loads(out.read_text(encoding="utf-8"))
    return rc, report


class CleanroomTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.assets = make_assets(self.tmp / "assets")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "uv.exe").write_bytes(b"MZ fake uv")
        self.real_home = self.tmp / "real-home"
        (self.real_home / ".codex").mkdir(parents=True)
        (self.real_home / ".claude.json").write_text(
            json.dumps(
                {
                    "firstStartTime": "2026-01-01",
                    "mcpServers": {"other": {"command": "node"}},
                    "projects": {
                        "C:/work/app": {
                            "allowedTools": [],
                            "mcpServers": {"other": {"command": "node"}},
                        }
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (self.real_home / ".codex" / "config.toml").write_text(
            'model = "fixture"\n\n[mcp_servers.other]\ncommand = "node"\n',
            encoding="utf-8",
        )
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
                "CODEX_HOME": str(self.tmp / "inherited-codex"),
                "CLAUDE_CONFIG_DIR": str(self.tmp / "inherited-claude"),
            },
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()


class IsolationTests(CleanroomTestBase):
    def test_child_env_is_inside_root_and_drops_inherited_overrides(self) -> None:
        root = self.tmp / "cell"
        paths = cleanroom.isolation_paths(root)
        env = cleanroom.build_child_env(root)
        resolved_root = root.resolve()
        for name in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
            value = Path(env[name]).resolve()
            self.assertTrue(
                value.is_relative_to(resolved_root),
                f"{name}={env[name]} escaped {resolved_root}",
            )
        self.assertNotEqual(
            Path(env["CODEX_HOME"]).resolve(),
            (self.tmp / "inherited-codex").resolve(),
        )
        self.assertEqual(
            Path(env["CODEX_HOME"]).resolve(),
            paths["codex_config"].parent.resolve(),
        )
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        for key in ("claude_config", "codex_config", "keyfile"):
            self.assertTrue(paths[key].resolve().is_relative_to(resolved_root))

    def test_keyfile_is_under_isolated_localappdata(self) -> None:
        root = self.tmp / "cell"
        paths = cleanroom.isolation_paths(root)
        self.assertTrue(
            paths["keyfile"].resolve().is_relative_to(
                paths["localappdata"].resolve()
            )
        )

    def test_assert_isolation_rejects_path_outside_root(self) -> None:
        root = self.tmp / "cell"
        outside = self.tmp / "elsewhere" / ".claude.json"
        with self.assertRaises(cleanroom.IsolationError) as caught:
            cleanroom.assert_isolation(
                root,
                {
                    "claude_config": outside,
                    "codex_config": root / "home" / ".codex" / "config.toml",
                    "keyfile": root / "appdata" / "local" / "DayZ_MCP" / "dayz_mcp.key",
                },
            )
        self.assertEqual(caught.exception.code, "cleanroom_isolation_failed")

    def test_main_aborts_before_running_children_when_isolation_fails(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        outside_paths = {
            "root": root,
            "home": root / "home",
            "appdata": root / "appdata" / "roaming",
            "localappdata": root / "appdata" / "local",
            "temp": root / "temp",
            "claude_config": self.tmp / "outside" / ".claude.json",
            "codex_config": root / "home" / ".codex" / "config.toml",
            "keyfile": root / "appdata" / "local" / "DayZ_MCP" / "dayz_mcp.key",
        }
        with mock.patch.object(
            cleanroom, "isolation_paths", return_value=outside_paths
        ):
            rc, report = run_cleanroom(
                root, self.assets, runner=runner, real_home=self.real_home
            )
        self.assertEqual(rc, 2)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "cleanroom_isolation_failed")
        self.assertEqual(runner.calls, [])

    def test_children_receive_isolated_environment(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, _ = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0)
        self.assertTrue(runner.calls)
        for _, kwargs in runner.calls:
            env = kwargs.get("env")
            self.assertIsInstance(env, dict)
            self.assertEqual(
                Path(env["CODEX_HOME"]).resolve(),
                (root / "home" / ".codex").resolve(),
            )
            self.assertNotIn("CLAUDE_CONFIG_DIR", env)
            self.assertTrue(
                Path(env["USERPROFILE"]).resolve().is_relative_to(root.resolve())
            )
            self.assertTrue(
                Path(env["LOCALAPPDATA"]).resolve().is_relative_to(root.resolve())
            )

    def test_every_child_gets_codex_home_inside_root_that_already_exists(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        expected = (root / "home" / ".codex").resolve()
        self.assertTrue(expected.is_relative_to(root.resolve()))
        self.assertTrue(runner.calls)
        self.assertTrue(
            all(runner.codex_home_ready),
            "a child ran before CODEX_HOME existed: " + str(runner.codex_home_ready),
        )
        for command, kwargs in runner.calls:
            env = kwargs.get("env") or {}
            self.assertEqual(
                Path(env["CODEX_HOME"]).resolve(), expected, " ".join(command)
            )


class RealConfigDetectionTests(CleanroomTestBase):
    def test_real_config_touched_is_reported_when_child_writes_real_file(self) -> None:
        root = self.tmp / "cell"
        real_codex = self.real_home / ".codex" / "config.toml"
        runner = FakeRunner(self.assets, touch_real_config=real_codex)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertFalse(report["ok"])
        self.assertTrue(report["real_config_touched"])
        self.assertTrue(report["real_config"]["touched"])
        self.assertNotEqual(
            report["real_config"]["before"]["codex"],
            report["real_config"]["after"]["codex"],
        )

    def test_clean_run_reports_untouched_real_config(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0)
        self.assertTrue(report["ok"])
        self.assertFalse(report["real_config_touched"])
        self.assertEqual(
            report["real_config"]["before"], report["real_config"]["after"]
        )


GUARD_REMEDY = (
    "run dayz-mcp setup from a normal Windows session without overriding "
    "USERPROFILE or HOME"
)


def guard_failure(*extra: dict) -> dict:
    guard = {
        "code": "client_home_mismatch",
        "expected": "C:/Users/example",
        "path": "C:/cleanroom/home",
        "remedy": GUARD_REMEDY,
    }
    missing = [dict(guard), *extra]
    return {"ok": False, "error": dict(missing[0]), "missing": missing}


class RealConfigRegistrationTests(CleanroomTestBase):
    def test_claude_config_rewritten_outside_registrations_is_not_touched(self) -> None:
        root = self.tmp / "cell"

        def rewrite(payload: dict) -> None:
            payload["firstStartTime"] = "2026-12-24T10:00:00Z"
            payload["lastCost"] = 3.25
            for entry in payload["projects"].values():
                entry["lastSessionId"] = "session-2"

        runner = FakeRunner(
            self.assets, real_home=self.real_home, rewrite_claude=rewrite
        )
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        self.assertFalse(report["real_config_touched"])
        rewritten = json.loads(
            (self.real_home / ".claude.json").read_text(encoding="utf-8")
        )
        self.assertEqual(rewritten["firstStartTime"], "2026-12-24T10:00:00Z")
        self.assertEqual(
            report["real_config"]["before"], report["real_config"]["after"]
        )

    def test_one_more_user_claude_server_is_touched(self) -> None:
        root = self.tmp / "cell"

        def rewrite(payload: dict) -> None:
            payload["mcpServers"]["late"] = {"command": "node"}

        runner = FakeRunner(
            self.assets, real_home=self.real_home, rewrite_claude=rewrite
        )
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertFalse(report["ok"])
        self.assertTrue(report["real_config_touched"])
        self.assertEqual(report["failed_step"], "real_config")
        self.assertEqual(report["code"], "real_config_touched")
        self.assertNotEqual(
            report["real_config"]["before"]["claude"],
            report["real_config"]["after"]["claude"],
        )

    def test_one_more_project_claude_server_is_touched(self) -> None:
        root = self.tmp / "cell"

        def rewrite(payload: dict) -> None:
            payload["projects"]["C:/work/other"] = {
                "mcpServers": {"late": {"command": "node"}}
            }

        runner = FakeRunner(
            self.assets, real_home=self.real_home, rewrite_claude=rewrite
        )
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertTrue(report["real_config_touched"])
        self.assertNotEqual(
            report["real_config"]["before"]["claude"],
            report["real_config"]["after"]["claude"],
        )

    def test_codex_config_rewritten_outside_registrations_is_not_touched(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(
            self.assets,
            real_home=self.real_home,
            rewrite_codex=lambda text: (
                text.replace('model = "fixture"', 'model = "other"') + "# note\n"
            ),
        )
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        self.assertFalse(report["real_config_touched"])
        self.assertIn(
            'model = "other"',
            (self.real_home / ".codex" / "config.toml").read_text(encoding="utf-8"),
        )

    def test_one_more_codex_server_is_touched(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(
            self.assets,
            real_home=self.real_home,
            rewrite_codex=lambda text: text + '\n[mcp_servers.late]\ncommand = "node"\n',
        )
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertTrue(report["real_config_touched"])
        self.assertNotEqual(
            report["real_config"]["before"]["codex"],
            report["real_config"]["after"]["codex"],
        )


class RealConfigDigestTests(unittest.TestCase):
    def test_unreadable_files_are_compared_by_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            (home / ".codex").mkdir()
            claude = home / ".claude.json"
            codex = home / ".codex" / "config.toml"
            claude.write_bytes(b"not json\n")
            codex.write_bytes(b"not = toml = either\n")
            before = cleanroom.real_config_digests(home)
            self.assertEqual(before["claude"], hashlib.sha256(b"not json\n").hexdigest())
            self.assertEqual(
                before["codex"], hashlib.sha256(b"not = toml = either\n").hexdigest()
            )
            claude.write_bytes(b"not json, still\n")
            codex.write_bytes(b"also = not = toml\n")
            after = cleanroom.real_config_digests(home)
            self.assertNotEqual(before["claude"], after["claude"])
            self.assertNotEqual(before["codex"], after["codex"])

    def test_missing_files_are_none(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            self.assertEqual(
                cleanroom.real_config_digests(Path(name)),
                {"claude": None, "codex": None},
            )


class LocalWheelRequirementsTests(CleanroomTestBase):
    def test_folder_install_gives_uv_a_copy_with_the_wheel_uri(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        requirements = runner.pip_requirements_path()
        self.assertTrue(requirements.resolve().is_relative_to(root.resolve()))
        self.assertNotEqual(
            requirements.resolve(),
            (self.assets / "dayz-mcp-requirements.txt").resolve(),
        )
        local_text = requirements.read_text(encoding="utf-8")
        original_text = (self.assets / "dayz-mcp-requirements.txt").read_text(
            encoding="utf-8"
        )
        wheel_uri = (self.assets / wheel_name()).resolve().as_uri()
        self.assertTrue(wheel_uri.startswith("file:"))
        expected_text = original_text.replace(published_wheel_url(), wheel_uri)
        self.assertNotEqual(expected_text, original_text)
        self.assertEqual(local_text, expected_text)
        self.assertIn(
            f"dayz-mcp-tools @ {wheel_uri} --hash=sha256:{sha256_hex(WHEEL_BYTES)}",
            local_text,
        )
        original_lines = original_text.splitlines()
        local_lines = local_text.splitlines()
        self.assertEqual(len(local_lines), len(original_lines))
        wheel_lines = [i for i, line in enumerate(original_lines) if ".whl" in line]
        self.assertEqual(len(wheel_lines), 1)
        for index, (before_line, after_line) in enumerate(zip(original_lines, local_lines)):
            if index == wheel_lines[0]:
                self.assertIn(wheel_uri, after_line)
                self.assertEqual(
                    after_line.replace(wheel_uri, published_wheel_url()), before_line
                )
            else:
                self.assertEqual(after_line, before_line)
        self.assertEqual(
            report["assets"]["requirements"]["mode"], "local_wheel"
        )
        self.assertEqual(
            Path(report["assets"]["requirements"]["path"]).resolve(),
            requirements.resolve(),
        )

    def test_folder_install_refuses_anything_but_one_valid_wheel_line(self) -> None:
        mutations = {
            "wrong address": lambda text: text.replace("/v1.6/", "/v1.5/"),
            "wrong wheel name": lambda text: text.replace(
                f"dayz_mcp_tools-{VERSION}-py3", "dayz_mcp_tools-1.5-py3"
            ),
            "wrong hash": lambda text: text.replace(
                sha256_hex(WHEEL_BYTES), "1" * 64
            ),
            "two lines": lambda text: text + wheel_requirement_line(),
            "no line": lambda text: text.replace(wheel_requirement_line(), ""),
        }
        for label, mutate in mutations.items():
            with self.subTest(label):
                assets = make_assets(self.tmp / f"assets-{label.replace(' ', '-')}")
                requirements = assets / "dayz-mcp-requirements.txt"
                original_bytes = requirements.read_bytes()
                original = original_bytes.decode("utf-8").replace("\r\n", "\n")
                changed = mutate(original)
                self.assertNotEqual(changed, original)
                requirements.write_bytes(changed.encode("utf-8"))
                changed_digest = sha256_hex(requirements.read_bytes())
                sums = assets / "SHA256SUMS.txt"
                sums_text = sums.read_text(encoding="utf-8")
                self.assertIn(sha256_hex(original_bytes), sums_text)
                sums.write_text(
                    sums_text.replace(sha256_hex(original_bytes), changed_digest),
                    encoding="utf-8",
                )
                root = self.tmp / f"cell-{label.replace(' ', '-')}"
                runner = FakeRunner(assets)
                rc, report = run_cleanroom(
                    root, assets, runner=runner, real_home=self.real_home
                )
                self.assertEqual(rc, 2, report)
                self.assertFalse(report["ok"])
                self.assertEqual(report["failed_step"], "assets")
                self.assertEqual(report["code"], "assets_invalid")
                self.assertFalse(
                    any("pip" in cmd[1:3] for cmd, _ in runner.calls),
                    "uv pip install ran for an invalid requirements file",
                )

    def test_tag_install_keeps_the_published_requirements_file(self) -> None:
        root = self.tmp / "cell"
        source = self.assets

        def fake_download(url: str, destination: Path, timeout: float = 180.0) -> None:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / destination.name, destination)

        runner = FakeRunner(self.assets)
        with mock.patch.object(cleanroom, "_download", side_effect=fake_download):
            rc, report = run_cleanroom(
                root, Path("v1.6"), runner=runner, real_home=self.real_home
            )
        self.assertEqual(rc, 0, report)
        requirements = runner.pip_requirements_path()
        self.assertEqual(
            requirements.resolve(),
            (root / "assets" / "v1.6" / "dayz-mcp-requirements.txt").resolve(),
        )
        self.assertEqual(
            requirements.read_text(encoding="utf-8"),
            (source / "dayz-mcp-requirements.txt").read_text(encoding="utf-8"),
        )
        self.assertEqual(report["assets"]["source"], "github:v1.6")
        self.assertEqual(report["assets"]["requirements"]["mode"], "published")
        self.assertFalse((root / "requirements").exists())


class SetupGuardTests(CleanroomTestBase):
    def test_setup_accepted_at_the_first_try_writes_no_script(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        names = [step["name"] for step in report["steps"]]
        self.assertEqual(names.count("setup"), 1)
        self.assertNotIn("setup_isolated", names)
        self.assertFalse((root / cleanroom.SETUP_ISOLATED_FILENAME).exists())

    def test_guard_only_refusal_is_accepted_and_setup_runs_again_under_root(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets, setup_failures=[guard_failure(), None])
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        self.assertTrue(report["ok"])
        steps = report["steps"]
        names = [step["name"] for step in steps]
        self.assertEqual(names.count("setup"), 1)
        self.assertEqual(names.count("setup_isolated"), 1)
        setup_step = next(step for step in steps if step["name"] == "setup")
        self.assertEqual(setup_step["exit_code"], 2)
        self.assertEqual(setup_step["code"], "client_home_mismatch")
        self.assertTrue(setup_step.get("accepted"))
        script = root / cleanroom.SETUP_ISOLATED_FILENAME
        self.assertTrue(script.is_file())
        self.assertTrue(script.resolve().is_relative_to(root.resolve()))
        setup_calls = [cmd for cmd, _ in runner.calls if "setup" in cmd]
        self.assertEqual(len(setup_calls), 2, setup_calls)
        first, second = setup_calls
        self.assertEqual(first[0], str(root / "venv" / "Scripts" / "dayz-mcp.exe"))
        self.assertEqual(second[0], str(root / "venv" / "Scripts" / "python.exe"))
        self.assertEqual(second[1], str(script))
        self.assertEqual(second[2:], first[1:])
        self.assertEqual(report["steps"][-1]["name"], "checks")

    def test_guard_refusal_with_another_complaint_fails_the_step(self) -> None:
        root = self.tmp / "cell"
        cli_missing = {
            "code": "installer_cli_missing",
            "remedy": "install the native claude CLI, or pass --claude-exe PATH",
            "role": "claude",
        }
        runner = FakeRunner(
            self.assets, setup_failures=[guard_failure(cli_missing)]
        )
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertFalse(report["ok"])
        self.assertEqual(report["failed_step"], "setup")
        self.assertEqual(report["code"], "installer_cli_missing")
        self.assertEqual(
            report["remedy"], cli_missing["remedy"]
        )
        self.assertNotIn("setup_isolated", [step["name"] for step in report["steps"]])
        self.assertFalse((root / cleanroom.SETUP_ISOLATED_FILENAME).exists())
        self.assertEqual(
            len([cmd for cmd, _ in runner.calls if "setup" in cmd]), 1
        )

    def test_failure_of_the_setup_under_root_is_reported(self) -> None:
        root = self.tmp / "cell"
        other = {
            "ok": False,
            "error": {
                "code": "runs_backup_gate_failed",
                "remedy": "close every dayz-mcp process and run setup again",
            },
            "missing": [
                {
                    "code": "runs_backup_gate_failed",
                    "remedy": "close every dayz-mcp process and run setup again",
                }
            ],
        }
        runner = FakeRunner(self.assets, setup_failures=[guard_failure(), other])
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertFalse(report["ok"])
        self.assertEqual(report["failed_step"], "setup_isolated")
        self.assertEqual(report["code"], "runs_backup_gate_failed")
        self.assertEqual(report["steps"][-1]["name"], "setup_isolated")
        self.assertEqual(report["steps"][-1]["code"], "runs_backup_gate_failed")
        names = [step["name"] for step in report["steps"]]
        self.assertTrue(report["steps"][names.index("setup")].get("accepted"))


class SetupIsolatedScriptTests(unittest.TestCase):
    def test_script_replaces_the_guard_and_returns_the_entry_point_code(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            root = tmp / "cell"
            script = cleanroom.write_setup_script(root)
            self.assertEqual(script.name, cleanroom.SETUP_ISOLATED_FILENAME)
            self.assertTrue(script.resolve().is_relative_to(root.resolve()))
            standin = tmp / "standin"
            package = standin / "dayz_mcp"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "setup_cmd.py").write_text(
                "import json\n"
                "\n"
                "def _windows_known_profile():\n"
                "    raise AssertionError('the real guard must have been replaced')\n"
                "\n"
                "def main(argv):\n"
                "    known = _windows_known_profile()\n"
                "    print(json.dumps({'known_home': str(known), 'argv': list(argv)}))\n"
                "    return 7\n",
                encoding="utf-8",
            )
            (package / "entry.py").write_text(
                "import sys\n"
                "\n"
                "from dayz_mcp import setup_cmd\n"
                "\n"
                "def main(argv=None):\n"
                "    arguments = list(sys.argv[1:] if argv is None else argv)\n"
                "    return setup_cmd.main(arguments)\n",
                encoding="utf-8",
            )
            home = root / "home"
            home.mkdir(parents=True)
            env = {
                "USERPROFILE": str(home),
                "HOME": str(home),
                "PYTHONPATH": str(standin),
                "PYTHONIOENCODING": "utf-8",
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "TEMP": str(tmp),
                "TMP": str(tmp),
            }
            completed = subprocess.run(
                [sys.executable, "-B", str(script), "setup", "--json", "--steam", "x"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                cwd=str(tmp),
                timeout=120,
                check=False,
            )
            self.assertEqual(completed.returncode, 7, completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertEqual(payload["known_home"], str(home.resolve()))
            self.assertEqual(payload["argv"], ["setup", "--json", "--steam", "x"])


class RedactionTests(CleanroomTestBase):
    def test_report_redacts_keys_tokens_and_steam_ids(self) -> None:
        root = self.tmp / "cell"
        secret_key = "SUPERSECRETKEY1234567890"
        secret_token = "tok_live_ABCDEF1234567890"
        steam_id = "76561198000000003"
        setup_output = json.dumps(
            {
                "ok": True,
                "key": secret_key,
                "token": secret_token,
                "detail": f"logged in as {steam_id}",
                "registered": ["claude", "codex"],
            }
        )
        runner = FakeRunner(self.assets, setup_stdout=setup_output)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0)
        text = json.dumps(report)
        self.assertNotIn(secret_key, text)
        self.assertNotIn(secret_token, text)
        self.assertNotIn(steam_id, text)
        self.assertIn("<redacted>", text)

    def test_redact_text_masks_key_value_and_steam_shapes(self) -> None:
        text = cleanroom.redact_text(
            'key=abc123 token: "zzz" STEAM_0:1:12345 U:1:67890 76561198000000000'
        )
        for raw in ("abc123", "zzz", "STEAM_0:1:12345", "U:1:67890", "76561198000000000"):
            self.assertNotIn(raw, text)


class SteamFixtureTests(CleanroomTestBase):
    def test_fixture_has_vdf_dayz_and_extracted_workshop_item(self) -> None:
        root = self.tmp / "cell"
        fixture = cleanroom.build_steam_fixture(root, self.assets, VERSION)
        steam = Path(fixture["steam"])
        self.assertTrue(
            (steam / "steamapps" / "libraryfolders.vdf").is_file()
        )
        vdf_text = (steam / "steamapps" / "libraryfolders.vdf").read_text(
            encoding="utf-8"
        )
        self.assertIn("libraryfolders", vdf_text)
        self.assertIn("221100", vdf_text)
        self.assertIn(str(steam).replace("\\", "\\\\"), vdf_text)
        dayz = Path(fixture["dayz"])
        self.assertTrue((dayz / "DayZ_x64.exe").is_file())
        item = Path(fixture["item"])
        self.assertTrue((item / "Addons" / "DayZ_MCP.pbo").is_file())
        self.assertEqual((item / "Addons" / "DayZ_MCP.pbo").read_bytes(), PBO_BYTES)
        self.assertTrue((item / "Keys" / "DayZ_MCP.bikey").is_file())
        self.assertTrue((item / "mod.cpp").is_file())
        self.assertTrue((item / "VERSION.json").is_file())
        for folder in ("server_profiles", "client_profiles"):
            self.assertTrue(Path(fixture[folder]).is_dir())

    def test_fixture_vdf_is_accepted_by_setup_parser(self) -> None:
        root = self.tmp / "cell"
        fixture = cleanroom.build_steam_fixture(root, self.assets, VERSION)
        tools_dir = str(TOOLS_DIR)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        try:
            from dayz_mcp import setup_cmd  # type: ignore
        except Exception as error:  # pragma: no cover - dependency missing
            self.skipTest(f"setup_cmd not importable in this venv: {error}")
        vdf = Path(fixture["steam"]) / "steamapps" / "libraryfolders.vdf"
        self.assertEqual(
            setup_cmd._read_libraryfolders(vdf).resolve(),
            Path(fixture["steam"]).resolve(),
        )


class FailureReportingTests(CleanroomTestBase):
    def test_exit_2_stops_at_first_failed_step(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets, fail_on="pip install")
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 2)
        self.assertFalse(report["ok"])
        names = [step["name"] for step in report["steps"]]
        self.assertEqual(report["failed_step"], names[-1])
        self.assertEqual(report["steps"][-1]["exit_code"], 1)
        self.assertFalse(any("setup" in text for text in runner.command_texts()))
        self.assertFalse(any("venv" in text for text in runner.command_texts()[4:]))
        for step in report["steps"]:
            self.assertIn("command", step)
            self.assertIn("duration_s", step)
            self.assertIn("exit_code", step)

    def test_setup_failure_reports_code_and_remedy_and_exits_2(self) -> None:
        root = self.tmp / "cell"
        failure = {
            "ok": False,
            "error": {
                "code": "installer_cli_missing",
                "remedy": "install the native claude CLI, or pass --claude-exe PATH",
                "role": "claude",
            },
            "missing": [
                {
                    "code": "installer_cli_missing",
                    "remedy": "install the native claude CLI, or pass --claude-exe PATH",
                    "role": "claude",
                }
            ],
        }
        runner = FakeRunner(self.assets, setup_failure=failure)
        rc, report = run_cleanroom(
            root, self.assets, clients="codex", runner=runner, real_home=self.real_home
        )
        self.assertEqual(rc, 2)
        self.assertEqual(report["failed_step"], "setup")
        self.assertEqual(report["code"], "installer_cli_missing")
        self.assertEqual(
            report["remedy"],
            "install the native claude CLI, or pass --claude-exe PATH",
        )
        self.assertEqual(report["steps"][-1]["code"], "installer_cli_missing")

    def test_none_clients_passes_neither_cli_flag(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, report = run_cleanroom(
            root, self.assets, clients="none", runner=runner, real_home=self.real_home
        )
        self.assertEqual(rc, 0, report)
        setup_calls = [
            cmd for cmd, _ in runner.calls if "setup" in cmd
        ]
        self.assertTrue(setup_calls)
        self.assertNotIn("--claude-exe", setup_calls[0])
        self.assertNotIn("--codex-exe", setup_calls[0])
        for flag in (
            "--steam",
            "--dayz",
            "--item",
            "--server-profiles",
            "--client-profiles",
        ):
            self.assertIn(flag, setup_calls[0])

    def test_completed_run_checks_registrations_keyfile_and_profiles(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        rc, report = run_cleanroom(root, self.assets, runner=runner, real_home=self.real_home)
        self.assertEqual(rc, 0, report)
        check_names = {check["name"] for check in report["checks"]}
        self.assertIn("claude_registration", check_names)
        self.assertIn("codex_registration", check_names)
        self.assertIn("keyfile", check_names)
        self.assertIn("profiles_server", check_names)
        self.assertIn("profiles_client", check_names)
        self.assertTrue(all(check["ok"] for check in report["checks"]))
        self.assertTrue((root / "home" / ".claude.json").is_file())
        self.assertTrue((root / "home" / ".codex" / "config.toml").is_file())
        self.assertTrue(
            (root / "appdata" / "local" / "DayZ_MCP" / "dayz_mcp.key").is_file()
        )

    def test_checks_report_missing_registration_and_bad_profile_host(self) -> None:
        root = self.tmp / "cell"
        paths = cleanroom.isolation_paths(root)
        for folder in ("profiles/server", "profiles/client"):
            (root / folder).mkdir(parents=True, exist_ok=True)
            (root / folder / "dayz_mcp.json").write_text(
                json.dumps({"url": "http://10.0.0.5:8765/", "key": "k"}), encoding="utf-8"
            )
        checks = {
            check["name"]: check
            for check in cleanroom.run_checks(
                root, paths, clients=("claude",), version=VERSION
            )
        }
        self.assertFalse(checks["claude_registration"]["ok"])
        self.assertFalse(checks["profiles_server"]["ok"])
        self.assertFalse(checks["profiles_client"]["ok"])
        self.assertFalse(checks["keyfile"]["ok"])

    def test_checks_fail_run_when_setup_registers_nothing(self) -> None:
        root = self.tmp / "cell"
        runner = FakeRunner(self.assets)
        # clients=none passes no CLI flags, so the fake registers nothing and
        # the checks only cover keyfile + profile JSON; make setup OK but omit
        # the profile config writes by failing one check through missing files.
        rc, report = run_cleanroom(
            root, self.assets, clients="claude", runner=runner, real_home=self.real_home
        )
        self.assertEqual(rc, 0, report)
        # Removing the isolated registration makes the checks fail on rerun.
        (root / "home" / ".claude.json").unlink()
        checks = cleanroom.run_checks(
            root, cleanroom.isolation_paths(root), clients=("claude",), version=VERSION
        )
        self.assertFalse(
            {c["name"]: c["ok"] for c in checks}["claude_registration"]
        )


if __name__ == "__main__":
    unittest.main()
