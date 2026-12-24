"""dayzmake in place of AddonBuilder, and the POSIX parts of the worker's build path."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import json
import os
import signal
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

POSIX = os.name != "nt"
if POSIX:
    from dayz_mcp import linux_compat

    linux_compat.install()
    from dayz_mcp import dayz_test_worker, linux_build, native_broker_protocol, server_cli

# The paths are written into the script: the child gets a whitelisted environment,
# so it cannot be told where to log through one of its own variables.
_FAKE_DAYZMAKE = """#!/bin/sh
for last; do :; done
echo "$@" >> "{log}"
[ ! -e "{fail}" ] || {{ echo boom; exit 1; }}
sleep 0.3
printf pbo > "$last"
"""

# A binarizing dayzmake runs Proton as its child; this one leaves a sleep behind.
_FAKE_DAYZMAKE_WITH_CHILD = """#!/bin/sh
sleep 300 &
echo $! > child.pid
wait
"""

# Writes the block it was given, to show what the child inherited.
_FAKE_DAYZMAKE_ENV = """#!/bin/sh
env > "{dump}"
for last; do :; done
printf pbo > "$last"
"""


# A process that is being reaped is X (or x on older kernels) for an instant,
# right after Z; proc(5). Neither is alive for a kill.
_DEAD_STATES = frozenset({"Z", "X", "x"})


def _running(pid: int) -> bool:
    """Alive and not dead: a zombie awaiting init, or one being reaped."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as stream:
            return stream.read().rsplit(")", 1)[1].split()[0] not in _DEAD_STATES
    except FileNotFoundError:
        return False
    except OSError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True


def _gone_soon(pid: int, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while _running(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


class RunningStateTest(unittest.TestCase):
    """_running reads the state field of /proc/<pid>/stat, without a proc."""

    def _running_with(self, state: str) -> bool:
        stat_line = f"4242 (dayzmake) {state} 1 4242 4242 0 -1 4194304\n"
        real_open = open

        def fake_open(file, *args, **kwargs):
            if str(file) == "/proc/4242/stat":
                return io.StringIO(stat_line)
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", fake_open):
            return _running(4242)

    def test_a_zombie_and_a_process_being_reaped_are_not_running(self) -> None:
        # X (or x on older kernels) is what a reaped child shows for an
        # instant right after Z; the kill in a finally then found nobody.
        for state in ("Z", "X", "x"):
            with self.subTest(state=state):
                self.assertFalse(self._running_with(state))
        for state in ("R", "S", "D", "T"):
            with self.subTest(state=state):
                self.assertTrue(self._running_with(state))


@unittest.skipUnless(POSIX, "dayzmake relay")
class RunAddonBuilderTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.log = self.root / "calls"
        self.fail_marker = self.root / "fail"
        patcher = mock.patch.dict(
            os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self._install(_FAKE_DAYZMAKE.format(log=self.log, fail=self.fail_marker))
        self.source = self.root / "src"
        self.source.mkdir()
        self.target = self.root / "mods" / "@M" / "Addons"
        self.payload = {
            "clear": False,
            "pack_only": True,
            "prefix": "M",
            "source": str(self.source),
            "target": str(self.target),
            "temp": str(self.root / "temp"),
        }

    def _install(self, script: str) -> str:
        """Put a fake dayzmake on PATH and pin it, the way a development build is."""
        fake = self.bin_dir / "dayzmake"
        fake.write_text(script)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        digest = hashlib.sha256(fake.read_bytes()).hexdigest()
        os.environ[linux_build.PIN_OVERRIDE_ENV] = digest
        return digest

    def _run(self, **overrides) -> dict:
        raw = linux_build.run_addon_builder(
            {**self.payload, **overrides}, cancelled=lambda: False
        )
        return json.loads(raw)

    def test_pack_only_answers_like_the_native_launcher(self) -> None:
        self.assertEqual(self._run(), {"exit_code": 0, "ok": True, "pbo_size": 3})
        self.assertEqual((self.target / "M.pbo").read_bytes(), b"pbo")
        self.assertEqual([p.name for p in self.target.iterdir()], ["M.pbo"])
        self.assertTrue(self.log.read_text().startswith("pack -f "))

    def test_a_binarizing_build_uses_proton(self) -> None:
        self._run(pack_only=False)
        self.assertTrue(self.log.read_text().startswith("build -f --proton-binarize "))

    def test_the_prefix_is_only_passed_without_a_marker(self) -> None:
        self._run()
        self.assertIn("-e prefix=M", self.log.read_text())
        self.log.unlink()
        (self.source / linux_build.MARKER).write_text("M")
        self._run()
        self.assertNotIn("prefix=", self.log.read_text())

    def test_a_failed_build_keeps_the_old_pbo_and_reports_its_output(self) -> None:
        self.assertTrue(self._run()["ok"])
        sink: list[bytes] = []
        self.fail_marker.touch()
        raw = linux_build.run_addon_builder(
            self.payload, cancelled=lambda: False, output_sink=lambda _c, b: sink.append(b)
        )
        self.assertEqual(json.loads(raw), {"exit_code": 1, "ok": False, "pbo_size": 0})
        self.assertEqual((self.target / "M.pbo").read_bytes(), b"pbo")
        self.assertIn(b"boom", b"".join(sink))

    def test_a_missing_dayzmake_fails_the_build(self) -> None:
        with mock.patch.object(linux_build.shutil, "which", return_value=None):
            self.assertFalse(self._run()["ok"])

    def test_a_binary_that_is_not_the_pinned_one_is_refused(self) -> None:
        os.environ.pop(linux_build.PIN_OVERRIDE_ENV, None)
        sink: list[bytes] = []
        raw = linux_build.run_addon_builder(
            self.payload, cancelled=lambda: False, output_sink=lambda _c, b: sink.append(b)
        )
        self.assertFalse(json.loads(raw)["ok"])
        self.assertIn(b"dayzmake_pin_mismatch", b"".join(sink))
        self.assertFalse(self.log.exists(), "an unpinned binary ran")

    def test_the_pin_matches_the_dependency_lock(self) -> None:
        lock = json.loads(
            (Path(__file__).resolve().parents[1] / "packaged-modules.linux.lock.json").read_text()
        )
        pinned = lock["dayzmake_linux"]
        self.assertEqual(linux_build.DAYZMAKE_SHA256.upper(), pinned["binary_sha256"])
        self.assertEqual(linux_build.DAYZMAKE_VERSION, f"v{pinned['version']}")

    def test_a_relative_path_entry_runs_the_pinned_file_not_the_temp_one(self) -> None:
        # PATH=bin relative to the daemon cwd; a different bin/dayzmake under
        # the build temp must never run.
        daemon_bin = self.root / "daemonbin"
        daemon_bin.mkdir()
        fake = daemon_bin / "dayzmake"
        fake.write_text(_FAKE_DAYZMAKE.format(log=self.log, fail=self.fail_marker))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        digest = hashlib.sha256(fake.read_bytes()).hexdigest()
        os.environ[linux_build.PIN_OVERRIDE_ENV] = digest
        temp_bin = Path(self.payload["temp"]) / "daemonbin"
        temp_bin.mkdir(parents=True)
        impostor_log = self.root / "impostor"
        impostor = temp_bin / "dayzmake"
        impostor.write_text(_FAKE_DAYZMAKE.format(log=impostor_log, fail=self.fail_marker))
        impostor.chmod(impostor.stat().st_mode | stat.S_IXUSR)
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.dict(os.environ, {"PATH": "daemonbin"}):
                # which() resolves relative to this cwd, as the daemon's does.
                with mock.patch.object(
                    linux_build.shutil, "which", return_value="daemonbin/dayzmake"
                ):
                    self.assertTrue(self._run()["ok"])
        finally:
            os.chdir(previous)
        self.assertTrue(self.log.exists())
        self.assertFalse(impostor_log.exists())

    def test_a_swap_after_the_check_never_runs(self) -> None:
        # Swap the PATH file after sealing and before the Popen inside
        # run_addon_builder: the sealed image must still be what runs.
        impostor_log = self.root / "swapped"
        real_sealed = linux_build._sealed_dayzmake

        def swapping_sealed():
            fd, argv0, refusal = real_sealed()
            impostor = self.bin_dir / "dayzmake"
            impostor.write_text(
                _FAKE_DAYZMAKE.format(log=impostor_log, fail=self.fail_marker)
            )
            impostor.chmod(impostor.stat().st_mode | stat.S_IXUSR)
            return fd, argv0, refusal

        with mock.patch.object(linux_build, "_sealed_dayzmake", swapping_sealed):
            self.assertTrue(self._run()["ok"])
        self.assertTrue(self.log.exists(), "the original dayzmake did not run")
        self.assertFalse(impostor_log.exists(), "the swapped-in dayzmake ran")

    def test_a_failure_after_sealing_closes_the_memfd(self) -> None:
        captured: dict[str, int] = {}
        real_sealed = linux_build._sealed_dayzmake

        def capturing_sealed():
            fd, argv0, refusal = real_sealed()
            captured["fd"] = fd
            return fd, argv0, refusal

        with mock.patch.object(linux_build, "_sealed_dayzmake", capturing_sealed):
            with mock.patch.object(
                linux_build.shutil, "rmtree", side_effect=OSError("rmtree failed")
            ):
                with self.assertRaises(OSError):
                    linux_build.run_addon_builder(
                        {**self.payload, "clear": True}, cancelled=lambda: False
                    )
        with self.assertRaises(OSError):
            os.fstat(captured["fd"])

    def test_a_sealed_image_the_kernel_refuses_to_execute_is_reported(self) -> None:
        sink: list[bytes] = []
        with mock.patch.object(
            linux_build.subprocess, "Popen", side_effect=PermissionError("exec refused")
        ):
            raw = linux_build.run_addon_builder(
                self.payload,
                cancelled=lambda: False,
                output_sink=lambda _channel, data: sink.append(data),
            )
        self.assertFalse(json.loads(raw)["ok"])
        self.assertIn(b"dayzmake_sealed_image_unavailable", b"".join(sink))

    def test_a_sealed_image_the_kernel_cannot_exec_is_reported(self) -> None:
        for label, error in (
            ("missing_proc_fd", FileNotFoundError(errno.ENOENT, "no /proc/self/fd")),
            ("incompatible_image", OSError(errno.ENOEXEC, "Exec format error")),
        ):
            with self.subTest(error=label):
                sink: list[bytes] = []
                with mock.patch.object(
                    linux_build.subprocess, "Popen", side_effect=error
                ):
                    raw = linux_build.run_addon_builder(
                        self.payload,
                        cancelled=lambda: False,
                        output_sink=lambda _channel, data: sink.append(data),
                    )
                self.assertFalse(json.loads(raw)["ok"])
                self.assertIn(b"dayzmake_sealed_image_unavailable", b"".join(sink))
                self.assertIn(str(error).encode(), b"".join(sink))

    def test_a_broken_tmpdir_does_not_stop_the_build(self) -> None:
        with mock.patch.dict(os.environ, {"TMPDIR": "/nonexistent/dayz-mcp-tmpdir"}):
            self.assertTrue(self._run()["ok"])

    def test_the_child_gets_a_whitelisted_environment(self) -> None:
        dump = self.root / "env.txt"
        self._install(_FAKE_DAYZMAKE_ENV.format(dump=dump))
        with mock.patch.dict(
            os.environ, {"DAYZ_MCP_TEST_SECRET": "leak", "PROTON": "/opt/proton"}
        ):
            self.assertTrue(self._run()["ok"])
        block = dump.read_text()
        self.assertNotIn("DAYZ_MCP_TEST_SECRET", block)
        self.assertNotIn("leak", block)
        self.assertIn("PROTON=/opt/proton", block)
        self.assertIn("PATH=", block)

    def test_cancel_stops_the_build(self) -> None:
        raw = linux_build.run_addon_builder(self.payload, cancelled=lambda: True)
        self.assertFalse(json.loads(raw)["ok"])
        self.assertFalse((self.target / "M.pbo").exists())
        self.assertFalse(self.log.exists(), "dayzmake started after the cancel")

    def test_cancel_also_kills_what_dayzmake_started(self) -> None:
        self._install(_FAKE_DAYZMAKE_WITH_CHILD)
        child_pid = self.root / "temp" / "child.pid"

        def cancelled() -> bool:
            return child_pid.is_file() and child_pid.read_text().strip() != ""

        raw = linux_build.run_addon_builder(self.payload, cancelled=cancelled)
        self.assertFalse(json.loads(raw)["ok"])
        pid = int(child_pid.read_text())
        try:
            self.assertTrue(_gone_soon(pid), "dayzmake's child outlived the cancel")
        finally:
            if _running(pid):
                os.kill(pid, signal.SIGKILL)

    def test_cancel_kills_a_running_build(self) -> None:
        answers = iter([False])
        raw = linux_build.run_addon_builder(
            self.payload, cancelled=lambda: next(answers, True)
        )
        self.assertFalse(json.loads(raw)["ok"])


@unittest.skipUnless(POSIX, "the worker's POSIX build path")
class WorkerBuildPathTest(unittest.TestCase):
    def test_an_addon_builder_frame_with_posix_paths_round_trips(self) -> None:
        payload = {
            "clear": False,
            "pack_only": True,
            "prefix": "M",
            "source": "/work/src",
            "target": "/work/@M/Addons",
            "temp": "/work/temp",
        }
        frame = native_broker_protocol.encode_request(
            native_broker_protocol.BrokerKind.ADDON_BUILDER, payload
        )
        self.assertEqual(native_broker_protocol.decode_request(frame).payload, payload)

    def test_namespace_from_marker_or_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as source:
            self.assertEqual(dayz_test_worker._read_pbo_namespace(source, "M", None), "M")
            Path(source, linux_build.MARKER).write_text("Custom\n")
            self.assertEqual(dayz_test_worker._read_pbo_namespace(source, "M", None), "Custom")

    def test_a_missing_source_is_refused(self) -> None:
        with self.assertRaises(Exception) as caught:
            dayz_test_worker._read_pbo_namespace("/nonexistent/source", "M", None)
        self.assertIn("build_source_unavailable", str(vars(caught.exception)) + str(caught.exception))

    def test_a_fifo_marker_is_refused_without_blocking(self) -> None:
        # Sol #411 [P2]: a $PBOPREFIX$ FIFO with no writer blocked the open before
        # the S_ISREG check, on the worker's event loop where a cancel cannot run.
        import threading

        with tempfile.TemporaryDirectory() as source:
            fifo = Path(source, linux_build.MARKER)
            os.mkfifo(fifo)
            outcome: dict[str, object] = {}

            def read() -> None:
                try:
                    outcome["namespace"] = dayz_test_worker._read_pbo_namespace(source, "M", None)
                except Exception as error:
                    outcome["error"] = error

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            reader.join(timeout=5.0)
            if reader.is_alive():
                # Release the blocked open (a writer appears) so the thread ends.
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                reader.join(timeout=5.0)
                self.fail("reading a FIFO $PBOPREFIX$ blocked")
        self.assertNotIn("namespace", outcome)
        error = outcome["error"]
        self.assertIn("build_source_unavailable", str(vars(error)) + str(error))

    def test_the_binarize_gate_sees_the_posix_leaf(self) -> None:
        self.assertTrue(dayz_test_worker._binarize_namespace_matches("MyMod", "/a/b/mymod"))
        self.assertFalse(dayz_test_worker._binarize_namespace_matches("MyMod", "/a/b/other"))

    def test_the_build_lock_conflicts_and_releases(self) -> None:
        async def scenario(root: Path) -> None:
            async with server_cli.async_shared_build_lock("t", root=root, wait_s=0):
                with self.assertRaises(server_cli.BuildLockBusy):
                    async with server_cli.async_shared_build_lock("t", root=root, wait_s=0):
                        self.fail("the second holder entered")
            async with server_cli.async_shared_build_lock("t", root=root, wait_s=0):
                pass

        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(Path(root)))

    def test_the_lock_can_be_cancelled(self) -> None:
        async def scenario(root: Path) -> None:
            with self.assertRaises(server_cli.BuildLockCancelled):
                async with server_cli.async_shared_build_lock(
                    "t", root=root, wait_s=0, cancel=lambda: True
                ):
                    self.fail("entered after cancel")

        with tempfile.TemporaryDirectory() as root:
            asyncio.run(scenario(Path(root)))


if __name__ == "__main__":
    unittest.main()
