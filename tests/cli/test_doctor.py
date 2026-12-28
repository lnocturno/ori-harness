"""Host inspection stays independent of remote project checkouts."""

import io
import json
import os
import subprocess
import sys
from contextlib import ExitStack, redirect_stdout
from unittest.mock import Mock, patch

from ori.common.git import CheckBlocked
from ori.host import diagnostics, doctor, inspection
from ori.osak import inventory
from tests.check.check_fixtures import fixture, scan_only_validation, validation
from tests.cli.test_host import HostCommands


class Doctor(HostCommands):
    def setUp(self):
        super().setUp()
        self.config.write_text("""
default_host = "one"
[kunit]
cpus = 4
memory_gib = 4
[hosts.one]
ssh = "user@one"
[hosts.other]
ssh = "user@other"
[hosts.other.systemd]
MemoryMax = "4G"
""")
        self.registry = self.enterContext(patch.object(doctor.registry, "load")).return_value
        self.registry.projects = {"app": Mock()}
        self.enterContext(patch.object(doctor.projects, "declared_project",
                                       return_value=fixture("app")))
        self.probe = self.enterContext(patch.object(inspection, "inspect_host"))
        self.info = dict(
            cpus=8, ram_gib=12, kernel_devel="/headers", kernel="test",
            stage_runtime=True, private_mounts=True, python_zstd=True, workspace_writable=True,
            kunit_module="kunit.ko", guest_missing=[],
            tools=dict.fromkeys(("make", "gcc", "git", "python3", "rsync", "uvx"), True),
            analyzers={name: dict(state="READY", version="1.2", revision=None, path="/test")
                       for name in inventory.TOOLS},
        )
        self.probe.return_value = dict(access="online", machine=self.info)

    def render(self, result):
        with redirect_stdout(io.StringIO()) as output:
            diagnostics.display(result)
        return output.getvalue()

    def test_one_probe_per_host_and_unavailable_checkout(self):
        broken = Mock()
        broken.checkout.side_effect = CheckBlocked("missing checkout")
        self.registry.projects["lost"] = broken
        result = self.command("doctor", code=2)
        self.assertEqual(self.probe.call_count, 2)
        first, second = result["hosts"]
        self.assertEqual(first["projects"], {"app": "READY", "lost": "UNKNOWN"})
        self.assertEqual(second["projects"]["app"], "BLOCKED")
        self.assertIn("missing checkout", self.render(result))
        self.assertIn("7/7", self.render(result))

    def test_matrix_hides_job_details_until_focused(self):
        self.info["guest_missing"] = ["virtme-run"]
        # Leave project extensions loaded during the command in sys.modules.
        with ExitStack() as stack:
            for name in ("ori.host.diagnostics", "rich"):
                stack.callback(sys.modules.__setitem__, name, sys.modules[name])
                sys.modules[name] = None
            result = self.command("doctor", code=1)
        host = result["hosts"][0]
        self.assertNotIn("machine", host)
        self.assertNotIn("last_pass", host)
        self.assertEqual(host["issues"], [dict(scope="check", project="app", stage="kunit",
                                               state="MISSING", requirement="virtme-run",
                                               detail="unavailable: virtme-run")])
        output = self.render(result)
        self.assertRegex(output, r"Project\s+one\s+other\s+Ready")
        self.assertRegex(output, r"app\s+✗\s+✗\s+0/2")
        self.assertRegex(output, r"OSA-K\s+7/7")
        self.assertNotIn("virtme-run", output)
        self.assertTrue(output.startswith("Project"))
        self.assertNotIn("online", output)
        single = self.render(self.command("doctor", "one", code=1))
        self.assertRegex(single, r"Host\s+one\s+SSH\s+user@one\s+● Online")
        self.assertRegex(single, r"Project\s+Status\s+Stage\s+Problem")
        self.assertRegex(single, r"app\s+✗ Blocked\s+kunit\s+virtme-run")
        focused = self.render(self.command("doctor", "--project", "app", code=1))
        self.assertIn("KUNIT", focused)
        self.assertIn("virtme-run", focused)

    def test_extended_issues_group_only_shared_requirements(self):
        self.info.update(guest_missing=["qemu", "kvm"], kunit_module=None)
        checks = fixture("app").checks

        def assess(name, entry, osak):
            plan = checks.plan(name)
            plan.built_in = name == "beta"
            return doctor.Assessment(plan, plan.resolve(None).tasks, checks), {}

        self.registry.projects["beta"] = Mock()
        with patch.object(doctor, "assess_project", side_effect=assess):
            result = self.command("doctor", "--extended", code=1)
        output = self.render(result)
        self.assertEqual(output.count("qemu"), 1)
        self.assertRegex(output, r"kvm\s+✗\s+✗")
        self.assertRegex(output, r"qemu\s+✗\s+✗")
        self.assertIn("Other problems", output)
        self.assertRegex(output, r"other\s+kunit\s+needs 5 GiB including QEMU, budget 4 GiB\s+"
                         r"app, beta")
        self.assertEqual(output.count("missing loadable KUnit module or tools"), 2)
        self.assertNotRegex(output, r"module or tools\s+app, beta")

    def test_dependency_matrix_keeps_unknown_hosts_and_deduplicates_analyzers(self):
        self.config.write_text(self.config.read_text().replace('ssh = "user@one"',
                                                               'ssh = "two"', 1))
        self.info["analyzers"]["coccicheck"].update(state="MISSING", error="spatch missing",
                                                     path=None, version=None)
        self.probe.side_effect = lambda target, *args: (
            dict(access="timeout", error="SSH timed out") if target == "two"
            else dict(access="online", machine=self.info))
        output = self.render(self.command("doctor", "--extended", code=2))
        self.assertRegex(output, r"Dependency\s+one\s+other")
        self.assertRegex(output, r"coccicheck\s+\?\s+✗")
        self.assertIn("SSH timed out", output)
        self.assertNotIn("spatch missing", output)

    def test_common_runtime_failure_is_explained_once(self):
        self.info["workspace_writable"] = False
        result = self.command("doctor", "one", code=1)
        host, = result["hosts"]
        self.assertEqual(host["runtime"], "BLOCKED")
        self.assertEqual(host["projects"]["app"], "BLOCKED")
        self.assertEqual(host["osak"]["state"], "BLOCKED")
        self.assertEqual([i["scope"] for i in host["issues"]], ["host"])
        output = self.render(result)
        self.assertEqual(output.count("/var/tmp"), 1)
        self.assertIn("7/7 !", output)

    def test_project_uses_shared_guest_and_individual_ram_ceiling_without_scanning(self):
        result = self.command("doctor", "other", "--project", "app",
                              "--extended", code=1)
        self.assertFalse(self.probe.call_args.args[1]["scans"])
        host, = result["hosts"]
        self.assertEqual(host["projects"], {"app": "BLOCKED"})
        self.assertEqual(host["jobs"]["kunit"], "BLOCKED")
        issue, = host["issues"]
        self.assertEqual((issue["stage"], issue["requirement"]), ("kunit", "ram_gib"))
        self.assertIn("needs 5 GiB", self.render(result))
        self.command("doctor", "one", "--project", "app")

    def test_parent_cpu_quota_can_block_the_guest(self):
        self.info["slice_limits"] = dict(cpu_percent=350)
        host, = self.command("doctor", "one", "--project", "app", code=1)["hosts"]
        self.assertEqual(host["budget"]["cpu_percent"], 350)
        self.assertEqual(host["jobs"]["kunit"], "BLOCKED")
        self.assertIn("needs 4 vCPUs, budget 3.5", host["issues"][0]["detail"])

    def test_osak_versions_and_required_python_without_any_project(self):
        self.info["python_zstd"] = False
        result = self.command("doctor", "one", "--osak", code=1)
        doctor.registry.load.assert_not_called()
        self.assertFalse(self.probe.call_args.args[1]["guest"])
        text = self.render(result)
        for value in ("3.14", "compression.zstd", "1.2"):
            self.assertIn(value, text)
        self.command("doctor", "one", "--project", "app")

    def test_export_is_required_even_when_every_selected_tool_is_present(self):
        data = validation()
        with (patch.object(doctor, "pinned"), patch.object(doctor.discovery, "validate",
                                                          return_value=data),
              patch.object(doctor.discovery, "plan", return_value=data["plan"])):
            result = self.command("doctor", "one", "--osak", "--project", "app", code=1)
        host, = result["hosts"]
        self.assertEqual(host["osak"], dict(ready=6, total=6, state="BLOCKED"))
        self.assertEqual(host["jobs"]["analyzer-build"], "BLOCKED")
        output = self.render(result)
        self.assertIn("6/6 !", output)
        self.assertRegex(output, r"analyzer-build\s+codec")

    def test_versions_missing_binary_and_actionable_exceptions(self):
        tools = self.info["analyzers"]
        tools["checkpatch"].update(version=None, path=None)
        tools["coccicheck"].update(state="MISSING", error="spatch missing", path=None,
                                    version=None)
        tools["smatch"].update(version="v0.5.0-9187-g5189e3fb", revision="f" * 40)
        output = self.render(self.command("doctor", "one", "--osak", code=1))
        self.assertTrue(output.startswith("Host"))
        self.assertRegex(output, r"OSA-K\s+one")
        self.assertRegex(output, r"checkpatch\s+Bundled")
        self.assertRegex(output, r"coccicheck\s+MISSING")
        self.assertIn("5189e3fb", output)
        self.assertNotIn("v0.5.0", output)
        self.assertNotIn("Issues", output)
        tools["cppcheck"].update(state="INCOMPATIBLE", version="2.21", error="requires 2.22+")
        tools["sparse"].update(state="UNKNOWN", error="timed out", version=None)
        result = self.command("doctor", "one", "--osak", "--extended", code=2)
        self.assertEqual(result["status"], "INCOMPLETE")
        output = self.render(result)
        for value in ("2.21 !", "requires 2.22+", "UNKNOWN", "timed out", "v0.5.0-9187",
                      "4/7 ?", "/test", "f" * 40):
            self.assertIn(value, output)
        self.assertNotIn("spatch missing", output)

    def test_project_scan_only_uses_enabled_tools_and_relevant_export_requirements(self):
        data = dict(scan_only_validation("checkpatch"), project="app")
        self.info.update(private_mounts=False, analyzers={"checkpatch": dict(
            state="BLOCKED", version=None, error="missing perl", path=None, revision=None)})
        with (patch.object(doctor, "pinned"), patch.object(doctor.discovery, "validate",
                                                          return_value=data),
              patch.object(doctor.discovery, "plan", return_value=data["plan"])):
            result = self.command("doctor", "one", "--osak", "--project", "app", code=1)
        self.assertFalse(self.probe.call_args.args[1]["shared"])
        self.assertEqual(result["analyzers"], ["checkpatch"])
        issue, = result["hosts"][0]["issues"]
        self.assertEqual(issue, dict(scope="osak", project="app", stage="checkpatch",
                                     state="BLOCKED", requirement="checkpatch",
                                     detail="missing perl"))


class Probe(HostCommands):
    def test_checkpatch_needs_only_host_helpers_before_transfer(self):
        env = dict(PATH=str(self.home))
        for name in ("git", "perl", "diff"):
            (self.home / name).touch(mode=0o755)
        scans = {"checkpatch": {}}
        with patch.object(inventory.subprocess, "run") as run:
            result = inventory.inventory(env, scans)["checkpatch"]
            run.assert_not_called()
        self.assertEqual(result, dict(state="READY", version=None, path=None, revision=None))
        for name in ("git", "perl", "diff"):
            with self.subTest(missing=name):
                (self.home / name).unlink()
                result = inventory.inventory(env, scans)["checkpatch"]
                self.assertEqual(result["state"], "BLOCKED")
                self.assertEqual(result["error"], f"missing {name}")
                (self.home / name).touch(mode=0o755)

    def test_standalone_archive_observes_missing_tools_without_a_worker_install(self):
        request = dict(tools=[], packages={}, scans={"sparse": {}}, guest=False, shared=False)
        command = [sys.executable, "-IB", "-c", inspection.INSPECT, json.dumps(request)]
        output = subprocess.check_output(command, input=inspection.archive(), cwd=self.home,
                                         env=dict(os.environ, PATH="", HOME=str(self.home)))
        caps = json.loads(output)
        self.assertFalse(caps["stage_runtime"])
        self.assertEqual(caps["analyzers"]["sparse"]["state"], "MISSING")
        self.assertIn("workspace_writable", caps)
        self.assertNotIn("workspace", caps)

    def test_binary_helper_version_and_timeout_have_distinct_states(self):
        with (patch.object(inventory, "locate", return_value=self.home / "cppcheck"),
              patch.object(inventory.subprocess, "run") as run):
            run.return_value.stdout = "Cppcheck 2.21"
            tool = inventory.inventory({}, {"cppcheck": {}})["cppcheck"]
            self.assertEqual((tool["state"], tool["version"]), ("INCOMPATIBLE", "2.21"))
            run.side_effect = subprocess.TimeoutExpired("cppcheck", 3)
            tool = inventory.inventory({}, {"cppcheck": {}})["cppcheck"]
            self.assertEqual(tool["state"], "UNKNOWN")
            spec = {"checkpatch": {"executables": ["perl"]}}
            tool = inventory.inventory({"PATH": ""}, spec)["checkpatch"]
            self.assertEqual((tool["state"], tool["error"]), ("BLOCKED", "missing perl"))

    def test_version_selection_minimum_and_missing_variant(self):
        with patch.object(inventory.subprocess, "run") as run:
            run.return_value.stdout = "LLVM\n  LLVM version 23.1.6 (release)\n"
            self.assertEqual(inventory.version("clang-tidy", "tidy", {}), "23.1.6")
            run.return_value.stdout = "Cppcheck 2.21.1"
            with self.assertRaisesRegex(ValueError, "2.22"):
                inventory.version("cppcheck", "cppcheck", {})
        with patch.object(inventory, "managed_bin", return_value=self.home / "bin"):
            selected = {"smatch": dict(variant="a" * 64)}
            tool = inventory.inventory({}, selected, versions=False)["smatch"]
            self.assertIn("missing worker variant", tool["error"])
