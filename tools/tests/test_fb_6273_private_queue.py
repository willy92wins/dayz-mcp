"""fb-20261222-184618-6273: a private queue copy is refused, not joined.

An MSIX app gives every process it starts a private copy of ``%LOCALAPPDATA%``.
A new file under the shared root then lands in the app's copy, so ``box_turn``
would join a queue nobody else sees and launch beside another DayZ. These
tests simulate that redirection by replacing the path resolver; no test writes
to the real shared folder.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TOOLS = Path(__file__).resolve().parents[1]
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from dayz_mcp import app_virtualization, box_turn, setup_cmd
from tests._tiers import slow_test


class Redirect:
    """Resolve new files of ``root`` into another, private directory."""

    def __init__(self, root: Path, private: Path) -> None:
        self.root = root
        self.private = private

    def __call__(self, path: object) -> str:
        candidate = Path(os.fspath(path))
        if candidate != self.root and candidate.parent == self.root:
            return str(self.private / candidate.name)
        return os.path.realpath(os.fspath(path))


class PrivateCopyHelperTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "shared"
        self.root.mkdir()

    def _leftovers(self) -> list[str]:
        return [entry.name for entry in self.root.iterdir()]

    def test_a_private_copy_answers_the_other_place_and_deletes_the_probe(self) -> None:
        private = self.base / "Packages" / "Claude_test" / "LocalCache" / "Local"
        with mock.patch.object(
            app_virtualization, "_resolve_path", side_effect=Redirect(self.root, private)
        ):
            other = app_virtualization.private_copy_location(self.root)
        self.assertEqual(other, private)
        self.assertEqual(self._leftovers(), [])

    def test_a_normal_folder_answers_none_and_deletes_the_probe(self) -> None:
        self.assertIsNone(app_virtualization.private_copy_location(self.root))
        self.assertEqual(self._leftovers(), [])

    @slow_test
    def test_a_junction_to_the_same_folder_is_the_same_place(self) -> None:
        real = self.base / "RealTarget"
        real.mkdir()
        junction = self.base / "Junction"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
            capture_output=True,
        )
        if result.returncode != 0:
            self.skipTest("junctions cannot be created on this host")
        self.assertIsNone(app_virtualization.private_copy_location(junction))
        self.assertEqual(list(real.iterdir()), [])

    def test_a_symlink_to_the_same_folder_is_the_same_place(self) -> None:
        real = self.base / "RealTargetSymlink"
        real.mkdir()
        link = self.base / "Symlink"
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks cannot be created on this host")
        self.assertIsNone(app_virtualization.private_copy_location(link))
        self.assertEqual(list(real.iterdir()), [])

    def test_a_probe_that_cannot_be_created_answers_none(self) -> None:
        self.assertIsNone(
            app_virtualization.private_copy_location(self.base / "absent")
        )
        with mock.patch.object(
            app_virtualization.tempfile,
            "mkstemp",
            side_effect=PermissionError(13, "denied"),
        ):
            self.assertIsNone(app_virtualization.private_copy_location(self.root))
        self.assertEqual(self._leftovers(), [])

    def test_a_probe_that_cannot_be_resolved_answers_none_and_is_deleted(self) -> None:
        def broken(path: object) -> str:
            text = os.fspath(path)
            if Path(text) != self.root:
                raise OSError("cannot resolve")
            return os.path.realpath(text)

        with mock.patch.object(
            app_virtualization, "_resolve_path", side_effect=broken
        ):
            self.assertIsNone(app_virtualization.private_copy_location(self.root))
        self.assertEqual(self._leftovers(), [])

    def test_outside_windows_answers_none_without_writing(self) -> None:
        with mock.patch.object(app_virtualization.os, "name", "posix"):
            self.assertIsNone(app_virtualization.private_copy_location(self.root))
        self.assertEqual(self._leftovers(), [])


class MsixRedirect:
    """Resolve every path strictly under ``root`` into the app's private copy.

    The folder itself resolves as an outside process sees it; a new file in
    it, and anything below it, resolves into the private copy.
    """

    def __init__(self, root: Path, private: Path) -> None:
        self.root = root
        self.private = private

    def __call__(self, path: object) -> str:
        candidate = Path(os.fspath(path))
        try:
            relative = candidate.relative_to(self.root)
        except ValueError:
            return os.path.realpath(os.fspath(path))
        if relative == Path("."):
            return os.path.realpath(os.fspath(path))
        return str(self.private / relative)


class BoxTurnMissingOrPrivateRootTest(unittest.TestCase):
    """The shared root does not exist yet, or exists only in the app's copy."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.local_appdata = self.base / "LocalAppData"
        self.local_appdata.mkdir()
        self.root = self.local_appdata / "DayZ_MCP_shared"
        self.private = self.base / "Packages" / "Claude_test" / "LocalCache" / "Local"
        self._saved = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        self.addCleanup(self._restore)
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.root)

    def _restore(self) -> None:
        if self._saved is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved

    def _main(self, argv: list[str]) -> tuple[int, str, str]:
        stderr = io.StringIO()
        stdout = io.StringIO()
        with mock.patch.object(
            app_virtualization,
            "_resolve_path",
            side_effect=MsixRedirect(self.local_appdata, self.private),
        ), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            code = box_turn.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _assert_refused(
        self, code: int, stdout: str, stderr: str, *, root_exists: bool = False
    ) -> None:
        self.assertEqual(code, 76, stderr)
        self.assertEqual(stdout, "")
        line = json.loads(stderr.strip().splitlines()[-1])
        self.assertEqual(line, {"box_turn": "private_queue_copy", "exit": 76})
        self.assertEqual(self.root.exists(), root_exists)
        if root_exists:
            self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(list(self.local_appdata.iterdir()), [self.root] if root_exists else [])

    def test_status_json_refuses_when_the_shared_root_does_not_exist_yet(self) -> None:
        self._assert_refused(*self._main(["status", "--json"]))

    def test_run_refuses_when_the_shared_root_does_not_exist_yet(self) -> None:
        marker = self.base / "started"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"]
        newline = ["run", "--purpose", "p", "--wait-s", "10", "--", *command]
        self._assert_refused(*self._main(newline))
        self.assertFalse(marker.exists())

    def test_status_json_refuses_a_root_that_resolves_into_the_private_copy(self) -> None:
        self.root.mkdir()
        self._assert_refused(*self._main(["status", "--json"]), root_exists=True)

    def test_run_refuses_a_root_that_resolves_into_the_private_copy(self) -> None:
        self.root.mkdir()
        marker = self.base / "started"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"]
        newline = ["run", "--purpose", "p", "--wait-s", "10", "--", *command]
        self._assert_refused(*self._main(newline), root_exists=True)
        self.assertFalse(marker.exists())


class BoxTurnPrivateCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "shared"
        self.root.mkdir()
        self.private = self.base / "Packages" / "Claude_test" / "LocalCache" / "Local"
        self._saved = os.environ.get("DAYZ_MCP_SHARED_ROOT")
        self.addCleanup(self._restore)
        os.environ["DAYZ_MCP_SHARED_ROOT"] = str(self.root)

    def _restore(self) -> None:
        if self._saved is None:
            os.environ.pop("DAYZ_MCP_SHARED_ROOT", None)
        else:
            os.environ["DAYZ_MCP_SHARED_ROOT"] = self._saved

    def _main(self, argv: list[str], *, redirect: bool) -> tuple[int, str, str]:
        stderr = io.StringIO()
        stdout = io.StringIO()
        stack = contextlib.ExitStack()
        if redirect:
            stack.enter_context(
                mock.patch.object(
                    app_virtualization,
                    "_resolve_path",
                    side_effect=Redirect(self.root, self.private),
                )
            )
        with stack, contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(
            stdout
        ):
            code = box_turn.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_run_refuses_a_private_copy_without_joining_or_starting(self) -> None:
        marker = self.base / "started"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"]
        code, stdout, stderr = self._main(
            ["run", "--purpose", "p", "--wait-s", "10", "--", *command],
            redirect=True,
        )
        self.assertEqual(code, 76, stderr)
        self.assertEqual(stdout, "")
        line = json.loads(stderr.strip().splitlines()[-1])
        self.assertEqual(line, {"box_turn": "private_queue_copy", "exit": 76})
        self.assertIn("private to an app", stderr)
        self.assertIn("outside the app", stderr)
        self.assertIn("Files created from the app's shells", stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_status_json_refuses_a_private_copy(self) -> None:
        code, stdout, stderr = self._main(["status", "--json"], redirect=True)
        self.assertEqual(code, 76, stderr)
        self.assertEqual(stdout, "")
        line = json.loads(stderr.strip().splitlines()[-1])
        self.assertEqual(line, {"box_turn": "private_queue_copy", "exit": 76})
        self.assertIn("private to an app", stderr)
        self.assertEqual(list(self.root.iterdir()), [])


class SetupPrivateCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.local_appdata = self.base / "LocalAppData"
        self.local_appdata.mkdir()
        self.home = self.base / "home"
        (self.home / ".codex").mkdir(parents=True)
        self.venv_root = self.base / "venv"
        (self.venv_root / "Scripts").mkdir(parents=True)
        self.private = self.base / "Packages" / "Claude_test" / "LocalCache" / "Local"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.local_appdata),
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        patchers = (
            mock.patch.object(
                setup_cmd, "installed_venv_root", return_value=self.venv_root
            ),
            mock.patch.object(setup_cmd, "_in_packaged_process", return_value=False),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _setup(
        self, args: list[str], *, redirect: bool
    ) -> tuple[int, dict[str, object]]:
        buffer = io.StringIO()
        stack = contextlib.ExitStack()
        if redirect:
            stack.enter_context(
                mock.patch.object(
                    app_virtualization,
                    "_resolve_path",
                    side_effect=Redirect(self.local_appdata, self.private),
                )
            )
        with stack, contextlib.redirect_stdout(buffer):
            code = setup_cmd.main(
                args,
                runner=lambda *_args, **_kwargs: None,
                registry=lambda *_args: None,
                token_factory=lambda: "test-key-123",
            )
        return code, json.loads(buffer.getvalue())

    def test_redirected_localappdata_is_refused_and_writes_nothing(self) -> None:
        code, payload = self._setup(["--json"], redirect=True)
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        problem = payload["error"]  # type: ignore[index]
        self.assertEqual(problem["code"], "packaged_shell_unsupported")  # type: ignore[index]
        self.assertTrue(str(problem.get("remedy", "")).strip())  # type: ignore[union-attr]
        self.assertEqual(list(self.local_appdata.iterdir()), [])

    def test_allow_packaged_shell_skips_the_redirect_guard(self) -> None:
        code, payload = self._setup(
            ["--json", "--allow-packaged-shell", "--port", "0"], redirect=True
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "port_out_of_range")  # type: ignore[index]
        self.assertEqual(list(self.local_appdata.iterdir()), [])

    def test_a_normal_localappdata_does_not_fire_the_guard(self) -> None:
        code, payload = self._setup(["--json", "--port", "0"], redirect=False)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "port_out_of_range")  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
