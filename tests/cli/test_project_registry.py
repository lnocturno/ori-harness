"""Check workstation configuration independently of GitLab and the audit journal."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ori.common.git import git
from ori.project import registry as project_registry


class LocalRegistryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.home / "config/ori-harness/config.toml"
        self.config.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.home / "config"),
                                     XDG_STATE_HOME=str(self.home / "state")))

    def checkout(self, name):
        path = self.home / name
        git(self.home, "init", "-q", str(path))
        git(path, "remote", "add", "origin", "https://git.example/team/driver.git")
        return path

    def test_binding_and_monitor_policy_resolve_the_same_project(self):
        path = self.checkout("driver")
        project_registry.register("sample-kit", path, "main")
        registered = project_registry.load().projects["sample-kit"]
        self.assertEqual((registered.repository, registered.ref), (path, "main"))
        self.assertFalse(registered.reviews)
        self.config.write_text(
            '[projects.sample-kit]\nrepository = "~/driver"\nreview = "others"\n')
        configured = project_registry.load().projects["sample-kit"]
        self.assertEqual(configured.ref, "main")
        self.assertTrue(configured.reviews)
        with self.assertRaisesRegex(ValueError, "configured"):
            project_registry.register("sample-kit", self.home / "other", "other", replace=True)

    def test_binding_supplies_the_branch_after_monitor_configuration(self):
        self.config.write_text('[projects.app]\nrepository = "~/app"\nreview = "others"\n')
        primary = self.checkout("app")
        project_registry.register("app", self.checkout("other"), "main")
        self.assertIsNone(project_registry.load().projects["app"].ref)
        project_registry.register("app", primary, "develop")
        project = project_registry.load().projects["app"]
        self.assertEqual(project.ref, "develop")
        self.assertTrue(project.reviews)

    def test_explicit_opt_in_and_lazy_paths(self):
        self.config.write_text("""
[projects.unknown]
repository = "~/not-available"
[projects.library]
repository = "/path with spaces"
review = "others"
""")
        registry = project_registry.load()
        project = registry.projects["library"]
        self.assertFalse(project.include_own or project.review_existing)
        self.assertEqual(list(registry.projects), ["unknown", "library"])
        self.assertFalse(registry.projects["unknown"].reviews)
        self.assertEqual(registry.projects["unknown"].repository, self.home / "not-available")
        self.assertTrue(registry.projects["library"].reviews)

    def test_main_checkout_from_linked_worktree(self):
        main = self.home / "main"
        git(self.home, "init", "-q", str(main))
        git(main, "-c", "user.name=Test", "-c", "user.email=t@example.org",
            "commit", "--allow-empty", "-qm", "base")
        git(main, "worktree", "add", "--detach", str(self.home / "topic"))
        self.config.write_text('[projects.example]\nrepository = "~/topic"\n')
        self.assertEqual(project_registry.load().projects["example"].checkout(), main.resolve())

    def test_invalid_settings_do_not_broaden_monitoring(self):
        for config in (
            'report_language = "xx"', 'report_language = true',
            'projects = []', '[monitor]\ninclude_own = "false"', '[monitor]\nall = true',
            '[projects.lib]\nrepository = "/path"\nmaintainer = true',
            '[projects.bad_name]\nrepository = "/path"', '[projects.lib]\nrepository = "local"',
            '[projects.lib]\nrepository = "/path"\nmonitor = true',
            '[projects.lib]\nrepository = "/path"\nreview = true',
            '[projects.lib]\nrepository = "/path"\nreview = "mine"',
            '[projects.lib]\nrepository = "/path"\nautofix = 1',
            '[projects.lib]\nrepository = "/path"\nmonitoring = true',
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                self.config.write_text(config)
                project_registry.load()
