"""Fresh check statistics are optional evidence, independent of check verdicts."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.check import resources, timing
from ori.check.activity import Activity
from ori.check.occupancy import HostUsage


class ScopeUsage(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(resources, "SLICE", root))
        self.log = root / "reports" / "scan" / "console.log"
        self.scope = root / resources.stage_scope(self.log)
        self.scope.mkdir(parents=True)
        (root / "tmp").mkdir()

    def test_failed_command_keeps_its_status_and_independent_counters(self):
        (self.scope / "cpu.stat").write_text("user_usec 1\nusage_usec 1250000\n")
        (self.scope / "memory.peak").write_text("123456\n")
        rc = resources.accounted(self.log, [sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(rc, 7)
        self.assertEqual(resources.stage_usage(self.log),
                         dict(cpu_seconds=1.25, peak_memory_bytes=123456))
        (self.scope / "cpu.stat").write_text("usage_usec unavailable")
        self.assertEqual(resources.scope_usage(self.scope), dict(peak_memory_bytes=123456))

    def test_unavailable_counters_and_unwritable_receipt_do_not_fail_a_check(self):
        self.assertEqual(resources.scope_usage(self.scope), {})
        self.assertEqual(resources.stage_usage(self.log), {})
        with patch.object(resources, "dump", side_effect=OSError):
            self.assertEqual(resources.accounted(self.log, [sys.executable, "-c", "pass"]), 0)
        resources.usage_file(self.log).write_text("{")
        self.assertEqual(resources.stage_usage(self.log), {})

    def test_sample_only_live_scopes_of_this_run(self):
        other = self.scope.parent / "other"
        other.mkdir()
        for scope, current in ((self.scope, 42), (other, 88)):
            (scope / "memory.current").write_text(str(current))
            (scope / "memory.peak").write_text("900")
        run = self.log.parents[2]
        cfg = dict(project="app", binding="app", snapshot="a" * 40,
                   options=dict(budget=dict(cpu_percent=200)), plan=[{}, {}])
        activity = Activity(run, cfg, 0)
        self.enterContext(patch.object(activity.host, "sample", return_value={"busy_cpus": None}))
        activity.begin("scan", 2, 0)
        activity.begin("gone", 1, 0)
        activity.sample()
        self.assertEqual(activity.peak, 42)
        activity.finish(dict(name="scan", state="PASS"))
        activity.sample()
        self.assertEqual(activity.peak, 42)

    def test_live_cpu_deltas_and_optional_history_are_separate_from_results(self):
        run = self.log.parents[2]
        (run / "reports").mkdir()
        cfg = dict(project="app", binding="osak:app", snapshot="a" * 40,
                   options=dict(budget=dict(cpu_percent=800)), plan=[{}], ref="topic")
        activity = Activity(run, cfg, 10)
        activity.begin("scan", 4, 10)
        self.enterContext(patch.object(activity.host, "sample", return_value={"busy_cpus": 3}))
        for now, seconds in [(11, 3), (12, 4)]:
            for group in self.scope, self.scope.parent:
                (group / "cpu.stat").write_text(f"usage_usec {seconds * 1000000}")
                (group / "memory.current").write_text("256")
            with patch("time.monotonic", return_value=now):
                activity.sample()
        live = json.loads((run / "live.json").read_bytes())
        self.assertEqual(live["kind"], "osak")
        self.assertEqual(live["cpus"], 1)
        self.assertEqual(live["average_cpus"], 2)
        self.assertEqual(live["stages"], [dict(name="scan", jobs=4, seconds=2, cpus=1,
                                               average_cpus=2, memory_bytes=256)])
        self.assertEqual(len((run / "reports/usage.jsonl").read_text().splitlines()), 2)
        activity.finish(dict(name="scan", state="FAIL"))
        (self.scope.parent / "cpu.stat").unlink()
        activity.sample()
        live = json.loads((run / "live.json").read_bytes())
        self.assertEqual(live["finished"], {"scan": "FAIL"})
        self.assertEqual(live["stages"], [])
        self.assertIsNone(live["cpus"])
        self.assertFalse((run / "reports/progress.json").exists())


class HostCounters(unittest.TestCase):
    def test_guest_time_is_already_in_user_time_and_pressure_can_be_missing(self):
        proc = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (proc / "meminfo").write_text("MemTotal: 1024 kB\nMemAvailable: 600 kB\n")
        (proc / "pressure").mkdir()
        (proc / "pressure/cpu").write_text("some avg10=9.8 avg60=2.2 total=1200")
        usage = HostUsage(proc)
        (proc / "stat").write_text("cpu  10 0 0 0 0 0 0 0 5 0\ncpu0\ncpu1\n")
        self.assertIsNone(usage.sample()["busy_cpus"])
        (proc / "stat").write_text("cpu  160 0 0 25 25 0 0 0 65 0\ncpu0\ncpu1\n")
        result = usage.sample()
        self.assertEqual(result["busy_cpus"], 1.5)
        self.assertEqual(result["cpus"], 2)
        self.assertEqual(result["available_bytes"], 600 * 1024)
        self.assertEqual(result["pressure"], {"cpu": 9.8})
        self.assertIsNone(usage.sample()["busy_cpus"])


class Timings(unittest.TestCase):
    def test_repeated_host_attempts_and_verification_partition_total_time(self):
        with patch.object(timing.time, "monotonic", side_effect=[10, 11, 12, 14, 17, 25, 30, 32]):
            timer = timing.Timeline()
            for phase in ("host", "probe", "host", "worker", "collect", "verify"):
                timer.switch(phase)
            total, phases = timer.finish()
        self.assertEqual(total, 22)
        self.assertEqual(phases, dict(setup=1, host=4, probe=2, worker=8, collect=5, verify=2))

    def test_parallel_cpu_cost_uses_wall_time_and_does_not_count_blocked_jobs(self):
        worker = dict(budget=dict(cpu_percent=400), seconds=10, setup_seconds=1)
        stages = [
            dict(name="later", started_after_seconds=6, run_seconds=4, cpu_seconds=8,
                 jobs=2, dependency_seconds=2, queue_seconds=2),
            dict(name="earlier", started_after_seconds=1, run_seconds=9, cpu_seconds=12,
                 jobs=2, dependency_seconds=0, queue_seconds=0),
            dict(name="skipped", state="BLOCKED"),
        ]
        stats = timing.statistics(worker, stages)
        self.assertEqual(stats["cpu_seconds"], 20)
        self.assertEqual(stats["average_cpus"], 2)
        self.assertEqual(stats["cpu_budget_percent"], 50)
        self.assertEqual(timing.timeline(stages[0], 10, width=10), "    ..####")
        tiny = dict(stages[0], started_after_seconds=9.9, run_seconds=0.01)
        self.assertTrue(timing.timeline(tiny, 10, width=10).endswith("#"))
        stats["phases_seconds"] = dict(worker=10, verify=1)
        report = dict(seconds=11, stages=stages, statistics=stats)
        text = "\n".join(timing.timing_lines(report))
        self.assertLess(text.index("earlier"), text.index("later"))
        self.assertNotIn("skipped", text)
        self.assertIn("2.00/4 CPUs", text)
        worker["budget"]["cpu_percent"] = 250
        self.assertEqual(timing.statistics(worker, stages)["cpu_budget_percent"], 80)
        del stages[1]["cpu_seconds"]
        self.assertNotIn("average_cpus", timing.statistics(worker, stages))
        self.assertEqual(list(timing.timing_lines({})), [])

    def test_stage_bytes_exclude_symlinks_and_metadata(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "input.json").write_bytes(b"abcdef")
        (root / "scan/logs").mkdir(parents=True)
        (root / "scan/logs/test").write_bytes(b"abc")
        (root / "scan/link").symlink_to(root / "input.json")
        self.assertEqual(timing.collected_bytes(root, ["scan", "missing"]), 3)
