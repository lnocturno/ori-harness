"""Monitor a disposable SSH workspace and synthetic reports without a real host."""

import asyncio
import fcntl
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import ori_cli
from hosts import history, live, probe, table
from ori_check.report import SCHEMA


class HostCommands(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home)))
        self.config = self.home / "ori-check/config.toml"
        self.config.parent.mkdir()
        self.config.write_text('[hosts.one]\nssh = "user@one"\n[hosts.two]\nssh = "two"\n')

    def command(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            actual = ori_cli.main(["host", *args, "--json"])
        self.assertEqual(actual, code, out.getvalue())
        return json.loads(out.getvalue())


class LiveHosts(HostCommands):
    def setUp(self):
        super().setUp()
        stage = dict(name="build", jobs=4, seconds=17, cpus=2.5, average_cpus=2.3,
                     memory_bytes=1024)
        self.run = dict(id="ori-check.live", sampled_at=time.time(), project="demo", kind="check",
                        ref="topic", snapshot="f" * 40, total=2, seconds=60, cpus=3,
                        memory_bytes=1024, finished={"lint": "FAIL"}, stages=[stage])
        self.sample = dict(cpus=8, busy_cpus=4, memory_bytes=2**32, available_bytes=2**31,
                           pressure={"cpu": 10}, runs=[self.run], missing=0)

    def test_only_a_locked_fresh_snapshot_is_live(self):
        folder = self.home / self.run["id"]
        folder.mkdir(mode=0o700)
        path = folder / "live.json"
        path.write_text(json.dumps(self.run))
        with (folder / "active.lock").open("w") as lock:
            self.assertEqual(probe.active_runs(self.home), ([], 0))
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(probe.active_runs(self.home), ([self.run], 0))
            path.write_text(json.dumps(dict(self.run, sampled_at=0)))
            self.assertEqual(probe.active_runs(self.home), ([], 1))
            path.write_text("{")
            self.assertEqual(probe.active_runs(self.home), ([], 1))
        self.assertEqual(probe.active_runs(self.home), ([], 0))

    def test_one_unreachable_target_does_not_hide_the_other(self):
        async def observe(target, watch, latest):
            latest[target] = self.sample if target == "user@one" else dict(error="offline")

        with patch.object(live, "observe", side_effect=observe):
            frame = self.command("status", code=2)
            self.assertEqual(frame["status"], "INCOMPLETE")
            self.assertEqual(frame["hosts"][1]["error"], "offline")
            frame = self.command("status", "one")
        self.assertEqual(len(frame["hosts"]), 1)
        self.assertEqual(frame["hosts"][0]["target"], "user@one")
        with redirect_stdout(io.StringIO()) as out:
            table.display_status(frame)
        for label in ("Hosts", "topic", "FAIL lint", "build", "CPU NOW", "2.5", "10.0/-/-"):
            self.assertIn(label, out.getvalue())

    def test_watch_consumes_two_frames_on_one_connection_and_cleans_up(self):
        process = Mock(returncode=None, wait=AsyncMock())
        samples = [self.sample, dict(self.sample, runs=[])]
        process.stdout.readline = AsyncMock(side_effect=[
            *(json.dumps(row).encode() for row in samples), asyncio.CancelledError(),
        ])
        latest = {}
        with (patch.object(asyncio, "create_subprocess_exec", return_value=process) as start,
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(live.observe("two", True, latest))
        start.assert_awaited_once()
        self.assertEqual(latest["two"], samples[-1])
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    def test_unknown_hosts_and_incompatible_options_stop_before_ssh(self):
        with patch.object(live, "observe") as observe:
            error = self.command("status", "outside", code=1)
            self.assertEqual(error["errors"], ["unknown host 'outside'"])
            self.command("status", "--watch", code=1)
            self.config.write_text('[hosts.a]\nssh = "-bad"\n')
            self.command("status", code=2)
        observe.assert_not_called()


class ReportStatistics(HostCommands):
    def setUp(self):
        super().setUp()
        self.now = int(time.time())

    def report(self, ago, *, scope="check", seconds=20, target="two", state="PASS", stage="run"):
        name = "ori-check" if scope == "check" else "ori-osak"
        path = self.home / name / "app" / ("a" * 40) / f"20261225-120000-{ago}-{target}"
        path.mkdir(parents=True)
        worker = dict(jobs=8, parallel=4, seconds=seconds - 10, sampled_peak_memory_bytes=4096)
        stats = dict(worker=worker, phases_seconds=dict(setup=3, plan=7, worker=seconds - 10))
        if state != "INCOMPLETE":
            stats.update(cpu_seconds=36, average_cpus=36 / worker["seconds"])
        row = dict(name=stage, state=state,
                   finished_after_seconds=1 if state == "FAIL" else worker["seconds"])
        report = dict(schema=SCHEMA, project="app", scope=scope, target=target, profile="fast",
                      state=state, started_at_ns=(self.now - ago) * 10**9, snapshot="a" * 40,
                      stages=[row], expected=[stage], seconds=seconds, statistics=stats)
        (path / "summary.json").write_text(json.dumps(report))
        return path

    def test_only_worker_intervals_overlap_and_failures_do_not_bias_percentiles(self):
        self.report(300)
        self.report(290, seconds=30)
        self.report(285, scope="osak", seconds=15)
        self.report(290, target="user@one")
        self.report(200, state="FAIL")
        self.report(150, state="INCOMPLETE")
        self.report(4000)
        with patch.object(live, "observe") as observe:
            data = self.command("stats", "--since", "1h")
        observe.assert_not_called()
        host, other = data["hosts"]
        self.assertEqual(other["peak_runs"], 1)
        self.assertEqual(host["active_seconds"], 50)
        self.assertEqual(host["concurrent_seconds"], 5)
        self.assertEqual(host["peak_runs"], 2)
        self.assertIsNone(host["busy_percent"])
        checks, scans = host["groups"]
        self.assertEqual(checks["p50"], 25)
        self.assertEqual(checks["p95"], 30)
        self.assertEqual(checks["last_stages"], {"run": 2})
        self.assertEqual(checks["measured"], 3)
        self.assertAlmostEqual(checks["cpu_hours"], 0.03)
        self.assertEqual(checks["after_failure_seconds"], 9)
        self.assertEqual(checks["by_load"][1]["load"], "+1 osak")
        self.assertEqual(checks["by_load"][1]["ratio"], 1.5)
        self.assertIsNone(scans["by_load"][0]["ratio"])
        with redirect_stdout(io.StringIO()) as out:
            table.display_stats(data, True)
        self.assertIn("1.50x", out.getvalue())

    def test_duplicate_host_samples_partial_rows_and_distinct_scan_plans(self):
        for ago, name in [(100, "csa"), (101, "smatch")]:
            folder = self.report(ago, scope="selected", stage=name) / "hosts/0"
            folder.mkdir(parents=True)
            (folder / "summary.json").write_text("{}")
            sample = dict(at=self.now - 95, host=dict(cpus=8, busy_cpus=7.5, pressure={"io": 1}))
            (folder / "usage.jsonl").write_text(json.dumps(sample) + "\n{")
        host, = self.command("stats", "--hourly", code=2)["hosts"]
        self.assertEqual(host["damaged_samples"], 2)
        self.assertEqual(host["samples"], 1)
        self.assertEqual(host["busy_percent"], 93.75)
        self.assertEqual(host["hours"][0]["saturated_samples"], 1)
        self.assertEqual(len(host["groups"]), 2)
        self.assertEqual(len(history.recent({"two"})), 2)

    def test_no_progress_or_unsupported_schema_is_counted_as_a_run(self):
        folder = self.report(100)
        (folder / "summary.json").rename(folder / "progress.json")
        old = self.report(90)
        (old / "summary.json").write_text(json.dumps({"schema": SCHEMA - 1}))
        self.assertEqual(self.command("stats")["hosts"], [])
        self.command("stats", "--since", "0d", code=1)
