"""Exercise user installation and upgrades without touching the host."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from ori.entry_points import HARNESS_ENTRY_POINTS
from tests.fixture_projects import FIXTURES


class InstallationTest(unittest.TestCase):
    def test_install_for_a_linked_worktree(self):
        harness = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex = home / "codex"
            env = dict(os.environ, HOME=tmp, CODEX_HOME=str(codex), GIT_CONFIG_NOSYSTEM="1")
            env["XDG_STATE_HOME"] = str(home / "state")
            app = home / "app"
            worktree = home / "worktree"

            def git(*args):
                return subprocess.check_output(["git", *args], env=env, text=True).strip()

            git("init", "-q", str(app))
            (app / "app").mkdir()
            (app / "app/Makefile").touch()
            git("-C", str(app), "add", ".")
            git(
                "-C",
                str(app),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@local",
                "commit",
                "-qm",
                "fixture",
            )
            git("-C", str(app), "update-index", "--add", "--cacheinfo",
                "160000," + git("-C", str(app), "rev-parse", "HEAD") + ",app/lib")
            git("-C", str(app), "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit", "-qm", "module")
            git("-C", str(app), "worktree", "add", "-q", "--detach", str(worktree))
            skills = home / ".agents/skills"
            skills.mkdir(parents=True)
            unlisted = skills / "local-only"
            unlisted.symlink_to(harness / "skills" / unlisted.name)
            cmd = [sys.executable, harness / "install.py", "setup",
                   "--project", FIXTURES / "app", "--repo", worktree]
            subprocess.run(cmd, cwd=home, env=env, check=True, capture_output=True)
            subprocess.run(cmd, env=env, check=True, capture_output=True)
            self.assertFalse((codex / "skills").exists())
            self.assertEqual(unlisted.readlink(), harness / "skills" / unlisted.name)
            self.assertTrue(all(path.is_symlink() for path in (home / ".local/bin").iterdir()))
            self.assertEqual(git("-C", str(worktree), "status", "--porcelain"), "")
            for name in HARNESS_ENTRY_POINTS:
                self.assertEqual((skills / name).resolve(), harness / "skills" / name)
            for role in (harness / "agents").glob("*.toml"):
                installed = codex / "agents" / role.name
                with os.fdopen(os.open(installed, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                    self.assertEqual(tomllib.load(stream), tomllib.loads(role.read_text()))
            self.assertEqual(os.listdir(home / ".local/bin"), ["ori"])
            self.assertEqual(
                (home / ".local/bin/ori").resolve(), harness / "bin/ori"
            )
            self.assertTrue(os.access(home / ".local/bin/ori", os.X_OK))


class LocalWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.harness = Path(__file__).resolve().parents[2]
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = shutil.copytree(FIXTURES / "app", self.home / "profiles/app")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.app = self.home / "app"
        self.worktree = self.home / "patch"
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            XDG_STATE_HOME=str(self.home / "state"),
            CODEX_HOME=str(self.home / "codex"),
            PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
            GIT_CONFIG_NOSYSTEM="1",
        )
        self.git("init", "-q", str(self.app))
        self.git("-C", self.app, "config", "user.name", "Test")
        self.git("-C", self.app, "config", "user.email", "test@localhost")
        self.git("-C", self.app, "commit", "--allow-empty", "-qm", "base")
        oid = self.git("-C", self.app, "rev-parse", "HEAD")
        (self.app / "app").mkdir()
        (self.app / "app/Makefile").touch()
        self.git("-C", self.app, "add", "app/Makefile")
        self.git(
            "-C", self.app, "update-index", "--add", "--cacheinfo", f"160000,{oid},app/lib"
        )
        self.git("-C", self.app, "commit", "-qm", "app fixture")
        self.git("-C", self.app, "worktree", "add", "-q", "--detach", self.worktree)

    def git(self, *args):
        return subprocess.check_output(["git", *args], env=self.env, text=True).strip()

    def installer(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-B", self.harness / "install.py", *args, "--bin-dir", self.bin],
            cwd=cwd or self.home,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def cli(self, *args):
        return self.installer(*args, "--project", self.project, "--repo", self.worktree)

    def ori(self, *args, cwd=None, status="PASS"):
        command = self.bin / "ori"
        if not command.exists():
            command = self.harness / "bin/ori"
        result = subprocess.run(
            [sys.executable, "-B", command, *args, "--json"],
            cwd=cwd or self.home, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[status],
                         result.stdout + result.stderr)
        reply = json.loads(result.stdout)
        self.assertEqual(reply["status"], status)
        return reply

    def test_personal_setup_never_binds_the_callers_repository(self):
        result = self.installer("setup", "--branch-prefix=alice", cwd=self.app)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.bin / "ori").exists())
        self.installer("setup").check_returncode()
        self.installer("setup", cwd=self.worktree / "app").check_returncode()
        self.assertTrue((self.bin / "ori").is_symlink())
        self.assertTrue((self.home / ".agents/skills/ori-dev").is_symlink())
        self.assertFalse((self.home / "state/ori-harness/audit").exists())
        self.ori("project", "config", ".", cwd=self.app, status="BLOCKED")
        self.assertNotEqual(self.installer("setup", "--repo", self.app).returncode, 0)
        self.assertNotIn("harness.project", self.git("-C", self.app, "config", "--local", "-l"))

    def test_bind_is_clone_local_and_does_not_refresh_user_files(self):
        self.installer("setup").check_returncode()
        role = self.home / "codex/agents/ori_personal_reviewer.toml"
        role.write_text("custom")
        self.ori("project", "bind", self.project, self.worktree, "--branch-prefix", "a..b",
                      status="BLOCKED")
        self.git("-C", self.app, "config", "harness.branchPrefix", "bad..value")
        self.ori("project", "bind", self.project, self.worktree, status="BLOCKED")
        self.ori("project", "config", ".", cwd=self.app, status="BLOCKED")
        self.assertNotIn("harness.project", self.git("-C", self.app, "config", "--local", "-l"))
        configured = self.ori("project", "bind", self.project, self.worktree,
                              "--branch-prefix", "alice")
        self.assertEqual(configured["branch_prefix"], "alice")
        repeated = self.ori("project", "bind", self.project, cwd=self.worktree / "app")
        self.assertEqual(repeated, configured)
        self.assertEqual(self.ori("project", "config", ".", cwd=self.app)["branch_prefix"], "alice")
        config = self.git("-C", self.app, "config", "--local", "--list")
        self.assertEqual(config.count("harness.project=app"), 1)
        self.assertTrue((self.home / "state/ori-harness/projects.sqlite3").is_file())
        self.assertFalse((self.home / "state/ori-harness/audit").exists())
        self.assertEqual(role.read_text(), "custom")
        self.assertEqual(self.git("-C", self.worktree, "status", "--porcelain"), "")

    def test_project_command_requires_binding_and_checks_each_worktree(self):
        missing = self.ori("project", "config", ".", cwd=self.app, status="BLOCKED")
        self.assertIn("harness.project", missing["errors"][0])
        self.cli("setup", "--branch-prefix", "team").check_returncode()
        info = self.ori("project", "config", ".", "--require", "dev", cwd=self.worktree / "app")
        self.assertEqual(info["project"], "app")
        self.assertEqual(info["repository"], str(self.worktree))
        self.assertEqual(info["branch_prefix"], "team")
        self.assertEqual(info["base_branch"], "develop")
        self.assertEqual(info["forge"], "gitlab")
        self.assertIn("series", info["capabilities"])
        self.ori("project", "config", ".", "--require", "merge", cwd=self.app, status="BLOCKED")
        self.assertEqual(Path(info["guide"]), self.project / "dev.md")
        for capability in ("series", "publish", "review"):
            info = self.ori("project", "config", ".", "--require", capability, cwd=self.app)
            guide = self.project / f"{capability}.md"
            self.assertEqual(Path(info["guide"]), guide)
        self.ori("project", "config", ".", "--require", "unknown", cwd=self.app, status="BLOCKED")
        (self.worktree / "app/Makefile").unlink()
        self.ori("project", "config", ".", cwd=self.worktree, status="BLOCKED")
        self.ori("project", "config", "app")
        self.git("-C", self.app, "config", "--add", "harness.project", "app")
        self.ori("project", "config", ".", cwd=self.app, status="BLOCKED")

    def test_project_binding_is_shared_and_check_setup_is_read_only(self):
        def bindings(repo):
            args = ("-C", repo, "config", "--local", "--list")
            return [line for line in self.git(*args).splitlines()
                    if line.startswith("harness.project=")]

        before = self.installer("check-setup", "--repo", self.worktree)
        self.assertIn("harness.project", before.stderr)
        preview = self.installer("check-setup", "--project", self.project, "--repo", self.worktree)
        self.assertIn("Project: app (base develop, forge gitlab)", preview.stdout)
        self.assertEqual(bindings(self.app), [])
        self.installer("setup", "--project", self.project, "--repo", self.app,
                       "--branch-prefix", "team").check_returncode()
        for repo in (self.app, self.worktree):
            self.assertEqual(bindings(repo), ["harness.project=app"])
        self.installer("setup", cwd=self.worktree / "app").check_returncode()
        self.cli("setup").check_returncode()
        self.assertEqual(bindings(self.app), ["harness.project=app"])
        check = self.installer("check-setup", "--repo", self.app)
        self.assertIn("Branch prefix: team", check.stdout)

        # A binding shared by the clone cannot override the current worktree's markers.
        (self.worktree / "app/Makefile").unlink()
        rejected = self.installer("setup", "--repo", self.worktree)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("app/Makefile", rejected.stderr)
        self.assertEqual(bindings(self.app), ["harness.project=app"])

    def test_project_selection_rejects_conflicts_before_installing(self):
        self.git("-C", self.app, "config", "--local", "harness.project", "other")
        for cmd in [
            ("setup", "--project", self.project, "--repo", self.worktree),
            ("setup", "--project", self.project, "--repo", self.app),
            ("setup", "--repo", self.app),
            ("check-setup", "--repo", self.worktree),
        ]:
            with self.subTest(cmd=cmd):
                result = self.installer(*cmd)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("harness.project", result.stderr)
        self.assertEqual(self.git("-C", self.app, "config", "--local", "harness.project"),
                         "other")
        self.git("-C", self.app, "config", "--local", "--add", "harness.project", "app")
        self.assertNotEqual(self.cli("setup").returncode, 0)
        self.assertFalse((self.bin / "ori").exists())

    def test_project_options_require_one_repository_and_a_full_installation(self):
        for cmd in [
            ("setup", "--app", self.app),
            ("setup", "--project", "missing", "--repo", self.worktree),
            ("setup-delegate", "--repo", self.app),
            ("setup-delegate", "--project", self.project),
        ]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.installer(*cmd).returncode, 2)
        self.assertEqual(list(self.bin.iterdir()), [])

    def test_project_markers_are_checked_before_installing(self):
        makefile = self.worktree / "app/Makefile"
        makefile.unlink()
        self.assertIn("app/Makefile", self.cli("setup").stderr)
        makefile.touch()
        self.git("-C", self.worktree, "update-index", "--force-remove", "app/lib")
        self.git("-C", self.worktree, "update-index", "--add", "--cacheinfo",
                 f"160000,{self.git('-C', self.worktree, 'rev-parse', 'HEAD')},app/lib/child")
        for command in ("setup", "check-setup"):
            self.assertIn("gitlink app/lib", self.cli(command).stderr)
        self.assertFalse((self.bin / "ori").exists())

    def copy_harness(self):
        original = self.harness
        self.harness = self.home / "harness"
        for name in ("agents", "integrations", "projects", "skills", "ori", "bin"):
            shutil.copytree(original / name, self.harness / name)
        for name in ("install.py", "ruff.toml"):
            shutil.copyfile(original / name, self.harness / name)
        shutil.copytree(original / "tools", self.harness / "tools")

    def test_setup_only_links_public_skills(self):
        self.copy_harness()
        internal = self.harness / "skills/ori-helper"
        (internal / "agents").mkdir(parents=True)
        (internal / "SKILL.md").write_text("---\nname: ori-helper\ndescription: Help.\n---\n")
        (internal / "agents/openai.yaml").write_text(
            "policy:\n  allow_implicit_invocation: false\n"
        )
        self.installer("setup").check_returncode()
        installed = self.home / ".agents/skills"
        self.assertEqual({path.name for path in installed.iterdir()}, set(HARNESS_ENTRY_POINTS))

    def test_only_selected_project_skills_are_installed_and_checked(self):
        skill = self.project / "skills/ori-example"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# Fixture")
        with (self.project / "project.toml").open("a") as stream:
            stream.write('\n[setup]\nskills = ["ori-example"]\n')
        link = self.home / ".agents/skills/ori-example"
        self.installer("setup").check_returncode()
        self.assertFalse(link.exists())
        self.cli("setup").check_returncode()
        self.assertEqual(link.resolve(), skill)
        link.unlink()
        self.assertIn(str(link), self.cli("check-setup").stdout)

    def test_project_without_app_or_submodules(self):
        self.copy_harness()
        directory = self.home / "sample-profile"
        directory.mkdir()
        (directory / "project.toml").write_text("""
[project]
name = "sample"
base_branch = "main"
forge = "github"
[repository]
required_files = ["README.md"]
required_submodules = []
[audit]
required_files = []
[setup]
executables = ["run"]
""")
        sample = self.home / "sample"
        self.git("init", "-q", "-b", "main", sample)
        self.git("-C", sample, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                 "commit", "--allow-empty", "-qm", "base")

        def run(*args):
            return self.installer(*args, cwd=sample)

        missing = run("setup", "--project", directory)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("README.md", missing.stderr)
        (sample / "README.md").touch()
        wrong_flag = run("setup", "--project", directory, "--unknown-option")
        self.assertEqual(wrong_flag.returncode, 2)
        self.assertIn("unknown-option", wrong_flag.stderr)
        self.assertEqual(list(self.bin.iterdir()), [])
        run("setup", "--project", directory).check_returncode()
        self.assertEqual(self.git("-C", sample, "config", "--local", "harness.project"), "sample")
        blocked = run("check-setup")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn(str(sample / "run"), blocked.stdout)
        (sample / "run").touch(mode=0o755)
        check = run("check-setup")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("Project: sample (base main, forge github)", check.stdout)
        self.assertFalse((self.home / "state/ori-harness/audit").exists())

        # Bind the same manifest outside the harness to a second clone.
        external = directory.rename(self.home / "notes")
        other = self.home / "other"
        self.git("init", "-q", other)
        (other / "README.md").touch()
        self.ori("project", "bind", external, cwd=other)
        row = self.ori("project", "doctor", ".", cwd=other, status="FAIL")["projects"]["sample"]
        self.assertTrue(any(str(other / "run") in i["detail"] for i in row["issues"]))
        (other / "run").touch(mode=0o755)
        row = self.ori("project", "doctor", ".", cwd=other)["projects"]["sample"]
        self.assertEqual(row["project_dir"], str(external))

    def test_setup_adds_app_to_a_standalone_journal_only_once(self):
        def audit(*args):
            return json.loads(subprocess.check_output(
                [self.harness / "bin/ori", "audit", *args], cwd=self.home, env=self.env
            ))

        before = audit("projects")
        self.assertEqual(before, {})
        self.cli("setup").check_returncode()
        expected = dict(before, app=dict(path=str(self.app), ref="develop"))
        self.assertEqual(audit("projects"), expected)
        self.git("-C", self.app, "branch", "stable")
        saved = audit("register", "app", self.worktree, "--ref", "stable")
        self.cli("setup").check_returncode()
        self.assertEqual(audit("projects"), saved)
        self.assertEqual(saved["app"]["ref"], "stable")

    def test_setup_from_linked_worktree_preserves_existing_tools(self):
        other = self.bin / "standalone-tool"
        other.write_text("my executable")
        user_edit = self.worktree / "user-file"
        user_edit.write_text("pending")
        self.cli("setup", "--branch-prefix", "user/team").check_returncode()
        self.cli("setup").check_returncode()
        registry = json.loads(subprocess.check_output(
            [self.bin / "ori", "audit", "projects"], cwd=self.home, env=self.env
        ))
        self.assertEqual(registry["app"], dict(path=str(self.app), ref="develop"))
        self.assertEqual(set(registry), {"app"})
        self.assertEqual(
            self.git("-C", self.app, "config", "--local", "harness.branchPrefix"), "user/team"
        )
        self.assertEqual((self.bin / "ori").resolve(), self.harness / "bin/ori")
        listed = self.ori("journal", "list", "--all", cwd=self.worktree)
        self.assertEqual(listed["items"], [])
        self.assertFalse((self.bin / "ori-journal").is_symlink())
        empty = subprocess.check_output(
            [self.bin / "ori", "audit", "triage", "run", "--all"], cwd=self.worktree, env=self.env
        )
        self.assertEqual(json.loads(empty)["targets"], 0)
        subprocess.run([self.bin / "ori", "mr", "monitor", "--help"],
                       cwd=self.worktree, env=self.env, check=True, capture_output=True)
        self.assertEqual(other.read_text(), "my executable")
        self.assertEqual(self.git("-C", self.worktree, "status", "--porcelain"), "?? user-file")

    def test_setup_restores_missing_skills_and_commands(self):
        self.installer("setup").check_returncode()
        skills = self.home / ".agents/skills"
        for name in ("ori-series-finish", "ori-mr-publish", "ori-mr-fix", "ori-mr-autofix",
                     "ori-mr-dispatcher", "ori-series-osak"):
            (skills / name).unlink()
        (self.bin / "ori").unlink()

        self.installer("setup").check_returncode()
        for name in ("ori-dev", "ori-series", "ori-series-finish", "ori-series-osak",
                     "ori-mr-publish", "ori-mr-fix", "ori-mr-autofix", "ori-mr-dispatcher"):
            self.assertEqual((skills / name).resolve(strict=True), self.harness / "skills" / name)
        self.assertFalse((skills / "ori-osak").is_symlink())
        for args, option in ((["osak"], "--only"), (["check"], "--base"), ([], "mr")):
            help_text = subprocess.check_output(
                [self.bin / "ori", *args, "--help"], cwd=self.home, env=self.env, text=True
            )
            self.assertIn(option, help_text)

    def test_publication_uses_the_mr_group_and_one_explicit_skill(self):
        self.installer("setup").check_returncode()
        skills = self.home / ".agents/skills"
        self.assertNotIn("ori-publish", os.listdir(skills))
        self.assertNotIn("ori-publish", os.listdir(self.bin))
        self.assertNotIn("ori-mr-publish", os.listdir(self.bin))
        self.assertFalse(HARNESS_ENTRY_POINTS["ori-mr-publish"])
        self.assertFalse(HARNESS_ENTRY_POINTS["ori-mr-fix"])
        self.assertFalse(HARNESS_ENTRY_POINTS["ori-mr-autofix"])
        help_text = subprocess.check_output(
            [self.bin / "ori", "mr", "--help"], cwd=self.home, env=self.env, text=True
        )
        for action in ("status", "sync", "monitor", "review", "publish", "fix"):
            self.assertIn(action, help_text)

    def test_dispatcher_requires_an_explicit_skill_and_the_mr_command_group(self):
        self.installer("setup").check_returncode()
        self.assertFalse(HARNESS_ENTRY_POINTS["ori-mr-dispatcher"])
        self.ori("mr", "review", "status")
        self.ori("mr", "dispatcher", "status", status="FAIL")
        self.ori("mr", "monitor", "status", status="FAIL")
        self.ori("mr", "status", "--mine", status="FAIL")
        self.ori("coordinator", "status", status="FAIL")
        self.ori("dispatcher", "status", status="FAIL")

    def test_monitor_is_only_available_under_mr(self):
        self.installer("setup").check_returncode()
        self.assertNotIn("ori-mr-monitor", os.listdir(self.bin))
        invalid = self.ori("mr", "monitor", "next", "--repo", self.app, "--all", status="FAIL")
        self.assertIn("--repo", invalid["errors"][0])
        self.ori("mr", "monitor", "start", "1", status="FAIL")
        self.ori("mr", "review", "start", "1", "--again", status="FAIL")
        self.assertFalse((self.home / "state/ori-mr-monitor").exists())

    def test_link_name_cannot_switch_check_modes(self):
        for command, alias, expected, excluded in (
            ("check", "ori-osak", "--base", "--only"),
            ("osak", "ori-check", "--only", "--base"),
        ):
            with self.subTest(command=command):
                link = self.home / alias
                link.symlink_to(self.harness / "bin/ori")
                help_text = subprocess.check_output(
                    [link, command, "plan", "--help"], cwd=self.home, env=self.env, text=True
                )
                self.assertIn(expected, help_text)
                self.assertNotIn(excluded, help_text)

    def test_setup_leaves_unmanaged_commands_alone(self):
        self.cli("setup").check_returncode()
        command = self.bin / "personal-tool"
        command.write_text("custom command")
        alias = self.bin / "personal-alias"
        alias.symlink_to(command)
        self.cli("setup").check_returncode()
        self.assertEqual(alias.readlink(), command)
        self.assertEqual(command.read_text(), "custom command")

    def test_setup_repairs_missing_command_link_and_preserves_personal_commands(self):
        self.cli("setup").check_returncode()
        entry = self.bin / "ori"
        entry.unlink()
        self.assertIn(str(entry), self.cli("check-setup").stdout)
        self.cli("setup").check_returncode()
        self.assertEqual(entry.readlink(), self.harness / "bin/ori")
        self.assertNotIn(str(entry), self.cli("check-setup").stdout)
        entry.unlink()
        entry.write_text("custom")
        self.assertNotEqual(self.cli("setup").returncode, 0)
        self.assertEqual(entry.read_text(), "custom")

    def test_setup_rejects_invalid_prefix_and_conflicting_installation(self):
        self.assertNotEqual(self.cli("setup", "--branch-prefix", "a..b").returncode, 0)
        self.assertFalse((self.bin / "ori").exists())
        (self.bin / "ori").write_text("other")
        result = self.cli("setup", "--branch-prefix", "alice")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(self.bin / "ori"), result.stderr)
        self.assertEqual((self.bin / "ori").read_text(), "other")
        self.assertFalse((self.home / "codex/skills").exists())
        settings = self.git("-C", self.app, "config", "--local", "--list")
        self.assertNotIn("harness.branchprefix", settings)
        self.assertNotIn("harness.project", settings)

    def test_missing_review_guide_blocks_review(self):
        self.copy_harness()
        self.cli("setup").check_returncode()
        (self.project / "review.md").unlink()
        info = self.ori("project", "config", ".", "--require", "review", cwd=self.worktree,
                        status="BLOCKED")
        self.assertIn("review.md", info["errors"][0])
        self.assertIn("profiles/app/review.md", self.cli("check-setup").stdout)
        (self.project / "publish.md").unlink()
        result = self.ori("project", "config", ".", "--require", "publish", cwd=self.app,
                          status="BLOCKED")
        self.assertIn("publish.md", result["errors"][0])

    def test_check_setup_keeps_missing_fixed_resources_in_the_inventory(self):
        self.copy_harness()
        self.cli("setup").check_returncode()
        (self.project / "dev.md").unlink()
        missing = self.ori("project", "config", ".", "--require", "dev", cwd=self.app,
                           status="BLOCKED")
        self.assertIn("dev.md", missing["errors"][0])
        self.ori("project", "config", ".", "--require", "series", cwd=self.app)
        (self.harness / "skills/ori-dev/SKILL.md").unlink()
        (self.harness / "agents/ori_personal_reviewer.toml").unlink()
        report = self.cli("check-setup")
        self.assertIn("skills/ori-dev", report.stdout)
        self.assertIn("profiles/app/dev.md", report.stdout)
        self.assertIn("agents/ori_personal_reviewer.toml", report.stdout)
        result = self.cli("setup")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing installation source", result.stderr)

    def test_reviewer_location_is_independent_of_thread_storage(self):
        self.env.pop("CODEX_HOME")
        self.env["CODEX_SQLITE_HOME"] = str(self.home / "threads")
        self.cli("setup").check_returncode()
        role = self.home / ".codex/agents/ori_personal_reviewer.toml"
        self.assertTrue(role.is_file())
        self.assertFalse((self.home / "threads").exists())
        role.unlink()
        report = self.cli("check-setup")
        self.assertIn(str(role), report.stdout)
        self.assertIn("review: BLOCKED", report.stdout)

    def test_setup_rejects_role_links_and_refreshes_only_unmodified_copies(self):
        self.copy_harness()

        source = self.harness / "agents/ori_personal_reviewer.toml"
        target = self.home / "codex/agents" / source.name
        target.parent.mkdir(parents=True)
        target.symlink_to(source)
        self.assertIn(str(target), self.cli("check-setup").stdout)
        self.assertNotEqual(self.cli("setup").returncode, 0)
        self.assertEqual(target.readlink(), source)
        target.unlink()
        self.cli("setup").check_returncode()
        self.assertFalse(target.is_symlink())
        previous = target.read_bytes()
        self.assertTrue(previous.endswith(source.read_bytes()))

        with source.open("a") as stream:
            stream.write("\n# Updated role definition\n")
        self.assertIn(str(target), self.cli("check-setup").stdout)
        self.cli("setup").check_returncode()
        self.assertTrue(target.read_bytes().endswith(source.read_bytes()))
        self.assertNotEqual(target.read_bytes(), previous)
        self.assertNotIn(str(target), self.cli("check-setup").stdout)

        edited = target.read_bytes() + b"# Local edit\n"
        target.write_bytes(edited)
        self.assertNotEqual(self.cli("setup").returncode, 0)
        self.assertEqual(target.read_bytes(), edited)
        self.assertIn(str(target), self.cli("check-setup").stdout)
        target.unlink()
        target.symlink_to(self.home / "other.toml")
        self.assertNotEqual(self.cli("setup").returncode, 0)
        self.assertEqual(target.readlink(), self.home / "other.toml")

    def test_check_setup_reports_local_readiness_without_installing_or_running_checks(self):
        before = self.cli("check-setup")
        self.assertNotEqual(before.returncode, 0)
        self.assertIn("dev: BLOCKED", before.stdout)
        self.assertIn("run_style.sh", before.stdout)
        self.assertFalse((self.home / ".agents").exists())

        wrappers = [
            "style/run_style.sh",
            "format/run_format.sh",
        ]
        for wrapper in wrappers:
            path = self.worktree / "scripts" / wrapper
            path.parent.mkdir(parents=True)
            path.write_text("#!/bin/sh\nexit 42\n")
            path.chmod(0o755)
        for name in ("uv", "uvx", "perl"):
            path = self.bin / name
            path.write_text("#!/bin/sh\necho fixture\n")
            path.chmod(0o755)
        policy = self.worktree / "scripts/analyzers"
        (policy / "checkpatch").mkdir(parents=True)
        (policy / "project.json").write_text(json.dumps(dict(
            name="app", version=1, analyzers=["checkpatch"], scopes={"sources": ["app"]},
            source_suffixes=[".c"], exclude_files=[], exclude_directories=[],
            extra_exclusions_env="",
        )))
        (policy / "checkpatch/config.json").write_text(json.dumps(dict(
            scope="sources", coverage="Module sources.", strict=True, max_line_length=100,
            disabled_checks=[], macro_body_layouts=[], line_layouts=[],
        )))
        self.cli("setup", "--branch-prefix", "alice").check_returncode()
        skill = self.home / ".agents/skills/ori-series-finish"
        skill.unlink()
        report = self.cli("check-setup")
        self.assertEqual(report.returncode, 1, report.stdout + report.stderr)
        self.assertIn("dev: READY", report.stdout)
        self.assertIn("check: BLOCKED", report.stdout)
        self.assertIn("Branch prefix: alice", report.stdout)

        def doctor():
            result = self.ori("project", "doctor", ".", cwd=self.worktree, status="FAIL")
            return result["projects"]["app"]

        machine = doctor()
        self.assertEqual(machine["branch_prefix"], "alice")
        self.assertEqual(machine["readiness"]["dev"], "READY")
        self.assertTrue(any(str(skill) in i["detail"] and "check" in i["affected"]
                            for i in machine["issues"]))
        self.cli("setup").check_returncode()

        for name in ("ori-mr-publish", "ori-mr-autofix"):
            with self.subTest(missing=name):
                skill = self.home / ".agents/skills" / name
                skill.unlink()
                data = self.ori("project", "doctor", ".", cwd=self.worktree, status="FAIL")
                self.assertTrue(any(str(skill) in i["detail"] for i in data["issues"]))
                issues = data["projects"]["app"]["issues"]
                affected = [i["affected"] for i in issues if str(skill) in i["detail"]]
                self.assertEqual(affected, [["publish"]] if name == "ori-mr-publish" else [])
                self.cli("setup").check_returncode()

        shadow = self.home / "shadow"
        shadow.mkdir()
        self.env["PATH"] = str(shadow) + os.pathsep + self.env["PATH"]
        other = shadow / "ori"
        other.write_text("#!/bin/sh\nexit 42\n")
        other.chmod(0o755)
        report = self.cli("check-setup")
        self.assertIn(f"ori resolves to {other}", report.stdout)
        self.assertIn("review: BLOCKED", report.stdout)
        self.assertIn("check: BLOCKED", report.stdout)
        self.assertEqual(report.returncode, 1)
        other.unlink()

        (self.home / "codex/agents/ori_personal_reviewer.toml").unlink()
        report = self.cli("check-setup")
        self.assertEqual(report.returncode, 1)
        self.assertIn("review: BLOCKED", report.stdout)
        self.assertFalse((self.home / "codex/agents/ori_personal_reviewer.toml").exists())

        (self.worktree / "scripts/format/run_format.sh").unlink()
        self.assertTrue(any("run_format.sh" in i["detail"] for i in doctor()["issues"]))
