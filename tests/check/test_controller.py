import argparse
import contextlib
import json
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ori.check import capabilities, controller, kunit, readiness, resources
from ori.check.plan import Coverage, RunPlan
from ori.check.profile import Host, load_profile
from ori.check.schedule import run_tasks
from ori.check.snapshot import Source
from ori.cli import parse_args
from ori.osak import analyzers
from tests.check.check_fixtures import fixture, validation

APP = fixture("app")

KUNIT = RunPlan(Coverage(("build", "test")), (kunit.JOB,))
CHECKS = APP.for_osak().checks
PLAN = CHECKS.plan("app", validation())


def choose(nodes, tasks, parallel):
    if tasks == ["kunit"]:
        return controller.choose(APP.checks.plan("app"), nodes, KUNIT, parallel)
    return controller.choose(PLAN, nodes, PLAN.describe(tasks), parallel)


def problems(plan, candidate, tasks):
    return readiness.problems(plan, candidate.host, candidate.caps, tasks)


def node(name, qemu=True):
    spec = Host(name, 8, 12, 6, 4096)
    return controller.Node(
        spec,
        None,
        "/work/ori-check.run",
        dict(
            kernel_devel="devel",
            stage_runtime=True,
            private_mounts=True,
            kernel="kernel",
            arch="arch",
            cpus=8,
            guest_missing=[] if qemu else ["virtme-run"],
            workspace_writable=True,
            python_zstd=True,
            analyzers={name: dict(state="READY") for name in PLAN.scans},
            kunit_module="/lib/modules/kernel/kunit.ko",
            tools={
                k: "same"
                for k in (
                    "python3",
                    "rsync",
                    "git",
                    "make",
                    "gcc",
                    "cc",
                    "cpp",
                    "clang",
                    "clang-tidy",
                    "codec",
                    "cppcheck",
                    "uv",
                    "uvx",
                )
            },
        ),
    )


class Profiles(unittest.TestCase):
    def test_cli_stays_inside_profile(self):
        args = argparse.Namespace(
            config=Path(__file__).resolve().parents[2] / "tools/profiles/config.example.toml",
            profile=None, osak=False,
            target=None,
            jobs=24,
            parallel=99,
            guest_cpus=None,
            memory=None,
        )
        name, hosts, width = load_profile(args)
        self.assertEqual([host.target for host in hosts], ["worker.example.org"])
        caps = {"cpus": 40, "ram_gib": 250}
        host = hosts[0].resolve(caps)
        self.assertEqual(
            (name, host.cpus, host.ram_gib, host.reserve_gib, width), ("fast", 24, 234, 16, 8)
        )
        args.jobs = None
        _, hosts, _ = load_profile(args)
        self.assertEqual(hosts[0].resolve(caps).cpus, 40)
        args.profile = "shared"
        name, hosts, width = load_profile(args)
        self.assertEqual([host.target for host in hosts], ["large.example.org"])
        self.assertEqual((name, hosts[0].cpus, hosts[0].ram_gib, width), ("shared", 16, 16, 4))
        args.target = ["unlisted"]
        with self.assertRaisesRegex(ValueError, "outside profile"):
            load_profile(args)

    def test_host_and_route_settings_cannot_request_another_environment(self):
        example = Path(__file__).parent / "fixtures/vms.toml"
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            for before, after in (
                ('[hosts.vm_a]', '[hosts.vm_a]\nimage = "other"'),
                ('host = "vm_a"', 'host = "vm_a", image = "other"'),
            ):
                config.write_text(example.read_text().replace(before, after))
                for command in ("check", "osak"):
                    args = parse_args([command, "--config", str(config), "--profile", "vms"])
                    with (self.subTest(command=command, setting=before),
                          self.assertRaisesRegex(ValueError, "unknown host settings.*image")):
                        load_profile(args)

    def test_profile_rejects_unknown_transport(self):
        example = Path(__file__).parent / "fixtures/vms.toml"
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(example.read_text().replace('"rsync"', '"treesend"'))
            args = parse_args(["check", "--config", str(config), "--profile", "vms"])
            with self.assertRaisesRegex(ValueError, "unknown transport 'treesend'"):
                load_profile(args)

    def test_host_without_guest_limits_can_run_scans_but_not_kunit(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                'default="ci"\n[hosts.vm]\nssh="vm"\ncpus=8\nram_gib=10\n'
                '[profiles.ci]\nparallel=2\nhosts=[{host="vm"}]\n'
            )
            args = parse_args(["check", "--config", str(config)])
            _, (host,), _ = load_profile(args)
            first, second = node("vm"), node("guest")
            first.host = host
            self.assertIs(choose([first, second], ["analyzer-build", "csa"], 2), first)
            self.assertIs(choose([first, second], ["kunit"], 2), second)
            with self.assertRaisesRegex(ValueError, "guest_cpus and guest_mib"):
                controller.prepare(None, host, None, None, KUNIT, "app")
            args.guest_cpus, args.memory = 2, 1024
            _, (first.host,), _ = load_profile(args)
            self.assertIs(choose([first, second], ["kunit"], 2), first)

    def test_analyzer_probe_does_not_inspect_the_guest_runtime(self):
        with (patch.object(capabilities, "tool_inventory", return_value={}),
              patch.object(capabilities, "runtime_ready", return_value=True),
              patch.object(capabilities, "memory_kib", return_value=8 << 20),
              patch.object(capabilities.sp, "run", return_value=Mock(returncode=1)),
              patch.object(kunit, "probe", return_value={"guest_missing": []}) as probe):
            caps = capabilities.capabilities({}, shared=True)
            self.assertNotIn("guest_missing", caps)
            probe.assert_not_called()
            self.assertEqual(capabilities.capabilities({}, guest=True)["guest_missing"], [])
            probe.assert_called_once()

    def test_library_requires_compiler_and_kunit_guest(self):
        plan = fixture("lib").checks.plan("lib")
        run = plan.resolve(None)
        for missing in ("git", "make", "gcc"):
            with self.subTest(missing=missing):
                first, second = node("first"), node("second")
                first.caps["tools"][missing] = None
                self.assertIs(controller.choose(plan, [first, second], run, 1), second)

    def test_lint_tools_participate_in_selection_and_worker_identity(self):
        plan = APP.checks.plan("app")
        run = plan.resolve(None)
        first, second = node("first"), node("second")
        self.assertIn("uvx", APP.checks.worker_tools)
        del first.caps["tools"]["uvx"]
        self.assertIs(controller.choose(plan, [first, second], run, 2), second)
        with self.assertRaisesRegex(RuntimeError, "missing tools: uvx"):
            controller.choose(plan, [first], run, 2)

    def test_fixed_stage_width_cannot_be_silently_truncated(self):
        launch = Mock()
        with self.assertRaisesRegex(ValueError, "budget of 4"):
            run_tasks(["vm"], 4, 1, {"vm": 6}, launch, dependencies={}, ram_gib=12)
        launch.assert_not_called()

    def test_only_guest_plans_probe_the_kunit_module(self):
        host = node("vm").host
        with (patch.object(controller, "workspace", return_value=contextlib.nullcontext("/run")),
              patch.object(controller, "sync"),
              patch.object(controller.Node, "command") as command,
              patch.object(controller.sp, "check_output", return_value=b'{"cpus":8,"ram_gib":12}'),
              contextlib.ExitStack() as stack):
            for run, flags in ((KUNIT, ["kunit"]),
                               (PLAN.resolve(["csa"]), ["shared"]),
                               (PLAN.resolve(["smatch"]), [])):
                controller.prepare(stack, host, None, lambda: "binary", run, "app")
                command.assert_called_with("_probe", "app", *flags)

    def test_guest_requires_a_loadable_module_for_the_selected_kernel(self):
        env = {"PATH": "/bin"}
        module = Path(self.enterContext(tempfile.TemporaryDirectory())) / "kunit.ko.xz"
        with (patch.object(capabilities.shutil, "which", return_value="/bin/tool") as which,
              patch.object(capabilities.sp, "check_output") as query):
            for name in ("modprobe", "rmmod", "sh", "insmod", "modinfo"):
                which.side_effect = lambda tool, path: tool != name
                self.assertIsNone(kunit.module_path(env, "release"))
            query.assert_not_called()
            which.side_effect = None
            for filename in ("(builtin)", "", str(module)):
                query.return_value = filename + "\n"
                self.assertIsNone(kunit.module_path(env, "release"))
            module.touch()
            self.assertEqual(kunit.module_path(env, "release"), str(module))
            self.assertEqual(query.call_args.args[0], ["modinfo", "-k", "release", "-n", "kunit"])
            query.side_effect = subprocess.CalledProcessError(1, "modinfo")
            self.assertIsNone(kunit.module_path(env, "release"))

    def test_guest_debugfs_uses_matching_kernel_config_and_falls_back_to_devel(self):
        def probe(configs):
            def read(path, **kwargs):
                if str(path) not in configs:
                    raise FileNotFoundError
                return configs[str(path)]

            with patch.object(Path, "read_text", read):
                return kunit.debugfs("release")

        self.assertIsNone(probe({"/boot/config-other": "CONFIG_KUNIT_DEBUGFS=n"}))
        self.assertTrue(probe({"/usr/src/kernels/release/.config": "CONFIG_KUNIT_DEBUGFS=y"}))
        for disabled in ("# CONFIG_KUNIT_DEBUGFS is not set", "CONFIG_KUNIT_DEBUGFS=n",
                         "# CONFIG_DEBUG_FS is not set"):
            first, second = node("first"), node("second")
            first.caps["kunit_debugfs"] = probe({"/boot/config-release": disabled})
            self.assertIs(first.caps["kunit_debugfs"], False)
            self.assertEqual(choose([first, second], ["kunit"], 1), second)
            self.assertFalse(problems(PLAN, first, ["analyzer-build", "csa"]))

    def test_missing_kunit_module_only_excludes_guest_hosts(self):
        for tasks in (["kunit"],):
            first, second = node("first"), node("second")
            first.caps["kunit_module"] = None
            self.assertEqual(choose([first, second], tasks, 1), second)
            self.assertFalse(problems(PLAN, first, ["analyzer-build", "csa"]))

    def test_primary_can_shrink_the_build_without_shrinking_the_guest(self):
        first, second = node("small"), node("large")
        for candidate, ram in ((first, 6), (second, 9)):
            candidate.host = Host(candidate.host.target, 16, ram, 16, 2048)
        self.assertEqual(resources.build_memory_gib(16), 9)
        self.assertEqual(choose([first, second], ["kunit"], 1), first)

    def test_compiler_width_fits_ram_even_for_a_serial_run(self):
        calls = []
        assignment = PLAN.describe(["analyzer-build", "csa"])
        run_tasks(assignment.tasks, 32, 1, {}, lambda task, jobs: calls.append((task, jobs)),
                  dependencies=assignment.dependencies, ram_gib=8)
        self.assertEqual(calls, [("analyzer-build", 14), ("csa", 14)])
        tiny, usable = node("tiny"), node("usable")
        tiny.host = Host("tiny", 8, 1, 4, 1024)
        tasks = ["smatch", "coccicheck"]
        self.assertEqual(choose([tiny, usable], tasks, 2), usable)

    def test_fixed_ram_budget_is_shared_by_primary_selection_and_worker(self):
        first, second = node("small"), node("large")
        for candidate, total in ((first, 10), (second, 16)):
            candidate.caps["ram_gib"] = total
            configured = Host(candidate.host.target, 8, 10, 4, 8192)
            candidate.host = configured.resolve(candidate.caps)

        self.assertEqual((first.host.ram_gib, second.host.ram_gib), (8, 10))
        chosen = choose([first, second], ["kunit"], 1)
        self.assertEqual(chosen, second)
        self.assertEqual(kunit.guest_memory_gib(8192), 9)
        self.assertEqual(kunit.guest_memory_gib(8193), 10)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(resources, "Path", return_value=Path(tmp)),
            patch.object(resources, "memory_kib", return_value=12 << 20) as memory,
        ):
            stop = threading.Event()
            with self.assertRaisesRegex(ValueError, "target budget is 8 GiB"):
                with resources.reserve_memory(9, stop, 1, first.host.ram_gib):
                    self.fail("over-budget guest was admitted")
            with resources.reserve_memory(9, stop, 1, second.host.ram_gib):
                memory.assert_called_once_with("MemAvailable")

    def test_app_scans_and_checks_have_independent_inventories(self):
        run = PLAN.resolve(None)
        self.assertCountEqual(run.tasks, PLAN.scans | {"analyzer-build"})
        self.assertEqual(PLAN.resolve(["csa"]).tasks, ["analyzer-build", "csa"])
        self.assertIsNone(PLAN.resolve(["sparse"]).shared)
        for group in ("kunit", "test-common", "test-checkpatch", "test-clang-tidy"):
            with self.assertRaisesRegex(ValueError, "unknown checks"):
                PLAN.resolve([group])
        self.assertFalse(APP.checks.plan("app").resolve(None).scans)

    def test_external_drivers_and_tests_bypass_analyzer_make_targets(self):
        with self.assertRaisesRegex(ValueError, "missing external"):
            analyzers.command(APP, "sparse", None, Path("/reports"))
        drivers = Path("/drivers")
        for name in PLAN.scans:
            command = ["/drivers/osa-k", "run", name,
                       "--project", "app", "--root", ".", "--run-dir",
                       f"/reports/{name}/invocation"]
            reports = Path("/reports")
            flags = ["--require-coverage"]
            self.assertEqual(analyzers.command(APP, name, drivers, reports), command + flags)
            if name in PLAN.db_users:
                cmd = analyzers.command(APP, name, drivers, reports,
                                        database=Path("/build/db.json"))
                self.assertEqual(cmd, [*command, "--compile-commands", "/build/db.json",
                                       "--compile-manifest", "/build/export.json", *flags])

    def test_selected_scans_require_private_mounts_for_the_shared_pair(self):
        limited = node("limited")
        limited.caps["private_mounts"] = False
        for only in (["csa"], ["csa", "clang-tidy"], None):
            run = PLAN.resolve(only)
            self.assertTrue(run.shared)
            self.assertTrue(problems(PLAN, limited, run.tasks))

    def test_single_build_and_database_affinity(self):
        helper, primary = node("one", False), node("two")
        planner = APP.checks.plan("app")
        run = planner.resolve(None)
        chosen = controller.choose(planner, [helper, primary], run, 4)
        self.assertIs(chosen, primary)
        self.assertIsNone(helper.assignment)
        self.assertEqual(primary.assignment.tasks, run.tasks)
        self.assertEqual(primary.width, 4)
        with self.assertRaisesRegex(RuntimeError, "no host can run"):
            choose([node("missing", False)], ["kunit"], 2)

    def test_analyzer_build_and_consumers_share_a_host_without_qemu(self):
        main, helper = node("one", False), node("two", False)
        tasks = ["analyzer-build", "csa", "clang-tidy", "cppcheck", "sparse", "smatch"]
        self.assertIs(choose([main, helper], tasks, 2), main)
        self.assertEqual(main.assignment.tasks, tasks)
        self.assertIsNone(helper.assignment)

    def test_single_independent_stage_stays_on_the_preferred_host(self):
        primary, helper = node("preferred"), node("helper")
        self.assertEqual(choose([primary, helper], ["smatch"], 2), primary)
        self.assertEqual(primary.assignment.tasks, ["smatch"])
        self.assertIsNone(helper.assignment)

    def test_scan_probe_saves_deferred_checks_and_rejects_missing_or_failed_scans(self):
        candidate = node("worker")
        candidate.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        row = dict(errors=[], resources={}, executables={}, observed_sha256="b" * 64,
                   operations=["build_context", "compile_commands"],
                   deferred=["compilation_database"])
        probe = dict(schema_version=1, project="app", analyzers={"csa": row}, errors=[])
        with patch.object(controller.sp, "run") as call:
            run = call.return_value
            run.returncode, run.stderr, run.stdout = 0, b"", json.dumps(probe).encode()
            controller.probe_scans(candidate, "app", {"csa"}, validation())
            self.assertEqual(json.loads((candidate.folder / "probe.json").read_bytes()), probe)
            self.assertIn("app csa", call.call_args.args[0][-1])
            for status, scans in ((2, {"csa": row}), (0, {}),
                                  (0, {"csa": dict(row, errors=["bad"])})):
                run.returncode = status
                run.stdout = json.dumps(dict(probe, analyzers=scans)).encode()
                with self.assertRaises(ValueError):
                    controller.probe_scans(candidate, "app", {"csa"}, validation())

    def test_primary_must_have_the_tools_for_each_assigned_stage(self):
        for task, tool in (("analyzer-build", "gcc"),
                           ("kunit", "make"), ("kunit", "gcc")):
            with self.subTest(task=task, tool=tool):
                incomplete, ready = node("one"), node("two")
                incomplete.caps["tools"][tool] = None
                tasks = PLAN.resolve(["csa"]).tasks if task == "analyzer-build" else [task]
                chosen = choose([incomplete, ready], tasks, 2)
                self.assertEqual(chosen, ready)
                self.assertEqual(ready.assignment.tasks, tasks)
                with self.assertRaisesRegex(RuntimeError, "no host can run"):
                    choose([incomplete], tasks, 2)

    def test_runtime_checks_require_binaries_and_permissions(self):
        env = {"PATH": "/bin"}
        with (patch.object(capabilities.shutil, "which", return_value="/bin/tool") as which,
              patch.object(capabilities.sp, "run") as run):
            for mounts, missing in ((False, "busctl"), (False, "systemctl"),
                                    (False, "systemd-run"), (True, "mount"), (True, "unshare")):
                which.side_effect = lambda name, path: name != missing
                self.assertFalse(capabilities.runtime_ready(env, mounts=mounts))
            run.assert_not_called()
            which.side_effect = None
            run.return_value.returncode = 1
            self.assertFalse(capabilities.runtime_ready(env))
            self.assertIn("StartTransientUnit", run.call_args_list[0].args[0])
            run.return_value.returncode = 0
            self.assertTrue(capabilities.runtime_ready(env, mounts=True))
            self.assertIn("unshare", run.call_args.args[0])
            run.side_effect = subprocess.TimeoutExpired("probe", 10)
            self.assertFalse(capabilities.runtime_ready(env))

    def test_runtime_fallback_selects_one_capable_host(self):
        unusable, limited, ready = map(node, ("bad", "limited", "ready"))
        unusable.caps["stage_runtime"] = False
        limited.caps["private_mounts"] = False
        self.assertTrue(problems(PLAN, unusable, ["kunit"]))
        self.assertFalse(problems(PLAN, limited, ["kunit"]))
        self.assertFalse(problems(PLAN, limited, ["sparse"]))
        tasks = ["analyzer-build", "csa", "smatch"]
        self.assertEqual(choose([unusable, limited, ready], tasks, 3), ready)
        self.assertIsNone(limited.assignment)
        self.assertIsNone(unusable.assignment)

    def test_primary_without_uv_can_run_kunit_alone(self):
        primary = node("one")
        primary.caps["tools"]["uv"] = None
        self.assertEqual(choose([primary], ["kunit"], 1), primary)

    def test_export_needs_all_declared_packages(self):
        env = {"COCCINELLE_DIR": "/kernel", "PATH": "/bin"}
        with (patch.object(capabilities.shutil, "which",
                           side_effect=lambda name, **_: name if name == "pkg-config" else None),
              patch.object(capabilities.sp, "run") as run):
            self.assertNotIn("codec", capabilities.tool_inventory(env, False))
            run.assert_not_called()
            self.assertTrue(capabilities.tool_inventory(env, False, CHECKS.packages)["codec"])
            self.assertEqual(run.call_args.args[0],
                             ["pkg-config", "--exists", "sample-core", "sample-io"])
            run.side_effect = subprocess.CalledProcessError(1, "pkg-config")
            self.assertFalse(capabilities.tool_inventory(env, False, CHECKS.packages)["codec"])
        incomplete = node("incomplete")
        incomplete.caps["tools"]["codec"] = False
        for tasks in (["clang-tidy"], ["csa"], ["cppcheck"], ["kunit", "csa"]):
            self.assertTrue(problems(PLAN, incomplete, tasks))
        for tasks in (["kunit"], ["sparse"], ["kunit", "sparse"]):
            self.assertFalse(problems(PLAN, incomplete, tasks))

    def test_guest_overrides_use_only_selected_hosts(self):
        example = Path(__file__).parent / "fixtures/vms.toml"
        args = parse_args(
            [
                "check",
                "--config",
                str(example),
                "--profile",
                "vms",
                "--target",
                "check-vm-a",
                "--guest-cpus",
                "8",
                "--memory",
                "9216",
            ]
        )
        _, hosts, _ = load_profile(args)
        self.assertEqual(
            [(h.target, h.guest_cpus, h.guest_mib) for h in hosts], [("check-vm-a", 8, 9216)]
        )
        args.target = None
        _, hosts, _ = load_profile(args)
        primary, helper = [node(h.target) for h in hosts]
        primary.host, helper.host = hosts
        with self.assertRaisesRegex(RuntimeError, "no host can run"):
            choose([helper], ["kunit"], 1)
        selected = choose([helper, primary], ["kunit"], 2)
        self.assertIs(selected, primary)
        self.assertIsNone(helper.assignment)
        self.assertEqual(primary.assignment.tasks, ["kunit"])

    def test_memory_limit_is_shared_and_released_after_a_stage(self):
        stop = threading.Event()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(resources, "Path", return_value=Path(tmp)),
            patch.object(resources, "memory_kib", return_value=64 << 20),
        ):
            with resources.reserve_memory(2, stop, 3, 2):
                with self.assertRaises(TimeoutError), resources.reserve_memory(1, stop, 1, 2):
                    self.fail("reserved the same RAM twice")
            with resources.reserve_memory(2, stop, 3, 2):
                pass

    def test_pending_memory_counts_across_runs_until_consumed_or_released(self):
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            locks = Path(tmp)
            unit = "oricheck-one.slice/ori-check-first.scope"
            with (
                patch.object(resources, "Path", return_value=locks),
                patch.object(resources, "SLICE", locks),
                patch.object(resources, "memory_kib", return_value=16 << 20),
                patch.object(stop, "wait", side_effect=lambda _: stop.set()),
            ):
                with resources.reserve_memory(9, stop, 1, 60, 4, unit=unit):
                    with self.assertRaises(InterruptedError), resources.reserve_memory(
                        9, stop, 1, 60, 4
                    ):
                        self.fail("two starting jobs spent the same MemAvailable")
                    stop.clear()
                    (locks / unit).mkdir(parents=True)
                    stats = locks / unit / "memory.stat"
                    stats.write_text(f"anon {6 << 30}\nfile {3 << 30}\n")
                    with resources.reserve_memory(9, stop, 1, 60, 4):
                        pass  # Only 3 GiB remain unspent in the first scope.
                with resources.reserve_memory(12, stop, 1, 60, 4):
                    pass  # Released slots have no effect even if their metadata remains.

    def test_auto_memory_reserve_waits_under_pressure(self):
        stop = threading.Event()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(resources, "Path", return_value=Path(tmp)),
            patch.object(resources, "memory_kib", return_value=17 << 20),
            patch.object(stop, "wait", side_effect=lambda _: stop.set()),
        ):
            with self.assertRaises(InterruptedError), resources.reserve_memory(
                2, stop, 1, 234, reserve_gib=16
            ):
                self.fail("stage used the host's RAM reserve")


class Loss(unittest.TestCase):
    def test_progress_write_failure_releases_a_worker_with_pending_output(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        n = node("vm")
        n.folder = out / "host"
        n.folder.mkdir()
        n.assignment = KUNIT
        script = """
import sys
print('@ori-check {"name":"kunit-build","state":"PASS","exit_code":0,"warnings":0}')
sys.stdin.read()
try:
    sys.stdout.write('x' * (4 << 20))
except BrokenPipeError:
    pass
"""
        with (patch.object(n, "command", return_value=[sys.executable, "-u", "-c", script]),
              patch.object(controller, "sync"), patch.object(controller, "SETUP_TIMEOUT", 1)):
            for persistent in (False, True):
                with self.subTest(persistent=persistent):
                    released = []
                    n.guardian.callback(released.append, True)
                    error = OSError("no space left")
                    record = Mock(side_effect=[error, error if persistent else None])
                    issues = controller.collect(n, {}, {"timeout": 1}, out,
                                                threading.Event(), record)
                    self.assertTrue(any("no space left" in issue for issue in issues))
                    self.assertFalse(any("did not exit" in issue for issue in issues))
                    self.assertEqual(record.call_args.args[1]["state"], "INCOMPLETE")
                    self.assertEqual(released, [True])

    def test_workspace_timeout_allows_the_next_profile_host(self):
        report = self.check_fallback_host()
        self.assertEqual(report["state"], "PASS")
        self.assertEqual(report["errors"], [])

    def test_failed_probe_cleanup_survives_successful_fallback(self):
        error = "busy: remote workspace cleanup unconfirmed"
        report = self.check_fallback_host(RuntimeError(error))
        self.assertEqual(report["state"], "INCOMPLETE")
        self.assertEqual(report["errors"], [dict(kind="infrastructure", message=error)])
        self.assertTrue(all(row["state"] == "PASS" for row in report["stages"]))

    def test_ctrl_c_requests_collection_and_cannot_record_a_pass(self):
        previous = signal.getsignal(signal.SIGINT)
        report = self.check_fallback_host(interrupt=True)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        self.assertEqual(report["state"], "INCOMPLETE")
        self.assertEqual(report["errors"], [dict(kind="infrastructure", message="interrupted")])

    def check_fallback_host(self, cleanup_error=None, *, interrupt=False):
        first, ready = node("busy"), node("ready")
        args = argparse.Namespace(ref=None, only=None, base="base", timeout=60,
                                  kunit_backend="qemu", keep_logs=False)

        def collect(node, meta, options, out, stop, record):
            self.assertEqual(node.host.target, "ready")
            if interrupt:
                signal.raise_signal(signal.SIGINT)
                self.assertTrue(stop.is_set())
            self.assertGreater(meta["started_at_ns"], 0)
            self.assertEqual(meta["started_at_ns"], json.loads(
                (out / "input.json").read_bytes())["started_at_ns"])
            for name in node.assignment.stages:
                record("ready", dict(name=name, state="PASS", exit_code=0, warnings=0, examples=[]))
            return []

        def prepare(candidate, host, *args):
            self.assertNotEqual(host.target, "spare")
            if host == first.host:
                if cleanup_error:
                    candidate.callback(Mock(side_effect=cleanup_error))
                raise RuntimeError("workspace startup timed out")
            return ready

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            out = Path(tmp)
            for key, value in dict(
                load_profile=("vms", [first.host, ready.host, node("spare").host], 1),
                environment_key="fingerprint", prepare_transfer=Mock(),
                select_source=Source(out, "head", "head"), git=b"tree",
            ).items():
                stack.enter_context(patch.object(controller, key, return_value=value))
            verify = stack.enter_context(patch.object(controller, "verify_collected"))
            stack.enter_context(patch.object(controller, "prepare", side_effect=prepare))
            stack.enter_context(patch.object(controller, "collect", side_effect=collect))
            status = controller.with_target(args, out, out, project=APP)
            self.assertEqual(status, 130 if interrupt else int(cleanup_error is not None))
            self.assertEqual(verify.call_count, int(not interrupt and cleanup_error is None))
            report = json.loads((out / "summary.json").read_bytes())
            self.assertEqual(report["started_at_ns"], json.loads(
                (out / "input.json").read_bytes())["started_at_ns"])
            self.assertEqual(report["unavailable"], {"busy": "workspace startup timed out"})
            self.assertEqual({row["host"] for row in report["stages"]}, {"ready"})
            self.assertIn("lint", report["expected"])
            self.assertEqual(json.loads((out / "progress.json").read_bytes())["owners"]["lint"],
                             "ready")
            return report

    def test_interruption_kills_worker_that_ignores_eof(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        n = node("vm")
        n.folder = out / "host"
        n.folder.mkdir()
        n.assignment = KUNIT
        script = """
import time
print('@ori-check {"name":"kunit-build","state":"PASS","exit_code":0,"warnings":0}')
time.sleep(5)
"""
        process = subprocess.Popen([sys.executable, "-u", "-c", script],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        record = Mock(side_effect=[KeyboardInterrupt(), None])
        with (patch.object(controller.sp, "Popen", return_value=process),
              patch.object(controller, "sync"), patch.object(controller, "SETUP_TIMEOUT", 0.1),
              self.assertRaises(KeyboardInterrupt)):
            controller.collect(n, {}, {"timeout": 1}, out, threading.Event(), record)
        self.assertLess(process.returncode, 0)
        self.assertEqual(record.call_args.args[1]["state"], "INCOMPLETE")

    def test_missing_final_row_does_not_pass_on_live_progress_alone(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        n = node("vm")
        n.folder = out / "host"
        n.folder.mkdir()
        n.assignment = PLAN.describe(["smatch"])
        row = dict(name="smatch", state="PASS", exit_code=0, warnings=0)
        cmd = [sys.executable, "-c", f"print({('@ori-check ' + json.dumps(row))!r})"]
        (n.folder / "summary.json").write_text(json.dumps(
            dict(snapshot="head", state="PASS", stages=[])))
        with patch.object(n, "command", return_value=cmd), patch.object(controller, "sync"):
            issues = controller.collect(n, {"snapshot": "head", "keep_logs": False},
                                        {"timeout": 1}, out, threading.Event(), Mock())
        self.assertIn("vm: final stage inventory mismatch", issues)

    def test_silent_worker_is_stopped_and_missing_stages_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            n = node("vm")
            n.folder = out / "host"
            n.folder.mkdir()
            n.assignment = KUNIT
            rows, released = [], []
            n.guardian.callback(released.append, True)
            with (patch.object(n, "command", return_value=["sleep", "10"]),
                  patch.object(controller, "sync"), patch.object(controller, "SETUP_TIMEOUT", 0.2)):
                issues = controller.collect(n, {}, {"timeout": 0.05}, out,
                                            threading.Event(), lambda _, row: rows.append(row))
            self.assertTrue(any("worker idle timeout" in issue for issue in issues))
            self.assertEqual({row["name"]: row["state"] for row in rows},
                             {"kunit-build": "INCOMPLETE", "kunit-run": "INCOMPLETE"})
            self.assertEqual(released, [True])

    def test_unchanged_heartbeats_do_not_extend_the_stage_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            n = node("vm")
            n.folder = out / "host"
            n.folder.mkdir()
            n.assignment = KUNIT
            rows = []
            script = """
import time
print('@ori-check {"name":"kunit-build","state":"PASS","exit_code":0,"warnings":0}')
for _ in range(60):
    print("Progress: 0/1 jobs complete")
    time.sleep(0.05)
"""
            with (patch.object(n, "command", return_value=[sys.executable, "-u", "-c", script]),
                  patch.object(controller, "sync"), patch.object(controller, "SETUP_TIMEOUT", 0.2)):
                issues = controller.collect(n, {}, {"timeout": 0.05}, out,
                                            threading.Event(), lambda _, row: rows.append(row))
            self.assertGreater((n.folder / "console.log").read_text().count("Progress:"), 1)
            self.assertTrue(any("worker idle timeout" in issue for issue in issues))
            self.assertEqual({row["name"]: row["state"] for row in rows},
                             {"kunit-build": "PASS", "kunit-run": "INCOMPLETE"})

    def test_early_worker_error_reaches_controller(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            n = node("vm")
            n.folder = out / "host"
            remote = out / "remote"
            n.folder.mkdir()
            remote.mkdir()
            n.assignment = KUNIT
            cmd = [
                sys.executable,
                "-c",
                "from ori.check.main import worker_main; worker_main()",
                "_worker",
                remote,
            ]

            def local_sync(*args):
                source = args[-2]
                if isinstance(source, Path):
                    shutil.copyfile(source, remote / "input.json")
                else:
                    shutil.copytree(remote / "reports", n.folder, dirs_exist_ok=True)

            rows = []
            with (
                patch.object(controller, "sync", side_effect=local_sync),
                patch.object(n, "command", return_value=cmd),
            ):
                issues = controller.collect(
                    n,
                    {"snapshot": "head"},
                    {"timeout": 10, "kunit_backend": "invalid"},
                    out,
                    threading.Event(),
                    lambda _, row: rows.append(row),
                )
            reason = "KUnit requires the QEMU backend"
            self.assertEqual(issues, [f"vm: worker failed: {reason} (see host/console.log)"])
            self.assertIn(reason, (n.folder / "console.log").read_text())
            self.assertEqual(
                {r["name"]: r["state"] for r in rows},
                {"kunit-build": "INCOMPLETE", "kunit-run": "INCOMPLETE"},
            )

    def test_controller_persists_completed_and_missing_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            n = node("vm")
            args = argparse.Namespace(
                ref=None, only=None, base="base",
                timeout=60, kunit_backend="qemu",
            )

            def collect(node, meta, options, out, stop, record):
                record("vm", dict(name="kunit-build", state="PASS", exit_code=0,
                                  warnings=0, examples=[]))
                return ["vm: transport lost"]

            with contextlib.ExitStack() as mocks:
                for key, value in dict(
                    load_profile=("vms", [n.host], 2), prepare_transfer=Mock(),
                    select_source=Source(out, "head", "head"),
                    git=b"tree",
                    prepare=n, environment_key='b' * 64,
                ).items():
                    mocks.enter_context(patch.object(controller, key, return_value=value))
                mocks.enter_context(patch.object(controller, "collect", side_effect=collect))
                status = controller.with_target(args, out, out, project=APP)
            self.assertNotEqual(status, 0)
            report = json.loads((out / "summary.json").read_bytes())
            self.assertEqual(
                {r["name"]: r["state"] for r in report["stages"]},
                {"kunit-build": "PASS", "kunit-run": "INCOMPLETE", "lint": "INCOMPLETE",
                 "plugin": "INCOMPLETE", "cli": "INCOMPLETE", "kernel": "INCOMPLETE"},
            )
            self.assertIn("vm: transport lost", (out / "report.txt").read_text())

    def test_guardian_reaps_only_unlocked_workspace_leases(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:

            def open_run():
                cmd = [
                    "python3",
                    Path(__file__).resolve().parents[2] / "ori/check/guardian.py",
                    tmp,
                ]
                proc = stack.enter_context(
                    subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                )
                stack.callback(proc.stdin.close)
                return Path(proc.stdout.readline().strip())

            live = open_run()
            stale = live.parent / "ori-check.orphan"
            stale.mkdir()
            (stale / "guardian.lease").touch()
            unrelated = live.parent / "ori-check.unmanaged"
            unrelated.mkdir()
            other = open_run()
            self.assertFalse(stale.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(live.exists() and other.exists())
            stack.close()
            self.assertFalse(live.exists() or other.exists())

    def test_guardian_expires_even_if_the_ssh_server_keeps_stdin_open(self):
        import time

        with (
            tempfile.TemporaryDirectory() as tmp,
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import sys; from ori.check.guardian import main; main(sys.argv[1], 0.3)",
                    tmp,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as proc,
        ):
            path = Path(proc.stdout.readline().strip())
            for _ in range(4):
                proc.stdin.write(".")
                proc.stdin.flush()
                time.sleep(0.1)
                self.assertTrue(path.is_dir())
            self.assertEqual(proc.wait(timeout=3), 0)
            self.assertFalse(path.exists())


class CompletedEvidence(unittest.TestCase):
    def test_guest_panic_visible_without_native_result(self):
        from ori.check.report import overview

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "input.json").write_text(
                json.dumps(dict(target="vm", head="head", snapshot="head"))
            )
            (out / "kunit-run").mkdir()
            log = "kunit-run/console.log"
            (out / log).write_text(
                "[   35.83] BUG: kernel NULL pointer dereference\n"
                "[   35.84] RIP: 0010:example_func[PASS] example_suite\n"
                "[   35.84] RIP: 0010:0x0\n"
                "KERNEL: Kernel panic - not syncing: Fatal exception in interrupt\n"
            )
            row = dict(name="kunit-run", state="FAIL", reason="missing KUnit result.json", log=log)
            overview(out, dict(stages=[row], state="FAIL", errors=[]))
            report = (out / "report.txt").read_text()
            self.assertIn("Kernel panic - not syncing: Fatal exception in interrupt", report)
            self.assertIn("BUG: kernel NULL pointer dereference", report)
            self.assertIn("RIP: 0010:0x0", report)
            self.assertNotIn("example_suite", report)
            self.assertIn(log, report)

    def test_disconnect_after_completion_keeps_artifact_and_releases_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            n = node("one")
            n.folder = out / "host"
            n.folder.mkdir()
            n.assignment = PLAN.resolve(["coccicheck", "smatch"])
            row = dict(
                name="coccicheck", state="PASS", exit_code=0, warnings=0, reason="",
                log="coccicheck/console.log"
            )
            cmd = [
                sys.executable,
                "-c",
                f"print({('@ori-check ' + json.dumps(row))!r}); raise SystemExit(255)",
            ]

            def sync(*args):
                if str(args[-2]).endswith("/reports/coccicheck/"):
                    folder = Path(args[-1])
                    folder.mkdir()
                    (folder / "console.log").write_text("completed")

            releases = []
            n.guardian.callback(releases.append, True)
            rows = []
            with (
                patch.object(controller, "sync", side_effect=sync),
                patch.object(n, "command", return_value=cmd),
            ):
                issues = controller.collect(
                    n,
                    {"snapshot": "head"},
                    {"timeout": 10},
                    out,
                    threading.Event(),
                    lambda host, r: rows.append((host, r)),
                )
            self.assertEqual(rows[0], ("one", row))
            self.assertEqual(
                [(r["name"], r["state"]) for _, r in rows[1:]], [("smatch", "INCOMPLETE")]
            )
            self.assertTrue(any("255" in msg for msg in issues))
            self.assertEqual((out / row["log"]).read_text(), "completed")
            self.assertEqual(releases, [True])


class WorktreeSnapshot(unittest.TestCase):
    def test_capture_checks_current_files_and_leaves_the_source_index_alone(self):
        from ori.check.common import git, oid
        from ori.check.snapshot import snapshot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            subprocess.run(["git", "init", "-q", root], check=True)
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@localhost")
            (root / ".gitignore").write_text("ignored\n")
            (root / "changed").write_text("committed\n")
            (root / "removed").write_text("committed\n")
            git(root, "add", ".")
            git(root, "commit", "-qm", "base")
            head = oid(root)
            (root / "changed").write_text("staged\n")
            git(root, "add", "changed")
            (root / "changed").write_text("worktree\n")
            (root / "removed").unlink()
            (root / "ignored").write_text("ignored\n")
            (root / "added").write_text("new\n")
            before = git(root, "write-tree")
            dest = Path(tmp) / "snapshot"
            checked = snapshot(root, dest)
            self.assertNotEqual(checked, head)
            self.assertEqual(oid(root), head)
            self.assertEqual(git(root, "write-tree"), before)
            self.assertEqual(git(dest, "show", "HEAD:changed"), b"worktree\n")
            self.assertEqual(
                git(dest, "ls-tree", "--name-only", "HEAD").splitlines(),
                [b".gitignore", b"added", b"changed"],
            )
            self.assertEqual(checked, snapshot(root, Path(tmp) / "second"))
