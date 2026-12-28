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
from ori.check.checks import check_pools
from ori.check.plan import Coverage, Executor, Job, RunPlan, SharedBuild, Stage
from ori.check.schedule import run_tasks
from ori.osak.plan import scan_pools
from tests.check.check_fixtures import fixture


class StageScheduling(unittest.TestCase):
    def test_guest_and_three_readers_overlap_after_a_single_export(self):
        names = ("csa", "clang-tidy", "cppcheck")
        plan = RunPlan(Coverage(("build", "test", "analyzers")),
                       (kunit.JOB, *(Job(name, "analyzers") for name in names)),
                       SharedBuild(kunit.JOB.name, kunit.BUILD, frozenset(names)))
        ready = threading.Event()
        concurrent = threading.Barrier(4, timeout=5)
        calls = []

        def launch(name):
            calls.append(name)
            if name == kunit.BUILD:
                ready.set()
                return
            self.assertTrue(ready.is_set())
            concurrent.wait()

        run_tasks(plan.stages, launch, dependencies=plan.dependencies)
        self.assertEqual(calls[0], kunit.BUILD)
        self.assertCountEqual(calls, plan.stages)

    def test_bad_dependencies_fail_without_spinning(self):
        for deps in ({"a": "missing"}, {"a": "b", "b": "a"}):
            with self.assertRaisesRegex(ValueError, "unresolvable"):
                run_tasks(["a", "b"], Mock(), dependencies=deps)


class StagePools(unittest.TestCase):
    def test_only_cores_reachable_from_the_affinity_mask_count(self):
        def topology(path):
            siblings = {"cpu1": "1,21", "cpu21": "1,21", "cpu25": "5,25"}
            self.assertEqual(path.name, "core_cpus_list")
            if path.parents[1].name not in siblings:
                raise FileNotFoundError(path)
            return siblings[path.parents[1].name] + "\n"

        with (patch.object(os, "sched_getaffinity", return_value={1, 21, 25, 30, 35}),
              patch.object(Path, "read_text", autospec=True, side_effect=topology)):
            # One SMT pair, one partial pair and two CPUs without topology.
            self.assertEqual(resources.physical_cores(), 4)

    def test_independent_builds_do_not_shrink_the_module_pool(self):
        plan = fixture("app").checks.plan("app").resolve(None)
        for cores, width in ((20, 20), (40, 40), (4, 4)):
            with self.subTest(cores=cores):
                pools = check_pools(plan, cpus=40, cores=cores, guest_cpus=8)
                for name in (kunit.BUILD, "kernel", "cli", "plugin"):
                    self.assertEqual(pools[name], resources.StagePool(width, 1000))
                self.assertEqual(pools[kunit.RUN], resources.StagePool(8, 100))

    def test_command_caps_and_sub_cpu_quota(self):
        step = Stage("small", Executor.COMMAND, max_jobs=2)
        plan = RunPlan(Coverage(("build",)), (Job("small", "build", (step,)),))
        for cpus, width in ((40, 2), (0.25, 1)):
            pools = check_pools(plan, cpus=cpus, cores=20, guest_cpus=None)
            self.assertEqual(pools["small"], resources.StagePool(width, 1000))

    def test_fractional_budget_rounds_up_the_pool_but_preserves_the_guest(self):
        plan = RunPlan(Coverage(("build", "test")), (kunit.JOB,))
        pools = check_pools(plan, cpus=8.5, cores=12, guest_cpus=8)
        self.assertEqual(pools[kunit.BUILD].jobs, 9)
        self.assertEqual(pools[kunit.RUN].jobs, 8)

    def test_limits_cap_analyzer_pools_without_reserving_slots(self):
        jobs = tuple(Job(n, "analyzers", (Stage(n, max_jobs=limit),))
                     for n, limit in (("serial", 1), ("small", 2), ("large", 128)))
        plan = RunPlan(Coverage(("analyzers",)), jobs)
        pools = scan_pools(plan, cpus=12)
        self.assertEqual({n: p.jobs for n, p in pools.items()}, dict(serial=1, small=2, large=6))

    def test_parallel_scans_share_cpus_until_the_export_finishes(self):
        export = Job("build", "analyzers", (Stage("build", Executor.EXPORT),))
        reader = Job("reader", "analyzers")
        for others, width in (((), 16), ((Job("leaf", "analyzers"),), 8)):
            plan = RunPlan(Coverage(("analyzers",)), (export, reader, *others),
                           SharedBuild("build", "build", frozenset({"reader"})))
            pools = scan_pools(plan, cpus=16)
            self.assertEqual(pools["reader"].jobs, 16)
            self.assertEqual(pools["build"].jobs, width)
            for job in others:
                self.assertEqual(pools[job.name].jobs, width)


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
        command = resources.scope_command("test.slice", None, weight=1000)
        self.assertIn("CPUWeight=1000", command)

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
