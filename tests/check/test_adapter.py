"""One immutable adapter per runner, independent of workstation paths and other bindings."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import projects
from ori.check.bundle import build_runner
from ori.check.report import runner_digest
from tests.check.check_fixtures import FIXTURES, fixture


class AdapterSnapshot(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = shutil.copytree(FIXTURES / "app", self.home / "sample adapter")
        self.checks = self.policy / "checks"

    def test_worker_excludes_workstation_commands(self):
        runner = build_runner(self.home / "worker", self.load())
        with zipfile.ZipFile(runner) as archive:
            members = set(archive.namelist())
            self.assertIn("ori/check/main.py", members)
            self.assertIn("ori/osak/plan.py", members)
            self.assertRegex(archive.read("ori/check/workstation.sha256"), rb"^[0-9a-f]{64}$")
            local = [name for name in members if name.startswith("ori/")
                     and name != "ori/__init__.py"
                     and not name.startswith(("ori/check/", "ori/osak/"))]
            self.assertEqual(local, [])
            self.assertFalse(any(name.startswith("ori/") and name.endswith("/cli.py")
                                 for name in members))
            for module in ("controller", "history", "profile", "transport"):
                self.assertNotIn(f"ori/check/{module}.py", members)

    def load(self):
        return projects.Project.load(self.policy / "project.toml", directory=self.policy)

    def test_only_the_selected_policy_travels_and_matches_the_checkout_digest(self):
        (self.policy / "lint").mkdir()
        (self.policy / "lint/__init__.py").write_text("raise AssertionError()")
        (self.checks / "notes.txt").write_text("local notes")
        (self.checks / "values.py").write_text("VALUE = 1")
        with (self.checks / "__init__.py").open("a") as stream:
            stream.write("\nfrom .values import VALUE\n")
        original = self.load()
        (self.checks / "values.py").write_text("VALUE = 2")
        changed = self.load()
        self.assertEqual(changed.check_adapter.VALUE, 2)
        self.assertEqual(original.check_adapter.VALUE, 1)
        self.assertNotEqual(runner_digest(changed), runner_digest(original))
        self.assertIsNone(original.lint_adapter)
        shutil.rmtree(self.policy)
        runner = build_runner(self.home / "worker", original)
        with zipfile.ZipFile(runner) as archive:
            self.assertEqual([p for p in archive.namelist() if p.endswith("project.toml")],
                             ["projects/selected/project.toml"])
            policy = [p for p in archive.namelist() if p.startswith("projects/selected/")]
            self.assertEqual(policy, ["projects/selected/project.toml",
                                      "projects/selected/checks/__init__.py",
                                      "projects/selected/checks/values.py"])
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from ori.check.project import assigned_project
from ori.check.report import runner_digest
for name in ("app", "osak:app"):
    selected = assigned_project(name)
    assert selected.directory is None and selected.check_adapter.VALUE == 1
    print(runner_digest(selected))
for name in ("lib", "ori-harness", "osak:driver"):
    try:
        assigned_project(name)
    except ValueError:
        continue
    raise AssertionError(name)
"""
        result = subprocess.check_output([sys.executable, "-I", "-B", "-c", script, runner],
                                         cwd=self.home, text=True)
        self.assertEqual(result.splitlines(),
                         [runner_digest(original), runner_digest(original.for_osak())])

    def test_bundled_worker_uses_the_same_manifest_without_a_harness_checkout(self):
        script = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from ori.check.project import assigned_project
from ori.check.report import runner_digest
project = assigned_project(sys.argv[2])
checks = project.checks
print(json.dumps([runner_digest(project), sorted(checks.commands), checks.worker_tools,
                  checks.worker_env, checks.kernel_tree_env,
                  sorted(k for k, cmd in checks.commands.items() if cmd.hooks.checkout_probe)]))
"""
        for name in projects.BUNDLED:
            project = fixture(name)
            worker = build_runner(self.home / name, project)
            again = build_runner(self.home / (name + "-again"), project)
            self.assertEqual(worker.read_bytes(), again.read_bytes())
            self.assertEqual(project.supports_osak, name == "scst")
            keys = [name, "osak:" + name] if project.supports_osak else [name]
            for key in keys:
                with self.subTest(project=key):
                    policy = project if key == name else project.for_osak()
                    checks = policy.checks
                    result = subprocess.check_output(
                        [sys.executable, "-I", "-B", "-c", script, worker, key],
                        cwd=self.home, text=True,
                    )
                    self.assertEqual(json.loads(result), [
                        runner_digest(policy), sorted(checks.commands), checks.worker_tools,
                        list(checks.worker_env),
                        list(checks.kernel_tree_env) if checks.kernel_tree_env else None,
                        ["python"] if name == "osa-k" else [],
                    ])
            self.assertFalse(project.lint.unset_env)

    def test_guides_and_other_adapters_do_not_invalidate_a_report(self):
        digest = runner_digest(self.load())
        (self.policy / "review.md").write_text("Updated review instructions")
        other = shutil.copytree(FIXTURES / "driver", self.home / "other")
        (other / "checks/__init__.py").write_text("raise AssertionError()")
        self.assertEqual(digest, runner_digest(self.load()))

    def test_declared_extensions_cannot_disappear_or_follow_outside_links(self):
        (self.checks / "__init__.py").unlink()
        with self.assertRaisesRegex(ValueError, "expected extension package"):
            self.load()
        (self.checks / "__init__.py").symlink_to(self.policy / "review.md")
        with self.assertRaisesRegex(ValueError, "unexpected link"):
            self.load()

    def test_bad_checks_do_not_fall_back_to_the_default_plan(self):
        for body in ("", "CHECKS = None", "invalid Python"):
            with self.subTest(body=body):
                (self.checks / "__init__.py").write_text(body)
                with self.assertRaisesRegex(ValueError, "checks"):
                    self.load().checks.plan("app")
