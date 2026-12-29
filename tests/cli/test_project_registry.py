"""Check workstation configuration independently of GitLab and the audit journal."""

import os
import subprocess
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
        secondary = self.checkout("other")
        git(secondary, "remote", "set-url", "origin", "git@git.example:other/repo")
        with self.assertRaisesRegex(ValueError, "another repository"):
            with project_registry.binding("app", secondary, "main"):
                self.fail("unrelated secondary clone")
        git(secondary, "remote", "set-url", "origin", "git@git.example:/team/driver")
        project_registry.register("app", secondary, "main")
        self.assertIsNone(project_registry.load().projects["app"].ref)
        project_registry.register("app", primary, "develop")
        project = project_registry.load().projects["app"]
        self.assertEqual(project.ref, "develop")
        self.assertTrue(project.reviews)

    def test_identity_matches_transports_and_checks_secondary_clones(self):
        first, second = self.checkout("primary"), self.checkout("secondary")
        project_registry.register("app", first, "main")
        git(second, "remote", "set-url", "origin", "git@git.example:/team/driver")
        with project_registry.binding("app", second, "main"):
            pass
        self.assertEqual(project_registry.load().projects["app"].repository, first)
        git(second, "remote", "set-url", "origin", "git@git.example:other/driver")
        with self.assertRaisesRegex(ValueError, "another repository"):
            with project_registry.binding("app", second, "main"):
                self.fail("binding an unrelated clone must stop before updating Git settings")
        with self.assertRaisesRegex(ValueError, "another repository"):
            project_registry.verify_owner("app", second)

    def test_ssh_repository_and_distinct_services(self):
        path = self.checkout("app")
        git(path, "remote", "set-url", "origin", "alice@example.org:/sample.git")
        project_registry.register("app", path, "stable")
        git(path, "remote", "set-url", "origin", "ssh://alice@example.org:22/sample.git")
        project_registry.verify_owner("app", path)
        git(path, "remote", "set-url", "origin", "alice@example.org:sample.git")
        with self.assertRaisesRegex(ValueError, "another repository"):
            project_registry.verify_owner("app", path)
        for port in (2201, 2202):
            git(path, "remote", "set-url", "origin", f"ssh://git@gateway:{port}/team/app.git")
            if port == 2201:
                project_registry.unbind("app", path)
                project_registry.register("service", path, "main")
                project_registry.unbind("service", path)
            else:
                with self.assertRaisesRegex(ValueError, "another repository"):
                    project_registry.register("service", path, "main")

    def test_git_user_only_shares_relative_and_absolute_paths_on_forges(self):
        path = self.checkout("repo")
        for host in ("github.com", "git.shvacher.ru", "example.org"):
            git(path, "remote", "set-url", "origin", f"git@{host}:team/driver.git")
            relative = project_registry.network_identity(path)
            git(path, "remote", "set-url", "origin", f"git@{host}:/team/driver.git")
            absolute = project_registry.network_identity(path)
            self.assertEqual(relative == absolute, host != "example.org")

    def test_origin_identity_accounts_for_ssh_paths_and_adapters(self):
        path = self.checkout("repo")

        def identity(url, forge=None):
            git(path, "remote", "set-url", "origin", url)
            return project_registry.network_identity(path, forge)

        self.assertNotEqual(identity("alice@host:app"), identity("bob@host:app"))
        self.assertEqual(identity("alice@[2001:db8::1]:/srv/app.git"),
                         identity("ssh://alice@[2001:db8::1]/srv/app.git"))
        self.assertEqual(identity("https://lab.example.org/team/app"),
                         identity("git@lab.example.org:team/app.git", "gitlab"))

    def test_first_managed_write_remembers_the_clone_without_registering_it(self):
        path = self.checkout("repo")
        git(path, "remote", "remove", "origin")
        git(path, "-c", "user.name=Test", "-c", "user.email=t@example.org",
            "commit", "--allow-empty", "-qm", "base")
        with project_registry.writable() as db:
            project_registry.check_owner(db, "app", path, claim=True)
        self.assertNotIn("app", project_registry.load().projects)
        git(path, "remote", "add", "origin", "git@github.com:org/app")
        project_registry.verify_owner("app", path)

    def test_missing_explicit_branch_cannot_claim_the_orphan_head(self):
        path = self.checkout("primary")
        git(path, "remote", "remove", "origin")
        commit = ("-c", "user.name=Test", "-c", "user.email=t@example.org",
                  "commit", "--allow-empty", "-qm")
        git(path, *commit, "project")
        git(path, "branch", "-M", "saved-main")
        git(path, "switch", "--orphan", "independent")
        git(path, *commit, "independent")
        for setting in ('ref = "main"', ''):
            self.config.write_text(f'[projects.app]\nrepository = "~/primary"\n{setting}\n')
            with self.assertRaisesRegex(ValueError, "missing local branch main"):
                with project_registry.writable() as db:
                    project_registry.check_owner(db, "app", path, "independent", claim=True)
        git(path, "branch", "-m", "saved-main", "main")
        project_registry.register("app", path, "independent", replace=True)
        project_registry.verify_owner("app", path, "independent")
        with self.assertRaisesRegex(ValueError, "another repository"):
            project_registry.verify_owner("app", path, "main")

    def test_shallow_boundary_can_move_when_deepened(self):
        source = self.checkout("source")
        for subject in ("base", "tip"):
            git(source, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "--allow-empty", "-qm", subject)
        clone = self.home / "shallow"
        git(self.home, "clone", "--depth=1", source.as_uri(), str(clone))
        project_registry.register("app", clone, "main")
        git(clone, "fetch", "--unshallow")
        project_registry.verify_owner("app", clone)
        project_registry.verify_owner("app", clone, "HEAD~1")
        project_registry.register("app", clone, "main")

    def test_root_identity_ignores_message_encoding(self):
        path = self.checkout("local")
        git(path, "remote", "remove", "origin")
        subprocess.run(["git", "-C", path, "-c", "user.name=Test", "-c",
                        "user.email=t@example.org", "-c", "i18n.commitEncoding=ISO-8859-1",
                        "commit", "--allow-empty", "-qF", "-"], input=b"caf\xe9\n", check=True)
        project_registry.register("sample", path, "main")
        project_registry.verify_owner("sample", path)

    def test_first_claim_uses_the_configured_projects_default_branch(self):
        path = self.checkout("primary")
        git(path, "remote", "remove", "origin")
        git(path, "symbolic-ref", "HEAD", "refs/heads/master")
        commit = ("-c", "user.name=Test", "-c", "user.email=t@example.org",
                  "commit", "--allow-empty", "-qm")
        git(path, *commit, "project")
        secondary = self.home / "other"
        git(self.home, "clone", "-q", str(path), str(secondary))
        git(path, "switch", "--orphan", "main")
        git(path, *commit, "independent")
        self.config.write_text('[projects.scst]\nrepository = "~/primary"\n')
        with self.assertRaisesRegex(ValueError, "another repository"):
            with project_registry.writable() as db:
                project_registry.check_owner(db, "scst", path, "main", claim=True)
        with project_registry.binding("scst", secondary, "master"):
            pass
        project_registry.verify_owner("scst", path, "master")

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
        git(self.home, "init", "-q", "-b", "main", str(main))
        git(main, "-c", "user.name=Test", "-c", "user.email=t@example.org",
            "commit", "--allow-empty", "-qm", "base")
        git(main, "worktree", "add", "--detach", str(self.home / "topic"))
        self.config.write_text('[projects.example]\nrepository = "~/topic"\n')
        self.assertEqual(project_registry.load().projects["example"].checkout(), main.resolve())
        project_registry.register("example", main, "main")
        git(main, "remote", "add", "origin", "git@github.com:org/example.git")
        project_registry.verify_owner("example", main)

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
