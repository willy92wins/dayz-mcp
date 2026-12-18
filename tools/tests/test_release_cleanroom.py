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
import sys
import tempfile
import unittest
import zipfile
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


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
    (directory / f"dayz_mcp_tools-{version}-py3-none-any.whl").write_bytes(
        WHEEL_BYTES
    )
    (directory / "dayz-mcp-requirements.txt").write_text(
        "dayz-mcp-tools @ https://example.invalid/"
        f"dayz_mcp_tools-{version}-py3-none-any.whl "
        f"--hash=sha256:{sha256_hex(WHEEL_BYTES)}\n",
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
        setup_stdout: str | None = None,
        touch_real_config: Path | None = None,
        report_dir: Path | None = None,
    ) -> None:
        self.assets_dir = assets_dir
        self.fail_on = fail_on
        self.setup_failure = setup_failure
        self.setup_stdout = setup_stdout
        self.touch_real_config = touch_real_config
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        arguments = [str(part) for part in cmd]
        self.calls.append((arguments, kwargs))
        text = " ".join(arguments)
        rc = 0
        stdout = ""
        stderr = ""
        env = {str(k).upper(): str(v) for k, v in (kwargs.get("env") or {}).items()}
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
            if self.setup_failure is not None:
                return subprocess_result(
                    arguments, 2, json.dumps(self.setup_failure), ""
                )
            if self.setup_stdout is not None:
                return subprocess_result(arguments, 0, self.setup_stdout, "")
            stdout = json.dumps({"ok": True, "registered": registered})
        return subprocess_result(arguments, rc, stdout, stderr)

    def command_texts(self) -> list[str]:
        return [" ".join(cmd) for cmd, _ in self.calls]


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
            '{"firstStartTime": "2026-01-01"}\n', encoding="utf-8"
        )
        (self.real_home / ".codex" / "config.toml").write_text(
            'model = "fixture"\n', encoding="utf-8"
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
        self.assertNotIn("CODEX_HOME", env)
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
            self.assertNotIn("CODEX_HOME", env)
            self.assertNotIn("CLAUDE_CONFIG_DIR", env)
            self.assertTrue(
                Path(env["USERPROFILE"]).resolve().is_relative_to(root.resolve())
            )
            self.assertTrue(
                Path(env["LOCALAPPDATA"]).resolve().is_relative_to(root.resolve())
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


class RedactionTests(CleanroomTestBase):
    def test_report_redacts_keys_tokens_and_steam_ids(self) -> None:
        root = self.tmp / "cell"
        secret_key = "SUPERSECRETKEY1234567890"
        secret_token = "tok_live_ABCDEF1234567890"
        steam_id = "76561198123456789"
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
