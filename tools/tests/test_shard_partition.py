"""The CI shards are a stable partition of the discovered suite.

Discovery here is the same call the runner uses, so load_tests is included.
The test that walks the suite is @slow_test: the fast tier does not need to
build the whole suite a second time.
"""

from __future__ import annotations

import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests import _shard, _shards_at_once
from tests._tiers import slow_test

_SHARD_FILE = Path(__file__).resolve().parent / "_shard.py"
_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "tests.yml"


def _ci_shards() -> tuple[list[int], int]:
    """Every shard the matrix of tests.yml runs, and how many there are."""
    text = _WORKFLOW.read_text(encoding="utf-8")
    matrix = re.findall(r"^ +shard: \[([\d, ]+)\]$", text, re.MULTILINE)
    commands = re.findall(
        r'-B tests/_shards_at_once\.py "\$\{\{ matrix\.shard \}\}/(\d+)" (\d+)', text
    )
    if len(matrix) != 1 or len(commands) != 1:
        raise AssertionError(
            f"tests.yml: expected one shard matrix and one shard command, found {matrix} and {commands}"
        )
    jobs = [int(number) for number in matrix[0].split(",")]
    count, processes = int(commands[0][0]), int(commands[0][1])
    shards = sorted(
        number
        for job in jobs
        for number in _shards_at_once.shard_numbers(job, count, processes)
    )
    return shards, count * processes


_DRIVER = """\
import importlib.util
import sys
import unittest

spec = importlib.util.spec_from_file_location("shard_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
suite = unittest.TestLoader().discover("tests", pattern="test*.py", top_level_dir=".")
try:
    groups = module.groups_from_suite(suite)
except Exception as exc:
    if type(exc).__name__ != "UnsupportedSuite":
        raise
    print(exc, file=sys.stderr)
    raise SystemExit(1)
code = module.run_assigned(
    groups, index=1, count=1, list_only=False
)
raise SystemExit(code)
"""

# Runs shard argv[2]/argv[3] of whatever tests/ discover finds in cwd.
_SHARD_RUN = """\
import importlib.util
import sys
import unittest

spec = importlib.util.spec_from_file_location("shard_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
suite = unittest.TestLoader().discover("tests", pattern="test*.py", top_level_dir=".")
try:
    groups = module.groups_from_suite(suite)
except Exception as exc:
    if type(exc).__name__ != "UnsupportedSuite":
        raise
    print(exc, file=sys.stderr)
    raise SystemExit(1)
code = module.run_assigned(
    groups,
    index=int(sys.argv[2]),
    count=int(sys.argv[3]),
    list_only=False,
)
raise SystemExit(code)
"""

# Independent of tests._shard.iter_tests: an iterative walk, and it grades the
# runner by the original suite objects, not by the runner's own leaf list.
_PARTITION_DRIVER = """\
import importlib.util
import sys
import unittest

spec = importlib.util.spec_from_file_location("shard_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def stable_children(item, stack):
    # Independent of tests._shard. A TestCase is the object unittest calls.
    # A suite counts only when two walks yield the same objects. One pass is
    # not an expectation: walking it changes the run.
    if isinstance(item, unittest.case.TestCase):
        return None
    if id(item) in stack:
        return ()
    try:
        first_iter = iter(item)
    except TypeError:
        return None
    if first_iter is item:
        raise RuntimeError(
            "single-pass iterable %s.%s" % (item.__class__.__module__, item.__class__.__qualname__)
        )
    first = tuple(first_iter)
    second_iter = iter(item)
    if second_iter is item:
        raise RuntimeError(
            "single-pass iterable %s.%s"
            % (item.__class__.__module__, item.__class__.__qualname__)
        )
    second = tuple(second_iter)
    if len(first) != len(second) or any(left is not right for left, right in zip(first, second)):
        raise RuntimeError(
            "two walks differ %s.%s" % (item.__class__.__module__, item.__class__.__qualname__)
        )
    return tuple(child for child in first if child is not item)


def leaves(item):
    pending = [(item, ())]
    while pending:
        current, stack = pending.pop()
        try:
            children = stable_children(current, stack)
        except RuntimeError as exc:
            print("UNWALKABLE %s" % exc)
            raise SystemExit(1)
        if children is None:
            yield current
            continue
        deeper = stack + (id(current),)
        pending.extend(reversed([(child, deeper) for child in children]))


def module_name(test):
    # suite.py: test.__class__.__module__, not type(test).
    kind = test.__class__
    if kind.__module__ == "unittest.loader" and kind.__name__ in {"_FailedTest", "ModuleSkipped"}:
        method = getattr(test, "_testMethodName", None)
        if isinstance(method, str) and method:
            return method
    name = getattr(kind, "__module__", None)
    if isinstance(name, str) and name:
        return name
    return test.id().rsplit(".", 1)[0]


suite = unittest.TestLoader().discover("tests", pattern="test*.py", top_level_dir=".")
assigned = module.assign_groups(module.groups_from_suite(suite), 4)
owner = {}
for shard_index, shard in enumerate(assigned):
    for group in shard:
        for original in group.suites:
            for test in leaves(original):
                owner[id(test)] = shard_index

by_module = {}
missing = False
for test in leaves(suite):
    shard_index = owner.get(id(test))
    if shard_index is None:
        missing = True
        print("MISSING %s" % test.id())
        continue
    by_module.setdefault(module_name(test), set()).add(shard_index)

split = False
for name in sorted(by_module):
    shards = sorted(by_module[name])
    print(
        "MODULE %s shards=%s count=%s"
        % (name, ",".join(str(item) for item in shards), len(shards))
    )
    if len(shards) != 1:
        split = True
raise SystemExit(1 if missing or split else 0)
"""


class ShardSpecTest(unittest.TestCase):
    def test_parse_shard_spec(self) -> None:
        self.assertEqual(_shard.parse_shard_spec("1/4"), (1, 4))
        self.assertEqual(_shard.parse_shard_spec("4/4"), (4, 4))
        for text in ("0/4", "1/0", "5/4", "1/4/2", "1-4", ""):
            with self.assertRaises(ValueError):
                _shard.parse_shard_spec(text)

    def test_a_bad_spec_exits_nonzero_without_running(self) -> None:
        self.assertEqual(_shard.main([]), 2)
        self.assertEqual(_shard.main(["nope"]), 2)
        self.assertEqual(_shard.main(["--list"]), 2)

    def test_an_empty_shard_is_an_error(self) -> None:
        with redirect_stderr(io.StringIO()) as captured:
            code = _shard.run_assigned([], index=1, count=4, list_only=True)
        self.assertEqual(code, 1)
        self.assertIn("no tests", captured.getvalue())


class CiShardsTest(unittest.TestCase):
    def test_the_workflow_runs_every_shard(self) -> None:
        shards, total = _ci_shards()
        self.assertEqual(
            sorted(shards),
            list(range(1, total + 1)),
            "a shard left out of the matrix never runs",
        )


class SameShardTest(unittest.TestCase):
    """Modules that use one thing of the whole machine run in turn, in one shard."""

    def test_the_modules_of_an_entry_are_one_group(self) -> None:
        cases = [
            type("Probe", (unittest.TestCase,), {"__module__": name, "test_it": lambda self: None})
            for name in ("tests.test_a", "tests.test_b", "tests.test_c")
        ]
        suite = unittest.TestSuite(unittest.TestSuite([case("test_it")]) for case in cases)
        with mock.patch.object(_shard, "SAME_SHARD", (("tests.test_a", "tests.test_c"),)):
            groups = _shard.groups_from_suite(suite)
        self.assertEqual(
            [group.modules for group in groups],
            [("tests.test_a", "tests.test_c"), ("tests.test_b",)],
        )

    def test_every_module_that_mounts_a_drive_is_in_the_same_entry(self) -> None:
        here = Path(__file__)
        mounting = {
            f"tests.{path.stem}"
            for path in here.parent.glob("test_*.py")
            if path != here and '["subst"' in path.read_text(encoding="utf-8")
        }
        self.assertIn(
            mounting,
            [set(entry) for entry in _shard.SAME_SHARD],
            "a drive letter is the same for the whole machine: list these modules together",
        )


_PRINT_CHILD = "import sys\nprint('child output ' + sys.argv[1])\n"
_FAIL_CHILD = (
    "import sys\n"
    "print('child output ' + sys.argv[1])\n"
    "raise SystemExit(1 if sys.argv[1] == %r else 0)\n"
)
_TOGETHER_CHILD = """\
import os
import sys
import time

root, shard = sys.argv[1], sys.argv[2]
open(os.path.join(root, shard.replace("/", "_")), "w").close()
deadline = time.monotonic() + 30
while len(os.listdir(root)) < 3:
    if time.monotonic() > deadline:
        raise SystemExit(1)
    time.sleep(0.05)
"""
_ENV_CHILD = """\
import json
import os
import sys

out, shard = sys.argv[1], sys.argv[2]
values = {name: os.environ.get(name, "") for name in ("TEMP", "TMP", "TMPDIR", "LOCALAPPDATA")}
values["exists"] = os.path.isdir(values["TEMP"])
with open(os.path.join(out, shard.replace("/", "_") + ".json"), "w", encoding="utf-8") as handle:
    json.dump(values, handle)
"""
_HOLDER_CHILD = """\
import subprocess
import sys

pid_file = sys.argv[1]
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
with open(pid_file, "w", encoding="utf-8") as handle:
    handle.write(str(grandchild.pid))
print("holder finished")
"""


def _run_at_once_captured(shards: list[str], command: list[str]) -> tuple[int, str]:
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", write_through=True)
    with redirect_stdout(stream):
        code = _shards_at_once.run_at_once(shards, command)
    stream.flush()
    return code, buffer.getvalue().decode("utf-8", "replace")


def _kill_grandchild(pid: int, log: Path) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for _ in range(20):
        try:
            log.unlink()
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)


class ShardsAtOnceTest(unittest.TestCase):
    @slow_test
    def test_all_children_pass(self) -> None:
        shards = ["1/3", "2/3", "3/3"]
        command = [sys.executable, "-B", "-c", _PRINT_CHILD]
        code, output = _run_at_once_captured(shards, command)
        self.assertEqual(code, 0, output)
        for shard in shards:
            self.assertIn(f"===== shard {shard}: exit 0, ", output)
            self.assertIn(f"child output {shard}", output)
        self.assertEqual(output.strip().splitlines()[-1], "all shards passed")

    @slow_test
    def test_one_failing_child_is_named_last(self) -> None:
        shards = ["1/3", "2/3", "3/3"]
        command = [sys.executable, "-B", "-c", _FAIL_CHILD % "2/3"]
        code, output = _run_at_once_captured(shards, command)
        self.assertEqual(code, 1, output)
        for shard in ("1/3", "3/3"):
            self.assertIn(f"child output {shard}", output)
        self.assertIn("===== shard 2/3: exit 1, ", output)
        last = output.strip().splitlines()[-1]
        self.assertIn("2/3", last)
        self.assertNotIn("1/3", last)
        self.assertNotIn("3/3", last)

    def test_a_shard_that_cannot_start_is_a_failure(self) -> None:
        # The tests of that shard did not run: it must never read as a pass.
        with mock.patch.object(threading, "excepthook"):
            code, output = _run_at_once_captured(["1/2", "2/2"], ["no-such-program"])
        self.assertEqual(code, 1, output)
        self.assertEqual(output.strip().splitlines()[-1], "failed shards: 1/2, 2/2")

    @slow_test
    def test_children_run_at_the_same_time(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shards-at-once-") as tmp:
            shards = ["1/3", "2/3", "3/3"]
            command = [sys.executable, "-B", "-c", _TOGETHER_CHILD, tmp]
            code, output = _run_at_once_captured(shards, command)
        self.assertEqual(code, 0, output)

    @slow_test
    def test_each_child_has_its_own_temp(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shards-env-") as tmp:
            shards = ["1/3", "2/3", "3/3"]
            command = [sys.executable, "-B", "-c", _ENV_CHILD, tmp]
            code, output = _run_at_once_captured(shards, command)
            self.assertEqual(code, 0, output)
            seen = [
                json.loads(
                    Path(tmp, shard.replace("/", "_") + ".json").read_text(encoding="utf-8")
                )
                for shard in shards
            ]
        temps = [item["TEMP"] for item in seen]
        self.assertEqual(len(set(temps)), 3, temps)
        for item in seen:
            self.assertTrue(item["exists"], item)
            self.assertEqual(item["TMP"], item["TEMP"])
            self.assertEqual(item["TMPDIR"], item["TEMP"])
            self.assertEqual(item["LOCALAPPDATA"], os.environ.get("LOCALAPPDATA"))
            self.assertFalse(Path(item["TEMP"]).exists(), f"{item['TEMP']} was not deleted")

    @slow_test
    def test_output_held_by_a_grandchild_does_not_block(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shards-holder-") as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            log = Path(tempfile.gettempdir()) / f"shard-1-1-{os.getpid()}.log"
            started = time.monotonic()
            code, output = _run_at_once_captured(
                ["1/1"], [sys.executable, "-B", "-c", _HOLDER_CHILD, str(pid_file)]
            )
            elapsed = time.monotonic() - started
            pid = int(pid_file.read_text(encoding="utf-8"))
            self.addCleanup(_kill_grandchild, pid, log)
        self.assertEqual(code, 0, output)
        self.assertLess(elapsed, 10, f"run_at_once waited for the grandchild: {elapsed:.1f} s")
        self.assertIn("holder finished", output)

    def test_main_rejects_wrong_arguments_without_starting_anything(self) -> None:
        cases = [
            [],
            ["1/3"],
            ["1/3", "4", "extra"],
            ["0/3", "2"],
            ["4/3", "2"],
            ["1/0", "2"],
            ["1/3", "0"],
            ["1/3", "-2"],
            ["1/3", "two"],
            ["x/y", "4"],
        ]
        with mock.patch.object(_shards_at_once, "run_at_once") as run:
            for argv in cases:
                with self.subTest(argv=argv):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        code = _shards_at_once.main(argv)
                    self.assertEqual(code, 2)
                    self.assertIn("usage:", err.getvalue())
            run.assert_not_called()

    def test_shard_numbers_cover_the_whole_suite_once(self) -> None:
        self.assertEqual(_shards_at_once.shard_numbers(1, 3, 4), [1, 4, 7, 10])
        self.assertEqual(_shards_at_once.shard_numbers(3, 3, 4), [3, 6, 9, 12])
        numbers = [
            number
            for job in range(1, 4)
            for number in _shards_at_once.shard_numbers(job, 3, 4)
        ]
        self.assertEqual(sorted(numbers), list(range(1, 13)))

    def test_main_runs_the_job_shards_with_the_shard_runner(self) -> None:
        with mock.patch.object(_shards_at_once, "run_at_once", return_value=0) as run:
            self.assertEqual(_shards_at_once.main(["2/3", "4"]), 0)
        run.assert_called_once_with(
            ["2/12", "5/12", "8/12", "11/12"],
            [sys.executable, "-B", "-m", "tests._shard"],
        )


class ShardPartitionTest(unittest.TestCase):
    @slow_test
    def test_the_ci_shards_partition_the_suite_and_stay_stable(self) -> None:
        _, total = _ci_shards()
        suite = _shard.discover_suite()
        groups = _shard.groups_from_suite(suite)
        first = _shard.assign_groups(groups, total)
        second = _shard.assign_groups(
            _shard.groups_from_suite(_shard.discover_suite()), total
        )
        first_names = [_shard.module_names(shard) for shard in first]
        second_names = [_shard.module_names(shard) for shard in second]
        self.assertEqual(first_names, second_names)

        discovered: list[str] = []
        seen: set[str] = set()
        for test in _suite_leaves(suite):
            name = _shard.module_of(test)
            if name not in seen:
                seen.add(name)
                discovered.append(name)
        union = [name for names in first_names for name in names]
        self.assertEqual(sorted(union), sorted(discovered))
        self.assertEqual(len(union), len(set(union)), "a module is on two shards")
        for names in first_names:
            self.assertTrue(names, "a shard has no modules")

        # Ownership comes from walking the original suites, not group.tests.
        # group.tests is the runner's own flattening, so it cannot be the oracle.
        owner: dict[int, int] = {}
        for shard_index, shard in enumerate(first):
            for group in shard:
                for original in group.suites:
                    for test in _suite_leaves(original):
                        self.assertNotIn(id(test), owner, test.id())
                        owner[id(test)] = shard_index
        all_tests = list(_suite_leaves(suite))
        self.assertEqual(
            {id(test) for test in all_tests},
            set(owner),
            "a discovered test is missing from the shards or was added",
        )
        for child in suite:
            tests = list(_suite_leaves(child))
            if not tests:
                continue
            shards = {owner[id(test)] for test in tests}
            self.assertEqual(
                len(shards),
                1,
                f"a discovered module was split across shards: {tests[0].id()}",
            )
        by_module: dict[str, set[int]] = {}
        for test in all_tests:
            by_module.setdefault(_shard.module_of(test), set()).add(owner[id(test)])
        for name, shards in by_module.items():
            self.assertEqual(
                len(shards),
                1,
                f"module {name} was split across shards {sorted(shards)}",
            )

        # Direct children, not the runner's leaf walk. Every discovered child
        # is executed by exactly one shard: none dropped, none duplicated.
        executed_ids = [
            id(original)
            for shard in first
            for group in shard
            for original in group.suites
        ]
        self.assertEqual(
            sorted(executed_ids),
            sorted(_discovered_child_ids(suite)),
            "a discovered child was dropped or duplicated",
        )

        parts: list[str] = []
        for index, shard in enumerate(first, start=1):
            names = _shard.module_names(shard)
            test_count = sum(len(group.tests) for group in shard)
            parts.append(f"{index}: {len(names)} modules, {test_count} tests")
        print("SHARD_SIZES " + "; ".join(parts), flush=True)


def _discovered_child_ids(suite: unittest.TestSuite) -> list[int]:
    """Ids of the suite's own children, in discovery order.

    This does not call tests._shard. The partition check compares the
    runner's assigned suites to this list.
    """
    return [id(child) for child in suite]


def _stable_suite_children(item: object, stack: tuple[int, ...]) -> tuple[object, ...] | None:
    """Children of a repeatable suite, or None when item is a leaf.

    Not tests._shard. A TestCase is the object unittest calls, even if it
    iterates. Two walks must yield the same objects before those objects are
    expectations. A one-pass iterable raises: the walk would change the run,
    so it is not a source of expected tests.
    """
    if isinstance(item, unittest.case.TestCase):
        return None
    if id(item) in stack:
        return ()
    try:
        first_iter = iter(item)  # type: ignore[arg-type]
    except TypeError:
        return None
    kind = item.__class__
    label = f"{kind.__module__}.{kind.__qualname__}"
    if first_iter is item:
        raise RuntimeError(f"single-pass iterable {label}")
    first = tuple(first_iter)
    try:
        second_iter = iter(item)  # type: ignore[arg-type]
    except TypeError as exc:
        raise RuntimeError(f"iteration is not repeatable {label}") from exc
    if second_iter is item:
        raise RuntimeError(f"single-pass iterable {label}")
    second = tuple(second_iter)
    if len(first) != len(second) or any(left is not right for left, right in zip(first, second)):
        raise RuntimeError(f"two walks differ {label}")
    return tuple(child for child in first if child is not item)


def _suite_leaves(item: object):
    """Leaf tests under item.

    Iterative on purpose, and not tests._shard.iter_tests. Expectations come
    from a walk that can be repeated. The regression tests observe the
    processes, not this list.
    """
    pending: list[tuple[object, tuple[int, ...]]] = [(item, ())]
    while pending:
        current, stack = pending.pop()
        children = _stable_suite_children(current, stack)
        if children is None:
            yield current
            continue
        deeper = stack + (id(current),)
        pending.extend(reversed([(child, deeper) for child in children]))


def _one_test_suite(module_name: str) -> unittest.TestSuite:
    """A suite whose only case lives in a fresh module."""
    module = types.ModuleType(module_name)
    sys.modules[module_name] = module

    class Case(unittest.TestCase):
        def test_one(self) -> None:
            pass

    Case.__module__ = module_name
    module.Case = Case
    suite = unittest.TestSuite()
    suite.addTest(Case("test_one"))
    return suite


def _fresh_env() -> dict[str, str]:
    """A child with no -W and no PYTHONWARNINGS, whatever this process inherited."""
    env = os.environ.copy()
    env.pop("PYTHONWARNINGS", None)
    return env


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _toy_exit_codes(root: Path) -> tuple[int, str, int, str]:
    """Exit code and stderr of unittest discover and of one shard, on `root`."""
    driver = root / "_drive_shard.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    env = _fresh_env()
    discover = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    shard = subprocess.run(
        [sys.executable, "-B", str(driver), str(_SHARD_FILE)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return discover.returncode, discover.stderr, shard.returncode, shard.stderr


class ShardRunnerParityTest(unittest.TestCase):
    @slow_test
    def test_load_tests_suite_matches_unittest_discover(self) -> None:
        """A load_tests suite that records an error in its own run().

        The suite also holds a passing test. Flattening runs that test and
        drops the suite's run(), so the shard exits 0 while discover exits 1.
        """
        with tempfile.TemporaryDirectory(prefix="shard-load-tests-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "test_hook.py",
                """
                import sys
                import unittest

                class PassingTest(unittest.TestCase):
                    def test_passes(self):
                        pass

                class HookSuite(unittest.TestSuite):
                    def run(self, result, debug=False):
                        # Held before run(): TestSuite clears its slots after each test.
                        case = next(iter(self))
                        super().run(result, debug=debug)
                        try:
                            raise RuntimeError("load_tests suite ran")
                        except RuntimeError:
                            result.addError(case, sys.exc_info())
                        return result

                def load_tests(loader, tests, pattern):
                    suite = HookSuite()
                    suite.addTest(PassingTest("test_passes"))
                    return suite
                """,
            )
            discover_code, discover_err, shard_code, shard_err = _toy_exit_codes(root)
        self.assertEqual(
            shard_code,
            discover_code,
            f"discover={discover_code} shard={shard_code}\n"
            f"--- discover stderr ---\n{discover_err}\n"
            f"--- shard stderr ---\n{shard_err}",
        )
        self.assertEqual(discover_code, 1)
        self.assertIn("load_tests suite ran", discover_err)
        self.assertIn("load_tests suite ran", shard_err)

    @slow_test
    def test_deprecation_warning_matches_unittest_discover(self) -> None:
        """Without -W, a DeprecationWarning must be emitted, as unittest's CLI does.

        The probe records the warning and fails if the filter swallowed it.
        It does not call simplefilter itself.
        """
        with tempfile.TemporaryDirectory(prefix="shard-warnings-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "test_warn.py",
                """
                import warnings
                import unittest

                class DeprecationFilterTest(unittest.TestCase):
                    def test_deprecation_is_emitted(self):
                        with warnings.catch_warnings(record=True) as caught:
                            warnings.warn("shard-deprecation-probe", DeprecationWarning)
                        emitted = [
                            item for item in caught
                            if issubclass(item.category, DeprecationWarning)
                        ]
                        if not emitted:
                            self.fail("DeprecationWarning was not emitted")
                """,
            )
            discover_code, discover_err, shard_code, shard_err = _toy_exit_codes(root)
        self.assertEqual(
            shard_code,
            discover_code,
            f"discover={discover_code} shard={shard_code}\n"
            f"--- discover stderr ---\n{discover_err}\n"
            f"--- shard stderr ---\n{shard_err}",
        )
        self.assertEqual(discover_code, 0)
        self.assertNotIn("DeprecationWarning was not emitted", shard_err)
        self.assertNotIn("DeprecationWarning was not emitted", discover_err)

    @slow_test
    def test_base_test_suite_keeps_a_module_on_one_shard(self) -> None:
        """A case of module A hidden in a BaseTestSuite stays with A's other case.

        One load_tests suite nests BaseTestSuite -> TestSuite -> case. The other
        holds a second case of the same class directly. Discover runs the class
        and module fixtures once; the four shards must too, and the independent
        walk must see A on a single shard.
        """
        with tempfile.TemporaryDirectory(prefix="shard-base-suite-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            log_path = root / "fixtures.log"
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "cases.py",
                """
                import os
                import unittest

                def _mark(kind):
                    with open(os.environ["SHARD_FIXTURE_LOG"], "a", encoding="utf-8") as handle:
                        handle.write(kind + "\\n")

                def setUpModule():
                    _mark("module-setup")

                def tearDownModule():
                    _mark("module-teardown")

                class Shared(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        _mark("class-setup")

                    @classmethod
                    def tearDownClass(cls):
                        _mark("class-teardown")

                    def test_one(self):
                        _mark("ran-one")

                    def test_two(self):
                        _mark("ran-two")
                """,
            )
            _write(
                root / "tests" / "test_nested.py",
                """
                import unittest
                from tests.cases import Shared

                def load_tests(loader, tests, pattern):
                    inner = unittest.TestSuite()
                    inner.addTest(Shared("test_one"))
                    hidden = unittest.BaseTestSuite()
                    hidden.addTest(inner)
                    outer = unittest.TestSuite()
                    outer.addTest(hidden)
                    return outer
                """,
            )
            _write(
                root / "tests" / "test_direct.py",
                """
                import unittest
                from tests.cases import Shared

                def load_tests(loader, tests, pattern):
                    outer = unittest.TestSuite()
                    outer.addTest(Shared("test_two"))
                    return outer
                """,
            )
            env = _fresh_env()
            env["SHARD_FIXTURE_LOG"] = str(log_path)
            partition = root / "_partition.py"
            partition.write_text(_PARTITION_DRIVER, encoding="utf-8")
            runner = root / "_run_shard.py"
            runner.write_text(_SHARD_RUN, encoding="utf-8")
            graded = subprocess.run(
                [sys.executable, "-B", str(partition), str(_SHARD_FILE)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            log_path.write_text("", encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            control_log = log_path.read_text(encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            shard_codes: list[int] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(runner), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                shard_codes.append(run.returncode)
            shard_log = log_path.read_text(encoding="utf-8")
        self.assertEqual(
            graded.returncode,
            0,
            f"independent walk split a module\n{graded.stdout}\n{graded.stderr}",
        )
        self.assertIn("MODULE tests.cases ", graded.stdout)
        self.assertIn("count=1", graded.stdout.split("MODULE tests.cases ", 1)[1].splitlines()[0])
        self.assertEqual(discover.returncode, 0, discover.stderr)
        for label in ("module-setup", "module-teardown", "class-setup", "class-teardown"):
            self.assertEqual(control_log.count(label), 1, f"control {label}\n{control_log}")
            self.assertEqual(
                shard_log.count(label),
                1,
                f"shards {label} codes={shard_codes}\n{shard_log}",
            )
        self.assertEqual(shard_log.count("ran-one"), 1, shard_log)
        self.assertEqual(shard_log.count("ran-two"), 1, shard_log)

    def test_empty_custom_suite_does_not_pass_a_shard(self) -> None:
        """Three one-test modules plus an empty TestSuite subclass.

        The empty suite has no tests, so it runs on the preceding module's
        shard. The shard that receives no child still exits non-zero. Shards
        that do have tests still pass.
        """
        names = ("shard_reg_a", "shard_reg_b", "shard_reg_c")

        class EmptyCustomSuite(unittest.TestSuite):
            pass

        top = unittest.TestSuite()
        try:
            for name in names:
                top.addTest(_one_test_suite(name))
            top.addTest(EmptyCustomSuite())
            groups = _shard.groups_from_suite(top)
            assigned = _shard.assign_groups(groups, 4)
            counts: list[int] = []
            codes: list[int] = []
            for index, shard in enumerate(assigned, start=1):
                counts.append(
                    sum(
                        sum(1 for _ in _suite_leaves(original))
                        for group in shard
                        for original in group.suites
                    )
                )
                with redirect_stderr(io.StringIO()):
                    codes.append(
                        _shard.run_assigned(groups, index=index, count=4, list_only=False)
                    )
        finally:
            for name in names:
                sys.modules.pop(name, None)
        self.assertEqual(counts.count(0), 1, f"counts={counts} codes={codes}")
        for count, code in zip(counts, codes, strict=True):
            if count == 0:
                self.assertNotEqual(code, 0, f"counts={counts} codes={codes}")
            else:
                self.assertEqual(code, 0, f"counts={counts} codes={codes}")

    @slow_test
    def test_interleaved_module_keeps_discovery_order(self) -> None:
        """Hooks A1, B, A2, with A1 and A2 cases of one module.

        B fails unless it runs after A1 and before A2. Discover keeps that
        order. Grouping may put A1 and A2 in one group, but a shard that
        runs both must still execute the children in discovery order. 1/1
        covers every child; three heavier modules put A and B on one shard
        of four.
        """
        with tempfile.TemporaryDirectory(prefix="shard-order-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "mod_a.py",
                """
                import unittest

                LOG = []

                class Shared(unittest.TestCase):
                    def test_first(self):
                        LOG.append("A1")

                    def test_later(self):
                        LOG.append("A2")
                """,
            )
            _write(
                root / "tests" / "test_a1.py",
                """
                import unittest
                from tests.mod_a import Shared

                def load_tests(loader, tests, pattern):
                    suite = unittest.TestSuite()
                    suite.addTest(Shared("test_first"))
                    return suite
                """,
            )
            _write(
                root / "tests" / "test_b.py",
                """
                import unittest
                from tests.mod_a import LOG

                class Middle(unittest.TestCase):
                    def test_runs_between_a1_and_a2(self):
                        self.assertEqual(
                            LOG,
                            ["A1"],
                            "B ran out of discovery order: %r" % (LOG,),
                        )
                        LOG.append("B")
                """,
            )
            _write(
                root / "tests" / "test_c.py",
                """
                import unittest
                from tests.mod_a import Shared

                def load_tests(loader, tests, pattern):
                    suite = unittest.TestSuite()
                    suite.addTest(Shared("test_later"))
                    return suite
                """,
            )
            for name in ("test_d", "test_e", "test_f"):
                body = ["import unittest", "", "class Pad(unittest.TestCase):"]
                for index in range(5):
                    body.append(f"    def test_{index}(self):")
                    body.append("        pass")
                _write(root / "tests" / f"{name}.py", "\n".join(body) + "\n")
            env = _fresh_env()
            (root / "_drive.py").write_text(_DRIVER, encoding="utf-8")
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            (root / "_part.py").write_text(_PARTITION_DRIVER, encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            whole = subprocess.run(
                [sys.executable, "-B", str(root / "_drive.py"), str(_SHARD_FILE)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            graded = subprocess.run(
                [sys.executable, "-B", str(root / "_part.py"), str(_SHARD_FILE)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )

            def shard_of(module_name: str) -> int:
                prefix = f"MODULE {module_name} "
                for line in graded.stdout.splitlines():
                    if line.startswith(prefix):
                        shards = line.split("shards=", 1)[1].split(" ", 1)[0]
                        parts = [int(item) for item in shards.split(",") if item]
                        self.assertEqual(parts, [parts[0]], line)
                        return parts[0]
                self.fail(f"{module_name} missing from\n{graded.stdout}\n{graded.stderr}")

            shared = shard_of("tests.mod_a")
            self.assertEqual(shard_of("tests.test_b"), shared, graded.stdout)
            placed = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(root / "_run.py"),
                    str(_SHARD_FILE),
                    str(shared + 1),
                    "4",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        detail = (
            f"discover={discover.returncode} 1/1={whole.returncode} "
            f"shared_shard={shared + 1}/4 code={placed.returncode}\n"
            f"--- partition ---\n{graded.stdout}\n"
            f"--- discover stderr ---\n{discover.stderr}\n"
            f"--- 1/1 stderr ---\n{whole.stderr}\n"
            f"--- shared stderr ---\n{placed.stderr}"
        )
        self.assertEqual(graded.returncode, 0, detail)
        self.assertEqual(
            (discover.returncode, whole.returncode, placed.returncode),
            (0, 0, 0),
            detail,
        )

    def test_no_discovered_child_is_dropped_or_duplicated(self) -> None:
        """A standard suite with no leaves is still one of the children.

        The wrapper holds a custom suite and no test cases. A trailing empty
        TestSuite is another child. Both must be assigned once.
        """
        names = ("shard_keep_a", "shard_keep_b")

        class Inner(unittest.TestSuite):
            pass

        wrapper = unittest.TestSuite()
        wrapper.addTest(Inner())
        top = unittest.TestSuite()
        try:
            top.addTest(wrapper)
            for name in names:
                top.addTest(_one_test_suite(name))
            top.addTest(unittest.TestSuite())
            assigned = _shard.assign_groups(_shard.groups_from_suite(top), 4)
            executed = [
                original
                for shard in assigned
                for group in shard
                for original in group.suites
            ]
            discovered = [id(child) for child in top]
        finally:
            for name in names:
                sys.modules.pop(name, None)
        self.assertEqual(
            sorted(id(child) for child in executed),
            sorted(discovered),
            "a discovered child was dropped or duplicated",
        )

    @slow_test
    def test_leafless_wrapper_matches_unittest_discover(self) -> None:
        """load_tests returns a TestSuite whose only child is a custom suite.

        The custom suite has no cases and records an error from run(). Discover
        reports that error. 1/1 and the four shards must too: the wrapper is a
        discovered child, so it runs once on one shard.
        """
        with tempfile.TemporaryDirectory(prefix="shard-wrapper-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            for name in ("test_m1", "test_m2", "test_m3", "test_m4"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class One(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            _write(
                root / "tests" / "test_wrap.py",
                """
                import sys
                import unittest

                class Marker(unittest.TestCase):
                    def test_marker(self):
                        pass

                class Hidden(unittest.TestSuite):
                    def run(self, result, debug=False):
                        super().run(result, debug=debug)
                        case = Marker("test_marker")
                        try:
                            raise RuntimeError("nested custom suite ran")
                        except RuntimeError:
                            result.addError(case, sys.exc_info())
                        return result

                def load_tests(loader, tests, pattern):
                    outer = unittest.TestSuite()
                    outer.addTest(Hidden())
                    return outer
                """,
            )
            env = _fresh_env()
            (root / "_drive.py").write_text(_DRIVER, encoding="utf-8")
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            whole = subprocess.run(
                [sys.executable, "-B", str(root / "_drive.py"), str(_SHARD_FILE)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            codes: list[int] = []
            shard_errs: list[str] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(root / "_run.py"),
                        str(_SHARD_FILE),
                        str(index),
                        "4",
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
                shard_errs.append(run.stderr)
        marker = "nested custom suite ran"
        detail = (
            f"discover={discover.returncode} 1/1={whole.returncode} "
            f"shards={codes}\n"
            f"--- discover stderr ---\n{discover.stderr}\n"
            f"--- 1/1 stderr ---\n{whole.stderr}\n"
            f"--- shard stderr ---\n" + "\n".join(shard_errs)
        )
        self.assertEqual(
            (
                discover.returncode,
                whole.returncode,
                tuple(sorted(codes)),
                marker in discover.stderr,
                marker in whole.stderr,
                sum(marker in err for err in shard_errs),
            ),
            (1, 1, (0, 0, 0, 1), True, True, 1),
            detail,
        )

    @slow_test
    def test_iterable_adapter_keeps_a_module_on_one_shard(self) -> None:
        """An iterable adapter that is not a BaseTestSuite still hides a case.

        unittest treats anything iter() accepts as a suite (suite.py
        _isnotsuite). One hook nests that adapter around a case of the shared
        module; the other hook holds a second case. Discover runs the module
        and class fixtures once. The shards must too.
        """
        with tempfile.TemporaryDirectory(prefix="shard-adapter-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            log_path = root / "fixtures.log"
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "cases.py",
                """
                import os
                import unittest

                def _mark(kind):
                    with open(os.environ["SHARD_FIXTURE_LOG"], "a", encoding="utf-8") as handle:
                        handle.write(kind + "\\n")

                def setUpModule():
                    _mark("module-setup")

                def tearDownModule():
                    _mark("module-teardown")

                class Shared(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        _mark("class-setup")

                    @classmethod
                    def tearDownClass(cls):
                        _mark("class-teardown")

                    def test_one(self):
                        _mark("ran-one")

                    def test_two(self):
                        _mark("ran-two")
                """,
            )
            _write(
                root / "tests" / "test_adapt.py",
                """
                import unittest
                from tests.cases import Shared

                class Adapter:
                    def __init__(self, inner):
                        self._inner = inner

                    def __iter__(self):
                        return iter(self._inner)

                    def __call__(self, result):
                        return self._inner(result)

                def load_tests(loader, tests, pattern):
                    inner = unittest.TestSuite()
                    inner.addTest(Shared("test_one"))
                    outer = unittest.TestSuite()
                    outer.addTest(Adapter(inner))
                    return outer
                """,
            )
            _write(
                root / "tests" / "test_direct.py",
                """
                import unittest
                from tests.cases import Shared

                def load_tests(loader, tests, pattern):
                    outer = unittest.TestSuite()
                    outer.addTest(Shared("test_two"))
                    return outer
                """,
            )
            for name in ("test_pad1", "test_pad2"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class Pad(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            env = _fresh_env()
            env["SHARD_FIXTURE_LOG"] = str(log_path)
            (root / "_drive.py").write_text(_DRIVER, encoding="utf-8")
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            control = log_path.read_text(encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            codes: list[int] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(root / "_run.py"), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
            shard_log = log_path.read_text(encoding="utf-8")
        detail = f"discover={discover.returncode} shards={codes}\n{discover.stderr}\n{shard_log}"
        self.assertEqual(discover.returncode, 0, detail)
        for label in ("module-setup", "module-teardown", "class-setup", "class-teardown"):
            self.assertEqual(control.count(label), 1, f"control {label}\n{detail}")
            self.assertEqual(shard_log.count(label), 1, f"shards {label}\n{detail}")
        self.assertEqual(shard_log.count("ran-one"), 1, detail)
        self.assertEqual(shard_log.count("ran-two"), 1, detail)

    @slow_test
    def test_empty_iterable_adapter_does_not_pass_a_shard(self) -> None:
        """An empty iterable adapter is a suite with no tests, not a passing run.

        Three ordinary modules fill three shards. The adapter used to count as
        a leaf, land on the remaining shard, print Ran 0 tests and exit 0.
        """
        with tempfile.TemporaryDirectory(prefix="shard-empty-adapter-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            log_path = root / "fixtures.log"
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "test_empty.py",
                """
                import os

                class EmptyAdapter:
                    def __iter__(self):
                        return iter(())

                    def __call__(self, result):
                        with open(os.environ["SHARD_FIXTURE_LOG"], "a", encoding="utf-8") as handle:
                            handle.write("empty-adapter\\n")
                        return result

                def load_tests(loader, tests, pattern):
                    return EmptyAdapter()
                """,
            )
            for name in ("test_m1", "test_m2", "test_m3"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class One(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            env = _fresh_env()
            env["SHARD_FIXTURE_LOG"] = str(log_path)
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            control = log_path.read_text(encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            codes: list[int] = []
            errs: list[str] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(root / "_run.py"), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
                errs.append(run.stderr)
            shard_log = log_path.read_text(encoding="utf-8")
        zero_codes = [code for code, err in zip(codes, errs, strict=True) if "Ran 0 tests" in err]
        detail = (
            f"discover={discover.returncode} shards={codes} zero={zero_codes}\n"
            f"control={control!r} shards_log={shard_log!r}\n" + "\n".join(errs)
        )
        self.assertEqual(zero_codes, [], detail)
        self.assertEqual(control.count("empty-adapter"), 1, detail)
        self.assertEqual(shard_log.count("empty-adapter"), 1, detail)
        self.assertEqual(discover.returncode, 0, detail)

    @slow_test
    def test_one_pass_adapter_is_refused_not_skipped(self) -> None:
        """A generator held by an adapter runs once under unittest and must not vanish.

        Walking it to partition consumes the generator. Discover still records
        the failure. No shard may exit 0, and the refusal must name the adapter.
        """
        with tempfile.TemporaryDirectory(prefix="shard-oneshot-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "test_boom.py",
                """
                import unittest

                class Boom(unittest.TestCase):
                    def test_fails(self):
                        self.fail("boom-marker")

                class OneShot:
                    def __init__(self, source):
                        self._source = source

                    def __iter__(self):
                        return self._source

                    def __call__(self, result):
                        for test in self._source:
                            test(result)
                        return result

                def load_tests(loader, tests, pattern):
                    case = Boom("test_fails")

                    def source():
                        yield case

                    outer = unittest.TestSuite()
                    outer.addTest(OneShot(source()))
                    return outer
                """,
            )
            for name in ("test_p1", "test_p2", "test_p3", "test_p4"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class Pad(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            env = _fresh_env()
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            codes: list[int] = []
            errs: list[str] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(root / "_run.py"), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
                errs.append(run.stderr)
        detail = f"discover={discover.returncode} shards={codes}\n{discover.stderr}\n" + "\n".join(errs)
        self.assertNotEqual(discover.returncode, 0, detail)
        self.assertIn("boom-marker", discover.stderr, detail)
        self.assertTrue(all(code != 0 for code in codes), detail)
        self.assertTrue(
            all("tests.test_boom.OneShot" in err for err in errs),
            detail,
        )

    @slow_test
    def test_iterable_testcase_matches_unittest_discover(self) -> None:
        """An empty iterable TestCase still runs. The shard must match discover.

        unittest calls the case. A structural count of its iteration sees no
        tests and fails the shard after the case has passed.
        """
        with tempfile.TemporaryDirectory(prefix="shard-itercase-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            log_path = root / "fixtures.log"
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "test_itercase.py",
                """
                import os
                import unittest

                class IteratesEmpty(unittest.TestCase):
                    def __iter__(self):
                        return iter(())

                    def test_runs(self):
                        with open(os.environ["SHARD_FIXTURE_LOG"], "a", encoding="utf-8") as handle:
                            handle.write("ran-iterable\\n")
                """,
            )
            env = _fresh_env()
            env["SHARD_FIXTURE_LOG"] = str(log_path)
            (root / "_drive.py").write_text(_DRIVER, encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            control = log_path.read_text(encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            whole = subprocess.run(
                [sys.executable, "-B", str(root / "_drive.py"), str(_SHARD_FILE)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            shard_log = log_path.read_text(encoding="utf-8")
        detail = (
            f"discover={discover.returncode} shard={whole.returncode}\n"
            f"control={control!r} shard_log={shard_log!r}\n"
            f"{discover.stderr}\n{whole.stderr}"
        )
        self.assertEqual(control.count("ran-iterable"), 1, detail)
        self.assertEqual(shard_log.count("ran-iterable"), 1, detail)
        self.assertEqual(discover.returncode, 0, detail)
        self.assertEqual(whole.returncode, discover.returncode, detail)

    @slow_test
    def test_custom_suite_class_root_is_refused(self) -> None:
        """loader.suiteClass replaces discovery's root. That root must not vanish.

        The hook runs after the module suites exist, so only the root has the
        subclass. Discover records its error. Shards must not exit 0.
        """
        with tempfile.TemporaryDirectory(prefix="shard-suiteclass-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            for name in ("test_a", "test_b", "test_c"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class Pad(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            _write(
                root / "tests" / "test_zhook.py",
                """
                import sys
                import unittest

                class MarkingSuite(unittest.TestSuite):
                    def run(self, result, debug=False):
                        super().run(result, debug)

                        class Probe(unittest.TestCase):
                            def runTest(self):
                                pass

                        try:
                            raise RuntimeError("suiteclass-marker")
                        except RuntimeError:
                            result.addError(Probe(), sys.exc_info())

                class Hook(unittest.TestCase):
                    def test_ok(self):
                        pass

                def load_tests(loader, tests, pattern):
                    loader.suiteClass = MarkingSuite
                    return tests
                """,
            )
            env = _fresh_env()
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            codes: list[int] = []
            errs: list[str] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(root / "_run.py"), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
                errs.append(run.stderr)
        detail = f"discover={discover.returncode} shards={codes}\n{discover.stderr}\n" + "\n".join(errs)
        self.assertNotEqual(discover.returncode, 0, detail)
        self.assertIn("suiteclass-marker", discover.stderr, detail)
        self.assertTrue(all(code != 0 for code in codes), detail)
        self.assertTrue(
            all("tests.test_zhook.MarkingSuite" in err for err in errs),
            detail,
        )

    @slow_test
    def test_loader_class_suite_class_is_refused(self) -> None:
        """type(loader).suiteClass still replaces the root. Every shard refuses.

        The trusted type must not be read from a loader after this assignment.
        Discover records the root's error. No shard may exit 0.
        """
        with tempfile.TemporaryDirectory(prefix="shard-class-suite-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "")
            for name in ("test_a", "test_b", "test_c"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class Pad(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            _write(
                root / "tests" / "test_zclass.py",
                """
                import sys
                import unittest

                class MarkingSuite(unittest.TestSuite):
                    def run(self, result, debug=False):
                        super().run(result, debug)

                        class Probe(unittest.TestCase):
                            def runTest(self):
                                pass

                        try:
                            raise RuntimeError("class-suiteclass-marker")
                        except RuntimeError:
                            result.addError(Probe(), sys.exc_info())

                class Hook(unittest.TestCase):
                    def test_ok(self):
                        pass

                def load_tests(loader, tests, pattern):
                    type(loader).suiteClass = MarkingSuite
                    return tests
                """,
            )
            env = _fresh_env()
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            codes: list[int] = []
            errs: list[str] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(root / "_run.py"), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
                errs.append(run.stderr)
        detail = f"discover={discover.returncode} shards={codes}\n{discover.stderr}\n" + "\n".join(errs)
        self.assertNotEqual(discover.returncode, 0, detail)
        self.assertIn("class-suiteclass-marker", discover.stderr, detail)
        self.assertTrue(all(code != 0 for code in codes), detail)
        self.assertTrue(all("tests.test_zclass.MarkingSuite" in err for err in errs), detail)

    @slow_test
    def test_weakref_proxy_keeps_the_module_together(self) -> None:
        """weakref.proxy(case) belongs to the case's class module, not weakref.

        unittest reads test.__class__.__module__. Discover runs the shared
        fixtures once. The shards must too.
        """
        with tempfile.TemporaryDirectory(prefix="shard-proxy-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            log_path = root / "fixtures.log"
            _write(root / "tests" / "__init__.py", "")
            _write(
                root / "tests" / "cases.py",
                """
                import os
                import unittest

                def _mark(kind):
                    with open(os.environ["SHARD_FIXTURE_LOG"], "a", encoding="utf-8") as handle:
                        handle.write(kind + "\\n")

                def setUpModule():
                    _mark("module-setup")

                def tearDownModule():
                    _mark("module-teardown")

                class Shared(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        _mark("class-setup")

                    @classmethod
                    def tearDownClass(cls):
                        _mark("class-teardown")

                    def test_one(self):
                        _mark("ran-one")

                    def test_two(self):
                        _mark("ran-two")
                """,
            )
            _write(
                root / "tests" / "test_a_proxy.py",
                """
                import unittest
                import weakref
                from tests.cases import Shared

                _alive = []

                def load_tests(loader, tests, pattern):
                    case = Shared("test_one")
                    _alive.append(case)
                    outer = unittest.TestSuite()
                    outer.addTest(weakref.proxy(case))
                    return outer
                """,
            )
            _write(
                root / "tests" / "test_b_direct.py",
                """
                import unittest
                from tests.cases import Shared

                def load_tests(loader, tests, pattern):
                    outer = unittest.TestSuite()
                    outer.addTest(Shared("test_two"))
                    return outer
                """,
            )
            for name in ("test_p1", "test_p2"):
                _write(
                    root / "tests" / f"{name}.py",
                    """
                    import unittest

                    class Pad(unittest.TestCase):
                        def test_ok(self):
                            pass
                    """,
                )
            env = _fresh_env()
            env["SHARD_FIXTURE_LOG"] = str(log_path)
            (root / "_run.py").write_text(_SHARD_RUN, encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            discover = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            control = log_path.read_text(encoding="utf-8")
            log_path.write_text("", encoding="utf-8")
            codes: list[int] = []
            for index in range(1, 5):
                run = subprocess.run(
                    [sys.executable, "-B", str(root / "_run.py"), str(_SHARD_FILE), str(index), "4"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                codes.append(run.returncode)
            shard_log = log_path.read_text(encoding="utf-8")
        detail = f"discover={discover.returncode} shards={codes}\n{discover.stderr}\n{shard_log}"
        self.assertEqual(discover.returncode, 0, detail)
        for label in ("module-setup", "module-teardown", "class-setup", "class-teardown"):
            self.assertEqual(control.count(label), 1, f"control {label}\n{detail}")
            self.assertEqual(shard_log.count(label), 1, f"shards {label}\n{detail}")
        self.assertEqual(shard_log.count("ran-one"), 1, detail)
        self.assertEqual(shard_log.count("ran-two"), 1, detail)

    @slow_test
    def test_real_suite_is_admitted(self) -> None:
        """tests/ is inside the model. A blind partition is not that check."""
        admit = getattr(_shard, "admission_problems", None)
        self.assertTrue(
            callable(admit),
            "runner has no admission check; it partitions every tree",
        )
        self.assertEqual(admit(_shard.discover_suite()), [])


def _no_op_test(self: unittest.TestCase) -> None:
    pass


def _module_group(*parts: tuple[str, int]) -> _shard.Group:
    """A Group of hand-built tests, count tests in each named module."""
    modules: list[str] = []
    tests: list[unittest.TestCase] = []
    for module, count in parts:
        names = [f"test_{index}" for index in range(count)]
        case = type(
            "ProbeCase",
            (unittest.TestCase,),
            {"__module__": module, **dict.fromkeys(names, _no_op_test)},
        )
        modules.append(module)
        tests.extend(case(name) for name in names)
    return _shard.Group(tuple(modules), tuple(tests), (), ())


def _register_probe_module(
    case: unittest.TestCase, root: Path, source: str
) -> tuple[str, Path]:
    name = "test_slowcount_probe_tmp"
    path = root / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    _shard._SLOW_COUNT_CACHE.pop(name, None)
    case.addCleanup(sys.modules.pop, name, None)
    case.addCleanup(_shard._SLOW_COUNT_CACHE.pop, name, None)
    return name, path


class SlowCountGateTest(unittest.TestCase):
    """The substring gate and the per-source cache keep the AST counts."""

    def _temp_module(self, root: Path, source: str) -> tuple[str, Path]:
        return _register_probe_module(self, root, source)

    def test_ascii_source_without_the_name_counts_zero(self) -> None:
        source = "class A:\n    def test_x(self): pass\n"
        self.assertEqual(_shard._slow_tests_in_source(source), 0)

    def test_ascii_source_without_the_name_skips_parse(self) -> None:
        source = "class A:\n    def test_x(self): pass\n"
        with mock.patch.object(
            _shard.ast, "parse", side_effect=AssertionError("ast.parse called")
        ) as parse:
            self.assertEqual(_shard._slow_tests_in_source(source), 0)
        parse.assert_not_called()

    def test_ascii_source_with_the_name_still_parses(self) -> None:
        source = "class A:\n    @slow_test\n    def test_x(self): pass\n"
        with mock.patch.object(_shard.ast, "parse", wraps=_shard.ast.parse) as parse:
            self.assertEqual(_shard._slow_tests_in_source(source), 1)
        parse.assert_called_once()

    def test_nonascii_source_is_parsed_not_shortcut(self) -> None:
        # U+017F NFKC-folds to "s", so this decorator is slow_test to the
        # parser while the ASCII substring never appears in the text.
        source = "class A:\n    @ſlow_test\n    def test_x(self): pass\n"
        self.assertEqual(_shard._slow_tests_in_source(source), 1)

    def test_rewritten_module_recounts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shard-slowcount-") as tmp:
            name, path = self._temp_module(
                Path(tmp), "class A:\n    def test_x(self): pass\n"
            )
            self.assertEqual(_shard.slow_test_count(name), 0)
            path.write_text(
                "from tests._tiers import slow_test\n"
                "class A:\n    @slow_test\n    def test_x(self): pass\n",
                encoding="utf-8",
            )
            self.assertEqual(_shard.slow_test_count(name), 1)

    def test_repeated_same_source_reuses_cached_count(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shard-slowcount-") as tmp:
            name, _path = self._temp_module(
                Path(tmp),
                "class A:\n    @slow_test\n    def test_x(self): pass\n",
            )
            with mock.patch.object(
                _shard.ast, "parse", wraps=_shard.ast.parse
            ) as parse:
                self.assertEqual(_shard.slow_test_count(name), 1)
                self.assertEqual(_shard.slow_test_count(name), 1)
            parse.assert_called_once()


class GroupWeightTest(unittest.TestCase):
    """group_weight turns a group into the seconds it is expected to take."""

    def test_a_measured_module_weighs_its_seconds(self) -> None:
        with mock.patch.dict(_shard.MODULE_SECONDS, {"tests.measured": 40}, clear=True):
            one = _module_group(("tests.measured", 1))
            five = _module_group(("tests.measured", 5))
            self.assertEqual(_shard.group_weight(one), 40)
            self.assertEqual(_shard.group_weight(five), 40)

    def test_any_other_module_weighs_by_its_tests_and_marks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shard-weight-") as tmp:
            name, _path = _register_probe_module(
                self,
                Path(tmp),
                "import unittest\n"
                "from tests._tiers import slow_test\n"
                "class Probe(unittest.TestCase):\n"
                "    @slow_test\n"
                "    def test_slow(self): pass\n"
                "    def test_fast(self): pass\n",
            )
            with mock.patch.dict(_shard.MODULE_SECONDS, {}, clear=True):
                group = _module_group((name, 2))
                self.assertAlmostEqual(
                    _shard.group_weight(group),
                    2 * _shard.TEST_SECONDS + _shard.SLOW_TEST_SECONDS,
                )

    def test_a_group_of_two_modules_adds_both(self) -> None:
        with mock.patch.dict(_shard.MODULE_SECONDS, {"tests.listed": 40}, clear=True):
            group = _module_group(("tests.listed", 2), ("tests.plain", 3))
            self.assertAlmostEqual(
                _shard.group_weight(group),
                40 + 3 * _shard.TEST_SECONDS,
            )

    def test_heavy_modules_go_to_different_shards(self) -> None:
        seconds = {
            "tests.heavy_a": 100,
            "tests.heavy_b": 60,
            "tests.heavy_c": 40,
            "tests.heavy_d": 30,
        }
        with mock.patch.dict(_shard.MODULE_SECONDS, seconds, clear=True):
            groups = [_module_group((name, 1)) for name in seconds]
            groups.append(_module_group(("tests.plain_many", 200)))
            buckets = _shard.assign_groups(groups, 4)
        shard_of = {
            group.modules[0]: index
            for index, bucket in enumerate(buckets)
            for group in bucket
        }
        heavy_shards = {shard_of[name] for name in seconds}
        self.assertEqual(len(heavy_shards), 4, shard_of)
        lightest = min(seconds, key=lambda name: seconds[name])
        self.assertEqual(
            shard_of["tests.plain_many"],
            shard_of[lightest],
            "the plain module did not join the lightest heavy shard",
        )

    def test_every_measured_module_is_a_test_file(self) -> None:
        """A renamed heavy module would silently unbalance the shards."""
        tools = Path(__file__).resolve().parent.parent
        for name in _shard.MODULE_SECONDS:
            with self.subTest(module=name):
                self.assertTrue(
                    (tools / f"{name.replace('.', '/')}.py").is_file(),
                    f"{name} is not a module of the suite: write its new name in "
                    "_shard.MODULE_SECONDS, or take the entry out if it is gone",
                )


# Runs main() of the shard file in argv[1] on whatever tests/ is in cwd.
_SHARD_MAIN = """\
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("shard_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
raise SystemExit(module.main([sys.argv[2]]))
"""


class ShardRunnerReleaseTest(unittest.TestCase):
    @slow_test
    def test_main_frees_a_finished_case_before_the_next_module(self) -> None:
        """A case that has run is freed with what it left on self.

        main() used to hand the run the Groups, whose tests tuple held every
        case of the shard until the process ended. Each kept what setUp built
        (a FastMCP server and its pydantic models): about 1.4 million objects
        by the end of a CI shard, all walked by every full garbage collection,
        which stopped the test threads for up to 1.3 s. A cycle on the case
        makes the check need the collector, as those objects do.
        """
        with tempfile.TemporaryDirectory(prefix="shard-release-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _write(root / "tests" / "__init__.py", "REFS = []\n")
            _write(
                root / "tests" / "test_a_holds.py",
                """
                import unittest
                import weakref

                import tests


                class Payload:
                    pass


                class Holds(unittest.TestCase):
                    def test_holds(self):
                        self.payload = Payload()
                        self.payload.case = self
                        tests.REFS.append(weakref.ref(self.payload))
                """,
            )
            _write(
                root / "tests" / "test_b_checks.py",
                """
                import gc
                import unittest

                import tests


                class Checks(unittest.TestCase):
                    def test_finished_case_was_freed(self):
                        gc.collect()
                        self.assertEqual(len(tests.REFS), 1)
                        self.assertIsNone(tests.REFS[0](), "the finished case is still alive")
                """,
            )
            driver = root / "_main.py"
            driver.write_text(_SHARD_MAIN, encoding="utf-8")
            run = subprocess.run(
                [sys.executable, "-B", str(driver), str(_SHARD_FILE), "1/1"],
                cwd=root,
                env=_fresh_env(),
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Ran 2 tests", run.stderr)


if __name__ == "__main__":
    unittest.main()
