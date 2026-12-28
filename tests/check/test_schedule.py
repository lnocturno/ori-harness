"""Dependent stages share the run budget without reserving CPU identities."""

import contextlib
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ori.check import capabilities, kunit, resources
from ori.check.plan import Coverage, Job, RunPlan, SharedBuild
from ori.check.schedule import run_tasks


class StageScheduling(unittest.TestCase):
    def test_guest_and_three_readers_overlap_after_a_single_export(self):
        names = ("csa", "clang-tidy", "cppcheck")
        plan = RunPlan(Coverage(("build", "test", "analyzers")),
                       (kunit.JOB, *(Job(name, "analyzers") for name in names)),
                       SharedBuild(kunit.JOB.name, kunit.BUILD, frozenset(names)))
        ready = threading.Event()
        concurrent = threading.Barrier(4, timeout=5)
        calls = []

        def launch(name, jobs):
            calls.append(name)
            if name == kunit.BUILD:
                ready.set()
                return
            self.assertTrue(ready.is_set())
            if name == kunit.RUN:
                self.assertEqual(jobs, 8)
            concurrent.wait()

        # The guest can have as many vCPUs as the entire run. Readers must
        # still start without waiting for the guest to return its budget.
        run_tasks(plan.stages, 8, {kunit.RUN: 8}, launch,
                  dependencies=plan.dependencies)
        self.assertEqual(calls[0], kunit.BUILD)
        self.assertCountEqual(calls, plan.stages)

    def test_fractional_budget_rounds_up_the_pool_but_preserves_the_guest(self):
        calls = []
        run_tasks([kunit.RUN, kunit.BUILD], 8.5, {kunit.RUN: 8},
                  lambda *args: calls.append(args), dependencies={kunit.RUN: kunit.BUILD})
        self.assertEqual(calls, [(kunit.BUILD, 9), (kunit.RUN, 8)])

    def test_a_single_reader_and_serial_tests_leave_the_build_pool_intact(self):
        calls = {}
        run_tasks(["build", "reader", "tests"], 24, {"tests": 1}, calls.__setitem__,
                  dependencies={"reader": "build"})
        self.assertEqual(calls, dict(build=24, reader=24, tests=1))

    def test_limits_cap_analyzer_pools_without_reserving_slots(self):
        calls = {}
        run_tasks(["serial", "small", "large"], 12, {}, calls.__setitem__,
                  max_jobs={"serial": 1, "small": 2, "large": 128},
                  dependencies={})
        self.assertEqual(calls, dict(serial=1, small=2, large=6))

    def test_independent_pools_share_cpus_until_the_export_finishes(self):
        calls = {}
        run_tasks(["leaf", "producer", "reader"], 16, {}, calls.__setitem__,
                  dependencies={"reader": "producer"})
        self.assertEqual(calls, dict(leaf=8, producer=8, reader=16))

    def test_bad_dependencies_fail_without_spinning(self):
        for deps in ({"a": "missing"}, {"a": "b", "b": "a"}):
            with self.assertRaisesRegex(ValueError, "unresolvable"):
                run_tasks(["a", "b"], 4, {}, Mock(), dependencies=deps)


class RunSlices(unittest.TestCase):
    def test_scopes_share_only_their_own_run_slice(self):
        def scope(run, stage):
            return resources.stage_scope(Path(run, "reports", stage, "console.log")).split("/")

        parent, build = scope("ori-check.a_b", "build")
        other, guest = scope("ori-check.a_b", "guest")
        self.assertEqual(parent, other)
        self.assertNotEqual(build, guest)
        self.assertNotEqual(parent, scope("ori-check.c_d", "build")[0])
        self.assertRegex(parent, r"^oricheck-[a-z0-9]+\.slice$")

    def test_run_limits_and_cleanup_on_exception(self):
        for percent in (250, 4000):
            budget = resources.Budget(percent, 12 << 30, 275)
            with (self.subTest(percent=percent), patch.object(resources.sp, "run") as run,
                  patch.object(os, "sched_getaffinity", return_value=range(40))):
                with self.assertRaises(InterruptedError), resources.run_slice("test.slice", budget):
                    raise InterruptedError()
                start, stop = (c.args[0] for c in run.call_args_list)
                self.assertEqual(start[start.index("CPUWeight") + 2], "275")
                self.assertEqual(start[start.index("MemoryMax") + 2], str(12 << 30))
                if percent == 4000:
                    self.assertNotIn("CPUQuotaPerSecUSec", start)
                else:
                    self.assertEqual(start[start.index("CPUQuotaPerSecUSec") + 2], "2500000")
                self.assertEqual(stop, ["systemctl", "stop", "test.slice"])
        command = resources.scope_command("test.slice", 9)
        self.assertIn("--slice=test.slice", command)
        self.assertIn("CPUWeight=100", command)
        self.assertIn("MemoryMax=9G", command)

    def test_probe_rejects_missing_or_ineffective_controllers(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(capabilities, "SLICE", Path(tmp)),
              patch.object(capabilities, "run_slice", return_value=contextlib.nullcontext()),
              patch.object(capabilities.shutil, "which", return_value=True),
              patch.object(capabilities, "scope_command",
                           return_value=["sh", "-c", 'shift 2; exec "$@"', "scope"])):
            # Strip systemd's --unit argument and execute the real probe on a fake cgroup.
            prefix = f"oricheck-probe{os.getpid()}"
            parent = Path(tmp, prefix + ".slice")
            scope = parent / (prefix + ".scope")
            scope.mkdir(parents=True)
            self.assertIsNone(capabilities.stage_limits(os.environ))
            (scope / "memory.max").write_text("1073741824\n")
            (parent / "cpu.max").write_text("max 100000\n")
            (parent / "memory.max").write_text("2147483648\n")
            (parent / "cpu.weight").write_text("200\n")
            (Path(tmp) / "cpu.max").write_text("max 100000\n")
            (Path(tmp) / "memory.max").write_text("max\n")
            self.assertIsNone(capabilities.stage_limits(os.environ))
            (parent / "cpu.max").write_text("50000 100000\n")
            self.assertEqual(capabilities.stage_limits(os.environ), {})
            (Path(tmp) / "cpu.max").write_text("175000 50000\n")
            (Path(tmp) / "memory.max").write_text(str(8 << 30))
            self.assertEqual(capabilities.stage_limits(os.environ),
                             dict(cpu_percent=350, memory_bytes=8 << 30))
            for file in ("memory.max", "cpu.weight", scope / "memory.max"):
                path = parent / file
                data = path.read_text()
                path.write_text("max\n")
                self.assertIsNone(capabilities.stage_limits(os.environ))
                path.write_text(data)

    def test_failed_slice_creation_does_not_stop_an_existing_run(self):
        error = subprocess.CalledProcessError(1, ["busctl"])
        with patch.object(resources.sp, "run", side_effect=error) as run:
            with (self.assertRaises(subprocess.CalledProcessError),
                  resources.run_slice("x.slice", resources.Budget(400, 8 << 30))):
                self.fail("admitted a worker without its own slice")
            run.assert_called_once()
