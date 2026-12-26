"""Host inspection stays independent of remote project checkouts."""

import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from ori.check.report import SCHEMA
from ori.common.git import CheckBlocked
from ori.host import diagnostics, doctor, inspection
from ori.osak import inventory
from tests.check.check_fixtures import fixture, scan_only_validation
from tests.cli.test_host import HostCommands


class Doctor(HostCommands):
    def setUp(self):
        super().setUp()
        self.config.write_text("""
[hosts.one]
ssh = "user@one"
cpus = 8
ram_gib = 12
guest_cpus = 4
guest_mib = 4096
[hosts.other]
ssh = "user@one"
cpus = 2
ram_gib = 2
[profiles.small]
parallel = 1
hosts = [{ host = "one", ram_gib = 4 }]
""")
        self.registry = self.enterContext(patch.object(doctor.registry, "load")).return_value
        self.registry.projects = {"app": Mock()}
        self.enterContext(patch.object(doctor.projects, "declared_project",
                                       return_value=fixture("app")))
        self.probe = self.enterContext(patch.object(inspection, "inspect_host"))
        self.info = dict(
            cpus=8, ram_gib=12, kernel_devel="/headers", kernel="test", system="os", model="cpu",
            memory_bytes=12 << 30, workspace=dict(path="/var/tmp", mount="/", filesystem="xfs",
                                                total_bytes=10 << 30, free_bytes=1 << 20),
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

    def test_one_observation_distinct_routes_and_unavailable_checkout(self):
        broken = Mock()
        broken.checkout.side_effect = CheckBlocked("missing checkout")
        self.registry.projects["lost"] = broken
        result = self.command("doctor", code=2)
        self.assertEqual(self.probe.call_count, 1)
        first, second = result["hosts"]
        self.assertEqual(first["projects"], {"app": "READY", "lost": "UNKNOWN"})
        self.assertEqual(second["projects"]["app"], "BLOCKED")
        self.assertIn("missing checkout", self.render(result))
        self.assertIn("7/7", self.render(result))

    def test_project_uses_profile_memory_without_scanning_or_trusting_last_pass(self):
        folder = self.home / "ori-check/app/ref/20261225-120000-id"
        folder.mkdir(parents=True)
        data = dict(schema=SCHEMA, target="user@one", project="app", scope="check", seconds=1,
                    state="PASS", snapshot="a" * 40)
        (folder / "summary.json").write_text(json.dumps(data))
        result = self.command("doctor", "--profile", "small", "--project", "app",
                              "--extended", code=1)
        self.assertFalse(self.probe.call_args.args[1]["scans"])
        host, = result["hosts"]
        self.assertEqual(host["state"], "BLOCKED")
        self.assertEqual(list(host["issues"]), ["app/kunit"])
        text = self.render(result)
        for value in ("needs 5 GiB", "xfs", "aaaaaaaa", "BLOCKED"):
            self.assertIn(value, text)
        self.command("doctor", "one", "--project", "app")

    def test_osak_versions_and_required_python_without_any_project(self):
        self.info["python_zstd"] = False
        result = self.command("doctor", "one", "--osak", code=1)
        doctor.registry.load.assert_not_called()
        self.assertFalse(self.probe.call_args.args[1]["guest"])
        text = self.render(result)
        for value in ("3.14", "compression.zstd", "1.2"):
            self.assertIn(value, text)
        self.command("doctor", "one", "--project", "app")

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
        self.assertEqual(result["hosts"][0]["issues"], {"app/checkpatch": ["missing perl"]})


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
        self.assertEqual(caps["analyzers"]["sparse"]["state"], "BLOCKED")
        self.assertEqual(caps["workspace"]["path"], "/var/tmp")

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
