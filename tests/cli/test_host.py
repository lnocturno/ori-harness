"""Monitor a disposable SSH workspace and synthetic reports without a real host."""

import asyncio
import fcntl
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from ori import cli as ori_cli
from ori.check import occupancy, telemetry
from ori.host import history, inspection, live, probe, table


class HostCommands(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home)))
        self.config = self.home / "ori-check/config.toml"
        self.config.parent.mkdir()
        self.config.write_text(
            'default_host="one"\n[hosts.one]\nssh = "user@one"\n[hosts.two]\nssh = "two"\n'
        )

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
                           disk_free_bytes=7 << 30, disk_total_bytes=20 << 30,
                           pressure={"cpu": 10}, runs=[self.run], missing=0)

    def render(self, frame, width=110):
        with redirect_stdout(io.StringIO()) as output:
            out = table.console()
            out.width = width
            out.print(table.status_frame(frame, width))
        return output.getvalue()

    def test_workspace_space_is_sampled_on_each_frame_and_can_be_unavailable(self):
        (self.home / "stat").write_text("cpu  1 0 0 1 0 0 0 0\ncpu0\n")
        (self.home / "meminfo").write_text("MemTotal: 4194304 kB\nMemAvailable: 2097152 kB")
        host = occupancy.HostUsage(self.home)
        with (patch.object(probe, "active_runs", return_value=([], 0)),
              patch.object(occupancy.shutil, "disk_usage", side_effect=[
                  Mock(free=0, total=20 << 30), OSError("no disk counters"),
              ]) as usage):
            sample = probe.snapshot(host)
            usage.assert_called_once_with(Path("/var/tmp"))
            self.assertEqual((sample["disk_free_bytes"], sample["disk_total_bytes"]),
                             (0, 20 << 30))
            partial = probe.snapshot(host)
        self.assertIsNone(partial["disk_free_bytes"])
        frame = live.frame({"two": "two"}, {"two": dict(partial, state="ONLINE")}, True)
        self.assertEqual(frame["status"], "INCOMPLETE")
        output = self.render(frame)
        self.assertIn("2.0/4.0", output)
        self.assertIn("/var/tmp · no disk counters", output)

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
            latest[target] = (dict(self.sample, state="ONLINE") if target == "user@one"
                              else dict(state="OFFLINE", error="Connection refused"))

        with patch.object(live, "observe", side_effect=observe):
            frame = self.command("status", code=2)
            self.assertEqual(frame["status"], "INCOMPLETE")
            self.assertEqual(frame["hosts"][1]["state"], "OFFLINE")
            output = self.render(frame, width=80)
            self.assertIn("Offline", output)
            self.assertNotIn("Connection refused", output)
            self.assertRegex(output, r"RAM GiB +Disk GiB")
            self.assertRegex(output, r"2\.0/4\.0 +7\.0/20\.0")
            frame = self.command("status", "one")
        self.assertEqual(len(frame["hosts"]), 1)
        self.assertEqual(frame["hosts"][0]["target"], "user@one")
        output = self.render(frame)
        for label in ("Hosts", "topic", "FAIL lint", "build", "CPU now", "2.5", "10.0/-/-"):
            self.assertIn(label, output)

    def test_ssh_failure_retains_the_last_diagnostic_without_blocking_stdout(self):
        self.assertIn("-oConnectTimeout=2", live.reader_command("two", False))
        reason = "ssh: connect to host two port 22: Connection timed out"
        script = ("import sys; sys.stderr.write('x' * 3000000 + '\\n'); "
                  f"print({reason!r}, file=sys.stderr); sys.exit(255)")
        with patch.object(live, "reader_command", return_value=[sys.executable, "-c", script]):
            frame = self.command("status", "two", code=2)
        host, = frame["hosts"]
        self.assertEqual((host["state"], host["error"]), ("TIMEOUT", reason))
        output = self.render(frame)
        self.assertIn("Timeout", output)
        self.assertIn(reason, output)

    def test_only_connection_failures_are_offline(self):
        for code, reason, state in (
            (255, "No route to host", "OFFLINE"),
            (255, "Connection refused", "OFFLINE"),
            (255, "Permission denied (publickey).", "ERROR"),
            (255, "Host key verification failed.", "ERROR"),
            (127, "python3: command not found", "ERROR"),
            (1, "TimeoutError: operation timed out", "ERROR"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(live.reader_failure(code, reason), dict(state=state, error=reason))

    def test_watch_reconnects_after_timeout_and_streams_until_cancelled(self):
        silent = Mock(returncode=None, wait=AsyncMock())
        silent.stdout.readline = AsyncMock(side_effect=TimeoutError)
        silent.stderr.read = AsyncMock(return_value=b"")
        healthy = Mock(returncode=None, wait=AsyncMock())
        samples = [self.sample, dict(self.sample, runs=[])]
        healthy.stdout.readline = AsyncMock(side_effect=[
            *(json.dumps(row).encode() for row in samples), asyncio.CancelledError(),
        ])
        healthy.stderr.read = AsyncMock(return_value=b"")
        latest = {}
        self.assertIn("Connecting", self.render(live.frame({"two": "two"}, latest, True)))

        async def retry(delay):
            self.assertEqual(latest["two"]["state"], "TIMEOUT")
            silent.kill.assert_called_once()

        connections = [silent, healthy]
        with (patch.object(asyncio, "create_subprocess_exec", side_effect=connections) as start,
              patch.object(asyncio, "sleep", side_effect=retry),
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(live.observe("two", True, latest))
        self.assertEqual(start.await_count, 2)
        self.assertEqual(latest["two"], dict(samples[-1], state="ONLINE"))
        healthy.kill.assert_called_once()
        healthy.wait.assert_awaited_once()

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

    def report(self, ago, *, scope="check", seconds=20, target="two", state="PASS", stage="run",
               project="app", guest=None, **counters):
        name = "check" if scope == "check" else "osak"
        root = self.home / "ori/projects" / project / name
        path = root / ("a" * 40) / f"20261225-120000-{ago}-{target}"
        path.mkdir(parents=True)
        worker = dict(budget=dict(cpu_percent=800, cpu_weight=200, memory_bytes=12 << 30),
                      seconds=seconds - 10, sampled_peak_memory_bytes=4096)
        stats = dict(worker=worker, phases_seconds=dict(setup=3, plan=7, worker=seconds - 10))
        if state != "INCOMPLETE":
            stats.update(cpu_seconds=36, average_cpus=36 / worker["seconds"])
        row = dict(name=stage, state=state, **counters,
                   finished_after_seconds=1 if state == "FAIL" else worker["seconds"])
        report = dict(project=project, scope=scope, target=target, host="two",
                      state=state, started_at_ns=(self.now - ago) * 10**9, snapshot="a" * 40,
                      stages=[row], expected=[stage], seconds=seconds, statistics=stats)
        telemetry.save(path, report, guest)
        return path

    def test_incomplete_discovery_keeps_readable_revisions(self):
        bad = self.report(200)
        root = bad.parent.parent
        target = root / ("b" * 40)
        target.mkdir()
        good = self.report(100).rename(target / "20261225-120000-newest")
        sibling = self.report(150)
        lstat = Path.lstat
        iterdir = Path.iterdir

        def failing_first(path):
            if path == root:
                return iter((bad.parent, target))
            if path == bad.parent:
                return iter((bad, sibling))
            return iterdir(path)

        self.enterContext(patch.object(Path, "iterdir", failing_first))

        def guarded(path):
            if path == denied:
                raise PermissionError(path)
            return lstat(path)

        for denied in (bad, bad.parent, root, root.parent, root.parent.parent):
            with self.subTest(path=denied), patch.object(Path, "lstat", guarded):
                result = self.command("stats", "--runs", code=2)
                self.assertEqual((result["status"], result["skipped"]), ("INCOMPLETE", 1))
                expected = [str(good)] if denied in (bad, bad.parent) else []
                if denied == bad:
                    expected.append(str(sibling))
                self.assertEqual([r["report"] for r in result["runs"]], expected)
                self.assertIn(str(denied), result["discovery_errors"][0])
                self.assertEqual(history.recent({"two"}), result["runs"])

    def test_unreadable_report_storage_names_the_path_in_both_views(self):
        projects = self.report(100).parents[3]
        iterdir = Path.iterdir

        def guarded(path):
            if path == projects:
                raise PermissionError("access denied")
            return iterdir(path)

        for options in ([], ["--runs"]):
            with (patch.object(Path, "iterdir", guarded), redirect_stdout(io.StringIO()) as out,
                  patch.dict(os.environ, COLUMNS="160")):
                self.assertEqual(ori_cli.main(["host", "stats", *options]), 2)
            message = " ".join(out.getvalue().split())
            self.assertIn(str(projects), message)
            self.assertIn("access denied", message)
            self.assertNotIn("invalid or unsupported", message.lower())
            self.assertNotIn("No matching", message)

    def test_run_history_uses_finish_times_and_links_reports_without_ssh(self):
        failure = self.report(120, scope="osak", state="FAIL", stage="csa")
        self.report(300)
        self.report(240, state="INCOMPLETE")
        self.report(4000, state="FAIL")
        self.report(600, project="other")
        args = ("stats", "--project", "app", "--since", "1h", "--runs")
        with patch.object(live, "observe") as observe:
            runs = self.command(*args)["runs"]
            failed = self.command(*args, "failed")["runs"]
            observe.assert_not_called()
        self.assertEqual([r["state"] for r in runs], ["FAIL", "INCOMPLETE", "PASS"])
        self.assertEqual(failed, runs[:1])
        self.assertEqual(failed[0]["failed_stages"], ["csa"])
        self.assertEqual(failed[0]["report"], str(failure))
        self.assertEqual(history.recent({"two"}, 1), failed)
        self.command(*args, "--hourly", code=1)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ori_cli.main(["host", *args]), 0)
        self.assertIn("csa", out.getvalue())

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
        self.assertEqual(checks["cpu_percent"], 800)
        self.assertEqual(checks["memory_bytes"], 12 << 30)
        self.assertEqual(checks["cpu_weight"], 200)
        self.assertEqual(checks["p95"], 30)
        self.assertEqual(checks["last_stages"], {"run": 2})
        self.assertEqual(checks["measured"], 3)
        self.assertAlmostEqual(checks["cpu_hours"], 0.03)
        self.assertEqual(checks["after_failure_seconds"], 9)
        self.assertEqual(checks["by_load"][1]["load"], "+1 osak")
        self.assertEqual(checks["by_load"][1]["ratio"], 1.5)
        self.assertIsNone(scans["by_load"][0]["ratio"])
        with redirect_stdout(io.StringIO()) as out:
            code = ori_cli.main(["host", "stats", "--since", "1h", "--hourly"])
        self.assertEqual(code, 0)
        self.assertIn("P95", out.getvalue())
        self.assertIn("CPU-h", out.getvalue())
        self.assertIn("1.50x", out.getvalue())

    def test_duplicate_host_samples_partial_rows_and_distinct_scan_plans(self):
        for ago, name in [(100, "csa"), (101, "smatch")]:
            folder = self.report(ago, scope="selected", stage=name) / "_worker"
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

    def test_filter_keeps_contention_across_projects_and_window_boundaries(self):
        self.report(40)
        self.report(70, seconds=70, project="other", scope="osak")
        self.report(25, target="elsewhere", project="other")
        data = self.command("stats", "--project", "app", "--since", "1m")
        self.assertEqual(data["count"], 1)
        host, = data["hosts"]
        self.assertEqual(host["active_seconds"], 10)
        self.assertEqual(host["concurrent_seconds"], 10)
        self.assertEqual(host["peak_runs"], 2)
        group, = host["groups"]
        self.assertEqual(group["by_load"][0]["load"], "+1 osak")
        self.assertIsNone(group["by_load"][0]["ratio"])
        self.assertEqual(self.command("stats", "--project", "absent")["hosts"], [])

    def test_stage_costs_separate_vm_sizes_and_jobs_and_preserve_missing_counters(self):
        vm = dict(cpus=8, memory_gib=4)
        self.report(200, guest=vm, jobs=4, run_seconds=4, cpu_seconds=10,
                    queue_seconds=0.005, dependency_seconds=2, peak_memory_bytes=3 << 30)
        self.report(160, guest=vm, jobs=4, run_seconds=2, queue_seconds=0.003)
        self.report(140, guest=vm, jobs=2, run_seconds=0, cpu_seconds=0)
        self.report(120, guest=vm, jobs=4, state="FAIL", run_seconds=9, peak_memory_bytes=9 << 30)
        self.report(100, guest=dict(vm, cpus=16), jobs=4, run_seconds=6)
        host, = self.command("stats", "--project", "app")["hosts"]
        small, large = host["groups"]
        self.assertEqual(large["kunit"]["cpus"], 16)
        main, short = small["stages"]
        self.assertEqual((main["name"], main["count"], main["jobs"]), ("run", 2, 4))
        self.assertEqual((main["p50"], main["p95"]), (3, 4))
        self.assertEqual(main["median_average_cpus"], 2.5)
        self.assertEqual(main["median_queue_seconds"], 0.004)
        self.assertEqual(main["median_dependency_seconds"], 2)
        self.assertEqual(main["peak_memory_bytes"], 3 << 30)
        self.assertEqual((main["cpu_samples"], main["memory_samples"]), (1, 1))
        self.assertEqual(short["jobs"], 2)
        self.assertIsNone(short["median_average_cpus"])
        with redirect_stdout(io.StringIO()) as out:
            code = ori_cli.main(["host", "stats", "--project", "app", "--stages"])
        self.assertEqual(code, 0)
        for label in ("8 vCPUs", "16 vCPUs", "P95 s", "Queue ms", "Avg CPU", "2.50", "Peak GiB"):
            self.assertIn(label, out.getvalue())

    def test_disk_minima_include_zero_and_overlapping_samples_once(self):
        for ago, free in ((100, 8), (101, 0)):
            folder = self.report(ago) / "_worker"
            folder.mkdir()
            rows = [dict(at=self.now - 90, host=dict(cpus=4, busy_cpus=1, pressure={},
                                                    disk_free_bytes=free << 30)),
                    dict(at=self.now - 89, host=dict(cpus=4, busy_cpus=2, pressure={},
                                                    disk_free_bytes=None))]
            (folder / "usage.jsonl").write_text("\n".join(map(json.dumps, rows)))
        host, = self.command("stats", "--hourly")["hosts"]
        self.assertEqual((host["samples"], host["disk_samples"]), (2, 1))
        self.assertEqual(host["minimum_disk_free_bytes"], 0)
        self.assertEqual(host["hours"][0]["minimum_disk_free_bytes"], 0)

    def test_evidence_schema_is_irrelevant_and_damaged_telemetry_is_counted(self):
        folder = self.report(100, scope="osak", stage="csa", jobs=2, run_seconds=7)
        (folder / "summary.json").write_text('{"schema":999}')
        self.assertEqual(history.recent({"two"}, limit=1)[0]["scope"], "osak")
        (self.report(90) / "telemetry.json").write_text('{"version":999}')
        self.report(80, jobs=2, run_seconds=-1)
        data = self.command("stats", code=2)
        self.assertEqual((data["count"], data["skipped"]), (1, 2))
        group, = data["hosts"][0]["groups"]
        self.assertEqual(group["stages"][0]["name"], "csa")

    def test_progress_and_evidence_alone_are_not_counted_as_runs(self):
        folder = self.report(100)
        (folder / "telemetry.json").rename(folder / "progress.json")
        old = self.report(90)
        (old / "telemetry.json").rename(old / "summary.json")
        self.assertEqual(self.command("stats")["hosts"], [])
        self.command("stats", "--since", "0d", code=1)

class HostInventory(HostCommands):
    def test_config_uses_one_offline_table_and_one_shared_guest_size(self):
        with self.config.open("a") as out:
            out.write('[hosts.two.systemd]\nCPUQuota = "3200%"\nMemoryMax = "48G"\n')
        with (patch.object(inspection, "inspect_hosts") as inspect,
              patch.object(history, "report_runs") as reports):
            result = self.command("config")
        inspect.assert_not_called()
        reports.assert_not_called()
        self.assertEqual(result["default_host"], "one")
        self.assertEqual(result["kunit"], dict(cpus=8, memory_gib=8))
        self.assertEqual(result["hosts"], [
            dict(name="one", target="user@one", systemd={}),
            dict(name="two", target="two", systemd=dict(CPUQuota="3200%", MemoryMax="48G")),
        ])
        with redirect_stdout(io.StringIO()) as out:
            table.display_config(result)
        output = out.getvalue()
        self.assertEqual(output.count("user@one"), 1)
        for label in ("Default host", "KUnit VM", "8 vCPUs", "8 GiB",
                      "CPUQuota", "MemoryMax", "CPUWeight", "3200%", "48G", "auto"):
            self.assertIn(label, output)

    def test_named_config_filters_the_same_offline_inventory(self):
        hosts = self.command("config")
        selected = self.command("config", "two")
        self.assertEqual(selected, dict(hosts, hosts=hosts["hosts"][1:]))
        self.command("config", "absent", code=1)

    def test_host_commands_reject_unconfigured_destinations_and_route_options(self):
        with patch.object(inspection, "inspect_hosts") as inspect:
            for args in (("config", "--extended"), ("config", "--profile", "fast"),
                         ("doctor", "--profile", "fast"), ("doctor", "user@one")):
                self.command(*args, code=1)
            inspect.assert_not_called()

    def test_invalid_host_settings_stop_before_contacting_the_machine(self):
        text = self.config.read_text()
        self.config.write_text(text.replace("[hosts.one]", '[hosts.one]\nimage = "other"'))
        with patch.object(inspection, "inspect_hosts") as inspect:
            for args in (("config",), ("doctor",), ("status",)):
                response = self.command(*args, code=2)
                self.assertIn("image", response["errors"][0])
            inspect.assert_not_called()

    def test_doctor_distinguishes_ssh_errors_from_probe_failures(self):
        with patch.object(inspection.subprocess, "run") as run:
            self.command("doctor", "outside", code=1)
            run.assert_not_called()
            run.return_value = Mock(returncode=255, stderr=b"timeout")
            host, = self.command("doctor", "one", "--osak", code=2)["hosts"]
            self.assertEqual(host["access"], "failed")
            run.return_value = Mock(returncode=127, stderr=b"missing Python")
            host, = self.command("doctor", "one", "--osak", code=2)["hosts"]
            self.assertEqual(host["access"], "online")
            run.return_value = Mock(returncode=0, stdout='{"tools": {}}')
            response = self.command("doctor", "--osak", code=2)
            self.assertIn("invalid", response["hosts"][0]["issues"][0]["detail"])
